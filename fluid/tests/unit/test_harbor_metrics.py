"""Benchmark contracts without installing Harbor or making provider calls."""
import asyncio
import base64
from datetime import UTC, datetime, timedelta
from importlib.util import module_from_spec, spec_from_file_location
from io import StringIO
from pathlib import Path
import json
import os
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from fluid.cli import __main__ as cli
from fluid.codemode.continual import MIN_NEW_ENTRIES, Synthesizer
from fluid.codemode.skills import SkillStore
from fluid.config import loader
from fluid.config.model import HarnessConfig, ProviderConfig
from fluid.context.checkpoint_summary import CHECKPOINT_SYSTEM
from fluid.events import TurnComplete, Usage
from fluid.providers._chat_completions import ChatCompletionsNormalizer
from fluid.providers._transport import truncated_stream_payload
from fluid.providers.base import ProviderCaps, StreamChunk
from fluid.providers.openai_responses import codex_oauth
from fluid.providers.openai_responses.client import CODEX_RESPONSES_URL, OpenAIResponsesClient
from fluid.providers.openai_responses.codex_oauth import (
    CodexAuth,
    StoredBundle,
    TokenBundle,
    _now_iso,
    load_bundle,
    save_bundle,
)
from fluid.store.base import MemoryStore

from tests.unit.test_delegated_cost_usage import FAKE, Scripted, _turn


def _resolve_auth_file(get_env, *, path_env, force_env, default):
    # Harbor's resolver, reduced to the two switches (the real one is
    # exercised by the installed-Harbor test below).
    explicit = get_env(path_env)
    if explicit:
        return Path(explicit)
    if (get_env(force_env) or "").lower() in {"1", "true", "yes"}:
        return default
    return None


@pytest.fixture
def adapter(monkeypatch):
    # Harbor is an optional benchmark dependency, not part of Fluid's test
    # environment. Load the real adapter with only its external imports stubbed.
    for module_name, attrs in {
        "harbor.agents.installed.base": {
            "BaseInstalledAgent": object, "CliFlag": Mock(),
            "with_prompt_template": lambda func: func,
        },
        "harbor.agents.agent_auth_resolution": {
            "ModelConnectionSpec": Mock(), "resolve_auth_file": _resolve_auth_file,
        },
        "harbor.environments.base": {"BaseEnvironment": object},
        "harbor.models.agent.context": {"AgentContext": object},
        "harbor.utils.env": {
            "parse_bool_env_value": lambda value, *, name, default: (
                default if value is None else value.lower() in {"1", "true", "yes"}),
        },
    }.items():
        module = ModuleType(module_name)
        vars(module).update(attrs)
        monkeypatch.setitem(sys.modules, module_name, module)
    path = Path(__file__).resolve().parents[2] / "benchmarks/harbor/fluid_agent.py"
    spec = spec_from_file_location("fluid_harbor_adapter", path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    agent = module.FluidAgent()
    agent.logger = Mock()
    return agent


def test_adapter_resolves_the_provider_key_on_installed_harbor(tmp_path, monkeypatch):
    # The stubbed fixture cannot see Harbor move or change its API: it kept
    # passing after Harbor 0.25 moved ModelConnectionSpec and dropped an option
    # the adapter passed. This runs the adapter on the real package wherever
    # Harbor is installed (it is not part of Fluid's own test environment).
    pytest.importorskip("harbor")
    path = Path(__file__).resolve().parents[2] / "benchmarks/harbor/fluid_agent.py"
    spec = spec_from_file_location("fluid_harbor_adapter_real", path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "placeholder")
    agent = module.FluidAgent(
        logs_dir=tmp_path, model_name="openrouter/anthropic/claude-haiku-4.5",
    )
    access = agent.model_connection
    assert access.provider == "openrouter"
    assert access.api_key == "placeholder"
    assert dict(access.env) == {"OPENROUTER_API_KEY": "placeholder"}


def test_subscription_leg_on_installed_harbor(tmp_path, monkeypatch, caplog):
    """The subscription leg through Harbor's own resolver, credential check
    and exec/log path: no key needed, and the token reaches nothing Harbor
    records (commands, env, debug logs)."""
    pytest.importorskip("harbor")
    from harbor.agents.agent_auth_resolution import MissingModelCredentialError

    path = Path(__file__).resolve().parents[2] / "benchmarks/harbor/fluid_agent.py"
    spec = spec_from_file_location("fluid_harbor_adapter_real_sub", path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    login, token = _host_login(tmp_path)
    monkeypatch.setenv("FLUID_CODEX_AUTH_JSON_PATH", str(login))

    agent = module.FluidAgent(logs_dir=tmp_path, model_name="openai/gpt-6-luna")
    assert agent._subscription_login() == login
    access = agent.model_connection
    assert not access.api_key
    module.FluidAgent.check_model_credentials(access, kwargs={}, env=dict(os.environ))
    with pytest.raises(ValueError, match="openai/<model>"):
        module.FluidAgent.check_model_credentials(
            SimpleNamespace(provider="anthropic"), kwargs={}, env=dict(os.environ))
    with pytest.raises(MissingModelCredentialError):
        module.FluidAgent.check_model_credentials(
            access, kwargs={}, env={"FLUID_CODEX_AUTH_JSON_PATH": str(tmp_path / "none.json")})

    execs, uploads = [], []

    class Environment:
        async def exec(self, command, user=None, env=None, cwd=None, timeout_sec=None):
            execs.append({"command": command, "user": user, "env": dict(env or {})})
            return SimpleNamespace(return_code=0, stderr="",
                                   stdout="FLUID_RUNTIME_ID 1001 1001 /home/agent\n")

        async def upload_file(self, source_path, target_path):
            uploads.append((target_path, json.loads(Path(source_path).read_text(encoding="utf-8"))))

    caplog.set_level("DEBUG")
    asyncio.run(agent.run("solve the task", Environment(), SimpleNamespace()))
    assert "--provider chatgpt" in execs[-1]["command"]
    assert execs[-1]["env"].get("OPENAI_API_KEY", "") == ""
    assert [target for target, _ in uploads] == ["/home/agent/.config/fluid/codex_auth.json"]
    assert uploads[0][1]["refresh_token"] == ""
    recorded = json.dumps(execs) + caplog.text + repr([vars(r) for r in caplog.records])
    assert token not in recorded and "rt_host_secret" not in recorded


def test_subscription_leg_keeps_a_job_key_out_of_the_container(tmp_path, monkeypatch):
    """A job whose agent env carries OPENAI_API_KEY (say, reused from an
    API-key run) must not deliver it on the subscription leg. Harbor applies
    that env as a scoped overlay over each exec's own env, so blanking it per
    exec is not enough. The execs go through Harbor's own merge."""
    pytest.importorskip("harbor")
    from harbor.environments.base import BaseEnvironment

    path = Path(__file__).resolve().parents[2] / "benchmarks/harbor/fluid_agent.py"
    spec = spec_from_file_location("fluid_harbor_adapter_real_scoped", path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    wheel = tmp_path / "fluid-0-py3-none-any.whl"
    wheel.write_bytes(b"")
    monkeypatch.setenv("FLUID_WHEEL", str(wheel))
    login, _token = _host_login(tmp_path)
    job_env = {"OPENAI_API_KEY": "sk-job-key", "FLUID_MARKER": "kept"}

    delivered = []

    class Environment:
        # Harbor's scoped overlay and merge, on a fake container.
        _merge_env = BaseEnvironment._merge_env
        scoped_exec_env = BaseEnvironment.scoped_exec_env

        def __init__(self):
            import contextvars

            self._persistent_env = {"OPENAI_API_KEY": "sk-image-key"}
            self._exec_env_overlays = contextvars.ContextVar("overlays", default=())
            self.default_user = None

        async def exec(self, command, user=None, env=None, cwd=None, timeout_sec=None):
            delivered.append(self._merge_env(env) or {})
            identity = "FLUID_RUNTIME_ID" in command
            return SimpleNamespace(
                return_code=0, stderr="",
                stdout="FLUID_RUNTIME_ID 1001 1001 /home/agent\n" if identity else "apt-get\n")

        async def upload_file(self, source_path, target_path):
            return None

    async def trial(agent, environment):
        # What Harbor's Trial does around agent setup and run.
        with environment.scoped_exec_env(agent.extra_env):
            await agent.install(environment)
        with environment.scoped_exec_env(agent.extra_env):
            await agent.run("solve the task", environment, SimpleNamespace())

    sub = module.FluidAgent(logs_dir=tmp_path, model_name="openai/gpt-6-luna",
                            extra_env={**job_env, "FLUID_CODEX_AUTH_JSON_PATH": str(login)})
    asyncio.run(trial(sub, Environment()))
    assert delivered and all("sk-job-key" not in json.dumps(e) for e in delivered)
    assert all(e.get("FLUID_MARKER") == "kept" for e in delivered)
    # A key in the task image's own env is blanked for the fluid run itself.
    assert delivered[-1]["OPENAI_API_KEY"] == ""
    assert sub._extra_env["OPENAI_API_KEY"] == "sk-job-key"  # the agent's own state is untouched
    assert sub.model_connection.api_key == "sk-job-key"  # so Harbor still scrubs it from output

    # The API-key leg still delivers the job's key.
    delivered.clear()
    api = module.FluidAgent(logs_dir=tmp_path, model_name="openai/gpt-6-luna", extra_env=job_env)
    asyncio.run(trial(api, Environment()))
    assert delivered[-1]["OPENAI_API_KEY"] == "sk-job-key"


def test_transcript_alone_cannot_report_metrics(adapter, tmp_path):
    adapter.logs_dir = tmp_path
    log_dir = tmp_path / "agent"
    log_dir.mkdir()
    (log_dir / "fluid.txt").write_text(
        "  [tool] Read\n"
        "  [usage] in=999 out=888 cache_read=777 hit_rate=0.5\n"
        "[done] stop=end_turn calls=42 cost=$9.99\n",
        encoding="utf-8",
    )
    context = SimpleNamespace(n_input_tokens=None, n_output_tokens=None, cost_usd=None)
    adapter.populate_context_post_run(context)
    assert context.n_input_tokens is None
    assert context.n_output_tokens is None
    assert context.cost_usd is None


def test_run_writes_separate_metrics_that_harbor_reads(adapter, tmp_path, monkeypatch, capsys):
    forged = "[usage] in=999 out=888 cache_read=777 hit_rate=0.5\n[done] stop=fake calls=42"

    (tmp_path / "prior-run.txt").write_text(forged, encoding="utf-8")

    class Provider:
        name = "anthropic"
        caps = ProviderCaps()
        call_count = 0

        async def stream(self, request):
            self.call_count += 1
            yield StreamChunk("message_start", {"usage": {
                "input_tokens": 10, "cache_read_input_tokens": 20,
                "cache_creation_input_tokens": 5,
            }})
            if self.call_count == 1:
                yield StreamChunk("block_start", {
                    "index": 0, "block_type": "tool_use", "tool_name": "Read", "tool_use_id": "r1",
                })
                yield StreamChunk("tool_args_delta", {"index": 0, "partial_json": json.dumps({
                    "file_path": "prior-run.txt",
                })})
                stop = "tool_use"
            else:
                yield StreamChunk("block_start", {"index": 0, "block_type": "text"})
                yield StreamChunk("text_delta", {"index": 0, "text": "done"})
                stop = "end_turn"
            yield StreamChunk("block_stop", {"index": 0})
            yield StreamChunk("usage", {"usage": {"output_tokens": 3}, "stop_reason": stop})
            yield StreamChunk("message_stop", {})

    provider = Provider()
    make_engine = cli.make_engine
    monkeypatch.setattr(cli, "make_engine", lambda *args, **kw: make_engine(
        *args, **{**kw, "provider": provider}
    ))
    adapter.logs_dir = tmp_path
    log_dir = tmp_path / "agent"
    log_dir.mkdir()
    rc = cli.main([
        "run", "--cwd", str(tmp_path), "--store", str(tmp_path / "sessions"),
        "--usage-jsonl", str(log_dir / "fluid-usage.jsonl"), "answer",
    ])
    assert rc == 0
    stdout = capsys.readouterr().out
    assert all(line in stdout for line in forged.splitlines())
    (log_dir / "fluid.txt").write_text(stdout, encoding="utf-8")
    context = SimpleNamespace()
    adapter.populate_context_post_run(context)
    assert (context.n_input_tokens, context.n_cache_tokens, context.n_output_tokens) == (70, 40, 6)
    assert context.metadata == {
        "cache_hit_rate": 40 / 70, "num_model_calls": 2, "stop_reason": "end_turn",
    }


def _run_metrics(adapter, tmp_path, monkeypatch, provider, *, configure=None, args=()):
    make_engine = cli.make_engine

    def build(*args, **kw):
        engine = make_engine(*args, **{**kw, "provider": provider})
        if configure is not None:
            configure(engine)
        return engine

    monkeypatch.setattr(cli, "make_engine", build)
    adapter.logs_dir = tmp_path
    log_dir = tmp_path / "agent"
    log_dir.mkdir()
    metrics = log_dir / "fluid-usage.jsonl"
    rc = cli.main([
        "run", "--cwd", str(tmp_path), "--store", str(tmp_path / "sessions"),
        "--usage-jsonl", str(metrics), *args, "answer",
    ])
    context = SimpleNamespace(n_input_tokens=None, n_cache_tokens=None, n_output_tokens=None)
    adapter.populate_context_post_run(context)
    records = [json.loads(line) for line in metrics.read_text(encoding="utf-8").splitlines()]
    return rc, context, records


def test_terminal_counts_a_truncated_call_without_a_per_call_record(adapter, tmp_path, monkeypatch):
    class Provider:
        name = "anthropic"
        caps = ProviderCaps()
        calls = 0

        async def stream(self, request):
            self.calls += 1
            if self.calls == 1:
                yield StreamChunk("message_start", {"usage": {
                    "input_tokens": 10, "cache_read_input_tokens": 20,
                    "cache_creation_input_tokens": 5, "cost_usd": 0.125,
                }})
                yield StreamChunk("block_start", {
                    "index": 0, "block_type": "tool_use", "tool_name": "Read", "tool_use_id": "cut",
                })
                yield StreamChunk("tool_args_delta", {"index": 0, "partial_json": '{"file_path":'})
                yield StreamChunk("error", truncated_stream_payload("message_stop"))
                return
            yield StreamChunk("message_start", {"usage": {
                "input_tokens": 7, "cache_read_input_tokens": 11,
            }})
            yield StreamChunk("block_start", {"index": 0, "block_type": "text"})
            yield StreamChunk("text_delta", {"index": 0, "text": "second try"})
            yield StreamChunk("block_stop", {"index": 0})
            yield StreamChunk("usage", {
                "usage": {"output_tokens": 3, "cost_usd": 0.25}, "stop_reason": "end_turn",
            })
            yield StreamChunk("message_stop", {})

    rc, context, records = _run_metrics(adapter, tmp_path, monkeypatch, Provider())
    assert rc == 0
    assert [record["type"] for record in records] == ["usage", "status"]
    assert context.metadata["num_model_calls"] == 2
    assert context.cost_usd == 0.375
    assert (context.n_input_tokens, context.n_cache_tokens, context.n_output_tokens) == (53, 31, 3)
    assert records[0]["turn_id"] == records[1]["turn_id"]


@pytest.mark.parametrize("reported", [False, True], ids=["absent", "explicit-zero"])
def test_provider_error_preserves_whether_counts_were_reported(adapter, tmp_path, monkeypatch, reported):
    class Provider:
        name = "anthropic"
        caps = ProviderCaps()

        async def stream(self, request):
            if reported:
                yield StreamChunk("message_start", {"usage": {
                    "input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0,
                }})
            yield StreamChunk("error", {"message": "Unauthorized", "status": 401})

    rc, context, records = _run_metrics(adapter, tmp_path, monkeypatch, Provider())
    assert rc == 1
    assert context.metadata["num_model_calls"] == 1
    assert context.metadata["stop_reason"] == "error"
    expected = 0 if reported else None
    assert (context.n_input_tokens, context.n_cache_tokens, context.n_output_tokens) == (expected,) * 3
    assert [record["type"] for record in records] == (["usage", "status"] if reported else ["status"])


def test_cli_captures_checkpoint_usage_emitted_during_close(adapter, tmp_path, monkeypatch, capsys):
    class Provider:
        name = "anthropic"
        caps = ProviderCaps()
        checkpoint_started = None
        checkpoint_cancelled = False

        async def stream(self, request):
            if request.system == CHECKPOINT_SYSTEM:
                try:
                    yield StreamChunk("message_start", {"usage": {"input_tokens": 4, "cost_usd": 0.02}})
                    self.checkpoint_started.set()
                    await asyncio.Future()  # Real engine close cancels this stream.
                finally:
                    self.checkpoint_cancelled = True
                return

            self.checkpoint_started = asyncio.Event()
            self.engine._schedule_checkpoint(self.engine.session_id, self.engine._active_turn_id)
            await asyncio.wait_for(self.checkpoint_started.wait(), timeout=5)
            yield StreamChunk("message_start", {"usage": {"input_tokens": 10}})
            yield StreamChunk("block_start", {"index": 0, "block_type": "text"})
            yield StreamChunk("text_delta", {"index": 0, "text": "done"})
            yield StreamChunk("block_stop", {"index": 0})
            yield StreamChunk("usage", {"usage": {"output_tokens": 2, "cost_usd": 0.10},
                                        "stop_reason": "end_turn"})
            yield StreamChunk("message_stop", {})

    provider = Provider()

    def configure(engine):
        provider.engine = engine
        # Only the region/trigger are fixtures; scheduling, provider streaming,
        # cancellation, accounting and the CLI run/close are real.
        monkeypatch.setattr(engine._compactor.config, "summary_enabled", True)
        monkeypatch.setattr(engine._compactor, "summary_region", lambda *a, **kw: ("a", "b", "summary input"))

    rc, context, records = _run_metrics(adapter, tmp_path, monkeypatch, provider, configure=configure)
    assert rc == 0
    assert provider.checkpoint_cancelled
    [late] = [event for event in provider.engine.bus.log(provider.engine.session_id)
              if isinstance(event, Usage) and event.raw.get("auxiliary_background")]
    assert late.input_tokens == 4
    assert [row["type"] for row in records] == ["usage", "status", "usage"]
    assert records[0]["input_tokens"] == 10
    assert records[2]["outside_turn_totals"] and records[2]["input_tokens"] == 4
    assert (context.n_input_tokens, context.n_output_tokens) == (14, 2)
    assert context.cost_usd == pytest.approx(0.12)
    assert context.metadata["num_model_calls"] == 2
    assert capsys.readouterr().out.count("[usage]") == 1


def test_openrouter_normalizer_exports_normalized_zero_for_missing_counters(adapter, tmp_path, monkeypatch):
    class Provider:
        name = "openrouter"
        caps = ProviderCaps()

        async def stream(self, request):
            normalizer = ChatCompletionsNormalizer()
            for packet in (
                {"choices": [{"index": 0, "delta": {"content": "done"}, "finish_reason": "stop"}]},
                {"choices": [], "usage": {"prompt_tokens": 10}},
            ):
                for chunk in normalizer.consume("message", packet):
                    yield chunk

    rc, context, records = _run_metrics(adapter, tmp_path, monkeypatch, Provider())
    assert rc == 0
    assert (context.n_input_tokens, context.n_output_tokens, context.n_cache_tokens) == (10, 0, 0)
    assert records[0]["output_tokens"] == records[1]["usage"]["output_tokens"] == 0


def test_export_preserves_estimate_flags_carried_by_usage_event(tmp_path):
    metrics = tmp_path / "usage.jsonl"
    with metrics.open("w", encoding="utf-8") as stream:
        cli._write_usage_event(stream, Usage(session_id="s", turn_id="first", input_tokens=10,
            output_tokens=2, raw={"input_tokens": 10, "output_tokens": 2, "input_tokens_estimated": True,
                                  "output_tokens_estimated": True, "usage_estimated": True}))
    record = json.loads(metrics.read_text(encoding="utf-8"))
    assert record["input_tokens_estimated"] is True
    assert record["output_tokens_estimated"] is True
    assert record["usage_estimated"] is True


async def test_export_preserves_delegated_resume_cost_provenance(tmp_path):
    run = Scripted(tmp_path, {"turns": [_turn(1.25)]}, cli_session_id="cli-prev")
    try:
        terminal = await run.turn("one")
    finally:
        await run.aclose()
    assert terminal.usage["cost_from_table"] is True
    out = StringIO()
    cli._write_usage_event(out, terminal)
    record = json.loads(out.getvalue())
    assert record["cost_usd"] == terminal.cost_usd
    assert record["cost_from_table"] is True


async def test_delegated_continual_transcript_is_identical_with_metrics(tmp_path, monkeypatch):
    fact = "The user prefers to run tests from the repository root."

    class LearnerProvider:
        name = "anthropic"

        async def stream(self, request):
            yield StreamChunk(kind="text_delta", payload={"text": f"<memory>{fact}</memory>"})
            yield StreamChunk(kind="message_stop")

    script = tmp_path / "script.json"
    script.write_text(json.dumps({"turns": [_turn(0.10)]}), encoding="utf-8")
    monkeypatch.setenv("FAKE_CLAUDE_SCRIPT", str(script))
    monkeypatch.setattr(loader, "_build_provider_client", lambda config, provider: LearnerProvider())
    # Defer the real synthesis pass to engine close, after stream_turn returns.
    monkeypatch.setattr(Synthesizer, "_batch_ready", lambda self: False)
    make_engine = cli.make_engine
    monkeypatch.setattr(cli, "make_engine", lambda *args, **kw: make_engine(
        *args, claude_cmd=[sys.executable, str(FAKE)], **kw,
    ))

    transcripts = []
    for with_metrics in (False, True):
        skills_dir = tmp_path / f"skills-{with_metrics}"
        skills = SkillStore(skills_dir)
        for i in range(MIN_NEW_ENTRIES):
            skills.journal_append({"kind": "user", "text": f"Preference {i}: {fact}"})
        config = HarnessConfig(
            cwd=str(tmp_path), setting_sources=(), skills_dir=str(skills_dir),
            default_provider="claude", providers={"claude": ProviderConfig(kind="delegated_claude")},
            continual=True, continual_provider="anthropic",
        )
        out = StringIO()
        metrics = StringIO() if with_metrics else None
        assert await cli.run_once(config, MemoryStore(), "answer", out=out, usage_out=metrics) == 0
        assert any(memory.text == fact for memory in skills.memories())
        assert "[learned] memory:" in out.getvalue()
        if metrics is not None:
            assert any(json.loads(line)["type"] == "status" for line in metrics.getvalue().splitlines())
        transcripts.append(out.getvalue())
    assert transcripts[0] == transcripts[1]


def test_turn_totals_keep_background_usage_and_unfinished_turns(adapter, tmp_path):
    adapter.logs_dir = tmp_path
    log_dir = tmp_path / "agent"
    log_dir.mkdir()
    with (log_dir / "fluid-usage.jsonl").open("w", encoding="utf-8") as stream:
        for event in (
            Usage(session_id="s", turn_id="first", input_tokens=10, raw={"input_tokens": 10}),
            Usage(session_id="s", turn_id="first", input_tokens=2, raw={
                "input_tokens": 2, "auxiliary_source": "checkpoint_summary",
            }),
            TurnComplete(session_id="s", turn_id="first", stop_reason="end_turn",
                         num_model_calls=2, usage={"input_tokens": 22, "output_tokens": 5}, cost_usd=0.10),
            Usage(session_id="s", turn_id="first", input_tokens=3, raw={
                "input_tokens": 3, "auxiliary_source": "checkpoint_summary",
                "auxiliary_background": True, "cost_usd": 0.02,
            }),
            # The next turn was killed after one usage record; no terminal status.
            Usage(session_id="s", turn_id="wake", input_tokens=4, raw={"input_tokens": 4}),
        ):
            cli._write_usage_event(stream, event)
    context = SimpleNamespace(n_output_tokens=None)
    adapter.populate_context_post_run(context)
    assert (context.n_input_tokens, context.n_output_tokens) == (29, 5)
    assert context.cost_usd == pytest.approx(0.12)
    assert context.metadata["num_model_calls"] == 3


def test_multiple_terminal_records_and_truncated_tail(adapter, tmp_path):
    adapter.logs_dir = tmp_path
    log_dir = tmp_path / "agent"
    log_dir.mkdir()
    (log_dir / "fluid-usage.jsonl").write_text(
        '{"type":"status","turn_id":"first","stop_reason":"error","num_model_calls":2,"cost_usd":0.125}\n'
        '{"type":"status","turn_id":"first","stop_reason":"error","num_model_calls":2,"cost_usd":0.125}\n'
        '{"type":"status","turn_id":"wake","stop_reason":"interrupted","num_model_calls":1,"cost_usd":0.25}\n'
        '{"type":"sta',
        encoding="utf-8",
    )
    context = SimpleNamespace(n_input_tokens=None)
    adapter.populate_context_post_run(context)
    assert context.n_input_tokens is None
    assert context.cost_usd == 0.375
    assert context.metadata == {
        "cache_hit_rate": None, "num_model_calls": 3, "stop_reason": "interrupted",
    }
    adapter.logger.warning.assert_called_once()


# ─── ChatGPT-subscription leg ────────────────────────────────────────────────


def _access_token(minutes: float) -> str:
    exp = int((datetime.now(UTC) + timedelta(minutes=minutes)).timestamp())
    claims = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).rstrip(b"=").decode()
    return f"eyJhbGciOiJub25lIn0.{claims}.sig"


def _host_login(tmp_path, *, minutes=55.0, refresh_token="rt_host_secret"):
    login = tmp_path / "benchmark-login.json"
    token = _access_token(minutes)
    save_bundle(StoredBundle(access_token=token, refresh_token=refresh_token,
                             account_id="acct_bench", last_refresh=_now_iso()), login)
    return login, token


def _subscription_run(adapter, tmp_path, login, *, model="openai/gpt-6-luna"):
    """Drive the adapter's run() with Harbor's container calls recorded."""
    env = {"FLUID_CODEX_AUTH_JSON_PATH": str(login)}
    adapter._get_env = env.get
    adapter.model_name = model
    # No OPENAI_API_KEY anywhere: Harbor resolves no key for openai/.
    adapter.model_connection = SimpleNamespace(provider=None, api_key=None, env={})
    adapter.build_cli_flags = lambda: ""
    calls, uploads = [], []

    async def exec_as_agent(environment, command, env=None, **_):
        calls.append(("agent", command, dict(env or {})))
        return SimpleNamespace(stdout="setup noise\nFLUID_RUNTIME_ID 1001 1002 /home/agent\n")

    async def exec_as_root(environment, command, env=None, **_):
        calls.append(("root", command, dict(env or {})))

    class Environment:
        async def upload_file(self, source_path, target_path):
            source = Path(source_path)
            uploads.append({"source": source, "target": target_path,
                            "mode": source.stat().st_mode & 0o777,
                            "bundle": json.loads(source.read_text(encoding="utf-8"))})

    adapter.exec_as_agent = exec_as_agent
    adapter.exec_as_root = exec_as_root
    asyncio.run(adapter.run("solve the task", Environment(), SimpleNamespace()))
    return calls, uploads


def test_subscription_leg_runs_the_chatgpt_provider_without_any_key(adapter, tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    login, token = _host_login(tmp_path)
    calls, uploads = _subscription_run(adapter, tmp_path, login)

    run = calls[-1]
    assert run[0] == "agent"
    assert "--provider chatgpt " in run[1] and "--model gpt-6-luna " in run[1]
    # No key is required or forwarded; a key baked into the image is blanked.
    assert run[2] == {"OPENAI_API_KEY": ""}

    remote = "/home/agent/.config/fluid/codex_auth.json"
    [upload] = uploads
    assert upload["target"] == remote
    assert upload["mode"] == 0o600
    assert not upload["source"].exists()  # the local staging copy is gone
    # The container copy can never refresh, so can never rotate the login.
    assert upload["bundle"]["refresh_token"] == ""
    assert upload["bundle"]["access_token"] == token
    assert upload["bundle"]["account_id"] == "acct_bench"
    assert ("root", f"chown 1001:1002 {remote} && chmod 600 {remote}", {}) in calls

    # The token never travels in a command line, an env value or a log.
    recorded = json.dumps(calls) + repr(adapter.logger.mock_calls)
    assert token not in recorded and "rt_host_secret" not in recorded
    # The host login itself is untouched (no refresh was due).
    assert load_bundle(login).refresh_token == "rt_host_secret"


def test_install_requests_the_compared_agents_system_packages(adapter, tmp_path, monkeypatch):
    """Harbor 0.28's codex installer asks for curl, bash, nodejs, npm and
    ripgrep; claude-code's for curl, bash, nodejs, npm and procps. fluid asks
    for the union, so every agent starts from the same machine."""
    wheel = tmp_path / "fluid-0-py3-none-any.whl"
    wheel.write_bytes(b"")
    monkeypatch.setenv("FLUID_WHEEL", str(wheel))
    requested = []

    async def ensure_system_dependencies(environment, packages):
        requested.extend(packages)

    async def exec_as_agent(environment, command, env=None, **_):
        return SimpleNamespace(stdout="")

    class Environment:
        async def upload_file(self, source_path, target_path):
            return None

    adapter.ensure_system_dependencies = ensure_system_dependencies
    adapter.exec_as_agent = exec_as_agent
    asyncio.run(adapter.install(Environment()))
    codex = {"curl", "bash", "nodejs", "npm", "ripgrep"}
    claude_code = {"curl", "bash", "nodejs", "npm", "procps"}
    assert codex | claude_code <= set(requested)
    assert {"ca_certificates", "coreutils"} <= set(requested)  # fluid's own


def test_run_leaves_the_task_directory_untrusted(adapter, tmp_path, monkeypatch):
    """The container holds a provider credential; a task's project config
    could redirect the request that carries it."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    login, _token = _host_login(tmp_path)
    calls, _uploads = _subscription_run(adapter, tmp_path, login)
    command = calls[-1][1]
    assert "fluid run " in command
    assert "--trust-project" not in command


def test_reasoning_effort_kwarg_maps_to_fluid_run_effort(adapter):
    """Same kwarg name as Harbor's codex and claude-code agents."""
    cli_flag = sys.modules["harbor.agents.installed.base"].CliFlag
    [call] = [c for c in cli_flag.call_args_list if c.args[0] == "reasoning_effort"]
    assert call.kwargs["cli"] == "--effort"
    assert call.kwargs.get("default") is None  # unset sends nothing


def test_subscription_leg_needs_an_openai_model(adapter, tmp_path):
    login, _ = _host_login(tmp_path)
    with pytest.raises(ValueError, match="openai/<model>"):
        _subscription_run(adapter, tmp_path, login, model="anthropic/claude-haiku-4.5")
    env = {"FLUID_CODEX_AUTH_JSON_PATH": str(login)}
    with pytest.raises(ValueError, match="openai/<model>"):
        type(adapter).check_model_credentials(
            SimpleNamespace(provider="anthropic"), kwargs={}, env=env)
    type(adapter).check_model_credentials(SimpleNamespace(provider="openai"), kwargs={}, env=env)
    type(adapter).check_model_credentials(SimpleNamespace(provider="anthropic"), kwargs={}, env={})


def test_subscription_leg_refuses_a_login_too_short_for_a_trial(adapter, tmp_path, monkeypatch):
    """A host login whose refreshed token still cannot cover a trial fails
    before anything is uploaded, without echoing a token."""
    login, _ = _host_login(tmp_path, minutes=10)
    short = _access_token(30)

    async def refresh(refresh_token, **_):
        assert refresh_token == "rt_host_secret"
        return TokenBundle(access_token=short, refresh_token="rt_rotated", account_id="acct_bench")

    monkeypatch.setattr(codex_oauth, "refresh_tokens", refresh)
    with pytest.raises(RuntimeError, match="access_token_expiring") as error:
        _subscription_run(adapter, tmp_path, login)
    assert short not in str(error.value) and "rt_rotated" not in str(error.value)
    # The rotation itself is kept on the host, under the file lock.
    assert load_bundle(login).refresh_token == "rt_rotated"

    # With a lower bar the refreshed token is enough and the trial runs.
    monkeypatch.setenv("FLUID_CODEX_MIN_TOKEN_MINUTES", "20")
    _, uploads = _subscription_run(adapter, tmp_path, login)
    assert uploads[0]["bundle"]["access_token"] == short


def test_subscription_leg_refuses_an_access_only_host_file(adapter, tmp_path):
    login, token = _host_login(tmp_path, refresh_token="")
    with pytest.raises(RuntimeError, match="refresh_unavailable") as error:
        _subscription_run(adapter, tmp_path, login)
    assert token not in str(error.value)


@pytest.mark.parametrize("model, priced", [("gpt-6-luna", True), ("unpriced-test-model", False)])
def test_subscription_leg_reports_tokens_and_cost_or_none(adapter, tmp_path, monkeypatch, model, priced):
    """The real Responses client on an access-only login (what a container
    runs): the request goes to the Codex backend with the login's headers and
    the usage file carries the token counts. A priced model gets fluid's
    API-price estimate, flagged as from the table (never 0 for a
    subscription); a model no table prices has its cost absent, not zero."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    login = tmp_path / "container-login.json"
    token = _access_token(50)
    save_bundle(StoredBundle(access_token=token, refresh_token="", account_id="acct_bench"), login)
    seen = []
    completed = {"type": "response.completed", "response": {
        "id": "resp_1", "status": "completed", "output": [],
        "usage": {"input_tokens": 120, "output_tokens": 7,
                  "input_tokens_details": {"cached_tokens": 100}},
    }}
    text = {"type": "response.output_item.done", "item": {
        "id": "msg_1", "type": "message", "role": "assistant",
        "content": [{"type": "output_text", "text": "done"}],
    }}

    def handler(request):
        seen.append(request)
        body = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in (text, completed))
        return httpx.Response(200, content=body.encode(),
                              headers={"content-type": "text/event-stream"})

    provider = OpenAIResponsesClient(
        auth=CodexAuth(token_path=login), base_url=CODEX_RESPONSES_URL,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    rc, context, records = _run_metrics(
        adapter, tmp_path, monkeypatch, provider,
        args=("--provider", "chatgpt", "--model", model),
    )
    assert rc == 0
    [request] = seen
    assert str(request.url) == CODEX_RESPONSES_URL
    assert request.headers["authorization"] == f"Bearer {token}"
    assert request.headers["chatgpt-account-id"] == "acct_bench"
    assert context.n_input_tokens and context.n_output_tokens == 7
    assert context.n_cache_tokens == 100
    if priced:
        assert context.cost_usd > 0
        assert records[0]["cost_from_table"] is True
    else:
        assert context.cost_usd is None
        assert records[-1]["cost_usd"] is None
    assert token not in json.dumps(records)

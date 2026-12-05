"""M6 — CLI smoke tests (offline): one-shot ``run`` and the REPL permission path.

A scripted fake provider replays StreamChunks so the whole engine + CLI runs
with no network. The REPL's permission handler is driven with a scripted stdin
function (unit-level) rather than a pty.
"""

import asyncio
import io
import json
from collections.abc import AsyncIterator


from fluid.cli.__main__ import main, run_once
from fluid.cli.config import list_sessions, make_engine, make_store
from fluid.cli.repl import Repl
from fluid.config.loader import BUILTIN_DEFAULTS
from fluid.config.model import HarnessConfig
from fluid.events.model import ToolResult
from fluid.providers.base import ProviderCaps, ProviderRequest, StreamChunk
from fluid.store.base import MemoryStore
from fluid.tools.inproc import create_inproc_server, tool
from fluid.tools.registry import ToolRegistry


def _text(text: str) -> list[StreamChunk]:
    return [
        StreamChunk("message_start", {"usage": {"input_tokens": 10}}),
        StreamChunk("block_start", {"index": 0, "block_type": "text"}),
        StreamChunk("text_delta", {"index": 0, "text": text}),
        StreamChunk("block_stop", {"index": 0}),
        StreamChunk("usage", {"usage": {"output_tokens": 5}, "stop_reason": "end_turn"}),
        StreamChunk("message_stop", {}),
    ]


def _tool(tuid: str, name: str, args_json: str) -> list[StreamChunk]:
    return [
        StreamChunk("message_start", {"usage": {"input_tokens": 10}}),
        StreamChunk("block_start",
                    {"index": 0, "block_type": "tool_use", "tool_name": name, "tool_use_id": tuid}),
        StreamChunk("tool_args_delta", {"index": 0, "partial_json": args_json}),
        StreamChunk("block_stop", {"index": 0}),
        StreamChunk("usage", {"usage": {"output_tokens": 5}, "stop_reason": "tool_use"}),
        StreamChunk("message_stop", {}),
    ]


class ScriptedProvider:
    name = "anthropic"
    caps = ProviderCaps(explicit_cache_breakpoints=True, max_cache_breakpoints=4)

    def __init__(self, scripts: list[list[StreamChunk]]) -> None:
        self.scripts = scripts
        self.calls = 0

    async def stream(self, request: ProviderRequest) -> AsyncIterator[StreamChunk]:
        script = self.scripts[min(self.calls, len(self.scripts) - 1)]
        self.calls += 1
        for chunk in script:
            yield chunk


def _config() -> HarnessConfig:
    return HarnessConfig.from_dict(BUILTIN_DEFAULTS)


def test_run_once_streams_text_and_returns_zero() -> None:
    out = io.StringIO()
    store = MemoryStore()
    provider = ScriptedProvider([_text("hello from fluid")])

    rc = asyncio.run(run_once(_config(), store, "hi", provider=provider, out=out))
    assert rc == 0
    assert "hello from fluid" in out.getvalue()
    assert "[done]" in out.getvalue()


def test_run_once_persists_session(tmp_path) -> None:
    store = make_store(tmp_path)
    provider = ScriptedProvider([_text("persisted reply")])
    rc = asyncio.run(run_once(_config(), store, "hi", provider=provider, out=io.StringIO()))
    assert rc == 0
    sessions = list_sessions(tmp_path)
    assert len(sessions) == 1
    assert sessions[0]["nodes"] >= 2  # user node + assistant node


def _weather_registry() -> ToolRegistry:
    @tool("touch", "Touch marker", {"type": "object", "properties": {}}, risk="write")
    async def touch(args: dict) -> dict:
        return {"content": [{"type": "text", "text": "touched"}]}

    registry = ToolRegistry()
    registry.register_inproc(create_inproc_server("m", [touch]))
    return registry


def test_repl_permission_allow_path() -> None:
    """The REPL's scripted-stdin permission handler allows a write tool."""
    out = io.StringIO()
    store = MemoryStore()
    provider = ScriptedProvider([_tool("t1", "mcp__m__touch", "{}"), _text("done")])
    config = _config()  # default approval_policy on_write → the write tool asks

    async def scenario() -> None:
        meta = await store.create_session()
        engine = make_engine(
            config, store, provider=provider, session_id=meta.session_id,
            registry=_weather_registry(),
        )
        repl = Repl(engine, meta.session_id, input_fn=lambda prompt: "y", out=out)
        await repl.run_turn("please touch")
        await engine.aclose()

    asyncio.run(scenario())
    text = out.getvalue()
    assert "touched" in text  # allowed → tool ran
    assert "[done]" in text


def test_repl_permission_deny_path() -> None:
    out = io.StringIO()
    store = MemoryStore()
    provider = ScriptedProvider([_tool("t1", "mcp__m__touch", "{}"), _text("done")])

    async def scenario() -> None:
        meta = await store.create_session()
        engine = make_engine(
            _config(), store, provider=provider, session_id=meta.session_id,
            registry=_weather_registry(),
        )
        # scripted stdin answers "n" → deny
        repl = Repl(engine, meta.session_id, input_fn=lambda prompt: "n", out=out)
        await repl.run_turn("please touch")
        result = next(e for e in engine.bus.log(meta.session_id) if isinstance(e, ToolResult))
        assert result.is_error
        assert "permission denied" in result.output
        await engine.aclose()

    asyncio.run(scenario())


def test_import_settings_cli_previews_then_applies_selected_item(tmp_path, capsys) -> None:
    source = tmp_path / "source home"
    destination = tmp_path / "destination home"
    instruction = source / ".claude" / "CLAUDE.md"
    instruction.parent.mkdir(parents=True)
    instruction.write_text("imported guidance", encoding="utf-8")

    assert main([
        "import-settings",
        "--source", "claude",
        "--source-home", str(source),
        "--destination-home", str(destination),
    ]) == 0
    preview = json.loads(capsys.readouterr().out)
    item = next(entry for entry in preview["items"] if entry["kind"] == "global_instruction")
    assert item["status"] == "ready"
    assert not (destination / ".fluid" / "AGENTS.md").exists()

    assert main([
        "import-settings",
        "--source", "claude",
        "--source-home", str(source),
        "--destination-home", str(destination),
        "--select", item["id"],
        "--apply",
    ]) == 0
    result = json.loads(capsys.readouterr().out)
    outcome = next(entry for entry in result["items"] if entry["id"] == item["id"])
    assert outcome["status"] == "imported"
    assert (destination / ".fluid" / "AGENTS.md").read_text() == "imported guidance"


def test_run_responder_denies_without_a_tty(monkeypatch) -> None:
    from fluid.cli.repl import auto_deny, tty_permission_responder

    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert tty_permission_responder() is auto_deny


async def test_ask_permission_maps_answers() -> None:
    from fluid.cli.repl import ask_permission
    from fluid.events.model import PermissionRequest

    event = PermissionRequest(session_id="s", request_id="r", tool_use_id="t",
                              name="Bash", input={}, risk="write")
    async def answer(text):
        async def _read(_prompt): return text
        return await ask_permission(event, _read)
    assert await answer("y") == "allow"
    assert await answer("a") == "allow_always"
    assert await answer("") == "deny"


def test_model_override_beats_provider_model_line(tmp_path) -> None:
    from fluid.config.loader import load_config

    (tmp_path / ".fluid").mkdir()
    (tmp_path / ".fluid" / "config.toml").write_text(
        '[providers.openrouter]\nkind = "openrouter"\nmodel = "a/b"\n', encoding="utf-8"
    )
    base = load_config(cwd=tmp_path, include_user=False, include_system=False,
                       project_trusted=True)
    assert base.model_for("openrouter") == "a/b"
    cli = load_config(cwd=tmp_path, include_user=False, include_system=False,
                      overrides={"model_override": "x/y"}, project_trusted=True)
    assert cli.model_for("openrouter") == "x/y"
    env = load_config(cwd=tmp_path, include_user=False, include_system=False,
                      env={"FLUID_MODEL": "p/q"}, project_trusted=True)
    assert env.model_for("openrouter") == "p/q"

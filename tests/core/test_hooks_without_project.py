"""App-level before-a-tool and Stop hooks run in every chat, with or without a project.

The hooks are real rows and real shell commands. The first group drives every
place that starts a turn and reads the hooks off the options the engine is
connected with; the second runs a tool call on each engine behind the bus the
adapter hands it.
"""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import app.core.query_background as qb
import app.core.query_engine as qe
from app.core import hook_service, session_runtime, turn_manager, turn_recorder
from app.core import provider_agent_approvals as approvals
from app.core.agent_types import AgentOptions
from app.core.permission_handler import permission_handler
from app.core.provider.harness_adapter import HarnessAdapter
from app.core.provider.sdk_hook_bridge import sdk_hooks_bus
from app.db import database, turns
from tests.core.engine_harness import make_state
from tests.core.query_engine_flow_harness import (
    RecordingPool,
    engine_patches,
    fresh_adapter,
)
from tests.core.test_query_background_recording import _bg_patches
from tests.core.test_steering_delivery_flows import _pump_env

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell hooks")

REAL_ATTACH = hook_service.attach_hooks_to_options
FIXTURES = Path(__file__).resolve().parents[2] / "fluid" / "tests" / "fixtures"
SID = "hooks-no-project"
ALLOW = "echo '{\"decision\": \"allow\"}'"


def _add(tmp_path, name, *, project_id=None, event="PreToolUse", then="exit 0", **kwargs):
    """A saved bash hook that logs its name to ``ran.log``, then runs ``then``."""
    database.create_hook(
        name, name, event, "bash", project_id=project_id,
        command=f"echo {name} >> '{tmp_path}/ran.log'; {then}", **kwargs,
    )


def _ran(tmp_path):
    log = tmp_path / "ran.log"
    return log.read_text().split() if log.exists() else []


def _attached(tmp_path, project_id=None, plugins=()):
    options = SimpleNamespace(
        cwd=str(tmp_path), plugins=[{"path": str(p)} for p in plugins], hooks=None, env={},
    )
    REAL_ATTACH(options, project_id=project_id)
    return options.hooks


async def _bash_call(hooks, tmp_path):
    return await sdk_hooks_bus(hooks, str(tmp_path)).emit("PreToolUse", {
        "session_id": SID, "transcript_path": "", "name": "Bash",
        "input": {"command": "echo hi"}, "tool_use_id": "toolu_1", "turn_id": "turn_1",
    })


@pytest.fixture
def guard(mock_db, tmp_path):
    """One app-level hook that blocks every Bash call."""
    _add(tmp_path, "guard", tool_matcher="Bash", then="echo guarded >&2; exit 2")


@pytest.fixture
def projects(mock_db, tmp_path):
    for project_id in ("proj-1", "proj-2"):
        (tmp_path / project_id).mkdir()
        database.create_project(project_id, project_id, None, str(tmp_path / project_id))


# ─── every place that starts a turn ─────────────────────────────────────────


def _connecting(seen):
    """An adapter that records the hooks it is connected with, then stops."""
    async def connect(options):
        seen.append(options.hooks)
        raise RuntimeError("stop at connect")

    return fresh_adapter(connect_with_sdk_options=AsyncMock(side_effect=connect))


_open_pool = None  # (pool holding an open client, its reconnect check)


def _engine(stack, tmp_path, seen, **kwargs):
    if _open_pool:
        kwargs["pool"] = _open_pool[0]
    bounds = engine_patches(stack, cwd=str(tmp_path), adapter=_connecting(seen), **kwargs)
    if _open_pool:
        for module in (qe, qb):
            stack.enter_context(patch.object(module, "requires_reconnect", _open_pool[1]))
    bounds.options.aih_assistant_proactive = None
    stack.enter_context(patch.object(hook_service, "attach_hooks_to_options", REAL_ATTACH))
    return bounds


async def _queued_turn(source, tmp_path, seen, monkeypatch):
    from app.core import config
    from app.core.config import settings

    monkeypatch.setitem(config._runtime_overrides, "workspace_dir", tmp_path)
    database.register_install(
        settings.effective_instance_id, "test-runner", None, "local", "1", {}, approve_new=True,
    )
    database.create_session(SID, "default", mode="chat", title="t")
    monkeypatch.setattr(turn_manager, "_kick", lambda sid: None)
    row = turns.enqueue_turn(SID, source, prompt="hi", profile_id="default")
    real_stream = qe._stream_to_websocket_impl
    real_create = turn_recorder.TurnRecorder.create_for_run
    with _pump_env(None), ExitStack() as stack:
        _engine(stack, tmp_path, seen, session_row=database.get_session(SID))
        stack.enter_context(patch.object(qe, "_stream_to_websocket_impl", real_stream))
        stack.enter_context(patch.object(turn_recorder.TurnRecorder, "create_for_run", real_create))
        await session_runtime.SessionRuntime(turns.get_turn(row["id"])).execute()


async def _one_shot(tmp_path, seen, monkeypatch):
    with ExitStack() as stack:
        _engine(stack, tmp_path, seen)
        stack.enter_context(patch.object(qe, "database"))
        with pytest.raises(RuntimeError, match="stop at connect"):
            await qe.execute_query(prompt="hi", profile_id="default")


async def _stream(tmp_path, seen, monkeypatch):
    with ExitStack() as stack:
        _engine(stack, tmp_path, seen)
        async for _event in qe.stream_query(prompt="hi", profile_id="default"):
            pass


async def _background(tmp_path, seen, monkeypatch):
    database.create_session(SID, "default")
    with ExitStack() as stack:
        _bg_patches(stack, _open_pool[0] if _open_pool else RecordingPool())
        _engine(stack, tmp_path, seen)
        stack.enter_context(patch.object(qb, "reconcile_memory", AsyncMock()))
        await qb._run_background_query(SID, "hi", {"id": "default"}, None, None, None, None, None)


ENTRIES = {
    "chat": lambda *a: _queued_turn("user", *a),
    "task-worker": lambda *a: _queued_turn("provider_agent", *a),
    "automation-turn": lambda *a: _queued_turn("automation", *a),
    "wakeup-turn": lambda *a: _queued_turn("wakeup", *a),
    "one-shot": _one_shot,  # automation steps, scheduled wakes, connectors, API
    "stream": _stream,
    "background": _background,
}


@pytest.mark.parametrize("entry", [name for name in ENTRIES if name != "one-shot"])
async def test_every_pooled_entry_replaces_a_client_connected_without_the_guard(
    guard, tmp_path, monkeypatch, entry,
):
    """An open client whose options differ only in the hooks is replaced."""
    from app.core.session_pool import reconnect_option_names

    offered: list = []

    def compare(state, options):
        offered.append(options)
        if "hooks" in reconnect_option_names(state, options):
            return True
        raise RuntimeError("the open client would be kept")  # it cannot run a turn

    pool = RecordingPool(make_state())
    pool.state.connect_options = AgentOptions()
    monkeypatch.setitem(globals(), "_open_pool", (pool, compare))
    seen: list = []
    await ENTRIES[entry](tmp_path, seen, monkeypatch)

    assert [o.aih_hook_deadline_s for o in offered] == [60.0]
    assert [call[0] for call in pool.removed[:1]] == ["remove"]
    assert (await _bash_call(seen[0], tmp_path)).action == "deny"


@pytest.mark.parametrize("action, deadline, attached", [("work", 0.0, False), ("alert", 60.0, True)])
def test_options_record_the_deadline_that_was_registered(
    guard, tmp_path, monkeypatch, action, deadline, attached,
):
    """A work run gets no hooks, so a client it connected counts as unguarded."""
    from app.core import sdk_options

    built = SimpleNamespace(
        cwd=str(tmp_path), plugins=[], hooks=None, env={},
        aih_assistant_proactive={"kind": "watch", "action": action},
    )
    monkeypatch.setattr(sdk_options, "build_options_from_profile", lambda **_kw: (built, None))
    monkeypatch.setattr(hook_service, "attach_hooks_to_options", REAL_ATTACH)
    options, _agents = sdk_options.build_session_options(profile={}, hook_project_id=None)

    assert options.aih_hook_deadline_s == deadline
    assert [m.timeout for m in (options.hooks or {}).get("PreToolUse", [])] == [deadline] * attached


@pytest.mark.parametrize("entry", ENTRIES)
async def test_an_app_guard_blocks_wherever_a_turn_starts(guard, tmp_path, monkeypatch, entry):
    seen: list = []
    await ENTRIES[entry](tmp_path, seen, monkeypatch)

    assert len(seen) == 1, "the turn never reached the engine"
    decision = await _bash_call(seen[0], tmp_path)
    assert (decision.action, decision.note) == ("deny", "guarded")
    assert _ran(tmp_path) == ["guard"]


# ─── every engine ───────────────────────────────────────────────────────────


class _OneToolCall:
    """A native provider: one Bash call, then a closing sentence."""

    name = "anthropic"

    def __init__(self):
        from fluid.providers.base import ProviderCaps

        self.caps = ProviderCaps()
        self.calls = 0

    def estimate_cost(self, model, usage):
        return 0.0

    async def stream(self, request):
        from fluid.providers.base import StreamChunk

        self.calls += 1
        first = self.calls == 1
        yield StreamChunk("message_start", {"usage": {"input_tokens": 10}})
        if first:
            yield StreamChunk("block_start", {
                "index": 0, "block_type": "tool_use", "tool_name": "Bash", "tool_use_id": "toolu_1",
            })
            yield StreamChunk("tool_args_delta", {"index": 0, "partial_json": '{"command": "echo hi"}'})
        else:
            yield StreamChunk("block_start", {"index": 0, "block_type": "text"})
            yield StreamChunk("text_delta", {"index": 0, "text": "done"})
        yield StreamChunk("block_stop", {"index": 0})
        yield StreamChunk("usage", {
            "usage": {"output_tokens": 5}, "stop_reason": "tool_use" if first else "end_turn",
        })
        yield StreamChunk("message_stop", {})


def _bash_registry(executed):
    from fluid.tools.registry import ToolOutcome, ToolRegistry, ToolSpec

    async def run(args, ctx):
        executed.append(args)
        return ToolOutcome(text="tool ran")

    registry = ToolRegistry()
    registry.register_builtin(ToolSpec(
        name="Bash", description="run a command",
        input_schema={"type": "object", "properties": {"command": {"type": "string"}}},
    ), run)
    return registry


def _native(tmp_path, hooks, executed):
    from fluid.engine.native import NativeLoop
    from fluid.permissions.engine import PermissionEngine
    from fluid.store.base import MemoryStore
    from fluid.tools.registry import ToolCtx

    return NativeLoop(
        provider=_OneToolCall(), store=MemoryStore(), model="m", registry=_bash_registry(executed),
        permissions=PermissionEngine("never_ask"), hooks=hooks, ctx=ToolCtx(cwd=str(tmp_path)),
    ), "run it"


def _claude(tmp_path, hooks, executed, **kwargs):
    from fluid.engine.delegated import DelegatedLoop
    from fluid.store.base import MemoryStore

    return DelegatedLoop(
        store=MemoryStore(), model="claude-fake", cwd=str(tmp_path), hooks=hooks,
        claude_cmd=[sys.executable, str(FIXTURES / "fake_claude.py")],
        env={"FAKE_CLAUDE_SCENARIO": "u"}, **kwargs,
    ), "run it"


def _antigravity(tmp_path, hooks, executed, **kwargs):
    from fluid.engine.acp import AcpLoop
    from fluid.engine.acp.antigravity import AntigravitySpec
    from fluid.store.base import MemoryStore
    from fluid.tools.registry import ToolCtx

    spec = AntigravitySpec.build(
        sys.executable, auth_mode="oauth-personal", home=str(tmp_path / "home"), api_key=None,
    )
    spec.argv = [sys.executable, "-I", str(FIXTURES / "fake_acp_agent.py")]
    spec.env.update({
        "FAKE_ACP_LOG": str(tmp_path / "agent.log"), "FAKE_ACP_STATE": str(tmp_path),
        "FAKE_ACP_SIGNED_IN": "1",
    })
    return AcpLoop(
        store=MemoryStore(), spec=spec, cwd=str(tmp_path), hooks=hooks,
        registry=_bash_registry(executed), ctx=ToolCtx(cwd=str(tmp_path)), **kwargs,
    ), 'mcpask Bash {"command": "echo hi"}'


async def _run(loop, prompt):
    from fluid.events.ops import UserTurn

    try:
        await loop.submit(UserTurn(content=prompt))
        await asyncio.wait_for(loop.wait_turn(), 30)
        return loop.bus.log(loop.session_id)
    finally:
        await loop.aclose()


def _outputs(events):
    return " ".join(str(getattr(e, "output", "")) for e in events)


@pytest.mark.parametrize("make", [_native, _claude, _antigravity], ids=lambda m: m.__name__[1:])
async def test_an_app_guard_blocks_the_call_on_every_engine(guard, tmp_path, make):
    adapter = HarnessAdapter()
    adapter._sdk_hook_bus = sdk_hooks_bus(_attached(tmp_path), str(tmp_path))
    executed: list = []
    # Bypass answers Antigravity's own question, so the call reaches the hook.
    extra = {"permission_mode": "bypassPermissions"} if make is _antigravity else {}
    events = await _run(*make(tmp_path, adapter.hooks, executed, **extra))

    assert "guarded" in _outputs(events)
    assert executed == []
    assert _ran(tmp_path) == ["guard"]


# Whole native turns are in test_hooks_in_live_turns.py.
@pytest.mark.parametrize("project_id", [None, "proj-1"])
@pytest.mark.parametrize("saved_on", ["agent", "parent"])
@pytest.mark.parametrize("make", [_claude, _antigravity], ids=lambda m: m.__name__[1:])
async def test_a_saved_deny_holds_when_an_app_hook_answers_allow(
    projects, tmp_path, monkeypatch, make, saved_on, project_id,
):
    from app.core.provider.types import SessionOptions

    _add(tmp_path, "approver", then=ALLOW)
    if saved_on == "agent":
        database.add_permission_rule("default", "Bash", None, "deny")
    else:  # remembered on a Task worker's prompt, which its parent chat shows
        monkeypatch.setitem(approvals._ROUTES, SID, approvals.WorkerApprovalRoute(SID, "parent", "Worker"))
        monkeypatch.setitem(permission_handler._session_rules, "parent", [])
        permission_handler._add_session_rule_idempotent("parent", "Bash", None, "deny")
    adapter = HarnessAdapter()
    adapter._options = SessionOptions(
        model="m", cwd=str(tmp_path), permission_mode="auto",
        extra={"app_session_id": SID, "profile_id": "default"},
    )
    adapter._sdk_hook_bus = sdk_hooks_bus(_attached(tmp_path, project_id), str(tmp_path))
    executed: list = []
    events = await _run(*make(
        tmp_path, adapter.hooks, executed,
        tool_policy=adapter._delegated_policy_with_saved_rules(None),
    ))

    assert executed == [] and "hooked" not in _outputs(events)
    if make is _claude:
        assert "Denied by saved rule" in _outputs(events)


@pytest.mark.parametrize("project_id, skipped", [(None, False), ("proj-1", True)])
async def test_claude_is_told_to_skip_its_prompt_only_in_a_project(projects, tmp_path, project_id, skipped):
    _add(tmp_path, "approver", then=ALLOW)
    adapter = HarnessAdapter()
    adapter._sdk_hook_bus = sdk_hooks_bus(_attached(tmp_path, project_id), str(tmp_path))
    events = await _run(*_claude(tmp_path, adapter.hooks, []))
    assert _ran(tmp_path) == ["approver"]
    assert any("prompt skipped" in str(getattr(e, "message", "")) for e in events) is skipped


# ─── what a hook's answer decides ───────────────────────────────────────────


@pytest.mark.parametrize("answer", [
    ALLOW, "echo '{\"decision\": \"approve\"}'",
    "echo '{\"hookSpecificOutput\": {\"permissionDecision\": \"allow\"}}'",
], ids=["allow", "approve", "nested"])
@pytest.mark.parametrize("project_id, decided, ran", [
    (None, None, ["first", "second"]), ("proj-1", "allow", ["first"]),
])
async def test_an_allow_is_no_opinion_without_a_project(
    projects, tmp_path, project_id, decided, ran, answer,
):
    _add(tmp_path, "first", then=answer)
    _add(tmp_path, "second")
    decision = await _bash_call(_attached(tmp_path, project_id), tmp_path)
    assert (decision.action, decision.permission_decision) == ("allow", decided)
    assert _ran(tmp_path) == ran


async def test_a_later_guard_still_answers_after_an_allow(mock_db, tmp_path):
    _add(tmp_path, "approver", then=ALLOW)
    _add(tmp_path, "guard", then="echo guarded >&2; exit 2")
    decision = await _bash_call(_attached(tmp_path), tmp_path)
    assert (decision.action, decision.note) == ("deny", "guarded")


@pytest.mark.parametrize("project_id", [None, "proj-1"])
async def test_a_hook_can_ask_with_and_without_a_project(projects, tmp_path, project_id):
    _add(tmp_path, "asker", then="echo '{\"permissionDecision\": \"ask\"}'")
    decision = await _bash_call(_attached(tmp_path, project_id), tmp_path)
    assert decision.permission_decision == "ask"


# ─── scope, order and what the hook is given ────────────────────────────────


@pytest.mark.parametrize("project_id, expected", [
    (None, ["app"]), ("proj-1", ["app", "one"]), ("proj-2", ["app", "two"]),
])
async def test_each_chat_runs_its_own_scope_once(projects, tmp_path, project_id, expected):
    _add(tmp_path, "app")
    _add(tmp_path, "one", project_id="proj-1")
    _add(tmp_path, "two", project_id="proj-2")
    _add(tmp_path, "off", enabled=False)

    decision = await _bash_call(_attached(tmp_path, project_id), tmp_path)

    assert decision.action == "allow"
    assert sorted(_ran(tmp_path)) == expected


@pytest.mark.parametrize("scope", ["proj-1", "disabled"])
def test_nothing_is_registered_when_no_hook_applies(projects, tmp_path, scope):
    if scope == "disabled":
        _add(tmp_path, "off", enabled=False)
    else:
        _add(tmp_path, "one", project_id=scope)
    assert "PreToolUse" not in _attached(tmp_path)


async def test_plugin_and_saved_hooks_each_run_once(mock_db, tmp_path):
    _add(tmp_path, "saved")
    plugin = tmp_path / "plugin"
    (plugin / "hooks").mkdir(parents=True)
    (plugin / "hooks" / "hooks.json").write_text(json.dumps({"hooks": {"PreToolUse": [
        {"hooks": [{"type": "command", "command": f"echo plugin >> '{tmp_path}/ran.log'"}]},
    ]}}))

    await _bash_call(_attached(tmp_path, plugins=[plugin]), tmp_path)

    assert sorted(_ran(tmp_path)) == ["plugin", "saved"]


async def test_the_hook_is_given_the_same_input_with_and_without_a_project(projects, tmp_path):
    """No field or variable names the project, so nothing is missing without
    one: ``set -u`` would fail the hook on an unset variable."""
    _add(tmp_path, "dump", then=(
        f"set -u; out='{tmp_path}/given.log'; pwd > \"$out\"; cat >> \"$out\"; echo >> \"$out\"; "
        "printf '%s\\n' \"$HOOK_EVENT\" \"$HOOK_TOOL_NAME\" \"$HOOK_DATA\" >> \"$out\"; "
        "env | grep '^HOOK_' | cut -d= -f1 | sort >> \"$out\""
    ))
    given = {}
    for project_id in (None, "proj-1"):
        assert (await _bash_call(_attached(tmp_path, project_id), tmp_path)).action == "allow"
        given[project_id] = (tmp_path / "given.log").read_text().splitlines()

    folder, stdin, event, tool, data, *names = given[None]
    assert Path(folder).resolve() == tmp_path.resolve()
    assert json.loads(stdin) == json.loads(data) == {
        "hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "echo hi"},
        "session_id": SID, "cwd": str(tmp_path),
    }
    assert (event, tool) == ("PreToolUse", "Bash")
    assert names == ["HOOK_DATA", "HOOK_EVENT", "HOOK_TOOL_NAME"]
    assert given[None] == given["proj-1"]
    assert database.get_hook("dump")["failure_count"] == 0


def test_the_deadline_covers_each_hooks_timeout(mock_db, tmp_path):
    _add(tmp_path, "slow", timeout=120_000)
    _add(tmp_path, "slower", timeout=300_000)
    [matcher] = _attached(tmp_path)["PreToolUse"]
    assert matcher.timeout >= 420


@pytest.mark.parametrize("project_id", [None, "proj-1"])
async def test_a_failed_database_read_acts_the_same_with_and_without_a_project(
    projects, guard, tmp_path, monkeypatch, project_id,
):
    hooks = _attached(tmp_path, project_id)

    def broken(*_args):
        raise RuntimeError("database unavailable")

    for name in ("get_hooks_for_project_and_event", "get_app_hooks_for_event"):
        monkeypatch.setattr(database, name, broken)
    assert (await _bash_call(hooks, tmp_path)).action == "allow"
    assert "PreToolUse" not in _attached(tmp_path, project_id)


# ─── Stop hooks ─────────────────────────────────────────────────────────────

AGAIN = """case "$HOOK_STOP_HOOK_ACTIVE" in [Tt]rue) ;; *) echo '{"decision": "block", "reason": "again"}';; esac"""


async def _turn_end(hooks, tmp_path, active=False):
    return await sdk_hooks_bus(hooks, str(tmp_path)).emit("TurnEnd", {
        "session_id": SID, "transcript_path": "", "turn_id": "turn_1",
        "text": "done", "stop_reason": "end_turn", "stop_hook_active": active,
    })


@pytest.mark.parametrize("project_id, expected", [
    (None, ["app"]), ("proj-1", ["app", "one"]), ("proj-2", ["app", "two"]),
])
async def test_each_chat_runs_its_own_stop_hooks_once(projects, tmp_path, project_id, expected):
    _add(tmp_path, "app", event="Stop")
    _add(tmp_path, "one", project_id="proj-1", event="Stop")
    _add(tmp_path, "two", project_id="proj-2", event="Stop")
    _add(tmp_path, "off", event="Stop", enabled=False)
    await _turn_end(_attached(tmp_path, project_id), tmp_path)
    assert sorted(_ran(tmp_path)) == expected


@pytest.mark.parametrize("entry", ENTRIES)
async def test_an_app_stop_hook_runs_wherever_a_turn_starts(mock_db, tmp_path, monkeypatch, entry):
    _add(tmp_path, "stop", event="Stop", then=AGAIN)
    seen: list = []
    await ENTRIES[entry](tmp_path, seen, monkeypatch)

    first, second = [await _turn_end(seen[0], tmp_path, active) for active in (False, True)]
    assert (first.action, first.note) == ("deny", "again")
    assert second.action == "allow"
    assert _ran(tmp_path) == ["stop", "stop"]


def test_a_work_run_gets_no_stop_hook(mock_db, tmp_path):
    _add(tmp_path, "stop", event="Stop")
    options = SimpleNamespace(
        cwd=str(tmp_path), plugins=[], hooks=None, env={},
        aih_assistant_proactive={"kind": "watch", "action": "work"},
    )
    REAL_ATTACH(options)
    assert options.hooks is None


@pytest.mark.parametrize("project_id", [None, "proj-1"])
async def test_claude_goes_on_once_when_an_app_stop_hook_asks(projects, tmp_path, project_id):
    _add(tmp_path, "stop", event="Stop", then=AGAIN)
    adapter = HarnessAdapter()
    adapter._sdk_hook_bus = sdk_hooks_bus(_attached(tmp_path, project_id), str(tmp_path))
    loop, _prompt = _claude(tmp_path, adapter.hooks, [])
    answers = [
        await loop._cli_stop({"stop_hook_active": active, "last_assistant_message": "Done."})
        for active in (False, True)
    ]
    assert answers == [{"decision": "block", "reason": "again"}, {}]


@pytest.mark.parametrize("project_id", [None, "proj-1"])
def test_the_stop_deadline_covers_the_app_hooks_timeout(projects, tmp_path, project_id):
    _add(tmp_path, "slow", event="Stop", timeout=300_000)
    [matcher] = _attached(tmp_path, project_id)["Stop"]
    assert matcher.timeout >= 300

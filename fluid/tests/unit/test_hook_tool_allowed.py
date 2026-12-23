"""HookBus.tool_allowed — one signal for every allowed tool call.

Each gate that dispatches a registry tool (the native loop, the code-mode
bridge, the delegated leg's bundled bridge) reports the call to
``on_tool_allowed`` observers once it is allowed and before it runs, whatever
allowed it: a PreToolUse ``allow``, a rule or mode, a remembered "allow
always", or a prompt answer. A denied or unanswered call is never reported.
"""

import asyncio

import pytest

from fluid.codemode.bridge import HostBridge
from fluid.engine.native import NativeLoop
from fluid.events import PermissionRequest, RespondPermission, ToolResult, UserTurn
from fluid.hooks.bus import PRE_TOOL_USE, HookBus, HookDecision
from fluid.permissions.engine import PermissionEngine
from fluid.permissions.rules import Rule
from fluid.store.base import MemoryStore
from fluid.tools.inproc import create_inproc_server, tool
from fluid.tools.mcp.bundled_server import _answer
from fluid.tools.registry import ToolCtx, ToolRegistry
from tests.unit.test_tool_loop import ScriptedProvider, _first_event, _text, _tool

TOOL = "mcp__m__touch"


def _recording_bus(*, hook: HookDecision | None = None):
    """A bus whose observer records each report, and a touch tool that
    records how many reports had landed when it ran."""
    bus = HookBus()
    seen: list[dict] = []
    ran: list[int] = []

    async def observe(payload: dict) -> None:
        seen.append(payload)

    bus.on_tool_allowed(observe)
    if hook is not None:
        async def decide(_event: str, _payload: dict) -> HookDecision:
            return hook
        bus.on(PRE_TOOL_USE, decide)

    @tool("touch", "Touch a marker", {"type": "object", "properties": {"n": {"type": "integer"}}},
          risk="write")
    async def touch(args: dict) -> dict:
        ran.append(len(seen))
        return {"content": [{"type": "text", "text": "touched"}]}

    registry = ToolRegistry()
    registry.register_inproc(create_inproc_server("m", [touch]))
    return bus, registry, seen, ran


async def _native_turn(bus, registry, permissions, *, answer: str | None = None):
    provider = ScriptedProvider([_tool("t1", TOOL, '{"n": 1}'), _text("done")])
    store = MemoryStore()
    sid = (await store.create_session()).session_id
    loop = NativeLoop(
        provider=provider, store=store, model="claude-sonnet-5", session_id=sid,
        registry=registry, hooks=bus, permissions=permissions,
    )
    holder, got, watcher = await _first_event(loop, sid, PermissionRequest)
    await loop.submit(UserTurn(content="go"))
    if answer is not None:
        await asyncio.wait_for(got.wait(), timeout=5)
        await loop.submit(RespondPermission(request_id=holder["e"].request_id, decision=answer))
    await asyncio.wait_for(loop.wait_turn(), timeout=10)
    watcher.cancel()
    events = loop.bus.log(sid)
    prompted = any(isinstance(e, PermissionRequest) for e in events)
    return sid, prompted, next(e for e in events if isinstance(e, ToolResult))


# ─── the bus ────────────────────────────────────────────────────────────────


async def test_observers_all_run_and_a_raising_one_is_skipped() -> None:
    bus = HookBus()
    seen: list[str] = []

    async def broken(payload: dict) -> None:
        raise RuntimeError("boom")

    async def fine(payload: dict) -> None:
        payload["name"] = "mutated"  # a copy: the next observer is unaffected
        seen.append("fine")

    async def last(payload: dict) -> None:
        seen.append(payload["name"])

    for callback in (broken, fine, last):
        bus.on_tool_allowed(callback)
    await bus.tool_allowed({"name": "Read", "input": {}})
    assert seen == ["fine", "Read"]


# ─── native loop ────────────────────────────────────────────────────────────


async def test_native_hook_allow_is_reported_before_the_tool_runs() -> None:
    """A PreToolUse allow skips the prompt; the call is still reported."""
    bus, registry, seen, ran = _recording_bus(hook=HookDecision(permission_decision="allow"))
    sid, prompted, result = await _native_turn(bus, registry, PermissionEngine("always_ask"))
    assert not prompted and not result.is_error
    assert seen == [{"session_id": sid, "name": TOOL, "input": {"n": 1}, "tool_use_id": "t1"}]
    assert ran == [1]  # the report landed before the tool ran


@pytest.mark.parametrize("answer,reported", [
    ("allow", 1), ("allow_always", 1), ("deny", 0),
])
async def test_native_prompt_answer_decides_the_report(answer, reported) -> None:
    bus, registry, seen, ran = _recording_bus()
    _sid, prompted, result = await _native_turn(
        bus, registry, PermissionEngine("on_write"), answer=answer,
    )
    assert prompted
    assert len(seen) == reported
    assert ran == ([1] if reported else [])
    assert result.is_error is (not reported)


async def test_native_rule_and_hook_denials_are_not_reported() -> None:
    bus, registry, seen, ran = _recording_bus()
    await _native_turn(
        bus, registry, PermissionEngine("never_ask", rules=[Rule(tool=TOOL, decision="deny")]),
    )
    bus2, registry2, seen2, ran2 = _recording_bus(
        hook=HookDecision(action="deny", note="no"),
    )
    await _native_turn(bus2, registry2, PermissionEngine("never_ask"))
    assert seen == seen2 == [] and ran == ran2 == []


async def test_native_hook_allow_never_overrides_a_deny_rule() -> None:
    """A hook's allow answers the prompt; a configured deny still wins."""
    bus, registry, seen, ran = _recording_bus(hook=HookDecision(permission_decision="allow"))
    deny = PermissionEngine("never_ask", rules=[Rule(tool=TOOL, decision="deny")])
    _sid, prompted, result = await _native_turn(bus, registry, deny)
    assert not prompted and result.is_error
    assert "permission denied by a configured rule" in result.output
    assert seen == [] and ran == []


# ─── code-mode bridge ───────────────────────────────────────────────────────


async def test_code_mode_bridge_reports_allowed_calls_only() -> None:
    bus, registry, seen, ran = _recording_bus(hook=HookDecision(permission_decision="allow"))
    ctx = ToolCtx(session_id="ses_cm")
    bridge = HostBridge(registry, PermissionEngine("always_ask"), hooks=bus, ctx=ctx)
    reply = await bridge.on_host_call(TOOL, {"n": 2}, tool_use_id="tu")
    assert not reply.denied
    assert seen == [{"session_id": "ses_cm", "name": TOOL, "input": {"n": 2}, "tool_use_id": "tu"}]
    assert ran == [1]

    # No hook allow and nobody to ask: denied, and nothing is reported.
    bus, registry, seen, ran = _recording_bus()
    bridge = HostBridge(registry, PermissionEngine("always_ask"), hooks=bus, ctx=ctx)
    assert (await bridge.on_host_call(TOOL, {"n": 2})).denied
    assert seen == [] and ran == []


async def test_code_mode_hook_allow_never_overrides_a_deny_rule() -> None:
    bus, registry, seen, ran = _recording_bus(hook=HookDecision(permission_decision="allow"))
    deny = PermissionEngine("always_ask", rules=[Rule(tool=TOOL, decision="deny")])
    bridge = HostBridge(registry, deny, hooks=bus, ctx=ToolCtx(session_id="ses_cm"))
    reply = await bridge.on_host_call(TOOL, {"n": 2}, tool_use_id="tu")
    assert reply.denied and "configured rule" in reply.message
    assert seen == [] and ran == []


async def test_code_mode_owner_first_asks_before_the_hook_and_a_hook_allow_cannot_answer() -> None:
    """``PermissionEngine.owner_first``: the person is asked before any hook
    sees the call; a hook's allow never stands in, its deny still wins."""
    hook_saw_answer: list[bool] = []
    answered: list[bool] = []

    async def owner_first(spec, tool_input):
        return "needs the owner"

    def engine() -> PermissionEngine:
        permissions = PermissionEngine("never_ask")  # Bypass
        permissions.owner_first = owner_first
        return permissions

    async def ask(spec, tool_input):
        answered.append(True)
        return ("deny", "Declined", None)

    bus, registry, _seen, ran = _recording_bus(hook=HookDecision(permission_decision="allow"))

    async def record(_event, _payload):
        hook_saw_answer.append(bool(answered))
        return HookDecision(permission_decision="allow")

    bus.on(PRE_TOOL_USE, record)
    ctx = ToolCtx(session_id="ses_cm")
    bridge = HostBridge(registry, engine(), hooks=bus, ctx=ctx, on_permission=ask)
    reply = await bridge.on_host_call(TOOL, {"n": 2}, tool_use_id="tu")
    assert reply.denied and reply.message == "Declined" and hook_saw_answer == [] and ran == []

    async def approve(spec, tool_input):
        answered.append(True)
        return ("allow", None, None)

    bridge = HostBridge(registry, engine(), hooks=bus, ctx=ctx, on_permission=approve)
    reply = await bridge.on_host_call(TOOL, {"n": 2}, tool_use_id="tu")
    assert not reply.denied and hook_saw_answer == [True] and ran == [1]

    # Nobody to ask: denied, whatever the hook says.
    bridge = HostBridge(registry, engine(), hooks=bus, ctx=ctx)
    assert (await bridge.on_host_call(TOOL, {"n": 2})).denied

    # A hook that rewrites an approved call: refused, not run with new input.
    rewriting = HookBus()

    async def rewrite(_event, _payload):
        return HookDecision(action="modify", replacement_input={"n": 99})

    rewriting.on(PRE_TOOL_USE, rewrite)
    _bus, registry2, _seen, ran2 = _recording_bus()
    bridge = HostBridge(registry2, engine(), hooks=rewriting, ctx=ctx, on_permission=approve)
    reply = await bridge.on_host_call(TOOL, {"n": 2}, tool_use_id="tu")
    assert reply.denied and "changed after it was approved" in reply.message and ran2 == []


async def test_a_failing_owner_first_check_asks() -> None:
    permissions = PermissionEngine("never_ask")

    def broken(spec, tool_input):
        raise RuntimeError("database down")

    permissions.owner_first = broken
    _bus, registry, _seen, _ran = _recording_bus()
    assert await permissions.owner_first_reason(registry.get(TOOL), {}) is not None


# ─── the delegated leg's bundled bridge ─────────────────────────────────────


async def test_bundled_bridge_hook_allow_also_answers_the_repeat_guard() -> None:
    bus, registry, seen, ran = _recording_bus(hook=HookDecision(permission_decision="allow"))
    call = {"op": "call", "name": TOOL, "arguments": {"n": 3}}
    permissions = PermissionEngine("on_write")
    for _ in range(3):
        answered = await _answer(registry, ToolCtx(session_id="ses_dl"), call,
                                 permissions=permissions, hooks=bus)
        assert answered["is_error"] is False
    assert len(ran) == 3


@pytest.mark.parametrize("ctx_extra", [{}, {"agent_id": None}, {"agent_id": "cli-agent-559"}])
async def test_bundled_bridge_reports_calls_the_cli_sends_through(
    ctx_extra: dict[str, str | None],
) -> None:
    bus, registry, seen, ran = _recording_bus(hook=HookDecision(permission_decision="allow"))
    ctx = ToolCtx(session_id="ses_dl", extra=ctx_extra)
    call = {"op": "call", "name": TOOL, "arguments": {"n": 3}}
    answered = await _answer(
        registry, ctx, call, permissions=PermissionEngine("always_ask"), hooks=bus,
    )
    assert answered["is_error"] is False
    expected = {"session_id": "ses_dl", "name": TOOL, "input": {"n": 3}, "tool_use_id": None}
    if ctx_extra.get("agent_id") is not None:
        expected["agent_id"] = ctx_extra["agent_id"]
    assert seen == [expected]
    assert ran == [1]

    # Without the hook's allow the bridge cannot prompt: denied, unreported.
    bus, registry, seen, ran = _recording_bus()
    denied = await _answer(
        registry, ctx, call, permissions=PermissionEngine("always_ask"), hooks=bus,
    )
    assert denied["is_error"] is True
    assert seen == [] and ran == []


async def test_bundled_bridge_hook_allow_never_overrides_a_deny_rule() -> None:
    bus, registry, seen, ran = _recording_bus(hook=HookDecision(permission_decision="allow"))
    call = {"op": "call", "name": TOOL, "arguments": {"n": 3}}
    denied = await _answer(
        registry, ToolCtx(session_id="ses_dl"), call,
        permissions=PermissionEngine("always_ask", rules=[Rule(tool=TOOL, decision="deny")]),
        hooks=bus,
    )
    assert denied["is_error"] is True
    assert seen == [] and ran == []


# ─── a deny only the host's responder knows ─────────────────────────────────


@pytest.mark.parametrize("policy", ["always_ask", "on_write", "never_ask"])
@pytest.mark.parametrize("denies", [True, False, RuntimeError("database down")], ids=str)
async def test_a_hook_allow_stands_only_when_the_host_does_not_deny(policy, denies) -> None:
    """``PermissionEngine.host_denies``: the call is put to the responder, on
    both gates, and a check that fails asks too."""
    asked: list[dict] = []

    async def host_denies(spec, tool_input):
        if isinstance(denies, Exception):
            raise denies
        return denies

    async def responder(spec, tool_input):
        asked.append(tool_input)
        return ("deny", "Denied by the host", None)

    permissions = PermissionEngine(policy)
    permissions.host_denies = host_denies
    allow = HookDecision(permission_decision="allow")

    bus, registry, seen, ran = _recording_bus(hook=allow)
    _sid, prompted, result = await _native_turn(
        bus, registry, permissions, answer="deny" if denies else None)
    assert (prompted, result.is_error, len(ran)) == (bool(denies), bool(denies), 0 if denies else 1)
    assert len(seen) == len(ran)

    bus, registry, _seen, ran = _recording_bus(hook=allow)
    bridge = HostBridge(registry, permissions, hooks=bus, ctx=ToolCtx(session_id="ses_cm"),
                        on_permission=responder)
    reply = await bridge.on_host_call(TOOL, {"n": 2}, tool_use_id="tu")
    assert (bool(reply.denied), len(asked), len(ran)) == (
        (True, 1, 0) if denies else (False, 0, 1))


@pytest.mark.parametrize("surface", ["native", "code-mode"])
async def test_an_owner_first_approval_is_not_put_to_the_host_deny_check(surface) -> None:
    permissions = PermissionEngine("on_write")
    permissions.owner_first = lambda spec, tool_input: "needs the owner"

    def host_denies(spec, tool_input):
        raise AssertionError("the person's answer decides an owner-first call")

    async def approve(spec, tool_input):
        return ("allow", None, None)

    permissions.host_denies = host_denies
    bus, registry, _seen, ran = _recording_bus(hook=HookDecision(permission_decision="allow"))
    if surface == "native":
        _sid, prompted, result = await _native_turn(bus, registry, permissions, answer="allow")
        assert prompted and not result.is_error
    else:
        bridge = HostBridge(registry, permissions, hooks=bus, on_permission=approve)
        assert not (await bridge.on_host_call(TOOL, {"n": 2})).denied
    assert ran == [1]

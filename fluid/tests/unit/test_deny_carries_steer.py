"""A call the host denies carries the user's waiting steer in its result (#523).

An owner chat answers a call that waits on the owner's approval with a "not
run yet" deny when the owner sends another message, so that message reaches
the model in the same turn. NativeLoop folds a steer into every tool result,
a denied one included. DelegatedLoop holds a user steer for the next
main-thread PostToolUse hook, which a denied call never reaches. The CLI turns
the deny's own words into the call's tool result, where the output guard
rewrites every marker, so the message goes beside it as hook context: on the
PreToolUse deny's answer, or on the end of the batch for a ``can_use_tool``
reply. Only a deny the host opts in (``DelegatedLoop.deny_carries_steers``)
does that: one caused by Stop, settle or a timeout carries nothing. What the
real CLI shows the model is in test_steer_boundary_stock_cli.py.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from fluid.context.steering import STEER_CLOSE, STEER_OPEN
from fluid.engine.delegated import DelegatedLoop
from fluid.engine.delegated_proto import HookCallbackRequest
from fluid.events import PermissionRequest, RespondPermission, SteerDelivered, ToolResult
from fluid.events.ops import AgentMessage, Interrupt, Steer, UserTurn
from fluid.messages.content import ToolResultBlock

from tests.unit.test_delegated import _make_loop, _run_peer_boundary_turn, _user_frames
from tests.unit.test_web_and_steering import _ScriptedProvider, _text_script, _tool_script

PLACEHOLDER = "Not run yet: this call is waiting for the owner's approval."
OWNER_TEXT = "Instead, explain what that command would change"


def _placeholder_only(message: str) -> bool:
    """The host's opt-in, as the app sets it: only its placeholder carries."""
    return message.startswith(PLACEHOLDER)


def _marked(text: str) -> str:
    return f"{STEER_OPEN}\n{text}\n{STEER_CLOSE}"


# ─── NativeLoop ──────────────────────────────────────────────────────────────


async def test_native_denied_call_result_carries_the_waiting_steer() -> None:
    from fluid.engine.native import NativeLoop
    from fluid.permissions.engine import PermissionEngine
    from fluid.store.base import MemoryStore
    from fluid.tools.inproc import create_inproc_server, tool
    from fluid.tools.registry import ToolRegistry

    ran: list[dict] = []

    @tool("push", "Push the branch", {"type": "object"})
    async def push(args: dict) -> dict:
        ran.append(args)
        return {"content": [{"type": "text", "text": "pushed"}]}

    registry = ToolRegistry()
    registry.register_inproc(create_inproc_server("sv", [push]))
    loop = NativeLoop(
        provider=_ScriptedProvider([_tool_script("t1", "mcp__sv__push"), _text_script("ok")]),
        store=MemoryStore(), model="m", registry=registry,
        permissions=PermissionEngine("always_ask"),
    )

    async def answer() -> None:
        while True:
            log = loop.bus.log(loop.session_id) if loop._session is not None else []
            event = next((e for e in log if isinstance(e, PermissionRequest)), None)
            if event is not None:
                break
            await asyncio.sleep(0.01)
        # The host hands the owner's message over first, then lets the
        # waiting call go with the placeholder.
        await loop.submit(Steer(text=OWNER_TEXT, id="q1"))
        await loop.submit(RespondPermission(
            request_id=event.request_id, decision="deny", message=PLACEHOLDER,
        ))

    watcher = asyncio.create_task(answer())
    try:
        await loop.submit(UserTurn(content="push it"))
        await asyncio.wait_for(watcher, 10)
        await asyncio.wait_for(loop.wait_turn(), 10)
        events = loop.bus.log(loop.session_id)
        result = next(e for e in events if isinstance(e, ToolResult))
        receipt = next(e for e in events if isinstance(e, SteerDelivered))
        assert ran == []  # the call never ran
        assert result.is_error and result.output.startswith(PLACEHOLDER)
        assert _marked(OWNER_TEXT) in result.output
        assert receipt.seq > result.seq
        assert receipt.steers == [{"id": "q1", "text": OWNER_TEXT}]
    finally:
        watcher.cancel()
        await loop.aclose()


# ─── DelegatedLoop: a denied can_use_tool request ─────────────────────────────


def _permission_reply(frames: list[dict]) -> dict:
    return next(
        f["response"]["response"] for f in frames
        if f.get("type") == "control_response"
        and f["response"].get("request_id") == "cli_req_peer_1"
    )


async def test_delegated_deny_carries_the_waiting_user_steer() -> None:
    async def on_prompt(loop: DelegatedLoop, event: PermissionRequest) -> None:
        loop.deny_carries_steers = _placeholder_only
        await loop.submit(Steer(text=OWNER_TEXT, id="q1"))
        await loop.submit(RespondPermission(
            request_id=event.request_id, decision="deny", message=PLACEHOLDER,
        ))

    loop, frames, events, seen = await _run_peer_boundary_turn(on_prompt)

    reply = _permission_reply(frames)
    # The reply becomes the call's tool result: it never holds the message.
    assert reply["behavior"] == "deny" and reply["message"] == PLACEHOLDER
    assert seen == {"sub": "", "main": "", "batch": _marked(OWNER_TEXT)}
    receipts = [e for e in events if isinstance(e, SteerDelivered)]
    assert [r.steers for r in receipts] == [
        [{"id": "q1", "text": OWNER_TEXT, "tool_use_id": "toolu_peer_1"}],
    ]
    # Never a stdin frame the CLI could treat as a human follow-up (#1786).
    assert len(_user_frames(frames)) == 1
    # The result is stored after the batch's end, so it records the message.
    nodes = await loop.store.load_path(loop.session_id)
    [result] = [b for n in nodes for b in n.message.content if isinstance(b, ToolResultBlock)]
    assert [s.id for s in result.delivered_steers] == ["q1"]
    assert [n.parent_id for n in nodes[1:]] == [n.node_id for n in nodes[:-1]]


async def test_delegated_message_taken_back_before_the_batch_ends_is_not_delivered() -> None:
    async def on_prompt(loop: DelegatedLoop, event: PermissionRequest) -> None:
        loop.deny_carries_steers = _placeholder_only
        await loop.submit(Steer(text=OWNER_TEXT, id="q1"))
        reply = loop._write_control_response

        async def taken_back(*args: Any, **kwargs: Any) -> None:
            await reply(*args, **kwargs)
            assert await loop.cancel_steer("q1")

        loop._write_control_response = taken_back
        await loop.submit(RespondPermission(
            request_id=event.request_id, decision="deny", message=PLACEHOLDER,
        ))

    _loop, _frames, events, seen = await _run_peer_boundary_turn(on_prompt)

    assert seen == {"sub": "", "main": ""}
    assert not any(isinstance(e, SteerDelivered) for e in events)


async def test_delegated_allow_leaves_the_steer_for_the_tool_boundary() -> None:
    """Unchanged: an allowed call runs, and its PostToolUse answer carries it."""
    async def on_prompt(loop: DelegatedLoop, event: PermissionRequest) -> None:
        loop.deny_carries_steers = _placeholder_only
        await loop.submit(Steer(text=OWNER_TEXT, id="q1"))
        await loop.submit(RespondPermission(request_id=event.request_id, decision="allow"))

    _loop, frames, events, seen = await _run_peer_boundary_turn(on_prompt)

    assert _permission_reply(frames)["behavior"] == "allow"
    assert seen["main"].count(OWNER_TEXT) == 1
    assert len([e for e in events if isinstance(e, SteerDelivered)]) == 1


async def test_delegated_deny_after_a_stop_carries_nothing() -> None:
    async def on_prompt(loop: DelegatedLoop, event: PermissionRequest) -> None:
        loop.deny_carries_steers = _placeholder_only
        await loop.submit(Steer(text=OWNER_TEXT, id="q1"))
        await loop.submit(Interrupt())
        await loop.submit(RespondPermission(
            request_id=event.request_id, decision="deny", message=PLACEHOLDER,
        ))

    _loop, frames, events, _seen = await _run_peer_boundary_turn(on_prompt)

    assert OWNER_TEXT not in _permission_reply(frames)["message"]
    assert not any(isinstance(e, SteerDelivered) for e in events)


async def test_delegated_cancel_or_timeout_deny_carries_nothing_before_the_stop() -> None:
    """Stop and settle cancel the pending prompt BEFORE they interrupt the CLI,
    so the deny arrives while the turn still looks live. It is not a deny the
    host opted in, so the steer stays waiting and is never receipted."""
    for message in ("Request cancelled", "Permission request timed out"):
        async def on_prompt(loop: DelegatedLoop, event: PermissionRequest,
                            message: str = message) -> None:
            loop.deny_carries_steers = _placeholder_only
            await loop.submit(Steer(text=OWNER_TEXT, id="q1"))
            await loop.submit(RespondPermission(
                request_id=event.request_id, decision="deny", message=message,
            ))

        _loop, frames, events, seen = await _run_peer_boundary_turn(on_prompt)

        # The deny carries only its own text, and neither does its batch's end.
        assert _permission_reply(frames)["message"] == message
        assert seen == {"sub": "", "main": ""}
        assert not any(isinstance(e, SteerDelivered) for e in events)


async def test_delegated_deny_carries_nothing_without_the_host_opt_in() -> None:
    async def on_prompt(loop: DelegatedLoop, event: PermissionRequest) -> None:
        await loop.submit(Steer(text=OWNER_TEXT, id="q1"))
        await loop.submit(RespondPermission(
            request_id=event.request_id, decision="deny", message=PLACEHOLDER,
        ))

    _loop, frames, _events, _seen = await _run_peer_boundary_turn(on_prompt)

    assert _permission_reply(frames)["message"] == PLACEHOLDER


# ─── DelegatedLoop: a PreToolUse deny (Bypass asks the owner there) ──────────


def _armed_loop(pending: list) -> tuple:
    loop = _make_loop("w")
    loop._pending_peers = list(pending)
    loop._turn_peer_ids = {op.id for op in pending if op.id}
    loop._peer_admission_open = True
    loop._active_turn_id = "turn_1"
    loop.deny_carries_steers = _placeholder_only
    mapper = SimpleNamespace(turn_id="turn_1", main_tool_message={}, main_tool_use_ids={"toolu_main"})
    return loop, mapper


def _pre_tool_use(tool_use_id: str, **extra: Any) -> HookCallbackRequest:
    return HookCallbackRequest(
        cli_request_id="cli_hook_1", callback_id="fluid_hook_PreToolUse",
        input={"tool_name": "Bash", "tool_use_id": tool_use_id, **extra}, tool_use_id=tool_use_id,
    )


def _deny(reason: str = PLACEHOLDER) -> dict:
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }}


async def test_pre_tool_use_deny_carries_the_waiting_steer_and_peer_in_order() -> None:
    from fluid.context.peer import PEER_OPEN_PREFIX

    steer = Steer(text=OWNER_TEXT, id="q1")
    peer = AgentMessage(sender="reviewer", text="peer note", id="p1", wake=False)
    loop, mapper = _armed_loop([steer, peer])
    output = _deny()

    carried = loop._pre_tool_use_deny_boundary(_pre_tool_use("toolu_main"), output, mapper)

    specific = output["hookSpecificOutput"]
    context = specific["additionalContext"]
    assert carried == [steer, peer] and loop._pending_peers == []
    assert specific["permissionDecisionReason"] == PLACEHOLDER
    assert context.index(_marked(OWNER_TEXT)) < context.index(f"{PEER_OPEN_PREFIX} from='reviewer'")


async def test_pre_tool_use_carries_nothing_off_the_main_thread_or_on_an_allow() -> None:
    steer = Steer(text=OWNER_TEXT, id="q1")
    loop, mapper = _armed_loop([steer])

    # A subagent's call, by id or by agent_id.
    assert loop._pre_tool_use_deny_boundary(_pre_tool_use("toolu_sub"), _deny(), mapper) == []
    assert loop._pre_tool_use_deny_boundary(
        _pre_tool_use("toolu_main", agent_id="agent_1"), _deny(), mapper) == []
    # An allow, or no opinion.
    allow = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}}
    assert loop._pre_tool_use_deny_boundary(_pre_tool_use("toolu_main"), allow, mapper) == []
    assert loop._pre_tool_use_deny_boundary(_pre_tool_use("toolu_main"), {}, mapper) == []
    # A deny that ends the query.
    stopping = {**_deny(), "continue": False}
    assert loop._pre_tool_use_deny_boundary(_pre_tool_use("toolu_main"), stopping, mapper) == []
    # No reader (an answer given outside the running turn).
    assert loop._pre_tool_use_deny_boundary(_pre_tool_use("toolu_main"), _deny(), None) == []
    assert loop._pending_peers == [steer]


async def test_policy_hears_which_subagent_calls_when_it_asks() -> None:
    """A policy that names ``agent_id`` learns the calling subagent (None on the
    main thread); a policy without it is called as before."""
    seen: list = []

    async def policy(name: str, tool_input: dict, cwd: str | None = None,
                     agent_id: str | None = None) -> None:
        seen.append(agent_id)

    def plain(name: str, tool_input: dict, **kwargs: Any) -> None:
        seen.append(("plain", sorted(kwargs)))

    loop = _make_loop("w")
    loop.tool_policy = policy
    await loop._policy_denial("Bash", {}, None, agent_id="agent_1")
    await loop._policy_denial("Bash", {})
    loop.tool_policy = plain
    await loop._policy_denial("Bash", {}, "/w", agent_id="agent_1")
    assert seen == ["agent_1", None, ("plain", ["cwd"])]

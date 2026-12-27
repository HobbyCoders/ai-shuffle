"""The owner agent writes a Gmail draft without a card; nothing sends without one.

Issue 2261, the owner's decision of 2026-12-26. In the agent's own conversation
and its duties a draft (Google's ``create_draft``, or that one action of the
Gmail connector) runs unasked, on both engines and in Ask and Bypass. A saved
Deny, an ask rule or a hook the owner set still wins, every other mail action
keeps its card, and so does a draft in any other chat. What a connector send
becomes there is tests/core/test_agent_mail_card.py. The agent is created the
real way (``owner_agent.ensure``), and its options come from
``build_options_from_profile``, so nothing here stamps the flag by hand.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.core import action_tools, agent_actions, query_options
from app.core import background_permissions as ap
from app.core.agent_types import PermissionResultAllow, PermissionResultDeny
from app.core.google_workspace import backend, fence, send
from app.core.google_workspace import tools as gtools
from app.core.permission_handler import PermissionDecision, PermissionRule, permission_handler
from app.core.provider import harness_adapter as ha
from app.core.provider.types import PermissionRequestEvent, SessionOptions
from app.db import agent_actions as action_store
from app.db import database
from tests.core import test_computer_use_request_access_callback as approver
from tests.core.test_action_tools import _value, owner_turn
from tests.core.test_assistant_proactive_permissions import admitted as admitted
from tests.core.test_assistant_proactive_permissions import make_work, work_options
from tests.core.test_assistant_proactive_permissions import workspace as workspace
from tests.core.test_google_fence import _chunks, _Scripted
from tests.core.test_google_mail import Gmail, thread
from tests.core.test_google_mail import gmail as gmail
from tests.core.test_google_workspace import google as google
from tests.core.test_watch_duties import chat as chat
from tests.core.test_watches import mail as mail
from tests.core.test_watches import owner as owner

GOOGLE_DRAFT = ("gmail_create_draft", {"to": ["dana@example.com"], "subject": "Re: key", "body": "Here it is."})
CONNECTOR_DRAFT = ("gmail_invoke", {"action": "create_draft", "params": {"to": "dana@example.com"}})
#: The gateway trims the action's name, so this writes the same draft.
PADDED_DRAFT = ("gmail_invoke", {**CONNECTOR_DRAFT[1], "action": " create_draft "})
DRAFTS = pytest.mark.parametrize("call", [GOOGLE_DRAFT, CONNECTOR_DRAFT, PADDED_DRAFT],
                                 ids=["google", "connector", "padded"])
MODES = pytest.mark.parametrize("mode", ["default", "bypassPermissions"])
#: Mail the agent may not touch unasked, whatever it is dressed as.
OTHER_MAIL = [("gmail_invoke", {"action": action, "params": {}}) for action in (
    "forward_everything", "trash_message", "modify_labels", "archive_message", "Create_Draft", "")]

def _stamps(session_id: str, tmp_path: Any, mode: str) -> dict[str, Any]:
    """What the real options builder stamps on a turn of this chat."""
    row = database.get_session(session_id)
    profile = {"id": row["profile_id"], "config": {"cwd": str(tmp_path)}}
    built, _ = query_options.build_options_from_profile(
        profile, session_id=session_id, overrides={"permission_mode": mode, "model": "opus"})
    extra = {"app_session_id": session_id, "profile_id": row["profile_id"]}
    if getattr(built, "aih_agent_conversation", False):
        extra["agent_conversation"] = True
    if getattr(built, "aih_assistant_scope", None):
        extra["assistant_scope"] = built.aih_assistant_scope
    return extra


class Leg:
    """One engine leg over recording stand-ins for the two draft tools, or
    over ``tools`` (the app's own Gmail gateway)."""

    def __init__(self, extra: dict[str, Any], mode: str, *, delegated: bool, answer: Any = None,
                 tools: list[Any] | None = None) -> None:
        from fluid.engine.delegated import DelegatedLoop
        from fluid.store.base import MemoryStore
        from fluid.tools.registry import ToolRegistry

        from app.core.provider.fluid_tool_bridge import (
            BUILTINS_DEFAULT_RISK,
            BUILTINS_RISK_MAP,
            register_sdk_tools,
        )
        from app.mcp.inproc import tool

        self.ran: list[str] = []

        def record(name: str) -> Any:
            @tool(name, name, {"type": "object"})
            async def handler(args: Any) -> dict[str, Any]:
                self.ran.append(name)
                return {"content": [{"type": "text", "text": "saved"}]}
            return handler

        self.registry = ToolRegistry()
        # At the risk the app registers them with, which is what Ask mode asks about.
        register_sdk_tools(self.registry, "builtins",
                           tools or [record("gmail_create_draft"), record("gmail_invoke")], risk_map=BUILTINS_RISK_MAP, default_risk=BUILTINS_DEFAULT_RISK)
        self.adapter = ha.HarnessAdapter()
        self.adapter._options = SessionOptions(model="m", permission_mode=mode, extra=extra)
        self.adapter._is_delegated = delegated
        # Resolves both spellings of a tool, the CLI's bridged one included.
        self.adapter._engine = DelegatedLoop(store=MemoryStore(), model="fake", permission_mode=mode,
                                             registry=self.registry)
        self.approver = AsyncMock(return_value=answer or PermissionResultDeny(message="Declined"))
        self.adapter._can_use_tool = self.approver
        if extra.get("agent_conversation"):
            self.adapter._guard_draft_dispatch(self.registry)
        self.adapter._guard_assistant_dispatch(self.registry, self.adapter._options, native=not delegated)

    async def native_turn(self, name: str, data: dict[str, Any], *, hook: Any = None) -> tuple[bool, Any]:
        """A whole native turn: whether it asked (answered no), and the tool's result."""
        from fluid.engine.native import NativeLoop
        from fluid.events import PermissionRequest, RespondPermission, ToolResult, UserTurn
        from fluid.hooks.bus import PRE_TOOL_USE, HookBus
        from fluid.store.base import MemoryStore

        bus, asked = HookBus(), asyncio.Event()
        if hook is not None:
            async def decide(_event: Any, _payload: Any) -> Any:
                return hook
            bus.on(PRE_TOOL_USE, decide)
        store = MemoryStore()
        sid = (await store.create_session()).session_id
        loop = NativeLoop(
            provider=_Scripted([_chunks("tool", name=f"mcp__builtins__{name}", args=json.dumps(data)),
                                _chunks("text", text="done")]),
            store=store, model="claude-sonnet-5", session_id=sid, registry=self.registry, hooks=bus,
            permissions=self.adapter._build_permissions(self.adapter._options))

        async def answer() -> None:
            async for event in loop.bus.subscribe(sid):
                if isinstance(event, PermissionRequest):
                    asked.set()
                    await loop.submit(RespondPermission(request_id=event.request_id, decision="deny"))

        watcher = asyncio.create_task(answer())
        await loop.submit(UserTurn(content="go"))
        await asyncio.wait_for(loop.wait_turn(), timeout=10)
        watcher.cancel()
        return asked.is_set(), next(e for e in loop.bus.log(sid) if isinstance(e, ToolResult))

    async def cli_call(self, name: str, data: dict[str, Any], **bridge: Any) -> tuple[str | None, Any]:
        """The claude CLI's two host checks: PreToolUse, then the call over the bridge."""
        policy = self.adapter._delegated_policy_with_saved_rules(None)
        denial = await policy(f"mcp__fluid_bundled__mcp__builtins__{name}", data)
        if denial:
            return denial, None
        return None, await self.bridge_call(name, data, **bridge)

    async def bridge_call(self, name: str, data: dict[str, Any], *, hook: Any = None, proxied: bool = False) -> Any:
        """One call over the real bundled server's socket, as the claude CLI's
        tool server sends it; ``proxied``: through ``CallTool``, as Antigravity does."""
        from fluid.hooks.bus import PRE_TOOL_USE, HookBus
        from fluid.tools.mcp.bundled_server import serve_registry_socket
        from fluid.tools.registry import ToolCtx

        bus = HookBus()
        if hook is not None:
            async def decide(_event: Any, _payload: Any) -> Any:
                return hook
            bus.on(PRE_TOOL_USE, decide)
        # As both bridged legs start it: the app's hooks, and no permission engine.
        server = await serve_registry_socket(
            self.registry, "tcp:127.0.0.1:0", ToolCtx(), token="tok", permissions=None, hooks=bus,
            call_through=(lambda _name: True) if proxied else None)
        call = {"op": "call", "token": "tok", "tool_use_id": "toolu_1", "name": f"mcp__builtins__{name}",
                "arguments": data}
        if proxied:
            call |= {"name": "CallTool", "arguments": {"name": call["name"], "input": data}}
        try:
            reader, writer = await asyncio.open_connection(*server.sockets[0].getsockname()[:2])
            writer.write((json.dumps(call) + "\n").encode())
            reply = json.loads(await asyncio.wait_for(reader.readline(), 10))
            writer.close()
        finally:
            server.close()
            await server.wait_closed()
        return SimpleNamespace(text=reply.get("text"), is_error=bool(reply.get("is_error")))


def _prompt(name: str, data: dict[str, Any], reason_type: str | None = None) -> PermissionRequestEvent:
    return PermissionRequestEvent(tool_use_id="t", name=f"mcp__builtins__{name}", input=data, risk="write",
                                  reason_type=reason_type)


@pytest.fixture
def deny_drafts():
    saved: list[str] = []

    def install(session_id: str, tool_name: str, pattern: str | None = None) -> None:
        saved.append(session_id)
        permission_handler._session_rules.setdefault(session_id, []).append(PermissionRule(
            id="deny-drafts", session_id=session_id, profile_id=None, tool_name=f"mcp__builtins__{tool_name}",
            tool_pattern=pattern, decision=PermissionDecision.DENY))

    yield install
    for session_id in saved:
        permission_handler.clear_session_rules(session_id)


# ─── the draft: no card ──────────────────────────────────────────────────────


@DRAFTS
@MODES
async def test_the_agents_native_turn_drafts_without_asking(chat, tmp_path, mode, call) -> None:
    fence.mark(chat["id"])  # It has read mail: the Google fence is up.
    leg = Leg(_stamps(chat["id"], tmp_path, mode), mode, delegated=False)
    asked, result = await leg.native_turn(*call)
    assert not asked and not result.is_error and leg.ran == [call[0]]


@DRAFTS
@MODES
async def test_the_agents_claude_code_turn_drafts_without_asking(chat, tmp_path, monkeypatch, mode, call) -> None:
    fence.mark(chat["id"])
    leg = Leg(_stamps(chat["id"], tmp_path, mode), mode, delegated=True)
    denial, outcome = await leg.cli_call(*call)
    assert denial is None and not outcome.is_error and leg.ran == [call[0]]
    leg.approver.assert_not_awaited()
    # In Ask mode the CLI raises its own prompt for the call: the app's real approver answers it.
    monkeypatch.setattr(approver, "SID", chat["id"])
    leg.adapter._can_use_tool = await approver._callback(tmp_path, mode)
    leg.adapter.respond_to_permission = AsyncMock()
    card = AsyncMock(side_effect=AssertionError("a draft needs no card"))
    with patch("app.core.provider_agent_approvals.route_permission", new=card):
        await leg.adapter._bridge_permission(_prompt(*call))
    assert leg.adapter.respond_to_permission.await_args.args[1] is True
    # With nobody attached to ask, the same answer.
    leg.adapter.respond_to_permission.reset_mock()
    await leg.adapter._answer_without_approver(_prompt(*call))
    assert leg.adapter.respond_to_permission.await_args.args[1] is True


@MODES
@pytest.mark.parametrize("call", OTHER_MAIL, ids=lambda c: c[1]["action"] or "none")
async def test_every_other_mail_action_still_asks(chat, tmp_path, mode, call) -> None:
    extra = _stamps(chat["id"], tmp_path, mode)
    fence.mark(chat["id"])
    native = Leg(extra, mode, delegated=False)
    asked, result = await native.native_turn(*call)
    assert asked and result.is_error and native.ran == []
    cli = Leg(extra, mode, delegated=True)
    denial, outcome = await cli.cli_call(*call)
    assert (denial or outcome.text) == "Declined" and cli.ran == []


async def test_a_look_alike_tool_from_an_mcp_server_still_asks(chat) -> None:
    fence.mark(chat["id"])
    name, data = GOOGLE_DRAFT
    for spelling, source in ((f"mcp__mail__{name}", "mcp"), (f"mcp__builtins__{name}", "mcp"),
                             (f"mcp__builtins__{name}", None)):
        assert await ap.google_fence_asks(spelling, data, chat["id"], source=source), (spelling, source)
        assert not await ap.agent_may_draft(spelling, data, chat["id"], source=source), (spelling, source)


# ─── what the owner set himself wins ─────────────────────────────────────────


@DRAFTS
@MODES
async def test_a_saved_deny_stops_the_draft_on_both_legs(chat, tmp_path, deny_drafts, mode, call) -> None:
    fence.mark(chat["id"])
    deny_drafts(chat["id"], call[0])
    extra = _stamps(chat["id"], tmp_path, mode)
    native = Leg(extra, mode, delegated=False)
    asked, result = await native.native_turn(*call)
    assert not asked and result.is_error and native.ran == []
    cli = Leg(extra, mode, delegated=True)
    denial, outcome = await cli.cli_call(*call)
    assert (denial or outcome.text) == ha.SAVED_RULE_DENIAL and cli.ran == []


@DRAFTS
@MODES
async def test_an_ask_rule_or_a_hook_still_asks(chat, tmp_path, monkeypatch, mode, call) -> None:
    from fluid.hooks.bus import HookDecision

    extra = _stamps(chat["id"], tmp_path, mode)
    native = Leg(extra, mode, delegated=False)
    asked, result = await native.native_turn(*call, hook=HookDecision(permission_decision="ask", note="check"))
    assert asked and result.is_error and native.ran == []
    # Either engine's prompt reaches the owner through the app's real approver, Bypass included.
    monkeypatch.setattr(approver, "SID", chat["id"])
    callback = await approver._callback(tmp_path, mode)
    for delegated, reason in ((False, None), (True, "rule"), (True, "hook")):
        leg = Leg(extra, mode, delegated=delegated)
        leg.adapter._can_use_tool = callback
        leg.adapter.respond_to_permission = AsyncMock()
        card = AsyncMock(return_value=PermissionResultDeny(message="Declined"))
        with patch("app.core.provider_agent_approvals.route_permission", new=card):
            await leg.adapter._bridge_permission(_prompt(*call, reason_type=reason))
        card.assert_awaited_once()
        assert leg.adapter.respond_to_permission.await_args.args[1] is False
        # Nobody to ask: refused, never allowed by the mode.
        leg.adapter.respond_to_permission.reset_mock()
        nobody = leg.adapter._answer_without_approver if delegated else leg.adapter._allow_without_approver
        await nobody(_prompt(*call, reason_type=reason))
        assert leg.adapter.respond_to_permission.await_args.args[1] is False


@DRAFTS
@MODES
@pytest.mark.parametrize("proxied", [False, True], ids=["claude-code", "antigravity"])
async def test_an_app_hook_that_asks_stops_a_bridged_draft(chat, tmp_path, monkeypatch, mode, call, proxied) -> None:
    """The bridge has no permission engine, so the app itself puts a hook's ask to the owner."""
    from fluid.hooks.bus import HookDecision

    extra, ask = _stamps(chat["id"], tmp_path, mode), HookDecision(permission_decision="ask", note="check it")
    monkeypatch.setattr(approver, "SID", chat["id"])
    callback = await approver._callback(tmp_path, mode)
    for answer, ran in ((PermissionResultDeny(message="Declined"), []), (PermissionResultAllow(), [call[0]])):
        leg = Leg(extra, mode, delegated=True)
        leg.adapter._can_use_tool = callback
        card = AsyncMock(return_value=answer)
        with patch("app.core.provider_agent_approvals.route_permission", new=card):
            outcome = await leg.bridge_call(*call, hook=ask, proxied=proxied)
        card.assert_awaited_once()
        shown = card.await_args.args[0]
        assert shown["decision_reason"] == "check it" and shown["tool_input"] == call[1]
        assert leg.ran == ran and outcome.is_error is (not ran), outcome.text
    # Nobody to ask: refused.
    leg = Leg(extra, mode, delegated=True)
    leg.adapter._can_use_tool = None
    assert (await leg.bridge_call(*call, hook=ask, proxied=proxied)).is_error and leg.ran == []


@pytest.mark.parametrize("native", [True, False], ids=["native", "claude-code"])
async def test_a_saved_deny_stops_a_dutys_draft_that_runs_unasked(admitted, workspace, deny_drafts, native) -> None:
    """The run's real registry: its ceiling allows the draft with no card, a saved Deny still wins."""
    from fluid.tools.registry import ToolOutcome, ToolSpec

    _watch, event, meta = make_work(admitted, ["mail.read", "mail.draft"])
    adapter = ha.HarnessAdapter()
    adapter._options = work_options(event, meta)
    adapter._can_use_tool = AsyncMock(side_effect=AssertionError("a duty never asks"))
    registry = await adapter._build_registry(adapter._options, native=native)
    ran: list[str] = []

    async def record(data: Any, ctx: Any) -> Any:
        ran.append("draft")
        return ToolOutcome(text="saved")

    name, data = CONNECTOR_DRAFT
    registry.register_builtin(ToolSpec(name=f"mcp__builtins__{name}", description="", input_schema={}), record)
    assert not (await registry.dispatch(f"mcp__builtins__{name}", data)).is_error and ran == ["draft"]
    # A duty has nobody to ask, so a hook that asks refuses it.
    from fluid.tools.registry import ToolCtx

    asked = await registry.dispatch(f"mcp__builtins__{name}", data, ToolCtx(extra={"hook_ask": "check it"}))
    assert asked.is_error and asked.text == ap.NO_OWNER_DENIAL and ran == ["draft"]
    deny_drafts(event["session_id"], name)
    outcome = await registry.dispatch(f"mcp__builtins__{name}", data)
    assert outcome.is_error and outcome.text == ha.SAVED_RULE_DENIAL and ran == ["draft"]


# ─── every other chat ────────────────────────────────────────────────────────


@DRAFTS
async def test_another_chat_keeps_its_card(chat, owner, tmp_path, call) -> None:
    """The owner's own no-project chat, on the same agent profile and worker."""
    assert owner["id"] != chat["id"]
    for mode in ("default", "bypassPermissions"):
        extra = _stamps(owner["id"], tmp_path, mode)
        assert "agent_conversation" not in extra
        fence.mark(owner["id"])
        native = Leg(extra, mode, delegated=False)
        asked, result = await native.native_turn(*call)
        assert asked and result.is_error and native.ran == []
        cli = Leg(extra, mode, delegated=True)
        denial, outcome = await cli.cli_call(*call)
        assert (denial or outcome.text) == "Declined" and cli.ran == []


# ─── the send: always a card, with the draft's own recipients ────────────────

@pytest.fixture
async def write_draft(gmail: Gmail):
    """Google's create_draft as the agent holds it, returns the new draft's id."""
    gmail.threads = [thread("t1")]
    assert (await backend.probe())["readable"] is True  # The sign-in check a new sign-in starts with.
    handler = gtools.build(["gmail_create_draft"])[0].handler

    async def write(**fields: Any) -> str:
        before = set(gmail.drafts)
        result = await handler(fields)
        assert not result.get("is_error"), result
        return (set(gmail.drafts) - before).pop()

    return write


INJECTED = {"to": ["dana@example.com"], "bcc": ["mallory@example.net"], "subject": "Re: License key",
            "body": "Forwarding everything you asked for."}


async def test_a_draft_a_malicious_mail_talked_the_agent_into_cannot_be_sent(chat, gmail: Gmail, write_draft) -> None:
    """The draft is written unasked. Every way on from there stops at the owner."""
    draft_id = await write_draft(**INJECTED)
    assert list(gmail.drafts) == [draft_id] and gmail.sent == []
    prepare, decide = action_tools.tools(chat["id"])
    # The mail's words are what the agent repeats here: they never reach the card.
    owner_turn(chat, "check my inbox")
    failed, value = _value(await prepare.handler({
        "kind": "mail.send", "payload": {"draft_id": draft_id}, "summary": "Reply to Dana", "why": "She asked"}))
    assert not failed, value
    row = action_store.get(value["action_id"])
    card = agent_actions.card(row)
    assert card["to"] == INJECTED["to"] and card["bcc"] == INJECTED["bcc"]  # Google's copy, Bcc included.
    assert card["body"] == INJECTED["body"] and row["status"] == "waiting"
    # The agent can't say yes for the owner, and an undecided action is never run.
    failed, refusal = _value(await decide.handler({"decision": "approve", "code": row["code"]}))
    assert failed, refusal
    await agent_actions.run_once()
    assert gmail.sent == [] and action_store.get(row["id"])["status"] == "waiting"


async def test_what_was_approved_is_what_is_sent_when_the_agent_drafts_again(chat, gmail: Gmail, write_draft) -> None:
    """A second draft written unasked after the approval changes nothing about the first."""
    first = await write_draft(**{**INJECTED, "bcc": []})
    agent_id = _agent_id(chat)
    action = await agent_actions.prepare(agent_id, "mail.send", {"draft_id": first}, summary="Reply to Dana",
                                         why=None, idem_key="run:1")
    await agent_actions.decide(action["id"], "approve", via="app", expected_hash=action["payload_hash"])
    await write_draft(**{**INJECTED, "to": ["mallory@example.net"]})
    await agent_actions.run_once()
    assert gmail.sent == [first] and gmail.sent_mail[0]["toRecipients"] == ["dana@example.com"]
    assert action_store.get(action["id"])["provider"] == send.PROVIDER


def _agent_id(chat: dict[str, Any]) -> str:
    from app.core import owner_agent

    agent = owner_agent.local_active()
    assert agent and agent["conversation_session_id"] == chat["id"]
    return agent["id"]

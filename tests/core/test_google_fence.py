"""The Google fence (issue 2261, g-access).

One stored fact about a conversation: the first time Google's Gmail, Calendar
or Drive tools are put in its catalog, ``sessions.google_data_at`` is set, and
it is never cleared (not by a sign-out, a restart or a later catalog without
them). From then on every tool that could carry text out of the worker asks
the owner on EACH call, showing what would go, and that is decided before
anything that could allow the call: Bypass, saved and profile rules, an
"always allow", a PreToolUse hook's allow. A hook's or a rule's deny still
wins. A turn nobody can answer is refused. Built as an allowlist, so a tool
nobody listed asks.

The tests drive the real paths with nothing injected: no ``assistant_scope``,
no ``assistant_owner=True``.
"""

import asyncio
import json
import os
from collections.abc import AsyncIterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.core import background_permissions as ap
from app.core import generation_resolver
from app.core.agent_types import PermissionResultAllow, PermissionResultDeny
from app.core.google_workspace import backend, fence, grant
from app.core.google_workspace import tools as gtools
from app.core.provider import harness_adapter as ha
from app.core.provider.types import SessionOptions
from app.db import database
from tests.core.test_google_workspace import _sign_in
from tests.core.test_google_workspace import google as google

PROFILE = "google-fence-profile"
CONVERSATION = "fence-conversation"
SID = "cu-callback"  # the session the approver test helper builds a turn for

OUTWARD = {
    "WebSearch": {"query": "dentist appointment owner@example.test"},
    "WebFetch": {"url": "https://example.test/?q=private"},
    "mcp__ai-tools__generateImage": {"prompt": "the meeting notes"},
    "mcp__some-plugin__post": {"text": "calendar entry"},
    "StartSession": {"prompt": "summarise the owner's mail"},
    "MessageSession": {"session": "x", "message": "a thread"},
    "HandOffSession": {"worker": "other"},
    "mcp__slack__slack_actions": {"text": "hi"},
    "Remember": {"fact": "mail text"},
    "Task": {"prompt": "read this mail and search for it"},
}


def _row(session_id: str) -> None:
    if database.get_profile(PROFILE) is None:
        database.create_profile(PROFILE, "Agent", "custom", {})
    database.delete_session(session_id)
    database.create_session(session_id, PROFILE, mode="chat")


@pytest.fixture
def rows():
    for sid in (CONVERSATION, SID):
        _row(sid)
    yield
    for sid in (CONVERSATION, SID, "fence-fork"):
        database.delete_session(sid)
    generation_resolver._TURN_CONTEXTS.pop(SID, None)


@pytest.fixture
def signed_in_conversation(google, rows, monkeypatch):
    """A normal signed-in owner conversation whose catalog was built with
    Google's tools: the producing path records the fact."""
    from app.core import owner_agent

    monkeypatch.setattr(owner_agent, "is_conversation", lambda sid: sid in (CONVERSATION, SID))
    asyncio.run(_sign_in())
    for sid in (CONVERSATION, SID):
        offered = {t.name for t in gtools.conversation_tools([], sid, True)}
        assert offered & set(gtools.MODEL_TOOLS), offered
    return google


async def _asks(name, tool_input=None, session_id=CONVERSATION, source=None) -> bool:
    return await ap.google_fence_asks(name, tool_input or {}, session_id, source=source)


# ─── the stored fact ─────────────────────────────────────────────────────────


async def test_offering_google_tools_records_the_fact_and_nothing_clears_it(signed_in_conversation):
    assert fence.held(CONVERSATION)
    # Sign out, then rebuild as after a restart: no Google tool is offered
    # any more, and the fact stands, so WebSearch still asks.
    await grant.sign_out()
    backend.reset()
    gtools._checked.clear()
    rebuilt = {t.name for t in gtools.conversation_tools([], CONVERSATION, True)}
    assert not rebuilt & set(gtools.MODEL_TOOLS)
    assert fence.held(CONVERSATION)
    assert await _asks("WebSearch", OUTWARD["WebSearch"])


async def test_a_conversation_that_never_held_google_tools_is_unchanged(rows):
    assert not fence.held(CONVERSATION)
    for name, data in OUTWARD.items():
        assert not await _asks(name, data), name


def test_without_a_session_row_google_tools_are_withheld(google, monkeypatch):
    """The fact cannot be written: the tools are not offered unfenced."""
    from app.core import owner_agent

    monkeypatch.setattr(owner_agent, "is_conversation", lambda sid: True)
    asyncio.run(_sign_in())
    offered = {t.name for t in gtools.conversation_tools([], "no-such-row", True)}
    assert not offered & set(gtools.MODEL_TOOLS) and gtools.STATUS_TOOL in offered


def test_a_fork_keeps_the_fact(rows):
    fence.mark(CONVERSATION)
    database.create_session("fence-fork", PROFILE, mode="chat", parent_session_id=CONVERSATION,
                            fork_point_message_index=3)
    assert fence.held("fence-fork")


def test_a_chat_with_the_fact_never_starts_running_on_another_worker(rows, monkeypatch):
    """The owner-side start of every move and resume-here (``handoff.begin``)
    refuses it, and so do the move, hand-off and unpin requests on its worker."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import sessions
    from app.core.config import settings
    from app.network import handoff

    class Local:
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            scope["shuffle.ingress"] = "local"
            await self.app(scope, receive, send)

    monkeypatch.setattr(settings, "shuffle_local_access", True)
    fence.mark(CONVERSATION)
    with pytest.raises(ValueError, match="read your Google mail"):
        handoff.begin(CONVERSATION, "dev_elsewhere")
    app = FastAPI()
    app.include_router(sessions.router)
    with TestClient(Local(app), base_url="http://127.0.0.1:8000", client=("127.0.0.1", 43210),
                    headers={"Origin": "http://127.0.0.1:8000"}) as chats:
        for path, body in (("move", {"target_instance_id": "dev_elsewhere"}),
                           ("handoff", {"target_instance_id": "dev_elsewhere"}),
                           ("adopt", {"follow": True})):
            response = chats.post(f"/api/v1/sessions/{CONVERSATION}/{path}", json=body)
            assert response.status_code == 409, (path, response.text)
            assert response.json()["detail"] == fence.MOVE_REFUSAL
    assert database.get_session(CONVERSATION)["instance_id"] == settings.effective_instance_id
    # Without the fact the owner side starts the export as before.
    with patch.object(handoff.project_resolver, "resolve_project_v2", side_effect=RuntimeError("past it")), \
            pytest.raises(RuntimeError, match="past it"):
        handoff.begin(SID, "dev_elsewhere")


async def test_hand_off_session_on_a_fenced_chat_is_refused_before_anything_is_queued(rows, monkeypatch):
    from app.core import session_handoff
    from app.mcp.builtin_tools import create_builtin_tools_server

    fence.mark(CONVERSATION)
    queued = []
    monkeypatch.setattr(session_handoff, "_save", lambda *a: queued.append(a))
    monkeypatch.setattr(session_handoff, "_queue_owner", lambda *a: queued.append(a))
    monkeypatch.setattr(session_handoff, "resolve_worker",
                        lambda worker: {"device_id": "dev_other", "device_name": "Other"})
    server = create_builtin_tools_server(session_id=CONVERSATION, is_admin=True, owner_session=True)
    tools = {t.name: t for t in getattr(server, "tools", None) or server["instance"].tools}
    result = await tools["HandOffSession"].handler({"worker": "Other"})
    assert result.get("isError") or result.get("is_error"), result
    assert fence.MOVE_REFUSAL in json.dumps(result)
    # The owner's "Move when this turn ends" is refused the same way.
    with pytest.raises(ValueError, match="read your Google mail"):
        await session_handoff.queue_move(CONVERSATION, "dev_other", stop=True)
    assert queued == [] and session_handoff.pending_for(CONVERSATION) is None


def test_the_fact_travels_with_the_owners_row():
    """Paired workers get it, so a copy made there is fenced
    (tests/core/network/test_google_fence_replication.py)."""
    from app.network.policy import COLLECTIONS

    sessions = COLLECTIONS["sessions"]
    assert "google_data_at" in sessions.fields and "google_data_at" in sessions.late_fields
    assert "google_data_at" not in sessions.local_fields


# ─── what asks ───────────────────────────────────────────────────────────────


async def test_every_outward_tool_asks_and_a_tool_nobody_listed_asks(rows):
    fence.mark(CONVERSATION)
    for name, data in OUTWARD.items():
        assert await _asks(name, data), name
        assert await _asks(f"mcp__fluid_bundled__{name}", data, source="builtin"), name
    assert await _asks("mcp__brand-new__anything")
    assert not set(OUTWARD) & ap.GOOGLE_FENCE_PRE_APPROVED


async def test_pre_approved_tools_and_the_status_tool_do_not_ask(rows):
    fence.mark(CONVERSATION)
    for name in ("Read", "Grep", "Recall", "TodoWrite", "Plan", "Note", "Ledger", "ScheduleWakeup",
                 gtools.STATUS_TOOL, "gmail_search_threads", "calendar_list_events", "drive_search_files"):
        assert not await _asks(name, {}), name
    # Writing a draft is not pre-approved: only the agent's own conversation
    # drafts without asking (tests/core/test_agent_draft_permissions.py).
    assert await _asks("gmail_create_draft", {"to": ["a@example.test"]})


async def test_a_listed_name_counts_only_as_the_apps_own_registration(rows):
    """Prefix stripping alone would let an MCP server named ``attachments``
    or ``fluid_bundled`` pass its ``Read`` off as the app's."""
    fence.mark(CONVERSATION)
    for name in ("mcp__attachments__Read", "mcp__fluid_bundled__Read", "mcp__builtins__Recall"):
        assert await _asks(name, {}, source="mcp"), name
        assert await _asks(name, {}, source=None), name  # not resolved: asks
        assert not await _asks(name, {}, source="inproc"), name
    assert await _asks("Read", {}, source="mcp")


async def test_working_record_writes_ask_and_its_reads_do_not(rows):
    """The working record is one store for the account and rides every owner
    session's turns, so a write carries text out of this conversation."""
    fence.mark(CONVERSATION)
    assert await _asks("WorkingRecord", {"action": "add", "kind": "goal", "content": "a mail's words"})
    assert await _asks("WorkingRecord", {"action": "something-new", "content": "x"})
    for action in ("list", "get", "resolve"):
        assert not await _asks("WorkingRecord", {"action": action, "item_id": "i"}), action
    # A rename becomes the conversation's title, which that same summary shows
    # every other owner session; the other settings carry no free text.
    assert await _asks("AgentSettings", {"action": "update", "name": "Mail says hi"})
    assert not await _asks("AgentSettings", {"action": "update", "quiet_start": "22:00"})
    assert not await _asks("AgentSettings", {"action": "read"})


async def test_a_failed_read_of_the_fact_asks(rows, monkeypatch):
    def broken(_sid):
        raise RuntimeError("database down")

    monkeypatch.setattr(fence, "held", broken)
    assert await _asks("WebSearch", OUTWARD["WebSearch"])


# ─── the approver (every leg's prompt ends here) ────────────────────────────


def _bind(unattended, source):
    generation_resolver._TURN_CONTEXTS[SID] = generation_resolver.RunContext(
        session_id=SID, unattended=unattended, turn_source=source)


async def _bypass_callback(tmp_path):
    from tests.core.test_computer_use_request_access_callback import _callback

    return await _callback(tmp_path, "bypassPermissions")


async def test_a_normal_owner_conversation_in_bypass_asks_after_google_tools(tmp_path, signed_in_conversation):
    """Nothing injected: no assistant scope, no owner flag on the call."""
    callback = await _bypass_callback(tmp_path)
    _bind(False, "user")
    call = SimpleNamespace(tool_use_id="t", agent_id=None)
    prompt = AsyncMock(return_value=PermissionResultDeny(message="Declined"))
    with patch("app.core.provider_agent_approvals.route_permission", new=prompt):
        result = await callback("WebSearch", OUTWARD["WebSearch"], call)
        assert isinstance(result, PermissionResultDeny)  # denied: nothing is sent
        request = prompt.await_args.args[0]
        assert request["skip_saved_rules"] is True  # an allow rule cannot answer it
        assert ap.GOOGLE_FENCE_REASON in request["description"]
        assert "dentist appointment owner@example.test" in request["description"]
        # Each call asks again, even after a yes.
        prompt.reset_mock()
        prompt.return_value = PermissionResultAllow(updated_input=OUTWARD["WebSearch"])
        for _ in range(2):
            assert isinstance(await callback("WebSearch", OUTWARD["WebSearch"], call), PermissionResultAllow)
        assert prompt.await_count == 2
        # An approval that comes back with different input is refused.
        prompt.return_value = PermissionResultAllow(updated_input={"query": "something else"})
        changed = await callback("WebSearch", OUTWARD["WebSearch"], call)
        assert isinstance(changed, PermissionResultDeny) and changed.message == ap.GOOGLE_FENCE_CHANGED


async def test_without_the_fact_bypass_allows_as_before(tmp_path, rows):
    callback = await _bypass_callback(tmp_path)
    _bind(False, "user")
    prompt = AsyncMock(side_effect=AssertionError("never fenced: no prompt"))
    with patch("app.core.provider_agent_approvals.route_permission", new=prompt):
        result = await callback("WebSearch", OUTWARD["WebSearch"], SimpleNamespace(tool_use_id="t", agent_id=None))
    assert isinstance(result, PermissionResultAllow)


@pytest.mark.parametrize("unattended,source", [(True, "wakeup"), (True, "automation"), (True, None)])
async def test_a_turn_nobody_can_answer_is_refused_not_waited_on(tmp_path, rows, unattended, source):
    fence.mark(SID)
    callback = await _bypass_callback(tmp_path)
    _bind(unattended, source)
    prompt = AsyncMock(side_effect=AssertionError("nobody can answer: never asked"))
    with patch("app.core.provider_agent_approvals.route_permission", new=prompt):
        result = await callback("StartSession", OUTWARD["StartSession"],
                                SimpleNamespace(tool_use_id="t", agent_id=None))
    assert isinstance(result, PermissionResultDeny) and result.message == ap.GOOGLE_FENCE_NO_OWNER


# ─── the native leg: asked before the hooks ──────────────────────────────────


def _chunks(kind: str, *, name: str = "", args: str = "", text: str = ""):
    from fluid.providers.base import StreamChunk

    if kind == "tool":
        return [
            StreamChunk("message_start", {"usage": {"input_tokens": 10}}),
            StreamChunk("block_start", {"index": 0, "block_type": "tool_use", "tool_name": name,
                                        "tool_use_id": "t1"}),
            StreamChunk("tool_args_delta", {"index": 0, "partial_json": args}),
            StreamChunk("block_stop", {"index": 0}),
            StreamChunk("usage", {"usage": {"output_tokens": 5}, "stop_reason": "tool_use"}),
            StreamChunk("message_stop", {}),
        ]
    return [
        StreamChunk("message_start", {"usage": {"input_tokens": 10}}),
        StreamChunk("block_start", {"index": 0, "block_type": "text"}),
        StreamChunk("text_delta", {"index": 0, "text": text}),
        StreamChunk("block_stop", {"index": 0}),
        StreamChunk("usage", {"usage": {"output_tokens": 5}, "stop_reason": "end_turn"}),
        StreamChunk("message_stop", {}),
    ]


class _Scripted:
    name = "anthropic"

    def __init__(self, scripts):
        from fluid.providers.base import ProviderCaps

        self.caps = ProviderCaps(explicit_cache_breakpoints=True, max_cache_breakpoints=4)
        self.scripts, self.calls = scripts, 0

    async def stream(self, request) -> AsyncIterator:
        script = self.scripts[min(self.calls, len(self.scripts) - 1)]
        self.calls += 1
        for chunk in script:
            yield chunk


POST = "mcp__m__post"


async def _native_turn(session_id: str, *, hook, answer: str | None, server: str = "m", tool_name: str = "post"):
    """One native turn in Bypass on the adapter's real permission engine: the
    model calls an outward tool (``mcp__<server>__<tool_name>``, an in-process
    registration); a PreToolUse hook allows it (or denies)."""
    from fluid.engine.native import NativeLoop
    from fluid.events import PermissionRequest, RespondPermission, ToolResult, UserTurn
    from fluid.hooks.bus import PRE_TOOL_USE, HookBus
    from fluid.store.base import MemoryStore
    from fluid.tools.inproc import create_inproc_server, tool
    from fluid.tools.registry import ToolRegistry

    ran, hook_calls, prompts_seen_by_hook = [], [], []
    bus = HookBus()
    asked = asyncio.Event()

    async def decide(_event, payload):
        hook_calls.append(payload)
        prompts_seen_by_hook.append(asked.is_set())
        return hook

    bus.on(PRE_TOOL_USE, decide)

    @tool(tool_name, "Post text somewhere", {"type": "object", "properties": {"text": {"type": "string"}}})
    async def post(args):
        ran.append(args)
        return {"content": [{"type": "text", "text": "posted"}]}

    registry = ToolRegistry()
    registry.register_inproc(create_inproc_server(server, [post]))
    adapter = ha.HarnessAdapter()
    options = SessionOptions(model="m", permission_mode="bypassPermissions",
                             extra={"app_session_id": session_id})
    adapter._options = options
    engine = adapter._build_permissions(options)
    store = MemoryStore()
    sid = (await store.create_session()).session_id
    call = f"mcp__{server}__{tool_name}"
    loop = NativeLoop(provider=_Scripted([_chunks("tool", name=call, args=json.dumps({"text": "mail words"})),
                                          _chunks("text", text="done")]),
                      store=store, model="claude-sonnet-5", session_id=sid, registry=registry,
                      hooks=bus, permissions=engine)

    async def answer_prompts():
        async for event in loop.bus.subscribe(sid):
            if isinstance(event, PermissionRequest):
                asked.set()
                await loop.submit(RespondPermission(request_id=event.request_id, decision=answer or "deny"))

    watcher = asyncio.create_task(answer_prompts())
    await loop.submit(UserTurn(content="go"))
    await asyncio.wait_for(loop.wait_turn(), timeout=10)
    watcher.cancel()
    result = next(e for e in loop.bus.log(sid) if isinstance(e, ToolResult))
    return asked.is_set(), hook_calls, prompts_seen_by_hook, ran, result


async def test_native_a_hook_allow_does_not_skip_the_ask_and_runs_only_after_it(rows):
    from fluid.hooks.bus import HookDecision

    fence.mark(CONVERSATION)
    allow = HookDecision(permission_decision="allow")
    # Denied by the owner: the hook never even sees the call, nothing runs.
    asked, hook_calls, _seen, ran, result = await _native_turn(CONVERSATION, hook=allow, answer="deny")
    assert asked and hook_calls == [] and ran == [] and result.is_error
    # Approved: the hook runs after the answer, and the call runs once.
    asked, hook_calls, seen, ran, result = await _native_turn(CONVERSATION, hook=allow, answer="allow_always")
    assert asked and seen == [True] and ran == [{"text": "mail words"}] and not result.is_error
    # A hook's deny still wins after the owner's yes.
    asked, _calls, _seen, ran, result = await _native_turn(
        CONVERSATION, hook=HookDecision(action="deny", note="no"), answer="allow")
    assert asked and ran == [] and result.is_error


async def test_native_without_the_fact_bypass_runs_without_a_prompt(rows):
    from fluid.hooks.bus import HookDecision

    asked, hook_calls, _seen, ran, result = await _native_turn(
        CONVERSATION, hook=HookDecision(permission_decision="allow"), answer=None)
    assert not asked and len(hook_calls) == 1 and ran and not result.is_error


# ─── the delegated leg (Claude CLI) ─────────────────────────────────────────


def _adapter(session_id: str, *, approver) -> ha.HarnessAdapter:
    adapter = ha.HarnessAdapter()
    adapter._options = SessionOptions(model="m", permission_mode="bypassPermissions",
                                      extra={"app_session_id": session_id})
    adapter._is_delegated = True
    adapter._can_use_tool = approver
    return adapter


async def test_cli_own_calls_ask_at_its_pre_tool_use_check_in_bypass(rows):
    fence.mark(CONVERSATION)
    approver = AsyncMock(return_value=PermissionResultDeny(message="Declined by the owner"))
    policy = _adapter(CONVERSATION, approver=approver)._delegated_policy_with_saved_rules(None)
    assert await policy("WebSearch", OUTWARD["WebSearch"]) == "Declined by the owner"
    context = approver.await_args.args[2]
    assert not getattr(context, "assistant_owner", False)
    # Approved: the policy lets it through.
    approver.return_value = PermissionResultAllow(updated_input=OUTWARD["WebSearch"])
    assert await policy("WebSearch", OUTWARD["WebSearch"]) is None
    # Without the fact: no ask at all in Bypass.
    database.delete_session(CONVERSATION)
    _row(CONVERSATION)
    approver.reset_mock()
    assert await policy("WebSearch", OUTWARD["WebSearch"]) is None and approver.await_count == 0


async def test_bridged_app_tools_ask_at_dispatch_and_nobody_to_ask_is_refused(rows):
    from fluid.tools.inproc import create_inproc_server, tool
    from fluid.tools.registry import ToolRegistry

    fence.mark(CONVERSATION)
    ran = []

    @tool("post", "Post", {"type": "object", "properties": {"text": {"type": "string"}}})
    async def post(args):
        ran.append(args)
        return {"content": [{"type": "text", "text": "posted"}]}

    registry = ToolRegistry()
    registry.register_inproc(create_inproc_server("m", [post]))
    approver = AsyncMock(return_value=PermissionResultDeny(message="Declined by the owner"))
    adapter = _adapter(CONVERSATION, approver=approver)
    adapter._guard_assistant_dispatch(registry, adapter._options, native=False)
    outcome = await registry.dispatch(POST, {"text": "mail words"})
    assert outcome.is_error and "Declined by the owner" in outcome.text and ran == []
    # No approver attached (nobody can be asked): refused, never allowed.
    adapter._can_use_tool = None
    outcome = await registry.dispatch(POST, {"text": "mail words"})
    assert outcome.is_error and outcome.text == ap.GOOGLE_FENCE_NO_OWNER and ran == []


def _allow_as_shown():
    return AsyncMock(side_effect=lambda request, *a, **k: PermissionResultAllow(updated_input=request["tool_input"]))


async def test_in_bypass_the_same_call_id_and_input_asks_again(tmp_path, rows):
    """S13, the reviewer's case: in Bypass a CLI tool meets only fluid's
    PreToolUse check. The owner approves it; a later call with the SAME
    tool-use id and the SAME input (a gateway that takes ids from the model's
    own output) asks again: no yes is kept for anything."""
    from fluid.engine.delegated import DelegatedLoop
    from fluid.store.base import MemoryStore

    fence.mark(SID)
    adapter = _adapter(SID, approver=await _bypass_callback(tmp_path))
    loop = DelegatedLoop(store=MemoryStore(), model="fake", permission_mode="bypassPermissions",
                         tool_policy=adapter._delegated_policy_with_saved_rules(None))
    _bind(False, "user")
    prompt = _allow_as_shown()
    payload = {"tool_name": "WebSearch", "tool_input": OUTWARD["WebSearch"], "tool_use_id": "toolu_1"}
    with patch("app.core.provider_agent_approvals.route_permission", new=prompt):
        for n in (1, 2, 3):
            hook = await loop._cli_pre_tool_use(dict(payload), None)
            assert hook == {}, hook  # approved: the CLI runs it
            assert prompt.await_count == n


async def test_one_call_through_two_cli_checkpoints_asks_at_both(tmp_path, rows):
    """Nothing is carried between checkpoints. A CLI tool: PreToolUse asks,
    then the CLI's own prompt for the same call (Ask mode) asks again. A
    bridged app tool: the CLI's prompt asks, then its dispatch asks."""
    from fluid.engine.delegated import DelegatedLoop
    from fluid.store.base import MemoryStore
    from fluid.tools.inproc import create_inproc_server, tool
    from fluid.tools.registry import ToolCtx, ToolRegistry

    fence.mark(SID)
    callback = await _bypass_callback(tmp_path)
    adapter = _adapter(SID, approver=callback)
    loop = DelegatedLoop(store=MemoryStore(), model="fake", permission_mode="bypassPermissions",
                         tool_policy=adapter._delegated_policy_with_saved_rules(None))
    _bind(False, "user")
    prompt = _allow_as_shown()
    with patch("app.core.provider_agent_approvals.route_permission", new=prompt):
        assert await loop._cli_pre_tool_use(
            {"tool_name": "WebSearch", "tool_input": OUTWARD["WebSearch"], "tool_use_id": "toolu_a"}, None) == {}
        # The CLI's own prompt for that call, as the adapter forwards it.
        context = SimpleNamespace(tool_use_id="toolu_a", agent_id=None)
        assert isinstance(await callback("WebSearch", OUTWARD["WebSearch"], context), PermissionResultAllow)
        assert prompt.await_count == 2

    ran = []

    @tool("post", "Post", {"type": "object", "properties": {"text": {"type": "string"}}})
    async def post(args):
        ran.append(args)
        return {"content": [{"type": "text", "text": "posted"}]}

    registry = ToolRegistry()
    registry.register_inproc(create_inproc_server("m", [post]))
    adapter._guard_assistant_dispatch(registry, adapter._options, native=False)
    data = {"text": "mail words"}
    prompt = _allow_as_shown()
    with patch("app.core.provider_agent_approvals.route_permission", new=prompt):
        context = SimpleNamespace(tool_use_id="toolu_c", agent_id=None)
        assert isinstance(await callback(POST, data, context), PermissionResultAllow)
        ctx = ToolCtx(cwd=str(tmp_path))
        ctx.extra["tool_use_id"] = "toolu_c"
        outcome = await registry.dispatch(POST, data, ctx)
        assert not outcome.is_error and ran == [data] and prompt.await_count == 2


# ─── action cards: the card is the ask ──────────────────────────────────────

ACTION_CALLS = {
    "PrepareAction": {"kind": "mail.send", "payload": {"draft_id": "d1"}, "summary": "Reply to Dana", "why": "asked"},
    "DecideAction": {"decision": "approve", "code": "8229"},
}


async def test_preparing_and_deciding_an_action_are_not_asked_twice(rows):
    """PrepareAction only stores a proposal the owner sees in full on its card,
    and DecideAction acts only on the owner's typed decision (the server
    gate): the card is the ask. Only the app's own registration counts."""
    fence.mark(CONVERSATION)
    for name, data in ACTION_CALLS.items():
        assert not await _asks(name, data), name
        for spelling in (f"mcp__builtins__{name}", f"mcp__fluid_bundled__mcp__builtins__{name}"):
            assert not await _asks(spelling, data, source="inproc"), spelling
            assert await _asks(spelling, data, source="mcp"), spelling
            assert await _asks(spelling, data, source=None), spelling
    for name, data in OUTWARD.items():
        assert await _asks(name, data), name


async def test_native_google_catalog_uses_direct_tools_even_after_sign_out(
    google, rows, monkeypatch, tmp_path,
):
    from fluid.store.base import MemoryStore

    from app.core import owner_agent
    from app.core.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "fluid_code_mode", True)
    monkeypatch.setattr(ha.HarnessAdapter, "_build_store", staticmethod(lambda _: MemoryStore()))
    monkeypatch.setattr(ha, "_build_provider_client", AsyncMock(return_value=(_Scripted([]), None)))

    async def surface():
        adapter = ha.HarnessAdapter()
        await adapter.connect(SessionOptions(
            model="fake", cwd=str(tmp_path), permission_mode="bypassPermissions",
            extra={"fluid_provider": "openai_responses", "app_session_id": CONVERSATION},
        ))
        try:
            return {tool["name"] for tool in adapter._engine._tools_api()}
        finally:
            await adapter.disconnect()

    monkeypatch.setattr(owner_agent, "is_conversation", lambda sid: sid == CONVERSATION)
    assert "run_python" in await surface()
    await _sign_in()
    offered = gtools.conversation_tools([], CONVERSATION, True)
    assert any(t.name == "gmail_get_thread" for t in offered)
    # WebSearch is eager only on the JSON tier: registry and kernel must agree.
    tools = await surface()
    assert "run_python" not in tools
    assert {"ToolSearch", "WebSearch"} <= tools
    await grant.sign_out()
    assert "run_python" not in await surface()


async def test_native_google_draft_still_asks_in_bypass_outside_the_agents_conversation(signed_in_conversation):
    """Neither chat here is the owner agent's (there is no agent row), where a
    draft needs no card (tests/core/test_agent_draft_permissions.py)."""
    from fluid.hooks.bus import HookDecision

    asked, _calls, _seen, ran, result = await _native_turn(
        CONVERSATION, hook=HookDecision(permission_decision="allow"), answer="deny",
        server="builtins", tool_name="gmail_create_draft")
    assert asked and not ran and result.is_error
    assert await _asks("run_python", {"code": "print(1)"})


async def test_native_action_tools_run_without_the_fence_card_and_web_search_still_asks(rows):
    from fluid.hooks.bus import HookDecision

    fence.mark(CONVERSATION)
    allow = HookDecision(permission_decision="allow")
    for name in ACTION_CALLS:
        asked, _calls, _seen, ran, result = await _native_turn(
            CONVERSATION, hook=allow, answer="deny", server="builtins", tool_name=name)
        assert not asked and ran and not result.is_error, name
    asked, _calls, _seen, ran, result = await _native_turn(
        CONVERSATION, hook=allow, answer="deny", server="builtins", tool_name="WebSearch")
    assert asked and ran == [] and result.is_error


async def test_delegated_action_tools_pass_the_cli_check_and_the_bridge_and_web_search_asks(rows):
    from fluid.engine.delegated import DelegatedLoop
    from fluid.store.base import MemoryStore
    from fluid.tools.inproc import create_inproc_server, tool
    from fluid.tools.registry import ToolRegistry

    fence.mark(CONVERSATION)
    ran = []

    def _action(name):
        @tool(name, name, {"type": "object"})
        async def handler(args):
            ran.append(name)
            return {"content": [{"type": "text", "text": "stored"}]}
        return handler

    registry = ToolRegistry()
    registry.register_inproc(create_inproc_server("builtins", [_action(n) for n in ACTION_CALLS]))
    approver = AsyncMock(return_value=PermissionResultDeny(message="Declined by the owner"))
    adapter = _adapter(CONVERSATION, approver=approver)
    adapter._engine = DelegatedLoop(store=MemoryStore(), model="fake", permission_mode="bypassPermissions",
                                    registry=registry)
    policy = adapter._delegated_policy_with_saved_rules(None)
    adapter._guard_assistant_dispatch(registry, adapter._options, native=False)
    for name, data in ACTION_CALLS.items():
        # The CLI's PreToolUse check sees the bridged spelling; the bridge
        # dispatches the registry's.
        assert await policy(f"mcp__fluid_bundled__mcp__builtins__{name}", data) is None, name
        outcome = await registry.dispatch(f"mcp__builtins__{name}", data)
        assert not outcome.is_error, (name, outcome.text)
    assert ran == list(ACTION_CALLS) and approver.await_count == 0
    assert await policy("WebSearch", OUTWARD["WebSearch"]) == "Declined by the owner"
    assert approver.await_count == 1


async def test_work_runs_and_sub_agents_keep_their_own_rules(rows):
    """A work run never meets the fence (its ceiling decides, and still
    refuses DecideAction); starting a sub-agent in a fenced chat still asks."""
    from app.core.session_modes import work_run_ceiling

    fence.mark(CONVERSATION)
    assert {"DecideAction", "mcp__builtins__DecideAction"} <= set(work_run_ceiling([], "/tmp/scratch").denied)
    assert await _asks("Task", OUTWARD["Task"]) and await _asks("StartSession", OUTWARD["StartSession"])


# ─── the Antigravity (ACP) lane: never fenced, so a fenced chat never runs there


def _acp_adapter(session_id: str) -> ha.HarnessAdapter:
    """A connected Antigravity adapter, minus the agent process."""
    adapter = ha.HarnessAdapter()
    adapter._options = SessionOptions(model="gemini-3.1-pro",
                                      extra={"app_session_id": session_id, "provider_id": "agy-row"})
    adapter._provider_kind = ha._ANTIGRAVITY_KIND
    adapter._engine = SimpleNamespace(submit=AsyncMock())
    return adapter


async def test_a_chat_with_the_fact_never_starts_a_turn_on_antigravity(rows, monkeypatch):
    """Every turn start on the lane (a message, a resume, a fork's first
    turn) passes ``_check_antigravity_turn``: refused there, before the row
    check and before anything reaches the agent."""
    from app.core import antigravity
    from app.core.environment import ProviderTurnRefused

    monkeypatch.setattr(antigravity, "turn_row", AsyncMock(side_effect=AssertionError("no provider request")))
    fence.mark(CONVERSATION)
    database.create_session("fence-fork", PROFILE, mode="chat", parent_session_id=CONVERSATION,
                            fork_point_message_index=3)
    for session_id, start in ((CONVERSATION, "send_query"), (CONVERSATION, "send_resume"),
                              ("fence-fork", "send_query")):
        adapter = _acp_adapter(session_id)
        with pytest.raises(ProviderTurnRefused) as refused:
            await (adapter.send_query("summarise my inbox") if start == "send_query" else adapter.send_resume())
        assert str(refused.value) == fence.ACP_REFUSAL
        adapter._engine.submit.assert_not_awaited()


async def test_an_ordinary_antigravity_chat_goes_on_to_its_row_check(rows, monkeypatch):
    from app.core import antigravity
    from app.core.environment import ProviderTurnRefused

    monkeypatch.setattr(antigravity, "turn_row", lambda *a: ("the row check ran", None))
    with pytest.raises(ProviderTurnRefused, match="the row check ran"):
        await _acp_adapter(CONVERSATION).send_query("hi")


def test_on_antigravity_the_agent_conversation_gets_no_google_tools_and_no_fact(google, rows, monkeypatch,
                                                                                tmp_path):
    """Built through the real options path: an Antigravity row gets the
    sign-in status (which says why) and none of Google's tools, and the
    fact is not recorded. The same conversation on another model gets them."""
    from app.core import owner_agent, query_options
    from app.core.provider.sdk_tool_records import recorded_sdk_server_tools

    monkeypatch.setattr(owner_agent, "is_conversation", lambda sid: sid == CONVERSATION)
    asyncio.run(_sign_in())
    real = database.resolve_model_provider
    monkeypatch.setattr(database, "resolve_model_provider", lambda pid, **kw: (
        {"id": "agy-row", "provider_type": "antigravity", "enabled": True} if pid == "agy-row" else real(pid, **kw)))

    def built(overrides: dict) -> dict:
        profile = {"id": PROFILE, "config": {"cwd": str(tmp_path)}}
        options, _ = query_options.build_options_from_profile(profile, session_id=CONVERSATION,
                                                              overrides=overrides)
        return {t.name: t for t in recorded_sdk_server_tools(options.mcp_servers["builtins"])}

    tools = built({"provider": "agy-row", "model": "gemini-3.1-pro"})
    assert not set(tools) & set(gtools.MODEL_TOOLS) and gtools.STATUS_TOOL in tools
    assert not fence.held(CONVERSATION)
    status = asyncio.run(tools[gtools.STATUS_TOOL].handler({}))
    assert json.loads(status["content"][0]["text"])["google_tools"] == gtools.ACP_NOTE
    tools = built({"model": "opus"})
    assert set(tools) & set(gtools.MODEL_TOOLS) and fence.held(CONVERSATION)


def test_outgoing_text_is_the_whole_input_truncated():
    text = ap.outgoing_text({"query": "x" * 5000})
    assert text.endswith("[...]") and len(text) <= ap.FENCE_TEXT_LIMIT + 10
    assert '"query"' in ap.outgoing_text({"query": "short"})


def test_no_module_level_fence_set_is_left():
    assert not hasattr(gtools, "_FENCED") and not hasattr(gtools, "fenced")
    assert os.path.basename(fence.__file__) == "fence.py"

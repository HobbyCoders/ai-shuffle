"""What a disabled or deleted API key can still start, and whose request each turn is.

The key is changed through its admin routes and requests come from their real
producers. Only the provider is fake.
"""
from __future__ import annotations

import asyncio
import hashlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core import api_user_scope, session_runtime, turn_manager, turn_scheduler
from app.core.provider import session_admission
from app.core.task_registry import task_registry
from app.db import database, session_events, turns
from tests.core.test_send_steering import _Adapter, _live_runtime, _pooled
from tests.core.test_session_runtime import _runtime_env
from tests.core.test_voice_bridge import _stop_bridges as _stop_bridges
from tests.core.test_voice_bridge import fake_sockets as fake_sockets
from tests.core.test_voice_call_access_end import KEY, KEY_ID, SID, _cleaned_up, _tool, _until
from tests.core.test_voice_call_access_end import env as env
from tests.core.test_voice_call_access_end import waiting as waiting

pytestmark = pytest.mark.asyncio

OWNER = {"user_id": "admin"}
BY_KEY = {"api_user_id": KEY_ID, "user_id": KEY_ID}


@pytest.fixture(autouse=True)
def _clean_state():
    def reset():
        task_registry.reset_all()
        session_runtime._live_runtimes.clear()
        turn_scheduler._batch_kick_tasks.clear()
        turn_scheduler._delivered_held.clear()
        turn_manager.register_kick(None)
        session_admission.clear()
    reset()
    yield
    reset()


@pytest.fixture
def kicks(monkeypatch):
    kicked = []
    monkeypatch.setattr(turn_scheduler, "kick", kicked.append)
    return kicked


def _chat(sid=SID, *, key=KEY_ID, **fields):
    return database.create_session(sid, "caller", api_user_id=key, model="opus", is_active=True,
                                   **{"mode": "chat", **fields})


def _ran(sid, prompt="work", payload=None, source="user", state="completed"):
    """A turn that has run, or with ``state="running"`` still does."""
    turn = turns.enqueue_turn(sid, source, prompt=prompt, profile_id="caller", payload=payload)
    assert turns.start_turn(turn["id"], None, "runner")
    if state != "running":
        turns.settle_turn(turn["id"], state)
    return turns.get_turn(turn["id"])


def _holds(turn):
    """The chat's lease as the runtime that runs ``turn`` holds it."""
    lease = session_admission.Lease(turn["session_id"])
    lease.owner_asked = api_user_scope.owner_asked(turn["payload"], turn["source"])
    session_admission._holders[turn["session_id"]] = lease


async def _start(sid):
    """Start the chat's queued turns in order: ``[(API user, prompt)]`` of those that ran."""
    started = []

    async def pump(**kwargs):
        started.append((kwargs["api_user_id"], kwargs["prompt"]))
        yield {"type": "done", "metadata": {}}

    for turn in turns.get_queued_turns(sid):
        with _runtime_env(pump=pump):
            await session_runtime.SessionRuntime(turn).execute()
    assert turns.get_queued_turns(sid) == []
    return started


def _unsent(sid):
    return [event["payload"]["content"] for event in session_events.get_events(sid)
            if event["event_type"] == "message.user" and event["payload"].get("not_sent")]


# -- the owner's own messages in the chat of a key that is off ---------------

async def _typed():
    turns.enqueue_turn(SID, "user", prompt="mine", profile_id="caller", payload=OWNER)


async def _spoken():
    from app.core.voice_stream import delegate_to_selected_model
    await delegate_to_selected_model(SID, "mine", on_submitted=AsyncMock(), caller="owner")


async def _answer():
    from app.core.user_question_handler import UserQuestionHandler
    handler = UserQuestionHandler()
    await handler.post_question(request_id="q-1", tool_use_id="tu", session_id=SID,
                                questions=[{"question": "Color?"}], broadcast_func=AsyncMock())
    assert await handler.respond("q-1", SID, {"Color?": "blue"}, sender=OWNER)


async def _agent_message():
    _chat("other", key=None)
    _ran("other", payload=OWNER, state="running")
    assert await turn_scheduler.on_agent_message(SID, "other", "mine")


async def _pr_watch():
    from app.core import pr_watch
    from app.db import pr_watches
    watch = pr_watches.create(owner="admin", worker_id="here", repo="o/r", pr_number=1, pr_url=None,
                              pr_title=None, session_id=SID)
    assert (await pr_watch._wake(watch, [], "fix", 1))[0]


async def _confirmation():
    from app.core import owner_confirm
    await owner_confirm._wake(SID, "The owner approved this request", command_id="approval-answered-1")


async def _handoff_notice():
    from app.core.session_handoff import FAILED_COMMAND_PREFIX, notice_payload
    turn_manager.submit(SID, "wakeup", prompt="the move failed", profile_id="caller",
                        payload=notice_payload(SID, FAILED_COMMAND_PREFIX + "h", False))


async def _limit_resume():
    from app.core import limit_resume
    row = {"id": "w", "session_id": SID, "profile_id": "caller", "project_id": None, "stop_seq": None}
    assert await limit_resume._resume_chat(row, {})


async def _timer():
    from app.core import wakeup_service
    row = await wakeup_service.schedule(session_id=SID, profile_id="caller", project_id=None,
                                        prompt="mine", delay_seconds=3600)
    await wakeup_service._fire(row)


async def _held_note():
    await turn_scheduler.promote_held_peer_messages(SID, "[held] mine", released=True)


KEY_OFF = ("disable", "delete")


@pytest.mark.parametrize("how", KEY_OFF)
@pytest.mark.parametrize("send, by_name", [
    (_typed, True), (_spoken, True), (_answer, True), (_agent_message, False),
    (_pr_watch, False), (_confirmation, False), (_handoff_notice, False), (_limit_resume, False), (_timer, False),
    (_held_note, False)], ids=lambda value: getattr(value, "__name__", "").strip("_"))
async def test_every_message_of_the_owner_runs(env, kicks, monkeypatch, send, by_name, how):
    """What the owner types, says or answers runs as the owner (``by_name``)."""
    from app.core import session_orchestration

    monkeypatch.setattr(session_orchestration, "_principal", lambda sid: None)
    _chat()
    _ran(SID, payload=BY_KEY)
    await env.change(how)
    await send()
    (who, _), = await _start(SID)
    assert who == (None if by_name else KEY_ID)
    assert _unsent(SID) == []


# -- a deleted key ----------------------------------------------------------

async def test_a_deleted_key_is_gone_and_its_chats_stay_its_own(env):
    from app.core import api_user_scope
    from app.db.base import get_db

    _chat()
    database.update_api_user(KEY_ID, username="key", password_hash="hash")
    database.set_user_credential_policy(KEY_ID, "fal_api_key", "optional")
    await env.change("delete")
    row = database.get_session(SID)
    assert row["api_user_id"] == KEY_ID and api_user_scope.turn_api_user_id({}, "user", row) == KEY_ID
    assert database.get_api_user(KEY_ID) is None
    assert KEY_ID not in [user["id"] for user in database.get_all_api_users()]
    assert database.get_api_user_by_key_hash(hashlib.sha256(KEY.encode()).hexdigest()) is None
    for again in ("delete", "disable", "rotate", {"is_active": True}):
        with pytest.raises(AssertionError, match="API user not found"):
            await env.change(again)
    assert database.update_api_user(KEY_ID, is_active=True) is None
    removed = database.get_api_user(KEY_ID, include_removed=True)
    assert removed["removed_at"] and not removed["is_active"] and not removed["profile_ids"]
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) AS n FROM user_credential_policies WHERE api_user_id = %s", (KEY_ID,))
        assert cursor.fetchone()["n"] == 0
    # Its name, username and key are free for another one.
    database.create_api_user("key-2", "Key", hashlib.sha256(KEY.encode()).hexdigest())
    database.update_api_user("key-2", username="key")
    assert database.get_api_user_by_key_hash(hashlib.sha256(KEY.encode()).hexdigest())["id"] == "key-2"


async def test_a_deleted_key_leaves_nothing_the_schema_would_cascade():
    import inspect
    import re

    from app.db import api_users, schema_postgres

    source = inspect.getsource(schema_postgres)
    tables = re.split(r"CREATE TABLE IF NOT EXISTS (\w+)", source)
    cascaded = {name for name, body in zip(tables[1::2], tables[2::2])
                if re.search(r"REFERENCES api_users\(id\) ON DELETE CASCADE", body)}
    assert cascaded == set(api_users._KEY_OWNED_TABLES)


# -- a key's requests that never ran ----------------------------------------

@pytest.mark.parametrize("how", KEY_OFF)
@pytest.mark.parametrize("source", ["user", "queue", "worktree", "api", "connector", "resume"])
async def test_a_waiting_request_does_not_start(env, kicks, how, source):
    _chat()
    turns.enqueue_turn(SID, source, prompt="too late", profile_id="caller", payload=BY_KEY)
    await env.change(how)
    assert await _start(SID) == []
    assert _unsent(SID) == ["too late"]


@pytest.mark.parametrize("caption", ["Please look at the red one", None])
async def test_a_waiting_spoken_request_does_not_start(env, kicks, caption):
    bridge, _ = await env.attach(mode="chat")
    if caption:
        await bridge._handle_event({"type": "conversation.item.input_audio_transcription.completed",
                                    "item_id": "i", "transcript": caption})
    await _tool(bridge, "submit_to_chat", request="Inspect the red item")
    await env.change("delete")
    assert await _start(SID) == []
    assert _unsent(SID) == [caption or "Inspect the red item"]


@pytest.mark.parametrize("change", ["rotate", {"is_active": True}], ids=["rotated", "enabled-again"])
async def test_a_waiting_request_starts_for_a_key_that_is_on(env, kicks, change):
    _chat()
    turns.enqueue_turn(SID, "user", prompt="work", profile_id="caller", payload=BY_KEY)
    if change != "rotate":
        await env.change("disable")
    await env.change(change)
    assert await _start(SID) == [(KEY_ID, "work")]


async def test_the_owners_message_behind_a_dropped_request_starts(env):
    """No claim sweep runs here, so only the drop itself can start it."""
    _chat()
    turns.enqueue_turn(SID, "user", prompt="theirs", profile_id="caller", payload=BY_KEY)
    mine = turns.enqueue_turn(SID, "user", prompt="mine", profile_id="caller", payload=OWNER)
    started = []

    async def pump(**kwargs):
        started.append((kwargs["api_user_id"], kwargs["prompt"]))
        yield {"type": "done", "metadata": {}}

    with _runtime_env(pump=pump), patch("app.core.task_registry.task_registry", task_registry):
        await env.change("delete")
        turn_scheduler.kick(SID)
        assert await _until(lambda: turns.get_turn(mine["id"])["state"] == "completed", 5)
        # Its lease is released after that.
        assert await _until(lambda: SID not in session_admission._holders and not session_admission._unattended, 5)
    assert started == [(None, "mine")]
    assert _unsent(SID) == ["theirs"]


# -- work that had started --------------------------------------------------

@pytest.mark.parametrize("how", KEY_OFF)
async def test_a_request_a_restart_put_back_goes_on(env, kicks, how):
    _chat()
    turn = _ran(SID, payload=BY_KEY, state="running")
    await env.change(how)
    assert turns.requeue_turn(turn["id"])
    assert await _start(SID) == [(KEY_ID, "work")]


@pytest.mark.parametrize("how", ["rotate", *KEY_OFF])
async def test_a_wake_of_the_keys_running_work_goes_on_as_the_key(env, kicks, how):
    _chat()
    _ran(SID, payload=BY_KEY)
    await env.change(how)
    await turn_scheduler._enqueue_context_wake(SID, "unpark", [], [], "after")
    assert [who for who, _ in await _start(SID)] == [KEY_ID]


SPOKEN = {"api_user_id": KEY_ID, "user_id": "admin"}  # On the owner's own call, in a chat of the key.


@pytest.mark.parametrize("asked", [OWNER, SPOKEN], ids=["typed", "spoken"])
@pytest.mark.parametrize("how", KEY_OFF)
async def test_the_owners_cut_off_turn_continues(env, kicks, asked, how):
    _chat()
    cut = _ran(SID, payload=asked)
    assert await turn_scheduler._maybe_auto_continue(SID, cut, {"terminal_reason": "needs_compaction"})
    await env.change(how)
    assert len(turns.get_queued_turns(SID)) == 2
    assert len(await _start(SID)) == 2


@pytest.mark.parametrize("how", KEY_OFF)
@pytest.mark.parametrize("asked, starts", [(OWNER, True), (BY_KEY, False)], ids=["owner", "key"])
async def test_a_worker_starts_while_its_requester_is_active(env, waiting, how, asked, starts):
    from app.core import task_dispatch

    database.create_project("p-1", "Project", None, "p-1")
    _chat(project_id="p-1")
    _ran(SID, payload=asked, state="running")
    await env.change(how)
    async with _cleaned_up():
        dispatch = asyncio.create_task(task_dispatch.dispatch_task_tool(
            {"prompt": "Look", "agent": "helper", "mode": "background"}, caller_session_id=SID))
        if starts:
            assert await _until(lambda: waiting.created or dispatch.done())
            assert not dispatch.done() or dispatch.result()["ok"], dispatch.result()
        else:
            assert "no longer active" in (await dispatch)["error"]
        dispatch.cancel()
        await asyncio.gather(dispatch, return_exceptions=True)
    assert waiting.created == ([KEY_ID] if starts else [])


# -- each turn runs for one requester ---------------------------------------

@pytest.mark.parametrize("live, queued, joins", [
    (OWNER, BY_KEY, 0), (BY_KEY, OWNER, 0), (OWNER, OWNER, 1), (BY_KEY, BY_KEY, 1),
    (SPOKEN, BY_KEY, 0), (BY_KEY, SPOKEN, 0), (OWNER, SPOKEN, 1), (SPOKEN, OWNER, 1)])
@pytest.mark.parametrize("source", ["user", "queue"])
async def test_only_the_live_turns_requester_joins_it(env, live, queued, joins, source):
    _chat()
    _live_runtime(SID, _ran(SID, payload=live, state="running"))
    turn = turns.enqueue_turn(SID, source, prompt="and this", profile_id="caller", payload=queued)
    with _pooled(adapter := _Adapter()):
        assert await session_runtime.try_steer_pending(SID) == joins
    assert [row for _, row in adapter.calls] == [turn["id"]] * joins
    assert [row["id"] for row in turns.get_queued_turns(SID)] == [turn["id"]]  # It waits; nothing is lost.


async def test_a_spoken_request_waits_for_its_own_turn(env, kicks):
    bridge, _ = await env.attach(mode="chat")
    _live_runtime(SID, _ran(SID, payload=OWNER, state="running"))
    with _pooled(adapter := _Adapter()):
        await _tool(bridge, "submit_to_chat", request="Do this")
    assert adapter.calls == []
    assert [turn["payload"]["api_user_id"] for turn in turns.get_queued_turns(SID)] == [KEY_ID]


# -- an answer is its sender's ----------------------------------------------

def _socket(by_key):
    from app.api.chat_ws_handler import ChatWebSocketHandler
    from app.core import mobile_tool_identity as identity

    who = (KEY_ID, KEY_ID, identity.principal("api_user", KEY_ID, "fake-api-key")) if by_key else (
        "admin", None, identity.principal("admin", "install", "local-transport:test"))
    handler = ChatWebSocketHandler(MagicMock(), "dev-1", *who)
    handler.send_json = AsyncMock(return_value=True)
    handler._authorize_mobile_session = AsyncMock(return_value=True)
    return handler


async def _reply(kind, request_id, *, by_key, route, monkeypatch):
    """Answer a card on the chat socket: here, through the worker that runs the
    chat, or through one from a build that names no sender."""
    from app.network import control

    handler = _socket(by_key)
    if route != "here":
        async def call(_device, action, body):
            if route == "older":
                body = {key: value for key, value in body.items() if key != "sender"}
            return await {"question": control._question, "permission": control._permission}[action](body, "peer")
        monkeypatch.setattr(control, "call", call)
        monkeypatch.setattr(control, "_require_owned", database.get_session)
        handler._network_owner = AsyncMock(return_value="peer")
    if kind == "question":
        await handler.handle_user_question_response(
            {"request_id": request_id, "session_id": SID, "answers": {"Color?": "blue"}})
    else:
        await handler.handle_permission_response({"request_id": request_id, "session_id": SID, "decision": "allow"})


async def _ask(**kwargs):
    from app.core.user_question_handler import user_question_handler
    await user_question_handler.post_question(
        request_id="q-1", tool_use_id="tu", session_id=SID, questions=[{"question": "Color?"}],
        broadcast_func=AsyncMock(), **kwargs)


@pytest.mark.parametrize("asked", [OWNER, BY_KEY], ids=["owner-asked", "key-asked"])
@pytest.mark.parametrize("by_key, route, runs_as", [
    (True, "here", KEY_ID), (True, "forwarded", KEY_ID), (True, "older", KEY_ID),
    (False, "here", None), (False, "forwarded", None)])
async def test_an_answer_runs_for_whoever_gave_it(env, kicks, monkeypatch, asked, by_key, route, runs_as):
    _chat()
    _ran(SID, payload=asked)
    await _ask()
    await _reply("question", "q-1", by_key=by_key, route=route, monkeypatch=monkeypatch)
    assert [who for who, _ in await _start(SID)] == [runs_as]


async def test_an_answer_waits_for_its_own_turn(env, kicks, monkeypatch):
    _chat()
    _live_runtime(SID, _ran(SID, payload=OWNER, state="running"))
    await _ask()
    with _pooled(adapter := _Adapter()):
        await _reply("question", "q-1", by_key=True, route="here", monkeypatch=monkeypatch)
    assert adapter.calls == []
    assert [turn["payload"]["api_user_id"] for turn in turns.get_queued_turns(SID)] == [KEY_ID]


@pytest.mark.parametrize("kind", ["question", "permission"])
@pytest.mark.parametrize("live, by_key, route, settled", [
    (OWNER, True, "here", False), (OWNER, True, "forwarded", False), (OWNER, True, "older", False),
    (OWNER, False, "here", True), (OWNER, False, "forwarded", True),
    (BY_KEY, True, "here", True), (BY_KEY, True, "older", True), (BY_KEY, False, "here", True)])
async def test_a_card_is_decided_by_its_requester(env, monkeypatch, kind, live, by_key, route,
                                                                 settled):
    from app.db import interactions

    _chat()
    _ran(SID, payload=live, state="running")
    payload = {"question": {"questions": [{"question": "Color?"}]},
               "permission": {"tool_name": "Bash", "tool_input": {"command": "ls"}}}[kind]
    row = interactions.create_interaction(SID, kind, {"request_id": "c-1", **payload}, 600)
    await _reply(kind, "c-1", by_key=by_key, route=route, monkeypatch=monkeypatch)
    assert interactions.get_interaction(row["id"])["state"] == ("answered" if settled else "pending")


@pytest.mark.parametrize("asked, settled", [(OWNER, False), (BY_KEY, True)])
async def test_a_spoken_yes_decides_only_for_the_callers_own_turn(env, kicks, asked, settled):
    from app.db import interactions

    bridge, _ = await env.attach()
    _ran(SID, payload=asked, state="running")
    row = interactions.create_interaction(SID, "permission", {
        "request_id": "c-1", "tool_name": "Bash", "tool_input": {"command": "ls"}}, 600)
    await _tool(bridge, "respond_approval", request_id="c-1", decision="allow")
    assert interactions.get_interaction(row["id"])["state"] == ("answered" if settled else "pending")


async def test_a_paired_worker_starts_no_session_for_a_key_it_does_not_have(mock_db):
    from app.network import control

    database.create_profile("caller", "Caller", None, {"model": "opus"})
    with pytest.raises(ValueError, match="not known on this worker yet"):
        await control._sessions({"session": {"id": "s", "profile_id": "caller", "api_user_id": "gone"}}, "dev")
    assert database.get_session("s") is None

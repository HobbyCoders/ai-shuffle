"""Work in an API key's chat belongs to whoever asked for it.

The requester is recorded on the turn, the card, the session rule, the timer and
the worker, and each check reads that record. Requests come from their real
producers and routes; only the provider is fake.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import FastAPI

import app.core.query_engine  # noqa: F401 — binds the real session pool before a test replaces it
from app.core import api_user_scope, session_runtime, turn_scheduler
from app.core.permission_handler import PermissionDecision, permission_handler
from app.core.provider import session_admission
from app.core.task_registry import task_registry
from app.db import database, interactions, session_events, turns
from tests.core.test_api_key_lifetime import (
    BY_KEY, KEY_OFF, OWNER, SPOKEN, _ask, _chat, _holds, _ran, _start, _unsent,
)
from tests.core.test_api_key_lifetime import _clean_state as _clean_state
from tests.core.test_api_key_lifetime import kicks as kicks
from tests.core.test_send_steering import _Adapter, _live_runtime, _pooled
from tests.core.test_voice_bridge import _stop_bridges as _stop_bridges
from tests.core.test_voice_bridge import fake_sockets as fake_sockets
from tests.core.test_voice_call_access_end import KEY, KEY_ID, SID, _cleaned_up, _until
from tests.core.test_voice_call_access_end import env as env
from tests.core.test_voice_call_access_end import waiting as waiting

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _fresh_chat():
    def reset():
        permission_handler._session_rules.clear()
        task_registry.clear_session(SID)
    reset()
    yield
    reset()


@pytest.fixture
async def http(env):
    """``http(method, path, by_key=..., json=...)`` on the chat routes."""
    from app.api import auth, query, sessions, sessions_permissions

    app = FastAPI()
    app.include_router(query.router)
    app.include_router(sessions.router)
    app.include_router(sessions_permissions.router, prefix="/api/v1/sessions")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        async def call(method, path, *, by_key, **kwargs):
            if by_key:
                app.dependency_overrides.pop(auth.require_auth, None)
                kwargs["headers"] = {"Authorization": f"Bearer {KEY}"}
            else:
                app.dependency_overrides[auth.require_auth] = lambda: "owner"
            return await client.request(method, f"/api/v1{path}", **kwargs)
        yield call


def _queue(prompt, payload, source="user"):
    return turns.enqueue_turn(SID, source, prompt=prompt, profile_id="caller", payload=payload)


def _card(name, asked, **fields):
    payload = {"request_id": name, "tool_name": "Bash", "tool_input": {"command": "ls"}, "mode_managed": True,
               **fields}
    if asked:
        payload["asked_by"] = asked
    return interactions.create_interaction(SID, "permission", payload, 600)["id"]


def _state(card):
    return interactions.get_interaction(card)["state"]


# -- a waiting request and the running turn ---------------------------------

@pytest.mark.parametrize("how", KEY_OFF)
@pytest.mark.parametrize("source", ["user", "queue"])
async def test_a_request_of_a_key_that_is_off_does_not_join_the_running_turn(env, kicks, how, source):
    _chat()
    _live_runtime(SID, _ran(SID, payload=BY_KEY, state="running"))
    _queue("theirs", BY_KEY, source)
    with _pooled(adapter := _Adapter()):
        await env.change(how)
        assert await session_runtime.try_steer_pending(SID) == 0
    assert adapter.calls == [] and turns.get_queued_turns(SID) == []
    assert _unsent(SID) == ["theirs"]


async def test_the_owners_message_behind_a_dropped_request_joins_at_once(env, kicks):
    _chat()
    _live_runtime(SID, _ran(SID, payload=OWNER, state="running"))
    _queue("theirs", BY_KEY)
    mine = _queue("mine", OWNER)
    with _pooled(adapter := _Adapter()):
        await env.change("disable")
        assert await session_runtime.try_steer_pending(SID) == 1
    assert [row for _, row in adapter.calls] == [mine["id"]]
    assert _unsent(SID) == ["theirs"]


async def test_a_check_that_fails_leaves_the_queue_as_it_is(env, kicks, monkeypatch):
    _chat()
    _live_runtime(SID, _ran(SID, payload=BY_KEY, state="running"))
    _queue("theirs", BY_KEY)
    monkeypatch.setattr(database, "get_api_user", lambda *a, **k: 1 / 0)
    with _pooled(adapter := _Adapter()):
        assert await session_runtime.try_steer_pending(SID) == 0
    assert adapter.calls == [] and len(turns.get_queued_turns(SID)) == 1


# -- the waiting conversation request ---------------------------------------

def _answers(turn_id, text):
    assert turns.start_turn(turn_id, None, "runner")
    session_events.append_events(SID, [
        {"type": "turn.started", "turn_id": turn_id, "payload": {}},
        {"type": "assistant.text_delta", "turn_id": turn_id, "payload": {"text": text}},
        {"type": "turn.completed", "turn_id": turn_id, "payload": {"usage": {"tokens_out": 7}}}])
    turns.settle_turn(turn_id, "completed")


@pytest.fixture
def conversing(http, kicks, monkeypatch):
    """A waiting ``/conversation`` request behind an answered turn."""
    from app.api import query

    async def start():
        monkeypatch.setattr(query, "_refuse_unready_leg", AsyncMock())
        _chat()
        first = _queue("before", OWNER)
        waiting = asyncio.create_task(http("POST", "/conversation", by_key=True, json={
            "prompt": "theirs", "session_id": SID, "profile": "caller"}))
        assert await _until(lambda: len(turns.get_queued_turns(SID)) == 2)
        theirs = turns.get_queued_turns(SID)[1]
        _answers(first["id"], "BEFORE")
        return waiting, theirs["id"]
    return start


@pytest.mark.parametrize("how, code", [("delete", 401), ("disable", 401), ("remove", 409)])
async def test_a_conversation_request_that_never_ran_has_no_answer(env, conversing, how, code):
    waiting, theirs = await conversing()
    mine = _queue("mine", OWNER)
    if how == "remove":
        assert turns.remove_queued_turn(theirs)
    else:
        await env.change(how)
        with patch.object(turn_scheduler, "kick"):
            await session_runtime.SessionRuntime(turns.get_turn(theirs)).execute()
    _answers(mine["id"], "MINE")
    response = await asyncio.wait_for(waiting, 10)
    assert response.status_code == code, response.text
    assert "BEFORE" not in response.text and "MINE" not in response.text


async def test_a_conversation_request_gets_its_own_answer(conversing):
    waiting, theirs = await conversing()
    mine = _queue("mine", OWNER)
    _answers(theirs, "THEIRS")
    _answers(mine["id"], "MINE")
    response = await asyncio.wait_for(waiting, 10)
    assert response.status_code == 200 and response.json()["response"] == "THEIRS"


async def test_a_conversation_request_gets_the_answer_of_what_went_on_with_it(conversing):
    waiting, theirs = await conversing()
    retry = turns.enqueue_turn(SID, "failover", prompt="theirs", payload=BY_KEY, parent_turn_id=theirs)
    owners = turns.enqueue_turn(SID, "unpark", prompt="after", parent_turn_id=theirs,
                                payload={"api_user_id": KEY_ID, "owner_asked": True})
    _answers(theirs, "CUT")
    _answers(retry["id"], "THEIRS")
    _answers(owners["id"], "MINE")
    response = await asyncio.wait_for(waiting, 10)
    assert response.status_code == 200 and response.json()["response"] == "THEIRS"


# -- Away mode --------------------------------------------------------------

@pytest.fixture
def route(monkeypatch):
    """``route(name)``: the chat runs here, or on a peer that gets the change;
    ``older`` is a change from a build that names no sender."""
    from app.network import control

    def choose(name):
        if name == "here":
            return
        from app.api import sessions_permissions as api

        async def call(_device, action, body):
            if name == "older":
                body = {key: value for key, value in body.items() if key != "sender"}
            return await {"permission-mode": api.handle, "away-mode": api.handle_away_mode}[action](body, "peer")
        monkeypatch.setattr(control, "owner_of", lambda row: "peer")
        monkeypatch.setattr(control, "call", call)
        monkeypatch.setattr(control, "_require_owned", database.get_session)
    return choose


@pytest.mark.parametrize("asked, later, runs_as", [(BY_KEY, OWNER, KEY_ID), (OWNER, BY_KEY, None)],
                         ids=["key", "owner"])
async def test_an_away_answer_runs_for_whoever_asked(kicks, http, asked, later, runs_as):
    """Whoever sent the chat's latest message."""
    _chat()
    asking = _ran(SID, payload=asked, state="running")
    await _ask()
    turns.settle_turn(asking["id"], "completed")
    _ran(SID, payload=later)
    response = await http("PUT", f"/sessions/{SID}/away-mode", by_key=False, json={"away": True})
    assert response.json()["released_questions"] == 1, response.text
    assert [who for who, _ in await _start(SID)] == [runs_as]


async def test_an_away_answer_to_a_question_that_names_nobody_runs_as_the_chats_key(kicks, http):
    _chat()
    interactions.create_interaction(SID, "question", {
        "request_id": "q-1", "questions": [{"question": "Color?"}], "nonblocking": True}, 600)
    _ran(SID, payload=OWNER)
    await http("PUT", f"/sessions/{SID}/away-mode", by_key=False, json={"away": True})
    assert [who for who, _ in await _start(SID)] == [KEY_ID]


@pytest.mark.parametrize("name", ["here", "forwarded", "older"])
@pytest.mark.parametrize("live", [None, BY_KEY], ids=["idle", "key-running"])
async def test_away_mode_answers_what_its_sender_may(kicks, http, route, name, live):
    _chat()
    asking = _ran(SID, payload=OWNER, state="running")
    await _ask()
    turns.settle_turn(asking["id"], "completed")
    if live:
        _ran(SID, payload=live, state="running")
    route(name)
    response = await http("PUT", f"/sessions/{SID}/away-mode", by_key=True, json={"away": True})
    assert response.status_code == 200 and response.json()["released_questions"] == 0, response.text
    assert turns.get_queued_turns(SID) == []


async def test_the_owners_away_mode_reaches_a_worker_that_takes_no_sender(kicks, http, route, monkeypatch):
    from app.api import sessions_permissions as api
    from app.network import control

    seen = []

    async def older(_device, action, body):
        seen.append(sorted(body))
        if "sender" in body:
            raise control.ControlRefused(
                "1 validation error for AwayModeUpdate\nsender\n  Extra inputs are not permitted")
        return {"away": True}

    _chat()
    route("forwarded")
    monkeypatch.setattr(api.control, "call", older)
    for by_key, status, calls in ((False, 200, 2), (True, 409, 1)):
        seen.clear()
        response = await http("PUT", f"/sessions/{SID}/away-mode", by_key=by_key, json={"away": True})
        assert (response.status_code, len(seen)) == (status, calls), response.text


# -- permission mode --------------------------------------------------------

@pytest.fixture
def running(monkeypatch):
    """A connected run of the chat, as the permission routes change it."""
    from app.core.session_pool import SessionState

    state = SessionState(adapter=SimpleNamespace(set_permission_mode=AsyncMock(), _is_delegated=False),
                         is_connected=True, is_streaming=True,
                         connect_options=SimpleNamespace(permission_mode="default"))
    monkeypatch.setattr("app.core.session_pool.get_session_pool",
                        lambda: SimpleNamespace(peek=lambda sid: state))
    released = AsyncMock()
    monkeypatch.setattr("app.core.vault_access.broker.resolve_mode_actions", released)
    return SimpleNamespace(state=state, released=released)


BYPASS = {"permission_mode": "bypassPermissions"}


@pytest.mark.parametrize("name", ["here", "forwarded", "older"])
@pytest.mark.parametrize("live", [OWNER, SPOKEN, {"api_user_id": KEY_ID, "owner_asked": True}],
                         ids=["typed", "spoken", "goes-on"])
@pytest.mark.parametrize("path, body", [("permission-mode", BYPASS), ("away-mode", {"away": True})])
async def test_a_setting_of_a_key_leaves_the_owners_running_turn(http, running, route, name, live, path, body):
    _chat()
    _live_runtime(SID, _ran(SID, payload=live, state="running"))
    card = _card("c-1", live)
    route(name)
    response = await http("PUT", f"/sessions/{SID}/{path}", by_key=True, json=body)
    assert response.status_code == 200, response.text
    row = database.get_session(SID)
    assert (row["permission_mode"], row["away_mode"]) in ((BYPASS["permission_mode"], None), ("default", True), (None, True))
    assert (row["owner_permission_mode"], row["owner_away_mode"]) == (None, None)
    assert _state(card) == "pending"
    running.state.adapter.set_permission_mode.assert_not_awaited()
    running.released.assert_not_awaited()


@pytest.mark.parametrize("by_key, settled", [(True, ["answered", "pending"]), (False, ["answered", "answered"])],
                         ids=["key", "owner"])
@pytest.mark.parametrize("name", ["here", "forwarded"])
async def test_a_mode_change_settles_the_cards_its_sender_may_answer(http, running, route, name, by_key, settled):
    _chat()
    _live_runtime(SID, _ran(SID, payload=BY_KEY, state="running"))
    cards = [_card("c-key", BY_KEY), _card("c-owner", OWNER)]
    route(name)
    response = await http("PUT", f"/sessions/{SID}/permission-mode", by_key=by_key, json=BYPASS)
    assert response.status_code == 200, response.text
    assert [_state(card) for card in cards] == settled


async def test_a_mode_change_releases_a_vault_confirmation_of_its_sender(http, running, monkeypatch):
    from app.core import vault_access

    broker = vault_access.broker
    monkeypatch.setattr(broker, "resolve_mode_actions", type(broker).resolve_mode_actions.__get__(broker))
    monkeypatch.setattr(vault_access, "session_owner", AsyncMock(return_value="local"))
    monkeypatch.setattr(broker, "get", AsyncMock())
    _chat()
    _live_runtime(SID, _ran(SID, payload=OWNER, state="running"))
    action = vault_access.Action("action-1", "grant-1", SID, "command", {"command": "ls"},
                                 vault_access.time.time() + 60, asyncio.get_running_loop().create_future())
    monkeypatch.setitem(broker.actions, action.id, action)
    for by_key, status, decided in ((True, 200, False), (False, 200, True)):
        response = await http("PUT", f"/sessions/{SID}/permission-mode", by_key=by_key, json=BYPASS)
        assert (response.status_code, action.decision.done()) == (status, decided), response.text
    assert action.decision.result() is True


# -- "Allow for this session" -----------------------------------------------

async def _allow_for_session(sender, name="c-1"):
    return await permission_handler.respond(
        name, SID, "allow", remember="session", broadcast_func=AsyncMock(), sender=sender)


def _rule():
    return permission_handler._check_rules(SID, "caller", "Bash", {"command": "ls"})


async def test_a_session_rule_covers_its_makers_requests(env, kicks):
    _chat()
    running = _ran(SID, payload=BY_KEY, state="running")
    cards = [_card(name, asked) for name, asked in (("c-1", BY_KEY), ("c-2", BY_KEY), ("c-3", OWNER))]
    await _allow_for_session(BY_KEY)
    assert [_state(card) for card in cards] == ["answered", "answered", "pending"]
    assert _rule().decision == PermissionDecision.ALLOW
    turns.settle_turn(running["id"], "completed")
    _ran(SID, payload=OWNER, state="running")
    assert _rule() is None


async def test_the_owners_session_rule_covers_the_chat(env, kicks):
    _chat()
    running = _ran(SID, payload=OWNER, state="running")
    cards = [_card(name, asked) for name, asked in (("c-1", OWNER), ("c-2", BY_KEY))]
    await _allow_for_session(OWNER)
    assert [_state(card) for card in cards] == ["answered", "answered"]
    turns.settle_turn(running["id"], "completed")
    _ran(SID, payload=BY_KEY, state="running")
    assert _rule().decision == PermissionDecision.ALLOW


async def test_a_session_rule_keeps_its_requester_where_the_answer_is_only_read(env, kicks):
    """The waiting call installs the rule from the stored answer when another
    process took it."""
    _chat()
    _ran(SID, payload=BY_KEY, state="running")
    card = _card("c-1", BY_KEY)
    await _allow_for_session(BY_KEY)
    answer = interactions.get_interaction(card)["answer"]
    assert answer["remember_for"] == KEY_ID


# -- cards of a turn that has ended -----------------------------------------

@pytest.mark.parametrize("asked, sender, settled", [
    (OWNER, BY_KEY, False), (OWNER, OWNER, True), (BY_KEY, BY_KEY, True)])
async def test_a_card_outlives_its_turn_with_its_requester(env, kicks, asked, sender, settled):
    _chat()
    card = _card("c-1", asked)
    await permission_handler.respond("c-1", SID, "allow", broadcast_func=AsyncMock(), sender=sender)
    assert _state(card) == ("answered" if settled else "pending")


@pytest.mark.parametrize("asked", [OWNER, SPOKEN, BY_KEY], ids=["typed", "spoken", "key"])
async def test_a_card_records_who_its_turn_ran_for(env, kicks, asked):
    _chat()
    _ran(SID, payload=asked, state="running")
    waiting = asyncio.create_task(permission_handler.request_permission(
        request_id="c-1", session_id=SID, profile_id="caller", tool_name="Bash", tool_input={"command": "ls"},
        broadcast_func=AsyncMock()))
    try:
        assert await _until(lambda: interactions.get_pending_interactions(SID))
        payload = interactions.get_pending_interactions(SID)[0]["payload"]
        refused = api_user_scope.answer_refusal(BY_KEY, SID, payload)
        assert bool(refused) == (asked is not BY_KEY)
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)


# -- Retry ------------------------------------------------------------------

@pytest.mark.parametrize("how", KEY_OFF)
async def test_the_owners_retry_runs_whatever_a_key_has_queued(env, http, kicks, how):
    _chat()
    database.update_session(SID, sdk_session_id="ses_1")
    live = _ran(SID, payload=BY_KEY, state="running")
    await http("POST", f"/sessions/{SID}/resume", by_key=True)
    (theirs,) = turns.get_queued_turns(SID)
    await env.change(how)
    first = (await http("POST", f"/sessions/{SID}/resume", by_key=False)).json()
    again = (await http("POST", f"/sessions/{SID}/resume", by_key=False)).json()
    assert first["turn_id"] != theirs["id"] and again == {**first, "duplicate": True}
    turns.settle_turn(live["id"], "completed")
    assert len(await _start(SID)) == 1


async def test_a_keys_retry_does_not_displace_the_owners(http, kicks):
    _chat()
    database.update_session(SID, sdk_session_id="ses_1")
    _ran(SID, payload=BY_KEY, state="running")
    mine = (await http("POST", f"/sessions/{SID}/resume", by_key=False)).json()
    theirs = (await http("POST", f"/sessions/{SID}/resume", by_key=True)).json()
    assert theirs["duplicate"] and theirs["turn_id"] == mine["turn_id"]
    assert [api_user_scope.owner_asked(row["payload"], row["source"]) for row in turns.get_queued_turns(SID)] == [True]


# -- workers ----------------------------------------------------------------

async def _worker(caller):
    """Dispatch a Task from ``caller``; its worker's session id and queued turn."""
    from app.core import task_dispatch

    dispatch = asyncio.create_task(task_dispatch.dispatch_task_tool(
        {"prompt": "Look", "agent": "helper", "mode": "background"}, caller_session_id=caller))

    def queued():
        return [row for row in database.list_worker_children(caller) if turns.get_latest_turn(row["id"])]

    try:
        assert await _until(queued, 5), dispatch.result() if dispatch.done() else "still waiting"
        return turns.get_latest_turn(queued()[0]["id"])
    finally:
        dispatch.cancel()
        await asyncio.gather(dispatch, return_exceptions=True)


@pytest.mark.parametrize("asked", [OWNER, BY_KEY], ids=["owner", "key"])
async def test_a_worker_works_for_whoever_asked_for_it(env, waiting, kicks, asked):
    owners = asked is OWNER
    database.create_project("p-1", "Project", None, "p-1")
    _chat(project_id="p-1")
    _ran(SID, payload=asked, state="running")
    async with _cleaned_up():
        turn = await _worker(SID)
        assert turn["payload"]["api_user_id"] == KEY_ID  # Its tools and credentials.
        assert api_user_scope.requester_of(
            turn["payload"], turn["source"], database.get_session(turn["session_id"])) == (None if owners else KEY_ID)
        turns.start_turn(turn["id"], None, "runner")
        redirected = {"provider_agent": {"worker_session_id": turn["session_id"]}}
        assert bool(api_user_scope.answer_refusal(BY_KEY, SID, redirected)) == owners
        # A worker it starts in turn, once the key is off.
        await env.change("disable")
        assert api_user_scope.owner_asks(turn["session_id"], database.get_session(turn["session_id"])) == owners
        refused = api_user_scope.worker_refusal(KEY_ID, "helper", for_owner=owners)
        assert bool(refused) == (not owners)


# -- what goes on with a request --------------------------------------------

async def _finished_worker(asked):
    live = _ran(SID, payload=asked, state="running")
    async with _cleaned_up():
        turn = await _worker(SID)
    turns.settle_turn(live["id"], "completed")
    assert "admitted" == await turn_scheduler.on_remote_task_terminal(
        SID, {"task_id": turn["session_id"], "status": "completed", "summary": "done"})


async def _finished_command(asked):
    live = _ran(SID, payload=asked, state="running")
    _holds(live)
    task_registry.mark_background_launch(SID, "use-1")
    task_registry.start_task(SID, "command-1", "bash", "Build", tool_use_id="use-1",
                             owner_asked=session_admission.owner_asked(SID))
    turns.settle_turn(live["id"], "completed")
    later = _ran(SID, payload=BY_KEY if asked is not BY_KEY else OWNER)
    _holds(later)
    task_registry.complete_task(SID, "command-1", "completed", notify=False)
    session_admission.clear()
    await turn_scheduler.on_task_terminal(
        SID, {"task_id": "command-1", "status": "completed", "summary": "done"})


async def _timer(asked):
    from app.core import wakeup_service
    from app.db import wakeups
    from tests.mcp.tool_helpers import builtin_tools_by_name

    live = _ran(SID, payload=asked, state="running")
    tool = builtin_tools_by_name(SID, profile_id="caller", model="opus")["ScheduleWakeup"]
    await tool.handler({"delaySeconds": 3600, "prompt": "later"})
    turns.settle_turn(live["id"], "completed")
    # As a restart reads it back.
    (stored,) = wakeups.get_session_wakeups(SID)
    await wakeup_service._fire(stored)


async def _continuation(asked):
    cut = _ran(SID, payload=asked)
    assert await turn_scheduler._maybe_auto_continue(SID, cut, {"terminal_reason": "needs_compaction"})


async def _limit_resume(asked):
    from app.core import limit_resume

    cut = _ran(SID, payload=asked)
    row = {"id": "w", "session_id": SID, "profile_id": "caller", "project_id": None, "stop_seq": None}
    assert await limit_resume._resume_chat(row, {"turn_id": cut["id"]})


async def _pr_watch(asked):
    from app.core import pr_watch
    from app.db import pr_watches

    if asked is BY_KEY:
        pytest.skip("only the owner can watch a pull request")
    watch = pr_watches.create(owner="admin", worker_id="here", repo="o/r", pr_number=1, pr_url=None,
                              pr_title=None, session_id=SID)
    assert (await pr_watch._wake(watch, [], "fix", 1))[0]


FOLLOW_UPS = [_finished_worker, _finished_command, _timer, _continuation, _limit_resume, _pr_watch]
follow_ups = pytest.mark.parametrize("go_on", FOLLOW_UPS, ids=lambda value: value.__name__.strip("_"))


@follow_ups
@pytest.mark.parametrize("asked", [OWNER, SPOKEN, BY_KEY], ids=["typed", "spoken", "key"])
async def test_what_goes_on_with_a_request_is_for_its_requester(env, waiting, kicks, go_on, asked):
    """Not for whoever sent the chat's latest message."""
    database.create_project("p-1", "Project", None, "p-1")
    _chat(project_id="p-1")
    await go_on(asked)
    _ran(SID, payload=BY_KEY if asked is not BY_KEY else OWNER)
    row = database.get_session(SID)
    queued = turns.get_queued_turns(SID)
    assert queued
    for turn in queued:
        assert api_user_scope.requester_of(turn["payload"], turn["source"], row) == (
            KEY_ID if asked is BY_KEY else None)
        # It runs with the key's tools either way.
        assert api_user_scope.turn_api_user_id(turn["payload"], turn["source"], row) in (KEY_ID, None)


@follow_ups
@pytest.mark.parametrize("asked, runs", [(OWNER, True), (BY_KEY, False)], ids=["owner", "key"])
@pytest.mark.parametrize("change", [None, "delete"], ids=["live-key", "deleted-key"])
async def test_the_subscription_check_reads_the_same_requester(
        env, waiting, kicks, tmp_path, go_on, asked, runs, change):
    """Through the real runtime, pump and check, up to the provider."""
    from app.core import claude_auth_mode, credential_gate
    from tests.core.test_credential_gate import _real_pump_env

    claude_auth_mode.set_mode("subscription")
    database.create_project("p-1", "Project", None, str(tmp_path))
    database.update_profile("caller", config={"cwd": str(tmp_path), "model": "sonnet"})
    database.create_session(SID, "caller", api_user_id=KEY_ID, model="sonnet", is_active=True,
                            project_id="p-1")
    await go_on(asked)
    if change:
        await env.change(change)
    (turn, *_) = turns.get_queued_turns(SID)
    reached = []

    def provider(*_a, **_k):
        reached.append(True)
        raise RuntimeError("stop after the check")

    with _real_pump_env() as recorder, \
            patch.object(credential_gate, "claude_credential_ready", return_value=(True, None)), \
            patch("app.core.provider.factory.make_adapter", new=provider):
        try:
            await session_runtime.execute(turn)
        except RuntimeError:
            pass
    codes = [call.args[0].get("code") for call in recorder.on_event.await_args_list]
    assert (credential_gate.SUBSCRIPTION_OWNER_ONLY_CODE in codes, reached) == (not runs, [True] if runs else [])


async def test_a_wake_that_reports_work_of_both_is_the_keys(env):
    frames = [{"task_id": "a", "owner_asked": True}, {"task_id": "b", "owner_asked": False}]
    assert api_user_scope.owner_asked({"api_user_id": KEY_ID, "pending_frames": frames[:1]}, "unpark")
    assert not api_user_scope.owner_asked({"api_user_id": KEY_ID, "pending_frames": frames}, "unpark")
    assert not api_user_scope.owner_asked({"api_user_id": KEY_ID, "pending_frames": [{"task_id": "c"}]}, "unpark")


@pytest.mark.parametrize("parked, wake, resumes", [
    (OWNER, {"owner_asked": True}, True), (BY_KEY, {}, True), (OWNER, {}, False), (BY_KEY, {"owner_asked": True}, False)],
    ids=["owner", "key", "keys-wake", "owners-wake"])
async def test_a_parked_turn_resumes_for_whoever_asked_for_it(env, kicks, parked, wake, resumes):
    _chat()
    turn = _ran(SID, payload=parked, state="running")
    assert turns.park_turn(turn["id"])
    queued = turns.enqueue_turn(SID, "unpark", prompt="done", profile_id="caller",
                                payload={"api_user_id": KEY_ID, **wake})
    started = turns.start_turn(
        queued["id"], "run-2", "runner", can_resume=session_runtime.SessionRuntime._can_resume_parked)
    assert started["id"] == (turn if resumes else queued)["id"]
    assert api_user_scope.owner_asked(started["payload"], started["source"]) == bool(wake)


async def test_a_moved_timer_keeps_its_requester(env, kicks):
    from app.db import wakeups
    from app.network import handoff

    _chat()
    wakeups.create_wakeup(id="w-1", session_id=SID, prompt="later", fire_at=9e9, owner_asked=True)
    moved = handoff._session_wakes(SID)
    older = [{key: value for key, value in moved[0].items() if key != "owner_asked"} | {"id": "w-2"}]
    wakeups.delete_session_wakeups(SID)
    handoff.install_wakes(SID, moved)
    handoff.install_wakes(SID, older)
    assert {row["id"]: bool(row["owner_asked"]) for row in wakeups.get_session_wakeups(SID)} == {
        "w-1": True, "w-2": False}

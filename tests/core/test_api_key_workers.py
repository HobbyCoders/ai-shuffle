"""A Task worker in an API key's chat has one requester for as long as it exists:
whoever it was started for.

Workers start through the real Task tool, requests arrive through their real routes
and reports through the real completion. Only the provider is fake.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.core.query_engine  # noqa: F401 — binds the real session pool before a test replaces it
from app.core import agent_messaging, api_user_scope, provider_agent, turn_manager, turn_scheduler
from app.core.task_registry import task_registry
from app.db import database, session_events, sessions, turns
from app.db.base import get_db
from fluid.tools.registry import ToolCtx
from tests.core.test_api_key_follow_up_settings import agents as agents
from tests.core.test_api_key_lifetime import BY_KEY, OWNER, _ran, _start
from tests.core.test_api_key_lifetime import _clean_state as _clean_state
from tests.core.test_api_key_lifetime import kicks as kicks
from tests.core.test_api_key_owner_settings import _fresh as _fresh
from tests.core.test_api_key_owner_settings import engine_mode as engine_mode
from tests.core.test_api_key_requester import http as http
from tests.core.test_api_key_work_launch import _no_lease as _no_lease
from tests.core.test_api_key_work_launch import chat as chat
from tests.core.test_voice_bridge import _stop_bridges as _stop_bridges
from tests.core.test_voice_bridge import fake_sockets as fake_sockets
from tests.core.test_voice_call_access_end import KEY_ID, SID, _cleaned_up, _until
from tests.core.test_voice_call_access_end import env as env
from tests.core.test_voice_call_access_end import waiting as waiting

pytestmark = pytest.mark.asyncio

ASKED = pytest.mark.parametrize("asked", [OWNER, BY_KEY], ids=["owner", "key"])
KEY_STATE = pytest.mark.parametrize("key", ["on", "disable", "delete"])
# An agent defined in a file: it runs on its caller's agent, with a role and tools of its own.
RESEARCHER = SimpleNamespace(name="researcher", description="Digs through code", scope="project", model=None,
                             tools=("Read", "Grep"), disallowed_tools=("Bash",), body="You are a careful researcher.")
LIMITS = ("system_prompt_append", "tool_allowlist", "tool_denylist")


async def _dispatched(caller, agent):
    """The queued first turn of a worker the real Task tool starts from ``caller``."""
    from app.core import task_dispatch

    target = SimpleNamespace(id=agent, name=agent.title(), description="", model="opus", model_source="pin",
                             provider_id=None, provider_pinned=True)
    found = (None, "unknown") if agent == RESEARCHER.name else (target, None)
    with patch("app.core.agent_provider_models.resolve_subagent", lambda ref, roster: found):
        started = await task_dispatch.dispatch_task_tool(
            {"prompt": "Look", "agent": agent, "mode": "background"}, caller_session_id=caller,
            agent_registry={RESEARCHER.name: RESEARCHER})
    assert not started.get("error"), started

    def queued():
        return [turn for row in database.list_worker_children(caller) for turn in turns.get_queued_turns(row["id"])]
    assert await _until(queued, 10)
    return queued()[0]


async def _started(asked, state="running", nested=False, agent="helper"):
    """A worker the Task tool started for ``asked``, in ``state``: its session id."""
    live = _ran(SID, payload=asked, state="running")
    async with _cleaned_up():
        turn = await _dispatched(SID, agent)
        if nested:
            assert turns.start_turn(turn["id"], None, "runner")
            database.create_profile("nested", "Nested", None, {"model": "opus"})
            database.update_api_user(KEY_ID, profile_ids=["caller", "helper", "nested"])
            turn = await _dispatched(turn["session_id"], "nested")
    turns.settle_turn(live["id"], "completed")
    # Its dispatch is cancelled above, which ends its task: the worker itself goes on.
    task_registry.clear_session(SID)
    task_registry.start_task(SID, turn["session_id"], "agent", "Look", agent="Helper", tool_use_id="use-1",
                             owner_asked=asked is OWNER)
    if state != "queued":
        assert turns.start_turn(turn["id"], None, "runner")
    if state == "parked":
        assert turns.park_turn(turn["id"])
    elif state == "finished":
        turns.settle_turn(turn["id"], "completed")
        task_registry.complete_task(SID, turn["session_id"], status="completed", notify=False)
    return turn["session_id"]


def _own(worker):
    """A worker's first turn: run, parked on its work and resumed in place."""
    turn = turns.get_latest_turn(worker)
    with get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET permission_mode='acceptEdits', permission_ceiling='acceptEdits' "
                              "WHERE id=%s", (worker,))
    assert turns.start_turn(turn["id"], None, "runner")
    assert turns.park_turn(turn["id"])
    wake = turns.enqueue_turn(worker, "unpark", prompt="a file changed", profile_id=turn["profile_id"],
                              overrides=turn["overrides"], payload=dict(turn["payload"]))
    resumed = turns.start_turn(wake["id"], None, "runner", can_resume=lambda *_: True)
    assert resumed["id"] == turn["id"] and resumed["source"] == "unpark", resumed
    return resumed


# -- whose it is ------------------------------------------------------------

@ASKED
@pytest.mark.parametrize("nested", [False, True], ids=["worker", "nested"])
async def test_a_worker_is_its_requesters_from_its_launch_and_stays_so(chat, http, asked, nested):
    worker = await _started(asked, "finished", nested)

    def side():
        return api_user_scope.worker_side(database.get_session(worker))
    assert side() is (asked is OWNER)
    # What the other side, an agent switch and the owner's own settings store changes nothing of it.
    for by_key in (True, False):
        await http("PUT", f"/sessions/{worker}/permission-mode", by_key=by_key, json={"permission_mode": "acceptEdits"})
        await http("PUT", f"/sessions/{worker}/away-mode", by_key=by_key, json={"away": True})
        sessions.set_session_agent(worker, "caller" if by_key else "helper", by_key=by_key)
    turn_manager.submit(worker, "user", prompt="mine", profile_id="helper", payload=dict(OWNER))
    assert side() is (asked is OWNER)


async def test_no_other_chat_has_a_side(chat):
    database.create_session("own", "caller", is_active=True, mode="chat")
    database.create_session("own-worker", "caller", parent_session_id="own", is_worker=True)
    for sid in (SID, "own", "own-worker"):
        assert api_user_scope.worker_side(database.get_session(sid)) is None
    payload = {"user_id": "admin", "x": 1}
    assert api_user_scope.worker_payload(database.get_session("own-worker"), "user", payload) is payload


# -- a worker of the owner's ------------------------------------------------

async def _typed(worker, http, monkeypatch, frame="query"):
    from app.api import chat_ws_handler

    handler = chat_ws_handler.ChatWebSocketHandler(MagicMock(), "dev-1", KEY_ID, KEY_ID, None)
    handler.send_json, handler._authorize_mobile_session = AsyncMock(), AsyncMock(return_value=True)
    if frame == "query":
        await handler.handle_query({"prompt": "theirs", "session_id": worker})
    else:
        await handler.handle_queue_message({"content": "theirs", "session_id": worker})
    return " ".join(str(call.args[0].get("message")) for call in handler.send_json.await_args_list)


async def _queued(worker, http, monkeypatch):
    return await _typed(worker, http, monkeypatch, "queue")


def _posted(method, path, **body):
    async def send(worker, http, monkeypatch):
        body.setdefault("prompt", "theirs") if "conversation" in path or path == "/query" else None
        response = await http(method, path.format(worker), by_key=True, json={
            **body, **({"session_id": worker, "profile": "helper"} if "{}" not in path else {})})
        assert response.status_code == 403, response.text
        return response.text
    send.__name__ = f"{method} {path}"
    return send


async def _spoken(worker, http, monkeypatch):
    from app.core import voice_bridge

    monkeypatch.setattr(task_registry, "get_task", lambda sid, tid: {"id": tid, "kind": "agent", "status": "running"})
    call = object.__new__(voice_bridge.VoiceBridge)
    call.session_id, call._api_user_id, call._caller = SID, KEY_ID, "owner"
    return (await call._tool_message_agent({"task_id": worker, "message": "theirs"}))["error"]


async def _by_its_agent(worker, http, monkeypatch):
    live = _ran(SID, payload=BY_KEY, state="running")
    sent = await agent_messaging.make_message(lambda: SID)(
        {"to": worker, "message": "theirs", "kind": "alert"}, ToolCtx())
    turns.settle_turn(live["id"], "completed")
    assert sent.is_error
    return sent.text


async def _forwarded(worker, http, monkeypatch):
    from app.network import control

    monkeypatch.setattr(control, "_require_owned", database.get_session)
    with pytest.raises(ValueError) as refused:
        await control._submit_forwarded_turn(
            {"session_id": worker, "source": "user", "prompt": "theirs", "payload": dict(BY_KEY)}, "peer", None)
    return str(refused.value)


def _forwarded_change(action, **body):
    async def send(worker, http, monkeypatch):
        from app.network import control

        monkeypatch.setattr(control, "_require_owned", database.get_session)
        handler = control._HANDLERS.get(action) or control._LAZY_HANDLERS[action]()
        for sender in ({}, {"sender": dict(BY_KEY)}):  # An older worker does not say who asks.
            with pytest.raises(ValueError) as refused:
                await handler({"session_id": worker, **body, **sender}, "peer")
        return str(refused.value)
    send.__name__ = f"forwarded {action}"
    return send


SENDS = [
    _typed, _queued, _spoken, _by_its_agent, _forwarded,
    _posted("POST", "/conversation"), _posted("POST", "/conversation/start"), _posted("POST", "/conversation/stream"),
]
# What another paired worker sends on. The app's own routes and messages: test_api_key_worker_routes.py.
CHANGES = [
    _forwarded_change("permission-mode", permission_mode="acceptEdits"), _forwarded_change("away-mode", away=True),
    _forwarded_change("run-settings", effort="low"), _forwarded_change("queue-remove", message_id="t"),
    _forwarded_change("rewind", operation="execute", params={"target_not_sent_id": "t"}),
]


@pytest.mark.parametrize("route, state, nested", [
    pytest.param(route, state, nested, id=f"{route.__name__.strip('_')}-{'nested' if nested else state}")
    for route in [*SENDS, *CHANGES]
    for state, nested in [("finished", False), *([("queued", False), ("running", False), ("parked", False),
                                                  ("running", True)] if route in SENDS else [])]
    # A nested worker is not among the agents its chat can message.
    if not (route is _by_its_agent and nested)])
async def test_a_key_asks_nothing_of_a_worker_the_owner_started(chat, http, monkeypatch, route, state, nested):
    worker = await _started(OWNER, state, nested)
    before = database.get_session(worker), len(turns.get_queued_turns(worker))
    assert "only the owner can" in await route(worker, http, monkeypatch)
    after = database.get_session(worker), len(turns.get_queued_turns(worker))
    assert after == before


async def test_a_key_reads_and_stops_a_worker_the_owner_started(chat, http):
    worker = await _started(OWNER)
    assert (await http("GET", f"/sessions/{worker}", by_key=True)).status_code == 200
    assert (await http("POST", f"/session/{worker}/stop", by_key=True)).status_code == 200


@ASKED
@pytest.mark.parametrize("forker", [None, KEY_ID], ids=["owner-forks", "key-forks"])
async def test_a_fork_of_a_worker_has_nothing_of_the_other_side(chat, http, asked, forker):
    from app.api.sessions_fork import _fork_inherited_fields
    from app.network import control

    worker = await _started(asked, "finished")
    await http("PUT", f"/sessions/{worker}/permission-mode", by_key=asked is BY_KEY, json={"permission_mode": "acceptEdits"})
    with get_db() as conn:  # As an older version stored them there.
        conn.cursor().execute("UPDATE sessions SET owner_permission_mode='bypassPermissions', away_mode=TRUE, "
                              "owner_away_mode=TRUE, project_v2_id=NULL WHERE id=%s", (worker,))
    copy = database.get_session(control.fork_here(worker, api_user_id=forker)["session_id"])
    fields = _fork_inherited_fields(database.get_session(worker), api_user_id=forker)
    own = (forker is None) == (asked is OWNER)
    if not own:
        for made in (copy, fields):
            assert (made["permission_mode"], made["owner_permission_mode"]) == ("default", None)
    assert not {"owner_worker", "worker_launch"} & set(fields)
    assert not (copy["owner_worker"] or copy["worker_launch"] or copy["is_worker"] or copy["away_mode"] or copy["owner_away_mode"])
    assert copy["api_user_id"] == forker and api_user_scope.worker_side(copy) is None


@pytest.mark.parametrize("kind", ["permission", "question"])
@pytest.mark.parametrize("state", ["running", "parked"])
async def test_a_key_answers_no_card_of_a_worker_the_owner_started(chat, state, kind):
    worker = await _started(OWNER, state)
    card = {"provider_agent": {"worker_session_id": worker}}
    for session_id, payload in ((worker, {}), (SID, card)):
        assert api_user_scope.answer_refusal({"api_user_id": KEY_ID}, session_id, payload) == api_user_scope.OWNER_ANSWERS
        assert api_user_scope.answer_refusal({"user_id": "admin"}, session_id, payload) is None
    from app.api import chat_ws_handler

    handler = chat_ws_handler.ChatWebSocketHandler(MagicMock(), "dev-1", KEY_ID, KEY_ID, None)
    handler.send_json, handler._authorize_mobile_session = AsyncMock(), AsyncMock(return_value=True)
    if kind == "permission":
        await handler.handle_permission_response({"request_id": "r-1", "session_id": worker, "decision": "allow"})
    else:
        await handler.handle_user_question_response({"request_id": "r-1", "session_id": worker, "answers": {}})
    assert "only the owner can" in str(handler.send_json.await_args_list), handler.send_json.await_args_list


async def test_a_request_of_a_key_that_waits_in_an_owners_worker_does_not_start(chat):
    """However it got there."""
    worker = await _started(OWNER, "finished")
    waits = [turns.enqueue_turn(worker, source, prompt="theirs", profile_id="helper", payload=dict(OWNER))
             for source in ("user", "agent_message")]
    with get_db() as conn:
        for turn, payload in zip(waits, ('{"api_user_id": "%s"}' % KEY_ID, '{"peer_request": true}')):
            conn.cursor().execute("UPDATE turns SET payload=%s WHERE id=%s", (payload, turn["id"]))
    assert await _start(worker) == []


# -- a worker of the key's --------------------------------------------------

@KEY_STATE
@pytest.mark.parametrize("how", ["typed", "spoken", "agent"])
@pytest.mark.parametrize("state", ["running", "parked", "finished"])
async def test_what_the_owner_writes_to_a_keys_worker_joins_its_work(
        chat, env, http, agents, engine_mode, monkeypatch, key, how, state):
    agents(caller="bypassPermissions", helper="bypassPermissions")
    worker = await _started(BY_KEY, "queued", agent="researcher")
    live = _own(worker)
    if state == "parked":
        assert turns.park_turn(live["id"])
    elif state == "finished":
        turns.settle_turn(live["id"], "completed")
        task_registry.complete_task(SID, worker, status="completed", notify=False)
    if key != "on":
        await env.change(key)
    if how == "typed":
        turn_manager.submit(worker, "user", prompt="mine", profile_id="caller", payload=dict(OWNER), caller="owner",
                            overrides={"model": "sonnet", "permission_mode": "bypassPermissions"}, explicit_permission=True)
    elif how == "spoken":
        from app.core import voice_bridge

        monkeypatch.setattr(task_registry, "get_task", lambda sid, tid: {"id": tid, "kind": "agent", "status": "running"})
        call = object.__new__(voice_bridge.VoiceBridge)
        call.session_id, call._api_user_id, call._caller = SID, None, "owner"
        call._start_watcher = lambda *args, **kwargs: None
        call._ensure_approval_poller = lambda: None
        assert (await call._tool_message_agent({"task_id": worker, "message": "mine"}))["ok"]
    else:
        asking = _ran(SID, payload=OWNER, state="running")
        sent = await agent_messaging.make_message(lambda: SID)(
            {"to": worker, "message": "mine", "kind": "alert"}, ToolCtx())
        assert not sent.is_error, sent.text
        turns.settle_turn(asking["id"], "completed")
    (queued,) = turns.get_queued_turns(worker)
    kept = {name: value for name, value in queued["overrides"].items() if name != "_caller"}
    assert (queued["profile_id"], kept) == ("caller", live["overrides"])
    assert "careful researcher" in kept["system_prompt_append"] and kept["tool_allowlist"] == ["Read", "Grep"]
    # The key's work in every way, and it starts whatever the key's state.
    assert api_user_scope.requester_of(queued["payload"], queued["source"], database.get_session(worker)) == KEY_ID
    assert "user_id" not in queued["payload"] or queued["payload"]["user_id"] != "admin"
    assert not api_user_scope.start_refused(queued)
    if state != "finished":
        turns.settle_turn(live["id"], "completed") if state == "running" else turns.settle_turn(live["id"], "aborted")
    assert await engine_mode(queued) == "acceptEdits"


@pytest.mark.parametrize("how", ["disable", "delete"])
async def test_only_what_the_owner_wrote_starts_once_the_key_is_off(chat, env, how):
    """The key's own waiting words do not, beside the owner's and in its place."""
    worker = await _started(BY_KEY, "finished")
    turn_manager.submit(worker, "user", prompt="theirs", profile_id="helper", payload=dict(BY_KEY))
    turn_manager.submit(worker, "user", prompt="mine", profile_id="helper", payload=dict(OWNER))
    _ran(SID, payload=BY_KEY, state="running")
    assert await turn_scheduler.on_agent_message(worker, SID, "theirs too")
    await env.change(how)
    assert await _start(worker) == [(KEY_ID, "mine")]


@KEY_STATE
async def test_what_goes_on_with_the_owners_message_starts_whatever_the_key(chat, env, key):
    worker = await _started(BY_KEY, "finished")
    turn_manager.submit(worker, "user", prompt="mine", profile_id="helper", payload=dict(OWNER))
    if key != "on":
        await env.change(key)
    (mine,) = turns.get_queued_turns(worker)
    assert turns.start_turn(mine["id"], None, "runner")
    turns.settle_turn(mine["id"], "completed")
    await turn_scheduler._enqueue_context_wake(worker, "unpark", [{"task_id": "t-1", "status": "completed"}], ["t-1"],
                                               "work is done")
    assert await _start(worker) == [(KEY_ID, "work is done")]


@KEY_STATE
async def test_a_note_held_from_a_key_stays_held_once_the_key_is_off(chat, env, key):
    worker = await _started(BY_KEY, "finished")
    live = _ran(SID, payload=BY_KEY, state="running")
    assert await turn_scheduler.on_agent_message(worker, SID, "THEIR NOTE", kind="progress") == turn_scheduler.HELD
    turns.settle_turn(live["id"], "completed")
    if key != "on":
        await env.change(key)
    _ran(SID, payload=OWNER, state="running")
    assert await turn_scheduler.on_agent_message(worker, SID, "mine", urgent=True)
    ((_, prompt),) = await _start(worker)
    assert "mine" in prompt and ("THEIR NOTE" in prompt) == (key == "on")


# -- its report -------------------------------------------------------------

@ASKED
async def test_a_worker_reports_what_it_was_started_for(chat, http, asked):
    """Whatever the other side tries meanwhile: it goes through the real wait and the real wake."""
    def ends(turn, text):
        assert turns.start_turn(turn["id"], None, "runner")
        session_events.append_events(worker, [
            {"type": "turn.started", "turn_id": turn["id"], "payload": {}},
            {"type": "assistant.text_delta", "turn_id": turn["id"], "payload": {"text": text}},
            {"type": "turn.completed", "turn_id": turn["id"], "payload": {"usage": {"tokens_out": 7}}}])
        turns.settle_turn(turn["id"], "completed")

    live = _ran(SID, payload=asked, state="running")
    async with _cleaned_up():
        first = await _dispatched(SID, "helper")
        worker = first["session_id"]
        turns.settle_turn(live["id"], "completed")
        if asked is OWNER:
            other = _ran(SID, payload=BY_KEY, state="running")
            await agent_messaging.make_message(lambda: SID)({"to": worker, "message": "theirs", "kind": "alert"}, ToolCtx())
            turns.settle_turn(other["id"], "completed")
        ends(first, "REPORT A")
        for later in turns.get_queued_turns(worker):
            ends(later, "REPORT B")
        assert await _until(lambda: turns.get_queued_turns(SID), 15), "nothing woke the chat"
        (report,) = turns.get_queued_turns(SID)
    assert "REPORT A" in report["prompt"] and "REPORT B" not in report["prompt"], report["prompt"]
    assert api_user_scope.owner_asked(report["payload"], report["source"]) == (asked is OWNER)


# -- what a worker of the key's is started with -----------------------------

async def _ends(turn):
    assert turns.start_turn(turn["id"], None, "runner")
    turns.settle_turn(turn["id"], "completed")


def _limits(turn):
    return turn["profile_id"], {name: turn["overrides"].get(name) for name in LIMITS}


async def _asked_by_conversation(http, worker, **named):
    """The queued turn of a key's ``/conversation`` in ``worker``, run to its end."""
    waiting = asyncio.create_task(http("POST", "/conversation", by_key=True, json={
        "prompt": "theirs", "session_id": worker, **named}))
    try:
        assert await _until(lambda: turns.get_queued_turns(worker) or waiting.done()), "not queued"
        assert turns.get_queued_turns(worker), waiting.result().text
        (turn,) = turns.get_queued_turns(worker)
        await _ends(turn)
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
    return turn


async def _shown(http, worker):
    meta = (await http("GET", f"/sessions/{worker}/live", by_key=False)).json()["session_meta"]
    assert meta["agent_fixed"] is True
    return meta["profile_id"]


@pytest.mark.parametrize("by_key", [False, True], ids=["owner", "key"])
async def test_retry_and_what_the_owner_writes_next_keep_the_role_and_the_tools(chat, http, by_key):
    worker = await _started(BY_KEY, "finished", agent="researcher")
    started = _limits(turns.get_latest_turn(worker))
    assert started[1]["tool_allowlist"] == ["Read", "Grep"] and started[1]["tool_denylist"], started
    with get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET sdk_session_id='ses_1' WHERE id=%s", (worker,))
    assert (await http("POST", f"/sessions/{worker}/resume", by_key=by_key)).status_code == 200
    (retry,) = turns.get_queued_turns(worker)
    assert (retry["source"], _limits(retry)) == ("resume", started)
    await _ends(retry)
    turn_manager.submit(worker, "user", prompt="mine", profile_id="caller", payload=dict(OWNER))
    (mine,) = turns.get_queued_turns(worker)
    assert _limits(mine) == started


@pytest.mark.parametrize("route", ["start", "stream"])
async def test_a_direct_run_in_a_worker_of_the_keys_keeps_the_role_and_the_tools(chat, http, monkeypatch, route):
    from app.api import query

    worker = await _started(BY_KEY, "finished", agent="researcher")
    started = _limits(turns.get_latest_turn(worker))
    ran = []

    async def start(**kwargs):
        ran.append(kwargs)
        return {"session_id": worker, "status": "started"}

    async def stream(**kwargs):
        ran.append(kwargs)
        yield {"type": "done"}

    monkeypatch.setattr(query, "start_background_query", start)
    monkeypatch.setattr(query, "_stream_query_with_failover", stream)
    response = await http("POST", f"/conversation/{route}", by_key=True,
                          json={"prompt": "theirs", "session_id": worker, "profile": "caller"})
    assert response.status_code == 200, response.text
    assert [_limits(run) for run in ran] == [started]


async def test_the_text_about_a_checkout_stays_with_that_checkout(chat):
    worker = await _started(BY_KEY, "finished", agent="researcher")
    row = database.get_session(worker)
    kept = {**api_user_scope.worker_launch(row),
            "checkout": {"path": "/here/tree", "branch": "first", "instructions": "THE TREE"}}
    for path, branch, text in (("/here/tree", "first", True), ("/moved/tree", "first", False),
                               ("/here/tree", "second", False), (None, None, False)):
        there = {**row, "worker_launch": kept, "worktree_path": path, "worktree_branch": branch}
        profile_id, run = api_user_scope.worker_run(there, {}, "helper", {"cwd": "/x"})
        assert (profile_id, run["cwd"], run["tool_allowlist"]) == ("caller", "/x", ["Read", "Grep"])
        assert "careful researcher" in run["system_prompt_append"] and ("THE TREE" in run["system_prompt_append"]) is text


async def test_other_chats_keep_nothing_of_a_launch(chat):
    """The owner's own worker there, any worker in the owner's chats, and one from before this was kept."""
    theirs = await _started(OWNER, "finished", agent="researcher")
    database.create_session("own", "caller", is_active=True, mode="chat")
    database.create_session("own-worker", "caller", parent_session_id="own", is_worker=True, worker_launch={"profile_id": "x"})
    database.create_session("older", "caller", parent_session_id=SID, is_worker=True, api_user_id=KEY_ID)
    for worker in (theirs, "own-worker", "older"):
        row = database.get_session(worker)
        assert row["worker_launch"] is None
        turns.enqueue_turn(worker, "resume", profile_id="helper", overrides={"model": "m"}, payload={"api_user_id": KEY_ID}
                           if worker == "older" else None)
        (queued,) = turns.get_queued_turns(worker)
        # A worker of the key's runs on its saved agent all the same.
        assert (queued["profile_id"], queued["overrides"]) == ("caller" if worker == "older" else "helper", {"model": "m"})


async def _parks(turn):
    assert turns.start_turn(turn["id"], None, "runner")
    assert turns.park_turn(turn["id"])


async def _waiting_conversation(http, worker, **named):
    """The queued turn of a key's ``/conversation`` in ``worker``, left where it is."""
    before = {turn["id"] for turn in turns.get_queued_turns(worker)}
    waiting = asyncio.create_task(http("POST", "/conversation", by_key=True, json={
        "prompt": "theirs", "session_id": worker, **named}))
    try:
        assert await _until(lambda: {turn["id"] for turn in turns.get_queued_turns(worker)} - before or waiting.done())
        (turn,) = [turn for turn in turns.get_queued_turns(worker) if turn["id"] not in before]
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
    return turn


async def test_the_instructions_of_one_request_are_that_requests_alone(chat, http):
    worker = await _started(BY_KEY, "finished", agent="researcher")
    _, started = _limits(turns.get_latest_turn(worker))
    role = started["system_prompt_append"]
    first = await _waiting_conversation(http, worker, profile="caller", overrides={"system_prompt_append": "BE BRIEF"})
    assert _limits(first) == ("caller", {**started, "system_prompt_append": f"{role}\n\nBE BRIEF"})
    await _parks(first)
    # Behind it: a message that names instructions of its own, one that names none, and the owner's.
    for payload, own in ((BY_KEY, "IN FRENCH"), (BY_KEY, None), (OWNER, "NOT HERE")):
        turn_manager.submit(worker, "user", prompt="next", profile_id="caller", payload=dict(payload),
                            overrides={"system_prompt_append": own} if own else None)
    said = [turn["overrides"]["system_prompt_append"] for turn in turns.get_queued_turns(worker)]
    assert said == [f"{role}\n\nIN FRENCH", role, role]


async def test_retry_after_a_restart_is_a_workers_turn(chat, http, monkeypatch):
    """Through the real options: nothing in this process remembers the worker."""
    import app.core.query_options as qo
    from app.core.config import settings
    from app.core.provider.harness_adapter import _tool_allowlist

    monkeypatch.setattr(settings, "provider_agent_enabled", True)
    shell = SimpleNamespace(**{**vars(RESEARCHER), "tools": ("Bash",), "disallowed_tools": ()})
    monkeypatch.setitem(globals(), "RESEARCHER", shell)
    ran = {}
    for asked in (BY_KEY, OWNER):
        worker = await _started(asked, "finished", agent="researcher")
        turns.enqueue_turn(worker, "resume", profile_id="caller", payload=dict(asked))
        provider_agent.reset_worker_sessions()
        (retry,) = turns.get_queued_turns(worker)
        assert turns.start_turn(retry["id"], None, "runner")
        options, _ = qo.build_options_from_profile(
            profile=database.get_profile("caller"), session_id=worker, overrides=retry["overrides"])
        ran[asked is OWNER] = options
    theirs, owners = ran[False], ran[True]
    assert theirs.aih_worker_run is True and qo.WORKER_DISALLOWED_TOOLS[0] in theirs.disallowed_tools
    assert qo.WORKER_REPORT_INSTRUCTIONS in str(theirs.system_prompt)
    seen = SimpleNamespace(tool_allowlist=theirs.aih_tool_allowlist, extra={"worker_run": theirs.aih_worker_run},
                           disallowed_tools=theirs.disallowed_tools)
    monkeypatch.setattr("app.core.provider.harness_adapter._chat_file_lane", lambda _options: False)
    assert {"Bash", "Monitor"} <= set(_tool_allowlist(seen))
    # A worker with no launch kept is as before.
    assert owners.aih_worker_run is False and qo.WORKER_DISALLOWED_TOOLS[0] not in (owners.disallowed_tools or [])


# -- its one agent ----------------------------------------------------------

def _frame(kind, sender):
    async def send(worker, http, monkeypatch, agent):
        from app.api import chat_ws_handler

        key = sender.get("api_user_id")
        handler = chat_ws_handler.ChatWebSocketHandler(MagicMock(), "dev-1", key or "admin", key, None)
        handler.send_json, handler._authorize_mobile_session = AsyncMock(), AsyncMock(return_value=True)
        send = handler.handle_query if kind == "query" else handler.handle_queue_message
        await send({"prompt": "theirs", "content": "theirs", "session_id": worker, "profile": agent})
        return " ".join(str(call.args[0].get("message")) for call in handler.send_json.await_args_list)
    return send


def _request(path):
    async def send(worker, http, monkeypatch, agent):
        async with asyncio.timeout(3):  # One that is taken waits for its answer.
            response = await http("POST", path, by_key=True, json={
                "prompt": "theirs", "session_id": worker, "profile": agent})
        assert response.status_code == 409, response.text
        return response.text
    return send


def _sent_on(sender):
    async def send(worker, http, monkeypatch, agent):
        from app.network import control

        monkeypatch.setattr(control, "_require_owned", database.get_session)
        with pytest.raises(ValueError) as refused:
            await control._submit_forwarded_turn({"session_id": worker, "source": "user", "prompt": "theirs",
                                                  "profile_id": agent, "payload": dict(sender)}, "peer", None)
        return str(refused.value)
    return send


async def _connector(worker, http, monkeypatch, agent):
    with pytest.raises(ValueError) as refused:
        await turn_manager.submit_async(worker, "connector", prompt="theirs", profile_id=agent, payload=dict(BY_KEY))
    return str(refused.value)


NAMES_AN_AGENT = {
    "typed": _frame("query", BY_KEY), "typed-owner": _frame("query", OWNER),
    "queued": _frame("queue", BY_KEY), "queued-owner": _frame("queue", OWNER),
    "conversation": _request("/conversation"), "start": _request("/conversation/start"),
    "stream": _request("/conversation/stream"),
    "forwarded": _sent_on(BY_KEY), "forwarded-owner": _sent_on(OWNER), "connector": _connector,
}
NAMING = pytest.mark.parametrize("route", NAMES_AN_AGENT.values(), ids=NAMES_AN_AGENT.keys())


@NAMING
@pytest.mark.parametrize("state", ["queued", "running", "parked", "finished"])
async def test_a_worker_of_the_keys_takes_no_request_that_names_another_agent(chat, http, monkeypatch, route, state):
    worker = await _started(BY_KEY, state, agent="researcher")

    def kept():
        return database.get_session(worker), turns.get_queued_turns(worker), database.get_session_messages(worker)
    before = kept()
    assert "Start a new chat to use another agent" in await route(worker, http, monkeypatch, "helper")
    assert kept() == before


async def test_every_other_chat_still_changes_its_agent(chat):
    database.create_session("own", "caller", is_active=True, mode="chat")
    database.create_session("own-worker", "caller", parent_session_id="own", is_worker=True)
    for sid, sender in ((SID, BY_KEY), (SID, OWNER), ("own", OWNER), ("own-worker", OWNER)):
        agent = "helper" if database.get_session(sid)["profile_id"] == "caller" else "caller"
        turn_manager.submit(sid, "user", prompt="next", profile_id=agent, payload=dict(sender))
        assert database.get_session(sid)["profile_id"] == turns.get_queued_turns(sid)[-1]["profile_id"] == agent


@pytest.mark.parametrize("kept", [True, False], ids=["launch-kept", "no-launch"])
async def test_what_goes_on_in_a_worker_takes_no_agent_from_an_earlier_turn(chat, http, monkeypatch, kept):
    """An earlier turn there may still name another one, from before workers kept theirs."""
    from app.core import voice_bridge, wakeup_service
    from app.db import wakeups

    worker = await _started(BY_KEY, "finished", agent="researcher")
    started = _limits(turns.get_latest_turn(worker))
    turn_manager.submit(worker, "user", prompt="earlier", payload=dict(BY_KEY))
    (earlier,) = turns.get_queued_turns(worker)
    await _parks(earlier)
    with get_db() as conn:
        conn.cursor().execute("UPDATE turns SET profile_id='helper', overrides='{}' WHERE id=%s", (earlier["id"],))
        if not kept:
            conn.cursor().execute("UPDATE sessions SET worker_launch=NULL WHERE id=%s", (worker,))
    assert await _shown(http, worker) == "caller"
    monkeypatch.setattr(task_registry, "get_task", lambda sid, tid, **_: {"id": tid, "kind": "agent", "status": "running"})
    call = object.__new__(voice_bridge.VoiceBridge)
    call.session_id, call._api_user_id, call._caller = SID, KEY_ID, "owner"
    call._start_watcher = lambda *args, **kwargs: None
    call._ensure_approval_poller = lambda: None
    assert (await call._tool_message_agent({"task_id": worker, "message": "spoken"}))["ok"]
    live = _ran(SID, payload=BY_KEY, state="running")
    sent = await agent_messaging.make_message(lambda: SID)({"to": worker, "message": "peer", "kind": "alert"}, ToolCtx())
    assert not sent.is_error, sent.text
    turns.settle_turn(live["id"], "completed")
    await wakeup_service._fire(wakeups.create_wakeup(
        id="w-1", session_id=worker, prompt="later", fire_at=0, source="schedule_wakeup", profile_id="helper"))
    turn_manager.submit(worker, "user", prompt="mine", payload=dict(OWNER))
    queued = turns.get_queued_turns(worker)
    assert {turn["source"] for turn in queued} == {"queue", "agent_message", "wakeup", "user"}
    assert [turn["profile_id"] for turn in queued] == ["caller"] * 4
    if kept:
        assert [_limits(turn) for turn in queued] == [started] * 4


@NAMING
async def test_the_next_agent_of_a_worker_is_one_its_key_may_use(chat, http, monkeypatch, route):
    """When its own was deleted: one check decides what is saved and what runs."""
    database.create_profile("spare", "Spare", None, {"model": "opus"})
    database.update_api_user(KEY_ID, profile_ids=["caller", "helper"])
    worker = await _started(BY_KEY, "finished", agent="researcher")
    started = turns.get_latest_turn(worker)
    database.delete_profile("caller")
    try:
        said = await route(worker, http, monkeypatch, "spare")
    except AssertionError as refused:  # A key names no agent it may not use, in any chat.
        said = str(refused)
    assert "not allowed" in said or "Access denied" in said
    assert database.get_session(worker)["profile_id"] is None and turns.get_latest_turn(worker)["id"] == started["id"]


@KEY_STATE
@pytest.mark.parametrize("source", ["user", "api"])
async def test_the_next_agent_of_a_worker_is_its_one_agent_from_then_on(chat, env, http, monkeypatch, key, source):
    database.create_profile("spare", "Spare", None, {"model": "opus"})
    database.update_api_user(KEY_ID, profile_ids=["caller", "helper"])
    worker = await _started(BY_KEY, "finished", agent="researcher")
    _, limits = _limits(turns.get_latest_turn(worker))
    database.delete_profile("caller")
    if key != "on":
        await env.change(key)
    # A deleted key has no agents left to choose from, so any will do.
    pick, sender = "spare" if key == "delete" else "helper", BY_KEY if source == "api" else OWNER
    announced = AsyncMock()
    monkeypatch.setattr(turn_manager, "_announce_window_pin", announced)
    await turn_manager.submit_async(worker, source, prompt="next", profile_id=pick, payload=dict(sender))
    (after,) = turns.get_queued_turns(worker)
    assert _limits(after) == (pick, limits) and await _shown(http, worker) == pick
    # The composers that have it open lock at once.
    announced.assert_awaited_once_with(worker, {"profile_id": pick, "agent_fixed": True})
    with pytest.raises(ValueError, match="Start a new chat"):
        await turn_manager.submit_async(worker, "user", prompt="again", profile_id="other", payload=dict(OWNER))


async def _without_agent(monkeypatch):
    """A worker of the key's whose agent was deleted, with a turn that waits, and
    the announcements to its open composers."""
    worker = await _started(BY_KEY, "finished", agent="researcher")
    turn_manager.submit(worker, "user", prompt="waits", payload=dict(BY_KEY))
    database.delete_profile("caller")
    database.update_api_user(KEY_ID, profile_ids=[])
    announced = AsyncMock()
    monkeypatch.setattr(turn_manager, "_announce_window_pin", announced)
    return worker, announced


def _untouched(worker, announced):
    assert database.get_session(worker)["profile_id"] is None and not announced.await_count
    assert [(turn["prompt"], turn["profile_id"]) for turn in turns.get_queued_turns(worker)] == [("waits", "caller")]
    assert "theirs" not in [message["content"] for message in database.get_session_messages(worker)]
    return True


@pytest.mark.parametrize("route", ["start", "stream"])
async def test_an_agent_a_direct_run_brings_is_shown_at_once(chat, http, monkeypatch, route):
    from app.core import query_background, sdk_options

    worker, announced = await _without_agent(monkeypatch)
    monkeypatch.setattr(query_background, "_run_background_query", AsyncMock())
    monkeypatch.setattr(sdk_options, "build_session_options", MagicMock(side_effect=ValueError("ends here")))
    response = await http("POST", f"/conversation/{route}", by_key=True,
                          json={"prompt": "theirs", "session_id": worker, "profile": "helper"})
    assert response.status_code == 200, response.text
    assert database.get_session(worker)["profile_id"] == "helper"
    assert [turn["profile_id"] for turn in turns.get_queued_turns(worker)] == ["helper"]
    announced.assert_awaited_once_with(worker, {"profile_id": "helper", "agent_fixed": True})


@pytest.mark.parametrize("path, why", [
    *((path, "not set up") for path in ("/conversation", "/conversation/start", "/conversation/stream")),
    ("/conversation", "not queued"),
    *((path, why) for path in ("/conversation/start", "/conversation/stream") for why in ("project", "busy", "archived")),
])
async def test_a_request_that_is_not_taken_brings_no_agent(chat, http, monkeypatch, path, why):
    from fastapi import HTTPException

    from app.api import query
    from app.core import archive_guard
    from app.core.provider import session_admission

    worker, announced = await _without_agent(monkeypatch)
    if why == "not set up":
        monkeypatch.setattr(query, "_refuse_unready_leg", AsyncMock(side_effect=HTTPException(400, why)))
    elif why == "not queued":
        monkeypatch.setattr(turns, "_session_bound_overrides", MagicMock(side_effect=ValueError(why)))
    elif why == "busy":
        monkeypatch.setattr(session_admission, "acquire", AsyncMock(side_effect=session_admission.SessionBusyError))
    elif why == "archived":  # Once the request was checked.
        monkeypatch.setattr(query, "_check_continued_session", AsyncMock())
        monkeypatch.setattr(archive_guard, "is_archived_row", lambda row: True)
    response = await http("POST", path, by_key=True, json={
        "prompt": "theirs", "session_id": worker, "profile": "helper", **({"project": "none"} if why == "project" else {})})
    assert response.status_code in (400, 409) or '"type": "error"' in response.text, response.text
    assert _untouched(worker, announced)


@pytest.mark.parametrize("route", ["user", "api", "start", "stream"])
async def test_an_agent_that_does_not_exist_is_refused_before_anything_waits(chat, http, monkeypatch, route):
    """Also while the worker works: what the next agent runs is only what was taken."""
    worker, announced = await _without_agent(monkeypatch)
    if route in ("user", "api"):
        with get_db() as conn:
            conn.cursor().execute("UPDATE turns SET state='running' WHERE session_id=%s AND state='queued'", (worker,))
        with pytest.raises(ValueError, match="no longer exists"):
            await turn_manager.submit_async(worker, route, prompt="theirs", profile_id="none", payload=dict(BY_KEY))
        assert not turns.get_queued_turns(worker) and database.get_session(worker)["profile_id"] is None
    else:
        response = await http("POST", f"/conversation/{route}", by_key=True,
                              json={"prompt": "theirs", "session_id": worker, "profile": "none"})
        assert response.status_code == 409 and "no longer exists" in response.text
        assert _untouched(worker, announced)
    await turn_manager.submit_async(worker, "user", prompt="next", profile_id="helper", payload=dict(OWNER))
    assert "theirs" not in [turn["prompt"] for turn in turns.get_queued_turns(worker)]
    assert {turn["profile_id"] for turn in turns.get_queued_turns(worker)} == {"helper"}


@pytest.mark.parametrize("named", [{}, {"client_message_id": "client-7c1f0d3e5a4b4c2d8e9f0a1b2c3d4e5f"}], ids=["plain", "correlated"])
@pytest.mark.parametrize("frame", ["query", "queue"])
@pytest.mark.parametrize("saved", ["once-checked", "at-submit"])
async def test_of_two_next_agents_the_second_is_told_and_leaves_nothing(chat, http, monkeypatch, frame, named, saved):
    from app.api import chat_ws_handler

    worker, _ = await _without_agent(monkeypatch)
    database.create_profile("spare", "Spare", None, {"model": "opus"})
    handler = chat_ws_handler.ChatWebSocketHandler(MagicMock(), "dev-1", "admin", None, None)
    sends, checks, shown = turn_manager.submit_async, handler._names_another_agent, AsyncMock()

    async def first():  # Both were checked; the other one is taken first.
        await sends(worker, "user", prompt="first", profile_id="helper", payload=dict(OWNER))

    async def second(*args, **kwargs):
        if saved == "at-submit":
            await first()
        return await sends(*args, **kwargs)

    async def checked(*args):
        refused = await checks(*args)
        if saved == "once-checked":
            await first()
            for turn in turns.get_queued_turns(worker):
                await _ends(turn)
        return refused

    monkeypatch.setattr(turn_manager, "submit_async", second)
    monkeypatch.setattr(handler, "_names_another_agent", checked)
    monkeypatch.setattr(chat_ws_handler.sync_engine, "broadcast_message_added", shown)
    handler.send_json, handler._authorize_mobile_session = AsyncMock(), AsyncMock(return_value=True)
    send = handler.handle_query if frame == "query" else handler.handle_queue_message
    assert await send({"prompt": "theirs", "content": "theirs", "session_id": worker, "profile": "spare", **named}) is None
    (told,) = [call.args[0] for call in handler.send_json.await_args_list if call.args[0]["type"] == "error"]
    assert told == {"type": "error", "session_id": worker, "message": api_user_scope.ONE_AGENT, **named}
    assert database.get_session(worker)["profile_id"] == "helper"
    assert [(turn["prompt"], turn["profile_id"]) for turn in turns.get_queued_turns(worker)] == (
        [("waits", "helper"), ("first", "helper")] if saved == "at-submit" else [])
    assert "theirs" not in [message["content"] for message in database.get_session_messages(worker)]
    assert not shown.await_count


@pytest.mark.parametrize("key", [None, KEY_ID], ids=["owners-chat", "keys-chat"])
async def test_a_send_that_changes_the_agent_of_any_other_chat_is_kept_at_once(chat, monkeypatch, key):
    from app.api import chat_ws_handler

    database.create_session("other-chat", "caller", api_user_id=key, model="opus", is_active=True, mode="chat")
    sends, kept, shown = turn_manager.submit_async, [], AsyncMock()

    def messages():
        return [message["content"] for message in database.get_session_messages("other-chat")]

    async def submit(*args, **kwargs):
        kept.append(messages())
        return await sends(*args, **kwargs)

    monkeypatch.setattr(turn_manager, "submit_async", submit)
    monkeypatch.setattr(chat_ws_handler.sync_engine, "broadcast_message_added", shown)
    handler = chat_ws_handler.ChatWebSocketHandler(MagicMock(), "dev-1", "admin", None, None)
    handler.send_json, handler._authorize_mobile_session = AsyncMock(), AsyncMock(return_value=True)
    await handler.handle_query({"prompt": "mine", "session_id": "other-chat", "profile": "helper"})
    (turn,) = turns.get_queued_turns("other-chat")
    assert kept == [["mine"]] and messages() == ["mine"] and shown.await_count == 1
    assert turn["profile_id"] == "helper" and not turn["payload"].get("deferred_user_record")


async def test_what_waits_in_a_worker_runs_on_its_next_agent(chat):
    worker = await _started(BY_KEY, "finished", agent="researcher")
    ended = turns.get_latest_turn(worker)
    turn_manager.submit(worker, "user", prompt="waits", payload=dict(BY_KEY))
    database.delete_profile("caller")
    turn_manager.submit(worker, "user", prompt="next", profile_id="helper", payload=dict(OWNER))
    assert [turn["profile_id"] for turn in turns.get_queued_turns(worker)] == ["helper"] * 2
    assert turns.get_turn(ended["id"])["profile_id"] == "caller"


async def test_the_start_check_is_on_the_agent_a_turn_runs_on(chat):
    worker = await _started(BY_KEY, "finished", agent="researcher")
    database.create_profile("spare", "Spare", None, {"model": "opus"})
    turn_manager.submit(worker, "user", prompt="waits", payload=dict(BY_KEY))
    (turn,) = turns.get_queued_turns(worker)
    assert not api_user_scope.start_refused(turn)
    assert api_user_scope.start_refused({**turn, "profile_id": "spare"})


@pytest.mark.parametrize("nested", [False, True], ids=["child", "grandchild"])
async def test_a_worker_from_before_workers_stored_their_key_has_one_agent_too(chat, nested):
    database.create_session("older", "caller", parent_session_id=SID, is_worker=True)
    if nested:
        database.create_session("older-child", "caller", parent_session_id="older", is_worker=True)
    worker = "older-child" if nested else "older"
    assert database.get_session(worker)["api_user_id"] is None

    def ran_on_another():
        turn = turns.enqueue_turn(worker, "api", prompt="earlier", payload=dict(BY_KEY))
        turns.settle_turn(turn["id"], "completed")
        with get_db() as conn:
            conn.cursor().execute("UPDATE turns SET profile_id='gone' WHERE id=%s", (turn["id"],))

    ran_on_another()
    turn_manager.submit(worker, "user", prompt="mine", profile_id="caller", payload=dict(OWNER))
    (mine,) = turns.get_queued_turns(worker)
    assert (mine["profile_id"], mine["payload"]["api_user_id"]) == ("caller", KEY_ID)
    turns.settle_turn(mine["id"], "completed")
    ran_on_another()
    database.delete_profile("caller")
    turn_manager.submit(worker, "user", prompt="next", profile_id="helper", payload=dict(OWNER))
    (after,) = turns.get_queued_turns(worker)
    assert after["profile_id"] == database.get_session(worker)["profile_id"] == "helper"


# -- the speed of the chat --------------------------------------------------

@pytest.mark.parametrize("by_key", [False, True], ids=["owner", "key"])
@pytest.mark.parametrize("forwarded", [False, True])
async def test_a_speed_the_key_picks_does_not_reach_the_owners_workers(chat, http, monkeypatch, by_key, forwarded):
    from app.api import sessions_permissions as api
    from app.network import control

    owners, keys = await _started(OWNER, "finished"), await _started(BY_KEY, "finished")
    reached = []
    monkeypatch.setattr(api, "_apply_run_settings", AsyncMock(
        side_effect=lambda sid, body, **_: reached.append(sid) or {"fast": True, "speed": "fast"}))
    if forwarded:
        monkeypatch.setattr(control, "_require_owned", database.get_session)
        await api.handle_run_settings(
            {"session_id": SID, "fast": True, "sender": dict(BY_KEY if by_key else OWNER)}, "peer")
    else:
        assert (await http("PUT", f"/sessions/{SID}/run-settings", by_key=by_key, json={"fast": True})).status_code == 200
    await asyncio.gather(*list(api._fast_propagations))
    assert set(reached) == {SID, keys} | (set() if by_key else {owners})

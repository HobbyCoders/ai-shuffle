"""In an API key's chat the owner and the key each have their own permission mode
and Away mode, and work of the two is never merged.

Settings are changed through their real routes and read back from the turn the real
runtime starts. Only the provider is fake.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import FastAPI

import app.core.query_engine  # noqa: F401 — binds the real session pool before a test replaces it
from app.core import api_user_scope, session_runtime, swarm, turn_scheduler
from app.core.task_registry import task_registry
from app.db import database, turns, wakeups
from tests.core.test_api_key_lifetime import BY_KEY, OWNER, SPOKEN, _ask, _chat, _holds, _ran
from tests.core.test_api_key_lifetime import _clean_state as _clean_state
from tests.core.test_api_key_lifetime import kicks as kicks
from tests.core.test_api_key_requester import _answers, _worker
from tests.core.test_api_key_requester import http as http
from tests.core.test_api_key_requester import route as route
from tests.core.test_send_steering import _Adapter, _live_runtime, _pooled
from tests.core.test_voice_bridge import _stop_bridges as _stop_bridges
from tests.core.test_voice_bridge import fake_sockets as fake_sockets
from tests.core.test_voice_call_access_end import KEY, KEY_ID, LIVE, SID, _cleaned_up, _until
from tests.core.test_voice_call_access_end import audio as audio
from tests.core.test_voice_call_access_end import env as env
from tests.core.test_voice_call_access_end import waiting as waiting

pytestmark = pytest.mark.asyncio

ASKED = pytest.mark.parametrize("asked", [OWNER, SPOKEN, BY_KEY], ids=["typed", "spoken", "key"])
BYPASS = {"permission_mode": "bypassPermissions"}


@pytest.fixture(autouse=True)
def _fresh():
    tables = (swarm.coordinators, swarm.workers, swarm.worker_jobs, swarm._locks, task_registry._turn_orders)
    for table in tables:
        table.clear()
    yield
    for table in tables:
        table.clear()


def _other(asked):
    return OWNER if asked is BY_KEY else BY_KEY


def _owners(turn):
    return api_user_scope.owner_asked(turn["payload"], turn["source"])


def _follows(asked):
    """The payload of a turn that goes on with a request of ``asked``."""
    return {"api_user_id": KEY_ID, **({} if asked is BY_KEY else {"owner_asked": True})}


@pytest.fixture
def engine_mode(env):
    """``engine_mode(turn)``: the permission mode the engine is given for a queued turn."""
    from app.core import credential_gate
    from tests.core.test_credential_gate import _real_pump_env

    async def run(turn):
        seen = []

        class Engine:
            async def connect_with_sdk_options(self, options, *_a, **_k):
                seen.append(options.permission_mode)
                raise RuntimeError("stop at the engine")

            async def disconnect(self, *_a, **_k):
                pass

            def is_alive(self):
                return False

            close = disconnect

        session_runtime._live_runtimes.clear()
        with _real_pump_env(), \
                patch.object(credential_gate, "claude_credential_ready", return_value=(True, None)), \
                patch.object(credential_gate, "options_use_subscription", return_value=False), \
                patch("app.core.provider.factory.make_adapter", new=Engine):
            try:
                await session_runtime.execute(turn)
            except RuntimeError:
                pass
        assert seen, turns.get_turn(turn["id"])
        return seen[0]
    return run


@pytest.fixture
def mode_of(engine_mode, tmp_path):
    """``mode_of(payload, source)``: :func:`engine_mode` of a turn of that requester."""
    async def run(payload, source="unpark", agent="caller", agent_mode=None):
        database.update_profile(agent, config={"cwd": str(tmp_path), "model": "sonnet",
                                               **({"permission_mode": agent_mode} if agent_mode else {})})
        return await engine_mode(turns.enqueue_turn(
            SID, source, prompt="go on", profile_id=agent, payload=payload, at_front=True))
    return run


# -- each keeps its own mode ------------------------------------------------

async def _by_route(http, body, monkeypatch):
    return await http("PUT", f"/sessions/{SID}/permission-mode", by_key=True, json=body)


async def _by_message(http, body, monkeypatch):
    from app.api import query

    monkeypatch.setattr(query, "_refuse_unready_leg", AsyncMock())
    waiting = asyncio.create_task(http("POST", "/conversation", by_key=True, json={
        "prompt": "theirs", "session_id": SID, "profile": "caller", "overrides": body}))

    def queued():
        return [turn for turn in turns.get_queued_turns(SID) if turn["prompt"] == "theirs"]
    assert await _until(lambda: queued() or waiting.done()), "not queued"
    assert queued(), waiting.result().text
    (turn,) = queued()
    if turns.get_live_turn(SID):
        turns.settle_turn(turns.get_live_turn(SID)["id"], "completed")
    _answers(turn["id"], "THEIRS")
    return await asyncio.wait_for(waiting, 10)


async def _by_voice(http, body, monkeypatch):
    from app.api import voice_context

    app = FastAPI()
    app.include_router(voice_context.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.patch(f"/api/v1/voice/sessions/{SID}/context", json=body,
                                  headers={"Authorization": f"Bearer {KEY}"})


@pytest.mark.parametrize("owners_turn", ["idle", "running", "parked"])
@pytest.mark.parametrize("change", [_by_route, _by_message, _by_voice], ids=["route", "message", "voice"])
async def test_a_mode_a_key_sets_is_for_its_own_requests(
        env, http, kicks, mode_of, monkeypatch, tmp_path, change, owners_turn):
    _chat(mode="voice" if change is _by_voice else None)
    if owners_turn != "idle":
        live = _ran(SID, payload=OWNER, state="running")
        if owners_turn == "parked":
            assert turns.park_turn(live["id"])
    response = await change(http, BYPASS, monkeypatch)
    assert response.status_code == 200, response.text
    turns.settle_parked_turns(SID)
    if turns.get_live_turn(SID):
        turns.settle_turn(turns.get_live_turn(SID)["id"], "completed")
    assert await mode_of(_follows(OWNER)) == "default"
    assert await mode_of(OWNER, "user") == "default"
    assert await mode_of(_follows(BY_KEY)) == "bypassPermissions"


async def test_a_mode_the_owner_sets_is_for_the_whole_chat(env, http, kicks, mode_of):
    _chat(mode=None)
    response = await http("PUT", f"/sessions/{SID}/permission-mode", by_key=False,
                          json={"permission_mode": "acceptEdits"})
    assert response.status_code == 200, response.text
    assert await mode_of(_follows(OWNER)) == await mode_of(_follows(BY_KEY)) == "acceptEdits"
    await http("PUT", f"/sessions/{SID}/permission-mode", by_key=True, json=BYPASS)
    assert await mode_of(_follows(OWNER)) == "acceptEdits"


async def test_the_mode_on_the_owners_message_is_for_the_owners_requests(env, kicks, mode_of):
    from app.core import turn_manager

    _chat(mode=None, permission_mode="default")
    turn_manager.submit(SID, "user", prompt="mine", profile_id="caller", payload=OWNER,
                        overrides={"permission_mode": "bypassPermissions"}, explicit_permission=True)
    turns.remove_queued_turn(turns.get_queued_turns(SID)[0]["id"])
    assert await mode_of(_follows(OWNER)) == "bypassPermissions"
    assert await mode_of(_follows(BY_KEY)) == "default"


async def test_a_mode_saved_before_it_named_its_setter_is_the_keys(env, kicks, mode_of):
    _chat(mode=None, permission_mode="bypassPermissions")
    assert await mode_of(_follows(OWNER)) == "default"
    assert await mode_of(_follows(BY_KEY)) == "bypassPermissions"


@pytest.mark.parametrize("sender, expected", [(BY_KEY, "default"), (OWNER, "bypassPermissions")], ids=["key", "owner"])
async def test_an_agent_the_key_picks_keeps_the_mode_of_the_owners_requests(env, kicks, mode_of, sender, expected):
    from app.core import turn_manager

    _chat(mode=None)
    turn_manager.submit(SID, "user", prompt="next", profile_id="helper", payload=sender)
    turns.remove_queued_turn(turns.get_queued_turns(SID)[0]["id"])
    assert database.get_session(SID)["profile_id"] == "helper"
    loose = dict(agent="helper", agent_mode="bypassPermissions")
    assert await mode_of(_follows(OWNER), **loose) == expected
    assert await mode_of(_follows(BY_KEY), **loose) == "bypassPermissions"


async def test_a_chat_without_a_key_follows_its_agent(env, kicks, mode_of):
    from app.core import turn_manager

    _chat(key=None, mode=None)
    turn_manager.submit(SID, "user", prompt="next", profile_id="helper", payload=OWNER)
    turns.remove_queued_turn(turns.get_queued_turns(SID)[0]["id"])
    assert database.get_session(SID)["owner_permission_mode"] is None
    assert await mode_of(OWNER, "user", "helper", "bypassPermissions") == "bypassPermissions"


async def test_a_chat_without_a_key_has_one_mode(env, http, kicks, mode_of):
    _chat(key=None, mode=None)
    await http("PUT", f"/sessions/{SID}/permission-mode", by_key=False, json=BYPASS)
    row = database.get_session(SID)
    assert (row["permission_mode"], row["owner_permission_mode"]) == ("bypassPermissions", None)
    assert await mode_of({}) == await mode_of(OWNER, "user") == "bypassPermissions"


@pytest.mark.parametrize("asked", [OWNER, BY_KEY], ids=["owner", "key"])
async def test_a_worker_takes_the_mode_of_whoever_asked(env, http, waiting, kicks, asked):
    database.create_project("p-1", "Project", None, "p-1")
    _chat(mode=None, project_id="p-1")
    _ran(SID, payload=asked, state="running")
    await http("PUT", f"/sessions/{SID}/permission-mode", by_key=True, json=BYPASS)
    async with _cleaned_up():
        worker = database.get_session((await _worker(SID))["session_id"])
    expected = "bypassPermissions" if asked is BY_KEY else "default"
    assert (worker["permission_ceiling"], worker["permission_mode"]) == (expected, expected)


@pytest.mark.parametrize("asked", [OWNER, BY_KEY], ids=["owner", "key"])
async def test_a_worker_shows_everyone_the_mode_it_runs_with(env, http, waiting, kicks, asked):
    """It has one, whoever looks at it or writes to it."""
    database.create_project("p-1", "Project", None, "p-1")
    _chat(mode=None, project_id="p-1")
    _ran(SID, payload=asked, state="running")
    await http("PUT", f"/sessions/{SID}/permission-mode", by_key=True, json=BYPASS)
    async with _cleaned_up():
        worker = (await _worker(SID))["session_id"]
    for by_key in (True, False):
        shown = (await http("GET", f"/sessions/{worker}", by_key=by_key)).json()
        assert shown["permission_mode"] == ("bypassPermissions" if asked is BY_KEY else "default")


async def test_each_is_shown_the_settings_their_requests_use(env, http, kicks):
    _chat(mode=None)
    await http("PUT", f"/sessions/{SID}/permission-mode", by_key=True, json=BYPASS)
    await http("PUT", f"/sessions/{SID}/away-mode", by_key=True, json={"away": True})
    for by_key, mode, away in ((True, "bypassPermissions", True), (False, None, None)):
        one = (await http("GET", f"/sessions/{SID}", by_key=by_key)).json()
        live = (await http("GET", f"/sessions/{SID}/live?include_messages=false", by_key=by_key)).json()["session_meta"]
        (listed,) = [row for row in (await http("GET", "/sessions", by_key=by_key)).json() if row["id"] == SID]
        renamed = (await http("PATCH", f"/sessions/{SID}?title=T", by_key=by_key)).json()
        for shown in (one, live, listed, renamed):
            assert (shown.get("permission_mode"), shown.get("away_mode")) == (mode, away)
            assert not {"owner_permission_mode", "owner_away_mode"} & set(shown)


@pytest.mark.parametrize("forker, mode", [(None, None), (KEY_ID, "bypassPermissions")], ids=["owner", "key"])
async def test_a_fork_takes_the_mode_of_whoever_forks(env, http, kicks, forker, mode):
    from app.api.sessions_fork import _fork_inherited_fields
    from app.network import control

    _chat(mode=None)
    await http("PUT", f"/sessions/{SID}/permission-mode", by_key=True, json=BYPASS)
    copy = database.get_session(control.fork_here(SID, api_user_id=forker)["session_id"])
    assert (copy["permission_mode"], copy["owner_permission_mode"]) == (mode, None)
    fields = _fork_inherited_fields(database.get_session(SID), api_user_id=forker)
    assert (fields["permission_mode"], fields["owner_permission_mode"]) == (mode, None)


@pytest.mark.parametrize("asked", [OWNER, BY_KEY], ids=["owner", "key"])
async def test_bypass_a_key_sets_approves_vault_actions_of_its_own_requests(env, http, kicks, monkeypatch, asked):
    from app.core import vault_access

    broker = vault_access.broker
    monkeypatch.setattr(vault_access, "session_owner", AsyncMock(return_value="local"))
    monkeypatch.setattr(broker, "get", AsyncMock())
    grant = SimpleNamespace(id="grant-1", session_id=SID, owner=(None, None, KEY_ID), expires_at=vault_access.time.time() + 60)
    _chat()
    first = _ran(SID, payload=asked, state="running")
    waiting = asyncio.create_task(broker.approve(grant, "command", {"command": "ls"}))
    try:
        assert await _until(lambda: any(a.session_id == SID for a in broker.actions.values()) or waiting.done())
        assert not waiting.done(), waiting.result()
        (action,) = [a for a in broker.actions.values() if a.session_id == SID]
        # The action goes on while the key's next request runs.
        assert turns.park_turn(first["id"])
        _ran(SID, payload=BY_KEY, state="running")
        response = await http("PUT", f"/sessions/{SID}/permission-mode", by_key=True, json=BYPASS)
        assert response.status_code == 200, response.text
        assert action.decision.done() == (asked is BY_KEY)
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
        broker.actions.clear()


@pytest.mark.parametrize("live, applied", [(OWNER, []), (BY_KEY, ["bypassPermissions"])], ids=["owner", "key"])
async def test_a_mode_a_key_sets_reaches_the_engine_at_work_for_it(env, http, kicks, live, applied):
    """Also for a turn started without a queue, which registers no runtime."""
    _chat(mode=None)
    _ran(SID, payload=live, state="running")
    adapter = _Adapter()
    adapter.set_permission_mode = AsyncMock()
    with _pooled(adapter):
        response = await http("PUT", f"/sessions/{SID}/permission-mode", by_key=True, json=BYPASS)
    assert response.status_code == 200, response.text
    assert [call.args[0] for call in adapter.set_permission_mode.await_args_list] == applied


# -- Away mode --------------------------------------------------------------

@pytest.mark.parametrize("asked", [OWNER, BY_KEY], ids=["owner", "key"])
@pytest.mark.parametrize("before", [True, False], ids=["then-asked", "already-asked"])
async def test_away_mode_a_key_turns_on_answers_its_own_questions(env, http, kicks, asked, before):
    from app.core.user_question_handler import user_question_handler

    _chat()
    _ran(SID, payload=asked, state="running")
    if not before:
        await _ask()
    response = await http("PUT", f"/sessions/{SID}/away-mode", by_key=True, json={"away": True})
    assert response.status_code == 200, response.text
    if before:
        await _ask()
    waiting = await asyncio.to_thread(user_question_handler.get_pending_questions, SID)
    assert bool(waiting) == (asked is OWNER)


@pytest.mark.parametrize("parent", [KEY_ID, None], ids=["of-a-keys-chat", "of-their-own"])
async def test_away_mode_answers_in_the_owners_fork(env, http, kicks, parent):
    from app.core.user_question_handler import user_question_handler
    from app.network import control

    _chat(key=parent, mode=None)
    fork = control.fork_here(SID, api_user_id=None)["session_id"]
    assert database.get_session(fork)["parent_session_id"] == SID
    _ran(fork, payload=OWNER, state="running")
    response = await http("PUT", f"/sessions/{fork}/away-mode", by_key=False, json={"away": True})
    assert response.status_code == 200, response.text
    await user_question_handler.post_question(
        request_id="q-1", tool_use_id="use-1", session_id=fork, broadcast_func=AsyncMock(),
        questions=[{"question": "Color?", "options": [{"label": "blue"}]}])
    assert not await asyncio.to_thread(user_question_handler.get_pending_questions, fork)


# -- later Swarm steps ------------------------------------------------------

@pytest.fixture
def two_steps(env, waiting, kicks, monkeypatch):
    """Start steps a then b with the real Swarm tool; ``finish()`` ends step a."""
    from app.core import provider_agent, task_dispatch
    from tests.mcp.tool_helpers import builtin_tools_by_name

    started, ends = [], {}
    monkeypatch.setattr(swarm, "persist", AsyncMock())
    monkeypatch.setattr(task_dispatch, "_await_worker_registration", AsyncMock(return_value=True))

    async def worker(**kwargs):
        started.append(kwargs)
        ends[len(started)] = end = asyncio.Event()
        await end.wait()
        return provider_agent.WorkerOutcome(ok=True, session_id=kwargs["worker_session_id"], report="done")

    monkeypatch.setattr(provider_agent, "dispatch_worker", worker)

    async def start(asked):
        database.create_project("p-1", "Project", None, "p-1")
        _chat(mode=None, project_id="p-1")
        live = _ran(SID, payload=asked, state="running")
        _holds(live)
        tool = builtin_tools_by_name(SID, profile_id="caller", model="opus", workflow_guidance=True)["Swarm"]
        result = await tool.handler({"action": "start", "tasks": [
            {"id": "a", "agent": "helper", "prompt": "one"},
            {"id": "b", "agent": "helper", "prompt": "two", "depends_on": ["a"]}]})
        assert not result.get("isError"), result
        assert await _until(lambda: started), "step a did not start"
        return live, json.loads(result["content"][0]["text"])["swarm"]["id"]

    async def second():
        ends[1].set()
        assert await _until(lambda: len(started) == 2), swarm.coordinators[SID].swarms
        return bool(started[1].get("for_owner"))
    return SimpleNamespace(start=start, second=second, started=started)


@ASKED
@pytest.mark.parametrize("between", ["parked", "other-running", "key-deleted"])
async def test_a_later_swarm_step_is_for_whoever_started_the_swarm(env, two_steps, asked, between):
    if between == "key-deleted" and asked is BY_KEY:
        pytest.skip("a deleted key's Swarm starts no further step")
    async with _cleaned_up():
        live, _ = await two_steps.start(asked)
        assert turns.park_turn(live["id"])
        if between == "other-running":
            later = _ran(SID, payload=_other(asked), state="running")
            _holds(later)
        elif between == "key-deleted":
            await env.change("delete")
        assert await two_steps.second() == (asked is not BY_KEY)
        await swarm.close(SID)


async def test_a_deleted_keys_swarm_starts_no_further_step(env, two_steps):
    async with _cleaned_up():
        live, _ = await two_steps.start(BY_KEY)
        assert turns.park_turn(live["id"])
        _ran(SID, payload=OWNER, state="running")
        await env.change("delete")
        with pytest.raises(AssertionError):
            await two_steps.second()
        assert len(two_steps.started) == 1
        await swarm.close(SID)


# -- reports of both --------------------------------------------------------

def _report(asked, task="task-1"):
    return {"task_id": task, "status": "completed", "summary": "done", "kind": "agent",
            "owner_asked": asked is not BY_KEY}


async def _reported(asked, task="task-1"):
    return await turn_scheduler.on_remote_task_terminal(SID, _report(asked, task))


async def test_reports_waiting_together_wake_each_requester(env, kicks):
    _chat()
    _ran(SID, payload=OWNER)
    for number, asked in enumerate((OWNER, BY_KEY, OWNER, BY_KEY)):
        assert await _reported(asked, f"task-{number}") == "admitted"
    queued = turns.get_queued_turns(SID)
    assert [(_owners(turn), turn["payload"]["task_ids"]) for turn in queued] == [
        (True, ["task-0", "task-2"]), (False, ["task-1", "task-3"])]


async def test_a_restart_wakes_each_requester(env, kicks):
    _chat()
    _ran(SID, payload=OWNER)
    frames = [{**_report(asked, f"task-{n}"), "status": "error"} for n, asked in enumerate((OWNER, BY_KEY))]
    assert await turn_scheduler.on_tasks_interrupted_by_restart(SID, frames)
    assert [(_owners(turn), turn["payload"]["task_ids"]) for turn in turns.get_queued_turns(SID)] == [
        (True, ["task-0"]), (False, ["task-1"])]


@pytest.mark.parametrize("live", [OWNER, BY_KEY], ids=["owner-live", "key-live"])
@pytest.mark.parametrize("asked", [OWNER, BY_KEY], ids=["owners-report", "keys-report"])
async def test_a_report_joins_the_running_turn_of_its_requester(env, kicks, live, asked):
    _chat()
    _live_runtime(SID, _ran(SID, payload=live, state="running"))
    with _pooled(adapter := _Adapter()):
        outcome = await _reported(asked)
    assert (outcome, len(adapter.calls)) == (("steered", 1) if live is asked else ("admitted", 0))
    assert [_owners(turn) for turn in turns.get_queued_turns(SID)] == ([] if live is asked else [asked is OWNER])


@pytest.mark.parametrize("first, second", [(OWNER, BY_KEY), (BY_KEY, OWNER)], ids=["owner-first", "key-first"])
async def test_a_wake_does_not_go_on_with_another_requesters_parked_turn(env, kicks, first, second):
    _chat()
    parked = {}
    for asked in (first, second):
        turn = _ran(SID, payload=asked, state="running")
        assert turns.park_turn(turn["id"])
        parked[asked is OWNER] = turn["id"]
    await _reported(first)
    (queued,) = turns.get_queued_turns(SID)
    started = turns.start_turn(
        queued["id"], "run-2", "runner", can_resume=session_runtime.SessionRuntime._can_resume_parked)
    assert started["id"] == queued["id"] and _owners(started) == (first is OWNER)
    assert all(turns.get_turn(turn_id)["state"] == "parked" for turn_id in parked.values())


@pytest.mark.parametrize("asked, resumes", [(OWNER, True), (BY_KEY, False)], ids=["owner", "key"])
async def test_a_mode_a_key_sets_splits_only_its_own_parked_work(env, http, kicks, monkeypatch, asked, resumes):
    _chat(mode=None)
    parked = _ran(SID, payload=asked, state="running")
    assert turns.park_turn(parked["id"])
    response = await http("PUT", f"/sessions/{SID}/permission-mode", by_key=True, json=BYPASS)
    assert response.status_code == 200, response.text
    assert await _reported(asked) == "admitted"
    (queued,) = turns.get_queued_turns(SID)
    monkeypatch.setattr(session_runtime.SessionRuntime, "_steering_guarded_now", lambda self: False)
    started = turns.start_turn(
        queued["id"], "run-2", "runner", can_resume=session_runtime.SessionRuntime._can_resume_parked)
    assert started["id"] == (parked if resumes else queued)["id"]


async def test_a_wake_goes_on_with_its_own_parked_turn_without_a_read(env, kicks, monkeypatch):
    """In a chat without a key the claim reads nothing about requesters."""
    _chat(key=None)
    turn = _ran(SID, payload=OWNER, state="running")
    assert turns.park_turn(turn["id"])
    queued = turns.enqueue_turn(SID, "unpark", prompt="done", profile_id="caller",
                                payload={"pending_frames": [{"task_id": "t"}]})
    monkeypatch.setattr(session_runtime.SessionRuntime, "_steering_guarded_now", lambda self: False)
    reads = []
    real = database.get_session
    monkeypatch.setattr(database, "get_session", lambda *a, **k: reads.append(a) or real(*a, **k))
    started = turns.start_turn(
        queued["id"], "run-2", "runner", can_resume=session_runtime.SessionRuntime._can_resume_parked)
    assert started["id"] == turn["id"] and reads == []


# -- messages held for a chat at rest ---------------------------------------

def _hold(*senders):
    rows = [turns.enqueue_turn(SID, "agent_message", prompt=f"note {i}", profile_id="caller",
                               payload={"task_peer_sender": f"w-{i}", **_follows(asked)})
            for i, asked in enumerate(senders)]
    turn_scheduler._move_progress_rows(SID, rows)


@pytest.mark.parametrize("asked, mine, theirs", [(OWNER, "note 0", "note 1"), (BY_KEY, "note 1", "note 0")],
                         ids=["owner", "key"])
async def test_a_turn_takes_the_held_messages_of_its_requester(env, kicks, asked, mine, theirs):
    _chat()
    _ran(SID, payload=OWNER)
    _hold(OWNER, BY_KEY)
    taken = await turn_scheduler.fold_held_peer_messages_for_turn(
        SID, _ran(SID, payload=asked, state="running"), owners=asked is OWNER)
    assert mine in taken and theirs not in taken
    (kept,) = wakeups.get_session_wakeups(SID)
    assert theirs in kept["prompt"] and mine not in kept["prompt"]


async def test_released_messages_wake_each_requester(env, kicks):
    _chat()
    _ran(SID, payload=OWNER)
    _hold(OWNER, BY_KEY)
    assert await turn_scheduler._release_held_to(SID) is True
    assert sorted((_owners(turn), "note 0" in turn["prompt"]) for turn in turns.get_queued_turns(SID)) == [
        (False, False), (True, True)]
    assert wakeups.get_session_wakeups(SID) == []


# -- calls ------------------------------------------------------------------

async def test_a_keys_call_waits_for_the_owners_to_end(env):
    from app.core import voice_bridge as vb

    owners, sock = await env.attach(key=None)
    with pytest.raises(AssertionError, match="The owner is on a voice call"):
        await env.attach(call_id="rtc_2")
    assert vb.registry.get(SID) is owners and owners.active and not sock.closed and env.posts == []
    await env.hang_up(reason="user")
    assert (await env.attach(call_id="rtc_3"))[0].active


async def test_a_keys_hang_up_leaves_the_owners_call(env):
    from app.core import voice_bridge as vb

    owners, sock = await env.attach(key=None)
    await env.hang_up(by_key=True, reason="user")
    assert vb.registry.get(SID) is owners and not sock.closed
    await env.hang_up(reason="user")
    assert vb.registry.get(SID) is None
    await env.attach(call_id="rtc_2")
    await env.hang_up(by_key=True, reason="user")
    assert vb.registry.get(SID) is None


@pytest.mark.parametrize("on_call, api_user_id, closed", [(True, None, False), (False, KEY_ID, False),
                                                          (False, None, True)], ids=["owner", "key", "ended"])
async def test_the_owners_streamed_call_counts_too(env, monkeypatch, on_call, api_user_id, closed):
    from app.core import voice_bridge as vb
    from app.core import voice_stream

    monkeypatch.setitem(voice_stream.calls, SID, SimpleNamespace(api_user_id=api_user_id, closed=closed))
    assert vb.owner_on_call(SID) is on_call


@pytest.fixture
def connecting(env, monkeypatch):
    """``owner()`` starts the owner's call and returns while it still connects; ``go`` lets it."""
    from app.core import voice_bridge as vb

    real, inside, go = vb.VoiceBridge.start, asyncio.Event(), asyncio.Event()

    async def slow(self):
        inside.set()
        await go.wait()
        return await real(self)

    async def owner():
        monkeypatch.setattr(vb.VoiceBridge, "start", slow)
        call = asyncio.create_task(env.attach(key=None, call_id="rtc_9"))
        await asyncio.wait_for(inside.wait(), 5)
        return call
    return SimpleNamespace(owner=owner, go=go)


@pytest.mark.parametrize("again", [False, True], ids=["first", "reconnect"])
async def test_a_keys_hang_up_leaves_an_owners_call_that_is_connecting(env, connecting, again):
    from app.core import voice_bridge as vb

    if again:
        await env.attach(key=None)
    call = await connecting.owner()
    hang_up = asyncio.create_task(env.hang_up(by_key=True, reason="user"))
    await asyncio.sleep(0.1)
    connecting.go.set()
    await asyncio.gather(call, hang_up)
    assert vb.registry.get(SID) and vb.registry.get(SID).active


async def test_a_keys_hang_up_leaves_a_stream_the_owner_opened_meanwhile(env, monkeypatch):
    from app.core import voice_bridge as vb
    from app.core import voice_stream

    bridge, _ = await env.attach()
    owners = SimpleNamespace(api_user_id=None, closed=False, close=AsyncMock())
    stop = bridge.stop

    async def slow(**kwargs):
        voice_stream.calls[SID] = owners
        return await stop(**kwargs)

    monkeypatch.setattr(bridge, "stop", slow)
    monkeypatch.setattr(voice_stream, "calls", {})
    await env.hang_up(by_key=True, reason="user")
    owners.close.assert_not_awaited()
    assert vb.registry.get(SID) is None


async def test_a_keys_stream_waits_for_an_owners_call_that_is_connecting(env, connecting, audio):
    from app.core import voice_bridge as vb
    from app.core import voice_stream
    from app.db.sessions import set_session_voice_binding

    call = await connecting.owner()
    set_session_voice_binding(SID, LIVE)
    route, sent = audio()
    await asyncio.sleep(0.2)
    connecting.go.set()
    await asyncio.wait_for(asyncio.gather(call, route), 5)
    assert sent[-1]["type"] == "websocket.close" and sent[-1]["code"] == 4409, sent
    assert SID not in voice_stream.calls and vb.registry.get(SID).active

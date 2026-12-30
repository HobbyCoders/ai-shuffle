"""In an API key's chat, what goes on with a request keeps its requester's agent,
model and permission mode, whoever's turn came after it.

Requests arrive through their real routes, turns run in the real runtime and work
reports through its real completion. Only the provider is fake.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import app.core.query_engine  # noqa: F401 — binds the real session pool before a test replaces it
from app.core import turn_manager, turn_scheduler, wakeup_service
from app.db import database, sessions, turns, wakeups
from app.db.base import get_db
from tests.core.test_api_key_lifetime import BY_KEY, OWNER, _chat, _ran
from tests.core.test_api_key_lifetime import _clean_state as _clean_state
from tests.core.test_api_key_lifetime import kicks as kicks
from tests.core.test_api_key_owner_settings import _follows, _fresh as _fresh, _other
from tests.core.test_api_key_owner_settings import engine_mode as engine_mode
from tests.core.test_api_key_requester import http as http
from tests.core.test_api_key_work_launch import WORK, _queue, _runs, _timer, _woken
from tests.core.test_api_key_work_launch import _no_lease as _no_lease
from tests.core.test_api_key_work_launch import chat as chat
from tests.core.test_voice_bridge import _stop_bridges as _stop_bridges
from tests.core.test_voice_bridge import fake_sockets as fake_sockets
from tests.core.test_voice_call_access_end import KEY_ID, SID, _cleaned_up, _until
from tests.core.test_voice_call_access_end import env as env
from tests.core.test_voice_call_access_end import waiting as waiting

pytestmark = pytest.mark.asyncio

ASKED = pytest.mark.parametrize("asked", [OWNER, BY_KEY], ids=["owner", "key"])


@pytest.fixture
def agents(tmp_path):
    """``agents(caller, helper)`` sets the permission mode of each agent."""
    def modes(**by_agent):
        for agent, mode in by_agent.items():
            database.update_profile(agent, config={"cwd": str(tmp_path), "model": "sonnet", "permission_mode": mode})
    return modes


async def _by_conversation(http, agent, **fields):
    """A key's ``/conversation`` request with ``agent``, run to its end."""
    waiting = asyncio.create_task(http("POST", "/conversation", by_key=True, json={
        "prompt": "theirs", "session_id": SID, "profile": agent, **fields}))

    def queued():
        return [turn for turn in turns.get_queued_turns(SID) if turn["prompt"] == "theirs"]
    try:
        assert await _until(lambda: queued() or waiting.done()), "not queued"
        assert queued(), waiting.result().text
        (turn,) = queued()
        await _runs(turn)
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
    return turns.get_turn(turn["id"])


# -- reports of background work ---------------------------------------------

@WORK
async def test_the_owners_work_reports_under_the_agent_that_launched_it(
        chat, http, agents, engine_mode, monkeypatch, work):
    agents(caller="default", helper="bypassPermissions")
    launch, ends = work(monkeypatch)
    async with _cleaned_up():
        await _runs(_queue(OWNER), launch)
        theirs = await _by_conversation(http, "helper")
        assert theirs["profile_id"] == "helper"
        await ends()
        assert await _woken() == [True]
        (report,) = turns.get_queued_turns(SID)
    assert report["profile_id"] == "caller"
    assert await engine_mode(report) == "default"


@WORK
async def test_a_keys_work_reports_under_the_agent_that_launched_it(chat, agents, engine_mode, monkeypatch, work):
    agents(caller="default", helper="bypassPermissions")
    launch, ends = work(monkeypatch)
    async with _cleaned_up():
        await _runs(_queue(BY_KEY), launch)
        await _runs(turns.enqueue_turn(SID, "user", prompt="mine", profile_id="helper", payload=OWNER))
        await ends()
        assert await _woken() == [False]
        (report,) = turns.get_queued_turns(SID)
    assert report["profile_id"] == "caller"
    assert await engine_mode(report) == "default"


# -- every other place that goes on with a chat ------------------------------

async def _held(asked):
    turn_scheduler._move_progress_rows(SID, [turns.enqueue_turn(
        SID, "agent_message", prompt="note", profile_id="caller", payload={"task_peer_sender": "w-1", **_follows(asked)})])
    (held,) = wakeups.get_session_wakeups(SID)
    wakeups.delete_session_wakeups(SID)
    await turn_scheduler.promote_held_peer_messages(SID, held["prompt"], released=True)


async def _restarted(asked):
    assert await turn_scheduler.on_tasks_interrupted_by_restart(SID, [
        {"task_id": "t-1", "status": "error", "summary": "stopped", "kind": "agent", "owner_asked": asked is OWNER}])


async def _approved(asked):
    from app.core import owner_confirm

    await owner_confirm.answered_elsewhere(SID, {"id": "i-1", "payload": {
        owner_confirm.PAYLOAD_KEY: {"action": "Send it", "question": "Send it?"}, owner_confirm.RELEASED_KEY: True,
        "tool_name": "Bash", "tool_input": {}, "asked_by": _follows(asked)}}, "allow")


async def _hand_off_notice(asked):
    from app.core import session_handoff

    pending = session_handoff.PendingHandoff("target", "Target", "", 1.0, stop_seq=0, owner_asked=asked is OWNER)
    await wakeup_service._fire(wakeups.create_wakeup(**session_handoff._notice_wake(SID, pending, "it could not.")))


async def _resumed(asked):
    """On the other worker: its wake, and the turn an older one is sent."""
    from app.core import session_handoff
    from app.network import handoff

    pending = session_handoff.PendingHandoff("target", "Target", "", 1.0, by="agent", stop_seq=0,
                                             handoff_id="h-1", owner_asked=asked is OWNER)
    with patch.dict(session_handoff._moving, {SID: pending}), patch.object(handoff, "target_resume", return_value=True), \
            patch.object(session_handoff, "resume_plan", return_value="send"):
        wake = handoff._resume_wake(SID, {"requested_by": "agent", "target_id": "target", "handoff_id": "h-1"}, "target")
    sent = session_handoff._resume_turn(SID, pending, "Target")
    assert (sent["profile_id"], (sent.get("overrides") or {}).get("model")) == (wake["profile_id"], wake.get("model"))
    await _received(wake)


async def _received(*wakes, **finalize):
    """What the other worker does with the moved timers: stages, accepts and publishes them."""
    from app.network import handoff

    token = f"lease-{len(wakes)}-{wakes[0]['id']}"
    handoff._stage_wakes(SID, "source", {"token": token, "wakes": list(wakes)}, None)
    if finalize:
        armed = _finalized(token, **finalize)
    else:
        armed = handoff._accept_owner(SID, "target", None, token)
    for row in armed:
        await wakeup_service._fire(row)


def _finalized(token, **finalize):
    """The new worker's answer to the old one's two messages at the end of a move."""
    from app.network import engine, handoff

    with patch.object(engine, "require_context", lambda: SimpleNamespace(device_id="target")):
        handoff._accept_owner(SID, "target", None, token)
        for release in (False, True):
            armed = handoff._finalize_wakes(SID, "source", {"token": token, "release": release, **finalize})
    return armed


async def _generated(asked):
    from app.core import generation_jobs
    from app.db import generation_jobs as store

    store.create({"id": "g-1", "instance_id": generation_jobs._instance(), "session_id": SID, "tool": "generateImage",
                  "kind": "image", "endpoint": "e", "spec": {"owner_asked": asked is OWNER}, "status": "completed",
                  "result": {}, "created_at": 1.0, "finished_at": 2.0})
    with patch.object(wakeup_service, "arm_persisted"):
        await generation_jobs._deliver_once("g-1")
    (stored,) = wakeups.get_session_wakeups(SID)
    await wakeup_service._fire(stored)


async def _answered(asked):
    from app.core.user_question_handler import user_question_handler

    live = _turn(asked, "caller", model="opus")
    await user_question_handler.post_question(
        request_id="q-1", tool_use_id="use-1", session_id=SID, broadcast_func=AsyncMock(),
        questions=[{"question": "Color?", "options": [{"label": "blue"}]}])
    turns.settle_turn(live["id"], "completed")
    turns.settle_turn(_turn(_other(asked), "helper", model="haiku")["id"], "completed")
    assert await user_question_handler.respond(
        request_id="q-1", answers={"Color?": "blue"}, session_id=SID, sender=asked)


async def _messaged(asked):
    """Another chat of the same key sends a message."""
    from app.core import session_orchestration

    database.create_session("other-chat", "caller", api_user_id=KEY_ID, is_active=True, mode="chat", project_id="p-1")
    _ran("other-chat", payload=asked, state="running")
    session_orchestration._queue("other-chat", {"session_id": SID, "message": "hello", "request_id": "r-1"}, "message")


async def _watched(asked):
    """Only the owner has a chat watch a pull request."""
    from app.core import pr_watch
    from app.db import pr_watches

    if asked is not OWNER:
        pytest.skip("the owner asked")
    watch = pr_watches.create(owner="admin", worker_id="here", repo="o/r", pr_number=1, pr_url=None,
                              pr_title=None, session_id=SID)
    assert (await pr_watch._wake(watch, [], "fix", 1))[0]


PLACES = pytest.mark.parametrize(
    "place", [_held, _restarted, _approved, _hand_off_notice, _resumed, _generated, _answered, _messaged, _watched],
    ids=lambda value: value.__name__.strip("_"))


def _turn(asked, agent, **overrides):
    turn = turns.enqueue_turn(SID, "user", prompt="work", profile_id=agent, payload=asked, overrides=overrides)
    assert turns.start_turn(turn["id"], None, "runner")
    return turn


@PLACES
@ASKED
@pytest.mark.parametrize("state", ["completed", "parked"])
async def test_what_goes_on_keeps_its_requesters_agent_and_model(chat, agents, place, asked, state):
    agents(caller="default", helper="default")
    for who, agent, model in ((asked, "caller", "opus"), (_other(asked), "helper", "haiku")):
        turn = _turn(who, agent, model=model)
        assert turns.park_turn(turn["id"]) if state == "parked" else turns.settle_turn(turn["id"], state)
        sessions.set_session_agent(SID, agent, by_key=who is BY_KEY)
    await place(asked)
    (queued,) = turns.get_queued_turns(SID)
    assert (queued["profile_id"], queued["overrides"].get("model")) == ("caller", "opus"), queued


@PLACES
@ASKED
async def test_without_a_turn_of_its_requester_it_takes_the_chats_own_agent(chat, agents, place, asked):
    if place is _answered:
        pytest.skip("whoever asked has a turn")
    agents(caller="default", helper="bypassPermissions")
    turns.settle_turn(_turn(_other(asked), "helper", model="haiku", _permission_ceiling="acceptEdits")["id"], "completed")
    await place(asked)
    (queued,) = turns.get_queued_turns(SID)
    assert queued["profile_id"] == "caller" and queued["overrides"].get("model") != "haiku", queued


@ASKED
async def test_a_limit_on_the_chats_last_turn_stays_a_limit(chat, asked):
    chain = {"orchestration_root": "root-1", "orchestration_depth": 3}
    turns.settle_turn(_turn({**_other(asked), **chain}, "helper", _permission_ceiling="default")["id"], "completed")
    await _restarted(asked)
    (queued,) = turns.get_queued_turns(SID)
    assert queued["overrides"] == {"_permission_ceiling": "default"}
    assert chain.items() <= queued["payload"].items()


@ASKED
async def test_a_worker_takes_the_effort_speed_and_window_of_whoever_asked(chat, asked):
    """Also one that a Swarm starts while the other's request runs."""
    from app.core import provider_agent

    turns.settle_turn(_turn(asked, "caller", effort="high", speed="fast", context_window=200_000)["id"], "completed")
    _turn(_other(asked), "helper", effort="low", speed="standard", context_window=1_000_000)
    caller, owners = database.get_session(SID), asked is OWNER
    assert (provider_agent._caller_effort(caller, for_owner=owners), provider_agent._caller_speed(caller, for_owner=owners),
            provider_agent._caller_context_window(caller, for_owner=owners)) == ("high", "fast", 200_000)
    # Asked by the running request itself.
    assert provider_agent._caller_effort(caller) == "low"


async def test_a_chat_without_a_key_goes_on_with_its_last_turn(chat, monkeypatch):
    """Whoever sent it, and the chat is read once."""
    database.create_session("own", "caller", is_active=True, mode="chat")
    for agent in ("caller", "helper"):
        turn = turns.enqueue_turn("own", "user", prompt="mine", profile_id=agent, payload={"user_id": "admin"},
                                  overrides={"model": agent})
        assert turns.start_turn(turn["id"], None, "runner")
        turns.settle_turn(turn["id"], "completed")
    reads, real = [], sessions.get_session
    monkeypatch.setattr(sessions, "get_session", lambda sid: reads.append(sid) or real(sid))
    await turn_scheduler._enqueue_context_wake("own", "agent_message", [], [], "go on")
    (queued,) = turns.get_queued_turns("own")
    assert (queued["profile_id"], queued["overrides"]) == ("helper", {"model": "helper"})
    assert reads == ["own"]


# -- instructions sent with a request ---------------------------------------

@WORK
@pytest.mark.parametrize("route", ["/conversation", "api_background", "api_stream"])
async def test_the_owners_work_reports_without_the_instructions_of_the_key(
        chat, http, agents, monkeypatch, work, route):
    agents(caller="default", helper="default")
    launch, ends = work(monkeypatch)
    async with _cleaned_up():
        await _runs(_queue(OWNER), launch)
        added = {"system_prompt_append": "BY THE KEY"}
        if route == "/conversation":
            theirs = await _by_conversation(http, "caller", overrides=added)
        else:  # As a run that goes past the turn queue is recorded.
            theirs = turns.record_adhoc_turn(SID, route, outcome="completed", prompt="theirs", profile_id="caller",
                                             overrides=added, payload={"api_user_id": KEY_ID})
        assert theirs["overrides"] == added
        await ends()
        assert await _woken() == [True]
        (report,) = turns.get_queued_turns(SID)
    assert "system_prompt_append" not in report["overrides"], report


@PLACES
@ASKED
async def test_what_goes_on_has_all_the_settings_of_its_requester_and_none_of_the_other(chat, agents, place, asked):
    agents(caller="default", helper="default")
    settings = {"model": "opus", "provider": "p-mine", "effort": "high", "system_prompt_append": "MINE"}
    turns.settle_turn(_turn(asked, "caller", **settings)["id"], "completed")
    turns.settle_turn(_turn(_other(asked), "caller", model="haiku", provider="p-theirs", effort="low",
                            system_prompt_append="THEIRS")["id"], "completed")
    await place(asked)
    (queued,) = turns.get_queued_turns(SID)
    if place is _answered:  # The turn that asked is the newest of its requester, and set only a model.
        settings = {"model": "opus"}
    assert queued["overrides"] == settings, queued


@ASKED
async def test_a_generation_goes_on_with_one_turn(chat, agents, asked):
    """Not the agent of the work still waiting with the model of a newer request."""
    agents(caller="default", helper="default")
    assert turns.park_turn(_turn(asked, "caller", model="opus")["id"])
    _turn(asked, "helper", model="haiku")
    await _generated(asked)
    (queued,) = turns.get_queued_turns(SID)
    assert (queued["profile_id"], queued["overrides"]["model"]) == ("caller", "opus")


LIMITS = {"tool_allowlist": ["Read", "Grep"], "tool_denylist": ["Bash"], "_permission_ceiling": "acceptEdits"}


def _worker_of(asked):
    """A Task worker started for ``asked``, whose first run is over."""
    database.create_session("worker-1", "caller", api_user_id=KEY_ID, parent_session_id=SID, is_worker=True,
                            permission_mode="acceptEdits", permission_ceiling="acceptEdits",
                            owner_worker=asked is OWNER)
    turn = turns.enqueue_turn("worker-1", "provider_agent", prompt="Look", profile_id="caller", payload=_follows(asked),
                              overrides={**LIMITS, "model": "opus", "system_prompt_append": "ROLE"})
    assert turns.start_turn(turn["id"], None, "runner")
    turns.settle_turn(turn["id"], "completed")


@ASKED
async def test_a_message_to_a_busy_worker_of_the_owner_joins_its_work(chat, monkeypatch, asked):
    database.create_session("own", "caller", is_active=True, mode="chat")
    database.create_session("worker-2", "caller", parent_session_id="own", is_worker=True)
    turn = turns.enqueue_turn("worker-2", "provider_agent", prompt="Look", profile_id="helper",
                              overrides={**LIMITS, "model": "haiku"})
    assert turns.start_turn(turn["id"], None, "runner")
    turn_manager.submit("worker-2", "user", prompt="more", profile_id="caller", payload={"user_id": "admin"})
    (queued,) = turns.get_queued_turns("worker-2")
    assert (queued["profile_id"], queued["overrides"]) == ("helper", {**LIMITS, "model": "haiku"})


# -- agents the key may use --------------------------------------------------

@pytest.mark.parametrize("change", [{"profile_ids": ["caller"]}, "delete"], ids=["unassigned", "deleted"])
@pytest.mark.parametrize("history", [True, False], ids=["earlier-turn", "no-turn"])
async def test_a_message_between_a_keys_chats_needs_an_agent_it_may_use(chat, env, change, history):
    """When it is sent, and again when it starts."""
    from app.core import api_user_scope, session_orchestration

    if history:
        turns.settle_turn(_turn(BY_KEY, "helper")["id"], "completed")
    else:
        sessions.set_session_agent(SID, "helper", by_key=True)
    database.create_session("other-chat", "caller", api_user_id=KEY_ID, is_active=True, mode="chat", project_id="p-1")
    _ran("other-chat", payload=BY_KEY, state="running")

    def send(request):
        return session_orchestration._queue(
            "other-chat", {"session_id": SID, "message": "hello", "request_id": request}, "message")
    assert send("r-1")["status"] == "queued"
    waiting, = turns.get_queued_turns(SID)
    assert not api_user_scope.start_refused(waiting)
    await env.change(change)
    assert api_user_scope.start_refused(waiting)
    with pytest.raises(PermissionError):
        send("r-2")
    assert len(turns.get_queued_turns(SID)) == 1


@ASKED
@pytest.mark.parametrize("worker", ["finished", "running"])
async def test_a_message_reaches_a_worker_only_on_an_agent_the_key_may_use(chat, env, asked, worker):
    from app.core import agent_messaging
    from app.core.task_registry import task_registry
    from fluid.tools.registry import ToolCtx

    _worker_of(asked)
    task_registry.start_task(SID, "worker-1", "agent", "Look", agent="Helper", tool_use_id="use-1",
                             owner_asked=asked is OWNER)
    if worker == "finished":
        task_registry.complete_task(SID, "worker-1", status="completed")
    else:
        _ran("worker-1", payload=asked, state="running")
    _ran(SID, payload=asked, state="running")
    await env.change({"profile_ids": ["helper"]})
    sent = await agent_messaging.make_message(lambda: SID)(
        {"to": "worker-1", "message": "Go on", "kind": "alert"}, ToolCtx())
    assert (sent.is_error, len(turns.get_queued_turns("worker-1"))) == ((False, 1) if asked is OWNER else (True, 0)), sent
    assert asked is OWNER or "not allowed to use agent" in sent.text


@ASKED
async def test_a_request_starts_only_on_an_agent_its_key_may_use(chat, env, asked):
    from app.core import api_user_scope

    waiting = _queue(asked)
    report = turns.enqueue_turn(SID, "unpark", prompt="done", profile_id="caller", payload=_follows(asked))
    await env.change({"profile_ids": ["helper"]})
    assert api_user_scope.start_refused(waiting) == (asked is BY_KEY)
    assert not api_user_scope.start_refused(report)


# -- timers -----------------------------------------------------------------

@ASKED
@pytest.mark.parametrize("act", ["message", "timer", "answer"])
async def test_a_timer_outlasts_what_the_other_requester_does(chat, monkeypatch, asked, act):
    launch, _ = _timer(monkeypatch)

    async def does(who):
        if act == "message":
            turn_manager.submit(SID, "user", prompt="other", profile_id="caller", payload=dict(who))
        elif act == "timer":
            await _runs(_queue(who), launch)
        else:
            await _answered(who)
    async with _cleaned_up():
        await _runs(_queue(asked), launch)
        (timer,) = wakeups.get_session_wakeups(SID)
        await does(_other(asked))
        assert timer["id"] in [row["id"] for row in wakeups.get_session_wakeups(SID)]
        for turn in turns.get_queued_turns(SID):
            turns.remove_queued_turn(turn["id"], "test")
        if act != "answer":  # The same question cannot be asked twice.
            await does(asked)
            assert timer["id"] not in [row["id"] for row in wakeups.get_session_wakeups(SID)]


@pytest.mark.parametrize("act", ["message", "timer"])
async def test_a_chat_without_a_key_has_one_timer(chat, monkeypatch, act):
    """Whoever set it: a wake stored without its requester goes too."""
    database.create_session("own", "caller", is_active=True, mode="chat")
    for i, asked in enumerate((True, None)):
        wakeups.create_wakeup(id=f"w-{i}", session_id="own", prompt="later", fire_at=9e9, source="schedule_wakeup",
                              owner_asked=asked)
    if act == "message":
        turn_manager.submit("own", "user", prompt="mine", profile_id="caller", payload={"user_id": "admin"})
        assert not wakeups.get_session_wakeups("own")
    else:
        async with _cleaned_up():
            stored = await wakeup_service.schedule(
                session_id="own", profile_id="caller", project_id=None, prompt="later", delay_seconds=3600, owner_asked=True)
            assert [row["id"] for row in wakeups.get_session_wakeups("own")] == [stored["id"]]


@ASKED
@pytest.mark.parametrize("sender", ["other", "own"])
@pytest.mark.parametrize("on", ["here", "moved"])
async def test_a_timer_fires_unless_its_own_requester_wrote_since(chat, agents, monkeypatch, asked, sender, on):
    """The message was sent after the timer was set, while the chat ran here or was moving."""
    from app.core import session_handoff
    from app.db import session_moves

    agents(caller="default", helper="default")
    settings = {"model": "sonnet", "effort": "high", "system_prompt_append": "MINE"}
    launch, _ = _timer(monkeypatch)
    writer = asked if sender == "own" else _other(asked)
    async with _cleaned_up():
        await _runs(turns.enqueue_turn(SID, "user", prompt="work", profile_id="caller", payload=asked, overrides=settings), launch)
        (timer,) = wakeups.get_session_wakeups(SID)
        if on == "here":
            # The send's own cancel did not reach the timer.
            with patch.object(turn_manager, "_supersede_wakeups"):
                turn_manager.submit(SID, "user", prompt="newer", profile_id="helper", payload=dict(writer),
                                    overrides={"model": "haiku", "system_prompt_append": "THEIRS"})
            with get_db() as conn:  # The test database's clock only counts seconds.
                conn.cursor().execute("UPDATE pending_wakeups SET created_at='2020-01-01 00:00:00'")
            await wakeup_service._fire(timer)
        else:
            from app.network import handoff

            pending = session_handoff.PendingHandoff("target", "Target", "", 1.0, handoff_id="h-1")
            session_handoff._save(SID, pending)
            with patch.dict(session_handoff._moving, {SID: pending}):
                turn_manager.submit(SID, "user", prompt="newer", profile_id="helper", payload=dict(writer))
            moved = handoff._session_wakes(SID)
            sent = []

            async def call(_target, _operation, body):
                sent.append(body)
                return {"finalized": True, "accepted": True}
            session_moves.set_wake_token(SID, "lease")
            wakeups.delete_session_wakeups(SID)
            with patch("app.network.control.call", call), patch.object(session_handoff, "_check_source_membership"):
                await session_handoff._finalize_moved_wakes(SID, "target", release=True)
            assert sent[0]["superseded"] and len(session_moves.get(SID)["held"]) == 1
            await _received(*moved, **{key: value for key, value in sent[0].items() if key.startswith("superseded")})
    fired = [turn for turn in turns.get_queued_turns(SID) if turn["source"] == "wakeup"]
    assert len(fired) == (sender == "other")
    if fired:  # With all that its turn was set to, on the model that ran.
        assert (fired[0]["profile_id"], fired[0]["overrides"]) == ("caller", {**settings, "model": "opus"})


@ASKED
async def test_a_message_on_the_new_worker_leaves_the_others_moved_timer(chat, asked):
    from app.network import handoff

    wakes = [{"id": f"w-{i}", "prompt": "later", "fire_at": 9e9, "source": source, "owner_asked": (who is OWNER)}
             for i, (who, source) in enumerate([(OWNER, "schedule_wakeup"), (BY_KEY, "schedule_wakeup"),
                                                (OWNER, "handoff_resume")])]
    handoff._stage_wakes(SID, "source", {"token": "lease", "wakes": wakes}, None)
    turn_manager.submit(SID, "user", prompt="newer", profile_id="caller", payload=dict(asked))
    _finalized("lease")
    assert {row["id"] for row in wakeups.get_session_wakeups(SID)} == {"w-2", "w-1" if asked is OWNER else "w-0"}


@pytest.mark.parametrize("ends", ["stop", "delete"])
async def test_stop_and_delete_end_the_moved_timers_of_both(chat, ends):
    from app.network import handoff

    handoff._stage_wakes(SID, "source", {"token": "lease", "wakes": [
        {"id": f"w-{i}", "prompt": "later", "fire_at": 9e9, "source": "schedule_wakeup", "owner_asked": bool(i)}
        for i in range(2)]}, None)
    if ends == "stop":
        wakeups.pop_named_wakeups(SID, [], ["lease"])
    else:
        wakeups.pop_session_wakeups(SID)
    _finalized("lease", superseded=True, superseded_by=[True])
    assert wakeups.get_session_wakeups(SID) == []


async def test_a_timer_of_a_chat_without_a_key_keeps_its_model_only(chat, monkeypatch):
    from tests.core.test_api_key_work_launch import builtin_tools_by_name

    database.create_session("own", "caller", is_active=True, mode="chat")
    turn = turns.enqueue_turn("own", "user", prompt="work", profile_id="caller", payload={"user_id": "admin"},
                              overrides={"effort": "high", "system_prompt_append": "MINE"})
    assert turns.start_turn(turn["id"], None, "runner")
    tool = builtin_tools_by_name("own", profile_id="caller", model="opus")["ScheduleWakeup"]
    async with _cleaned_up():
        await tool.handler({"delaySeconds": 3600, "prompt": "later"})
        (timer,) = wakeups.get_session_wakeups("own")
        turns.settle_turn(turn["id"], "completed")
        await wakeup_service._fire(timer)
    (queued,) = turns.get_queued_turns("own")
    assert (timer["overrides"], timer["owner_asked"], queued["overrides"]) == (None, False, {"model": "opus"})

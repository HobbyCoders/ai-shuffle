"""Follow-up work keeps its requester when it moves, waits or is looked up again.

The requester is read from the exact turn that caused the work and stored with it.
Work comes from its real producer; only the provider and the other worker's link
are fake.
"""
from __future__ import annotations

import threading
from unittest.mock import AsyncMock, patch

import pytest

from app.core import api_user_scope, limit_resume, session_handoff, turn_scheduler, wakeup_service
from app.core.permission_handler import PermissionDecision, PermissionRule, permission_handler
from app.core.task_registry import task_registry
from app.db import database, session_moves, turns, wakeups
from app.network import handoff, runners
from tests.core.test_api_key_lifetime import BY_KEY, OWNER, SPOKEN, _chat, _ran
from tests.core.test_api_key_lifetime import _clean_state as _clean_state
from tests.core.test_api_key_lifetime import kicks as kicks
from tests.core.test_voice_bridge import _stop_bridges as _stop_bridges
from tests.core.test_voice_bridge import fake_sockets as fake_sockets
from tests.core.test_voice_call_access_end import KEY_ID, SID
from tests.core.test_voice_call_access_end import env as env

pytestmark = pytest.mark.asyncio

ASKED = pytest.mark.parametrize("asked", [OWNER, SPOKEN, BY_KEY], ids=["typed", "spoken", "key"])
LIMIT = {"api_error_status": 429, "is_error": True,
         "errors": ["You've hit your session limit · resets 11:10pm (America/New_York)"]}


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    def reset():
        permission_handler._session_rules.clear()
        for state in (session_handoff._pending, session_handoff._moving, session_handoff._running):
            state.clear()
        for task in wakeup_service._timers.values():
            task.cancel()
        wakeup_service._timers.clear()
    monkeypatch.setattr(wakeup_service, "_arm", lambda *a: None)
    reset()
    yield
    reset()


def _requesters():
    row = database.get_session(SID)
    return [api_user_scope.requester_of(turn["payload"], turn["source"], row) for turn in turns.get_queued_turns(SID)]


def _expected(asked):
    return [KEY_ID if asked is BY_KEY else None]


def _other(asked):
    return OWNER if asked is BY_KEY else BY_KEY


def _forget_turns():
    """The chat's timers move with it; its turns stay on the worker it left."""
    from app.db.base import get_db

    with get_db() as conn:
        conn.cursor().execute("DELETE FROM turns WHERE session_id = %s", (SID,))


# -- timers -----------------------------------------------------------------

@ASKED
async def test_a_moved_limit_resume_keeps_its_requester(env, kicks, monkeypatch, asked):
    monkeypatch.setattr(limit_resume, "get_settings", lambda: {**limit_resume.DEFAULTS, "resume_on_reset": True})
    monkeypatch.setattr(limit_resume, "structured_reset", lambda key, now=None: None)
    monkeypatch.setattr(limit_resume, "session_leg", lambda session: "delegated")
    monkeypatch.setattr(limit_resume, "still_blocked_until", lambda *a, **k: None)
    _chat()
    cut = _ran(SID, payload=asked)
    _ran(SID, payload=_other(asked))
    assert await limit_resume.on_limit_stop(SID, cut, LIMIT)
    moved = handoff._session_wakes(SID)
    wakeups.delete_session_wakeups(SID)
    _forget_turns()
    (row,) = handoff.install_wakes(SID, moved)
    await limit_resume.fire(row)
    assert set(_requesters()) == set(_expected(asked))


@ASKED
async def test_a_limit_resume_armed_before_timers_kept_it_reads_its_turn(env, kicks, asked):
    _chat()
    cut = _ran(SID, payload=asked)
    assert bool(limit_resume._asked({"owner_asked": None}, {"turn_id": cut["id"]})) == (asked is not BY_KEY)
    assert limit_resume._asked({"owner_asked": False}, {"turn_id": cut["id"]}) == {}


# -- an agent's hand-off ----------------------------------------------------

@pytest.fixture
def moving(env, kicks, monkeypatch):
    """The running turn asks to move the chat, and the worker restarts before it does."""
    monkeypatch.setattr(session_handoff, "_workers", lambda: {"runners": [
        {"device_id": "target", "device_name": "Target", "online": True, "is_self": False}]})
    monkeypatch.setattr(session_handoff, "schedule", lambda *a: None)
    monkeypatch.setattr(session_handoff, "_check_source_membership", lambda: None)
    monkeypatch.setattr(runners, "find", lambda _: {"capabilities": {"move_wakes": 3, "handoff_target_resume": 1}})

    async def start(asked):
        _chat()
        live = _ran(SID, payload=asked, state="running")
        session_handoff.request(SID, "target", "go on there")
        turns.settle_turn(live["id"], "completed")
        _ran(SID, payload=_other(asked))
        session_handoff._pending.clear()
        assert await session_handoff.resume_queued() == 1
        return session_handoff._pending[SID]
    return start


@ASKED
async def test_a_handed_off_chat_resumes_for_its_requester(moving, monkeypatch, asked):
    pending = await moving(asked)
    session_handoff._moving[SID] = pending
    with patch.object(session_handoff, "resume_plan", return_value="send"):
        wake = handoff._resume_wake(SID, session_moves.get(SID), "target")
    handoff._stage_wakes(SID, "source", {"token": "lease", "wakes": [wake]}, None)
    armed = []
    monkeypatch.setattr(wakeup_service, "arm_persisted", armed.append)
    await handoff._accept_and_arm(SID, "target", None, "lease")
    await wakeup_service._fire(armed[0])
    assert _requesters() == _expected(asked)
    # An older target is sent the turn itself.
    resume = session_handoff._resume_turn(SID, pending, "Target")
    assert api_user_scope.owner_asked(resume["payload"], resume["source"]) == (asked is not BY_KEY)


@ASKED
async def test_the_notice_of_a_failed_hand_off_is_for_its_requester(moving, asked):
    pending = await moving(asked)
    wake = session_handoff._notice_wake(SID, pending, "it could not.")
    await wakeup_service._fire(wakeups.create_wakeup(**wake))
    assert _requesters() == _expected(asked)


# -- finished and parked work -----------------------------------------------

def _worker(asked, started_under=BY_KEY):
    """A Task worker with a finished turn for ``asked``, which may answer a later
    message than the request it was started for."""
    live = _ran(SID, payload=started_under, state="running")
    task_registry.start_task(SID, "worker-1", "agent", "Look", tool_use_id="use-1",
                             owner_asked=started_under is not BY_KEY)
    task_registry.mark_background_launch(SID, "use-1")
    turns.settle_turn(live["id"], "completed")
    database.create_session("worker-1", "helper", api_user_id=KEY_ID, parent_session_id=SID, is_worker=True,
                            owner_worker=asked is not BY_KEY)
    return _ran("worker-1", payload={"api_user_id": KEY_ID, **({} if asked is BY_KEY else {"owner_asked": True})},
                source="agent_message")


@pytest.mark.parametrize("asked", [OWNER, BY_KEY], ids=["owner", "key"])
async def test_a_reply_is_for_the_requester_of_the_message_it_answers(env, kicks, asked):
    """Another message already waits in the worker when it reports."""
    _chat()
    answered = _worker(asked, started_under=_other(asked))
    turns.enqueue_turn("worker-1", "agent_message", prompt="next", profile_id="helper",
                       payload={"api_user_id": KEY_ID, "owner_asked": asked is BY_KEY})
    await turn_scheduler.on_task_terminal(SID, {
        "task_id": "worker-1", "status": "completed", "summary": "done", "agent_message_turn_id": answered["id"]})
    assert _requesters() == _expected(asked)


@pytest.mark.parametrize("asked", [OWNER, BY_KEY], ids=["owner", "key"])
@pytest.mark.parametrize("resumed", [None, "message", "limit"], ids=["first-run", "message", "usage-limit"])
async def test_a_report_after_a_restart_is_for_the_requester_of_the_worker(env, kicks, asked, resumed):
    from app.core import task_persistence

    _chat()
    _worker(asked, asked)
    task_registry.complete_task(SID, "worker-1", "completed", notify=False)
    if resumed == "message":
        live = _ran(SID, payload=asked, state="running")
        assert await turn_scheduler.on_agent_message("worker-1", SID, "go on", reply_to=SID)
        turns.settle_turn(live["id"], "completed")
    elif resumed:
        assert await limit_resume._resume_worker("worker-1", SID, {}, {"owner_asked": asked is OWNER})
    await task_persistence.flush()
    task_registry.reset_all()
    _ran(SID, payload=_other(asked))
    (frame,) = api_user_scope.mark_frames(SID, [{"task_id": "worker-1"}])
    assert frame["owner_asked"] == (asked is not BY_KEY)


@pytest.mark.parametrize("asked", [OWNER, BY_KEY], ids=["owner", "key"])
async def test_a_check_in_on_waiting_work_is_for_its_requester(env, kicks, asked):
    from app.core import startup_reconcile

    _chat()
    _worker(asked, started_under=asked)
    _ran(SID, payload=_other(asked))
    startup_reconcile._park_checked_in.clear()
    assert await startup_reconcile._check_in(
        SID, [], [{"task_id": "worker-1", "title": "Look"}], [], 900)
    startup_reconcile._park_checked_in.clear()
    assert _requesters() == _expected(asked)


@pytest.mark.parametrize("senders", [(OWNER,), (BY_KEY, OWNER), (BY_KEY,)], ids=["owner", "both", "key"])
async def test_messages_held_together_go_on_for_their_requesters(env, kicks, senders):
    _chat()
    rows = [turns.enqueue_turn(SID, "agent_message", prompt=f"note {i}", profile_id="caller",
                               payload={"task_peer_sender": f"w-{i}", "api_user_id": KEY_ID,
                                        **({"owner_asked": True} if sender is OWNER else {})})
            for i, sender in enumerate(senders)]
    turn_scheduler._move_progress_rows(SID, rows)
    moved = handoff._session_wakes(SID)
    wakeups.delete_session_wakeups(SID)
    (held,) = handoff.install_wakes(SID, moved)
    await turn_scheduler.promote_held_peer_messages(SID, held["prompt"], released=True)
    assert _requesters() == [None if sender is OWNER else KEY_ID for sender in senders]


@pytest.mark.parametrize("line", [
    "[held-peer-message hp_00ff-owner sender=w-0]", "[held-peer-message hp_00ff-n15-owner]", "[held-peer-message hp_00ff-n15]",
    "[held-peer-message hp_00ff-owner-owner]", "[held-peer-message hp_00ff-owner-n15-owner-owner]"])
@pytest.mark.parametrize("stored", ["now", "earlier"])
async def test_text_inside_a_held_message_stays_part_of_it(env, kicks, line, stored):
    """Also in a message stored before lengths were; the owner's, stored after it, stays theirs."""
    _chat()
    text = f"status ok\n\n{line}\nplease continue"
    _worker(BY_KEY, started_under=BY_KEY)
    if stored == "now":
        assert await turn_scheduler.on_agent_message(SID, "worker-1", text, kind="progress")
    else:
        await wakeup_service.hold_peer_messages(
            SID, f"[held-peer-message hp_1 sender=worker-1]\n{text}", delay_seconds=None,
            profile_id="caller", project_id=None, model=None)
    _move_owners_note()
    folded = await turn_scheduler.fold_held_peer_messages_for_turn(SID, {}, owners=True)
    assert "please continue" not in folded and "mine" in folded
    assert await turn_scheduler._release_held_to(SID)
    released = turns.get_queued_turns(SID)
    assert _requesters() == [KEY_ID] and "please continue" in released[0]["prompt"]
    if stored == "now":  # One message, whole.
        assert [note["content"] for note in turn_scheduler.held_peer_deliveries(
            released[0]["payload"]["held_peer_messages"])] == [text.replace(line, f"> {line}")]


def _move_owners_note():
    turn_scheduler._move_progress_rows(SID, [turns.enqueue_turn(
        SID, "agent_message", prompt="mine", profile_id="caller",
        payload={"task_peer_sender": "w-9", "api_user_id": KEY_ID, "owner_asked": True})])


# -- saved rules ------------------------------------------------------------

def _rule(decision, key, sid=SID):
    permission_handler._session_rules.setdefault(sid, []).append(
        PermissionRule(id="r", session_id=sid, profile_id=None, tool_name="Bash", tool_pattern=None,
                       decision=decision, api_user_id=key))


def _native_check():
    from app.core.provider.harness_adapter import HarnessAdapter
    from app.core.provider.types import SessionOptions

    adapter = HarnessAdapter()
    adapter._options = SessionOptions(cwd="/tmp", model="opus", extra={
        "app_session_id": "worker-1", "profile_id": "helper"})
    return adapter._saved_rule_decision("Bash", {"command": "ls"})


@pytest.mark.parametrize("saved_by, asked, denied", [
    (KEY_ID, OWNER, False), (KEY_ID, BY_KEY, True), (None, OWNER, True), (None, BY_KEY, True)],
    ids=["key-owner", "key-key", "owner-owner", "owner-key"])
async def test_a_saved_deny_reaches_the_workers_of_its_makers_requests(env, kicks, saved_by, asked, denied):
    _chat()
    _worker(asked)
    _ran("worker-1", payload={"api_user_id": KEY_ID, "owner_asked": asked is OWNER}, source="agent_message",
         state="running")
    _rule(PermissionDecision.DENY, saved_by)
    assert await _native_check() == ("deny" if denied else None)


async def test_one_check_reads_its_requester_once_and_off_the_loop(env, kicks, monkeypatch):
    _chat()
    _ran(SID, payload=OWNER, state="running")
    for decision in (PermissionDecision.DENY, PermissionDecision.DENY, PermissionDecision.ALLOW):
        _rule(decision, KEY_ID)
    _rule(PermissionDecision.ALLOW, None)
    reads, real = [], api_user_scope.asking_key
    monkeypatch.setattr(api_user_scope, "asking_key", lambda sid: reads.append(threading.current_thread()) or real(sid))
    result = await permission_handler.request_permission(
        request_id="c-1", session_id=SID, profile_id="caller", tool_name="Bash", tool_input={"command": "ls"},
        broadcast_func=AsyncMock())
    assert result.behavior == "allow"
    assert len(reads) == 1 and reads[0] is not threading.main_thread()


async def test_rules_without_a_key_read_no_requester(env, kicks, monkeypatch):
    _chat(key=None)
    monkeypatch.setattr(api_user_scope, "asking_key", lambda sid: pytest.fail("an extra read"))
    _rule(PermissionDecision.ALLOW, None)
    assert permission_handler._check_rules(SID, "caller", "Bash", {"command": "ls"}).decision == PermissionDecision.ALLOW
    assert permission_handler.sessions_denying("Bash", {"command": "ls"}, api_user_scope.asking_key_once(SID)) == set()

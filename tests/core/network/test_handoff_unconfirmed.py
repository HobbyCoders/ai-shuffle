"""A held message (or resume turn) whose send may have applied is never reported as not sent.

Two in-process workers with their own databases (``pair``): A owned the chat
and holds the owner's messages, B now owns it. A's control calls run B's real
handler; a lost reply is a handler that ran and an answer that never came back
(the 5xx form of ``MaybeApplied``).
"""
import asyncio
from unittest.mock import AsyncMock

import pytest

from app.core import session_handoff as sh, turn_manager
from app.db import database, session_events, session_moves, turns
from app.db.base import get_db
from app.network import control, handoff
from tests.core.network.test_handoff import pair  # noqa: F401 - fixture
from tests.core.test_checkout_transfer import repositories  # noqa: F401 - fixture

SID = "handoff-test"


class _Crash(BaseException):
    """A's process ends mid-call: nothing after the send runs."""


def notes(worker):
    with worker.active():
        return [row["payload"]["data"] for row in session_events.get_events(SID, 0)
                if row["event_type"] == "system.note" and row["payload"].get("subtype") == sh.SUBTYPE]


def queued_on(worker, prompt):
    with worker.active(), get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM turns WHERE session_id=%s AND prompt=%s", (SID, prompt))
        return [turns._row(row) for row in cursor.fetchall()]


@pytest.fixture
def moved(pair, monkeypatch):  # noqa: F811
    """A held "one" while its move to B waited; B now owns the chat.

    Returns (a, b, pending, wire): ``wire`` decides each control call A sends
    (``"ok"``, ``"lost"`` (B applies it, the answer is a 502), ``"502"`` (B never
    sees it), ``"down"`` (nothing sent), ``"old"`` (B refuses it as an
    unknown operation) or ``"crash"`` (B applies it and A's process ends
    before the answer)) from the action and body.
    """
    a, b, _, _ = pair
    monkeypatch.setattr(sh, "_pending", {})
    monkeypatch.setattr(sh, "_workers", lambda: {"runners": [
        {"device_id": b.device_id, "device_name": "B", "online": True, "is_self": False},
    ]})
    monkeypatch.setattr(turn_manager, "_kick", lambda session_id: None)
    monkeypatch.setattr(sh, "_notify", AsyncMock())
    monkeypatch.setattr(sh, "FORWARD_WINDOW_S", 0.2)
    monkeypatch.setattr(sh, "FORWARD_RETRY_S", 0.05)
    # B drops a repeated command id (move_wakes 1+): A retries a lost reply.
    monkeypatch.setattr(handoff, "carries_wakes", lambda target: True)
    wire = {"rule": lambda action, body: "ok"}

    async def call(device, action, body, **kwargs):
        worker, sender = (a, b) if device == a.device_id else (b, a)
        verdict = wire["rule"](action, body) if device == b.device_id else "ok"
        if verdict == "down":
            raise control.RunnerUnreachable("Couldn't reach B from A (connection refused on its only route).")
        if verdict == "502":
            raise control.MaybeApplied("HTTP 502 Bad gateway")
        if verdict == "old":
            raise control.ControlRefused("Unknown move operation")
        with worker.active():
            result = await control.handle(action, body, from_device=sender.device_id)
        if verdict == "lost":
            raise control.MaybeApplied("HTTP 502 Bad gateway")
        if verdict == "crash":
            raise _Crash
        return result

    monkeypatch.setattr(control, "call", call)
    with a.active():
        sh.request(SID, b.device_id)
        pending = sh.pending_for(SID)
        assert turn_manager._submit_blocking(SID, "user", prompt="one", profile_id="default").startswith(sh.HELD_PREFIX)
    with b.active():
        asyncio.run(handoff.receive(database.get_session(SID)))
        assert database.get_session(SID)["owner_device_id"] == b.device_id
    return a, b, pending, wire


def held_send(action, body):
    return action == "turns" and body.get("prompt") == "one"


def by_id(action, body):
    return action == "session-move" and body.get("op") == "held-status"


def deliver(a, b, pending):
    with a.active():
        asyncio.run(sh._moved(SID, pending, b.device_id))
        assert session_moves.get(SID) is None


def test_a_held_message_whose_reply_was_lost_is_reported_as_delivered(moved):
    a, b, pending, wire = moved
    wire["rule"] = lambda action, body: "lost" if held_send(action, body) else "ok"
    deliver(a, b, pending)
    assert len(queued_on(b, "one")) == 1
    assert [note["status"] for note in notes(b)] == ["moved"]
    sh._notify.assert_not_awaited()


def test_a_held_message_the_new_worker_cannot_confirm_may_already_have_arrived(moved):
    a, b, pending, wire = moved
    wire["rule"] = lambda action, body: "502" if held_send(action, body) else "ok"
    deliver(a, b, pending)
    assert queued_on(b, "one") == []
    note = notes(b)[-1]
    assert note["status"] == "held_failed" and note["count"] == 0 and note["unconfirmed"] == 1
    assert note["messages"] == ["one"]
    assert "B did not confirm 1 of your messages: “one”." in note["content"]
    assert "may already have arrived; check there before sending it again" in note["content"]
    assert "Send them again there" not in note["content"]


def test_an_older_new_worker_that_cannot_answer_by_id_is_not_told_to_resend(moved):
    a, b, pending, wire = moved
    wire["rule"] = lambda action, body: ("lost" if held_send(action, body)
                                         else "old" if by_id(action, body) else "ok")
    deliver(a, b, pending)
    assert len(queued_on(b, "one")) == 1
    note = notes(b)[-1]
    assert note["status"] == "held_failed" and note["count"] == 0 and note["unconfirmed"] == 1
    # Its older wording for a message it did not confirm, never "Send them again".
    assert "B did not confirm 1 of your messages: “one”. Check there before sending them again." in note["content"]
    assert "Send them again there" not in note["content"]


def test_a_held_message_that_never_left_is_still_reported_as_not_sent(moved):
    a, b, pending, wire = moved
    asked = []

    def rule(action, body):
        if by_id(action, body):
            asked.append(body)
        return "down" if held_send(action, body) else "ok"
    wire["rule"] = rule
    deliver(a, b, pending)
    assert queued_on(b, "one") == []
    note = notes(b)[-1]
    assert note["status"] == "held_failed" and note["count"] == 1 and note["unconfirmed"] == 0
    assert "Could not send 1 of your messages to B" in note["content"] and "Send them again there." in note["content"]
    # Nothing was ever sent, so there is nothing to ask about.
    assert asked == []


def resume_send(action, body):
    return action == "turns" and str(body.get("command_id") or "").startswith(sh.RESUME_COMMAND_PREFIX)


@pytest.fixture
def resumed(moved, monkeypatch):
    """``moved`` for an agent's hand-off whose resume turn A sends after the held message."""
    a, b, pending, wire = moved
    monkeypatch.setattr(handoff, "resume_carry", lambda target: True)
    with a.active():
        session_moves.set_resume_exported(SID, pending.handoff_id, b.device_id, exported=False)
    assert pending.by == "agent"
    return moved


def resume_turns(worker):
    with worker.active(), get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM turns WHERE session_id=%s AND command_id LIKE %s",
                       (SID, sh.RESUME_COMMAND_PREFIX + "%"))
        return list(cursor.fetchall())


def test_a_resume_whose_reply_was_lost_is_not_reported_as_failed(resumed):
    a, b, pending, wire = resumed
    wire["rule"] = lambda action, body: "lost" if resume_send(action, body) else "ok"
    deliver(a, b, pending)
    assert len(queued_on(b, "one")) == 1 and len(resume_turns(b)) == 1
    assert [note["status"] for note in notes(b)] == ["moved"]


def test_a_resume_the_new_worker_cannot_confirm_may_already_be_running(resumed):
    a, b, pending, wire = resumed
    wire["rule"] = lambda action, body: "502" if resume_send(action, body) else "ok"
    deliver(a, b, pending)
    assert resume_turns(b) == []
    note = notes(b)[-1]
    assert note["status"] == "resume_failed" and note["unconfirmed"] == 1
    assert "B did not confirm that this chat continued there" in note["content"]
    assert "It may already be running; check there before sending a message." in note["content"]


def test_an_older_new_worker_keeps_the_resume_failure_wording(resumed):
    a, b, pending, wire = resumed
    wire["rule"] = lambda action, body: ("lost" if resume_send(action, body)
                                         else "old" if by_id(action, body) else "ok")
    deliver(a, b, pending)
    note = notes(b)[-1]
    assert note["status"] == "resume_failed" and "unconfirmed" not in note
    assert note["content"].startswith("Could not continue this chat on B (it did not answer for 1 minute).")


def test_a_resume_that_never_left_is_reported_as_failed_without_asking(resumed):
    a, b, pending, wire = resumed
    asked = []

    def rule(action, body):
        if by_id(action, body):
            asked.append(body)
        return "down" if resume_send(action, body) else "ok"
    wire["rule"] = rule
    deliver(a, b, pending)
    note = notes(b)[-1]
    assert note["status"] == "resume_failed" and "Send a message there to continue." in note["content"]
    assert asked == []


def test_the_new_owner_answers_by_the_rule_it_drops_a_repeat_by(moved):
    a, b, pending, wire = moved
    deliver(a, b, pending)
    [turn] = queued_on(b, "one")
    with b.active():
        assert sh._held_present(SID, [turn["command_id"], "never-sent"]) == [turn["command_id"]]
        for bad in ("x", ["x"] * (sh.HELD_STATUS_BATCH + 1), [""], [1]):
            with pytest.raises(ValueError):
                sh._held_present(SID, bad)


class _Restart(Exception):
    pass


def test_an_attempt_before_a_restart_still_counts_when_the_window_ends_after_it(moved, monkeypatch):
    a, b, pending, wire = moved
    wire["rule"] = lambda action, body: "502" if held_send(action, body) else "ok"
    real_waited = sh._waited

    def restart(deadline, delay):
        raise _Restart
    monkeypatch.setattr(sh, "_waited", restart)
    with a.active():
        # The process ends while it waits to retry: the held message stays stored.
        asyncio.run(sh._moved(SID, pending, b.device_id))
        [entry] = session_moves.get(SID)["held"]
        assert entry["prompt"] == "one"
    # After the restart B is down for the whole window (``resume_queued``).
    monkeypatch.setattr(sh, "_waited", real_waited)
    wire["rule"] = lambda action, body: "down" if held_send(action, body) or by_id(action, body) else "ok"
    with a.active():
        asyncio.run(sh.deliver_held(SID, b.device_id, "B"))
        assert session_moves.get(SID) is None
    note = notes(b)[-1]
    assert note["status"] == "held_failed" and note["count"] == 0 and note["unconfirmed"] == 1
    assert "may already have arrived" in note["content"]


def crash_before_the_answer(a, b, pending, wire, sends):
    """B applies the send ``sends`` matches and A's process ends before its answer."""
    wire["rule"] = lambda action, body: "crash" if sends(action, body) else "ok"
    with a.active(), pytest.raises(_Crash):
        asyncio.run(sh._moved(SID, pending, b.device_id))


def forget_moves(monkeypatch):
    """The move state of a fresh process (both workers share this module here)."""
    for name, empty in (("_pending", {}), ("_running", set()), ("_waiting", {}), ("_moving", {}),
                        ("_delivering", set()), ("_tasks", set())):
        monkeypatch.setattr(sh, name, empty)


def boot(a, monkeypatch):
    """A starts again (``resume_queued``) with nothing in memory, and its deliveries finish."""
    forget_moves(monkeypatch)

    async def run():
        await sh.resume_queued()
        await asyncio.gather(*list(sh._tasks))
    with a.active():
        asyncio.run(run())
        assert session_moves.get(SID) is None


def test_a_restart_while_a_held_send_is_unanswered_never_reports_it_as_not_sent(moved, monkeypatch):
    a, b, pending, wire = moved
    crash_before_the_answer(a, b, pending, wire, held_send)
    with a.active():
        [entry] = session_moves.get(SID)["held"]
        assert entry[sh.ATTEMPTED_KEY] is True
    # B is down for the whole window after the restart, and cannot be asked.
    wire["rule"] = lambda action, body: "down" if held_send(action, body) or by_id(action, body) else "ok"
    boot(a, monkeypatch)
    assert len(queued_on(b, "one")) == 1
    note = notes(b)[-1]
    assert note["status"] == "held_failed" and note["count"] == 0 and note["unconfirmed"] == 1
    assert "may already have arrived; check there before sending it again" in note["content"]


def test_after_a_restart_the_new_worker_confirms_a_held_send_whose_answer_never_came(moved, monkeypatch):
    a, b, pending, wire = moved
    crash_before_the_answer(a, b, pending, wire, held_send)
    wire["rule"] = lambda action, body: "down" if held_send(action, body) else "ok"
    boot(a, monkeypatch)
    assert len(queued_on(b, "one")) == 1
    assert [note["status"] for note in notes(b)] == ["moved"]


def test_a_send_that_never_left_clears_its_mark(moved):
    a, b, pending, wire = moved
    wire["rule"] = lambda action, body: "down" if held_send(action, body) else "ok"
    marks = []
    real = session_moves.mark_held

    def spy(session_id, held_id, key, on=True):
        marks.append(on)
        return real(session_id, held_id, key, on)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(session_moves, "mark_held", spy)
        deliver(a, b, pending)
    # Each send is marked before it leaves and cleared once it is known not to have.
    assert marks and marks[0] is True and marks[-1] is False
    assert marks == [True, False] * (len(marks) // 2)
    assert notes(b)[-1]["count"] == 1


def test_a_restart_while_the_resume_is_unanswered_never_reports_it_as_failed(resumed, monkeypatch):
    a, b, pending, wire = resumed
    crash_before_the_answer(a, b, pending, wire, resume_send)
    with a.active():
        row = session_moves.get(SID)
        assert row["held"] == [] and row["resume_attempted"]
    wire["rule"] = lambda action, body: "down" if resume_send(action, body) else "ok"
    boot(a, monkeypatch)
    assert len(resume_turns(b)) == 1
    assert [note["status"] for note in notes(b)] == ["moved"]


def test_after_a_restart_a_resume_the_new_worker_cannot_confirm_may_already_be_running(resumed, monkeypatch):
    a, b, pending, wire = resumed
    crash_before_the_answer(a, b, pending, wire, resume_send)
    wire["rule"] = lambda action, body: "down" if resume_send(action, body) or by_id(action, body) else "ok"
    boot(a, monkeypatch)
    note = notes(b)[-1]
    assert note["status"] == "resume_failed" and note["unconfirmed"] == 1
    assert "It may already be running; check there before sending a message." in note["content"]


def test_a_resent_message_the_new_owner_holds_for_its_own_move_is_held_once(moved, monkeypatch):
    a, b, pending, wire = moved
    deliver(a, b, pending)
    forget_moves(monkeypatch)
    monkeypatch.setattr(sh, "_workers", lambda: {"runners": [
        {"device_id": a.device_id, "device_name": "A", "online": True, "is_self": False},
    ]})
    with b.active():
        sh.request(SID, a.device_id)  # B's own move waits: what arrives now is held there
    with a.active():
        first, again = (asyncio.run(control.submit_turn(
            b.device_id, SID, prompt="two", source="user", profile_id="default", command_id="cmd-two"))
            for _ in range(2))
    assert first["turn_id"].startswith(sh.HELD_PREFIX) and again["turn_id"] == first["turn_id"]
    with b.active():
        assert [entry["prompt"] for entry in session_moves.get(SID)["held"]] == ["two"]
        assert sh._held_present(SID, ["cmd-two"]) == ["cmd-two"]

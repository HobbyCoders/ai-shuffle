"""A queued message a Stop named cannot start until that Stop's cleanup is consumed."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from tests.db.postgres_harness import requires_real_pg
from tests.db.test_event_write_lock_timeout_postgres import (
    cluster, connect, session_id,  # noqa: F401 - private-cluster fixtures
)

pytestmark = requires_real_pg
ME = "this-install"


def _enqueue(sid, prompt):
    from app.db import turns

    return turns.enqueue_turn(sid, "user", prompt=prompt, profile_id="default",
                              payload={turns.PERSON_INPUT_KEY: True})


def _stop(sid, kind, live):
    """The Stop of each kind of chat; returns its receipt with the slot free."""
    from app.db import turns

    if kind == "running":
        row = turns.interrupt_turn(sid, "stop", stop_background=True, source="user_stop")
        turns.settle_turn(live["id"], "aborted", stop_reason="interrupted")
        return row["payload"][turns.STOP_RECEIPT_KEY]
    if kind == "crashed":
        [row] = turns.stop_orphaned_turns(sid, live["id"], capture_input=True)
        return row["payload"][turns.STOP_RECEIPT_KEY]
    if kind == "parked":
        turns.park_turn(live["id"])
    return turns.capture_stop_receipt(sid, live["id"] if kind == "parked" else None, None)


@pytest.mark.parametrize("kind", ["running", "parked", "crashed", "idle"])
async def test_only_the_cleanup_decides_a_stopped_message(session_id, monkeypatch, kind):  # noqa: F811
    from app.core import stop_receipts as consumer
    from app.core.config import settings
    from app.core.task_persistence import flush
    from app.core.task_registry import task_registry
    from app.db import stop_receipts, turns

    monkeypatch.setattr(settings, "instance_id", ME)
    live = None if kind == "idle" else turns.start_turn(_enqueue(session_id, "old")["id"], None, ME)
    b = _enqueue(session_id, "B")
    receipt = _stop(session_id, kind, live)
    assert receipt["queued"] == [b["id"]]
    [cleanup] = [stop_receipts.get(rid) for rid in receipt["cleanup_receipts"]]
    try:
        assert session_id not in turns.list_claimable_sessions()
        assert turns.pop_ready(session_id) is None
        c = _enqueue(session_id, "C")
        with ThreadPoolExecutor(4) as installs:
            claims = installs.map(lambda n: turns.start_turn(b["id"], None, f"install-{n}"), range(8))
            assert list(claims) == [None] * 8
        assert turns.list_claimable_sessions([session_id]) == [session_id]
        assert turns.pop_ready(session_id)["id"] == c["id"]
        assert turns.start_turn(c["id"], None, "install-2")["state"] == "running"
        await consumer.consume(cleanup)
        assert stop_receipts.get(cleanup["id"])["consumed_at"] is not None
        assert (turns.get_turn(b["id"])["state"], turns.get_turn(c["id"])["state"]) == ("aborted", "running")
    finally:
        task_registry.clear_session(session_id)
        await flush()


def test_a_turn_recovered_from_a_crash_is_not_held_back(session_id):  # noqa: F811
    """It is older than the Stop, but it was running: the Stop did not name it."""
    from app.db import turns

    old = turns.start_turn(_enqueue(session_id, "old")["id"], None, ME)
    b = _enqueue(session_id, "B")
    receipt = turns.read_stop_receipt(session_id)
    assert turns.requeue_turn(old["id"])["insert_order"] < receipt["input_cutoff"]
    assert turns.start_turn(b["id"], None, ME) is None
    assert turns.pop_ready(session_id)["id"] == old["id"]
    assert turns.start_turn(old["id"], None, ME)["state"] == "running"


def test_a_stop_that_a_message_can_overtake_holds_nothing_back_in_an_idle_chat(session_id):  # noqa: F811
    from app.db import turns

    row = _enqueue(session_id, "sent as Stop was pressed")
    assert turns.read_stop_receipt(session_id)["cleanup_receipts"] == []
    assert turns.start_turn(row["id"], None, ME)["state"] == "running"


@pytest.mark.parametrize("moment", ["before", "after"])
def test_a_stop_during_the_move_of_a_progress_note_reaches_it(session_id, monkeypatch, moment):  # noqa: F811
    """A Stop waits for no lock, so it can commit on either side of the merge's read of the Stop sequence."""
    from app.core import turn_scheduler, wakeup_service
    from app.db import stop_receipts, turns, wakeups

    parked = turns.start_turn(_enqueue(session_id, "old")["id"], None, ME)
    turns.park_turn(parked["id"])
    note = turns.enqueue_turn(session_id, "agent_message", prompt="tests 40/80", profile_id="default",
                              payload={turn_scheduler.AGENT_MESSAGE_KIND_KEY: turn_scheduler.PROGRESS_KIND})
    merge, stops = wakeups.merge_session_wakeup, []

    def stop():
        with ThreadPoolExecutor(1) as other:
            stops.append(other.submit(turns.read_stop_receipt, session_id).result(10))

    def merging(**kwargs):
        if moment == "before":
            stop()
        merged = merge(**kwargs)
        if moment == "after":
            stop()
        return merged

    monkeypatch.setattr(wakeups, "merge_session_wakeup", merging)
    monkeypatch.setattr(wakeup_service, "after_hold_merge", lambda *a: None)
    turn_scheduler._move_progress_rows(session_id, [note])
    assert note["id"] in stops[0]["queued"] and stop_receipts.get(stops[0]["cleanup_receipts"][0])
    assert turns.get_turn(note["id"])["state"] == "queued"
    assert wakeups.get_session_wakeups(session_id) == []

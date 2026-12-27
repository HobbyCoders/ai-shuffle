"""``sessions.work_baseline_ms``: the working total when the owner's last message
started work.

The chat's own timer ("Working for ...") shows the session's working total
minus this baseline, so it counts working time since that message. Only a
message that opens a turn moves it; a wake never does, and neither does a
message folded into a turn already running.
"""

from datetime import datetime, timezone

import pytest

from app.core import session_runtime, startup_reconcile
from app.core.models import Session
from app.db import database, turns
from app.db.base import get_db
from app.network import engine, policy
from tests.db.migration_helpers import column_names
from tests.db.test_session_work_time import _backdate_segment, _mk, _park, _run


def _since_message(session_id: str) -> int | None:
    """What the chat's timer shows, in ms: the client's sum, from the row."""
    row = database.get_session(session_id)
    if row["work_baseline_ms"] is None:
        return None
    open_ms = turns.interval_ms(row["work_started_at"], datetime.now(timezone.utc))
    return int(row["work_ms"] or 0) + open_ms - int(row["work_baseline_ms"])


def _about(value: int | None, seconds: int) -> bool:
    return value is not None and (seconds - 1) * 1000 <= value <= (seconds + 3) * 1000


def _start(session_id: str, source: str, *, join: bool = False, **fields) -> dict:
    turn = turns.enqueue_turn(session_id, source, prompt="p", **fields)
    started = turns.start_turn(turn["id"], can_resume=(lambda _p, _q: True) if join else None)
    assert started is not None
    return started


def test_a_message_starts_the_clock_at_zero(mock_db):
    sid = _mk("wb-first")
    assert _since_message(sid) is None  # nothing known before the first message
    first = _run(sid, seconds=90)
    assert _about(_since_message(sid), 90)
    turns.settle_turn(first["id"], "completed")

    second = _run(sid, seconds=20)
    assert _about(_since_message(sid), 20)
    turns.settle_turn(second["id"], "completed")
    # Time at rest after the answer adds nothing.
    assert _about(_since_message(sid), 20)


@pytest.mark.parametrize("joins", [True, False], ids=["same-turn", "own-turn"])
@pytest.mark.parametrize("wake", ["unpark", "unpark_pump", "wakeup", "agent_message", "promotion",
                                  "auto_continue", "watch"])
def test_wakes_never_restart_the_clock(mock_db, wake, joins):
    """Two background reports, whichever turn id the wake runs under."""
    sid = _mk(f"wb-wake-{wake}-{joins}")
    live = _run(sid, seconds=60)
    baseline = database.get_session(sid)["work_baseline_ms"]
    for _ in range(2):
        _park(sid, live["id"])
        _backdate_segment(sid, 30)  # the background agent works for 30s
        live = _start(sid, wake, join=joins)
    assert database.get_session(sid)["work_baseline_ms"] == baseline
    assert _about(_since_message(sid), 120)


def test_a_message_folded_into_a_running_turn_does_not_restart_the_clock(mock_db):
    sid = _mk("wb-steer")
    live = _run(sid, seconds=60)
    steer = turns.enqueue_turn(sid, "user", prompt="also this")
    assert turns.start_turn(steer["id"]) is None  # the live turn holds the slot
    assert turns.absorb_queued_turn(steer["id"])
    assert _about(_since_message(sid), 60)
    turns.settle_turn(live["id"], "completed")
    assert _about(_since_message(sid), 60)


@pytest.mark.parametrize("joins", [True, False], ids=["joins", "own-turn"])
def test_a_message_sent_while_parked_starts_at_zero_either_way(mock_db, joins):
    """The owner cannot see whether his message joined the parked turn."""
    sid = _mk(f"wb-parked-{joins}")
    first = _run(sid, seconds=60)
    _park(sid, first["id"])
    _backdate_segment(sid, 600)
    started = _start(sid, "user", join=joins)
    assert (started["id"] == first["id"]) is joins
    assert _about(_since_message(sid), 0)
    # The session's own total is untouched by the new baseline.
    assert database.get_session(sid)["work_ms"] >= 659_000


@pytest.mark.parametrize("joins", [True, False], ids=["same-turn", "own-turn"])
@pytest.mark.parametrize("source, shown", [("unpark", 660), ("user", 0)])
def test_a_park_without_its_marker_still_counts(mock_db, source, shown, joins):
    """A park on a sub-agent only the durable record knows has no marker. Resuming
    the parked row in place leaves nothing else that says the chat was parked."""
    sid = _mk(f"wb-markerless-{source}-{joins}")
    first = _run(sid, seconds=60)
    assert turns.park_turn(first["id"], ["task-1"]) is not None
    assert not database.get_session(sid)["parked_task_kind"]
    _backdate_segment(sid, 600)
    started = _start(sid, source, join=joins)
    assert (started["id"] == first["id"]) is joins
    assert _about(_since_message(sid), shown)
    assert database.get_session(sid)["work_ms"] >= 659_000


@pytest.mark.parametrize("joins", [True, False], ids=["same-turn", "own-turn"])
@pytest.mark.parametrize("remote", [False, True], ids=["local-work", "remote-work"])
async def test_a_restart_drops_a_park_without_its_marker(mock_db, remote, joins):
    """The worker was down for an hour: the wake that follows must not count it,
    unless another worker kept the park's background work running."""
    sid = _mk(f"wb-restart-{remote}-{joins}")
    first = _run(sid, seconds=60)
    assert turns.park_turn(first["id"], ["task-1"]) is not None
    if remote:
        with get_db() as conn:
            conn.cursor().execute(
                "INSERT INTO background_tasks (session_id, task_id, kind, status, remote_device_id) "
                "VALUES (%s, 'task-1', 'agent', 'running', 'dev-2')", (sid,))
    _backdate_segment(sid, 3600)
    await startup_reconcile.reconcile_from_durable_truth()
    _start(sid, "unpark", join=joins)
    assert _about(_since_message(sid), 3660 if remote else 60)


def test_a_send_that_loses_to_a_wake_follows_the_running_turn(mock_db):
    """Sent while parked, but a wake already runs when the server takes it: the
    message is folded into that turn, so the clock carries on, once."""
    sid = _mk("wb-race")
    first = _run(sid, seconds=60)
    _park(sid, first["id"])
    send = turns.enqueue_turn(sid, "user", prompt="and this")
    wake = turns.enqueue_turn(sid, "unpark", prompt="w", at_front=True)
    assert turns.start_turn(wake["id"]) is not None
    assert turns.start_turn(send["id"]) is None
    assert turns.absorb_queued_turn(send["id"])
    assert _about(_since_message(sid), 60)


def test_a_send_that_outlives_the_wake_starts_at_zero(mock_db):
    sid = _mk("wb-race-own")
    first = _run(sid, seconds=60)
    _park(sid, first["id"])
    send = turns.enqueue_turn(sid, "user", prompt="and this")
    wake = _start(sid, "unpark")
    turns.settle_turn(wake["id"], "completed")
    assert turns.start_turn(send["id"]) is not None
    assert _about(_since_message(sid), 0)


def test_time_waiting_on_an_answer_does_not_count(mock_db):
    sid = _mk("wb-answer")
    _run(sid, seconds=60)
    assert turns.pause_session_work(sid)
    held = _since_message(sid)
    assert _about(held, 60)
    assert _since_message(sid) == held  # frozen while blocked
    assert turns.resume_session_work(sid)
    assert _about(_since_message(sid), 60)


def test_a_crash_retry_of_the_same_message_keeps_its_baseline(mock_db):
    """The retry is not a new message: work banked before a prompt still counts."""
    sid = _mk("wb-crash")
    turn = _run(sid, seconds=60)
    turns.pause_session_work(sid)
    turns.resume_session_work(sid)
    assert turns.requeue_turn(turn["id"]) is not None
    assert turns.start_turn(turn["id"]) is not None
    assert _about(_since_message(sid), 60)


def test_compact_and_send_counts_from_the_compaction(mock_db):
    sid = _mk("wb-compact")
    done = _run(sid, seconds=60)
    turns.settle_turn(done["id"], "completed")
    send = turns.enqueue_turn(sid, "user", prompt="go on", payload={"compact_first": True})
    compact_id = send["payload"]["compact_before_turn_id"]
    assert turns.start_turn(compact_id) is not None
    assert _about(_since_message(sid), 0)
    _backdate_segment(sid, 30)
    with get_db() as conn:
        conn.cursor().execute(
            "UPDATE turns SET started_at = NOW() - make_interval(secs => 30) WHERE id = %s", (compact_id,))
    turns.settle_turn(compact_id, "completed")
    assert turns.start_turn(send["id"]) is not None
    assert _about(_since_message(sid), 30)


def test_the_message_starts_the_clock_when_its_compaction_never_ran(mock_db):
    sid = _mk("wb-compact-removed")
    done = _run(sid, seconds=60)
    turns.settle_turn(done["id"], "completed")
    send = turns.enqueue_turn(sid, "user", prompt="go on", payload={"compact_first": True})
    turns.settle_turn(send["payload"]["compact_before_turn_id"], "aborted")
    assert turns.start_turn(send["id"]) is not None
    assert _about(_since_message(sid), 0)


@pytest.mark.parametrize("source,payload,moves", [
    ("queue", {}, True), ("api", {}, True), ("worktree", {}, True), ("connector", {}, True),
    ("user", {"question_answer_human_input": True}, True),
    # Away mode answered in the owner's place; Retry re-runs without new words.
    ("user", {"question_answer_human_input": False}, False),
    ("resume", {}, False), ("automation", {}, False), ("provider_agent", {}, False),
])
def test_which_sources_are_the_owners_message(mock_db, source, payload, moves):
    sid = _mk(f"wb-src-{source}-{len(payload)}-{moves}")
    first = _run(sid, seconds=60)
    turns.settle_turn(first["id"], "completed")
    _start(sid, source, payload=payload)
    assert _about(_since_message(sid), 0 if moves else 60)


# ---------------------------------------------------------------------------
# The row on its way to clients and other workers
# ---------------------------------------------------------------------------


def test_session_payload_carries_the_baseline(mock_db):
    sid = _mk("wb-payload")
    assert Session(**database.get_session(sid)).work_baseline_ms is None
    _run(sid)
    assert Session(**database.get_session(sid)).work_baseline_ms == 0


@pytest.mark.asyncio
async def test_the_live_row_update_carries_the_baseline(mock_db, monkeypatch):
    from app.core import sync_engine as sync_mod

    sid = _mk("wb-push")
    sent = []

    async def capture(**kwargs):
        sent.append(kwargs["updates"])

    monkeypatch.setattr(sync_mod.sync_engine, "broadcast_user_session_updated", capture)
    first = _run(sid, seconds=60)
    turns.settle_turn(first["id"], "completed")
    _run(sid)
    await session_runtime._broadcast_work_time(sid)
    assert sent[-1]["work_baseline_ms"] == sent[-1]["work_ms"] >= 59_000


def test_the_baseline_travels_and_an_older_owner_clears_it():
    """An older worker moves ``work_ms`` on but knows no baseline, so a stale one
    must go: it would read as a much longer time. Rows that never had one keep
    the content hash an older build stored."""
    coll = policy.collection("sessions")
    assert "work_baseline_ms" in coll.fields
    old = {"id": "s", "work_ms": 9_000_000}
    assert engine.content_hash(coll, {**old, "work_baseline_ms": None}) == engine.content_hash(coll, old)
    assert engine.content_hash(coll, {**old, "work_baseline_ms": 5}) != engine.content_hash(coll, old)
    assert coll.materialize_hook(old)["work_baseline_ms"] is None
    assert coll.materialize_hook({**old, "work_baseline_ms": 5})["work_baseline_ms"] == 5


def test_init_adds_the_column_to_an_existing_db(mock_db):
    sid = _mk("wb-legacy")
    mock_db.execute("ALTER TABLE sessions DROP COLUMN work_baseline_ms")
    mock_db.execute("DELETE FROM schema_version")
    mock_db.execute("INSERT INTO schema_version (version) VALUES (90)")
    mock_db.commit()
    assert "work_baseline_ms" not in column_names(mock_db, "sessions")

    database.init_database()
    database.init_database()  # every start runs it again

    assert "work_baseline_ms" in column_names(mock_db, "sessions")
    assert database.get_session(sid)["work_baseline_ms"] is None

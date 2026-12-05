"""Unit tests for the derived lifecycle view (app.core.lifecycle_state).

Every scenario is produced by REAL writer sequences — a claimed run in the
durable ``runs`` table (the streaming authority since the v2 cutover), the
task registry's start/complete/clear, the durable parked marker written by
``turn_finalize.persist_turn_end_state`` (V2: the live store and its
end_streaming marker write are deleted), real sessions/turns rows — never by
planting dicts into private state. One narrow exception: the pool-peek union
test (the pooled SDK client cannot be spawned in a unit test).
"""

import pytest

from app.core.lifecycle_state import (
    STATE_IDLE,
    STATE_PARKED_WITH_WORK,
    STATE_STREAMING,
    STATE_WAKING,
    compute,
)
from app.core.task_registry import task_registry
from app.core.turn_finalize import persist_turn_end_state
from app.db import database
from app.db import runs


@pytest.fixture(autouse=True)
def _fresh_streaming_status():
    """The runs-backed busy view keeps a module-global TTL cache — isolate it."""
    from app.core import streaming_status

    streaming_status._reset_state()
    yield
    streaming_status._reset_state()


def _drift_classes(snap):
    return [entry.split()[0] for entry in snap.drift]


# =============================================================================
# State derivation
# =============================================================================


async def test_expired_lease_reads_idle(mock_db):
    """An active run whose lease lapsed (crashed runner) is NOT streaming."""
    sid = "lstate-expired-lease"
    runs.claim_run(sid, "runner-1", -1)  # lease already expired on insert

    snap = await compute(sid)

    assert snap.live_store_streaming is False
    assert snap.state == STATE_IDLE


async def test_pool_peek_unions_into_streaming(mock_db, monkeypatch):
    """Belt-and-braces: a turn whose run claim FAILED records unfenced and reads
    idle from the runs table, but the pooled client's is_streaming peek still
    knows a turn is in flight — the union must classify it as streaming."""
    from app.core import session_pool as session_pool_module

    class _State:
        is_connected = True
        is_streaming = True

    class _Pool:
        def peek(self, sid):
            return _State()

    monkeypatch.setattr(
        session_pool_module, "get_session_pool", lambda: _Pool()
    )

    snap = await compute("lstate-pool-union")  # no run row at all

    assert snap.pool_streaming is True
    assert snap.state == STATE_STREAMING


async def test_parked_with_work_state(mock_db):
    sid = "lstate-parked"
    database.create_session(session_id=sid, profile_id="default")
    task_registry.start_task(sid, "t1", "agent", "bg work")
    # V2: the turn-end finalize persists the durable parked marker for the
    # live background work (the live store's end_streaming write is deleted).
    await persist_turn_end_state(sid)
    try:
        snap = await compute(sid)
    finally:
        task_registry.clear_session(sid)

    assert snap.state == STATE_PARKED_WITH_WORK
    assert [t["id"] for t in snap.active_tasks] == ["t1"]
    assert [t["id"] for t in snap.background_work] == ["t1"]
    # The finalize persisted the durable parked marker for the live bg work.
    assert snap.parked_task_kind == "agent"
    # Marker + parked state agree: no parked-marker drift.
    assert "class=parked-marker-while-idle" not in _drift_classes(snap)


async def test_waking_outranks_parked_with_work(mock_db):
    """Both a committed follow-up AND visible work: the committed follow-up is
    the stronger claim about what happens next. V2: the wake signal is a queued
    ``source=unpark`` turn (the legacy registry latch is deleted)."""
    from app.db import turns as turns_db

    sid = "lstate-precedence"
    task_registry.start_task(sid, "t1", "agent", "bg work")
    turns_db.enqueue_turn(sid, "unpark", prompt="<task-notification>...")
    try:
        snap = await compute(sid)
    finally:
        task_registry.clear_session(sid)

    assert snap.state == STATE_WAKING
    assert snap.active_tasks  # the work is still visible in the snapshot


async def test_streaming_outranks_everything(mock_db):
    from app.db import turns as turns_db

    sid = "lstate-stream-precedence"
    runs.claim_run(sid, "runner-1", 60)
    task_registry.start_task(sid, "t1", "agent", "bg work")
    turns_db.enqueue_turn(sid, "unpark", prompt="<task-notification>...")
    try:
        snap = await compute(sid)
    finally:
        task_registry.clear_session(sid)

    assert snap.state == STATE_STREAMING


# =============================================================================
# V2 turns — additive lifecycle derivations (D3)
# =============================================================================

async def test_waking_state_via_queued_unpark_turn(mock_db):
    """A queued ``source=unpark`` turn (a wake is imminent) reads as waking and
    folds into the composed ``unpark_pending`` wire value."""
    from app.db import turns as turns_db

    sid = "lstate-waking-unpark-turn"
    turns_db.enqueue_turn(sid, "unpark", prompt="<task-notification>...")

    snap = await compute(sid)

    assert snap.state == STATE_WAKING
    assert snap.unpark_pending is True


async def test_queued_user_turn_is_not_waking(mock_db):
    """Only unpark queued turns trigger waking; a queued user turn does not."""
    from app.db import turns as turns_db

    sid = "lstate-queued-user"
    turns_db.enqueue_turn(sid, "user", prompt="p")

    snap = await compute(sid)

    assert snap.state == STATE_IDLE


async def test_parked_with_work_via_parked_turn(mock_db):
    """A parked turn (foreground done, background work survives) reads as
    parked_with_work even when the registry has no visible tasks."""
    from app.db import turns as turns_db

    sid = "lstate-parked-turn"
    tid = turns_db.enqueue_turn(sid, "user", prompt="p")["id"]
    turns_db.start_turn(tid, run_id="run-x")
    turns_db.park_turn(tid, ["task-1"])

    snap = await compute(sid)

    assert snap.state == STATE_PARKED_WITH_WORK


async def test_parked_with_work_clears_after_settle_parked_turns(mock_db):
    """LEG 2: 'parked' is a TERMINAL state settle_turn refuses to move, so a
    session that parked on now-finished background work would read
    parked_with_work forever. settle_parked_turns flips the stale row to
    'completed'; with no visible tasks the session then reads idle."""
    from app.db import turns as turns_db

    sid = "lstate-parked-settle"
    tid = turns_db.enqueue_turn(sid, "user", prompt="p")["id"]
    turns_db.start_turn(tid, run_id="run-x")
    turns_db.park_turn(tid, ["task-1"])

    # Before: the parked row alone (no registry tasks) drives parked_with_work.
    before = await compute(sid)
    assert before.state == STATE_PARKED_WITH_WORK

    # The background work has finished; settle the stale parked row.
    settled = turns_db.settle_parked_turns(sid)
    assert settled == 1

    after = await compute(sid)
    assert after.state == STATE_IDLE


# =============================================================================
# Drift sensor
# =============================================================================


async def test_drift_background_work_with_dead_pool_client(mock_db):
    """Registry says a background agent is running, but no pooled SDK client
    exists to deliver its completion — the strand-forever precursor."""
    sid = "lstate-drift-deadclient"
    task_registry.start_task(sid, "t1", "agent", "bg work")
    try:
        snap = await compute(sid)
    finally:
        task_registry.clear_session(sid)

    assert snap.background_work
    assert snap.pool_present is False
    assert "class=bg-work-dead-client" in _drift_classes(snap)


async def test_monitor_shell_does_not_trip_dead_client_drift(mock_db):
    """App-managed Monitor shells (kind=shell, NOT sdk-backgrounded) are
    independent of the pooled client and must not read as strandable work."""
    sid = "lstate-monitor-shell"
    task_registry.start_task(sid, "sh1", "shell", "npm run dev")
    try:
        snap = await compute(sid)
    finally:
        task_registry.clear_session(sid)

    assert snap.state == STATE_PARKED_WITH_WORK  # still visible on the taskbar
    assert snap.background_work == []  # but it parks nothing
    assert "class=bg-work-dead-client" not in _drift_classes(snap)

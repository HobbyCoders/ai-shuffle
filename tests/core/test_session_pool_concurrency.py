"""
Concurrency-safety tests for the SessionPool (prod-readiness Phase 2.3).

Two hazards are covered:

  1. "dictionary changed size during iteration": mutation methods (remove,
     remove_dead, remove_broken, evict_dead) pop entries from the live pool
     dict WITHOUT holding `_eviction_lock`, while eviction sweeps iterate that
     same dict. All sweep iterations must run over snapshots so a concurrent
     removal can never raise RuntimeError.

  2. Lock held across slow teardown: `evict_if_needed` used to hold the
     (non-reentrant) `_eviction_lock` across graceful_disconnect — up to
     several seconds of subprocess exit-grace — stalling every new-session
     admission behind it. The lock must now cover ONLY victim selection +
     dict removal; teardown and the eviction callback run after release, in a
     tracked task (test_session_pool_background_close.py).

No Postgres / SDK needed — adapters are mocked and disconnect is an AsyncMock,
matching tests/core/test_session_pool_eviction_guard.py.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.core.session_pool as sp
from app.core.session_pool import SessionPool, SessionState
from app.core.task_registry import task_registry


# ─── Helpers ──────────────────────────────────────────────────────────────


def _make_state(
    *, is_streaming: bool = False, idle_seconds: float = 0.0,
    connected: bool = True, alive: bool = True,
) -> SessionState:
    """Build a SessionState backed by a mock adapter with an awaitable disconnect.

    The adapter's subprocess PID resolves to None, so no real process is ever
    touched. `idle_seconds` backdates last_activity so
    evict_idle can be exercised without sleeping.
    """
    adapter = MagicMock()
    adapter.is_alive.return_value = alive
    adapter.is_connected.return_value = connected
    adapter.subprocess_pid.return_value = None
    adapter.disconnect = AsyncMock()
    adapter.release_dead_transport = AsyncMock()

    last_activity = datetime.now(timezone.utc) - timedelta(seconds=idle_seconds)
    started = datetime.now(timezone.utc) if is_streaming else None
    return SessionState(
        adapter=adapter,
        is_connected=connected,
        is_streaming=is_streaming,
        streaming_started_at=started,
        last_activity=last_activity,
    )


@pytest.fixture(autouse=True)
def _isolate_registry_and_reaper():
    """Keep the global registry + reaper tree isolated per test."""
    task_registry.reset_all()
    sp._terminated_trees.clear()
    yield
    task_registry.reset_all()
    sp._terminated_trees.clear()


# ─── (2) Eviction lock is NOT held across subprocess teardown ───────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("removal", ["capacity", "eviction", "explicit"])
async def test_removed_state_invalidated_before_teardown_suspends(monkeypatch, removal):
    pool = SessionPool(max_size=1)
    state = _make_state()
    pool.put("removed", state)
    snapshot_started = asyncio.Event()
    finish_snapshot = asyncio.Event()

    async def _snapshot(*args, **kwargs):
        snapshot_started.set()
        await finish_snapshot.wait()
        return []

    monkeypatch.setattr(sp.asyncio, "to_thread", _snapshot)
    if removal == "capacity":
        operation = pool.evict_if_needed()
    elif removal == "eviction":
        operation = pool._do_evict("removed", state)
    else:
        operation = pool.remove("removed")
    task = asyncio.create_task(operation)
    try:
        await asyncio.wait_for(snapshot_started.wait(), timeout=2)
        assert pool.peek("removed") is None
        assert state.is_connected is False
        assert not pool._eviction_lock.locked()
        state.adapter.disconnect.assert_not_awaited()
    finally:
        finish_snapshot.set()
        await asyncio.wait_for(task, timeout=2)
        await asyncio.wait_for(pool.wait_closed("removed"), timeout=2)

    state.adapter.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_eviction_callback_runs_outside_lock():
    """A callback that re-enters the pool (calls evict_if_needed) must not
    deadlock on the non-reentrant lock."""
    pool = SessionPool(max_size=1)
    reentered: list[object] = []

    async def _reentrant_cb(sid: str, reason: str) -> None:
        # Re-enter the pool's locked path from inside the eviction callback.
        reentered.append(await asyncio.wait_for(pool.evict_if_needed(), timeout=1))

    pool.set_eviction_callback(_reentrant_cb)
    pool.put("a", _make_state())

    evicted = await asyncio.wait_for(pool.evict_if_needed(), timeout=2)
    assert evicted == "a"
    await asyncio.wait_for(pool.wait_closed("a"), timeout=2)
    assert reentered == [None]  # callback ran and re-acquired the lock fine


# ─── (1) Iteration vs concurrent mutation ───────────────────────────────────


@pytest.mark.asyncio
async def test_evict_if_needed_scan_survives_mutation_during_iteration(monkeypatch):
    """Deterministic regression for the 'dict changed size during iteration'
    hazard: the busy-check mutates the pool mid-scan (simulating a concurrently
    scheduled removal). The snapshot iteration must neither raise RuntimeError
    nor evict a wrong entry."""
    pool = SessionPool(max_size=2)
    for i in range(4):
        pool.put(f"s{i}", _make_state())

    calls: list[str] = []
    original = pool._has_background_work

    def _mutating_busy_check(session_id: str) -> bool:
        calls.append(session_id)
        if session_id == "s0":
            # A "concurrent" removal deletes a LATER entry while the scan is
            # mid-iteration over the pool dict.
            pool._pool.pop("s3", None)
            return True  # keep scanning past s0
        return original(session_id)

    monkeypatch.setattr(pool, "_has_background_work", _mutating_busy_check)

    evicted = await pool.evict_if_needed()  # old code: RuntimeError here

    assert evicted == "s1"  # s0 busy, s1 next LRU candidate
    assert "s3" not in pool
    assert set(pool._pool) == {"s0", "s2"}


# ─── Concurrent sweeps + removals: no errors, no double teardown ────────────


@pytest.mark.asyncio
async def test_concurrent_evict_and_remove_same_session_single_teardown():
    """evict_if_needed racing remove() on the same session: dict pop is the
    arbiter, so exactly one side tears the session down."""
    pool = SessionPool(max_size=1)
    state = _make_state()

    async def _yielding_disconnect(*args, **kwargs):
        await asyncio.sleep(0)

    state.adapter.disconnect = AsyncMock(side_effect=_yielding_disconnect)
    pool.put("contested", state)

    results = await asyncio.gather(
        pool.evict_if_needed(),
        pool.remove("contested"),
        return_exceptions=True,
    )

    assert not any(isinstance(r, Exception) for r in results), results
    assert "contested" not in pool
    await asyncio.wait_for(pool.wait_closed("contested"), timeout=2)
    # Exactly one of the two paths won the pop and disconnected.
    assert state.adapter.disconnect.await_count == 1

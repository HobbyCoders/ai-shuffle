"""Regression tests for connection retention and slot reclamation in app.db.base.

Covers the leak fixed in ``_close_connection``: psycopg2's
ThreadedConnectionPool.putconn() rolls back the connection *before* it
removes the slot from ``_used``/``_rused``. When that rollback raises (the
server dropped the connection), the slot was leaked permanently and the old
bare ``except: pass`` hid it. ``_close_connection`` must now force the slot
free so the pool cannot exhaust itself with phantom "in use" connections.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import threading
import time

import psycopg2
import psycopg2.pool
import pytest

import app.db.base as base


@pytest.mark.asyncio
@pytest.mark.parametrize("slow_holder_setup", [False, True], ids=["ready", "delayed"])
@pytest.mark.parametrize("engine", ["native", "delegated"])
@pytest.mark.parametrize("phase", ["node", "terminal", "cli-id"])
async def test_turn_writes_outlast_ordinary_pool_deadline(
    retaining_pool: tuple[base._RetainingThreadedConnectionPool, list[_PhysicalConn]],
    monkeypatch: pytest.MonkeyPatch,
    engine: str,
    phase: str,
    slow_holder_setup: bool,
) -> None:
    from app.core.provider.fluid_pg_store import (
        PgFluidStore, _append_node_sync, _set_cli_session_id_sync,
    )
    from app.db.async_database import run_sync
    from fluid.engine.delegated import DelegatedLoop
    from fluid.engine.native import NativeLoop
    from fluid.events.model import ErrorEvent, TurnComplete
    from fluid.messages import Message
    from fluid.store.base import SessionNode

    pool, physical = retaining_pool
    pool._reserved = 2
    monkeypatch.setattr(base, "get_connection", base._get_pg_connection)
    ordinary_wait = 0.05
    # Room for all 45 queued writes to drain on a loaded worker; the native
    # cases alone take up to ~2 s on Windows under -n 2.
    monkeypatch.setattr(base, "_TURN_POOL_ACQUIRE_MAX_WAIT_SECONDS", 10.0)

    def commit(self: _PhysicalConn) -> None:
        pass

    monkeypatch.setattr(_PhysicalConn, "commit", commit, raising=False)
    monkeypatch.setattr(_FakeCursor, "rowcount", 1, raising=False)

    async def finish(index: int) -> None:
        sid = f"turn-{index}"
        store = PgFluidStore()
        if engine == "native":
            loop = NativeLoop(provider=object(), store=store, model="test", session_id=sid)
        else:
            loop = DelegatedLoop(store=store, model="test", session_id=sid)
        try:
            # Drive the real node and terminal-event writers, not a retry mock.
            node = SessionNode(
                node_id=f"node-{index}", parent_id=None,
                message=Message(role="assistant", content=[]),
            )
            if phase == "cli-id":
                await run_sync(_set_cli_session_id_sync, sid, f"cli-{index}")
            if phase == "node":
                await run_sync(_append_node_sync, sid, node)
            event = await loop._emit(TurnComplete(
                session_id=sid, stop_reason="end_turn", num_model_calls=1,
            ))
            if phase != "node":
                await run_sync(_append_node_sync, sid, node)
            assert isinstance(event, TurnComplete)
            assert not any(isinstance(e, ErrorEvent) for e in loop.bus.log(sid))
        finally:
            await loop.aclose()

    with ExitStack() as holders:
        # Fill the ordinary slots synchronously, before imposing the deliberately
        # tiny deadline. A slow checkout holds the FIFO admission ticket through
        # its health check; concurrent holders could otherwise time out behind it
        # with free slots, never reach the barrier, and mask the real assertion.
        with monkeypatch.context() as setup:
            if slow_holder_setup:
                is_live = base._connection_is_live

                def delayed_check(pool, conn):
                    time.sleep(ordinary_wait * 2)
                    return is_live(pool, conn)

                setup.setattr(base, "_connection_is_live", delayed_check)
            for _ in range(pool.maxconn - pool._reserved):
                holders.enter_context(base.get_db())
        monkeypatch.setattr(base, "_POOL_ACQUIRE_MAX_WAIT_SECONDS", ordinary_wait)
        tasks = [asyncio.create_task(finish(index)) for index in range(45)]
        try:
            # Ordinary callers still time out, while turn writes stay queued.
            with pytest.raises(psycopg2.pool.PoolError, match="exhausted"):
                await asyncio.to_thread(base._get_pg_connection)
            await asyncio.sleep(0.1)
            assert not any(task.done() for task in tasks)
            assert len(physical) <= pool.maxconn - pool._reserved
        finally:
            holders.close()
            await asyncio.gather(*tasks)
    statements = [sql for conn in physical for sql in conn.executed]
    assert sum("INSERT INTO fluid_session_nodes" in sql for sql in statements) == 45
    assert sum("INSERT INTO fluid_session_events" in sql for sql in statements) == 45
    # Only the shared disk wait, which uses a reserved slot under the lease limits.
    assert {sql for sql in statements if sql.startswith("SET")} == {
        "SET LOCAL lock_timeout = '500ms'", "SET LOCAL statement_timeout = '1500ms'"}
    assert not pool._used and not pool._waiters and not pool._lease_waiters
    assert base._pool_acquire_wait.get() is None
    assert not base._lease_checkout.get()


def test_turn_admission_is_bounded_and_does_not_take_lease_slots(
    retaining_pool: tuple[base._RetainingThreadedConnectionPool, list[_PhysicalConn]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool, _ = retaining_pool
    pool._reserved = 2
    monkeypatch.setattr(base, "get_connection", base._get_pg_connection)
    monkeypatch.setattr(base, "_TURN_POOL_ACQUIRE_MAX_WAIT_SECONDS", 0.05)

    def commit(self: _PhysicalConn) -> None:
        pass

    monkeypatch.setattr(_PhysicalConn, "commit", commit, raising=False)
    held = [pool.getconn() for _ in range(pool.maxconn - pool._reserved)]
    started = time.monotonic()
    try:
        with pytest.raises(psycopg2.pool.PoolError, match="exhausted"):
            with base.get_turn_db():
                pytest.fail("turn admission consumed a lease slot")
        assert time.monotonic() - started < 1
        assert base._pool_acquire_wait.get() is None
        assert not pool._waiters
        # Lease callers, unlike turn writers, can still use the reservation.
        with base.get_lease_db():
            pass
    finally:
        for conn in held:
            pool.putconn(conn)


def test_turn_transaction_failure_is_not_retried(
    retaining_pool: tuple[base._RetainingThreadedConnectionPool, list[_PhysicalConn]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool, _ = retaining_pool
    monkeypatch.setattr(base, "get_connection", base._get_pg_connection)
    with pytest.raises(ValueError, match="write failed"):
        with base.get_turn_db():
            raise ValueError("write failed")
    assert pool.pressure_stats()["acquisitions"] == 1
    assert base._pool_acquire_wait.get() is None
    assert not pool._used


def test_event_admission_timeout_never_borrows_a_connection(
    retaining_pool: tuple[base._RetainingThreadedConnectionPool, list[_PhysicalConn]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool, _ = retaining_pool
    slots = threading.BoundedSemaphore(1)
    slots.acquire()
    monkeypatch.setattr(base, "_event_write_slots", slots)
    monkeypatch.setattr(base, "_TURN_POOL_ACQUIRE_MAX_WAIT_SECONDS", 0.01)
    try:
        with pytest.raises(psycopg2.pool.PoolError, match="event write admission"):
            with base.get_event_db():
                pytest.fail("no event slot available")
        assert pool.pressure_stats()["acquisitions"] == 0
    finally:
        slots.release()


@pytest.mark.parametrize("reserved, succeeds", [(0, False), (2, True)])
def test_concurrent_holders_cannot_starve_renewal(retaining_pool, monkeypatch, reserved, succeeds):
    from app.db import runs, turns

    pool, _ = retaining_pool
    pool._reserved = reserved
    monkeypatch.setattr(base, "get_connection", base._get_pg_connection)
    monkeypatch.setattr(base, "_POOL_ACQUIRE_MAX_WAIT_SECONDS", 0.1)
    monkeypatch.setattr(_PhysicalConn, "commit", lambda self: None, raising=False)
    monkeypatch.setattr(_FakeCursor, "rowcount", 1, raising=False)
    monkeypatch.setattr(_FakeCursor, "fetchall", lambda self: [], raising=False)
    n = pool.maxconn - reserved
    ready = threading.Barrier(n + 1)
    release = threading.Event()

    def holder():
        with base.get_db():
            ready.wait(timeout=3)
            assert release.wait(3)

    with ThreadPoolExecutor(max_workers=n + 1) as executor:
        holders = [executor.submit(holder) for _ in range(n)]
        try:
            ready.wait(timeout=3)
            # An ordinary waiter ahead of renewal must not block the lease FIFO.
            ordinary = executor.submit(base._get_pg_connection)
            if succeeds:
                assert runs.renew_run("run", "owner", 1, 60)
                assert turns.reap_expired() == []
            else:
                with pytest.raises(psycopg2.pool.PoolError, match="exhausted"):
                    runs.renew_run("run", "owner", 1, 60)
            with pytest.raises(psycopg2.pool.PoolError, match="exhausted"):
                ordinary.result(timeout=2)
        finally:
            release.set()
        for future in holders:
            future.result(timeout=3)
    assert not pool._used and not pool._waiters and not pool._lease_waiters
    assert base._lease_checkout.get() is False


class _FakeConn:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class _RollbackFailsPool:
    """Mimics psycopg2 putconn: the normal return path raises (rollback on a
    dead connection), leaving the slot in ``_used``; close=True discards it
    cleanly and frees the slot.
    """

    def __init__(self, conn):
        self._lock = threading.Lock()
        self._used = {1: conn}
        self._rused = {id(conn): 1}
        self.calls = []

    def putconn(self, conn=None, key=None, close=False):
        self.calls.append(close)
        if not close:
            raise psycopg2.OperationalError("server closed the connection unexpectedly")
        k = self._rused.pop(id(conn), None)
        if k is not None:
            self._used.pop(k, None)


def test_close_connection_reclaims_slot_when_rollback_fails(monkeypatch):
    conn = _FakeConn()
    pool = _RollbackFailsPool(conn)
    monkeypatch.setattr(base, "_pg_pool", pool)

    base._close_connection(conn)

    # Normal putconn was tried, then the close=True retry reclaimed the slot.
    assert pool.calls == [False, True]
    assert pool._used == {}
    assert pool._rused == {}


class _FakeCursor:
    def __init__(self, conn):
        self._conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def execute(self, sql, params=None):
        self._conn.executed.append(sql)
        if self._conn.ping_error is not None:
            raise self._conn.ping_error

    def fetchone(self):
        return None

    def close(self):
        self._conn.cursors_closed += 1


class _PhysicalConn(_FakeConn):
    """Only the physical connection is fake; pool bookkeeping is psycopg2's."""

    def __init__(self):
        super().__init__()
        self.info = self
        self.transaction_status = psycopg2.extensions.TRANSACTION_STATUS_IDLE
        self.rollbacks = 0
        self.fail_rollback = False
        self.executed = []
        self.cursors_closed = 0
        self.ping_error = None

    def cursor(self, *args, **kwargs):
        return _FakeCursor(self)

    def rollback(self):
        self.rollbacks += 1
        if self.fail_rollback:
            raise psycopg2.OperationalError("connection lost during rollback")
        self.transaction_status = psycopg2.extensions.TRANSACTION_STATUS_IDLE


@pytest.fixture
def retaining_pool(monkeypatch):
    created = []

    def connect(*args, **kwargs):
        conn = _PhysicalConn()
        created.append(conn)
        return conn

    monkeypatch.setattr(psycopg2, "connect", connect)
    # conftest deliberately blocks init_pool; construct the real subclass here.
    pool = base._RetainingThreadedConnectionPool(2, 8)
    monkeypatch.setattr(base, "_pg_pool", pool)
    yield pool, created
    if not pool.closed:
        pool.closeall()


def test_return_after_pool_close_discards_without_warning(retaining_pool, caplog):
    pool, _ = retaining_pool
    conn = pool.getconn()
    pool.closeall()
    base._close_connection(conn)
    assert conn.closed
    assert not pool._used and not pool._rused
    assert not caplog.records


def test_closed_pool_does_not_close_unowned_connection(retaining_pool):
    pool, _ = retaining_pool
    foreign = _FakeConn()
    pool.closeall()
    with pytest.raises(psycopg2.pool.PoolError, match="closed"):
        pool.putconn(foreign)
    assert not foreign.closed


@pytest.mark.parametrize("cancel_fails", [False, True])
def test_force_close_warns_and_cancels_before_each_close(retaining_pool, monkeypatch, caplog, cancel_fails):
    pool, _ = retaining_pool
    borrowed = [pool.getconn(), pool.getconn()]
    cancelled = []

    def cancel(conn):
        cancelled.append(conn)
        if cancel_fails and conn is borrowed[0]:
            raise psycopg2.OperationalError("cancel failed")

    for conn in borrowed:
        monkeypatch.setattr(conn, "cancel", lambda conn=conn: cancel(conn), raising=False)
    # Cancellation/close happen outside the driver lock, independently per
    # socket. A failed or stuck cancel must not serialize all socket cleanup.
    for conn in borrowed:
        close = conn.close

        def checked_close(conn=conn, close=close):
            assert conn in cancelled
            assert "2 borrowed connection" in caplog.text
            close()

        monkeypatch.setattr(conn, "close", checked_close)
    pool.shutdown(timeout=0)
    assert all(conn.closed for conn in borrowed)
    for conn in borrowed:
        pool.putconn(conn)
    assert not pool._used and not pool._rused


def test_retaining_pool_reuses_repeated_bursts(retaining_pool):
    pool, created = retaining_pool
    for _ in range(5):
        burst = [pool.getconn() for _ in range(8)]
        for conn in burst:
            pool.putconn(conn)
    # Stock ThreadedConnectionPool creates 32 connections for these five bursts.
    assert len(created) == 8
    assert not any(conn.closed for conn in created)
    assert base.pool_stats() == {"in_use": 0, "idle": 8, "min": 2, "max": 8}


def _burst(pool, size):
    for conn in [pool.getconn() for _ in range(size)]:
        pool.putconn(conn)


def _age(pool, seconds, *stamps):
    for conn in pool._pool:
        for stamp in stamps:
            stamp[id(conn)] -= seconds


def test_unused_connections_are_closed_down_to_the_floor(retaining_pool, monkeypatch):
    monkeypatch.setattr(base, "_IDLE_KEEP", 3)
    pool, created = retaining_pool
    _burst(pool, 8)
    assert pool.close_idle() == 0  # used a moment ago
    _age(pool, base._IDLE_CLOSE_SECONDS, pool._last_returned)
    # The connection in use counts towards the floor and is never touched.
    held = pool.getconn()
    assert pool.close_idle() == 5
    assert not held.closed and sum(conn.closed for conn in created) == 5
    pool.putconn(held)
    assert pool.close_idle() == 0
    stats = pool.pressure_stats()
    assert (stats["connections_opened"], stats["connections_discarded"], stats["connections_stale"]) == (8, 5, 0)
    assert len(pool._physical) == len(pool._opened_at) == len(pool._last_returned) == len(pool._backends) == 3
    # Full capacity is still there for the next burst.
    burst = [pool.getconn() for _ in range(8)]
    assert len(created) == 13 and not any(conn.closed for conn in burst)
    for conn in burst:
        pool.putconn(conn)


def test_a_very_old_connection_is_replaced_one_at_a_time(retaining_pool):
    pool, created = retaining_pool
    _burst(pool, 4)
    _age(pool, base._CONNECTION_MAX_AGE_SECONDS, pool._opened_at)
    assert [pool.close_idle() for _ in range(5)] == [1, 1, 1, 1, 0]
    conn = pool.getconn()
    assert conn is created[-1] and len(created) == 5
    pool.putconn(conn)


def test_closing_idle_connections_races_a_burst_of_agents(retaining_pool, monkeypatch):
    """Thirty borrowers while the pool shrinks: nobody gets a closed connection."""
    monkeypatch.setattr(base, "_IDLE_CLOSE_SECONDS", 0.0)
    monkeypatch.setattr(base, "_IDLE_KEEP", 1)
    pool, created = retaining_pool
    done = threading.Event()

    def shrink():
        while not done.is_set():
            base.close_idle_connections()

    def agent():
        for _ in range(40):
            conn = base._get_pg_connection()
            assert not conn._conn.closed
            time.sleep(0.0005)
            assert not conn._conn.closed
            base._close_connection(conn)

    with ThreadPoolExecutor(max_workers=31) as executor:
        shrinker = executor.submit(shrink)
        try:
            for future in [executor.submit(agent) for _ in range(30)]:
                future.result(timeout=30)
        finally:
            done.set()
        shrinker.result(timeout=5)
    stats = pool.pressure_stats()
    assert stats["acquisition_timeouts"] == stats["connections_stale"] == stats["waiting"] == 0
    assert not pool._used and not pool._waiters
    assert sum(not conn.closed for conn in created) == len(pool._pool)


@pytest.mark.parametrize("state", ["missing", "closed"])
def test_closing_idle_connections_without_a_pool_does_nothing(retaining_pool, monkeypatch, state):
    if state == "missing":
        monkeypatch.setattr(base, "_pg_pool", None)
    else:
        retaining_pool[0].closeall()
    assert base.close_idle_connections() == 0


def test_retaining_pool_enforces_maximum(retaining_pool):
    pool, created = retaining_pool
    for _ in range(2):
        burst = [pool.getconn() for _ in range(8)]
        with pytest.raises(psycopg2.pool.PoolError, match="exhausted"):
            pool.getconn()
        assert len(created) == 8
        for conn in burst:
            pool.putconn(conn)
    assert len(pool._pool) == 8


@pytest.mark.parametrize("state", ["closed", "unknown", "explicit"])
def test_retaining_pool_discards_broken_connections(retaining_pool, state):
    pool, created = retaining_pool
    burst = [pool.getconn() for _ in range(8)]
    broken = burst.pop()
    for conn in burst:
        pool.putconn(conn)
    if state == "closed":
        broken.close()
    elif state == "unknown":
        broken.transaction_status = psycopg2.extensions.TRANSACTION_STATUS_UNKNOWN
    pool.putconn(broken, close=state == "explicit")
    assert broken.closed
    assert broken not in pool._pool
    assert not pool._used and not pool._rused
    replacement_burst = [pool.getconn() for _ in range(8)]
    assert broken not in replacement_burst
    assert len(created) == 9
    for conn in replacement_burst:
        pool.putconn(conn)


@pytest.mark.parametrize("status", [
    psycopg2.extensions.TRANSACTION_STATUS_INTRANS,
    psycopg2.extensions.TRANSACTION_STATUS_INERROR,
])
def test_retaining_pool_rolls_back_before_reuse(retaining_pool, status):
    pool, _ = retaining_pool
    burst = [pool.getconn() for _ in range(8)]
    dirty = burst.pop()
    for conn in burst:
        pool.putconn(conn)
    dirty.transaction_status = status
    pool.putconn(dirty)
    assert dirty.rollbacks == 1
    assert pool.getconn() is dirty
    pool.putconn(dirty)


def test_retaining_pool_serializes_concurrent_returns(retaining_pool):
    pool, created = retaining_pool
    for _ in range(3):
        burst = [pool.getconn() for _ in range(8)]
        barrier = threading.Barrier(8)

        def return_connection(conn):
            barrier.wait(timeout=5)
            pool.putconn(conn)

        with ThreadPoolExecutor(max_workers=8) as executor:
            list(executor.map(return_connection, burst))
        assert len(pool._pool) == len(set(pool._pool)) == 8
        assert not pool._used and not pool._rused
    assert len(created) == 8


@pytest.fixture
def fifo_pool(retaining_pool, monkeypatch):
    pool, created = retaining_pool
    # Leave just one slot cycling, without changing production capacity.
    held = [pool.getconn() for _ in range(pool.maxconn)]
    waiting = {}
    original = pool._wait_started

    def started():
        original()
        waiting[threading.current_thread().name].set()

    monkeypatch.setattr(pool, "_wait_started", started)
    workers = []
    outcomes = []

    def launch(name):
        waiting[name] = threading.Event()
        done = threading.Event()

        def run():
            try:
                conn = base._get_pg_connection()
                outcomes.append((name, "ok"))
                base._close_connection(conn)
            except BaseException as exc:
                outcomes.append((name, exc))
            finally:
                done.set()

        worker = threading.Thread(target=run, name=name, daemon=True)
        workers.append(worker)
        worker.start()
        return waiting[name], done

    yield pool, held, launch, outcomes
    if not pool.closed:
        pool.closeall()
    for worker in workers:
        worker.join(3)
        assert not worker.is_alive()
    assert not pool._waiters
    assert pool.pressure_stats()["waiting"] == 0


def test_fifo_older_waiters_precede_fresh_arrivals(fifo_pool):
    pool, held, launch, outcomes = fifo_pool
    done = []
    for name in ("old", "second", "fresh", "freshest"):
        waiting, finished = launch(name)
        assert waiting.wait(1)
        done.append(finished)
    # All arrivals are registered before the only slot is returned.
    pool.putconn(held.pop())
    for finished in done:
        assert finished.wait(1)
    assert outcomes == [(name, "ok") for name in ("old", "second", "fresh", "freshest")]
    assert pool.pressure_stats()["waiting_peak"] == 4
    assert pool.pressure_stats()["connections_opened"] == pool.maxconn


def test_keyed_checkout_cannot_reuse_connection_during_rollback(retaining_pool, monkeypatch):
    pool, _ = retaining_pool
    conn = pool.getconn("returning-key")
    conn.transaction_status = psycopg2.extensions.TRANSACTION_STATUS_INTRANS
    entered, resume = threading.Event(), threading.Event()
    rollback = conn.rollback

    def blocked_rollback():
        entered.set()
        assert resume.wait(3)
        rollback()

    monkeypatch.setattr(conn, "rollback", blocked_rollback)
    with ThreadPoolExecutor(max_workers=1) as executor:
        returning = executor.submit(pool.putconn, conn, "returning-key")
        try:
            assert entered.wait(2)
            with pytest.raises(psycopg2.pool.PoolError, match="being returned"):
                pool.getconn("returning-key")
        finally:
            resume.set()
        returning.result(timeout=2)
    assert pool.getconn("returning-key") is conn
    pool.putconn(conn, "returning-key")
    assert not pool._returning


# =============================================================================
# Dead-connection detection on checkout
# =============================================================================
# After a Postgres restart every retained connection is dead but still looks
# fine locally. Without a checkout check the next N requests each blow up
# inside the caller's own query, and get_db's rollback() on the dead socket
# raises again and replaces the real error with an InterfaceError.


@pytest.fixture
def one_idle_connection(retaining_pool):
    """Leave exactly one idle connection, so we know which one the next
    checkout will hand out (psycopg2 pops from the end of ``_pool``)."""
    pool, created = retaining_pool
    # Grow to the retained maximum first, then hold all but one.
    burst = [pool.getconn() for _ in range(pool.maxconn)]
    for conn in burst:
        pool.putconn(conn)
    held = [pool.getconn() for _ in range(pool.maxconn - 1)]
    assert len(pool._pool) == 1 and len(created) == pool.maxconn
    idle = pool._pool[-1]
    yield pool, created, idle, held
    if not pool.closed:
        checked_out = set(map(id, pool._used.values()))
        for conn in held:
            if id(conn) in checked_out:
                pool.putconn(conn)


@pytest.mark.parametrize("failure", ["closed", "unknown"])
def test_checkout_discards_a_dead_connection_and_retries_once(
    one_idle_connection, failure
):
    pool, created, idle, _held = one_idle_connection
    if failure == "closed":
        idle.closed = True
    else:
        idle.transaction_status = psycopg2.extensions.TRANSACTION_STATUS_UNKNOWN

    conn = base._get_pg_connection()

    # A fresh physical connection was opened for the retry.
    assert conn._conn is not idle
    assert conn._conn is created[-1]
    assert len(created) == 9
    # Neither local check costs a round trip.
    assert idle.executed == []
    stats = base.pressure_stats()
    assert stats["connections_stale"] == 1
    assert stats["connections_discarded"] == 1
    assert idle not in pool._pool
    base._close_connection(conn)


@pytest.mark.parametrize("error", [
    psycopg2.OperationalError("server closed the connection unexpectedly"),
    psycopg2.InterfaceError("connection already closed"),
])
def test_checkout_discards_a_connection_that_fails_its_idle_ping(
    one_idle_connection, monkeypatch, error
):
    pool, created, idle, _held = one_idle_connection
    monkeypatch.setattr(pool, "idle_seconds", lambda conn: 120.0)
    idle.ping_error = error

    conn = base._get_pg_connection()

    assert conn._conn is not idle
    assert idle.executed == ["SELECT 1"]
    assert idle.closed
    assert idle not in pool._pool
    stats = base.pressure_stats()
    assert stats["connections_stale"] == 1
    assert stats["connections_discarded"] == 1
    assert len(created) == 9
    base._close_connection(conn)


def test_checkout_gives_up_after_one_retry(retaining_pool, monkeypatch):
    # Every connection in the world is dead: report that honestly rather than
    # handing the caller a connection that cannot run its query.
    pool, created = retaining_pool
    monkeypatch.setattr(base, "_connection_is_live", lambda pool, conn: False)

    with pytest.raises(psycopg2.OperationalError, match="dead connection twice"):
        base._get_pg_connection()

    assert base.pressure_stats()["connections_stale"] == 2
    assert not pool._used and not pool._rused


# =============================================================================
# Guarded rollback in get_db()/transaction()
# =============================================================================

@pytest.fixture
def unshimmed(monkeypatch):
    """conftest's autouse shim points base.get_connection at SQLite; these
    tests need the real pooled path."""
    monkeypatch.setattr(base, "get_connection", base._get_pg_connection)


@pytest.mark.parametrize("scope", ["get_db", "transaction"])
def test_failed_rollback_does_not_replace_the_original_exception(
    retaining_pool, unshimmed, scope
):
    pool, _ = retaining_pool
    manager = base.get_db if scope == "get_db" else base.transaction

    with pytest.raises(ValueError, match="the real failure"):
        with manager() as conn:
            conn._conn.transaction_status = \
                psycopg2.extensions.TRANSACTION_STATUS_INTRANS
            conn._conn.fail_rollback = True
            raise ValueError("the real failure")

    # The slot is still reclaimed even though both the rollback and the
    # pool's own return-path rollback raised.
    assert not pool._used and not pool._rused
    assert base.pressure_stats()["connections_discarded"] == 1

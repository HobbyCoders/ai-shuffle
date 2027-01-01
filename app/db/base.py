"""
Shared database utilities — connection management, row conversion, constants.

Uses PostgreSQL via psycopg2 with a threaded connection pool.

All domain modules import from here. Do NOT import domain modules from this file.
"""

import asyncio
import functools
import inspect
import json
import re
import uuid
from collections import deque
from dataclasses import dataclass
import threading
import time
import logging
import traceback
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

import psycopg2
import psycopg2.pool
import psycopg2.extras
import psycopg2.errors
import psycopg2.extensions

from app.core.config import settings
from app.core.startup_timing import record_work
from app.db.backend_probe import BackendProbe
from app.db import crash_marker
from app.db.commit_deadline import bounded_commit, owner_frames, remember_transport
from app.db.shared_flush import SharedFlush

logger = logging.getLogger("app.db")

# ---------------------------------------------------------------------------
# Connection pool (initialized once via init_pool at startup)
# ---------------------------------------------------------------------------
_pg_pool: Optional[psycopg2.pool.ThreadedConnectionPool] = None

# Regex for valid SQL identifiers: alphanumeric + underscores, must start with letter/underscore.
# This prevents SQL injection in DDL statements where parameterization is not supported.
_VALID_IDENTIFIER_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


def _validate_identifier(value: str, kind: str = "identifier") -> str:
    """Validate that a string is a safe SQL identifier (table name, column name).

    Args:
        value: The identifier to validate.
        kind: Human-readable label for error messages.

    Returns:
        The validated identifier string.

    Raises:
        ValueError: If the identifier contains invalid characters.
    """
    if not value or not _VALID_IDENTIFIER_RE.match(value):
        raise ValueError(
            f"Invalid SQL {kind}: {value!r}. "
            f"Identifiers must match [a-zA-Z_][a-zA-Z0-9_]*"
        )
    return value


# =============================================================================
# Worktree Status Constants
# =============================================================================
class WorktreeStatus:
    """Worktree status values — use these constants for consistency."""
    ACTIVE = "active"
    COMPLETED = "completed"  # Worktree cleaned up after merge; DB record preserved for session reopen
    DELETED = "deleted"
    ORPHANED = "orphaned"


# =============================================================================
# Pool management
# =============================================================================

def parse_database_url(db_url: str) -> Dict[str, Any]:
    """Decompose a PostgreSQL URL into ``psycopg2.connect`` keyword args.

    psycopg2/libpq cannot reliably parse raw DSNs: percent-encoded passwords
    stay encoded, and a literal ``@`` in the password makes libpq treat part
    of it as the hostname. Delegates to the canonical parser in
    app.core.config (which needs it at settings-load time, before this module
    can be imported). Every direct PG connection (pool or dedicated, e.g. the
    event-gateway LISTEN connection) must connect through this instead of
    passing the raw URL.
    """
    from app.core.config import _parse_legacy_database_url

    return _parse_legacy_database_url(db_url)


@dataclass
class _Hold:
    """One checkout and what is known about it. See _HOLD_CHECK_SECONDS.

    Four things stop it counting as pressure, and nothing else does: PostgreSQL
    confirmed its backend exited (final), PostgreSQL recently said it is idle (only
    until ``idle_until``), it was declared maintenance, or it was taken by
    background work (``background_database_work``).
    """
    owner: tuple
    backend: Optional[tuple]  # (pid, tag); None for doubles, which are never asked about.
    maintenance: bool = False
    # Background work is counted apart from the start: see background_database_work.
    background: bool = False
    exited: bool = False
    idle_until: float = 0.0
    reported: Optional[bool] = None  # The last verdict logged, so each is logged once.

    def silent(self, now: float) -> bool:
        return self.exited or now < self.idle_until

    def exempt(self, now: float) -> bool:
        return self.maintenance or self.background or self.silent(now)


# Cleanup runs off the driver lock and has a client-side bound even when
# libpq's own connection lock stays held. Timed-out daemon owners retain their
# connection reference until it is safe to close; it is never reused meanwhile.
_POOL_CLEANUP_SECONDS = 0.5


def _start_connection_cleanup(action, operation):
    done = threading.Event()
    succeeded = []

    def run():
        try:
            action()
            succeeded.append(True)
        except Exception as exc:
            logger.debug("PostgreSQL connection %s failed: %s", operation, type(exc).__name__)
        finally:
            done.set()

    threading.Thread(target=run, name=f"db-{operation}", daemon=True).start()
    return done, succeeded


def _connection_cleanup(action, operation):
    done, succeeded = _start_connection_cleanup(action, operation)
    if not done.wait(_POOL_CLEANUP_SECONDS):
        logger.warning("PostgreSQL connection %s exceeded cleanup deadline; discarded", operation)
        return False
    return bool(succeeded)


def _close_connections(connections):
    def close(conn):
        if not conn.closed:
            try:
                conn.cancel()
            except Exception:
                pass
            conn.close()

    deadline = time.monotonic() + _POOL_CLEANUP_SECONDS
    # One blocked cancel/close must not prevent any other socket's cleanup.
    jobs = [_start_connection_cleanup(lambda conn=conn: close(conn), "close")
            for conn in connections]
    for done, _ in jobs:
        done.wait(max(0, deadline - time.monotonic()))


# Every PostgreSQL backend keeps its own copy of the catalog and of the plans it
# ran: 40-100 MB each on a large database, for as long as the connection is open.
# The pool hands out the most recently returned connection first, so after a burst
# the ones at the bottom sit unused. Those are closed; IDLE_KEEP stay for the next
# request and a small burst. Every platform: the memory is the same everywhere.
_IDLE_CLOSE_SECONDS = 180.0
_IDLE_KEEP = 6
# The busiest connections never sit idle. One this old is replaced between uses.
_CONNECTION_MAX_AGE_SECONDS = 4 * 3600.0


class _RetainingThreadedConnectionPool(psycopg2.pool.ThreadedConnectionPool):
    """Open the startup minimum, then retain healthy connections up to maxconn
    until :meth:`close_idle` finds them unused."""

    def __init__(
        self, minconn: int, maxconn: int, *args: Any, reserved: int = 0,
        background: int = 0, **kwargs: Any
    ) -> None:
        self._reserved = min(reserved, maxconn - 1)
        # Most connections background work may hold at once; 0 leaves it unlimited.
        # Always leaves at least one ordinary slot background work cannot take.
        self._background_limit = max(0, min(background, maxconn - self._reserved - 1))
        self._background_held = set()
        self._background_waiters = deque()
        self._background_exhaustion_logged = False
        self._lease_waiters = deque()
        # Separate lock: snapshots and sleeping acquirers never block on libpq.
        self._available = threading.Condition()
        self._waiters = deque()
        self._generation = 0
        self._closing = False
        self._returning = set()
        self._exhaustion_logged = False
        self._pressure_lock = threading.Lock()
        self._pressure = dict.fromkeys((
            "connections_opened", "connections_discarded", "connections_stale",
            "acquisitions",
            "acquisition_waits", "acquisition_timeouts", "waiting", "waiting_peak", "holds",
            "background_acquisitions", "background_acquisition_timeouts",
            "background_waiting", "background_holds",
        ), 0)
        self._pressure.update(dict.fromkeys((
            "acquisition_seconds_total", "acquisition_seconds_max",
            "wait_seconds_total", "wait_seconds_max",
            "timeout_seconds_total", "timeout_seconds_max",
            "hold_seconds_total", "hold_seconds_max",
            "background_hold_seconds_total", "background_hold_seconds_max",
        ), 0.0))
        # Only live physical connections and active checkouts; bounded by maxconn.
        self._physical = set()
        self._held_since = {}
        self._holds = {}
        # Which backend each physical connection opened with.
        self._backends = {}
        self._hold_check_running = False
        self._next_hold_check = 0.0
        self._backend_probe = BackendProbe()
        # When each connection last became idle in the pool. Read on checkout to
        # decide whether the socket is old enough to be worth probing; see
        # _get_pg_connection. Entries are dropped when a connection is discarded.
        self._last_returned = {}
        self._opened_at = {}
        super().__init__(minconn, maxconn, *args, **kwargs)
        self.startup_minconn = self.minconn
        # psycopg2 also uses minconn as its idle-retention limit in _putconn.
        # Raise it only AFTER construction so we don't eagerly open maxconn.
        # Keep driver admission/key bookkeeping, but never clean up libpq while
        # holding its lock (rollback, cancel and close can all block).
        self.minconn = self.maxconn


    def _notify_available(self):
        with self._available:
            self._generation += 1
            self._available.notify_all()

    @contextmanager
    def _acquire(self) -> Iterator[psycopg2.extensions.connection]:
        """FIFO admission; direct driver calls retain their keyed semantics.

        Never enter the driver under _available: returns notify under the
        driver's lock. The generation closes the failed-getconn/wait race.
        """
        start = time.monotonic()
        lease = _lease_checkout.get()
        background = not lease and _background_checkout()
        wait_seconds = _pool_acquire_wait.get()
        if wait_seconds is None:
            wait_seconds = (_BACKGROUND_ACQUIRE_MAX_WAIT_SECONDS if background
                            else _default_acquire_wait())
        deadline = start + wait_seconds
        ticket = object()
        # Each class queues apart, so a full background share never holds up the
        # ordinary line and the lease line never waits behind either.
        waiters = (self._lease_waiters if lease
                   else self._background_waiters if background else self._waiters)
        waited = timed_out = False
        queued = 0.0  # time in the waits below only, not opening a connection
        with self._available:
            waiters.append(ticket)
        try:
            try:
                while True:
                    with self._available:
                        if self.closed or self._closing:
                            raise psycopg2.pool.PoolError("connection pool is closed")
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            timed_out = True
                            raise psycopg2.pool.PoolError("connection pool exhausted")
                        if waiters[0] is not ticket:
                            if not waited:
                                waited = True
                                (self._background_wait_started if background
                                 else self._wait_started)()
                            wait_start = time.monotonic()
                            self._available.wait(remaining)
                            queued += time.monotonic() - wait_start
                            continue
                        generation = self._generation
                    try:
                        conn = self.getconn()
                        if background:
                            with self._available:
                                self._background_exhaustion_logged = False
                        elif not lease:
                            with self._available:
                                self._exhaustion_logged = False
                        break
                    except psycopg2.pool.PoolError:
                        with self._available:
                            if self.closed or self._closing:
                                raise
                            if not waited:
                                waited = True
                                (self._background_wait_started if background
                                 else self._wait_started)()
                            if generation == self._generation:
                                wait_start = time.monotonic()
                                self._available.wait(max(0, deadline - time.monotonic()))
                                queued += time.monotonic() - wait_start
            finally:
                # The options build's db_wait part: queue waits, timed out or not,
                # recorded before the caller uses the connection.
                if waited:
                    record_work("db_wait", queued)
            # Include setup in timing; advance the queue even if setup fails.
            yield conn
        finally:
            exhaustion = share = None
            with self._available:
                if timed_out and background:
                    if not self._background_exhaustion_logged:
                        self._background_exhaustion_logged = True
                        with self._pressure_lock:
                            share = (len(self._background_held), self._background_limit,
                                     len(self._held_since), self.maxconn,
                                     len(self._background_waiters))
                elif timed_out and not self._exhaustion_logged:
                    self._exhaustion_logged = True
                    with self._pressure_lock:
                        in_use = len(self._held_since)
                    exhaustion = (
                        in_use, self.maxconn, len(self._waiters) + len(self._lease_waiters),
                    )
                waiters.remove(ticket)
                self._available.notify_all()
            self._acquisition_finished(time.monotonic() - start, waited, timed_out, background)
            if share is not None:
                logger.warning(
                    "PostgreSQL background share exhausted: background_in_use=%d limit=%d "
                    "in_use=%d max=%d background_waiters=%d (acquisition deadline %.1fs; "
                    "once until background admission recovers)",
                    *share, wait_seconds,
                )
            if exhaustion is not None:
                logger.warning(
                    "PostgreSQL pool exhausted: in_use=%d max=%d waiters=%d "
                    "(acquisition deadline %.1fs; once until ordinary admission recovers)",
                    *exhaustion, wait_seconds, stack_info=True,
                )

    def pressure_stats(self):
        stats = self._read_pressure()
        due = self._claim_hold_check()
        if due:
            try:
                threading.Thread(target=self._check_holds, args=(due,),
                                 name="db-hold-check", daemon=True).start()
            except RuntimeError:  # Out of threads: the same as any other lack of an answer.
                with self._pressure_lock:
                    self._record_no_answer()
                stats = self._read_pressure()  # That just ended any idle answer.
        return stats

    def _read_pressure(self):
        now = time.monotonic()
        with self._pressure_lock:
            stats = dict(self._pressure)
            stats["ordinary_capacity"] = self.maxconn - self._reserved
            stats["background_capacity"] = self._background_limit
            stats["background_in_use"] = len(self._background_held)
            stats["oldest_hold_seconds"] = (
                now - min(self._held_since.values()) if self._held_since else 0.0
            )
            stats["oldest_live_hold_seconds"] = max((
                now - started for key, started in self._held_since.items()
                if not self._holds[key].exempt(now)
            ), default=0.0)
            stats["retained_holds"] = sum(h.silent(now) for h in self._holds.values())
            stats["maintenance_holds"] = sum(h.maintenance for h in self._holds.values())
        return stats

    def _claim_hold_check(self):
        """The checkouts to ask about, if a check should start now."""
        now = time.monotonic()
        with self._pressure_lock:
            if self._hold_check_running or self._closing or now < self._next_hold_check:
                return None
            due = {
                key: hold for key, hold in self._holds.items()
                if now - self._held_since[key] >= _HOLD_CHECK_SECONDS
                and hold.backend and not hold.maintenance and not hold.exited
            }
            self._hold_check_running = bool(due)
            return due

    def abandoned_holds(self):
        """Connection ids PostgreSQL shows no work for; see _HOLD_CHECK_SECONDS."""
        now = time.monotonic()
        with self._pressure_lock:
            return {key for key, hold in self._holds.items() if hold.silent(now)}

    def exempt_hold(self, conn):
        """This checkout runs long on purpose and is not a stall; ends with its return."""
        with self._pressure_lock:
            hold = self._holds.get(id(conn))
            if hold is not None:
                hold.maintenance = True

    def _check_holds(self, due):
        """Ask PostgreSQL about long checkouts; see app/db/backend_probe.py for how."""
        asked = time.monotonic()
        backends = None
        reports = []
        try:
            kwargs = {k: v for k, v in self._kwargs.items() if k != "application_name"}
            backends = self._backend_probe.read(
                [hold.backend[0] for hold in due.values()], self._args, kwargs,
                _HOLD_PROBE_SECONDS)
        except Exception as exc:  # noqa: BLE001 - never decides anything; type only
            logger.info("Could not check long database checkouts: %s", type(exc).__name__)
        finally:
            with self._pressure_lock:
                if backends is None:
                    self._record_no_answer()
                else:
                    self._hold_check_running = False
                    self._next_hold_check = time.monotonic() + _HOLD_RECHECK_SECONDS
                    reports = self._record_answer(due, backends, asked)
        for report in reports:
            _report_long_hold(*report)

    def _record_no_answer(self):
        # Caller holds _pressure_lock. No answer means no verdict, and it also ends any
        # earlier idle answer: when the database cannot reply, that is exactly the
        # pressure admission exists for. A confirmed exit stays final.
        self._hold_check_running = False
        self._next_hold_check = time.monotonic() + _HOLD_RECHECK_SECONDS
        for hold in self._holds.values():
            hold.idle_until = 0.0

    def _record_answer(self, due, backends, asked):
        # Caller holds _pressure_lock. Returns what to log, outside it.
        reports = []
        now = time.monotonic()
        for key, hold in due.items():
            if self._holds.get(key) is not hold:
                continue  # Returned while we asked; the answer is about nobody.
            pid, tag = hold.backend
            backend = backends.get(pid)
            if backend is not None and backend["tag"] != tag:
                backend = None  # That pid is now another backend, so this one exited.
            # Final: a backend never returns. An idle answer is only as good as it is fresh.
            hold.exited = backend is None
            idle = backend is not None and _backend_shows_no_work(backend)
            hold.idle_until = asked + _HOLD_ANSWER_SECONDS if idle else 0.0
            silent = hold.exited or idle
            if hold.reported is not silent:
                hold.reported = silent
                reports.append((silent, now - self._held_since[key], hold.owner, pid, backend,
                                hold.background))
        return reports

    def _duration(self, prefix, elapsed):
        # Caller holds _pressure_lock.
        self._pressure[prefix + "_seconds_total"] += elapsed
        self._pressure[prefix + "_seconds_max"] = max(
            self._pressure[prefix + "_seconds_max"], elapsed)

    def _background_wait_started(self):
        with self._pressure_lock:
            self._pressure["background_waiting"] += 1

    def _wait_started(self):
        with self._pressure_lock:
            self._pressure["waiting"] += 1
            self._pressure["waiting_peak"] = max(
                self._pressure["waiting_peak"], self._pressure["waiting"])
            self._pressure["acquisition_waits"] += 1

    def _acquisition_finished(self, elapsed, waited, timed_out, background=False):
        with self._pressure_lock:
            if background:
                # Counted apart: time spent waiting for the background share says
                # nothing about how quickly a turn gets a connection.
                self._pressure["background_acquisitions"] += 1
                self._pressure["background_waiting"] -= bool(waited)
                self._pressure["background_acquisition_timeouts"] += bool(timed_out)
                return
            self._pressure["acquisitions"] += 1
            self._duration("acquisition", elapsed)
            if waited:
                self._pressure["waiting"] -= 1
                self._duration("wait", elapsed)
            if timed_out:
                self._pressure["acquisition_timeouts"] += 1
                self._duration("timeout", elapsed)

    def _connect(self, key=None):
        # A pid can be reused. libpq sends this name in its startup packet, so telling
        # backends apart takes no extra round trip and adds nothing that can fail here.
        # Always called under the driver's lock or from the constructor.
        tag = f"ai-shuffle-pool-{uuid.uuid4().hex[:16]}"
        self._kwargs = {**self._kwargs, "application_name": tag}
        conn = super()._connect(key)
        remember_transport(conn)
        try:
            crash_marker.check(conn)
        except BaseException:
            # The driver has already filed it as usable: take it back out.
            if key is None:
                self._pool.remove(conn)
            else:
                del self._used[key], self._rused[id(conn)]
            conn.close()
            raise
        with self._pressure_lock:
            self._physical.add(id(conn))
            self._last_returned[id(conn)] = self._opened_at[id(conn)] = time.monotonic()
            self._pressure["connections_opened"] += 1
            backend_pid = getattr(getattr(conn, "info", None), "backend_pid", None)
            self._backends[id(conn)] = (backend_pid, tag) if isinstance(backend_pid, int) else None
        return conn

    def _getconn(self, key=None):
        # Called under the driver lock: admission is atomic with returns.
        if self._closing and not self.closed:
            raise psycopg2.pool.PoolError("connection pool is closing")
        # A keyed caller must not reuse libpq while return is rolling it back.
        if key in self._used and id(self._used[key]) in self._returning:
            raise psycopg2.pool.PoolError("connection is being returned")
        # Existing keyed checkouts do not consume another slot.
        if (self._reserved and not _lease_checkout.get()
                and key not in self._used
                and len(self._used) >= self.maxconn - self._reserved):
            raise psycopg2.pool.PoolError("connection pool exhausted")
        background = not _lease_checkout.get() and _background_checkout()
        if (background and self._background_limit and key not in self._used
                and len(self._background_held) >= self._background_limit):
            raise psycopg2.pool.PoolError("connection pool exhausted")
        conn = super()._getconn(key)
        with self._pressure_lock:
            if id(conn) not in self._held_since:
                self._held_since[id(conn)] = time.monotonic()
                thread = threading.current_thread()
                self._holds[id(conn)] = _Hold(
                    (thread.ident, thread.name), self._backends.get(id(conn)),
                    background=background)
                if background:
                    self._background_held.add(id(conn))
        return conn

    def idle_seconds(self, conn) -> float:
        """How long this connection sat unused before the current checkout.

        Zero for a connection with no recorded return (freshly opened, or one
        the driver handed out through a keyed path we do not track).
        """
        with self._pressure_lock:
            since = self._last_returned.get(id(conn))
        if since is None:
            return 0.0
        return max(0.0, time.monotonic() - since)

    def close_idle(self) -> int:
        """Close connections nobody used lately; returns how many.

        Only connections waiting in the pool: a checked-out one is never touched,
        and capacity, reserved and background shares do not change. They leave the
        pool under the driver's lock and are closed outside it, like any discard.
        """
        with self._lock:
            if self.closed or self._closing:
                return 0
            now, spare = time.monotonic(), len(self._pool) + len(self._used) - _IDLE_KEEP
            with self._pressure_lock:
                unused = [conn for conn in self._pool
                          if now - self._last_returned.get(id(conn), now) >= _IDLE_CLOSE_SECONDS]
                old = [conn for conn in self._pool
                       if now - self._opened_at.get(id(conn), now) >= _CONNECTION_MAX_AGE_SECONDS]
            # One old connection per call, so replacements never come in a row.
            retired = unused[:max(0, spare)] or old[:1]
            for conn in retired:
                self._pool.remove(conn)
                self._returned(conn, True)
        for conn in retired:
            _connection_cleanup(conn.close, "close")
        return len(retired)

    def stale_detected(self) -> None:
        """Count a connection that failed its checkout health check."""
        with self._pressure_lock:
            self._pressure["connections_stale"] += 1

    def _returned(self, conn, discarded):
        # Called under the driver's lock, including the force-reclaim path.
        with self._pressure_lock:
            started = self._held_since.pop(id(conn), None)
            hold = self._holds.pop(id(conn), None)
            self._background_held.discard(id(conn))
            if started is not None and hold is not None and hold.background:
                self._pressure["background_holds"] += 1
                self._duration("background_hold", time.monotonic() - started)
            elif started is not None:
                self._pressure["holds"] += 1
                self._duration("hold", time.monotonic() - started)
            if discarded:
                self._last_returned.pop(id(conn), None)
                self._opened_at.pop(id(conn), None)
                self._backends.pop(id(conn), None)
                if id(conn) in self._physical:
                    self._physical.remove(id(conn))
                    self._pressure["connections_discarded"] += 1
            else:
                self._last_returned[id(conn)] = time.monotonic()

    def putconn(self, conn, key=None, close=False):
        # Reserve the checkout while rolling back, but do not monopolize the
        # driver lock. A timeout permanently removes it from service; the
        # cleanup threads may still own libpq and must never race a new borrower.
        with self._lock:
            if self.closed:
                self._putconn(conn, key, close=True)
                return
            held_key = self._rused.get(id(conn))
            if held_key is None or (key is not None and key != held_key):
                raise psycopg2.pool.PoolError("trying to put unkeyed connection")
            if id(conn) in self._returning:
                raise psycopg2.pool.PoolError("connection is being returned")
            self._returning.add(id(conn))
        try:
            if not close and not conn.closed:
                status = conn.info.transaction_status
                if status == psycopg2.extensions.TRANSACTION_STATUS_UNKNOWN:
                    close = True
                elif status != psycopg2.extensions.TRANSACTION_STATUS_IDLE:
                    close = not _connection_cleanup(conn.rollback, "rollback")
        except Exception:
            # Shutdown may close the connection while cleanup is being prepared.
            close = True
        with self._lock:
            discarded = self._putconn(conn, held_key, close)
        if discarded and not conn.closed:
            _connection_cleanup(conn.close, "close")

    def _putconn(self, conn, key=None, close=False):
        """Bookkeeping only, under the driver lock. No libpq calls here."""
        held_key = self._rused.get(id(conn))
        if held_key is None:
            reason = "connection pool is closed" if self.closed else "trying to put unkeyed connection"
            raise psycopg2.pool.PoolError(reason)
        discarded = close or self.closed or self._closing or conn.closed
        self._rused.pop(id(conn))
        self._used.pop(held_key, None)
        self._returning.discard(id(conn))
        if not discarded:
            self._pool.append(conn)
        self._returned(conn, discarded)
        self._notify_available()
        # Shutdown already owns socket cleanup for late returns.
        return discarded and not self.closed

    def shutdown(self, timeout: float = 3.0) -> None:
        """Drain for timeout seconds, then allow one bounded cleanup window.

        Cancelling an asyncio.to_thread await does not stop its running thread.
        Neither cancel() nor close() is a client-side deadline: each can block
        in libpq. Retire sockets atomically, then clean them up outside the
        driver lock, allowing at most _POOL_CLEANUP_SECONDS after the drain.
        """
        deadline = time.monotonic() + timeout
        with self._lock:
            self._closing = True
            self._backend_probe.close()
        self._notify_available()
        while True:
            # Match _acquire's generation protocol: never take the driver lock
            # while holding _available (returns notify in the opposite order).
            with self._available:
                generation = self._generation
            with self._lock:
                if self.closed:
                    return
                remaining = deadline - time.monotonic()
                if not self._used or remaining <= 0:
                    borrowed = len(self._used)
                    if borrowed:
                        logger.warning("Closing PostgreSQL pool with %d borrowed connection(s) "
                                       "after %.1fs shutdown drain", borrowed, timeout)
                    connections = self._closeall()
                    break
            with self._available:
                if generation == self._generation:
                    self._available.wait(max(0, remaining))

        _close_connections(connections)

    def closeall(self):
        with self._lock:
            connections = self._closeall()
        _close_connections(connections)

    def _closeall(self):
        """Retire under the driver lock; callers clean up after releasing it."""
        if self.closed:
            raise psycopg2.pool.PoolError("connection pool is closed")
        connections = self._pool + list(self._used.values())
        self.closed = True
        self._pool = []
        # Retain borrowed keys so late returns are recognized, but never reused.
        for conn in connections:
            self._returned(conn, True)
        self._notify_available()
        return connections


def init_pool(min_conn: int = 2, max_conn: int = 10) -> None:
    """Initialize the PostgreSQL connection pool.

    Must be called once during application startup.
    """
    global _pg_pool

    if _pg_pool is not None:
        logger.warning("PostgreSQL pool already initialized, closing old pool")
        _pg_pool.closeall()

    connection = settings.get_database_connection()
    _pg_pool = _RetainingThreadedConnectionPool(
        min_conn,
        max_conn,
        reserved=2,
        background=settings.db_pool_background,
        # Compiling a query loads LLVM: 16 MB that stay in the backend for as long as
        # the connection lives. It gains a fifth at best, on a scan of 2 million rows.
        # Every platform, as a desktop worker's PostgreSQL has it on as well.
        **{**connection, "options": f"{connection.get('options') or ''} -c jit=off".strip()},
    )
    logger.info(
        f"PostgreSQL connection pool initialized (min={min_conn}, max={max_conn})"
    )


def close_pool() -> None:
    """Shutdown the PostgreSQL connection pool. Called during app shutdown."""
    global _pg_pool
    pool = _pg_pool
    if pool is not None:
        if isinstance(pool, _RetainingThreadedConnectionPool):
            pool.shutdown()
        else:
            pool.closeall()
        if _pg_pool is pool:
            _pg_pool = None
        logger.info("PostgreSQL connection pool closed")


# =============================================================================
# Connection wrapper
# =============================================================================

class _PgDictConnection:
    """Wraps a psycopg2 connection so that ``.cursor()`` returns
    a ``RealDictCursor`` by default, giving dict-style row access.
    """

    def __init__(self, conn):
        object.__setattr__(self, '_conn', conn)

    def cursor(self, *args, cursor_factory=None, **kwargs):
        if cursor_factory is None:
            cursor_factory = psycopg2.extras.RealDictCursor
        return self._conn.cursor(*args, cursor_factory=cursor_factory, **kwargs)

    def commit(self) -> None:
        # PostgreSQL answers COMMIT of an aborted transaction with ROLLBACK and
        # psycopg2 raises nothing. Refuse it, so get_db/transaction roll back,
        # skip their post-commit callbacks and raise (#1452).
        if self._conn.info.transaction_status == psycopg2.extensions.TRANSACTION_STATUS_INERROR:
            raise psycopg2.errors.InFailedSqlTransaction(
                "transaction aborted by an earlier error; nothing was committed")
        with bounded_commit(self._conn):
            self._conn.commit()

    def rollback(self) -> None:
        # Nothing queued so far can commit any more.
        callbacks = _callbacks_for_connection(self)
        if callbacks is not None:
            callbacks.clear()
            callbacks.savepoints.clear()
        with bounded_commit(self._conn):
            self._conn.rollback()

    def close(self):
        return self._conn.close()

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def __setattr__(self, name, value):
        if name == '_conn':
            object.__setattr__(self, name, value)
        else:
            setattr(self._conn, name, value)


# =============================================================================
# Connection management
# =============================================================================

# Past this age a checkout is worth asking PostgreSQL about. Age alone proves
# nothing: statement_timeout bounds each statement, not the transaction, so one
# checkout can do useful work for as long as it keeps issuing statements. Only
# the backend can say. A checkout stops counting as pressure once its backend is
# gone, or for as long as PostgreSQL keeps saying it has run nothing for this long
# while the borrower still holds it, for example a borrower polling a descriptor
# number that now names someone else's socket, which nothing can wake. A running
# statement always counts, however old.
_HOLD_CHECK_SECONDS = 60.0
_HOLD_RECHECK_SECONDS = 15.0
# An idle answer lapses after this unless a newer one renews it: the borrower can
# resume at any moment, and a probe that fails or stalls cannot say so.
_HOLD_ANSWER_SECONDS = 30.0
# The whole probe, starting its process included. It is then killed.
_HOLD_PROBE_SECONDS = 5.0


def _backend_shows_no_work(backend) -> bool:
    """The backend is idle and has been since before the check age."""
    return (backend["state"] in ("idle", "idle in transaction", "idle in transaction (aborted)")
            and backend["state_age"] >= _HOLD_CHECK_SECONDS)


def _report_long_hold(silent, age, owner, backend_pid, backend, background=False) -> None:
    """Name a long checkout once per verdict, with where its thread and backend are.

    Thread, pid, frame locations and wait state only: no SQL, parameters or locals.
    A log sink cannot stop admission.
    """
    try:
        thread_id, thread_name = owner or (0, "unknown")
        logger.warning(
            "Database connection %s %.1fs: thread=%s backend_pid=%s backend=%s frames=%s",
            "retained, not counted as pressure," if silent
            else "held by background work, not counted as pressure," if background
            else "held, still counted as pressure,",
            age, thread_name, backend_pid,
            "gone" if backend is None else "state={state} wait={wait_type}:{wait} "
            "state_age={state_age:.1f}".format(**backend),
            owner_frames(thread_id),
        )
    except Exception:  # noqa: BLE001 - a diagnostic never decides whether a turn starts
        pass


def exempt_from_start_pressure(conn) -> None:
    """Declare a maintenance checkout (VACUUM, online index build) not a stall.

    It runs for minutes on purpose under its own raised limits, so its age says
    nothing about the database. Its slot still counts in utilization.
    """
    pool = _pg_pool
    if isinstance(pool, _RetainingThreadedConnectionPool):
        pool.exempt_hold(getattr(conn, "_conn", conn))


# Application callers wait in FIFO order, bounded by the existing deadline.
_POOL_ACQUIRE_MAX_WAIT_SECONDS = 2.0
# Durable turn writes must outlast short commit bursts, without unbounded waits.
# They share the ordinary FIFO and cannot consume the lease-only reservation.
_TURN_POOL_ACQUIRE_MAX_WAIT_SECONDS = 20.0
_pool_acquire_wait: ContextVar[Optional[float]] = ContextVar("db_acquire_wait", default=None)
_patient_checkouts: ContextVar[bool] = ContextVar("db_patient_checkouts", default=False)


@contextmanager
def patient_checkouts() -> Iterator[None]:
    """Let everything a turn does wait as long for a connection as its writes do.

    A burst of agents fills the pool for a moment. Two seconds is right for a page
    load, which can be repeated, but would end a turn over one slow moment. Applies
    to the threads and tasks started inside, never on an event loop's own thread:
    waiting there would stop every other turn as well.
    """
    token = _patient_checkouts.set(True)
    try:
        yield
    finally:
        _patient_checkouts.reset(token)


def _default_acquire_wait() -> float:
    if _patient_checkouts.get() and asyncio._get_running_loop() is None:
        return _TURN_POOL_ACQUIRE_MAX_WAIT_SECONDS
    return _POOL_ACQUIRE_MAX_WAIT_SECONDS
# Background work is patient: it waits for its own share instead of failing a
# whole scan or maintenance pass on a two-second deadline.
_BACKGROUND_ACQUIRE_MAX_WAIT_SECONDS = 10.0

# A thread-local, not a ContextVar: a context is copied into every task and
# thread hand-off made while it is set, so a turn woken from inside a sync pass
# would inherit the mark and run its own writes as background work.
_background = threading.local()


def _background_checkout() -> bool:
    return getattr(_background, "depth", 0) > 0


def background_database_work(function):
    """Mark a synchronous function's database work as background.

    For work no turn is waiting on: sync scans, sync-log cleanup and
    maintenance. Its checkouts are limited to ``settings.db_pool_background``
    connections at once, so they cannot take the pool from turns, and they are
    counted apart from the turns' own: a scan that holds a connection for 30
    seconds is not a slow database.

    The mark covers checkouts made on the calling thread only. Lease checkouts
    inside it keep their reserved slots.
    """
    if inspect.iscoroutinefunction(function):
        raise TypeError("background_database_work marks synchronous functions only")

    @functools.wraps(function)
    def marked(*args, **kwargs):
        _background.depth = getattr(_background, "depth", 0) + 1
        try:
            return function(*args, **kwargs)
        finally:
            _background.depth -= 1

    return marked

# A connection that has sat in the pool longer than this is probed with
# SELECT 1 before it is handed out. Below the threshold we rely on the two
# free local checks only: pinging every checkout would double the round trips
# on the hot path, and a connection returned seconds ago is almost certainly
# still alive. Above it the socket has had time to be dropped by an idle NAT,
# a Postgres restart or a failover, and one round trip is cheaper than
# failing the caller's real query.
_CONNECTION_PING_IDLE_SECONDS = 60.0


def _connection_is_live(pool, conn) -> bool:
    """Is this checked-out connection still usable?

    Two local checks first — ``closed`` and the libpq transaction status are
    both read from client-side state, so they cost nothing. ``UNKNOWN`` is
    precisely what libpq reports once the server connection is gone.

    Only a connection that has been idle past the ping threshold pays for a
    round trip. A Postgres restart leaves every retained connection dead while
    all of them still look fine locally, and without the probe the next N
    requests each blow up inside the caller's own query.
    """
    try:
        if conn.closed != 0:
            return False
        if conn.info.transaction_status == \
                psycopg2.extensions.TRANSACTION_STATUS_UNKNOWN:
            return False
    except Exception:  # noqa: BLE001 — an introspection failure is a dead conn
        return False

    idle_seconds = 0.0
    if isinstance(pool, _RetainingThreadedConnectionPool):
        idle_seconds = pool.idle_seconds(conn)
    if idle_seconds <= _CONNECTION_PING_IDLE_SECONDS:
        return True

    try:
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT 1")
            # The probe starts a transaction on an ordinary pooled connection.
            # End it before checkout sets autocommit or the caller starts work.
            conn.rollback()
        finally:
            try:
                cursor.close()
            except Exception:
                pass
        return True
    except (psycopg2.OperationalError, psycopg2.InterfaceError):
        logger.debug(
            "pooled connection failed its idle ping after %.1fs; discarding",
            idle_seconds, exc_info=True,
        )
        return False


def _discard_connection(pool, conn) -> None:
    """Take a connection permanently out of service, freeing its slot."""
    if isinstance(pool, _RetainingThreadedConnectionPool):
        pool.stale_detected()
    try:
        pool.putconn(conn, close=True)
    except Exception:  # noqa: BLE001 — fall back to the force-reclaim ladder
        _close_connection(conn)


def _get_pg_connection() -> "_PgDictConnection":
    """Acquire with bounded FIFO backpressure and aggregate pressure metrics.

    A connection that fails its checkout health check is discarded and the
    acquire is retried once, so a Postgres restart costs one extra round trip
    rather than an error in the caller's query.
    """
    pool = _pg_pool
    if pool is None:
        raise RuntimeError(
            "PostgreSQL connection pool not initialized. Call init_pool() first."
        )
    attempts = 2
    for attempt in range(attempts):
        with pool._acquire() as conn:
            if not _connection_is_live(pool, conn):
                _discard_connection(pool, conn)
                if attempt + 1 < attempts:
                    continue
                raise psycopg2.OperationalError(
                    "could not obtain a live PostgreSQL connection: the pool "
                    "returned a dead connection twice in a row"
                )
            try:
                conn.autocommit = False
                if _lease_checkout.get():
                    # Transaction-local limits also bound workers left finishing
                    # after an async TTL timeout. Never leak these to borrowers.
                    with conn.cursor() as cursor:
                        lock_ms, statement_ms = _lease_timeouts.get()
                        cursor.execute(f"SET LOCAL lock_timeout = '{int(lock_ms)}ms'")
                        cursor.execute(f"SET LOCAL statement_timeout = '{int(statement_ms)}ms'")
            except BaseException:
                _close_connection(conn)
                raise
            return _PgDictConnection(conn)


def get_connection():
    """Get a database connection from the pool."""
    return _get_pg_connection()


def _close_connection(conn) -> None:
    """Return a connection to the pool.

    psycopg2's ThreadedConnectionPool.putconn() rolls back / closes the
    connection *before* it removes the slot from its internal bookkeeping
    (``_used`` / ``_rused``). If that rollback/close raises — which happens
    when the underlying server connection has already been dropped (idle
    timeout, network blip, DB restart, shared-DB failover) — the slot is
    never released and is leaked for the lifetime of the process. Enough
    leaks and the pool raises "connection pool exhausted" even though no
    caller is actually holding a connection.

    The old implementation swallowed the putconn error with a bare
    ``except: pass``, which both leaked the slot and hid the leak entirely.
    Here we log it and force the slot free.
    """
    # Keep one pool throughout return/reclaim while shutdown clears the global.
    pool = _pg_pool
    if pool is None:
        return
    raw_conn = conn._conn if isinstance(conn, _PgDictConnection) else conn
    try:
        pool.putconn(raw_conn)
        return
    except Exception:
        logger.warning(
            "putconn failed; forcing connection discard to avoid leaking a "
            "pool slot",
            exc_info=True,
        )
    # Retry with close=True — this skips the rollback path that just failed
    # and goes straight to conn.close(), so the _used slot is reclaimed.
    try:
        pool.putconn(raw_conn, close=True)
        return
    except Exception:
        pass
    # Last resort: drop the leaked bookkeeping directly so the slot frees,
    # then close the (already broken) connection. These are psycopg2 pool
    # internals (no public API to force-reclaim a slot), so access them
    # defensively in case a future version renames them.
    try:
        lock = getattr(pool, "_lock", None)
        rused = getattr(pool, "_rused", None)
        used = getattr(pool, "_used", None)
        if lock is not None and rused is not None and used is not None:
            with lock:
                key = rused.pop(id(raw_conn), None)
                if key is not None:
                    used.pop(key, None)
    except Exception:
        pass
    try:
        raw_conn.close()
    except Exception:
        pass
    finally:
        if isinstance(pool, _RetainingThreadedConnectionPool):
            with pool._lock:
                try:
                    pool._returned(raw_conn, True)
                finally:
                    pool._notify_available()


def close_idle_connections() -> int:
    """Give back the memory of connections nobody used lately; see close_idle."""
    pool = _pg_pool
    return pool.close_idle() if isinstance(pool, _RetainingThreadedConnectionPool) else 0


def pressure_stats() -> Optional[Dict[str, Any]]:
    """Per-pool aggregate counters and monotonic seconds; no connection labels.

    Discards include shutdown, broken connections and idle ones closed to give
    their memory back (``close_idle``).
    ``connections_stale`` counts the subset that failed their checkout health
    check — a rising count means the server is dropping idle connections
    (restart, failover, an idle NAT timeout shorter than the keepalive).
    Hold durations include return/rollback cleanup, but not acquisition waits
    or socket cleanup after a connection has been retired from service.
    ``oldest_hold_seconds`` is the true age; ``oldest_live_hold_seconds`` leaves
    out ``retained_holds``, checkouts PostgreSQL shows no work for (see
    ``_HOLD_CHECK_SECONDS``), and declared ``maintenance_holds``.
    Snapshots are copies; a new pool starts fresh and shutdown returns None.
    """
    pool = _pg_pool
    if isinstance(pool, _RetainingThreadedConnectionPool):
        return pool.pressure_stats()
    return None


def pool_stats() -> Optional[Dict[str, int]]:
    """Return current connection-pool usage, or None if not initialized.

    ``in_use`` is the key exhaustion/leak indicator: when it reaches ``max``
    the pool raises "connection pool exhausted". A steadily climbing
    ``in_use`` that never drops back to baseline points at a slot leak.
    Reads psycopg2 pool internals defensively (no public introspection API).
    """
    if _pg_pool is None:
        return None
    try:
        used = getattr(_pg_pool, "_used", None)
        idle = getattr(_pg_pool, "_pool", None)
        if used is None or idle is None:
            return None
        return {
            "in_use": len(used),
            "idle": len(idle),
            "min": getattr(_pg_pool, "startup_minconn", getattr(_pg_pool, "minconn", 0)),
            "max": getattr(_pg_pool, "maxconn", 0),
        }
    except Exception:
        return None


def _rollback_quietly(conn) -> None:
    """Roll back without letting the rollback replace the real error.

    ``rollback()`` on a connection whose socket is already gone raises
    ``InterfaceError``. Raised from inside an ``except`` block that was about
    to re-raise, it becomes the exception the caller sees — so a Postgres
    restart surfaced as "connection already closed" everywhere instead of the
    query error that actually happened, and the traceback pointed at the
    cleanup rather than at the failing statement. The failure is worth a debug
    line and nothing more: ``_close_connection`` already discards a connection
    whose return path breaks, so the slot is not leaked either way.
    """
    try:
        conn.rollback()
    except Exception:  # noqa: BLE001 — must not mask the original exception
        logger.debug(
            "rollback failed while handling an error; discarding the "
            "connection and re-raising the original exception",
            exc_info=True,
        )


class _CommitCallbacks(list):
    def __init__(self):
        super().__init__()
        self.savepoints = []


_commit_callbacks = ContextVar("db_commit_callbacks", default=())
_lease_checkout = ContextVar("db_lease_checkout", default=False)
_lease_timeouts = ContextVar("db_lease_timeouts", default=(500, 1500))


@contextmanager
def get_turn_db() -> Iterator[_PgDictConnection]:
    """Wait longer for turn-store admission, never retry an executed transaction.

    Only acquisition changes: SQL/commit errors still propagate. In particular,
    this does not use get_lease_db's reserved slots or issue its SET LOCAL SQL.
    """
    token = _pool_acquire_wait.set(_TURN_POOL_ACQUIRE_MAX_WAIT_SECONDS)
    try:
        with get_db() as conn:
            yield conn
    finally:
        _pool_acquire_wait.reset(token)


@contextmanager
def get_brief_db(deadline: float) -> Iterator[_PgDictConnection]:
    """For a read whose answer is worthless after ``deadline`` (time.monotonic).

    Waits for a connection no longer than that. Call :func:`limit_statements`
    before each statement, so that one the caller gave up on ends by itself.
    """
    token = _pool_acquire_wait.set(deadline - time.monotonic())
    try:
        with get_db() as conn:
            yield conn
    finally:
        _pool_acquire_wait.reset(token)


def limit_statements(cursor, deadline: float) -> None:
    """Statements of this transaction end by ``deadline``; raises when it passed."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("no time left for this read")
    if isinstance(cursor, psycopg2.extensions.cursor):  # not the SQLite test shim
        cursor.execute(f"SET LOCAL statement_timeout = '{max(1, int(left * 1000))}ms'")


def skip_flush_wait(conn) -> None:
    """Let this transaction's commit return before its WAL reaches the disk.

    Only for records whose loss a host crash already implies: streamed text of a
    turn that the same crash ended, and lease heartbeats. Never for the only record
    of something that happened outside the database: a tool call, or tokens spent.
    PostgreSQL writes one ordered log, so the next ordinary commit by anyone (a
    conversation node, a turn's end) makes everything before it durable too, and
    nothing is ever torn or reordered. What can be lost is the last fraction of a
    second before the machine or PostgreSQL itself went down (readers then reload:
    see ``crash_marker``); an app crash loses nothing.

    An agent streams dozens of these per turn. Waiting for the disk on each one
    capped the whole worker at a few dozen commits per second however many
    agents ran.
    """
    raw = getattr(conn, "_conn", conn)
    if isinstance(raw, psycopg2.extensions.connection):  # not the SQLite test shim
        with raw.cursor() as cursor:
            cursor.execute("SET LOCAL synchronous_commit = off")


# Bound concurrent self-owned event transactions before they borrow a DB slot.
# Four writers leave the ordinary pool and lease reservation available. None of
# them waits for the disk while holding its slot: see get_event_db.
_event_write_slots = threading.BoundedSemaphore(4)
_event_pressure_lock = threading.Lock()
_event_waiting: Dict[object, float] = {}
_event_active: Dict[object, float] = {}
_event_connections: Dict[object, int] = {}


def event_pressure_stats() -> Dict[str, float]:
    """Non-DB snapshot, including writers waiting BEFORE pool checkout."""
    pool = _pg_pool
    abandoned = pool.abandoned_holds() if isinstance(pool, _RetainingThreadedConnectionPool) else ()
    now = time.monotonic()
    with _event_pressure_lock:
        return {
            "waiting": len(_event_waiting),
            "active": len(_event_active),
            "oldest_wait_seconds": now - min(_event_waiting.values(), default=now),
            "oldest_write_seconds": now - min(_event_active.values(), default=now),
            "oldest_live_write_seconds": max((
                now - started for ticket, started in _event_active.items()
                if _event_connections.get(ticket) not in abandoned
            ), default=0.0),
        }


@contextmanager
def get_event_db(*, progress: bool = False) -> Iterator[_PgDictConnection]:
    """Backpressure event commits without holding a scarce pooled connection.

    The commit itself never waits for the disk. Unless the transaction is only
    streaming ``progress`` (see :func:`skip_flush_wait`), leaving this block then
    waits for a flush shared with every other writer, after the slot and the
    connection went back. ``after_commit`` callbacks run before that wait: the rows
    are visible then, not yet safe.
    """
    ticket = object()
    written_in = None
    with _event_pressure_lock:
        _event_waiting[ticket] = time.monotonic()
    acquired = False
    try:
        acquired = _event_write_slots.acquire(timeout=_TURN_POOL_ACQUIRE_MAX_WAIT_SECONDS)
        with _event_pressure_lock:
            _event_waiting.pop(ticket, None)
            if acquired:
                _event_active[ticket] = time.monotonic()
        if not acquired:
            raise psycopg2.pool.PoolError("event write admission deadline exceeded")
        with get_turn_db() as conn:
            with _event_pressure_lock:
                _event_connections[ticket] = id(getattr(conn, "_conn", conn))
            skip_flush_wait(conn)
            written_in = crash_marker.generation(conn)
            yield conn
    finally:
        with _event_pressure_lock:
            _event_waiting.pop(ticket, None)
            _event_active.pop(ticket, None)
            _event_connections.pop(ticket, None)
        if acquired:
            _event_write_slots.release()
    if not progress and _shared_flush.wait() != written_in:
        # The server crashed and recovered in between: the flush cannot vouch for us.
        raise psycopg2.OperationalError("database restarted before the commit was on disk; outcome may be unknown")


def _flush_log() -> Optional[str]:
    """Put everything committed so far on disk: a commit that waits, with one record.

    Every waiting writer depends on it and only one runs at a time, so it may use a
    reserved slot instead of queueing behind a full pool. Returns the server
    generation it ran in.
    """
    token = _lease_checkout.set(True)
    try:
        with get_turn_db() as conn:
            if isinstance(getattr(conn, "_conn", conn), psycopg2.extensions.connection):  # not a test double
                conn.cursor().execute("SELECT pg_logical_emit_message(true, 'flush', '')")
            return crash_marker.generation(conn)
    finally:
        _lease_checkout.reset(token)


_shared_flush = SharedFlush(_flush_log)


@contextmanager
def get_lease_db(*, lock_timeout_ms=500, statement_timeout_ms=1500):
    """Lease admission with transaction-local SQL limits (longer for recovery)."""
    token = _lease_checkout.set(True)
    timeout_token = _lease_timeouts.set((lock_timeout_ms, statement_timeout_ms))
    try:
        with get_db() as conn:
            yield conn
    finally:
        _lease_timeouts.reset(timeout_token)
        _lease_checkout.reset(token)


def _callbacks_for_connection(conn):
    # resource_sync's observing connection delegates to the physical connection.
    connection = getattr(conn, "_connection", conn)
    physical = getattr(connection, "_conn", connection)
    for owner, callbacks in reversed(_commit_callbacks.get()):
        if owner is connection or getattr(owner, "_conn", owner) is physical:
            return callbacks
    return None


def after_commit(conn, callback):
    """Queue a notification for the owning get_db/transaction, never a rollback."""
    callbacks = _callbacks_for_connection(conn)
    if callbacks is None:
        raise RuntimeError("after_commit requires an app-managed transaction")
    callbacks.append(callback)


def execute_savepoint(cursor, statement):
    """Keep callback checkpoints aligned with SQL savepoints, including nesting.

    All application savepoint paths use this boundary. A rollback discards only
    callbacks created inside that savepoint; release retains them for commit.
    Unmanaged boot/schema connections have no callbacks to checkpoint.
    """
    cursor.execute(statement)
    callbacks = _callbacks_for_connection(getattr(cursor, "connection", None))
    if callbacks is None:
        return
    words = statement.split()
    action, name = words[0].upper(), words[-1].rstrip(";")
    if action == "SAVEPOINT":
        callbacks.savepoints.append((name, len(callbacks)))
        return
    for index in range(len(callbacks.savepoints) - 1, -1, -1):
        saved_name, checkpoint = callbacks.savepoints[index]
        if saved_name == name:
            if action == "ROLLBACK":
                del callbacks[checkpoint:]
                del callbacks.savepoints[index + 1:]
            elif action == "RELEASE":
                del callbacks.savepoints[index:]
            return


def _warn_slow_hold(started):
    elapsed = time.monotonic() - started
    if elapsed >= 10.0:
        # Collect only on a slow return, not every hot-path checkout. Frame
        # locations identify the holder without SQL, parameters or locals.
        frames = traceback.extract_stack(limit=8)[:-1]
        locations = " <- ".join(f"{f.filename}:{f.lineno}:{f.name}" for f in frames)
        logger.warning("Database connection held %.1fs: %s", elapsed, locations)


@contextmanager
def get_db():
    """Context manager for database connections.

    Yields a connection, commits on success, rolls back on error,
    and always returns the connection to the pool. A block that caught a
    database error without a savepoint left the transaction aborted: it
    raises ``InFailedSqlTransaction`` instead of committing.
    """
    conn = get_connection()
    started = time.monotonic()
    callbacks = _CommitCallbacks()
    token = _commit_callbacks.set((*_commit_callbacks.get(), (conn, callbacks)))
    try:
        yield conn
        conn.commit()
    except Exception:
        _rollback_quietly(conn)
        raise
    finally:
        _commit_callbacks.reset(token)
        _close_connection(conn)
        _warn_slow_hold(started)
    for callback in callbacks:
        try:
            callback()
        except Exception:
            logger.warning("Post-commit notification failed", exc_info=True)


@contextmanager
def transaction():
    """Context manager for multi-step atomic database transactions.

    Groups multiple database operations into a single transaction.
    Unlike get_db() which auto-commits on exit, this yields a connection
    that callers pass to domain functions (via ``_conn`` parameter) so all
    operations share one commit/rollback boundary.

    Usage::

        from app.db.base import transaction

        with transaction() as conn:
            sessions.create_session(session_id, ..., _conn=conn)
            sessions.add_session_message(session_id, ..., _conn=conn)
            # Both committed atomically, or both rolled back on error

    Domain functions that accept ``_conn`` should use it instead of opening
    their own ``get_db()`` connection when provided.
    """
    conn = get_connection()
    started = time.monotonic()
    callbacks = _CommitCallbacks()
    token = _commit_callbacks.set((*_commit_callbacks.get(), (conn, callbacks)))
    try:
        yield conn
        conn.commit()
    except Exception:
        _rollback_quietly(conn)
        raise
    finally:
        _commit_callbacks.reset(token)
        _close_connection(conn)
        _warn_slow_hold(started)
    for callback in callbacks:
        try:
            callback()
        except Exception:
            logger.warning("Post-commit notification failed", exc_info=True)


# =============================================================================
# Cursor helpers
# =============================================================================

def get_cursor(conn):
    """Get a RealDictCursor from a connection."""
    return conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


# =============================================================================
# Schema introspection
# =============================================================================

def column_exists(cursor, table: str, column: str) -> bool:
    """Check if a column exists in a table."""
    _validate_identifier(table, "table name")
    _validate_identifier(column, "column name")
    cursor.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = %s AND column_name = %s",
        (table, column),
    )
    return cursor.fetchone() is not None


def table_exists(cursor, table: str) -> bool:
    """Check if a table exists in the database."""
    cursor.execute(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema = 'public' AND table_name = %s",
        (table,),
    )
    return cursor.fetchone() is not None


def column_is_not_null(cursor, table: str, column: str) -> bool:
    """Check if a column has a NOT NULL constraint.

    Returns True if the column exists and has NOT NULL constraint.
    Returns False if column doesn't exist or is nullable.
    """
    _validate_identifier(table, "table name")
    _validate_identifier(column, "column name")
    cursor.execute(
        "SELECT is_nullable FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = %s AND column_name = %s",
        (table, column),
    )
    row = cursor.fetchone()
    if row is None:
        return False
    nullable = row["is_nullable"]
    return nullable == "NO"


# =============================================================================
# Row conversion utilities
# =============================================================================

def row_to_dict(row) -> Optional[Dict[str, Any]]:
    """Convert a database row to a dictionary.

    RealDictCursor returns dicts directly; handles None gracefully.
    """
    if row is None:
        return None
    if isinstance(row, dict):
        return row
    return dict(row)


def rows_to_list(rows: list) -> List[Dict[str, Any]]:
    """Convert a list of database rows to a list of dictionaries."""
    if not rows:
        return []
    if isinstance(rows[0], dict):
        return list(rows)
    return [dict(row) for row in rows]


def fetch_dicts(cursor) -> List[Dict[str, Any]]:
    """The remaining rows as plain dicts, for reads that load a whole table.

    ``RealDictCursor`` fills every row through one Python-level call per column,
    which costs several times as much as fetching tuples and pairing them with
    the column names once. The rows and their column order are the same.
    """
    if not isinstance(cursor, psycopg2.extras.RealDictCursor):  # the SQLite test shim
        return [dict(row) for row in cursor.fetchall()]
    factory, cursor.row_factory = cursor.row_factory, None
    try:
        rows = cursor.fetchall()
    finally:
        cursor.row_factory = factory
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in rows]


def parse_jsonb(raw: Any) -> Any:
    """Decode a JSONB column that the test shim stores as TEXT (dict/list pass
    through untouched; None stays None)."""
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except (ValueError, TypeError):
            return None
    return raw


def utc_now_iso() -> str:
    """Current UTC time as an ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat()

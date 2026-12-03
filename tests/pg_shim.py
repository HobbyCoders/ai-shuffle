"""
PostgreSQL-on-SQLite compatibility shim for the test suite.

The application is PostgreSQL-only: every domain module funnels DB access
through ``app.db.base.get_connection`` (called by name inside ``get_db`` /
``get_cursor`` / ``transaction``) and writes PostgreSQL-flavoured SQL
(``%s`` placeholders, ``JSONB``, ``NOW()``, ``BIGSERIAL``, ``tsvector`` …).

There is no PostgreSQL server available in local/dev/CI sandboxes, so the
test harness runs against an in-memory SQLite database instead. This module
provides a thin translation layer so that the *real* app SQL executes on
SQLite:

* ``translate_sql`` rewrites the handful of PostgreSQL-isms the domain code
  uses into their SQLite equivalents (placeholders, type names, ``NOW()``,
  ``ILIKE``, aggregate names, ``::`` casts).
* Statements SQLite cannot model at all (GIN indexes, ``plpgsql`` ``DO $$``
  blocks, trigger/function bodies) are skipped — they only back Postgres-only
  features (FTS) that the corresponding tests already special-case.
* ``ShimConnection`` / ``ShimCursor`` mimic the ``_PgDictConnection`` +
  ``RealDictCursor`` contract the app relies on: ``.cursor()`` returns dict
  rows keyed by column name, regardless of a requested ``cursor_factory``.

The canonical schema (``app.db.schema_postgres.create_postgres_schema``) is
executed *through* the shim to build the test schema, so the test database
always matches the app's real schema — no more hand-maintained drift.
"""

from __future__ import annotations

import functools
import json
import re
import sqlite3
import threading
from datetime import date, datetime


# ---------------------------------------------------------------------------
# Shared-connection transaction serialization
# ---------------------------------------------------------------------------
#
# Production hands every ``get_db()`` / ``asyncio.to_thread`` caller its OWN
# pooled psycopg2 connection, so two concurrent writers never share a
# transaction. The test harness instead funnels every caller through ONE shared
# ``check_same_thread=False`` SQLite connection (see ``conftest`` /
# ``route_db_to``). Two ``asyncio.to_thread`` writers can then interleave their
# implicit ``BEGIN``s on that one connection and either
#
#   * raise ``sqlite3.OperationalError: cannot start a transaction within a
#     transaction`` (both threads auto-BEGIN in the check-then-BEGIN window), or
#   * clobber each other's uncommitted writes (one thread's ``commit()`` flushes
#     the other's half-written statement, or the raised error above aborts a
#     write) — a lost ``UPDATE`` surfaces downstream as, e.g.,
#     ``parked_task_kind`` reading ``None`` when the test just wrote ``'agent'``.
#
# Hold this reentrant lock for the life of each WRITE transaction — from the
# statement that opens it through its ``commit()`` / ``rollback()`` — so only
# one writer touches the shared connection at a time, restoring the
# per-connection isolation the real pool provides. Reentrant (``RLock``) so a
# nested ``get_db()`` on the same thread never deadlocks.
#
# CRITICAL: a statement that leaves NO transaction open (any SELECT, or an
# auto-committed statement) releases the calling thread's claim IMMEDIATELY,
# inside ``execute``/``executemany`` itself. Read-only code paths never call
# ``commit()`` (several exist — e.g. pool users that ``putconn`` after a bare
# SELECT), so holding until commit/rollback/close would leak the lock forever
# from an idle worker thread and deadlock the whole suite at the next writer
# (proven: resource_monitor's periodic cleanup blocked the event loop while a
# finished read still owned the lock). Only a genuinely OPEN write transaction
# may hold across statements. As a backstop, acquisition times out loudly
# instead of hanging silently.
#
# The acquire depth is tracked PER THREAD (``threading.local``), never on the
# connection object: ``RLock`` ownership is per-thread, and the whole point of
# this lock is that several threads share one ShimConnection — per-connection
# bookkeeping would let thread B's ``commit()`` "release" acquires actually
# owned by thread A (RuntimeError from the non-owner release, plus A's acquire
# leaked forever = executor-shutdown deadlock). ``commit``/``rollback``/
# ``close`` release exactly the acquires the CALLING thread holds; that always
# matches the real SQLite state because the shared connection has a single
# transaction, which any ``commit()`` on any wrapper ends.
_TXN_LOCK = threading.RLock()
_txn_local = threading.local()  # .depth = acquires held by this thread


def _txn_acquire() -> None:
    """Take the shared transaction lock for the calling thread (one per
    statement; the depth is repaid in full by ``_txn_release_all``).

    Times out rather than hanging: if the lock is held for 60s the owner has
    leaked it (a write transaction with no commit/rollback/close), and a loud
    error beats a silently frozen CI job."""
    if not _TXN_LOCK.acquire(timeout=60):
        raise RuntimeError(
            "pg_shim: shared transaction lock held >60s — some code path "
            "opened a write transaction and never reached commit/rollback/"
            "close. Find the owner thread with py-spy."
        )
    _txn_local.depth = getattr(_txn_local, "depth", 0) + 1


def _txn_release_all() -> None:
    """Release every acquire the CALLING thread holds (commit/rollback/close
    ends the shared connection's single transaction, so the thread's whole
    claim is repaid at once)."""
    depth = getattr(_txn_local, "depth", 0)
    _txn_local.depth = 0
    for _ in range(depth):
        _TXN_LOCK.release()


# ---------------------------------------------------------------------------
# Race-proof connection close (issue #622)
# ---------------------------------------------------------------------------
#
# The test harness shares ONE ``check_same_thread=False`` SQLite connection
# across threads (see above). A background daemon — the event_gateway LISTEN
# thread — can call ``record_error`` → ``ShimCursor.execute`` against that shared
# connection WHILE the main thread's ``_raw_sqlite`` fixture teardown is closing
# it. Cross-thread use of a sqlite3 connection that is mid-close frees the C-level
# db handle under the running statement and SEGFAULTS the interpreter (exit 139).
#
# Fix: funnel the fixture teardown's close through ``close_connection`` below,
# which takes the SAME ``_TXN_LOCK`` every serialized statement holds while it
# touches the raw connection, and marks the connection closed UNDER that lock
# before closing it. A statement that was already mid-flight has the lock, so
# close blocks until it finishes; a statement that arrives after acquires the
# lock, observes the closed marker, and raises :class:`ShimConnectionClosedError`
# cleanly instead of touching a freed handle. The lock — not the flag alone — is
# what serializes close against in-flight statements (a bare flag check is a
# TOCTOU race).
#
# The marker lives on the connection object itself. ``sqlite3.Connection`` is
# neither weak-referenceable nor attribute-settable, so the shim's connections
# are created as a tiny subclass (:class:`_ShimSQLiteConnection`) that carries a
# ``_shim_closed`` flag — per-connection state that cannot leak across tests and
# has no id-recycling hazard. A plain ``sqlite3.Connection`` (never created by
# this shim) simply reads back "not closed".


class _ShimSQLiteConnection(sqlite3.Connection):
    """sqlite3 connection subclass that can hold the ``_shim_closed`` marker.

    (The base ``sqlite3.Connection`` supports neither weakrefs nor instance
    attributes.) Used for every connection the shim shares across threads."""

    _shim_closed = False


class ShimConnectionClosedError(sqlite3.ProgrammingError):
    """Raised when a statement runs against a shim connection whose underlying
    sqlite3 connection has been (or is being) closed via ``close_connection``.

    Subclasses ``sqlite3.ProgrammingError`` so callers that already tolerate
    sqlite programming errors keep working; recognizable so the event_gateway
    listener can swallow it silently during teardown."""


def _is_closed(raw_conn) -> bool:
    """Whether ``raw_conn`` has been closed via :func:`close_connection`.

    Must be called with ``_TXN_LOCK`` held so the answer cannot change between
    the check and the ensuing statement."""
    return bool(getattr(raw_conn, "_shim_closed", False))


def close_connection(raw_conn) -> None:
    """Close a shared test sqlite3 connection, serialized against in-flight
    shim statements (issue #622).

    Acquires the same ``_TXN_LOCK`` that :meth:`ShimCursor.execute` holds while
    touching the raw connection, marks the connection closed UNDER that lock,
    then closes it. Any concurrent statement either already holds the lock (so
    the close waits for it) or acquires it afterward and observes the closed
    marker, raising :class:`ShimConnectionClosedError` instead of touching a
    freed sqlite3 handle. This is the fixture-teardown close path — call it in
    place of a bare ``raw_conn.close()``."""
    _txn_acquire()
    try:
        try:
            raw_conn._shim_closed = True
        except AttributeError:
            # A plain (non-shim) sqlite3.Connection — nothing to mark; just
            # close it. It is not shared cross-thread with the listener.
            pass
        try:
            raw_conn.close()
        except Exception:  # noqa: BLE001 — already closed / never opened is fine
            pass
    finally:
        _txn_release_all()


# ---------------------------------------------------------------------------
# SQL translation
# ---------------------------------------------------------------------------

_NAMED_PARAM_RE = re.compile(r"%\((\w+)\)s")
_CAST_RE = re.compile(r"::\w+")


# Memoized: the translation is a pure function of the SQL text, and the app
# issues the same static query strings over and over (every test's schema
# build alone is ~1,000 statements). Re-running ~25 regexes per statement was
# a measurable share of the suite's run time (issue #1860). Bounded so SQL with
# interpolated values cannot grow the cache without limit.
@functools.lru_cache(maxsize=16384)
def translate_sql(sql: str) -> str:
    """Rewrite PostgreSQL SQL into an SQLite-compatible equivalent.

    Only the constructs actually used by the domain layer are handled; the
    translation is intentionally lexical (regex-based) rather than a full
    parser, which is sufficient for the app's static query strings.
    """
    s = sql

    # --- parameter placeholders -------------------------------------------
    # Protect psycopg2 '%%' escapes, translate named + positional params,
    # then restore literal percents.
    s = s.replace("%%", "\x00PCT\x00")
    s = _NAMED_PARAM_RE.sub(r":\1", s)        # %(name)s -> :name
    s = s.replace("%s", "?")                   # positional -> qmark
    s = s.replace("\x00PCT\x00", "%")

    # --- type names (DDL) -------------------------------------------------
    # BIGSERIAL/SERIAL PRIMARY KEY -> INTEGER PRIMARY KEY (SQLite rowid alias
    # auto-increments and exposes lastrowid, matching BIGSERIAL semantics).
    s = re.sub(r"\bBIGSERIAL\b", "INTEGER", s, flags=re.I)
    s = re.sub(r"\bSERIAL\b", "INTEGER", s, flags=re.I)
    s = re.sub(r"\bJSONB\b", "TEXT", s, flags=re.I)
    s = re.sub(r"\bJSON\b", "TEXT", s, flags=re.I)          # after JSONB
    s = re.sub(r"\btsvector\b", "TEXT", s, flags=re.I)
    s = re.sub(r"\bTIMESTAMPTZ\b", "TIMESTAMP", s, flags=re.I)
    s = re.sub(r"TIMESTAMP\s+WITH(?:OUT)?\s+TIME\s+ZONE", "TIMESTAMP", s, flags=re.I)
    s = re.sub(r"\bDOUBLE\s+PRECISION\b", "REAL", s, flags=re.I)

    # --- expressions ------------------------------------------------------
    s = re.sub(r"\bNOW\(\)", "CURRENT_TIMESTAMP", s, flags=re.I)
    # make_interval(secs => X) is used only in the installs "online" window
    # check: `<ts> - make_interval(secs => X)`. SQLite has no make_interval and
    # chokes on the `=>` named-arg syntax, so rewrite the whole subexpression to
    # SQLite's datetime() modifier form. The bound placeholder stays in place, so
    # parameter order is preserved.
    s = re.sub(
        r"(?:CURRENT_TIMESTAMP|NOW\(\))\s*-\s*make_interval\(\s*secs\s*=>\s*([^)]+)\)",
        r"datetime('now', '-' || \1 || ' seconds')",
        s,
        flags=re.I,
    )
    # Same construct with a PLUS: `NOW() + make_interval(secs => X)` computes a
    # lease EXPIRY from a ttl-in-seconds param (app.db.model_providers'
    # Codex-refresh claim). Mirrors the minus rule above — the bound placeholder
    # stays in place so parameter order is preserved.
    s = re.sub(
        r"(?:CURRENT_TIMESTAMP|NOW\(\))\s*\+\s*make_interval\(\s*secs\s*=>\s*([^)]+)\)",
        r"datetime('now', '+' || \1 || ' seconds')",
        s,
        flags=re.I,
    )
    # `EXTRACT(EPOCH FROM (NOW() - <col>))` — an age in seconds, used by the
    # park watchdog's stalled-park query. SQLite has neither EXTRACT nor EPOCH;
    # strftime('%s', …) is the equivalent. Safe to emit a literal `%s` here:
    # the positional-placeholder rewrite above has already run.
    s = re.sub(
        r"EXTRACT\(\s*EPOCH\s+FROM\s*\(\s*CURRENT_TIMESTAMP\s*-\s*"
        r"([A-Za-z_][\w.]*)\s*\)\s*\)",
        r"(strftime('%s','now') - strftime('%s', \1))",
        s,
        flags=re.I,
    )
    # `NOW() + (<n> * INTERVAL '1 second')` — used by app.db.runs to compute a
    # lease expiry from a ttl-in-seconds param. SQLite has no INTERVAL literal;
    # rewrite to datetime() second-modifier arithmetic. The bound placeholder
    # (<n>, already qmark) stays in place, preserving parameter order; the
    # concat form handles positive, zero, and negative ttls.
    s = re.sub(
        r"(?:CURRENT_TIMESTAMP|NOW\(\))\s*\+\s*\(\s*([^)*]+?)\s*\*\s*INTERVAL\s*'1 second'\s*\)",
        r"datetime('now', (\1) || ' seconds')",
        s,
        flags=re.I,
    )
    # Advisory serialization is exercised against disposable PostgreSQL. This
    # single-connection shim only models the functional query contract.
    s = re.sub(r"pg_advisory_xact_lock\(\?\)", "?", s, flags=re.I)
    s = re.sub(r"pg_try_advisory_xact_lock\(\?\)", "(? IS NOT NULL)", s, flags=re.I)
    # Deadline/lock behavior is covered by real PostgreSQL tests; SQLite only
    # models functional statements inside the bounded transaction.
    s = re.sub(r"^\s*SET\s+LOCAL\s+(?:lock|statement)_timeout\b.*$", "SELECT 1", s, flags=re.I)
    # Row-lock clauses (`FOR SHARE` / `FOR UPDATE`) — no-ops on SQLite's single
    # writer; strip them so the SELECT parses.
    s = re.sub(r"\bFOR\s+SHARE\b", "", s, flags=re.I)
    s = re.sub(r"\bFOR\s+(?:NO\s+KEY\s+)?UPDATE(?:\s+SKIP\s+LOCKED)?\b", "", s, flags=re.I)
    # PostgreSQL groups JSON integers/reals as "number" and true/false as
    # "boolean"; SQLite's json_type distinguishes them. Keep numeric guards
    # faithful so tests execute the same real-call predicate as PostgreSQL.
    s = re.sub(
        r"\bjsonb_typeof\(([^()]+)\)",
        lambda m: f"(CASE json_type({m[1]}) WHEN 'integer' THEN 'number' "
                  f"WHEN 'real' THEN 'number' WHEN 'true' THEN 'boolean' "
                  f"WHEN 'false' THEN 'boolean' WHEN 'text' THEN 'string' "
                  f"ELSE json_type({m[1]}) END)",
        s, flags=re.I,
    )
    # JSONB key extraction as text: `col ->> 'key'` -> json_extract(col,'$.key').
    # JSONB columns become TEXT here, and SQLite's json_extract reads that text
    # with the same "missing key yields NULL" semantics ->> has. Only the
    # single-key text form is translated — the app's event-class filters
    # (fluid_session_events.event ->> '_cls') are all that use it, and a
    # deeper path form would need real path translation.
    s = re.sub(
        r"([A-Za-z_][A-Za-z0-9_.]*)\s*->>\s*'([A-Za-z_][A-Za-z0-9_]*)'",
        r"json_extract(\1, '$.\2')",
        s,
    )
    s = _CAST_RE.sub("", s)                    # x::date -> x
    # PostgreSQL UTF-8 octets, not SQLite's character-counting length(TEXT).
    s = re.sub(r"\boctet_length\(CAST\(([A-Za-z_][A-Za-z0-9_.]*) AS TEXT\)\)",
               r"length(CAST(\1 AS BLOB))", s, flags=re.I)
    # SQLite cannot ADD a STORED generated column to a populated table. A
    # virtual column exercises the same automatic insert/update derivation;
    # stored backfill/index behavior is covered on disposable PostgreSQL.
    if "GENERATED ALWAYS AS" in s.upper():
        s = re.sub(r"\bSTORED\b", "VIRTUAL", s, flags=re.I)
    s = re.sub(r"\bILIKE\b", "LIKE", s, flags=re.I)
    s = re.sub(r"\bLEAST\(", "MIN(", s, flags=re.I)
    s = re.sub(r"\bGREATEST\(", "MAX(", s, flags=re.I)
    s = re.sub(r"\bjsonb_agg\b", "json_group_array", s, flags=re.I)
    s = re.sub(r"\bjson_agg\b", "json_group_array", s, flags=re.I)
    s = re.sub(r"\bstring_agg\b", "group_concat", s, flags=re.I)

    # --- schema introspection ---------------------------------------------
    # The app checks table/column existence and nullability via
    # information_schema (no equivalent in SQLite). Rewrite the three fixed
    # query shapes emitted by app.db.base / app.db.compat to SQLite's
    # sqlite_master / pragma_table_xinfo. Placeholders are already qmark and
    # bind order (table[, column]) is preserved.
    if "FROM pg_index i JOIN pg_class c" in s:
        return (
            "SELECT name AS relname FROM sqlite_master WHERE type='index' "
            "AND name IN ('idx_fluid_recall_text_trgm', 'idx_sse_recall_text_trgm', 'idx_events_recall_text_trgm')"
        )
    if "information_schema.tables" in s:
        return (
            "SELECT name AS table_name FROM sqlite_master "
            "WHERE type='table' AND name = ?"
        )
    if "information_schema.columns" in s:
        if "is_nullable" in s:
            return (
                "SELECT CASE \"notnull\" WHEN 1 THEN 'NO' ELSE 'YES' END "
                "AS is_nullable FROM pragma_table_xinfo(?) WHERE name = ?"
            )
        return (
            "SELECT name AS column_name FROM pragma_table_xinfo(?) "
            "WHERE name = ?"
        )

    return s


# Statements SQLite cannot execute at all. These back Postgres-only FTS
# infrastructure; the tests that exercise search skip themselves on SQLite.
def _should_skip(sql: str) -> bool:
    up = sql.upper()
    if "$$" in sql:                                    # plpgsql DO / function body
        return True
    if "USING GIN" in up or "USING GIST" in up:        # GIN/GiST indexes
        return True
    if "ALTER COLUMN" in up and ("SET DEFAULT" in up or "DROP NOT NULL" in up):
        return True
    # Fresh shim schemas already omit this FK. Upgrade removal is exercised
    # on real PostgreSQL; SQLite cannot ALTER a table's FK constraints.
    if up.strip() == "ALTER TABLE API_USER_PROFILES DROP CONSTRAINT IF EXISTS API_USER_PROFILES_PROFILE_ID_FKEY":
        return True
    stripped = up.lstrip()
    return stripped.startswith((
        "CREATE EXTENSION",
        "CREATE OR REPLACE FUNCTION",
        "CREATE FUNCTION",
        "CREATE TRIGGER",
        # This locked single-connection shim has no PostgreSQL MVCC. Actual
        # repeatable-read semantics are exercised by the opt-in PG tests.
        "SET TRANSACTION ISOLATION LEVEL",
    ))


# SQLite has no ``ADD COLUMN IF NOT EXISTS``. The shim runs it as a catalog
# check plus a plain ADD COLUMN in ONE locked step, so two threads adding the
# same column behave as on PostgreSQL: one adds it, the other does nothing.
_ADD_COLUMN_IF_NOT_EXISTS_RE = re.compile(
    r"^(\s*ALTER\s+TABLE\s+(\w+)\s+ADD\s+COLUMN)\s+IF\s+NOT\s+EXISTS\s+(\w+)", re.I)


# ---------------------------------------------------------------------------
# Cursor / connection wrappers
# ---------------------------------------------------------------------------

class ShimCursor:
    """Wraps a sqlite3 cursor: translates SQL and returns dict rows.

    Mirrors psycopg2's ``RealDictCursor`` — every fetched row is a plain
    ``dict`` keyed by column name, which is how the domain code accesses rows.
    """

    def __init__(self, sqlite_cursor: sqlite3.Cursor, serialize: bool = False):
        self._cur = sqlite_cursor
        # True for cursors handed out by a ShimConnection (which multiple
        # threads share — see _TXN_LOCK). False for the standalone schema-build
        # cursor (single-threaded), which needs no serialization.
        self._serialize = serialize

    def execute(self, sql, params=None):
        tsql = translate_sql(sql)
        if _should_skip(tsql):
            return self
        add = _ADD_COLUMN_IF_NOT_EXISTS_RE.match(tsql)
        if add:
            tsql = add.group(1) + " " + add.group(3) + tsql[add.end():]
        if not self._serialize:
            if not (add and self._has_column(add.group(2), add.group(3))):
                self._cur.execute(tsql, params if params is not None else ())
            return self
        _txn_acquire()
        try:
            if _is_closed(self._cur.connection):
                raise ShimConnectionClosedError(
                    "pg_shim: connection closed (teardown in progress)"
                )
            if not (add and self._has_column(add.group(2), add.group(3))):
                self._cur.execute(tsql, params if params is not None else ())
        finally:
            self._release_if_idle()
        return self

    def _has_column(self, table, column):
        return self._cur.connection.execute(
            "SELECT 1 FROM pragma_table_xinfo(?) WHERE name = ?", (table, column)
        ).fetchone() is not None

    def executemany(self, sql, seq_of_params):
        tsql = translate_sql(sql)
        if _should_skip(tsql):
            return self
        if not self._serialize:
            self._cur.executemany(tsql, seq_of_params)
            return self
        _txn_acquire()
        try:
            if _is_closed(self._cur.connection):
                raise ShimConnectionClosedError(
                    "pg_shim: connection closed (teardown in progress)"
                )
            self._cur.executemany(tsql, seq_of_params)
        finally:
            self._release_if_idle()
        return self

    def _release_if_idle(self):
        """Release the calling thread's whole lock claim unless the statement
        left a transaction OPEN on the shared connection.

        Reads (and auto-committed statements) must not hold the lock past their
        own execution: read-only code paths never call ``commit()``, so a claim
        held here would leak forever and deadlock the next writer. The check is
        race-free because only lock holders can execute statements; a
        concurrent ``commit()`` from another thread ending our transaction only
        means releasing now is MORE correct, not less."""
        try:
            open_txn = self._cur.connection.in_transaction
        except sqlite3.ProgrammingError:
            # Connection was closed under us (fixture teardown, issue #622):
            # there is no open transaction to keep the claim for. Repay it.
            open_txn = False
        if not open_txn:
            _txn_release_all()

    @staticmethod
    def _as_dict(row):
        return dict(row) if row is not None else None

    def fetchone(self):
        return self._as_dict(self._cur.fetchone())

    def fetchall(self):
        return [dict(r) for r in self._cur.fetchall()]

    def fetchmany(self, size=None):
        rows = self._cur.fetchmany() if size is None else self._cur.fetchmany(size)
        return [dict(r) for r in rows]

    def __iter__(self):
        for r in self._cur:
            yield dict(r)

    @property
    def rowcount(self):
        return self._cur.rowcount

    @property
    def lastrowid(self):
        return self._cur.lastrowid

    @property
    def description(self):
        return self._cur.description

    def close(self):
        return self._cur.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class ShimConnection:
    """Wraps a sqlite3 connection to mimic ``_PgDictConnection``.

    ``.cursor()`` always yields a dict-row :class:`ShimCursor`, ignoring any
    requested ``cursor_factory`` (the app only ever wants RealDictCursor
    behaviour). ``.autocommit`` is accepted as a no-op attribute because the
    real connection wrapper exposes it.
    """

    def __init__(self, sqlite_conn: sqlite3.Connection):
        object.__setattr__(self, "_conn", sqlite_conn)
        object.__setattr__(self, "autocommit", False)

    def cursor(self, *args, cursor_factory=None, **kwargs):
        return ShimCursor(self._conn.cursor(), serialize=True)

    def execute(self, sql, params=None):
        cur = self.cursor()
        cur.execute(sql, params)
        return cur

    def commit(self):
        # Take the shared lock even on read-only paths (which hold no claim):
        # an unguarded commit can interleave with another thread's in-flight
        # write statements on the shared connection and raise "cannot commit
        # transaction - SQL statements in progress". For a writer thread the
        # RLock re-acquire is free; _txn_release_all repays the whole claim.
        _txn_acquire()
        try:
            if _is_closed(self._conn):
                # Teardown closed the shared connection under us (issue #622);
                # a real commit would touch a freed handle. psycopg2 treats a
                # commit on a gone connection as a no-op-ish, so mirror that.
                return None
            return self._commit_or_rollback(self._conn.commit)
        finally:
            _txn_release_all()

    def rollback(self):
        _txn_acquire()
        try:
            if _is_closed(self._conn):
                return None
            return self._commit_or_rollback(self._conn.rollback)
        finally:
            _txn_release_all()

    @staticmethod
    def _commit_or_rollback(fn):
        """Run commit/rollback with psycopg2's idle-is-a-no-op semantics.

        psycopg2 (and Postgres) treat ``commit()``/``rollback()`` on a
        connection with no open transaction as a harmless no-op — the real
        ``_PgDictConnection`` the app uses does exactly that. SQLite instead
        raises ``OperationalError: cannot commit - no transaction is active``.

        The harness shares ONE ``check_same_thread=False`` connection across
        Starlette's ``BaseHTTPMiddleware`` task group, so a read-only
        ``get_db()`` body (which still calls ``conn.commit()`` on exit) can
        reach commit after another task already ended the (auto-)transaction —
        a race that surfaces only under interleaving and flakes CI. Swallow ONLY
        that idle-transaction error, matching psycopg2; any real failure
        (locked db, disk full, …) still propagates.
        """
        try:
            return fn()
        except sqlite3.OperationalError as e:
            if "no transaction is active" in str(e):
                return None
            raise

    def close(self):
        # Route through the race-proof close (issue #622): mark the raw
        # connection closed under _TXN_LOCK before closing it, so a concurrent
        # cross-thread statement raises cleanly instead of segfaulting.
        # close_connection repays the calling thread's whole lock claim, so no
        # transaction is ever stranded when the connection goes away.
        close_connection(self._conn)

    def __getattr__(self, name):
        return getattr(object.__getattribute__(self, "_conn"), name)


# ---------------------------------------------------------------------------
# Connection + schema construction
# ---------------------------------------------------------------------------

# Bind Python objects the domain code passes verbatim (psycopg2 adapts these;
# SQLite needs explicit adapters). JSON columns are usually pre-serialised with
# json.dumps, but register dict/list defensively so a raw payload still binds.
sqlite3.register_adapter(dict, lambda d: json.dumps(d))
sqlite3.register_adapter(list, lambda v: json.dumps(v))
sqlite3.register_adapter(datetime, lambda dt: dt.isoformat(sep=" "))
sqlite3.register_adapter(date, lambda d: d.isoformat())

# psycopg2's Json wrapper (pg_session_store / fluid_pg_store wrap JSONB params
# in it). psycopg2 serializes via .adapted at bind time; do the same for SQLite.
try:
    from psycopg2._json import Json as _PgJson
    sqlite3.register_adapter(_PgJson, lambda j: json.dumps(j.adapted))
except Exception:  # pragma: no cover — psycopg2 always present in app envs
    pass


from contextlib import contextmanager


@contextmanager
def route_db_to(raw_conn: sqlite3.Connection):
    """Route the app DB layer at a shim-wrapped SQLite connection.

    Redirects both chokepoints the domain code uses:

    * ``app.db.base.get_connection`` — resolved *by name* inside base's
      ``get_db`` / ``get_cursor`` / ``transaction``, so patching it here
      redirects the entire DB layer.
    * ``app.db.database.get_connection`` — the one module that imports
      ``get_connection`` directly, needing its own patch point.

    Both are pointed at a :class:`ShimConnection` wrapping ``raw_conn`` so that
    PostgreSQL SQL is translated to SQLite and rows come back as dicts, exactly
    as the global ``conftest`` autouse fixture does for the API tests. The raw
    connection is left untouched for tests that execute their own
    ``?``-placeholder SQL directly.
    """
    import app.db.base as base
    import app.db.database as database
    from unittest.mock import patch

    shim = ShimConnection(raw_conn)

    def _get_connection():
        return shim

    with patch.object(base, "get_connection", _get_connection), \
            patch.object(database, "get_connection", _get_connection):
        yield shim


def _open_raw_connection() -> sqlite3.Connection:
    # ``cached_statements=0`` disables the per-connection prepared-statement
    # cache.  That cache is keyed by SQL text, and ``execute()`` resets a cached
    # statement even while it is still busy, so two threads sharing this single
    # connection and running *identical* SQL reset/rebind each other's in-flight
    # statements -- corrupting concurrent reads (phantom ``None`` rows, rows
    # belonging to another thread's query, or ``IndexError: tuple index out of
    # range`` at fetch time).  The cache is disabled here for correctness.
    raw = sqlite3.connect(
        ":memory:",
        check_same_thread=False,
        factory=_ShimSQLiteConnection,
        cached_statements=0,
    )
    raw.row_factory = sqlite3.Row
    raw.execute("PRAGMA foreign_keys = ON")
    return raw


def _build_schema(raw: sqlite3.Connection) -> None:
    from app.db.schema_postgres import create_postgres_schema

    create_postgres_schema(ShimCursor(raw.cursor()))
    raw.commit()


# The built schema, kept once per process (each xdist worker has its own) and
# copied page-for-page into every new connection with SQLite's online backup.
# Running ``create_postgres_schema`` through the shim costs ~60 ms; the copy
# costs ~2 ms. Every test gets one of these databases from the autouse
# ``_raw_sqlite`` fixture, so the build alone was most of the suite's setup
# time (issue #1860). The copy is the same database a fresh build produces:
# the schema code reads no environment, and the only rows it writes are
# constant seed rows. The one exception is the clock: those seed rows'
# DEFAULT NOW() timestamps are from when this process built the template,
# not from the start of the test (no test reads them). Never handed to a test.
_TEMPLATE: sqlite3.Connection | None = None
_TEMPLATE_LOCK = threading.Lock()


def _shim_is_unpatched() -> bool:
    """True unless a test has swapped the shim's translation functions, in
    which case the schema must be built through the patched code as before
    and must not be kept for later tests."""
    return (translate_sql, _should_skip, ShimCursor.execute) == _ORIGINAL_SHIM_FUNCS


def new_sqlite_connection() -> sqlite3.Connection:
    """Create a fresh in-memory SQLite connection with the app schema built.

    The schema is created by executing the canonical
    ``create_postgres_schema`` through :class:`ShimCursor`, so it stays in
    lockstep with the production schema definition. It is built once per
    process and copied into each new connection (see ``_TEMPLATE``).
    """
    global _TEMPLATE
    raw = _open_raw_connection()
    if not _shim_is_unpatched():
        _build_schema(raw)
        return raw
    with _TEMPLATE_LOCK:
        if _TEMPLATE is None:
            template = _open_raw_connection()
            _build_schema(template)
            _TEMPLATE = template
        _TEMPLATE.backup(raw)
    return raw


# The unpatched functions, compared by ``_shim_is_unpatched``.
_ORIGINAL_SHIM_FUNCS = (translate_sql, _should_skip, ShimCursor.execute)

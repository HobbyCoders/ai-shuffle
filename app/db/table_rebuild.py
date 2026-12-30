"""Give a table's free space back to the disk while the app keeps using it.

Deleting rows, or dropping a column, leaves holes that PostgreSQL reuses but
never returns. Database maintenance calls :func:`run_pass`, which measures the
tables in ``TABLES`` and rebuilds at most one, when enough would come back.

How one rebuild works; ``docs/internal/database-retention.md`` has the reasons:

1. An empty copy of the table (the shadow) and a row trigger on the original are
   created together. From then on every write reaches both in its own transaction.
2. Existing rows are copied in primary-key order, in short transactions. A row
   that is already there is newer and wins. A delete can commit while the batch
   that read its row has not, and the batch then brings the row back: the trigger
   logs deleted keys, and those the original no longer has are removed.
3. The other indexes are built without blocking writers.
4. Both tables are compared, every column of every row, one key range at a time.
   Any difference ends the rebuild and the original stays.
5. One short transaction locks the original, checks that nobody changed its
   definition or truncated or rewrote it, puts the shadow in its place under all the original names, checks
   the result against the definition taken at the start, and drops the original.

Until step 5 commits the original is the only table anyone reads. An error, a
stop or a crash leaves it untouched; :func:`clean_up` removes the trigger and the
unfinished copy at the next start and before the next rebuild. A session advisory
lock on the connection that does all the work keeps a second process out.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from contextlib import contextmanager, nullcontext
from typing import Any, Callable, Iterable, Iterator

import psycopg2
import psycopg2.errors
import psycopg2.extensions

from app.db import base, history_indexing

logger = logging.getLogger(__name__)

TABLES = ("fluid_session_nodes", "fluid_session_events", "session_events", "sync_ops", "sync_records")
SHADOW = "__rebuild"
DELETED = "__rebuild_deleted"
MIRROR = "__rebuild_mirror"  # the trigger and its function
LOCK_NAME = "table_rebuild"
STATE_KEY = "migration:table_rebuild_v1"
ENABLED_ENV = "AI_SHUFFLE_PERF_TABLE_REBUILD"
# PostgreSQL keeps internal column options under this prefix. They cannot be set
# and differ between any two tables, so they are not part of a definition.
INTERNAL_OPTION = r"pg\_%"

# Worth a rebuild: at least this much, and this share of the table, comes back.
MIN_RECLAIM_BYTES = 512 * 1024 ** 2
MIN_RECLAIM_SHARE = 0.25
# Pages read to estimate the live rows: about 32 MB, however large the table is.
SAMPLE_PAGES = 4000
# Per row beside its columns: tuple header, line pointer and alignment.
ROW_OVERHEAD = 36
# Page ends too small for another row, and what TOAST adds to each chunk.
PACKING = 1.1

DAY = 86400.0
# After a rebuild; after one that returned less than was worth it, so the
# estimate is wrong for this table; after a failure; after each stop or crash in a
# row, or a computer that is on for minutes a day would copy the same rows every day.
REST_DONE = 7 * DAY
REST_WRONG = 30 * DAY
REST_FAILED = DAY
REST_INTERRUPTED = (3600.0, DAY, 3 * DAY, 7 * DAY)

BATCH_ROWS = 2000
BATCH_BYTES = 8 * 1024 ** 2
VERIFY_ROWS = 20_000
VERIFY_BYTES = 32 * 1024 ** 2
# A batch holds its new rows for its own duration, and a writer of one of them
# waits. PostgreSQL looks for deadlocks after a second and may then end that
# writer, so a batch aims far below a second and never gets there.
BATCH_TARGET_SECONDS = 0.1
BATCH_LIMIT = "800ms"
BATCH_LOCK_LIMIT = "200ms"
BATCH_FAILURES = 100
# Rest this many times as long as the disk needed for the batch's log: every commit
# of the app waits for the same disk, so the rebuild gets about a tenth of its time.
FLUSH_REST = 10.0
LONGEST_REST = 60.0
# A step that cannot rest on its way starts when a flush takes less than this.
CALM_SECONDS = 0.5
CALM_PATIENCE = 600.0
PRESSURE_PATIENCE = 30.0
SPACE_CHECK_SECONDS = 10.0
# The short steps that lock the original give up after this and try again.
LOCK_LIMIT = "2s"
# A long index build or vacuum is watched this often for a full disk.
WATCH_SECONDS = 2.0
# Writers give up 5 s after they began to wait for us. From asking for the lock on
# the original, all statements of a step together get half of that, so the commit has
# the other half. It normally takes milliseconds. This leaves enough for the second
# after which PostgreSQL ends an autovacuum of the TOAST table that is to be dropped.
LOCK_BUDGET = 2.5
LOCK_PATIENCE = 1800.0
AUTOVACUUM_PATIENCE = 300.0
# Rows the copy brought back are removed in steps that hold writers off this long.
DELETE_SECONDS = 0.2
# Pages of the log of deleted keys that are searched at a time.
LOG_PAGES = 64
# Deleted keys the last step may still look up while the table is locked.
FINAL_DELETES = 1000
SWAP_ATTEMPTS = 20


class _Stopped(Exception):
    """The worker is shutting down."""


class _Refused(Exception):
    """The original stays; the text says why."""


class _Different(_Refused):
    """The copy is not equal to the original."""


class _Busy(Exception):
    """Another process holds a lock this step needs."""


class _Backlog(Exception):
    """Too many deleted keys to look at while the table is locked."""


class _Budgeted:
    """A cursor whose statements must all end by the same moment."""

    def __init__(self, cur: Any, until: float) -> None:
        self._cur, self.until = cur, until

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cur, name)

    def execute(self, sql: str, params: Any = None) -> Any:
        left = int((self.until - time.monotonic()) * 1000)
        if left <= 0:
            raise psycopg2.errors.QueryCanceled("the step took too long with the table locked")
        self._cur.execute(f"SET LOCAL statement_timeout = {left}")
        return self._cur.execute(sql, params)


def enabled() -> bool:
    return os.environ.get(ENABLED_ENV, "").strip().lower() not in ("0", "false", "off", "no")


def _reached(stage: str) -> None:
    """Called after each step; tests stop or kill a rebuild here."""


# ─── Entry points ────────────────────────────────────────────────────────────


def run_pass(*, stop: threading.Event | None = None) -> dict[str, Any]:
    """Rebuild the table that would return the most space, if any is worth it."""
    if not enabled():
        return {"result": "disabled"}
    with base.get_db() as conn:
        if not isinstance(getattr(conn, "_conn", None), psycopg2.extensions.connection):
            return {"result": "unsupported"}  # the SQLite test shim
        cur = conn.cursor()
        sizes = _sizes(cur)
        # Anything smaller cannot return enough: skip the dedicated connection.
        if max(sizes.values(), default=0) < MIN_RECLAIM_BYTES and not _leftovers(cur):
            return {"result": "nothing to do"}
    with history_indexing._online_cursor(LOCK_NAME, schema_lock=False) as cur:
        if cur is None:
            return {"result": "already running"}
        _session_settings(cur)
        if not all([_remove(cur, table) for table in _leftovers(cur)]):
            return {"result": "waiting to remove an unfinished rebuild"}
        skipped: dict[str, Any] = {"result": "nothing to do"}
        for table, live in _worthwhile(cur, sizes):
            problem = _unsupported(cur, table) or _prepared(cur) or _space_problem(
                cur, _still_to_write(live, _index_sizes(cur, table).values()))
            if not problem:
                return _Rebuild(cur, table, live, stop).run()
            logger.info("Not returning the free space of %s to the disk: %s", table, problem)
            if "table" not in skipped:
                skipped = {"table": table, "result": "skipped", "reason": problem}
        return skipped


def clean_up() -> bool:
    """Remove what a killed rebuild left behind. Startup calls this early.

    True when nothing is left. A rebuild that is alive in another process keeps
    its lock, so its work is never touched.
    """
    with base.get_db() as conn:
        if not isinstance(getattr(conn, "_conn", None), psycopg2.extensions.connection):
            return True
        if not _leftovers(conn.cursor()):
            return True
    with history_indexing._online_cursor(LOCK_NAME, schema_lock=False) as cur:
        if cur is None:
            logger.info("Unfinished table rebuild left alone: another process holds its lock")
            return False
        _session_settings(cur)
        return all([_remove(cur, table) for table in _leftovers(cur)])


# ─── Measuring and deciding ──────────────────────────────────────────────────


def _session_settings(cur: Any) -> None:
    """For this private connection, which is closed afterwards."""
    cur.execute("SET lock_timeout = '2s'")
    cur.execute("SET statement_timeout = '5min'")
    cur.execute("SET idle_in_transaction_session_timeout = 0")
    # Only the default location is measured for free space.
    cur.execute("SET default_tablespace = ''")
    # Parallel workers need shared memory that small containers do not have.
    cur.execute("SET max_parallel_maintenance_workers = 0")
    cur.execute("SET max_parallel_workers_per_gather = 0")
    # Every read below follows an index. Without statistics for a new table, or
    # inside one very long chat, the planner would sort the whole table instead.
    cur.execute("SET enable_seqscan = off")
    cur.execute("SET enable_bitmapscan = off")
    # It writes nearly every page of the new table again. By hand it would run at
    # full speed, and at autovacuum's pace still faster than some disks can take.
    cur.execute("SET vacuum_cost_delay = '10ms'")
    for setting in (
        # A killed worker's long index build must not keep our lock for minutes.
        "client_connection_check_interval = '5s'",
        # Hand written pages to the disk at once. Left to the system they pile up,
        # and commits then wait many seconds until all of them are written.
        "backend_flush_after = '256kB'",
    ):
        try:
            cur.execute(f"SET {setting}")
        except psycopg2.Error:  # not available on every platform
            logger.debug("Not available on this platform: %s", setting, exc_info=True)


def _sizes(cur: Any) -> dict[str, int]:
    """Heap and TOAST bytes of each table that exists."""
    cur.execute("SELECT t AS name, pg_table_size(to_regclass(t)) AS bytes FROM unnest(%s::text[]) AS t "
                "WHERE to_regclass(t) IS NOT NULL", (list(TABLES),))
    return {row["name"]: int(row["bytes"] or 0) for row in cur.fetchall()}


def _total_bytes(cur: Any, table: str) -> int:
    cur.execute("SELECT pg_total_relation_size(to_regclass(%s)) AS bytes", (table,))
    return int(cur.fetchone()["bytes"])


def _index_sizes(cur: Any, table: str) -> dict[str, int]:
    cur.execute("SELECT c.relname::text AS name, pg_relation_size(c.oid) AS bytes FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid WHERE i.indrelid = to_regclass(%s)", (table,))
    return {row["name"]: int(row["bytes"]) for row in cur.fetchall()}


def _still_to_write(rows: int, indexes: Iterable[int]) -> int:
    """Bytes of rows and indexes, and of the largest index's sort in temporary files.

    The disk check asks for the same amount again for the write-ahead log.
    """
    sizes = list(indexes)
    return rows + sum(sizes) + max(sizes, default=0)


def _columns(cur: Any, table: str) -> list[str]:
    """Quoted names of the live columns, in order."""
    cur.execute("SELECT quote_ident(attname) AS name FROM pg_attribute WHERE attrelid = to_regclass(%s) "
                "AND attnum > 0 AND NOT attisdropped ORDER BY attnum", (table,))
    return [row["name"] for row in cur.fetchall()]


def estimate_live_bytes(cur: Any, table: str) -> int:
    """What the rows would take in a fresh table, from a bounded sample of pages.

    Named columns, not the whole row: old rows still store dropped columns.
    ``pg_column_size`` reads the size of a large value without fetching it.
    """
    cur.execute("SELECT GREATEST(pg_relation_size(to_regclass(%s)) / current_setting('block_size')::int, 1) "
                "AS pages", (table,))
    percent = min(100.0, 100.0 * SAMPLE_PAGES / int(cur.fetchone()["pages"]))
    size = " + ".join(f"COALESCE(pg_column_size({name}), 0)" for name in _columns(cur, table))
    cur.execute(f"SELECT COUNT(*) AS rows, COALESCE(SUM({size}), 0) AS bytes "
                f"FROM {table} TABLESAMPLE SYSTEM ({percent})")
    row = cur.fetchone()
    return int((int(row["bytes"]) + int(row["rows"]) * ROW_OVERHEAD) * PACKING * 100.0 / percent)


def _worth_it(reclaim: int, size: int) -> bool:
    return reclaim >= max(MIN_RECLAIM_BYTES, MIN_RECLAIM_SHARE * size)


def _worthwhile(cur: Any, sizes: dict[str, int]) -> list[tuple[str, int]]:
    """(table, live bytes) of each table worth a rebuild now, most returned first,
    but after those whose rebuild was interrupted less often."""
    state = _state(cur)
    found = []
    for table, size in sizes.items():
        if size < MIN_RECLAIM_BYTES or time.time() < state.get(table, {}).get("not_before", 0):
            continue
        live = estimate_live_bytes(cur, table)
        if _worth_it(size - live, size):
            found.append((_interrupted(state, table), live - size, table, live))
    return [(table, live) for _, _, table, live in sorted(found)]


def _interrupted(state: dict[str, dict[str, Any]], table: str) -> int:
    """How often in a row a rebuild of this table was cut short."""
    return int(state.get(table, {}).get("interrupted", 0))


def _state(cur: Any) -> dict[str, dict[str, Any]]:
    from app.db.database import _get_marker

    try:
        state = json.loads(_get_marker(cur, STATE_KEY) or "{}")
    except ValueError:
        return {}
    return state if isinstance(state, dict) else {}


def _record(cur: Any, table: str, result: str, rest: float, interrupted: int) -> None:
    """Remember the outcome and when this table may be looked at again."""
    from app.db.database import _set_marker

    state = _state(cur)
    state[table] = {"result": result, "at": int(time.time()), "not_before": int(time.time() + rest),
                    "interrupted": interrupted}
    _set_marker(cur, STATE_KEY, json.dumps(state, sort_keys=True))


def _space_problem(cur: Any, size: int) -> str | None:
    return history_indexing._space_problem(cur, size)


def _prepared(cur: Any) -> str | None:
    """Why now is not the time, if a two-phase transaction waits for its commit.

    It belongs to no client, so nothing here can see how old it is or whether it
    ended, and it can keep its locks for ever. The app never prepares one.
    """
    cur.execute("SELECT EXISTS (SELECT 1 FROM pg_prepared_xacts WHERE database = current_database()) AS found")
    return "a prepared transaction is waiting for its commit" if cur.fetchone()["found"] else None


def _unsupported(cur: Any, table: str) -> str | None:
    """Why this table cannot be rebuilt exactly as it is, if so.

    The app creates none of these. Leaving such a table alone is better than
    rebuilding it into something that is almost the same.
    """
    from app.db.recall_index_retirement import _RETIRED

    cur.execute("""
        SELECT c.relkind <> 'r' OR c.relpersistence <> 'p' OR c.relispartition
                 OR (SELECT amname FROM pg_am WHERE oid = c.relam) <> 'heap'
                 OR EXISTS (SELECT 1 FROM pg_inherits WHERE c.oid IN (inhrelid, inhparent)) AS "is not an ordinary table",
               pg_get_userbyid(c.relowner) <> current_user AS "belongs to another database role",
               c.reltablespace <> 0 OR pg_tablespace_location(0) <> '' OR EXISTS (
                 SELECT 1 FROM pg_index i JOIN pg_class x ON x.oid = i.indexrelid
                 WHERE i.indrelid = c.oid AND x.reltablespace <> 0) AS "is on its own tablespace",
               EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = c.oid AND attnum > 0 AND NOT attisdropped
                 AND (attgenerated <> '' OR attidentity <> '')) AS "still has a generated column",
               EXISTS (SELECT 1 FROM pg_class x JOIN pg_index i ON i.indexrelid = x.oid
                 WHERE i.indrelid = c.oid AND x.relname = ANY(%(retired)s)) AS "still has a retired search index",
               EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = c.oid AND attnum > 0 AND NOT attisdropped
                 AND (COALESCE(attstattarget, -1) <> -1 OR attacl IS NOT NULL
                   OR EXISTS (SELECT 1 FROM unnest(attoptions) AS o WHERE o NOT LIKE %(internal)s)))
                 AS "has settings or grants on single columns",
               EXISTS (SELECT 1 FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indexrelid
                 WHERE i.indrelid = c.oid AND COALESCE(a.attstattarget, -1) <> -1) AS "has settings on index columns",
               NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = c.oid AND contype = 'p')
                 AS "has no primary key",
               EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = c.oid
                 AND (condeferrable OR NOT convalidated OR contype NOT IN ('p', 'u', 'c')))
                 OR EXISTS (SELECT 1 FROM pg_constraint WHERE confrelid = c.oid) AS "has a foreign key or unusual constraint",
               EXISTS (SELECT 1 FROM pg_index WHERE indrelid = c.oid
                 AND NOT (indisvalid AND indisready AND indislive)) AS "has an unfinished index",
               EXISTS (SELECT 1 FROM pg_index WHERE indrelid = c.oid AND (indisclustered OR indisreplident))
                 OR c.relreplident <> 'd' OR EXISTS (SELECT 1 FROM pg_publication_rel WHERE prrelid = c.oid)
                 OR EXISTS (SELECT 1 FROM pg_publication WHERE puballtables) AS "is set up for clustering or replication",
               EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid = c.oid AND NOT tgisinternal AND tgenabled <> 'O')
                 AS "has a trigger that is switched off",
               EXISTS (SELECT 1 FROM aclexplode(c.relacl) AS g WHERE g.grantor <> c.relowner
                 OR (g.grantee <> c.relowner AND g.privilege_type IN ('INSERT', 'UPDATE', 'DELETE', 'TRUNCATE')))
                 AS "has write grants to other roles or grants made by them",
               c.relrowsecurity OR c.relforcerowsecurity OR EXISTS (SELECT 1 FROM pg_policy WHERE polrelid = c.oid)
                 AS "has row security",
               EXISTS (SELECT 1 FROM pg_rewrite WHERE ev_class = c.oid)
                 OR EXISTS (SELECT 1 FROM pg_depend WHERE refclassid = 'pg_class'::regclass
                   AND refobjid = c.oid AND classid IN ('pg_rewrite'::regclass, 'pg_proc'::regclass))
                 OR EXISTS (SELECT 1 FROM pg_statistic_ext WHERE stxrelid = c.oid)
                 AS "is used by a view, rule, function or extended statistics"
        FROM pg_class c WHERE c.oid = to_regclass(%(table)s)""", {"table": table, "retired": list(_RETIRED), "internal": INTERNAL_OPTION})
    reasons = [reason for reason, found in cur.fetchone().items() if found]
    return "it " + " and ".join(reasons) if reasons else None


# ─── The definition of a table ───────────────────────────────────────────────


def definition(cur: Any, table: str) -> dict[str, Any]:
    """Everything about a table that its replacement must have, as plain data.

    Two tables of the same name with equal definitions are interchangeable.
    """
    parameters = {"table": table, "mirror": table + MIRROR, "internal": INTERNAL_OPTION}

    def rows(sql: str) -> list[dict[str, Any]]:
        cur.execute(sql, parameters)
        return [dict(row) for row in cur.fetchall()]

    return {
        "table": rows("""
            SELECT c.reloptions, t.reloptions AS toast_options, c.relpersistence::text AS persistence,
                   c.relreplident::text AS replica_identity, c.relrowsecurity AS row_security,
                   pg_get_userbyid(c.relowner)::text AS owner, obj_description(c.oid, 'pg_class') AS comment,
                   (SELECT amname::text FROM pg_am WHERE oid = c.relam) AS method, c.reltablespace::bigint AS tablespace
            FROM pg_class c LEFT JOIN pg_class t ON t.oid = c.reltoastrelid WHERE c.oid = to_regclass(%(table)s)"""),
        "columns": rows("""
            SELECT a.attname::text AS name, format_type(a.atttypid, a.atttypmod) AS type, a.attnotnull AS required,
                   pg_get_expr(d.adbin, d.adrelid) AS default, a.attgenerated::text AS generated,
                   a.attidentity::text AS identity, a.attstorage::text AS storage, a.attcompression::text AS compression,
                   a.attcollation::regcollation::text AS collation, a.attstattarget AS statistics,
                   ARRAY(SELECT o FROM unnest(a.attoptions) AS o WHERE o NOT LIKE %(internal)s) AS options,
                   a.attacl::text AS grants, col_description(a.attrelid, a.attnum) AS comment,
                   pg_get_serial_sequence(quote_ident(c.relname), a.attname) AS sequence
            FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
            LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
            WHERE a.attrelid = to_regclass(%(table)s) AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum"""),
        "indexes": rows("""
            SELECT c.relname::text AS name, pg_get_indexdef(i.indexrelid) AS sql, i.indisprimary AS primary,
                   i.indisvalid AND i.indisready AND i.indislive AS valid, i.indisclustered AS clustered,
                   i.indisreplident AS replica_identity, c.reltablespace::bigint AS tablespace,
                   ARRAY(SELECT attstattarget FROM pg_attribute WHERE attrelid = c.oid ORDER BY attnum) AS statistics,
                   obj_description(c.oid, 'pg_class') AS comment
            FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
            WHERE i.indrelid = to_regclass(%(table)s) ORDER BY 1"""),
        "constraints": rows("""
            SELECT conname::text AS name, contype::text AS type, pg_get_constraintdef(oid) AS sql, convalidated AS valid,
                   obj_description(oid, 'pg_constraint') AS comment
            FROM pg_constraint WHERE conrelid = to_regclass(%(table)s) ORDER BY 1"""),
        "triggers": rows("""
            SELECT tgname::text AS name, pg_get_triggerdef(oid) AS sql, tgenabled::text AS enabled,
                   obj_description(oid, 'pg_trigger') AS comment
            FROM pg_trigger WHERE tgrelid = to_regclass(%(table)s) AND NOT tgisinternal
              AND tgname <> %(mirror)s ORDER BY 1"""),
        "grants": rows("""
            SELECT g.grantee::bigint AS grantee, g.privilege_type AS privilege, g.is_grantable AS grantable
            FROM pg_class c, aclexplode(COALESCE(c.relacl, acldefault('r', c.relowner))) g
            WHERE c.oid = to_regclass(%(table)s) ORDER BY 1, 2, 3"""),
    }


# ─── Leftovers ───────────────────────────────────────────────────────────────


def _leftovers(cur: Any) -> list[str]:
    """Tables with any part of a rebuild still in the database."""
    cur.execute("SELECT t AS name FROM unnest(%s::text[]) AS t WHERE to_regclass(t || %s) IS NOT NULL "
                "OR to_regclass(t || %s) IS NOT NULL OR to_regproc(t || %s) IS NOT NULL",
                (list(TABLES), SHADOW, DELETED, MIRROR))
    return [row["name"] for row in cur.fetchall()]


def _remove(cur: Any, wanted: str, rebuild: _Rebuild | None = None, *, attempts: int = 5) -> bool:
    """Drop a rebuild's trigger, then its tables; False when one of them is busy.

    Never the shadow first: a trigger without it would fail every write. And not
    together: an autovacuum of the shadow would hold up every writer of the table,
    and so would a slow disk, because a commit that deletes files waits for it.
    The first commit does not. A crash can undo it, but then the shadow is still
    there too, as the second is only durable together with the first.
    """
    for attempt in range(attempts):
        if attempt:
            time.sleep(0.5)
        try:
            with rebuild._timed() if rebuild else nullcontext(), _transaction(cur):
                cur.execute("SELECT 1 FROM pg_trigger WHERE tgrelid = to_regclass(%s) AND tgname = %s",
                            (wanted, wanted + MIRROR))
                if cur.fetchone():
                    cur.execute("SET LOCAL synchronous_commit = off")
                    cur.execute(f"SET LOCAL statement_timeout = {int(LOCK_BUDGET * 1000)}")
                    if rebuild:
                        rebuild.lock_requested = time.monotonic()
                    cur.execute(f"DROP TRIGGER {wanted}{MIRROR} ON {wanted}")
            with _transaction(cur):
                for table in TABLES:
                    if table != wanted:
                        continue
                    cur.execute(f"DROP TABLE IF EXISTS {table}{SHADOW}, {table}{DELETED}")
                    cur.execute(f"DROP FUNCTION IF EXISTS {table}{MIRROR}()")
            logger.info("Removed the unfinished rebuild of %s; the table itself is unchanged", wanted)
            return True
        except (psycopg2.errors.LockNotAvailable, psycopg2.errors.DeadlockDetected,
                psycopg2.errors.QueryCanceled, _Busy):
            continue  # cancelled: meant for the statement before, but it came late
        except psycopg2.Error:
            logger.warning("Could not remove the unfinished rebuild of %s; the next start or "
                           "maintenance pass tries again", wanted, exc_info=True)
            return False
    logger.info("The unfinished rebuild of %s stays until the table is less busy", wanted)
    return False


@contextmanager
def _transaction(cur: Any) -> Iterator[None]:
    """A short DDL transaction. It holds startup's schema lock, and only it does."""
    from app.db.session_recall import _try_schema_lock

    cur.execute("BEGIN")
    try:
        cur.execute(f"SET LOCAL lock_timeout = '{LOCK_LIMIT}'")
        cur.execute("SET LOCAL statement_timeout = '30s'")
        if not _try_schema_lock(cur):
            raise _Busy
        yield
        cur.execute("COMMIT")
    except BaseException:
        _roll_back(cur)
        raise


def _roll_back(cur: Any) -> None:
    """After any error: a failed transaction left open would refuse the clean-up too."""
    try:
        if not cur.connection.closed:
            cur.execute("ROLLBACK")
    except psycopg2.Error:
        logger.debug("The connection is gone, and its transaction with it", exc_info=True)


# ─── One rebuild ─────────────────────────────────────────────────────────────


class _Rebuild:
    """One table's rebuild on the connection that holds the rebuild lock."""

    def __init__(self, cur: Any, table: str, live: int, stop: threading.Event | None) -> None:
        self.cur, self.table, self.live, self.stop = cur, table, live, stop
        self.shadow, self.deleted = table + SHADOW, table + DELETED
        self.before = _total_bytes(cur, table)
        self.definition = definition(cur, table)
        self.identity: dict[str, Any] | None = None
        # What is still to be written, for the disk check.
        self.to_copy, self.to_build = live, _index_sizes(cur, table)
        self.checked = time.monotonic()
        cur.execute("SELECT quote_ident(current_schema()) AS name")
        self.schema = cur.fetchone()["name"]
        self.columns = _columns(cur, table)
        # In index order, with their types for the values a batch ended at.
        cur.execute("SELECT quote_ident(a.attname) AS name, format_type(a.atttypid, a.atttypmod) AS type "
                    "FROM pg_index i CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(attnum, at) "
                    "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum "
                    "WHERE i.indrelid = to_regclass(%s) AND i.indisprimary ORDER BY k.at", (table,))
        keys = cur.fetchall()
        self.keys = [row["name"] for row in keys]
        self.key = f"({', '.join(self.keys)})"
        self.key_values = f"({', '.join('%s::' + row['type'] for row in keys)})"
        # Temporary index names: a name is unique in the schema until the swap.
        self.indexes = [(f"{self.shadow}_i{n}", index) for n, index in enumerate(self.definition["indexes"])
                        if not index["primary"]]
        self.rows = 0
        self.longest_lock = 0.0
        self.lock_requested: float | None = None

    def run(self) -> dict[str, Any]:
        started = time.monotonic()
        result: dict[str, Any] = {"table": self.table, "bytes_before": self.before, "bytes_returned": 0}
        swapped = False
        before = _interrupted(_state(self.cur), self.table)
        rest, interrupted = REST_FAILED, before
        # Until it ends in any other way, it counts as interrupted: a crash writes nothing.
        rest_interrupted = REST_INTERRUPTED[min(before, len(REST_INTERRUPTED) - 1)]
        _record(self.cur, self.table, "started", rest_interrupted, before + 1)
        logger.info("Rebuilding %s to return free space to the disk: %d bytes now, about %d of rows",
                    self.table, self.before, self.live)
        try:
            with self._cancelled_on_stop():
                self._rebuild()
            swapped = True
            after = _total_bytes(self.cur, self.table)
            result.update(result="rebuilt", bytes_after=after, bytes_returned=self.before - after)
            rest = REST_DONE if _worth_it(self.before - after, self.before) else REST_WRONG
            interrupted = 0
        except _Refused as exc:
            result.update(result="kept the original", reason=str(exc))
            logger.log(logging.ERROR if isinstance(exc, _Different) else logging.WARNING,
                       "Rebuild of %s ended, the original table stays in use: %s", self.table, exc)
        except (_Stopped, psycopg2.Error) as exc:
            if self._stopping() or isinstance(exc, _Stopped):
                result["result"], rest, interrupted = "stopped", rest_interrupted, before + 1
            else:
                result.update(result="failed", reason=type(exc).__name__)
                logger.error("Rebuild of %s failed, the original table stays in use", self.table, exc_info=True)
        except Exception as exc:
            result.update(result="failed", reason=type(exc).__name__)
            logger.error("Rebuild of %s failed, the original table stays in use", self.table, exc_info=True)
        if not swapped:
            _remove(self.cur, self.table, self)  # what stays is removed later, the outcome is known now
        result.update(rows=self.rows, seconds=round(time.monotonic() - started, 1),
                      longest_lock_ms=round(self.longest_lock * 1000))
        try:
            # A lost connection during the last commit leaves the outcome to the
            # database: either the finished swap or the untouched original.
            _record(self.cur, self.table, result["result"], rest, interrupted)
        except psycopg2.Error:
            logger.warning("Rebuild of %s: the connection is gone; the next start cleans up", self.table)
        logger.info("Table rebuild finished: %s", result)
        return result

    def _rebuild(self) -> None:
        self._with_lock(self._create)
        _reached("created")
        self._copy()
        self.to_copy = 0
        _reached("copied")
        # Once these have ended, every running transaction sees all copied rows,
        # so each further delete finds its row in the shadow too.
        self._wait_for(self._open_transactions())
        _reached("waited")
        self._apply_deletes()
        opened = self._open_transactions()
        _reached("deletes applied")
        self._build_indexes()
        _reached("indexed")
        self._check()
        self._calm()
        self._online(f"VACUUM (ANALYZE, TRUNCATE FALSE, PARALLEL 0) {self.shadow}")
        _reached("vacuumed")
        self._compare()
        _reached("compared")
        # Someone who still reads with a snapshot from before the last copied row
        # would miss that row in the new table.
        self._wait_for(opened)
        self._finish()
        _reached("swapped")

    def _finish(self) -> None:
        for _ in range(SWAP_ATTEMPTS):
            if self._logged() > FINAL_DELETES:
                self._apply_deletes()
            try:
                return self._with_lock(self._swap)
            except _Backlog:
                self._apply_deletes()
        raise _Refused("rows were deleted faster than the last step could check them")

    # ── Waiting ──

    def _stopping(self) -> bool:
        return self.stop is not None and self.stop.is_set()

    @contextmanager
    def _cancelled_on_stop(self) -> Iterator[None]:
        """End a long index build or vacuum as soon as the worker shuts down."""
        if self.stop is None:
            yield
            return
        done = threading.Event()

        def watch() -> None:
            while not done.wait(0.5):
                if self.stop.is_set():
                    try:
                        self.cur.connection.cancel()
                    except psycopg2.Error:
                        return

        watcher = threading.Thread(target=watch, name="table-rebuild-stop", daemon=True)
        watcher.start()
        try:
            yield
        finally:
            done.set()
            watcher.join()

    def _pause(self, seconds: float) -> None:
        """Rest, longer while turns wait for the database, but never for good."""
        rested = time.monotonic() + seconds
        patience = time.monotonic() + PRESSURE_PATIENCE
        while True:
            now = time.monotonic()
            # Not past the next look at the disk, which the mirror keeps filling.
            nap = max(0.0, min(rested, self.checked + SPACE_CHECK_SECONDS) - now)
            self.stop.wait(nap) if self.stop is not None else time.sleep(nap)
            if self._stopping():
                raise _Stopped
            # Never inside a transaction, so this sees what others did meanwhile.
            if time.monotonic() - self.checked >= SPACE_CHECK_SECONDS:
                self._check()
            if time.monotonic() < rested:
                continue
            if not _under_pressure() or time.monotonic() >= patience:
                return
            rested = time.monotonic() + 0.5

    def _check(self) -> None:
        """End the rebuild when what is left of it no longer fits or no longer makes sense."""
        self.checked = time.monotonic()
        problem = _space_problem(self.cur, _still_to_write(self.to_copy, self.to_build.values()))
        if problem:
            raise _Refused(problem)
        self._check_unchanged()

    def _open_transactions(self) -> set[str]:
        """Every transaction other clients of this database have open now."""
        self.cur.execute("SELECT l.virtualtransaction AS id FROM pg_locks l JOIN pg_stat_activity a USING (pid) "
                         "WHERE l.locktype = 'virtualxid' AND l.granted AND l.pid <> pg_backend_pid() "
                         "AND a.usesysid IS NOT NULL AND a.datname = current_database()")
        return {row["id"] for row in self.cur.fetchall()}

    def _wait_for(self, transactions: set[str]) -> None:
        deadline = time.monotonic() + LOCK_PATIENCE
        # In this order: a transaction being prepared is listed there before it
        # is gone from the open ones.
        while transactions & self._open_transactions() or _prepared(self.cur):
            if time.monotonic() >= deadline:
                raise _Refused("a transaction from before the copy is still open")
            self._pause(0.2)

    def _with_lock(self, step: Callable[[], None]) -> None:
        """Run a step that locks the table, when nobody would wait long for it."""
        started, slow = time.monotonic(), 0
        while True:
            if self._stopping():
                raise _Stopped
            spare = time.monotonic() - started < AUTOVACUUM_PATIENCE
            # The flush takes what the log holds so far off the step's own commit,
            # which nothing can cut short, and tells whether the disk is quick now.
            if not _prepared(self.cur) and self._flush() < CALM_SECONDS and not history_indexing.long_lock(
                    self.cur, self.table, autovacuum=spare):
                cur = self.cur
                try:
                    try:
                        with self._timed(), _transaction(cur):
                            step()
                    finally:
                        self.cur = cur
                    return
                except (psycopg2.errors.LockNotAvailable, psycopg2.errors.DeadlockDetected, _Busy):
                    pass
                except psycopg2.errors.QueryCanceled:
                    # Too slow while others wait. Trying for long would stall them again and again.
                    slow += 1
                    if self._stopping() or slow >= 3:
                        raise
                    self._pause(30.0)
            if time.monotonic() - started >= LOCK_PATIENCE:
                raise _Refused("the table was too busy for a short lock")
            self._pause(1.0)

    @contextmanager
    def _timed(self) -> Iterator[None]:
        self.lock_requested = None
        try:
            yield
        finally:
            if self.lock_requested is not None:
                self.longest_lock = max(self.longest_lock, time.monotonic() - self.lock_requested)

    def _lock(self, mode: str) -> None:
        # An autovacuum of these two must end before writers wait for us, not while
        # they do. This mode keeps the next one out and does not stop the mirror.
        self.cur.execute(f"LOCK TABLE {self.shadow}, {self.deleted} IN SHARE UPDATE EXCLUSIVE MODE")
        self.lock_requested = time.monotonic()
        self.cur = _Budgeted(self.cur, self.lock_requested + LOCK_BUDGET)  # until the end of the step
        self.cur.execute(f"LOCK TABLE {self.table} IN {mode} MODE")

    # ── Steps ──

    def _create(self) -> None:
        cur, table, shadow = self.cur, self.table, self.shadow
        self.identity = None  # from an attempt that was rolled back
        cur.execute(f"CREATE TABLE {shadow} (LIKE {table} INCLUDING DEFAULTS INCLUDING CONSTRAINTS "
                    "INCLUDING STORAGE INCLUDING COMPRESSION INCLUDING COMMENTS)")
        about = self.definition["table"][0]
        for prefix, options in (("", about["reloptions"]), ("toast.", about["toast_options"])):
            for option in options or ():
                name, _, value = option.partition("=")
                cur.execute(f"ALTER TABLE {shadow} SET ({prefix}{name} = %s)", (value,))
        primary = next(c for c in self.definition["constraints"] if c["type"] == "p")
        cur.execute(f"ALTER TABLE {shadow} ADD CONSTRAINT {shadow}_pkey {primary['sql']}")
        cur.execute(f"CREATE TABLE {self.deleted} AS SELECT {', '.join(self.keys)} FROM {table} WITH NO DATA")
        others = [name for name in self.columns if name not in self.keys]
        on_conflict = ("UPDATE SET " + ", ".join(f"{name} = EXCLUDED.{name}" for name in others)
                       if others else "NOTHING")
        old = ", ".join(f"OLD.{name}" for name in self.keys)
        new = ", ".join(f"NEW.{name}" for name in self.keys)
        # Qualified names: a writer's search_path may lack the schema. No
        # exception block: it would cost every row a subtransaction.
        cur.execute(f"""
            CREATE FUNCTION {table}{MIRROR}() RETURNS trigger LANGUAGE plpgsql AS $fn$
            BEGIN
                IF TG_OP = 'DELETE' OR (TG_OP = 'UPDATE' AND ROW({old}) IS DISTINCT FROM ROW({new})) THEN
                    DELETE FROM {self.schema}.{shadow} WHERE {self.key} = ({old});
                    INSERT INTO {self.schema}.{self.deleted} VALUES ({old});
                END IF;
                IF TG_OP <> 'DELETE' THEN
                    INSERT INTO {self.schema}.{shadow} ({', '.join(self.columns)})
                    VALUES ({', '.join('NEW.' + name for name in self.columns)})
                    ON CONFLICT {self.key} DO {on_conflict};
                END IF;
                RETURN NULL;
            END
            $fn$""")
        # Waits for open writers, so the trigger sees every write the copy cannot.
        # Not earlier: new files can take a slow disk a while.
        self._lock("SHARE ROW EXCLUSIVE")
        cur = self.cur
        self._check_unchanged()
        cur.execute(f"CREATE TRIGGER {table}{MIRROR} AFTER INSERT OR UPDATE OR DELETE ON {table} "
                    f"FOR EACH ROW EXECUTE FUNCTION {table}{MIRROR}()")
        # Also for a session that turned ordinary triggers off for itself, as a restore does.
        cur.execute(f"ALTER TABLE {table} ENABLE ALWAYS TRIGGER {table}{MIRROR}")
        # Still under the lock: nobody can truncate between this and the trigger.
        self.identity = self._identity()

    def _identity(self) -> dict[str, Any]:
        """Changes with everything that alters rows without firing the row trigger.

        TRUNCATE, VACUUM FULL, CLUSTER and a rewriting ALTER TABLE give the table
        new files. Switching the trigger off, even for a moment, or replacing it
        writes its catalog row again.
        """
        self.cur.execute("SELECT c.oid::bigint AS relation, pg_relation_filenode(c.oid)::bigint AS files, "
                         "t.oid::bigint AS trigger, t.xmin::text AS trigger_written FROM pg_class c "
                         "LEFT JOIN pg_trigger t ON t.tgrelid = c.oid AND t.tgname = %s "
                         "WHERE c.oid = to_regclass(%s)", (self.table + MIRROR, self.table))
        return dict(self.cur.fetchone() or {})

    # Both walks go down the key. New rows of a chat or a log always get a higher key
    # than its old ones, so they land where the walk has been. Upwards, one busy chat
    # in the middle of the table could fill the next range as fast as one is done.

    def _batch_end(self, above: list[Any] | None, rows: int, size_limit: int) -> tuple[list[Any], int, bool] | None:
        """(lowest key, bytes, whether a limit was reached) of the next rows below ``above``; None at the end."""
        size = " + ".join(f"COALESCE(pg_column_size({name}), 0)" for name in self.columns)
        names, down = ", ".join(self.keys), ", ".join(f"{name} DESC" for name in self.keys)
        where, values = self._range(None, above)
        self.cur.execute(
            f"SELECT {', '.join(f'{name} AS k{n}' for n, name in enumerate(self.keys))}, total, number FROM ("
            f"SELECT {names}, size, SUM(size) OVER (ORDER BY {down} ROWS UNBOUNDED PRECEDING) AS total, "
            f"ROW_NUMBER() OVER (ORDER BY {down}) AS number FROM ("
            f"SELECT {names}, {size} AS size FROM {self.table} WHERE {where} ORDER BY {down} LIMIT %s) r) w "
            f"WHERE total - size < %s ORDER BY number DESC LIMIT 1",
            [*values, rows, size_limit])
        row = self.cur.fetchone()
        return row and ([row[f"k{n}"] for n in range(len(self.keys))], int(row["total"]),
                        row["number"] >= rows or row["total"] >= size_limit)

    def _range(self, lowest: list[Any] | None, above: list[Any] | None) -> tuple[str, list[Any]]:
        """Keys from ``lowest`` to just below ``above``; None leaves that end open."""
        tests, values = ["TRUE"], []
        for operator, key in ((">=", lowest), ("<", above)):
            if key is not None:
                tests.append(f"{self.key} {operator} {self.key_values}")
                values += key
        return " AND ".join(tests), values

    def _copy(self) -> None:
        cur = self.cur
        columns = ", ".join(self.columns)
        above: list[Any] | None = None
        rows, failures = BATCH_ROWS, 0
        while True:
            started = time.monotonic()
            cur.execute("BEGIN")
            try:
                cur.execute(f"SET LOCAL lock_timeout = '{BATCH_LOCK_LIMIT}'")
                # One row is as small as a batch gets, so it may take its time.
                cur.execute(f"SET LOCAL statement_timeout = '{BATCH_LIMIT if rows > 1 else '5min'}'")
                # Do not hold the new rows while the disk catches up; see _flush.
                cur.execute("SET LOCAL synchronous_commit = off")
                end = self._batch_end(above, rows, BATCH_BYTES)
                if end is None:
                    cur.execute("ROLLBACK")
                    return
                where, values = self._range(end[0], above)
                # Upwards within the batch, so that a chat is stored in reading order.
                cur.execute(f"INSERT INTO {self.shadow} ({columns}) SELECT {columns} FROM {self.table} "
                            f"WHERE {where} ORDER BY {', '.join(self.keys)} ON CONFLICT {self.key} DO NOTHING", values)
                copied = cur.rowcount
                self._batch_ready()
                cur.execute("COMMIT")
            except (psycopg2.errors.LockNotAvailable, psycopg2.errors.QueryCanceled,
                    psycopg2.errors.DeadlockDetected):
                # A writer holds one of these rows, or the batch took too long.
                _roll_back(cur)
                failures += 1
                if self._stopping():
                    raise _Stopped from None
                if failures >= BATCH_FAILURES:
                    raise
                rows = max(1, rows // 2)
                self._pause(0.1)
                continue
            except BaseException:
                _roll_back(cur)
                raise
            held = time.monotonic() - started
            flushed = self._flush()
            failures = 0
            above = end[0]
            self.rows += copied
            self.to_copy = max(0, self.to_copy - end[1])
            took = time.monotonic() - started
            # By the time its rows were held, not by the flush: a disk that needs
            # 100 ms for any flush would otherwise end up with one row per batch.
            rows = min(BATCH_ROWS, max(1, int(rows * min(2.0, BATCH_TARGET_SECONDS / max(held, 0.001)))))
            _reached("batch")
            self._pause(max(min(took, 5.0), self._rest(flushed)))

    def _flush(self) -> float:
        """Wait for the disk to take the batch, and return how long that took. Otherwise
        the next commit of a turn would have to write it."""
        started = time.monotonic()
        # Only a commit that wrote something waits. This message is for nobody.
        self.cur.execute("SELECT pg_logical_emit_message(true, 'table_rebuild', '')")
        return time.monotonic() - started

    @staticmethod
    def _rest(flushed: float) -> float:
        return min(FLUSH_REST * flushed, LONGEST_REST)

    def _calm(self) -> None:
        """Wait until the disk keeps up again, but not for good."""
        deadline = time.monotonic() + CALM_PATIENCE
        while (flushed := self._flush()) > CALM_SECONDS and time.monotonic() < deadline:
            self._pause(self._rest(flushed))

    def _batch_ready(self) -> None:
        """A copied batch is about to commit; tests delete one of its rows here."""

    def _check_unchanged(self) -> None:
        """An index or column added, removed or half built since the start ends this
        rebuild, and so does a write the trigger cannot see. The swap checks it
        again under its lock; earlier saves the work."""
        if definition(self.cur, self.table) != self.definition:
            raise _Refused("its definition changed during the rebuild")
        if self.identity is not None and self._identity() != self.identity:
            raise _Refused("it was truncated, rewritten or cut off from its copy during the rebuild")

    def _logged(self) -> int:
        self.cur.execute(f"SELECT COUNT(*) AS n FROM {self.deleted}")
        return int(self.cur.fetchone()["n"])

    def _brought_back_sql(self, pages: str = "TRUE") -> str:
        """Logged keys the copy has and the original does not.

        ``LIMIT`` keeps each lookup a lookup: PostgreSQL has no statistics for the
        log and would otherwise join it by reading one of the tables in full.
        """
        def held_by(relation: str) -> str:
            same = " AND ".join(f"x.{name} = d.{name}" for name in self.keys)
            return f"(SELECT 1 FROM {relation} x WHERE {same} LIMIT 1)"
        return (f"SELECT DISTINCT {', '.join(f'd.{name} AS k{n}' for n, name in enumerate(self.keys))} "
                f"FROM {self.deleted} d WHERE {pages} AND {held_by(self.shadow)} IS NOT NULL "
                f"AND {held_by(self.table)} IS NULL")

    def _brought_back(self, first_page: int | None = None) -> list[list[Any]]:
        """From ``LOG_PAGES`` pages of the log, or from all of it."""
        pages = "TRUE" if first_page is None else (
            f"d.ctid >= '({first_page},0)'::tid AND d.ctid < '({first_page + LOG_PAGES},0)'::tid")
        self.cur.execute(self._brought_back_sql(pages))
        return [[row[f"k{n}"] for n in range(len(self.keys))] for row in self.cur.fetchall()]

    def _remove_from_shadow(self, keys: list[list[Any]]) -> int:
        """How many of the keys were dealt with in ``DELETE_SECONDS``, at least one.

        Needs a lock that holds off writers: one may be inserting the same key again.
        """
        until = time.monotonic() + DELETE_SECONDS
        for done, key in enumerate(keys):
            if done and time.monotonic() >= until:
                return done
            self.cur.execute(f"DELETE FROM {self.shadow} WHERE {self.key} = {self.key_values} AND NOT EXISTS "
                             f"(SELECT 1 FROM {self.table} WHERE {self.key} = {self.key_values})", [*key, *key])
        return len(keys)

    def _apply_deletes(self) -> None:
        """Remove rows the copy brought back after their delete, and empty the log.

        Only call this once every transaction from the time of the copy has
        ended. A delete that began later saw every copied row and took it out of
        the shadow itself, so the keys to remove are all in the log already, and
        nothing logged from now on, before or after it is emptied, can matter.
        So the search needs no lock, and the removal can be cut into short steps.
        """
        self.cur.execute("SELECT pg_relation_size(to_regclass(%s)) / current_setting('block_size')::int AS pages",
                         (self.deleted,))
        for page in range(0, int(self.cur.fetchone()["pages"]), LOG_PAGES):
            found = self._brought_back(page)
            while found:
                done = 0

                def remove(keys: list[list[Any]] = found) -> None:
                    nonlocal done
                    self._lock("SHARE")
                    done = self._remove_from_shadow(keys)

                self._with_lock(remove)
                _reached("some deletes applied")
                found = found[done:]
                self._pause(DELETE_SECONDS)

        def empty() -> None:
            self._lock("SHARE")
            for table in TABLES:
                if table == self.table:
                    self.cur.execute(f"TRUNCATE TABLE {table}{DELETED}")

        self._with_lock(empty)

    def _online(self, statement: str) -> None:
        """A statement that blocks nobody but may wait for everybody."""
        cur = self.cur
        if self._stopping():
            raise _Stopped
        cur.execute("SET lock_timeout = 0")
        cur.execute("SET statement_timeout = 0")
        try:
            with self._watched():
                cur.execute(statement)
        finally:
            if not cur.connection.closed:
                cur.execute("SET lock_timeout = '2s'")
                cur.execute("SET statement_timeout = '5min'")

    @contextmanager
    def _watched(self) -> Iterator[None]:
        """End the statement when the disk runs full or a prepared transaction appears.

        It has no time limit, and a full disk would stop every write of the app.
        The watcher borrows a connection of the pool for each look.
        """
        done, cancelling, problems = threading.Event(), threading.Lock(), []

        def watch() -> None:
            while not done.wait(WATCH_SECONDS):
                try:
                    with base.get_db() as conn:
                        problem = _space_problem(conn.cursor(), 0) or _prepared(conn.cursor())
                    with cancelling:
                        if problem and not done.is_set():
                            problems.append(problem)
                            self.cur.connection.cancel()
                            return
                except Exception:  # noqa: BLE001 - e.g. no free connection; look again
                    logger.debug("Could not look at the disk during a long step", exc_info=True)

        threading.Thread(target=watch, name="table-rebuild-disk", daemon=True).start()
        try:
            yield
        except psycopg2.errors.QueryCanceled:
            if not problems:
                raise
        finally:
            with cancelling:
                done.set()
        if problems:
            raise _Refused(problems[0])

    def _build_indexes(self) -> None:
        for name, index in self.indexes:
            self._check()
            self._calm()
            sql = self._index_sql(name, index)
            for attempt in range(5):
                try:
                    self._online(sql)
                    break
                except psycopg2.errors.DeadlockDetected:
                    # Two concurrent builds wait for each other's snapshot.
                    if attempt == 4:
                        raise
                    self._online(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
                    self._pause(1.0)
            del self.to_build[index["name"]]
            _reached("index built")

    def _index_sql(self, name: str, index: dict[str, Any]) -> str:
        """The original's own definition, for the shadow and under another name."""
        self.cur.execute("SELECT quote_ident(%s) AS name", (index["name"],))
        head = f"INDEX {self.cur.fetchone()['name']} ON {self.schema}.{self.table} USING "
        before, found, rest = index["sql"].partition(head)
        if not found:
            raise _Refused(f"index {index['name']} has a definition this code does not know")
        return f"{before}INDEX CONCURRENTLY {name} ON {self.schema}.{self.shadow} USING {rest}"

    def _compare(self) -> None:
        """Every column of every row, one key range after the other.

        The mirror runs inside each writer's transaction, so both tables are equal
        in any snapshot, and one statement reads both in one. The ranges leave no
        key out. A row that changes its key between two of them, or any other write
        after its range was read, is the mirror's work, as it is until the swap.
        No transaction stays open over a pause: that would keep PostgreSQL from
        removing old rows anywhere in the database.
        """
        cur = self.cur
        columns = ", ".join(self.columns)
        same_key = " AND ".join(f"s.{name} = t.{name}" for name in self.keys)
        above: list[Any] | None = None  # the first range has no upper end
        while True:
            started = time.monotonic()
            end = self._batch_end(above, VERIFY_ROWS, VERIFY_BYTES)
            # The first range that is not full is the final one and has no lower end.
            lowest = end[0] if end and end[2] else None
            where, values = self._range(lowest, above)
            # *<> compares the stored bytes; = would call 1.0 and 1.00 equal.
            cur.execute(f"SELECT COUNT(*) AS n FROM (SELECT {columns} FROM {self.table} WHERE {where}) s "
                        f"FULL JOIN (SELECT {columns} FROM {self.shadow} WHERE {where}) t ON {same_key} "
                        f"WHERE s.{self.keys[0]} IS NULL OR t.{self.keys[0]} IS NULL OR s *<> t",
                        values + values)
            different = int(cur.fetchone()["n"])
            if different:
                self._check_unchanged()  # truncated, for example: not the copy's fault
                raise _Different(f"the copy differs from the original in {different} rows")
            if lowest is None:
                return
            above = lowest
            _reached("range compared")
            self._pause(min(time.monotonic() - started, 1.0) / 2)

    def _swap(self) -> None:
        self._lock("ACCESS EXCLUSIVE")
        cur = self.cur
        self._check_unchanged()
        if self._logged() > FINAL_DELETES:
            raise _Backlog
        found = self._brought_back()
        if self._remove_from_shadow(found) < len(found):
            raise _Backlog
        # The app's own names only become free with the original gone, and the
        # original only goes if everything after it in this transaction works.
        for name, column in zip(self.columns, self.definition["columns"]):
            if column["sequence"]:
                cur.execute(f"ALTER SEQUENCE {column['sequence']} OWNED BY {self.shadow}.{name}")
        for table in TABLES:
            if table != self.table:
                continue
            shadow = f"{table}{SHADOW}"
            cur.execute(f"DROP TABLE {table}")
            cur.execute(f"DROP TABLE {table}{DELETED}")
            cur.execute(f"DROP FUNCTION {table}{MIRROR}()")
            cur.execute(f"ALTER TABLE {shadow} RENAME TO {table}")
        self._restore_names()
        if definition(cur, self.table) != self.definition:
            raise _Different("the rebuilt table's definition differs from the original's")

    def _restore_names(self) -> None:
        cur, table = self.cur, self.table
        names = {index["name"]: name for name, index in self.indexes}

        def quoted(name: str) -> str:
            return psycopg2.extensions.quote_ident(name, cur.connection)

        for constraint in self.definition["constraints"]:
            name = quoted(constraint["name"])
            if constraint["type"] == "p":
                cur.execute(f"ALTER TABLE {table} RENAME CONSTRAINT {self.shadow}_pkey TO {name}")
            elif constraint["type"] == "u":
                cur.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} UNIQUE USING INDEX "
                            f"{names.pop(constraint['name'])}")
        for original, name in names.items():
            cur.execute(f"ALTER INDEX {name} RENAME TO {quoted(original)}")
        for trigger in self.definition["triggers"]:
            cur.execute(trigger["sql"])
        for grant in self.definition["grants"]:
            to = "PUBLIC"
            if grant["grantee"]:
                cur.execute("SELECT pg_get_userbyid(%s) AS name", (grant["grantee"],))
                to = quoted(cur.fetchone()["name"])
            cur.execute(f"GRANT {grant['privilege']} ON {table} TO {to}"
                        + (" WITH GRANT OPTION" if grant["grantable"] else ""))
        comments = [("TABLE", None, self.definition["table"][0])]
        for kind, part in (("INDEX", "indexes"), ("CONSTRAINT", "constraints"), ("TRIGGER", "triggers")):
            comments += [(kind, item["name"], item) for item in self.definition[part]]
        for kind, name, item in comments:
            if item["comment"] is not None:
                target = table if name is None else quoted(name) + ("" if kind == "INDEX" else f" ON {table}")
                cur.execute(f"COMMENT ON {kind} {target} IS %s", (item["comment"],))


def _under_pressure() -> bool:
    """Whether turns wait for a connection or for the event log right now."""
    pool = base.pressure_stats() or {}
    events = base.event_pressure_stats()
    return bool(pool.get("waiting") or events["waiting"] or events["oldest_live_write_seconds"] > 1)

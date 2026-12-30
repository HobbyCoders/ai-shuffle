"""Retire the superseded transcript search copies online, only after projection backfill.

First the legacy GINs, then the generated ``recall_text`` columns only they made
usable: a second copy of every message, still written with each row. Dropping a
column needs ACCESS EXCLUSIVE, but only changes the catalog, so each table gets
one short statement that gives up quickly and is tried again on a later pass.
The space comes back when ``app.db.table_rebuild`` rewrites the table. No
source-table rewrite or startup DDL belongs here.
"""
from __future__ import annotations

import logging
import time
from typing import Any

import psycopg2
import psycopg2.errors

from app.db import history_indexing, session_recall
from app.db.base import get_db

logger = logging.getLogger(__name__)
INDEXES = (
    "idx_fluid_nodes_trgm", "idx_fluid_recall_text_trgm",
    "idx_sse_entry_trgm", "idx_sse_recall_text_trgm",
    "idx_session_events_recall_trgm", "idx_events_recall_text_trgm",
)
# Every index name a pass drops, in drop order.
_RETIRED = tuple(f"{name}{suffix}" for name in INDEXES for suffix in ("", "_h0", "_h2"))
COLUMN = "recall_text"
COLUMN_TABLES = ("fluid_session_nodes", "session_store_entries", "session_events")


def _nothing_to_do() -> bool | None:
    """True when retirement is finished; False when the projection is not ready.

    None means there is work, so the caller takes the online DDL connection.
    That connection is closed rather than returned to the pool (see
    ``history_indexing._online_cursor``), so asking first on an ordinary pooled
    connection keeps the steady-state pass from opening and discarding one
    PostgreSQL connection every minute. ``to_regclass`` resolves names exactly
    as the ``DROP INDEX ... IF EXISTS`` below does. A check that turns stale is
    caught by the next pass, as before.
    """
    with get_db() as conn:
        cur = conn.cursor()
        if not session_recall.ready(cur):
            return False
        if not session_recall.native_tail_index_ready(cur):
            return None
        cur.execute("SELECT bool_or(to_regclass(name) IS NOT NULL) AS left "
                    "FROM unnest(%s::text[]) AS name", (list(_RETIRED),))
        if cur.fetchone()["left"]:
            return None
        return None if _column_tables(cur) else True


def _column_tables(cur: Any) -> list[str]:
    """The tables that still store the second copy of their transcript JSON."""
    cur.execute("SELECT t AS name FROM unnest(%s::text[]) AS t JOIN pg_attribute a "
                "ON a.attrelid = to_regclass(t) AND a.attname = %s AND NOT a.attisdropped",
                (list(COLUMN_TABLES), COLUMN))
    return [row["name"] for row in cur.fetchall()]


def _drop_columns(cur: Any) -> bool:
    """Drop the stored copies; False while a table is too busy for the lock."""
    left = _column_tables(cur)
    finished = True
    for table in COLUMN_TABLES:
        if table not in left:
            continue
        # A lock request waiting behind a long transaction would make every
        # other reader and writer of the table wait behind it too. Autovacuum may
        # work on a large, busy table nearly all the time; it does give way.
        if history_indexing.long_lock(cur, table, autovacuum=False):
            finished = False
            continue
        cur.execute("SET lock_timeout = '2s'")
        try:
            cur.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS recall_text")
            logger.info("Removed the unused stored search copy from %s", table)
        except psycopg2.errors.LockNotAvailable:
            finished = False
        finally:
            cur.execute("SET lock_timeout = '0'")
    return finished


def run_pass(*, seconds: float = 2.0) -> bool:
    """Bounded, restart-safe maintenance; False means retry on a later pass.

    Share history indexing's and startup's schema advisory locks so other DDL
    cannot queue behind us and indirectly block writers. Autocommit is required
    for CONCURRENTLY. The pass budget is checked BETWEEN statements; a drop may
    take up to three minutes. The one-time tail index build has no statement
    timeout, so slow heap scans can finish. Do not cancel virtualxid waits:
    the concurrent DDL's ShareUpdateExclusive lock does not block ordinary DML.
    Failed concurrent DDL is repaired on a later pass. Never CASCADE.
    """
    try:
        done = _nothing_to_do()
        if done is not None:
            return done
        deadline = time.monotonic() + seconds
        with history_indexing._online_cursor() as cur:
            if cur is None:
                return False
            cur.execute("SET lock_timeout = '0'")
            cur.execute("SET statement_timeout = '3min'")
            if not session_recall.ready(cur):
                return False
            # A native session-list prefilter must include rows promoted by old
            # builds whose text was truncated at INDEX_MAX_CHARS. Index the
            # existing cap-reaching part numbers: no shape/version change or
            # projection rebuild. Keep old GINs until this access path is valid.
            if not session_recall.native_tail_index_ready(cur):
                name = session_recall.NATIVE_TAIL_INDEX
                cur.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
                # Restarting both heap scans every three minutes can starve a
                # slow worker forever. This one-time concurrent build does not
                # block DML; schema-lock coordination keeps other DDL off it.
                cur.execute("SET statement_timeout = '0'")
                try:
                    cur.execute(f"CREATE INDEX CONCURRENTLY {name} ON {session_recall.TABLE} "
                                f"(session_id, row_key) WHERE source = 'n' "
                                f"AND part >= {session_recall.NATIVE_CAPPED_PART}")
                finally:
                    cur.execute("SET statement_timeout = '3min'")
            for name in _RETIRED:
                if time.monotonic() >= deadline:
                    return False
                cur.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
            return _drop_columns(cur)
    except psycopg2.Error:
        # Lock contention, cancellation, or missing DDL privileges: the next
        # background pass retries. The ready projection remains authoritative.
        logger.info("Transcript search copy retirement deferred; will retry", exc_info=True)
        return False

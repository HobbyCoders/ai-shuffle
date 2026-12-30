"""The small indexes the recurring sync work reads instead of whole tables.

``sync_records`` holds one row per transcript event (millions) and only some
ten thousands for every other collection, scattered one or two to a page. The
primary key finds the scattered ones, but each still costs its own heap page,
on every whole scan: the same few hundred MB, all day. This index leaves the
transcript out and carries the columns the scan compares
(``network.records_for_collection``), so it reads the index alone.

``idx_sync_conflicts_expires`` does the same for the expiry check, which looks
for due conflicts every five minutes among a month of kept ones.

They are only access paths. Every query gives the same answer without them, so
nothing waits for the build, and an older build ignores them.

An entry still costs its table page while that page is not marked all-visible.
The regular VACUUM (``database.run_database_maintenance``) marks the pages
written since the last one, but not those where a changed record left a dead
row: it skips index cleanup until 2% of the table's pages have one, a limit
that grows with the transcript. ``run_pass`` cleans up at a fixed number.
"""
from __future__ import annotations

import logging
import time

import psycopg2

from app.db import history_indexing
from app.db.base import get_db

logger = logging.getLogger(__name__)
INDEX = "idx_sync_records_catalog"
CONFLICT_INDEX = "idx_sync_conflicts_expires"
# A record id is at most 512 characters (``envelope._ID_LIMIT``), so an entry
# stays under PostgreSQL's limit for one index row.
_INDEXES = {
    INDEX: ("sync_records", "(collection, record_id) INCLUDE (origin_device_id, content_hash, deleted) "
                            "WHERE collection <> 'session_events'"),
    CONFLICT_INDEX: ("sync_conflicts", "(expires_at)"),
}

# 32 MB of table pages the last VACUUM could not mark, whatever the table's size.
# Not lower: a cleanup reads every index of the table, over 1 GB on a long
# history, and this keeps it to about once a week. An old snapshot can keep it
# from marking anything, so a finished one is not repeated for a day. One that
# was cut short (startup cancels online work in its way) waits an hour.
_UNMARKED_PAGES_MAX = 4000
_CLEANUP_INTERVAL_SECONDS = 24 * 3600.0
_CLEANUP_RETRY_SECONDS = 3600.0
_next_cleanup = 0.0  # time.monotonic()


def _ddl(name: str) -> str:
    table, definition = _INDEXES[name]
    return f"CREATE INDEX CONCURRENTLY {name} ON {table} {definition}"


def ready() -> bool:
    with get_db() as conn:
        cursor = conn.cursor()
        return all(history_indexing._valid(cursor, name) for name in _INDEXES)


def _cleanup_due(cursor) -> bool:
    if time.monotonic() < _next_cleanup:
        return False
    # Both numbers are as of the table's last VACUUM or ANALYZE.
    cursor.execute("SELECT relpages - relallvisible > %s AS due FROM pg_class WHERE oid = to_regclass('sync_records')",
                   (_UNMARKED_PAGES_MAX,))
    return bool(cursor.fetchone()["due"])


def _clean_up(cur) -> None:
    global _next_cleanup
    wait = _CLEANUP_RETRY_SECONDS
    try:
        history_indexing._concurrent_ddl(
            cur, "sync_records", "VACUUM (INDEX_CLEANUP ON, TRUNCATE FALSE, PARALLEL 0) sync_records")
        wait = _CLEANUP_INTERVAL_SECONDS
    except psycopg2.errors.LockNotAvailable:
        wait = 0.0  # another maintenance job holds the table: nothing ran
        raise
    finally:
        _next_cleanup = time.monotonic() + wait


def run_pass() -> bool:
    """Build the indexes online if they are missing, else keep them cheap to read.

    False means retry on a later pass. Shares history indexing's and startup's
    schema advisory locks, so no two online DDL jobs meet. An interrupted build
    leaves an invalid index, which the next pass drops and builds again.
    """
    try:
        with get_db() as conn:
            cursor = conn.cursor()
            if all(history_indexing._valid(cursor, name) for name in _INDEXES) and not _cleanup_due(cursor):
                return True
        with history_indexing._online_cursor() as cur:
            if cur is None:
                return False
            cur.execute("SET lock_timeout = '250ms'")
            for name, (table, _) in _INDEXES.items():
                if not history_indexing._valid(cur, name):
                    history_indexing._concurrent_ddl(cur, table, f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
                    history_indexing._concurrent_ddl(cur, table, _ddl(name))
                    logger.info("Built %s", name)
            if _cleanup_due(cur):
                _clean_up(cur)
            return True
    except psycopg2.Error:
        logger.info("Sync index pass deferred; will retry", exc_info=True)
        return False

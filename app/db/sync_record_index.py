"""The small covering index the scanner reads the sync catalog from.

``sync_records`` holds one row per transcript event (millions) and only some
ten thousands for every other collection, scattered one or two to a page. The
primary key finds the scattered ones, but each still costs its own heap page,
on every whole scan: the same few hundred MB, all day. This index leaves the
transcript out and carries the columns the scan compares
(``network.records_for_collection``), so it reads the index alone.

It is only an access path. Every query gives the same answer without it, so
nothing waits for the build, and an older build ignores it.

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
# A record id is at most 512 characters (``envelope._ID_LIMIT``), so an entry
# stays under PostgreSQL's limit for one index row.
_DDL = (f"CREATE INDEX CONCURRENTLY {INDEX} ON sync_records (collection, record_id) "
        "INCLUDE (origin_device_id, content_hash, deleted) WHERE collection <> 'session_events'")

# 32 MB of table pages the last VACUUM could not mark, whatever the table's size.
# Not lower: a cleanup reads every index of the table, over 1 GB on a long
# history, and this keeps it to about once a week. An old snapshot can keep it
# from marking anything, so it is never repeated sooner than the interval either.
_UNMARKED_PAGES_MAX = 4000
_CLEANUP_INTERVAL_SECONDS = 24 * 3600.0
_last_cleanup: float | None = None


def ready() -> bool:
    with get_db() as conn:
        return history_indexing._valid(conn.cursor(), INDEX)


def _cleanup_due(cursor) -> bool:
    if _last_cleanup is not None and time.monotonic() - _last_cleanup < _CLEANUP_INTERVAL_SECONDS:
        return False
    # Both numbers are as of the table's last VACUUM or ANALYZE.
    cursor.execute("SELECT relpages - relallvisible > %s AS due FROM pg_class WHERE oid = to_regclass('sync_records')",
                   (_UNMARKED_PAGES_MAX,))
    return bool(cursor.fetchone()["due"])


def run_pass() -> bool:
    """Build the index online if it is missing, else keep it cheap to read.

    False means retry on a later pass. Shares history indexing's and startup's
    schema advisory locks, so no two online DDL jobs meet. An interrupted build
    leaves an invalid index, which the next pass drops and builds again.
    """
    global _last_cleanup
    try:
        with get_db() as conn:
            cursor = conn.cursor()
            if history_indexing._valid(cursor, INDEX) and not _cleanup_due(cursor):
                return True
        with history_indexing._online_cursor() as cur:
            if cur is None:
                return False
            cur.execute("SET lock_timeout = '250ms'")
            if not history_indexing._valid(cur, INDEX):
                history_indexing._concurrent_ddl(cur, "sync_records", f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX}")
                history_indexing._concurrent_ddl(cur, "sync_records", _DDL)
                logger.info("Built %s", INDEX)
            if _cleanup_due(cur):
                _last_cleanup = time.monotonic()
                history_indexing._concurrent_ddl(
                    cur, "sync_records", "VACUUM (INDEX_CLEANUP ON, TRUNCATE FALSE, PARALLEL 0) sync_records")
            return True
    except psycopg2.Error:
        logger.info("%s pass deferred; will retry", INDEX, exc_info=True)
        return False

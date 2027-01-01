"""Transaction-local SQL budgets for work outside ordinary short queries."""
from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

import psycopg2.extensions
from psycopg2 import sql


def migration_timeouts(cursor: Any) -> None:
    """Allow startup DDL/lock waits to finish; settings end with its transaction.

    Startup owns its admission/readiness deadline. An ordinary query deadline
    would otherwise cancel every retry of a large index build. The boot lock
    also idles while other startup transactions run. The SQLite shim has no SET.
    """
    if isinstance(cursor, psycopg2.extensions.cursor):
        cursor.execute("SET LOCAL statement_timeout = 0")
        cursor.execute("SET LOCAL lock_timeout = 0")
        cursor.execute("SET LOCAL idle_in_transaction_session_timeout = 0")


def transcript_decode_timeouts(cursor: Any) -> None:
    """A server cursor idles during Python decode; keep SQL/lock deadlines.

    Decoding one batch can exceed the pool's idle timeout under CPU contention.
    Five minutes allows ample headroom over the measured 2.6-second slow batch,
    but still expires a stalled transaction. SET LOCAL ends on commit/rollback.
    """
    if isinstance(cursor, psycopg2.extensions.cursor):
        cursor.execute("SET LOCAL idle_in_transaction_session_timeout = '5min'")


# At full speed ANALYZE and VACUUM read 200-500 MB/s, faster than app/core/page_cache.py
# can empty the cache. So PostgreSQL rests this long after each 100 pages read or 10
# changed. VACUUM: 70-120 MB/s, or 16 MB/s where every page changes. ANALYZE: 50 MB/s;
# it reads far less, and holds all its table locks until it ends.
_ANALYZE_PACE, _VACUUM_PACE = "2ms", "5ms"
_PACE_STEP = 200  # PostgreSQL's default, which these are for
# For one table. At its pace that is enough to change 55 GB.
_VACUUM_LIMIT = "1h"


def write_soon(cursor: Any, transaction_only: bool = True) -> None:
    """Ask the system to start writing out each 256 kB that this connection writes: the cache
    can let go of a page only when it is on the disk. For background work that changes a
    lot. PostgreSQL takes the setting on every system; on Windows it does nothing."""
    cursor.execute("SELECT set_config('backend_flush_after', least(256, max_val::int * 8)::text || 'kB', %s) "
                   "FROM pg_settings WHERE name = 'backend_flush_after'", (transaction_only,))


def autovacuum_writes_soon(cursor: Any) -> None:
    """``write_soon`` for autovacuum. It runs in processes of its own, which take their
    settings from the database; the app's connections open with 0 instead."""
    cursor.execute("SELECT current_database(), least(256, max_val::int * 8), (SELECT setconfig FROM pg_db_role_setting "
                   "WHERE setrole = 0 AND setdatabase = (SELECT oid FROM pg_database WHERE datname = current_database())) "
                   "FROM pg_settings WHERE name = 'backend_flush_after'")
    row = cursor.fetchone()
    name, most, stored = row.values() if isinstance(row, Mapping) else row
    if most and f"backend_flush_after={most}kB" not in (stored or ()):
        cursor.execute(sql.SQL("ALTER DATABASE {} SET backend_flush_after = {}").format(
            sql.Identifier(name), sql.Literal(f"{most}kB")))


def analyze_timeouts(cursor: Any) -> None:
    """Statistics may scan a large database, but must not wait indefinitely."""
    if isinstance(cursor, psycopg2.extensions.cursor):
        cursor.execute(f"SET LOCAL vacuum_cost_delay = '{_ANALYZE_PACE}'")
        cursor.execute(f"SET LOCAL vacuum_cost_limit = {_PACE_STEP}")
        write_soon(cursor)
        cursor.execute("SET LOCAL statement_timeout = '5min'")
        cursor.execute("SET LOCAL lock_timeout = '30s'")


@contextmanager
def vacuum_timeouts(cursor: Any) -> Iterator[None]:
    """VACUUM needs autocommit: save and restore its session-level SQL budgets.

    Restoration errors propagate so the caller discards the connection rather
    than leaking a maintenance budget to an ordinary borrower.
    """
    if not isinstance(cursor, psycopg2.extensions.cursor):
        yield
        return
    cursor.execute("SELECT current_setting('statement_timeout') AS statement, "
                   "current_setting('lock_timeout') AS lock, current_setting('vacuum_cost_delay') AS pace, "
                   "current_setting('vacuum_cost_limit') AS step, current_setting('backend_flush_after') AS flush")
    row = cursor.fetchone()
    previous = tuple(row.values()) if isinstance(row, Mapping) else tuple(row)
    try:
        cursor.execute(f"SET statement_timeout = '{_VACUUM_LIMIT}'")
        cursor.execute("SET lock_timeout = '30s'")
        cursor.execute(f"SET vacuum_cost_delay = '{_VACUUM_PACE}'")
        cursor.execute(f"SET vacuum_cost_limit = {_PACE_STEP}")
        write_soon(cursor, transaction_only=False)
        yield
    finally:
        try:
            cursor.execute("SELECT set_config('statement_timeout', %s, false), "
                           "set_config('lock_timeout', %s, false), "
                           "set_config('vacuum_cost_delay', %s, false), "
                           "set_config('vacuum_cost_limit', %s, false), "
                           "set_config('backend_flush_after', %s, false)", previous)
        except Exception:
            cursor.connection.close()
            raise

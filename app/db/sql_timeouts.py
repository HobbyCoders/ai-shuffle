"""Transaction-local SQL budgets for work outside ordinary short queries."""
from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

import psycopg2.extensions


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


def analyze_timeouts(cursor: Any) -> None:
    """Statistics may scan a large database, but must not wait indefinitely."""
    if isinstance(cursor, psycopg2.extensions.cursor):
        cursor.execute("SET LOCAL statement_timeout = '5min'")
        cursor.execute("SET LOCAL lock_timeout = '30s'")


# At full speed VACUUM reads 500 MB/s and more, faster than app/core/page_cache.py can
# empty the cache. So PostgreSQL rests this long after each 100 pages read or 10 changed:
# 70-120 MB/s. ANALYZE reads far less, and holds all its table locks until it ends.
_VACUUM_PACE = "5ms"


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
                   "current_setting('lock_timeout') AS lock, current_setting('vacuum_cost_delay') AS pace")
    row = cursor.fetchone()
    previous = (row["statement"], row["lock"], row["pace"]) if isinstance(row, Mapping) else tuple(row)
    try:
        cursor.execute("SET statement_timeout = '15min'")
        cursor.execute("SET lock_timeout = '30s'")
        cursor.execute(f"SET vacuum_cost_delay = '{_VACUUM_PACE}'")
        yield
    finally:
        try:
            cursor.execute("SELECT set_config('statement_timeout', %s, false), "
                           "set_config('lock_timeout', %s, false), "
                           "set_config('vacuum_cost_delay', %s, false)", previous)
        except Exception:
            cursor.connection.close()
            raise

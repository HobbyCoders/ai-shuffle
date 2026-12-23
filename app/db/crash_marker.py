"""Notice that PostgreSQL crashed, before anything writes to it again.

Streaming progress commits without waiting for the disk (``base.skip_flush_wait``),
so a crash of PostgreSQL or its host can take back the last events of a running
turn, and with them their sequence numbers. The next events get those numbers
again. A reader that had already shown the lost ones would resume after them and
never see what replaced them.

The marker is a row in an UNLOGGED table. PostgreSQL keeps it across a clean stop
and empties the table during crash recovery, so a table without its row means
exactly this. Every connection dies with the server, so checking each new one comes
before any new sequence number is given out.

The row also names the server's current life: its ``generation`` changes with every
crash and with nothing else. A connection belongs to one for as long as it exists.
"""
from __future__ import annotations

import logging
import weakref
from typing import Any, MutableMapping, Optional

import psycopg2.extensions

from app.db.commit_deadline import bounded_commit

logger = logging.getLogger(__name__)
_generations: MutableMapping[Any, str] = weakref.WeakKeyDictionary()
_NEW_ROW = "INSERT INTO crash_marker (id, generation) VALUES (1, gen_random_uuid()::text)"


def install(conn: Any) -> None:
    """Startup, after the schema is current and before the first event is written.

    A database without the table has never committed progress this way, so there is
    nothing to repair. An existing table is left alone: :func:`check` owns its row.
    """
    if not isinstance(getattr(conn, "_conn", conn), psycopg2.extensions.connection):
        return  # unit-test doubles
    cur = conn.cursor()
    cur.execute("SELECT to_regclass('crash_marker') IS NULL AS missing")
    if cur.fetchone()["missing"]:
        cur.execute("CREATE UNLOGGED TABLE crash_marker (id INTEGER PRIMARY KEY, generation TEXT NOT NULL)")
        cur.execute(_NEW_ROW)


def generation(conn: Any) -> Optional[str]:
    """Which life of the server this connection belongs to; None before the marker exists."""
    raw = getattr(conn, "_conn", conn)
    if not isinstance(raw, psycopg2.extensions.connection):  # unit-test doubles
        return None
    known = _generations.get(raw)
    if known is None:  # opened before install(): ask once
        with raw.cursor(cursor_factory=psycopg2.extensions.cursor) as cur:
            cur.execute("SELECT to_regclass('crash_marker')")
            if cur.fetchone()[0] is not None:
                cur.execute("SELECT generation FROM crash_marker WHERE id = 1")
                known = _generations[raw] = cur.fetchone()[0]
    return known


def check(conn: Any) -> None:
    """On each new connection: if the marker's row is gone, make every reader reload.

    Readers compare the rewrite token (``session_events.get_reader_epoch``).
    """
    if not isinstance(conn, psycopg2.extensions.connection):  # unit-test doubles
        return
    with conn.cursor(cursor_factory=psycopg2.extensions.cursor) as cur:  # whatever rows the caller reads
        cur.execute("SELECT to_regclass('crash_marker')")
        if cur.fetchone()[0] is not None:
            # A second connection waits here until the first one's update commits.
            cur.execute(_NEW_ROW + " ON CONFLICT DO NOTHING")
            if cur.rowcount:
                cur.execute("UPDATE session_event_counters SET rewrite_token = "
                            "left(md5(random()::text || session_id), 12)")
                logger.warning("PostgreSQL recovered from a crash: open chats reload their history "
                               "(%d logs)", cur.rowcount)
            generation(conn)
    # The pool's lock is held here, so a stalled disk must not hold this for ever.
    with bounded_commit(conn):
        conn.commit()

"""Notice that PostgreSQL crashed, before anything writes to it again.

Streaming progress commits without waiting for the disk (``base.skip_flush_wait``),
so a crash of PostgreSQL or its host can take back the last events of a running
turn, and with them their sequence numbers. The next events get those numbers
again. A reader that had already shown the lost ones would resume after them and
never see what replaced them.

The marker is a row in an UNLOGGED table. PostgreSQL keeps it across a clean stop
and empties the table during crash recovery, so a missing row means exactly this.
Every connection dies with the server, so checking each new one comes before any
new sequence number is given out.
"""
from __future__ import annotations

import logging
from typing import Any

import psycopg2.extensions

logger = logging.getLogger(__name__)
_LOCK = 0x5AFE_C0117


def check(conn: Any) -> None:
    """Give every event log a new rewrite token if the last commits may be lost.

    Readers compare the token (``session_events.get_reader_epoch``) and reload. A
    database that never had the marker gets the same treatment: one reload each.
    """
    if not isinstance(conn, psycopg2.extensions.connection):  # unit-test doubles
        return
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('session_event_counters'), to_regclass('crash_marker')")
        counters, marker = cur.fetchone()
        if counters is not None:
            if marker is None:
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK,))
                cur.execute("CREATE UNLOGGED TABLE IF NOT EXISTS crash_marker (id INTEGER PRIMARY KEY)")
            # A second connection waits here until the first one's update commits.
            cur.execute("INSERT INTO crash_marker (id) VALUES (1) ON CONFLICT DO NOTHING")
            if cur.rowcount:
                cur.execute("UPDATE session_event_counters SET rewrite_token = "
                            "left(md5(random()::text || session_id), 12)")
                if marker is not None:
                    logger.warning(
                        "PostgreSQL recovered from a crash: open chats reload their history (%d logs)",
                        cur.rowcount)
    conn.commit()

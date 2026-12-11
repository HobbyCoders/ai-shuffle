"""The Google fence's one fact: this conversation has held Google's tools.

Written on the session's row (``sessions.google_data_at``) the first time
Google's Gmail, Calendar or Drive tools are put in its catalog, and never
cleared: not by a sign-out, a restart, or a later catalog without them. Its
earlier results stay in the conversation's context, so from then on every
tool that could carry their text off the worker asks the owner
(``app.core.background_permissions.google_fence_asks``). Read from the
database on every check; nothing is kept in memory. The owner publishes it
with the session's row; a paired worker's copy keeps it, so a chat made from
that copy ("Fork here") is fenced too, and no record without it clears it.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

#: A conversation that has the fact never starts running on another worker.
MOVE_REFUSAL = ("This chat has read your Google mail, calendar or Drive, so it stays on "
                "this worker: it can't be moved, handed off or forked to another worker.")


def mark(session_id: str) -> None:
    """Record the fact on ``session_id`` (blocking; idempotent: the first
    time is kept). Raises when it cannot be written, so the caller withholds
    Google's tools rather than offer them unfenced."""
    from app.db.base import get_cursor, get_db

    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "UPDATE sessions SET google_data_at = COALESCE(google_data_at, CURRENT_TIMESTAMP) WHERE id = %s",
            (session_id,))
        if cursor.rowcount != 1:
            raise LookupError("no session row to record the Google fence on")
    try:  # A bare UPDATE wakes no publish: ask for this chat's row now.
        from app.network import transport

        transport.request_scan(["sessions"], session_ids=[session_id], owned_only=True)
    except Exception:  # the periodic full pass publishes it anyway
        logger.debug("Could not wake the catalog publish for %s", session_id, exc_info=True)


def held(session_id: str | None) -> bool:
    """Whether ``session_id`` has ever held Google's tools (blocking).
    Raises when the row cannot be read; callers treat that as held."""
    if not session_id:
        return False
    from app.db.base import get_cursor, get_db

    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute("SELECT google_data_at FROM sessions WHERE id = %s", (session_id,))
        row = cursor.fetchone()
    if row is None:
        return False
    value = row["google_data_at"] if hasattr(row, "keys") else row[0]
    return value is not None


def refuse_leaving(session_id: str | None) -> None:
    """Raise ``ValueError(MOVE_REFUSAL)`` when ``session_id`` holds the fact
    (blocking). A failed read refuses too."""
    try:
        fenced = held(session_id)
    except Exception:
        logger.warning("Could not read the Google fence of %s; refusing the move", session_id, exc_info=True)
        fenced = True
    if fenced:
        raise ValueError(MOVE_REFUSAL)

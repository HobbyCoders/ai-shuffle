"""The Google fence's one fact: this conversation has held Google's tools.

Written on the session's row (``sessions.google_data_at``) the first time
Google's Gmail, Calendar or Drive tools are put in its catalog, and never
cleared: not by a sign-out, a restart, or a later catalog without them. Its
earlier results stay in the conversation's context, so from then on every
tool that could carry their text off the worker asks the owner
(``app.core.background_permissions.google_fence_asks``). Read from the
database on every check; nothing is kept in memory.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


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

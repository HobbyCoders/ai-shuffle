"""Queued moves to another worker — the ``session_moves`` table (#1819).

One row per session whose move waits for its turn and background work to end
(``app.core.session_handoff``). The row outlives a restart of the owning
worker, which resumes the move on boot. ``held`` lists the owner's messages
sent while the move waits, oldest first; they are delivered after the move,
or on this worker when it is cancelled, fails or expires. A held message
whose send may have reached the new worker carries ``maybe_sent``, and
``resume_attempted`` says the same of an agent hand-off's resume turn, so a
restart never reports either as not sent. Times are unix epochs (DOUBLE
PRECISION), as in ``pending_wakeups``.
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Callable, Dict, List, Optional

from app.db.base import get_cursor, get_db, parse_jsonb, rows_to_list
from app.db.compat import phs

_COLUMNS = ("session_id", "target_id", "label", "note", "requested_by", "requested_at", "expires_at", "handoff_id",
            "stop_seq", "owner_asked")


def _parse(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    row = dict(row)
    held = parse_jsonb(row.get("held"))
    row["held"] = held if isinstance(held, list) else []
    return row


def save(session_id: str, *, target_id: str, label: str, note: str, requested_by: str,
         requested_at: float, expires_at: float, handoff_id: Optional[str] = None,
         stop_seq: Optional[int] = None, owner_asked: Optional[bool] = None) -> None:
    """Insert or replace the queued move of ``session_id``; held messages are kept.

    ``stop_seq`` is the chat's Stop sequence when the agent asked for the move:
    the notice of its failure is stamped with it, so a later Stop cancels it.
    ``owner_asked``: see :func:`app.db.wakeups.create_wakeup`."""
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            f"INSERT INTO session_moves ({', '.join(_COLUMNS)}, held) "
            f"VALUES ({phs(len(_COLUMNS))}, '[]') "
            "ON CONFLICT (session_id) DO UPDATE SET target_id=EXCLUDED.target_id, "
            "label=EXCLUDED.label, note=EXCLUDED.note, requested_by=EXCLUDED.requested_by, "
            "requested_at=EXCLUDED.requested_at, expires_at=EXCLUDED.expires_at, "
            "resume_exported=CASE WHEN session_moves.handoff_id=EXCLUDED.handoff_id "
            "THEN session_moves.resume_exported ELSE FALSE END, "
            "resume_attempted=CASE WHEN session_moves.handoff_id=EXCLUDED.handoff_id "
            "THEN session_moves.resume_attempted ELSE FALSE END, handoff_id=EXCLUDED.handoff_id, "
            "stop_seq=EXCLUDED.stop_seq, owner_asked=EXCLUDED.owner_asked",
            (session_id, target_id, label, note or "", requested_by,
             float(requested_at), float(expires_at), handoff_id or str(uuid.uuid4()), stop_seq, owner_asked),
        )


def get(session_id: str) -> Optional[Dict[str, Any]]:
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute("SELECT * FROM session_moves WHERE session_id=%s", (session_id,))
        row = cursor.fetchone()
    return _parse(dict(row) if row else None)


def list_all() -> List[Dict[str, Any]]:
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute("SELECT * FROM session_moves ORDER BY requested_at")
        rows = rows_to_list(list(cursor.fetchall() or []))
    return [r for r in (_parse(row) for row in rows) if r is not None]


def append_held(session_id: str, message: Dict[str, Any]) -> bool:
    """Add ``message`` to the held list. False when no move is queued.

    Read-modify-write: the caller serialises calls for one session (the
    session_handoff hold lock), so no message is lost between the two.
    """
    from app.core.api_user_scope import owner_asked

    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute("SELECT held, superseded_by FROM session_moves WHERE session_id=%s", (session_id,))
        row = cursor.fetchone()
        if not row:
            return False
        held = parse_jsonb(row["held"])
        held = held if isinstance(held, list) else []
        held.append(message)
        # Whose messages: in an API key's chat each supersedes its requester's timers.
        sides = {*(parse_jsonb(row["superseded_by"]) or []),
                 *(owner_asked(entry.get("payload") or {}, entry.get("source")) for entry in held)}
        cursor.execute("UPDATE session_moves SET held=%s, wakes_superseded=TRUE, superseded_by=%s WHERE session_id=%s",
                       (json.dumps(held), json.dumps(sorted(sides)), session_id))
        return cursor.rowcount > 0


def set_resume_exported(session_id: str, handoff_id: str, target_id: str, exported: bool = True) -> None:
    """Persist begin's actual decision, not a later capability lookup."""
    with get_db() as conn:
        conn.cursor().execute("UPDATE session_moves SET resume_exported=%s "
                              "WHERE session_id=%s AND handoff_id=%s AND target_id=%s",
                              (exported, session_id, handoff_id, target_id))


def set_wake_token(session_id: str, token: str) -> None:
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute("UPDATE session_moves SET wake_token=%s WHERE session_id=%s",
                       (token, session_id))


def set_resume_attempted(session_id: str, handoff_id: str, attempted: bool) -> None:
    """Record whether a send of the resume of move ``handoff_id`` may have arrived."""
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute("UPDATE session_moves SET resume_attempted=%s "
                       "WHERE session_id=%s AND handoff_id=%s",
                       (bool(attempted), session_id, handoff_id))


def mark_held(session_id: str, held_id: str, key: str, on: bool = True) -> bool:
    """Set (or with ``on`` False, clear) ``key`` on one held message. False
    when it is not held.

    Read-modify-write: the caller holds the session_handoff hold lock, as for
    ``append_held``."""
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute("SELECT held FROM session_moves WHERE session_id=%s", (session_id,))
        row = cursor.fetchone()
        if not row:
            return False
        held = parse_jsonb(row["held"])
        held = held if isinstance(held, list) else []
        entry = next((entry for entry in held if isinstance(entry, dict) and entry.get("id") == held_id), None)
        if entry is None:
            return False
        if (entry.get(key) is True) == on:
            return True
        if on:
            entry[key] = True
        else:
            entry.pop(key, None)
        cursor.execute("UPDATE session_moves SET held=%s WHERE session_id=%s",
                       (json.dumps(held), session_id))
        return cursor.rowcount > 0


def remove_held(session_id: str, held_id: str) -> bool:
    """Drop one held message by its id. False when it is not held."""
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute("SELECT held FROM session_moves WHERE session_id=%s", (session_id,))
        row = cursor.fetchone()
        if not row:
            return False
        held = parse_jsonb(row["held"])
        held = held if isinstance(held, list) else []
        removed = next((entry for entry in held
                        if isinstance(entry, dict) and entry.get("id") == held_id), None)
        if removed is None:
            return False
        kept = [entry for entry in held if not (isinstance(entry, dict) and entry.get("id") == held_id)]
        # A content-free withdrawal receipt commits WITH the removal and
        # outlives the move. Use the session event log rather than a fake turn:
        # this message never ran and must not affect turn/permission selectors.
        from app.db.session_events import append_events

        append_events(session_id, [{
            "id": "held-withdrawal:" + held_id,
            "type": "queued_message.withdrawn",
            "command_id": removed.get("command_id"),
            "payload": {"message_id": held_id},
        }], _conn=conn)
        cursor.execute("UPDATE session_moves SET held=%s WHERE session_id=%s",
                       (json.dumps(kept), session_id))
        return True


def held_withdrawal(
    session_id: str, *, held_id: Optional[str] = None, command_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Find a durable withdrawal by either identity, scoped to its session."""
    if not held_id and not command_id:
        return None
    from app.db import session_event_store

    field, value = ("id", "held-withdrawal:" + held_id) if held_id else ("command_id", command_id)
    with get_db() as conn:
        row = session_event_store.last(
            get_cursor(conn), session_id, ("payload", "command_id"), types=("queued_message.withdrawn",),
            match=session_event_store.Match(f"{field} = %s", (value,), lambda row: row.column(None, field) == value))
    if not row:
        return None
    payload = parse_jsonb(row["payload"]) or {}
    return {"id": payload.get("message_id"), "command_id": row["command_id"]}


def take(session_id: str) -> Optional[Dict[str, Any]]:
    """Delete the queued move of ``session_id`` and return it (held messages included)."""
    with get_db() as conn:
        return _take(get_cursor(conn), session_id)


def _take(cursor: Any, session_id: str) -> Optional[Dict[str, Any]]:
    cursor.execute("SELECT * FROM session_moves WHERE session_id=%s", (session_id,))
    row = cursor.fetchone()
    if not row:
        return None
    cursor.execute("DELETE FROM session_moves WHERE session_id=%s", (session_id,))
    return _parse(dict(row))


def take_ended(session_id: str, handoff_id: str, *, take: bool, wake: Optional[Dict[str, Any]],
               still_here: Callable[[Dict[str, Any]], bool]) -> "tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]":
    """End the move ``handoff_id`` of ``session_id`` here in one transaction:
    take its row when ``take`` and write ``wake``, the ordinary persisted
    wake-up that tells an agent its move ended (#1419). A newer move's row is
    never taken and gets no notice. No notice either when the chat is gone or
    ``still_here(session row)`` is False. Returns (the taken row, the notice
    wake, also when a retry finds it already written)."""
    from app.db import wakeups

    row = notice = None
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute("SELECT handoff_id FROM session_moves WHERE session_id=%s", (session_id,))
        queued = cursor.fetchone()
        if queued and queued["handoff_id"] != handoff_id:
            return None, None
        row = _take(cursor, session_id) if take else None
        if wake:
            # Row-locked, as turn admission locks it: a delete or an ownership
            # change of the chat commits before this read or waits for this commit.
            cursor.execute("SELECT * FROM sessions WHERE id=%s FOR UPDATE", (session_id,))
            session = cursor.fetchone()
            if session and still_here(dict(session)):
                cursor.execute("SELECT * FROM pending_wakeups WHERE id=%s", (wake["id"],))
                existing = cursor.fetchone()
                notice = dict(existing) if existing else wakeups.create_wakeup(**wake, _conn=conn)
    return row, notice

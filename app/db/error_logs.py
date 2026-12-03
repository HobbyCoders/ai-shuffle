"""
Error log database operations.

Durable, queryable record of every error in the app:

- **Backend** unhandled exceptions and ERROR-level logs, captured at the
  logging layer by ``app/core/error_log_handler.py``.
- **Frontend / API / WebSocket** errors, POSTed to
  ``/api/v1/logs/client-error`` (see ``app/api/logs.py``).

Read by the admin logs UI (``GET /api/v1/logs/errors``) and — the whole point —
by the ``GetAppErrors`` MCP tool, so an agent can debug what the user just hit
("I got this error, check the logs and fix it").

Repeated errors that share a ``fingerprint`` within ``_DEDUPE_WINDOW_SECONDS``
collapse onto one row so a render loop or crash storm can't flood the table:
``occurrence_count`` is bumped and ``updated_at`` (last seen) refreshed;
``created_at`` stays the first seen. Backend log records are keyed on where
they were logged (see ``record_error``'s ``group_key``), not on their
formatted text, and their row takes the latest sample's message and detail.

All functions here are defensive: error logging must never raise back into the
caller, and read paths must never crash a tool call.
"""

from __future__ import annotations

import hashlib
import json
import threading
import uuid
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Any

from app.db.base import get_db, rows_to_list, logger

# Repeats of the same fingerprint seen within this window collapse onto the
# existing row instead of inserting a new one. An hour, not five minutes: the
# resource monitor repeats every 300 s plus its own work time, so a 300 s
# window missed every repeat by milliseconds.
_DEDUPE_WINDOW_SECONDS = 3600

# Opportunistic pruning: every Nth fresh insert, trim the table back down.
_PRUNE_EVERY = 200
_insert_count = 0
_prune_requested = threading.Event()

VALID_SOURCES = {"frontend", "backend", "ws", "api"}

# Bound stored sizes so a giant payload can't bloat a single row.
_MAX_MESSAGE = 2000
_MAX_DETAIL = 20000


def _fingerprint(source: str, message: str, detail: Optional[str],
                 group_key: Optional[str] = None,
                 session_id: Optional[str] = None) -> str:
    """Stable short hash for dedupe: (source, session, group_key) when the
    caller names a group, else (source, message, first line of detail).

    The session is part of a group so a session-filtered read
    (``this_session_only``, ``?session_id=``) still finds its own repeats;
    background warnings have no session and group across the whole app."""
    if group_key:
        raw = f"{source}\x1fgroup\x1f{session_id or ''}\x1f{group_key}"
    else:
        first_line = ""
        if detail and detail.strip():
            first_line = detail.strip().splitlines()[0]
        raw = f"{source}\x1f{message}\x1f{first_line}"
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:16]


def record_error(
    source: str,
    message: str,
    *,
    level: str = "ERROR",
    detail: Optional[str] = None,
    logger_name: Optional[str] = None,
    url: Optional[str] = None,
    status_code: Optional[int] = None,
    session_id: Optional[str] = None,
    user_id: Optional[str] = None,
    context: Optional[Dict[str, Any]] = None,
    group_key: Optional[str] = None,
) -> Optional[str]:
    """Persist an error and return its row id (or None on failure).

    Repeated errors sharing a fingerprint within ``_DEDUPE_WINDOW_SECONDS``
    collapse onto the existing row. ``group_key`` replaces the message text in
    the fingerprint (the log handler passes where and how the record was
    logged, see ``error_log_handler._group_key``), so numbers, ids and paths
    in the message don't split a repeat into new rows; such a row then shows
    the latest sample. Without one, a repeat only bumps the count and last
    seen. Never raises — error logging must not break the
    caller or the request/log path it runs in.
    """
    global _insert_count
    try:
        message = (message or "").strip()[:_MAX_MESSAGE] or "(no message)"
        if detail and len(detail) > _MAX_DETAIL:
            marker = "\n… [middle of stored traceback clipped] …\n"
            keep = _MAX_DETAIL - len(marker)
            detail = detail[:keep // 2] + marker + detail[-(keep - keep // 2):]
        source = source if source in VALID_SOURCES else "backend"
        fp = _fingerprint(source, message, detail, group_key, session_id)
        ctx_json = json.dumps(context) if context else None
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=_DEDUPE_WINDOW_SECONDS)

        # A grouped repeat (same session, same call site) takes the latest
        # sample. A text-keyed repeat (client reports) may come from another
        # session, user or page than the row names, so it only counts.
        if group_key:
            latest_sample = (", message = %s, detail = %s, url = %s,"
                             " status_code = %s, context = %s")
            params = (message, detail, url, status_code, ctx_json, fp, cutoff)
        else:
            latest_sample, params = "", (fp, cutoff)

        with get_db() as conn:
            cursor = conn.cursor()
            # Collapse onto a recent repeat if one exists (created_at stays
            # the first seen).
            cursor.execute(
                f"""UPDATE error_log
                      SET occurrence_count = occurrence_count + 1,
                          updated_at = NOW(){latest_sample}
                    WHERE id = (
                        SELECT id FROM error_log
                         WHERE fingerprint = %s
                           AND updated_at > %s
                         ORDER BY updated_at DESC
                         LIMIT 1
                    )
                    RETURNING id""",
                params,
            )
            row = cursor.fetchone()
            if row:
                return row["id"]

            error_id = str(uuid.uuid4())
            cursor.execute(
                """INSERT INTO error_log
                      (id, source, level, message, detail, logger_name, url,
                       status_code, session_id, user_id, context, fingerprint)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (error_id, source, level, message, detail, logger_name, url,
                 status_code, session_id, user_id, ctx_json, fp),
            )

        _insert_count += 1
        if _insert_count % _PRUNE_EVERY == 0:
            _prune_requested.set()
        return error_id
    except Exception:
        # Last resort: never let error logging raise. Use logger.debug (not
        # error) so this can't feed back through the ErrorLogDBHandler.
        logger.debug("record_error failed", exc_info=True)
        return None


def get_recent_errors(
    limit: int = 50,
    source: Optional[str] = None,
    level: Optional[str] = None,
    session_id: Optional[str] = None,
    since: Optional[datetime] = None,
    levels: Optional[List[str]] = None,
    error_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Return recent errors, most-recently-seen first.

    ``level`` matches one level exactly; ``levels`` matches any of a set — how
    a "min level" reads once WARNING rows share the table with ERROR ones (see
    ``GetAppErrors``'s ``min_level``). Passing both applies both.

    JSON-serializable: timestamps become ISO strings and ``context`` is a dict.
    Returns ``[]`` on any failure rather than raising.
    """
    try:
        query = "SELECT * FROM error_log WHERE 1=1"
        params: List[Any] = []
        if error_id:
            query += " AND id = %s"
            params.append(error_id)
        if source:
            query += " AND source = %s"
            params.append(source)
        if level:
            query += " AND level = %s"
            params.append(level.upper())
        if levels:
            wanted = [str(lv).upper() for lv in levels if str(lv).strip()]
            if wanted:
                placeholders = ", ".join(["%s"] * len(wanted))
                query += f" AND level IN ({placeholders})"
                params.extend(wanted)
        if session_id:
            query += " AND session_id = %s"
            params.append(session_id)
        if since:
            query += " AND updated_at > %s"
            params.append(since)
        query += " ORDER BY updated_at DESC LIMIT %s"
        params.append(max(1, min(limit, 500)))

        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute(query, params)
            rows = rows_to_list(cursor.fetchall())

        for row in rows:
            for key in ("created_at", "updated_at"):
                val = row.get(key)
                if val is not None and hasattr(val, "isoformat"):
                    row[key] = val.isoformat()
            ctx = row.get("context")
            if isinstance(ctx, str):
                try:
                    row["context"] = json.loads(ctx)
                except (ValueError, TypeError):
                    pass
        return rows
    except Exception:
        logger.debug("get_recent_errors failed", exc_info=True)
        return []


def _max_warning_rows() -> int:
    """Ceiling on retained WARNING rows (0 disables the warning-only trim)."""
    try:
        from app.core.config import settings

        return max(0, int(getattr(settings, "error_log_max_warning_rows", 1000)))
    except Exception:  # noqa: BLE001 — pruning must never raise
        return 1000


def prune_requested_errors(*, stop=None):
    """Drain coalesced insert-triggered work outside the logging/request path."""
    if _prune_requested.is_set():
        _prune_requested.clear()
        return prune_errors(stop=stop)
    return 0


def prune_errors(keep_days: int = 7, max_rows: int = 5000, *, stop=None) -> int:
    """Bound table growth.

    Deletes rows older than ``keep_days``, trims WARNING rows to their own
    (smaller) ceiling, then trims the whole table to the newest ``max_rows``.

    The warning-only trim is what makes WARNING capture safe: warnings are far
    more numerous than errors, and without their own ceiling a chatty warning
    would push the ERROR rows this table exists for out of the table-wide
    5,000. Returns rows deleted. Never raises.
    """
    deleted = 0
    try:
        cutoff = datetime.now(timezone.utc) - timedelta(days=keep_days)
        from app.db.retention import mutate_batches
        deleted += mutate_batches("error_log", "updated_at < %s", (cutoff,), stop=stop)
        warning_cap = _max_warning_rows()
        if warning_cap:
            deleted += mutate_batches("error_log", """level = 'WARNING' AND id NOT IN (
                SELECT id FROM error_log WHERE level = 'WARNING'
                ORDER BY updated_at DESC, id DESC LIMIT %s)""", (warning_cap,), stop=stop)
        deleted += mutate_batches("error_log", """id NOT IN (
            SELECT id FROM error_log ORDER BY updated_at DESC, id DESC LIMIT %s)""",
            (max_rows,), stop=stop)
    except Exception:
        logger.debug("prune_errors failed", exc_info=True)
    return deleted

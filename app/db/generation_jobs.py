"""Every fal.ai job this worker submitted, so none depends on a live tool call.

``app.core.generation_jobs`` is the only writer. A row is written before the
submission leaves (``submitting``), gets fal's request ID the moment fal
answers (``running``) and is then followed to its end by the worker named in
``instance_id``. The credential is never stored: ``api_user_id`` says whose to
look up (NULL is the owner's).

``status``: ``submitting``, ``running``, then one of ``completed``, ``failed``
(fal said so), ``gave_up`` (still fetchable, no longer followed on its own) or
``unknown`` (fal may have the job, but never gave its request ID).

``delivered``: the job's end was handed to the chat (or to the worker it was run
for). ``told``: some answer about the job reached the chat, so its agent knows
it exists; a call cut off by a restart or Stop leaves it false, and so does a
wake for a job whose outcome is ``unknown``.
"""

from __future__ import annotations

import json
from typing import Any, Optional

from app.db.base import get_db, row_to_dict

OPEN = ("submitting", "running")
_JSON = ("target", "spec", "result")
_COLUMNS = frozenset({
    "endpoint", "request_id", "target", "status", "result", "error", "delivered", "told", "requested_by", "submitted_at", "finished_at",
})


def create_schema(cursor: Any) -> None:
    cursor.execute("""CREATE TABLE IF NOT EXISTS generation_jobs (
        id TEXT PRIMARY KEY,
        instance_id TEXT NOT NULL,
        session_id TEXT,
        api_user_id TEXT,
        chat_mode BOOLEAN NOT NULL DEFAULT FALSE,
        requested_by TEXT,
        run_by TEXT,
        tool TEXT NOT NULL,
        kind TEXT NOT NULL,
        endpoint TEXT NOT NULL,
        request_id TEXT,
        target JSONB NOT NULL DEFAULT '{}',
        spec JSONB NOT NULL DEFAULT '{}',
        status TEXT NOT NULL,
        result JSONB,
        error TEXT,
        delivered BOOLEAN NOT NULL DEFAULT FALSE,
        told BOOLEAN NOT NULL DEFAULT FALSE,
        stop_seq BIGINT NOT NULL DEFAULT 0,
        created_at DOUBLE PRECISION NOT NULL,
        submitted_at DOUBLE PRECISION,
        finished_at DOUBLE PRECISION
    )""")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_generation_jobs_session ON generation_jobs(session_id, created_at)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_generation_jobs_open ON generation_jobs(instance_id, status, delivered)")
    cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_generation_jobs_request "
                   "ON generation_jobs(instance_id, endpoint, request_id) WHERE request_id IS NOT NULL")


def parse(row: Any) -> Optional[dict[str, Any]]:
    row = row_to_dict(row)
    if row:
        for key in _JSON:
            if isinstance(row.get(key), str):
                row[key] = json.loads(row[key])
        row["target"], row["spec"] = row.get("target") or {}, row.get("spec") or {}
        for key in ("delivered", "told", "chat_mode"):
            row[key] = bool(row.get(key))
    return row


def _value(key: str, value: Any) -> Any:
    return json.dumps(value) if key in _JSON and value is not None else value


def create(row: dict[str, Any]) -> dict[str, Any]:
    keys = list(row)
    with get_db() as conn:
        conn.cursor().execute(
            f"INSERT INTO generation_jobs ({', '.join(keys)}) VALUES ({', '.join(['%s'] * len(keys))})",
            tuple(_value(key, row[key]) for key in keys),
        )
    return get(row["id"])


def get(job_id: str) -> Optional[dict[str, Any]]:
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM generation_jobs WHERE id = %s", (job_id,))
        return parse(cursor.fetchone())


def update(job_id: str, *, only_from: Optional[tuple[str, ...]] = None, **values: Any) -> bool:
    """Change a job; with ``only_from``, only while its status is one of those.
    False when nothing matched (settled elsewhere, or deleted)."""
    if unknown := values.keys() - _COLUMNS:
        raise ValueError(f"Unknown generation job fields: {sorted(unknown)}")
    where, params = "id = %s", [job_id]
    if only_from:
        where += f" AND status IN ({', '.join(['%s'] * len(only_from))})"
        params += only_from
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(f"UPDATE generation_jobs SET {', '.join(f'{key} = %s' for key in values)} WHERE {where}",
                       (*(_value(key, value) for key, value in values.items()), *params))
        return bool(cursor.rowcount and cursor.rowcount > 0)


def claim_delivery(job_id: str, wake: Optional[dict[str, Any]] = None) -> Any:
    """Truthy for the one caller that may hand this job's end to the chat.

    ``wake`` (``wakeups.create_wakeup`` arguments) is armed in the same
    transaction and returned, so a crash neither loses nor repeats it."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE generation_jobs SET delivered = TRUE WHERE id = %s AND delivered = FALSE", (job_id,))
        if not (cursor.rowcount and cursor.rowcount > 0):
            return None if wake else False
        if wake is None:
            return True
        from app.db import wakeups

        return wakeups.create_wakeup(**wake, _conn=conn)


def show(job_id: str) -> Optional[dict[str, Any]]:
    """Mark a job as answered for: told, and delivered too once it has ended.
    Returns the job as it was before, read and marked in one transaction."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM generation_jobs WHERE id = %s FOR UPDATE", (job_id,))
        row = parse(cursor.fetchone())
        if row:
            cursor.execute("UPDATE generation_jobs SET told = TRUE, delivered = %s WHERE id = %s",
                           (row["delivered"] or row["status"] not in OPEN, job_id))
        return row


def delete(job_id: str) -> None:
    with get_db() as conn:
        conn.cursor().execute("DELETE FROM generation_jobs WHERE id = %s", (job_id,))


def for_session(session_id: str, limit: int = 10) -> list[dict[str, Any]]:
    """A chat's newest jobs first."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM generation_jobs WHERE session_id = %s ORDER BY created_at DESC LIMIT %s",
                       (session_id, limit))
        return [parse(row) for row in cursor.fetchall() or []]


def find(session_id: str, job_or_request_id: str) -> Optional[dict[str, Any]]:
    """One of a chat's own jobs by job ID or fal request ID; never another chat's."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM generation_jobs WHERE session_id = %s AND (id = %s OR request_id = %s) LIMIT 1",
                       (session_id, job_or_request_id, job_or_request_id))
        return parse(cursor.fetchone())


def unsettled(instance_id: str) -> list[dict[str, Any]]:
    """What a restarted worker still owes: open jobs, and ended ones no chat was told about."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM generation_jobs WHERE instance_id = %s AND (status IN ('submitting', 'running') "
                       "OR delivered = FALSE) ORDER BY created_at", (instance_id,))
        return [parse(row) for row in cursor.fetchall() or []]


def prune(ended_before: float) -> None:
    with get_db() as conn:
        conn.cursor().execute("DELETE FROM generation_jobs WHERE status NOT IN ('submitting', 'running') "
                              "AND finished_at < %s", (ended_before,))


def session_deleted(cursor: Any, session_id: str) -> None:
    """In the delete's transaction: an ended job goes with its chat. An open
    one is still collected, because it is paid for, then dropped."""
    cursor.execute("DELETE FROM generation_jobs WHERE session_id = %s AND status NOT IN ('submitting', 'running')",
                   (session_id,))


def stopped_since(session_id: str, stop_seq: int) -> bool:
    """Whether the person pressed Stop after ``stop_seq`` and has not written since.

    The in-process Stop latch (``task_registry``) does not survive a restart;
    a job can."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT stop_seq, stopped_at FROM session_stops WHERE session_id = %s", (session_id,))
        stop = row_to_dict(cursor.fetchone())
        if not stop or int(stop["stop_seq"]) <= int(stop_seq or 0):
            return False
        cursor.execute("SELECT 1 FROM turns WHERE session_id = %s AND created_at > %s "
                       "AND payload ->> 'person_input' IS NOT NULL LIMIT 1", (session_id, stop["stopped_at"]))
        return cursor.fetchone() is None

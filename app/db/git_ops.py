"""The ``git_ops`` table — the durable cross-install git-operation queue.

A *git op* is one unit of git work targeted at ONE install (``runner_id`` = that
install's ``effective_instance_id``). It exists because git state lives on a
specific machine's disk and there is no device-to-device HTTP in this cluster:
the install serving the UI writes a ``queued`` row into the shared database, and
the TARGET install's claim loop (``app.core.git_ops_runner``) notices it, claims
it, executes it locally, and records the outcome.

Claiming is a single conditional UPDATE (``queued`` -> ``running`` guarded on
id + runner_id + status), so concurrency is resolved by the database exactly
like ``app.db.turns`` / ``app.db.runs``: two racers both try, one gets the row
back, the other gets ``None`` and moves on. There are no in-memory locks.

Known ops: ``ensure_worktree`` (``params`` carry
``{branch, base_branch, create_new_branch}`` — the DURABLE CARRIER of
create-new-branch intent, which is why the spawn path
(:mod:`app.core.query_options`) claims and runs a matching queued op INLINE
before failing a branch session) and ``refresh_status`` (stamp ``head_sha``/
``dirty`` on this runner's checkouts; omitted ``branch`` = every active
checkout of the project on this runner). An unknown ``op`` is failed, never
silently dropped.

This module is a PURE DB layer: plain functions over ``get_db()``, PostgreSQL
SQL that the test pg_shim translates to SQLite.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from app.db.base import get_db, parse_jsonb as _parse_json

logger = logging.getLogger(__name__)

# Terminal statuses — a claim never touches these.
TERMINAL_STATUSES = ("done", "error")

# A ``running`` row older than this is treated as a crashed-loop zombie, not a
# live ``git worktree add``. The executor heartbeats ``updated_at`` at start so
# a long add is not skipped. Metadata GET must never fail these; cleanup lives
# only in ``ensure_pending_checkout`` and only for this runner.
STALE_RUNNING_SECONDS = 15 * 60

# A queued ``ensure_worktree`` row this old was never claimed: the claim pass
# takes a queued op within seconds, so it is stuck, not coming. It no longer reads as "being
# prepared" (a viewer would otherwise wait on it forever) and the claim pass
# settles it as ``error`` with ``error_code`` ``expired`` before it claims, so
# an op queued for a worker that was offline for hours never runs late.
QUEUED_MAX_AGE_SECONDS = 30 * 60
EXPIRED_CODE = "expired"


def is_stale_queued(row: Dict[str, Any]) -> bool:
    """Whether a ``queued`` row is past its age limit (never claimed in time)."""
    if row.get("status") != "queued":
        return False
    created = _as_aware_utc(row.get("created_at"))
    if created is None:
        return False
    return (datetime.now(timezone.utc) - created).total_seconds() > QUEUED_MAX_AGE_SECONDS


def expire_stale_queued(runner_id: str) -> List[Dict[str, Any]]:
    """Settle this runner's queued checkout ops past the age limit as ``expired`` errors.

    One conditional UPDATE, guarded on ``status = 'queued'``, so it races a
    claim like ``cancel_queued``: a row claimed meanwhile is left alone.

    Only ``ensure_worktree``: a project setup queued for a worker that is
    offline is meant to wait until it is back (the Workers tab says so), and
    has its own cancel and restart handling.

    An ``ensure_worktree`` op that names a chat which still exists stays
    queued: it is that chat's durable new-branch intent, which its next turn
    claims and runs inline (``query_options``), and a failed one refuses that
    chat's turns (#2045) for good, telling the user to start a new chat; the
    claim pass right after this one runs it instead. It already stops reading
    as "being prepared". A NEW-branch op with no ``session_id`` (sent by an
    older peer) proves nothing about its chat, so it stays queued too. An
    existing-branch op is enqueued without one by current workers and still
    expires: running it late would make a checkout nobody is waiting for.
    """
    message = "This Git operation waited too long to start and was dropped. Try again."
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE git_ops SET status = 'error', result = %s, updated_at = NOW() "
            "WHERE runner_id = %s AND status = 'queued' AND op = 'ensure_worktree' "
            "AND created_at < NOW() - make_interval(secs => %s) "
            "AND NOT (COALESCE(git_ops.params ->> 'session_id', '') = '' "
            # 'true' from PostgreSQL; '1' from the SQLite test shim.
            "AND COALESCE(CAST(git_ops.params ->> 'create_new_branch' AS TEXT), '') IN ('true', '1')) "
            "AND NOT EXISTS "
            "(SELECT 1 FROM sessions WHERE sessions.id = git_ops.params ->> 'session_id') "
            "RETURNING *",
            (json.dumps({"error": message, "error_code": EXPIRED_CODE}), runner_id, QUEUED_MAX_AGE_SECONDS),
        )
        rows = _rows(cursor.fetchall())
    for row in rows:
        logger.warning("git_ops: expired queued op %s (%s), never claimed", row["id"], row.get("op"))
    return rows


def _row(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    d = dict(row)
    d["params"] = _parse_json(d.get("params")) or {}
    d["result"] = _parse_json(d.get("result"))
    return d


def _rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [d for r in rows if (d := _row(r)) is not None]


def _as_aware_utc(value: Any) -> Optional[datetime]:
    """Coerce a DB timestamp (datetime or ISO string, naive or aware) to UTC.

    The SQLite test shim stores ``CURRENT_TIMESTAMP`` as a naive string;
    Postgres returns aware datetimes. Missing/unparseable → None.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_stale_running(row: Dict[str, Any]) -> bool:
    if row.get("status") != "running":
        return False
    updated = _as_aware_utc(row.get("updated_at"))
    if updated is None:
        return True
    age = (datetime.now(timezone.utc) - updated).total_seconds()
    return age > STALE_RUNNING_SECONDS


def is_stale_inflight(row: Dict[str, Any]) -> bool:
    """A queued or running row that nothing is working on any more: running
    without a heartbeat past ``STALE_RUNNING_SECONDS``, or queued past
    ``QUEUED_MAX_AGE_SECONDS``."""
    return _is_stale_running(row) or is_stale_queued(row)


def _matching_inflight(
    runner_id: str,
    project_v2_id: Optional[str],
    op: str,
    branch: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Queued + running rows for (runner, op[, project, branch]), oldest first."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM git_ops "
            "WHERE runner_id = %s AND op = %s AND status IN ('queued', 'running') "
            "ORDER BY created_at ASC, id ASC",
            (runner_id, op),
        )
        candidates = _rows(cursor.fetchall())
    matched: List[Dict[str, Any]] = []
    for row in candidates:
        if project_v2_id is not None and row.get("project_v2_id") != project_v2_id:
            continue
        if branch is not None and (row.get("params") or {}).get("branch") != branch:
            continue
        matched.append(row)
    return matched


def insert_op(
    runner_id: str,
    op: str,
    *,
    project_v2_id: Optional[str] = None,
    params: Optional[Dict[str, Any]] = None,
    op_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Enqueue an op; an optional stable ID makes peer retries idempotent."""
    op_id = op_id or f"gitop-{uuid.uuid4().hex}"
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO git_ops (id, runner_id, project_v2_id, op, params, status) "
            "VALUES (%s, %s, %s, %s, %s, 'queued') "
            "ON CONFLICT (id) DO NOTHING RETURNING *",
            (op_id, runner_id, project_v2_id, op, json.dumps(params or {})),
        )
        row = _row(cursor.fetchone())
    if row is None:
        row = get_op(op_id)
        if row is None or (row["runner_id"], row["op"], row.get("project_v2_id"), row.get("params")) != (
            runner_id, op, project_v2_id, params or {},
        ):
            raise ValueError("Git operation request ID was reused with different parameters")
    return row


def get_op(op_id: str) -> Optional[Dict[str, Any]]:
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM git_ops WHERE id = %s", (op_id,))
        return _row(cursor.fetchone())


def claim_op(op_id: str, runner_id: str) -> Optional[Dict[str, Any]]:
    """Atomically take ownership of a queued op: ``queued`` -> ``running``.

    The whole guard lives inside ONE conditional UPDATE (id + runner_id +
    ``status = 'queued'``), so the database resolves the race: exactly one
    caller gets the row back, every loser gets ``None``. This is what lets the
    claim loop and the spawn-path inline claim compete for the same op safely.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE git_ops SET status = 'running', updated_at = NOW() "
            "WHERE id = %s AND runner_id = %s AND status = 'queued' "
            "RETURNING *",
            (op_id, runner_id),
        )
        return _row(cursor.fetchone())


def complete_op(op_id: str, result: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Settle a running op as ``done`` with its ``result`` payload."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE git_ops SET status = 'done', result = %s, updated_at = NOW() "
            "WHERE id = %s "
            "RETURNING *",
            (json.dumps(result or {}), op_id),
        )
        return _row(cursor.fetchone())


def fail_op(op_id: str, error: str, *, code: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Settle a running op as ``error``, recording the message in ``result``.

    ``code`` is an optional stable machine-readable reason (``setup_project``
    records ``github_auth``, ``folder_exists``, ...) stored as ``error_code``.
    """
    result: Dict[str, Any] = {"error": str(error)}
    if code:
        result["error_code"] = code
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE git_ops SET status = 'error', result = %s, updated_at = NOW() "
            "WHERE id = %s "
            "RETURNING *",
            (json.dumps(result), op_id),
        )
        return _row(cursor.fetchone())


def set_running_result(op_id: str, result: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Record interim ``result`` (progress) on a RUNNING op; also a heartbeat."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE git_ops SET result = %s, updated_at = NOW() "
            "WHERE id = %s AND status = 'running' RETURNING *",
            (json.dumps(result), op_id),
        )
        return _row(cursor.fetchone())


def cancel_queued(op_id: str, runner_id: str, message: str) -> Optional[Dict[str, Any]]:
    """Settle a still-QUEUED op as a cancelled error (``error_code`` ``cancelled``).

    One conditional UPDATE, so it races the claim exactly like ``claim_op``:
    either the cancel wins and nothing runs, or the claim won and the caller
    gets ``None`` (the op is already running or finished).
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE git_ops SET status = 'error', result = %s, updated_at = NOW() "
            "WHERE id = %s AND runner_id = %s AND status = 'queued' RETURNING *",
            (json.dumps({"error": message, "error_code": "cancelled"}), op_id, runner_id),
        )
        return _row(cursor.fetchone())


def list_ops_for_runner(runner_id: str, op: str, limit: int = 200) -> List[Dict[str, Any]]:
    """Recent ops of one kind on one runner, newest first (settled ones included)."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM git_ops WHERE runner_id = %s AND op = %s "
            "ORDER BY created_at DESC, id DESC LIMIT %s",
            (runner_id, op, limit),
        )
        return _rows(cursor.fetchall())


def latest_session_op(runner_id: str, op: str, session_id: str) -> Optional[Dict[str, Any]]:
    """Newest op of one kind on one runner whose params name ``session_id``."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM git_ops WHERE runner_id = %s AND op = %s AND params ->> 'session_id' = %s "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (runner_id, op, session_id),
        )
        return _row(cursor.fetchone())


def touch_op(op_id: str) -> Optional[Dict[str, Any]]:
    """Heartbeat ``updated_at`` so a live executor is not treated as stale."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE git_ops SET updated_at = NOW() WHERE id = %s RETURNING *",
            (op_id,),
        )
        return _row(cursor.fetchone())


def list_queued_for_runner(runner_id: str, limit: int = 50) -> List[Dict[str, Any]]:
    """Queued ops targeted at ``runner_id``, oldest first (the loop's read)."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM git_ops WHERE runner_id = %s AND status = 'queued' "
            "ORDER BY created_at ASC, id ASC LIMIT %s",
            (runner_id, limit),
        )
        return _rows(cursor.fetchall())


def find_queued(
    runner_id: str,
    project_v2_id: Optional[str],
    op: str,
    branch: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Find the oldest queued op matching (runner, project, op[, params.branch]).

    ``branch`` is matched in Python against ``params['branch']`` rather than in
    SQL: JSONB containment has no SQLite equivalent in the test shim, and the
    per-runner queued set is tiny (an install has at most a handful of pending
    checkouts). Returns ``None`` when nothing matches.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM git_ops "
            "WHERE runner_id = %s AND op = %s AND status = 'queued' "
            "ORDER BY created_at ASC, id ASC",
            (runner_id, op),
        )
        candidates = _rows(cursor.fetchall())
    for row in candidates:
        if project_v2_id is not None and row.get("project_v2_id") != project_v2_id:
            continue
        if branch is not None and (row.get("params") or {}).get("branch") != branch:
            continue
        return row
    return None


def find_matching(
    runner_id: str,
    project_v2_id: Optional[str],
    op: str,
    branch: Optional[str] = None,
    *,
    skip_stale_queued: bool = False,
) -> Optional[Dict[str, Any]]:
    """Oldest queued or fresh-running match. Pure read — never writes.

    Stale ``running`` (``updated_at`` older than ``STALE_RUNNING_SECONDS``) is
    skipped so a crashed-loop zombie cannot hide a newer queued retry. Callers
    that need to fail those zombies (spawn preflight on this runner) do so
    themselves; metadata GET must not. ``skip_stale_queued`` also skips queued
    rows past ``QUEUED_MAX_AGE_SECONDS``, for callers asking whether work is
    actually coming rather than whether an intent exists.
    """
    for row in _matching_inflight(runner_id, project_v2_id, op, branch):
        if _is_stale_running(row) or (skip_stale_queued and is_stale_queued(row)):
            continue
        return row
    return None


def list_stale_running(
    runner_id: str,
    project_v2_id: Optional[str],
    op: str,
    branch: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Zombie ``running`` rows ``find_matching`` skipped. Pure read."""
    return [
        row
        for row in _matching_inflight(runner_id, project_v2_id, op, branch)
        if _is_stale_running(row)
    ]


def list_inflight_for_projects(op: str, project_v2_ids: List[str]) -> List[Dict[str, Any]]:
    """Queued and live running ``op`` rows for any of these projects, on every
    runner this database holds (a stale running row is left out)."""
    ids = sorted({pid for pid in project_v2_ids if pid})
    if not ids:
        return []
    marks = ", ".join(["%s"] * len(ids))
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"SELECT * FROM git_ops WHERE op = %s AND status IN ('queued', 'running') "
            f"AND project_v2_id IN ({marks}) ORDER BY created_at ASC, id ASC",
            (op, *ids),
        )
        rows = _rows(cursor.fetchall())
    return [row for row in rows if not _is_stale_running(row)]


def list_recent_for_project(
    project_v2_id: str, limit: int = 20
) -> List[Dict[str, Any]]:
    """Recent ops for a project across every runner (git-state visibility)."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM git_ops WHERE project_v2_id = %s "
            "ORDER BY created_at DESC LIMIT %s",
            (project_v2_id, limit),
        )
        return _rows(cursor.fetchall())


def purge_terminal(older_than_days: int = 7, *, stop=None) -> int:
    """Delete ``done``/``error`` rows older than ``older_than_days``.

    Ops are transport, not history: once settled and read, the row is dead
    weight. In-flight (``queued``/``running``) rows are NEVER swept. Returns the
    number of rows removed. A failed op naming a chat that still exists is kept:
    it is that chat's durable "new branch refused" record, which keeps its
    turns out of another chat's checkout (``query_options.own_new_branch_refusal``).
    """
    from datetime import datetime, timedelta, timezone

    cutoff = (datetime.now(timezone.utc) - timedelta(days=older_than_days)).isoformat()
    from app.db.retention import mutate_batches
    return mutate_batches(
        "git_ops",
        "status IN ('done', 'error') AND updated_at < %s AND NOT (status = 'error' "
        "AND EXISTS (SELECT 1 FROM sessions WHERE sessions.id = git_ops.params ->> 'session_id'))",
        (cutoff,), stop=stop,
    )

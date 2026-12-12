"""What a task's background runs and hand-offs leave behind (#2261, T2 and T5).

``task_run_outcomes``: one row per work-run event of a task's duty, written by
the run's ``DutyOutcome`` call next to its ``work_outcomes`` row: the progress
line, the step reached, when to look again, whether the task is done and the
files to attach. The run engine applies it once, when the run settles
(``duty_runs.finish``); ``applied_at`` records that, so a retried settle never
moves the next run twice.

``task_handoffs``: one row per project session a task handed work to. Only the
app writes it, in the transaction that creates the session and counts the
hand-off (``task_handoff.bind``). Report routing finds a session's task here,
never in anything the session or a model wrote. ``counted_usd`` is how much of
the session's booked spend (all of it: the chat belongs to the task) is
already charged to the task's budget (0 once the chat is deleted: its rows
are then charged and unlinked, :func:`charge_deleted`);
``reported_turn_id`` is the receipt of the last report delivered, so a report
delivered twice is recorded once.
"""

from __future__ import annotations

import json
from contextlib import nullcontext
from typing import Any

from app.db.base import get_db, row_to_dict


def create_schema(cursor: Any) -> None:
    cursor.execute("""CREATE TABLE IF NOT EXISTS task_run_outcomes (
        event_id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL,
        progress TEXT,
        step INTEGER,
        next_check_minutes INTEGER,
        done BOOLEAN NOT NULL DEFAULT FALSE,
        files JSONB NOT NULL DEFAULT '[]',
        applied_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""")
    cursor.execute("""CREATE TABLE IF NOT EXISTS task_handoffs (
        session_id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL,
        agent_id TEXT NOT NULL,
        project_id TEXT NOT NULL,
        action_id TEXT UNIQUE,
        start_turn_id TEXT,
        counted_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
        reported_turn_id TEXT,
        stopped_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_task_handoffs_task ON task_handoffs(task_id)")


def _parse(row: Any) -> dict[str, Any] | None:
    row = row_to_dict(row)
    if row and isinstance(row.get("files"), str):
        row["files"] = json.loads(row["files"])
    return row


# ---------------------------------------------------------------------------
# Run outcomes
# ---------------------------------------------------------------------------

def record_outcome(event_id: str, task_id: str, fields: dict[str, Any]) -> dict[str, Any]:
    """Keep a task run's outcome fields; the first row for the event wins.

    Returns the row as stored, which the caller compares with ``fields``.
    """
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "INSERT INTO task_run_outcomes (event_id,task_id,progress,step,next_check_minutes,done,files)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (event_id) DO NOTHING",
            (event_id, task_id, fields.get("progress"), fields.get("step"),
             fields.get("next_check_minutes"), bool(fields.get("done")),
             json.dumps(list(fields.get("files") or []))),
        )
        c.execute("SELECT * FROM task_run_outcomes WHERE event_id=%s", (event_id,))
        return _parse(c.fetchone())


def outcome(event_id: str) -> dict[str, Any] | None:
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT * FROM task_run_outcomes WHERE event_id=%s", (event_id,))
        return _parse(c.fetchone())


def recent_progress(task_id: str, limit: int) -> list[dict[str, Any]]:
    """The progress lines earlier runs of ``task_id`` applied, newest first."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT event_id, progress, created_at FROM task_run_outcomes WHERE task_id=%s"
            " AND applied_at IS NOT NULL AND progress IS NOT NULL"
            " ORDER BY created_at DESC, event_id DESC LIMIT %s",
            (task_id, limit))
        return [row_to_dict(row) for row in c.fetchall()]


def mark_applied(event_id: str) -> None:
    with get_db() as conn:
        conn.cursor().execute(
            "UPDATE task_run_outcomes SET applied_at=NOW() WHERE event_id=%s AND applied_at IS NULL",
            (event_id,))


# ---------------------------------------------------------------------------
# Hand-offs
# ---------------------------------------------------------------------------

def insert_handoff(conn: Any, *, session_id: str, task_id: str, agent_id: str, project_id: str,
                   action_id: str | None, start_turn_id: str | None) -> None:
    """The hand-off's row, on the caller's connection (the session's transaction)."""
    conn.cursor().execute(
        "INSERT INTO task_handoffs (session_id,task_id,agent_id,project_id,action_id,start_turn_id)"
        " VALUES (%s,%s,%s,%s,%s,%s)",
        (session_id, task_id, agent_id, project_id, action_id, start_turn_id),
    )


def handoff(session_id: str, conn: Any = None, *, lock: bool = False) -> dict[str, Any] | None:
    """The hand-off that ``session_id`` is, or None (an ordinary chat)."""
    with (nullcontext(conn) if conn is not None else get_db()) as db:
        c = db.cursor()
        c.execute("SELECT * FROM task_handoffs WHERE session_id=%s" + (" FOR UPDATE" if lock else ""),
                  (session_id,))
        return row_to_dict(c.fetchone())


def handoff_for_action(action_id: str) -> dict[str, Any] | None:
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT * FROM task_handoffs WHERE action_id=%s", (action_id,))
        return row_to_dict(c.fetchone())


def for_task(task_id: str) -> list[dict[str, Any]]:
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT * FROM task_handoffs WHERE task_id=%s ORDER BY created_at, session_id",
                  (task_id,))
        return [row_to_dict(row) for row in c.fetchall()]


def open_handoffs() -> list[dict[str, Any]]:
    """Hand-offs the budget check reads each pass, by task: those of open
    tasks, and those of ended tasks whose chat has a turn running (the
    budget holds the chat whatever the task's status).

    One already stopped at the budget stays listed, so a stop that did not
    take is tried again while its turn still runs."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT h.* FROM task_handoffs h JOIN agent_tasks t ON t.id=h.task_id"
            " WHERE t.status='open' OR EXISTS (SELECT 1 FROM turns x WHERE x.session_id=h.session_id"
            " AND x.state IN ('running','interrupting','draining'))"
            " ORDER BY h.task_id, h.created_at, h.session_id")
        return [row_to_dict(row) for row in c.fetchall()]


def booked_usd(session_id: str, conn: Any = None) -> float:
    """What ``usage_log`` has booked for the session (a hand-off's chat is new
    when it is bound, so this is everything since the hand-off began)."""
    with (nullcontext(conn) if conn is not None else get_db()) as db:
        c = db.cursor()
        c.execute("SELECT COALESCE(SUM(cost_usd),0) AS spent FROM usage_log WHERE session_id=%s",
                  (session_id,))
        return max(0.0, float(c.fetchone()["spent"] or 0))


def charge_deleted(conn: Any, session_id: str) -> None:
    """Before a deleted chat's ``usage_log`` rows are unlinked and its turns
    and events deleted, in the delete's transaction
    (``sessions._delete_session_rows``): if the chat is a task's, add its whole
    share of the task's figure to the task's charged total, whatever the
    task's status: what it booked beyond what is charged, plus what its
    attempts reported and did not book, a running turn's and any an app
    restart interrupted (``task_handoff.unbooked_usd``, the code the figure
    uses). Its ``counted_usd`` becomes 0, since none of its rows are left
    booked to it. So the task's figure is the same just before and just after
    the delete, and spend already charged is not counted again. What a
    running attempt spends between the delete and its actual stop is not
    counted (its settlement cannot book on a deleted chat:
    ``analytics`` rolls the booking back). The progress line and the duty
    are left alone.

    Locks the agent's row, the hand-off row, then the task's (the order
    ``task_handoff._locked`` and the task store take), after the delete's
    own G, X, H, R, C and S locks."""
    from app.core.task_handoff import unbooked_usd
    from app.db import agent_tasks as task_store

    found = handoff(session_id, conn)
    if not found:
        return
    task_store.lock_agent(conn, found["agent_id"])
    locked = handoff(session_id, conn, lock=True)
    delta = (max(0.0, booked_usd(session_id, conn) - float(locked["counted_usd"] or 0))
             + unbooked_usd(session_id, conn)[0])
    if delta > 0:
        conn.cursor().execute("UPDATE agent_tasks SET handoff_cost_usd=handoff_cost_usd+%s WHERE id=%s",
                              (delta, locked["task_id"]))
    set_counted(conn, session_id, 0.0)


def charge_cleared(conn: Any, session_id: str) -> None:
    """Before a cleared chat's events are deleted, in the clear's transaction
    (``sessions.clear_session_conversation``): if the chat is a task's, add
    what its earlier attempts reported and never booked
    (``task_handoff.earlier_usd``) to the task's charged total, since those
    records are its only trace. Its booked rows and ``counted_usd`` stay. A
    live attempt is left out (the clear is refused while a run is active, and
    a live attempt books when it ends). Locks as :func:`charge_deleted`."""
    from app.core.task_handoff import earlier_usd
    from app.db import agent_tasks as task_store

    found = handoff(session_id, conn)
    if not found:
        return
    task_store.lock_agent(conn, found["agent_id"])
    locked = handoff(session_id, conn, lock=True)
    amount = earlier_usd(session_id, conn)
    if amount > 0:
        conn.cursor().execute("UPDATE agent_tasks SET handoff_cost_usd=handoff_cost_usd+%s WHERE id=%s",
                              (amount, locked["task_id"]))


def set_step(task_id: str, step: int) -> bool:
    """Store the step a run reached on an open task, without a progress line.

    The task's own setter (``agent_tasks.record_progress``) takes a line; a
    run may report a step alone. Locks the agent's row, then the task's, the
    order the task store takes them. Clamped as ``record_progress`` clamps."""
    from app.db import agent_tasks as task_store

    with get_db() as conn:
        task_store.lock_agent_of(conn, task_id)
        task = task_store.lock(conn, task_id)
        if not task or task["status"] != task_store.OPEN:
            return False
        conn.cursor().execute("UPDATE agent_tasks SET step=%s,updated_at=NOW() WHERE id=%s",
                              (min(max(step, 0), len(task.get("steps") or [])), task_id))
        return True


def follow_duty(post_id: str, task_id: str, watch_id: str) -> bool:
    """Move task ``task_id``'s progress card to ``watch_id`` when a schedule
    change replaced the duty it was made under. True when it moved.

    Only to a live (not stopped) duty of the same task and agent, and only a
    card not yet done. A run's files are checked in its own duty's scratch
    folder and ``agent_poster.attach_files`` reads the card's duty's folder,
    so the card follows the run before its files are attached. Locks only the
    card's row (not part of the task store's lock order)."""
    from app.db.agent_posts import KIND_PROGRESS

    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE agent_posts SET watch_id=%s WHERE id=%s AND task_id=%s AND kind=%s AND NOT done"
            " AND (watch_id IS NULL OR watch_id<>%s) AND EXISTS (SELECT 1 FROM agent_duties d"
            " JOIN watches w ON w.id=d.watch_id WHERE d.watch_id=%s AND d.task_id=agent_posts.task_id"
            " AND d.agent_id=agent_posts.agent_id AND w.status<>'stopped')",
            (watch_id, post_id, task_id, KIND_PROGRESS, watch_id, watch_id))
        return c.rowcount > 0


def set_counted(conn: Any, session_id: str, counted: float, *, reported_turn_id: str | None = None,
                stopped: bool = False) -> None:
    sets = ["counted_usd=%s"]
    params: list[Any] = [counted]
    if reported_turn_id is not None:
        sets.append("reported_turn_id=%s")
        params.append(reported_turn_id)
    if stopped:
        sets.append("stopped_at=COALESCE(stopped_at,NOW())")
    conn.cursor().execute(f"UPDATE task_handoffs SET {','.join(sets)} WHERE session_id=%s",
                          (*params, session_id))

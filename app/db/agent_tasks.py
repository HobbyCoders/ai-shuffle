"""The owner agent's tasks: work that spans several background runs (#2261, phase 5).

One row per task. A task is scheduled by exactly one hidden ``work`` duty at a
time, linked through ``agent_duties.task_id``; the next run lives only in that
duty's ``cursor.next_at`` (``app.db.watches.set_next_at``), never here. The
duty's model, limits, schedule and capabilities stay on the duty and its watch
row, their one copy. This table holds what the duty does not: the owner's
title and goal, the plan's steps, the last progress line a run wrote (untrusted
text), and the hand-off terms the owner confirmed (projects, count, budget).

``status`` is ``open``, ``done`` or ``cancelled``. Whether an open task is
running, paused or stopped is its duty's status, read through :func:`state`,
so pausing or stopping the duty by its watch id (the running-tasks panel,
PauseWatch, a retire) keeps the task in step with no second write.

Lock order, one for every path: the agent's row (``owner_agents``) first,
always, as ``owner_agents.retire`` and ``agent_duties.lock_live_agent`` take
it; then the task's and its duty's rows (``agent_tasks``, ``agent_duties``,
``watches``). Past the agent's lock, task and watch rows come in either order
(a change locks the old watch, then the task; a report the task, then the
watch): the agent's lock serializes every such path for one agent, so none
waits on another in a cycle. A path that locks only watch rows (a pause, a
run's checkpoint or reservation) never waits on a task row after them.

``conn=`` callers: on entry, hold no task, duty or watch row lock of this
agent unless the agent's row lock was taken first.
"""

from __future__ import annotations

import json
from contextlib import nullcontext
from typing import Any

from app.db.base import get_db, row_to_dict

OPEN = "open"
DONE = "done"
CANCELLED = "cancelled"
#: The longest progress line kept (a run's text; the note shows less).
PROGRESS_MAX = 500


def create_schema(cursor: Any) -> None:
    cursor.execute("""CREATE TABLE IF NOT EXISTS agent_tasks (
        id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL,
        title TEXT NOT NULL,
        goal TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'open',
        steps JSONB NOT NULL DEFAULT '[]',
        step INTEGER NOT NULL DEFAULT 0,
        progress TEXT,
        progress_at TIMESTAMPTZ,
        projects JSONB NOT NULL DEFAULT '[]',
        max_handoffs INTEGER NOT NULL DEFAULT 0,
        handoffs INTEGER NOT NULL DEFAULT 0,
        handoff_budget_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
        handoff_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
        reason TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        ended_at TIMESTAMPTZ
    )""")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_agent_tasks_agent ON agent_tasks(agent_id, status)")
    # Finding a task's duty. ``link_duty`` is the one writer of the column.
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_duties_task ON agent_duties(task_id)"
        " WHERE task_id IS NOT NULL"
    )


def parse(row: Any) -> dict[str, Any] | None:
    row = row_to_dict(row)
    if row:
        for key in ("steps", "projects"):
            if isinstance(row.get(key), str):
                row[key] = json.loads(row[key])
    return row


def lock_agent(conn: Any, agent_id: str) -> None:
    """The agent's row lock, first, as every duty write takes it (live or not)."""
    conn.cursor().execute("SELECT id FROM owner_agents WHERE id=%s FOR UPDATE", (agent_id,))


def lock_agent_of(conn: Any, task_id: str) -> str | None:
    """Lock the agent of ``task_id`` (first, see the module's lock order);
    its id, or None when there is no such task."""
    c = conn.cursor()
    c.execute("SELECT agent_id FROM agent_tasks WHERE id=%s", (task_id,))
    found = c.fetchone()
    if not found:
        return None
    lock_agent(conn, found["agent_id"])
    return found["agent_id"]


def lock(conn: Any, task_id: str) -> dict[str, Any] | None:
    c = conn.cursor()
    c.execute("SELECT * FROM agent_tasks WHERE id=%s FOR UPDATE", (task_id,))
    return parse(c.fetchone())


def get(task_id: str) -> dict[str, Any] | None:
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT * FROM agent_tasks WHERE id=%s", (task_id,))
        return parse(c.fetchone())


def for_agent(agent_id: str, *, open_only: bool = True, limit: int = 200) -> list[dict[str, Any]]:
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT * FROM agent_tasks WHERE agent_id=%s"
            + (" AND status='open'" if open_only else "")
            + " ORDER BY created_at,id LIMIT %s",
            (agent_id, limit),
        )
        return [parse(row) for row in c.fetchall()]


def latest_ended(agent_id: str, limit: int = 10) -> list[dict[str, Any]]:
    """The agent's ``limit`` most recently ended tasks, newest first."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT * FROM agent_tasks WHERE agent_id=%s AND status<>'open'"
            " ORDER BY ended_at DESC,id DESC LIMIT %s",
            (agent_id, limit),
        )
        return [parse(row) for row in c.fetchall()]


def count_open(agent_id: str) -> int:
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT COUNT(*) AS n FROM agent_tasks WHERE agent_id=%s AND status='open'",
                  (agent_id,))
        return int(c.fetchone()["n"])


def duty_rank(watch: dict[str, Any]) -> tuple[bool, Any, str]:
    """Which of a task's duties stands for it (the highest wins): the newest
    one that is not stopped, else the newest of all (an ended or stopped task
    still names the duty that ran it). The one rule for every reader."""
    return watch["status"] != "stopped", watch["created_at"], watch["id"]


def duties_for(task_ids: list[str]) -> dict[str, tuple[dict[str, Any], dict[str, Any]]]:
    """``{task_id: (watch, duty)}`` in one read: the duty that stands for each
    task (:func:`duty_rank`). A task never scheduled is absent."""
    from app.db import watches

    if not task_ids:
        return {}
    marks = ",".join(["%s"] * len(task_ids))
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT d.task_id AS duty_task_id, d.model AS duty_model,"
            " d.per_run_cap_usd AS duty_per_run_cap_usd, d.instruction AS duty_instruction, w.*"
            f" FROM agent_duties d JOIN watches w ON w.id=d.watch_id WHERE d.task_id IN ({marks})",
            tuple(task_ids),
        )
        found: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
        for row in c.fetchall():
            watch = watches.parse(row)
            duty = {key[5:]: watch.pop(key) for key in list(watch) if key.startswith("duty_")}
            best = found.get(duty["task_id"])
            if best is None or duty_rank(watch) > duty_rank(best[0]):
                found[duty["task_id"]] = (watch, dict(duty, watch_id=watch["id"]))
        return found


def live_duties(conn: Any, task_id: str) -> list[str]:
    """Every duty of ``task_id`` that is not stopped (at most one, by ``link_duty``)."""
    c = conn.cursor()
    c.execute(
        "SELECT d.watch_id FROM agent_duties d JOIN watches w ON w.id=d.watch_id"
        " WHERE d.task_id=%s AND w.status <> 'stopped' ORDER BY d.watch_id",
        (task_id,),
    )
    return [row["watch_id"] for row in c.fetchall()]


def open_titled(conn: Any, agent_id: str, key: str, *, other_than: str | None = None) -> str | None:
    """The id of the agent's open task whose title folds to ``key``, or None."""
    c = conn.cursor()
    c.execute("SELECT id,title FROM agent_tasks WHERE agent_id=%s AND status='open'", (agent_id,))
    for row in c.fetchall():
        if row["id"] != other_than and title_key(row["title"]) == key:
            return row["id"]
    return None


def title_key(title: str) -> str:
    """What makes two titles the same task: case and spacing folded."""
    return " ".join(str(title or "").split()).casefold()


TERMS = ("title", "goal", "steps", "projects", "max_handoffs", "handoff_budget_usd")


def insert(conn: Any, task_id: str, agent_id: str, terms: dict[str, Any]) -> None:
    conn.cursor().execute(
        "INSERT INTO agent_tasks (id,agent_id,title,goal,steps,projects,max_handoffs,"
        "handoff_budget_usd) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(id) DO NOTHING",
        (task_id, agent_id, terms["title"], terms["goal"], json.dumps(terms["steps"]),
         json.dumps(terms["projects"]), terms["max_handoffs"], terms["handoff_budget_usd"]),
    )


def update_terms(conn: Any, task_id: str, terms: dict[str, Any]) -> None:
    """Write the terms the owner approved on a change; the step pointer stays
    inside the new plan."""
    conn.cursor().execute(
        "UPDATE agent_tasks SET title=%s,goal=%s,steps=%s,projects=%s,max_handoffs=%s,"
        "handoff_budget_usd=%s,step=LEAST(step,%s),updated_at=NOW() WHERE id=%s",
        (terms["title"], terms["goal"], json.dumps(terms["steps"]), json.dumps(terms["projects"]),
         terms["max_handoffs"], terms["handoff_budget_usd"], len(terms["steps"]), task_id),
    )


def link_duty(conn: Any, task_id: str, watch_id: str) -> None:
    """Mark ``watch_id``'s duty as the one scheduling ``task_id``; the caller
    has checked that no other duty of the task is live."""
    c = conn.cursor()
    c.execute(
        "UPDATE agent_duties SET task_id=%s,updated_at=NOW() WHERE watch_id=%s"
        " AND (task_id IS NULL OR task_id=%s)",
        (task_id, watch_id, task_id),
    )
    if c.rowcount != 1:
        raise ValueError("The task's duty was not created; nothing was scheduled")


def end(task_id: str, status: str, reason: str, *, conn: Any = None) -> dict[str, Any] | None:
    """Close ``task_id`` as ``done`` or ``cancelled`` and stop its duty, in one
    transaction. Returns the row, or None when it does not exist. Ending an
    ended task changes nothing.

    ``conn``: the caller's transaction; every read, lock and write runs on it
    and this neither commits nor rolls back. Without it, its own transaction.
    Locks the agent's row first, then the task's, then its duties' rows (the
    module's one lock order). ``conn`` precondition: the caller holds no task,
    duty or watch row lock of this agent unless it took the agent's row lock
    first (documented, not detected)."""
    from app.db import watches

    if status not in (DONE, CANCELLED):
        raise ValueError("A task ends as done or cancelled")
    with nullcontext(conn) if conn is not None else get_db() as conn:
        c = conn.cursor()
        if lock_agent_of(conn, task_id) is None:
            return None
        task = lock(conn, task_id)
        if task["status"] != OPEN:
            return task
        # The duty stops in the same step: a run can never be admitted for an
        # ended task (reserve needs an active watch).
        watches.stop_in(c, live_duties(conn, task_id), reason)
        c.execute(
            "UPDATE agent_tasks SET status=%s,reason=%s,ended_at=NOW(),updated_at=NOW() WHERE id=%s",
            (status, reason[:200], task_id),
        )
        return lock(conn, task_id)


def record_progress(
    task_id: str, line: str, step: int | None = None, *, conn: Any = None,
) -> dict[str, Any] | None:
    """Store a run's progress line (and the step it reached) on an open task.

    ``conn``: the caller's transaction; every read, lock and write runs on it
    and this neither commits nor rolls back. Without it, its own transaction.
    Locks the agent's row first, then the task's (the module's one lock
    order). ``conn`` precondition: the caller holds no task, duty or watch row
    lock of this agent unless it took the agent's row lock first. A caller
    that holds the agent's lock on its own connection must pass it: a call
    without ``conn`` would wait on that caller's lock forever."""
    with nullcontext(conn) if conn is not None else get_db() as conn:
        lock_agent_of(conn, task_id)
        task = lock(conn, task_id)
        if not task or task["status"] != OPEN:
            return None
        reached = task["step"] if step is None else min(max(step, 0), len(task.get("steps") or []))
        c = conn.cursor()
        c.execute(
            "UPDATE agent_tasks SET progress=%s,progress_at=NOW(),step=%s,updated_at=NOW()"
            " WHERE id=%s",
            (line[:PROGRESS_MAX], reached, task_id),
        )
        return lock(conn, task_id)


def claim_handoff(task_id: str, project_id: str, *, conn: Any = None) -> dict[str, Any]:
    """Count one hand-off to ``project_id``. ValueError (nothing counted) unless
    the agent is live, the task is open with an active duty (not paused or
    stopped), the owner named that project when confirming, a hand-off is
    left and budget remains.

    ``conn``: the caller's transaction (the session the hand-off pays for
    commits with the count); every read, lock and write runs on it and this
    neither commits nor rolls back. Without it, its own transaction.

    Locks the agent's row first, then the task's row, then the task's active
    duty (its ``agent_duties`` and ``watches`` rows): the module's one lock
    order. ``conn`` precondition: the caller holds no task, duty or watch row
    lock of this agent unless it took the agent's row lock first (documented,
    not detected; breaking it risks a deadlock with a change, an end or a
    retire)."""
    from app.db.agent_duties import lock_live_agent

    with nullcontext(conn) if conn is not None else get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT agent_id FROM agent_tasks WHERE id=%s", (task_id,))
        found = c.fetchone()
        if not found:
            raise ValueError("The task is not open")
        try:
            lock_live_agent(conn, found["agent_id"])  # First, as retire takes it.
        except ValueError:
            raise ValueError("The agent was retired; the task hands off no work") from None
        task = lock(conn, task_id)
        if not task or task["status"] != OPEN:
            raise ValueError("The task is not open")
        c.execute(
            "SELECT 1 FROM agent_duties d JOIN watches w ON w.id=d.watch_id"
            # Locked (after the task, as ``end`` orders them): a pause that
            # commits first is seen; one that comes later waits for this claim.
            " WHERE d.task_id=%s AND w.status='active' FOR UPDATE",
            (task_id,),
        )
        if not c.fetchone():
            raise ValueError("The task is paused or not scheduled; it hands off no work")
        if project_id not in {p.get("id") for p in task.get("projects") or []}:
            raise ValueError("That project was not named when the owner confirmed the task")
        if task["handoffs"] >= task["max_handoffs"]:
            raise ValueError(f"The task has used all {task['max_handoffs']} of its hand-offs")
        if task["handoff_cost_usd"] >= task["handoff_budget_usd"]:
            raise ValueError("The task's hand-off budget is spent")
        c.execute(
            "UPDATE agent_tasks SET handoffs=handoffs+1,updated_at=NOW() WHERE id=%s RETURNING *",
            (task_id,),
        )
        return parse(c.fetchone())


def record_report(
    task_id: str, line: str | None, cost_usd: float, *, conn: Any = None,
) -> dict[str, Any] | None:
    """A hand-off's cost and its report line on an open task, in one update;
    None (nothing recorded) when the task is not open.

    ``conn``: the caller's transaction (with the receipt that dedupes a report
    delivered twice); this neither commits nor rolls back on it. Without it,
    its own transaction. Locks the agent's row first, then the task's (the
    module's one lock order). ``conn`` precondition: the caller holds no
    task, duty or watch row lock of this agent unless it took the agent's row
    lock first (documented, not detected)."""
    with nullcontext(conn) if conn is not None else get_db() as conn:
        c = conn.cursor()
        if lock_agent_of(conn, task_id) is None:
            return None
        c.execute(
            "UPDATE agent_tasks SET handoff_cost_usd=handoff_cost_usd+%s,"
            "progress=COALESCE(%s::text,progress),progress_at=CASE WHEN %s::text IS NULL THEN progress_at"
            " ELSE NOW() END,updated_at=NOW() WHERE id=%s AND status='open' RETURNING *",
            (max(float(cost_usd), 0.0), line[:PROGRESS_MAX] if line else None,
             line[:PROGRESS_MAX] if line else None, task_id),
        )
        return parse(c.fetchone())

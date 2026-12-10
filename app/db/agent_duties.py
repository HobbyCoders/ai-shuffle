"""What a ``work`` watch (a duty) runs: one row beside its watch.

The watches table is never ALTERed (see ``app.db.watches.create_schema``), so
the run instruction, model and per-run cap live here, keyed by the watch id.
The duty's capabilities are NOT stored here: their one copy is the watch row's
``permissions.capabilities``, which the work-run ceiling reads
(``app.core.watches.metadata``). ``agent_id`` is a plain reference to the
owning agent; this module never resolves it. ``task_id`` stays NULL until
multi-run tasks exist.

``kind`` is ``ordinary`` or ``brief``: the agent's morning brief (#2261 S9),
at most one per agent among duties that are not stopped. It is marked here,
never inferred from the description.
"""

from __future__ import annotations

from typing import Any

from app.db.base import get_db, row_to_dict

KIND_ORDINARY = "ordinary"
KIND_BRIEF = "brief"
KINDS = (KIND_ORDINARY, KIND_BRIEF)
AGENT_GONE = "Your agent was retired, so this duty was not created"
ONE_BRIEF = "Your agent already has a morning brief; change it instead (replace_watch_id {id})"


def create_schema(cursor: Any) -> None:
    cursor.execute("""CREATE TABLE IF NOT EXISTS agent_duties (
        watch_id TEXT PRIMARY KEY REFERENCES watches(id) ON DELETE CASCADE,
        agent_id TEXT NOT NULL, instruction TEXT NOT NULL, model TEXT NOT NULL,
        per_run_cap_usd DOUBLE PRECISION NOT NULL, task_id TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""")
    # Added by S9 to a table that already shipped: no catalog probe, so it
    # also runs in the private search_path schemas of worker snapshots.
    cursor.execute(
        "ALTER TABLE agent_duties ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'ordinary'"
    )
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_agent_duties_agent ON agent_duties(agent_id)")


def lock_live_agent(conn: Any, agent_id: str) -> None:
    """Lock agent ``agent_id`` in the caller's transaction; ValueError unless it is live.

    Every duty insert takes this first (before connector and watch locks, the
    order ``owner_agents.retire`` takes them), so a duty approved at the same
    moment as a retire either commits before the retire, which then stops it,
    or sees the agent retired and is not created.
    """
    c = conn.cursor()
    c.execute(
        "SELECT set_aside_at,conversation_session_id FROM owner_agents WHERE id=%s FOR UPDATE",
        (agent_id,),
    )
    row = row_to_dict(c.fetchone())
    if not row or row.get("set_aside_at") or not row.get("conversation_session_id"):
        raise ValueError(AGENT_GONE)


def create(conn: Any, watch_id: str, duty: dict[str, Any]) -> None:
    """Insert in the caller's transaction, so a watch never exists without its duty.

    The one writer of duty rows: the agent must still be live, and a brief is
    refused while the agent has another brief that is not stopped (a
    replacement stops the old one first, in the same transaction).
    """
    kind = duty.get("kind") or KIND_ORDINARY
    if kind not in KINDS:
        raise ValueError("Unknown duty kind")
    lock_live_agent(conn, duty["agent_id"])
    c = conn.cursor()
    if kind == KIND_BRIEF:
        c.execute(
            "SELECT d.watch_id FROM agent_duties d JOIN watches w ON w.id=d.watch_id"
            " WHERE d.agent_id=%s AND d.kind=%s AND w.status <> 'stopped' AND d.watch_id <> %s",
            (duty["agent_id"], KIND_BRIEF, watch_id),
        )
        other = c.fetchone()
        if other:
            raise ValueError(ONE_BRIEF.format(id=other["watch_id"]))
    c.execute(
        "INSERT INTO agent_duties (watch_id,agent_id,instruction,model,per_run_cap_usd,kind)"
        " VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT(watch_id) DO NOTHING",
        (watch_id, duty["agent_id"], duty["instruction"], duty["model"], duty["per_run_cap_usd"],
         kind),
    )


def get(watch_id: str) -> dict[str, Any] | None:
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT * FROM agent_duties WHERE watch_id=%s", (watch_id,))
        return row_to_dict(c.fetchone())


def brief_watch_id(agent_id: str, *, active_only: bool = False) -> str | None:
    """The watch id of the agent's brief that is not stopped (only an active one
    with ``active_only``), or None."""
    status = "w.status='active'" if active_only else "w.status <> 'stopped'"
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT d.watch_id FROM agent_duties d JOIN watches w ON w.id=d.watch_id"
            f" WHERE d.agent_id=%s AND d.kind=%s AND {status} ORDER BY w.created_at DESC LIMIT 1",
            (agent_id, KIND_BRIEF),
        )
        row = c.fetchone()
        return row["watch_id"] if row else None


def for_watches(watch_ids: list[str]) -> dict[str, dict[str, Any]]:
    if not watch_ids:
        return {}
    with get_db() as conn:
        c = conn.cursor()
        marks = ",".join(["%s"] * len(watch_ids))
        c.execute(f"SELECT * FROM agent_duties WHERE watch_id IN ({marks})", tuple(watch_ids))
        return {row["watch_id"]: row for row in map(row_to_dict, c.fetchall())}

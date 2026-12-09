"""What a ``work`` watch (a duty) runs: one row beside its watch.

The watches table is never ALTERed (see ``app.db.watches.create_schema``), so
the run instruction, model, capabilities and per-run cap live here, keyed by
the watch id. ``agent_id`` is a plain reference to the owning agent; this
module never resolves it. ``task_id`` stays NULL until multi-run tasks exist.
"""

from __future__ import annotations

import json
from typing import Any

from app.core.watch_values import encode
from app.db.base import get_db, row_to_dict


def create_schema(cursor: Any) -> None:
    cursor.execute("""CREATE TABLE IF NOT EXISTS agent_duties (
        watch_id TEXT PRIMARY KEY REFERENCES watches(id) ON DELETE CASCADE,
        agent_id TEXT NOT NULL, instruction TEXT NOT NULL, model TEXT NOT NULL,
        capabilities JSONB NOT NULL DEFAULT '[]',
        per_run_cap_usd DOUBLE PRECISION NOT NULL, task_id TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_agent_duties_agent ON agent_duties(agent_id)")


def _parse(row: Any) -> dict[str, Any] | None:
    row = row_to_dict(row)
    if row and isinstance(row.get("capabilities"), str):
        row["capabilities"] = json.loads(row["capabilities"])
    return row


def create(conn: Any, watch_id: str, duty: dict[str, Any]) -> None:
    """Insert in the caller's transaction, so a watch never exists without its duty."""
    conn.cursor().execute(
        "INSERT INTO agent_duties (watch_id,agent_id,instruction,model,capabilities,"
        "per_run_cap_usd) VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT(watch_id) DO NOTHING",
        (
            watch_id, duty["agent_id"], duty["instruction"], duty["model"],
            encode(duty["capabilities"]), duty["per_run_cap_usd"],
        ),
    )


def get(watch_id: str) -> dict[str, Any] | None:
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT * FROM agent_duties WHERE watch_id=%s", (watch_id,))
        return _parse(c.fetchone())


def for_watches(watch_ids: list[str]) -> dict[str, dict[str, Any]]:
    if not watch_ids:
        return {}
    with get_db() as conn:
        c = conn.cursor()
        marks = ",".join(["%s"] * len(watch_ids))
        c.execute(f"SELECT * FROM agent_duties WHERE watch_id IN ({marks})", tuple(watch_ids))
        return {row["watch_id"]: row for row in map(_parse, c.fetchall())}

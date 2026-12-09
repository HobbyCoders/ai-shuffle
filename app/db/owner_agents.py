"""The owner's always-on agent: one row on the worker it lives on.

Rows exist only after the owner explicitly creates the agent (issue #2261);
nothing here seeds one. Duties and posts reference ``owner_agents.id``, never
the conversation session, so a deleted conversation is replaced without losing
them. The table is local to the agent's home worker; other workers read the
display copy published as the ``agent_directory:<device_id>`` setting.
"""

from __future__ import annotations

import uuid
from typing import Any

from app.db.base import get_db, row_to_dict

DEFAULT_NAME = "Agent"
DEFAULT_QUIET_START = "22:00"
DEFAULT_QUIET_END = "07:00"
DEFAULT_DAILY_CAP_USD = 5.0
OWNER = "admin"


def create_schema(cursor: Any) -> None:
    cursor.execute("""CREATE TABLE IF NOT EXISTS owner_agents (
        id TEXT PRIMARY KEY,
        owner TEXT NOT NULL,
        profile_id TEXT NOT NULL,
        name TEXT NOT NULL DEFAULT 'Agent',
        conversation_session_id TEXT,
        home_device_id TEXT NOT NULL,
        quiet_start TEXT NOT NULL DEFAULT '22:00',
        quiet_end TEXT NOT NULL DEFAULT '07:00',
        triage_model TEXT,
        draft_model TEXT,
        daily_cap_usd DOUBLE PRECISION NOT NULL DEFAULT 5.0,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""")
    # One agent per owner in this pass. Drop this index to allow more.
    cursor.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_owner_agents_one_per_owner ON owner_agents(owner)"
    )


def get(agent_id: str) -> dict[str, Any] | None:
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT * FROM owner_agents WHERE id=%s", (agent_id,))
        return row_to_dict(c.fetchone())


def is_claim(row: dict[str, Any] | None) -> bool:
    """A row whose creation has not finished: it has no conversation yet.

    Creation first inserts this claim, then asks every other worker whether it
    holds an agent, and only then gives the row its conversation. Nothing but
    creation acts on a claim.
    """
    return bool(row) and not row.get("conversation_session_id")


def get_for_owner(owner: str = OWNER) -> dict[str, Any] | None:
    """The owner's agent on this worker; None when there is none or only a claim."""
    row = get_any_for_owner(owner)
    return None if is_claim(row) else row


def get_any_for_owner(owner: str = OWNER) -> dict[str, Any] | None:
    """The owner's row here, a creation claim included."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT * FROM owner_agents WHERE owner=%s", (owner,))
        return row_to_dict(c.fetchone())


def claim(
    *, profile_id: str, home_device_id: str, name: str = DEFAULT_NAME, owner: str = OWNER,
) -> dict[str, Any]:
    """Insert a creation claim (no conversation), or return the row already here."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "INSERT INTO owner_agents (id,owner,profile_id,name,home_device_id) "
            "VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            (str(uuid.uuid4()), owner, profile_id, name, home_device_id),
        )
        c.execute("SELECT * FROM owner_agents WHERE owner=%s", (owner,))
        return row_to_dict(c.fetchone())


def finish_claim(agent_id: str, session_id: str, profile_id: str) -> bool:
    """Give a claim its conversation; False when the claim is gone or finished."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE owner_agents SET conversation_session_id=%s,profile_id=%s,updated_at=NOW() "
            "WHERE id=%s AND conversation_session_id IS NULL", (session_id, profile_id, agent_id),
        )
        return c.rowcount == 1


def drop_claim(agent_id: str) -> None:
    """Delete an unfinished claim; a finished agent row is never deleted here."""
    with get_db() as conn:
        conn.cursor().execute(
            "DELETE FROM owner_agents WHERE id=%s AND conversation_session_id IS NULL", (agent_id,),
        )


def lock(agent_id: str, conn: Any) -> dict[str, Any] | None:
    """The agent row, locked for the caller's transaction."""
    c = conn.cursor()
    c.execute("SELECT * FROM owner_agents WHERE id=%s FOR UPDATE", (agent_id,))
    return row_to_dict(c.fetchone())

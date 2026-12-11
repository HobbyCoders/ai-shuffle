"""The owner's always-on agent: one row on the worker it lives on.

Rows exist only after the owner explicitly creates the agent (issue #2261);
nothing here seeds one. Duties and posts reference ``owner_agents.id``, never
the conversation session, so a deleted conversation is replaced without losing
them. The table is local to the agent's home worker; other workers read the
display copy published as the ``agent_directory:<device_id>`` setting.

A row whose ``set_aside_at`` is set lost to an earlier agent after two
accounts merged. Setting aside is permanent: the row and its chat are kept,
but every reader here treats this worker as holding no agent.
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
        set_aside_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""")
    # One live row (a claim or an agent) per owner. Set-aside rows don't
    # count, so the owner can create again on a worker that holds one.
    cursor.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_owner_agents_one_live_per_owner "
        "ON owner_agents(owner) WHERE set_aside_at IS NULL"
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
    """The owner's agent here; None when there is none, only a claim, or it was set aside."""
    row = get_any_for_owner(owner)
    return None if is_claim(row) else row


def get_any_for_owner(owner: str = OWNER) -> dict[str, Any] | None:
    """The owner's live row here (a claim or an agent); set-aside rows are skipped."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT * FROM owner_agents WHERE owner=%s AND set_aside_at IS NULL", (owner,))
        return row_to_dict(c.fetchone())


def claim(
    *, profile_id: str, home_device_id: str, name: str = DEFAULT_NAME, owner: str = OWNER,
) -> dict[str, Any]:
    """Insert a creation claim (no conversation), or return the live row already here."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "INSERT INTO owner_agents (id,owner,profile_id,name,home_device_id) "
            "VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            (str(uuid.uuid4()), owner, profile_id, name, home_device_id),
        )
        c.execute("SELECT * FROM owner_agents WHERE owner=%s AND set_aside_at IS NULL", (owner,))
        return row_to_dict(c.fetchone())


def finish_claim(agent_id: str, session_id: str, profile_id: str, conn: Any) -> bool:
    """Give a claim its conversation in the caller's transaction; False when it is gone."""
    c = conn.cursor()
    c.execute(
        "UPDATE owner_agents SET conversation_session_id=%s,profile_id=%s,updated_at=NOW() "
        "WHERE id=%s AND conversation_session_id IS NULL AND set_aside_at IS NULL",
        (session_id, profile_id, agent_id),
    )
    return c.rowcount == 1


def drop_claim(agent_id: str) -> None:
    """Delete an unfinished claim; a finished agent row is never deleted here."""
    with get_db() as conn:
        conn.cursor().execute(
            "DELETE FROM owner_agents WHERE id=%s AND conversation_session_id IS NULL", (agent_id,),
        )


def set_aside(agent_id: str) -> bool:
    """Set a finished agent aside for good; True when this call did it."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE owner_agents SET set_aside_at=NOW(),updated_at=NOW() "
            "WHERE id=%s AND set_aside_at IS NULL AND conversation_session_id IS NOT NULL",
            (agent_id,),
        )
        return c.rowcount == 1


def retire(agent_id: str, reason: str) -> dict[str, Any] | None:
    """The owner retires agent ``agent_id``: all of it in one transaction, or nothing.

    Sets the agent aside, stops every duty it owns that is not stopped yet
    (``watches.stop_in``: its pending events are cancelled, ``reason`` is
    shown on it) and deletes its undelivered posts. A failure anywhere rolls
    all of it back, so the agent stays live and asking again redoes the lot.
    Returns ``{"stopped": [watch ids], "dropped": n}``, or None when the
    agent is not live (already retired or set aside, or a claim).

    Lock order: the agent row, then the duties' connectors and watch rows
    (``stop_in``'s fixed order), then the post rows. A delivery holding a
    post row finishes first; a post it marked posted is kept.
    """
    from app.db import agent_actions, watches

    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE owner_agents SET set_aside_at=NOW(),updated_at=NOW() "
            "WHERE id=%s AND set_aside_at IS NULL AND conversation_session_id IS NOT NULL",
            (agent_id,),
        )
        if c.rowcount != 1:
            return None
        c.execute("SELECT watch_id FROM agent_duties WHERE agent_id=%s ORDER BY watch_id", (agent_id,))
        stopped = watches.stop_in(c, [row["watch_id"] for row in c.fetchall()], reason)
        c.execute("DELETE FROM agent_posts WHERE agent_id=%s AND status <> 'posted'", (agent_id,))
        dropped = c.rowcount
        # A release cut short is closed with the agent: it is never alerted.
        c.execute(
            "UPDATE agent_post_releases SET announced_at=NOW() WHERE agent_id=%s AND announced_at IS NULL",
            (agent_id,),
        )
        # Its actions nothing was sent for are cancelled with it (a send
        # already executing finishes; an unsure one stays as the record).
        cancelled = agent_actions.cancel_open_in(c, agent_id)
        return {"stopped": stopped, "dropped": dropped, "cancelled": cancelled}


#: Columns the owner changes by talking (``app.core.agent_settings`` validates them).
SETTINGS = ("name", "quiet_start", "quiet_end", "triage_model", "draft_model", "daily_cap_usd")


def update_settings(
    agent_id: str, values: dict[str, Any], *, expect_cap: float | None = None,
) -> dict[str, Any] | None:
    """Write already-validated settings to the live agent; the updated row, or None.

    None when the agent is gone, set aside or still a claim, or, with
    ``expect_cap``, when its daily cap is no longer that amount (a raise the
    owner approved from one amount never lands on a cap that moved meanwhile).
    """
    if not values or not set(values) <= set(SETTINGS):
        raise ValueError("Unknown agent setting")
    columns = [key for key in SETTINGS if key in values]
    sql = ("UPDATE owner_agents SET " + ",".join(f"{key}=%s" for key in columns)
           + ",updated_at=NOW() WHERE id=%s AND set_aside_at IS NULL"
           " AND conversation_session_id IS NOT NULL")
    params: list[Any] = [values[key] for key in columns] + [agent_id]
    if expect_cap is not None:
        sql += " AND daily_cap_usd=%s"
        params.append(expect_cap)
    with get_db() as conn:
        c = conn.cursor()
        c.execute(sql, tuple(params))
        if c.rowcount != 1:
            return None
        c.execute("SELECT * FROM owner_agents WHERE id=%s", (agent_id,))
        return row_to_dict(c.fetchone())


def lock(agent_id: str, conn: Any) -> dict[str, Any] | None:
    """The agent row, locked for the caller's transaction."""
    c = conn.cursor()
    c.execute("SELECT * FROM owner_agents WHERE id=%s FOR UPDATE", (agent_id,))
    return row_to_dict(c.fetchone())

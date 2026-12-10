"""Outbox of messages the owner's agent posts into its conversation.

A post is written here first and delivered by ``app.core.agent_poster`` as a
``system.note`` (subtype ``agent_post``) under its stable ``event_id``, so a
restart or retry never shows it twice. Status: ``pending`` (waiting for
delivery), ``held`` (kept back during quiet hours) or ``posted``. No foreign
keys: a deleted conversation or watch must not block saving a post.
"""

from __future__ import annotations

import json
import uuid
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import Any

from app.db.base import get_db, parse_jsonb, row_to_dict

PENDING = "pending"
HELD = "held"
POSTED = "posted"
STATUSES = (PENDING, HELD, POSTED)
EVENT_ID_PREFIX = "agent-post:"
MAX_TEXT_CHARS = 20000


def create_schema(cursor: Any) -> None:
    cursor.execute("""CREATE TABLE IF NOT EXISTS agent_posts (
        id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL,
        watch_id TEXT,
        run_session_id TEXT,
        trigger TEXT,
        text TEXT NOT NULL,
        duration_ms BIGINT,
        cost_usd DOUBLE PRECISION,
        status TEXT NOT NULL DEFAULT 'pending',
        proposed_actions JSONB,
        task_id TEXT,
        event_id TEXT NOT NULL UNIQUE,
        session_id TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        posted_at TIMESTAMPTZ
    )""")
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_posts_undelivered "
        "ON agent_posts(agent_id, created_at) WHERE status <> 'posted'"
    )


def event_id_for(post_id: str) -> str:
    return EVENT_ID_PREFIX + post_id


def parse(row: Any) -> dict[str, Any] | None:
    row = row_to_dict(row)
    if row and row.get("proposed_actions") is not None:
        row["proposed_actions"] = parse_jsonb(row["proposed_actions"])
    return row


def insert(
    agent_id: str, text: str, *, post_id: str | None = None, watch_id: str | None = None,
    run_session_id: str | None = None, trigger: str | None = None,
    duration_ms: int | None = None, cost_usd: float | None = None,
    proposed_actions: Any = None, task_id: str | None = None,
) -> str:
    """Save a pending post; the same ``post_id`` twice keeps the first one."""
    pid = post_id or str(uuid.uuid4())
    # The enqueue moment, to the microsecond: posts are delivered in this
    # order, and NOW() is one value for a whole transaction.
    created_at = datetime.now(timezone.utc)
    with get_db() as conn:
        conn.cursor().execute(
            "INSERT INTO agent_posts (id,agent_id,watch_id,run_session_id,trigger,text,"
            "duration_ms,cost_usd,proposed_actions,task_id,event_id,created_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            (pid, agent_id, watch_id, run_session_id, trigger, text[:MAX_TEXT_CHARS],
             duration_ms, cost_usd,
             None if proposed_actions is None else json.dumps(proposed_actions),
             task_id, event_id_for(pid), created_at),
        )
    return pid


def get(post_id: str, *, _conn: Any = None) -> dict[str, Any] | None:
    with (nullcontext(_conn) if _conn is not None else get_db()) as conn:
        c = conn.cursor()
        c.execute("SELECT * FROM agent_posts WHERE id=%s", (post_id,))
        return parse(c.fetchone())


def lock(post_id: str, conn: Any) -> dict[str, Any] | None:
    """The post, locked for the caller's transaction."""
    c = conn.cursor()
    c.execute("SELECT * FROM agent_posts WHERE id=%s FOR UPDATE", (post_id,))
    return parse(c.fetchone())


def undelivered(agent_id: str, status: str = PENDING, limit: int = 32) -> list[dict[str, Any]]:
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT * FROM agent_posts WHERE agent_id=%s AND status=%s "
            "ORDER BY created_at, id LIMIT %s", (agent_id, status, limit),
        )
        return [parse(row) for row in c.fetchall()]


def count(agent_id: str, status: str) -> int:
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT COUNT(*) AS n FROM agent_posts WHERE agent_id=%s AND status=%s",
            (agent_id, status),
        )
        return int(c.fetchone()["n"])


def hold_pending(agent_id: str) -> int:
    """Move every pending post to held (quiet hours)."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE agent_posts SET status='held' WHERE agent_id=%s AND status='pending'",
            (agent_id,),
        )
        return c.rowcount


def release_held(agent_id: str) -> int:
    """Move every held post back to pending so the poster delivers it."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE agent_posts SET status='pending' WHERE agent_id=%s AND status='held'",
            (agent_id,),
        )
        return c.rowcount


def mark_posted(post_id: str, session_id: str, conn: Any) -> bool:
    """Record delivery inside the caller's event transaction; False if already posted."""
    c = conn.cursor()
    c.execute(
        "UPDATE agent_posts SET status='posted',session_id=%s,posted_at=NOW() "
        "WHERE id=%s AND status='pending'", (session_id, post_id),
    )
    return c.rowcount > 0

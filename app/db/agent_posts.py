"""Outbox of messages the owner's agent posts into its conversation.

A post is written here first and delivered by ``app.core.agent_poster`` as a
``system.note`` (subtype ``agent_post``) under its stable ``event_id``, so a
restart or retry never shows it twice. Status: ``pending`` (waiting for
delivery), ``held`` (kept back during quiet hours, and after them until the
morning brief is ready) or ``posted``. No foreign keys: a deleted
conversation or watch must not block saving a post.

``kind`` is ``post`` or ``brief`` (the morning brief's own post). Held posts
leave ``held`` only through :func:`release`, which gives them one
``agent_post_releases`` row: they are delivered brief first, then in the
order they were made, and the release's one phone alert is raised once all
of them are posted (``announced_at``).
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
KIND_POST = "post"
KIND_BRIEF = "brief"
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
    # Added by S9 to a table that already shipped (no catalog probe).
    cursor.execute("ALTER TABLE agent_posts ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'post'")
    cursor.execute("ALTER TABLE agent_posts ADD COLUMN IF NOT EXISTS release_id TEXT")
    cursor.execute("ALTER TABLE agent_posts ADD COLUMN IF NOT EXISTS released_at TIMESTAMPTZ")
    cursor.execute("""CREATE TABLE IF NOT EXISTS agent_post_releases (
        id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        announced_at TIMESTAMPTZ
    )""")
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_post_releases_open "
        "ON agent_post_releases(agent_id) WHERE announced_at IS NULL"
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
    proposed_actions: Any = None, task_id: str | None = None, kind: str = KIND_POST,
) -> str:
    """Save a post; the same ``post_id`` twice keeps the first one.

    A brief's post is saved ``held``: it is only ever delivered through a
    release, ahead of the posts held with it.
    """
    if kind not in (KIND_POST, KIND_BRIEF):
        raise ValueError("Unknown post kind")
    pid = post_id or str(uuid.uuid4())
    # The enqueue moment, to the microsecond: posts are delivered in this
    # order, and NOW() is one value for a whole transaction.
    created_at = datetime.now(timezone.utc)
    with get_db() as conn:
        conn.cursor().execute(
            "INSERT INTO agent_posts (id,agent_id,watch_id,run_session_id,trigger,text,"
            "duration_ms,cost_usd,proposed_actions,task_id,event_id,created_at,kind,status) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            (pid, agent_id, watch_id, run_session_id, trigger, text[:MAX_TEXT_CHARS],
             duration_ms, cost_usd,
             None if proposed_actions is None else json.dumps(proposed_actions),
             task_id, event_id_for(pid), created_at, kind,
             HELD if kind == KIND_BRIEF else PENDING),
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


#: Delivery order: released posts before unreleased ones, earlier releases
#: first, the brief first within its release, then the order they were made.
DELIVERY_ORDER = (
    "CASE WHEN released_at IS NULL THEN 1 ELSE 0 END, released_at, release_id, "
    "CASE WHEN kind='brief' THEN 0 ELSE 1 END, created_at, id"
)


def undelivered(agent_id: str, status: str = PENDING, limit: int = 32) -> list[dict[str, Any]]:
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT * FROM agent_posts WHERE agent_id=%s AND status=%s "
            f"ORDER BY {DELIVERY_ORDER} LIMIT %s", (agent_id, status, limit),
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


def release(agent_id: str) -> str | None:
    """Release every held post of the agent; the new release's id, or None.

    A post held back again in the middle of its release (quiet hours came
    back) keeps that release, so the release still ends, and is announced,
    only once all of its posts are posted. The others form one new release.
    One transaction: the release row and the posts moving to pending commit
    together, so a restart finds either all of them released or none. Only
    ``agent_poster.run_once`` calls this, once its release rule allows it.
    """
    release_id = str(uuid.uuid4())
    # To the microsecond, as posts are: ``releases_to_announce`` orders by it.
    now = datetime.now(timezone.utc)
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE agent_posts SET status='pending',release_id=COALESCE(release_id,%s),"
            "released_at=COALESCE(released_at,%s) WHERE agent_id=%s AND status='held'",
            (release_id, now, agent_id),
        )
        if c.rowcount == 0:
            return None
        c.execute("SELECT 1 FROM agent_posts WHERE release_id=%s LIMIT 1", (release_id,))
        if c.fetchone() is None:
            return None  # Only posts resuming their own release.
        c.execute(
            "INSERT INTO agent_post_releases (id,agent_id,created_at) VALUES (%s,%s,%s)",
            (release_id, agent_id, now),
        )
    return release_id


def releases_to_announce(agent_id: str) -> list[dict[str, Any]]:
    """Releases not announced yet whose every post is posted, oldest first.

    Each with ``shown`` (posts that put a card in the conversation, i.e. have
    an event) and ``brief`` (whether one of them is the morning brief).
    """
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT r.id FROM agent_post_releases r WHERE r.agent_id=%s AND r.announced_at IS NULL"
            " AND NOT EXISTS (SELECT 1 FROM agent_posts p WHERE p.release_id=r.id"
            " AND p.status <> 'posted') ORDER BY r.created_at, r.id",
            (agent_id,),
        )
        ids = [row["id"] for row in c.fetchall()]
        result = []
        for release_id in ids:
            c.execute(
                "SELECT p.kind FROM agent_posts p JOIN session_events e ON e.id=p.event_id"
                " WHERE p.release_id=%s",
                (release_id,),
            )
            kinds = [row["kind"] for row in c.fetchall()]
            result.append({"id": release_id, "shown": len(kinds), "brief": KIND_BRIEF in kinds})
        return result


def mark_announced(release_ids: list[str]) -> None:
    """Close these releases together: a restart finds all of them open or none."""
    if not release_ids:
        return
    marks = ",".join(["%s"] * len(release_ids))
    with get_db() as conn:
        conn.cursor().execute(
            f"UPDATE agent_post_releases SET announced_at=NOW() WHERE id IN ({marks})"
            " AND announced_at IS NULL",
            tuple(release_ids),
        )


def announced_since(agent_id: str, since: datetime) -> bool:
    """Whether a release of the agent was announced at or after ``since``."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT 1 FROM agent_post_releases WHERE agent_id=%s AND announced_at>=%s LIMIT 1",
            (agent_id, since),
        )
        return c.fetchone() is not None


def mark_posted(post_id: str, session_id: str, conn: Any) -> bool:
    """Record delivery inside the caller's event transaction; False if already posted."""
    c = conn.cursor()
    c.execute(
        "UPDATE agent_posts SET status='posted',session_id=%s,posted_at=NOW() "
        "WHERE id=%s AND status='pending'", (session_id, post_id),
    )
    return c.rowcount > 0

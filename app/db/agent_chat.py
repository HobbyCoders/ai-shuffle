"""The owner agent's linked chat: the link, its outbox and the inbound claims.

``app.core.agent_chat`` owns the rules; this module only stores. Three
tables, local to the agent's home worker (like ``agent_posts``, in no sync
collection) and with no foreign keys (a deleted agent, post or turn must not
block a write here):

- ``agent_chat_links``: one row per linked chat (a Telegram connector and the
  owner's private chat with its bot). The owner account that linked it is
  kept, and the agent it was linked to.
- ``agent_chat_outbox``: one row per message to send to one linked chat, keyed
  by ``(link_id, kind, ref_id)``: ``post`` (an ``agent_posts`` id, made once
  the post is posted in the conversation) or ``reply`` (an inbound message
  key, made once the turn it started has settled). Its text is read at send
  time from the post or the turn, never stored twice. A row is marked
  ``sent`` right after the platform accepted it, so a restart sends each one
  once (see ``agent_chat`` for the one window that cannot be closed).
- ``agent_chat_inbound``: one row per message the owner sent in a linked
  chat, keyed by the platform's message id, so a repeated delivery of the
  same message is one turn. It records the turn the message started.
  Strangers' messages are never stored.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from app.db.base import get_db, row_to_dict

KIND_POST = "post"
KIND_REPLY = "reply"
PENDING = "pending"
SENT = "sent"
SKIPPED = "skipped"
#: How long an inbound claim and a sent outbox row are kept. Platforms repeat
#: a message within minutes or hours; a month is far past any of them.
RETENTION = timedelta(days=30)
#: How far back :func:`queue_posts` looks; well inside :data:`RETENTION`.
QUEUE_WINDOW = timedelta(days=7)
_SETTLED = ("completed", "aborted", "parked")


def create_schema(cursor: Any) -> None:
    cursor.execute("""CREATE TABLE IF NOT EXISTS agent_chat_links (
        id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL,
        connector_id TEXT NOT NULL,
        platform_chat_id TEXT NOT NULL,
        platform_user_id TEXT NOT NULL,
        linked_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""")
    cursor.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_chat_links_chat "
        "ON agent_chat_links(connector_id, platform_chat_id)"
    )
    cursor.execute("""CREATE TABLE IF NOT EXISTS agent_chat_outbox (
        link_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        ref_id TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        attempts INTEGER NOT NULL DEFAULT 0,
        next_attempt_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        sent_at TIMESTAMPTZ,
        PRIMARY KEY (link_id, kind, ref_id)
    )""")
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_chat_outbox_pending "
        "ON agent_chat_outbox(link_id, created_at) WHERE status = 'pending'"
    )
    cursor.execute("""CREATE TABLE IF NOT EXISTS agent_chat_inbound (
        connector_id TEXT NOT NULL,
        platform_chat_id TEXT NOT NULL,
        message_id TEXT NOT NULL,
        link_id TEXT,
        turn_id TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (connector_id, platform_chat_id, message_id)
    )""")


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Links
# ---------------------------------------------------------------------------

def link(agent_id: str, connector_id: str, platform_chat_id: str,
         platform_user_id: str) -> tuple[dict[str, Any], bool]:
    """Link the chat to ``agent_id``: ``(row, created)``. An existing link is kept.

    A new link starts after the posts already posted: they are marked
    ``skipped`` for it in the same transaction, so the chat gets only what
    is posted after this commits (decided by the rows, not by clocks).
    """
    import uuid

    link_id = str(uuid.uuid4())
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "INSERT INTO agent_chat_links (id,agent_id,connector_id,platform_chat_id,platform_user_id) "
            "VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            (link_id, agent_id, connector_id, platform_chat_id, platform_user_id),
        )
        created = c.rowcount == 1
        if created:
            now = _now()
            c.execute(
                "INSERT INTO agent_chat_outbox (link_id,kind,ref_id,status,created_at,sent_at) "
                "SELECT %s,%s,id,'skipped',%s,%s FROM agent_posts WHERE agent_id=%s "
                "AND status='posted' ON CONFLICT DO NOTHING",
                (link_id, KIND_POST, now, now, agent_id),
            )
        c.execute(
            "SELECT * FROM agent_chat_links WHERE connector_id=%s AND platform_chat_id=%s",
            (connector_id, platform_chat_id),
        )
        return row_to_dict(c.fetchone()), created


def get_link(connector_id: str, platform_chat_id: str) -> dict[str, Any] | None:
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT * FROM agent_chat_links WHERE connector_id=%s AND platform_chat_id=%s",
            (connector_id, platform_chat_id),
        )
        return row_to_dict(c.fetchone())


def connector_linked(connector_id: str) -> bool:
    """Whether any chat of this connector is linked."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT 1 FROM agent_chat_links WHERE connector_id=%s LIMIT 1", (connector_id,))
        return c.fetchone() is not None


def links() -> list[dict[str, Any]]:
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT * FROM agent_chat_links ORDER BY linked_at, id")
        return [row_to_dict(row) for row in c.fetchall()]


def unlink(link_id: str) -> bool:
    """Remove a link and everything still waiting to go to it, together.

    One transaction: a restart finds the link with its outbox or neither.
    Its inbound claims stay until :func:`sweep`, so a repeat of the message
    that unlinked it is still known.
    """
    with get_db() as conn:
        c = conn.cursor()
        c.execute("DELETE FROM agent_chat_links WHERE id=%s", (link_id,))
        removed = c.rowcount == 1
        c.execute("DELETE FROM agent_chat_outbox WHERE link_id=%s", (link_id,))
        return removed


# ---------------------------------------------------------------------------
# Inbound claims
# ---------------------------------------------------------------------------

def claim_message(connector_id: str, platform_chat_id: str, message_id: str,
                  link_id: str | None) -> bool:
    """Claim one platform message; False when it was claimed before (a repeat).

    One insert decides, so of concurrent deliveries exactly one goes on.
    """
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "INSERT INTO agent_chat_inbound (connector_id,platform_chat_id,message_id,link_id,created_at) "
            "VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            (connector_id, platform_chat_id, message_id, link_id, _now()),
        )
        return c.rowcount == 1


def release_message(connector_id: str, platform_chat_id: str, message_id: str) -> None:
    """Forget a claim whose message never reached the agent, so a repeat can."""
    with get_db() as conn:
        conn.cursor().execute(
            "DELETE FROM agent_chat_inbound WHERE connector_id=%s AND platform_chat_id=%s "
            "AND message_id=%s AND turn_id IS NULL",
            (connector_id, platform_chat_id, message_id),
        )


def set_turn(connector_id: str, platform_chat_id: str, message_id: str, turn_id: str) -> None:
    with get_db() as conn:
        conn.cursor().execute(
            "UPDATE agent_chat_inbound SET turn_id=%s WHERE connector_id=%s "
            "AND platform_chat_id=%s AND message_id=%s",
            (turn_id, connector_id, platform_chat_id, message_id),
        )


def inbound_key(platform_chat_id: str, message_id: str) -> str:
    """The outbox ``ref_id`` of the reply to one inbound message."""
    return f"{platform_chat_id}:{message_id}"


def get_inbound(connector_id: str, ref_id: str) -> dict[str, Any] | None:
    chat, _, message_id = ref_id.rpartition(":")
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT * FROM agent_chat_inbound WHERE connector_id=%s AND platform_chat_id=%s "
            "AND message_id=%s",
            (connector_id, chat, message_id),
        )
        return row_to_dict(c.fetchone())


# ---------------------------------------------------------------------------
# Outbox
# ---------------------------------------------------------------------------

def queue_posts(link_row: dict[str, Any]) -> int:
    """Queue each post of the link's agent posted since it was linked, in posting order.

    Only posted posts: a held one is queued when its release posts it. A
    post is queued once per link, ever (the primary key; posts from before
    the link already hold a ``skipped`` row). Only posts from the last
    :data:`QUEUE_WINDOW` are looked at, so a row :func:`sweep` removed is
    never queued again.
    """
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT p.id FROM agent_posts p LEFT JOIN session_events e ON e.id=p.event_id "
            "WHERE p.agent_id=%s AND p.status='posted' AND p.posted_at>=%s "
            "AND NOT EXISTS (SELECT 1 FROM agent_chat_outbox o WHERE o.link_id=%s "
            "AND o.kind=%s AND o.ref_id=p.id) ORDER BY p.posted_at, e.seq, p.created_at, p.id",
            (link_row["agent_id"], _now() - QUEUE_WINDOW, link_row["id"], KIND_POST),
        )
        ids = [row["id"] for row in c.fetchall()]
        return sum(_queue(c, link_row["id"], KIND_POST, post_id) for post_id in ids)


_last_stamp: list[datetime] = []


def _stamp() -> datetime:
    """A strictly increasing time for this process: rows queued later sort later."""
    now = _now()
    if _last_stamp and now <= _last_stamp[0]:
        now = _last_stamp[0] + timedelta(microseconds=1)
    _last_stamp[:] = [now]
    return now


def _queue(cursor: Any, link_id: str, kind: str, ref_id: str) -> int:
    cursor.execute(
        "INSERT INTO agent_chat_outbox (link_id,kind,ref_id,status,created_at) "
        "VALUES (%s,%s,%s,'pending',%s) ON CONFLICT DO NOTHING",
        (link_id, kind, ref_id, _stamp()),
    )
    return cursor.rowcount


def queue_replies(link_row: dict[str, Any]) -> int:
    """Queue a reply for each message in the chat whose turn has settled."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT i.platform_chat_id, i.message_id FROM agent_chat_inbound i "
            "JOIN turns t ON t.id=i.turn_id WHERE i.link_id=%s "
            f"AND t.state IN ({','.join(['%s'] * len(_SETTLED))}) "
            "AND NOT EXISTS (SELECT 1 FROM agent_chat_outbox o WHERE o.link_id=i.link_id "
            "AND o.kind=%s AND o.ref_id=i.platform_chat_id || ':' || i.message_id) "
            "ORDER BY i.created_at",
            (link_row["id"], *_SETTLED, KIND_REPLY),
        )
        keys = [inbound_key(row["platform_chat_id"], row["message_id"]) for row in c.fetchall()]
        return sum(_queue(c, link_row["id"], KIND_REPLY, key) for key in keys)


def due(link_id: str, limit: int = 10) -> list[dict[str, Any]]:
    """Pending rows of one link, oldest first, up to the first one backing off.

    Rows go out in order: a row waiting for a retry holds back the ones after
    it, so the chat never shows a later post before an earlier one.
    """
    now = _now()
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT * FROM agent_chat_outbox WHERE link_id=%s AND status='pending' "
            "ORDER BY created_at, kind, ref_id LIMIT %s",
            (link_id, limit),
        )
        rows = [row_to_dict(row) for row in c.fetchall()]
    out = []
    for row in rows:
        wait = row.get("next_attempt_at")
        if wait is not None and _at(wait) > now:
            break
        out.append(row)
    return out


def _at(value: Any) -> datetime:
    if isinstance(value, datetime):
        moment = value
    else:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def mark(link_id: str, kind: str, ref_id: str, status: str) -> bool:
    """Mark a pending row ``sent`` or ``skipped``; False when it was not pending."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE agent_chat_outbox SET status=%s,sent_at=%s WHERE link_id=%s AND kind=%s "
            "AND ref_id=%s AND status='pending'",
            (status, _now(), link_id, kind, ref_id),
        )
        return c.rowcount == 1


def retry_later(link_id: str, kind: str, ref_id: str, delay: timedelta) -> None:
    with get_db() as conn:
        conn.cursor().execute(
            "UPDATE agent_chat_outbox SET attempts=attempts+1,next_attempt_at=%s "
            "WHERE link_id=%s AND kind=%s AND ref_id=%s AND status='pending'",
            (_now() + delay, link_id, kind, ref_id),
        )


def outbox(link_id: str) -> list[dict[str, Any]]:
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT * FROM agent_chat_outbox WHERE link_id=%s ORDER BY created_at, kind, ref_id",
            (link_id,),
        )
        return [row_to_dict(row) for row in c.fetchall()]


def sweep() -> None:
    """Drop inbound claims and finished outbox rows older than :data:`RETENTION`."""
    cutoff = _now() - RETENTION
    with get_db() as conn:
        c = conn.cursor()
        c.execute("DELETE FROM agent_chat_inbound WHERE created_at<%s", (cutoff,))
        c.execute("DELETE FROM agent_chat_outbox WHERE status<>'pending' AND sent_at<%s", (cutoff,))

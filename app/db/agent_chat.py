"""The owner agent's linked chat: the link, its outbox and the inbound claims.

``app.core.agent_chat`` owns the rules; this module only stores. Four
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
  same message is one turn. It records the turn the message started, and
  before that the turn's ``command_id``, so the turn is found even if the
  app stops between submitting it and recording it.
  Strangers' messages are never stored.
- ``agent_chat_shown``: one row per version of an action (its
  ``payload_hash``) shown in a linked chat, with the code it showed and how
  many of its message parts went. A reply ``send 4821`` decides only what a
  complete row says that chat was shown: that row's action and hash.
  Outbox rows of kind ``action`` (``ref_id`` ``<action id>:<payload hash>``)
  send them, in order with the posts.

A post is mirrored once it is final (:func:`final`): a task's progress line
only when done. A post changed after it was mirrored is not sent again.
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from typing import Any

from app.db.base import get_db, row_to_dict

KIND_POST = "post"
KIND_REPLY = "reply"
KIND_ACTION = "action"
#: Actions a linked chat is shown: the ones waiting on the owner's decision.
#: ``unsure`` and the rest are the app's to show.
SHOWN_STATUSES = ("waiting", "handed")
#: Rows whose shown record is kept past :data:`RETENTION` (still undecided or running).
_OPEN_ACTION = ("waiting", "approved", "executing", "handed", "unsure")
PENDING = "pending"
SENT = "sent"
SKIPPED = "skipped"
FAILED = "failed"    # Telegram kept refusing it: given up.
EXPIRED = "expired"  # Still waiting after STALE_AFTER: given up.
#: How long an inbound claim and a finished outbox row are kept. Platforms
#: repeat a message within minutes or hours; a month is far past any of them.
RETENTION = timedelta(days=30)
#: The chat is a live window: a message not sent within this long is given
#: up (:func:`expire`), and :func:`queue_posts` looks no further back, so a
#: connector that was stopped for days sends no backlog when it starts.
STALE_AFTER = timedelta(days=1)
_SETTLED = ("completed", "aborted", "parked")
_PROGRESS = "progress"  # agent_posts.kind of a task's progress line.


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
        command_id TEXT,
        turn_id TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (connector_id, platform_chat_id, message_id)
    )""")
    cursor.execute("""CREATE TABLE IF NOT EXISTS agent_chat_shown (
        link_id TEXT NOT NULL,
        action_id TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        code TEXT NOT NULL,
        parts_sent INTEGER NOT NULL DEFAULT 0,
        parts INTEGER NOT NULL DEFAULT 0,
        text_hash TEXT,
        shown_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (link_id, action_id, payload_hash)
    )""")
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_chat_shown_code ON agent_chat_shown(link_id, code)"
    )


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Links
# ---------------------------------------------------------------------------

def link(agent_id: str, connector_id: str, platform_chat_id: str,
         platform_user_id: str) -> tuple[dict[str, Any], bool]:
    """Link the chat to ``agent_id``: ``(row, created)``. An existing link is kept.

    A new link starts after the posts already final: they are marked
    ``skipped`` for it in the same transaction, so the chat gets only what
    is posted after this commits (decided by the rows, not by clocks). A
    progress line still running is not skipped: it is mirrored when done.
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
            # Older posts are past what queue_posts looks at, so need no row.
            c.execute("SELECT * FROM agent_posts WHERE agent_id=%s AND status='posted' "
                      "AND posted_at>=%s", (agent_id, now - STALE_AFTER))
            for post in [row_to_dict(row) for row in c.fetchall()]:
                if final(post):
                    c.execute(
                        "INSERT INTO agent_chat_outbox (link_id,kind,ref_id,status,created_at,sent_at) "
                        "VALUES (%s,%s,%s,'skipped',%s,%s) ON CONFLICT DO NOTHING",
                        (link_id, KIND_POST, post["id"], now, now),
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
        c.execute("DELETE FROM agent_chat_shown WHERE link_id=%s", (link_id,))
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


def set_command(connector_id: str, platform_chat_id: str, message_id: str,
                value: str | None) -> None:
    """Record, before the turn is submitted, the command id it will carry.

    ``None`` clears it again when no turn was made (refused).
    """
    with get_db() as conn:
        conn.cursor().execute(
            "UPDATE agent_chat_inbound SET command_id=%s WHERE connector_id=%s "
            "AND platform_chat_id=%s AND message_id=%s",
            (value, connector_id, platform_chat_id, message_id),
        )


def reconcile_turns(link_row: dict[str, Any], session_id: str) -> int:
    """Record the turn of each message submitted but not recorded (the app stopped between).

    Looks only at messages that reached the submit (a ``command_id``) in the
    last :data:`STALE_AFTER`, and finds their turn in the agent's
    conversation by that id. Returns how many were recorded.
    """
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT connector_id, platform_chat_id, message_id, command_id FROM agent_chat_inbound "
            "WHERE link_id=%s AND turn_id IS NULL AND command_id IS NOT NULL AND created_at>=%s",
            (link_row["id"], _now() - STALE_AFTER),
        )
        recorded = 0
        for row in c.fetchall():
            c.execute(
                "SELECT id FROM turns WHERE session_id=%s AND command_id=%s "
                "ORDER BY insert_order, created_at, id LIMIT 1",
                (session_id, row["command_id"]),
            )
            turn = c.fetchone()
            if turn is not None:
                c.execute(
                    "UPDATE agent_chat_inbound SET turn_id=%s WHERE connector_id=%s "
                    "AND platform_chat_id=%s AND message_id=%s AND turn_id IS NULL",
                    (turn["id"], row["connector_id"], row["platform_chat_id"], row["message_id"]),
                )
                recorded += c.rowcount
        return recorded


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

def final(post: dict[str, Any]) -> bool:
    """Whether a post is in the form the chat gets: a progress line only once ``done``.

    A task's progress line (``kind`` ``progress``) is updated in place under
    one id while the task runs; the chat gets its last, finished text once,
    not each step. Every other post is final as soon as it is posted.
    ``done`` is read from the row when the column exists.
    """
    return post.get("kind") != _PROGRESS or bool(post.get("done"))


def queue_posts(link_row: dict[str, Any]) -> int:
    """Queue each final post of the link's agent posted since it was linked, in posting order.

    Only posted posts whose release (if any) has raised its alert: a held one
    is queued when its release is announced, and so is an action card drawn in
    quiet hours (``agent_poster``), whose alert waits for the morning. A
    post is queued once per link, ever (the primary key; posts from before
    the link already hold a ``skipped`` row), so a post changed after it was
    mirrored is not sent again. Only posts posted, or whose release was
    announced, in the last :data:`STALE_AFTER` are looked at (a card drawn in
    quiet hours is posted before it may be mirrored), so a row :func:`sweep`
    removed is never queued again.
    """
    cutoff = _now() - STALE_AFTER
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT p.* FROM agent_posts p LEFT JOIN session_events e ON e.id=p.event_id "
            "WHERE p.agent_id=%s AND p.status='posted' AND (p.posted_at>=%s OR EXISTS (SELECT 1 "
            "FROM agent_post_releases r WHERE r.id=p.release_id AND r.announced_at>=%s)) "
            "AND (p.release_id IS NULL OR EXISTS (SELECT 1 FROM agent_post_releases r "
            "WHERE r.id=p.release_id AND r.announced_at IS NOT NULL)) "
            "AND NOT EXISTS (SELECT 1 FROM agent_chat_outbox o WHERE o.link_id=%s "
            "AND o.kind=%s AND o.ref_id=p.id) ORDER BY p.posted_at, e.seq, p.created_at, p.id",
            (link_row["agent_id"], cutoff, cutoff, link_row["id"], KIND_POST),
        )
        ids = [post["id"] for post in [row_to_dict(row) for row in c.fetchall()] if final(post)]
        return sum(_queue(c, link_row["id"], KIND_POST, post_id) for post_id in ids)


def expire(link_id: str) -> int:
    """Give up rows still pending after :data:`STALE_AFTER` (marked ``expired``); how many."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE agent_chat_outbox SET status=%s,sent_at=%s WHERE link_id=%s "
            "AND status='pending' AND created_at<%s",
            (EXPIRED, _now(), link_id, _now() - STALE_AFTER),
        )
        return c.rowcount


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
    """Mark a pending row ``sent``, ``skipped`` or ``failed``; False when it was not pending."""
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


def sweep(*, stop: threading.Event | None = None) -> None:
    """Drop inbound claims and finished outbox rows older than :data:`RETENTION`."""
    from app.db.retention import set_timeout

    if stop is not None and stop.is_set():
        return
    cutoff = _now() - RETENTION
    with get_db() as conn:
        c = conn.cursor()
        set_timeout(c)
        c.execute("DELETE FROM agent_chat_inbound WHERE created_at<%s", (cutoff,))
        c.execute("DELETE FROM agent_chat_outbox WHERE status<>'pending' AND sent_at<%s", (cutoff,))
        # What a chat was shown stays while its action is open (cards never expire).
        c.execute(
            "DELETE FROM agent_chat_shown WHERE created_at<%s AND action_id NOT IN (SELECT id FROM "
            f"agent_actions WHERE status IN ({','.join(['%s'] * len(_OPEN_ACTION))}))",
            (cutoff, *_OPEN_ACTION),
        )


# ---------------------------------------------------------------------------
# Approving by reply: what each chat was shown (reads ``agent_actions``, never writes it)
# ---------------------------------------------------------------------------

def action_ref(action_id: str, payload_hash: str) -> str:
    """The outbox ``ref_id`` of one version of an action."""
    return f"{action_id}:{payload_hash}"


def queue_actions(link_row: dict[str, Any]) -> int:
    """Queue each version of the agent's open actions this chat has not been shown.

    Only once its post is posted and its release (if any) announced (the
    thread shows the card first; quiet hours hold the alert), oldest post
    first. A version is queued once per link: a new ``payload_hash`` is a
    new version. Actions open when the chat was
    linked are queued too, since the owner still has to decide them.
    """
    marks = ",".join(["%s"] * len(SHOWN_STATUSES))
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT a.id, a.payload_hash FROM agent_actions a JOIN agent_posts p ON p.id=a.post_id "
            f"WHERE a.agent_id=%s AND a.status IN ({marks}) AND p.status='posted' "
            "AND (p.release_id IS NULL OR EXISTS (SELECT 1 FROM agent_post_releases r "
            "WHERE r.id=p.release_id AND r.announced_at IS NOT NULL)) "
            "AND NOT EXISTS (SELECT 1 FROM agent_chat_outbox o WHERE o.link_id=%s AND o.kind=%s "
            "AND o.ref_id=a.id || ':' || a.payload_hash) "
            "AND NOT EXISTS (SELECT 1 FROM agent_chat_shown s WHERE s.link_id=%s AND s.action_id=a.id "
            "AND s.payload_hash=a.payload_hash AND s.shown_at IS NOT NULL) "
            "ORDER BY p.posted_at, a.created_at, a.id",
            (link_row["agent_id"], *SHOWN_STATUSES, link_row["id"], KIND_ACTION, link_row["id"]),
        )
        refs = [action_ref(row["id"], row["payload_hash"]) for row in c.fetchall()]
        return sum(_queue(c, link_row["id"], KIND_ACTION, ref) for ref in refs)


def action_given_up(link_id: str, action_id: str, payload_hash: str) -> bool:
    """Whether this version's message to the chat was given up (refused too often, or stale)."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT 1 FROM agent_chat_outbox WHERE link_id=%s AND kind=%s AND ref_id=%s AND status IN (%s,%s)",
            (link_id, KIND_ACTION, action_ref(action_id, payload_hash), FAILED, EXPIRED),
        )
        return c.fetchone() is not None


def parts_sent(link_id: str, action_id: str, payload_hash: str, text_hash: str) -> int:
    """How many parts of this exact text already went to the chat (a retry resumes there).

    0 when the text differs from the one those parts came from (an upgrade
    changed how a card reads, the agent was renamed): the parts would no
    longer line up, so it starts again from the first.
    """
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT parts_sent, text_hash FROM agent_chat_shown WHERE link_id=%s AND action_id=%s "
            "AND payload_hash=%s",
            (link_id, action_id, payload_hash),
        )
        row = c.fetchone()
        return int(row["parts_sent"]) if row and row["text_hash"] == text_hash else 0


def record_part(link_id: str, action_id: str, payload_hash: str, code: str, sent: int, parts: int,
                text_hash: str) -> None:
    """Record that ``sent`` of ``parts`` parts of one text went; the last one makes the version shown."""
    now = _now()
    shown_at = now if sent >= parts else None
    with get_db() as conn:
        conn.cursor().execute(
            "INSERT INTO agent_chat_shown (link_id,action_id,payload_hash,code,parts_sent,parts,text_hash,"
            "shown_at,created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (link_id,action_id,payload_hash) DO UPDATE SET parts_sent=EXCLUDED.parts_sent,"
            "parts=EXCLUDED.parts,code=EXCLUDED.code,text_hash=EXCLUDED.text_hash,"
            "shown_at=COALESCE(agent_chat_shown.shown_at,EXCLUDED.shown_at)",
            (link_id, action_id, payload_hash, code, sent, parts, text_hash, shown_at, now),
        )


def shown_by_code(link_id: str, code: str) -> dict[str, Any] | None:
    """The latest version shown in full in this chat under ``code``; None when none was."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT * FROM agent_chat_shown WHERE link_id=%s AND code=%s AND shown_at IS NOT NULL "
            "ORDER BY shown_at DESC LIMIT 1",
            (link_id, code),
        )
        return row_to_dict(c.fetchone())


def action_by_code(agent_id: str, code: str) -> dict[str, Any] | None:
    """The agent's action with ``code``: the open one, else the latest to change."""
    from app.db.agent_actions import parse

    marks = ",".join(["%s"] * len(_OPEN_ACTION))
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            f"SELECT * FROM agent_actions WHERE agent_id=%s AND code=%s "
            f"ORDER BY (status IN ({marks})) DESC, updated_at DESC, id DESC LIMIT 1",
            (agent_id, code, *_OPEN_ACTION),
        )
        return parse(c.fetchone())


def post_posted(post_id: str | None) -> bool:
    """Whether the agent post carrying an action's card is posted (not held or queued)."""
    if not post_id:
        return False
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT 1 FROM agent_posts WHERE id=%s AND status='posted'", (post_id,))
        return c.fetchone() is not None


def still_showable(link_id: str, action_id: str, payload_hash: str) -> bool:
    """Whether the link still exists and this version still waits on the owner."""
    marks = ",".join(["%s"] * len(SHOWN_STATUSES))
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT 1 FROM agent_chat_links l JOIN agent_actions a ON a.agent_id=l.agent_id "
            f"WHERE l.id=%s AND a.id=%s AND a.payload_hash=%s AND a.status IN ({marks})",
            (link_id, action_id, payload_hash, *SHOWN_STATUSES),
        )
        return c.fetchone() is not None


def latest_replacement(action_id: str) -> dict[str, Any] | None:
    """The newest version that replaced ``action_id``, following a chain of replacements."""
    from app.db.agent_actions import parse

    found, seen = None, {action_id}
    with get_db() as conn:
        c = conn.cursor()
        current = action_id
        for _ in range(50):
            c.execute("SELECT * FROM agent_actions WHERE replaces_id=%s ORDER BY created_at DESC, id DESC "
                      "LIMIT 1", (current,))
            row = parse(c.fetchone())
            if row is None or row["id"] in seen:
                break
            found, current = row, row["id"]
            seen.add(current)
    return found


def open_codes(agent_id: str, status: str) -> list[str]:
    """Codes of the agent's actions in ``status`` (``waiting`` or ``handed``), oldest first."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT code FROM agent_actions WHERE agent_id=%s AND status=%s ORDER BY created_at, id",
            (agent_id, status),
        )
        return [row["code"] for row in c.fetchall()]

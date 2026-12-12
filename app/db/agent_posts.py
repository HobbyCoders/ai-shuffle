"""Outbox of messages the owner's agent posts into its conversation.

A post is written here first and delivered by ``app.core.agent_poster`` as a
``system.note`` (subtype ``agent_post``) under its stable ``event_id``, so a
restart or retry never shows it twice. Status: ``pending`` (waiting for
delivery), ``held`` (kept back during quiet hours, and after them until the
morning brief is ready) or ``posted``. No foreign keys: a deleted
conversation or watch must not block saving a post.

``kind`` is ``post``, ``brief`` (the morning brief's own post) or
``progress`` (a long task's one progress line, id ``task-progress:<task>``).
Held posts leave ``held`` only through :func:`release`, which gives them one
``agent_post_releases`` row: they are delivered brief first, then in the
order they were made, and the release's one phone alert is raised once all
of them are posted (``announced_at``).

A post changed after it was made (a progress update, files attached) is
re-armed (:func:`_rearm`): its ``revision`` goes up, its ``event_id`` becomes
that revision's (``agent-post:<id>:<revision>``) and it is delivered again
as a new event carrying the same ``post_id``, which the transcript reducer
draws in place of the first. Revision 0 keeps the plain ``agent-post:<id>``,
so posts that never change look exactly as before. ``alerted_at`` records
that the post's phone alert was raised (a progress line alerts only once
``done``), so a re-armed post never alerts twice.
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
KIND_PROGRESS = "progress"
EVENT_ID_PREFIX = "agent-post:"
PROGRESS_ID_PREFIX = "task-progress:"
MAX_TEXT_CHARS = 20000
#: Files one post may carry (``files``: ``[{hash, name, size, mime}]``).
MAX_FILES = 5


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
    # Added for progress in place and files (#2261 phase 5), the same way; this
    # module is in ``database.migrations_fingerprint``, so an upgrade runs them.
    cursor.execute("ALTER TABLE agent_posts ADD COLUMN IF NOT EXISTS revision INTEGER NOT NULL DEFAULT 0")
    cursor.execute("ALTER TABLE agent_posts ADD COLUMN IF NOT EXISTS done BOOLEAN NOT NULL DEFAULT FALSE")
    cursor.execute("ALTER TABLE agent_posts ADD COLUMN IF NOT EXISTS files JSONB")
    cursor.execute("ALTER TABLE agent_posts ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ")
    cursor.execute("ALTER TABLE agent_posts ADD COLUMN IF NOT EXISTS alerted_at TIMESTAMPTZ")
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
    # Whether the release raised its alert (NULL: closed before this column).
    cursor.execute("ALTER TABLE agent_post_releases ADD COLUMN IF NOT EXISTS alerted BOOLEAN")


def event_id_for(post_id: str, revision: int = 0) -> str:
    """The post's event id at ``revision``; revision 0 is the plain id."""
    return EVENT_ID_PREFIX + post_id + (f":{int(revision)}" if revision else "")


def parse(row: Any) -> dict[str, Any] | None:
    row = row_to_dict(row)
    if row:
        for key in ("proposed_actions", "files"):
            if row.get(key) is not None:
                row[key] = parse_jsonb(row[key])
        if "done" in row:
            row["done"] = bool(row["done"])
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


def _rearm(cursor: Any, post: dict[str, Any], **changes: Any) -> dict[str, Any]:
    """Apply ``changes`` to a locked post and queue it for delivery again.

    The revision goes up and the event id becomes the new revision's, so the
    next delivery appends a new event (its data carries the same
    ``post_id``). A posted post goes back to pending and leaves its release,
    which was announced or is ending without it: it is delivered on its own,
    or, held in quiet hours, joins the next release. A post still pending or
    held keeps its place (and its release): only its newest revision is
    delivered. Returns the post as now stored.
    """
    revision = int(post.get("revision") or 0) + 1
    columns = {
        **changes,
        "revision": revision,
        "event_id": event_id_for(post["id"], revision),
        "updated_at": datetime.now(timezone.utc),
    }
    if post["status"] == POSTED:
        columns.update(status=PENDING, release_id=None, released_at=None)
    sets = ",".join(f"{name}=%s" for name in columns)
    values = [json.dumps(v) if name in ("files", "proposed_actions") and v is not None else v
              for name, v in columns.items()]
    cursor.execute(f"UPDATE agent_posts SET {sets} WHERE id=%s", (*values, post["id"]))
    return {**post, **columns}


def upsert_progress(
    agent_id: str, post_id: str, text: str, *, task_id: str, done: bool = False,
    watch_id: str | None = None, run_session_id: str | None = None, trigger: str | None = None,
    duration_ms: int | None = None, cost_usd: float | None = None,
) -> dict[str, Any]:
    """Create the task's progress post, or update it in place; the post as stored.

    One transaction under the row lock, so two updates never take the same
    revision and a delivery never sees half an update. The first save is
    revision 1 (event ``agent-post:<id>:1``). A post already ``done`` is
    final: a later update (a retried or late run) changes nothing. An update
    writes only the optional fields it passes, so a later "Step 2" keeps the
    duty, run and trigger of "Step 1"; the duty, once set, never changes.
    Raises ``ValueError`` when the id belongs to another agent, is not a
    progress post, or names a different duty.
    """
    optional = {
        "watch_id": watch_id, "run_session_id": run_session_id, "trigger": trigger,
        "duration_ms": duration_ms, "cost_usd": cost_usd,
    }
    fields = {"text": text[:MAX_TEXT_CHARS], "done": bool(done),
              **{name: value for name, value in optional.items() if value is not None}}
    with get_db() as conn:
        c = conn.cursor()
        post = lock(post_id, conn)
        if post is None:
            now = datetime.now(timezone.utc)
            c.execute(
                "INSERT INTO agent_posts (id,agent_id,watch_id,run_session_id,trigger,text,"
                "duration_ms,cost_usd,task_id,event_id,created_at,updated_at,kind,status,revision,done) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                (post_id, agent_id, watch_id, run_session_id, trigger, fields["text"],
                 duration_ms, cost_usd, task_id, event_id_for(post_id, 1), now, now,
                 KIND_PROGRESS, PENDING, 1, bool(done)),
            )
            if c.rowcount:
                return lock(post_id, conn)
            post = lock(post_id, conn)  # Made by a concurrent first update.
        if post["agent_id"] != agent_id or post.get("kind") != KIND_PROGRESS:
            raise ValueError("That post is not this agent's progress line")
        if watch_id is not None and post.get("watch_id") not in (None, watch_id):
            raise ValueError("That progress line belongs to another duty")
        if post["done"]:
            return post
        return _rearm(c, post, **fields)


def attach(post_id: str, files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Add ``files`` (``{hash, name, size, mime}``) to a post and re-arm it.

    A file already on the post (same hash) is not added twice. Raises
    ``ValueError`` for a missing post or more than :data:`MAX_FILES` in all,
    changing nothing. Returns the post's files as now stored.
    """
    with get_db() as conn:
        c = conn.cursor()
        post = lock(post_id, conn)
        if post is None:
            raise ValueError("No such agent post")
        current = list(post.get("files") or [])
        known = {entry.get("hash") for entry in current}
        added = []
        for entry in files:
            if entry["hash"] not in known:
                known.add(entry["hash"])
                added.append(entry)
        if len(current) + len(added) > MAX_FILES:
            raise ValueError(f"A post can carry at most {MAX_FILES} files")
        if not added:
            return current
        return _rearm(c, post, files=current + added)["files"]


def mark_alerted(post_id: str) -> None:
    """Record that the post's phone alert was raised."""
    with get_db() as conn:
        conn.cursor().execute(
            "UPDATE agent_posts SET alerted_at=NOW() WHERE id=%s AND alerted_at IS NULL", (post_id,))


def completions_to_alert(agent_id: str) -> list[dict[str, Any]]:
    """Finished progress lines delivered outside a release whose alert is not raised.

    Read after every pass, so a restart between a delivery and its alert
    still alerts (under the same explicit id, which the attention
    dispatcher's receipts never alert twice).
    """
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT * FROM agent_posts WHERE agent_id=%s AND kind=%s AND done AND status='posted'"
            " AND alerted_at IS NULL AND release_id IS NULL ORDER BY created_at, id",
            (agent_id, KIND_PROGRESS),
        )
        return [parse(row) for row in c.fetchall()]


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


def held_cards(agent_id: str) -> list[str]:
    """Ids of the agent's held posts that carry an action card, oldest first:
    any kind (a morning brief's too) but a progress line."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT id, proposed_actions FROM agent_posts WHERE agent_id=%s AND status='held' "
            "AND kind<>%s AND proposed_actions IS NOT NULL ORDER BY created_at, id",
            (agent_id, KIND_PROGRESS),
        )
        return [row["id"] for row in map(parse, c.fetchall()) if row and row["proposed_actions"]]


def release(agent_id: str, post_ids: list[str] | None = None) -> str | None:
    """Release every held post of the agent (or only ``post_ids``); the new
    release's id, or None.

    A post held back again in the middle of its release (quiet hours came
    back) keeps that release, so the release still ends, and is announced,
    only once all of its posts are posted. The others form one new release.
    One transaction: the release row and the posts moving to pending commit
    together, so a restart finds either all of them released or none. Only
    ``agent_poster.run_once`` calls this: for every held post once its
    release rule allows it, and in quiet hours for the posts that carry an
    action card (:func:`held_cards`), whose alert waits for that release.
    """
    if post_ids is not None and not post_ids:
        return None
    release_id = str(uuid.uuid4())
    # To the microsecond, as posts are: ``releases_to_announce`` orders by it.
    now = datetime.now(timezone.utc)
    only = "" if post_ids is None else f" AND id IN ({','.join(['%s'] * len(post_ids))})"
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE agent_posts SET status='pending',release_id=COALESCE(release_id,%s),"
            f"released_at=COALESCE(released_at,%s) WHERE agent_id=%s AND status='held'{only}",
            (release_id, now, agent_id, *(post_ids or ())),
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
    an event, and alert: not alerted before, and a progress line only once it
    is done) and ``brief`` (whether one of them is the morning brief).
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
                f" WHERE p.release_id=%s AND {_alerts('p.')}",
                (release_id, KIND_PROGRESS),
            )
            kinds = [row["kind"] for row in c.fetchall()]
            result.append({"id": release_id, "shown": len(kinds), "brief": KIND_BRIEF in kinds})
        return result


def mark_announced(release_ids: list[str]) -> None:
    """Close these releases together: a restart finds all of them open or none.

    Each records whether it alerted (it showed a post that alerts, as
    ``releases_to_announce`` counts them), read before its posts are marked
    below: a silent release (progress updates only) is closed but is not this
    morning's alert (``announced_since``). Their posts that alert count as
    alerted (the release's one alert covered them), in the same transaction,
    so a post re-armed later never alerts again.
    """
    if not release_ids:
        return
    marks = ",".join(["%s"] * len(release_ids))
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE agent_post_releases SET announced_at=NOW(), alerted=EXISTS(SELECT 1 FROM"
            " agent_posts p JOIN session_events e ON e.id=p.event_id"
            f" WHERE p.release_id=agent_post_releases.id AND {_alerts('p.')})"
            f" WHERE id IN ({marks}) AND announced_at IS NULL",
            (KIND_PROGRESS, *release_ids),
        )
        c.execute(
            f"UPDATE agent_posts SET alerted_at=NOW() WHERE release_id IN ({marks})"
            f" AND status='posted' AND {_alerts()}",
            (*release_ids, KIND_PROGRESS),
        )


def _alerts(table: str = "") -> str:
    """Posts whose delivery alerts the phone: not alerted yet, and a progress
    line only once its task is done. Takes ``KIND_PROGRESS`` as its parameter."""
    return f"{table}alerted_at IS NULL AND ({table}kind <> %s OR {table}done)"


def announced_since(agent_id: str, since: datetime) -> bool:
    """Whether a release of the agent alerted at or after ``since``.

    A silent release (``alerted`` false) does not count. A release closed
    before ``alerted`` existed (NULL) counts, as it did then.
    """
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT 1 FROM agent_post_releases WHERE agent_id=%s AND announced_at>=%s"
            " AND alerted IS NOT FALSE LIMIT 1",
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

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
order they were made, and the release closes (``announced_at``) once all of
them are posted: with its one phone alert if one of them needs the owner,
silently if not.

A post is information unless it needs the owner (:func:`_waiting_posts`, the
one definition): it says the duty cannot go on until he answers
(``needs_reply``), or it carries an action he has not dealt with
(``agent_actions.NEEDS_OWNER``). Only such a post raises a phone alert
(:func:`alerts_due`), and only such posts keep the conversation in "Needs
you" (:func:`waiting`), until he writes back or decides the action.

A post changed after it was made (a progress update, files attached) is
re-armed (:func:`_rearm`): its ``revision`` goes up, its ``event_id`` becomes
that revision's (``agent-post:<id>:<revision>``) and it is delivered again
as a new event carrying the same ``post_id``, which the transcript reducer
draws in place of the first. Revision 0 keeps the plain ``agent-post:<id>``,
so posts that never change look exactly as before. ``alerted_at`` records
that a phone alert covered the post (its own, or its release's), written in
the transaction that raised it, so neither a restart nor a re-armed post
alerts twice.
"""

from __future__ import annotations

import json
import uuid
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import Any

from app.db import agent_actions, session_event_store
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
#: The attention request id of a release's one phone alert.
RELEASE_ALERT_PREFIX = "agent-release:"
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
    # A post that waits for the owner's answer; posts from before it read as false.
    cursor.execute("ALTER TABLE agent_posts ADD COLUMN IF NOT EXISTS needs_reply BOOLEAN NOT NULL DEFAULT FALSE")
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
        for key in ("done", "needs_reply"):
            if key in row:
                row[key] = bool(row[key])
    return row


def insert(
    agent_id: str, text: str, *, post_id: str | None = None, watch_id: str | None = None,
    run_session_id: str | None = None, trigger: str | None = None,
    duration_ms: int | None = None, cost_usd: float | None = None,
    proposed_actions: Any = None, task_id: str | None = None, kind: str = KIND_POST,
    needs_reply: bool = False,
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
            "duration_ms,cost_usd,proposed_actions,task_id,event_id,created_at,kind,status,needs_reply) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            (pid, agent_id, watch_id, run_session_id, trigger, text[:MAX_TEXT_CHARS],
             duration_ms, cost_usd,
             None if proposed_actions is None else json.dumps(proposed_actions),
             task_id, event_id_for(pid), created_at, kind,
             HELD if kind == KIND_BRIEF else PENDING, bool(needs_reply)),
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


def mark_alerted(post_ids: list[str]) -> None:
    """Give up on these posts' alert: this worker cannot raise one for their chat."""
    with get_db() as conn:
        _cover(conn.cursor(), post_ids, datetime.now(timezone.utc))


def _cover(cursor: Any, post_ids: list[str], now: datetime) -> None:
    cursor.execute(
        f"UPDATE agent_posts SET alerted_at=%s WHERE alerted_at IS NULL AND id IN ({_marks(post_ids)})",
        (now, *post_ids))


def _marks(values: Any) -> str:
    return ",".join(["%s"] * len(values))


_OPEN_ACTIONS = agent_actions.NEEDS_OWNER
_WAITING_COLUMNS = "p.id, p.revision, p.status, p.release_id, p.alerted_at, p.posted_at, p.created_at"


def _waiting_posts(cursor: Any, agent_id: str, session_id: str) -> list[tuple[str, dict[str, Any]]]:
    """``(need, post)`` for everything a post keeps waiting on the owner now.

    The one definition the alerts, the phone's standing need and the sidebar
    share. ``action:<id>``: an action he has not dealt with. It waits even when
    its card went with a rewind or a replaced conversation: the waiting strip
    still counts it, and he can decide it by telling the agent
    (``DecideAction``). ``reply:<post>``: a post in this
    conversation that asked for his answer, still shown there, and not
    followed by a message of his.
    """
    cursor.execute(
        f"SELECT a.id AS action_id, {_WAITING_COLUMNS} FROM agent_actions a JOIN agent_posts p ON p.id=a.post_id"
        f" WHERE a.agent_id=%s AND a.status IN ({_marks(_OPEN_ACTIONS)}) ORDER BY p.created_at, p.id, a.id",
        (agent_id, *_OPEN_ACTIONS),
    )
    rows = [("action:" + row["action_id"], row) for row in map(row_to_dict, cursor.fetchall())]
    cursor.execute(
        f"SELECT {_WAITING_COLUMNS}, s.last_user_message_seq AS user_seq"
        " FROM agent_posts p JOIN sessions s ON s.id=p.session_id"
        " WHERE p.agent_id=%s AND p.session_id=%s AND p.needs_reply"
        # Cheap first cut: he wrote after its newest event, so after its first.
        # A packed event passes it; ``_unanswered`` then looks at it exactly.
        " AND NOT EXISTS (SELECT 1 FROM session_events e WHERE e.id=p.event_id"
        " AND e.seq <= s.last_user_message_seq) ORDER BY p.created_at, p.id",
        (agent_id, session_id),
    )
    asked = [row_to_dict(row) for row in cursor.fetchall()]
    if asked:
        cuts = _rewinds(cursor, session_id)
        rows += [("reply:" + post["id"], post) for post in asked if _unanswered(cursor, session_id, post, cuts)]
    return rows


def _rewinds(cursor: Any, session_id: str) -> list[tuple[int, int]]:
    """``(seq, from_seq)`` of every rewind of the conversation."""
    cuts = [(int(row["seq"]), (parse_jsonb(row["payload"]) or {}).get("from_seq")) for row in
            session_event_store.read(cursor, session_id, ("seq", "payload"), types=("transcript.rewound",))]
    return [(seq, cut) for seq, cut in cuts if isinstance(cut, int) and not isinstance(cut, bool)]


def _unanswered(cursor: Any, session_id: str, post: dict[str, Any], cuts: list[tuple[int, int]]) -> bool:
    """Whether the transcript still shows ``post`` and the owner has not written since it first came.

    As in the transcript reducer, a rewind removes the card when every event
    of it was cut; a revision delivered after the cut shows it again. It
    counts from its first event, so a revision (files attached) does not ask
    again. A rewind forgets the position of his last message but not its
    time, so it does not bring back a post he had answered.
    """
    ids = [event_id_for(post["id"], revision) for revision in range(int(post.get("revision") or 0) + 1)]
    events = session_event_store.by_id(cursor, session_id, ids, ("seq", "created_at"))
    if not any(all(cut > e["seq"] or seq < e["seq"] for seq, cut in cuts) for e in events):
        return False
    first = events[0]
    if post["user_seq"] is not None:
        return first["seq"] > post["user_seq"]
    cursor.execute("SELECT last_user_message_at > %s AS written_since FROM sessions WHERE id=%s",
                   (first["created_at"], session_id))
    return not cursor.fetchone()["written_since"]


def needs_reply(agent_id: str, session_id: str | None) -> bool:
    """Whether a delivered post waits for the owner's answer in the conversation."""
    if not session_id:
        return False
    with get_db() as conn:
        return any(need.startswith("reply:") for need, _post in _waiting_posts(conn.cursor(), agent_id, session_id))


def is_post_alert(explicit_id: Any) -> bool:
    """Whether an attention request came from a post or a release, not from ``NotifyDevices``."""
    return isinstance(explicit_id, str) and explicit_id.startswith((EVENT_ID_PREFIX, RELEASE_ALERT_PREFIX))


def _open_releases(cursor: Any, agent_id: str) -> dict[str, bool]:
    """Releases not closed yet, oldest first: whether every post of each is posted."""
    cursor.execute(
        "SELECT r.id, EXISTS (SELECT 1 FROM agent_posts p WHERE p.release_id=r.id AND p.status <> 'posted') AS busy"
        " FROM agent_post_releases r WHERE r.agent_id=%s AND r.announced_at IS NULL ORDER BY r.created_at, r.id",
        (agent_id,),
    )
    return {row["id"]: not row["busy"] for row in cursor.fetchall()}


def _due(waits: list[tuple[str, dict[str, Any]]], releases: dict[str, bool]) -> list[tuple[str, list[str]]]:
    """``(alert id, the posts it covers)`` for every alert to raise now, in order.

    Posts that wait, are shown, and that no alert covered yet. Those of
    releases that finished share one alert, under the oldest such release's
    id; any other alerts on its own, as does a post whose release closed
    silently and that needs the owner only since (its action turned unsure).
    A release still being delivered keeps its posts back.
    """
    posts = {post["id"]: post for _need, post in waits if post["status"] == POSTED and not post["alerted_at"]}
    held = [release for release, finished in releases.items()
            if finished and any(post["release_id"] == release for post in posts.values())]
    alerts = [(RELEASE_ALERT_PREFIX + held[0], [post["id"] for post in posts.values() if post["release_id"] in held])] \
        if held else []
    own = sorted((post for post in posts.values() if post["release_id"] not in releases),
                 key=lambda post: (post["posted_at"], post["created_at"], post["id"]))
    return alerts + [(event_id_for(post["id"]), [post["id"]]) for post in own]


def alerts_due(agent_id: str, session_id: str) -> list[tuple[str, list[str]]]:
    """The phone alerts the agent's posts still have to raise (:func:`_due`).

    Read from the rows after every pass, so a restart between a delivery and
    its alert still alerts, once: raising it marks what it covered.
    """
    with get_db() as conn:
        c = conn.cursor()
        return _due(_waiting_posts(c, agent_id, session_id), _open_releases(c, agent_id))


def close_silent_releases(agent_id: str, session_id: str) -> None:
    """Close every finished release that has no alert to raise.

    It is not this morning's alert (``announced_since``). A release whose
    alert could not be raised stays open and is tried again.
    """
    with get_db() as conn:
        c = conn.cursor()
        releases = _open_releases(c, agent_id)
        if not any(releases.values()):
            return
        due = {pid for _alert, ids in _due(_waiting_posts(c, agent_id, session_id), releases) for pid in ids}
        for release_id, finished in releases.items():
            if not finished:
                continue
            c.execute("SELECT id FROM agent_posts WHERE release_id=%s", (release_id,))
            if due.isdisjoint(row["id"] for row in c.fetchall()):
                c.execute("UPDATE agent_post_releases SET announced_at=NOW(), alerted=FALSE"
                          " WHERE id=%s AND announced_at IS NULL", (release_id,))


def waiting(cursor: Any, session_id: str, alert_id: Any = None) -> tuple[set[str], bool] | None:
    """What the agent's posts keep waiting on the owner, or None for any other chat.

    ``(needs, raised)``: the needs of the posts an alert covered. ``alert_id``
    raises one of :func:`alerts_due` now, in the caller's transaction: its
    posts are marked alerted and their releases closed as alerted, so the
    alert and its receipt commit together or not at all. ``raised`` is False
    when nothing it covers waits any more. A post still waiting for its alert
    (quiet hours) is left out. Read from the rows each time, so deciding the
    last action, or answering, ends the wait on its own. The attention
    dispatcher calls this for every chat it looks at: one small lookup when
    the chat is not the active agent's.
    """
    cursor.execute(
        "SELECT id FROM owner_agents WHERE conversation_session_id=%s AND set_aside_at IS NULL", (session_id,))
    agent = cursor.fetchone()
    if agent is None:
        return None
    waits = _waiting_posts(cursor, agent["id"], session_id)
    covered: list[str] = []
    if alert_id:
        releases = _open_releases(cursor, agent["id"])
        covered = dict(_due(waits, releases)).get(alert_id, [])
    if covered:
        now = datetime.now(timezone.utc)  # One time for all of it: ``alerted_with`` reads it back.
        _cover(cursor, covered, now)
        closing = list({post["release_id"] for _need, post in waits
                        if post["id"] in covered and post["release_id"] in releases})
        if closing:
            cursor.execute("UPDATE agent_post_releases SET announced_at=%s, alerted=TRUE"
                           f" WHERE id IN ({_marks(closing)})", (now, *closing))
    return {need for need, post in waits if post["alerted_at"] or post["id"] in covered}, bool(covered)


#: Delivery order: released posts before unreleased ones, earlier releases
#: first, the brief first within its release, then the order they were made.
DELIVERY_ORDER = (
    "CASE WHEN released_at IS NULL THEN 1 ELSE 0 END, released_at, release_id, "
    "CASE WHEN kind='brief' THEN 0 ELSE 1 END, created_at, id"
)


def alerted_with(cursor: Any, agent_id: str, session_id: str, alert_id: Any) -> list[dict[str, Any]]:
    """The posts in this conversation that the alert ``alert_id`` covered, in delivery order.

    A release's alert covers every finished release's posts that waited then,
    not only its own: they were marked at the time that release closed.
    """
    if not is_post_alert(alert_id):
        return []
    if alert_id.startswith(RELEASE_ALERT_PREFIX):
        covered, value = ("alerted_at=(SELECT announced_at FROM agent_post_releases WHERE id=%s)",
                          alert_id[len(RELEASE_ALERT_PREFIX):])
    else:
        covered, value = "id=%s", alert_id[len(EVENT_ID_PREFIX):]
    cursor.execute(
        f"SELECT * FROM agent_posts WHERE {covered} AND agent_id=%s AND session_id=%s AND status='posted'"
        f" ORDER BY {DELIVERY_ORDER}",
        (value, agent_id, session_id),
    )
    posts = [parse(row) for row in cursor.fetchall()]
    shown = {row["id"] for row in session_event_store.by_id(
        cursor, session_id, [post["event_id"] for post in posts if post["event_id"]], ("id",))}
    return [post for post in posts if post["event_id"] in shown]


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
    # To the microsecond, as posts are: ``_open_releases`` orders by it.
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

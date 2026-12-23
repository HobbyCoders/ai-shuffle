"""Deliver the owner agent's posts into its conversation without a model turn.

Other code calls :func:`enqueue_post`; the watch manager loop calls
:func:`run_once`. Delivery follows the stop-notice path
(``app.db.stop_notices.deliver``): one event transaction appends a
``system.note`` (subtype ``agent_post``) under the post's stable event id and
marks the post delivered, then open clients are told. A restart or retry can
therefore never show a post twice.

Rules:
- While a turn is live in the conversation the post waits: the transcript
  reducer closes an open reply when a note arrives, which would split it.
- Held posts are released by one rule, :func:`release_due`, checked on every
  pass and before every delivery: never during quiet hours (pending posts are
  held then, so a backlog never drains into them); after quiet hours end, once
  the morning brief due that morning has reached a final state, or
  :data:`RELEASE_GRACE` after quiet hours ended, whichever comes first; at
  once with no active brief. While it says no, new posts are held too, so
  nothing overtakes the brief. A release (``agent_posts.release``) delivers
  the brief first, then the held posts in the order they were made, and
  raises at most one phone alert for the whole release once all are posted
  (:func:`_announce`), never one per post. A release cut short by quiet
  hours coming back keeps its posts and ends with the next one, under that
  one alert.
- A post is information: it shows in the conversation and alerts nobody. Only
  a post that needs the owner alerts the phone and marks the conversation
  "Needs you" (``agent_posts``): one saved with ``needs_reply`` (the duty
  cannot go on until he answers), or one carrying an action he has not
  decided. A release alerts when any of its posts does. The wait ends when he
  writes back or decides the action (``agent_posts.waiting``).
- Quiet hours hold the alert, never an action card: a post that carries one
  (``proposed_actions``) is delivered at once, in a release of its own, and
  that release's alert (phone, and the Telegram mirror, which waits for it)
  is raised when the release rule next allows, with the held posts'.
- A deleted conversation, or one this worker no longer owns, is replaced
  (``owner_agent.ensure_conversation``) and the post goes there. Delivery is
  never recorded against a mirror.
- A post outside a release that needs the owner alerts after the pass that
  delivered it (:func:`_alert_waiting`); a release that finished before it is
  announced first, so that post only updates the alert.
- A long task has one progress post (:func:`upsert_progress`), updated in
  place: each update is delivered as a new event with the same ``post_id``,
  which the transcript reducer draws where the first one sits. It never
  alerts, done or not. Quiet hours hold its updates like any post.
- Files a run made are attached to its post (:func:`attach_files`): copied
  from inside the duty's scratch folder into the artifact store and drawn as
  chips that download through ``/api/v1/artifacts/<hash>``.

Dormant until the owner creates the agent: with no ``owner_agents`` row this
does nothing.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import mimetypes
import os
import re
import stat
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.core import owner_agent
from app.db import agent_posts as store
from app.db import owner_agents, turns
from app.db.async_database import run_sync

logger = logging.getLogger(__name__)

SUBTYPE = "agent_post"
#: How long held posts wait, after quiet hours end, for a morning brief that
#: is due but has not finished. A brief has no run-time limit of its own (only
#: the owner's job time limit, when on), so a slow one does not hold the
#: owner's posts past this: they are released then, and the brief, when it
#: ends, is a post like any other. Most briefs finish well within it.
RELEASE_GRACE = timedelta(minutes=15)
RELEASE_ALERT_PREFIX = store.RELEASE_ALERT_PREFIX
_LIVE_EVENT = ("pending", "admitted", "running")


class _TurnLive(Exception):
    """A turn started in the conversation; the post waits for the next pass."""


def enqueue_post(
    agent_id: str, text: str, *, post_id: str | None = None, watch_id: str | None = None,
    run_session_id: str | None = None, trigger: str | None = None,
    duration_ms: int | None = None, cost_usd: float | None = None,
    proposed_actions: Any = None, task_id: str | None = None, kind: str = store.KIND_POST,
    needs_reply: bool = False,
) -> str:
    """Queue a post for the agent's conversation and return its id.

    ``kind`` ``brief``: the morning brief's post, delivered first in its release.
    ``needs_reply``: the work behind the post cannot go on until the owner
    answers it, so it alerts him. Never for results, news or offers.

    Blocking. Passing the same ``post_id`` again (a retried run) keeps the
    first post, so one outcome is posted once. The watch manager loop delivers
    it on its next pass; call ``watch_manager.notify()`` to make that sooner.

    Harness reminder blocks the run echoed are removed first
    (:func:`visible_text`), so they never reach the outbox, the agent's state
    note or a card; text that was nothing but such blocks is refused like
    empty text (a post with nothing to show is a run's failure to report).
    """
    text = visible_text(text)
    if not str(text or "").strip():
        raise ValueError("An agent post needs text")
    agent = owner_agents.get(agent_id)
    if agent is None or agent.get("set_aside_at"):
        raise ValueError("Owner agent does not exist")
    return store.insert(
        agent_id, text, post_id=post_id, watch_id=watch_id, run_session_id=run_session_id,
        trigger=visible_text(trigger), duration_ms=duration_ms, cost_usd=cost_usd,
        proposed_actions=proposed_actions, task_id=task_id, kind=kind, needs_reply=needs_reply,
    )


_TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")


def progress_post_id(task_id: str) -> str:
    """The stable post id of task ``task_id``'s progress line."""
    if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id):
        raise ValueError("Invalid task id for a progress post")
    return store.PROGRESS_ID_PREFIX + task_id


def _active_agent(agent_id: str) -> dict[str, Any]:
    agent = owner_agents.get(agent_id)
    if agent is None or agent.get("set_aside_at"):
        raise ValueError("Owner agent does not exist")
    return agent


def upsert_progress(
    agent_id: str, task_id: str, text: str, *, done: bool = False,
    watch_id: str | None = None, run_session_id: str | None = None, trigger: str | None = None,
    duration_ms: int | None = None, cost_usd: float | None = None,
) -> str:
    """Set task ``task_id``'s progress line to ``text``; returns its post id.

    One post per task (``task-progress:<task id>``), shown as one card in the
    agent's conversation whose text and "updated" time change where it sits.
    The first call makes it; each later call updates it in place. ``done``:
    the task finished and the line is final (a later call changes nothing).
    Blocking; delivered by the next poster pass, as :func:`enqueue_post` is.
    ``watch_id`` is the task's duty, whose scratch folder :func:`attach_files`
    reads. Text is cleaned as :func:`enqueue_post` cleans it; empty text is
    refused.
    """
    post_id = progress_post_id(task_id)
    text = visible_text(text)
    if not str(text or "").strip():
        raise ValueError("A progress update needs text")
    _active_agent(agent_id)
    store.upsert_progress(
        agent_id, post_id, text, task_id=task_id, done=done, watch_id=watch_id,
        run_session_id=run_session_id, trigger=visible_text(trigger),
        duration_ms=duration_ms, cost_usd=cost_usd,
    )
    return post_id


#: Mime types stored as plain bytes: a browser may run or render them.
_ACTIVE_MIME = re.compile(
    r"text/html|(text|application)/([\w.-]+\+)?xml|image/svg\+xml|.*javascript.*|.*ecmascript.*",
    re.IGNORECASE)
_NAME_LIMIT = 120


def _file_name(raw: str) -> str:
    """A file name safe to show and to send as a download name.

    Only the last path part; control, format (bidirectional overrides,
    zero-width) and separator characters removed; at most 120 characters,
    keeping the extension. Still untrusted text: the card renders it as text.
    """
    name = "".join(
        " " if unicodedata.category(ch) in ("Zs", "Zl", "Zp") else ch
        for ch in re.split(r"[/\\]", raw)[-1]  # Either separator, on any OS.
        if unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Co", "Cn")
    )
    name = " ".join(name.split()).strip(" .") or "file"
    if len(name) > _NAME_LIMIT:
        stem, dot, ext = name.rpartition(".")
        ext = dot + ext if stem and len(ext) <= 16 else ""
        name = name[: _NAME_LIMIT - len(ext)].rstrip(" .") + ext
    return name


def _file_mime(name: str) -> str:
    guessed = mimetypes.guess_type(name)[0]
    return guessed if guessed and not _ACTIVE_MIME.fullmatch(guessed) else "application/octet-stream"


def _scratch_file(scratch: Path, raw: Any, limit: int) -> tuple[bytes, str]:
    """Read file ``raw`` from inside ``scratch``; its bytes and shown name.

    Refused (``ValueError``) unless: the work run ceiling's own check puts
    it inside the scratch folder (absolute, resolved, whole path parts); no
    part of the path is a symlink (the path is its own resolution, and the
    file is opened without following one); it is a regular file; and it is
    at most ``limit`` bytes. The run that made the file can make symlinks in
    its scratch folder, so the file is opened by walking down from the
    folder one directory at a time, never following a symlink
    (:func:`_open_beneath`): a part swapped for one after the check is
    refused, not followed. What is read is checked on the opened file.
    """
    from app.core.session_modes import work_run_ceiling

    if not work_run_ceiling([], scratch)._inside(raw):
        raise ValueError("Files can be attached only from inside the duty's scratch folder")
    path = Path(raw)
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise ValueError("That file does not exist") from exc
    if resolved != path:
        raise ValueError("A file reached through a symlink cannot be attached")
    try:
        fd = _open_beneath(Path(scratch).resolve(strict=True), path)
    except OSError as exc:
        raise ValueError("That file cannot be opened") from exc
    opened = os.fstat(fd)
    if not stat.S_ISREG(opened.st_mode) or opened.st_size > limit:
        os.close(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise ValueError("Only regular files can be attached")
        raise ValueError(f"A file over {limit // (1024 * 1024)} MB cannot be attached")
    with os.fdopen(fd, "rb") as fh:
        data = fh.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"A file over {limit // (1024 * 1024)} MB cannot be attached")
    return data, _file_name(path.name)


def _open_beneath(base: Path, path: Path) -> int:
    """Open ``path`` (inside ``base``) read-only, following no symlink on the way.

    Each directory below ``base`` is opened relative to the one before with
    ``O_NOFOLLOW``, then the file itself; a symlink anywhere raises
    ``OSError``. Without ``dir_fd`` (Windows) the path is opened as a whole
    and Windows has no ``O_NOFOLLOW`` (the flag is 0), so a symlink or an
    NTFS junction, which an unprivileged process can create, is followed
    here. What protects there is the caller's earlier
    ``path.resolve(strict=True) != path`` check; only the protection against
    a path component, including the final file, swapped after that check is
    missing on Windows.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    if os.open not in os.supports_dir_fd:
        return os.open(path, flags)
    parts = path.relative_to(base).parts
    if not parts:
        raise IsADirectoryError(str(path))
    directory = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            below = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = below
        return os.open(parts[-1], flags, dir_fd=directory)
    finally:
        os.close(directory)


def attach_files(post_id: str, paths: list[str]) -> list[dict[str, Any]]:
    """Copy files a run made into the artifact store and show them on its post.

    ``paths``: absolute paths inside the scratch folder of the post's duty
    (``session_modes.work_scratch_dir(watch_id)``). At most
    ``agent_posts.MAX_FILES`` on the post in all, each within the upload
    limit (``api.projects.MAX_UPLOAD_SIZE``). All or nothing: every file is
    checked (:func:`_scratch_file`) before any is stored, and the post
    changes only once all are stored. The post records
    ``[{hash, name, size, mime}]`` and is delivered again in place, its card
    drawing one chip per file. Returns the post's files. Blocking. Raises
    ``ValueError`` for anything refused.
    """
    from app.api.projects import MAX_UPLOAD_SIZE
    from app.core.artifact_store import store_bytes
    from app.core.config import settings
    from app.core.session_modes import work_scratch_dir

    post = store.get(post_id)
    if post is None:
        raise ValueError("No such agent post")
    agent = _active_agent(post["agent_id"])
    if not post.get("watch_id"):
        raise ValueError("Only a duty's post can carry files")
    if (not isinstance(paths, (list, tuple)) or not paths
            or not all(isinstance(p, str) for p in paths) or len(set(paths)) != len(paths)):
        raise ValueError("Pass a list of distinct file paths")
    # Files already on the post are counted once stored (a retried run
    # attaching the same files again changes nothing).
    if len(paths) > store.MAX_FILES:
        raise ValueError(f"A post can carry at most {store.MAX_FILES} files")
    scratch = work_scratch_dir(post["watch_id"])
    read = [_scratch_file(scratch, raw, MAX_UPLOAD_SIZE) for raw in paths]
    # Counted before anything is stored (the store's sha256), so a refused
    # attach leaves no blob behind and starts no sync. ``store.attach``
    # checks again under the row lock.
    known = {entry.get("hash") for entry in post.get("files") or []}
    if len(known | {hashlib.sha256(data).hexdigest() for data, _name in read}) > store.MAX_FILES:
        raise ValueError(f"A post can carry at most {store.MAX_FILES} files")
    # Downloads are authorized through the conversation (artifact_access).
    owner_session = post.get("session_id") or agent.get("conversation_session_id")
    entries = []
    for data, name in read:
        mime = _file_mime(name)
        row = store_bytes(data, mime=mime, filename=name, created_by_session=owner_session,
                          runner_id=settings.effective_instance_id)
        entries.append({"hash": row["hash"], "name": name, "size": len(data), "mime": mime})
    return store.attach(post_id, entries)


def visible_text(value: Any) -> Any:
    """``value`` without harness reminder blocks; a fenced example of one stays.

    The rule chat search uses (``harness_reminders.search_visible_text``,
    which tracks Markdown fences line by line), so a duty that quotes a
    snippet holding a reminder inside a ``` or ~~~ fence keeps it. Outer
    whitespace is trimmed only when a block was removed. Non-strings pass.
    """
    from app.core.harness_reminders import search_visible_text

    if not isinstance(value, str):
        return value
    visible = search_visible_text(value)
    return visible if visible == value else visible.strip()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def quiet_window(agent: dict[str, Any], now: datetime) -> tuple[datetime, datetime] | None:
    """``(start, end)`` in UTC of the latest quiet hours that ended at or
    before ``now``, in the zone ``owner_agent.in_quiet_hours`` uses; None
    when quiet hours are off."""
    from app.core.spending_limits import owner_timezone

    try:
        start, end = owner_agent._clock(agent["quiet_start"]), owner_agent._clock(agent["quiet_end"])
    except (KeyError, TypeError, ValueError):
        return None
    if start == end:
        return None
    tz, _name = owner_timezone()
    day = now.astimezone(tz).date()

    def moment(on: Any, clock: Any) -> datetime:
        return datetime.combine(on, clock, tzinfo=tz).astimezone(timezone.utc)

    ended = moment(day, end)
    if ended > now:
        day -= timedelta(days=1)
        ended = moment(day, end)
    began = moment(day if start < end else day - timedelta(days=1), start)
    return began, ended


def brief_pending(agent: dict[str, Any], began: datetime, ended: datetime) -> bool:
    """Whether the agent's active brief is due in the quiet window
    ``[began, ended]`` and its event for it has not reached a final state
    (not fired yet, held by a cap, admitted or running). Blocking."""
    from app.core import watch_sources, watch_values
    from app.db import agent_duties
    from app.db import watches as watch_store

    watch_id = agent_duties.brief_watch_id(agent["id"], active_only=True)
    watch = watch_store.get(watch_id) if watch_id else None
    if not watch:
        return False
    try:
        due = watch_sources.next_daily(watch["source"], began - timedelta(microseconds=1))
    except (KeyError, ValueError):
        return False
    # A schedule counts from ``starts_at`` when set (``watch_sources.next_due``),
    # and never from before the duty existed.
    starts = max(watch_values.at(watch["created_at"]),
                 watch_values.at(watch["source"].get("starts_at") or watch["created_at"]))
    if due > ended or starts >= due:
        return False  # Not this morning's, or it did not start yet when it was due.
    # A daily schedule keys its event by the occurrence (watch_sources.poll).
    event = watch_store.get_event(watch_store.event_id(watch["id"], due.isoformat()))
    # No event yet: due but not fired (the loop, or the worker was off); the
    # grace bounds the wait.
    return event is None or event["status"] in _LIVE_EVENT


def release_due(agent: dict[str, Any], now: datetime | None = None) -> bool:
    """The one rule for whether held posts may be released now. Blocking.

    Never in quiet hours. After them: at once when quiet hours are off or the
    agent has no active brief due that morning; else once the brief's event
    for that morning is final, or :data:`RELEASE_GRACE` after quiet hours
    ended. Every path reaches it through :func:`run_once`: the poster pass,
    the end of quiet hours, a changed quiet window (``AgentSettings`` wakes
    the loop), a brief's final state (``duty_runs.finish`` wakes it), and a
    restart (it reads only durable rows).
    """
    now = now or _now()
    if owner_agent.in_quiet_hours(agent, now):
        return False
    window = quiet_window(agent, now)
    if window is None or now >= window[1] + RELEASE_GRACE:
        return True
    return not brief_pending(agent, *window)


def duty_name(watch_id: str | None) -> str | None:
    """The duty's short name for the post card: its watch's description.

    Read once, at delivery, and stored in the event: a duty renamed or stopped
    later leaves earlier posts as they were. None when the post has no duty
    or the watch is gone.
    """
    if not watch_id:
        return None
    from app.db import watches

    row = watches.get(watch_id)
    name = str((row or {}).get("description") or "").strip()
    return name or None


def _iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()
    return str(value) if value else None


def note_data(post: dict[str, Any], duty: str | None = None,
              session_id: str | None = None) -> dict[str, Any]:
    """The ``system.note`` data of one post, as the card reads it.

    A post's text and trigger come from a run that may have seen harness
    reminder blocks (the agent's own state note among them) and echoed one;
    clients never read those blocks anywhere else. :func:`enqueue_post`
    removes them; this does it again for rows queued before it did.

    A brief carries ``kind`` and its title line ("Morning brief, Wed 9 Dec",
    the delivery day in the owner's zone), written here so every client shows
    the same day.

    A post changed since it was made carries ``revision`` (the reducer keeps
    only the newest, in the first one's place); a progress line also
    ``kind``, ``task_id``, ``done`` and ``updated_at``. Files carry
    ``files`` and ``session_id``, the conversation that authorizes their
    download. A post that never changed has none of these keys.
    """
    extra: dict[str, Any] = {}
    if post.get("kind") == store.KIND_BRIEF:
        from app.core.spending_limits import owner_timezone

        local = datetime.now(timezone.utc).astimezone(owner_timezone()[0])
        extra = {"kind": store.KIND_BRIEF,
                 "title": f"Morning brief, {local:%a} {local.day} {local:%b}"}
    if post.get("kind") == store.KIND_PROGRESS:
        extra = {"kind": store.KIND_PROGRESS, "task_id": post.get("task_id"),
                 "done": bool(post.get("done")),
                 "updated_at": _iso(post.get("updated_at") or post.get("created_at"))}
    if post.get("revision"):
        extra["revision"] = int(post["revision"])
    if post.get("files"):
        extra["files"] = [
            {key: entry.get(key) for key in ("hash", "name", "size", "mime")}
            for entry in post["files"]
        ]
        extra["session_id"] = session_id or post.get("session_id")
    return {
        **extra,
        "post_id": post["id"],
        "agent_id": post["agent_id"],
        "watch_id": post.get("watch_id"),
        "duty_name": duty,
        "run_session_id": post.get("run_session_id"),
        "trigger": visible_text(post.get("trigger")),
        "duration_ms": post.get("duration_ms"),
        "cost_usd": post.get("cost_usd"),
        # The post card renders ``text`` as untrusted markdown (no HTML, no images).
        "text": visible_text(post["text"]),
        "proposed_actions": post.get("proposed_actions"),
    }


def _file_events(post: dict[str, Any], session_id: str) -> list[dict[str, Any]]:
    """One ``artifact.created`` per file, so the conversation references it.

    A download names the conversation (``?session_id=``); when the bytes were
    first stored by another session (the same content), this event is what
    lets that conversation's readers fetch them (``artifact_access``). Stable
    ids: delivering a later revision adds none twice.
    """
    return [{
        "id": f"agent-post-file:{session_id}:{post['id']}:{entry['hash']}",
        "type": "artifact.created",
        "payload": {key: entry.get(key) for key in ("hash", "mime", "size")}
        | {"filename": entry.get("name")},
    } for entry in post.get("files") or []]


def is_blank(post: dict[str, Any]) -> bool:
    """Whether a queued post has no text left to show once reminders are removed."""
    return not str(visible_text(post.get("text")) or "").strip()


def _turn_live(cursor: Any, session_id: str) -> bool:
    cursor.execute(
        "SELECT 1 FROM turns WHERE session_id=%s "
        "AND state NOT IN ('completed','aborted','parked') LIMIT 1", (session_id,),
    )
    return cursor.fetchone() is not None


def deliver(post_id: str, session_id: str) -> bool:
    """Append one pending post to ``session_id``; True when it is (now) posted.

    Raises ``SessionMissingError`` when the conversation is gone. Returns
    False, writing nothing, while a turn is live in the conversation or when
    this worker no longer owns it (a mirror: the owner holds the transcript).

    A row queued before :func:`enqueue_post` stripped reminder blocks may
    have nothing left to show: it is marked posted with no event, so no blank
    card appears.
    """
    from app.db import database, session_events
    from app.db.base import get_db, get_event_db

    session = database.get_session(session_id)
    if session is not None and not owner_agent._owned_here(session):
        logger.warning("Agent conversation %s is owned elsewhere; post %s waits", session_id, post_id)
        return False
    # Before the event transaction, so the session's event counter is not held
    # for a read of another table. A post's watch never changes.
    queued = store.get(post_id)
    duty = duty_name(queued.get("watch_id")) if queued else None
    if queued and is_blank(queued):
        with get_db() as conn:
            post = store.lock(post_id, conn)
            if post is None:
                return False
            if post["status"] == store.PENDING:
                store.mark_posted(post_id, session_id, conn)
                logger.info("Agent post %s had only harness notes; marked posted, not shown", post_id)
            return post["status"] in (store.PENDING, store.POSTED)
    try:
        with get_event_db() as conn:
            cursor = conn.cursor()
            post = store.lock(post_id, conn)
            if post is None:
                return False
            if post["status"] == store.POSTED:
                return True
            if post["status"] != store.PENDING or _turn_live(cursor, session_id):
                return False
            session_events.append_events(session_id, [*_file_events(post, session_id), {
                "id": post["event_id"], "type": "system.note",
                "payload": {"subtype": SUBTYPE, "data": note_data(post, duty, session_id)},
            }], _conn=conn)
            # The append holds the session's event counter until commit. A turn
            # that began meanwhile would put this note inside its reply.
            if _turn_live(cursor, session_id):
                raise _TurnLive
            store.mark_posted(post_id, session_id, conn)
    except _TurnLive:
        return False
    session_events.notify_session_write(session_id, "session_events")
    return True


async def _raise_attention(session_id: str, explicit_id: str, *, fresh: bool = False) -> None:
    from app.services.attention_dispatcher import dispatcher

    try:
        if fresh:
            await dispatcher.reconcile(session_id, explicit_id=explicit_id, fresh=True)
        else:
            await dispatcher.reconcile(session_id, explicit_id=explicit_id)
    except Exception:  # noqa: BLE001 - the post is delivered; the push is best effort
        logger.warning("Agent post attention failed", exc_info=True)


async def _announce(agent_id: str) -> None:
    """At most one phone alert for the releases that finished, then mark them announced.

    The one place a release alerts. A release is finished when every post in
    it is posted, and alerts when one of them needs the owner. Several
    finished together (a release interrupted by quiet hours coming back ends
    with the next one) still raise one alert, under the oldest such release's
    id: a release finishing later is newer, so after a restart between the
    alert and the mark the id is the same and the dispatcher's durable
    receipts drop the repeat. ``fresh``: the morning alerts even while an
    earlier post or question is unanswered; a release after one already
    alerted since quiet hours ended (a brief later than the grace) is an
    ordinary request instead, so one morning alerts once.
    Releases with nothing for the owner to do (a brief and plain posts, blank
    or dropped posts, progress updates) raise nothing and are marked all the
    same, so none stays open, as silent: they are not this morning's alert
    (``announced_since``), and one that needs him later still is.
    """
    agent = await run_sync(owner_agents.get, agent_id)
    session_id = (agent or {}).get("conversation_session_id")
    if not session_id or agent.get("set_aside_at"):
        return
    releases = await run_sync(store.releases_to_announce, agent_id)
    alerting = [release for release in releases if release["waiting"]]
    if alerting:
        window = quiet_window(agent, _now())
        fresh = window is None or not await run_sync(store.announced_since, agent_id, window[1])
        await _raise_attention(session_id, RELEASE_ALERT_PREFIX + alerting[0]["id"], fresh=fresh)
        logger.info("Agent %s released %d post(s) that need the owner; %s", agent_id,
                    sum(release["waiting"] for release in alerting),
                    "one alert raised" if fresh else "after this morning's alert, as an ordinary post")
    await run_sync(store.mark_announced, [release["id"] for release in releases],
                   [release["id"] for release in alerting])


async def run_once() -> int:
    """One poster pass; returns how many posts were delivered."""
    from app.core.watch_manager import watch_manager
    from app.db.session_events import SessionMissingError

    loop = asyncio.get_running_loop()
    turns.poster_waiter = None
    # Only the active agent posts; a set-aside one keeps its posts as they are.
    agent = await run_sync(owner_agent.local_active)
    if agent is None:
        return 0
    due = await run_sync(release_due, agent)
    cards: list[str] = []
    if due:
        await run_sync(store.release, agent["id"])
    else:
        await run_sync(store.hold_pending, agent["id"])
        # Quiet hours hold the alert, never an action card: a post carrying
        # one is drawn now, in a release of its own whose one alert waits for
        # the release rule like any held post's (_announce below never runs
        # while it says no).
        cards = await run_sync(store.held_cards, agent["id"])
        if not cards:
            return 0
        await run_sync(store.release, agent["id"], cards)
    delivered = 0
    for post in await run_sync(store.undelivered, agent["id"]):
        if not due and post["id"] not in cards:
            continue  # Queued during this pass: held on the next.
        if due and not await run_sync(release_due, agent):
            # Quiet hours began during this pass: keep the rest for the morning.
            await run_sync(store.hold_pending, agent["id"])
            break
        session_id, created = await run_sync(owner_agent.ensure_conversation, agent)
        if not session_id:
            break  # Retired or set aside during this pass: nothing more to post.
        if created:
            agent = await run_sync(owner_agents.get, agent["id"])
            await owner_agent._broadcast_created(session_id)
        # Arm before the live-turn check, not after it: settlement could race the await.
        turns.poster_waiter = (session_id, lambda: loop.call_soon_threadsafe(watch_manager.notify))
        try:
            posted = await run_sync(deliver, post["id"], session_id)
        except SessionMissingError:
            # Deleted between the check and the append; replaced next pass.
            logger.info("Agent conversation %s vanished; retrying the post", session_id)
            break
        if not posted:
            break  # A live turn: keep order and try again on the next pass.
        turns.poster_waiter = None
        if is_blank(post):
            continue  # Marked posted with nothing shown: no card, no attention.
        delivered += 1
    if due:
        # A release interrupted by a live turn ends just before the posts made
        # after it: its alert first, so they only update it (one alert, not two).
        await _announce(agent["id"])
        await _alert_waiting(agent["id"])
    if delivered:
        owner_agent.announce_change()
    return delivered


async def _alert_waiting(agent_id: str) -> None:
    """The one phone alert of each post delivered on its own that needs the owner.

    Once per post (``alerted_at``), however often it is delivered again. Read
    from the rows after the pass, so an alert a restart cut off is raised by
    the next pass, under the same explicit id, which the dispatcher never
    alerts twice. A post inside a release is covered by the release's alert
    instead (``mark_announced``).
    """
    for post in await run_sync(store.posts_to_alert, agent_id):
        if post.get("session_id"):
            await _raise_attention(post["session_id"], store.event_id_for(post["id"]))
        await run_sync(store.mark_alerted, post["id"])

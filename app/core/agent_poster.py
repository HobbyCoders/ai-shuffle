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
  raises one phone alert for the whole release once all are posted
  (:func:`_announce`), never one per post. A release cut short by quiet
  hours coming back keeps its posts and ends with the next one, under that
  one alert.
- A deleted conversation, or one this worker no longer owns, is replaced
  (``owner_agent.ensure_conversation``) and the post goes there. Delivery is
  never recorded against a mirror.
- After a post outside a release is delivered the conversation raises
  explicit attention, so a linked phone is told; a release that finished
  before it is announced first, so that post only updates the alert.

Dormant until the owner creates the agent: with no ``owner_agents`` row this
does nothing.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from app.core import owner_agent
from app.db import agent_posts as store
from app.db import owner_agents
from app.db.async_database import run_sync

logger = logging.getLogger(__name__)

SUBTYPE = "agent_post"
#: How long held posts wait, after quiet hours end, for a morning brief that
#: is due but has not finished. A brief admitted at the end of quiet hours is
#: stopped at its 10-minute run deadline (``duty_runs.WORK_DEADLINE_SECONDS``)
#: and settles within a minute of that (``SETTLE_GRACE_SECONDS``) on a pass
#: that runs every few seconds, so 15 minutes covers every brief that will
#: finish at all, with room for a slow start, and no longer.
RELEASE_GRACE = timedelta(minutes=15)
#: The explicit-attention id of a release's one phone alert.
RELEASE_ALERT_PREFIX = "agent-release:"
_LIVE_EVENT = ("pending", "admitted", "running")


class _TurnLive(Exception):
    """A turn started in the conversation; the post waits for the next pass."""


def enqueue_post(
    agent_id: str, text: str, *, post_id: str | None = None, watch_id: str | None = None,
    run_session_id: str | None = None, trigger: str | None = None,
    duration_ms: int | None = None, cost_usd: float | None = None,
    proposed_actions: Any = None, task_id: str | None = None, kind: str = store.KIND_POST,
) -> str:
    """Queue a post for the agent's conversation and return its id.

    ``kind`` ``brief``: the morning brief's post, delivered first in its release.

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
        proposed_actions=proposed_actions, task_id=task_id, kind=kind,
    )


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


def note_data(post: dict[str, Any], duty: str | None = None) -> dict[str, Any]:
    """The ``system.note`` data of one post, as the card reads it.

    A post's text and trigger come from a run that may have seen harness
    reminder blocks (the agent's own state note among them) and echoed one;
    clients never read those blocks anywhere else. :func:`enqueue_post`
    removes them; this does it again for rows queued before it did.

    A brief carries ``kind`` and its title line ("Morning brief, Wed 9 Dec",
    the delivery day in the owner's zone), written here so every client shows
    the same day.
    """
    extra: dict[str, Any] = {}
    if post.get("kind") == store.KIND_BRIEF:
        from app.core.spending_limits import owner_timezone

        local = datetime.now(timezone.utc).astimezone(owner_timezone()[0])
        extra = {"kind": store.KIND_BRIEF,
                 "title": f"Morning brief, {local:%a} {local.day} {local:%b}"}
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
    card appears (:func:`run_once` raises no attention for it either).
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
            session_events.append_events(session_id, [{
                "id": post["event_id"], "type": "system.note",
                "payload": {"subtype": SUBTYPE, "data": note_data(post, duty)},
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
    """One phone alert for the releases that finished, then mark them announced.

    The one place a release alerts. A release is finished when every post in
    it is posted. Several finished together (a release interrupted by quiet
    hours coming back ends with the next one) still raise one alert, under
    the oldest shown release's id: a release finishing later is newer, so
    after a restart between the alert and the mark the id is the same and
    the dispatcher's durable receipts drop the repeat. ``fresh``: the morning
    alerts even while an earlier post or question is unanswered; a release
    after one already announced since quiet hours ended (a brief later than
    the grace) is an ordinary request instead, so one morning alerts once.
    Releases that showed nothing (every post blank or dropped) raise nothing
    and are marked all the same, so none stays open.
    """
    agent = await run_sync(owner_agents.get, agent_id)
    session_id = (agent or {}).get("conversation_session_id")
    if not session_id or agent.get("set_aside_at"):
        return
    releases = await run_sync(store.releases_to_announce, agent_id)
    shown = [release for release in releases if release["shown"]]
    if shown:
        window = quiet_window(agent, _now())
        fresh = window is None or not await run_sync(store.announced_since, agent_id, window[1])
        await _raise_attention(session_id, RELEASE_ALERT_PREFIX + shown[0]["id"], fresh=fresh)
        # ``shown`` counts the brief too, so the line says posts, not held posts.
        logger.info("Agent %s released %d post(s)%s; %s", agent_id,
                    sum(release["shown"] for release in shown),
                    ", the morning brief first" if any(r["brief"] for r in shown) else "",
                    "one alert raised" if fresh else "after this morning's alert, as an ordinary post")
    await run_sync(store.mark_announced, [release["id"] for release in releases])


async def run_once() -> int:
    """One poster pass; returns how many posts were delivered."""
    from app.db.session_events import SessionMissingError

    # Only the active agent posts; a set-aside one keeps its posts as they are.
    agent = await run_sync(owner_agent.local_active)
    if agent is None:
        return 0
    if not await run_sync(release_due, agent):
        await run_sync(store.hold_pending, agent["id"])
        return 0
    await run_sync(store.release, agent["id"])
    delivered = 0
    for post in await run_sync(store.undelivered, agent["id"]):
        if not await run_sync(release_due, agent):
            # Quiet hours began during this pass: keep the rest for the morning.
            await run_sync(store.hold_pending, agent["id"])
            break
        session_id, created = await run_sync(owner_agent.ensure_conversation, agent)
        if not session_id:
            break  # Retired or set aside during this pass: nothing more to post.
        if created:
            agent = await run_sync(owner_agents.get, agent["id"])
            await owner_agent._broadcast_created(session_id)
        try:
            posted = await run_sync(deliver, post["id"], session_id)
        except SessionMissingError:
            # Deleted between the check and the append; replaced next pass.
            logger.info("Agent conversation %s vanished; retrying the post", session_id)
            break
        if not posted:
            break  # A live turn: keep order and try again on the next pass.
        if is_blank(post):
            continue  # Marked posted with nothing shown: no card, no attention.
        delivered += 1
        if not post.get("release_id"):
            # A release interrupted by a live turn ends just before this post:
            # its alert first, so this post only updates it (one alert, not two).
            await _announce(agent["id"])
            await _raise_attention(session_id, store.event_id_for(post["id"]))
    await _announce(agent["id"])
    return delivered

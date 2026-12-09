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
- During the agent's quiet hours pending posts are held, not delivered; the
  check runs before every delivery, so a backlog never drains into quiet
  hours. When quiet hours end they are released (a later slice also releases
  them right after the morning brief, through :func:`release_held`).
- A deleted conversation, or one this worker no longer owns, is replaced
  (``owner_agent.ensure_conversation``) and the post goes there. Delivery is
  never recorded against a mirror.
- After a post is delivered the conversation raises explicit attention, so a
  linked phone is told.

Dormant until the owner creates the agent: with no ``owner_agents`` row this
does nothing.
"""

from __future__ import annotations

import logging
from typing import Any

from app.core import owner_agent
from app.db import agent_posts as store
from app.db import owner_agents
from app.db.async_database import run_sync

logger = logging.getLogger(__name__)

SUBTYPE = "agent_post"


class _TurnLive(Exception):
    """A turn started in the conversation; the post waits for the next pass."""


def enqueue_post(
    agent_id: str, text: str, *, post_id: str | None = None, watch_id: str | None = None,
    run_session_id: str | None = None, trigger: str | None = None,
    duration_ms: int | None = None, cost_usd: float | None = None,
    proposed_actions: Any = None, task_id: str | None = None,
) -> str:
    """Queue a post for the agent's conversation and return its id.

    Blocking. Passing the same ``post_id`` again (a retried run) keeps the
    first post, so one outcome is posted once. The watch manager loop delivers
    it on its next pass; call ``watch_manager.notify()`` to make that sooner.
    """
    if not str(text or "").strip():
        raise ValueError("An agent post needs text")
    agent = owner_agents.get(agent_id)
    if agent is None or agent.get("set_aside_at"):
        raise ValueError("Owner agent does not exist")
    return store.insert(
        agent_id, text, post_id=post_id, watch_id=watch_id, run_session_id=run_session_id,
        trigger=trigger, duration_ms=duration_ms, cost_usd=cost_usd,
        proposed_actions=proposed_actions, task_id=task_id,
    )


def release_held(agent_id: str) -> int:
    """Release every held post for delivery on the next poster pass."""
    return store.release_held(agent_id)


def note_data(post: dict[str, Any]) -> dict[str, Any]:
    return {
        "post_id": post["id"],
        "agent_id": post["agent_id"],
        "watch_id": post.get("watch_id"),
        "run_session_id": post.get("run_session_id"),
        "trigger": post.get("trigger"),
        "duration_ms": post.get("duration_ms"),
        "cost_usd": post.get("cost_usd"),
        # The transcript shows ``text`` until the dedicated post card exists.
        "text": post["text"],
        "proposed_actions": post.get("proposed_actions"),
    }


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
    """
    from app.db import database, session_events
    from app.db.base import get_event_db

    session = database.get_session(session_id)
    if session is not None and not owner_agent._owned_here(session):
        logger.warning("Agent conversation %s is owned elsewhere; post %s waits", session_id, post_id)
        return False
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
                "payload": {"subtype": SUBTYPE, "data": note_data(post)},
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


async def _raise_attention(session_id: str, post_id: str) -> None:
    from app.services.attention_dispatcher import dispatcher

    try:
        await dispatcher.reconcile(session_id, explicit_id=store.event_id_for(post_id))
    except Exception:  # noqa: BLE001 - the post is delivered; the push is best effort
        logger.warning("Agent post attention failed", exc_info=True)


async def run_once() -> int:
    """One poster pass; returns how many posts were delivered."""
    from app.db.session_events import SessionMissingError

    # Only the active agent posts; a set-aside one keeps its posts as they are.
    agent = await run_sync(owner_agent.local_active)
    if agent is None:
        return 0
    if await run_sync(owner_agent.in_quiet_hours, agent):
        await run_sync(store.hold_pending, agent["id"])
        return 0
    await run_sync(store.release_held, agent["id"])
    delivered = 0
    for post in await run_sync(store.undelivered, agent["id"]):
        if await run_sync(owner_agent.in_quiet_hours, agent):
            # Quiet hours began during this pass: keep the rest for the morning.
            await run_sync(store.hold_pending, agent["id"])
            break
        session_id, created = await run_sync(owner_agent.ensure_conversation, agent)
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
        delivered += 1
        await _raise_attention(session_id, post["id"])
    return delivered

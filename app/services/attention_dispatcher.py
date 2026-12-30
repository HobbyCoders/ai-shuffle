"""Durable, owner-worker-only Needs-you state and latest-command outbox.

Inputs are *pending* interactions, Vault waits and the existing prose
question projection, never lifecycle events or bell severity. The owner
agent's conversation has its own rule (#2261): a typed question there is not a
need, and a post is one only while it waits for his answer or carries an action
he has not decided (``agent_posts.waiting``). State travels in
the owner-ordered session catalog. Android also persists version/episode receipts
so retries, reordering and a relay acceptance followed by a crash cannot re-alert.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid

from app.db import session_event_store
from app.db.base import get_db, parse_jsonb
from app.db.async_database import run_sync

logger = logging.getLogger(__name__)

#: ``reconcile`` reasons that say this worker keeps no attention state for the chat.
NOT_HERE = ("worker identity unavailable", "only the chat's owner worker may send")


def reduce_attention(previous, needs, user_position, *, active=True, explicit_id=None, now=None,
                     fresh=False, posts=frozenset(), answered=False, stands=True):
    """Pure state machine with bounded durable identity receipts for replay.

    ``fresh`` with a new ``explicit_id``: alert in a new episode even when
    something already waits, a card or question included (an explicit id
    seen before never re-alerts).

    The last three are the owner agent's conversation only: ``posts``, what
    its posts keep waiting (unlike a card in ``needs``, they leave a standing
    explicit request alone, and never alert by themselves); ``answered``, the
    owner has written there since the last alert, so a need not seen before
    alerts again although an older one still waits; ``stands`` False,
    ``explicit_id`` is a post's alert, whose wait is in ``posts`` and never a
    request that stands by itself."""
    now = time.time() if now is None else now
    state = dict(previous or {})
    state.pop("title", None)  # Discard titles from older, synced receipts.
    seen = dict.fromkeys(state.get("seen", []))
    calls = dict.fromkeys(state.get("calls", []))
    if explicit_id in calls:
        explicit_id = None
    explicit = state.get("explicit")
    # Older states stored only the position; preserve them until cleared.
    position = explicit.get("position") if isinstance(explicit, dict) else explicit
    if explicit is not None and position != user_position:
        explicit = None
    if explicit_id:
        calls[explicit_id] = None
        if stands:
            explicit = {"id": explicit_id, "position": user_position}
    needs = set(needs) if active else set()
    if needs or not active:
        # A real card/question takes over the same episode. An explicit request
        # must not keep it alive after the owner answers/dismisses that card.
        explicit = None
    # A standalone explicit request waits for an owner reply or settlement.
    if explicit is not None:
        needs.add("explicit:" + str(explicit["id"] if isinstance(explicit, dict) else explicit))
    new_need = bool(needs - seen.keys()) or bool(explicit_id and posts and not stands)
    if active:
        needs.update(posts)
    old_needs = set(state.get("needs", []))
    if needs == old_needs and not explicit_id:
        return state, False
    was_pending, pending = bool(old_needs), bool(needs)
    # A fresh request (the agent's morning) alerts even while a card or a
    # question already waits; it is not kept as the wait itself then, so
    # answering that card or question still clears attention. ``explicit_id``
    # is None for an id already in ``calls``: a replay never alerts twice.
    renewed = bool(fresh and explicit_id and active)
    action = ("alert" if pending and ((new_need and (not was_pending or answered)) or renewed)
              else "update" if pending else "clear")
    seen.update(dict.fromkeys(sorted(needs)))
    state.update(needs=sorted(needs), seen=list(seen)[-200:], calls=list(calls)[-200:],
                 explicit=explicit)
    # An idle session's completion, parking, errors or settle cannot enqueue a push.
    if not pending and not was_pending:
        return state, False
    version = int(state.get("version", 0)) + 1
    episode = uuid.uuid4().hex if action == "alert" else state.get("episode", "")
    # ``subject``: the explicit request (an id, never text) that raised this
    # version, or None. An update that only drops needs keeps it: what is left
    # of that alert still has its text. The agent's notification text (#2261)
    # is read by it; ``current_command`` never copies it, so no push carries it.
    subject = explicit_id or (state.get("subject") if pending and needs < old_needs else None)
    state.update(version=version, episode=episode, pending=True, enqueued_at=now, action=action,
                 subject=subject)
    return state, True


def latest_notify_tool_id(session_id):
    return latest_tool_id(session_id, "NotifyDevices")


def latest_tool_id(session_id, name=None):
    with get_db() as conn:
        row = session_event_store.last(conn.cursor(), session_id, ("payload",), types=("tool.use",))
        payload = parse_jsonb(row["payload"]) if row else {}
        if name and str(payload.get("name", "")).split("__")[-1] != name:
            return None
        return payload.get("id") or payload.get("tool_use_id")


def _owned(row, worker_id):
    if not row or not worker_id or row.get("owner_device_id") != worker_id:
        return False
    from app.core.api_user_scope import session_api_user_id
    # Legacy delegated rows inherit the spawning API user's principal.
    return session_api_user_id(row) is None


def _state(row):
    return dict(parse_jsonb(row.get("push_attention_state")) or {})


def _agent_inputs(cursor, session_id, previous, position, explicit_id):
    """What the owner agent's posts add to ``reduce_attention`` for this chat.

    Returns ``(previous, explicit_id, extra)``; ``extra`` (its keyword
    arguments) is None for every chat but the active agent's conversation.
    What a post keeps waiting is read from the rows (``agent_posts.waiting``)
    and ends with them, so no request a post raised ever stands by itself: one
    an older build left standing, for a plain post or in a retired agent's
    chat, is dropped here.
    """
    from app.db import agent_posts

    standing = previous.get("explicit")
    if agent_posts.is_post_alert(standing.get("id") if isinstance(standing, dict) else standing):
        previous = {**previous, "explicit": None}
    post_alert = agent_posts.is_post_alert(explicit_id)
    found = agent_posts.waiting(cursor, session_id, explicit_id if post_alert else None)
    if found is None:
        return previous, None if post_alert else explicit_id, None
    posts, raised = found
    extra = {"posts": posts, "answered": previous.get("position") not in (None, position)}
    if post_alert:
        extra["stands"] = False
        if not raised:
            explicit_id = None  # Decided or answered before its alert.
    return previous, explicit_id, extra


def _transition(session_id, worker_id, private_needs, explicit_id=None, fresh=False):
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT * FROM sessions WHERE id=%s FOR NO KEY UPDATE", (session_id,))
        row = c.fetchone()
        if not _owned(row, worker_id):
            return None
        row = dict(row)
        previous = _state(row)
        c.execute("""SELECT id FROM pending_interactions WHERE session_id=%s
            AND kind IN ('question', 'permission') AND state='pending'
            AND (expires_at IS NULL OR expires_at > NOW())""", (session_id,))
        needs = {"interaction:" + str(r["id"]) for r in c.fetchall()}
        needs.update(private_needs)
        seq, epoch = row.get("last_assistant_question_seq"), row.get("last_assistant_question_epoch")
        user_seq, user_epoch = row.get("last_user_message_seq"), row.get("last_user_message_epoch")
        position = [user_epoch, user_seq]
        reduced, explicit_id, agent = _agent_inputs(c, session_id, previous, position, explicit_id)
        if agent is None and seq is not None and epoch is not None and (
                user_seq is None or (user_epoch == epoch and seq > user_seq)):
            needs.add(f"prose:{epoch}:{seq}")
        # Background/child sessions may start outside Active. Only an actual
        # settlement boundary (not is_active=False alone) dismisses their waits.
        # A post the owner's agent made after it (#2261) is a new boundary, as
        # a turn is: the settlement already dismissed the prose and cards
        # before it, so only the post's own request is live. Only the agent's
        # conversation has such notes, so other chats are unchanged.
        boundary = session_event_store.last(
            c, session_id, ("event_type",), text={"subtype": ("subtype",)},
            types=("turn.started", "message.user", "system.note"), match=session_event_store.Match(
                "event_type <> 'system.note' OR payload->>'subtype' IN ('session_settled', 'agent_post')", (),
                lambda row: row.event_type != "system.note" or row.at(("subtype",)) in ("session_settled", "agent_post")))
        active = not (boundary and boundary["subtype"] == "session_settled")
        state, changed = reduce_attention(reduced, needs, position, active=active,
            explicit_id=explicit_id, fresh=fresh, **(agent or {}))
        if agent is not None and state.get("needs") and (
                "position" not in state or changed and state["action"] == "alert"):
            state["position"] = position  # Where the owner had written to when last alerted.
        if state != previous:
            c.execute("UPDATE sessions SET push_attention_state=%s WHERE id=%s", (json.dumps(state), session_id))
    if state != previous:
        from app.db.session_events import notify_session_write
        notify_session_write(session_id, "sessions")
        if agent is not None and state.get("needs") != previous.get("needs"):
            _announce_agent()
    return state


def _announce_agent():
    """The agent's row follows its needs here and, through its display copy, on other workers."""
    from app.core import owner_agent

    try:
        owner_agent.publish()
    except Exception:  # noqa: BLE001 - the copy is published again every loop pass
        logger.warning("Agent display copy publish failed", exc_info=True)
    owner_agent.announce_change()


def standing_request(session_id):
    """Whether a ``NotifyDevices`` request still waits for the owner's reply in this chat."""
    from app.db import agent_posts

    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT push_attention_state, last_user_message_epoch, last_user_message_seq"
                  " FROM sessions WHERE id=%s", (session_id,))
        row = c.fetchone()
    explicit = _state(row).get("explicit") if row else None
    if explicit is None:
        return False
    # Older states stored only the position. He has replied once it moved.
    asked, position = (explicit.get("id"), explicit.get("position")) if isinstance(explicit, dict) else (None, explicit)
    return position == [row["last_user_message_epoch"], row["last_user_message_seq"]] \
        and not agent_posts.is_post_alert(asked)


def _candidates(worker_id):
    # Expiries and crashed/restarted dispatches do not depend on a websocket or hook.
    with get_db() as conn:
        c = conn.cursor()
        c.execute("""SELECT s.id FROM sessions s WHERE s.owner_device_id=%s AND s.api_user_id IS NULL
            AND (s.last_assistant_question_seq IS NOT NULL OR s.push_attention_state->>'pending' = 'true'
                 OR s.push_attention_state->'needs' <> '[]'::jsonb
                 OR EXISTS (SELECT 1 FROM pending_interactions i WHERE i.session_id=s.id AND i.state='pending'))""", (worker_id,))
        return [r["id"] for r in c.fetchall()]


def current_command(session_id, worker_id):
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT * FROM sessions WHERE id=%s", (session_id,))
        row = c.fetchone()
        if not _owned(row, worker_id):
            return None
        state = _state(row)
        if not state.get("version"):
            return None
        return {"type": "attention", "worker_id": worker_id, "session_id": session_id,
                "version": str(state["version"]), "episode": state.get("episode", ""),
                "action": state["action"], "title": "AI Shuffle",
                "body": "A chat needs you",
                "expires_at": str(int(state.get("enqueued_at", 0) + 600))}


def _ack(session_id, worker_id, version):
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT * FROM sessions WHERE id=%s FOR NO KEY UPDATE", (session_id,))
        row = c.fetchone()
        if not _owned(row, worker_id):
            return
        state = _state(row)
        if state.get("version") != version:
            return
        state["pending"] = False
        c.execute("UPDATE sessions SET push_attention_state=%s WHERE id=%s", (json.dumps(state), session_id))
    from app.db.session_events import notify_session_write
    notify_session_write(session_id, "sessions")


class AttentionDispatcher:
    def __init__(self, sender=None):
        self.sender = sender
        self.loop = None
        self.dirty = set()
        self.wakeup = None
        self.lock = asyncio.Lock()

    @staticmethod
    def worker_id():
        from app.network import engine
        ctx = engine.context()
        return ctx.device_id if ctx else None

    def wake(self, session_id):
        loop, event = self.loop, self.wakeup
        if loop and event:
            def add():
                if self.wakeup is event:
                    self.dirty.add(session_id)
                    event.set()
            try:
                loop.call_soon_threadsafe(add)
            except RuntimeError:
                # The DB commit must remain successful if shutdown closed the
                # loop after this thread captured it. Startup scans durable state.
                pass

    @staticmethod
    def private_needs(session_id):
        from app.core.vault_access import broker
        now = time.time()
        # Push belongs to the executing session, even when the UI surfaces a
        # child's Vault card in its parent panel on another worker.
        return {"access:" + item.attention_id for item in list(broker.requests.values()) + list(broker.actions.values())
                if item.attention_id and item.session_id == session_id and item.expires_at > now
                and not (item.result if hasattr(item, "result") else item.decision).done()}

    async def reconcile(self, session_id, explicit_id=None, *, fresh=False):
        """``fresh``: a new explicit request starts its own alert even while an
        earlier one still waits (the agent's one morning alert)."""
        async with self.lock:
            worker_id = await run_sync(self.worker_id)
            if not worker_id:
                return {"sent": False, "reason": NOT_HERE[0]}
            state = await run_sync(_transition, session_id, worker_id, self.private_needs(session_id), explicit_id,
                                   fresh)
            if state is None:
                return {"sent": False, "reason": NOT_HERE[1]}
            from app.services.push_notification import push_notification_service, delivered_count, failure_reason
            if self.sender is None and not await run_sync(push_notification_service.is_linked):
                if state.get("pending"):
                    await run_sync(_ack, session_id, worker_id, state["version"])
                return {"sent": False, "reason": "not_linked"}
            if not state.get("pending"):
                return {"sent": False, "deduplicated": True, "reason": "attention already reconciled"}
            # Recheck ownership/latest state immediately before transport. Never send stale work.
            command = await run_sync(current_command, session_id, worker_id)
            if command is None or int(command["version"]) != state["version"]:
                return {"sent": False, "reason": "attention changed"}
            expired = time.time() > state["enqueued_at"] + 600
            if expired:
                results = []
            else:
                sender = self.sender or push_notification_service
                results = await sender.send_to_all_devices("AI Shuffle", command["body"], data=command, raise_lookup_errors=True)
            # Transient relay failures stay pending. Unlinked/invalid recipients
            # are terminal, not a backlog that would alert on a later sign-in.
            if not results or all(r.success or r.simulated or r.invalid_token or r.not_linked or r.permanent_failure for r in results):
                await run_sync(_ack, session_id, worker_id, state["version"])
            if any(r.not_linked for r in results):
                return {"sent": False, "reason": failure_reason([r for r in results if r.not_linked])}
            accepted = delivered_count(results)
            result = {"sent": accepted > 0, "accepted": accepted,
                      "note": "Relay acceptance is not proof of display or that the owner has seen it."}
            if not accepted:
                result["reason"] = "attention expired" if expired else failure_reason(results)
            return result

    async def run(self):
        self.loop = asyncio.get_running_loop()
        self.wakeup = asyncio.Event()
        try:
            while True:
                try:
                    worker = await run_sync(self.worker_id)
                    ids = set(await run_sync(_candidates, worker)) if worker else set()
                except Exception:
                    logger.warning("Attention scan unavailable; retrying")
                    ids = set()
                ids.update(self.dirty)
                self.dirty.clear()
                self.wakeup.clear()
                for sid in ids:
                    try:
                        await self.reconcile(sid)
                    except Exception:
                        logger.warning("Attention reconciliation failed", exc_info=True)
                try:
                    await asyncio.wait_for(self.wakeup.wait(), timeout=15)
                except asyncio.TimeoutError:
                    pass
        finally:
            self.loop = None
            self.wakeup = None


dispatcher = AttentionDispatcher()


def wake(session_id):
    dispatcher.wake(session_id)

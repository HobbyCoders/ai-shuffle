"""The one spawn path.

A :class:`SessionRuntime` executes exactly one ``turns`` row end-to-end:

1. claim the fenced run lease (MANDATORY — no claim means the turn stays queued);
2. take the session's single live slot via ``turns.start_turn`` (loses cleanly);
3. reset per-turn task bookkeeping, acquire the per-session **reader token**, and
   stop any running idle reader (so this pump is the session's single reader);
4. build a :class:`~app.core.turn_recorder.TurnRecorder` bound to the INJECTED
   ``(run_id, fence_token, turn_id)`` (``create_for_run`` — no self-claim);
5. run the pump by WRAPPING ``query_engine._stream_to_websocket_impl`` — its
   internals are untouched; the recorder observes every yielded event (SSE is the
   delivery path) and a broadcast adapter carries the WS frames;
6. **finalize** (always, in a ``finally``): decide ``completed | aborted |
   parked`` — the park gate is ``task_registry.get_parking_background_work`` OR
   ``has_unresolved_background_launches`` — settle/park the turn and release
   the reader token;
7. release the run lease in the outer ``finally`` and fire the injectable
   ``on_turn_settled`` scheduler seam (``turn_scheduler`` registers it) — but
   ONLY when finalize actually performed the DB transition (a racer that
   settled first already fired it). Special case: after an escalation-keep
   (``interrupt()`` flipped the turn to ``draining`` and cancelled the wedged
   pump), ``execute()`` runs the DRAIN reader itself, under its still-live
   lease, and the reader's ``_settle_drained`` settles + fires instead.

The single-reader invariant is STRUCTURAL: a per-session ``asyncio.Lock``
(the *reader token*) is acquired by both this pump and the idle reader
(:mod:`app.core.idle_reader`), so they can never read the pooled client
concurrently. There is deliberately NO ``deferred_delivery`` concept.

All turn sources use this runtime through the turn manager and scheduler.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import time
from weakref import WeakValueDictionary
from pathlib import Path
from typing import Any, Awaitable, Callable, Coroutine, Dict, List, Optional, Set

from app.core import talk_control
from app.core.config import settings
from app.core.permission_handler import permission_handler
from app.core.turn_recorder import (
    TurnRecorder,
    record_interrupting,
    record_parked,
    start_detached,
)
from app.db import runs as runs_db
from app.db import turns as turns_db
from app.db.async_database import run_lease, run_sync

logger = logging.getLogger(__name__)

# Lease timing — identical to the TurnRecorder self-claim.
RUN_LEASE_TTL_SECONDS = 60
RUN_LEASE_RENEW_SECONDS = 20


def _notify_run_change(session_id: str, *, force: bool = False) -> None:
    """Run-lifecycle hook for the board spinner (streaming_status re-check).

    The v2 claim/release boundary is INVISIBLE to streaming_status's own
    triggers (the event gateway only ticks on event appends, and the terminal
    append lands before release), so without an explicit notify the spinner-off
    waits for the 15s sweep and a back-to-back turn's ON frame is suppressed as
    "unchanged". Lazy import + never raises: a status bug must never break the
    turn.
    """
    try:
        from app.core import streaming_status

        streaming_status.notify(session_id, force=force)
    except Exception:
        logger.debug(
            "SessionRuntime: streaming_status notify failed for %s",
            session_id, exc_info=True,
        )
    # Peers read this session's runtime summary (Working/Idle) from the
    # network; a claim or release must reach them without the scanner's
    # idle backoff. Post-commit, cheap, never raises.
    try:
        from app.db.session_events import notify_session_write

        notify_session_write(session_id, "session_runtime")
    except Exception:
        logger.debug("SessionRuntime: network wake failed for %s", session_id, exc_info=True)

# How long a runtime-driven interrupt waits for the turn to settle before it
# escalates (mirrors chat_ws_handler._INTERRUPT_DRAIN_TIMEOUT_SECONDS). Tests
# shrink it.
ESCALATION_TIMEOUT_SECONDS = 8.0
# How long a step cut by "Send now" may take to stop before the turn is
# interrupted instead (``SessionRuntime._watch_send_now``).
SEND_NOW_STUCK_SECONDS = 15.0
# How long an interrupt stands behind each step ahead of the provider signal. A
# step that outlasts this carries on beside the signal: Stop must reach the
# provider whatever the event log's locks are doing (#1065).
INTERRUPT_STEP_WAIT_SECONDS = 0.25
_SETTLE_POLL_SECONDS = 0.05
# How long an interrupt lets a pump finish on its own once another path has
# already settled the turn (a stopped Task child's turn is settled by its
# parent's teardown), before it cancels the pump. Tests shrink it.
ORPHANED_PUMP_GRACE_SECONDS = 3.0


# ---------------------------------------------------------------------------
# Reader token — per-session single-reader slot (Lock-guarded).
# ---------------------------------------------------------------------------
# The turn pump AND the idle reader both acquire the SAME per-session lock, so
# the single-reader invariant (only one coroutine reads the pooled adapter at
# a time) is structural rather than enforced by call discipline.
# Holders and acquire() waiters keep the token alive. Once nobody uses it, the
# registry must not retain every session ever visited. Do not manually pop a
# lock on release: a queued waiter would then race a newly created token.
_reader_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
# Running idle-reader task per session, so a starting turn can stop it first.
_idle_readers: Dict[str, asyncio.Task] = {}

# Live SessionRuntime per session — the command→runtime interrupt seam. A
# runtime registers itself here the instant it WINS ``start_turn`` (so it owns
# the adapter interrupt + evict/drain escalation), and self-guarded-pops in the
# outer finally. ``turn_manager.interrupt`` flips the durable row first, then a
# boot-wired executor routes to ``get_live_runtime(sid).interrupt(mode)``. No
# live runtime (crash/other install) → the durable ``interrupting`` row stands
# and ``reap_expired`` is the backstop. Only mutated on the event loop.
_live_runtimes: Dict[str, "SessionRuntime"] = {}


def get_live_runtime(session_id: str) -> Optional["SessionRuntime"]:
    """Return the live :class:`SessionRuntime` executing ``session_id``'s turn,
    or ``None`` when no runtime in THIS process owns the session (already
    settled, never started here, or owned by another install)."""
    return _live_runtimes.get(session_id)


def live_turn_ids() -> Set[str]:
    """Turn ids this process is executing right now.

    The reap sweep reads only the DB, and a lease can lapse under a turn that
    is still running here (a stalled loop, a DB outage longer than the TTL).
    Requeueing such a turn would let the next claim pass start it a second
    time while the first run is still going, so the sweep skips these.
    Other processes still reap it, and fencing stops this runner's writes the
    moment one of them claims the session."""
    return {runtime.turn_id for runtime in _live_runtimes.values()}


# Peer traffic shares the safe-boundary queue, never the user's authority or
# editable queue view. Internal wake/automation turns are not interjections.
_STEERABLE_SOURCES = ("user", "queue", "agent_message")

# Override keys that BIND a turn's run and cannot change once it started. A
# queued message asking for a different one of these is a request the live turn
# cannot honor, so it waits and runs as its own turn instead of being folded in
# under settings the user did not pick. ``fast`` and ``context_window`` are
# deliberately NOT in this set: they shape throughput and
# budget rather than which agent answers.
_STEER_BINDING_KEYS = ("model", "provider", "effort", "permission_mode", "workspace_project_ids")

# Binding keys whose ABSENCE on a queued row means "keep this chat's current
# value", exactly as the run path reads it: ``query_options`` falls back to the
# session's stored folders and ``set_session_run_binding`` leaves them alone
# when a turn names none. Such a row joins only while the live turn still has
# the chat's stored set (the owner may have changed it mid-turn); a row that
# NAMES a different set is refused. A message from another device always
# arrives without one — the control route never carries a folder list, so no
# peer can grant the agent a folder — and without this it waited out every
# turn started with an extra folder.
_STEER_INHERITED_WHEN_ABSENT = frozenset({"workspace_project_ids"})

# The other binding keys a row may leave out, and the session column the run
# path reads instead (``query_options``: the override, else the chat's stored
# binding). A row naming none of them, such as "Message all active chats",
# which sends only the text, joins only while the live turn runs on the chat's
# stored value; without this it waited out every turn the composer started.
_STEER_STORED_COLUMNS = {
    "model": "model", "provider": "provider_id", "effort": "effort", "permission_mode": "permission_mode",
}

# ``_steer_refusal`` reads the stored folders and binding itself unless handed them.
_UNREAD = object()
# The owner as the one who asked for a turn, apart from any key's id.
_OWNER = object()


def _binding_value(value: Any) -> Optional[str]:
    """A scalar binding as the run path uses it: blank is no value."""
    return (value.strip() or None) if isinstance(value, str) else (value or None)


def _needs_upload_setup(payload: Optional[Dict[str, Any]]) -> bool:
    """Attachments this worker must admit or write before the prompt is usable.

    Blobs sent through another worker and chips restored by a rewind; a fresh
    local file (``upload_paths`` alone) is already on this disk.
    """
    payload = payload or {}
    return bool(payload.get("upload_blob_ids") or payload.get("upload_references"))


def joins_live_turn(session_id: str, payload: Dict[str, Any]) -> bool:
    """Whether an agent message stamped ``payload`` may join the turn running in
    ``session_id``: the rule a queued row is held to (``_same_requester``). May
    block, so call it off the loop."""
    runtime = _live_runtimes.get(session_id)
    return runtime is None or runtime._same_requester({"source": "agent_message", "payload": payload})


async def try_steer_pending(session_id: str) -> int:
    """Try to hand this session's queued user messages to its RUNNING turn.

    A no-op unless THIS process owns the session's live turn: a session running
    on another install falls back to the ordinary drain (cross-install steering
    is not a thing this build does), and so does one with nothing live.

    Returns the number of messages actually handed over. Never raises — a steer
    is an optimization over the queue, and the queue is already durable.
    """
    runtime = _live_runtimes.get(session_id)
    if runtime is None:
        return 0
    try:
        return await runtime.steer_pending()
    except Exception:  # noqa: BLE001 — the drain is the correctness path.
        logger.warning(
            "SessionRuntime: steer attempt failed for %s", session_id,
            exc_info=True,
        )
        return 0


async def try_steer_task_notification(
    session_id: str,
    prompt: str,
    *,
    notification_id: str,
    frames: Optional[List[Dict[str, Any]]] = None,
    task_ids: Optional[List[str]] = None,
    held_peer_messages: str = "",
) -> bool:
    """Try to hand a terminal ``<task-notification>`` to this session's RUNNING
    turn, so a background completion reaches the model at the next cell boundary
    instead of waiting out the whole turn.

    The same channel :func:`try_steer_pending` uses for a mid-turn user message,
    with one difference that shapes everything: a user's steer has a durable
    queue row behind it, so an undelivered one simply runs as its own turn. A
    notification has no row, so this call also carries ``frames``/``task_ids`` —
    the runtime hands them back to the scheduler when the receipt arrives (latch
    ``terminal_notified``) or when the turn ends without one (enqueue the
    ordinary at-rest wake after all).

    True only when the engine ACCEPTED the submission. False — never an
    exception — when there is nothing to steer into: no runtime for this session
    in this process (the at-rest case, and a session running on another install),
    no adapter, or a turn already being interrupted. The caller enqueues the
    ordinary wake on False.
    """
    runtime = _live_runtimes.get(session_id)
    if runtime is None:
        return False
    try:
        return await runtime.steer_task_notification(
            prompt,
            notification_id=notification_id,
            frames=list(frames or []),
            task_ids=list(task_ids or []),
            **({"held_peer_messages": held_peer_messages} if held_peer_messages else {}),
        )
    except Exception:  # noqa: BLE001 — the queued wake is the correctness path.
        logger.warning(
            "SessionRuntime: task-notification steer failed for %s", session_id,
            exc_info=True,
        )
        return False


async def try_cancel_steer(session_id: str, turn_id: str, *, withdraw: bool = False) -> str:
    """Adjudicate an attempt to un-send queued turn ``turn_id``.

    Pass ``withdraw=True`` when the caller is about to remove the row: it is
    then never steered into the running turn again, even by a pass that runs
    while the removal is still being written (``SessionRuntime.cancel_steer``).

    Returns one of:

    * ``"not_submitted"`` — the row was never handed to a live engine (no
      runtime here, or this turn was never steered), so removing it is a
      plain queue operation;
    * ``"cancelled"`` — it was submitted as a steer and has now been recalled;
      it will never reach the model, so it is safe to remove;
    * ``"delivered"`` — the model already has the text. The row is no longer
      the queue's to remove: the delivery receipt absorbs it into the
      transcript.

    Never raises — an adjudication failure falls back to ``"not_submitted"``,
    which simply removes the row.
    """
    runtime = _live_runtimes.get(session_id)
    if runtime is None:
        return "not_submitted"
    try:
        return await runtime.cancel_steer(turn_id, withdraw=withdraw)
    except Exception:  # noqa: BLE001
        logger.warning(
            "SessionRuntime: steer cancel adjudication failed for %s turn %s",
            session_id, turn_id, exc_info=True,
        )
        return "not_submitted"


async def settle_steers_for_stop(session_id: str, turn_ids: List[str]) -> None:
    """Give each waiting message of a Stop one outcome before it leaves the queue.

    Only the engine knows whether the model was handed a message. One it was not
    is taken back here, so the Stop may call it "Not sent". One it was has a
    receipt in the engine's log, and is recorded and taken off the queue as
    delivered before this returns, so the Stop finds nothing to call unsent.
    Never raises.
    """
    runtime = _live_runtimes.get(session_id)
    if runtime is None:
        return
    try:
        await runtime.settle_steers_for_stop(turn_ids)
    except Exception:  # noqa: BLE001 - the Stop still clears the queue
        logger.warning("SessionRuntime: settling steers for a Stop failed for %s",
                       session_id, exc_info=True)


async def try_send_now(session_id: str, row_id: str, turn_id: Optional[str] = None) -> bool:
    """Get the queued message ``row_id`` read now by the turn that is running.

    True when nothing more is needed: the running step is being cut for it, or
    there is nothing to cut (it was read already, it is gone, or the turn
    ``turn_id`` the user was looking at is over and the queue runs it). False
    when only ending the turn delivers it now: an agent that cannot be cut
    mid-turn, or a message that has to run as its own turn (another model or
    agent, a /compact).
    """
    runtime = _live_runtimes.get(session_id)
    if runtime is None:
        return False
    try:
        return await runtime.send_now(row_id, turn_id)
    except Exception:  # noqa: BLE001 - the interrupt path still delivers it.
        logger.warning("SessionRuntime: send now failed for %s turn %s",
                       session_id, row_id, exc_info=True)
        return False


def get_reader_lock(session_id: str) -> asyncio.Lock:
    """Return (creating on first use) the session's reader-token lock.

    ``asyncio.Lock`` does not bind to a loop at construction (3.10+), so lazy
    creation from any context is safe.
    """
    lock = _reader_locks.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _reader_locks[session_id] = lock
    return lock


def start_idle_reader(session_id: str, *, drain_turn_id: str) -> None:
    """Start the drain reader that settles ``drain_turn_id`` (a wedged runner
    escalated to ``draining``) ``aborted`` once its client is safe to evict.

    Does nothing while one is already running. The reader acquires the reader
    token itself, so it can never race a turn pump.
    """
    from app.core import idle_reader

    existing = _idle_readers.get(session_id)
    if existing is not None and not existing.done():
        logger.debug(
            "SessionRuntime: idle reader already running for %s — not starting a second",
            session_id,
        )
        return
    task = asyncio.create_task(
        idle_reader.run_idle_reader(session_id, drain_turn_id=drain_turn_id)
    )
    task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
    _idle_readers[session_id] = task
    logger.debug("SessionRuntime: idle reader started for %s", session_id)


async def stop_idle_reader(session_id: str) -> None:
    """Cancel and await the session's idle reader, if running. Never raises."""
    task = _idle_readers.pop(session_id, None)
    if task is None or task.done():
        return
    task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):  # noqa: BLE001
        pass


def _drop_idle_reader_self(session_id: str) -> None:
    """Remove the CURRENT idle-reader task from the registry iff it is still us."""
    current = asyncio.current_task()
    if _idle_readers.get(session_id) is current:
        _idle_readers.pop(session_id, None)


# ---------------------------------------------------------------------------
# Scheduler seam — on_turn_settled (the real handler is turn_scheduler's).
# ---------------------------------------------------------------------------
_on_turn_settled: Optional[Callable[..., Any]] = None


def register_scheduler(hook: Optional[Callable[[str, str, str], Any]]) -> None:
    """Register (or clear, with ``None``) the settlement callback.

    Called with ``(session_id, turn_id, outcome)`` after every settlement
    (completed/aborted/parked). ``turn_scheduler.install`` registers the real
    one; tests inject a spy. Default: no-op.
    """
    global _on_turn_settled
    _on_turn_settled = hook


async def _fire_on_turn_settled(session_id: str, turn_id: str, outcome: str) -> None:
    """Fire the registered settlement callback, if any. Never raises."""
    if outcome in ("completed", "aborted"):
        from app.core.lifecycle_events import enqueue
        enqueue(outcome, session_id, turn_id)
    hook = _on_turn_settled
    if hook is None:
        return
    try:
        result = hook(session_id, turn_id, outcome)
        if asyncio.iscoroutine(result):
            await result
    except Exception:  # noqa: BLE001 — settlement must never break turn teardown.
        logger.warning(
            "SessionRuntime: on_turn_settled hook failed for %s turn %s",
            session_id, turn_id, exc_info=True,
        )


# ---------------------------------------------------------------------------
# Broadcast adapter seam — the non-render WS frames.
# ---------------------------------------------------------------------------
# Render frames ride the recorder → session event log → SSE. The remaining
# lifecycle/permission WS frames go through this adapter: to the origin socket
# when the turn's ``source`` is ``user`` and the socket is alive, plus a fan-out
# to the other registered devices via sync_engine. Injectable so a transport
# can override the exact wire mechanics.
_broadcaster: Optional[Callable[..., Awaitable[None]]] = None


def register_broadcaster(hook: Optional[Callable[..., Awaitable[None]]]) -> None:
    """Register (or clear) the broadcast adapter used for WS frames."""
    global _broadcaster
    _broadcaster = hook


async def _default_broadcast(
    session_id: str,
    event: Dict[str, Any],
    *,
    source: str,
    origin_send: Optional[Callable[[Dict[str, Any]], Awaitable[bool]]],
    origin_device_id: Optional[str],
) -> None:
    """Default broadcast adapter. Never raises (a delivery bug must never break
    the pump — the recorder keeps appending regardless)."""
    # Origin-socket passthrough — ONLY for a user-initiated turn with a live
    # socket. Server-originated turns (queue/unpark/failover/automation/...) have
    # no owning socket to pass through to.
    if source == "user" and origin_send is not None:
        try:
            await origin_send(event)
        except Exception:  # noqa: BLE001
            logger.debug("SessionRuntime: origin_send failed for %s", session_id, exc_info=True)
    # Fan the frame out to the other devices watching the session.
    try:
        from app.core.sync_engine import SyncEvent, sync_engine

        await sync_engine.broadcast_event(
            SyncEvent(
                event_type="stream_frame",
                session_id=session_id,
                data=event,
                source_device_id=origin_device_id,
            ),
            exclude_device_id=origin_device_id,
        )
    except Exception:  # noqa: BLE001
        logger.debug("SessionRuntime: device fan-out failed for %s", session_id, exc_info=True)


# ---------------------------------------------------------------------------
# Render-frame trim.
# ---------------------------------------------------------------------------
# Raw RENDER frames ride the recorder → session event feed (SSE); only the
# frames the frontend consumes for NON-render purposes may hit the WS/broadcast
# path, or render content is double-delivered.
_WS_TRIMMED_RENDER_FRAMES = frozenset({
    "chunk",
    "stream_delta",
    "stream_block_start",
    "stream_block_stop",
    "stream_message_delta",
    "task_progress",
    "system",
    "usage_update",
    # The complete assistant text block and the thinking marker. The pump
    # yields these AFTER the deltas that already carried the same content, and
    # they are pure render payload: the frontend WS dispatcher has no case for
    # either (they fall through to `default: break`), so every byte would be
    # serialized, fanned out to every watching device, parsed and discarded.
    # The content still reaches every client on the SSE feed as coalesced
    # deltas — this only stops the duplicate on the WS leg.
    "text",
    "thinking_block",
    # Not a render frame, but no WS consumer either: provider liveness for the
    # Task worker watchdog, which reads it from the event log.
    "provider_alive",
    # When a call of a batch began: the transcript reads it from the SSE feed.
    "tool_started",
})

# Cap on the serialized size of a tool frame's ``input`` on the WS leg.
# The frontend's `tool_use` / `subagent_tool_use` handlers read ONLY
# `session_id` and `id` (they just maintain the pendingTools set); the rendered
# arguments come from the SSE feed. A multi-MB Write/Edit payload would
# otherwise be fanned out to every device for nothing. The frame itself must still be
# delivered (it is correctness-bearing for the pendingTools set), so the frame
# is kept and only its oversized input is replaced by a marker.
_WS_MAX_TOOL_INPUT_CHARS = 4096
_WS_TOOL_INPUT_FRAMES = frozenset({"tool_use", "subagent_tool_use"})

_WS_KEPT_SUBAGENT_FRAMES = frozenset({"subagent_tool_use", "subagent_tool_result"})

# Frames that only the MODEL can produce. A steer is folded into a tool result,
# so one of these arriving after a delivery receipt means the model has been
# round-tripped WITH the interjection in its context — it read it. Tool results
# are deliberately absent: they are the carrier, not the model's reply to it.
_MODEL_OUTPUT_FRAMES = frozenset({
    "chunk",
    "text",
    "stream_delta",
    "stream_block_start",
    "thinking_block",
    "tool_use",
})

# Bounded retry for the absorb that retires a delivered steer's queue row.
_ABSORB_ATTEMPTS = 3
_ABSORB_BACKOFF = 0.2

# How long a Stop leaves the receipt of a message the model already has to the
# turn's own stream, which records it at its exact place. Past that the Stop
# records it itself: this decides where the message stands, never whether.
_STEER_RECEIPT_WAIT_SECONDS = 3.0

# Prepended to the prompt of a turn whose text fluid already delivered as a
# mid-turn interjection but whose queue row could not be retired. The re-run is
# unavoidable at that point; saying so beats letting the model wonder why it is
# being asked the same thing twice.
_REDELIVERY_NOTE = (
    "[note: this message was already delivered to you mid-turn, folded into a "
    "tool result, but that delivery could not be confirmed — so it is being sent "
    "again. If you have already acted on it, say so briefly instead of redoing "
    "the work.]"
)


def _steer_automatic(row: Dict[str, Any]) -> Dict[str, bool]:
    """What a steer says of an answer Away mode gave. Reads only the row in hand."""
    return {"automatic": True} if turns_db.automatic_answer(row) else {}


def _with_voice_note(prompt: str, payload: Optional[Dict[str, Any]]) -> str:
    """The engine-facing text of a turn the caller started in a voice call, or
    of the owner's yes or no to an approval whose call was answered "not run
    yet" (``owner_confirm.engine_note``).

    The voice guidance is appended to that turn's own message, the way the
    per-turn environment note is, so the system prompt (the provider's cached
    prefix) is byte-identical for typed and spoken turns. Only the engine sees
    it: the stores and the transcript keep the row's prompt.
    """
    payload = payload or {}
    if not prompt:
        return prompt
    # The owner's yes or no to a request whose call was answered "not run
    # yet": the agent learns the outcome with the owner's own words (#523).
    from app.core.owner_confirm import engine_note

    approval = engine_note(payload)
    if approval:
        prompt = f"{prompt}\n\n{approval}"
    if not payload.get("voice_delegation"):
        return prompt
    instructions = payload.get("voice_instructions")
    if not isinstance(instructions, str) or not instructions.strip():
        return prompt
    from app.core.voice_prompts import voice_turn_note

    return f"{prompt}\n\n{voice_turn_note(instructions)}"


def _cap_ws_tool_input(event: Dict[str, Any]) -> Dict[str, Any]:
    """Return ``event`` with an oversized tool ``input`` replaced by a marker.

    Returns the SAME object when nothing needs capping; otherwise a shallow
    COPY, because the recorder has already been handed this dict and persists
    it — the WS leg must never mutate the recorded frame.
    """
    if event.get("type") not in _WS_TOOL_INPUT_FRAMES:
        return event
    raw = event.get("input")
    if raw is None:
        return event
    try:
        encoded = json.dumps(raw, default=str)
    except (TypeError, ValueError):
        encoded = repr(raw)
    if len(encoded) <= _WS_MAX_TOOL_INPUT_CHARS:
        return event
    capped = dict(event)
    capped["input"] = {
        "_ws_truncated": True,
        "_original_chars": len(encoded),
        "_preview": encoded[:_WS_MAX_TOOL_INPUT_CHARS],
    }
    return capped


def _is_trimmed_render_frame(event_type: Optional[str]) -> bool:
    """True if this frame type is render-only and must not hit the chat WS."""
    if not event_type:
        return False
    if event_type in _WS_TRIMMED_RENDER_FRAMES:
        return True
    return (
        event_type.startswith("subagent_")
        and event_type not in _WS_KEPT_SUBAGENT_FRAMES
    )


# ---------------------------------------------------------------------------
# _should_evict_after_escalation — ported from chat_ws_handler (:195-232).
# ---------------------------------------------------------------------------
# Legacy stays intact until PR-B; this is a faithful copy so the runtime keeps
# the exact eviction decision when an interrupt escalates.
def _should_evict_after_escalation(session_id: str) -> bool:
    """Decide whether an escalated interrupt should ALSO evict the pooled client.

    Never trade live background work for eviction of a healthy client: keep the
    client when background work is live AND its subprocess is alive; evict
    otherwise (no children to protect, gone from the pool, or dead subprocess).
    """
    from app.core.session_pool import get_session_pool, is_subprocess_alive
    from app.core.task_registry import task_registry

    if not task_registry.has_active_background_work(session_id):
        return True
    state = get_session_pool().peek(session_id)
    if state is None:
        return True
    return not is_subprocess_alive(state)


async def _evict_pooled_client(session_id: str) -> None:
    """Best-effort eviction of a wedged pooled client. Never raises."""
    try:
        from app.core.session_pool import get_session_pool, is_subprocess_alive

        pool = get_session_pool()
        state = pool.peek(session_id)
        if state is None:
            return
        if is_subprocess_alive(state):
            await pool.remove_broken(session_id)
        else:
            await pool.remove_dead(session_id)
    except Exception:  # noqa: BLE001
        logger.debug("SessionRuntime: evict failed for %s", session_id, exc_info=True)


async def _broadcast_queue_after_start(session_id: str) -> None:
    """Re-source + fan out the queue view after a turn leaves the queued
    set, so Send-later chips clear the moment the drained turn starts
    (the SSE self-heal remains the fallback). Best-effort."""
    try:
        from app.api.chat_ws_handler import _v2_queue_view, _v2_peer_queue_view  # lazy: no core→api at module load
        from app.core.sync_engine import sync_engine
        queue = await asyncio.to_thread(_v2_queue_view, session_id)
        peers = await asyncio.to_thread(_v2_peer_queue_view, session_id)
        await sync_engine.broadcast_queue_updated(session_id, queue, pending_peer_messages=peers)
    except Exception:  # noqa: BLE001
        logger.warning(
            "SessionRuntime: queue_updated broadcast failed for %s",
            session_id, exc_info=True,
        )


async def _broadcast_work_time(session_id: str) -> None:
    """Push the session's working-time fields to every device's sidebar.

    Sent after a turn takes the live slot and after it settles or parks, so
    a card ticks from the real turn start and banks the finished interval
    without waiting for the next list reload. Best-effort.
    """
    try:
        from app.core.sync_engine import sync_engine
        from app.db import sessions as sessions_db

        row = await asyncio.to_thread(sessions_db.get_session, session_id)
        if not row:
            return
        started = row.get("work_started_at")
        if hasattr(started, "isoformat"):
            started = started.isoformat()
        # Every turn start and end comes through here, and a sidebar not watching the
        # chat has no other way to learn its latest turn failed (#1032) or was stopped.
        outcome = (await asyncio.to_thread(turns_db.latest_turn_outcomes, [session_id])).get(session_id)
        await sync_engine.broadcast_user_session_updated(
            user_id=row.get("api_user_id") or "admin",
            session_id=session_id,
            updates={
                "work_ms": int(row.get("work_ms") or 0),
                "work_started_at": started,
                "work_baseline_ms": row.get("work_baseline_ms"),
                "last_turn_failed": outcome == "failed",
                # A Stop, before any reply text or after it, reads Stopped (#1340).
                "last_turn_stopped": outcome == "stopped",
            },
        )
    except Exception:  # noqa: BLE001
        logger.debug(
            "SessionRuntime: work-time broadcast failed for %s",
            session_id, exc_info=True,
        )


# ---------------------------------------------------------------------------
# Durable surface for a turn that died on a provider error
# ---------------------------------------------------------------------------

def _awaiting_user_input(session_id: str) -> bool:
    """True while this session blocks on a durable interaction round-trip.

    An ``AskUser`` question, a permission prompt or a plan gate makes a live
    turn legitimately silent for as long as the person takes. Both the progress
    watchdog and the pool's idle policy have to know the difference between
    that and a wedged turn. Never raises: unknown resolves to "not waiting".
    """
    try:
        from app.core import interaction_wait

        return interaction_wait.has_waiters(session_id)
    except Exception:  # noqa: BLE001
        return False


#: What the durable row says when the provider gave us no message at all.
_GENERIC_TURN_ERROR = "The turn ended with a provider error before finishing."

#: Extra line on a wake turn — the user did not type anything, so without it
#: the row reads as an error against a prompt they never sent.
_WAKE_ERROR_NOTE = (
    " This turn was started automatically to give the chat news of its "
    "background tasks."
)


async def persist_turn_error_message(
    session_id: str,
    turn_id: str,
    message: Optional[str],
    *,
    source: str = "user",
) -> None:
    """Write a durable ``system`` row for a turn that ended on an error frame.

    The gap: an ``error`` terminal reaches the live WebSocket and the ``turns``
    table, but never ``session_messages``. Reload the session and it shows the
    user's prompt followed by nothing — no banner, no explanation, no retry
    affordance. Background-worker failures already write a system row
    (``chat_ws_handler``'s terminal surface); this makes turn failures match.

    Never raises: a message that cannot be written must not change how the turn
    settles.
    """
    text = (message or "").strip() or _GENERIC_TURN_ERROR
    if source in ("unpark", "unpark_pump"):
        text += _WAKE_ERROR_NOTE
    try:
        from app.db import sessions as sessions_db

        await asyncio.to_thread(
            sessions_db.add_session_message,
            session_id=session_id,
            role="system",
            content=text,
            metadata={
                "subtype": "error",
                "system_data": {
                    "message": text,
                    "turn_id": turn_id,
                    "turn_source": source,
                },
            },
        )
    except Exception:  # noqa: BLE001
        logger.warning(
            "SessionRuntime: could not persist the error message for %s turn %s",
            session_id, turn_id, exc_info=True,
        )


# ---------------------------------------------------------------------------
# SessionRuntime
# ---------------------------------------------------------------------------

class _FinalizationReplaced(Exception):
    """A completed rewind revoked this runtime's session-wide cleanup rights."""


class SessionRuntime:
    """Executes one ``turns`` row end-to-end (see module docstring)."""

    # The API key the chat belongs to, once read (``_same_requester``).
    _chat_key: Any = _UNREAD

    def __init__(
        self,
        turn_row: Dict[str, Any],
        *,
        origin_send: Optional[Callable[[Dict[str, Any]], Awaitable[bool]]] = None,
        origin_device_id: Optional[str] = None,
        api_user_id: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> None:
        self.turn = turn_row
        self.admission_order = int((turn_row.get("payload") or {}).get("accepted_input_order") or
                                   turn_row.get("insert_order") or 0)
        self.session_id: str = turn_row["session_id"]
        self.turn_id: str = turn_row["id"]
        self.source: str = turn_row.get("source") or "user"
        self.origin_send = origin_send
        self.origin_device_id = origin_device_id
        # api_user_id / user_id are transport context; the turn row may carry
        # them in payload (server-originated turns) — fall back to that. A turn
        # with no principal at all is resolved against the session row in
        # ``execute`` (``_resolve_principal``) before anything runs.
        payload = turn_row.get("payload") or {}
        self.forwarded_voice = bool(payload.get("forwarded_voice"))
        self.api_user_id = api_user_id if api_user_id is not None else payload.get("api_user_id")
        self.user_id = user_id if user_id is not None else payload.get("user_id")

        # Last terminal pump event seen ('done'|'interrupted'|'error'|None) —
        # drives the completed/aborted finalize decision. None ⇒ crash path.
        self._terminal: Optional[str] = None
        self._pending_done: Optional[Dict[str, Any]] = None
        # The 'error' terminal's message text, so an aborted settle records WHY
        # (otherwise turns.error stays NULL — stop_reason='error' with nothing
        # behind it, and the provider's own error body only in the event log).
        self._terminal_error: Optional[str] = None
        # A pre-spawn checkout refusal cannot authorize adopting its other HEAD.
        self._resync_branch = True
        # In-flight pump task — interrupt() escalation cancels it: the pump
        # holds the reader token, so nothing else can read until it is gone.
        self._pump_task: Optional[asyncio.Task] = None
        # Session-wide cleanup is part of this turn, not of its engine iterator.
        self._admission_lease = None
        # Set by interrupt()'s escalation-keep branch: execute() must run the
        # drain reader (under its still-live lease) instead of finalizing.
        self._drain_after_cancel = False
        # stop_reason override for an escalation-forced abort.
        self._abort_reason: Optional[str] = None
        # The run this turn was started under, and whether this runner stopped
        # owning it mid-turn (lease lost or fence superseded, ``_stop_unowned``).
        self._run_id: Optional[str] = None
        self._unowned = False
        self._lease_finalizing = False
        self._recorder_closing = False
        # Queued turn ids already handed to the engine as steers THIS turn.
        # ``try_steer_pending`` fires once per send, so without this a message
        # still awaiting its receipt would be submitted again by the next send.
        # Per-turn by construction (one runtime per turn row); cleared in
        # ``_finalize`` so an undelivered steer is free to be tried again by
        # whatever turn comes next.
        self._steer_attempted: set = set()
        # Row -> engine correlation id. Client commands survive queue acks,
        # parked continuations and receipts; legacy producers still use row ids.
        self._steer_ids: Dict[str, str] = {}
        # Queued turn ids the user took back (× / edit) during THIS turn. The
        # recall and the row's removal are two steps with a DB write between
        # them, and any concurrent ``steer_pending`` pass (another send, a peer
        # message, an answered question) would otherwise see a still-queued,
        # no-longer-attempted row and hand it to the engine again — delivering
        # the very message the user cancelled. Never steered again this turn.
        self._steer_withdrawn: set = set()
        # The "Send now" cut being watched, and the task that ends the turn if
        # its step does not stop (``_watch_send_now``).
        self._send_now_watch: Optional[asyncio.Task] = None
        self._watched_cut: Any = None
        # Rows whose attachments are being written into the live turn's folder:
        # attempted, but not yet handed to the engine (``cancel_steer``).
        self._steer_preparing: set = set()
        # Row -> what turn setup would have made of it: the prompt naming the
        # attachments' local paths, and those paths, for the receipt to record.
        self._steer_prepared: Dict[str, Dict[str, Any]] = {}
        # Delivered rows whose transferred upload bytes go once the turn has
        # settled without re-queuing them (``_release_steered_uploads``).
        self._steer_release: Dict[str, Dict[str, str]] = {}
        # One ``steer_pending`` walk at a time. A walk awaits mid-row (files
        # being written, a peer's scope rechecked), and a second walk skips
        # attempted rows, so without this a message sent meanwhile would reach
        # the model ahead of the one still being prepared.
        self._steer_lock = asyncio.Lock()
        # Queued rows already logged as not steerable into this turn, so a
        # refusal is logged once per row rather than on every send and sweep.
        self._steer_refusals_logged: set = set()
        # Set by ``query_engine`` when this turn is a projectless session on the
        # code lane, whose full tools depend on who sent it (#641).
        self.caller_gated_lane: bool = False
        # Set as ``_finalize`` starts: from then on nothing may be submitted into
        # this turn. The runtime stays registered as live until ``execute``'s
        # outer finally, so a send (or the start-window sweep) can still reach
        # ``steer_pending`` after ``_steer_attempted`` was cleared — and would
        # hand a still-queued row to an engine that is ending the turn (or has
        # already started the next one on the same pooled client), or register
        # a task notification after ``_strand_task_steers`` ran, losing it.
        self._steering_closed = False
        # Queued rows this turn actually SWALLOWED: row id → (perf_counter absorb
        # time, the row as it was). Populated by ``_on_steer_delivered`` on the
        # transition that retires the row, read once by ``_finalize`` to decide
        # whether an absorbed message died unanswered inside an interrupt.
        # Per-turn by construction, like ``_steer_attempted``.
        self._steer_absorbed: Dict[str, tuple] = {}
        # The one piece of work that records each delivered row and takes it off
        # the queue. The stream, a Stop and the turn's end may all ask for it.
        self._steer_receipts: Dict[str, "asyncio.Future[Optional[bool]]"] = {}
        self._recorder: Optional[TurnRecorder] = None
        # An older receipt belongs to an earlier turn, even one with the same id.
        self._created_at = time.time()
        # Terminal task notifications steered into THIS turn and still awaiting
        # their delivery receipt: notification id → {"frames", "task_ids"}.
        # Unlike a user steer there is no queue row to fall back on, so an entry
        # still sitting here at ``_finalize`` is handed back to the scheduler,
        # which enqueues the ordinary at-rest wake for it. Per-turn by
        # construction, like the two sets above.
        self._task_steers: Dict[str, Dict[str, Any]] = {}
        # When this turn last produced MODEL output (text, thinking, a tool call)
        # — same clock as the absorb stamps above. A steer lands inside a tool
        # result, so any model output after its absorb stamp is proof the model
        # read the interjection and acted on it. ``_requeue_stranded_steers`` uses
        # that to stop replaying a message the model already answered.
        self._model_output_at: Optional[float] = None
        # When THIS runtime was told to kill the turn — ``interrupt()``'s first
        # instruction, on the same high-resolution clock as the absorb stamps above.
        # ``None`` means no interrupt was ever driven here (a plain error/crash
        # abort), in which case nothing gets re-queued.
        self._interrupt_requested_at: Optional[float] = None
        # Idempotency guard for the interrupt-observe pass:
        # once interrupt() has been driven for THIS turn, later observers
        # (claim-loop pass, duplicate executor fire) are no-ops. Per-turn by
        # construction — a SessionRuntime instance executes exactly one turn
        # row, and the next turn gets a fresh instance with a fresh guard.
        self._interrupt_driving = False
        # Set once the engine has this turn's Interrupt, or never will: the turn
        # is over. A Stop then settles the messages that waited in it, and says
        # through the second event that it waits for this one.
        self._engine_stopped = asyncio.Event()
        self._settling_steers = asyncio.Event()
        # Set once the driven interrupt has returned. A later Stop that finds
        # this runtime still executing (its pump never unwound) must end it,
        # not be swallowed by the idempotency guard above.
        self._interrupt_finished = False
        # One-shot guard for the start-window steer sweep. A turn is invisible
        # to ``turns_db.get_live_turn`` from the moment it is enqueued until
        # ``start_turn`` lands, and its adapter is not steerable for a while
        # after that. A message sent inside that window therefore reads the
        # session as idle, skips ``try_steer_pending`` entirely, and runs as a
        # turn of its own, so two near-identical messages seconds apart would
        # become two turns. The sweep below re-offers those rows to this
        # turn the moment it is provably live. See ``_sweep_start_window_steers``.
        self._start_window_swept = False
        # The in-flight sweep, kept only so it has a strong reference (a bare
        # create_task can be garbage-collected mid-await) and so the turn can
        # wait for it at finalize rather than leaving it orphaned.
        self._start_window_sweep_task: Optional[asyncio.Task] = None
        # Progress watchdog: when this turn last saw ANY pump event, and the
        # task that watches that stamp. See _progress_watchdog_loop.
        self._last_progress_at: float = time.perf_counter()
        self._progress_watchdog: Optional[asyncio.Task] = None
        self._stop_generation: Optional[int] = None
        self._claimed_turn: Optional[Dict[str, Any]] = None

    def _resolve_principal(self, session_row: Optional[Dict[str, Any]]) -> None:
        """Settle who this turn runs as. Synchronous (DB reads): run off-loop.

        The single fallback point for every submit path: a turn that arrives
        without ``api_user_id`` on an API key's session runs as that key (its
        tool surface and credentials), not as the owner, unless it is the
        owner's own chat-socket message (``api_user_scope.turn_api_user_id``).
        """
        if self.api_user_id:
            self._chat_key = self.api_user_id
            return
        from app.core import api_user_scope

        if session_row is None:
            from app.db import database as database_mod

            session_row = database_mod.get_session(self.session_id)
        self._chat_key = api_user_scope.session_api_user_id(session_row)
        payload = self.turn.get("payload") or {}
        settled = api_user_scope.worker_payload(session_row, self.source, payload)
        if settled != payload:
            # Queued before a worker's turns were all its one requester's.
            self.turn["payload"] = settled
            turns_db.update_queued_turn_prompt(self.turn_id, self.turn.get("prompt") or "", settled)
        resolved = api_user_scope.turn_api_user_id(
            self.turn.get("payload") or {}, self.source, session_row,
        )
        if resolved:
            logger.info(
                "SessionRuntime: %s turn %s (source=%s) carried no API user; "
                "running as the session's key %s",
                self.session_id, self.turn_id, self.source, resolved,
            )
        self.api_user_id = resolved

    def _reports_to_this_turn(self, frames: List[Dict[str, Any]]) -> bool:
        """Whether the work ``frames`` report was asked for by whoever asked for
        this turn. Blocking only before ``execute`` has read the chat."""
        from app.core.api_user_scope import owner_asked, session_api_user_id

        if self._chat_key is _UNREAD:
            from app.db import database as database_mod

            self._chat_key = session_api_user_id(database_mod.get_session(self.session_id))
        return not self._chat_key or owner_asked({"pending_frames": frames}, "unpark") == owner_asked(
            self.turn.get("payload") or {}, self.turn.get("source"))

    async def _drop_refused(self, turn: Dict[str, Any]) -> None:
        """Take this queued request off the queue, its words kept in the chat as
        not sent, and start whatever waits behind it."""
        from app.core import turn_scheduler

        if await asyncio.to_thread(turns_db.remove_queued_turn, turn["id"],
                                   keep_unsent_words=True, whole_request=True) is None:
            return  # Another consumer has it.
        logger.info("SessionRuntime: %s turn %s of %s was not started: its API key is disabled or deleted, or may not use its agent",
                    turn.get("source"), turn["id"], self.session_id)
        await _broadcast_queue_after_start(self.session_id)
        turn_scheduler.kick(self.session_id)

    def _same_requester(self, row: Dict[str, Any]) -> bool:
        """Whether whoever asked for ``row`` also asked for this turn. A turn
        that names nobody is its chat's key's, or the owner's in the owner's
        chat; the chat is read (blocking) only if ``execute`` has not."""
        from app.core.api_user_scope import owner_asked, session_api_user_id

        def asked(payload: Dict[str, Any], source: Optional[str], key: Optional[str]) -> Any:
            return _OWNER if owner_asked(payload, source) else key or None

        payload = row.get("payload") or {}
        theirs = asked(payload, row.get("source"), payload.get("api_user_id"))
        if theirs is None and row.get("source") == "unpark":
            return True  # A wake names the key of a key's chat when it is queued.
        ours = asked(self.turn.get("payload") or {}, self.turn.get("source"), self.api_user_id)
        if theirs == ours:
            return True
        if theirs is not None and ours is not None:
            return False
        if self._chat_key is _UNREAD:
            from app.db import database as database_mod

            self._chat_key = session_api_user_id(database_mod.get_session(self.session_id))
        return (theirs or self._chat_key or _OWNER) == (ours or self._chat_key or _OWNER)

    # ------------------------------------------------------------------
    # execute
    # ------------------------------------------------------------------

    async def execute(self) -> Optional[str]:
        """Run this turn. Returns the settlement outcome
        (``completed|aborted|parked``), or ``None`` if the turn could not become
        live (no run claim / lost the start race) and stays queued.

        No turn waits for others to finish or for a busy database: it starts, and
        each of its reads waits its own turn for a connection.
        """
        from app.db.base import patient_checkouts

        with patient_checkouts():
            return await self._execute()

    async def _execute(self) -> Optional[str]:
        sid = self.session_id
        tid = self.turn_id
        runner_id = settings.effective_instance_id
        from datetime import datetime, timezone

        from app.core.startup_timing import StepTimer

        # Measurement only: this method's steps up to the query generator,
        # logged on its options_built line (``dispatch_parts=``), and when it
        # was entered (``queue_parts=kick:``, wall clock against the row).
        self.dispatch_entered_at = datetime.now(timezone.utc)
        self.dispatch_steps = dispatch = StepTimer()
        from app.core.task_registry import task_registry
        self._stop_generation = task_registry.stop_generation(sid)
        self._claimed_turn = self.turn
        if task_registry.is_user_stopped(sid) and self._stop_reaches_this_turn():
            await asyncio.to_thread(turns_db.remove_queued_turn, tid, keep_unsent_words=True)
            return None

        if self._stop_applies() or await asyncio.to_thread(turns_db.wake_cancelled_by_stop, self.turn):
            await asyncio.to_thread(turns_db.remove_queued_turn, tid, keep_unsent_words=True)
            return None
        dispatch.step("stop_read")

        # 0. Placement gate. A session explicitly placed on ANOTHER
        #    runner must not be executed here even if this install's kick fired
        #    first — leave the turn queued for that runner's claim loop.
        #    That loop reads this database, so it only reaches a runner that
        #    shares it. A paired worker with its own database never sees the
        #    row: producers must send such work to the owner rather than
        #    queue it here (turn_claim's module note, #1443).
        #    FAIL-OPEN: a resolver error must never block local execution (the
        #    run lease below still guarantees single-runner exclusivity).
        #    ``kind == "none"`` (pinned owner offline / no capable runner) also
        #    leaves the turn queued — degraded state, resolved when the owner
        #    returns or the reap sweep routes it.
        session_row: Optional[Dict[str, Any]] = None
        decision = None
        session_loaded = False
        try:
            from app.core import placement as placement_mod
            from app.db import database as database_mod

            session_row = await asyncio.to_thread(database_mod.get_session, sid)
            session_loaded = True
            if session_row is not None:
                decision = await asyncio.to_thread(placement_mod.resolve_placement, session_row)
        except Exception:
            logger.warning(
                "SessionRuntime: placement resolution failed for %s — "
                "failing open to local execution", sid, exc_info=True,
            )
        dispatch.step("placement")
        if session_loaded and session_row is None and self.source == "unpark":
            # Task producers outlive their chat (including a queued wake whose
            # admission raced deletion). Missing is terminal, not a provider
            # failure. A lookup error above must not be mistaken for deletion.
            logger.info(
                "SessionRuntime: dropped task notification for deleted session %s (turn %s)",
                sid, tid,
            )
            await asyncio.to_thread(turns_db.remove_queued_turn, tid)
            from app.core import turn_scheduler
            turn_scheduler._clear_wake_pending(sid)
            return None
        if decision is not None and decision.kind == "runner" and decision.runner_id != runner_id:
            logger.info(
                "SessionRuntime: session %s is placed on %s (%s) — turn %s stays "
                "queued for its claim loop", sid, decision.runner_id, decision.reason, tid,
            )
            return None
        if decision is not None and decision.kind == "none":
            logger.info(
                "SessionRuntime: no capable runner for session %s (%s) — turn %s "
                "stays queued", sid, decision.reason, tid,
            )
            return None

        # 0-archived. THE guard for #1822: an archived chat is a read-only
        #     transcript until the owner restores it, so no turn starts in it,
        #     whatever queued it (a task-completion or restart wake, a scheduled
        #     wake-up, a peer message, an automation, an API call or the user).
        #     The session's queued rows are aborted, not left queued, so no later
        #     kick or claim pass picks one up.
        from app.core import archive_guard

        if archive_guard.is_archived_row(session_row):
            archive_guard.log_dropped(sid, self.source, f"turn {tid}")
            await asyncio.to_thread(archive_guard.drop_queued_turns, sid, tid)
            return None

        # 0a. Principal. Fail-closed: a turn whose principal cannot be settled
        #     stays queued rather than running as the owner. A new request of a
        #     key that is disabled or deleted by now does not start.
        from app.core import api_user_scope

        try:
            refused = await asyncio.to_thread(api_user_scope.start_refused, self.turn)
            if not refused:
                await asyncio.to_thread(self._resolve_principal, session_row)
        except Exception:
            logger.warning(
                "SessionRuntime: could not resolve the principal for %s turn %s — "
                "it stays queued", sid, tid, exc_info=True,
            )
            return None
        if refused:
            await self._drop_refused(self.turn)
            return None
        dispatch.step("principal")

        if self._stop_applies() or await asyncio.to_thread(turns_db.wake_cancelled_by_stop, self.turn):
            await asyncio.to_thread(turns_db.remove_queued_turn, tid, keep_unsent_words=True)
            return None
        dispatch.step("stop_read")

        # 0b. Another turn already holds the live slot: stay queued without
        #     claiming. A slot held under a dead lease still makes the session
        #     claimable (no active run), so without this read every claim pass
        #     — up to one a second while any session streams — claimed a fresh
        #     run, tripped idx_turns_one_live_per_session in start_turn and
        #     released it again until the reap sweep freed the slot (353
        #     duplicate-key errors in 90 minutes on a desktop install). The
        #     holder's settlement or the reap sweep kicks this session again.
        #     The unique index stays the race guard for the window after this.
        try:
            live = await asyncio.to_thread(turns_db.get_live_turn, sid)
        except Exception:
            logger.warning("SessionRuntime: live-turn read failed for %s", sid, exc_info=True)
            live = None
        if live is not None and live["id"] != tid:
            logger.debug(
                "SessionRuntime: %s already has live turn %s (%s) — turn %s stays queued",
                sid, live["id"], live["state"], tid,
            )
            return None
        dispatch.step("live_read")

        # 1. Claim the run lease — MANDATORY. No claim ⇒ another runner owns the
        #    session; leave the turn queued for a later kick/reap.
        try:
            run = await asyncio.to_thread(
                runs_db.claim_run, sid, runner_id, RUN_LEASE_TTL_SECONDS
            )
        except Exception:
            logger.warning("SessionRuntime: claim_run raised for %s", sid, exc_info=True)
            return None
        if run is None:
            logger.info(
                "SessionRuntime: could not claim run for %s (turn %s stays queued)",
                sid, tid,
            )
            return None
        dispatch.step("claim_run")
        run_id = run["id"]
        fence_token = run["fence_token"]
        self._run_id = run_id
        # An online handoff may have committed after the placement read but
        # before this claim. Never execute a stale-owner turn after its lease
        # was released. A read error here is fail-closed, unlike the UI hint.
        try:
            from app.network import engine as network_engine
            from app.network.control import owner_of
            from app.db import database as current_database
            moved = False
            if network_engine.context() is not None:
                current = await asyncio.to_thread(current_database.get_session, sid)
                moved = current is None or owner_of(current) is not None
                if not moved:
                    # A handoff is publishing or receiving this session's
                    # checkout/branch. Wait queued; the handoff wakes the claim
                    # pass when it releases its reservation.
                    from app.network import handoff as network_handoff
                    moved = await asyncio.to_thread(network_handoff.admission_held, sid)
        except Exception:
            moved = True
        if moved:
            await asyncio.to_thread(runs_db.release_run, run_id, fence_token)
            return None
        dispatch.step("handoff_read")
        # Run went active — force the board-spinner ON frame NOW. The first
        # event append would eventually tick the gateway recheck, but by then
        # _last_broadcast may still hold the PREVIOUS turn's stale busy entry,
        # which suppresses the ON frame the frontend already consumed via its
        # done-frame cleanup.
        _notify_run_change(sid, force=True)

        recorder: Optional[TurnRecorder] = None
        renew_task = asyncio.create_task(self._renew_loop(run_id, runner_id, fence_token))
        renew_task.add_done_callback(lambda t: t.cancelled() or t.exception())

        outcome: Optional[str] = None
        settled_here = False
        talk_token = None
        try:
            from app.core.provider import session_admission

            try:
                self._admission_lease = await session_admission.acquire(sid)
            except session_admission.SessionBusyError:
                # A direct API turn owns this chat. Leave our input queued and
                # do not run session-wide cleanup against that turn's workers.
                return None
            dispatch.step("admission")
            if self._stop_applies() or await asyncio.to_thread(turns_db.wake_cancelled_by_stop, self.turn):
                await asyncio.to_thread(turns_db.remove_queued_turn, tid, keep_unsent_words=True)
                return None
            dispatch.step("stop_read")
            # 2. Take the session's single live slot.
            started = await asyncio.to_thread(
                turns_db.start_turn, tid, run_id, runner_id,
                can_resume=self._can_resume_parked,
            )
            if started is None:
                logger.info(
                    "SessionRuntime: lost the start race for %s turn %s — releasing run",
                    sid, tid,
                )
                return None
            dispatch.step("start_turn")

            # start_turn can atomically absorb this queued input into a parked
            # turn. Every subsequent lease, event and settlement uses that id.
            self.turn = started
            self.admission_order = int((started.get("payload") or {}).get("accepted_input_order") or
                                       started.get("insert_order") or 0)
            self.turn_id = tid = started["id"]
            self.source = started.get("source") or "user"
            from app.core.api_user_scope import owner_asked
            self._admission_lease.owner_asked = owner_asked(started.get("payload") or {}, self.source)

            if self._stop_applies() or await asyncio.to_thread(turns_db.wake_cancelled_by_stop, self.turn):
                # Stop may have cleared the queue while start_turn was in flight.
                # Do not re-arm input or connect a provider for this obsolete turn.
                # The sweep no longer sees it and nothing has recorded it yet.
                await asyncio.to_thread(
                    turns_db.settle_turn, tid, "aborted", "interrupted", keep_unsent_words=True,
                )
                return "aborted"
            dispatch.step("stop_check")

            # Register as the session's live runtime the instant we own it, so
            # the command→runtime interrupt seam (turn_manager.interrupt →
            # boot-wired executor → get_live_runtime(sid).interrupt(mode)) can
            # reach us. Self-guarded pop in the outer finally.
            talk_token = talk_control.bind(self)
            _live_runtimes[sid] = self
            task_registry.note_turn_live(sid, self.admission_order)
            from app.core.lifecycle_events import enqueue
            if not (self.turn.get("payload") or {}).get("continued_turn"):
                enqueue("started", sid, tid)

            # A fresh turn re-arms computer-use for the session (clears the
            # halt its previous Stop set) so the new agent can act again.
            try:
                from app.mcp.computer_use import abort as cu_abort

                cu_abort.resume(sid)
            except Exception:
                logger.debug(
                    "SessionRuntime: computer-use re-arm failed for %s", sid,
                    exc_info=True,
                )

            logger.info(
                "SessionRuntime: started %s turn %s (source=%s)",
                sid, tid, self.source,
            )
            # The row has just left the queued set — fan the queue view out now
            # so Send-later chips clear on every watching device. Fire-and-
            # forget: nothing may add latency in front of the pump.
            broadcast_task = asyncio.create_task(_broadcast_queue_after_start(sid))
            broadcast_task.add_done_callback(lambda t: t.cancelled() or t.exception())
            work_task = asyncio.create_task(_broadcast_work_time(sid))
            work_task.add_done_callback(lambda t: t.cancelled() or t.exception())
            dispatch.step("register")

            # 3. Sticky pin: the FIRST winner of an
            #    "anywhere"/capability placement pins the session to itself
            #    (placement + instance_id dual-write) so every later
            #    turn lands on this runner's disk-resident CLI state. NULL
            #    placement stays NULL (the local-default) and an existing
            #    runner pin is never rewritten. Best-effort: a pin failure
            #    must not kill the turn (the lease already makes us exclusive).
            try:
                await asyncio.to_thread(
                    self._maybe_pin_placement, sid, runner_id, session_row
                )
            except Exception:
                logger.warning(
                    "SessionRuntime: sticky pin failed for %s", sid, exc_info=True
                )

            # 3b. Working-set restore: the session's dirty
            #     working tree may have been snapshotted to a scratch ref by
            #     a PRIOR turn on ANOTHER runner. Bring it onto this runner's
            #     clean checkout before the pump starts. Best-effort — a git
            #     failure must never delay/kill the turn.
            dispatch.step("pin")
            await self._restore_working_set(sid)
            dispatch.step("restore")

            # 4. Stop any idle reader so this pump is the session's single reader.
            await stop_idle_reader(sid)
            dispatch.step("idle_reader")

            # 4b. Self-heal: settle any STALE parked turn rows for this
            #     session (excluding the turn we are about to run). 'parked' is
            #     terminal and nothing else transitions a row out of it, so a
            #     session that parked on now-finished background work would show
            #     parked forever in lifecycle_state. A new app-turn starting is
            #     proof the session is live again — clear the residue.
            #
            #     GUARD: only self-heal when NO background work is still running.
            #     A queued turn intentionally starts while a PRIOR turn is parked
            #     on RUNNING work (turn_scheduler starts the next turn without
            #     waiting for the park to resolve), and that parked row is the
            #     signal ``_latest_context_turn`` and the held-peer gate rely
            #     on — settling it early risks wrong context attribution. We do NOT also gate on unresolved launches:
            #     a launch that never materializes a registry record must not
            #     block the self-heal (that would re-introduce the stuck-parked
            #     stick this heal exists to clear). Best-effort: a settle failure
            #     must never delay/kill the turn.
            #
            #     "stale" is the exceptional case, not the common one: the
            #     ORDINARY unpark passes through here with its parked row just
            #     resolved, and settling it is the normal hand-off, not a
            #     repair — so the log line says "resolved", not "stale". The
            #     Stop path settles parked rows itself
            #     (``query_session_lifecycle.enter_user_stop``), so a session the
            #     user stopped does not wait for its next turn to stop reporting
            #     itself parked.
            try:
                from app.core.task_registry import task_registry

                if not task_registry.get_parking_background_work(sid):
                    settled = await asyncio.to_thread(
                        turns_db.settle_parked_turns, sid, tid
                    )
                    if settled:
                        logger.info(
                            "SessionRuntime: settled %d resolved parked turn(s) "
                            "for %s at turn %s start", settled, sid, tid,
                        )
            except Exception:
                logger.warning(
                    "SessionRuntime: settle_parked_turns failed for %s", sid,
                    exc_info=True,
                )

            # 4c. Failed-worker revive. ``sessions.status == 'failed'`` is
            #     stamped by ProviderAgent on a worker session whose dispatch
            #     ended in the registry status "error" — a verdict about a run
            #     that is OVER, not a property of the session. A turn STARTING
            #     is proof the session is live again, so clear it here rather
            #     than at enqueue time: this is the single choke point EVERY
            #     turn passes through (a user message typed into the worker
            #     session, a SendMessage-style resume, a scheduler wake), and a
            #     turn that only ever sat queued should not un-fail anything.
            #     ``session_row`` was read at the top of this method, moments
            #     ago. Best-effort: a status write must never delay/kill a turn.
            try:
                from app.core.provider_agent import WORKER_FAILED_STATUS

                # Archived is the owner's choice, not a run verdict: step 0
                # refused this turn, and only Restore brings the chat back.
                status = (session_row or {}).get("status")
                if status == WORKER_FAILED_STATUS:
                    from app.db import database as _database

                    await asyncio.to_thread(
                        _database.update_session, sid, status="active"
                    )
                    logger.info(
                        "SessionRuntime: revived failed session %s to active at "
                        "turn %s start", sid, tid,
                    )
            except Exception:
                logger.warning(
                    "SessionRuntime: failed-session revive failed for %s", sid,
                    exc_info=True,
                )

            dispatch.step("settle")
            # 5. Recorder bound to the INJECTED lease/turn ids (no self-claim).
            recorder = await TurnRecorder.create_for_run(
                sid,
                run_id=run_id,
                fence_token=fence_token,
                turn_id=tid,
                command_id=(self.turn.get("payload") or {}).get(
                    "continuation_command_id", self.turn.get("command_id")),
                runner_id=runner_id,
            )
            # A fence violation means another runner now owns this run: the
            # recorder goes silent and this hook stops the pump we are still
            # driving (same cancel path as interrupt escalation).
            self._recorder = recorder
            recorder.on_superseded = self._on_recorder_superseded
            recorder.on_recording_failed = self._on_recorder_recording_failed
            dispatch.step("recorder")

            # 6/7. Pump under the reader token, then ALWAYS finalize. A pump
            #    crash is absorbed (``_terminal`` stays ``None`` → finalize
            #    settles ``aborted``) rather than re-raised, so finalize AND the
            #    settlement callback still run. The pump runs as a CHILD task so
            #    interrupt() escalation can cancel it without cancelling
            #    execute() itself.
            try:
                async with get_reader_lock(sid):
                    dispatch.step("reader_lock")
                    # Pooled engines do not reconnect. Their Swarm recovery
                    # callback correctly refuses this newly claimed active run;
                    # repair only here, with its live local ownership proof.
                    try:
                        from app.core.swarm import reconcile_owned_pending

                        await reconcile_owned_pending(sid, run_id, fence_token)
                    except Exception:
                        logger.warning(
                            "SessionRuntime: owned Swarm recovery failed for %s",
                            sid, exc_info=True,
                        )
                    dispatch.step("swarm")
                    from app.core.session_plan import CURRENT_PLAN_RUN

                    plan_token = CURRENT_PLAN_RUN.set((sid, run_id, fence_token))
                    try:
                        pump = asyncio.create_task(self._run_pump(recorder))
                    finally:
                        CURRENT_PLAN_RUN.reset(plan_token)
                    self._pump_task = pump
                    if self._unowned:
                        # Lost before the pump existed: never reach the provider.
                        pump.cancel()
                    self._start_progress_watchdog()
                    try:
                        await pump
                    finally:
                        self._stop_progress_watchdog()
                        self._pump_task = None
                        if not pump.done():
                            # execute() itself is being torn down mid-pump —
                            # take the child with us before the lock releases.
                            pump.cancel()
                            try:
                                await pump
                            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                                pass
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling() > 0:
                    raise  # execute() was cancelled from outside — propagate.
                # interrupt() escalation cancelled the wedged pump; the drain
                # block / finalize below decide what happens to the turn.
                logger.info(
                    "SessionRuntime: pump cancelled by interrupt escalation for %s turn %s",
                    sid, tid,
                )
            except Exception:
                logger.warning(
                    "SessionRuntime: pump crashed for %s turn %s — finalizing aborted",
                    sid, tid, exc_info=True,
                )

            if self._drain_after_cancel:
                # Escalation-keep: the wedged foreground pump was cancelled but
                # the client (with live background work) survives. Drain it
                # HERE, under the still-held run lease, so ``reap_expired``
                # never routes the draining turn while its reader works. The
                # drain reader settles the turn and fires the scheduler seam
                # itself (``_settle_drained``) — execute() must NOT fire again.
                start_idle_reader(sid, drain_turn_id=tid)
                drain_task = _idle_readers.get(sid)
                if drain_task is not None:
                    try:
                        await drain_task
                    except asyncio.CancelledError:
                        current = asyncio.current_task()
                        if current is not None and current.cancelling() > 0:
                            raise
                    except Exception:  # noqa: BLE001
                        pass  # the reader logged it; reap resolves a stuck turn
                final = await asyncio.to_thread(turns_db.get_turn, tid)
                if final is not None and final["state"] in turns_db.TERMINAL_STATES:
                    outcome = final["state"]
                return outcome
            outcome, settled_here = await self._finalize(sid, tid, recorder=recorder)
            if settled_here:
                # The finished interval is banked now. Fire-and-forget: the
                # done frame below must not wait on a row read.
                work_task = asyncio.create_task(_broadcast_work_time(sid))
                work_task.add_done_callback(lambda t: t.cancelled() or t.exception())
            if (
                self._pending_done is not None
                and self._abort_reason != "recording_failed"
                and self._owns_admission()
            ):
                # The pump ending does not prove the session is finished: the
                # park gate above may still find background work. Deliver the
                # WS completion only once its outcome is known. A turn aborted
                # because recording failed never completes.
                await self._broadcast({
                    **self._pending_done,
                    "session_id": sid,
                    "outcome": outcome,
                })
            self._pending_done = None
        finally:
            # A one-shot approval pass lives only as long as the turn it was
            # armed for, however the turn ends (done, Stop, settle).
            from app.core import owner_confirm as _confirm

            if talk_token is not None:
                talk_control.unbind(talk_token)
            _confirm.drop_passes(sid, self.turn_id)
            # Deregister ourselves as the live runtime (self-guarded so a fresh
            # runtime that already took over the session is never evicted).
            if _live_runtimes.get(sid) is self:
                _live_runtimes.pop(sid, None)
                # End the persistent desktop indicator and release held input.
                # Invalidate workers that outlived cancellation before re-arming.
                if self._owns_admission():
                    from app.mcp.computer_use import abort as cu_abort
                    cu_abort.complete_turn(sid, getattr(self, "talk_permit", None))
            # Cancelling execute() must not cancel this, and neither may it hurry
            # it: a write still being re-sent needs the lease it was fenced on.
            async def release() -> None:
                try:
                    await self._release_lease_after_writes(recorder, renew_task, run_id, fence_token)
                finally:
                    from app.core.provider import session_admission

                    if self._admission_lease is not None:
                        # Raw executor calls in finalization join the same
                        # tracker too. Settlement callbacks must not run before
                        # its release owner has proved those writes settled.
                        await session_admission.close_and_wait(self._admission_lease)

            await asyncio.shield(start_detached(release()))

        # 8. Settlement callback (the scheduler seam) — after the lease is free,
        #    and ONLY when finalize actually performed the DB transition. A racer
        #    (interrupt escalation, reap) that settled first already fired it.
        if outcome is not None and settled_here:
            await _fire_on_turn_settled(sid, tid, outcome)
        return outcome

    async def _release_lease_after_writes(
        self, recorder: Optional[TurnRecorder], renew_task: asyncio.Task,
        run_id: str, fence_token: int,
    ) -> None:
        """Give up the run, in the one order that loses nothing, on every exit.

        Writes first, while the heartbeat still holds the lease: the fence refuses
        a re-send once the run is released. They are bounded by the lock retry
        budget, and shutdown gives this task its last chance like any write.
        """
        sid = self.session_id
        try:
            if recorder is not None:
                await recorder.writes_settled()
        except Exception:
            logger.warning("SessionRuntime: waiting for event writes failed for %s", sid,
                           exc_info=True)
        finally:
            # Stop the heartbeat, then release the run lease — always. In that
            # order: a beat landing after the release would read the released
            # run as a lost lease and interrupt a turn that already ended.
            renew_task.cancel()
            try:
                await renew_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            try:
                await asyncio.to_thread(runs_db.release_run, run_id, fence_token)
            except Exception:
                logger.warning(
                    "SessionRuntime: release_run failed for %s run %s",
                    sid, run_id, exc_info=True,
                )
            # Lease left active — re-check + broadcast the OFF diff now rather
            # than waiting for the sweep loop (mirrors TurnRecorder.close).
            _notify_run_change(sid)
            # Normal finalize schedules before settlement, but an escalated
            # drain bypasses finalize entirely. Arm the move after releasing
            # the lease on EVERY exit, without requiring another owner send.
            from app.core import session_handoff
            session_handoff.schedule(sid)

    # ------------------------------------------------------------------
    # pump — WRAPS _stream_to_websocket_impl (internals untouched)
    # ------------------------------------------------------------------

    async def _run_pump(self, recorder: TurnRecorder) -> None:
        """Drive the wrapped pump: recorder observes every event (SSE delivery),
        the broadcast adapter carries the WS frames. Never rebuilds the
        impl — it is called verbatim.
        """
        from app.core.query_engine import _stream_to_websocket_impl

        prompt = self.turn.get("prompt") or ""
        turn_overrides = dict(self.turn.get("overrides") or {})
        proactive = (self.turn.get("payload") or {}).get("_assistant_proactive")
        override_proactive = turn_overrides.get("_assistant_proactive")
        if proactive is not None or override_proactive is not None:
            if proactive != override_proactive:
                raise ValueError("Proactive turn provenance differs between payload and overrides")
            from app.core.owner_services import assert_proactive_allowed
            await asyncio.to_thread(assert_proactive_allowed, proactive, self.session_id)
            turn_overrides["_assistant_proactive"] = proactive
        from app.core.turn_scheduler import current_task_frames

        original_frames = list((self.turn.get("payload") or {}).get("pending_frames") or [])

        async def refresh_completion_prompt():
            from app.core.turn_scheduler import _build_task_notification_prompt, held_peer_block

            frames = current_task_frames(self.session_id, original_frames)
            if frames == original_frames:
                return frames, self.turn.get("prompt") or ""
            # Each failed recheck removes at least one original frame, so this
            # converges even when jobs restart while report rendering yields.
            while True:
                text = await asyncio.to_thread(_build_task_notification_prompt, frames) if frames else ""
                current = current_task_frames(self.session_id, frames)
                if current == frames:
                    carried = (self.turn.get("payload") or {}).get("held_peer_messages")
                    if carried:
                        text = "\n\n".join(filter(None, (text, held_peer_block(carried))))
                    return frames, text
                frames = current

        completion_frames, prompt = await refresh_completion_prompt()
        # Fluid records what started the turn on its TurnStarted event; the
        # adapter maps this app source onto fluid's vocabulary. A failover
        # retry records the source of the turn it retries, so a retried wake
        # still counts as a wake.
        from app.core.generation_resolver import continues_approved_generation
        from app.core.provider.harness_adapter import fluid_turn_source
        from app.core.turn_scheduler import turn_answered_automatically, turn_provenance

        app_source, person_entered = await asyncio.to_thread(turn_provenance, self.turn)
        turn_overrides["turn_source"] = app_source
        # Host-set from this row's own admission (never a client value): the
        # Antigravity guard passes only a turn a person entered in the app.
        turn_overrides["turn_person_entered"] = person_entered
        turn_overrides["turn_answered_automatically"] = await asyncio.to_thread(
            turn_answered_automatically, self.turn)
        # The owner's own words in it, for the memory learner ("" for a wake,
        # a brief or a peer's message). Host-set like the values above.
        from app.core.owner_words import turn_owner_words

        turn_overrides["turn_user_words"], turn_overrides["turn_user_words_sent"] = (
            await asyncio.to_thread(turn_owner_words, self.turn))
        from app.core.time_awareness import owner_message_receipt

        owner_receipt = owner_message_receipt(self.turn)
        turn_overrides.update(owner_receipt)
        # A legacy queue ID can label new history, but cannot identify an old
        # already-recorded input for the clock's exclusion-before-limit query.
        turn_overrides["owner_input_id"] = (self.turn.get("payload") or {}).get("owner_input_id")
        # Host-set on every turn, so nothing a client sends can claim it.
        turn_overrides["continues_approved_generation"] = continues_approved_generation(
            self.turn.get("payload")
        )
        # The scheduler's emergency compaction for a turn the context limit
        # cut off: Claude Code's summarizer may stand in if Fluid has nothing.
        turn_overrides["emergency_compaction"] = bool(
            (self.turn.get("payload") or {}).get(turns_db.EMERGENCY_COMPACTION_KEY)
        )
        # A resumed turn re-runs the engine loop from the session head: no new
        # prompt is sent and no message.user is recorded, so the transcript
        # gains only the answer the failed turn never produced.
        resume = self.source == "resume"
        # A message the composer deferred (sent while a turn was live) was never
        # written to the ``session_messages`` store at send time — the
        # transcript must show it where the model actually receives it, which is
        # here. The event log gets its ``message.user`` from ``recorder.start``
        # below, as it does for any non-resume turn.
        #
        # The exception is a row re-queued after its steer was swallowed by an
        # interrupted turn: the delivery receipt already wrote the message to
        # BOTH stores before that turn died, so this run must add neither, or
        # the same sentence shows up twice. The other is a turn that recovery put
        # back in the queue after its process died: it runs again under its own
        # id, and the run that died usually recorded the message.
        recorded_before, cut_short = await asyncio.to_thread(turns_db.earlier_run, self.turn)
        already_recorded = recorded_before or bool(
            (self.turn.get("payload") or {}).get("user_message_already_recorded")
        )
        # A row whose steer reached the model but whose absorb never landed. The
        # engine gets the prompt with an honest note in front of it; the stores
        # and the recorder keep the user's own words.
        engine_prompt = prompt
        if (self.turn.get("payload") or {}).get("steer_already_delivered"):
            engine_prompt = f"{_REDELIVERY_NOTE}\n\n{prompt}" if prompt else prompt
        engine_prompt = _with_voice_note(engine_prompt, self.turn.get("payload"))
        held_peer = ""
        engine_started = False
        turn_payload = self.turn.get("payload") or {}
        awaiting_uploads = bool(turn_payload.get("upload_blob_ids") or turn_payload.get("upload_references")) and not resume and not already_recorded
        upload_prompt = prompt
        uploads_recorded = False

        async def record_prepared_uploads(mapping: Dict[str, str]) -> None:
            nonlocal uploads_recorded
            # Materialization is still owned by the pump's resolved cwd. Only
            # then can the event and legacy row name paths on the recording disk.
            from app.core.upload_transfer import rewrite_prompt
            recorded_prompt = rewrite_prompt(upload_prompt, mapping)
            paths = [mapping.get(path, path) for path in turn_payload.get("upload_paths") or []]
            agent_content = await self._note_expanded(recorded_prompt)
            await recorder.record_user_message(
                recorded_prompt, profile_id=self.turn.get("profile_id"),
                source=fluid_turn_source(app_source), upload_paths=paths or None,
                accepted_input_id=turn_payload.get("accepted_input_id"),
                extra_payload={**owner_receipt, **({"agent_content": agent_content} if agent_content else {})},
            )
            if self._abort_reason == "recording_failed":
                raise RuntimeError("Could not record the message's prepared attachments")
            uploads_recorded = True
            if turn_payload.get("deferred_user_record"):
                await self._persist_user_message(recorded_prompt, source=app_source, upload_paths=paths)
            from app.core import owner_confirm
            await owner_confirm.after_owner_message(self.session_id, turn_payload)

        if (
            not awaiting_uploads
            and not resume
            and not already_recorded
            and (self.turn.get("payload") or {}).get("deferred_user_record")
        ):
            await self._persist_user_message(prompt, source=app_source, upload_paths=turn_payload.get("upload_paths"))
        done_event = None
        turn_events = None
        try:
            if turn_payload.get("upload_paths") or turn_payload.get("upload_blob_ids") or turn_payload.get("upload_references"):
                from app.core import upload_transfer
                from app.db import database
                session = await asyncio.to_thread(database.get_session, self.session_id)
                turn_payload = await asyncio.to_thread(upload_transfer.admit_turn_uploads, turn_payload, session)
                self.turn["payload"] = turn_payload
            record_user = not resume and not already_recorded and not awaiting_uploads
            agent_content = await self._note_expanded(prompt) if record_user else None
            await recorder.start(
                prompt,
                profile_id=self.turn.get("profile_id"),
                record_user=record_user,
                source=fluid_turn_source(app_source),
                owner_receipt=owner_receipt,
                upload_paths=turn_payload.get("upload_paths") or None,
                **({"agent_content": agent_content} if agent_content else {}),
                **({"continued": True} if turn_payload.get("continued_turn") else {}),
                **({"cut_short": cut_short} if cut_short is not None else {}),
                **({"accepted_input_id": turn_payload["accepted_input_id"]}
                   if turn_payload.get("accepted_input_id") else {}),
            )
            if self._abort_reason == "recording_failed":
                return
            if awaiting_uploads and not turn_payload.get("upload_blob_ids"):
                await record_prepared_uploads({path: path for path in turn_payload.get("upload_paths") or []})
            from app.core import owner_confirm

            if not resume and not already_recorded and not awaiting_uploads:
                # A message queued by an older version answered an approval in
                # words: its outcome goes right after that message (#484).
                await owner_confirm.after_owner_message(self.session_id, self.turn.get("payload"))
            answer = turn_payload.get(owner_confirm.ANSWER_KEY)
            if (self.source in ("user", "queue") and isinstance(answer, dict)
                    and answer.get("decision") in ("approved", "declined")
                    and answer.get("released") is False):
                # Intake already delivered this reply to a permission waiter.
                # Keep its durable answer/outcome, but do not let an undelivered
                # steer (or an enqueue racing the final round) call the model
                # again with a bare yes/no (#1092). Released calls are different:
                # their reply must still reach the model to resume that work.
                self._terminal = "done"
                self._pending_done = {"type": "done", "metadata": {}}
                await recorder.on_event(self._pending_done)
                return
            completion_frames, prompt = await refresh_completion_prompt()
            if completion_frames:
                # The wake turn is the claimed completions' delivery point, so this
                # is where the event log — and with it the frontend card — learns
                # the task is done. A task that finished BETWEEN turns produces no
                # terminal frame inside this turn's stream, and the frontend does
                # not force-settle background shells at turn end, so without this
                # append the card runs forever.
                try:
                    await recorder.record_task_terminal(completion_frames)
                    if self._abort_reason == "recording_failed":
                        return
                except Exception:  # noqa: BLE001 — a card badge never kills a turn
                    logger.warning(
                        "SessionRuntime: recording terminal task events failed for "
                        "%s (%d frame(s))",
                        self.session_id, len(completion_frames), exc_info=True,
                    )
                # This wake turn IS the delivery of those completions, so it is also
                # where ``terminal_notified`` becomes true — the steered mid-turn
                # path latches it at its own delivery receipt. Without this the flag
                # stayed False forever for every clean completion (only the
                # error/killed chip in ``complete_task`` ever set it).
                try:
                    from app.core import turn_scheduler

                    turn_scheduler.on_task_notification_delivered(
                        self.session_id,
                        [f.get("task_id") for f in completion_frames if isinstance(f, dict)],
                        frames=completion_frames,
                    )
                except Exception:  # noqa: BLE001 — bookkeeping never kills a turn
                    logger.warning(
                        "SessionRuntime: terminal_notified latch failed for %s",
                        self.session_id, exc_info=True,
                    )
            if self._abort_reason == "recording_failed":
                return
            if self._stop_applies() or await asyncio.to_thread(turns_db.wake_cancelled_by_stop, self.turn):
                self._terminal = "interrupted"
                self._abort_reason = "user_stopped"
                return
            # Peer messages held while the session was parked ride this turn,
            # whatever started it (turn_scheduler's held-message policy). The
            # engine gets them in its prompt; the transcript keeps the prompt as
            # sent and shows each one as an attributed agent message once the
            # engine is running (``_note_held_peer_deliveries``).
            if not resume:
                try:
                    from app.core import api_user_scope, turn_scheduler

                    held_peer = await turn_scheduler.fold_held_peer_messages_for_turn(
                        self.session_id, self.turn,
                        owners=(api_user_scope.owner_asked(self.turn.get("payload") or {}, self.source)
                                if isinstance(self._chat_key, str) else None),
                    )
                except Exception:  # noqa: BLE001 — held messages never block a turn
                    logger.warning(
                        "SessionRuntime: taking held peer messages failed for %s",
                        self.session_id, exc_info=True,
                    )
                if held_peer:
                    block = turn_scheduler.held_peer_block(held_peer)
                    engine_prompt = (
                        f"{engine_prompt}\n\n{block}" if engine_prompt else block
                    )
            if original_frames:
                completion_frames, prompt = await refresh_completion_prompt()
                turn_overrides.pop("background_task_completions", None)
                if completion_frames:
                    turn_overrides["background_task_completions"] = completion_frames
                engine_prompt = prompt
                if (self.turn.get("payload") or {}).get("steer_already_delivered") and prompt:
                    engine_prompt = f"{_REDELIVERY_NOTE}\n\n{prompt}"
                engine_prompt = _with_voice_note(engine_prompt, self.turn.get("payload")) if prompt else ""
                if held_peer:
                    engine_prompt = "\n\n".join(filter(None, (
                        engine_prompt, turn_scheduler.held_peer_block(held_peer),
                    )))
                if not engine_prompt:
                    self._terminal = "done"
                    return  # All completions superseded; no unrelated message to deliver.
            # The owner's yes to a call that was let go "not run yet" (or a
            # wake carrying a yes given elsewhere) admits that call once, in
            # this turn only (#523).
            from app.core import owner_confirm as _confirm

            _confirm.arm_pass(self.session_id, self.turn.get("payload"), self.turn_id)
            turn_events = _stream_to_websocket_impl(
                prompt=engine_prompt,
                resume=resume,
                session_id=self.session_id,
                profile_id=self.turn.get("profile_id"),
                # The legacy project id deliberately stays live here — it still
                # keys the project-existence gate, the app-config/builtins MCP
                # servers, the DB project hooks, and agent-memory sync, none of
                # which are project_v2-keyed yet.
                project_id=self.turn.get("project_id"),
                overrides=turn_overrides or None,
                broadcast_func=self._broadcast,
                api_user_id=self.api_user_id,
                user_id=self.user_id,
                # Cross-install uploads. The lifting install put the blob
                # ids on the turn payload; the pump materializes them into the
                # resolved working dir and rewrites the prompt. Absent for every
                # locally-sent turn (the files are already on this disk).
                upload_blob_ids=(self.turn.get("payload") or {}).get(
                    "upload_blob_ids"
                ),
                # The subscription loop guard counts unattended sources and
                # keeps the row when it holds the turn for confirmation.
                turn_source=self.source,
                loop_guard_turn=self.turn,
                admission_lease=self._admission_lease,
                **({"on_uploads_prepared": record_prepared_uploads} if awaiting_uploads else {}),
                # Who sent a connector message, for the owner's-subscription
                # check. Only a connector turn carries one.
                connector_sender=(
                    (self.turn.get("payload") or {}).get("connector_sender")
                    if self.source == "connector" else None
                ),
            )
            async for event in turn_events:
                if held_peer and not engine_started:
                    # Same point the store counts them delivered (see the
                    # restore in ``finally``), so a turn that never starts
                    # shows nothing it did not deliver.
                    await self._note_held_peer_deliveries(recorder, held_peer)
                engine_started = True
                etype = event.get("type") if isinstance(event, dict) else None
                # ANY frame is proof the engine is still moving — a tool result,
                # a usage record, a token of text. The watchdog only fires on
                # total silence, so this is deliberately the widest possible
                # liveness signal.
                self._last_progress_at = time.perf_counter()
                if etype == "steer_delivered":
                    # Internal receipt, not a render frame: it becomes a
                    # ``message.user`` in the log (below) and never reaches the
                    # WS leg as itself.
                    await self._on_steer_delivered(recorder, event)
                    continue
                if etype in _MODEL_OUTPUT_FRAMES:
                    self._model_output_at = time.perf_counter()
                    # First model output proves the engine is up and steerable.
                    # Anything that queued while this turn was starting can now
                    # be folded in rather than run as a second turn.
                    self._sweep_start_window_steers()
                await recorder.on_event(event)
                if self._abort_reason == "recording_failed":
                    return
                if etype in ("done", "interrupted", "error"):
                    self._terminal = etype
                    if etype == "error":
                        if event.get("code") == "checkout_unavailable":
                            self._resync_branch = False
                        message = event.get("message")
                        self._terminal_error = (
                            str(message) if message else None
                        )
                # Render frames ride the recorder → SSE path; only the kept
                # lifecycle/tool frames hit the WS/broadcast leg (without the
                # trim, render content double-delivers).
                if etype == "done":
                    self._pending_done = dict(event)
                elif not _is_trimmed_render_frame(etype):
                    ws_event = event
                    if isinstance(event, dict):
                        # FE cross-session guard tag.
                        event["session_id"] = self.session_id
                        if etype == "error":
                            # Match the durable failure recorded with the turn
                            # id injected into TurnRecorder.create_for_run.
                            event["turn_id"] = self.turn_id
                        # Keep the frame, drop a multi-MB tool input that no
                        # WS consumer reads (copies rather than mutating, so the
                        # recorder's already-handed-over dict is untouched).
                        ws_event = _cap_ws_tool_input(event)
                    if etype == "done":
                        done_event = ws_event
                    else:
                        await self._broadcast(ws_event)
        finally:
            try:
                if awaiting_uploads and not uploads_recorded:
                    # Every exit before preparation (gate refusal, disk failure,
                    # cancellation or exception) must leave recoverable words.
                    metadata = {
                        **owner_receipt,
                        "not_sent": True, "checkpoint_backed": False,
                        "queued_turn_id": self.turn_id,
                        "upload_paths": turn_payload.get("upload_paths") or [],
                        "upload_blob_ids": turn_payload.get("upload_blob_ids") or [],
                    }
                    await recorder.record_user_message(
                        upload_prompt, profile_id=self.turn.get("profile_id"),
                        source=fluid_turn_source(app_source), extra_payload=metadata,
                    )
                    from app.db import database
                    await asyncio.to_thread(
                        database.add_session_message, self.session_id, "user", upload_prompt,
                        profile_id=self.turn.get("profile_id"), metadata=metadata,
                    )
                # A pump that leaves early (cancelled, or its recording failed) hands
                # a turn parked at its yield over to finish on its own task.
                if turn_events is not None:
                    await turn_events.aclose()
            finally:
                if held_peer and not engine_started:
                    # The engine never produced a frame, so it may never have had
                    # the prompt: the held messages wait for the next turn.
                    try:
                        from app.core import turn_scheduler

                        turn_scheduler.restore_held_peer_messages(self.session_id, held_peer)
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "SessionRuntime: could not restore held peer messages "
                            "for %s", self.session_id, exc_info=True,
                        )
                try:
                    # A stream cut short leaves receipts unread, or half handled.
                    await self._settle_receipts(list(self._steer_attempted))
                except Exception:  # noqa: BLE001 - the turn still has to end
                    logger.warning("SessionRuntime: settling steers failed for %s",
                                   self.session_id, exc_info=True)
                finally:
                    self._recorder_closing = True
                    await recorder.close()
        if done_event is not None and self._abort_reason != "recording_failed":
            await self._broadcast(done_event)

    # ------------------------------------------------------------------
    # progress watchdog — a turn that goes completely silent is terminalized
    # ------------------------------------------------------------------

    def _progress_timeout_seconds(self) -> float:
        """The configured silence budget, or 0 when the watchdog is off."""
        try:
            return max(0.0, float(
                getattr(settings, "turn_progress_timeout_seconds", 0) or 0
            ))
        except (TypeError, ValueError):
            return 0.0

    def _start_progress_watchdog(self) -> None:
        """Arm the silence watchdog for this turn (no-op when disabled)."""
        timeout = self._progress_timeout_seconds()
        if timeout <= 0:
            return
        self._last_progress_at = time.perf_counter()
        task = asyncio.create_task(self._progress_watchdog_loop(timeout))
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
        self._progress_watchdog = task

    def _stop_progress_watchdog(self) -> None:
        task = self._progress_watchdog
        self._progress_watchdog = None
        if task is not None and not task.done():
            task.cancel()

    async def _progress_watchdog_loop(self, timeout: float) -> None:
        """Terminalize a turn that has produced NO event for ``timeout`` seconds.

        The failure it exists for: a host tool call (a browser automation step,
        an MCP round-trip) that blocks forever. The code cell's own timeout
        cannot interrupt a blocked ``__host_call__``, nothing above it bounds
        the turn, and the session presents as ``running`` indefinitely with the
        user's last request unanswered and no signal that anything is wrong.

        Two things are deliberately NOT killed:

        * a turn waiting on the human (an ``AskUser`` round-trip, a permission
          or plan gate). It is legitimately silent for as long as the person
          takes, and its own deadline is ``user_question_timeout_seconds``.
        * a turn that has already reached a terminal frame — the pump is
          finishing, and cancelling it there would only lose the tail.

        The kill mirrors a provider error exactly: an ``error`` frame on the
        live stream, ``_terminal='error'`` so ``_finalize`` settles the row
        ``aborted``/``stop_reason=error`` with the reason on it, the recorder's
        crash path writing ``turn.aborted``, and the durable system message
        every error terminal now leaves behind.
        """
        # Poll often enough to be prompt without being a busy loop: a minute, or
        # a quarter of the budget when the budget is short (tests set seconds).
        interval = max(0.05, min(60.0, timeout / 4))
        while True:
            await asyncio.sleep(interval)
            if self._terminal is not None:
                return  # the pump reached a terminal frame on its own
            silent_for = time.perf_counter() - self._last_progress_at
            if silent_for < timeout:
                continue
            if _awaiting_user_input(self.session_id):
                # Blocked on a person, not wedged. Restamp so the budget starts
                # again from the moment the answer lands.
                self._last_progress_at = time.perf_counter()
                continue
            await self._terminalize_silent_turn(silent_for)
            return

    async def _terminalize_silent_turn(self, silent_for: float) -> None:
        """End a wedged turn the way a provider error would. Never raises."""
        elapsed = (
            f"{int(silent_for // 60)} minutes" if silent_for >= 60
            else f"{silent_for:.0f} seconds"
        )
        message = (
            f"This turn stopped producing any output for {elapsed} and was "
            f"ended by the progress watchdog. A tool call most likely never "
            f"returned; nothing after it ran."
        )
        logger.warning(
            "SessionRuntime: progress watchdog terminalizing %s turn %s "
            "(silent for %.0fs)", self.session_id, self.turn_id, silent_for,
        )
        self._terminal = "error"
        self._terminal_error = message
        self._abort_reason = "progress_timeout"
        try:
            await self._broadcast({
                "type": "error",
                "message": message,
                "session_id": self.session_id,
                "turn_id": self.turn_id,
            })
        except Exception:  # noqa: BLE001
            logger.debug(
                "SessionRuntime: watchdog error broadcast failed for %s",
                self.session_id, exc_info=True,
            )
        pump = self._pump_task
        if pump is not None and not pump.done():
            pump.cancel()

    async def _broadcast(self, event: Dict[str, Any]) -> None:
        """Route one frame through the broadcast adapter (registered or default)."""
        hook = _broadcaster
        if hook is not None:
            try:
                await hook(
                    self.session_id,
                    event,
                    source=self.source,
                    origin_send=self.origin_send,
                    origin_device_id=self.origin_device_id,
                )
            except Exception:  # noqa: BLE001
                logger.debug("SessionRuntime: broadcaster hook failed", exc_info=True)
            return
        await _default_broadcast(
            self.session_id,
            event,
            source=self.source,
            origin_send=self.origin_send,
            origin_device_id=self.origin_device_id,
        )

    # ------------------------------------------------------------------
    # mid-turn steering — hand queued messages to the running turn
    # ------------------------------------------------------------------

    async def steer_pending(self) -> int:
        """Submit this session's eligible queued messages to the live engine.

        Walks the queue IN ORDER and stops at the first row that cannot be
        steered: a later message must never overtake an earlier one, so an
        ineligible row (a different model, a different agent, attachments that
        could not be prepared) pins everything behind it to the ordinary drain. The rows stay
        ``queued`` throughout — only fluid's delivery receipt retires one (see
        ``_on_steer_delivered``), so a steer the engine drops at turn end simply
        runs as the turn it always was.

        Returns how many rows were submitted.
        """
        async with self._steer_lock:
            return await self._steer_pending_locked()

    async def _steer_pending_locked(self) -> int:
        from app.core import api_user_scope

        if self._steering_closed:
            return 0
        adapter = self._live_adapter()
        if adapter is None:
            return 0
        if await self._turn_is_dying():
            # Steering into a turn the user is already killing is how a message
            # gets swallowed and never answered: the engine takes the text,
            # receipts it, and then dies before saying anything back. Leave the
            # rows queued — the abort-drain runs them as turns of their own.
            logger.info(
                "SessionRuntime: %s is being interrupted — leaving the queue to "
                "the drain instead of steering", self.session_id,
            )
            return 0
        try:
            rows = await asyncio.to_thread(turns_db.get_queued_turns, self.session_id, skip_stopped=True)
        except Exception:
            logger.warning(
                "SessionRuntime: could not read the queue for %s", self.session_id,
                exc_info=True,
            )
            return 0

        stored_folders: Any = _UNREAD
        if (self.turn.get("overrides") or {}).get("workspace_project_ids") is not None:
            # What a row naming no folders inherits (``_steer_refusal``).
            stored_folders = await asyncio.to_thread(self._stored_workspace_ids)
        stored_binding: Any = _UNREAD
        if any(row.get("source") in _STEERABLE_SOURCES and self._inherits_stored_binding(row)
               for row in rows):
            # What a row naming no model / effort / ... runs on (``_steer_refusal``).
            stored_binding = await asyncio.to_thread(self._stored_binding)
        # Read fresh for this sweep (the owner restoring or lifting the guard
        # mid-turn applies to the next steer), off the loop, and only for an
        # Antigravity agent with a row that would need it.
        guarded_now: Any = False
        guard_row = getattr(adapter, "steering_guard_row", None)
        if callable(guard_row) and isinstance(guard_row(), str):
            guarded_now = await asyncio.to_thread(self._sweep_guarded_now, rows)
        submitted = 0
        for row in rows:
            if self._steering_closed:
                # The turn began finalizing during an await above.
                break
            if row.get("source") not in _STEERABLE_SOURCES:
                continue
            if row.get("id") not in self._steer_attempted:
                # The rule ``execute`` applies to a request that starts a turn. A
                # refused one leaves the queue, so what is behind it goes on.
                try:
                    refused = await asyncio.to_thread(api_user_scope.start_refused, row)
                except Exception:  # noqa: BLE001 — the drain decides it instead
                    logger.warning("SessionRuntime: could not check who sent queued turn %s of %s — "
                                   "it waits for the drain", row.get("id"), self.session_id, exc_info=True)
                    break
                if refused:
                    await self._drop_refused(row)
                    continue
            refusal = self._steer_refusal(row, stored_workspace_ids=stored_folders,
                                          stored_binding=stored_binding,
                                          guarded_now=guarded_now, prepares_uploads=True)
            if refusal is not None:
                if row.get("id") not in self._steer_refusals_logged:
                    self._steer_refusals_logged.add(row.get("id"))
                    logger.info(
                        "SessionRuntime: queued turn %s is not steerable into %s "
                        "turn %s (%s) — it waits for the drain, and so does "
                        "everything behind it",
                        row.get("id"), self.session_id, self.turn_id, refusal,
                    )
                break
            row_id = row["id"]
            if row_id in self._steer_attempted or row_id in self._steer_withdrawn:
                continue
            prompt = row.get("prompt") or ""
            if not prompt:
                break
            self._steer_attempted.add(row_id)
            try:
                if row.get("source") == "agent_message":
                    payload = row.get("payload") or {}
                    sender_id = payload.get("orchestration_sender")
                    if sender_id:
                        from app.core import session_orchestration
                        await asyncio.to_thread(
                            session_orchestration.recheck_message_scope, payload, self.session_id,
                        )
                        provenance = "same-owner"
                    else:
                        from app.core import agent_messaging
                        sender_id = payload["task_peer_sender"]
                        if not await agent_messaging.may_message_async(sender_id, self.session_id):
                            raise PermissionError(
                                f"{sender_id} can no longer message {self.session_id}"
                            )
                        provenance = await agent_messaging.message_provenance_async(self.session_id, sender_id)
                    await adapter.steer_peer(
                        payload["peer_message_content"], sender=sender_id, id=row_id,
                        provenance=provenance,
                    )
                else:
                    if _needs_upload_setup(row.get("payload")):
                        prepared = await self._prepare_steer_uploads(row, adapter)
                        if prepared is None:
                            self._steer_attempted.discard(row_id)
                            break
                        if self._steering_closed or self._live_adapter() is not adapter:
                            # The turn ended while the files were written; the
                            # row now runs as its own turn, so it must not also
                            # reach whatever is on the pooled client now.
                            self._steer_attempted.discard(row_id)
                            self._steer_prepared.pop(row_id, None)
                            break
                        if row_id in self._steer_withdrawn:
                            # The user took it back while its files were written.
                            self._steer_attempted.discard(row_id)
                            continue
                        prompt = prepared["prompt"]
                    command_id = row.get("command_id")
                    steer_id = (command_id if isinstance(command_id, str)
                                and command_id.startswith("client-") else row_id)
                    self._steer_ids[row_id] = steer_id
                    from app.core.owner_words import owner_words, words_sent
                    from app.core.time_awareness import owner_message_receipt

                    words = await asyncio.to_thread(owner_words, row)
                    allow = bool(words) and (await asyncio.to_thread(words_sent, row))["allow"]
                    await adapter.steer(_with_voice_note(prompt, row.get("payload")), id=steer_id,
                                        accepted_at=owner_message_receipt(row)["owner_message_at"],
                                        **({"user_words": words, "user_words_allow": allow} if words else {}),
                                        **_steer_automatic(row))
                    if (row.get("payload") or {}).get("forwarded_voice"):
                        self.forwarded_voice = True
                    # Armed only once the engine took the message: a steer that
                    # failed leaves the pass for the turn the row runs in.
                    from app.core import owner_confirm as _confirm

                    _confirm.arm_pass(self.session_id, row.get("payload"), self.turn_id)
            except NotImplementedError:
                # A backend with no mid-turn channel at all — stop asking for
                # the rest of this turn. Nothing was sent, so the row is not
                # "attempted": left in the set, ``cancel_steer`` would ask the
                # engine to recall it, the inert default would say False, and
                # the user's × would read as "delivered" and keep the chip.
                self._steer_attempted.discard(row_id)
                logger.debug(
                    "SessionRuntime: adapter cannot steer %s — leaving the "
                    "queue to the drain", self.session_id,
                )
                return submitted
            except RuntimeError as exc:
                # Nothing live to steer into (the turn is ending, interrupting,
                # or its process has not come up). The row is untouched; the
                # settle-drain will run it.
                self._steer_attempted.discard(row_id)
                logger.info(
                    "SessionRuntime: %s not steerable right now (%s) — turn %s "
                    "stays queued", self.session_id, exc, row_id,
                )
                break
            except Exception:
                self._steer_attempted.discard(row_id)
                logger.warning(
                    "SessionRuntime: steer submit failed for %s turn %s",
                    self.session_id, row_id, exc_info=True,
                )
                break
            submitted += 1
        return submitted

    async def _prepare_steer_uploads(self, row: Dict[str, Any], adapter: Any) -> Optional[Dict[str, Any]]:
        """Give a queued row's attachments the turn setup it will not get.

        A file sent through another worker arrives as a blob, and a chip a
        rewind brought back names its file by the recorded message. A turn of
        their own admits them and writes the blobs into its working folder
        (``query_engine``); steered, the same is done here, into the folder the
        live engine runs in. Returns the prompt naming the local paths and
        those paths, or None when they cannot be prepared: the row then waits
        for its own turn, which reports why.
        """
        row_id = row["id"]
        self._steer_preparing.add(row_id)
        try:
            from app.core.session_pool import get_session_pool
            from app.core import upload_transfer
            from app.db import database

            state = get_session_pool().peek(self.session_id)
            if (state is None or getattr(state, "adapter", None) is not adapter
                    or not getattr(state, "is_streaming", False)):
                # While a turn is still connecting, the pooled client can be
                # the idle one from before (another folder): nothing is
                # written until it is the client running this turn.
                raise upload_transfer.UploadLiftError("no client is running the turn yet")
            cwd = str(getattr(getattr(state, "connect_options", None), "cwd", "") or "")

            def _prepare() -> Dict[str, Any]:
                session = database.get_session(self.session_id)
                payload = upload_transfer.admit_turn_uploads(row.get("payload") or {}, session)
                blob_ids = list(payload.get("upload_blob_ids") or [])
                if blob_ids and not cwd:
                    raise upload_transfer.UploadLiftError("the live turn has no working folder")
                # The bytes stay until the delivery receipt: a steer that never
                # lands (refused, recalled, dropped at turn end) must leave the
                # row's own turn able to write the file, in whatever folder it
                # runs.
                written: Dict[str, str] = {}
                mapping = (upload_transfer.materialize_blobs_for_turn(blob_ids, cwd, keep_bytes=written)
                           if blob_ids else {})
                return {
                    "prompt": upload_transfer.rewrite_prompt(row.get("prompt") or "", mapping),
                    "upload_paths": [mapping.get(p, p) for p in payload.get("upload_paths") or []],
                    "written": written,
                }

            prepared = await asyncio.to_thread(_prepare)
        except Exception as exc:  # noqa: BLE001 - its own turn surfaces the failure
            logger.info(
                "SessionRuntime: attachments of queued turn %s could not join %s "
                "turn %s (%s) — it waits for the drain",
                row_id, self.session_id, self.turn_id, type(exc).__name__,
            )
            return None
        finally:
            self._steer_preparing.discard(row_id)
        self._steer_prepared[row_id] = prepared
        return prepared

    async def steer_task_notification(
        self,
        prompt: str,
        *,
        notification_id: str,
        frames: List[Dict[str, Any]],
        task_ids: List[str],
        held_peer_messages: str = "",
    ) -> bool:
        """Submit one terminal ``<task-notification>`` into the live turn.

        Same gates as :meth:`steer_pending` — an adapter must be up and the turn
        must not already be dying — minus the queue walk and the eligibility
        rules, which are about honoring what a USER picked for a message of their
        own. A background completion belongs to the turn that launched it; the
        model it reaches is whichever one is running for whoever asked for it.

        The frames are registered BEFORE the submit so a receipt that comes back
        on the very next event still finds them, and are dropped again the moment
        the submit is refused. Returns True only for an accepted submission —
        delivery is the receipt's word, not this one's.
        """
        if not prompt or not notification_id:
            return False
        adapter = self._live_adapter()
        if adapter is None:
            return False
        if await self._turn_is_dying():
            # Steering a notification into a turn the user is killing loses it:
            # the engine takes the text and dies before the model reads it, and
            # there is no queue row behind it to run instead. Leave it to the
            # caller's at-rest wake.
            logger.info(
                "SessionRuntime: %s is being interrupted — leaving the task "
                "notification to the at-rest wake", self.session_id,
            )
            return False
        if frames and not await asyncio.to_thread(self._reports_to_this_turn, frames):
            return False  # It wakes the chat for whoever asked for that work.
        if self._steering_closed:
            # ``_strand_task_steers`` already ran: registered now, the
            # notification would never be handed back. The wake owns it.
            return False
        self._task_steers[notification_id] = {
            "frames": list(frames or []),
            "task_ids": list(task_ids or []),
        }
        if held_peer_messages:
            self._task_steers[notification_id]["held_peer_messages"] = held_peer_messages
        try:
            # A harness notice, not the user: the summary inside it is text a
            # worker wrote, so it goes out in the notice marker, never the
            # steering marker that carries the user's authority.
            await adapter.steer(prompt, id=notification_id, origin="system")
        except NotImplementedError:
            self._task_steers.pop(notification_id, None)
            logger.debug(
                "SessionRuntime: adapter cannot steer %s — task notification "
                "falls back to the at-rest wake", self.session_id,
            )
            return False
        except RuntimeError as exc:
            self._task_steers.pop(notification_id, None)
            logger.info(
                "SessionRuntime: %s not steerable right now (%s) — task "
                "notification falls back to the at-rest wake",
                self.session_id, exc,
            )
            return False
        except Exception:
            self._task_steers.pop(notification_id, None)
            logger.warning(
                "SessionRuntime: task-notification steer submit failed for %s",
                self.session_id, exc_info=True,
            )
            return False
        logger.info(
            "SessionRuntime: steered a task notification (tasks=%s) into %s "
            "turn %s", list(task_ids or []), self.session_id, self.turn_id,
        )
        return True

    def _sweep_start_window_steers(self) -> None:
        """Once per turn, re-offer rows that queued while this turn was starting.

        ``chat_ws_handler`` decides whether to steer from a ``get_live_turn``
        read taken before it enqueues. A turn that has been kicked but has not
        reached ``start_turn`` yet is not live by that test, so a message
        arriving in the gap is enqueued as an ordinary turn and no steer is ever
        attempted for it. The same happens a moment later for a different
        reason: the turn is live, but its pooled client has not come up, so
        ``steer_pending`` finds no adapter and gives up.

        Neither case is a lost message — the settle-drain runs the row as its
        own turn — but running it is exactly the duplicate-turn behavior worth
        avoiding when the two messages are the same intent seconds apart. This
        sweep costs one queue read on the first model output of each turn, by
        which point the adapter is provably up, and hands anything still queued
        to ``steer_pending``, which owns all the eligibility and ordering rules.

        Fire-and-forget: nothing here may add latency to the pump, and a failed
        sweep is the status quo (the row runs as a turn), not an error.
        """
        if self._start_window_swept:
            return
        self._start_window_swept = True
        task = asyncio.create_task(self._sweep_start_window_steers_impl())
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
        self._start_window_sweep_task = task

    async def _sweep_start_window_steers_impl(self) -> None:
        try:
            folded = await self.steer_pending()
        except Exception:  # noqa: BLE001 - never surface into the pump
            logger.debug(
                "SessionRuntime: start-window steer sweep failed for %s",
                self.session_id, exc_info=True,
            )
            return
        if folded:
            logger.info(
                "SessionRuntime: folded %d message(s) queued during %s turn %s's "
                "start window into the live turn",
                folded, self.session_id, self.turn_id,
            )

    async def settle_steers_for_stop(self, turn_ids: List[str]) -> None:
        """See the module-level :func:`settle_steers_for_stop`.

        A waiting message holds the turn's next call back, so it stays with the
        engine until the engine has the Interrupt, or the turn is over. A turn
        this Stop does not interrupt goes on without it at once.
        """
        submitted = [turn_id for turn_id in turn_ids if turn_id in self._steer_attempted]
        if submitted and await self._turn_is_dying():
            self._settling_steers.set()
            with contextlib.suppress(TimeoutError):  # nobody drives the interrupt
                await asyncio.wait_for(self._engine_stopped.wait(), ESCALATION_TIMEOUT_SECONDS)
        not_recalled = [
            turn_id for turn_id in turn_ids
            if await self.cancel_steer(turn_id, withdraw=True, stop=True) != "cancelled"
            and turn_id in submitted
        ]
        deadline = time.monotonic() + _STEER_RECEIPT_WAIT_SECONDS
        while (not self._steering_closed and time.monotonic() < deadline
               and any(turn_id not in self._steer_receipts for turn_id in not_recalled)):
            await asyncio.sleep(0.02)
        await self._settle_receipts(not_recalled)

    async def _settle_receipts(self, turn_ids: List[str]) -> None:
        """Record and retire every one of ``turn_ids`` the model was handed.

        The engine's log says which, however far the turn's stream has got: it
        may lag behind the engine, or be cancelled with receipts still unread.
        """
        unread = {self._steer_ids.get(turn_id, turn_id): turn_id for turn_id in turn_ids
                  if turn_id not in self._steer_receipts}
        if unread and self._recorder is not None:
            from app.core.provider.fluid_transcript import steer_receipts

            logged = await asyncio.to_thread(steer_receipts, self.session_id, self._created_at)
            for steer_id, event in logged.items():
                if steer_id not in unread:
                    continue
                await self._on_steer_delivered(self._recorder, {
                    "steers": [s for s in event["steers"] if s.get("id") == steer_id],
                    "ends_reply": bool(event.get("node_id")),
                })
        writes = [self._steer_receipts[t] for t in turn_ids if t in self._steer_receipts]
        if writes:
            await asyncio.wait(writes)

    async def cancel_steer(
        self, turn_id: str, *, withdraw: bool = False, stop: bool = False,
    ) -> str:
        """Try to recall the steer submitted for queued turn ``turn_id``.

        Returns ``"not_submitted"``, ``"cancelled"`` or ``"delivered"`` — see
        the module-level :func:`try_cancel_steer` for what each means to a
        caller. A turn this runtime never steered is ``"not_submitted"``
        without touching the engine.

        ``withdraw`` is for a caller about to remove the row (× / edit): unless
        the answer is ``"delivered"``, the row is barred from every later
        ``steer_pending`` pass of this turn. Decided here, on the event loop
        and before the caller's first await, so no pass can slip the message
        back into the engine while the row's removal is still being written.
        ``stop`` is a Stop's: it also takes back one that "Send now" is cutting
        the step for, which nothing else may.
        """
        if turn_id not in self._steer_attempted:
            if withdraw:
                self._steer_withdrawn.add(turn_id)
            return "not_submitted"
        if turn_id in self._steer_preparing:
            # Its attachments are still being written; the engine has nothing
            # yet. Both callers remove the row, so bar the pending submit.
            self._steer_withdrawn.add(turn_id)
            return "not_submitted"
        adapter = self._live_adapter()
        if adapter is None:
            # Submitted, but the engine behind it is already gone — so is the
            # receipt path that would have absorbed the row. Nothing can
            # deliver it now; let the removal go through.
            if withdraw:
                self._steer_withdrawn.add(turn_id)
            return "not_submitted"
        if withdraw:
            # Barred BEFORE the engine is asked: ``adapter.cancel_steer`` may
            # suspend, and a pass running meanwhile must not re-submit it.
            self._steer_withdrawn.add(turn_id)
        recall = adapter.recall_steer if stop else adapter.cancel_steer
        if await recall(self._steer_ids.get(turn_id, turn_id)):
            # Never delivered and never will be, so the row is free again — and
            # it must leave the attempted set, or a later steer_pending() pass
            # would skip a row that is genuinely still queued (a recall that
            # does not remove the row; a withdrawn one stays barred above).
            self._steer_attempted.discard(turn_id)
            return "cancelled"
        # Delivered: the receipt owns the row now, nothing to bar.
        self._steer_withdrawn.discard(turn_id)
        return "delivered"

    async def send_now(self, row_id: str, turn_id: Optional[str] = None) -> bool:
        """Cut the running step so queued turn ``row_id`` is read now, in this
        turn. The answer means what :func:`try_send_now` says."""
        if turn_id and turn_id != self.turn_id:
            return True  # that turn is over: never cut the one after it
        # Usually submitted when it was sent; one queued while the turn was
        # still starting is handed over here.
        await self.steer_pending()
        row = await asyncio.to_thread(turns_db.get_turn, row_id)
        if row is None or row.get("session_id") != self.session_id or row.get("state") != "queued":
            return True
        adapter = self._live_adapter()
        if row_id not in self._steer_attempted or adapter is None:
            return row_id in self._steer_withdrawn
        send = getattr(adapter, "send_steer_now", None)
        if send is None:
            return False
        from app.core import task_dispatch

        cut = await send(
            self._steer_ids.get(row_id, row_id),
            detach_tasks=functools.partial(task_dispatch.detach_sync_tasks, self.session_id),
        )
        logger.info("steer send-now session=%s row=%s runtime_turn=%s cut=%s at=%.6f",
                    self.session_id, row_id, self.turn_id, cut, time.time())
        if cut is None:
            return False
        step = getattr(adapter, "step_cut", None)
        if cut and step is not None and step is not self._watched_cut:
            self._watched_cut = step
            self._send_now_watch = asyncio.create_task(self._watch_send_now(step))
            self._send_now_watch.add_done_callback(lambda t: t.cancelled() or t.exception())
        return True

    async def _watch_send_now(self, step: Any) -> None:
        """End the turn when the step a "Send now" cut will not stop: the
        messages still go out, as the turn the queue then runs.

        ``step`` is that one cut (``fluid.engine.step_cut.StepCut``), so a later
        one is never judged by its clock. The clock starts when the step is told
        to stop, not at the press: a compaction or a Task on its way to the
        background is waited for first.
        """
        while (
            step.stopping_since is None
            or time.monotonic() - step.stopping_since < SEND_NOW_STUCK_SECONDS
        ):
            if self._steering_closed or step.ended:
                return
            await asyncio.sleep(0.5)
        if self._steering_closed or step.ended:
            return
        from app.core import turn_manager

        logger.warning("SessionRuntime: the step cut for a message on %s turn %s has not "
                       "stopped; interrupting the turn", self.session_id, self.turn_id)
        await turn_manager.interrupt_async(self.session_id, "send_now", turn_id=self.turn_id)

    async def _turn_is_dying(self) -> bool:
        """Whether this turn has stopped being a safe place to put a message.

        Two signals, cheapest first:

        * ``_interrupt_driving`` — THIS process is already driving the kill, so
          no DB round-trip is needed;
        * the row's own state — the durable ``interrupting`` flip
          (``turns.interrupt_turn``) happens at the command layer BEFORE the
          runtime is told, and that gap is exactly where the observed race
          lived, so the in-process latch alone is not enough. Anything other
          than ``running`` (interrupting, draining, already settled or deleted)
          cannot take a steer.

        Fails OPEN (False) on a read error: a transient DB hiccup must not turn
        every send into a queued turn.
        """
        if self._interrupt_driving:
            return True
        try:
            row = await asyncio.to_thread(turns_db.get_turn, self.turn_id)
        except Exception:  # noqa: BLE001
            logger.debug(
                "SessionRuntime: could not re-read turn %s before steering",
                self.turn_id, exc_info=True,
            )
            return False
        # Deletion removes the durable turn before its runtime necessarily
        # disappears from memory. Such a runtime cannot receive a late steer.
        return row is None or row.get("state") != "running"

    def _live_adapter(self) -> Optional[Any]:
        """The provider adapter behind this session's pooled client, or None."""
        try:
            from app.core.session_pool import get_session_pool

            state = get_session_pool().peek(self.session_id)
        except Exception:  # noqa: BLE001
            return None
        return getattr(state, "adapter", None) if state is not None else None

    @staticmethod
    def _can_resume_parked(parked: Dict[str, Any], queued: Dict[str, Any]) -> bool:
        """Use the streaming steer's execution-binding gates at a parked claim.

        A wake completes the same logical turn, too. Other automatic producers,
        explicit replay/resume and /compact keep their own turn boundaries.
        """
        if queued.get("source") not in ("user", "queue", "api", "unpark"):
            return False
        if queued.get("project_id") != parked.get("project_id"):
            return False
        if queued.get("worktree_id") != parked.get("worktree_id"):
            return False
        before = (parked.get("payload") or {}).get("execution_defaults")
        after = (queued.get("payload") or {}).get("execution_defaults")
        # Raw overrides can both be empty while the session/profile defaults
        # changed during the wait. Unknown legacy bindings also stay separate.
        if before is None or after is None or before != after:
            return False
        return SessionRuntime(parked)._steer_eligible(queued)

    def _steer_eligible(self, row: Dict[str, Any]) -> bool:
        """Whether ``row``'s prompt can join the LIVE turn as it stands.
        Blocking (called inside ``turns_db.start_turn``'s thread)."""
        return self._steer_refusal(row) is None

    def _sweep_guarded_now(self, rows: List[Dict[str, Any]]) -> bool:
        """:meth:`_steering_guarded_now` for one steer sweep over ``rows``;
        False without a read when every row there has a person behind it
        (or is an agent message, screened on its own). Blocking."""
        if not any(row.get("source") in _STEERABLE_SOURCES and row.get("source") != "agent_message"
                   and not turns_db.person_entered(row) for row in rows):
            return False
        return self._steering_guarded_now()

    def _steering_guarded_now(self) -> bool:
        """Whether the live agent's row is a guarded Antigravity row right
        now, read fresh (``antigravity.guarded_now``): only then may text no
        person entered not steer. False for every other provider, an
        unguarded Antigravity row (business, API key, unattended use
        allowed) and a session with no live agent. Blocking DB read."""
        steering_guard_row = getattr(self._live_adapter(), "steering_guard_row", None)
        if not callable(steering_guard_row):
            return False
        provider_id = steering_guard_row()
        if not isinstance(provider_id, str) or not provider_id:
            return False
        from app.core import antigravity

        return antigravity.guarded_now(provider_id)

    def _stored_workspace_ids(self) -> Optional[Set[str]]:
        """This chat's stored extra workspace folders, or None when they
        cannot be read. Blocking DB read."""
        try:
            from app.core.workspace_folders import normalize_workspace_project_ids
            from app.db import database as database_mod

            session_row = database_mod.get_session(self.session_id) or {}
            return set(normalize_workspace_project_ids(session_row.get("workspace_project_ids")))
        except Exception:  # noqa: BLE001 — unknown folders only refuse a steer.
            logger.warning(
                "SessionRuntime: could not read the workspace folders of %s",
                self.session_id, exc_info=True,
            )
            return None

    def _stored_binding(self) -> Optional[Dict[str, Optional[str]]]:
        """This chat's stored model / provider / effort / permission mode,
        keyed like the overrides, or None when they cannot be read. Blocking
        DB read."""
        try:
            from app.db import database as database_mod

            session_row = database_mod.get_session(self.session_id) or {}
            return {key: _binding_value(session_row.get(column))
                    for key, column in _STEER_STORED_COLUMNS.items()}
        except Exception:  # noqa: BLE001 — an unknown binding only refuses a steer.
            logger.warning(
                "SessionRuntime: could not read the run binding of %s",
                self.session_id, exc_info=True,
            )
            return None

    def _inherits_stored_binding(self, row: Dict[str, Any]) -> bool:
        """Whether ``row`` leaves out a binding the live turn names, so
        :meth:`_steer_refusal` needs the chat's stored binding for it."""
        live_overrides = self.turn.get("overrides") or {}
        row_overrides = row.get("overrides") or {}
        return any(_binding_value(live_overrides.get(key)) is not None
                   and _binding_value(row_overrides.get(key)) is None
                   for key in _STEER_STORED_COLUMNS)

    async def _note_expanded(self, prompt: str) -> Optional[str]:
        """The text the engine gives the agent for ``prompt``, when a note
        reference changes it; else None.

        The engine expands ``@Notes/<id>`` at turn setup with this turn's
        principal (``query_engine._resolve_note_references_for``). The message
        event records the result next to the typed text, so a rewind can find
        the transcript prompt without reading the note again (#1401).
        """
        from app.core.query_engine import NOTE_REFERENCE, _resolve_note_references_for

        if not prompt or not NOTE_REFERENCE.search(prompt):
            return None
        expanded = await run_sync(_resolve_note_references_for, prompt, self.api_user_id)
        return expanded if expanded != prompt else None

    def _steer_refusal(
        self, row: Dict[str, Any], *, stored_workspace_ids: Any = _UNREAD,
        stored_binding: Any = _UNREAD, guarded_now: Any = _UNREAD,
        prepares_uploads: bool = False,
    ) -> Optional[str]:
        """Why ``row``'s prompt cannot join the LIVE turn, or None when it can.

        ``guarded_now`` is :meth:`_steering_guarded_now`, read by an async
        caller off the loop; left unread it is read here (blocking), which
        only a caller already off the loop may do.

        Three things disqualify it, all for the same reason — the live turn is
        already running under settings this row would change, and folding the
        text in would silently ignore what the user picked:

        * attachments that need turn setup (``upload_blob_ids`` from another
          worker, ``upload_references`` from a restored chip): the files have
          to be admitted and written into the working dir first. The live
          steer sweep does that itself (``prepares_uploads``,
          :meth:`_prepare_steer_uploads`); every other caller keeps the rule.
          A ``@Notes/<id>`` reference is always refused: turn setup expands it;
        * a different model / provider / effort / permission mode, or a
          different set of workspace folders. A row that names none of one
          means the chat's stored value, as the run path reads it, and joins
          only while the live turn runs on that value;
        * a different profile — a message addressed to another agent.

        Each turn runs for one requester: a message, a wake or a parked turn of
        another's work is never folded in.

        The answer names the rule (and for a binding, the key) and never any
        prompt text, so it is safe to log.
        """
        if talk_control.separate(self, row.get("id"), row=row):
            return "computer calls and ordinary turns run separately"
        payload = row.get("payload") or {}
        if not self._same_requester(row):
            return "someone else asked for the live turn"
        if payload.get("compact_before_turn_id"):
            return "a compact-first follow-up runs as its own turn"
        if (row.get("prompt") or "").strip().split(None, 1)[:1] == ["/compact"]:
            # A compaction is a turn of its own. Steered into a live turn it
            # would arrive as text for the model, and on Claude Code it would
            # not compact at all; it runs when the live turn ends instead.
            return "a /compact runs as its own turn"
        if row.get("source") == "agent_message":
            # Only an attributed, scope-checked producer may use the peer channel.
            # Recheck revocation/ownership/Stop before handing it to the engine.
            # Two producers qualify: MessageSession (``orchestration_sender``)
            # and a Task/Swarm SendMessage (``task_peer_sender``).
            sender = payload.get("orchestration_sender") or payload.get("task_peer_sender")
            if not sender or not payload.get("peer_message_content"):
                return "peer message without an attributed sender"
            # The asynchronous sweep revalidates scope immediately before
            # hand-over; this predicate is also used by the startup probe.
        if row.get("source") != "agent_message" and not turns_db.person_entered(row):
            # Text no person entered (a voice follow-up, Away mode's answer)
            # never joins a live turn on a row the guard applies to right now:
            # it runs as its own turn, where the guard decides it by its
            # provenance. Every other row steers it as before.
            if guarded_now is _UNREAD:
                guarded_now = self._steering_guarded_now()
            if guarded_now:
                return "text no person entered runs as its own turn here"
        if not prepares_uploads and _needs_upload_setup(payload):
            return "attachments need turn setup"
        if row.get("source") != "agent_message":
            from app.core.query_engine import NOTE_REFERENCE

            if NOTE_REFERENCE.search(row.get("prompt") or ""):
                # The engine expands ``@Notes/<id>`` at turn setup, on this
                # worker and as the principal that sent this row (#1364).
                return "a note reference needs turn setup"
        # Never steer external observation into a foreground/broad-permission
        # turn (or vice versa). Admission is part of the execution identity.
        if payload.get("_assistant_proactive") != (self.turn.get("payload") or {}).get("_assistant_proactive"):
            return "_assistant_proactive differs"
        if (row.get("profile_id") or None) != (self.turn.get("profile_id") or None):
            return "profile_id differs"
        live_overrides = self.turn.get("overrides") or {}
        row_overrides = row.get("overrides") or {}
        # A message whose caller keeps the no-project ceiling (the preview
        # cookie, or a caller nobody recorded) never joins a turn running with
        # the owner's no-project tools: it runs as its own turn (#641).
        from app.core.session_modes import CALLER_AUTHENTICATED, turn_caller
        row_caller = turn_caller(row_overrides)
        if (self.caller_gated_lane and row_caller is not None
                and row_caller != CALLER_AUTHENTICATED
                and row_caller != turn_caller(live_overrides)):
            return "caller differs"
        for key in _STEER_BINDING_KEYS:
            if key in _STEER_INHERITED_WHEN_ABSENT and key not in row_overrides:
                if live_overrides.get(key) is None:
                    continue  # Both run with the chat's folders, as query_options reads it.
                # The row runs with the chat's STORED folders, which the owner
                # may have changed since this turn started (the picker saves
                # at once). Join only while the live turn still has that set,
                # so a removed folder is never kept in use by a steer.
                stored = stored_workspace_ids
                if stored is _UNREAD:
                    stored = self._stored_workspace_ids()
                try:
                    from app.core.workspace_folders import normalize_workspace_project_ids

                    live_ids = set(normalize_workspace_project_ids(live_overrides.get(key)))
                except ValueError:
                    return f"{key} differs"
                if stored is None or set(stored) != live_ids:
                    return f"{key} differs"
                continue
            row_value = _binding_value(row_overrides.get(key))
            live_value = _binding_value(live_overrides.get(key))
            if row_value is None and live_value is not None and key in _STEER_STORED_COLUMNS:
                # The row runs on the chat's stored value, which the owner may
                # have changed since this turn started: join only while the
                # live turn still runs on it.
                if stored_binding is _UNREAD:
                    stored_binding = self._stored_binding()
                if stored_binding is None or stored_binding.get(key) != live_value:
                    return f"{key} differs"
                continue
            if row_value != live_value:
                return f"{key} differs"
        return None

    async def _on_steer_delivered(
        self, recorder: TurnRecorder, event: Dict[str, Any]
    ) -> None:
        """Record + retire every queued row fluid just delivered into this turn.

        The receipt means the text is in immutable history at the position the
        stream is at right now, so this is exactly where the user message
        belongs — both in the legacy ``session_messages`` store and as a
        ``message.user`` on the live turn, stamped with the QUEUED row's
        command id so the frontend's pending bubble collapses onto it.

        Record first, absorb second: a crash between fluid's delivery and the
        absorb leaves the row ``queued``, so it re-runs as an ordinary turn —
        a rare, visible duplicate rather than a silently lost message.
        """
        steers = event.get("steers") or []
        absorbed = False
        for steer in steers:
            if not isinstance(steer, dict):
                continue
            row_id = steer.get("id")
            if not row_id and steer.get("from") and steer.get("text"):
                # Peer messages have no queued-user row. Their engine receipt
                # proves delivery; publish that fact for chat/voice observers
                # rather than silently dropping it or asking the user to interrupt.
                await recorder.on_event({
                    "type": "system", "subtype": "agent_message",
                    "data": await self._peer_note_data(str(steer["from"]), str(steer["text"])),
                })
                continue
            if not row_id:
                logger.info(
                    "SessionRuntime: steer delivered for %s with no queue id — "
                    "nothing to record", self.session_id,
                )
                continue
            if row_id in self._task_steers:
                # A terminal task notification, not a user message: no queue row
                # to load, record or retire. The receipt IS the delivery, so
                # this is where the scheduler latches terminal_notified and
                # where the event log learns the task is done — the same
                # ``task.updated`` append the wake turn makes, so the frontend
                # card settles mid-turn instead of running forever.
                delivered = await self._on_task_notification_delivered(
                    recorder, self._task_steers[row_id]
                )
                if not delivered:
                    return
                self._task_steers.pop(row_id, None)
                continue
            try:
                if str(row_id).startswith("client-"):
                    queued_id = next((key for key, value in self._steer_ids.items()
                                      if value == row_id), None)
                    row = (await asyncio.to_thread(turns_db.get_turn, queued_id)
                           if queued_id else await asyncio.to_thread(
                               turns_db.get_turn_by_command, self.session_id, row_id))
                else:
                    row = await asyncio.to_thread(turns_db.get_turn, row_id)
            except Exception:
                logger.warning(
                    "SessionRuntime: could not load steered turn %s", row_id,
                    exc_info=True,
                )
                continue
            if row is None or row.get("session_id") != self.session_id:
                logger.warning(
                    "SessionRuntime: steer receipt names unknown turn %s for "
                    "%s — skipping", row_id, self.session_id,
                )
                continue
            row_id = row["id"]
            if row_id in self._steer_receipts:
                await asyncio.shield(self._steer_receipts[row_id])
                continue
            logger.info(
                "steer delivery session=%s row=%s client_id=%s runtime_turn=%s boundary=%s at=%.6f",
                self.session_id, row_id, row.get("command_id"), self.turn_id,
                steer.get("tool_use_id"), time.time(),
            )
            if row.get("state") != "queued":
                # A receipt for a row that already left the queue. The two
                # states are supposed to be mutually exclusive: cancelling a
                # steer is atomic against its delivery, so a cancelled steer
                # can never reach the model and a delivered one can never be
                # removed (``handle_remove_queued_message`` leaves a delivered
                # row alone precisely so this path can absorb it). Reaching
                # here means that invariant broke somewhere, and the safe side
                # is silence: recording now would put a message the user
                # removed back into the transcript.
                logger.error(
                    "SessionRuntime: steer receipt for turn %s in state %r "
                    "(expected 'queued') on %s — not recording",
                    row_id, row.get("state"), self.session_id,
                )
                continue
            # Its own work, so cancelling this stream cannot leave the message
            # recorded and still waiting.
            write = self._steer_receipts[row_id] = asyncio.ensure_future(
                self._record_delivered_row(recorder, row, steer, bool(event.get("ends_reply"))))
            retired = await asyncio.shield(write)
            if retired is None:
                return
            absorbed = absorbed or retired
        if absorbed:
            # The rows left the queue — clear their pending bubbles everywhere.
            await _broadcast_queue_after_start(self.session_id)

    async def _record_delivered_row(
        self, recorder: TurnRecorder, row: Dict[str, Any], steer: Dict[str, Any],
        ends_reply: bool,
    ) -> Optional[bool]:
        """Record one delivered row as a message of this turn, then take it off the
        queue. True when it was, False when it had left already, None when the
        turn can no longer record."""
        from app.core.time_awareness import owner_message_receipt

        row_id = row["id"]
        talk_control.delivered(self, row_id, row=row)
        # Attachments written into this turn's folder are named by the
        # paths the model was given (``_prepare_steer_uploads``).
        prepared = self._steer_prepared.get(row_id) or {}
        content = prepared.get("prompt") or row.get("prompt") or steer.get("text") or ""
        upload_paths = prepared.get("upload_paths", (row.get("payload") or {}).get("upload_paths"))
        profile_id = row.get("profile_id") or self.turn.get("profile_id")
        # A row whose words are already in the transcript (a voice handoff,
        # whose caption was stored before submit, or a re-queued steer) adds
        # nothing to either store, exactly as its own run would not.
        if not (row.get("payload") or {}).get("user_message_already_recorded"):
            recorded = await recorder.record_steered_user_message(
                content,
                profile_id=profile_id,
                command_id=row.get("command_id"),
                upload_paths=upload_paths or None,
                owner_receipt=owner_message_receipt(row),
                **({"ends_reply": True} if ends_reply else {}),
                **({"queued_turn_id": row_id, "checkpoint_backed": False,
                    "source": "agent_message"}
                   if row.get("source") == "agent_message" else {}),
            )
            if not recorded:
                return None
            # A message queued by an older version answered an approval in
            # words: its outcome follows the message (#484).
            from app.core import owner_confirm

            await owner_confirm.after_owner_message(self.session_id, row.get("payload"))
            await self._persist_user_message(
                content, profile_id=profile_id, source=row.get("source") or "user",
                upload_paths=upload_paths,
            )
        if not await self._absorb_delivered_row(row_id):
            return False
        if prepared.get("written"):
            # The files the model was pointed at are the message's copy
            # now, but a turn that dies before answering re-queues the
            # row, and its own run writes them again: the transferred
            # bytes go only once this turn has settled without that.
            self._steer_release[row_id] = prepared["written"]
        # Remember WHEN this turn swallowed the row, and the row
        # itself: if the turn then dies from an interrupt the user
        # asked for BEFORE this moment, ``_finalize`` puts the
        # message back on the queue rather than leaving it in the
        # transcript with no answer under it.
        if row.get("source") != "agent_message":
            # Peer consumption is delivery, not an obligation to answer.
            # Do not replay it after a later Stop/provider failure.
            self._steer_absorbed[row_id] = (time.perf_counter(), row)
        return True

    async def _on_task_notification_delivered(
        self, recorder: TurnRecorder, entry: Dict[str, Any]
    ) -> bool:
        """Close out one steered ``<task-notification>`` fluid just delivered.

        Three effects, all best-effort and none allowed to disturb the pump:
        the frontend card settles (``task.updated``, the same append the wake
        turn makes for its ``pending_frames``), the ENGINE is told the task is
        terminal, and the scheduler latches ``terminal_notified`` for the tasks
        now provably in front of the model.

        The engine leg is the one a wake turn gets for free. A wake carries its
        frames into ``prepare_background_completions`` at turn start, which is
        what drops their ids from fluid's ``_background_pending``; a steered
        notification has no turn start of its own, so it submits the very same
        frames here (``wake=False`` — the model already has the words). Without
        it fluid kept every mid-turn completion pending and listed it on every
        later ``SessionParked``, long after the task was dead. The app's own
        durable park state is untouched: it is the authority, and it already
        moved on.
        """
        from app.core.turn_scheduler import current_task_frames

        original_frames = entry.get("frames") or []
        frames = current_task_frames(self.session_id, original_frames)
        task_ids = entry.get("task_ids") or []
        if original_frames:
            current_ids = {f.get("task_id") for f in frames}
            task_ids = [tid for tid in task_ids if tid in current_ids]
        if frames:
            try:
                await recorder.record_task_terminal(frames)
                if recorder.recording_failed is True or self._abort_reason == "recording_failed":
                    return False
            except Exception:  # noqa: BLE001 — a card badge never kills a turn
                logger.warning(
                    "SessionRuntime: recording steered terminal task events "
                    "failed for %s (%d frame(s))",
                    self.session_id, len(frames), exc_info=True,
                )
        held = entry.get("held_peer_messages") or ""
        if held:
            await self._note_held_peer_deliveries(recorder, held)
        try:
            from app.core import turn_scheduler

            await turn_scheduler.retire_task_terminals(self.session_id, frames)
            turn_scheduler.on_task_notification_delivered(
                self.session_id, task_ids,
                **({"frames": frames} if original_frames else {}),
            )
        except Exception:  # noqa: BLE001 — bookkeeping never kills a turn
            logger.warning(
                "SessionRuntime: task-notification delivery callback failed "
                "for %s", self.session_id, exc_info=True,
            )
        return True

    async def _peer_note_data(self, sender: str, content: str) -> Dict[str, Any]:
        """An ``agent_message`` note: the sender's session id, plus the name
        this session knows it by (its task description) when there is one."""
        data: Dict[str, Any] = {"sender": sender, "content": content, "delivery": "delivered"}
        try:
            from app.core import agent_messaging

            label = await agent_messaging.sender_label_async(self.session_id, sender)
        except Exception:  # noqa: BLE001 — the label is cosmetic
            label = None
        if label:
            data["sender_label"] = label
        return data

    async def _note_held_peer_deliveries(self, recorder: TurnRecorder, held: str) -> None:
        """Show held peer messages this turn delivered, one attributed item each.

        They reach the model inside a system-reminder that no ``message.user``
        records (a folded prompt, a steered task notification), so without
        this the user never sees them. Same event the live peer receipt
        writes. Best-effort: a missing note never touches the turn.
        """
        try:
            from app.core import turn_scheduler

            for item in turn_scheduler.held_peer_deliveries(held):
                await recorder.on_event({
                    "type": "system", "subtype": "agent_message",
                    "data": await self._peer_note_data(item["sender"], item["content"]),
                })
        except Exception:  # noqa: BLE001
            logger.warning(
                "SessionRuntime: could not note held peer messages for %s",
                self.session_id, exc_info=True,
            )

    async def _strand_task_steers(self) -> None:
        """Hand back every task notification this turn swallowed undelivered.

        fluid drops an unreceipted steer at turn end. A user's message survives
        that — its queue row was never retired, so the settle-drain runs it as a
        turn of its own — but a task notification has no row, so the scheduler
        has to be told to enqueue the ordinary at-rest wake for it instead.
        Never raises: this runs inside ``_finalize``, which must settle.
        """
        pending = self._task_steers
        self._task_steers = {}
        if not pending:
            return
        try:
            from app.core import turn_scheduler
        except Exception:  # noqa: BLE001
            logger.warning(
                "SessionRuntime: cannot reach the scheduler to re-wake %d "
                "stranded task notification(s) on %s",
                len(pending), self.session_id, exc_info=True,
            )
            return
        for entry in pending.values():
            try:
                held = entry.get("held_peer_messages") or ""
                await turn_scheduler.on_task_notification_stranded(
                    self.session_id,
                    entry.get("frames") or [],
                    entry.get("task_ids") or [],
                    **({"held_peer_messages": held} if held else {}),
                )
            except Exception:  # noqa: BLE001
                logger.warning(
                    "SessionRuntime: could not re-wake a stranded task "
                    "notification on %s", self.session_id, exc_info=True,
                )

    async def _absorb_delivered_row(self, row_id: str) -> bool:
        """Retire a delivered steer's queue row, retrying a failing write.

        This absorb is the only thing between a delivered interjection and a
        SECOND delivery: a row left ``queued`` runs again as an ordinary turn and
        the model reads the same sentence twice. The usual cause of a failure
        here is a transient DB error, which clears, so a couple of quick retries
        buy back most of that window.

        Returns True only for the transition that actually absorbed the row. A
        plain ``False`` from the guarded UPDATE means the row already left the
        queue — an answer, not a failure, and not retried. When every attempt
        raises, the row is marked so the re-run it will now cause carries an
        honest note about the duplicate.
        """
        for attempt in range(_ABSORB_ATTEMPTS):
            try:
                return await asyncio.to_thread(turns_db.absorb_queued_turn, row_id)
            except Exception:
                last = attempt + 1 >= _ABSORB_ATTEMPTS
                logger.warning(
                    "SessionRuntime: absorb failed for steered turn %s "
                    "(attempt %d/%d)%s",
                    row_id, attempt + 1, _ABSORB_ATTEMPTS,
                    "" if last else " — retrying",
                    exc_info=last,
                )
                if last:
                    break
                await asyncio.sleep(_ABSORB_BACKOFF * (attempt + 1))
        await self._flag_redelivery(row_id)
        return False

    async def _flag_redelivery(self, row_id: str) -> None:
        """Mark a delivered-but-unabsorbed row as a known duplicate.

        The text is already in the model's context — fluid folded it into a tool
        result — and the row is still queued, so it WILL run again. Nothing can
        take the first delivery back, so the honest thing is to tell the re-run
        what happened; ``_run_pump`` turns this flag into a one-line note in front
        of the prompt it sends. The stored prompt is left exactly as the user
        typed it, so neither the transcript nor the pending bubble changes.

        Best-effort: a turn that is already limping must still settle.
        """
        try:
            row = await asyncio.to_thread(turns_db.get_turn, row_id)
            if row is None or row.get("state") != "queued":
                return
            payload = dict(row.get("payload") or {})
            payload["steer_already_delivered"] = True
            await asyncio.to_thread(
                turns_db.update_queued_turn_prompt,
                row_id, row.get("prompt") or "", payload,
            )
        except Exception:  # noqa: BLE001
            logger.debug(
                "SessionRuntime: could not flag re-delivery on turn %s", row_id,
                exc_info=True,
            )

    async def _persist_user_message(
        self, content: str, *, profile_id: Optional[str] = None,
        source: Optional[str] = None, upload_paths: Optional[List[str]] = None,
    ) -> None:
        """Dual-write one user message to ``session_messages`` + fan it out.

        The same two steps ``handle_query`` runs for an idle send, moved to
        delivery time for a message that waited. Slash commands classify exactly
        as they do there. Best-effort: the event log is the transcript
        authority, so a legacy-store failure must never kill the turn.
        """
        try:
            from app.core.sync_engine import sync_engine
            from app.db import database as database_mod

            role = "user"
            metadata = {"source": source or self.source}
            if upload_paths:
                metadata["upload_paths"] = upload_paths
            if content.strip().startswith("/"):
                parts = content.strip().split(None, 1)
                role = "command"
                metadata.update({
                    "command_name": parts[0],
                    "command_args": parts[1] if len(parts) > 1 else "",
                })
            await asyncio.to_thread(
                database_mod.add_session_message,
                session_id=self.session_id,
                role=role,
                content=content,
                metadata=metadata,
                profile_id=profile_id or self.turn.get("profile_id"),
            )
            await sync_engine.broadcast_message_added(
                session_id=self.session_id,
                message={
                    "role": "user",
                    "content": content,
                    "metadata": metadata,
                    "profile_id": profile_id or self.turn.get("profile_id"),
                },
                source_device_id=None,
            )
        except Exception:  # noqa: BLE001
            logger.warning(
                "SessionRuntime: user-message persist failed for %s "
                "(the turn still runs)", self.session_id, exc_info=True,
            )

    # ------------------------------------------------------------------
    # finalize — always runs; decides completed | aborted | parked
    # ------------------------------------------------------------------

    def _owns_admission(self) -> bool:
        from app.core.provider import session_admission

        lease = self._admission_lease
        return lease is not None and session_admission.is_current(lease)

    def _check_finalization(self) -> None:
        from app.core.provider import session_admission

        lease = self._admission_lease
        if lease is not None and not session_admission.holds_chat(lease):
            raise _FinalizationReplaced

    async def _await_finalization(self, work: Awaitable[Any]) -> Any:
        # Even a failed awaited operation may have outlasted the rewind. Do not
        # continue into session-wide cleanup, reconciliation or park reads.
        try:
            return await work
        finally:
            self._check_finalization()

    async def _finalize(
        self, sid: str, tid: str, *, recorder: Optional[TurnRecorder] = None,
    ) -> "tuple[str, bool]":
        """Only the originating chat generation may finalize session-wide state."""
        try:
            return await self._finalize_replaceable(sid, tid, recorder=recorder)
        finally:
            # After any re-queue of a stranded steer has run.
            await self._release_steered_uploads()

    async def _release_steered_uploads(self) -> None:
        """Drop the transferred bytes of attachments this turn delivered for good."""
        release, self._steer_release = self._steer_release, {}
        for row_id, written in release.items():
            try:
                from app.core.upload_transfer import clear_materialized

                await asyncio.to_thread(clear_materialized, written)
            except Exception:  # noqa: BLE001 - the bytes only linger until purge
                logger.warning("SessionRuntime: could not release steered upload bytes for %s",
                               row_id, exc_info=True)

    async def _finalize_replaceable(
        self, sid: str, tid: str, *, recorder: Optional[TurnRecorder] = None,
    ) -> "tuple[str, bool]":
        try:
            self._check_finalization()
            return await self._finalize_owned(sid, tid, recorder=recorder)
        except _FinalizationReplaced:
            # The rewind may have timed out waiting for us and admitted a new
            # direct-API turn. Only this turn's run-fenced row is ours now.
            self._lease_finalizing = True
            try:
                settled = await asyncio.to_thread(
                    turns_db.settle_turn, tid, "aborted", "session_replaced",
                    run_id=self._run_id,
                )
            except Exception:
                logger.warning("SessionRuntime: replaced turn settlement failed for %s", tid, exc_info=True)
                settled = None
            return "aborted", settled is not None

    async def _finalize_owned(
        self, sid: str, tid: str, *, recorder: Optional[TurnRecorder] = None,
    ) -> "tuple[str, bool]":
        """Settle or park while the originating admission generation is current.

        Returns ``(outcome, settled_here)``. ``settled_here`` is True only when
        THIS call actually performed the DB transition — a racer (interrupt
        escalation, ``reap_expired``) that settled the turn first already fired
        ``on_turn_settled``, so the caller must not fire again.

        The recorder defers ``turn.completed`` until this park gate is known.
        A parked attempt emits only ``turn.parked``; completion is published
        under the current lease after all background work has come to rest.
        Aborts remain recorded by the pump/error/crash paths.
        """
        # A close whose caller was cancelled may still be writing, and how that
        # write ends decides this turn's outcome.
        if recorder is not None:
            await self._await_finalization(recorder.writes_settled())
        # The turn is over, so nothing is steerable into it any more. Anything
        # this runtime submitted but never saw receipted was dropped by the
        # engine at turn end; its row is still ``queued`` and the settle-drain
        # below runs it as an ordinary turn.
        self._steering_closed = True
        self._engine_stopped.set()
        self._steer_attempted.clear()
        self._steer_ids.clear()
        self._steer_prepared.clear()
        # A task notification is the exception: it has no queue row behind it,
        # so an undelivered one has to be handed back to the scheduler or the
        # completion is lost. Before the park gate, so a wake enqueued here is
        # already in the queue when the settle-drain looks.
        await self._await_finalization(self._strand_task_steers())

        # turn_finalize.persist_turn_end_state: durable parked marker, branch
        # resync, summary flush.
        try:
            from app.core.turn_finalize import persist_turn_end_state

            if self._resync_branch:
                await self._await_finalization(persist_turn_end_state(sid, writer=self._admission_lease))
            else:
                await self._await_finalization(persist_turn_end_state(
                    sid, resync_branch=False, writer=self._admission_lease,
                ))
        except _FinalizationReplaced:
            raise
        except Exception:
            logger.debug("SessionRuntime: persist_turn_end_state failed for %s", sid, exc_info=True)

        # Turn-lifetime binding for ProviderAgent workers. This is the ONLY
        # teardown in the runtime and it is deliberately NARROW: it can only see
        # workers that
        # ``provider_agent.dispatch_worker`` itself registered, so ordinary
        # CLI-native background sub-agents are untouched and the park gate below
        # keeps parking them (that parking is a feature, not a bug).
        #
        # Placed HERE, after the durable end-of-turn state is persisted and
        # BEFORE the park-gate read, because every normal, aborted and crashed
        # turn end funnels through this method — and because teardown must be
        # reflected in what the park gate then reads (a worker killed here must
        # not park the turn it just died with). Never raises: a teardown failure
        # must not change how the turn settles.
        try:
            from app.core import provider_agent_supervisor

            await self._await_finalization(provider_agent_supervisor.teardown_workers(sid))
        except _FinalizationReplaced:
            raise
        except Exception:
            logger.warning(
                "SessionRuntime: ProviderAgent worker teardown failed for %s",
                sid, exc_info=True,
            )

        # Engine pending-set hygiene. fluid rebuilds its
        # ``_background_pending`` from the SubagentEvent log alone and lists
        # whatever is left on every ``SessionParked``, so a completion that
        # never reached the engine is listed forever.
        # Reconciling at turn end (cheap: fluid's rehydrate is latched, and
        # nothing is submitted unless the app can prove a pending id is over)
        # means the NEXT park names only work that is genuinely outstanding.
        try:
            from app.core import pending_reconcile

            await self._await_finalization(pending_reconcile.reconcile_engine_pending(sid))
        except _FinalizationReplaced:
            raise
        except Exception:
            logger.debug(
                "SessionRuntime: engine pending reconcile failed for %s", sid,
                exc_info=True,
            )

        # Park gate: active background work OR UNRESOLVED launches.
        # ``_background_launches`` itself stays CUMULATIVE (it is cleared only
        # by ``clear_session``); only the GATE ignores launches whose task
        # already reached a terminal registry status. ORing the raw cumulative
        # set would re-park EVERY subsequent turn forever once a launch was left
        # behind after its task finished (``turn.parked task_ids=[]`` with zero
        # running work). Known benign residual: a launch that never
        # materializes a registry record at all (e.g. an admission refusal)
        # keeps the gate armed; the consequence is a single spurious park that
        # the turn-start self-heal settles, not a permanent stick.
        bg_work: List[Dict[str, Any]] = []
        has_unresolved_launches = False
        try:
            from app.core.task_registry import task_registry

            bg_work = task_registry.get_parking_background_work(sid)
            has_unresolved_launches = task_registry.has_unresolved_background_launches(sid)
        except Exception:
            logger.debug("SessionRuntime: park-gate read failed for %s", sid, exc_info=True)

        # Third arm: the durable mirror. The two arms above read the IN-MEMORY
        # registry, so a sub-agent whose record never landed there — or was
        # cleared out from under a live worker — would end the turn as a bare
        # ``end_turn`` with a worker still running.
        # ``kind == "agent"`` only, deliberately: a Monitor shell can be a
        # ``serves`` process meant to stay up, and parking on one of those
        # would pin the session forever — the same exclusion fluid makes.
        durable_agent_ids: List[str] = []
        if not (bg_work or has_unresolved_launches):
            try:
                from app.core import pending_reconcile

                durable_agent_ids = await self._await_finalization(asyncio.to_thread(
                    pending_reconcile.nonterminal_agent_task_ids, sid
                ))
                if durable_agent_ids:
                    logger.info(
                        "SessionRuntime: parking %s on durable sub-agent work "
                        "the registry did not report: %s", sid, durable_agent_ids,
                    )
            except _FinalizationReplaced:
                raise
            except Exception:
                logger.debug(
                    "SessionRuntime: durable park-gate read failed for %s", sid,
                    exc_info=True,
                )

        task_ids = [w.get("id") for w in bg_work if w.get("id")]
        task_ids.extend(t for t in durable_agent_ids if t not in task_ids)
        # Re-check against durable truth in the same breath as the park: the
        # registry's running view can be a beat behind a completion
        # that has already written its row, and a park naming a task which
        # settled four seconds ago buys a no-op wake turn when its terminal
        # frame finally lands. Only ids with a durable TERMINAL row are
        # dropped — an id with NO row at all is a task too young to have been
        # persisted, not a settled one, so silence never narrows a park.
        if task_ids:
            try:
                from app.core import pending_reconcile

                settled_ids = await self._await_finalization(asyncio.to_thread(
                    pending_reconcile.settled_task_ids, sid, list(task_ids)
                ))
                if settled_ids:
                    task_ids = [t for t in task_ids if t not in settled_ids]
                    logger.info(
                        "SessionRuntime: dropped %d already-settled task id(s) "
                        "from the park for %s: %s",
                        len(settled_ids), sid, sorted(settled_ids),
                    )
            except _FinalizationReplaced:
                raise
            except Exception:
                logger.debug(
                    "SessionRuntime: park settle re-check failed for %s", sid,
                    exc_info=True,
                )

        # Park only on work that is actually outstanding. A gate armed solely
        # by registry records whose durable rows have all settled would park on
        # nothing — the stuck-parked shape the launch-set arm was narrowed to
        # avoid. The unresolved-LAUNCH arm still parks with an empty list on
        # purpose: that is the launched-but-not-yet-registered race.
        # A turn aborted because recording failed never parks: the
        # transcript is holed and the row must settle, not wait on work.
        if (
            (task_ids or has_unresolved_launches)
            and self._abort_reason not in ("recording_failed", "user_stopped")
        ):
            parked = None
            try:
                from app.core.turn_recorder import merge_turn_usage

                usage = merge_turn_usage(
                    (self.turn.get("payload") or {}).get("parked_usage", {}),
                    (self._pending_done or {}).get("metadata") or {},
                )
                # The pump is finished. A parked/terminal row intentionally
                # rejects renewals, including one already in flight.
                self._lease_finalizing = True
                parked = await self._await_finalization(asyncio.to_thread(
                    turns_db.park_turn, tid, task_ids, usage=usage, run_id=self._run_id,
                    error=self._failure_text(),
                ))
            except _FinalizationReplaced:
                raise
            except Exception:
                logger.warning("SessionRuntime: park_turn failed for %s", tid, exc_info=True)
            if parked is not None:
                # A per-task Stop can suppress the only wake while park_turn
                # is off-thread. Its cleanup may have run before this write;
                # re-check AFTER it so we never leave an unwakeable park.
                from app.core.task_registry import task_registry, user_stop_holds

                if (await self._await_finalization(user_stop_holds(sid)) or any(
                    task_registry.is_wake_suppressed(sid, task_id)
                    for task_id in task_ids
                )):
                    from app.core.turn_finalize import settle_stopped_monitor_parks

                    settled_by_stop = await self._await_finalization(settle_stopped_monitor_parks(
                        sid, writer=self._admission_lease,
                    ))
                    if not settled_by_stop:
                        row = await self._await_finalization(asyncio.to_thread(turns_db.get_turn, tid))
                        settled_by_stop = bool(row and row.get("state") == "completed")
                    if settled_by_stop:
                        # Settled, not parked: finish like any other ended
                        # turn — an interrupted or errored one gives back the
                        # steer it swallowed, and the working set is synced.
                        if self._terminal != "done":
                            await self._await_finalization(self._requeue_stranded_steers(sid))
                        await self._await_finalization(self._snapshot_working_set(sid))
                        return "completed", True
                # turn.parked event — only when the park actually happened.
                try:
                    await self._await_finalization(record_parked(sid, task_ids, turn_id=tid, usage=usage))
                except _FinalizationReplaced:
                    raise
                except Exception:
                    logger.debug("SessionRuntime: record_parked failed for %s", sid, exc_info=True)
            if self._terminal != "done":
                # An interrupted or errored turn with background work parks
                # instead of aborting, but it swallowed a steer just the same:
                # put it back so it runs next (a queued turn starts while a
                # prior one is parked) rather than sitting unanswered until
                # the background work finishes.
                await self._await_finalization(self._requeue_stranded_steers(sid))
            return "parked", parked is not None

        # A runner that lost its lease settles the row only while it is still
        # bound to that run. Once another install's sweep requeued it (or a
        # new owner started it), the row is theirs and this settle is a no-op.
        # Stop interpreting heartbeat rejection before the first terminal write
        # (recorder.settle may write it too). DB ownership/fence guards remain
        # authoritative for these writes; this only suppresses teardown of a
        # finished pump and its unrelated background work during slow cleanup.
        self._lease_finalizing = True
        if recorder is not None and self._terminal == "done" and not self._unowned:
            # Resolve older, incompatible parked turns before this completion,
            # so terminal readers still see the current turn last.
            try:
                await self._await_finalization(asyncio.to_thread(turns_db.settle_parked_turns, sid, tid))
            except _FinalizationReplaced:
                raise
            except Exception:
                logger.warning("SessionRuntime: resolved park cleanup failed for %s", sid, exc_info=True)
            await self._await_finalization(recorder.settle("completed", (self.turn.get("payload") or {}).get("parked_usage", {})))
        # Fence settlement even if a finalizing renewal exited quietly and the
        # reap sweep requeued the row before this write reached the database.
        owned_run = self._run_id
        if (self._abort_reason == "recording_failed"
                or self._terminal in ("interrupted", "error") or self._terminal is None):
            stop_reason = (self._abort_reason
                           if self._abort_reason in ("recording_failed", "lease_lost")
                           else self._terminal or self._abort_reason or "crash")
            settled = None
            try:
                # Record the pump's error text on the row (an 'error' terminal
                # carries the provider's own message) — a bare
                # stop_reason='error' with error=NULL would make every abort
                # undiagnosable from the turns table alone.
                settled = await self._await_finalization(asyncio.to_thread(
                    turns_db.settle_turn, tid, "aborted", stop_reason,
                    self._terminal_error, run_id=owned_run,
                ))
            except _FinalizationReplaced:
                raise
            except Exception:
                logger.warning("SessionRuntime: settle_turn(aborted) failed for %s", tid, exc_info=True)
            # A turn that died on a provider error has to leave a DURABLE trace.
            # The error frame reaches the live WebSocket and the ``turns`` row,
            # but neither survives a reload, which would show the user's prompt
            # and then nothing at all. Worker failures already write a system
            # row; turn failures do too.
            if self._terminal == "error":
                await self._await_finalization(persist_turn_error_message(
                    sid, tid, self._terminal_error, source=self.source,
                ))
            # A message this dying turn swallowed on its way out goes back on
            # the queue — BEFORE the scheduler seam fires, so it runs as the
            # very next turn.
            await self._await_finalization(self._requeue_stranded_steers(sid))
            # Working-set snapshot: a turn that ended (even
            # aborted) may leave in-progress edits the next runner needs. NEVER
            # on the parked arm above (the session is still working here).
            await self._await_finalization(self._snapshot_working_set(sid))
            return "aborted", settled is not None

        settled = None
        try:
            settled = await self._await_finalization(asyncio.to_thread(
                turns_db.settle_turn, tid, "completed", error=self._failure_text(), run_id=owned_run,
            ))
        except _FinalizationReplaced:
            raise
        except Exception:
            logger.warning("SessionRuntime: settle_turn(completed) failed for %s", tid, exc_info=True)
        if settled is not None:
            # A wake can start while another Monitor is still running, so the
            # turn-start self-heal must leave its predecessor parked. If that
            # work finishes DURING this wake, the park gate above is now empty:
            # close the resolved predecessors here, not only at the next start.
            try:
                await self._await_finalization(asyncio.to_thread(turns_db.settle_parked_turns, sid, tid))
            except _FinalizationReplaced:
                raise
            except Exception:
                logger.warning(
                    "SessionRuntime: resolved park cleanup failed for %s", sid, exc_info=True,
                )
        await self._await_finalization(self._snapshot_working_set(sid))
        return "completed", settled is not None

    def _failure_text(self) -> Optional[str]:
        """What went wrong, for a row that settles completed or parks instead of aborting."""
        if self._terminal == "error":
            return self._terminal_error or "Turn failed"
        if self._terminal == "done":
            return turns_db.provider_result_error((self._pending_done or {}).get("metadata"))
        return None

    async def _requeue_stranded_steers(self, sid: str) -> None:
        """Put back every steered message this turn swallowed but never answered.

        The race this repairs: the user sends a message mid-turn and hits stop a
        heartbeat later. The steer is already on its way to the engine, so the
        dying turn receipts it, records the ``message.user``, and retires the
        queue row — then aborts without a word in reply. The message ends up in
        the transcript permanently unanswered, which is precisely what the send
        flow promises cannot happen.

        Two ways a turn gets here, and they draw the line differently.

        The user pressed stop: the line is the interrupt REQUEST time
        (``_interrupt_requested_at``, stamped as ``interrupt()`` starts). A row
        absorbed BEFORE it was one the model was genuinely working on when the
        user chose to stop — re-running it would answer a question they
        withdrew. A row absorbed at-or-after it was swallowed by a turn that was
        already dying, and re-runs, unless the Stop named it: that withdrew
        every message waiting at the time, so none of them runs after it.

        The turn died on its own — a provider error, a crash. Nobody withdrew
        anything and there is no request time to compare against, so EVERY
        absorbed-and-unanswered row re-runs. Steering must never be worse than
        queueing: had the message stayed in the queue it would simply have run
        after the abort.

        Both lines are then crossed with one more fact: whether the model
        actually READ the interjection. A steer arrives folded into a tool result,
        so any model output after its absorb stamp means the model was round-
        tripped with the text in context and worked on it. Re-running such a row
        shows the model the same sentence twice — once on a tool result and
        again, minutes later, as a standalone user turn. A row the model
        demonstrably consumed stays consumed.

        The re-run carries ``user_message_already_recorded`` so it adds nothing
        to the transcript: the ``message.user`` is up there already, written by
        the receipt. It goes to the FRONT of the queue (the failover-retry
        placement) so it is the next thing the session does. Order among several
        re-queued rows is preserved by inserting them newest-first.

        Never raises — a turn that is already over must still settle.
        """
        requested = self._interrupt_requested_at
        absorbed = self._steer_absorbed
        self._steer_absorbed = {}
        if not absorbed:
            return
        cutoff = requested if requested is not None else float("-inf")
        answered = self._model_output_at
        stranded = sorted(
            (
                (stamp, row_id, row)
                for row_id, (stamp, row) in absorbed.items()
                if stamp >= cutoff
                and not (answered is not None and answered > stamp)
            ),
            key=lambda item: item[0],
        )
        if stranded:  # another install's Stop is known only by its receipt
            turn = await asyncio.to_thread(turns_db.get_turn, self.turn_id)
            receipt = ((turn or {}).get("payload") or {}).get(turns_db.STOP_RECEIPT_KEY) or {}
            withdrawn = set(receipt.get("queued") or ())
            stranded = [item for item in stranded if item[1] not in withdrawn]
        if not stranded:
            return

        from app.core.time_awareness import owner_message_receipt

        requeued = 0
        # ``at_front`` puts each new row before every queued one, so inserting
        # newest-first leaves the queue in the original order.
        for _stamp, row_id, row in reversed(stranded):
            payload = dict(row.get("payload") or {})
            # The message is already in both stores — the receipt wrote it. The
            # deferred-record marker would make the re-run write it a SECOND
            # time, so it goes and the suppress marker takes its place.
            payload.pop("deferred_user_record", None)
            payload.pop(turns_db.PERSON_INPUT_KEY, None)
            payload["user_message_already_recorded"] = True
            payload["requeued_from_turn_id"] = row_id
            try:
                # The stranded steer's own admission, unchanged.
                entered = await asyncio.to_thread(turns_db.entry_provenance, row)
                fresh = await asyncio.to_thread(
                    turns_db.enqueue_turn,
                    sid,
                    row.get("source") or "user",
                    prompt=row.get("prompt") or "",
                    profile_id=row.get("profile_id"),
                    project_id=row.get("project_id"),
                    worktree_id=row.get("worktree_id"),
                    overrides=row.get("overrides") or None,
                    payload=payload,
                    _owner_receipt=owner_message_receipt(row),
                    person_entered=entered,
                    command_id=row.get("command_id"),
                    instance_id=row.get("instance_id"),
                    at_front=True,
                )
            except Exception:
                logger.warning(
                    "SessionRuntime: could not re-queue stranded steer %s on %s",
                    row_id, sid, exc_info=True,
                )
                continue
            requeued += 1
            # Its own run writes the attachments again, from the same bytes.
            self._steer_release.pop(row_id, None)
            logger.info(
                "SessionRuntime: steer %s was absorbed into %s but the turn "
                "aborted before answering — re-queued as %s",
                row_id, self.turn_id, fresh["id"],
            )
        if requeued:
            # The rows are pending again; every watching device should see that.
            await _broadcast_queue_after_start(sid)

    # ------------------------------------------------------------------
    # interrupt / escalation
    # ------------------------------------------------------------------

    async def interrupt(
        self,
        mode: str = "stop",
        *,
        escalation_timeout: Optional[float] = None,
        source: Optional[str] = None,
    ) -> str:
        """React to this turn having been flipped to ``interrupting`` (the
        ``turns.interrupt_turn`` guarded transition ran at the command layer).

        Emits ``turn.interrupting``, signals the adapter via ``interrupt_session``,
        and waits for the turn to settle. On escalation timeout the
        ``_should_evict_after_escalation`` decision is kept, and the wedged
        pump is CANCELLED in BOTH
        branches, because it holds the reader token and nothing else can read
        until it is gone:

        * evict → evict the client + cancel the pump; ``execute()``'s finalize
          settles ``aborted`` (``stop_reason=interrupt_escalation``) and fires
          ``on_turn_settled`` — exactly once;
        * keep → ``escalate_to_draining`` + cancel the pump; ``execute()`` runs
          the drain reader under its still-live lease, and ``_settle_drained``
          settles + fires.

        Returns the expected resulting turn state
        (``completed|aborted|parked|draining``) — best-effort on the
        escalation paths, where settlement is asynchronous.

        Idempotent per turn: the durable ``interrupting`` flip can be
        observed by BOTH the in-process executor and the cross-runner
        turn_claim observe pass — the second driver must not re-signal the adapter
        or start a second escalation clock. The check-and-set below runs
        synchronously before the first ``await``, so two same-loop callers
        cannot both pass it.

        Once the driven interrupt has returned, a later call may cancel an
        orphaned pump, but only after the durable turn row is terminal. An
        escalation returns before the pump finishes unwinding and booking
        usage; repeated observations must not deliver another cancel then.
        """
        if self._interrupt_driving:
            if self._interrupt_finished:
                row = await asyncio.to_thread(turns_db.get_turn, self.turn_id)
                accepted = int(((row or {}).get("payload") or {}).get("accepted_input_order") or
                               (row or {}).get("insert_order") or 0)
                # A logical turn id can be reused for newer input. Confirm this
                # runtime's admission, not just any terminal row with that id.
                if (row is not None and row["state"] in turns_db.TERMINAL_STATES
                        and 0 < accepted == self.admission_order):
                    await self._end_orphaned_pump("a repeated stop")
                    return row["state"]
            return "interrupting"
        self._interrupt_driving = True
        # Also tells the heartbeat that any later rejection is expected. This
        # must precede the first await: background teardown can settle the turn
        # while it is still closing adapters, workers, or locked worktrees.
        # The moment the kill was asked for. Stamped BEFORE the first await, and
        # read against the stamps ``_on_steer_delivered`` writes: it separates a
        # message the model was already answering (absorbed earlier — the user
        # chose to stop it) from one this turn swallowed on its way out
        # (absorbed at-or-after — never answered, so it must run again).
        self._interrupt_requested_at = time.perf_counter()
        try:
            return await self._drive_interrupt(
                mode, escalation_timeout=escalation_timeout, source=source,
            )
        finally:
            self._interrupt_finished = True
            self._engine_stopped.set()

    async def _end_orphaned_pump(self, why: str, *, grace: float = 0.0) -> None:
        """Cancel this runtime's pump when its turn is already over.

        The turn row is terminal, so whatever settled it (a parent's teardown
        settles a stopped Task child's turn, ``settle_killed_worker``) owns the
        outcome; this runtime only has to stop executing. ``grace`` lets a pump
        that is about to finish do so; ``execute()`` then finalizes through the
        racer-settled path and fires nothing twice.
        """
        pump = self._pump_task
        if pump is None or pump.done() or pump is asyncio.current_task():
            return
        if grace > 0:
            await asyncio.wait({pump}, timeout=grace)
            if pump.done():
                return
        logger.warning(
            "SessionRuntime: %s turn %s already ended (%s) but its pump was still "
            "running; cancelling it", self.session_id, self.turn_id, why,
        )
        self._cancel_pump()

    async def _drive_interrupt(
        self,
        mode: str,
        *,
        escalation_timeout: Optional[float],
        source: Optional[str],
    ) -> str:
        """The body of :meth:`interrupt`, run once per turn."""
        sid = self.session_id
        tid = self.turn_id

        # The WebSocket that wrote the durable interrupt may live on another
        # install, where its in-memory task registry cannot reach this runtime's
        # workers. Honor the shared stop_background bit on the owning runner too.
        # The local WebSocket path also calls this eagerly for latency; stop-all is
        # deliberately idempotent, so the second call sees no active tasks.
        # Who asked for the interrupt, for the computer-use halt below: a direct
        # caller names itself (shutdown, checkout cleanup); otherwise the
        # durable row says (the chat Stop, a usage limit). None stays unknown,
        # never a guessed user Stop.
        recorded_source: Optional[str] = None
        from app.core.query_session_lifecycle import capture_stop_scope, stop_all_background_tasks

        # What runs now is this turn's or older. The read below can outlast the
        # turn, and neither it nor the database may hold up the provider signal.
        # With a newer turn already live, the older work still ends and its own
        # does not. One whose start this cannot place spares everything.
        successor = _live_runtimes.get(sid) if self._replaced_by_newer_runtime() else None
        scope = capture_stop_scope(sid) if successor is None else capture_stop_scope(
            sid, before_turn=int(getattr(successor, "admission_order", 0) or
                                 (getattr(successor, "turn", None) or {}).get("insert_order") or 0),
        )

        async def read_row() -> Optional[Dict[str, Any]]:
            try:
                return await asyncio.to_thread(turns_db.get_turn, tid)
            except Exception:
                logger.warning("SessionRuntime: reading interrupted turn %s failed", tid, exc_info=True)
                return None

        reading = start_detached(read_row())

        async def background_stop() -> None:
            # Cleanup authority survives logical-row absorption and foreign
            # resumption. The owning installation also replays it after restart.
            from app.core import stop_receipts as cleanup
            from app.db import stop_receipts as receipts_db
            pending = await asyncio.to_thread(
                receipts_db.pending, self.turn.get("instance_id"),
                turn_id=tid,
            )
            if pending:
                for receipt in pending:
                    await cleanup.consume(receipt, scope=scope)
                return
            # Same semantics as the WebSocket Stop that set the bit (round 7):
            # end ALL of the session's background work — sub-agents and their
            # descendants, provider-lane workers, Monitor shells including serving
            # tasks and watchers — and quiesce the session so nothing wakes it
            # until the user's next message. Running it HERE as well as on the
            # WebSocket is what makes that latch cross-runner correct: the
            # WebSocket may live on an install whose in-memory registry cannot see
            # this runner's tasks, and this is the runner that actually owns them.
            # Deliberately idempotent: everything comes from the row's receipt.
            # See handle_stop's STOP SEMANTICS note.
            row = await reading
            if not (row and row.get("stop_background")):
                return
            payload = row.get("payload") or {}
            if (payload.get(turns_db.STOP_RECEIPT_KEY) or {}).get("cleanup_receipts"):
                # Already attempted by the independent owner observer. Do not
                # reinterpret this old Stop as authority over today's tasks.
                return
            stop_source = payload.get("interrupt_source", "user_stop")
            # Without a receipt, a Stop this late could not tell the newer
            # turn's input from what it applies to: it ends only named work.
            user_stop = (stop_source in {"user_stop", "user_stopped"}
                         and (successor is None or turns_db.STOP_RECEIPT_KEY in payload))
            results = await stop_all_background_tasks(
                sid, user_stop=user_stop,
                **({"source": stop_source} if not user_stop else {}),
                # Still the live turn: nothing newer exists, so the Stop takes
                # its list at the latch, which also catches what this turn
                # started during the read.
                **({} if _live_runtimes.get(sid) is self else {"scope": scope}),
                **({"receipt": payload[turns_db.STOP_RECEIPT_KEY]}
                   if turns_db.STOP_RECEIPT_KEY in payload else {}),
            )
            # A user Stop warning belongs to the lifecycle/outbox (or owner
            # receipt). Only non-user teardown retains this runtime diagnostic.
            if not user_stop and any(result.get("incomplete") for result in results):
                from app.core.turn_recorder import record_drained_event

                await record_drained_event(sid, {
                    "type": "system", "subtype": "stop_incomplete",
                    "data": {"interrupted_turn_id": tid, "incomplete": True,
                                "content": "Stop could not safely identify all older background work. "
                                           "Some tasks may still be running; stop those tasks individually.",
                                "tasks": [r["task_id"] for r in results
                                          if r.get("incomplete") and r.get("task_id")]},
                })
            logger.info("SessionRuntime: background teardown for %s source=%s", sid, stop_source)

        # Its settlement of waiting messages waits for the signal below in turn.
        await self._run_interrupt_step(
            background_stop(), "background-task stop", unless=self._settling_steers,
        )
        if reading.done() and not reading.cancelled():
            row = reading.result() or {}
            recorded_source = (row.get("payload") or {}).get("interrupt_source")
            if row.get("stop_background"):
                source = recorded_source or "user_stop"

        # Each step below answers to this session as it is when the step runs,
        # and the one above may have used its wait.
        if self._replaced_by_newer_runtime():
            logger.info("SessionRuntime: a newer turn runs on %s; not stopping it", sid)
            return "interrupting"

        # A Stop kills the agent AND its computer-use control together: halt
        # synthetic input for this session and drop its access grants, so
        # nothing the turn was doing can keep driving the screen. The halt
        # records the interrupt's true source, so the model is told the app
        # interrupted it (shutdown, usage limit) and not that the user did.
        # The session's next turn re-arms (see execute). Steering ('send_now')
        # is not a Stop; control continues across the replacement query.
        if mode == "stop":
            try:
                from app.mcp.computer_use import abort, access

                abort.request_stop(sid, reason=abort.interrupt_reason(source or recorded_source))
                access.revoke(sid)
            except Exception:
                logger.warning(
                    "SessionRuntime: computer-use halt failed for %s", sid,
                    exc_info=True,
                )

        await self._run_interrupt_step(record_interrupting(sid, mode), "turn.interrupting event")

        # Stop must also release anything BLOCKED ON THE USER. A pending
        # tool-approval prompt is awaited inside a DETACHED task sitting in
        # ``interaction_wait.await_interaction``; the adapter interrupt below
        # cannot reach it, so without this the session keeps a live waiter (and
        # a prompt on screen) until the 5-minute TTL sweeps it — the turn looks
        # unstoppable. ``cancel_all_requests`` is the ONE correct unblock: it
        # flips each pending row via ``interactions.cancel_interaction`` and
        # then ``notify_changed``-es the session's waiters.
        # Settlement already resolved its captured identities atomically.
        # A session-wide sweep here would deny prompts from a newer turn.
        async def cancel_prompts() -> None:
            row = await reading
            if (((row or {}).get("payload") or {}).get("interrupt_source") != "session_settled"
                    and not self._replaced_by_newer_runtime()):
                from app.core.user_question_handler import user_question_handler

                # Together, not in turn: each reads its rows as it starts, while
                # they can only be this turn's. A sweep can outlive this step's
                # wait, and by then a newer turn may have asked its own.
                await asyncio.gather(
                    permission_handler.cancel_all_requests(sid),
                    # Only a question the turn is held on: a posted one outlives
                    # its turn, and its answer starts the next.
                    user_question_handler.cancel_all(sid, include_nonblocking=False),
                )

        await self._run_interrupt_step(cancel_prompts(), "pending prompt cancellation")

        try:
            from app.core.query_session_lifecycle import interrupt_session

            if self._replaced_by_newer_runtime():
                logger.info("SessionRuntime: a newer turn runs on %s; not signalling it", sid)
                return "interrupting"
            logger.info("SessionRuntime: signalling provider to stop for %s mode=%s", sid, mode)
            await interrupt_session(sid)
        except Exception:
            logger.warning("SessionRuntime: interrupt_session raised for %s", sid, exc_info=True)
        self._engine_stopped.set()

        timeout = escalation_timeout if escalation_timeout is not None else ESCALATION_TIMEOUT_SECONDS
        loop = asyncio.get_event_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            turn = await asyncio.to_thread(turns_db.get_turn, tid)
            if turn is not None and turn["state"] in turns_db.TERMINAL_STATES:
                # execute() finalizes only after its pump returns, so a pump
                # still running here means another path settled the turn (a
                # stopped Task child: its parent's teardown evicted the client
                # and settled the row). Nothing else would ever end that pump,
                # and its execution would count as running work for good.
                await self._end_orphaned_pump(
                    f"settled {turn['state']} elsewhere",
                    grace=ORPHANED_PUMP_GRACE_SECONDS,
                )
                return turn["state"]
            await asyncio.sleep(_SETTLE_POLL_SECONDS)

        # Escalation: the turn did not settle — the runner is wedged. The wedged
        # pump holds the reader token, so it MUST be cancelled or the drain
        # reader deadlocks on the token while the lease heartbeat keeps
        # reap_expired at bay forever. Settlement (and
        # the on_turn_settled fire) stays with execute()'s finalize (evict) or
        # the drain reader (keep) — exactly once.
        if _should_evict_after_escalation(sid):
            self._abort_reason = "interrupt_escalation"
            await _evict_pooled_client(sid)
            self._cancel_pump()
            return "aborted"

        # Keep the healthy client: flip to draining, then let execute() run the
        # drain reader under its still-live lease.
        escalated = await asyncio.to_thread(turns_db.escalate_to_draining, tid)
        if escalated is None:
            # The turn settled (or was never interrupting) while we decided.
            turn = await asyncio.to_thread(turns_db.get_turn, tid)
            return turn["state"] if turn is not None else "aborted"
        self._drain_after_cancel = True
        self._cancel_pump()
        return "draining"

    def _stop_applies(self) -> bool:
        """Whether a Stop reaches this turn.

        Not a person's message sent after it. That lifted the latch only on the
        install it was sent to, and a Stop can latch here after it, so this is
        where the latch learns of it. Judged on the row as claimed: starting can
        absorb it into a parked turn.
        """
        from app.core.task_registry import task_registry

        sid = self.session_id
        if (self._stop_generation is None
                or not task_registry.stop_invalidated(sid, self._stop_generation)):
            return False
        return self._stop_reaches_this_turn()

    def _stop_reaches_this_turn(self) -> bool:
        from app.core.task_registry import task_registry

        sid = self.session_id
        # With no known cutoff, a person's message is not refused: nothing says
        # the Stop applies to it (``note_stop_incomplete``).
        fresh = (bool(((self._claimed_turn or {}).get("payload") or {}).get(turns_db.PERSON_INPUT_KEY))
                 if task_registry.stop_admission_incomplete(sid)
                 else turns_db.outlives_stop(self._claimed_turn, task_registry.stop_input_cutoff(sid)))
        if not fresh:
            return True
        if task_registry.clear_user_stop(sid):
            logger.info("SessionRuntime: turn %s came after the Stop on %s; released the latch",
                        self.turn_id, sid)
        self._stop_generation = task_registry.stop_generation(sid)
        return False

    def _replaced_by_newer_runtime(self) -> bool:
        live = _live_runtimes.get(self.session_id)
        return live is not None and live is not self

    async def _run_interrupt_step(
        self, step: Coroutine[Any, Any, Any], what: str, *, unless: Optional[asyncio.Event] = None,
    ) -> None:
        """Start a step ahead of the provider signal; wait only briefly for it,
        and no longer once ``unless`` says the step itself waits for the signal."""
        async def guarded() -> None:
            try:
                await step
            except Exception:
                logger.warning("SessionRuntime: %s failed for %s", what, self.session_id,
                               exc_info=True)

        held = asyncio.ensure_future((unless or asyncio.Event()).wait())
        await asyncio.wait({start_detached(guarded()), held}, timeout=INTERRUPT_STEP_WAIT_SECONDS,
                           return_when=asyncio.FIRST_COMPLETED)
        held.cancel()

    def _on_recorder_recording_failed(self) -> None:
        """Stop generation without cancelling the task doing recorder cleanup."""
        if self._abort_reason == "recording_failed":
            return
        self._abort_reason = "recording_failed"
        self._drain_after_cancel = False
        task = self._pump_task
        if not self._recorder_closing and task is not asyncio.current_task():
            self._cancel_pump()
        try:
            from app.core.query_session_lifecycle import interrupt_session

            interrupt = asyncio.get_running_loop().create_task(interrupt_session(self.session_id))
            interrupt.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        except Exception:
            logger.debug("SessionRuntime: interrupt after recording failure failed for %s",
                         self.session_id, exc_info=True)

    def _on_recorder_superseded(self) -> None:
        """The run lease moved to another runner mid-turn (fence violation).

        Runs once, synchronously on the loop, from the recorder's first
        rejected append.
        """
        logger.warning(
            "SessionRuntime: run superseded for %s turn %s (fence violation) — "
            "stopping pump",
            self.session_id, self.turn_id,
        )
        self._stop_unowned("fence_superseded")

    def _on_lease_lost(self) -> None:
        """The heartbeat could not keep this turn's run lease.

        Nothing holds the reap sweep off an unleased turn, and another runner
        may claim the session at any moment, so the turn stops rather than
        run on without an owner. The pump's own cancel path books usage once
        as an interrupted turn, and finalize settles the row ``aborted`` with
        ``stop_reason='lease_lost'``.
        """
        logger.warning(
            "SessionRuntime: lease lost for %s turn %s run %s — stopping the turn",
            self.session_id, self.turn_id, self._run_id,
        )
        self._stop_unowned("lease_lost")

    def _stop_unowned(self, reason: str) -> None:
        """Stop a turn this runner no longer owns: cancel the pump through the
        escalation cancel path (finalize then settles ``aborted`` with
        ``reason``) and ask the adapter to interrupt the turn so the pooled client
        stops generating for a run nobody owns."""
        sid = self.session_id
        self._unowned = True
        if self._abort_reason is None:
            self._abort_reason = reason
        try:
            # Nobody owns the run now: stop its desktop input too, saying why.
            from app.mcp.computer_use import abort as cu_abort

            cu_abort.request_stop(sid, reason=cu_abort.interrupt_reason(reason))
        except Exception:
            logger.debug("SessionRuntime: computer-use halt after %s failed for %s",
                         reason, sid, exc_info=True)
        self._cancel_pump()
        try:
            from app.core.query_session_lifecycle import interrupt_session

            loop = asyncio.get_running_loop()
            task = loop.create_task(interrupt_session(sid))
            task.add_done_callback(
                lambda t: t.exception() if not t.cancelled() else None
            )
        except Exception:  # noqa: BLE001 — best-effort
            logger.debug(
                "SessionRuntime: interrupt after %s failed for %s", reason, sid,
                exc_info=True,
            )

    def _cancel_pump(self) -> None:
        """Cancel the in-flight pump task, if any (escalation teardown)."""
        task = self._pump_task
        if task is not None and not task.done():
            task.cancel()

    @staticmethod
    def _maybe_pin_placement(
        session_id: str,
        runner_id: str,
        session_row: Optional[Dict[str, Any]],
    ) -> None:
        """Sticky-pin an "anywhere"/capability-placed session to this runner
        — sync, called via ``to_thread``.

        Pin rules:
          * NULL/blank placement  → leave alone (stays NULL; the resolver's
            ``instance_id`` fallback treats the row's ``instance_id`` as an implicit pin at
            read time, so no explicit pin is invented here).
          * ``runner:<id>`` pin   → leave alone (already pinned; the placement
            gate + resolver ensured it points here or we would not be running).
          * anything else ("anywhere", a capability token, bare constraints)
            → pin to ``runner_id`` via the dual-write helper. Any capability
            ``constraints`` are INTENTIONALLY dropped by the pin: a pin means
            "the CLI conversation state lives here", and pins are re-validated
            by online + capability only at resolve
            time — the constraint set has served its purpose (electing this
            winner) and carrying it forward would add nothing.
        ``session_row`` is the row the placement gate already fetched; when the
        gate failed open (row None) we refetch rather than skip, so a transient
        gate error does not silently strand an "anywhere" session unpinned.
        """
        from app.core import placement as placement_mod
        from app.db import database as database_mod

        row = session_row
        if row is None:
            row = database_mod.get_session(session_id)
            if row is None:
                return
        placement = placement_mod._normalize_placement(row.get("placement"))
        if not placement:
            # NULL placement stays NULL: never invent an explicit pin —
            # the resolver's instance_id fallback covers routing.
            return
        where = (placement.get("where") or "").strip()
        if where.startswith("runner:"):
            return  # already pinned — first claim happened long ago.
        from app.db import sessions as sessions_db

        if sessions_db.pin_session_placement(session_id, runner_id):
            logger.info(
                "SessionRuntime: sticky-pinned session %s to runner %s "
                "(was placement=%r)", session_id, runner_id, where or placement,
            )

    # ------------------------------------------------------------------
    # working-set sync
    # ------------------------------------------------------------------

    async def _snapshot_working_set(self, sid: str) -> None:
        """PUSH hook: snapshot this session's dirty working tree to its scratch
        ref at turn end. Best-effort — a git failure must NEVER fail or delay
        turn finalization beyond this call. Silent no-op when the session has
        no on-disk checkout here or a ``local:`` origin."""
        try:
            from app.core import project_resolver
            from app.core.working_set import snapshot_out
            from app.db import database as database_mod

            row = await asyncio.to_thread(database_mod.get_session, sid)
            if row is None:
                return
            stored = row.get("working_set_ref")
            if stored:
                # Restore leaves an unresolved foreign snapshot recoverable.
                # A turn on this dirty checkout must not replace that same
                # scratch ref with its own changes. Leave both sets intact.
                try:
                    snapshot = json.loads(stored)
                except (ValueError, TypeError):
                    snapshot = None
                if (
                    not isinstance(snapshot, dict)
                    or snapshot.get("runner_id") != settings.effective_instance_id
                ):
                    logger.info(
                        "SessionRuntime: preserving unresolved working-set snapshot for %s; local changes remain on disk",
                        sid,
                    )
                    return
            cwd = await asyncio.to_thread(
                project_resolver.resolve_existing_cwd, row
            )
            if not cwd:
                return
            is_local = self._is_local_origin(row)
            await asyncio.to_thread(
                snapshot_out, sid, Path(cwd),
                settings.effective_instance_id, is_local,
            )
        except Exception:
            logger.warning(
                "SessionRuntime: working-set snapshot failed for %s", sid,
                exc_info=True,
            )

    async def _restore_working_set(self, sid: str) -> None:
        """RESTORE hook: if a prior turn on another runner snapshotted this
        session's working set, apply it onto this runner's clean checkout and
        surface the resulting note as a system event. Best-effort.

        ALWAYS re-fetches the session row fresh (never trusts a row read before
        the run lease was claimed): a stale pre-claim read can MISS a snapshot
        committed between that read and the lease grant, or RE-APPLY an already-
        consumed ref value."""
        try:
            from app.core import project_resolver
            from app.core.working_set import restore_in
            from app.db import database as database_mod

            row = await asyncio.to_thread(database_mod.get_session, sid)
            if row is None:
                return
            stored = row.get("working_set_ref")
            if not stored:
                return
            cwd = await asyncio.to_thread(
                project_resolver.resolve_existing_cwd, row
            )
            if not cwd:
                return
            is_local = self._is_local_origin(row)
            note = await asyncio.to_thread(
                restore_in, sid, Path(cwd),
                settings.effective_instance_id, stored, is_local,
            )
            if note:
                from app.core.turn_recorder import record_drained_event
                from app.db import session_events
                import hashlib

                # An unresolved snapshot is deliberately retried every turn.
                # Keep its first warning in the durable transcript, without
                # appending it again on every retry (or runtime restart). A new
                # snapshot, destination, or recovery outcome merits a new note.
                notice_key = hashlib.sha256(json.dumps(
                    [stored, settings.effective_instance_id,
                     str(Path(cwd).resolve()), note],
                    ensure_ascii=True,
                ).encode()).hexdigest()
                try:
                    previous = await asyncio.to_thread(
                        session_events.get_latest_system_note, sid, "working_set"
                    )
                except Exception:
                    # A failed history lookup must not hide a recovery warning.
                    previous = None
                    logger.warning(
                        "SessionRuntime: working-set notice lookup failed for %s",
                        sid, exc_info=True,
                    )
                if (previous or {}).get("data", {}).get("notice_key") == notice_key:
                    return

                await record_drained_event(sid, {
                    "type": "system",
                    "subtype": "working_set",
                    "data": {"content": note, "notice_key": notice_key},
                })
        except Exception:
            logger.warning(
                "SessionRuntime: working-set restore failed for %s", sid,
                exc_info=True,
            )

    @staticmethod
    def _is_local_origin(session_row: Dict[str, Any]) -> bool:
        """Whether the session's project has a ``local:`` origin (no shared
        remote to sync a working set through). Pure read; False on any error so
        a resolution hiccup never masks a real remote."""
        try:
            from app.core import project_resolver

            project = project_resolver.resolve_project_v2(session_row)
            return bool(
                project
                and str(project.get("origin") or "").startswith("local:")
            )
        except Exception:
            return False

    # ------------------------------------------------------------------
    # plumbing
    # ------------------------------------------------------------------

    async def _renew_loop(self, run_id: str, runner_id: str, fence_token: int) -> None:
        """Heartbeat the run lease every ``RUN_LEASE_RENEW_SECONDS`` until
        cancelled or the lease is lost.

        The lease is lost when a renewal misses its ownership guard (the run
        was reaped or taken over) or when renewals kept failing for a whole
        TTL, which is when the DB lets the lease lapse. Either way the turn
        stops itself (``_on_lease_lost``) instead of running on unowned.
        Finalization keeps renewing (and retrying transient errors) until the
        parked/terminal write lands. Once an interrupt is being driven, teardown
        can also settle/fence the run before finalization starts. In either case
        rejection or an exhausted TTL exits quietly: the turn is already ending,
        and lease-loss handling must not replace its reason or interrupt it again.
        """
        loop = asyncio.get_running_loop()
        renewed_at = loop.time()
        delay = RUN_LEASE_RENEW_SECONDS
        while True:
            await asyncio.sleep(delay)
            attempt_at = loop.time()
            try:
                remaining = RUN_LEASE_TTL_SECONDS - (attempt_at - renewed_at)
                if remaining <= 0:
                    if not (self._lease_finalizing or self._interrupt_driving):
                        self._on_lease_lost()
                    return
                ok = await asyncio.wait_for(
                    run_lease(
                        runs_db.renew_run, run_id, runner_id, fence_token,
                        RUN_LEASE_TTL_SECONDS,
                    ),
                    timeout=remaining,
                )
            except Exception:
                # Retry while finalizing too: pool pressure is what slows the
                # final write, so giving up on the first transient error would
                # let the lease lapse before the parked/terminal write lands.
                remaining = RUN_LEASE_TTL_SECONDS - (loop.time() - renewed_at)
                if remaining > 0:
                    # Retry promptly instead of burning another full heartbeat
                    # interval after each two-second pool admission failure.
                    delay = min(1.0, RUN_LEASE_RENEW_SECONDS, remaining)
                    logger.warning(
                        "SessionRuntime: renew_run raised for run %s", run_id, exc_info=True,
                    )
                    continue
                if self._lease_finalizing or self._interrupt_driving:
                    return
                logger.warning(
                    "SessionRuntime: renew_run kept failing for run %s past the "
                    "%ss lease TTL", run_id, RUN_LEASE_TTL_SECONDS, exc_info=True,
                )
                ok = False
            if ok:
                renewed_at = attempt_at
                delay = RUN_LEASE_RENEW_SECONDS
                continue
            if self._lease_finalizing or self._interrupt_driving:
                return
            logger.warning(
                "SessionRuntime: lease renewal lost for run %s — stopping heartbeat",
                run_id,
            )
            self._on_lease_lost()
            return


# Include turns still acquiring their lease, not just registered live runtimes.
_executions: Dict[asyncio.Task, str] = {}
# The runtime each execution built, so a stuck one can be told apart from a
# running turn by its own turn row.
_execution_runtimes: Dict[asyncio.Task, "SessionRuntime"] = {}
# Executions whose turn is over (its row is terminal) and whose pump was
# cancelled, but whose task has not unwound. No turn runs in them, so they are
# not running work: they must never block a restart or a Git change. Their
# task's own finally still removes them.
_ended_executions: Dict[asyncio.Task, str] = {}
# A turn that ended this long ago with its execution still alive is stuck: a
# healthy execution leaves within moments of settling its turn.
ENDED_EXECUTION_SECONDS = 30.0


def active_executions() -> Dict[asyncio.Task, str]:
    """Snapshot of turn executions owned by this process that still run a turn."""
    return {task: sid for task, sid in _executions.items() if task not in _ended_executions}


def _mark_ended(task: asyncio.Task, session_id: str, why: str) -> None:
    if task.done() or task not in _executions or task in _ended_executions:
        return
    _ended_executions[task] = session_id
    logger.warning(
        "SessionRuntime: execution for %s did not unwind (%s); it no longer counts "
        "as running work", session_id, why,
    )


async def reconcile_executions(
    session_ids: Optional[Set[str]] = None, *, ended_for: float = ENDED_EXECUTION_SECONDS,
) -> List[str]:
    """Stop counting executions whose turn already ended in the database.

    ``_executions`` is this process's record of running turns, but a task can
    outlive its turn: a stopped Task child's turn is settled by its parent's
    teardown while the child's pump waits on a client that was evicted under
    it. The turn row is the truth: terminal for at least ``ended_for`` seconds
    means no turn runs there. Such an execution's pump is cancelled and it is
    marked ended. Returns the session ids reconciled.
    """
    candidates = [
        (task, runtime) for task, runtime in list(_execution_runtimes.items())
        if task in _executions and task not in _ended_executions and not task.done()
        and (session_ids is None or runtime.session_id in session_ids)
    ]
    if not candidates:
        return []
    turn_ids = {runtime.turn_id for _, runtime in candidates}
    rows = await asyncio.to_thread(lambda: {tid: turns_db.get_turn(tid) for tid in turn_ids})
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    reconciled = []
    for task, runtime in candidates:
        row = rows.get(runtime.turn_id) or {}
        if row.get("state") not in turns_db.TERMINAL_STATES:
            continue
        ended_at = turns_db._to_utc(row.get("ended_at"))
        if ended_for and (ended_at is None or (now - ended_at).total_seconds() < ended_for):
            continue
        runtime._cancel_pump()
        _mark_ended(task, runtime.session_id, f"turn {runtime.turn_id} {row['state']}")
        reconciled.append(runtime.session_id)
    return reconciled


async def force_end_executions(session_ids: Set[str], *, grace: float) -> List[str]:
    """End this process's executions for ``session_ids`` that a Stop did not end.

    For an application update only: the process is about to restart. Cancels
    each pump and waits up to ``grace``. Owned turns are durably aborted before
    cancelling execute(); pre-claim executions leave the row untouched. Neither
    counts as local running work afterwards. Allow a final ``grace`` for
    cancellation cleanup; the caller caps the whole force-stop
    phase, and process exit ends any survivors. Returns the forced session ids.
    """
    tasks = {task: sid for task, sid in active_executions().items() if sid in session_ids}
    if not tasks:
        return []
    for task in tasks:
        runtime = _execution_runtimes.get(task)
        if runtime is not None:
            runtime._cancel_pump()
    _, pending = await asyncio.wait(set(tasks), timeout=grace)

    async def abort_before_cancel(task):
        runtime = _execution_runtimes.get(task)
        if runtime is not None:
            # Cancelling execute() can bypass _finalize entirely. Only settle
            # with an owned run: before claim, another worker may have started
            # this same queued turn, and run_id=None would remove the DB guard.
            settled = None
            if runtime._run_id is not None:
                settled = await asyncio.to_thread(
                    turns_db.settle_turn, runtime.turn_id, "aborted", "worker_update",
                    run_id=runtime._run_id,
                )
            # The owned row is terminal (or no longer ours); a pre-claim task
            # owns no row. Slow hooks/cleanup must not block this local update.
            _mark_ended(task, runtime.session_id, "force-stopped for an application update")
            if settled is not None:
                await _fire_on_turn_settled(runtime.session_id, runtime.turn_id, "aborted")
        task.cancel()

    await asyncio.gather(*(abort_before_cancel(task) for task in pending))
    if pending:
        _, pending = await asyncio.wait(pending, timeout=grace)
    for task in pending:
        _mark_ended(task, tasks[task], "force-stopped for an application update")
    return sorted(set(tasks.values()))


async def execute(turn_row: Dict[str, Any], **kwargs: Any) -> Optional[str]:
    """Build and track a runtime through settlement and lease release."""
    from app.core import startup

    if startup.is_shutting_down:
        return None
    from app.core import restart_fence
    if restart_fence.is_closed():
        # Check and registration share one loop step, so an idle restart
        # either sees this execution or this turn stays queued (#1121).
        restart_fence.defer_kick(turn_row["session_id"])
        return None
    task = asyncio.current_task()
    _executions[task] = turn_row["session_id"]
    try:
        runtime = SessionRuntime(turn_row, **kwargs)
        _execution_runtimes[task] = runtime
        return await runtime.execute()
    finally:
        _executions.pop(task, None)
        _execution_runtimes.pop(task, None)
        _ended_executions.pop(task, None)

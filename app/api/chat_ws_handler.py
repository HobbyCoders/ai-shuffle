"""
ChatWebSocketHandler — class-based handler for the primary chat WebSocket.

Extracted from the nested-closure `chat_websocket` function in websocket.py.
All instance state replaces former `nonlocal` variables; nested functions
become methods.  Behaviour is identical to the original implementation.
"""

import asyncio
from contextvars import ContextVar
import functools
import json
import logging
import time
import uuid
import weakref
from typing import Any, Callable, Dict, List, Optional

from fastapi import HTTPException
from fastapi.websockets import WebSocketState
from starlette.websockets import WebSocket, WebSocketDisconnect

from app.core.config import settings
from app.core.message_resolver import message_resolver, resolve_working_dir
from app.core.permission_handler import OWNER_NEEDS_CARD, permission_handler
from app.core.session_modes import chat_mode_read_permitted, composer_owner, normalize_session_mode
from app.core.session_payload import client_view
from app.core.session_title import derive_session_title
from app.core.sync_engine import invalidate_queue_snapshot, queue_snapshot_epoch, sync_engine
# The origin socket reuses sync_engine's bounded-queue writer.
from app.core.sync_engine import ConnectionWriter
from app.core.user_question_handler import user_question_handler
from app.db import database
from app.db.async_database import run_sync
from app.db.sessions import SessionRow
from app.api.worktree_session_meta import enrich_session_worktree_meta
from app.api.ws_utils import WSPayloadEncodeError

logger = logging.getLogger(__name__)

# Task-local so helper refusals cannot borrow another socket or stream's id.
_query_context = ContextVar("chat_query_context", default=None)


def _valid_client_message_id(value: Any) -> bool:
    """Bound loggable client correlation handles; never accept prompt text."""
    return (isinstance(value, str) and value.startswith("client-")
            and len(value) == 39 and all(c in "0123456789abcdef" for c in value[7:]))


# v2 core: the command layer + durable turns table the WS handlers
# delegate to. The v2 turns path is now unconditional (the legacy pipeline and
# its gating flag are gone). Lightweight modules (no import cycle: turn_manager
# imports only app.db.turns).
from app.core import turn_manager  # noqa: E402
from app.db import turns as turns_db  # noqa: E402
from app.core.owner_words import owner_words_payload  # noqa: E402


# ---------------------------------------------------------------------------
# Origin-socket outbound queue
# ---------------------------------------------------------------------------
# The device fan-out in ``sync_engine`` gives every connection a bounded queue
# and a dedicated writer task, so no producer ever awaits a socket. The ORIGIN
# socket — the one this handler owns — goes through the same writer: awaiting
# the wire inline would let a half-open client (locked phone, wifi switch)
# block whoever was producing the frame for up to the send timeout. So
# ``send_json`` is a synchronous enqueue and the single bounded ``send_text`` await lives on the
# writer task, where a dead peer costs exactly one stalled task — its own.
#
# Overflow is two-tier, matching sync_engine's policy:
#
#   1. COALESCABLE frames carry a COMPLETE replacement snapshot, so the newest
#      alone is sufficient. They are collapsed IN PLACE (the queued frame's text
#      is overwritten and keeps its position, so ordering relative to other
#      frame types is preserved and the client never sees a stale snapshot).
#   2. EVERYTHING ELSE is correctness-bearing on this leg — ``done``, ``error``,
#      ``tool_use``/``tool_result`` (they maintain the client's pendingTools
#      set), permission and question frames — and has no safe drop. On overflow
#      the connection is dropped instead: the client reconnects and resyncs from
#      durable state (SSE cursor resume, ``/live``, pending-permission replay),
#      exactly the path an ordinary network drop already takes.
#
# Keep these sets aligned with ``sync_engine._COALESCABLE_*`` — same frame
# families, same reasoning.
_ORIGIN_COALESCABLE_TYPES = frozenset({
    "usage_snapshot",             # whole-state token/cost counters
    "tabs_sync",                  # whole-state open-tab list
    "user_streaming_sessions",    # whole-state streaming-session list
    "session_attention_snapshot", # whole-state pending-prompt map
})
_ORIGIN_COALESCABLE_EVENT_TYPES = frozenset({
    "queue_updated",              # whole-state queue for one session
})


def _origin_coalesce_key(data: Dict[str, Any]) -> Optional[tuple]:
    """Coalescing key for one origin frame, or ``None`` if it must not drop."""
    event_type = data.get("event_type")
    if event_type in _ORIGIN_COALESCABLE_EVENT_TYPES:
        return ("event", event_type, data.get("session_id"))
    mtype = data.get("type")
    if mtype in _ORIGIN_COALESCABLE_TYPES:
        return ("type", mtype)
    if mtype == "session_attention":
        # Whole-state ("N items pending for this session", 0 clears).
        return ("type", mtype, data.get("session_id"))
    return None


def _encode_frame(data: Dict[str, Any]) -> str:
    """Serialize one outbound frame exactly as ``ws_utils.safe_ws_send`` does.

    ``default=str`` so values the stock encoder rejects — most importantly
    ``datetime`` objects that slip through from DB rows — are coerced instead of
    raising mid-send. Serializing HERE (at enqueue time, on the producer's
    thread of control) keeps the "one bad message is not a dead socket"
    contract: the caller learns about an un-encodable payload synchronously
    instead of the writer discovering it with nobody to report to.

    Raises:
        WSPayloadEncodeError: the payload still cannot be encoded (a bug in that
            one message). The caller drops it and keeps the connection.
    """
    try:
        return json.dumps(data, separators=(",", ":"), default=str)
    except (TypeError, ValueError) as e:
        raise WSPayloadEncodeError(str(e)) from e


# Queue sources that render as user-visible queue chips. Internal
# failover/auto_continue/unpark turns never appear in the queue UI.
_V2_QUEUE_SOURCES = ("user", "queue")


def _queue_owner_words(payload: Any) -> Dict[str, str]:
    """The typed part of a message the app wrote, so a client that takes it
    back as a draft does not send all of it as the user's words."""
    if not isinstance(payload, dict):
        return {}
    # A card answer from before its words were kept on the row states none.
    words = payload.get(turns_db.OWNER_WORDS_KEY, "" if "question_request_id" in payload else None)
    return {turns_db.OWNER_WORDS_KEY: words} if isinstance(words, str) else {}


def _queue_upload_paths(payload: Any) -> Dict[str, Any]:
    """A queued send's recorded attachment paths, for its chips (#1313)."""
    paths = payload.get("upload_paths") if isinstance(payload, dict) else None
    if not isinstance(paths, list):
        return {}
    paths = [p for p in paths if isinstance(p, str) and p]
    return {"upload_paths": paths} if paths else {}


def _v2_queue_view(session_id: str) -> List[Dict[str, Any]]:
    """The user-visible queue for a session, re-sourced from the durable
    ``turns`` table (v2 path).

    Only ``source in ('user','queue')`` queued turns render as chips; the server
    sorts with the exact ``pop_ready`` ordering (``get_queued_turns`` already
    orders by ``position, created_at, id``) and emits SEQUENTIAL INTEGER
    positions (the legacy numbering convention) so the float ``turns.position``
    never leaks to the wire. ``id``←turn id (the ``query_queued`` ack carries the
    same turn id, so FE-held ids match for remove), ``content``←prompt,
    ``created_at``←ISO. Valid client command ids are exposed as both
    ``command_id`` and ``client_message_id`` for snapshot reconciliation.
    ``upload_paths`` are the attachments the send recorded, so the bubble can
    show them as chips instead of the ``@path`` mentions in ``content`` (#1313).
    ``recorded`` marks a row whose message is already in the transcript (a
    re-queued steer): its run records none, so a client must not wait for one.
    """
    rows: List[Dict[str, Any]] = []
    pos = 0
    for turn in turns_db.get_queued_turns(session_id):
        if turn.get("source") not in _V2_QUEUE_SOURCES:
            continue
        created = turn.get("created_at")
        if created is not None and hasattr(created, "isoformat"):
            created = created.isoformat()
        payload = turn.get("payload")
        rows.append({
            "id": turn["id"],
            **({"command_id": turn["command_id"], "client_message_id": turn["command_id"]}
               if _valid_client_message_id(turn.get("command_id")) else {}),
            "session_id": session_id,
            "content": turn.get("prompt") or "",
            **_queue_upload_paths(payload),
            **_queue_owner_words(payload),
            **({"recorded": True} if isinstance(payload, dict)
               and payload.get("user_message_already_recorded") else {}),
            "profile_id": turn.get("profile_id"),
            "project_id": turn.get("project_id"),
            "position": pos,
            "created_at": created,
        })
        pos += 1
    from datetime import datetime, timezone

    from app.core import session_handoff

    # Messages held for a queued move (#1819) are sent after the queue.
    for held in session_handoff.held_view(session_id):
        if held.get("source") not in _V2_QUEUE_SOURCES:
            continue
        held_at = held.get("held_at")
        rows.append({
            "id": held.get("id"),
            **({"command_id": held["command_id"], "client_message_id": held["command_id"]}
               if _valid_client_message_id(held.get("command_id")) else {}),
            "session_id": session_id,
            "content": held.get("prompt") or "",
            **_queue_upload_paths(held.get("payload")),
            **_queue_owner_words(held.get("payload")),
            "profile_id": held.get("profile_id"),
            "project_id": held.get("project_id"),
            "position": pos,
            "created_at": (datetime.fromtimestamp(float(held_at), timezone.utc).isoformat()
                           if held_at else None),
        })
        pos += 1
    return rows


def _owner_known_offline(owner: Optional[str], exc: BaseException) -> bool:
    """True when ``control.call`` could not reach ``owner`` on any route ("Couldn't
    reach"), the failure says the worker is off, and sync has had no contact
    with it within its online window either. A worker sync still reaches, an
    auth or TLS refusal, a request that reached it (``MaybeApplied``), and a
    removed, unknown or address-less owner stay warnings."""
    from app.network import control, transport

    return bool(owner and control.peer_seems_off(exc) and owner not in transport.online_devices())


def _v2_peer_queue_view(session_id: str) -> List[Dict[str, Any]]:
    """Peer rows are visible but NEVER part of the user's cancellation/steer queue."""
    from fluid.context.peer import PEER_OPEN_PREFIX, PEER_CLOSE
    rows = []
    for turn in turns_db.get_queued_turns(session_id):
        if turn.get("source") != "agent_message":
            continue
        payload = turn.get("payload") or {}
        if payload.get("agent_message_kind") == "progress":
            # A progress note is taken at the next tool boundary or held for
            # the next wake (#960): never a pending row that may sit there.
            # The transcript shows it where it is delivered.
            continue
        sender_id = payload.get("orchestration_sender")
        content = payload.get("peer_message_content")
        if not isinstance(content, str):
            # Durable rows written before metadata was added still carry the
            # full host-authored envelope. Do not interpret arbitrary fragments.
            prompt = (turn.get("prompt") or "").strip()
            opening, separator, body = prompt.partition("\n")
            content = body[:-len("\n" + PEER_CLOSE)] if (
                separator and opening.startswith(PEER_OPEN_PREFIX + " from=")
                and opening.endswith("not a new message when re-read from history]")
                and body.endswith("\n" + PEER_CLOSE)
            ) else prompt
        created = turn.get("created_at")
        if created is not None and hasattr(created, "isoformat"):
            created = created.isoformat()
        rows.append({
            "id": turn["id"], "content": content,
            "sender_label": payload.get("peer_sender_label") or sender_id or "Agent",
            "sender_session_id": sender_id, "created_at": created,
        })
    return rows


# How long the two-phase ``interrupt_for_query`` waits for the interrupted
# streaming task to drain naturally before force-cancelling it. The frontend's
# interrupt-confirm window must exceed this plus the adapter interrupt timeout
# (see message-sender.ts).
_INTERRUPT_DRAIN_TIMEOUT_SECONDS = 8.0


def register_terminal_notification_callback() -> None:
    """Register the chat layer's guaranteed terminal-notification callback.

    Called ONCE from ``startup.start_services``. From then on, every
    error/killed transition of the parent's OWN background work in
    ``task_registry.complete_task`` fires ``_on_task_terminal`` exactly once
    per task — covering the kill paths that previously surfaced NOTHING to the
    parent (force-eviction reaps, ghost reaps, pool teardown).
    """
    from app.core.task_registry import task_registry

    task_registry.set_terminal_notification_callback(_on_task_terminal)


def _on_task_terminal(session_id: str, task: Dict[str, Any]) -> None:
    """SYNC registry callback: schedule the async terminal-surface work.

    ``complete_task`` is synchronous, so this only schedules; it must never
    raise (the registry also guards, belt-and-braces). No running loop (a
    sync/threaded caller) → nothing to schedule; the durable retention row
    (``_recent_terminal``) still covers /live for the window.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    from app.core import turn_scheduler

    t = loop.create_task(_surface_terminal_notification(session_id, task))
    turn_scheduler.notice_on_its_way(session_id, t)
    t.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)


def _terminal_chip_text(task: Dict[str, Any], wire_status: str) -> str:
    """The line a terminal background-task chip shows in chat. Never empty.

    Order of preference:

    1. the record's own ``summary`` — agent-kind tasks and every attributed kill
       (timeout, server shutdown, user stop) carry one, and it is the best text
       available;
    2. the task's ``title``/``subject``, prefixed with what happened to it — a
       Monitor shell settled by the plain ``complete_task(..., "killed")`` path
       has no summary at all but does have the command it was running, which is
       what the user needs to recognise the row;
    3. a bare statement of the outcome, so the bubble still says something.

    Shell tasks never populate ``summary``, so ``content=summary or ""`` alone
    would persist blank ``role=system`` rows.
    """
    summary = (task.get("summary") or "").strip()
    if summary:
        return summary
    verb = {
        "cancelled": "Stopped",
        "killed": "Stopped",
        "error": "Failed",
        "completed": "Finished",
    }.get(wire_status, wire_status or "Finished")
    kind = task.get("kind") or "agent"
    what = "Background command" if kind == "shell" else "Background task"
    label = (task.get("title") or task.get("subject") or "").strip()
    if label:
        # Long shell command lines are the common case here; the chip is one
        # line and the full text is in the expandable payload beside it.
        if len(label) > 160:
            label = label[:157] + "..."
        return f"{what} {verb.lower()}: {label}"
    return f"{what} {verb.lower()}."


async def _surface_terminal_notification(session_id: str, task: Dict[str, Any]) -> None:
    """Guaranteed terminal surface for an error/killed background task.

    1. LIVE chip: emit the terminal ``task_updated`` system chip via
       ``record_task_settle_frame``, once per task lifetime (the shared
       ``mark_chipped`` latch, so no other settle path duplicates it).
    2. DURABLE row: persist the chip via ``database.add_session_message`` so
       the kill survives a reload (the live buffer may already be reaped — the
       force-eviction case — or be reset by the restart that caused the kill).

    The v2 scheduler (idle_reader -> turn_scheduler.on_task_terminal) is the
    sole unpark producer, so this surface only records; it never spawns.

    Two things the chip says are derived rather than copied straight off the
    record:

    * **Its text.** ``summary`` is populated for agent-kind tasks but not for
      shell ones — a Monitor shell settles through ``complete_task(...,
      "killed")`` with no summary at all — so ``content=summary or ""`` wrote a
      BLANK system bubble into the transcript while the model's own steer for
      the same event carried the full text.
      :func:`_terminal_chip_text` fills the gap from what the record does have.
    * **Its status.** ``killed`` is the registry vocabulary and stays on the row
      (``/live``, ``TaskGet``, retention all keep reading it), but a DELIBERATE
      stop is chipped ``cancelled`` (``task_registry.chip_status``) so an agent
      stopping its own healthy dev server, or the user pressing Stop, does not
      render as a red failure in chat. ``cancelled`` folds back to ``killed`` in
      the frontend's task reducer, so cards still settle and the strip still
      clears.
    """
    from app.core.task_registry import task_registry, chip_status

    task_id = task.get("id")
    status = task.get("status") or "killed"
    reason = task.get("reason")
    wire_status = chip_status(status, reason)
    summary = _terminal_chip_text(task, wire_status)
    data: Dict[str, Any] = {
        "task_id": task_id,
        "status": wire_status,
        "summary": summary,
        # SystemMessage.svelte's task_updated branch prefers patch.status.
        "patch": {"status": wire_status},
    }
    if reason:
        data["reason"] = reason
    # The card join key: the frontend settles a
    # subagent card only when the terminal chip carries the launch tool_use_id
    # (the card's toolId). This SAME data dict feeds both the live chip
    # (record_drained_event) and the durable row, so both carry it.
    tool_use_id = task.get("toolUseId")
    if tool_use_id:
        data["tool_use_id"] = tool_use_id

    # 1) LIVE chip (once per task lifetime — latch shared with the other settle paths).
    # V2: append the chip to the session event log so the SSE feed renders it.
    if task_registry.mark_chipped(session_id, task_id, "terminal"):
        task_registry.mark_chipped(session_id, task_id, "start")
        try:
            from app.core.turn_recorder import record_task_settle_frame

            await record_task_settle_frame(
                session_id, task_id, wire_status, summary,
                reason=reason, tool_use_id=tool_use_id,
            )
        except Exception:
            logger.debug(
                "terminal-surface live chip failed for %s/%s",
                session_id, task_id, exc_info=True,
            )

    # 2) DURABLE row — survives reload / restart.
    try:
        await run_sync(
            database.add_session_message,
            session_id=session_id,
            role="system",
            content=summary,
            metadata={"subtype": "task_updated", "system_data": data},
        )
    except Exception:
        logger.debug(
            "terminal-surface durable row failed for %s/%s",
            session_id, task_id, exc_info=True,
        )

    # The park watchdog delivers its own stand-in frame, then rearms the wake for
    # the task's genuine report. A second copy from here would spend that wake.
    from app.core.startup_reconcile import PARK_WATCHDOG_REASON

    if reason == PARK_WATCHDOG_REASON:
        return

    # A reap may have no reader left to report its terminal. Use the same
    # idempotent scheduler seam as the reader; explicit Stop stays suppressed.
    from app.core import turn_scheduler

    await turn_scheduler.on_task_terminal(session_id, {
        "task_id": task_id,
        "status": status,
        "summary": summary,
        "reason": reason,
        "kind": task.get("kind"),
        "tool_use_id": tool_use_id,
        "report_path": task.get("reportPath"),
        "report_chars": task.get("reportChars"),
    })


# A frame that is not a JSON object is answered with an ``error`` frame and the
# socket stays open. Past this many on one connection the client is not
# speaking the protocol, and the socket is closed with 1007 (invalid payload).
MAX_MALFORMED_FRAMES = 10
MALFORMED_FRAME_CLOSE_CODE = 1007
# An API key disabled, deleted or rotated, or a paired device unpaired (or its
# session token replaced), while its socket is open.
REVOKED_PRINCIPAL_CLOSE_CODE = 4001
# An API-user or paired-device socket re-validates its principal this often even
# when the client sends nothing (no pong, idle tab), and at once when the key's
# admin routes or the device's unpair routes signal it.
PRINCIPAL_RECHECK_SECONDS = 30.0
RATE_LIMITED_MESSAGE = "Rate limited: too many messages. Please slow down."
# The refusal for a session an API key may not act on, known or not.
SESSION_ACCESS_DENIED = "Access denied to this session"


class WebSocketRateLimiter:
    """Sliding-window rate limiter for WebSocket messages per connection.

    Uses a simple timestamp list to enforce a maximum number of messages
    within a rolling time window.  One instance should be created per
    WebSocket connection (not shared globally).
    """

    def __init__(self, max_messages: int = 30, window_seconds: float = 10.0):
        self._timestamps: list[float] = []
        self._max_messages = max_messages
        self._window_seconds = window_seconds

    def check(self) -> bool:
        """Return ``True`` if the message is allowed, ``False`` if rate-limited."""
        now = time.monotonic()
        # Prune timestamps outside the current window
        cutoff = now - self._window_seconds
        self._timestamps = [t for t in self._timestamps if t > cutoff]
        if len(self._timestamps) >= self._max_messages:
            return False
        self._timestamps.append(now)
        return True


# Open API-user and paired-device sockets by ``ws_key_watch.watch_key`` (the
# api_user_id, or ``"paired:<client id>"``), so the key's disable/rotate/delete
# routes and the device's unpair routes can make them re-check at once. Weak: a
# handler that never ran, or one whose teardown was skipped, is not kept alive
# by the registry.
_api_user_sockets: Dict[str, "weakref.WeakSet[ChatWebSocketHandler]"] = {}


def recheck_api_user_sockets(api_user_id: str) -> int:
    """Make every open chat socket of ``api_user_id`` re-validate its key now.

    Called after the key is disabled, rotated or deleted. The sockets decide for
    themselves (a PATCH that leaves the key live closes nothing). Safe from any
    thread; returns how many sockets were signalled.
    """
    handlers = list(_api_user_sockets.get(api_user_id, ()))
    for handler in handlers:
        handler._request_principal_recheck()
    return len(handlers)


def recheck_paired_client_sockets(client_id: str) -> int:
    """Make every open chat socket of paired device ``client_id`` re-validate now.

    Called after the device is unpaired; a revoked device's sockets close with 4001.
    """
    from app.api.ws_key_watch import PAIRED_WATCH_PREFIX
    return recheck_api_user_sockets(PAIRED_WATCH_PREFIX + client_id)


class _Revoked:
    """Sentinel from ``_receive_frame``: the watchdog found the key revoked."""


async def read_queue_snapshot(session_id: str) -> Dict[str, Any]:
    """The chat's waiting messages as the worker that runs it holds them."""
    from app.network import control

    # A mirror has no executable turns. Read through the same authenticated
    # owner relay as remote sends, never mistake our empty table for its queue.
    owner = None
    try:
        row = await run_sync(database.get_session, session_id)
        if row is None:
            raise LookupError("Unknown session")
        owner = control.owner_of(row)
        if owner:
            snapshot = await control.call(owner, "queue-view", {"session_id": session_id})
            if (snapshot.get("queue_status") != "available"
                    or not isinstance(snapshot.get("queued_messages"), list)
                    or not isinstance(snapshot.get("pending_peer_messages"), list)):
                raise ValueError("Owner did not return a queue snapshot")
        else:
            snapshot = {
                "queued_messages": await run_sync(_v2_queue_view, session_id),
                "pending_peer_messages": await run_sync(_v2_peer_queue_view, session_id),
                "queue_status": "available",
            }
        current = await run_sync(database.get_session, session_id)
        if current is None or control.owner_of(current) != owner:
            raise ValueError("Queue owner changed during watch")
    except Exception as exc:
        logger.log(
            logging.INFO if _owner_known_offline(owner, exc) else logging.WARNING,
            "[Queue] Failed to load queued messages for %s on watch: %s",
            session_id, exc, extra={"session_id": session_id},
        )
        # Deliberately OMIT both arrays: unavailable is not an authoritative
        # empty snapshot. Clients retain cached chips and can re-watch to retry.
        snapshot = {"queue_status": "unavailable"}
    snapshot["queue_owner_device_id"] = owner
    return snapshot


class ChatWebSocketHandler:
    """Handles a single WebSocket chat connection lifecycle."""

    def __init__(
        self,
        websocket: WebSocket,
        device_id: str,
        user_id: str,
        api_user_id: Optional[str],
        trusted_principal: Optional[dict] = None,
    ) -> None:
        self.websocket = websocket
        self.device_id = device_id
        self.user_id = user_id
        self.api_user_id = api_user_id
        self.trusted_principal = trusted_principal

        # Mutable connection state (formerly nonlocal variables)
        self.current_session_id: Optional[str] = None
        self.connection_healthy: bool = True
        self._queue_watch_generation: int = 0
        self._queue_watch_task: Optional[asyncio.Task[None]] = None

        # (interrupt_pending_sessions and stopped_sessions are now module-level
        # sets so the flag is visible across handler instances / devices.)

        # Per-connection rate limiter for inbound messages
        self.rate_limiter = WebSocketRateLimiter(
            max_messages=settings.ws_rate_limit_messages,
            window_seconds=settings.ws_rate_limit_window_seconds,
        )

        # Outbound queue + writer task for THIS socket. Created lazily on
        # the first send so a handler built outside a running loop costs
        # nothing.
        # ``send_json`` is a synchronous enqueue, so sends from ping_loop, the
        # turn pump and the message handler are ordered by call order alone —
        # no send lock is needed (or possible to race), and no producer ever
        # awaits the wire.
        self._writer: Optional[ConnectionWriter] = None

        # Monotonically increasing sequence number for every outbound message.
        # Frontend can track gaps to measure how often WebSocket delivery fails
        # (polling recovers the data, but this gives us observability).
        self._ws_seq: int = 0
        self._ws_drops: int = 0

        # Frames on this connection that were not a JSON object; bounded by
        # MAX_MALFORMED_FRAMES. ``_close_code`` is set when ``run`` ends the
        # connection itself and closes the socket with that code on the way out.
        self._malformed_frames: int = 0
        self._close_code: Optional[int] = None
        self._close_reason: str = ""

        # API-user and paired-device sockets only: a watchdog re-validates the
        # principal every PRINCIPAL_RECHECK_SECONDS and on ``_recheck`` (set by
        # the key's admin routes or the device's unpair routes), and sets
        # ``_revoked`` so ``run`` stops waiting for a frame that an idle client
        # may never send.
        self._recheck: Optional[asyncio.Event] = None
        self._revoked: Optional[asyncio.Event] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        from app.api.ws_key_watch import watch_key
        self._watch_key: Optional[str] = watch_key(trusted_principal)
        if self._watch_key is not None and (
                trusted_principal.get("kind") != "api_user" or api_user_id):
            self._recheck = asyncio.Event()
            self._revoked = asyncio.Event()
            _api_user_sockets.setdefault(self._watch_key, weakref.WeakSet()).add(self)

        # Message-type dispatch table
        self._handlers: Dict[str, Callable[[dict], Any]] = {
            "query": self.handle_query,
            "stop": self.handle_stop,
            "interrupt_for_query": self.handle_interrupt_for_query,
            "load_session": self.handle_load_session,
            "watch_session": self.handle_watch_session,
            "close_session": self.handle_close_session,
            "permission_response": self.handle_permission_response,
            "get_pending_permissions": self.handle_get_pending_permissions,
            "requeue_deferred_permissions": self.handle_requeue_deferred_permissions,
            "user_question_response": self.handle_user_question_response,
            "get_pending_questions": self.handle_get_pending_questions,
            "tabs_update": self.handle_tabs_update,
            "pong": self._handle_pong,
            "queue_message": self.handle_queue_message,
            "remove_queued_message": self.handle_remove_queued_message,
            "clear_queued_messages": self.handle_clear_queued_messages,
        }

    # ------------------------------------------------------------------
    # send_json — non-blocking enqueue onto this socket's writer
    # ------------------------------------------------------------------

    def _ensure_writer(self) -> ConnectionWriter:
        """This socket's writer, created on first use (``send_json`` starts it).

        Lazy so a handler constructed outside a running loop never leaves a task
        behind, and so ``run``'s teardown has nothing to close when nothing was
        ever sent.
        """
        if self._writer is None:
            writer = ConnectionWriter(
                self.websocket, label=f"chat device={self.device_id}"
            )
            writer.set_on_dead(self._on_writer_dead)
            self._writer = writer
        return self._writer

    async def _on_writer_dead(self) -> None:
        """Reap hook fired when the writer declares this socket finished — its
        own bounded send failed/timed out, or its queue overflowed. The socket
        close is already in flight inside the writer; all that is left here is
        to poison the connection so every later send fast-fails and the receive
        loop's idle branch exits instead of parking on a zombie."""
        self.connection_healthy = False

    async def send_json(self, data: dict) -> bool:
        """Queue one JSON frame for this connection. NEVER awaits the socket.

        Despite being a coroutine (every call site awaits it), this performs no
        awaits at all: the frame is serialized and appended to this
        connection's bounded queue, and the single bounded ``send_text`` await
        happens later on the writer task. That is what keeps one half-open
        client from stalling the turn pump, the recorder, or any other producer
        — a dead peer costs exactly one stalled task, its own.

        Returns True when the frame was ACCEPTED. False means one of:

        * the payload could not be encoded — that ONE message is dropped and
          the connection stays healthy (a bug in the message, not a dead
          socket);
        * the connection is finished (already poisoned, closed, or its queue
          overflowed with correctness-bearing frames). Callers that check the
          return value should abort the operation, exactly as before.

        A True is therefore "durably queued in order", not "on the wire" — the
        same contract the device fan-out adopted. Ordering on this socket is
        strict call order, since nothing here yields.

        Every frame gets a monotonic ``_seq`` so the frontend can detect
        delivery gaps (diagnostics only — polling and the event feed handle
        recovery). A coalesced frame carries the NEWER ``_seq`` in the older
        frame's queue position, so a supersede shows up there as one skipped
        number, which is exactly what it is.
        """
        query = _query_context.get()
        if (query and query["sender"] is self and not query["closed"]
                and data.get("type") in {"error", "runner_unreachable"}):
            data = {**data, "client_message_id": query["command_id"],
                    "session_id": data.get("session_id") or query["session_id"],
                    # Said only when sure: the sender may then reuse the picks of
                    # the chat it asked for (``CreateChatRoute`` says it over HTTP).
                    **({"not_created": True} if query["not_created"] else {})}
        # Fast path: skip everything if already known dead.
        if not self.connection_healthy:
            return False

        if self.websocket.client_state != WebSocketState.CONNECTED:
            self.connection_healthy = False
            logger.debug(f"WebSocket disconnected, cannot send message type: {data.get('type')}")
            return False

        writer = self._ensure_writer()
        if not writer.alive:
            self.connection_healthy = False
            return False

        self._ws_seq += 1
        data["_seq"] = self._ws_seq
        try:
            text = _encode_frame(data)
        except WSPayloadEncodeError as e:
            # Non-serializable payload (e.g. a raw datetime from a DB row) — a
            # bug in this one message, not a dead socket. Drop it but keep the
            # connection healthy so a later queue drain can still send.
            self._ws_drops += 1
            msg_type = data.get("type") or data.get("event_type", "unknown")
            logger.warning(
                f"Dropping non-serializable WebSocket message "
                f"[type={msg_type}, device={self.device_id}]: {e}"
            )
            return False

        writer.start()
        if not writer.enqueue(text, _origin_coalesce_key(data)):
            # The writer refused the frame, which always means the connection is
            # finished: either it had already died (its bounded send failed —
            # the socket close is in flight inside the writer), or this frame
            # overflowed a queue of frames that cannot be dropped safely, so the
            # connection is being dropped instead. Either way the client
            # reconnects and resyncs from durable state.
            self._ws_drops += 1
            self.connection_healthy = False
            msg_type = data.get("type") or data.get("event_type", "unknown")
            logger.warning(
                f"WebSocket frame not accepted [seq={self._ws_seq}, type={msg_type}, "
                f"device={self.device_id}, reason={writer.death_reason}, "
                f"total_drops={self._ws_drops}]"
            )
            return False
        return True

    # ------------------------------------------------------------------
    # run — main connection loop
    # ------------------------------------------------------------------

    async def run(self) -> None:
        """Main connection loop — replaces the body of chat_websocket."""
        from app.api.websocket import ping_loop

        self._loop = asyncio.get_running_loop()
        # Register user device for tab sync
        await sync_engine.register_user_device(self.user_id, self.device_id, self.websocket)

        # Always send streaming sessions snapshot on connect so the client can
        # reconcile stale entries from before a disconnect.  Previously this was
        # only sent when there *were* streaming sessions, which meant stale
        # entries from a missed `done` event would persist indefinitely.
        # Use the same durable live-run OR live-turn truth as busy guards,
        # including a draining turn whose run lease has already been released.
        from app.core import streaming_status
        user_streaming = await asyncio.to_thread(
            streaming_status.get_user_streaming_sessions, self.user_id
        )
        await self.send_json({
            "type": "user_streaming_sessions",
            "sessions": user_streaming or [],
            "session_ids": [s["session_id"] for s in user_streaming] if user_streaming else [],
        })
        # Same reasoning for the Needs permission / Has question label: the
        # client's map is only fed by live frames, so a page load or reconnect
        # would miss prompts still pending. The client REPLACES its map with
        # this durable list.
        from app.core.user_question_handler import get_user_attention_snapshot
        attention = await asyncio.to_thread(get_user_attention_snapshot, self.user_id)
        await self.send_json({
            "type": "session_attention_snapshot",
            "sessions": attention or [],
        })

        try:
            # Start ping task
            ping_task = asyncio.create_task(ping_loop(self.websocket, send_fn=self.send_json))
            watchdog_task = (asyncio.create_task(self._principal_watchdog())
                             if self._revoked is not None else None)

            try:
                while True:
                    try:
                        try:
                            data = await self._receive_frame(timeout=60.0)
                        except (ValueError, KeyError, TypeError):
                            # The frame was consumed but is not JSON text: bad
                            # JSON or UTF-8 (ValueError), or a binary frame.
                            data = None
                        if data is _Revoked:
                            break
                        if not isinstance(data, dict):
                            if not await self._refuse_malformed_frame():
                                break
                            continue

                        msg_type = data.get("type")
                        data["_received_at"] = time.time()  # Ours, never the client's.

                        # Every frame (including the 30 s pong) re-checks an
                        # API key: disabling, deleting or rotating it ends
                        # this socket before the frame is acted on.
                        if not await self._principal_still_valid():
                            break

                        # Rate-limit user-initiated messages (skip keepalive pongs)
                        if msg_type != "pong" and not self.rate_limiter.check():
                            logger.warning(
                                f"WebSocket rate limited: device={self.device_id}, "
                                f"msg_type={msg_type}"
                            )
                            await self.send_json({
                                "type": "error",
                                "message": RATE_LIMITED_MESSAGE,
                                **({"client_message_id": data["client_message_id"],
                                    "session_id": data.get("session_id")}
                                   if msg_type in {"query", "queue_message"}
                                   and _valid_client_message_id(data.get("client_message_id")) else {}),
                            })
                            continue

                        handler = (
                            self._handlers.get(msg_type)
                            if isinstance(msg_type, str) else None
                        )
                        if handler is not None:
                            await handler(data)
                        else:
                            await self.send_json({
                                "type": "error",
                                "message": (
                                    f"Unknown message type: {msg_type}"
                                    if isinstance(msg_type, str) and msg_type
                                    else "Missing message type"
                                ),
                            })

                    except asyncio.TimeoutError:
                        if self.websocket.client_state != WebSocketState.CONNECTED:
                            break
                        # A half-open socket stays CONNECTED forever in
                        # starlette's view; a send timeout is what actually
                        # detects the death. Exit so the finally-cleanup
                        # deregisters this device instead of idling as a zombie.
                        if not self.connection_healthy:
                            break
                        continue

            finally:
                for task in (ping_task, watchdog_task):
                    if task is None:
                        continue
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass

                # Unregister user device from tab sync
                await sync_engine.unregister_user_device(self.user_id, self.device_id, self.websocket)

                # Unregister device from sync engine, but only if still using this websocket
                # This prevents race conditions where a new connection was established
                # before this cleanup runs (e.g., page reload during streaming)
                if self.current_session_id:
                    await sync_engine.unregister_device(self.device_id, self.current_session_id, self.websocket)
                    logger.debug(f"Cleanup: unregister device {self.device_id} from session {self.current_session_id}")

                    remaining_devices = sync_engine.get_device_count(self.current_session_id)

                    if remaining_devices == 0:
                        # Nothing to tear down here (V2: busy truth lives in the
                        # runs table; sessions age out via pool eviction).
                        logger.debug(f"Last device disconnected from session {self.current_session_id}")
                    else:
                        logger.debug(f"Session {self.current_session_id} still has {remaining_devices} device(s) connected")

        except WebSocketDisconnect as exc:
            # Keep the close code in normal desktop/worker logs so a dropped
            # control socket can be diagnosed while the SSE feed keeps working.
            logger.info("Chat WebSocket disconnected (code=%s)", exc.code)

        except RuntimeError as e:
            # Handle "WebSocket is not connected" error that happens when we try to
            # receive after the connection was closed (e.g., after processing close_session)
            if "not connected" in str(e).lower():
                logger.debug("Chat WebSocket disconnected (connection closed)")
            else:
                logger.error(f"Chat WebSocket runtime error: {e}")

        except Exception as e:
            logger.error(f"Chat WebSocket error: {e}")

        finally:
            await self._cancel_queue_watch()
            # A writer task must never outlive its connection. ``aclose``
            # cancels AND awaits it, so nothing is left pending on a socket that
            # is going away. Frames still queued at this point are dropped —
            # the peer is gone, and a reconnecting client resyncs from durable
            # state (SSE cursor resume, /live, pending-permission replay).
            # The connection is poisoned first so a late send from the still
            # running query task fast-fails instead of resurrecting a writer.
            self.connection_healthy = False
            if self._revoked is not None:
                sockets = _api_user_sockets.get(self._watch_key)
                if sockets is not None:
                    sockets.discard(self)
                    if not sockets:
                        _api_user_sockets.pop(self._watch_key, None)
            writer = self._writer
            if writer is not None:
                await writer.aclose()
            if self._close_code is not None:
                try:
                    await asyncio.wait_for(
                        self.websocket.close(code=self._close_code, reason=self._close_reason),
                        timeout=2.5,
                    )
                except Exception:  # the peer may already be gone
                    logger.debug("Chat WebSocket close failed", exc_info=True)

    async def _principal_still_valid(self) -> bool:
        """Per inbound frame: re-validate an API-user principal; False (and a 4001 close) once revoked.

        Authentication runs at connect only, so without this a key disabled or
        rotated after connecting keeps its socket. A paired device is
        re-validated by the watchdog (its live checks may ask the account hub,
        too slow for every frame) and where it binds a session.
        """
        principal = self.trusted_principal
        if not isinstance(principal, dict) or principal.get("kind") != "api_user":
            return True
        return await self._revalidate_principal()

    async def _revalidate_principal(self) -> bool:
        """Re-validate a watched principal; False (and a 4001 close) once it is revoked.

        A hub outage raises (the watchdog retries); only a refusal closes.
        """
        principal = self.trusted_principal
        if self._watch_key is None or not isinstance(principal, dict):
            return True
        from app.core.mobile_tool_identity import revalidate
        try:
            await run_sync(revalidate, principal)
        except PermissionError as exc:
            logger.info("Closing chat WebSocket of %s: %s", self._watch_key, exc)
            self._close_code = REVOKED_PRINCIPAL_CLOSE_CODE
            self._close_reason = str(exc)[:120]
            return False
        return True

    def _request_principal_recheck(self) -> None:
        """Wake the watchdog now (thread-safe: routes may call from a worker thread)."""
        if self._recheck is None:
            return
        loop = self._loop
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if loop is None or loop is running:
            self._recheck.set()
        elif not loop.is_closed():
            loop.call_soon_threadsafe(self._recheck.set)

    async def _principal_watchdog(self) -> None:
        """Re-validate the principal without waiting for a client frame; set ``_revoked`` once it fails."""
        assert self._recheck is not None and self._revoked is not None
        while True:
            try:
                await asyncio.wait_for(self._recheck.wait(), timeout=PRINCIPAL_RECHECK_SECONDS)
            except asyncio.TimeoutError:
                pass
            self._recheck.clear()
            try:
                valid = await self._revalidate_principal()
            except Exception:  # noqa: BLE001 — a DB or hub hiccup must not end a live socket
                logger.warning("Socket principal re-check failed; retrying", exc_info=True)
                continue
            if not valid:
                self._revoked.set()
                return

    async def _receive_frame(self, timeout: float) -> Any:
        """The next inbound JSON frame, or ``_Revoked`` once the watchdog revokes the key.

        Raises ``asyncio.TimeoutError`` after ``timeout`` seconds without a
        frame, like ``wait_for`` on the receive alone.
        """
        if self._revoked is None:
            return await asyncio.wait_for(self.websocket.receive_json(), timeout=timeout)
        if self._revoked.is_set():
            return _Revoked
        receive = asyncio.ensure_future(self.websocket.receive_json())
        revoked = asyncio.ensure_future(self._revoked.wait())
        try:
            done, _pending = await asyncio.wait(
                {receive, revoked}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (revoked, receive):
                if not task.done():
                    task.cancel()
        if revoked in done:
            # Any frame that raced in is never acted on: the key is gone.
            if receive.done() and not receive.cancelled():
                receive.exception()  # retrieved, so asyncio does not log it
            return _Revoked
        if receive in done:
            return receive.result()
        raise asyncio.TimeoutError

    async def _refuse_malformed_frame(self) -> bool:
        """Answer a frame that is not a JSON object.

        Sends an ``error`` frame and returns True so the loop keeps serving.
        Past :data:`MAX_MALFORMED_FRAMES` on this connection returns False
        instead, and ``run`` ends the connection with close code
        :data:`MALFORMED_FRAME_CLOSE_CODE`.
        """
        self._malformed_frames += 1
        if self._malformed_frames > MAX_MALFORMED_FRAMES:
            logger.warning(
                f"Closing chat WebSocket after {MAX_MALFORMED_FRAMES} malformed "
                f"frames: device={self.device_id}"
            )
            self._close_code = MALFORMED_FRAME_CLOSE_CODE
            return False
        await self.send_json({
            "type": "error",
            "message": "Invalid message: expected a JSON object",
        })
        return True

    # ------------------------------------------------------------------
    # handle_query
    # ------------------------------------------------------------------

    async def _try_auto_adopt(
        self, session_id: str, session_row: "SessionRow"
    ) -> bool:
        """Take ownership of a remotely-owned session so THIS send runs locally.

        Sending from a second device is the user saying "continue here", so a
        session that merely INHERITED its owner (raw ``placement`` NULL — an
        implicit pin) follows them. Guards, all required:

          * raw ``placement`` is NULL/blank — an explicit ``{"where": …}`` is a
            deliberate placement (composer device pick, /move, /adopt, a claim
            pin) and is NEVER overridden here;
          * no live run — never wrestle an in-flight turn away from its owner
            (same rule the /adopt endpoint enforces);
          * the project's base checkout exists HERE, or the session has no
            project — otherwise the turn would spawn against a path that does
            not exist on this disk.

        The write is ``adopt_session_follow`` (instance_id only, no pin) so the
        session stays freely adoptable by the next device. Returns True when the
        turn should now run locally; False — for a failed guard OR any error —
        leaves the caller on today's remote-dispatch path (fail-open).
        """
        me = settings.effective_instance_id
        try:
            from app.core import placement as placement_mod

            # Worker network: a mirror of a session another device executes is
            # never adopted on send; the owner keeps the conversation state and
            # the turn is forwarded to it instead.
            if await self._network_owner(session_id, session_row):
                return False

            # Reuse the resolver's own normalizer: Postgres JSONB hands back a
            # dict, the SQLite test shim a JSON string.
            if placement_mod._normalize_placement(session_row.get("placement")):
                return False

            from app.core import streaming_status

            if await run_sync(streaming_status.has_active_run, session_id):
                return False

            if session_row.get("project_v2_id") or session_row.get("project_id"):
                from app.core import project_resolver

                has_base = await run_sync(
                    project_resolver.has_local_base_checkout, session_row, me
                )
                if not has_base:
                    return False

            updated = await run_sync(
                database.adopt_session_follow, session_id, me
            )
            if not updated:
                return False
            from app.api.sessions_helpers import apply_sdk_session_keep

            await run_sync(apply_sdk_session_keep, updated, me)
            # Keep-predicate may have NULLed sdk_session_id on the stored row.
            session_row["sdk_session_id"] = updated.get("sdk_session_id")
        except Exception:  # noqa: BLE001 — auto-adopt is an optimization only
            logger.debug(
                "Auto-adopt skipped for session %s — dispatching remotely",
                session_id, exc_info=True,
            )
            return False

        # Keep the caller's copy of the row consistent with what was just
        # written, so anything reading it downstream sees the new owner.
        session_row["instance_id"] = me
        logger.info(
            "Auto-adopted session %s on send (owner -> %s, placement left NULL)",
            session_id, me,
        )
        return True

    async def _network_owner(self, session_id: Optional[str], session_row: Optional[dict] = None) -> Optional[str]:
        """Device id of the network worker that executes ``session_id``, or None for ours.

        Worker network: a session owned by another device is a read-only
        mirror here, so anything that must run there (send, stop, prompt
        answers) is forwarded through ``app.network.control`` instead of being
        queued locally for a shared-database claim loop that no longer exists.
        """
        if not session_id:
            return None
        try:
            from app.network import control, engine as network_engine
            if network_engine.context() is None:
                return None
            row = session_row or await run_sync(database.get_session, session_id)
            if not row:
                return None
            return control.owner_of(row)
        except Exception:  # noqa: BLE001 — never let the network layer break a send
            logger.debug("Network owner lookup failed for %s", session_id, exc_info=True)
            return None

    async def _forward_unreachable(self, session_id: str, exc: Exception) -> None:
        from app.network import control
        await self.send_json({
            "type": "error",
            "session_id": session_id,
            "message": f"The worker that runs this session is offline ({exc}). "
                       "You can fork the transcript into a new session on this device.",
            "offer_fork": True,
            # The request reached the owner with the answer lost: it may still
            # run, so this is not a refusal of the send it names.
            **({"maybe_applied": True} if isinstance(exc, control.MaybeApplied) else {}),
        })

    async def _validate_target_install(
        self, target_instance_id: str, project_v2_id: Optional[str]
    ) -> bool:
        """Preflight the composer's device pick for a NEW session.

        The target must be registered, approved, online and
        ``network_git.eligible`` for the project. Fails closed. Sends the
        refusal frame itself and returns False when the pick cannot be honored.
        """
        async def _refuse(message: str) -> bool:
            await self.send_json({"type": "error", "message": message})
            return False

        install = await run_sync(database.get_install, target_instance_id)
        if not install:
            return await _refuse("Unknown device — pick another device.")
        device = install.get("device_name") or target_instance_id
        if not install.get("approved", True):
            return await _refuse(
                f"{device} is waiting for admin approval. Approve and restart it first."
            )
        if not install.get("online"):
            return await _refuse(
                f"{device} is offline. Bring it online or pick another device."
            )

        if project_v2_id:

            try:
                from app.network import git as network_git
                if not await network_git.eligible(target_instance_id, project_v2_id):
                    return await _refuse(
                        f"This project isn't checked out on {device} yet. Open "
                        "the project there once (or clone it), then try again."
                    )
            except Exception:  # noqa: BLE001 — do not strand work on an unknown owner
                logger.warning(
                    "Device-pick preflight failed for project_v2 %s on %s",
                    project_v2_id, target_instance_id, exc_info=True,
                )
                return await _refuse("Couldn't reach the selected device. Bring it online and retry.")
        return True

    async def _lift_uploads(
        self,
        upload_paths: List[str],
        project_id: Optional[str],
        session_id: str,
        *,
        composer: bool = False,
    ) -> List[str]:
        """Lift this send's staged uploads into durable blobs.

        ``composer``: an owner send, which also admits the areas the owner's
        composer stages into (``upload_transfer.composer_staging_roots``).
        Raises ``UploadLiftError`` (or anything the DB layer raises) so the
        caller can refuse the send — never returns partial results.
        """
        from app.core import upload_transfer

        return await run_sync(functools.partial(
            upload_transfer.lift_send_uploads, upload_paths, project_id, session_id,
            composer=composer,
        ))

    async def _authorize_mobile_session(self, session_id, *, claim=False):
        from app.core.mobile_tool_identity import bind_session
        try:
            await run_sync(bind_session, session_id, self.trusted_principal, claim=claim)
            return True
        except Exception:
            await self.send_json({"type": "error", "message": "Session authorization denied"})
            return False

    @property
    def _caller(self) -> str:
        """Who this socket's sends come from (``session_modes.caller_of``),
        stamped on every turn it submits (#641)."""
        from app.core.session_modes import caller_of
        return caller_of(self.trusted_principal)

    @property
    def _sender(self) -> Dict[str, Any]:
        """Who this socket authenticated, stamped on what its answers start."""
        return {"user_id": self.user_id, "api_user_id": self.api_user_id}

    @property
    def _person_entry(self):
        """Whether the owner entered this socket's sends and answers, as
        ``session_modes.person_entry`` decides from the principal the host
        authenticated (never a value from the message)."""
        from app.core.session_modes import person_entry
        return person_entry(self.trusted_principal)

    async def _may_send_elsewhere(self, session_id: Optional[str]) -> bool:
        """Refuse a preview-cookie send that would run on another worker.

        That worker cannot see this socket's principal; an older one would run
        the message as the owner's. Fails closed with an error frame (#641).

        A launcher-marked throwaway dev worker (``devloop up --workers 2``) is
        the exception: both workers are disposable and the owner is testing a
        cross-worker flow, so running it as the owner there is the point. An
        installed worker never carries that marker.
        """
        from app.core.session_modes import CALLER_PREVIEW
        if self._caller != CALLER_PREVIEW:
            return True
        from app.preview_run import disposable_preview_data
        if disposable_preview_data():
            return True
        await self.send_json({
            "type": "error", "session_id": session_id,
            "message": "The preview link can't send to a chat another worker runs.",
        })
        return False

    async def _names_another_agent(self, session, profile_id) -> bool:
        """Refuse an agent a worker of a key's does not take, whoever names it."""
        from app.core import api_user_scope

        refusal = await run_sync(api_user_scope.worker_agent_refusal, session, profile_id)
        if refusal:
            await self.send_json({"type": "error", "session_id": session["id"], "message": refusal})
        return bool(refusal)

    async def _restrict_profile(self, requested, default):
        """Apply an API user's assigned agents to a WS-supplied profile.

        Returns ``(True, profile)``; on refusal sends the error frame and
        returns ``(False, None)``. The owner and API users with no assigned
        agents get ``default`` back unchanged.
        """
        if not self.api_user_id:
            return True, default
        user = await run_sync(database.get_api_user, self.api_user_id)
        if not (user or {}).get("profile_ids"):
            return True, default
        from app.api.sessions_helpers import resolve_api_user_profile
        try:
            return True, resolve_api_user_profile(user, requested)
        except HTTPException as exc:
            await self.send_json({"type": "error", "message": exc.detail})
            return False, None

    async def _session_refusal(self, session_id, *, changes: bool = False) -> Optional[str]:
        """Why this socket may not act on ``session_id``, or None when it may.
        ``changes``: it sends to the session or answers in it, which a key may
        not in a worker the owner started (``refuse_owners_worker``).

        The owner's socket (no ``api_user_id``) is unrestricted. An API-user
        socket may act only on a session it owns that is inside its project
        and agent scope: :func:`check_session_access_for_api_user`, the rule
        the REST session routes apply (its agent check is what keeps a key's
        turn out of a session whose agent it may not use). A missing or
        unknown id gets the same :data:`SESSION_ACCESS_DENIED` as another
        principal's session, so this socket's answer never tells whether that
        session exists. That holds for the WebSocket only: the REST session
        routes (``require_session``) and the voice routes still answer 404 for
        an unknown id and 403 for another principal's session. Only for the
        key's OWN session outside its agents is the agent named, which reveals
        nothing.
        """
        if not self.api_user_id:
            return None
        message = SESSION_ACCESS_DENIED
        if session_id:
            from app.api.sessions_helpers import (
                api_user_may_use_profile,
                api_user_owns_session,
                check_session_access_for_api_user,
            )

            user = await run_sync(database.get_api_user, self.api_user_id)
            session = await run_sync(database.get_session, session_id)
            if user and session:
                try:
                    await run_sync(check_session_access_for_api_user, user, session)
                    from app.core import api_user_scope

                    return await run_sync(api_user_scope.worker_refusal_for,
                                          {"api_user_id": self.api_user_id}, session) if changes else None
                except HTTPException:
                    agent = session.get("profile_id")
                    if (not api_user_may_use_profile(user, agent)
                            and await run_sync(api_user_owns_session, user, session)):
                        # Its own session: naming the agent reveals nothing.
                        message = f"This API key is not allowed to use agent '{agent}'."
        return message

    async def _may_act_on_session(self, session_id, *, refusal_type="error", changes: bool = False) -> bool:
        """The shared gate for every frame that names a session.

        Applies :meth:`_session_refusal`. On refusal this sends one
        ``refusal_type`` frame (``session_id`` + ``message``) and returns
        False; the caller then returns without touching any state or sending
        any session data. ``load_session`` answers a refusal differently (see
        :meth:`handle_load_session`).
        """
        message = await self._session_refusal(session_id, changes=changes)
        if message is None:
            return True
        await self.send_json({
            "type": refusal_type,
            "session_id": session_id,
            "message": message,
        })
        return False

    async def _refuse_archived(self, session_id: Optional[str], source: str) -> bool:
        """Send one error frame and return True when ``session_id`` is archived.

        An archived chat is read-only until the owner restores it (#1822), so a
        message or queue item sent to it is refused here, before anything is
        persisted or queued.
        """
        from app.core import archive_guard

        if not session_id or not await archive_guard.is_archived_async(session_id):
            return False
        archive_guard.log_dropped(session_id, source, "message refused")
        await self.send_json({
            "type": "error",
            "session_id": session_id,
            "message": str(archive_guard.SessionArchived(session_id)),
        })
        return True

    async def handle_query(self, data: dict, *, compact_first: bool = False) -> Optional[dict]:
        return await self._correlated_send(data, self._handle_query, compact_first=compact_first)

    async def _correlated_send(self, data: dict, handler, **kwargs) -> Optional[dict]:
        """Correlate every pre-admission refusal, including shared helper gates."""
        from app.core.api_user_scope import WorkerRefused
        from app.core.message_admission import CancelledSend

        command_id = data.get("client_message_id")
        if not _valid_client_message_id(command_id):
            try:
                return await handler(data, **kwargs)
            except WorkerRefused as exc:
                await self.send_json({"type": "error", "message": str(exc), "session_id": data.get("session_id")})
                return None
        query = {"sender": self, "command_id": command_id,
                 "session_id": data.get("session_id"), "closed": False,
                 "not_created": not data.get("session_id")}
        token = _query_context.set(query)
        try:
            try:
                result = await handler(data, **kwargs)
            except (CancelledSend, WorkerRefused) as exc:
                await self.send_json({"type": "error", "message": str(exc),
                                      "client_message_id": command_id,
                                      "session_id": data.get("session_id")})
                return None
            if result and result.get("turn_id"):
                await self.send_json({"type": "query_queued", "client_message_id": command_id,
                                      "session_id": result.get("session_id") or data.get("session_id"),
                                      "turn_id": result["turn_id"]})
            return result
        finally:
            query["closed"] = True
            _query_context.reset(token)

    async def _handle_query(self, data: dict, *, compact_first: bool = False) -> Optional[dict]:
        """Handle 'query' message type."""

        prompt = data.get("prompt", "").strip()
        client_message_id = data.get("client_message_id")
        if client_message_id is not None and not _valid_client_message_id(client_message_id):
            await self.send_json({"type": "error", "message": "Invalid client message id"})
            return
        session_id = data.get("session_id")
        if session_id and not await self._may_act_on_session(session_id, changes=True):
            return
        if await self._refuse_archived(session_id, "user"):
            return
        if session_id and not await self._authorize_mobile_session(
                session_id, claim=data.get("claim_mobile_authority") is True):
            return
        from app.core import message_admission
        message_admission.check_cancelled(session_id, client_message_id)
        # Resolve an omitted follow-up agent from the session, including a
        # remote-owned mirror. Do this AFTER the session access gates, and pass
        # the resolved id through the same profile restriction as an explicit
        # selection. An explicit invalid id must never fall back to this agent.
        existing_session = (
            await run_sync(database.get_session, session_id) if session_id else None
        )
        requested_profile = data.get("profile")
        if session_id and requested_profile is None:
            requested_profile = (existing_session or {}).get("profile_id")
            if not requested_profile:
                await self.send_json({
                    "type": "error", "session_id": session_id,
                    "message": "That agent no longer exists — pick another one.",
                })
                return
        allowed, profile_id = await self._restrict_profile(
            requested_profile,
            requested_profile if session_id else data.get("profile", "claude-code"),
        )
        if not allowed or await self._names_another_agent(existing_session, profile_id):
            return
        # Refuse on the originating socket before submitting a durable turn:
        # runtime errors can otherwise reach only watchers on the owning worker.
        if session_id and (
            not requested_profile or not await run_sync(database.get_profile, profile_id)
        ):
            await self.send_json({
                "type": "error", "session_id": session_id,
                "message": "That agent no longer exists — pick another one.",
            })
            return
        project_id = data.get("project") or None
        if isinstance(project_id, str):
            project_id = project_id.strip() or None
        project_v2_id = data.get("project_v2_id") or None
        if isinstance(project_v2_id, str):
            project_v2_id = project_v2_id.strip() or None
        overrides = data.get("overrides")  # Optional: {model, permission_mode}
        # Client-generated adoption token for a NEW-session query. Echoed back in
        # both the ``session_created`` and the first ``start`` frame so the
        # frontend can authenticate that the minted session is genuinely the one it
        # asked for — not a foreign session's server-initiated turn (unpark / queue
        # drain) unparking on the shared device socket during its awaiting window.
        # Only meaningful for a new session (session_id is None); ignored otherwise.
        request_id = data.get("request_id")
        disposable_test = not session_id and data.get("disposable_test") is True
        if disposable_test and self.api_user_id:
            await self.send_json({"type": "error", "message": "Only the owner can create disposable test chats."})
            return
        # Composer device pick: run this NEW session on another install. Only
        # honored at creation — an existing session's placement is settled, so
        # the key is dropped rather than allowed to silently re-route history.
        target_instance_id = (data.get("target_instance_id") or "").strip() or None
        if session_id or target_instance_id == settings.effective_instance_id:
            target_instance_id = None
        # Explicit attachment provenance, never inferred from prompt text. Local
        # turns need it too, so a sent-message rewind can restore upload chips.
        raw_upload_paths = data.get("upload_paths")
        upload_paths = (
            [p for p in raw_upload_paths if isinstance(p, str) and p]
            if isinstance(raw_upload_paths, list) else []
        )
        # What a title leaves out: every attachment the message names, fresh
        # or restored (#1654). Text only; admission checks the references.
        raw_references = data.get("upload_references")
        title_paths = upload_paths + [
            ref["path"] for ref in (raw_references if isinstance(raw_references, list) else [])
            if isinstance(ref, dict) and isinstance(ref.get("path"), str) and ref["path"]
        ]
        # Sidepanel mode for a NEW session (code / chat / voice). Creation-time
        # only: an existing session's mode is settled on its row, so re-sending
        # it here could never move a session between surfaces. The frontend
        # never sends 'voice' on this path (voice sessions are minted by
        # ``POST /voice/sessions``), but normalizing is what keeps an unknown
        # string out of the row.
        session_mode = normalize_session_mode(data.get("mode"))
        # Away for a NEW session, creation-time only like the mode.
        from app.core.away_mode import picked_away
        try:
            away_mode = None if session_id else picked_away(data.get("away_mode"))
        except ValueError as exc:
            await self.send_json({"type": "error", "message": str(exc)})
            return

        if not prompt:
            await self.send_json({"type": "error", "message": "Empty prompt"})
            return

        # Origin access when composing against a project. Neither id →
        # projectless create (today's behavior, not a 400). Both → 400.
        # WS has no Request — pass the api_user dict.
        resolved_pv2_id = None
        if project_id or project_v2_id:
            from app.api.common import require_origin_access

            try:
                user = None
                if self.api_user_id:
                    user = await run_sync(database.get_api_user, self.api_user_id)
                access = await run_sync(
                    require_origin_access,
                    api_user=user,
                    project_id=project_id,
                    project_v2_id=project_v2_id,
                )
            except HTTPException as exc:
                await self.send_json({"type": "error", "message": exc.detail})
                return
            resolved_pv2_id = (access.get("project_v2") or {}).get("id")

        # Where does this session EXECUTE?
        #
        # V2 placement: resolve via sessions.placement. A session placed on
        # ANOTHER runner still takes the LOCAL enqueue path below — the durable
        # queued turn (submitted with ``no_kick``) IS the whole hand-off; the
        # owning runner's turn_claim loop picks it up via the NOTIFY wake (or
        # its 5s poll) and rendering rides the shared SSE feed exactly like a
        # local turn. No HTTP dispatch.
        placed_remote = False
        if session_id:
            cloud_sess = existing_session
            # V2 placement: resolve via sessions.placement. A session placed on
            # ANOTHER runner still takes the LOCAL enqueue path below — the
            # durable queued turn IS the whole hand-off (PR-B collapsed the
            # legacy cloud-relay dispatch unconditionally).
            if cloud_sess:
                from app.core import placement as placement_mod
                decision = None
                try:
                    decision = await run_sync(
                        placement_mod.resolve_placement, cloud_sess
                    )
                except Exception:  # noqa: BLE001 — resolver trouble ⇒ run local
                    logger.warning(
                        f"Placement resolution failed for {session_id} — "
                        f"treating as local", exc_info=True,
                    )
                if decision is not None and decision.kind == "none":
                    # Honest degraded state (hazard 3): the pinned runner is
                    # offline / no capable runner exists. The session stays
                    # readable; sending resumes when the runner returns.
                    await self.send_json({
                        "type": "error",
                        "message": "No capable device online for this session "
                                   "— its runner is offline or lacks the "
                                   "required capabilities.",
                    })
                    return
                if (
                    decision is not None
                    and decision.kind == "runner"
                    and decision.runner_id != settings.effective_instance_id
                ):
                    # Sending from a device that does not own this session
                    # ADOPTS it (ownership follows the user) when the session
                    # was never explicitly placed. Anything in the way — an
                    # explicit pin, a live run, a missing local checkout, an
                    # error — leaves today's remote-dispatch behaviour intact.
                    adopted = await self._try_auto_adopt(session_id, cloud_sess)
                    placed_remote = not adopted

        # Create or get session
        if not session_id:
            # A chat-lane session is legitimately projectless AND carries
            # attachments: its uploads go to the workspace's chat-uploads
            # folder, not into a checkout. The membership test is the SAME
            # function the permission callback later gates Read with, so the
            # send only admits files the agent will actually be allowed to
            # open. Everything else keeps today's refusal — a code-lane compose
            # with no local checkout points the agent at files it cannot see.
            chat_lane_uploads = bool(upload_paths) and session_mode == "chat" and all(
                chat_mode_read_permitted("Read", {"file_path": p})
                for p in upload_paths
            )
            from app.core import upload_transfer
            if upload_paths and not project_id and not chat_lane_uploads and not (
                await run_sync(composer_owner, self.trusted_principal)
                and await run_sync(upload_transfer.composer_staged, upload_paths)
            ):
                # The install owner's composer chips stay admitted: the send
                # below copies or lifts each from the area that holds it.
                from app.api.common import ATTACHMENTS_NEED_LOCAL_CHECKOUT

                await self.send_json({
                    "type": "error",
                    "message": ATTACHMENTS_NEED_LOCAL_CHECKOUT,
                })
                return
            # A legacy worktree the composer picked. Not named ``worktree_id``:
            # apps up to 1.3 send that with their Worktree switch off as well.
            worktree_fields: Dict[str, Any] = {}
            if data.get("run_in_worktree"):
                from app.api.sessions_helpers import LEGACY_WORKTREE_ELSEWHERE, legacy_worktree_fields
                try:
                    if target_instance_id:
                        raise HTTPException(400, LEGACY_WORKTREE_ELSEWHERE)
                    worktree_fields = await run_sync(
                        legacy_worktree_fields, project_id, str(data["run_in_worktree"]))
                except HTTPException as exc:
                    await self.send_json({"type": "error", "message": exc.detail})
                    return
            if target_instance_id and not await self._may_send_elsewhere(None):
                return
            if target_instance_id:
                # Refuse BEFORE creating anything — a session pinned to a device
                # that cannot run it is stranded, not merely slow.
                if not await self._validate_target_install(
                    target_instance_id, resolved_pv2_id
                ):
                    return
                # The session is born owned by (and pinned to) the target, so
                # this turn hands off exactly like any remotely-placed one.
                placed_remote = True

            # Refuse BEFORE creating anything when the composer's agent does
            # not exist. sessions.profile_id has a FK to agents, so an id that
            # names nothing — a stale selection, the 'claude-code' no-profile
            # sentinel, or a fresh install with no agents at all — would
            # otherwise surface as a foreign-key error out of the INSERT. The
            # only thing the connection loop can do with that is log it and
            # drop the socket, leaving the user with no message and no send.
            if not await run_sync(database.get_profile, profile_id):
                has_any = bool(await run_sync(database.get_all_profiles))
                await self.send_json({
                    "type": "error",
                    "message": (
                        "That agent no longer exists — pick another one."
                        if has_any else
                        "No agents are configured; create an agent before "
                        "starting a chat."
                    ),
                })
                return

            # Create new session
            session_id = str(uuid.uuid4())
            is_new_session = True
            # Generate title from the user's first message
            title = derive_session_title(prompt, title_paths)

            # Create session + first user message atomically so neither is orphaned.
            # Wrapped in run_sync to avoid blocking the event loop during DB I/O.
            from app.db.base import transaction
            from app.core.model_registry import offered_context_window

            # A window the model does not offer is ignored, never stamped as
            # the new chat's pin (the picker's check).
            create_window = (
                await run_sync(offered_context_window,
                               {"model": (overrides or {}).get("model"), "profile_id": profile_id},
                               overrides["context_window"])
                if (overrides or {}).get("context_window") else None
            )

            def _create_session_atomic():
                with transaction() as txn:
                    database.create_session(
                        session_id=session_id,
                        profile_id=profile_id,
                        project_id=project_id,
                        api_user_id=self.api_user_id,
                        title=title,
                        is_active=True,
                        hidden=disposable_test,
                        target_instance_id=target_instance_id,
                        project_v2_id=resolved_pv2_id,
                        # The composer's pick IS the session's binding —
                        # agents do not pin a model, so stamp it at birth.
                        # A ``prov:`` composite also settles provider_id here,
                        # before anything reads the row.
                        model=(overrides or {}).get("model"),
                        effort=(overrides or {}).get("effort"),
                        permission_mode=(overrides or {}).get("permission_mode"),
                        context_window=create_window,
                        fast=(overrides or {}).get("fast"),
                        speed=(overrides or {}).get("speed"),
                        away_mode=away_mode,
                        # The composer's sidepanel mode is likewise settled at
                        # birth — 'code' persists as NULL, the same as every
                        # session written before modes existed.
                        mode=session_mode,
                        _conn=txn,
                        **worktree_fields,
                    )
                    from app.core.mobile_tool_identity import bind_session
                    bind_session(session_id, self.trusted_principal, new=True, conn=txn)
                    _msg_role = "user"
                    _msg_meta = None
                    if prompt.strip().startswith("/"):
                        _parts = prompt.strip().split(None, 1)
                        _msg_role = "command"
                        _msg_meta = {
                            "command_name": _parts[0],
                            "command_args": _parts[1] if len(_parts) > 1 else "",
                        }
                    database.add_session_message(
                        session_id=session_id,
                        role=_msg_role,
                        content=prompt,
                        metadata=_msg_meta,
                        profile_id=profile_id,
                        _conn=txn
                    )

            # From here the chat may be stored, on this worker at least.
            if query := _query_context.get():
                query["not_created"] = False
            await run_sync(_create_session_atomic)

            # Worker network: a session born on another device is created
            # there as well (that device is its owner and publishes it).
            if target_instance_id:
                owner_device = await self._network_owner(session_id)
                if owner_device:
                    from app.core.model_speed import stored_pair
                    from app.network import control
                    try:
                        await control.create_session(owner_device, {
                            "id": session_id, "profile_id": profile_id, "project_v2_id": resolved_pv2_id,
                            "title": title, "api_user_id": self.api_user_id,
                            "model": (overrides or {}).get("model"), "effort": (overrides or {}).get("effort"),
                            "permission_mode": (overrides or {}).get("permission_mode"),
                            "context_window": create_window,
                            # The pair create_session stored, so an owner that
                            # predates ``speed`` still gets the implied ``fast``.
                            **stored_pair((overrides or {}).get("fast"), (overrides or {}).get("speed")),
                            "mode": session_mode,
                            "away_mode": bool(away_mode),
                            "hidden": disposable_test,
                            # Who started it, recorded above; the worker that
                            # runs it labels it at creation (#1877).
                            "provenance_owner": (self.trusted_principal or {}).get("owner"),
                        }, None)
                    except control.RunnerUnreachable as exc:
                        if control.may_have_applied(exc):
                            # Only the chat may exist there: no turn was sent, so this is a
                            # plain refusal of the send and its draft comes back.
                            await self.send_json({
                                "type": "error", "session_id": session_id,
                                "message": "The worker that runs this chat did not confirm creating it, so the "
                                           "chat may exist there. Your message was not sent.",
                            })
                            return
                        await self._forward_unreachable(session_id, exc)
                        return
                    except control.ControlRefused as exc:
                        await self.send_json({"type": "error", "session_id": session_id, "message": str(exc)})
                        return

            # V2 projects: bind the new session to its origin-keyed project_v2 so
            # the resolver is a DIRECT hit on the first send. create_session
            # already stamps project_v2_id when we resolved it above; this
            # self-heal covers the project_id-only path if that stamp missed.
            # Best-effort: a failure defers to the send-path self-heal.
            if project_id and not resolved_pv2_id:
                try:
                    from app.core import project_resolver
                    await run_sync(
                        project_resolver.resolve_project_v2,
                        {"project_id": project_id, "id": session_id},
                    )
                except Exception:  # noqa: BLE001 — self-heal covers it later
                    logger.debug(
                        "V2 project bind failed for new session %s", session_id,
                        exc_info=True,
                    )

            # Immediately notify frontend of new session_id so it persists on refresh.
            # Echo the client's adoption token so the awaiting frontend accepts this
            # session_created ONLY if it matches — authenticating new-session adoption.
            session_created_frame = {
                "type": "session_created",
                "session_id": session_id,
                "title": title,
                # V2: the session was just created on the V2 streaming path —
                # echo it so the client attaches the typed event feed.
                "v2_stream": True
            }
            if away_mode:
                # What was stored: False when the worker that runs it can't take it.
                from app.api.sessions_helpers import stored_away
                session_created_frame["away_mode"] = await stored_away(True, session_id)
            if request_id:
                session_created_frame["request_id"] = request_id
            await self.send_json(session_created_frame)

            # Notify other devices so their side panels show the new session
            await sync_engine.broadcast_user_session_created(
                user_id=self.user_id,
                session_id=session_id,
                source_device_id=self.device_id
            )
        else:
            is_new_session = False

        # Register device with session if switching sessions
        if session_id != self.current_session_id:
            # Unregister from old session if any
            if self.current_session_id:
                await sync_engine.unregister_device(self.device_id, self.current_session_id, self.websocket)

            # Register to new session
            await sync_engine.register_device(self.device_id, session_id, self.websocket)
            self.current_session_id = session_id

        if not is_new_session:
            existing_session = await run_sync(database.get_session, session_id)
            # Reactivation belongs to turn_manager admission, shared with
            # compact, Retry and direct/forwarded sends.
            # Backfill title from first user message for sessions created without
            # one (e.g. via the auto-worktree REST endpoint, which creates the
            # session before any user prompt exists). Harmless if this query is
            # later preempted — the title derives from a prompt that will still
            # run via the queue. (The user-message persist itself happens further
            # down, only after this query WINS the check-and-register.)
            if existing_session and not (existing_session.get("title") or "").strip():
                derived_title = derive_session_title(prompt, title_paths)
                if derived_title:
                    await run_sync(
                        database.update_session,
                        session_id=session_id,
                        title=derived_title,
                    )
                    # Notify all devices (including this one) so sidebars refresh.
                    await sync_engine.broadcast_session_updated(
                        session_id=session_id,
                        updates={"title": derived_title},
                        source_device_id=None,
                    )

        # v2 turns cutover: submit a durable ``source=user`` turn instead of
        # spawning run_query. ``submit`` enqueues then kicks the scheduler, which
        # starts the turn immediately when the session is idle or leaves it queued
        # behind the live turn (the unique live index is the busy-write guard —
        # a busy-session query queues durably, no cancel-and-requery). Rendering
        # rides SOLELY the SSE typed-event feed; new-session adoption is
        # authenticated by the ``session_created`` request_id echo already sent
        # above — no origin-socket passthrough, no start-frame token.
        #
        # A turn already live for the session means this query queues behind
        # it (busy-write guard implicit). Checked BEFORE submit — submit's
        # kick does not make a turn live synchronously, so a post-submit read
        # could still see the previous live turn.
        had_live = (
            await run_sync(turns_db.get_live_turn, session_id) is not None
        )

        local_upload_paths = upload_paths
        upload_references = []
        composer = False
        if upload_paths or data.get("upload_references"):
            from app.core import upload_transfer
            # The owner's composer may have staged a file under an earlier
            # project or the chat lane before the project, worktree or worker
            # changed. Only the install owner's send admits those areas.
            composer = await run_sync(composer_owner, self.trusted_principal)
            try:
                upload_session = await run_sync(database.get_session, session_id)
                local_upload_paths, upload_references = await run_sync(
                    functools.partial(
                        upload_transfer.partition_upload_paths, upload_paths, upload_session,
                        references=data.get("upload_references"), composer=composer,
                    )
                )
                if composer and not placed_remote and local_upload_paths:
                    # A turn here re-checks its paths against the session's own
                    # areas, and a confined agent reads only those: copy in.
                    adopted = await run_sync(
                        upload_transfer.adopt_composer_uploads, local_upload_paths, upload_session,
                    )
                    if adopted:
                        local_upload_paths = [adopted.get(p, p) for p in local_upload_paths]
                        prompt = upload_transfer.rewrite_prompt(prompt, adopted)
                upload_paths = local_upload_paths + [ref["path"] for ref in upload_references]
            except (upload_transfer.UploadLiftError, OSError, ValueError, RuntimeError):
                await self.send_json({
                    "type": "error", "session_id": session_id,
                    "message": "Attachment path is outside this session's upload area.",
                })
                return

        # Persist + broadcast the user message (the session_messages dual-write
        # survives — the recorder also logs ``message.user`` to the event
        # feed). New sessions persisted their first message atomically at
        # creation; existing sessions persist here. Ordered before submit is
        # safe: v2 ``submit`` always enqueues durably (never a
        # preempted-and-discarded query), so there is no double-persist race.
        #
        # DEFERRED when a turn is already live: the model has not seen this
        # prompt yet and may not for a while, so writing it into the transcript
        # now would put it above the answer to the PREVIOUS message. It renders
        # as a pending bubble from the queue view instead, and the record is
        # written where it is actually delivered — mid-turn by the steer receipt
        # (``session_runtime._on_steer_delivered``) or at the start of the turn
        # the row becomes (``payload.deferred_user_record``).
        # A move to another worker waits for this chat (#1819): the message is
        # held and sent after the move, so it is recorded where it runs, as a
        # message queued behind a live turn is.
        from app.core import session_handoff

        held_for_move = session_handoff.holds(session_id)
        # A correlated existing-session send may still be cancelled at its
        # durable admission gate. Never dual-write it into history before then.
        defer_record = had_live or held_for_move or placed_remote or bool(upload_references) or (bool(client_message_id) and not is_new_session)
        if not (defer_record or is_new_session or (existing_session or {}).get("profile_id") == profile_id):
            # Nor one that brings a worker its next agent: another may be, or was, first.
            from app.core import api_user_scope

            defer_record = await run_sync(api_user_scope.worker_side, existing_session) is False
        if not defer_record and not compact_first:
            try:
                if not is_new_session:
                    _msg_role = "user"
                    _msg_meta = None
                    if prompt.strip().startswith("/"):
                        _parts = prompt.strip().split(None, 1)
                        _msg_role = "command"
                        _msg_meta = {
                            "command_name": _parts[0],
                            "command_args": _parts[1] if len(_parts) > 1 else "",
                        }
                    await run_sync(
                        database.add_session_message,
                        session_id=session_id,
                        role=_msg_role,
                        content=prompt,
                        metadata=_msg_meta,
                        profile_id=profile_id,
                    )
                await sync_engine.broadcast_message_added(
                    session_id=session_id,
                    message={
                        "role": "user",
                        "content": prompt,
                        "profile_id": profile_id,
                    },
                    source_device_id=self.device_id,
                )
            except Exception as persist_exc:  # noqa: BLE001
                logger.warning(
                    f"[v2] user-message persist/broadcast failed for session "
                    f"{session_id} (turn will still run): {persist_exc}"
                )

        payload: Dict[str, Any] = owner_words_payload(data.get("owner_words"))
        if compact_first:
            payload["compact_first"] = True
            payload["deferred_user_record"] = True
        if upload_paths:
            payload["upload_paths"] = upload_paths
        if upload_references:
            payload["upload_references"] = upload_references
        if request_id and is_new_session:
            payload["request_id"] = request_id
        if defer_record:
            # The persist above was skipped — tell the turn to write it when it
            # runs. Harmless if the turn is instead absorbed by a mid-turn
            # steer: that path records the message itself and the row never
            # runs.
            payload["deferred_user_record"] = True
        if self.api_user_id:
            payload["api_user_id"] = self.api_user_id
        if getattr(self, "user_id", None):
            payload["user_id"] = self.user_id

        # Both new and existing sends now have a validated concrete agent.
        # Preserve it across a remote hand-off, even if its id is 'claude-code'.
        submit_profile_id = profile_id

        # Uploads travel as durable blobs — but ONLY when the turn is
        # actually leaving this install. A local turn's files are already on the
        # disk the agent will read, so lifting them would just duplicate bytes.
        # A lift failure FAILS THE SEND: submitting a turn whose prompt points at
        # files the executing install cannot see is exactly the silent loss this
        # mechanism exists to prevent.
        if placed_remote and local_upload_paths:
            try:
                blob_ids = await self._lift_uploads(
                    local_upload_paths, project_id, session_id,
                    composer=composer,
                )
            except Exception as lift_exc:  # noqa: BLE001 — refuse, never half-send
                logger.warning(
                    "Upload lift failed for session %s: %s", session_id, lift_exc
                )
                await self.send_json({
                    "type": "error",
                    "message": (
                        f"Couldn't send your attachments to the other device: "
                        f"{lift_exc}"
                    ),
                })
                return
            if blob_ids:
                payload["upload_blob_ids"] = blob_ids

        # Worker network: the owner enqueues the turn itself; our mirror shows
        # it once the owner's events sync back.
        if placed_remote and not await self._may_send_elsewhere(session_id):
            return
        owner_device = await self._network_owner(session_id) if placed_remote else None
        if owner_device:
            from app.network import control
            # submit_turn exports this send's lifted blobs; the owner imports
            # them before enqueuing so the prompt never names unavailable bytes.
            try:
                await turn_manager.reactivate_for_send(session_id, "user", payload)
                submitted = await control.submit_turn(
                    owner_device, session_id, prompt=prompt, profile_id=submit_profile_id,
                    project_id=project_id, overrides=overrides or None, payload=payload or None,
                    owner_send=True, command_id=client_message_id, caller=self._caller,
                    person_entered=self._person_entry,  # a composer send
                    received_at=data.get("_received_at"),
                )
            except control.RunnerUnreachable as exc:  # maybe-applied: _forward_unreachable flags it
                await self._forward_unreachable(session_id, exc)
                return
            except control.ControlRefused as exc:
                await self.send_json({"type": "error", "session_id": session_id, "message": str(exc)})
                return
            # An outdated effort or window the owner dropped: this worker's
            # open composers show the saved one, as the owner's do (#1609).
            await control.announce_owner_settings(session_id, submitted)
            if submitted.get("waiting"):
                await self._v2_broadcast_queue(session_id, remote=True)
            if not client_message_id:
                await self.send_json({"type": "query_queued", "session_id": session_id})
            return submitted

        # ``submit`` performs up to three DB writes (run binding, wakeup
        # supersede, enqueue). ``submit_async`` pays ONE thread hop for all
        # three and still fires the kick on this loop, so the send path never
        # blocks the worker's other sockets.
        turn_id = await turn_manager.submit_async(
            session_id,
            "user",
            prompt=prompt,
            profile_id=submit_profile_id,
            project_id=project_id,
            overrides=overrides or None,
            explicit_permission=True,
            payload=payload or None,
            command_id=client_message_id,
            no_kick=placed_remote,
            caller=self._caller,
            # A composer send (sent, or steering a running turn): one of the
            # three places a person-entered row is admitted, for the owner only.
            person_entered=self._person_entry,
            received_at=data.get("_received_at"),
        )

        if str(turn_id or "").startswith(session_handoff.HELD_PREFIX):
            await self._v2_broadcast_queue(session_id)
            if not client_message_id:
                await self.send_json({"type": "query_queued", "session_id": session_id})
            # No compact turn exists yet; the held request will admit both
            # turns together after the move. Do not invent a compact turn id.
            return {"turn_id": turn_id, "compact_turn_id": None, "held": True}

        if compact_first:
            # Never steer the follow-up into the compact turn. It is the next
            # ordinary turn, even when compaction fails.
            if placed_remote:
                from app.core import turn_claim
                await run_sync(turn_claim.notify_turns_changed, session_id)
            await self._v2_broadcast_queue(session_id)
            row = await run_sync(turns_db.get_turn, turn_id)
            return {"turn_id": turn_id, "compact_turn_id": row["payload"]["compact_before_turn_id"]}

        logger.info(
            "steer enqueue session=%s row=%s client_id=%s at=%.6f",
            session_id, turn_id, client_message_id, time.time(),
        )
        if placed_remote:
            # Wake the owning runner's claim loop NOW (latency only — its 5s
            # poll is the correctness path), then ack exactly like a queued
            # turn: the client leaves its optimistic streaming state and the
            # real stream arrives over the shared SSE feed once the owner
            # starts the turn.
            from app.core import turn_claim
            await run_sync(turn_claim.notify_turns_changed, session_id)
            await self._v2_broadcast_queue(session_id)
            if not client_message_id:
                await self.send_json(
                    {"type": "query_queued", "session_id": session_id}
                )
            return {"turn_id": turn_id}

        if had_live:
            # Queued behind the live turn: surface the pending bubble
            # (re-sourced from turns) and send the query_queued ack so the
            # client leaves its optimistic streaming state instead of spinning
            # forever.
            await self._v2_broadcast_queue(session_id)
            if not client_message_id:
                await self.send_json(
                    {"type": "query_queued", "session_id": session_id}
                )
            # ...then try to get it in front of the model NOW rather than at the
            # next turn. The engine folds it into the running turn if it can;
            # if not, the row stays queued and the settle-drain runs it. Either
            # way the message is already durable, so this is pure latency.
            from app.core.session_runtime import try_steer_pending

            await try_steer_pending(session_id)
        return {"turn_id": turn_id}
    # ------------------------------------------------------------------
    # handle_stop
    # ------------------------------------------------------------------

    async def handle_stop(self, data: dict) -> None:
        """Handle 'stop' message type."""

        session_id = data.get("session_id") or self.current_session_id
        if session_id and not await self._may_act_on_session(session_id):
            return
        if session_id:
            # V2 placement drops any relay entirely: the durable
            # running->interrupting flip below is visible to whichever runner
            # executes the turn (its turn_claim observe pass drives the live
            # runtime), so stop needs no HTTP hop.
            # Stop now means STOP, not "interrupt so I can send another message":
            # mid-stream messages have their own steering path.
            #
            # Stop = durable running->interrupting flip, then
            # ``stop_all_background_tasks(user_stop=True)``, which latches the
            # session stopped, kills all background work and aborts queued turns
            # (see query_session_lifecycle.enter_user_stop). Typing mid-stream
            # uses ``interrupt_for_query``, not this path.
            # Bind the stop to the turn the FE believed was live (optional
            # — older clients omit it). turn_manager threads it to the DB flip
            # (id=turn_id guard) and the runtime signal so a stop that arrives
            # after its target settled cannot interrupt the successor turn.
            # Absent turn_id keeps the legacy session-scoped stop.
            target_turn_id = data.get("turn_id") or None
            owner_device = await self._network_owner(session_id)
            if owner_device:
                from app.network import control
                try:
                    result = await control.interrupt(owner_device, session_id, "stop", stop_background=True,
                                                     turn_id=target_turn_id, source="user_stop")
                    if result.get("incomplete"):
                        await self.send_json({"type": "error", "session_id": session_id,
                                              "message": result.get("message") or "Stop was incomplete. Some background tasks may still be running."})
                    elif result.get("finished") is True:
                        await self._send_stop_missed(session_id, target_turn_id)
                except control.RunnerUnreachable as exc:  # maybe-applied: _forward_unreachable flags it
                    await self._forward_unreachable(session_id, exc)
                except control.ControlRefused as exc:
                    await self.send_json({"type": "error", "session_id": session_id, "message": str(exc)})
                # The owner's queue, never this mirror's empty table.
                await self._v2_broadcast_queue(session_id, remote=True)
                return
            from app.core.query_session_lifecycle import capture_stop_scope, stop_all_background_tasks

            # Before the flip's wait: once it commits, the next turn can start.
            scope = capture_stop_scope(session_id)
            flipped = await turn_manager.interrupt_async(
                session_id,
                "stop",
                stop_background=True,
                turn_id=target_turn_id,
                # The person's Stop (the runtime's default reading of an
                # unnamed source too); computer use reports it as theirs.
                source="user_stop",
            )
            try:
                receipt = await run_sync(turn_manager.capture_stop_receipt, session_id, target_turn_id, flipped)
            except Exception:  # noqa: BLE001 — no admission means no cleanup authority.
                logger.warning("Stop: receipt capture failed for %s", session_id, exc_info=True)
                await self.send_json({"type": "error", "session_id": session_id,
                                      "message": "Stop cleanup could not be admitted. Press Stop again; "
                                                 "background cleanup has not been confirmed."})
                await self._v2_broadcast_queue(session_id)
                return  # A committed flip's durable receipt still retries independently.
            if receipt is not None:
                # A session-scoped Stop also quiesces queued/blocked work with
                # no live turn. A stale TURN-scoped Stop still spares successors.
                # Mark canceled-task wakes suppressed and stop all owned tasks.
                # A delayed turn-specific Stop that matched no live turn must
                # not cancel a successor's work.
                results = await stop_all_background_tasks(
                    session_id, user_stop=True, scope=scope,
                    receipt=receipt,
                )
                if any(result.get("incomplete") for result in results):
                    from app.core.scoped_remote_stop import incomplete_text
                    await self.send_json({"type": "error", "session_id": session_id,
                                          "message": incomplete_text(results)})
                # The queue was just emptied durably; re-broadcast so the
                # pending bubbles the client is showing go with it instead of
                # sitting there implying work that will never run.
                await self._v2_broadcast_queue(session_id)
                # Cross-runner wake: if the executing runtime lives on another
                # install, its turn_claim observe pass reacts on this NOTIFY
                # tick instead of its next 5s poll. Locally the executor
                # already fired; the observe pass is a guarded no-op.
                from app.core import turn_claim
                await run_sync(turn_claim.notify_turns_changed, session_id)
                return
            # A Stop for a turn that has already ended, with no parked work left
            # behind it, reached nothing. Say so: returning silently left the
            # page believing it had stopped whatever runs now (#1109). A target
            # still interrupting/draining is an earlier Stop in progress: stay
            # quiet so the page keeps waiting on (and recovering from) it.
            if await run_sync(turn_manager.stop_target_finished, session_id, target_turn_id):
                await self._send_stop_missed(session_id, target_turn_id)

    async def _send_stop_missed(self, session_id: str, turn_id: Optional[str]) -> None:
        """Tell the page its Stop matched no running turn and ended nothing."""
        await self.send_json({
            "type": "stop_result",
            "session_id": session_id,
            "turn_id": turn_id,
            "stopped": False,
            "message": "Nothing was stopped: that reply had already finished. "
                       "Press Stop again to stop anything still running.",
        })

    # ------------------------------------------------------------------
    # handle_interrupt_for_query (two-phase: interrupt only, then confirm)
    # ------------------------------------------------------------------

    async def handle_interrupt_for_query(self, data: dict) -> None:
        """Handle 'interrupt_for_query' — "Send now" on a queued message.

        With ``message_id`` / ``client_message_id`` (the queued message) the
        running step is cut and the same turn reads the message; the turn is
        interrupted only when it cannot (``send_message_now``). Without them,
        as older clients send it: Phase 1 of the two-phase interrupt+query.

        Interrupts the active streaming session, waits for the drain to complete,
        then sends 'interrupt_confirmed' back to the frontend.  The frontend
        will only send the actual query AFTER receiving confirmation, preventing
        the race condition where a message is sent before the interrupt finishes.
        """

        session_id = data.get("session_id") or self.current_session_id
        if not session_id:
            await self.send_json({"type": "interrupt_failed", "session_id": session_id, "message": "No active session"})
            return
        if not await self._may_act_on_session(session_id, refusal_type="interrupt_failed"):
            return

        # V2 placement drops any relay: the durable interrupt flip + the
        # drain-wait below both act on the SHARED turns row, so they are
        # cross-runner-correct as-is (the owner's observe pass drives its
        # runtime; our poll sees the row settle/drain).
        #
        # v2 turns cutover (two-phase send-now). Flip the live turn
        # running->interrupting with mode=send_now and fire the executor (adapter
        # interrupt + escalation in the runtime), then wait — with today's drain
        # timeout — until the live turn either SETTLES (clean stop) or ESCALATES
        # to ``draining`` (wedged CLI kept alive). Either outcome is safe to send
        # the replacement query after: the follow-up queued turn is held out of
        # the live slot by the unique live index until the draining turn
        # settles, so it can never cross a mid-turn CLI. Confirm unconditionally so
        # the frontend's replacement query is unblocked.
        message = {
            key: value for key in ("message_id", "client_message_id")
            if isinstance(value := data.get(key), str) and value
        }
        try:
            steered = False
            owner_device = await self._network_owner(session_id)
            if owner_device:
                from app.network import control
                try:
                    answer = await control.interrupt(
                        owner_device, session_id, "send_now",
                        turn_id=data.get("turn_id") or None, **message,
                    )
                    steered = answer.get("steered") is True
                except (control.RunnerUnreachable, control.ControlRefused) as exc:  # maybe-applied: only logged
                    logger.info("send_now forward to %s failed: %s", owner_device, exc)
            elif message:
                from app.core.query_session_lifecycle import send_message_now

                steered = await send_message_now(
                    session_id, data.get("turn_id") or None,
                    message.get("message_id"), message.get("client_message_id"),
                )
            if steered:
                await self._v2_broadcast_queue(session_id, remote=bool(owner_device))
                await self.send_json({"type": "interrupt_confirmed", "session_id": session_id,
                                      "turn_continues": True})
                return
            flipped = await turn_manager.interrupt_async(
                session_id, "send_now", turn_id=data.get("turn_id") or None,
            )
            if flipped is not None:
                # Cross-runner wake (see handle_stop) — latency only.
                from app.core import turn_claim
                await run_sync(turn_claim.notify_turns_changed, session_id)

            async def _settled_or_draining() -> bool:
                if flipped is None:
                    return True  # Already parked/settled, or a stale turn id.
                target = await run_sync(turns_db.get_turn, flipped["id"])
                return target is None or target.get("state") in (
                    *turns_db.TERMINAL_STATES, "draining",
                )

            loop = asyncio.get_event_loop()
            deadline = loop.time() + _INTERRUPT_DRAIN_TIMEOUT_SECONDS
            while not await _settled_or_draining():
                if loop.time() >= deadline:
                    logger.warning(
                        "interrupt_for_query(v2): drain wait timed out for "
                        "%s — confirming anyway (follow-up held by the "
                        "unique live index until the draining turn settles)",
                        session_id,
                    )
                    break
                await asyncio.sleep(0.05)
            await self.send_json({"type": "interrupt_confirmed", "session_id": session_id})
        except Exception as e:  # noqa: BLE001
            logger.error(f"interrupt_for_query(v2) failed for {session_id}: {e}")
            await self.send_json({
                "type": "interrupt_failed",
                "session_id": session_id,
                "message": str(e),
            })
        return

    # ------------------------------------------------------------------
    # handle_load_session
    # ------------------------------------------------------------------

    async def handle_load_session(self, data: dict) -> None:
        """Handle 'load_session' message type."""
        session_id = data.get("session_id")
        if not session_id:
            return
        requested_id = session_id

        # Try direct lookup by AI Shuffle session ID first (non-blocking)
        session = await run_sync(database.get_session, session_id)

        # If not found, try fallback lookup by SDK session ID (Claude Code UUID)
        # This handles cases where old references might use the SDK session ID
        if not session:
            session = await run_sync(database.get_session_by_sdk_id, session_id)
            if session:
                logger.debug(f"Session found via SDK session ID fallback: {session_id} -> {session['id']}")
                # Update session_id to the actual AI Shuffle ID for consistency
                session_id = session['id']

        if not session:
            await self.send_json({"type": "session_not_found", "session_id": session_id})
            return

        refusal = await self._session_refusal(session_id)
        if refusal == SESSION_ACCESS_DENIED:
            # Another principal's session is answered exactly like an unknown
            # id (the REST 404 artifact access gives a foreign session), so
            # load_session cannot be used to probe which session ids exist.
            # This covers the socket only; REST require_session and the voice
            # routes still distinguish 404 (unknown) from 403 (foreign).
            await self.send_json({"type": "session_not_found", "session_id": requested_id})
            return
        if refusal is not None:
            await self.send_json({"type": "error", "session_id": session_id, "message": refusal})
            return
        if not await self._authorize_mobile_session(session_id):
            return

        if self.current_session_id != session_id:
            await self._cancel_queue_watch()

        # Unregister from old session if switching
        if self.current_session_id and self.current_session_id != session_id:
            await sync_engine.unregister_device(self.device_id, self.current_session_id, self.websocket)

        # Register to new session
        await sync_engine.register_device(self.device_id, session_id, self.websocket)
        self.current_session_id = session_id

        # Unified message resolution: DB -> JSONL -> SDK (V2: no live tier).
        sdk_session_id = session.get("sdk_session_id")
        worktree_id = session.get("worktree_id")

        def _resolve_history_blocking() -> Dict[str, Any]:
            """Every BLOCKING step of a session open, in ONE thread hop.

            Opening a session parses the whole JSONL transcript (sync file I/O
            + a JSON parse of potentially megabytes) and then makes three more
            synchronous DB calls. On the event loop that froze every other
            WebSocket, SSE generator and HTTP request on the worker for the
            duration; run as a unit off-loop it costs one thread hop.

            Everything here either mutates ``messages`` (owned by this
            coroutine, not yet published) or returns a value — no loop-bound
            work, so it is safe on a worker thread.
            """
            # The cwd resolution self-heals the session's project_v2 binding
            # (DB reads, possibly a write) — blocking, so it belongs in this hop.
            working_dir = resolve_working_dir(dict(session))
            resolved = message_resolver.resolve(
                session_id, sdk_session_id, working_dir
            )
            messages = resolved.messages

            # Post-processing: merge profile_id for JSONL-sourced messages
            # (DB messages already include profile_id). Consume the
            # ordered per-content queue so each user message gets its own profile
            # even when the same prompt repeats under a changed profile, and carry
            # that turn's profile onto its assistant/thinking rows (JSONL stores
            # none) so each bubble keeps the profile that produced it instead of
            # re-labelling to the session's CURRENT profile on a switch. Emit both
            # the snake_case and camelCase keys the frontend may read.
            if resolved.source == "jsonl":
                from app.core.cost_utils import attach_turn_profile_ids
                attach_turn_profile_ids(session_id, messages)

            # Attach cost/duration metadata to final assistant messages
            # (cached, O(N) — a cache MISS reads the whole message table).
            from app.core.cost_utils import attach_cost_metadata
            attach_cost_metadata(messages, session_id)

            # Is the session currently streaming (late-joining device)? Busy
            # truth from the durable runs table (v2 core) — a cache miss here is
            # a DB read too.
            from app.core import streaming_status
            is_streaming = streaming_status.has_active_run(session_id)

            # Worktree row for the link enrichment below.
            worktree = (
                database.get_worktree(worktree_id) if worktree_id else None
            )
            return {
                "resolved": resolved,
                "is_streaming": is_streaming,
                "worktree": worktree,
            }

        loaded = await run_sync(_resolve_history_blocking)
        resolved = loaded["resolved"]
        messages = resolved.messages
        is_streaming = loaded["is_streaming"]
        logger.debug(f"Loaded {len(messages)} messages from {resolved.source} for session {session_id}")
        logger.debug(f"Session {session_id} streaming status: {is_streaming}")

        # Enrich session with usage/token data from resolver
        if resolved.usage:
            cache_creation = resolved.usage.get("cache_creation_tokens", 0)
            cache_read = resolved.usage.get("cache_read_tokens", 0)
            last_input = resolved.usage.get("last_input_tokens", 0)

            session["cache_creation_tokens"] = cache_creation
            session["cache_read_tokens"] = cache_read
            session["context_tokens"] = last_input + cache_creation + cache_read

            # Also update total tokens if DB doesn't have them
            if session.get("total_tokens_in", 0) == 0 and session.get("total_tokens_out", 0) == 0:
                session["total_tokens_in"] = resolved.usage.get("total_tokens_in", 0)
                session["total_tokens_out"] = resolved.usage.get("total_tokens_out", 0)

            logger.debug(f"Loaded context tokens for session {session_id}: context={session['context_tokens']}")

        # V2: no live-buffer override for streaming sessions — the persistent
        # chain above is the history, and a late joiner picks up the live tail
        # from the session event feed (SSE). Stale busy state self-heals via
        # the run-lease TTL in the runs table.

        # Add worktree info if session is linked to a worktree. Worktree sessions
        # are always reopenable — we never null worktree_id; worktree_deleted only
        # means "not materialized right now" (recreated on next send). See helper.
        # (The row was read in the off-loop block above.)
        wt_meta = enrich_session_worktree_meta(session, loaded["worktree"])
        if wt_meta:
            session["worktree_id"] = wt_meta["worktree_id"]
            session["worktree_branch"] = wt_meta["worktree_branch"]
            session["worktree_path"] = wt_meta["worktree_path"]
            session["worktree_deleted"] = wt_meta["worktree_deleted"]

        # Build response for late-joiners
        history_response = {
            "type": "history",
            "session_id": session_id,
            "session": client_view(session, viewer=self.api_user_id),
            "messages": messages,
            "isStreaming": is_streaming,
        }
        # Include pending permissions/questions for reconnecting clients
        # When user disconnects and reconnects, they need to see any
        # pending permission requests or user questions that are still
        # waiting for a response from the frontend
        pending_perms = permission_handler.get_pending_requests(session_id)
        pending_qs = user_question_handler.get_pending_questions(session_id)
        if pending_perms:
            history_response["pendingPermissions"] = pending_perms
        if pending_qs:
            history_response["pendingQuestions"] = pending_qs
        # Include queued messages so frontend displays server-side queue. v2:
        # re-source the chips from the durable turns table (same wire shape).
        queued = await run_sync(_v2_queue_view, session_id)
        if queued:
            history_response["queuedMessages"] = queued
        history_response["pending_peer_messages"] = await run_sync(_v2_peer_queue_view, session_id)
        await self.send_json(history_response)

        # Broadcast to other devices that this session was opened
        await sync_engine.broadcast_session_opened(
            session_id=session_id,
            device_id=self.device_id,
            is_new=False  # Resuming existing session
        )

    # ------------------------------------------------------------------
    # handle_watch_session
    # ------------------------------------------------------------------

    async def handle_watch_session(self, data: dict) -> None:
        """Register this socket for sync broadcasts and restore its queue.

        Tabs may share a persistent device ID; registration is socket-specific
        and re-watching on the same socket is idempotent.
        """
        session_id = data.get("session_id")
        logger.debug(f"[watch_session] device={self.device_id} session_id={session_id}")
        if not session_id:
            return
        # Refuse BEFORE registering: ``current_session_id`` is what
        # get_pending_permissions / get_pending_questions read.
        if not await self._may_act_on_session(session_id):
            return
        # Watching streams the chat's live frames and queued messages: the
        # same account check as ``load_session`` (#1877).
        if not await self._authorize_mobile_session(session_id):
            return

        # Invalidate even a same-session re-watch before any registration awaits.
        await self._cancel_queue_watch()

        # Unregister from old session if switching
        if self.current_session_id and self.current_session_id != session_id:
            await sync_engine.unregister_device(self.device_id, self.current_session_id, self.websocket)

        await sync_engine.register_device(self.device_id, session_id, self.websocket)
        self.current_session_id = session_id
        logger.debug(f"Device {self.device_id} watching session {session_id}")

        # Restore the session's queued messages to this
        # device. The frontend resets its queue to [] on every
        # session switch and hydrates session state via HTTP
        # /live, which does NOT carry queue state (it's
        # server-side only). Without this, queued messages
        # vanish from the UI on switch / reconnect even though
        # they remain in the DB and still fire when the turn
        # ends. Mirror the queue_updated event emitted by the
        # queue_message / remove / clear handlers.
        self._queue_watch_task = asyncio.create_task(
            self._hydrate_watch_queue(session_id, self._queue_watch_generation)
        )

    async def _cancel_queue_watch(self) -> None:
        """Invalidate old replies and reap this connection's hydration task."""
        self._queue_watch_generation += 1
        task = self._queue_watch_task
        self._queue_watch_task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _hydrate_watch_queue(self, session_id: str, generation: int) -> None:
        """Read queue state without holding up subsequent inbound frames."""
        epoch = queue_snapshot_epoch(session_id)
        while True:
            revision = epoch.revision
            snapshot = await self._read_watch_queue(session_id)
            # A slow reply must not overwrite a later watch or queue mutation.
            if (self.current_session_id != session_id
                    or self._queue_watch_generation != generation):
                return
            if epoch.revision != revision:
                continue
            # send_json only enqueues: no yield between the epoch check and send.
            await self.send_json({
                "type": "sync",
                "event_type": "queue_updated",
                "session_id": session_id,
                "data": snapshot,
            })
            return

    async def _read_watch_queue(self, session_id: str) -> Dict[str, Any]:
        """Build an owner-checked snapshot for one hydration attempt."""
        return await read_queue_snapshot(session_id)

    # ------------------------------------------------------------------
    # handle_close_session
    # ------------------------------------------------------------------

    async def handle_close_session(self, data: dict) -> None:
        """Handle 'close_session' message type.

        Always replies ``session_closed``; with no session selected there is
        nothing to close and ``session_id`` is null.
        """
        old_session_id = self.current_session_id
        if old_session_id and not await self._may_act_on_session(old_session_id):
            return
        await self._cancel_queue_watch()
        if old_session_id:
            await sync_engine.unregister_device(self.device_id, old_session_id, self.websocket)
            # Broadcast to other devices that this session was closed
            await sync_engine.broadcast_session_closed(
                session_id=old_session_id,
                device_id=self.device_id
            )

            self.current_session_id = None
            logger.debug(f"Device {self.device_id} closed session {old_session_id}")
        # Try to send confirmation, but don't worry if WebSocket is already closed
        # (common when frontend sends close_session right before disconnecting)
        await self.send_json({"type": "session_closed", "session_id": old_session_id})

    # ------------------------------------------------------------------
    # handle_permission_response
    # ------------------------------------------------------------------

    async def handle_permission_response(self, data: dict) -> None:
        """Handle 'permission_response' message type."""
        request_id = data.get("request_id")
        response_session_id = data.get("session_id") or self.current_session_id
        decision = data.get("decision")  # "allow", "deny", or "defer"
        # remember and pattern are ignored when decision == "defer"
        remember = data.get("remember")  # "none", "session", or "profile"
        pattern = data.get("pattern")  # Optional pattern for the rule
        # The scope a watch confirmation's own card showed (permission_handler.scope_was_shown).
        shown_scope = data.get("shown_scope")
        shown_scope = shown_scope if isinstance(shown_scope, str) else None

        if response_session_id and not await self._may_act_on_session(response_session_id, changes=True):
            return

        if request_id and decision and response_session_id:
            eff_remember = remember if decision != "defer" else None
            eff_pattern = pattern if decision != "defer" else None
            if self.api_user_id and eff_remember == "profile":
                # An agent-wide rule is stored per agent and applies to every
                # session on it, the owner's and other keys' included. An API
                # key's remembered answer is kept to its own session instead.
                eff_remember = "session"

            async def as_owner(answer: Any) -> bool:
                """Whether to answer again as the install owner: the resolver
                left the prompt pending for that (``OWNER_CARD_TOOLS``) and this
                socket is the owner's. Asked only then, because for a paired
                device the check may have to reach the account service."""
                return (isinstance(answer, dict) and answer.get("error") == OWNER_NEEDS_CARD
                        and await run_sync(composer_owner, self.trusted_principal))

            owner_device = await self._network_owner(response_session_id)
            if owner_device:
                from app.network import control
                forward = functools.partial(
                    control.answer_permission, owner_device, request_id=request_id, session_id=response_session_id,
                    decision=decision, remember=eff_remember, pattern=eff_pattern,
                    answered_by_device=self.device_id, shown_scope=shown_scope, sender=self._sender)
                try:
                    forwarded = await forward()
                    if await as_owner(forwarded.get("result")):
                        forwarded = await forward(owner_card=True)
                except (control.RunnerUnreachable, control.ControlRefused) as exc:  # maybe-applied: answered once
                    await self.send_json({"type": "error", "session_id": response_session_id, "message": str(exc)})
                    return
                await self.send_json({
                    "type": "permission_response_ack", "session_id": response_session_id,
                    "request_id": request_id, "result": forwarded.get("result"),
                })
                return
            # The prompt is a shared ``pending_interactions`` row — ANY install
            # answers it directly against the table, no cloud_relay. The owning
            # runner's awaiting callback wakes via NOTIFY (or in-process fast
            # path when we ARE the owner). Stamp the answering device.
            if decision == "allow" and shown_scope and not self.api_user_id:
                from app.core import chat_control

                chat_control.acknowledge(self.websocket, response_session_id, request_id, shown_scope)
            respond = functools.partial(
                permission_handler.respond,
                request_id=request_id,
                session_id=response_session_id,
                decision=decision,
                remember=eff_remember,
                pattern=eff_pattern,
                broadcast_func=self.send_json,
                answered_by_device=self.device_id,
                shown_scope=shown_scope,
                sender=self._sender,
            )
            result = await respond()
            if await as_owner(result):
                result = await respond(owner_card=True)
            logger.debug(f"Permission response processed (v2): {result}")
            await self.send_json({
                "type": "permission_response_ack",
                "session_id": response_session_id,
                "request_id": request_id,
                "result": result,
            })
        else:
            await self.send_json({
                "type": "error",
                "message": "Invalid permission response"
            })

    # ------------------------------------------------------------------
    # handle_get_pending_permissions
    # ------------------------------------------------------------------

    async def handle_get_pending_permissions(self, data: dict) -> None:
        """Handle 'get_pending_permissions' message type.

        With no session selected on this socket the reply is empty and its
        ``session_id`` is null.
        """
        if self.current_session_id and not await self._may_act_on_session(self.current_session_id):
            return
        if not self.current_session_id:
            await self.send_json({
                "type": "pending_permissions", "session_id": None,
                "pending": [], "deferred": [],
            })
            return
        # Pending/deferred are read straight from the shared
        # ``pending_interactions`` table, which every install sees — no
        # relay, so the reply is always authoritative (never `stale`).
        await self.send_json({
            "type": "pending_permissions",
            "session_id": self.current_session_id,
            "pending": permission_handler.get_pending_requests(self.current_session_id),
            "deferred": permission_handler.get_deferred_requests(self.current_session_id),
        })

    # ------------------------------------------------------------------
    # handle_requeue_deferred_permissions
    # ------------------------------------------------------------------

    async def handle_requeue_deferred_permissions(self, data: dict) -> None:
        """Handle 'requeue_deferred_permissions' — move deferred requests back to pending."""
        session_id = data.get("session_id") or self.current_session_id
        if not session_id:
            await self.send_json({"type": "error", "message": "No session_id for requeue"})
            return
        if not await self._may_act_on_session(session_id, changes=True):
            return

        requeued_ids = await permission_handler.requeue_deferred(
            session_id=session_id,
            broadcast_func=self.send_json,
        )

        logger.debug(f"Requeued {len(requeued_ids)} deferred permission(s) for {session_id}")

        await self.send_json({
            "type": "permission_queue_update",
            "session_id": session_id,
            "requeued_ids": requeued_ids,
            "remaining_count": permission_handler.get_queue_count(session_id),
        })

    # ------------------------------------------------------------------
    # handle_user_question_response
    # ------------------------------------------------------------------

    async def handle_user_question_response(self, data: dict) -> None:
        """Handle 'user_question_response' message type."""
        request_id = data.get("request_id")
        response_session_id = data.get("session_id") or self.current_session_id
        if response_session_id and not await self._may_act_on_session(response_session_id, changes=True):
            return
        if response_session_id and not await self._authorize_mobile_session(response_session_id):
            return
        answers = data.get("answers", {})
        if not isinstance(answers, dict):
            await self.send_json({"type": "error", "message": "Invalid user question response"})
            return
        # The modal's "X" dismisses without answers, and per-question "Skip"
        # sends the skipped question keys out-of-band (they carry no answer of
        # their own). Both still resolve the pending interaction, so neither may
        # be gated on `answers` being non-empty.
        dismissed = bool(data.get("dismissed"))
        raw_skipped = data.get("skipped")
        skipped = (
            [str(k) for k in raw_skipped if str(k)]
            if isinstance(raw_skipped, list)
            else []
        )

        if response_session_id and request_id and (answers or dismissed or skipped):
            # The question is a shared ``pending_interactions`` row — answer it
            # directly against the table (no cloud_relay); the owning runner's
            # awaiting callback wakes via NOTIFY. Stamp the answering device.
            owner_device = await self._network_owner(response_session_id)
            if owner_device:
                from app.network import control
                try:
                    forwarded = await control.answer_question(
                        owner_device, request_id=request_id, session_id=response_session_id, answers=answers,
                        answered_by_device=self.device_id, dismissed=dismissed, skipped=skipped,
                        person_entered=self._person_entry, sender=self._sender)
                    result = bool(forwarded.get("success"))
                except (control.RunnerUnreachable, control.ControlRefused) as exc:  # maybe-applied: answered once
                    # Still unanswered: this ack brings back the card the UI
                    # closed on the tap, so the owner can try again.
                    logger.warning("Could not deliver question answer %s: %s", request_id, exc)
                    await self.send_json({
                        "type": "user_question_response_ack",
                        "session_id": response_session_id,
                        "request_id": request_id,
                        "success": False,
                        "reason": "relay_offline",
                    })
                    return
            else:
                result = await user_question_handler.respond(
                    request_id=request_id,
                    session_id=response_session_id,
                    answers=answers,
                    answered_by_device=self.device_id,
                    dismissed=dismissed,
                    skipped=skipped,
                    # The owner's own answer to the card is person-entered.
                    person_entered=self._person_entry,
                    sender=self._sender,
                )
            logger.debug(f"User question response processed (v2): {request_id} -> {result}")
            ack = {
                "type": "user_question_response_ack",
                "session_id": response_session_id,
                "request_id": request_id,
                "success": result,
            }
            if not result:
                ack["reason"] = "not_pending"
            await self.send_json(ack)
        else:
            await self.send_json({
                "type": "error",
                "message": "Invalid user question response"
            })

    # ------------------------------------------------------------------
    # handle_get_pending_questions
    # ------------------------------------------------------------------

    async def handle_get_pending_questions(self, data: dict) -> None:
        """Handle 'get_pending_questions' message type.

        With no session selected on this socket the reply is empty and its
        ``session_id`` is null.
        """
        if not self.current_session_id:
            await self.send_json({"type": "pending_questions", "session_id": None, "questions": []})
            return
        if not await self._may_act_on_session(self.current_session_id):
            return
        if not await self._authorize_mobile_session(self.current_session_id):
            return
        # Read from this worker's ``pending_interactions`` table. For a chat
        # that runs on another worker that table is a synced copy, so a row
        # can arrive after this read; the worker then sends the
        # ``session_prompts`` signal (app/network/startup.py) and the open
        # chat asks again.
        await self.send_json({
            "type": "pending_questions",
            "session_id": self.current_session_id,
            "questions": user_question_handler.get_pending_questions(self.current_session_id),
        })

    # ------------------------------------------------------------------
    # handle_tabs_update
    # ------------------------------------------------------------------

    async def handle_tabs_update(self, data: dict) -> None:
        """Handle 'tabs_update' message type."""
        tabs_data = data.get("tabs_data", {})
        await sync_engine.broadcast_tabs_updated(
            user_id=self.user_id,
            tabs_data=tabs_data,
            source_device_id=self.device_id
        )

    # ------------------------------------------------------------------
    # _handle_pong (no-op)
    # ------------------------------------------------------------------

    async def _handle_pong(self, data: dict) -> None:
        """Handle 'pong' message type — keep-alive response, no-op."""
        pass

    # ------------------------------------------------------------------
    # _v2_broadcast_queue — re-source + fan out the queue_updated frame
    # ------------------------------------------------------------------

    async def _v2_broadcast_queue(self, session_id: str, *, remote: bool = False) -> None:
        """Build the queue view from the durable turns table and emit the
        ``queue_updated`` frame both to the other devices (via the sync engine)
        and directly to THIS socket (which is unregistered from the sync engine
        while streaming, so the broadcast alone would not reach it). Same wire
        shape as the legacy ``queued_messages`` path — the frontend is unchanged.

        ``remote``: another worker runs the chat. Its queue is read in the
        background, so a slow or offline owner never holds up this socket.
        """
        # Also invalidate when this socket is not currently registered for sync.
        invalidate_queue_snapshot(session_id)
        if remote:
            from app.network import queue_sync
            queue_sync.refresh_soon(session_id, self.send_json)
            return
        queue = await run_sync(_v2_queue_view, session_id)
        peer_queue = await run_sync(_v2_peer_queue_view, session_id)
        await sync_engine.broadcast_queue_updated(session_id, queue, pending_peer_messages=peer_queue)
        await self.send_json({
            "type": "sync",
            "event_type": "queue_updated",
            "session_id": session_id,
            "data": {"queued_messages": queue, "pending_peer_messages": peer_queue},
        })

    # ------------------------------------------------------------------
    # handle_queue_message
    # ------------------------------------------------------------------

    async def handle_queue_message(self, data: dict) -> Optional[dict]:
        return await self._correlated_send(data, self._handle_queue_message)

    async def _handle_queue_message(self, data: dict) -> Optional[dict]:
        """Handle 'queue_message' — add a message to the server-side queue."""

        content = (data.get("content") or "").strip()
        client_message_id = data.get("client_message_id")
        if client_message_id is not None and not _valid_client_message_id(client_message_id):
            await self.send_json({"type": "error", "message": "Invalid client message id"})
            return
        session_id = data.get("session_id") or self.current_session_id
        profile_id = data.get("profile")
        project_id = data.get("project")

        if not content:
            await self.send_json({"type": "error", "message": "Empty queue content"})
            return
        if not session_id:
            await self.send_json({"type": "error", "message": "No session for queue"})
            return

        if not await self._may_act_on_session(session_id, changes=True):
            return
        if await self._refuse_archived(session_id, "queue"):
            return
        if not await self._authorize_mobile_session(session_id):
            return
        # An omitted profile keeps the session's own agent, written on the turn
        # as handle_query does: a turn naming none is refused when it runs
        # (#1531). Either way the agent passes the same restriction.
        cloud_sess = await run_sync(database.get_session, session_id)
        if not profile_id:
            profile_id = (cloud_sess or {}).get("profile_id")
            if not profile_id:
                await self.send_json({
                    "type": "error", "session_id": session_id,
                    "message": "That agent no longer exists — pick another one.",
                })
                return
        allowed, profile_id = await self._restrict_profile(profile_id, profile_id)
        if not allowed or await self._names_another_agent(cloud_sess, profile_id):
            return

        # V2 placement: the durable queued turn IS the hand-off (see
        # handle_query) — enqueue locally with no kick and wake the owner's
        # claim loop.
        placed_remote = False
        if cloud_sess:
            from app.core import placement as placement_mod
            decision = None
            try:
                decision = await run_sync(
                    placement_mod.resolve_placement, cloud_sess
                )
            except Exception:  # noqa: BLE001 — resolver trouble ⇒ run local
                logger.warning(
                    f"Placement resolution failed for {session_id} — "
                    f"treating as local", exc_info=True,
                )
            if decision is not None and decision.kind == "none":
                await self.send_json({
                    "type": "error",
                    "message": "No capable device online for this session "
                               "— its runner is offline or lacks the "
                               "required capabilities.",
                })
                return
            if (
                decision is not None
                and decision.kind == "runner"
                and decision.runner_id != settings.effective_instance_id
            ):
                placed_remote = True

        # v2 turns cutover: enqueue a durable ``source=queue`` turn instead of a
        # ``queued_messages`` row. ``submit`` kicks the scheduler, which starts it
        # immediately when the session is idle, or leaves it queued behind the
        # live turn (busy-write guard implicit — the unique live index prevents a
        # double-start). The queue_updated frame is re-sourced from the turns
        # table. The enqueue writes run in ONE worker-thread hop
        # (``submit_async``) while the kick still fires on this loop, so it can
        # schedule.
        # Remote-placed: no kick (the owner's claim loop starts it). The agent
        # is concrete either way, so it rides the turn as in handle_query, even
        # when its id is 'claude-code': a turn naming none fails as it starts.
        queue_profile_id = profile_id
        # Transport context, at parity with handle_query: without it a drained
        # queue turn runs with user_id/api_user_id None, so session_runtime skips
        # the attention bump and the AskUserQuestion fanout.
        payload: Dict[str, Any] = owner_words_payload(data.get("owner_words"))
        if self.api_user_id:
            payload["api_user_id"] = self.api_user_id
        if getattr(self, "user_id", None):
            payload["user_id"] = self.user_id
        if placed_remote and not await self._may_send_elsewhere(session_id):
            return
        owner_device = await self._network_owner(session_id) if placed_remote else None
        if owner_device:
            from app.network import control
            try:
                await turn_manager.reactivate_for_send(session_id, "queue", payload)
                submitted = await control.submit_turn(
                    owner_device, session_id, source="queue", prompt=content, profile_id=queue_profile_id,
                    project_id=project_id, payload=payload or None, owner_send=True,
                    command_id=client_message_id, caller=self._caller,
                    person_entered=self._person_entry,  # a composer queue
                    received_at=data.get("_received_at"),
                )
            except control.RunnerUnreachable as exc:  # maybe-applied: _forward_unreachable flags it
                await self._forward_unreachable(session_id, exc)
                return
            except control.ControlRefused as exc:
                await self.send_json({"type": "error", "session_id": session_id, "message": str(exc)})
                return
            await self._v2_broadcast_queue(session_id, remote=True)
            return submitted
        turn_id = await turn_manager.submit_async(
            session_id,
            "queue",
            explicit_permission=True,
            prompt=content,
            profile_id=queue_profile_id,
            project_id=project_id,
            payload=payload or None,
            command_id=client_message_id,
            no_kick=placed_remote,
            caller=self._caller,
            person_entered=self._person_entry,  # a composer queue
            received_at=data.get("_received_at"),
        )
        if placed_remote:
            from app.core import turn_claim
            await run_sync(turn_claim.notify_turns_changed, session_id)
        await self._v2_broadcast_queue(session_id)
        return {"turn_id": turn_id, "session_id": session_id}

    # ------------------------------------------------------------------
    # handle_remove_queued_message
    # ------------------------------------------------------------------

    async def handle_remove_queued_message(self, data: dict) -> None:
        """Handle 'remove_queued_message' — remove a single message from the queue."""
        message_id = data.get("message_id")
        session_id = data.get("session_id") or self.current_session_id

        client_message_id = data.get("client_message_id")
        if not await self._may_act_on_session(session_id, changes=True):
            return
        if client_message_id is not None and not _valid_client_message_id(client_message_id):
            await self.send_json({"type": "error", "session_id": session_id,
                                  "message": "Invalid client message id"})
            return
        from app.core import api_user_scope
        from app.network import control
        session = await run_sync(database.get_session, session_id)
        owner = control.owner_of(session) if session else None
        if owner:
            try:
                response = await control.call(owner, "queue-remove", {
                    "session_id": session_id, "message_id": message_id,
                    "client_message_id": client_message_id,
                    "sender": api_user_scope.call_sender(self.api_user_id),
                })
            except (control.RunnerUnreachable, control.ControlRefused) as exc:  # maybe-applied: removal by id repeats safely
                await self.send_json({"type": "queued_message_removal", "session_id": session_id,
                                      "message_id": message_id, "client_message_id": client_message_id,
                                      "outcome": "unavailable", "verdict": "unavailable",
                                      "message": "Can't reach the worker running this chat. Try cancelling again when it reconnects."})
                return  # Never fence a mirror: only the executor can adjudicate.
            await self.send_json(response["removal"])
            await self._v2_broadcast_queue(session_id, remote=True)
            return
        await self._remove_local_queued_message(data, session_id)

    async def _remove_local_queued_message(self, data: dict, session_id: str) -> None:
        """Owner-only cancellation shared with the authenticated network op."""
        message_id = data.get("message_id")
        client_message_id = data.get("client_message_id")
        if client_message_id:
            logger.info("steer cancel-request session=%s client_id=%s at=%.6f",
                        session_id, client_message_id, time.time())
            # Resolve against durable storage, never a browser's expiring map.
            # A command can only name a row in this authorized session.
            from app.db import session_moves

            withdrawn = await run_sync(session_moves.held_withdrawal, session_id,
                                       command_id=client_message_id)
            if withdrawn:
                await self._send_removal_outcome(
                    session_id, withdrawn["id"], "cancelled", client_message_id=client_message_id,
                )
                return
            from app.core import message_admission
            row = await run_sync(message_admission.cancel_unknown, session_id, client_message_id)
            if row is None:
                await self._send_removal_outcome(
                    session_id, message_id, "cancelled", client_message_id=client_message_id,
                )
                await self._v2_broadcast_queue(session_id)
                return  # Absence is fenced against a delayed enqueue on this owner.
            message_id = row["id"]
        if not message_id:
            return
        row = await run_sync(turns_db.get_turn, message_id)
        if row is not None and row.get("session_id") != session_id:
            await self.send_json({"type": "error", "session_id": session_id,
                                  "message": SESSION_ACCESS_DENIED})
            return
        logger.info(
            "steer cancel-request session=%s row=%s client_id=%s at=%.6f",
            session_id, row.get("id") if row else None,
            row.get("command_id") if row else None, time.time(),
        )
        if session_id and str(message_id).startswith("held-"):
            # A message held for a queued move (#1819): never a turn or a steer.
            from app.core import session_handoff

            removed = await run_sync(session_handoff.drop_held, session_id, message_id)
            # Absence is not proof of delivery. Successful removal records a
            # durable event, which survives deleting the move and worker restart.
            from app.db import session_moves

            withdrawal = await run_sync(session_moves.held_withdrawal, session_id, held_id=message_id)
            await self._v2_broadcast_queue(session_id)
            await self._send_removal_outcome(
                session_id, message_id, "cancelled" if removed or withdrawal else "not_found",
                client_message_id=client_message_id or (withdrawal or {}).get("command_id"),
            )
            return

        # A pending message sent into a busy session is handed to the running
        # turn as a fluid steer straight away, so × has to un-send that steer
        # before it can remove the row — otherwise the model still reads the
        # text at the next tool boundary and answers a message the user took
        # back. Adjudicate first; the engine decides, atomically against its own
        # delivery boundary. ``withdraw`` keeps any concurrent steering pass
        # from handing the row back to the engine before it is aborted below.
        verdict = "not_submitted"
        if session_id:
            from app.core.session_runtime import try_cancel_steer

            verdict = await try_cancel_steer(session_id, message_id, withdraw=True)
        if verdict == "delivered":
            # Too late: the model has the words, so this row is no longer a
            # queue chip to remove — the delivery receipt records it as a user
            # message and absorbs it (or is about to). Removing it here would
            # abort a turn that is already part of the conversation. Just
            # re-broadcast so the client converges on whatever the queue really
            # holds now, and tell the client its × did not take the message back.
            await self._v2_broadcast_queue(session_id)
            await self._send_removal_outcome(session_id, message_id, "already_delivered")
            return

        # v2 turns cutover: ``message_id`` is a turn id (the queue_updated frame
        # emits turn ids as ``id``). Settle it to aborted (kept as history) via
        # the guarded queued->aborted transition; NO scheduler kick fires
        # (removing a chip never starts anything). Re-broadcast from turns.
        removed = await run_sync(turn_manager.remove_queued, message_id)
        outcome = "cancelled"
        if removed is None:
            # The row had already left the queue: absorbed by a steer receipt
            # or started as its own turn (the model has it either way), or it
            # was removed before (a repeated ×).
            row = await run_sync(turns_db.get_turn, message_id)
            if row is None:
                outcome = "not_found"
            elif row.get("state") != "aborted":
                outcome = "already_delivered"
        if session_id:
            await self._v2_broadcast_queue(session_id)
        await self._send_removal_outcome(session_id, message_id, outcome)
        return

    async def _send_removal_outcome(
        self, session_id: Optional[str], message_id: str, outcome: str,
        *, client_message_id: Optional[str] = None,
    ) -> None:
        """Answer a ``remove_queued_message`` with what actually happened.

        ``cancelled``: the message will never reach the model. ``already_delivered``:
        the running turn read it (or it ran as its own turn) before the × landed,
        so it is part of the conversation and the client must show it as sent.
        ``not_found``: this worker knows no such queued message.
        """
        row = await run_sync(turns_db.get_turn, message_id)
        client_message_id = client_message_id or (row.get("command_id") if row else None)
        if not _valid_client_message_id(client_message_id):
            client_message_id = None  # legacy command ids are not client handles
        verdict = "withdrawn" if outcome == "cancelled" else outcome
        logger.info(
            "steer cancel-verdict session=%s row=%s client_id=%s verdict=%s at=%.6f",
            session_id, row.get("id") if row else None, client_message_id,
            verdict, time.time(),
        )
        await self.send_json({
            "type": "queued_message_removal",
            "session_id": session_id,
            "message_id": message_id,
            "client_message_id": client_message_id,
            "outcome": outcome,  # compatibility with clients before #2275
            "verdict": verdict,
        })

    # ------------------------------------------------------------------
    # handle_clear_queued_messages
    # ------------------------------------------------------------------

    async def handle_clear_queued_messages(self, data: dict) -> None:
        """Handle 'clear_queued_messages' — remove all queued messages for a session."""
        session_id = data.get("session_id") or self.current_session_id

        if not session_id:
            return
        if not await self._may_act_on_session(session_id, changes=True):
            return

        if not await self._authorize_mobile_session(session_id):
            return

        if await self._network_owner(session_id):
            # Only the owner can clear its queue: withdraw each message there, as
            # × on every chip does. This mirror's own table is always empty.
            snapshot = await self._read_watch_queue(session_id)
            for row in snapshot.get("queued_messages") or []:
                command = row.get("client_message_id")
                await self.handle_remove_queued_message({
                    "session_id": session_id, "message_id": row.get("id"),
                    "client_message_id": command if _valid_client_message_id(command) else None,
                })
            await self._v2_broadcast_queue(session_id, remote=True)
            return

        # v2 turns cutover: abort every user-visible queued turn (kept as
        # history); the queue view then re-sources to empty. Internal
        # failover/auto_continue/unpark turns are never user queue chips, so they
        # are left untouched.
        #
        # Clearing is × on every chip, so it obeys the same steering rule as
        # ``handle_remove_queued_message``: recall a submitted steer before its
        # row goes (or the model still reads the text), and leave a row the
        # running turn already read for its delivery receipt to absorb.
        from app.core.session_runtime import try_cancel_steer

        for turn in await run_sync(turns_db.get_queued_turns, session_id):
            if turn.get("source") not in _V2_QUEUE_SOURCES:
                continue
            if await try_cancel_steer(session_id, turn["id"]) == "delivered":
                continue
            await run_sync(turn_manager.remove_queued, turn["id"])
        await self._v2_broadcast_queue(session_id)
        return

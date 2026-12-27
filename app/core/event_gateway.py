"""LISTEN/NOTIFY → asyncio fan-out gateway (v2 core).

Bridges a dedicated PostgreSQL ``LISTEN session_events`` connection to
per-session asyncio subscriber queues. The SSE route (``app/api/events.py``)
subscribes ONE queue per session — a shared reader that turns each ``max_seq``
tick into a single DB read plus a single serialization pass, then fans the
resulting frames out to every client on that session.

Session event delivery must never depend on this gateway: the SSE route also polls
``get_max_seq`` on a keepalive timer, so if PostgreSQL is unreachable the
gateway degrades to "no notifies, warnings logged" and the app keeps working.
The listener's dedicated (non-pool) connection runs in an isolated child.
A daemon thread reads bounded shared memory, reconnecting with capped
exponential backoff on any error; no driver call can freeze the worker's GIL.

Typed connector lifecycle messages share this connection. Those messages are
best effort and have no replay after a listener disconnect.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from typing import Callable, Dict, List, Set, Tuple

from app.core.event_listener import NotificationListener
from app.core.config import settings

logger = logging.getLogger(__name__)

LISTEN_CHANNEL = "session_events"
# A replicated row can replace an already-seen seq, including seq 1 (the epoch).
# Preserve this identity-check hint over ordinary max-seq hints in both buffers.
LOG_RECHECK = object()


def _merge_tick(previous, incoming):
    if previous is LOG_RECHECK or incoming is LOG_RECHECK:
        return LOG_RECHECK
    if isinstance(previous, int) and isinstance(incoming, int):
        return max(previous, incoming)
    return previous if not isinstance(previous, int) else incoming


class _TickQueue(asyncio.Queue):
    """One wake hint, not an event log; SSE replays authoritative DB rows.

    Non-integer items are the tail reader's force-refresh sentinel. Keep that
    sentinel over a seq hint in either order so coalescing cannot lose a kick.
    """

    def __init__(self):
        super().__init__(maxsize=1)

    def put_nowait(self, item):
        if self.full():
            previous = super().get_nowait()
            self.task_done()
            item = _merge_tick(previous, item)
        super().put_nowait(item)


class EventGateway:
    """Fan-out from a dedicated PG LISTEN connection to asyncio queues."""

    def __init__(self) -> None:
        # session_id -> set of (loop, queue) pairs.
        self._subscribers: Dict[str, Set[Tuple[object, object]]] = {}
        # At most ONE scheduled callback per subscriber, even if the asyncio
        # loop is stalled while the LISTEN thread receives a burst of notifies.
        self._pending_ticks: dict[object, object] = {}
        # All-sessions listeners: fn(session_id) invoked on every notify tick.
        self._global_listeners: List[Callable[[str], None]] = []
        self._message_listeners: dict[str, list[Callable[[dict], None]]] = {}
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._thread_lock = threading.Lock()
        self._stop = False
        # Set by ``stop()`` to interrupt the reconnect backoff sleep at once, so
        # shutdown/teardown never has to wait out a multi-second backoff hop.
        self._stop_event = threading.Event()
        # True only while a LISTEN connection is established and being polled.
        # Consumers use this to decide whether NOTIFY delivery can be trusted as
        # the *primary* wake path (SSE readers then drop their per-tick poll to a
        # low-frequency correctness re-sync); False means "degraded — poll".
        self._connected = False

    # ------------------------------------------------------------------
    # Subscription management
    # ------------------------------------------------------------------
    def subscribe(self, session_id: str):
        """Register and return a fresh asyncio.Queue for ``session_id``.

        Captures the currently-running loop alongside the queue so the
        listener thread can hand values back thread-safely. Lazily starts the
        listener thread on first use.
        """
        import asyncio

        loop = asyncio.get_running_loop()
        queue = _TickQueue()
        with self._lock:
            self._subscribers.setdefault(session_id, set()).add((loop, queue))
        self._ensure_listener()
        return queue

    def add_global_listener(self, fn: Callable[[str], None]) -> None:
        """Register ``fn(session_id)`` invoked on EVERY notify tick.

        Called from the listener thread, so ``fn`` must be cheap and
        non-blocking (hand real work back to a loop). Idempotent per fn.
        Lazily starts the listener thread (same as subscribe) so global
        listeners tick even before the first SSE subscriber arrives.
        """
        with self._lock:
            if fn not in self._global_listeners:
                self._global_listeners.append(fn)
        self._ensure_listener()

    def remove_global_listener(self, fn: Callable[[str], None]) -> None:
        """Release an owned background consumer during app shutdown."""
        with self._lock:
            if fn in self._global_listeners:
                self._global_listeners.remove(fn)

    def add_message_listener(self, message_type: str, fn: Callable[[dict], None]) -> None:
        """Subscribe to a small typed peer message on the existing DB channel.

        Callbacks run on the gateway thread and must only enqueue bounded work.
        These messages do not wake session/SSE subscribers.
        """
        with self._lock:
            listeners = self._message_listeners.setdefault(message_type, [])
            if fn not in listeners:
                listeners.append(fn)
        self._ensure_listener()

    def remove_message_listener(self, message_type: str, fn: Callable[[dict], None]) -> None:
        with self._lock:
            listeners = self._message_listeners.get(message_type, [])
            if fn in listeners:
                listeners.remove(fn)
            if not listeners:
                self._message_listeners.pop(message_type, None)

    def is_connected(self) -> bool:
        """True while the LISTEN connection is established and being polled.

        Notify delivery is only trustworthy while this holds. Readers that would
        otherwise poll the database on every keepalive tick (``app.api.events``)
        use it to tell "quiet session, notifies healthy" (skip the read) apart
        from "gateway degraded" (keep polling — the documented fallback).
        """
        return self._connected

    def unsubscribe(self, session_id: str, queue) -> None:
        """Remove a subscriber; drop the session key once empty."""
        with self._lock:
            self._pending_ticks.pop(queue, None)
            pairs = self._subscribers.get(session_id)
            if not pairs:
                return
            for pair in list(pairs):
                if pair[1] is queue:
                    pairs.discard(pair)
            if not pairs:
                self._subscribers.pop(session_id, None)

    # ------------------------------------------------------------------
    # Dispatch
    # ------------------------------------------------------------------
    def _dispatch(self, session_id: str, max_seq: object) -> None:
        """Push ``max_seq`` to every queue registered for ``session_id``.

        Tolerates a closed loop (``RuntimeError``) by dropping that subscriber.
        """
        with self._lock:
            pairs = list(self._subscribers.get(session_id, ()))
        for loop, queue in pairs:
            with self._lock:
                if (loop, queue) not in self._subscribers.get(session_id, ()):
                    continue
                if queue in self._pending_ticks:
                    self._pending_ticks[queue] = _merge_tick(self._pending_ticks[queue], max_seq)
                    continue
                self._pending_ticks[queue] = max_seq
            try:
                loop.call_soon_threadsafe(self._flush_tick, session_id, queue)
            except RuntimeError:
                # Loop is closed — drop this subscriber.
                self.unsubscribe(session_id, queue)

    def _flush_tick(self, session_id, queue) -> None:
        with self._lock:
            seq = self._pending_ticks.pop(queue, None)
        if seq is not None:
            queue.put_nowait(seq)

    def subscribed_sessions(self) -> list:
        """The sessions someone is following right now (an open chat)."""
        with self._lock:
            return list(self._subscribers)

    def memory_stats(self) -> dict:
        """Content-free counts, under the same lock as listener mutations."""
        with self._lock:
            return {
                "event_gateway_sessions": len(self._subscribers),
                "event_gateway_subscribers": sum(map(len, self._subscribers.values())),
                "event_gateway_pending_ticks": len(self._pending_ticks),
                "event_gateway_queued_ticks": sum(
                    queue.qsize() for pairs in self._subscribers.values() for _, queue in pairs
                ),
            }

    # ------------------------------------------------------------------
    # Listener thread
    # ------------------------------------------------------------------
    def _ensure_listener(self) -> None:
        """Start the listener thread exactly once (thread-safe)."""
        with self._thread_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop = False
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._listen_loop,
                name="event-gateway-listener",
                daemon=True,
            )
            self._thread.start()

    def _listen_loop(self) -> None:
        backoff = 1.0
        consecutive_failures = 0
        while not self._stop:
            conn = None
            try:
                conn = NotificationListener(settings.get_database_connection())
                established = False
                while not self._stop:
                    payloads, overflow = conn.read()
                    self._connected = conn.connected
                    if self._connected and not established:
                        backoff = 1.0
                        consecutive_failures = 0
                        established = True
                        # Reconnects can lose the last wake too. Check every
                        # held log once, not only when its max_seq increases.
                        overflow = True
                    if overflow:
                        with self._lock:
                            sessions = list(self._subscribers)
                        for sid in sessions:
                            self._dispatch(sid, LOG_RECHECK)
                    for payload in payloads:
                        self._handle_payload(payload)
                    # Keep the fast poll for streams and bursts. Even with no
                    # readers, notice typed messages and child exits in 100 ms.
                    self._stop_event.wait(0.025 if self._subscribers or payloads else 0.1)
            except Exception as e:  # noqa: BLE001 — must never crash the app.
                self._connected = False
                logger.warning(
                    "event gateway listener error (will reconnect): %s", e
                )
                consecutive_failures += 1
                if consecutive_failures == 3:
                    # Without this connection every SSE reader silently
                    # degrades to the keepalive poll, so surface the streak
                    # durably (once — record_error dedups by fingerprint and
                    # never raises; it uses the pool, not this connection).
                    try:
                        from app.db.error_logs import record_error

                        record_error(
                            "backend",
                            "Event gateway LISTEN connection failing "
                            "repeatedly; live SSE delivery degraded to "
                            f"keepalive polling: {e}",
                            logger_name=__name__,
                            context={"consecutive_failures": consecutive_failures},
                        )
                    except Exception:  # noqa: BLE001
                        logger.exception("failed to record gateway error")
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:  # noqa: BLE001
                        pass
                if self._stop:
                    break
                self._sleep(backoff)
                backoff = min(backoff * 2, 30.0)
            finally:
                self._connected = False
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:  # noqa: BLE001
                        pass

    def _handle_payload(self, payload: str) -> None:
        try:
            data = json.loads(payload)
            if not isinstance(data, dict):
                raise ValueError("Notification payload must be an object")
            message_type = data.get("type")
            if message_type is not None:
                if not isinstance(message_type, str):
                    raise ValueError("Notification type must be a string")
                with self._lock:
                    message_listeners = list(self._message_listeners.get(message_type, []))
                for listener in message_listeners:
                    try:
                        listener(data)
                    except Exception:
                        logger.warning("event gateway: typed message listener failed", exc_info=True)
                return
            session_id = data["session_id"]
            max_seq = int(data["max_seq"])
        except (ValueError, TypeError, KeyError):
            logger.warning("event gateway: malformed notify payload: %r", payload)
            return
        with self._lock:
            listeners = list(self._global_listeners)
        for fn in listeners:
            try:
                fn(session_id)
            except Exception:  # noqa: BLE001 — a listener bug must not kill the loop
                logger.warning(
                    "event gateway: global listener failed for %s",
                    session_id, exc_info=True,
                )
        self._dispatch(session_id, LOG_RECHECK if data.get("recheck_log") is True else max_seq)

    def _sleep(self, seconds: float) -> None:
        # Interruptible backoff sleep: ``stop()`` sets ``_stop_event`` to wake
        # this immediately, so shutdown never waits out a full backoff hop.
        # Returns early (does not raise) when stopped.
        self._stop_event.wait(seconds)

    def stop(self, join_timeout: float = 5.0) -> None:
        """Stop the listener thread and join it (tests/shutdown only).

        Idempotent and safe to call when the thread never started. Wakes the
        reconnect-backoff sleep immediately via ``_stop_event`` so the join
        returns promptly. A fresh ``subscribe``/``add_global_listener`` after a
        stop lazily restarts the listener (``_ensure_listener`` clears the flag
        and event)."""
        self._stop = True
        self._stop_event.set()
        self._connected = False
        thread = self._thread
        if thread is not None:
            thread.join(timeout=join_timeout)


_gateway: EventGateway | None = None
_gateway_lock = threading.Lock()


def get_gateway() -> EventGateway:
    """Return the process-wide :class:`EventGateway` singleton."""
    global _gateway
    if _gateway is None:
        with _gateway_lock:
            if _gateway is None:
                _gateway = EventGateway()
    return _gateway

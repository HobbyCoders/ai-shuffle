"""Authenticated invalidation subscribers, shared by HTTP, tools and workers."""
import asyncio
import json
import logging
import threading
from collections import OrderedDict, deque
from uuid import uuid4

from app.core.sync_engine import ConnectionWriter

logger = logging.getLogger(__name__)
_RELAY_TYPE = "user.invalidation"
RECONCILE_SECONDS = 60
# Invalidations only say "refetch", so repeats of one waiting to be sent add nothing.
RELAY_BATCH_SECONDS = 0.1
RELAY_MAX_WAITING = 256


class GlobalEvents:
    def __init__(self):
        self.connections = {}
        self._source = uuid4().hex
        self._loop = None
        self._wake = None
        self._worker = None
        self._reconciler = None
        self._gateway = None
        self._relay_lock = threading.Lock()
        self._relay = OrderedDict()  # (user_type, user_id, message) -> envelope
        self._relay_full = False
        self._seen = OrderedDict()
        self._delivery_lock = threading.Lock()
        self._deliveries = {}

    def start(self):
        """Relay invalidations through the shared DB; snapshots remain authoritative."""
        if self._worker is not None and not self._worker.done():
            return
        from app.core.event_gateway import get_gateway
        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        self._gateway = get_gateway()
        self._gateway.add_message_listener(_RELAY_TYPE, self._receive)
        self._worker = self._loop.create_task(self._send(), name="user-invalidation-relay")
        self._reconciler = self._loop.create_task(self._reconcile(), name="user-invalidation-reconcile")

    @staticmethod
    def _invalidation(message):
        if not isinstance(message, dict):
            return None
        kind = message.get("type")
        if kind == 'sync_reconcile':
            return {'type': kind}
        field = {"preferences_changed": "keys", "resources_changed": "resources"}.get(kind)
        if field:
            values = message.get(field)
            if isinstance(values, list) and 0 < len(values) <= 64 and all(
                isinstance(value, str) and 0 < len(value) <= 256 for value in values
            ):
                return {"type": kind, field: values}
        if kind in {"user_session_created", "user_session_updated", "user_session_deleted", "user_session_cleared", "notification"}:
            # Never put session/notification content on the cross-install bus.
            return {"type": "resources_changed", "resources": ["notifications" if kind == "notification" else "sessions"]}
        return None

    def _receive(self, envelope):
        if not isinstance(envelope, dict):
            return
        if envelope.get("source") == self._source:
            return
        event_id, kind, identity = (envelope.get(key) for key in ("id", "user_type", "user_id"))
        message = envelope.get("message")
        if (not isinstance(event_id, str) or len(event_id) != 32
                or any(c not in '0123456789abcdef' for c in event_id)
                or kind not in {"admin", "api_user", "account", "paired"}
                or (identity is not None and (not isinstance(identity, str) or not 0 < len(identity) <= 2048))
                or not isinstance(message, dict)):
            return
        message = self._invalidation(message)
        if message is None or (message['type'] == 'preferences_changed' and identity is None):
            return
        with self._delivery_lock:
            if event_id in self._seen:
                return
            self._seen[event_id] = None
            if len(self._seen) > 4096:
                self._seen.popitem(last=False)
        self._deliver_local(message, user_type=kind, user_id=identity)

    @staticmethod
    def _notify(envelopes):
        from app.core.event_gateway import LISTEN_CHANNEL
        from app.db.base import get_db
        payloads = [json.dumps(envelope) for envelope in envelopes]
        if any(len(payload.encode("utf-8")) > 7000 for payload in payloads):
            raise ValueError("Invalidation payload exceeds notification budget")
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute("SET LOCAL statement_timeout = '10s'")
            cursor.execute("SELECT pg_notify(%s, payload) FROM unnest(%s::text[]) AS relay(payload)",
                           (LISTEN_CHANNEL, payloads))

    async def _send(self):
        from app.db.async_database import run_sync
        wake = self._wake
        while True:
            await wake.wait()
            wake.clear()
            with self._relay_lock:
                envelopes = list(self._relay.values())
                self._relay.clear()
                self._relay_full = False
            if not envelopes:
                continue
            try:
                # A cancelled to_thread call does not cancel its blocking DB
                # thread. Await each write before submitting another, so an
                # outage cannot accumulate detached connection acquisitions.
                await run_sync(self._notify, envelopes)
            except Exception:
                logger.warning("Cross-install invalidation delivery failed; periodic reconciliation will refresh", exc_info=True)
            # A busy worker changes the same few resources hundreds of times a
            # second: one transaction carries everything that changed meanwhile.
            await asyncio.sleep(RELAY_BATCH_SECONDS)

    async def _reconcile(self):
        # LISTEN/NOTIFY has no replay. Periodic authorized snapshot reads repair
        # lost notifications, listener gaps and overflow without reconnecting
        # healthy sockets or restarting the active session event stream.
        while True:
            await asyncio.sleep(RECONCILE_SECONDS)
            self._reconcile_local()

    def _reconcile_local(self):
        for kind in {connection[0] for connection in self.connections.copy().values()}:
            self._deliver_local({'type': 'sync_reconcile'}, user_type=kind)

    def _enqueue(self, loop, envelope):
        key = (envelope["user_type"], envelope["user_id"], json.dumps(envelope["message"]))
        with self._relay_lock:
            if key in self._relay:
                return
            if len(self._relay) >= RELAY_MAX_WAITING:
                # Once per overflow: a line per lost repeat was itself a database
                # write (error_log), adding load exactly when there was too much.
                warn, self._relay_full = not self._relay_full, True
            else:
                warn, first = False, not self._relay
                self._relay[key] = envelope
                if first:
                    loop.call_soon_threadsafe(self._wake_sender)
        if warn:
            logger.warning("Invalidation queue full; periodic reconciliation will refresh")

    def _wake_sender(self):
        if self._wake is not None:
            self._wake.set()

    def register(self, websocket, user_type, user_id):
        socket_id = uuid4().hex
        loop = asyncio.get_running_loop()
        writer = ConnectionWriter(websocket, label=f"global:{socket_id}")
        self.connections[socket_id] = (user_type, user_id, loop, writer)

        async def reap():
            self.connections.pop(socket_id, None)

        writer.set_on_dead(reap)
        writer.start()
        writer.enqueue(json.dumps({"type": "sync_ready"}))
        return socket_id

    async def unregister(self, socket_id):
        connection = self.connections.pop(socket_id, None)
        with self._delivery_lock:
            self._deliveries.pop(socket_id, None)
        if connection:
            await connection[3].aclose()

    async def shutdown(self):
        if self._gateway is not None:
            self._gateway.remove_message_listener(_RELAY_TYPE, self._receive)
        self._loop = None
        tasks = [task for task in (self._worker, self._reconciler) if task is not None]
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._worker = self._wake = self._reconciler = self._gateway = None
        with self._relay_lock:
            self._relay.clear()
        for socket_id in list(self.connections):
            await self.unregister(socket_id)

    def publish(self, message, *, user_type="admin", user_id=None, relay=True):
        """Deliver here, and tell other installs through the database unless ``relay`` is off."""
        if message.get('type') == 'preferences_changed' and not user_id:
            return  # A preference invalidation always has an exact principal.
        self._deliver_local(message, user_type=user_type, user_id=user_id)
        if not relay:
            return
        invalidation = self._invalidation(message)
        loop = self._loop
        if invalidation is None or loop is None:
            return
        envelope = {"type": _RELAY_TYPE, "id": uuid4().hex, "source": self._source,
                    "user_type": user_type, "user_id": user_id, "message": invalidation}
        if len(json.dumps(envelope).encode('utf-8')) > 7000:
            envelope['message'] = {'type': 'sync_reconcile'}
        try:
            self._enqueue(loop, envelope)
        except RuntimeError:  # the loop closed: this worker is stopping
            pass

    def _deliver_local(self, message, *, user_type="admin", user_id=None):
        # Snapshot under the GIL; registry mutations happen on subscriber loops.
        text = json.dumps(message)
        for socket_id, (kind, identity, loop, writer) in self.connections.copy().items():
            if kind != user_type or (user_id is not None and identity != user_id):
                continue
            if loop.is_closed():
                continue
            with self._delivery_lock:
                queued = self._deliveries.get(socket_id)
                if queued is not None:
                    if len(queued) >= 256:
                        queued.clear()
                        queued.append('{"type":"sync_reconcile"}')
                    elif not queued or queued[-1] != text:
                        queued.append(text)
                    continue
                self._deliveries[socket_id] = deque([text])
            try:
                # At most one pending loop callback per connection, even when
                # synchronous writers flood the loop from multiple threads.
                loop.call_soon_threadsafe(self._flush_local, socket_id)
            except RuntimeError:
                with self._delivery_lock:
                    self._deliveries.pop(socket_id, None)

    def _flush_local(self, socket_id):
        with self._delivery_lock:
            queued = self._deliveries.pop(socket_id, ())
        connection = self.connections.get(socket_id)
        if connection:
            for text in queued:
                connection[3].enqueue(text)

    def preference_changed(self, user_type, user_id, key):
        if key == "theme":
            from app.mcp.computer_use import theme
            theme.changed()
        if not key.startswith("active_session:"):
            self.publish({"type": "preferences_changed", "keys": [key]},
                         user_type=user_type, user_id=user_id)

    def resources_changed(self, *resources, user_type="admin", user_id=None, relay=True):
        self.publish({"type": "resources_changed", "resources": list(resources)},
                     user_type=user_type, user_id=user_id, **({} if relay else {"relay": False}))

    def lifecycle(self, user_id, message, *, user_type=None, relay=True):
        if message.get("type") not in {
            "user_session_created", "user_session_updated", "user_session_deleted",
            "user_session_cleared", "notification",
        }:
            return
        # Managed accounts and direct-paired clients never receive legacy admin
        # payloads; they still need a signal to refetch their authorized lists.
        resource = "notifications" if message["type"] == "notification" else "sessions"
        local_only = {} if relay else {"relay": False}
        for kind in ('account', 'paired'):
            self.resources_changed(resource, user_type=kind, **local_only)
        if user_type in {"admin", "api_user"}:
            self.publish(message, user_type=user_type,
                         user_id=None if user_type == "admin" else user_id, **local_only)
        else:
            # Legacy callers provide an untyped ID (and deleted sessions have
            # no owner row). Never guess a role or disclose their payload.
            resource = "notifications" if message["type"] == "notification" else "sessions"
            for kind in ("admin", "api_user"):
                self.resources_changed(resource, user_type=kind, **local_only)


global_events = GlobalEvents()

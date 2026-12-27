"""Tell online peers that a chat's waiting messages changed.

A message sent to a busy chat waits in the ``turns`` table of the worker that
runs the chat, and those rows never replicate: a mirror must not hold
executable work. The owner announced the change only to its own sockets, so a
chat open on another worker showed the message only once the model had read it.

This is the content-free signal (as ``project_catalog`` for projects): the
owner names the chats whose queue changed, and a peer that has one of them open
re-reads it through ``queue-view`` and pushes the answer to its own sockets. A
chat nobody has open there costs the peer nothing.

Best effort. A peer that is offline reads the queue when a chat is opened or
its page reconnects; an older peer refuses the unknown action and behaves as
before.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable

from app.network import control, engine, transport

logger = logging.getLogger(__name__)

ACTION = "queue-changed"
ANNOUNCE_TIMEOUT = 5.0
#: Rest between two announcements to one peer, so a burst (many agents starting
#: turns at once) travels as one call naming every chat. The first is immediate.
ANNOUNCE_GAP_SECONDS = 0.25
#: Waits before a failed announcement is sent again; after the last it is dropped.
RETRY_DELAYS_SECONDS = (1.0, 3.0, 8.0)
#: Chats named in one announcement.
MAX_SESSIONS = 200
#: Chats remembered as last announced empty.
MAX_EMPTY = 4096

# Everything below is touched only on the app's event loop.
_waiting: dict[str, set[str]] = {}
_senders: dict[str, asyncio.Task] = {}
_announced_empty: set[str] = set()
_dirty: set[str] = set()
_readers: dict[str, asyncio.Task] = {}
_direct: dict[str, set[Callable[[dict[str, Any]], Awaitable[Any]]]] = {}


# ---------------------------------------------------------------------------
# Owner side
# ---------------------------------------------------------------------------

def announce_soon(session_id: str, empty: bool) -> None:
    """Queue an announcement for every online peer; never waits.

    Every turn that starts re-publishes its (usually empty) queue, so an empty
    queue is announced once and then not again until something waited in it.
    """
    ctx = engine.cached_context()
    if ctx is None:
        return
    if not empty:
        _announced_empty.discard(session_id)
    elif session_id in _announced_empty:
        return
    peers = [device for device in transport.online_devices() if device != ctx.device_id]
    if not peers:
        return
    if empty:
        if len(_announced_empty) >= MAX_EMPTY:
            _announced_empty.clear()
        _announced_empty.add(session_id)
    for device_id in peers:
        _waiting.setdefault(device_id, set()).add(session_id)
        if device_id not in _senders:
            # One sender per peer: a slow peer never holds up the others.
            _senders[device_id] = asyncio.create_task(_send(device_id), name="queue-changed")


def note_read(session_id: str) -> None:
    """A peer just read that something waits here: tell it when nothing does."""
    _announced_empty.discard(session_id)


async def _send(device_id: str) -> None:
    failures = 0
    try:
        while waiting := _waiting.pop(device_id, None):
            batch = set(sorted(waiting)[:MAX_SESSIONS])
            if waiting - batch:
                _waiting[device_id] = waiting - batch
            try:
                async with asyncio.timeout(ANNOUNCE_TIMEOUT):
                    await control.call(device_id, ACTION, {"session_ids": sorted(batch)},
                                       timeout=ANNOUNCE_TIMEOUT)
            except control.ControlRefused as exc:
                failures = 0
                logger.debug("Queue change refused by %s: %s", device_id, exc)
            except Exception as exc:  # noqa: BLE001 - a repeat only makes the peer read again
                logger.debug("Queue change not delivered to %s: %s", device_id, type(exc).__name__)
                if failures >= len(RETRY_DELAYS_SECONDS) or device_id not in transport.online_devices():
                    # Given up: the next change of these chats must be told, empty or not.
                    failures = 0
                    _announced_empty.difference_update(batch)
                    continue
                _waiting.setdefault(device_id, set()).update(batch)
                await asyncio.sleep(RETRY_DELAYS_SECONDS[failures])
                failures += 1
                continue
            else:
                failures = 0
            await asyncio.sleep(ANNOUNCE_GAP_SECONDS)
    finally:
        # No await between the last empty check and here, so nothing is left behind.
        _senders.pop(device_id, None)


# ---------------------------------------------------------------------------
# Peer side
# ---------------------------------------------------------------------------

async def handle_changed(body: dict, from_device: str) -> dict:
    """Re-read the named chats that are open here. Answers before reading."""
    from app.core.sync_engine import sync_engine

    session_ids = body.get("session_ids")
    if (not isinstance(session_ids, list) or len(session_ids) > MAX_SESSIONS
            or any(not isinstance(session_id, str) or not session_id for session_id in session_ids)):
        raise ValueError("session_ids must be a list of chat ids")
    for session_id in session_ids:
        if sync_engine.get_device_count(session_id):
            refresh_soon(session_id)
    return {"ok": True}


def refresh_soon(session_id: str, direct: Callable[[dict[str, Any]], Awaitable[Any]] | None = None) -> None:
    """Read the owner's queue and push it to this worker's open copies; never waits.

    ``direct`` also gets the frame: a socket that asked for the change while it
    is not registered for the chat. One reader per chat serves announcements
    and this worker's own forwarded actions alike, reading again when a change
    lands meanwhile, so the last frame sent is never older than the last change.
    """
    if direct is not None:
        _direct.setdefault(session_id, set()).add(direct)
    _dirty.add(session_id)
    if session_id not in _readers:
        _readers[session_id] = asyncio.create_task(_read(session_id), name="queue-changed-read")


async def _read(session_id: str) -> None:
    from app.api.chat_ws_handler import read_queue_snapshot
    from app.core.sync_engine import SyncEvent, sync_engine

    try:
        while session_id in _dirty:
            _dirty.discard(session_id)
            # An unreadable queue is sent as such: the page keeps its bubbles,
            # marks them unconfirmed and asks again.
            snapshot = await read_queue_snapshot(session_id)
            await sync_engine.broadcast_event(SyncEvent(
                event_type="queue_updated", session_id=session_id, data=snapshot))
            for send in list(_direct.get(session_id, ())):
                try:
                    await send({"type": "sync", "event_type": "queue_updated",
                                "session_id": session_id, "data": snapshot})
                except Exception:  # noqa: BLE001 - that socket is gone
                    logger.debug("Queue of %s not sent to its socket", session_id, exc_info=True)
    except Exception:  # noqa: BLE001 - the page still reads the queue when it re-watches
        logger.warning("Could not refresh the queue of %s", session_id, exc_info=True)
    finally:
        _readers.pop(session_id, None)
        _dirty.discard(session_id)
        _direct.pop(session_id, None)


async def stop() -> None:
    """End announcements and reads (the worker network is stopping)."""
    tasks = [*_senders.values(), *_readers.values()]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    # A task cancelled before its first step never reached its own cleanup.
    for state in (_senders, _readers, _waiting, _dirty, _direct, _announced_empty):
        state.clear()

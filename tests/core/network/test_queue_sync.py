"""A message waiting on one worker shows at once in the chat open on another."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.core.sync_engine as sync_module
from app.core import session_runtime, turn_manager
from app.db import database, turns
from app.db import network as store
from app.network import control, engine, queue_sync, transport
from tests.core.network.harness import converge, join
from tests.core.network.test_control import _served_client

SID = "watched-elsewhere"


@pytest.fixture(autouse=True)
async def _clean_queue_sync():
    yield
    await queue_sync.stop()


@pytest.fixture
def engine_with_listener(monkeypatch):
    """A fresh sync engine that announces as the running app's does."""
    fresh = sync_module.SyncEngine()
    monkeypatch.setattr(sync_module, "sync_engine", fresh)
    monkeypatch.setattr(sync_module, "_queue_listener", queue_sync.announce_soon)
    return fresh


async def _settle():
    for _ in range(200):
        if not queue_sync._senders and not queue_sync._readers:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("queue announcements did not settle")


def _queue_frames(socket):
    frames = [json.loads(call.args[0]) for call in socket.send_text.await_args_list]
    return [frame for frame in frames if frame.get("event_type") == "queue_updated"]


async def test_a_message_queued_on_the_owner_reaches_the_chat_open_on_a_peer(
    workers, monkeypatch, engine_with_listener,
):
    """The announcement the owner really sends, handled by the peer, which reads
    the owner's queue over real peer HTTP and pushes it to its open page."""
    owner, viewer = workers("owner"), workers("viewer")
    served = _served_client(monkeypatch, owner)
    with owner.active():
        engine.create_network("Queue sync")
    join(owner, viewer)
    with owner.active():
        database.create_session(session_id=SID, profile_id="default", title="Busy")
        busy = turns.enqueue_turn(SID, "user", prompt="busy")
        turns.start_turn(busy["id"])
        engine.scan_all()
    converge([owner, viewer])
    with viewer.active():
        store.touch_member(owner.device_id, endpoints=[served.base_url])

    monkeypatch.setattr(queue_sync, "ANNOUNCE_GAP_SECONDS", 0)
    monkeypatch.setattr(transport, "online_devices", lambda: {viewer.device_id: 0.1})
    real_call, sent = control.call, []

    async def record(device_id, action, body=None, **kwargs):
        sent.append((device_id, action, body))
        return {"ok": True}

    with owner.active():
        monkeypatch.setattr(control, "call", record)
        waiting = turns.enqueue_turn(SID, "user", prompt="sent from the phone")
        await session_runtime._broadcast_queue_after_start(SID)
        await _settle()
        monkeypatch.setattr(control, "call", real_call)
    assert sent == [(viewer.device_id, "queue-changed", {"session_ids": [SID]})]

    socket = MagicMock(send_text=AsyncMock(), close=AsyncMock())
    with viewer.active():
        await engine_with_listener.register_device("desktop", SID, socket)
        assert await control.handle(sent[0][1], sent[0][2], from_device=owner.device_id) == {"ok": True}
        await _settle()
        await asyncio.sleep(0.05)
        await engine_with_listener.unregister_device("desktop", SID, socket)
        assert turns.get_queued_turns(SID) == []  # the mirror still holds no executable work
    [frame] = _queue_frames(socket)
    assert [(row["id"], row["content"]) for row in frame["data"]["queued_messages"]] == [
        (waiting["id"], "sent from the phone")]
    assert frame["data"]["queue_status"] == "available"
    assert frame["data"]["queue_owner_device_id"] == owner.device_id


async def test_a_turn_forwarded_to_a_busy_chat_is_shown_to_the_owners_own_pages(
    workers, monkeypatch, engine_with_listener,
):
    owner, sender = workers("owner"), workers("sender")
    with owner.active():
        engine.create_network("Queue sync")
    join(owner, sender)
    real_submit = turn_manager.submit_async

    async def submit_without_running(session_id, source, **kwargs):
        return await real_submit(session_id, source, no_kick=True, **kwargs)

    monkeypatch.setattr(turn_manager, "submit_async", submit_without_running)
    monkeypatch.setattr(transport, "online_devices", dict)
    socket = MagicMock(send_text=AsyncMock(), close=AsyncMock())
    with owner.active():
        database.create_session(session_id=SID, profile_id="default", title="Busy")
        busy = turns.enqueue_turn(SID, "user", prompt="busy")
        turns.start_turn(busy["id"])
        await engine_with_listener.register_device("desktop", SID, socket)
        await control.handle("turns", {"session_id": SID, "prompt": "sent from the phone", "source": "user"},
                             from_device=sender.device_id)
        await asyncio.sleep(0.05)
        await engine_with_listener.unregister_device("desktop", SID, socket)
    assert [row["content"] for row in _queue_frames(socket)[-1]["data"]["queued_messages"]] == [
        "sent from the phone"]


async def test_a_chat_nobody_has_open_is_not_read(monkeypatch, engine_with_listener):
    read = AsyncMock()
    monkeypatch.setattr("app.api.chat_ws_handler.read_queue_snapshot", read)
    assert await queue_sync.handle_changed({"session_ids": [SID]}, "owner") == {"ok": True}
    await _settle()
    read.assert_not_awaited()


@pytest.mark.parametrize("body", [{}, {"session_ids": "x"}, {"session_ids": [1]}, {"session_ids": [""]},
                                  {"session_ids": ["s"] * (queue_sync.MAX_SESSIONS + 1)}])
async def test_a_malformed_announcement_is_refused(body):
    with pytest.raises(ValueError):
        await queue_sync.handle_changed(body, "owner")


@pytest.mark.parametrize("own_action_first", [False, True])
async def test_a_change_during_a_read_is_read_again(monkeypatch, engine_with_listener, own_action_first):
    """The last frame a page gets is never older than the last change, whether
    this worker's own forwarded action or an announcement started the read."""
    direct = AsyncMock()
    engine_with_listener.get_device_count = lambda _sid: 1
    engine_with_listener.broadcast_event = AsyncMock()
    reads = []

    async def read(session_id):
        reads.append(session_id)
        if len(reads) == 1:
            await queue_sync.handle_changed({"session_ids": [SID]}, "owner")
        return {"queue_owner_device_id": "owner", "queued_messages": [len(reads)]}

    monkeypatch.setattr("app.api.chat_ws_handler.read_queue_snapshot", read)
    if own_action_first:
        queue_sync.refresh_soon(SID, direct)
    else:
        await queue_sync.handle_changed({"session_ids": [SID]}, "owner")
    await _settle()
    assert len(reads) == 2
    if own_action_first:
        assert direct.await_args.args[0]["data"]["queued_messages"] == [2]
    assert engine_with_listener.broadcast_event.await_args.args[0].data["queued_messages"] == [2]


@pytest.fixture
def announcing(monkeypatch):
    monkeypatch.setattr(engine, "cached_context", lambda: MagicMock(device_id="me"))
    monkeypatch.setattr(transport, "online_devices", lambda: {"me": 0.1, "peer": 0.1})
    monkeypatch.setattr(queue_sync, "ANNOUNCE_GAP_SECONDS", 0)
    monkeypatch.setattr(queue_sync, "RETRY_DELAYS_SECONDS", (0, 0))
    call = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(control, "call", call)
    return call


async def test_an_empty_queue_is_announced_once_until_something_waits(announcing):
    """Every turn start re-publishes its queue: idle chats must not chatter."""
    for empty, calls in ((True, 1), (True, 1), (False, 2), (False, 3), (True, 4), (True, 4)):
        queue_sync.announce_soon(SID, empty)
        await _settle()
        assert announcing.await_count == calls


async def test_an_empty_queue_is_announced_again_after_a_peer_read_a_message(announcing):
    """The message was never announced, but a peer saw it: it must see it go."""
    queue_sync.announce_soon(SID, True)
    await _settle()
    queue_sync.note_read(SID)
    queue_sync.announce_soon(SID, True)
    await _settle()
    assert announcing.await_count == 2


async def test_a_failed_announcement_is_repeated_then_dropped(announcing):
    announcing.side_effect = [control.RunnerUnreachable("blip"), {"ok": True}]
    queue_sync.announce_soon(SID, True)
    await _settle()
    assert announcing.await_count == 2

    announcing.side_effect = control.RunnerUnreachable("down")
    queue_sync.announce_soon(SID, False)
    await _settle()
    assert announcing.await_count == 5  # once, and one per retry delay

    # Never told: the queue is empty again, and that must be announced.
    announcing.side_effect = None
    queue_sync.announce_soon(SID, True)
    await _settle()
    assert announcing.await_count == 6


async def test_an_older_peer_that_refuses_is_not_asked_again(announcing):
    announcing.side_effect = control.ControlRefused("Unknown action")
    queue_sync.announce_soon(SID, False)
    await _settle()
    assert announcing.await_count == 1

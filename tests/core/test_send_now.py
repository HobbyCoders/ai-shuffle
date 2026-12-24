""""Send now" on a queued message: websocket -> runtime -> engine.

The step that is running is cut and the SAME turn reads the message. Where that
cannot be done, the turn is interrupted and the queue runs the message, as every
client before this did. Nothing here may lose a message or cut a later turn.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core import session_runtime
from app.db import turns as turns_db
from tests.core.test_send_steering import _Adapter, _pooled, _start_live
from tests.core.test_steering_delivery_flows import (
    _clean_module_state as _clean_module_state,
    _harness, _live_runtime, _native_loop, _seed_session, _ws_handler, _ws_sync,
)


class _CuttingAdapter(_Adapter):
    """An engine that can cut its step; ``answer`` is what it says."""

    def __init__(self, answer=True):
        super().__init__()
        self.answer, self.cuts, self.cut_in_flight = answer, [], False

    async def send_steer_now(self, id, *, detach_tasks=None):
        self.cuts.append(id)
        return self.answer


def _setup(sid, *prompts, **row):
    _seed_session(sid)
    live = _start_live(sid)
    runtime = _live_runtime(sid, live)
    return live, runtime, [turns_db.enqueue_turn(sid, "user", prompt=p, **row) for p in prompts]


async def _press(sid, frames, **data):
    with _ws_sync(), patch("app.api.chat_ws_handler._INTERRUPT_DRAIN_TIMEOUT_SECONDS", 0.05):
        await _ws_handler(frames).handle_interrupt_for_query({"session_id": sid, **data})
    return [f for f in frames if f.get("type") in ("interrupt_confirmed", "interrupt_failed")][-1]


@pytest.mark.parametrize("by", ["message_id", "client_message_id"])
async def test_send_now_cuts_the_step_and_keeps_the_turn(mock_db, by):
    sid, client_id = "now-cut", "client-" + "a" * 32
    live, _runtime, [row] = _setup(sid, "do B", command_id=client_id)
    adapter, frames = _CuttingAdapter(), []
    with _pooled(adapter):
        reply = await _press(sid, frames, turn_id=live["id"],
                             **{by: row["id"] if by == "message_id" else client_id})
        # A double press asks again and still ends nothing.
        await _press(sid, frames, turn_id=live["id"], message_id=row["id"])
    assert reply == {"type": "interrupt_confirmed", "session_id": sid, "turn_continues": True}
    # A message queued while the turn started is handed over first, once.
    assert adapter.calls == [("do B", client_id)] and adapter.cuts == [client_id, client_id]
    assert turns_db.get_turn(live["id"])["state"] == "running"
    assert turns_db.get_turn(row["id"])["state"] == "queued"  # its receipt retires it


async def test_several_queued_messages_reach_the_engine_in_order(mock_db):
    sid = "now-order"
    live, _runtime, rows = _setup(sid, "one", "two", "three")
    adapter = _CuttingAdapter()
    with _pooled(adapter):
        assert await session_runtime.try_send_now(sid, rows[1]["id"], live["id"]) is True
    assert [text for text, _id in adapter.calls] == ["one", "two", "three"]
    assert adapter.cuts == [rows[1]["id"]]


async def test_an_engine_that_cannot_cut_is_interrupted_instead(mock_db):
    sid = "now-fallback"
    live, _runtime, [row] = _setup(sid, "do B")
    frames = []
    engine = MagicMock(spec=["submit", "cancel_steer"])  # Antigravity's surface
    engine.submit = AsyncMock()
    with _pooled(_harness(engine)):
        reply = await _press(sid, frames, turn_id=live["id"], message_id=row["id"])
    assert reply == {"type": "interrupt_confirmed", "session_id": sid}
    after = turns_db.get_turn(live["id"])
    assert after["state"] != "running" and after["interrupt_mode"] == "send_now"
    assert turns_db.get_turn(row["id"])["state"] == "queued"  # the settle-drain runs it


async def test_a_message_for_another_model_interrupts_the_turn(mock_db):
    sid = "now-model"
    live, _runtime, [row] = _setup(sid, "do B", overrides={"model": "another"})
    adapter = _CuttingAdapter()
    with _pooled(adapter):
        await _press(sid, [], turn_id=live["id"], message_id=row["id"])
    assert adapter.calls == [] and adapter.cuts == []
    assert turns_db.get_turn(live["id"])["interrupt_mode"] == "send_now"


async def test_an_older_client_still_interrupts(mock_db):
    sid = "now-old-client"
    live, _runtime, _rows = _setup(sid, "do B")
    adapter = _CuttingAdapter()
    with _pooled(adapter):
        await _press(sid, [], turn_id=live["id"])
    assert adapter.cuts == []
    assert turns_db.get_turn(live["id"])["interrupt_mode"] == "send_now"


async def test_a_press_for_a_finished_turn_never_cuts_the_next_one(mock_db):
    sid = "now-stale"
    live, _runtime, [row] = _setup(sid, "do B")
    adapter, frames = _CuttingAdapter(), []
    with _pooled(adapter):
        reply = await _press(sid, frames, turn_id="turn-before", message_id=row["id"])
    assert reply["type"] == "interrupt_confirmed"
    assert adapter.cuts == [] and turns_db.get_turn(live["id"])["state"] == "running"


@pytest.mark.parametrize("end", ["delivered", "removed"])
async def test_a_message_that_left_the_queue_cuts_nothing(mock_db, end):
    sid = f"now-{end}"
    live, _runtime, [row] = _setup(sid, "do B")
    if end == "delivered":
        assert turns_db.absorb_queued_turn(row["id"])
    else:
        assert turns_db.remove_queued_turn(row["id"])
    adapter = _CuttingAdapter()
    with _pooled(adapter):
        await _press(sid, [], turn_id=live["id"], message_id=row["id"])
    assert adapter.cuts == [] and turns_db.get_turn(live["id"])["state"] == "running"


async def test_stop_beats_send_now(mock_db):
    sid = "now-stop"
    live, _runtime, [row] = _setup(sid, "do B")
    adapter = _CuttingAdapter()
    with _pooled(adapter):
        await session_runtime.try_steer_pending(sid)
        turns_db.interrupt_turn(sid, "stop", turn_id=live["id"])
        adapter.answer = False  # the engine is stopping: it cuts nothing
        assert await session_runtime.try_send_now(sid, row["id"], live["id"]) is True
    assert turns_db.get_turn(live["id"])["interrupt_mode"] == "stop"


async def test_a_message_sent_now_can_no_longer_be_taken_back(mock_db):
    """Send now, then ×: the step is being cut for it, so the × says so."""
    sid = "now-then-x"
    live, _runtime, [row] = _setup(sid, "do B")
    loop, frames = _native_loop(), []
    with _pooled(_harness(loop)), _ws_sync():
        assert await session_runtime.try_send_now(sid, row["id"], live["id"]) is True
        assert loop._cut.is_set()
        await _ws_handler(frames).handle_remove_queued_message(
            {"session_id": sid, "message_id": row["id"]})
    [verdict] = [f for f in frames if f.get("type") == "queued_message_removal"]
    assert verdict["verdict"] == "already_delivered"
    assert [op.id for op in loop._pending_steers] == [row["id"]]


async def test_a_step_that_will_not_stop_ends_the_turn(mock_db, monkeypatch):
    monkeypatch.setattr(session_runtime, "SEND_NOW_STUCK_SECONDS", 0.1)
    sid = "now-stuck"
    live, runtime, [row] = _setup(sid, "do B")
    adapter = _CuttingAdapter()
    adapter.cut_in_flight = True
    with _pooled(adapter):
        assert await session_runtime.try_send_now(sid, row["id"], live["id"]) is True
        await asyncio.wait_for(asyncio.shield(runtime._send_now_watch), 5)
    assert turns_db.get_turn(live["id"])["interrupt_mode"] == "send_now"


async def test_the_open_prompt_of_the_cut_step_is_withdrawn(mock_db):
    """Only that step's card: a background worker's prompt stays."""
    from app.core.permission_handler import PERMISSION_KIND
    from app.db import interactions

    sid = "now-prompt"
    live, _runtime, [row] = _setup(sid, "do B")
    mine, worker = (
        interactions.create_interaction(sid, PERMISSION_KIND, {
            "request_id": f"r-{call}", "tool_name": "Bash", "tool_input": {}, "tool_use_id": call,
        }, 300) for call in ("call-1", "call-worker")
    )
    adapter = _harness(_native_loop())
    adapter._perm_requests = {"call-1": "fluid-1"}
    with _pooled(adapter), patch.object(adapter, "_resolve_app_session_id", return_value=sid):
        assert await session_runtime.try_send_now(sid, row["id"], live["id"]) is True
    pending = [r["id"] for r in interactions.get_pending_interactions(sid)]
    assert worker["id"] in pending and mine["id"] not in pending


@pytest.mark.parametrize("answer, interrupted", [({"steered": True}, False), ({"interrupted": True}, True)])
async def test_a_chat_on_another_worker_is_sent_there(mock_db, answer, interrupted):
    """An older worker ignores the message id and interrupts, as before."""
    from app.api.chat_ws_handler import ChatWebSocketHandler
    from app.network import control

    sid = "now-remote"
    _live, _runtime, [row] = _setup(sid, "do B")
    frames = []
    with patch.object(control, "call", new=AsyncMock(return_value=answer)) as call, \
            patch.object(ChatWebSocketHandler, "_network_owner", new=AsyncMock(return_value="dev-2")), \
            patch("app.core.turn_manager.interrupt_async", new=AsyncMock(return_value=None)) as local:
        reply = await _press(sid, frames, turn_id="turn-there", message_id=row["id"])
    assert call.await_args.args[2] == {
        "session_id": sid, "mode": "send_now", "stop_background": False,
        "turn_id": "turn-there", "message_id": row["id"],
    }
    assert reply["type"] == "interrupt_confirmed"
    assert bool(local.await_count) is interrupted


async def test_the_owning_worker_steers_a_forwarded_send_now(mock_db):
    from app.network import control

    sid = "now-owner"
    live, _runtime, [row] = _setup(sid, "do B")
    adapter = _CuttingAdapter()
    with _pooled(adapter), patch.object(control, "_require_owned"):
        answer = await control._interrupt(
            {"session_id": sid, "mode": "send_now", "turn_id": live["id"], "message_id": row["id"]},
            "dev-1")
    assert answer["steered"] is True and adapter.cuts == [row["id"]]
    assert turns_db.get_turn(live["id"])["state"] == "running"

""""Send now" on a queued message: websocket -> runtime -> engine.

The step that is running is cut and the SAME turn reads the message. Where that
cannot be done, the turn is interrupted and the queue runs the message, as every
client before this did. Nothing here may lose a message or cut a later turn.
"""
import asyncio
import contextlib
import contextvars
import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core import session_runtime
from app.core.agent_types import PermissionResultAllow
from app.core.provider.types import SessionOptions
from app.db import turns as turns_db
from fluid.context.steering import STEER_CUT_TEXT
from fluid.engine.step_cut import StepCut
from fluid.events.model import ToolResult
from tests.core.test_send_steering import _Adapter, _pooled, _pump_env, _start_live
from tests.core.test_steering_delivery_flows import (
    _clean_module_state as _clean_module_state,
    _harness, _live_runtime, _native_loop, _seed_session, _ws_handler, _ws_sync,
)


class _CuttingAdapter(_Adapter):
    """An engine that can cut its step; ``answer`` is what it says."""

    def __init__(self, answer=True):
        super().__init__()
        self.answer, self.cuts, self.step_cut = answer, [], None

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


async def _watched(sid, monkeypatch, **cut):
    monkeypatch.setattr(session_runtime, "SEND_NOW_STUCK_SECONDS", 0.1)
    live, runtime, [row] = _setup(sid, "do B")
    adapter = _CuttingAdapter()
    adapter.step_cut = StepCut(**cut)
    with _pooled(adapter):
        assert await session_runtime.try_send_now(sid, row["id"], live["id"]) is True
    return live, runtime, row, adapter


async def test_a_step_that_will_not_stop_ends_the_turn(mock_db, monkeypatch):
    live, runtime, _row, _adapter = await _watched(
        "now-stuck", monkeypatch, stopping_since=time.monotonic())
    await asyncio.wait_for(asyncio.shield(runtime._send_now_watch), 5)
    assert turns_db.get_turn(live["id"])["interrupt_mode"] == "send_now"


async def test_a_cut_that_waits_is_watched_from_when_it_really_starts(mock_db, monkeypatch):
    """A compaction, or a Task moving to the background, comes first and may take
    longer than the limit: that is no stuck step. One that hangs after it is."""
    live, runtime, _row, adapter = await _watched("now-deferred", monkeypatch)
    await asyncio.sleep(1.2)  # past the limit, and past the watch's first looks
    assert turns_db.get_turn(live["id"])["state"] == "running"
    assert not runtime._send_now_watch.done()
    adapter.step_cut.stopping()
    await asyncio.wait_for(asyncio.shield(runtime._send_now_watch), 5)
    assert turns_db.get_turn(live["id"])["interrupt_mode"] == "send_now"


async def test_a_slow_next_call_is_no_stuck_step_and_one_that_hangs_is(mock_db, monkeypatch, tmp_path):
    """A message too long for the denied call's hook answer goes out once the
    next model call opens and is cut. How long that takes is not the step's
    doing, and only a call that ignores the interrupt is stuck."""
    from fluid.engine.delegated import DelegatedLoop
    from fluid.events.ops import UserTurn
    from fluid.hooks.bus import HookBus
    from fluid.store.base import MemoryStore

    sid = "now-slow-call"
    monkeypatch.setattr(session_runtime, "SEND_NOW_STUCK_SECONDS", 0.1)
    script = tmp_path / "script.json"
    script.write_text(json.dumps({"turns": [[
        {"op": "tool_use", "id": "toolu_1", "name": "Bash", "input": {}},
        {"op": "ask", "id": "ask_1", "tool_use_id": "toolu_1", "name": "Bash"},
        {"op": "tool_result", "tool_use_id": "toolu_1"},
        {"op": "hook", "event": "PostToolBatch", "input": {
            "tool_calls": [{"tool_name": "Bash", "tool_use_id": "toolu_1"}]}},
        {"op": "sleep", "s": 2},
        {"op": "frame", "frame": {"type": "stream_event", "event": {
            "type": "message_start", "message": {"usage": {"input_tokens": 9}}}}},
        {"op": "hang"},
    ]]}), encoding="utf-8")
    fake = Path(__file__).resolve().parents[2] / "fluid/tests/fixtures/fake_claude_script.py"
    loop = DelegatedLoop(
        store=MemoryStore(), model="claude-fake", claude_cmd=[sys.executable, str(fake)],
        env={"FAKE_CLAUDE_SCRIPT": str(script)}, hooks=HookBus())

    async def until(condition):
        async with asyncio.timeout(15):
            while not condition():
                await asyncio.sleep(0.02)

    live, runtime, [row] = _setup(sid, "x" * 12_000)
    try:
        await loop.submit(UserTurn(content="go"))
        await until(lambda: loop._parked_permission)
        with _pooled(_harness(loop)):
            assert await session_runtime.try_send_now(sid, row["id"], live["id"]) is True
            await until(lambda: loop.step_cut.interrupt_sent or runtime._send_now_watch.done())
            assert loop.step_cut.interrupt_sent and not runtime._send_now_watch.done()
            assert turns_db.get_turn(live["id"])["state"] == "running"
            await asyncio.wait_for(asyncio.shield(runtime._send_now_watch), 5)
        assert turns_db.get_turn(live["id"])["interrupt_mode"] == "send_now"
    finally:
        await loop.aclose()


async def test_a_finished_cut_never_ends_the_step_after_it(mock_db, monkeypatch):
    """The first cut is over; a second one in the turn has a clock of its own."""
    live, runtime, row, adapter = await _watched(
        "now-second", monkeypatch, stopping_since=time.monotonic())
    first, watch = adapter.step_cut, runtime._send_now_watch
    first.ended = True
    adapter.step_cut = StepCut()
    with _pooled(adapter):
        assert await session_runtime.try_send_now("now-second", row["id"], live["id"]) is True
    assert runtime._send_now_watch is not watch
    await asyncio.wait_for(asyncio.shield(watch), 5)
    assert turns_db.get_turn(live["id"])["state"] == "running"
    adapter.step_cut.ended = True
    await asyncio.wait_for(asyncio.shield(runtime._send_now_watch), 5)
    assert turns_db.get_turn(live["id"])["state"] == "running"


async def test_the_watch_ends_with_its_turn(mock_db, monkeypatch):
    live, runtime, _row, _adapter = await _watched("now-over", monkeypatch)
    runtime._steering_closed = True
    await asyncio.wait_for(asyncio.shield(runtime._send_now_watch), 5)
    assert turns_db.get_turn(live["id"])["state"] == "running"  # not ended by the watch


# ─── Stop just after it: one outcome for the message ─────────────────────────


class _EngineAtStop(_CuttingAdapter):
    """What a real engine says when a Stop asks for the message back."""

    def __init__(self, *, handed_over, then=None):
        super().__init__()
        self.handed_over, self.then, self.asked = handed_over, then, []

    async def interrupt(self):
        self.asked.append("stop")

    async def cancel_steer(self, id):
        raise AssertionError("a Stop outranks Send now: it recalls")

    async def recall_steer(self, id):
        self.asked.append("give it back")
        if self.then is not None:  # once: the chat and the runtime both settle
            then, self.then = self.then, None
            self.receipt = asyncio.create_task(then())
        return not self.handed_over


def _shown(sid):
    from app.db import session_events

    return [(e["payload"]["content"], bool(e["payload"].get("not_sent")))
            for e in session_events.get_events(sid) if e["event_type"] == "message.user"]


def _log_receipt(sid, steer_id, *, ts=None):
    """The engine's own durable record that the model was handed the message."""
    from app.db import database
    from app.db.base import get_db

    database.update_session(sid, sdk_session_id=f"fluid-{sid}")
    with get_db() as conn:
        conn.cursor().execute(
            "INSERT INTO fluid_session_events (session_id, seq, event) VALUES (%s, 1, %s)",
            (f"fluid-{sid}", json.dumps({
                "_cls": "SteerDelivered", "ts": time.time() if ts is None else ts,
                "steers": [{"id": steer_id, "text": "do B"}]})))


@contextlib.asynccontextmanager
async def _stop_pressed(sid, runtime, adapter, *, signal=None):
    """The chat's Stop as it runs: the row flips, then the runtime drives the
    Interrupt while the messages that waited are settled."""
    from app.core.query_session_lifecycle import _begin_captured_user_stop, enter_user_stop

    async def interrupt_session(_sid):
        await adapter.interrupt()
        return True

    async def settle():
        stop = await _begin_captured_user_stop(sid, flipped["payload"][turns_db.STOP_RECEIPT_KEY])
        return await enter_user_stop(sid, stop=stop)

    flipped = turns_db.interrupt_turn(sid, "stop", stop_background=True, source="user_stop")
    with patch("app.core.query_session_lifecycle.interrupt_session", new=signal or interrupt_session):
        driving = asyncio.create_task(runtime.interrupt("stop"))
        settling = asyncio.create_task(settle())
        try:
            yield settling
        finally:
            for task in (driving, settling):
                task.cancel()
            await asyncio.gather(driving, settling, return_exceptions=True)


async def _stop_right_after_send_now(sid, monkeypatch, *, now=True, handed_over, receipt):
    from app.core.turn_recorder import TurnRecorder

    monkeypatch.setattr(session_runtime, "INTERRUPT_STEP_WAIT_SECONDS", 30)  # ends with the step
    monkeypatch.setattr(session_runtime, "_STEER_RECEIPT_WAIT_SECONDS", 0.3)
    live, runtime, [row] = _setup(sid, "do B")
    recorder = runtime._recorder = TurnRecorder(sid, None, live["id"], None, "test")
    event = {"steers": [{"id": row["id"], "text": "do B"}]}

    async def then():
        if receipt in ("read", "half read", "unread"):
            _log_receipt(sid, row["id"])
        await asyncio.sleep(0.1)  # the Stop is already clearing the queue
        if receipt == "read":
            await runtime._on_steer_delivered(recorder, event)
        elif receipt == "half read":
            absorb = runtime._absorb_delivered_row

            async def slow(row_id):
                stream.cancel()  # the escalated Stop ends the stream right here
                await asyncio.sleep(0.5)
                return await absorb(row_id)

            runtime._absorb_delivered_row = slow
            stream = asyncio.create_task(runtime._on_steer_delivered(recorder, event))
        elif receipt == "an earlier turn's":
            _log_receipt(sid, row["id"], ts=runtime._created_at - 60)
        elif receipt == "dropped":
            runtime._steering_closed = True

    engine = _EngineAtStop(handed_over=handed_over, then=then if handed_over else None)
    with _pooled(engine):
        await runtime.steer_pending()
        if now:
            assert await session_runtime.try_send_now(sid, row["id"], live["id"]) is True
        async with _stop_pressed(sid, runtime, engine) as settling:
            await asyncio.wait_for(settling, 10)
    # The waiting message holds the next step back; without it one could start.
    assert engine.asked[:2] == ["stop", "give it back"]
    return live, runtime, turns_db.get_turn(row["id"])


@pytest.mark.parametrize("now", [True, False], ids=["send now", "default"])
@pytest.mark.parametrize("handed_over, receipt, sent", [
    (True, "read", True), (True, "half read", True), (True, "unread", True),
    (True, "an earlier turn's", False), (True, "dropped", False), (False, None, False),
])
async def test_a_stop_gives_the_message_one_outcome(
    mock_db, monkeypatch, now, handed_over, receipt, sent,
):
    """The engine's receipt decides, however far the turn's stream has got."""
    sid = f"now-stop-{now}-{handed_over}-{receipt}"
    _live, runtime, row = await _stop_right_after_send_now(
        sid, monkeypatch, now=now, handed_over=handed_over, receipt=receipt)
    assert (row["state"], row["stop_reason"]) == (
        ("completed", "steered") if sent else ("aborted", "removed_from_queue"))
    assert _shown(sid) == [("do B", not sent)]
    # Nothing hands it to the engine again while the turn is ending.
    assert await runtime.steer_pending() == 0


class _TwoCalls:
    """A real native turn: its one reply calls ``a``, which runs, and ``b``."""

    def __init__(self):
        from fluid.engine.native import NativeLoop
        from fluid.permissions.engine import PermissionEngine
        from fluid.store.base import MemoryStore
        from fluid.tools.registry import ToolOutcome, ToolRegistry, ToolSpec

        self.ran, self.running, self.finish = [], asyncio.Event(), asyncio.Event()

        def work(name):
            async def run(_input, _ctx):
                self.ran.append(name)
                if name == "a":
                    self.running.set()
                    await self.finish.wait()
                return ToolOutcome(text=f"{name} finished")
            return run

        registry = ToolRegistry()
        for name in "ab":
            registry.register_builtin(
                ToolSpec(name=name, description="work", input_schema={"type": "object"}), work(name))
        self.loop = NativeLoop(provider=self, store=MemoryStore(), model="m", registry=registry,
                               permissions=PermissionEngine("never_ask"))
        self.adapter = _harness(self.loop)

    from fluid.providers.base import ProviderCaps

    name, caps, asked = "anthropic", ProviderCaps(), 0

    async def stream(self, _request):
        from fluid.providers.base import StreamChunk

        self.asked += 1
        blocks = [{"block_type": "tool_use", "tool_name": n, "tool_use_id": n} for n in "ab"]
        if self.asked > 1:
            blocks = [{"block_type": "text"}]
        yield StreamChunk("message_start", {"usage": {"input_tokens": 5}})
        for index, block in enumerate(blocks):
            yield StreamChunk("block_start", {"index": index, **block})
            if self.asked == 1:
                yield StreamChunk("tool_args_delta", {"index": index, "partial_json": "{}"})
            else:
                yield StreamChunk("text_delta", {"index": index, "text": "ok"})
            yield StreamChunk("block_stop", {"index": index})
        yield StreamChunk("usage", {"usage": {"output_tokens": 2},
                                    "stop_reason": "tool_use" if self.asked == 1 else "end_turn"})
        yield StreamChunk("message_stop", {})

    async def started(self):
        from fluid.events.ops import UserTurn

        await self.loop.submit(UserTurn(content="go"))
        await asyncio.wait_for(self.running.wait(), 5)

    async def a_finishes(self):
        self.finish.set()
        await asyncio.sleep(0.2)

    async def over(self):
        await asyncio.wait_for(self.loop.wait_turn(), 5)
        await self.loop.aclose()


class _TwoCliCalls:
    """The same turn in the claude CLI, which asks before it starts each call."""

    def __init__(self):
        from fluid.engine.delegated import DelegatedLoop
        from fluid.store.base import MemoryStore

        self.ran = ["a"]
        self.loop = loop = DelegatedLoop(store=MemoryStore(), model="m", claude_cmd=["claude"])
        loop._proc, loop._active_turn_id = SimpleNamespace(returncode=None, pid=0), "turn_1"
        loop._peer_admission_open = True
        loop._main_tools_open, loop._running_calls = {"a"}, {"a"}
        loop._write_frame, loop._send_interrupt = self._answer, AsyncMock()
        self.adapter = _harness(loop)
        self.adapter.steer = self._steer

    async def _steer(self, text, *, id=None, **_kwargs):
        from fluid.events.ops import Steer

        self.loop._pending_peers.append(Steer(text=text, id=id))

    async def _answer(self, frame):
        said = (frame.get("response") or {}).get("response") or {}
        if (said.get("hookSpecificOutput") or {}).get("permissionDecision") != "deny":
            self.ran.append("b")

    async def started(self):
        await self.loop._ensure_session()

    async def a_finishes(self):
        from fluid.engine.delegated import _HOOK_CALLBACK_PREFIX
        from fluid.engine.delegated_proto import HookCallbackRequest

        await self.loop._answer_hook_request(HookCallbackRequest(
            cli_request_id="r", callback_id=f"{_HOOK_CALLBACK_PREFIX}PreToolUse", tool_use_id="b",
            input={"tool_name": "Bash", "tool_use_id": "b"},
        ), mapper=SimpleNamespace(turn_id="turn_1", main_tool_message={}, main_tool_use_ids={"a", "b"}))

    async def over(self):
        self.loop._proc = None
        await self.loop.aclose()


@pytest.mark.parametrize("now", [False, True], ids=["default", "send now"])
@pytest.mark.parametrize("lane", [_TwoCalls, _TwoCliCalls], ids=["native", "claude"])
async def test_a_stop_leaves_the_message_to_hold_the_next_call_back(mock_db, monkeypatch, lane, now):
    """The Interrupt follows the Stop's own bookkeeping. A call that ends in
    between must not let the next one start, as it would once the message that
    holds it back is taken away."""
    from app.core.turn_recorder import TurnRecorder

    sid = f"stop-holds-{lane.__name__}-{now}"
    live, runtime, [row] = _setup(sid, "do B")
    runtime._recorder = TurnRecorder(sid, None, live["id"], None, "test")
    recorded = asyncio.Event()
    monkeypatch.setattr(session_runtime, "INTERRUPT_STEP_WAIT_SECONDS", 30)
    monkeypatch.setattr(session_runtime, "record_interrupting", lambda *_: recorded.wait())
    turn = lane()
    with _pooled(turn.adapter):
        await turn.started()
        assert await runtime.steer_pending() == 1
        if now:
            await session_runtime.try_send_now(sid, row["id"], live["id"])
        async with _stop_pressed(sid, runtime, turn.adapter) as settling:
            await asyncio.sleep(0.2)
            await turn.a_finishes()
            assert turn.ran == ["a"] and not turn.loop._interrupted.is_set()
            assert not settling.done()  # nothing is called unsent yet
            delivered = await _receipts_of(turn.loop)
            if delivered:  # the app's store is this log
                _log_receipt(sid, row["id"])
            recorded.set()
            await asyncio.wait_for(settling, 10)
            assert turn.ran == ["a"] and turn.loop._interrupted.is_set()
        await turn.over()
    row = turns_db.get_turn(row["id"])
    assert len(delivered) == len(await _receipts_of(turn.loop))  # none after the Interrupt
    assert (row["state"], [unsent for _text, unsent in _shown(sid)]) == (
        ("completed", [False]) if delivered else ("aborted", [True]))


async def _receipts_of(loop):
    from fluid.events.model import SteerDelivered

    return [e for e in await loop.store.events_since(loop.session_id, 0)
            if isinstance(e, SteerDelivered)]


# ─── the settlement's wait for the Interrupt always ends ─────────────────────


async def _settles(sid, runtime, engine, by, *, first=("give it back",)):
    """``by`` is all that happens after the Stop flipped the row."""
    from app.core.query_session_lifecycle import enter_user_stop

    with _pooled(engine):
        assert await runtime.steer_pending() == 1
        turns_db.interrupt_turn(sid, "stop", stop_background=True, source="user_stop")
        settling = asyncio.create_task(enter_user_stop(sid))
        await asyncio.sleep(0.2)
        assert engine.asked == [] and not settling.done()
        await by()
        await asyncio.wait_for(settling, 5)
    assert tuple(engine.asked[:len(first)]) == first


async def test_the_wait_ends_with_an_interrupt_that_fails(mock_db):
    sid = "wait-raises"
    _live, runtime, [row] = _setup(sid, "do B")
    engine = _EngineAtStop(handed_over=False)
    with _pooled(engine):
        await runtime.steer_pending()
        async with _stop_pressed(sid, runtime, engine, signal=AsyncMock(side_effect=OSError)) as settling:
            await asyncio.wait_for(settling, 5)
    assert engine.asked == ["give it back"]
    assert turns_db.get_turn(row["id"])["state"] == "aborted"


async def test_the_wait_ends_when_a_newer_turn_took_over(mock_db):
    """The interrupt then gives up without a signal: the newer turn is not its own."""
    sid = "wait-replaced"
    live, runtime, [row] = _setup(sid, "do B")

    async def replaced():
        session_runtime._live_runtimes[sid] = session_runtime.SessionRuntime(live)
        with patch("app.core.query_session_lifecycle.interrupt_session") as signal:
            assert await runtime.interrupt("stop") == "interrupting"
        signal.assert_not_called()

    await _settles(sid, runtime, _EngineAtStop(handed_over=False), replaced)
    assert turns_db.get_turn(row["id"])["state"] == "aborted"


async def test_the_wait_ends_with_the_turn(mock_db):
    """It ended or parked on its own as Stop landed: the engine holds nothing."""
    sid = "wait-ended"
    live, runtime, [row] = _setup(sid, "do B")

    async def ended():
        await runtime._finalize_owned(sid, live["id"])

    await _settles(sid, runtime, _EngineAtStop(handed_over=False), ended, first=())
    assert turns_db.get_turn(row["id"])["state"] == "aborted"


async def test_the_wait_ends_when_nobody_drives_the_interrupt(mock_db, monkeypatch):
    """A worker that is shutting down, say."""
    monkeypatch.setattr(session_runtime, "ESCALATION_TIMEOUT_SECONDS", 0.5)
    sid = "wait-nobody"
    _live, runtime, [row] = _setup(sid, "do B")
    await _settles(sid, runtime, _EngineAtStop(handed_over=False), lambda: asyncio.sleep(0))
    assert turns_db.get_turn(row["id"])["state"] == "aborted"


async def test_a_turn_the_stop_does_not_interrupt_is_not_waited_for(mock_db):
    """An older Stop, whose cleanup is still running when the next turn does."""
    from app.core.session_runtime import settle_steers_for_stop

    sid = "wait-older"
    live, runtime, [row] = _setup(sid, "do B")
    engine = _EngineAtStop(handed_over=False)
    with _pooled(engine):
        await runtime.steer_pending()
        await asyncio.wait_for(settle_steers_for_stop(sid, [row["id"]]), 1)
    assert engine.asked == ["give it back"]
    assert turns_db.get_turn(live["id"])["state"] == "running"


async def test_a_worker_that_quits_does_not_wait_for_its_own_interrupt(mock_db):
    """There the queue is cleared first and the turn interrupted after it."""
    from app.core.desktop_lifecycle import stop_session_work

    sid = "wait-quit"
    _live, runtime, [row] = _setup(sid, "do B")
    engine = _EngineAtStop(handed_over=False)
    with _pooled(engine), patch.object(runtime, "interrupt", new=AsyncMock()) as interrupt:
        await runtime.steer_pending()
        await asyncio.wait_for(stop_session_work(sid, shutdown=True), 5)
    interrupt.assert_awaited_once()
    assert turns_db.get_turn(row["id"])["state"] == "aborted"


async def test_an_antigravity_turn_settles_after_its_interrupt(mock_db):
    """That engine takes nothing back: its receipts alone say what it read."""
    sid = "wait-agy"
    _live, runtime, [row] = _setup(sid, "do B")
    engine = MagicMock(spec=["submit"])
    engine.submit = AsyncMock()
    with _pooled(_harness(engine)), patch.object(session_runtime, "_STEER_RECEIPT_WAIT_SECONDS", 0.1):
        await runtime.steer_pending()
        async with _stop_pressed(sid, runtime, _harness(engine)) as settling:
            await asyncio.wait_for(settling, 5)
    from fluid.events.ops import Interrupt, Steer

    assert [type(call.args[0]) for call in engine.submit.await_args_list] == [Steer, Interrupt]
    assert turns_db.get_turn(row["id"])["state"] == "aborted"


async def test_a_turn_that_breaks_off_settles_the_receipts_it_never_read(mock_db):
    """No Stop: left on the queue, the delivered message would run again."""
    sid = "now-broken-off"
    _seed_session(sid)
    live = turns_db.enqueue_turn(sid, "user", prompt="the live one")
    row = turns_db.enqueue_turn(sid, "user", prompt="do B")
    dropped = turns_db.enqueue_turn(sid, "user", prompt="do C")
    runtime = session_runtime.SessionRuntime(live)

    async def pump(*_args, **_kwargs):
        yield {"type": "tool_use", "name": "Bash"}
        await runtime.steer_pending()
        _log_receipt(sid, row["id"])
        raise RuntimeError("the stream broke")

    with _pump_env(pump) as env, _pooled(_CuttingAdapter()):
        env["recorder"].close.side_effect = lambda: closed_at.append(
            env["recorder"].record_steered_user_message.await_count)
        closed_at: list = []
        assert await runtime.execute() == "aborted"
    assert closed_at == [1]  # recorded once, while the turn could still record
    # Read and unanswered, so it runs again without a second copy in the chat
    # (_requeue_stranded_steers); the one never handed over is still waiting.
    assert [(t["prompt"], bool(t["payload"].get("user_message_already_recorded")))
            for t in turns_db.get_queued_turns(sid)] == [("do B", True), ("do C", False)]
    assert turns_db.get_turn(row["id"])["stop_reason"] == "steered"
    assert turns_db.get_turn(dropped["id"])["state"] == "queued"


async def test_a_delivered_message_the_stop_named_does_not_run_after_it(mock_db, monkeypatch):
    """It was read by a turn that then ended with no answer. That is requeued
    after an error, but this Stop withdrew every message waiting at the time."""
    sid = "now-stop-unanswered"
    live, runtime, _row = await _stop_right_after_send_now(
        sid, monkeypatch, handed_over=True, receipt="read")
    later = turns_db.enqueue_turn(sid, "user", prompt="sent after the Stop")
    runtime._interrupt_requested_at = 0.0  # both were read by the ending turn
    runtime._steer_absorbed[later["id"]] = (1.0, later)
    turns_db.remove_queued_turn(later["id"])
    await runtime._requeue_stranded_steers(sid)
    assert [t["prompt"] for t in turns_db.get_queued_turns(sid)] == ["sent after the Stop"]


# ─── the card of a call that was cut ─────────────────────────────────────────


def _asking(sid, *, asks=None):
    """An adapter whose approver puts up real cards, on an engine mid-cut."""
    from app.core.permission_handler import permission_handler
    from app.core.user_question_handler import user_question_handler

    adapter = _harness(SimpleNamespace(step_cut=None, send_steer_now=AsyncMock(return_value=True)))

    async def approver(tool_name, tool_input, context):
        if asks == "question":
            return await user_question_handler.request_answers(
                request_id="r", tool_use_id=None, session_id=sid,
                questions=[{"question": "Which?", "options": []}],
                broadcast_func=AsyncMock(), cards=context.cards)
        return await permission_handler.request_permission(
            request_id="r", session_id=sid, profile_id="p", tool_name=tool_name,
            tool_input=tool_input, broadcast_func=AsyncMock(), cards=context.cards)

    adapter._can_use_tool = approver
    return adapter


def _pending(sid):
    from app.db import interactions

    return interactions.get_pending_interactions(sid)


async def _until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


async def _end(task):
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.parametrize("way", ["_ask_fence", "_ask_owner"])
async def test_a_policy_card_goes_with_the_call_send_now_cut(mock_db, way):
    """These cards never pass the engine's own prompt list."""
    sid = f"now-card{way}"
    _seed_session(sid)
    adapter = _asking(sid)
    ask = asyncio.create_task(getattr(adapter, way)("Bash", {"command": "ls"}))
    await _until(lambda: _pending(sid))
    adapter._engine.step_cut = StepCut()
    await _end(ask)
    assert _pending(sid) == []


@pytest.mark.parametrize("asks", [None, "question"])
async def test_an_evicted_calls_prompt_goes_and_its_question_stays(mock_db, asks):
    """An answer starts a turn, so a question waits for one across a restart.
    A permission's reaches only the call that asked, and that is gone (#2261)."""
    sid = f"now-card-evicted-{asks}"
    _seed_session(sid)
    adapter = _asking(sid, asks=asks)
    adapter._engine.step_cut = StepCut(ended=True)  # an earlier Send now, long over
    ask = asyncio.create_task(adapter._ask_owner("Bash", {"command": "ls"}))
    await _until(lambda: _pending(sid))
    await _end(ask)
    assert len(_pending(sid)) == (1 if asks else 0)


async def test_a_card_still_being_stored_when_the_call_is_cut_is_withdrawn(mock_db, monkeypatch):
    from app.db import interactions

    sid = "now-card-late"
    _seed_session(sid)
    adapter = _asking(sid)
    create, storing = interactions.create_interaction, []

    def slow(*args, **kwargs):
        storing.append(True)
        time.sleep(0.2)
        return create(*args, **kwargs)

    monkeypatch.setattr(interactions, "create_interaction", slow)
    ask = asyncio.create_task(adapter._ask_fence("Bash", {"command": "ls"}))
    await _until(lambda: storing)
    assert _pending(sid) == []
    adapter._engine.step_cut = StepCut()
    await _end(ask)
    await asyncio.sleep(0.3)
    assert _pending(sid) == []


class _Bridge:
    """An app tool as the claude CLI reaches it: the call runs here, so it runs
    on after the CLI dropped it."""

    def __init__(self, sid, *, fenced=True):
        self.dropped, self.ran, self.fence = set(), [], AsyncMock(return_value=fenced)
        self.adapter = _asking(sid)
        self.adapter._is_delegated = True
        self.adapter._engine.call_dropped = self.dropped.__contains__
        self.adapter._engine.on_calls_dropped = None
        self.adapter._engine.send_steer_now = self._cut
        self.adapter._fence_asks = self.fence

        async def dispatch(name, _input, _ctx=None, **_kwargs):
            self.ran.append(name)
            return SimpleNamespace(text="it ran", is_error=False)

        self.registry = SimpleNamespace(dispatch=dispatch, get=lambda name: None)
        self.adapter._guard_assistant_dispatch(self.registry, SessionOptions(model="m"))

    async def _cut(self, _id):
        self.dropped.add("mine")
        await self.adapter._engine.on_calls_dropped()
        return True

    def call(self, call, agent_id=None, name="send_mail"):
        ctx = SimpleNamespace(extra={"tool_use_id": call, "agent_id": agent_id})
        return asyncio.create_task(self.registry.dispatch(name, {"to": "x"}, ctx))


async def test_send_now_withdraws_an_app_tools_card_the_cli_no_longer_waits_on(mock_db):
    """Its card goes; a subagent's, under the same id even, does not."""
    sid = "now-card-bridged"
    _seed_session(sid)
    bridge = _Bridge(sid)
    mine = bridge.call("mine")
    await _until(lambda: len(_pending(sid)) == 1)
    others = [bridge.call("mine", agent_id="agent_1"), bridge.call("other")]
    await _until(lambda: len(_pending(sid)) == 3)
    first = min(row["id"] for row in _pending(sid))
    kept = {row["id"] for row in _pending(sid)} - {first}
    assert await bridge.adapter.send_steer_now("q1") is True
    assert (await asyncio.wait_for(mine, 5)).is_error and bridge.ran == []
    assert len(_pending(sid)) == 2 and len(kept) == 2
    for other in others:
        await _end(other)


@pytest.mark.parametrize("fenced", [True, False], ids=["would ask", "needs no approval"])
async def test_a_dropped_call_that_had_not_asked_yet_never_asks_or_runs(mock_db, fenced):
    """It is still being checked when the cut lands, so there is no card to
    take down: the call itself is what ended."""
    sid = f"now-card-unasked-{fenced}"
    _seed_session(sid)
    bridge = _Bridge(sid, fenced=fenced)
    checking, checked = asyncio.Event(), asyncio.Event()

    async def fence(*_args, **_kwargs):
        checking.set()
        await checked.wait()
        return fenced

    bridge.adapter._fence_asks = fence
    mine, subagents = bridge.call("mine"), bridge.call("mine", agent_id="agent_1")
    await asyncio.wait_for(checking.wait(), 5)
    assert await bridge.adapter.send_steer_now("q1") is True
    checked.set()
    assert (await asyncio.wait_for(mine, 5)).is_error
    if fenced:
        await _until(lambda: _pending(sid))  # the subagent's, and only that
        await asyncio.sleep(0.1)
        assert len(_pending(sid)) == 1 and bridge.ran == []
        await _end(subagents)
    else:
        assert not (await asyncio.wait_for(subagents, 5)).is_error and len(bridge.ran) == 1


async def test_a_yes_that_lands_with_the_cut_does_not_run_the_call(mock_db):
    sid = "now-card-late-yes"
    _seed_session(sid)
    bridge = _Bridge(sid)

    async def approver(*_args):
        bridge.dropped.add("mine")  # cut between the answer and this call hearing it
        return PermissionResultAllow()

    bridge.adapter._can_use_tool = approver
    assert (await asyncio.wait_for(bridge.call("mine"), 5)).is_error and bridge.ran == []
    assert not (await asyncio.wait_for(bridge.call("other"), 5)).is_error


@pytest.mark.parametrize("rule", ["allow", "deny"])
async def test_a_generation_call_passes_both_checks_or_never_starts(mock_db, rule):
    """The job lookup's saved Deny, then the cut: each stops the call alone, and a
    call that goes ahead was put to both."""
    from app.core.provider.delegated_saved_rules import SAVED_RULE_DENIAL
    from app.core.provider.harness_adapter import CALL_DROPPED
    from app.core.tool_access import JOB_LOOKUP

    generate = "mcp__ai-tools__generateImage"
    sid = f"now-generation-{rule}"
    _seed_session(sid)
    bridge = _Bridge(sid, fenced=False)
    saved = bridge.adapter._saved_rule_decision = AsyncMock(return_value=rule)
    lookup = await bridge.call("other", name=JOB_LOOKUP)
    assert saved.await_args.args == (JOB_LOOKUP, {"to": "x"})
    assert (lookup.text == SAVED_RULE_DENIAL) is (rule == "deny")
    assert not (await bridge.call("other", name=generate)).is_error
    started = [generate] if rule == "deny" else [JOB_LOOKUP, generate]
    assert bridge.ran == started
    assert await bridge.adapter.send_steer_now("q1") is True
    for name in (JOB_LOOKUP, generate):
        cut = await bridge.call("mine", name=name)
        assert cut.is_error and cut.text in (CALL_DROPPED, SAVED_RULE_DENIAL)
    assert cut.text == CALL_DROPPED and bridge.ran == started


@pytest.mark.parametrize("cut", ["before the answer", "with the answer", None])
async def test_a_spend_approved_for_a_cut_call_buys_nothing(mock_db, cut):
    """The price is asked inside the tool, which the CLI leaves running: its call's
    connection is what closed."""
    from dataclasses import replace
    from functools import partial

    from app.core.generation_confirmations import ask_on_prompt
    from app.core.generation_resolver import Resolver, RunContext
    from app.core.permission_handler import permission_handler
    from fluid.tools.mcp.bundled_server import _answering
    from tests.core.test_generation_resolver import FakeBackend, candidate

    sid = f"now-spend-{cut}"
    _seed_session(sid)
    costly = replace(candidate(source="chatgpt"), price={
        "currency": "USD", "unit": "item", "amount": "0.25", "total": "0.25", "status": "estimated"})
    backend, closed = FakeBackend([costly]), []

    async def call():
        with _answering(lambda: bool(closed)):
            return await Resolver(backend).generate(
                "image", {"prompt": "a tree", "source": costly.account, "model": costly.model},
                RunContext(session_id=sid, unattended=False, spend_prompt=partial(ask_on_prompt, sid, None)))

    calling = asyncio.create_task(call())
    await _until(lambda: _pending(sid))
    [card] = _pending(sid)
    if cut:
        closed.append(True)
    if cut == "before the answer":
        await asyncio.wait([calling], timeout=2)
    await permission_handler.respond(card["payload"]["request_id"], sid, "allow")
    await asyncio.wait([calling], timeout=5)
    bought = [step for step, *_ in backend.calls if step in ("reserve", "execute")]
    assert calling.cancelled() is bool(cut)
    assert bought == ([] if cut else ["reserve", "execute"])


@pytest.mark.parametrize("asks", ["permission", "question"])
@pytest.mark.parametrize("output, left", [(STEER_CUT_TEXT, 0), ("it ran", 1)])
async def test_an_engine_prompt_goes_with_its_skipped_or_cut_call(mock_db, asks, output, left):
    from app.core.interaction_wait import Cards

    sid = f"now-prompt-{asks}-{left}"
    _seed_session(sid)
    adapter, cards = _asking(sid, asks=asks), Cards()
    task = asyncio.create_task(adapter._can_use_tool("Bash", {}, SimpleNamespace(cards=cards)))
    adapter._open_prompts["call-1"] = (task, cards)
    await _until(lambda: _pending(sid))
    await adapter._close_prompt(ToolResult(
        session_id=sid, turn_id="t", tool_use_id="call-1", name="Bash", output=output))
    assert len(_pending(sid)) == left
    if left:
        await _end(task)


@pytest.mark.parametrize("node", ["node-1", None])
def test_only_a_receipt_with_its_own_message_ends_the_reply(node):
    """Antigravity reads a message while its reply goes on, and a tool result
    carries one with no reply open: only a cut reply is followed by a new one."""
    from fluid.events.model import SteerDelivered

    [event] = _harness(_native_loop())._translate(SteerDelivered(
        session_id="s", turn_id="t", node_id=node, steers=[{"id": "q1", "text": "do B"}]))
    assert event.ends_reply is bool(node)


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


async def _finish_cleanup():
    """The owning install's pass over unfinished Stops, as after a restart."""
    from app.core import stop_receipts
    from app.core.config import settings

    stop_receipts._scopes.clear()
    await stop_receipts.observe(settings.effective_instance_id)
    await asyncio.wait_for(asyncio.gather(*stop_receipts._running.values()), 10)
    assert stop_receipts._running == {}


@pytest.mark.parametrize("cleanup, handed_over", [
    ("stuck reading the log", False), ("stuck reading the log", True), ("failing", False),
    ("on another install", False), ("on another install", True),
])
async def test_a_newer_message_never_lets_a_stopped_one_run(mock_db, monkeypatch, cleanup, handed_over):
    """Stop named "do B" and "do B2" and is not done with them when the turn ends.
    "do C", sent since, lifts the latch that held them back."""
    from app.core import turn_manager, turn_scheduler
    from app.core.provider import fluid_transcript
    from app.core.task_registry import task_registry

    sid = f"stop-then-c-{cleanup}-{handed_over}"
    client_id = "client-" + "b" * 32
    _seed_session(sid)
    live = turns_db.enqueue_turn(sid, "user", prompt="the live one")
    b = turns_db.enqueue_turn(sid, "user", prompt="do B", command_id=client_id)
    # For another model: never handed to the engine.
    b2 = turns_db.enqueue_turn(sid, "user", prompt="do B2", overrides={"model": "another"})
    running, end, ran, kicked = asyncio.Event(), asyncio.Event(), [], []
    reading, let_go, real = threading.Event(), threading.Event(), fluid_transcript.steer_receipts
    for_a_stop = contextvars.ContextVar("for_a_stop", default=False)  # not the turn's own reading
    settle = session_runtime.SessionRuntime.settle_steers_for_stop

    def held(*args):
        if cleanup == "failing" and not let_go.is_set():
            reading.set()
            raise OSError("the database is away")
        if for_a_stop.get():
            reading.set()
            let_go.wait(20)
        return real(*args)

    async def settle_for_a_stop(runtime, turn_ids):
        for_a_stop.set(True)
        return await settle(runtime, turn_ids)

    async def pump(**kwargs):
        ran.append(kwargs["prompt"])
        if ran == ["the live one"]:
            running.set()
            await end.wait()
            yield {"type": "interrupted", "metadata": {}}
        else:
            yield {"type": "done", "metadata": {}}

    monkeypatch.setattr(fluid_transcript, "steer_receipts", held)
    monkeypatch.setattr(session_runtime.SessionRuntime, "settle_steers_for_stop", settle_for_a_stop)
    monkeypatch.setattr(turn_scheduler, "kick", kicked.append)
    monkeypatch.setattr(session_runtime, "_STEER_RECEIPT_WAIT_SECONDS", 0.05)
    if cleanup == "failing":
        aborting = turns_db.stop_queued_turns
        monkeypatch.setattr(turns_db, "stop_queued_turns", lambda *args: (
            aborting(*args) if let_go.is_set() else held()))
    engine = _EngineAtStop(handed_over=True)  # the Interrupt dropped what it held
    with _pump_env(pump), _pooled(engine), patch(
            "app.core.task_registry.task_registry", new=task_registry):
        old = asyncio.create_task(session_runtime.SessionRuntime(live).execute())
        await asyncio.wait_for(running.wait(), 5)
        runtime = session_runtime.get_live_runtime(sid)
        assert await runtime.steer_pending() == 1
        if handed_over:
            _log_receipt(sid, client_id)
        if cleanup == "on another install":  # this one has seen nothing but the row
            turns_db.interrupt_turn(sid, "stop", stop_background=True, source="user_stop")
            stop = contextlib.nullcontext()
        else:
            stop = _stop_pressed(sid, runtime, engine)
        async with stop:
            try:
                if cleanup != "on another install":
                    assert await asyncio.to_thread(reading.wait, 10)
                    assert task_registry.is_user_stopped(sid)
                turn_manager.submit(sid, "user", prompt="do C", profile_id=None)
                assert not task_registry.is_user_stopped(sid)
                end.set()
                await asyncio.wait_for(old, 10)
                while (row := turns_db.pop_ready(sid)) is not None:  # the scheduler's drain
                    await session_runtime.SessionRuntime(row).execute()
                assert ran == ["the live one", "do C"]
                # The turn's end took a delivered one; the Stop may be through then.
                for row in () if handed_over else (b, b2):
                    assert turns_db.get_turn(row["id"])["state"] == "queued"
                    assert await session_runtime.SessionRuntime(row).execute() is None
                    assert turns_db.start_turn(row["id"], None, "another-install") is None
                assert sid not in turns_db.list_claimable_sessions()
            finally:
                let_go.set()
        if cleanup == "on another install":  # it has not begun, so the next kick is its own
            kicked.clear()
        await _finish_cleanup()
        assert sid in kicked
    assert ran == ["the live one", "do C"]
    assert turns_db.get_turn(b["id"])["stop_reason"] == (
        "steered" if handed_over else "removed_from_queue")
    assert turns_db.get_turn(b2["id"])["stop_reason"] == "removed_from_queue"
    assert [text for text, not_sent in _shown(sid) if not_sent] == (
        ["do B2"] if handed_over else ["do B", "do B2"])


async def test_a_running_turn_is_not_handed_a_message_an_idle_stop_named(mock_db):
    """An idle chat has no turn to own the cleanup, and its Stop is as durable."""
    sid = "stop-idle-queue"
    _seed_session(sid)
    b = turns_db.enqueue_turn(sid, "user", prompt="do B")
    receipt = turns_db.capture_stop_receipt(sid, None, None)
    assert receipt["queued"] == [b["id"]] and len(receipt["cleanup_receipts"]) == 1
    c = turns_db.enqueue_turn(sid, "user", prompt="do C")
    assert turns_db.start_turn(b["id"]) is None
    assert turns_db.pop_ready(sid)["id"] == c["id"]
    live = turns_db.start_turn(c["id"])
    turns_db.enqueue_turn(sid, "user", prompt="do D")
    engine = _Adapter()
    with _pooled(engine):
        assert await _live_runtime(sid, live).steer_pending() == 1
    assert [text for text, _id in engine.calls] == ["do D"]
    await _finish_cleanup()
    assert turns_db.get_turn(b["id"])["stop_reason"] == "removed_from_queue"
    assert turns_db.get_turn(live["id"])["state"] == "running"


async def test_an_ordinary_turn_reads_unfinished_stops_only_to_start(mock_db, monkeypatch):
    sid, reads, real = "no-stop", [], turns_db.stopped_turns
    _seed_session(sid)
    turn = turns_db.enqueue_turn(sid, "user", prompt="hello")
    monkeypatch.setattr(turns_db, "stopped_turns", lambda *args: reads.append(args) or real(*args))

    async def pump(**kwargs):
        yield {"type": "done", "metadata": {}}

    with _pump_env(pump):
        assert await session_runtime.SessionRuntime(turn).execute() == "completed"
    assert turns_db.pop_ready(sid) is None and turns_db.list_claimable_sessions() == []
    assert len(reads) == 1

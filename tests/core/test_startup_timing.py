"""Performance receipts must be driven by the real query producer, not fixtures alone."""
import logging
from contextlib import ExitStack
from unittest.mock import AsyncMock

import pytest



@pytest.mark.asyncio
async def test_query_producer_reports_only_reached_stages(tmp_path, caplog):
    from app.core import query_engine as qe
    from app.core.provider.events import ResultMessage
    from tests.core.engine_harness import collect
    from tests.core.query_engine_flow_harness import engine_patches, fresh_adapter

    with caplog.at_level(logging.INFO, logger="app.core.startup_timing"), ExitStack() as stack:
        adapter = fresh_adapter([ResultMessage(subtype="success")])
        engine_patches(stack, cwd=str(tmp_path), adapter=adapter)
        await collect(qe._stream_to_websocket_impl("private prompt marker", "timing-session", "claude-code"))
    records = [r.getMessage() for r in caplog.records if r.name == "app.core.startup_timing"]
    assert [r.split("stage=")[1].split()[0] for r in records] == [
        "options_built", "adapter_ready", "submitted", "first_event",
    ]
    assert all("private prompt marker" not in r for r in records)
    adapter.send_query.assert_awaited_once()

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="app.core.startup_timing"), ExitStack() as stack:
        adapter = fresh_adapter([])
        adapter.send_query = AsyncMock(side_effect=RuntimeError("send failed"))
        engine_patches(stack, cwd=str(tmp_path), adapter=adapter)
        await collect(qe._stream_to_websocket_impl("hi", "timing-session", "claude-code"))
    records = [r.getMessage() for r in caplog.records if r.name == "app.core.startup_timing"]
    assert [r.split("stage=")[1].split()[0] for r in records] == ["options_built", "adapter_ready"]


async def _queue_line(tmp_path, caplog, turn, claimed):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from unittest.mock import patch

    from app.core import query_engine as qe
    from app.core.provider.events import ResultMessage
    from app.core.startup_timing import StepTimer
    from tests.core.engine_harness import collect
    from tests.core.query_engine_flow_harness import engine_patches, fresh_adapter

    runtime = SimpleNamespace(
        turn_id=turn["id"], turn=turn, _claimed_turn=claimed, dispatch_steps=StepTimer(),
        dispatch_entered_at=datetime.now(timezone.utc),
    )
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="app.core.startup_timing"), ExitStack() as stack:
        engine_patches(stack, cwd=str(tmp_path), adapter=fresh_adapter([ResultMessage(subtype="success")]))
        stack.enter_context(patch("app.core.session_runtime.get_live_runtime", return_value=runtime))
        await collect(qe._stream_to_websocket_impl(
            "hi", "timing-session", "claude-code", loop_guard_turn=turn))
    return next(r.getMessage() for r in caplog.records
                if r.name == "app.core.startup_timing" and "stage=options_built" in r.getMessage())


@pytest.mark.asyncio
async def test_queue_receipt_drops_admit_and_kick_for_an_absorbed_parked_send(tmp_path, caplog):
    """A follow-up absorbed into a turn parked ten minutes ago runs under the
    parked row and its old created_at: that age is not startup delay."""
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    fresh = {"id": "turn-new", "created_at": now - timedelta(milliseconds=200),
             "started_at": now - timedelta(milliseconds=50), "payload": {}}
    line = await _queue_line(tmp_path, caplog, fresh, claimed=fresh)
    assert "queue_parts=admit:" in line and ",kick:" in line and "dispatch:" in line

    parked = {"id": "turn-parked", "created_at": now - timedelta(minutes=10),
              "started_at": now - timedelta(milliseconds=50),
              "payload": {"continued_turn": True}}
    line = await _queue_line(tmp_path, caplog, parked, claimed={"id": "turn-followup"})
    assert "admit:" not in line and "kick:" not in line
    assert "queue_parts=dispatch:" in line and "dispatch_parts=" in line
    # A wake that the runtime claimed as this very row is still a continuation.
    line = await _queue_line(tmp_path, caplog, parked, claimed=parked)
    assert "admit:" not in line and "kick:" not in line


def test_parts_and_details_ride_the_next_mark_only(caplog):
    from app.core.startup_timing import StepTimer, TurnStartupTiming

    ticks = iter([0.0, 0.010, 0.030, 0.035, 0.100])
    timing = TurnStartupTiming("s", "t", clock=lambda: next(ticks))
    timing.part("profile")                      # 10 ms
    timing.part("session")                      # 20 ms
    timing.detail("queue", {"admit": 12.0})
    with caplog.at_level(logging.INFO, logger="app.core.startup_timing"):
        timing.mark("options_built")            # at 35 ms
        timing.mark("adapter_ready")
    first, second = (r.getMessage() for r in caplog.records)
    assert first.endswith("parts=profile:10.0,session:20.0 queue_parts=admit:12.0")
    assert "parts=" not in second and second.endswith("stage_ms=65.000")

    steps = iter([0.0, 0.002, 0.005, 0.009])
    timer = StepTimer(clock=lambda: next(steps))
    timer.step("store")
    timer.step("leg")
    timer.step("store")
    assert timer.steps == pytest.approx({"store": 6.0, "leg": 3.0})


def test_queue_parts_reads_the_row_clock():
    from datetime import datetime, timedelta, timezone

    from app.core.startup_timing import queue_parts

    created = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
    started = created + timedelta(milliseconds=150)
    now = started + timedelta(milliseconds=40)
    assert queue_parts({"created_at": created, "started_at": started}, now=now) == pytest.approx(
        {"admit": 150.0, "dispatch": 40.0})
    # Naive and ISO strings read as UTC; missing or unreadable stamps are absent.
    naive = {"created_at": created.replace(tzinfo=None).isoformat(), "started_at": "junk"}
    assert queue_parts(naive, now=now) == {}
    assert queue_parts({"started_at": started.replace(tzinfo=None)}, now=now) == pytest.approx({"dispatch": 40.0})
    assert queue_parts(None) == {}


def _delta(text, kind="text", parent=None):
    from app.core.provider.events import StreamEvent
    return StreamEvent(uuid="u", session_id="s", parent_tool_use_id=parent, event={
        "type": "content_block_delta", "index": 0, "delta": {"type": f"{kind}_delta", kind: text}})


def _block(kind, parent=None):
    from app.core.provider.events import StreamEvent
    return StreamEvent(uuid="u", session_id="s", parent_tool_use_id=parent, event={
        "type": "content_block_start", "index": 0, "content_block": {"type": kind}})


def _usage(cached, fresh, written=0, **extra):
    from app.core.provider.events import AssistantMessage
    return AssistantMessage(content=[], model="m", usage={
        "input_tokens": fresh, "cache_read_input_tokens": cached,
        "cache_creation_input_tokens": written, **extra})


async def _visible_lines(tmp_path, caplog, messages, *, partial=True, **boundaries):
    from app.core import query_engine as qe
    from app.core.provider.events import ResultMessage, SystemMessage
    from tests.core.engine_harness import collect
    from tests.core.query_engine_flow_harness import engine_patches, fresh_adapter

    caplog.clear()
    init = SystemMessage(subtype="init", data={"session_id": "sdk", "model": "m"})
    script = [init, *messages, ResultMessage(subtype="success")]
    with caplog.at_level(logging.INFO, logger="app.core.startup_timing"), ExitStack() as stack:
        bounds = engine_patches(stack, cwd=str(tmp_path), adapter=fresh_adapter(script), **boundaries)
        bounds.options.include_partial_messages = partial
        await collect(qe._stream_to_websocket_impl("private prompt marker", "timing-session", "claude-code"))
    return [dict(part.split("=", 1) for part in r.getMessage().split()[1:]) for r in caplog.records
            if "stage=first_visible" in r.getMessage()]


@pytest.mark.asyncio
async def test_first_visible_is_the_answer_not_the_start_up_frame(tmp_path, caplog):
    from app.core.provider.events import AssistantMessage, StreamEvent, TextBlock

    alive = StreamEvent(uuid="u", session_id="s", event={"type": "provider_alive", "signal": "x"})
    # An opened block draws nothing until its content arrives: thinking the
    # provider withholds never does.
    nothing = [alive, _delta("  "), _delta("subagent", parent="t"), _block("tool_use", parent="t"),
               _block("thinking"), _delta("", "thinking"), _block("tool_use"),
               AssistantMessage(content=[TextBlock("subagent")], model="m", parent_tool_use_id="t")]
    assert await _visible_lines(tmp_path, caplog, nothing) == []

    line, = await _visible_lines(tmp_path, caplog, [
        *nothing, _block("thinking"), _delta("hm", "thinking"), _delta("secret answer"),
        _usage(0, 0), _usage(900, 60, 40), _delta("more"), _usage(5, 5)])
    assert line["block"] == "thinking" and float(line["block_ms"]) <= float(line["text_ms"])
    assert (line["cache_read"], line["input"]) == ("900", "1000")
    assert (line["since"], line["lane"], line["process"]) == ("start", "delegated", "new")
    assert "secret" not in caplog.text and "private" not in caplog.text

    # A provider's guess is not a count.
    line, = await _visible_lines(tmp_path, caplog, [_delta("answer"), _usage(0, 9, usage_estimated=True)])
    assert "input" not in line and "block" not in line


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [True, False])
async def test_first_visible_keeps_the_first_block_of_a_text_first_turn(tmp_path, caplog, partial):
    from app.core.provider.events import AssistantMessage, StreamEvent, TextBlock, ToolUseBlock

    tool_input = StreamEvent(uuid="u", session_id="s", event={
        "type": "content_block_delta", "index": 1,
        "delta": {"type": "input_json_delta", "partial_json": "{"}})
    answer = [_delta("answer"), _usage(5, 5), _block("tool_use"), tool_input] if partial else [
        AssistantMessage(content=[TextBlock("answer")], model="m"),
        AssistantMessage(content=[ToolUseBlock("t", "Read", {})], model="m")]
    line, = await _visible_lines(tmp_path, caplog, answer, partial=partial)
    assert line["block"] == "tool_use" and float(line["text_ms"]) <= float(line["block_ms"])


@pytest.mark.asyncio
async def test_first_visible_ignores_thinking_the_non_partial_path_never_sends(tmp_path, caplog):
    from app.core.provider.events import AssistantMessage, TextBlock, ThinkingBlock

    thinking = AssistantMessage(content=[ThinkingBlock("hm")], model="m")
    assert await _visible_lines(tmp_path, caplog, [thinking], partial=False) == []
    line, = await _visible_lines(tmp_path, caplog, [
        thinking, AssistantMessage(content=[TextBlock("answer")], model="m")], partial=False)
    assert "text_ms" in line and "block" not in line


@pytest.mark.asyncio
@pytest.mark.parametrize("block", [("Read", {}), ("Task", {"subagent_type": "helper", "prompt": "p"})])
async def test_first_visible_counts_a_tool_or_subagent_card(tmp_path, caplog, block):
    from app.core.provider.events import AssistantMessage, ToolUseBlock

    line, = await _visible_lines(tmp_path, caplog, [
        AssistantMessage(content=[ToolUseBlock("t", *block)], model="m")])
    assert line["block"] == "tool_use" and "text_ms" not in line


@pytest.mark.asyncio
@pytest.mark.parametrize("pids, expected", [((7, 7), "reused"), ((7, 8), "restarted"), ((None, None), "reused")])
async def test_first_visible_says_whether_the_process_was_kept(tmp_path, caplog, pids, expected):
    from app.core.provider.events import ResultMessage
    from tests.core.engine_harness import make_state, stream_response
    from tests.core.query_engine_flow_harness import RecordingPool

    seen = iter(pids)
    state = make_state(subprocess_pid=lambda: next(seen, pids[1]), receive_events=stream_response(
        [_delta("answer"), ResultMessage(subtype="success")]))
    line, = await _visible_lines(tmp_path, caplog, [], pool=RecordingPool(state))
    assert line["process"] == expected


@pytest.mark.asyncio
async def test_first_visible_counts_from_the_send_when_the_row_says_when(caplog):
    from app.core.startup_timing import TurnStartupTiming

    ticks = iter([0.0, 0.200, 0.900, 1.0])
    timing = TurnStartupTiming("s", "t", clock=lambda: next(ticks))
    timing.queued_ms = 150.0
    with caplog.at_level(logging.INFO, logger="app.core.startup_timing"):
        timing.shown("tool_use")
        timing.shown("text", "answer")
        timing.first_visible()
        timing.first_visible()
    line, = (r.getMessage() for r in caplog.records)
    assert "elapsed_ms=200.000 since=send text_ms=1050.0 block=tool_use block_ms=350.0" in line

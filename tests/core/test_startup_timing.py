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

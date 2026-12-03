"""Repeated warnings group onto one ``error_log`` row.

Measured on an always-on worker over 7 days: 6,515 warnings, every row with
``occurrence_count`` 1. The grouping key held the formatted message (live
megabytes, milliseconds, ids and paths), and a repeat merged only within 300 s
of the last one, which the resource monitor's 300 s cycle missed by its own
work time. With a 1,000-row warning cap, a 7-day view showed about one day.

The key is now the logger, level, message template, code location,
exception type and session; repeats merge for an hour; the row keeps first seen
(``created_at``), last seen (``updated_at``), the count and the latest sample.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.core import error_log_handler as elh
from app.db.base import get_db


def _rows():
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, message, level, occurrence_count, session_id FROM error_log"
            " ORDER BY created_at, id"
        )
        return [dict(row) for row in cursor.fetchall()]


def _persist(*records: logging.LogRecord) -> None:
    """Send records through the installed handler's real path (queue, thread)."""
    handler = elh._QueuedErrorLogHandler()
    try:
        for record in records:
            handler.handle(record)
    finally:
        handler.close()  # drains the queue before it returns


def _record(msg, *args, lineno=40, level=logging.WARNING, exc_info=None,
            name="app.core.resource_monitor"):
    return logging.LogRecord(name, level, "/srv/app/core/resource_monitor.py",
                             lineno, msg, args, exc_info)


def _age_rows(seconds: float) -> None:
    stamp = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).strftime("%Y-%m-%d %H:%M:%S")
    with get_db() as conn:
        conn.cursor().execute("UPDATE error_log SET updated_at = %s", (stamp,))


def test_repeats_with_different_numbers_share_one_row(mock_db):
    template = "[ResourceMonitor] Longest streaming session: %.0fs (observe-only)"
    _persist(_record(template, 612.0), _record(template, 918.0), _record(template, 1224.0))

    rows = _rows()
    assert len(rows) == 1, rows
    assert rows[0]["occurrence_count"] == 3
    # The row carries the latest sample, not the first.
    assert rows[0]["message"] == "[ResourceMonitor] Longest streaming session: 1224s (observe-only)"


def test_a_repeat_just_past_five_minutes_still_merges(mock_db):
    """The monitor's identical lines arrive at 300 s plus its own work time."""
    line = "[ResourceMonitor] %d asyncio tasks active - possible task leak"
    _persist(_record(line, 120))
    _age_rows(301)
    _persist(_record(line, 120))

    rows = _rows()
    assert len(rows) == 1, rows
    assert rows[0]["occurrence_count"] == 2


def test_a_repeat_after_more_than_an_hour_starts_a_new_row(mock_db):
    line = "[ResourceMonitor] %d asyncio tasks active - possible task leak"
    _persist(_record(line, 120))
    _age_rows(3700)
    _persist(_record(line, 121))

    assert [row["occurrence_count"] for row in _rows()] == [1, 1]


def test_other_call_sites_levels_and_exception_types_stay_apart(mock_db):
    def failure(exc_type):
        try:
            raise exc_type("boom")
        except exc_type:
            return sys.exc_info()

    template = "Failed to load %s"
    _persist(
        _record(template, "a", lineno=10),
        _record(template, "b", lineno=11),                        # other line
        _record(template, "c", lineno=10, level=logging.ERROR),   # other level
        _record(template, "d", lineno=10, exc_info=failure(ValueError)),
        _record(template, "e", lineno=10, exc_info=failure(KeyError)),
        _record(template, "f", lineno=10, name="app.core.other"),  # other logger
    )

    assert [row["occurrence_count"] for row in _rows()] == [1] * 6


def test_each_session_keeps_its_own_row(mock_db):
    """GetAppErrors ``this_session_only`` and ``?session_id=`` filter on the
    row's session, so one session's repeat must not land on another's row."""
    def turn_failed(session_id, attempt):
        record = _record("Turn failed for %s (attempt %d)", session_id, attempt)
        record.session_id = session_id
        return record

    _persist(turn_failed("s1", 1), turn_failed("s2", 1), turn_failed("s1", 2))

    rows = {row["session_id"]: row for row in _rows()}
    assert set(rows) == {"s1", "s2"}
    assert rows["s1"]["occurrence_count"] == 2
    assert rows["s1"]["message"] == "Turn failed for s1 (attempt 2)"
    assert rows["s2"]["occurrence_count"] == 1


def test_access_log_lines_group_per_route_and_status_not_per_path(mock_db, caplog):
    """The SLOW and error-status lines share one template; without the route in
    the key every route would collapse into one row (and a 500 would hide
    behind a 401), with the path in it every id would get its own row."""
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse
    from fastapi.testclient import TestClient

    from app.main import AccessLogMiddleware

    app = FastAPI()
    app.add_middleware(AccessLogMiddleware)

    @app.get("/api/v1/artifacts/{artifact_id}")
    async def artifact(artifact_id: str):
        return JSONResponse({"detail": "no"}, status_code=401 if artifact_id != "broken" else 500)

    client = TestClient(app)
    with caplog.at_level(logging.WARNING, logger="app.main"):
        for path in ("a1", "b2", "c3", "broken"):
            client.get(f"/api/v1/artifacts/{path}")
    records = [r for r in caplog.records
               if r.name == "app.main" and "/api/v1/artifacts/" in r.getMessage()]
    assert len(records) == 4
    _persist(*records)

    by_count = sorted((row["occurrence_count"], row["message"]) for row in _rows())
    assert [count for count, _ in by_count] == [1, 3], by_count
    assert "/api/v1/artifacts/broken\" 500" in by_count[0][1]
    assert "/api/v1/artifacts/c3\" 401" in by_count[1][1]


@pytest.mark.asyncio
async def test_resource_monitor_warnings_keep_one_template_across_ticks(monkeypatch, caplog):
    """Each monitor tick formats live numbers into its warnings; the template
    must stay the same so the ticks group."""
    from app.core import resource_monitor as rm

    clock = {"t": 1000.0}
    ticks = iter([
        {"pool_max_streaming_seconds": 700.0, "asyncio_tasks": 140},
        {"pool_max_streaming_seconds": 1000.0, "asyncio_tasks": 150},
    ])
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds, *args, **kwargs):
        if seconds == 300:
            clock["t"] += 300
            return None
        return await real_sleep(0)

    async def metrics():
        try:
            return next(ticks)
        except StopIteration:
            raise asyncio.CancelledError

    async def nothing():
        return {}

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(rm, "time", SimpleNamespace(monotonic=lambda: clock["t"], time=time.time))
    monkeypatch.setattr(rm, "_collect_metrics", metrics)
    monkeypatch.setattr(rm, "_periodic_cleanup", nothing)
    monkeypatch.setattr(rm, "_orphan_reconcile_due", lambda: False)
    with caplog.at_level(logging.WARNING, logger=rm.__name__):
        with pytest.raises(asyncio.CancelledError):
            await rm._monitor_loop(300)

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and r.name == rm.__name__]
    streaming = [r for r in warnings if "Longest streaming session" in r.getMessage()]
    tasks = [r for r in warnings if "asyncio tasks active" in r.getMessage()]
    assert len(streaming) == 2 and len(tasks) == 2
    assert streaming[0].getMessage() != streaming[1].getMessage()
    assert streaming[0].msg == streaming[1].msg
    assert tasks[0].msg == tasks[1].msg

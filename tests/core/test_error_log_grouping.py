"""Repeated warnings group onto one ``error_log`` row.

Measured on an always-on worker over 7 days: 6,515 warnings, every row with
``occurrence_count`` 1. The grouping key held the formatted message (live
megabytes, milliseconds, ids and paths), and a repeat merged only within 300 s
of the last one, which the resource monitor's 300 s cycle missed by its own
work time. With a 1,000-row warning cap, a 7-day view showed about one day.

The key is now the logger, level, message template, code location,
exception type, session and cause (the text arguments, or for a traceback the
frame it was raised in); repeats merge for an hour; the row keeps first seen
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
        _record(template, "x", lineno=10),
        _record(template, "x", lineno=11),                        # other line
        _record(template, "x", lineno=10, level=logging.ERROR),   # other level
        _record(template, "x", lineno=10, exc_info=failure(ValueError)),
        _record(template, "x", lineno=10, exc_info=failure(KeyError)),
        _record(template, "x", lineno=10, name="app.core.other"),  # other logger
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

    statuses = {"broken": 500, "denied": 401}

    @app.get("/api/v1/artifacts/{artifact_id}")
    async def artifact(artifact_id: str):
        return JSONResponse({"detail": "no"}, status_code=statuses.get(artifact_id, 503))

    client = TestClient(app)
    with caplog.at_level(logging.WARNING, logger="app.main"):
        for path in ("a1", "b2", "c3", "broken", "denied"):
            client.get(f"/api/v1/artifacts/{path}")
    records = [r for r in caplog.records
               if r.name == "app.main" and "/api/v1/artifacts/" in r.getMessage()]
    # The 401 is an INFO line now (an answer the client handles), not a warning.
    assert len(records) == 4
    _persist(*records)

    by_count = sorted((row["occurrence_count"], row["message"]) for row in _rows())
    assert [count for count, _ in by_count] == [1, 3], by_count
    assert "/api/v1/artifacts/broken\" 500" in by_count[0][1]
    assert "/api/v1/artifacts/c3\" 503" in by_count[1][1]


async def _monitor_warnings(monkeypatch, caplog, metrics_per_tick):
    """The WARNING records the real monitor loop logs for these ticks."""
    from app.core import resource_monitor as rm

    clock = {"t": 1000.0}
    ticks = iter(metrics_per_tick)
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
    return [r for r in caplog.records if r.levelno == logging.WARNING and r.name == rm.__name__]


@pytest.mark.asyncio
async def test_resource_monitor_warnings_keep_one_template_across_ticks(monkeypatch, caplog, mock_db):
    """Each monitor tick formats live numbers into its warnings; the template
    must stay the same so the ticks group."""
    warnings = await _monitor_warnings(monkeypatch, caplog, [
        {"pool_max_streaming_seconds": 700.0, "pool_stalled_streaming": 1,
         "asyncio_tasks": 140, "event_loop_lag_ms": 150},
        {"pool_max_streaming_seconds": 1000.0, "pool_stalled_streaming": 2,
         "asyncio_tasks": 150, "event_loop_lag_ms": 420},
    ])
    streaming = [r for r in warnings if "Longest streaming session" in r.getMessage()]
    tasks = [r for r in warnings if "asyncio tasks active" in r.getMessage()]
    assert len(streaming) == 2 and len(tasks) == 2
    assert streaming[0].getMessage() != streaming[1].getMessage()
    assert streaming[0].msg == streaming[1].msg
    assert tasks[0].msg == tasks[1].msg

    _persist(*warnings)
    # Longest streaming, asyncio tasks, and the event loop lag line.
    assert sorted(row["occurrence_count"] for row in _rows()) == [2, 2, 2]


# --- Different causes and different faults keep their own rows ---------------

@pytest.mark.asyncio
async def test_admission_refusals_for_different_causes_keep_their_own_rows(monkeypatch, caplog, mock_db):
    """One monitor line names whichever admission guard refused; low host
    memory and the process ceiling are different faults, while the same guard
    repeating with new numbers is one."""
    warnings = await _monitor_warnings(monkeypatch, caplog, [
        {"pool_admission_refusal": "host low on memory: 812MB available < floor 1024MB"},
        {"pool_admission_refusal": "server busy: 312 descendant processes >= ceiling 300"},
        {"pool_admission_refusal": "host low on memory: 640MB available < floor 1024MB"},
    ])
    assert len(warnings) == 3
    _persist(*warnings)

    rows = sorted((row["occurrence_count"], row["message"]) for row in _rows())
    assert [count for count, _ in rows] == [1, 2], rows
    assert "312 descendant processes" in rows[0][1]
    assert "640MB available" in rows[1][1]


def test_unhandled_exceptions_from_different_endpoints_keep_their_own_rows(mock_db, caplog):
    """The global handler logs every unhandled exception from one line. The
    same fault on the same endpoint groups (whatever the id in the path); the
    same exception class raised somewhere else is another fault."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.main import unhandled_exception_handler

    app = FastAPI()
    app.add_exception_handler(Exception, unhandled_exception_handler)

    @app.get("/api/v1/widgets/{widget_id}")
    async def widget(widget_id: str):
        raise RuntimeError(f"widget {widget_id} is broken")

    @app.get("/api/v1/gadgets/{gadget_id}")
    async def gadget(gadget_id: str):
        raise RuntimeError(f"gadget {gadget_id} is broken")

    client = TestClient(app, raise_server_exceptions=False)
    with caplog.at_level(logging.ERROR, logger="app.main"):
        for path in ("widgets/a1", "widgets/b2", "gadgets/c3"):
            assert client.get(f"/api/v1/{path}").status_code == 500
    records = [r for r in caplog.records
               if r.name == "app.main" and r.getMessage().startswith("Unhandled exception")]
    assert len(records) == 3
    _persist(*records)

    rows = sorted((row["occurrence_count"], row["message"]) for row in _rows())
    assert [count for count, _ in rows] == [1, 2], rows
    assert rows[0][1].endswith("/api/v1/gadgets/c3")
    assert rows[1][1].endswith("/api/v1/widgets/b2")


def test_build_options_timing_still_groups_per_session(mock_db):
    """A measured repeater: the elapsed time is a number, the session is the
    record's own."""
    def slow(elapsed, session_id):
        record = _record("[WS] build_options_from_profile took %.2fs for session %s",
                         elapsed, session_id, name="app.core.query_engine")
        record.session_id = session_id
        return record

    _persist(slow(2.31, "s1"), slow(4.07, "s1"), slow(3.5, "s2"))

    rows = {row["session_id"]: row["occurrence_count"] for row in _rows()}
    assert rows == {"s1": 2, "s2": 1}


def test_odd_records_still_group(mock_db):
    """A non-string message, a dict of %-style arguments, very long text and an
    exception without a traceback all get a stable key."""
    class Odd:
        def __init__(self, n):
            self.n = n

        def __str__(self):
            return f"odd thing #{self.n}"

    long_a, long_b = "x" * 5000 + "a", "x" * 5000 + "b"
    _persist(
        _record(Odd(1), lineno=1), _record(Odd(2), lineno=1),
        _record("%(what)s took %(secs).1fs", {"what": "sync", "secs": 1.0}, lineno=2),
        _record("%(what)s took %(secs).1fs", {"what": "sync", "secs": 9.0}, lineno=2),
        _record("%(what)s took %(secs).1fs", {"what": "scan", "secs": 1.0}, lineno=2),
        _record("Failed: %s", long_a, lineno=3), _record("Failed: %s", long_b, lineno=3),
        _record("Gave up", lineno=4, exc_info=(TimeoutError, TimeoutError("t"), None)),
        _record("Gave up", lineno=4, exc_info=(TimeoutError, TimeoutError("t"), None)),
    )

    counts = sorted(row["occurrence_count"] for row in _rows())
    # Odd(1)/Odd(2) group; sync x2 group, scan apart; long texts that differ
    # only past the cap group; the traceback-less timeouts group.
    assert counts == [1, 2, 2, 2, 2], counts


@pytest.mark.asyncio
async def test_long_streaming_session_lines_are_stored_against_their_session(monkeypatch, caplog, mock_db):
    """The monitor's per-session line comes from a background task with no
    session context; the row must still name the chat it is about."""
    from app.core import resource_monitor as rm
    from app.core import session_pool

    class Pool:
        async def evict_idle(self):
            return []

        def report_long_streaming(self, warn_after_seconds):
            return [("s1", 700.0), ("s2", 800.0)]

        def __getattr__(self, name):
            raise AttributeError(name)

    pool = Pool()
    monkeypatch.setattr(session_pool, "_session_pool", pool)
    monkeypatch.setattr(session_pool, "get_session_pool", lambda: pool)
    with caplog.at_level(logging.WARNING, logger=rm.__name__):
        await rm._periodic_cleanup()
    records = [r for r in caplog.records if "streaming for" in r.getMessage()]
    assert len(records) == 2
    _persist(*records)

    assert {row["session_id"] for row in _rows()} == {"s1", "s2"}


def test_a_repeated_client_report_keeps_the_first_reports_evidence(mock_db):
    """Client reports are keyed on their text, not their session; a repeat
    from another chat must not put its URL and context on a row that still
    names the first chat."""
    from app.db import error_logs

    first = error_logs.record_error("frontend", "TypeError: x is undefined", url="/chat/one",
                                    status_code=None, session_id="s1", user_id="u1",
                                    context={"chat": "one"})
    second = error_logs.record_error("frontend", "TypeError: x is undefined", url="/chat/two",
                                     status_code=502, session_id="s2", user_id="u2",
                                     context={"chat": "two"})
    assert first == second

    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM error_log")
        rows = [dict(row) for row in cursor.fetchall()]
    assert len(rows) == 1
    row = rows[0]
    assert row["occurrence_count"] == 2
    assert (row["url"], row["status_code"], row["session_id"], row["user_id"]) == ("/chat/one", None, "s1", "u1")
    assert "one" in str(row["context"])

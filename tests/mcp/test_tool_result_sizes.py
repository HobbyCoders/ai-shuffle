"""Result-size ceilings for the app reads whose results were slimmed (Dec 2026).

Measured over 130 real sessions, these results were large and frequent:
GetUsage ~5.0k chars on every call, TaskGet ~3.1k, TaskList up to 9.6k,
GetAppErrors 8.5k at p50, GetAppLogs up to 19.5k, ListSessions up to 37k.
Each test builds a realistic payload, calls the real implementation and pins
the result under a ceiling a little above its measured size, and checks that
what was left out is still in the result or one documented call away.
"""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from tests.mcp.tool_helpers import tool_result_json


def _handlers(session_id: str = "sizes-session"):
    import app.mcp.inproc as sdk
    from app.mcp import builtin_tools

    captured = {}
    real_create = sdk.create_tool_server

    def _spy(name, version, tools):
        captured["tools"] = tools
        return real_create(name=name, version=version, tools=tools)

    with patch.object(sdk, "create_tool_server", side_effect=_spy):
        builtin_tools.create_builtin_tools_server(session_id=session_id, is_admin=True)
    return {tool.name: tool for tool in captured["tools"]}


def _text(result) -> str:
    return result["content"][0]["text"]


# ─── GetUsage ────────────────────────────────────────────────────────────────

def _usage_snapshot() -> dict:
    """A Claude subscription signed in on two workers plus three providers."""
    now = int(time.time())
    ms = now * 1000

    def window(kind, used, reset_in):
        return {"type": kind, "utilization": used, "resets_at": str(now + reset_in),
                "observed_at": ms - 30_000}

    claude = [window("five_hour", 41, 7_200), window("seven_day", 63, 300_000),
              window("seven_day_opus", 22, 300_000), window("seven_day_sonnet", 9, 300_000)]
    return {
        "available": True, "fetched_at": now, "self_instance_id": "self",
        "claude_plan": "max",
        "windows": claude,
        "snapshots": [
            {"instance_id": "self", "device_name": "This worker", "available": True,
             "fetched_at": ms, "windows": claude},
            {"instance_id": "laptop", "device_name": "Laptop", "available": True,
             "fetched_at": ms, "windows": claude},
        ],
        "providers": [
            {"provider_id": "codex", "provider_type": "chatgpt", "plan_type": "plus",
             "status": "fresh", "fetched_at": ms,
             "windows": [window("five_hour", 12, 9_000), window("seven_day", 30, 400_000)]},
            {"provider_id": "gemini", "provider_type": "google", "status": "fresh",
             "fetched_at": ms, "windows": [window("daily", 5, 50_000)]},
            {"provider_id": "openrouter", "provider_type": "openrouter", "status": "fresh",
             "fetched_at": ms, "windows": [],
             "credits": {"balance_remaining": 14.2, "limit_remaining": None, "limit": None}},
        ],
    }


def test_get_usage_result_is_bounded_and_keeps_every_reading(mock_db):
    with patch("app.api.usage.get_cached_usage_payload", new_callable=AsyncMock,
               return_value=_usage_snapshot()):
        result = asyncio.run(_handlers()["GetUsage"].handler({}))
    text = _text(result)
    assert len(text) <= 2_900, len(text)  # 4,234 before the Dec 2026 slimming, 2,763 after
    body = json.loads(text)
    assert ", " not in text[:200] and '": ' not in text  # compact separators
    # Every window of every row is still there with its percentages and reset.
    assert [w["type"] for w in body["windows"]] == [
        "five_hour", "seven_day", "seven_day_opus", "seven_day_sonnet"]
    for row in (body, *body["accounts"], *body["providers"][:2]):
        for w in row["windows"]:
            assert {"left_percent", "used_percent", "resets_at"} <= set(w)
            assert "remaining_percent" not in w  # it repeated left_percent
    assert [a["device_name"] for a in body["accounts"]] == ["This worker", "Laptop"]
    assert body["providers"][2]["credits"]["balance_remaining"] == 14.2


# ─── TaskGet and TaskList ────────────────────────────────────────────────────

_REPORT = (
    "Retry backoff is unbounded in the sync client.\n\n"
    + "## Findings\n" + "".join(
        f"- app/sync/client.py:{100 + i}: the retry loop doubles the delay with no ceiling, "
        "so a long outage parks the worker for hours.\n" for i in range(40))
)


def _completed_worker(sid: str, tid: str, tmp_path) -> None:
    from app.core.task_registry import task_registry

    report = tmp_path / f"{tid}.md"
    report.write_text(_REPORT, encoding="utf-8")
    task_registry.start_task(sid, tid, "agent", "Audit the retry path",
                             tool_use_id=f"toolu_{tid}_0123456789abcdef", agent="Explore",
                             model="OpenRouter · openai/gpt-5.6-luna", name="audit-retry")
    task_registry.complete_task(sid, tid, "completed",
                                summary="Retry backoff is unbounded in the sync client.",
                                report_path=str(report), report_chars=len(_REPORT), notify=False)


def test_task_get_result_is_bounded_and_keeps_the_report(mock_db, tmp_path):
    sid = "sizes-taskget"
    _completed_worker(sid, "w-1", tmp_path)
    result = asyncio.run(_handlers(sid)["TaskGet"].handler({"task_id": "w-1"}))
    text = _text(result)
    assert len(text) <= 2_750, len(text)  # 2,874 before, 2,626 after
    body = json.loads(text)
    assert body["report_head"].startswith("Retry backoff is unbounded")
    assert body["report_path"] and body["report_chars"] == len(_REPORT)
    task = body["task"]
    assert task["id"] == "w-1" and task["status"] == "completed"
    assert task["model"] == "OpenRouter · openai/gpt-5.6-luna" and task["name"] == "audit-retry"
    # Echoes of the report fields and the UI-only launch id are left out.
    assert not {"summary", "reportPath", "reportChars", "toolUseId"} & set(task)


def test_task_list_result_is_bounded(mock_db, tmp_path):
    from app.core.task_registry import task_registry

    sid = "sizes-tasklist"
    for i in range(8):
        _completed_worker(sid, f"w-{i}", tmp_path)
    for i in range(6):
        task_registry.start_task(sid, f"bash-{i}", "shell", f"pytest tests/core/test_part_{i}.py",
                                 tool_use_id=f"toolu_shell_{i}_0123456789abcdef")
        task_registry.complete_task(sid, f"bash-{i}", "completed", summary="exit 0", notify=False)
    result = asyncio.run(_handlers(sid)["TaskList"].handler({}))
    text = _text(result)
    assert len(text) <= 5_000, len(text)  # 5,682 before, 4,776 after
    body = tool_result_json(result)
    assert len(body["tasks"]) == 14
    assert all("toolUseId" not in t and None not in t.values() for t in body["tasks"])


# ─── GetAppErrors ────────────────────────────────────────────────────────────

def _error_row(i: int) -> dict:
    trace = "Traceback (most recent call last):\n" + "".join(
        f'  File "/app/app/core/module_{j}.py", line {10 + j}, in handler_{j}\n'
        f"    result = await step_{j}(payload)\n" for j in range(30)
    ) + f"RuntimeError: provider stream closed unexpectedly ({i})"
    return {
        "id": f"err-{i:04d}-5f1c2a9e", "source": "backend", "level": "ERROR",
        "message": f"Turn failed: provider stream closed unexpectedly ({i})",
        "detail": trace, "logger_name": "app.core.provider_agent", "url": None,
        "status_code": None, "session_id": "3c1f7d2e-0000-4000-8000-00000000abcd",
        "user_id": "owner-user-id-0123456789", "context": {"turn_id": f"t-{i}"},
        "fingerprint": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
        "occurrence_count": 3,
        "created_at": "2026-12-08T18:00:00.123456+00:00",
        "updated_at": "2026-12-08T18:05:00.654321+00:00",
    }


def test_get_app_errors_result_is_bounded_and_keeps_ids(mock_db):
    rows = [_error_row(i) for i in range(5)]
    with patch("app.db.error_logs.get_recent_errors", side_effect=lambda **kw: rows):
        result = asyncio.run(_handlers()["GetAppErrors"].handler({"limit": 5}))
    text = _text(result)
    assert len(text) <= 11_000, len(text)  # 13,465 before, 10,580 after
    body = json.loads(text)
    assert [e["id"] for e in body["errors"]] == [r["id"] for r in rows]
    entry = body["errors"][0]
    assert entry["detail"].endswith("RuntimeError: provider stream closed unexpectedly (0)")
    assert not {"url", "status_code"} & set(entry)  # null columns
    # Which API user reported it, and the dedupe group across new row ids.
    assert entry["user_id"] == rows[0]["user_id"]
    assert entry["fingerprint"] == rows[0]["fingerprint"]
    assert entry["session_id"] and entry["occurrence_count"] == 3
    assert "error_id" in body["truncated"]  # the clip says how to read the rest


def _frames(n: int) -> str:
    return "".join(f'  File "/app/app/core/m{j}.py", line {j}, in f{j}\n    step_{j}()\n'
                   for j in range(n))


def test_a_clipped_trace_keeps_a_long_final_exception_line():
    from app.mcp.builtin_tools import _APP_ERRORS_MAX_DETAIL_CHARS as cap, _clip_trace

    line = "RuntimeError: " + "provider said no; " * 46  # ~850 chars
    out = _clip_trace("Traceback (most recent call last):\n" + _frames(60) + line, cap)
    assert len(out) <= cap
    assert out.endswith(line) and out.startswith("Traceback")

    huge = "RuntimeError: " + "x" * 5_000
    out = _clip_trace("Traceback (most recent call last):\n" + _frames(60) + huge, cap)
    assert len(out) <= cap
    assert "RuntimeError: xxxx" in out and out.endswith("[message clipped]")


def test_stderr_after_the_traceback_does_not_push_the_exception_out():
    from app.mcp.builtin_tools import _APP_ERRORS_MAX_DETAIL_CHARS as cap, _clip_trace

    stderr = "".join(f"cli stderr line {k}: retrying request\n" for k in range(200))
    text = ("Traceback (most recent call last):\n" + _frames(40)
            + "ValueError: bad provider frame\n" + stderr)
    out = _clip_trace(text, cap)
    assert len(out) <= cap
    assert "ValueError: bad provider frame" in out
    assert out.startswith("Traceback") and "cli stderr line 199" in out


def test_a_chained_trace_keeps_the_exception_actually_raised():
    from app.mcp.builtin_tools import _APP_ERRORS_MAX_DETAIL_CHARS as cap, _clip_trace

    text = ("Traceback (most recent call last):\n" + _frames(30) + "KeyError: 'turn'\n\n"
            "During handling of the above exception, another exception occurred:\n\n"
            "Traceback (most recent call last):\n" + _frames(30)
            + "RuntimeError: turn lookup failed")
    out = _clip_trace(text, cap)
    assert len(out) <= cap and out.endswith("RuntimeError: turn lookup failed")
    assert "KeyError: 'turn'" in out  # the root cause survives too

    # A twelve-link chain: root cause and final exception both survive.
    link = "\n\nDuring handling of the above exception, another exception occurred:\n\n"
    chain = link.join(f"Traceback (most recent call last):\n{_frames(10)}E{k}Error: link {k}"
                      for k in range(12))
    out = _clip_trace(chain, cap)
    assert len(out) <= cap and "E0Error: link 0" in out and out.endswith("E11Error: link 11")


def test_text_without_a_python_traceback_keeps_head_and_tail():
    from app.mcp.builtin_tools import _APP_ERRORS_MAX_DETAIL_CHARS as cap, _clip_trace

    # Non-Python error text, an exception group (indented header) and a
    # traceback cut off before its exception line.
    for text in ("npm ERR! code ELIFECYCLE\n" + "npm ERR! line\n" * 300 + "npm ERR! exit 1",
                 "  + Exception Group Traceback (most recent call last):\n"
                 + "  | frame\n" * 300 + "  | ExceptionGroup: two failed (2 sub-exceptions)",
                 "Traceback (most recent call last):\n" + _frames(80)):
        out = _clip_trace(text, cap)
        assert len(out) <= cap
        assert out.startswith(text[:40]) and out.endswith(text[-40:])
    assert _clip_trace("short", cap) == "short"


# ─── GetAppLogs ──────────────────────────────────────────────────────────────

def test_get_app_logs_result_is_bounded(mock_db, monkeypatch):
    import logging

    from app.api import logs as logs_api

    monkeypatch.setattr(logs_api.ring_handler, "level", logging.CRITICAL)
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(logs_api.ring_handler, "buffer", [
        logs_api._LogRecord(
            timestamp=(now - timedelta(seconds=100 - i)).isoformat(), level="INFO",
            logger_name="app.core.turn_scheduler",
            message=f"turn_scheduler: session 3c1f7d2e claimed turn t-{i} (queue depth 0)")
        for i in range(100)
    ])
    result = asyncio.run(_handlers()["GetAppLogs"].handler({"limit": 100}))
    text = _text(result)
    assert len(text) <= 18_700, len(text)  # 26,765 before, 17,857 after
    body = json.loads(text)
    assert len(body["lines"]) == 100
    # A line that was not clipped has nothing more to page: no record_id.
    assert all("record_id" not in line for line in body["lines"])


# ─── ListSessions ────────────────────────────────────────────────────────────

def test_list_sessions_text_is_bounded_and_the_ui_keeps_full_rows():
    from app.core.session_orchestration import RUN_STATE_NOTE, _listing_text

    stamp = "2026-12-08T17:42:19.861234+00:00"
    sessions = [{
        "id": f"3c1f7d2e-0000-4000-8000-{i:012d}", "title": f"Fix the flaky login test {i}",
        "status": "active", "profile_id": "claude-code", "project_id": None,
        "project_v2_id": "proj-0123456789", "branch": None if i % 2 else f"fix/login-{i}",
        "model": "claude-opus-5-5", "updated_at": stamp, "is_active": i % 3 == 0,
        "snoozed_until": None, "owner_device_id": None,
        "run_state": "idle", "run_state_source": None,
    } for i in range(50)]
    result = {"sessions": sessions, "count": 50,
              "note": "Top-level chats you can manage. " + RUN_STATE_NOTE}
    text = _listing_text(result)
    assert len(text) <= 15_000, len(text)  # 20,993 before, 14,252 after
    slim = json.loads(text)
    assert [s["id"] for s in slim["sessions"]] == [s["id"] for s in sessions]
    assert slim["sessions"][0]["updated_at"] == "2026-12-08T17:42:19+00:00"
    assert "project_id" not in slim["sessions"][0] and "branch" not in slim["sessions"][1]
    assert sessions[0]["project_id"] is None  # the caller's rows are not mutated

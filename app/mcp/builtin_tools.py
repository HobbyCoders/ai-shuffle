"""
Claude Code builtin tools MCP server — adapts harness-level tools for AI Shuffle.

Claude Code CLI ships several "builtin" tools that normally require harness
cooperation (ScheduleWakeup, Monitor, CronCreate, etc). The app
exposes its own implementations as MCP tools that bridge to AI Shuffle's
existing infrastructure (session pool, worktree manager, automation manager,
push notification service); on the delegated leg the CLI's own copies of the
overlapping tools are disallowed (``harness_adapter.DELEGATED_BANNED_TOOLS``).

Tools are registered per-session so that session-scoped actions
(such as ScheduleWakeup firing a new prompt) have the context they need.

Tool naming convention: ``mcp__builtins__<toolName>``
"""

from __future__ import annotations

import asyncio
import sys
import logging
import uuid
from collections.abc import Callable
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

# Module level, not inside _spawn_background: that function also runs after the
# process dropped to an account that cannot read the application's own files.
from app.core import restart_fence
from app.core.monitor_spawn import MAX_WAIT_SECONDS, WAIT_SECONDS_PARAM
from app.core.show_page import PageError, PageFiles, show_page
from app.db.event_blocks import DamagedBlockError
from app.mcp.config_helpers import AUTOMATION_COST_WARNING, _json_default

logger = logging.getLogger(__name__)


# ============================================================================
# Helpers
# ============================================================================

def _ok(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Format a successful tool result for the MCP tool-result envelope.

    Uses ``_json_default`` so DB-sourced datetime/date values (e.g. an
    automation's ``last_run_at``) ISO-normalize instead of crashing the tool
    with 'Object of type datetime is not JSON serializable'.
    """
    import json as _json
    return {"content": [{"type": "text", "text": _json.dumps({"success": True, **payload}, default=_json_default)}]}


def _ok_compact(payload: Dict[str, Any]) -> Dict[str, Any]:
    """:func:`_ok` without the spaces after ``,`` and ``:``.

    For the reads whose results are large and frequent (TaskGet, TaskList,
    GetAppErrors, GetAppLogs, GetUsage): the same JSON, ~10% fewer chars.
    """
    import json as _json
    text = _json.dumps({"success": True, **payload}, default=_json_default, separators=(",", ":"))
    return {"content": [{"type": "text", "text": text}]}


#: Task wire fields a TaskList/TaskGet reader never acts on: the launch
#: tool_use id only matches a /live row to its subagent card in the UI.
_TASK_UI_ONLY_FIELDS = ("toolUseId",)


def _drop_task_report_echo(out: Dict[str, Any]) -> None:
    """Leave out of ``out["task"]`` what TaskGet's report fields already say.

    ``reportPath``/``reportChars`` repeat ``report_path``/``report_chars``, and
    a finished worker's ``summary`` is its report's first line, which
    ``report_head`` starts with. Nothing is lost: each value is still in ``out``.
    """
    task = out.get("task")
    if not isinstance(task, dict):
        return
    if out.get("report_path") and task.get("reportPath") == out["report_path"]:
        task.pop("reportPath", None)
    if "report_chars" in out and task.get("reportChars") == out["report_chars"]:
        task.pop("reportChars", None)
    head, summary = out.get("report_head"), task.get("summary")
    if isinstance(head, str) and isinstance(summary, str) and summary:
        line = summary[:-1] if summary.endswith("\u2026") else summary
        if line and line in " ".join(head[:1000].split()):
            task.pop("summary", None)


def _task_for_reader(task: Dict[str, Any]) -> Dict[str, Any]:
    """A task wire dict as TaskList/TaskGet return it: no null fields and no
    UI-only fields. The /live response keeps the full wire shape."""
    return {k: v for k, v in task.items() if v is not None and k not in _TASK_UI_ONLY_FIELDS}


async def _running_activity(session_id: str, tasks: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """What each running agent in ``tasks`` is doing; empty when it can't be read."""
    from app.core.background_activity import describe_running

    try:
        return await asyncio.to_thread(describe_running, session_id, tasks)
    except Exception:  # noqa: BLE001 — the list itself is still worth returning
        logger.warning("TaskList: activity of %s unreadable", session_id, exc_info=True)
        return {}


# Chars of TaskList's task entries. Whole task dicts carry prompts and report
# heads; thirty of them reached 38k chars in one call. Running tasks always
# show; older finished ones past the budget are named by id only (TaskGet
# reads any of them in full), so nothing is lost.
TASK_LIST_CHAR_BUDGET = 8_000


def _bound_task_list(tasks: List[Dict[str, Any]], budget: int = TASK_LIST_CHAR_BUDGET) -> Dict[str, Any]:
    """``{"tasks": [...]}`` held to ``budget`` chars, plus what was left out.

    ``tasks`` arrive newest-first. Every running task is kept whatever its
    size; finished tasks are added newest-first while they fit, and the rest
    come back as ``omitted_task_ids`` with a note saying how to read them.
    """
    import json as _json

    def size(task: Dict[str, Any]) -> int:
        return len(_json.dumps(task, default=_json_default, separators=(",", ":"))) + 1

    tasks = [_task_for_reader(t) for t in tasks]
    kept: List[Dict[str, Any]] = []
    omitted: List[str] = []
    used = sum(size(t) for t in tasks if t.get("status") == "running")
    for task in tasks:
        if task.get("status") == "running":
            kept.append(task)
            continue
        cost = size(task)
        if used + cost <= budget:
            kept.append(task)
            used += cost
        else:
            omitted.append(str(task.get("id") or task.get("task_id") or "?"))
    out: Dict[str, Any] = {"tasks": kept}
    if omitted:
        out["omitted_task_ids"] = omitted
        out["omitted_note"] = (
            f"{len(omitted)} older finished task(s) left out to keep this list "
            f"under {budget:,} chars. TaskGet <task_id> reads one in full; "
            "include_finished=false lists running tasks only."
        )
    return out


def _park_doctrine() -> str:
    """Fluid's canonical park sentence, so the two legs cannot drift.

    Imported lazily and with a literal fallback: the delegated leg must build
    its tool surface even where the vendored harness is not importable.
    """
    try:
        from fluid.tools.fragments import END_TURN_ON_BACKGROUND

        return END_TURN_ON_BACKGROUND
    except Exception:  # noqa: BLE001 — a description must never fail a build
        return (
            "When background work is all that remains, end your turn — the "
            "completion wakes the session; do not sleep, poll, or hold the "
            "turn open waiting."
        )


def _monitor_description(*, park_in_prompt: bool = False) -> str:
    """Monitor's description on the DELEGATED (Claude Code CLI) leg.

    A description that reads as a tool for dev servers leaves models
    sleep-polling in blocking Bash calls instead. So the trigger is stated
    outright — anything expected to outlast a Bash call — and the park
    doctrine comes from fluid's own fragment. ``park_in_prompt`` (the host
    prompt's "# Background work" block already states that doctrine) leaves
    the sentence out instead of repeating it, as on the native leg.
    """
    from fluid.tools.fragments import CI_WAIT_GUIDANCE

    return (
        "Run a shell command in the background; returns a task_id at once. "
        "When it exits, a later turn gets its exit code and an output summary "
        "(last ~4,000 chars, verdict lines rescued). TaskOutput returns the last "
        "150 lines (lines=N or full=true for more); TaskStop cancels one task.\n"
        "\n"
        "Use it for any command expected to outlast a Bash call (a test suite, "
        "build, type-check, install, CI wait or deploy), not just servers. Wait "
        "inside the Monitor command, never in a foreground Bash call: no sleep "
        "loops, no polling with `wait`, no re-running the check."
        + ("" if park_in_prompt else f" {_park_doctrine()}") + "\n"
        "\n"
        "The command must exit for a completion to fire: give a watch its own "
        f"end condition and time budget. {CI_WAIT_GUIDANCE} A non-zero exit is "
        "an ordinary result with failed: true and exit_code, not a tool error. "
        "User Stop ends the session's background work, including serving tasks."
    )


def _running_task_rows(session_id: Optional[str]) -> List[Dict[str, Any]]:
    """``[{task_id, kind, description}]`` for this session's running tasks."""
    if not session_id:
        return []
    try:
        from app.core.task_registry import task_registry

        rows = []
        for record in task_registry.get_active(session_id):
            rows.append({
                "task_id": record.get("id"),
                "kind": record.get("kind"),
                "description": str(record.get("subject") or record.get("summary") or "")[:120],
            })
        return rows
    except Exception:  # noqa: BLE001 — a listing never breaks an error reply
        logger.debug("running-task listing failed", exc_info=True)
        return []


def _task_not_found(tid: str, session_id: Optional[str]) -> Dict[str, Any]:
    """The "task not found" reply, naming what IS running.

    After a compaction drops the Monitor receipt, models invent task ids for
    TaskStop/TaskGet; a bare "task not found" costs them a TaskList call to
    learn the real ones. The candidates ride the error itself.
    """
    rows = _running_task_rows(session_id)
    if rows:
        listing = "; ".join(
            f"{row['task_id']} ({row['kind']}) {row['description']}".rstrip()
            for row in rows
        )
        message = f"task not found. Running tasks in this session: {listing}"
    else:
        message = "task not found. No tasks are running in this session."
    return _err(message, task_id=tid, running_tasks=rows)


def _err(message: str, **extra: Any) -> Dict[str, Any]:
    """Format an error tool result for the MCP tool-result envelope."""
    import json as _json
    return {
        "content": [{
            "type": "text",
            "text": _json.dumps(
                {"success": False, "error": message, **extra},
                default=_json_default,
            ),
        }],
        "isError": True,
    }


#: TaskOutput's default tail (lines). Enough for a test summary or a stack
#: trace; the full buffer is opt-in (``full=true``).
_TASK_OUTPUT_DEFAULT_LINES = 150

#: Prepended to a TaskList/TaskGet result that carries no news. Polling these
#: tools is the failure mode they invite (a parent that polls tends to redo its
#: own child's work). Completions wake the session, so a result where
#: everything is still running has nothing in it.
_PARK_NUDGE = "all tasks still running — park; you will be woken on completion."

#: Attached when the task belongs to a worker this session dispatched. It is
#: readable — that is the point — but its completion wakes the WORKER, not the
#: reader, so the park nudge above must never ride along with it.
_WORKER_TASK_SCOPE_NOTE = (
    "this task belongs to a worker session you dispatched. You can read it, "
    "but its completion does NOT wake you — do not park waiting for it."
)


# ── GetAppErrors output bounds ────────────────────────────────────────────────
#
# An uncapped call can return enough repeated stack traces to fill a large
# share of the model's context. The caps below are server-side on purpose: the
# tool description can ask for restraint, but only the server can guarantee it.
_APP_ERRORS_MAX_LIMIT = 50
#: Whole-payload ceiling. Entries are emitted until it is reached.
_APP_ERRORS_MAX_CHARS = 20_000
#: Per-entry ceiling on the stack trace, applied before the payload budget so
#: one enormous traceback cannot crowd out every other entry.
_APP_ERRORS_MAX_DETAIL_CHARS = 2_000

#: ``min_level`` → the level set it selects. A "minimum" only reads as one
#: because the table stores level names, not ordinals.
_APP_ERROR_LEVELS = {
    "ERROR": ["ERROR", "CRITICAL"],
    "WARNING": ["WARNING", "ERROR", "CRITICAL"],
}


# ── GetAppLogs output bounds ─────────────────────────────────────────────────
#
# The ring buffer behind ``GET /api/v1/logs`` holds ~5000 formatted lines. The
# endpoint is admin-cookie-only, which a Bearer key does not satisfy, so an
# agent could otherwise read INFO logs only by driving a browser through a
# login. Same buffer, same filters, in-process — with the same server-side
# bounds GetAppErrors uses,
# because a full-text log is the easiest way there is to fill a context window.
_APP_LOGS_DEFAULT_LIMIT = 50
_APP_LOGS_MAX_LIMIT = 300
_APP_LOGS_MAX_CHARS = 20_000
_APP_LOGS_MAX_LINE_CHARS = 2_000

#: Levels ``GetAppLogs`` will filter on. Exact match, not a floor: the buffer
#: stores level names, and "show me the INFO lines" is the actual request.
_APP_LOG_LEVELS = frozenset(
    {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
)


def _log_record_after(record: Any, cutoff: datetime) -> bool:
    """Whether a ring-buffer record is newer than ``cutoff``.

    Unparseable timestamps are KEPT: dropping a line because its stamp did not
    parse would silently narrow an investigation.
    """
    try:
        stamp = datetime.fromisoformat(str(record.timestamp).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return True
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp >= cutoff


def _clip(text: Any, limit: int) -> Any:
    """Clip a string to ``limit`` chars with a visible marker; pass anything
    else through untouched."""
    if not isinstance(text, str) or len(text) <= limit:
        return text
    marker = "\n… [middle characters clipped] …\n"
    if limit <= len(marker):
        return text[-limit:] if limit > 0 else ""
    from fluid.codemode.truncate import safe_end, safe_start

    available = limit - len(marker)
    head = available // 2
    start = safe_start(text, len(text) - (available - head))
    return text[:safe_end(text, head)] + marker + text[start:]


def _detail_page(text: str, args: dict) -> Dict[str, Any]:
    """A bounded slice of one identified record, never an unbounded log dump."""
    offset = max(0, int(args.get("offset") or 0))
    size = max(1, min(int(args.get("max_chars") or 4000), 12_000))
    end = min(len(text), offset + size)
    return {
        "detail": text[offset:end], "offset": offset, "total_chars": len(text),
        "next_offset": end if end < len(text) else None,
    }


def _log_record_id(record: Any) -> str:
    import hashlib

    value = "\x1f".join((record.timestamp, record.level, record.logger_name, record.message))
    return hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()


def _cap_app_errors(rows: List[Dict[str, Any]]) -> tuple:
    """Bound a GetAppErrors payload. Returns ``(rows, truncation_note)``.

    Two passes: clip every stack trace to
    ``_APP_ERRORS_MAX_DETAIL_CHARS``, then emit entries until the running
    character total would exceed ``_APP_ERRORS_MAX_CHARS``. At least one entry
    always comes back — a single oversized row is clipped, never dropped, or
    the tool would answer a real error with an empty list.
    """
    import json as _json

    capped: List[Dict[str, Any]] = []
    used = 0
    detail_clipped = 0
    for row in rows:
        entry = {k: v for k, v in dict(row or {}).items() if v is not None}
        detail = entry.get("detail")
        if isinstance(detail, str) and len(detail) > _APP_ERRORS_MAX_DETAIL_CHARS:
            entry["detail"] = _clip(detail, _APP_ERRORS_MAX_DETAIL_CHARS)
            detail_clipped += 1
        try:
            size = len(_json.dumps(entry, default=_json_default, separators=(",", ":")))
        except Exception:  # noqa: BLE001 — sizing must never fail the tool
            size = _APP_ERRORS_MAX_DETAIL_CHARS
        if capped and used + size > _APP_ERRORS_MAX_CHARS:
            break
        capped.append(entry)
        used += size

    notes = []
    if len(capped) < len(rows):
        notes.append(
            f"{len(rows) - len(capped)} more matching entries omitted to stay "
            f"under the {_APP_ERRORS_MAX_CHARS}-character output cap"
        )
    if detail_clipped:
        notes.append(
            f"{detail_clipped} stack trace(s) clipped to "
            f"{_APP_ERRORS_MAX_DETAIL_CHARS} characters (pass its id as error_id "
            "for the full trace)"
        )
    if not notes:
        return capped, None
    return capped, (
        "; ".join(notes)
        + ". Narrow the query (source, since_minutes, this_session_only) "
        "rather than raising limit."
    )


async def _read_app_errors(args: Dict[str, Any], session_id: Optional[str]) -> Dict[str, Any]:
    """The GetAppErrors payload for THIS worker. Raises ``ValueError`` for a
    refusal the caller reports as the tool error."""
    from app.db import error_logs

    limit = max(1, min(int(args.get("limit") or 10), _APP_ERRORS_MAX_LIMIT))
    source = (args.get("source") or "").strip() or None
    min_level = (args.get("min_level") or "ERROR").strip().upper()
    levels = _APP_ERROR_LEVELS.get(min_level)
    if levels is None:
        raise ValueError(
            f"min_level must be one of "
            f"{', '.join(sorted(_APP_ERROR_LEVELS))} (got {min_level!r})."
        )
    since = None
    since_minutes = args.get("since_minutes")
    if since_minutes:
        try:
            since = datetime.now(timezone.utc) - timedelta(minutes=float(since_minutes))
        except (TypeError, ValueError):
            since = None
    sess = session_id if args.get("this_session_only") else None

    error_id = (args.get("error_id") or "").strip()
    if error_id:
        errors = await asyncio.to_thread(
            error_logs.get_recent_errors, limit=1, error_id=error_id,
            session_id=sess,
        )
        if not errors:
            raise ValueError("Error record not found in the requested scope.")
        return {"error_id": error_id, **_detail_page(errors[0].get("detail") or "", args)}

    errors = await asyncio.to_thread(
        error_logs.get_recent_errors,
        limit=limit,
        source=source,
        session_id=sess,
        since=since,
        levels=levels,
    )
    matched = len(errors)
    errors, truncated = _cap_app_errors(errors)
    payload = {
        "errors": errors,
        "count": len(errors),
        "min_level": min_level,
    }
    if truncated:
        payload["truncated"] = truncated
        payload["matched"] = matched
    elif min_level == "ERROR" and not errors:
        # The failure this tool was built to prevent: an agent read
        # count: 0 as "the app is fine" while the thing it was chasing
        # sat one level down.
        payload["note"] = (
            "no ERROR-level records matched — this is not proof nothing "
            "went wrong; retry with min_level: \"WARNING\"."
        )
    return payload


async def _read_app_logs(args: Dict[str, Any]) -> Dict[str, Any]:
    """The GetAppLogs payload for THIS worker. Raises ``ValueError`` for a
    refusal the caller reports as the tool error."""
    from app.api.logs import ring_handler

    try:
        limit = int(args.get("limit") or _APP_LOGS_DEFAULT_LIMIT)
    except (TypeError, ValueError):
        limit = _APP_LOGS_DEFAULT_LIMIT
    limit = max(1, min(limit, _APP_LOGS_MAX_LIMIT))
    level = (args.get("level") or "").strip().upper() or None
    if level is not None and level not in _APP_LOG_LEVELS:
        raise ValueError(
            f"level must be one of {', '.join(sorted(_APP_LOG_LEVELS))} "
            f"(got {level!r})."
        )
    search = (args.get("search") or "").strip().lower() or None
    cutoff = None
    since_minutes = args.get("since_minutes")
    if since_minutes:
        try:
            cutoff = datetime.now(timezone.utc) - timedelta(
                minutes=float(since_minutes)
            )
        except (TypeError, ValueError):
            cutoff = None

    buffer = list(ring_handler.buffer)
    record_id = (args.get("record_id") or "").strip()
    if record_id:
        record = next((r for r in buffer if _log_record_id(r) == record_id), None)
        if record is None:
            raise ValueError("Log record unavailable: it was evicted or this process restarted.")
        return {"record_id": record_id, **_detail_page(record.message, args)}
    lines, matched, used = [], 0, 0
    for record in reversed(buffer):  # newest first
        if level and record.level != level:
            continue
        if search and search not in record.message.lower():
            continue
        if cutoff is not None and not _log_record_after(record, cutoff):
            continue
        matched += 1
        if len(lines) >= limit or used >= _APP_LOGS_MAX_CHARS:
            continue
        message = _clip(record.message, _APP_LOGS_MAX_LINE_CHARS)
        used += len(message)
        line = {
            "timestamp": record.timestamp,
            "level": record.level,
            "logger": record.logger_name,
            "message": message,
        }
        if message is not record.message:
            # Only a clipped line has more to read: its id pages the rest.
            line = {"record_id": _log_record_id(record), **line}
        lines.append(line)
    payload: Dict[str, Any] = {
        "lines": lines,
        "count": len(lines),
        "matched": matched,
        "buffered": len(buffer),
    }
    if matched > len(lines):
        payload["truncated"] = (
            f"{matched - len(lines)} more matching line(s) omitted. "
            "Narrow with search / level / since_minutes rather than "
            "raising limit."
        )
    elif not lines:
        payload["note"] = (
            "nothing matched. The buffer holds only this process's "
            "recent lines and is empty after a restart; try a wider "
            "search or drop the level filter."
        )
    return payload


# ── GetAppErrors / GetAppLogs on another worker ─────────────────────────────
#
# ``worker`` sends the same read to another of the owner's workers over the
# signed control channel (action ``app-logs``). The peer runs the readers
# above, so caps and redaction are its own local ones; the answer is labelled
# with the worker it came from. A bad pick is refused, never read here.
APP_LOGS_ACTION = "app-logs"
_APP_LOGS_PEER_TIMEOUT = 20.0
#: The arguments a peer is sent. ``worker`` is not among them: no second hop.
_APP_LOGS_ARGS = {
    "errors": ("error_id", "offset", "max_chars", "limit", "min_level", "source",
               "this_session_only", "since_minutes"),
    "logs": ("limit", "record_id", "offset", "max_chars", "level", "search", "since_minutes"),
}
_APP_LOGS_TOOLS = {"errors": "GetAppErrors", "logs": "GetAppLogs"}


async def _read_app_kind(kind: str, args: Dict[str, Any], session_id: Optional[str]) -> Dict[str, Any]:
    if kind == "errors":
        return await _read_app_errors(args, session_id)
    return await _read_app_logs(args)


async def _app_read_on_worker(kind: str, args: Dict[str, Any], session_id: Optional[str]) -> Dict[str, Any]:
    """Run GetAppErrors/GetAppLogs on the worker ``args['worker']`` names."""
    from app.network import control, runners

    tool_name = _APP_LOGS_TOOLS[kind]
    try:
        row = await asyncio.to_thread(
            runners.resolve_worker, args.get("worker"),
            instead="omit worker to read this worker", refused="nothing was read",
        )
    except ValueError as exc:
        return _err(str(exc))
    name = row.get("device_name") or row["device_id"]
    forwarded = {key: args[key] for key in _APP_LOGS_ARGS[kind] if key in args}
    try:
        if row.get("is_self"):
            payload = await _read_app_kind(kind, forwarded, session_id)
        else:
            payload = await control.call(
                row["device_id"], APP_LOGS_ACTION,
                {"kind": kind, "args": forwarded, "session_id": session_id},
                timeout=_APP_LOGS_PEER_TIMEOUT,
            )
    except ValueError as exc:
        return _err(str(exc), worker=name)
    except control.ControlRefused as exc:
        if "Unknown control action" in str(exc):
            return _err(f"{name} runs an older release that cannot share its logs; "
                        "nothing was read. Ask the owner to update it.", worker=name)
        return _err(f"{name} refused the read: {exc}", worker=name)
    except control.RunnerUnreachable as exc:  # maybe-applied: a read
        return _err(f"{name} could not be reached: {exc}; nothing was read.", worker=name)
    except Exception as exc:  # noqa: BLE001
        logger.exception("%s on %s failed", tool_name, name)
        return _err(f"failed to read {name}: {exc}", worker=name)
    if not isinstance(payload, dict):
        return _err(f"{name} sent an unreadable answer; nothing was read.", worker=name)
    return _ok_compact({"worker": name, **payload})


async def handle_peer_app_logs(body: Dict[str, Any], from_device: str) -> Dict[str, Any]:
    """``app-logs`` control action: this worker's errors or log for a peer.

    Only another active worker of this account may ask; a phone or other
    client member is refused. Validation errors raise ``ValueError`` (400).
    """
    from app.network import engine, membership

    ctx = engine.context()
    member = ctx.member(from_device) if ctx is not None else None
    if (member is None or member.kind != membership.KIND_WORKER
            or member.status != membership.STATUS_ACTIVE):
        raise PermissionError("Only this account's workers can read this worker's logs")
    kind = body.get("kind")
    if kind not in _APP_LOGS_ARGS:
        raise ValueError("kind must be errors or logs")
    raw = body.get("args")
    if not isinstance(raw, dict):
        raise ValueError("args must be an object")
    session = body.get("session_id")
    session = session if isinstance(session, str) and 0 < len(session) <= 200 else None
    args = {key: raw[key] for key in _APP_LOGS_ARGS[kind] if key in raw}
    return await _read_app_kind(kind, args, session)


def _strip_ansi(text: str) -> str:
    """Fluid's ANSI scrubber, imported lazily and never fatal."""
    try:
        from fluid.tools.builtins._util import strip_ansi
    except Exception:  # noqa: BLE001 — cosmetics must never break a read
        return text
    return strip_ansi(text)


def _all_still_running(tasks: Any) -> bool:
    """True when ``tasks`` is non-empty and every entry is still running."""
    records = [t for t in (tasks or []) if isinstance(t, dict)]
    if not records:
        return False
    return all(t.get("status") == "running" for t in records)


def _agent_report_fields(task_id: str, record: Dict[str, Any]) -> Dict[str, Any]:
    """``report_head``/``report_path``/``report_chars`` for a finished worker.

    TaskGet's retrieval seam. A background Task worker finishes long after the
    call that launched it returned, so its report reaches the parent only
    through this record; without these fields a parent would have to guess
    where the report lives, or redo its child's work.

    The stored path is preferred; ``final_turn_outcome`` is the fallback for
    workers that completed BEFORE the path was recorded. Never raises — a
    failure here degrades TaskGet to what it already returned.

    ``report_path`` is ALWAYS in the returned dict, ``None`` when there is no
    readable file (for example, a removed worktree), so a caller's
    ``j['report_path']`` never raises a KeyError.
    """
    fields: Dict[str, Any] = {"report_path": None}
    try:
        from app.core.task_dispatch import report_glance

        path = record.get("reportPath") or record.get("report_path")
        chars = record.get("reportChars")
        if chars is None:
            chars = record.get("report_chars")
        head: Optional[str] = None
        if path:
            try:
                from pathlib import Path

                text = Path(path).read_text(encoding="utf-8")
                head = report_glance(text)
                chars = len(text)
                fields["report_path"] = str(path)
                # A worker continued with SendMessage reports again; report_path
                # is always its LATEST round and the earlier ones stay listed.
                from app.core.task_dispatch import earlier_task_reports

                earlier = earlier_task_reports(str(path))
                if earlier:
                    fields["earlier_report_paths"] = earlier
            except OSError:
                # The row remembers a file that is gone (worktree removed,
                # different runner). Fall through to the event log rather than
                # handing back a path nothing can read.
                logger.debug("TaskGet: report file unreadable at %s", path)
        if head is None:
            from app.core import provider_agent as pa

            outcome = pa.final_turn_outcome(task_id)
            if outcome.get("terminal_found") and not outcome.get("error"):
                report, _ = pa.bound_report(pa.final_assistant_text(task_id))
                if report:
                    head = report_glance(report)
                    chars = len(report)
        if head is None:
            return {}
        fields["report_head"] = head
        if chars is not None:
            fields["report_chars"] = chars
        fields["note"] = (
            "report_head is the complete report; nothing further to read."
            if chars is not None and chars <= len(head)
            else (
                f"report_head is the start and end of a report of {chars} characters."
                + (
                    " The middle is in the file at report_path — read it with "
                    "Read(offset=..., limit=...) only if report_head does not "
                    "already answer your question."
                    if fields.get("report_path")
                    else " The middle is in the worker session transcript."
                )
            )
        )
    except DamagedBlockError as exc:
        return {**fields, "note": f"The report cannot be read: {exc}"}
    except Exception:  # noqa: BLE001 — inspection must never fail the tool
        logger.debug("TaskGet: report enrichment failed", exc_info=True)
        return {}
    return fields


# ============================================================================
# Background task registry (Monitor / TaskOutput / TaskStop)
# ============================================================================

class _BackgroundTask:
    """A spawned subprocess whose stdout is buffered for later retrieval."""

    def __init__(
        self, task_id: str, command: str, cwd: Optional[str],
        session_id: Optional[str] = None,
    ) -> None:
        self.task_id = task_id
        self.command = command
        self.cwd = cwd
        # The AI Shuffle session that spawned this shell, so its subprocess +
        # reader task can be reaped when that session is finally removed (a
        # Monitor shell deliberately does NOT pin the session open). None for
        # module-level spawns with no session context.
        self.session_id = session_id
        self.lines: List[str] = []
        self._output_bytes = 0
        self.started_at = datetime.now(timezone.utc).isoformat()
        self.exit_code: Optional[int] = None
        self.process: Optional[asyncio.subprocess.Process] = None
        self._reader_task: Optional[asyncio.Task] = None
        # True once the subprocess has been spawned into a process group of
        # its own (see app.core.process_tree.spawn_kwargs). Group-addressed
        # signals — CTRL_BREAK on Windows, killpg on POSIX — are only safe
        # when this holds; otherwise they land on the SERVER's own group.
        self.own_process_group: bool = False
        self._reap_survivors: list[int] = []

    def append_output(self, line: str) -> None:
        # A line-count cap alone allows gigabytes of minified JSON/build output.
        # Account for Python's Unicode storage, not just character/UTF-8 count.
        self.lines.append(line)
        self._output_bytes += sys.getsizeof(line)
        drop = 0
        while (len(self.lines) - drop > _BACKGROUND_LINE_LIMIT
               or self._output_bytes > _BACKGROUND_OUTPUT_BYTES):
            self._output_bytes -= sys.getsizeof(self.lines[drop])
            drop += 1
        if drop:
            del self.lines[:drop]

    def is_running(self) -> bool:
        return self.process is not None and self.process.returncode is None


_background_tasks: Dict[str, _BackgroundTask] = {}
_BACKGROUND_LINE_LIMIT = 5000
_BACKGROUND_OUTPUT_BYTES = 4 * 1024 * 1024  # per task, newest output wins

#: How much the output reader pulls off the pipe per read. Chunked on purpose:
#: ``StreamReader.readline()`` raises ``ValueError`` (from
#: ``LimitOverrunError``) on a line longer than its 64 KiB limit AND discards
#: the buffered chunk, which would kill the reader outright: the task's output
#: stalls while its process keeps running and the task looks stuck. Reading
#: chunks and splitting lines here has no such limit.
_READ_CHUNK_BYTES = 64 * 1024

#: Longest single line kept intact. A minified bundle, a one-line JSON dump or
#: a progress bar with no newline is chopped into pieces of this size rather
#: than buffered forever.
_MAX_LINE_BYTES = 256 * 1024

# Terminal statuses the output reader must not overwrite: each was written by a
# path that knows more than an exit code does (a deliberate stop, or the
# monitor watcher's outcome-derived settle).
_SETTLED_STATUSES = frozenset({"killed", "stopped", "cancelled", "error", "completed"})


def _registry_safe(fn) -> None:
    """Run a task-registry call, swallowing any error so it can never break a
    spawn/reader path. The registry is a best-effort observability surface."""
    try:
        fn()
    except Exception:
        logger.debug("task_registry update failed", exc_info=True)


def is_background_shell_running(task_id: str) -> bool:
    """True when ``task_id`` names a Monitor shell whose subprocess is alive.

    Lets the Stop path tell a healthy long-lived shell (spare it) from a ghost
    registry row whose process already exited (reap it).
    """
    task = _background_tasks.get(task_id)
    return bool(task and task.is_running())


def _session_in_caller_lineage(
    caller_session_id: Optional[str], owner_session_id: Optional[str]
) -> bool:
    """True when ``owner_session_id`` is a worker the caller dispatched.

    Directly or transitively: a grandchild's task is still the caller's work.
    Reuses ``task_dispatch.caller_chain`` — the same upward walk the dispatcher
    uses for depth and admission — so there is one definition of "my lineage".
    Never raises: an unresolvable chain is not a lineage.
    """
    if not caller_session_id or not owner_session_id:
        return False
    if caller_session_id == owner_session_id:
        return True
    try:
        from app.core.task_dispatch import caller_chain

        rows, root_id, _depth = caller_chain(owner_session_id)
    except Exception:  # noqa: BLE001 — scoping must never fail a read
        logger.debug("lineage check failed for %s", owner_session_id, exc_info=True)
        return False
    ancestors = {row.get("id") for row in (rows or []) if isinstance(row, dict)}
    ancestors.add(root_id)
    return caller_session_id in ancestors


def _resolve_task_scope(
    task_id: str, session_id: Optional[str]
) -> "tuple[Optional[_BackgroundTask], Optional[str], Optional[str]]":
    """``(shell, owner_session_id, relation)`` for a task id this session named.

    ``relation`` is ``"own"``, ``"lineage"`` (a worker this session dispatched,
    at any depth) or ``"foreign"``; ``None`` when the id is unknown here.

    The leak this closes: ``_background_tasks`` is a process-global dict, and
    a caller could otherwise read another session's live shell and be told to
    "park; you will be woken on completion" by a task whose completion wakes
    someone else. Reading a worker's task is legitimate; being told you will be
    woken by it is not.
    """
    shell = _background_tasks.get(task_id)
    owner = shell.session_id if shell is not None else None
    if shell is None:
        # No live shell. It may still be a task registered under a worker
        # session in this caller's lineage (an agent task, or a shell whose
        # process is gone but whose record survives).
        for candidate in _sessions_holding_task(task_id):
            if candidate == session_id:
                return None, candidate, "own"
            if _session_in_caller_lineage(session_id, candidate):
                return None, candidate, "lineage"
            owner = owner or candidate
        return None, owner, ("foreign" if owner else None)
    if owner is None or session_id is None or owner == session_id:
        # A module-level spawn (no session) has no scope to violate.
        return shell, owner, "own"
    if _session_in_caller_lineage(session_id, owner):
        return shell, owner, "lineage"
    return None, owner, "foreign"


def _sessions_holding_task(task_id: str) -> List[str]:
    """Session ids whose registry knows ``task_id`` (live or recently terminal)."""
    try:
        from app.core.task_registry import task_registry

        return list(task_registry.sessions_with_task(task_id))
    except Exception:  # noqa: BLE001 — a lookup miss is just a miss
        logger.debug("registry owner lookup failed for %s", task_id, exc_info=True)
        return []


def _foreign_task_error(task_id: str, owner_session_id: Optional[str]) -> Dict[str, Any]:
    """The "not yours" answer, distinct from "not found".

    Two different failures wore the same message: an id that never existed, and
    an id that exists in another session. The second is recoverable — read the
    worker's own transcript, or ask the worker to report it — and the model
    cannot tell which it is looking at without being told.
    """
    return _err(
        "This task belongs to a different session, so it cannot be read from "
        "here. If it is a worker's Monitor task, its result reaches you in the "
        "worker's report; otherwise read the worker session directly.",
        task_id=task_id,
        owner_session_id=owner_session_id,
    )


async def _stop_own_subagent(session_id: str, task_id: str, record: Dict[str, Any]) -> Dict[str, Any]:
    """TaskStop on a subagent: stop it if this session started it (#1805).

    The stop is the task card's Stop (``stop_session_task``) with the parent
    agent's attribution. A local worker is supervised under the session that
    started it; a child on another worker under the conversation's root, with
    its direct caller in the dispatch row. A worker a nested subagent started
    is only listed here for routing, so it is refused, not stopped.
    """
    from app.core import provider_agent_supervisor
    from app.core.query_session_lifecycle import stop_session_task
    from app.core.task_registry import AGENT_STOP_REASON, PARENT_AGENT_STOP_SUMMARY
    from app.db import remote_tasks

    if record.get("status") != "running":
        return _ok({"task_id": task_id, "kind": "agent", "running": False,
                    "status": record.get("status"), "detail": "already finished"})
    dispatch = await asyncio.to_thread(remote_tasks.get_dispatch, task_id)
    if dispatch is not None and dispatch.get("owner_session_id") == session_id:
        holder = dispatch["root_session_id"]
    elif dispatch is None and provider_agent_supervisor.get_worker(session_id, task_id) is not None:
        holder = session_id
    else:
        return _err(
            "This subagent was started by another agent in this conversation, "
            "so only that agent can stop it (or the owner, with Stop on its "
            "task card).",
            task_id=task_id, kind="agent", status=record.get("status"),
        )
    result = await stop_session_task(holder, task_id, source=AGENT_STOP_REASON)
    payload = {"task_id": task_id, "kind": "agent", "running": False,
               "status": "killed", "reason": AGENT_STOP_REASON,
               "summary": PARENT_AGENT_STOP_SUMMARY}
    if result.get("detail"):
        payload["detail"] = result["detail"]
    if not result.get("ok"):
        return _err(f"Could not stop the subagent: {result.get('detail') or 'unknown error'}",
                    task_id=task_id, kind="agent")
    return _ok(payload)


async def stop_background_shell_task(
    task_id: str,
    session_id: Optional[str] = None,
    *,
    summary: Optional[str] = None,
    reason: Optional[str] = None,
    suppress_wake: bool = True,
) -> Optional[Dict[str, Any]]:
    """Force-stop a Monitor shell background task by id.

    Kills the tracked subprocess AND its descendants
    (:func:`app.core.process_tree.kill_process_tree`: graceful group signal,
    escalating to SIGKILL / ``taskkill /F /T``), then VERIFIES the outcome
    before answering. Shared by the ``TaskStop`` MCP tool and the UI "stop
    task" endpoint.

    The verification is the point. Terminating the shell is not a stop while
    the thing the shell started (say, a dev server three processes down under
    Git Bash's nested bash) still holds its listening socket. When descendants
    survive, this says so: ``running`` stays true and ``warning`` names the
    pids (and the ports they still hold).

    ``summary``/``reason`` attribute the kill on the registry row (and so on the
    terminal chip built from it). Optional and never destructive: an attribution
    already on the record — the one ``monitor_spawn._enforce_deadline`` stamps
    before it calls here, for instance — always wins, and a shell stopped with
    no attribution at all falls back to a plain "stopped" line rather than a
    blank one.

    ``suppress_wake`` (ON by default, because every caller but one is a
    DELIBERATE stop) means the terminal frame the watcher fires a moment from
    now must not reach the model: no wake turn and no mid-turn steer (an agent
    that stopped its own stale watcher does not need a ``<task-notification>``
    telling it the thing it just stopped had stopped). The engine is still told
    the task is terminal HERE, since the suppressed frame will not get that
    far — without it fluid keeps the dead id in ``_background_pending`` and
    lists it on every later ``SessionParked``. The deadline enforcer passes
    ``suppress_wake=False``: a task killed by its own time budget is news the
    parent does not have, and being woken with it is the point.

    Returns a small status dict when ``task_id`` is a known shell task, or
    ``None`` when no such shell task exists — letting callers fall through to
    agent-task handling.
    """
    task = _background_tasks.get(task_id)
    if not task:
        return None
    from app.core.process_tree import kill_process_tree, survivor_warning

    # Attribute the stop and latch the wake suppression BEFORE the process is
    # touched. The watcher polls ``is_running`` and settles the moment the
    # process dies; when the registry writes came AFTER the kill, a fast
    # settle read an unattributed exit and delivered an "error"/"killed"
    # <task-notification> steer for a task the model had just stopped itself.
    # Orphans do NOT keep the row
    # running — the shell itself is gone and nothing would ever settle it —
    # but they are reported to the caller.
    if session_id:
        from app.core.task_registry import (
            AGENT_STOP_REASON,
            AGENT_STOP_SUMMARY,
            task_registry,
        )

        # Default attribution: this function only ever runs because SOMEBODY
        # asked for the stop, and by far the most common somebody is the model
        # firing ``TaskStop`` at its own watcher or dev server. Saying so keeps
        # that out of the failure vocabulary (the chip reads "cancelled", not a
        # red cross) and out of the blank-summary bucket. Callers with a better
        # answer pass one; an attribution ALREADY on the row always wins — the
        # timeout path stamps its own before calling here and relies on this
        # leaving it alone (``complete_task`` only overwrites what it is given).
        recorded = task_registry.get_task(session_id, task_id) or {}
        kill_summary = (
            None if recorded.get("summary") else (summary or AGENT_STOP_SUMMARY)
        )
        kill_reason = (
            None if recorded.get("reason") else (reason or AGENT_STOP_REASON)
        )
        _registry_safe(
            lambda: task_registry.complete_task(
                session_id, task_id, "killed",
                summary=kill_summary, reason=kill_reason,
            )
        )
        if suppress_wake:
            _registry_safe(
                lambda: task_registry.suppress_wake(session_id, task_id)
            )
    survivors: List[int] = []
    if task.process is not None:
        survivors = await kill_process_tree(
            task.process, own_process_group=task.own_process_group
        )
    if session_id and suppress_wake:
        await _retire_stopped_shell(session_id, task_id)
    result: Dict[str, Any] = {
        "task_id": task_id,
        "kind": "shell",
        "running": task.is_running() or bool(survivors),
        "exit_code": task.exit_code,
    }
    if survivors:
        result["survivors"] = survivors
        result["warning"] = survivor_warning(task_id, survivors)
        logger.warning(
            "TaskStop left orphans for shell %s: %s", task_id, survivors
        )
    return result


async def _retire_stopped_shell(session_id: str, task_id: str) -> None:
    """Tell the ENGINE a deliberately-stopped shell is terminal. Never raises.

    The wake-suppression above drops the watcher's terminal frame at the
    scheduler's entry point, which is what stops the pointless notification —
    but that frame is also what normally submits the ``BackgroundTaskFinished``
    fluid needs to drop the id from ``_background_pending``. Submitting it here
    keeps both properties: nothing wakes, and nothing is parked on a task that
    is already dead. ``retire_task_terminals`` is ``wake=False`` by
    construction, so this cannot start a turn.
    """
    try:
        from app.core import turn_scheduler
        from app.core.task_registry import task_registry

        record = task_registry.get_task(session_id, task_id) or {}
        await turn_scheduler.retire_task_terminals(session_id, [{
            "task_id": task_id,
            "status": record.get("status") or "killed",
            "summary": record.get("summary") or "",
            "kind": "shell",
        }])
        from app.core.turn_finalize import settle_stopped_monitor_parks

        await settle_stopped_monitor_parks(session_id)
    except Exception:  # noqa: BLE001 — bookkeeping never fails a stop.
        logger.debug(
            "engine retirement failed for stopped shell %s/%s",
            session_id, task_id, exc_info=True,
        )


# Strong references to in-flight reap tasks so the fire-and-forget scheduler
# below does not let them be garbage-collected mid-run.
_reap_tasks: set = set()


async def _settle_reaped_shell(session_id: str, task_id: str) -> None:
    """Record the terminal transition for a shell the session reap just killed.

    The reap cancels the shell's ``_reader`` before terminating the process, so
    the reader's own ``complete_task`` never runs — without an explicit settle
    the task stays "running" forever: the in-memory registry row (when it still
    exists), the durable ``background_tasks`` mirror, and the UI chip built from
    it.

    Two shapes, matching teardown ordering at the call sites:

    - registry row still present and running → ``complete_task("killed")``
      (persists the durable mirror and fires the guaranteed terminal chip);
    - registry already cleared (callers run ``clear_session`` BEFORE scheduling
      this reap) → settle the durable row directly and emit the terminal
      ``task.updated`` frame, mirroring the stop-click durable force-settle.

    Best-effort in every direction: a settle failure must never block the reap.
    """
    from app.core.task_registry import task_registry

    record = task_registry.get_task(session_id, task_id)
    if record is not None:
        if record.get("status") == "running":
            _registry_safe(
                lambda: task_registry.complete_task(session_id, task_id, "killed")
            )
        return
    try:
        from app.db.background_tasks import (
            TERMINAL_STATUSES,
            get_background_task,
            mark_background_task_killed,
        )
        from app.core.turn_recorder import record_task_settle_frame

        row = await asyncio.to_thread(get_background_task, task_id, session_id)
        if row is None or row.get("status") in TERMINAL_STATUSES:
            return
        await asyncio.to_thread(mark_background_task_killed, task_id, session_id)
        from app.core.task_persistence import broadcast_running_task_presence
        await broadcast_running_task_presence([session_id])
        if task_registry.mark_chipped(session_id, task_id, "terminal"):
            await record_task_settle_frame(
                session_id, task_id, "killed",
                "Background task stopped with its session",
                reason="session_teardown", tool_use_id=row.get("tool_use_id"),
            )
    except Exception:  # noqa: BLE001 — settle is best-effort observability
        logger.debug(
            f"Durable settle for reaped shell {task_id} failed", exc_info=True
        )


def session_background_shell_ids(session_id: str) -> set[str]:
    """The Monitor shells a session has right now, to stop later by identity."""
    return {tid for tid, task in list(_background_tasks.items()) if task.session_id == session_id}


async def stop_session_background_shells(
    session_id: str, *, require_stopped: bool = False,
    only: Optional[set[str]] = None,
) -> int:
    """Terminate + reap every Monitor shell spawned by a session (U2).

    Monitor shells deliberately do NOT pin a live session open (see
    task_registry — they are excluded from the background-work guard), so when the
    session is finally removed its shells would otherwise STRAND: the subprocess
    keeps running, its ``_reader`` task awaits ``readline()`` forever (for a
    long-running command like ``tail -f``), and the ``_background_tasks`` entry —
    with its line buffer — leaks for the whole process lifetime. This stops each
    subprocess (escalating to kill after 5s), cancels the reader, drops the
    registry entry, and settles the task's registry/durable row to ``killed``
    (see ``_settle_reaped_shell`` — the cancelled reader can no longer do it).
    Also reaps already-finished shells, bounding the dict's growth to session
    lifetime.

    With require_stopped, termination errors or surviving descendants raise and
    leave the task tracked. Checkout deletion must await this strict mode rather
    than schedule the fire-and-forget wrapper.

    With only, stop just those shells: a Stop that has outlived its turn must not
    reach a shell started since.

    Returns the number of shell tasks reaped.
    """
    victims = [
        (tid, t) for tid, t in list(_background_tasks.items())
        if t.session_id == session_id and (only is None or tid in only)
    ]
    reaped = 0
    for tid, task in victims:
        # An exited shell is not proof that descendants released the cwd.
        # Only check these PIDs; never kill them by number on a later retry.
        if task._reap_survivors:
            from app.core.process_tree import pid_alive

            task._reap_survivors = [pid for pid in task._reap_survivors if pid_alive(pid)]
            if task._reap_survivors:
                if require_stopped:
                    raise RuntimeError(f"Session shell {tid} still has live processes")
                continue
        # Cancel the reader first so it stops touching task/registry state.
        rt = task._reader_task
        if rt is not None and not rt.done():
            rt.cancel()
            await asyncio.gather(rt, return_exceptions=True)
        # Terminate the subprocess AND its descendants, escalating to a forced
        # tree kill after 5s. Killing only the shell would leave whatever it
        # started (a dev server, typically) running for the life of the host.
        proc = task.process
        if proc is not None and proc.returncode is None:
            from app.core.process_tree import kill_process_tree

            try:
                survivors = await kill_process_tree(
                    proc, own_process_group=task.own_process_group
                )
                if survivors:
                    task._reap_survivors = survivors
                    logger.warning(
                        "Session reap left orphan pids for shell %s: %s",
                        tid, survivors,
                    )
                    if require_stopped:
                        raise RuntimeError(f"Session shell {tid} still has live processes")
                    continue
            except Exception:
                logger.debug(f"Error terminating background shell {tid}", exc_info=True)
                if require_stopped:
                    raise
        _background_tasks.pop(tid, None)
        await _settle_reaped_shell(session_id, tid)
        reaped += 1
    if reaped:
        logger.info(
            f"Reaped {reaped} background shell(s) for ended session {session_id}"
        )
    return reaped


def reap_session_background_shells(session_id: str) -> None:
    """Schedule async reap of a session's Monitor shells (non-blocking).

    Fire-and-forget so callers (session teardown/eviction paths, which may
    hold locks) are never blocked by the up-to-5s terminate/kill escalation.
    A no-op when called with no running event loop.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    t = loop.create_task(stop_session_background_shells(session_id))
    _reap_tasks.add(t)
    t.add_done_callback(_reap_tasks.discard)


async def _emit_shell_start_frame(
    session_id: str, task_id: str, command: str, tool_use_id: Optional[str]
) -> None:
    """Durable RUNNING chip row for a freshly spawned Monitor shell.

    A Monitor shell is the one background task with NO durable start-phase
    surface of its own: the fluid ``TaskStarted`` mirror only exists on the
    native leg, and the terminal-surface guarantee
    (``chat_ws_handler._surface_terminal_notification``) fires on FAILURE only.
    Without this row a running server started by the agent would leave nothing
    in the log to replay and vanish from the chip strip on reload or session
    switch.

    Latched once per task lifetime, sharing the ``mark_chipped(..., "start")``
    latch with the in-stream mirror (``turn_recorder._translate_shared``), so
    the native leg — where both fire — still records exactly one row.
    """
    try:
        from app.core.turn_recorder import record_task_start_frame

        await record_task_start_frame(
            session_id, task_id, description=command, tool_use_id=tool_use_id,
        )
    except Exception:  # noqa: BLE001 — a chip must never break a spawn
        logger.debug(
            f"start frame for background shell {task_id} failed", exc_info=True
        )


async def _emit_shell_settle_frame(
    session_id: str, task_id: str, status: str
) -> None:
    """Durable terminal chip row for a Monitor shell that ran to completion.

    ``complete_task``'s guaranteed terminal notification covers error/killed
    only, so without this a CLEANLY completed shell would settle in the
    registry and in ``background_tasks`` but append nothing to the event log —
    and the reducer deliberately exempts ``kind === 'shell'`` summaries from
    the turn-completed staleness heal, so the chip this task's start row
    painted would replay as "running" forever.

    Shares the ``mark_chipped(..., "terminal")`` latch with every other terminal
    producer, so the failure path (which routes through the terminal-surface
    guarantee) still emits exactly one row and history shows one entry per task.
    """
    try:
        from app.core.task_registry import task_registry
        from app.core.turn_recorder import record_task_settle_frame

        if not task_registry.mark_chipped(session_id, task_id, "terminal"):
            return
        record = task_registry.get_task(session_id, task_id) or {}
        await record_task_settle_frame(
            session_id, task_id, status, record.get("summary"),
            tool_use_id=record.get("tool_use_id"),
        )
    except Exception:  # noqa: BLE001 — a chip must never break a completion
        logger.debug(
            f"settle frame for background shell {task_id} failed", exc_info=True
        )


async def _read_lines(stream: Any):
    """Yield newline-terminated chunks from ``stream``, with NO line limit.

    ``StreamReader.readline()`` raises ``ValueError`` on a line longer than the
    stream's 64 KiB limit — and clears the buffer on the way out, so the
    exception is not even recoverable in place. Nothing caught it: the reader
    task died, the task's output froze mid-run while the process kept going,
    and the shell looked hung (live production occurrence — a minified bundle
    on one line is enough). Reading fixed chunks and splitting on newlines here
    has no limit at all; an over-long line is emitted in ``_MAX_LINE_BYTES``
    pieces so the buffer cannot grow without bound either.

    Bytes are buffered, not text, so a multi-byte character is only ever split
    at a forced chop — never at a chunk boundary.
    """
    buffer = b""
    while True:
        chunk = await stream.read(_READ_CHUNK_BYTES)
        if not chunk:
            if buffer:
                yield buffer
            return
        buffer += chunk
        while True:
            index = buffer.find(b"\n")
            if index < 0:
                break
            yield buffer[: index + 1]
            buffer = buffer[index + 1:]
        while len(buffer) > _MAX_LINE_BYTES:
            yield buffer[:_MAX_LINE_BYTES]
            buffer = buffer[_MAX_LINE_BYTES:]


def sh_fallback_command(command: str, cwd: Optional[str]) -> str:
    """``command``, or ``sh <path>`` when it names a script with no exec bit.

    A launch script a worker wrote without ``chmod +x`` fails with
    ``/bin/sh: 1: …/launch-backend.sh: Permission denied`` and exit 126, which
    costs the agent a whole Monitor cycle. Nothing has run at that point, so
    running it through the shell instead is safe and loses nothing.

    Deliberately narrow: the command must be exactly one token, that token must
    name a file by path (``./launch.sh``, ``scripts/run.sh``, ``/abs/run.sh``)
    that exists, is a regular file, and is readable but not executable, and
    the platform must have an exec bit at all (never on Windows, where
    ``os.access(X_OK)`` answers about file extensions).

    A bare name (``ls``) is never rewritten. The shell looks a bare name up on
    PATH, and the permission check rated the command on that reading; turning
    it into ``sh ls`` would run a file of that name from the working folder
    after the check had cleared a different command. A command named by path
    is never rated read-only, so the rewrite stays behind the same prompt.
    """
    import os
    import shlex

    text = (command or "").strip()
    if os.name == "nt" or not text or text.startswith(("sh ", "bash ", "sudo ")):
        return command
    try:
        parts = shlex.split(text)
    except ValueError:
        return command
    if len(parts) != 1:
        return command
    path = parts[0]
    if "/" not in path:
        return command
    candidate = path if os.path.isabs(path) else os.path.join(cwd or "", path)
    try:
        if not os.path.isfile(candidate):
            return command
        if os.access(candidate, os.X_OK) or not os.access(candidate, os.R_OK):
            return command
    except OSError:
        return command
    logger.info(
        "Monitor: %s is not executable — running it as `sh %s`", path, path
    )
    return f"sh {shlex.quote(path)}"


async def _end_unregistered_shell(creation: "asyncio.Future[Any]") -> None:
    """End a shell whose start was abandoned before it was registered."""
    try:
        proc = await creation
    except BaseException:  # noqa: BLE001 — no child was created
        return
    from app.core.process_tree import kill_process_tree
    try:
        await kill_process_tree(proc, own_process_group=True)
    except Exception:  # noqa: BLE001 — best effort; the restart ends it anyway
        logger.warning("Could not end an abandoned background shell", exc_info=True)


async def _spawn_background(
    command: str,
    cwd: Optional[str],
    session_id: Optional[str] = None,
    tool_use_id: Optional[str] = None,
) -> _BackgroundTask:
    task_id = str(uuid.uuid4())[:8]
    # A script with no exec bit never runs; `sh <path>` does. Applied before the
    # task records its command so TaskList shows what actually ran.
    command = sh_fallback_command(command, cwd)
    task = _BackgroundTask(task_id=task_id, command=command, cwd=cwd, session_id=session_id)
    # Run through the SAME shell fluid's Bash resolves (Git Bash on Windows,
    # sh/bash on POSIX) — create_subprocess_shell would use cmd.exe on
    # Windows, breaking every POSIX-syntax command the model writes for the
    # shell the environment block declares. stdin is closed so a command
    # that prompts exits instead of inheriting the server's stdin.
    from fluid.tools.shell import pipeline_argv
    from app.core.process_tree import child_env, lower_priority, prefer_for_oom_kill, spawn_kwargs

    # Its own process group on BOTH platforms (POSIX session / Windows
    # CREATE_NEW_PROCESS_GROUP) so the stop path can address the whole tree,
    # and a UTF-8 environment so a child Python printing anything outside
    # cp1252 doesn't die before it binds its port. The tree runs below the
    # server's CPU priority (child_process_nice) so a test run or build
    # cannot starve the event loop.
    from fluid.tools import agent_runner

    # The task keeps the command as written; only the argv appends the check
    # that reports a failed stage hidden behind the last one (``pytest |
    # tail``), so the settled exit code is that stage's.
    shell_argv = await asyncio.to_thread(pipeline_argv, command)
    argv, spawn_cwd, env = agent_runner.wrap(shell_argv, cwd, child_env())
    # An idle update restart must see this shell from before the process
    # exists until it is registered; refused while one is prepared (#1121).
    admission = restart_fence.admit("background shell") if session_id else None
    creation = None
    registered = False
    try:
        creation = asyncio.ensure_future(asyncio.create_subprocess_exec(
            *argv,
            cwd=spawn_cwd,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            **spawn_kwargs(),
        ))
        if admission is not None:
            admission.hold_until(creation)
        # Shielded: a cancelled caller cannot prove no child was created.
        proc = await asyncio.shield(creation)
        lower_priority(proc)
        prefer_for_oom_kill(proc)
        task.process = proc
        task.own_process_group = True
        # On disk, so a restart after an abrupt server death can find this shell
        # (and the dev server it may start) again instead of leaving it orphaned.
        from app.core import process_ledger
        await (admission.to_thread if admission is not None else asyncio.to_thread)(
            process_ledger.record_process, proc.pid, "monitor",
            session_id=session_id, task_id=task_id,
        )

        # Register the shell task so TaskList / /live can surface it. Keyed by the
        # AI Shuffle session that spawned it; module-level spawns (no session) skip
        # registration.
        if session_id:
            from app.core.provider import session_admission
            from app.core.task_registry import task_registry
            _registry_safe(
                lambda: task_registry.start_task(
                    session_id, task_id, "shell", command, tool_use_id=tool_use_id,
                    owner_asked=session_admission.owner_asked(session_id),
                )
            )
            registered = True
    except BaseException:
        if admission is not None and creation is not None and not registered:
            # Roll the unregistered child back; busy until it has ended.
            admission.hold_until(asyncio.ensure_future(_end_unregistered_shell(creation)))
        raise
    finally:
        if admission is not None:
            admission.release()
    if session_id:
        # Durable RUNNING chip. Awaited (not fire-and-forget) so the row is in
        # the log before the spawner hands its receipt back to the model — a
        # turn that ends immediately after must not race the frame that makes
        # its shell visible.
        await _emit_shell_start_frame(session_id, task_id, command, tool_use_id)

    async def _reader() -> None:
        assert proc.stdout is not None
        async for line in _read_lines(proc.stdout):
            decoded = line.decode("utf-8", errors="replace").rstrip("\n")
            # Scrub terminal control sequences at the SOURCE, so every consumer
            # of this buffer (TaskOutput, TaskGet, the completion summary the
            # parent is woken with) is clean. The app overrides fluid's
            # supervision here, so fluid's own supervisor-side strip never
            # runs for these lines and the model would otherwise be handed
            # colour codes (which break regexes run over the output).
            # Line-at-a-time is safe: an escape sequence
            # never spans a newline.
            task.append_output(_strip_ansi(decoded))
        task.exit_code = await proc.wait()
        if session_id:
            from app.core.task_registry import task_registry
            from app.core.monitor_spawn import last_exit_marker
            marker = None
            for line in reversed(task.lines):
                marker = last_exit_marker(line)
                if marker is not None:
                    break
            # Settle the first chip using the same inner-command verdict as
            # inline/detached Monitor receipts; terminal chip dedup must not
            # freeze a weaker raw-exit success before those consumers run.
            failed = task.exit_code != 0 or (marker is not None and marker != 0)
            status = "error" if failed else "completed"

            settled: Dict[str, Any] = {}

            def _finish() -> None:
                # Never downgrade a status somebody else settled honestly:
                # a deliberate TaskStop "killed" (terminate() yields a non-zero
                # exit code, indistinguishable from a crash here), or the
                # monitor watcher's outcome-derived "error" for a command that
                # exited 0 while its own last word was `EXIT:1`. The exit code
                # is the WEAKEST of the three signals, so it only fills a gap.
                existing = (
                    task_registry._tasks.get(session_id, {}).get(task_id) or {}
                ).get("status")
                if existing in _SETTLED_STATUSES:
                    settled["status"] = existing
                    return
                from app.core.monitor_spawn import _summarize

                task_registry.complete_task(
                    session_id, task_id, status, summary=_summarize(task.lines),
                )
                settled["status"] = status

            _registry_safe(_finish)
            # Terminal chip row. complete_task's guaranteed notification covers
            # error/killed; this is what settles a shell that exited cleanly, so
            # the running chip its start row painted resolves on replay too.
            # Idempotent by ``mark_chipped``, so a status another path already
            # chipped costs nothing here.
            if settled.get("status"):
                await _emit_shell_settle_frame(session_id, task_id, settled["status"])

    task._reader_task = asyncio.create_task(_reader(), name=f"monitor-{task_id}")
    _background_tasks[task_id] = task
    return task


def _discover_agent_registry(cwd: Optional[str]) -> Optional[Dict[str, Any]]:
    """``{name: AgentDefinition}`` for the file/plugin agents visible from ``cwd``.

    The shape ``app.core.task_dispatch.dispatch_task_tool`` expects for its
    ``agent_registry`` seam — identical to the mapping ``NativeLoop`` publishes
    on ``ctx.extra["agent_registry"]``, built from the same
    ``fluid.context.agents.discover_agents`` walk (project ``.fluid/agents``
    and ``.agents/agents``, the global ``~/.fluid/agents``, and enabled
    plugins; ruling CE6).

    This exists because the DELEGATED (claude CLI) leg runs no fluid engine:
    its Task tool is this MCP one, so without a registry a ``.fluid/agents``
    definition is advertised in the prompt yet answers "Unknown agent" on
    dispatch. Best effort in every direction — no cwd, no fluid, or a bad
    definition returns None and dispatch falls back to DB agents only.
    """
    if not cwd:
        return None
    try:
        from fluid.context.agents import discover_agents

        return {d.name: d for d in discover_agents(cwd)}
    except Exception:  # noqa: BLE001 — discovery must never fail a dispatch
        logger.debug("agent discovery failed for cwd=%s", cwd, exc_info=True)
        return None


# ============================================================================
# App-memory bridge (delegated leg)
# ============================================================================

def _fluid_outcome_result(outcome: Any) -> Dict[str, Any]:
    """A fluid ``ToolOutcome`` as the MCP tool-result envelope (plain text, not JSON —
    the fluid handlers already format for the model)."""
    result: Dict[str, Any] = {
        "content": [{"type": "text", "text": getattr(outcome, "text", "") or ""}]
    }
    if getattr(outcome, "is_error", False):
        result["isError"] = True
    return result


def swarm_bridge_spec(
    task_contract: Any, *, workflow_guidance: bool, park_in_prompt: bool | None = None,
) -> tuple:
    """``(description, input_schema)`` of the bridged Swarm.

    The same text and schema the native leg installs on fluid's Swarm
    (``harness_adapter._install_task_contract``): items offer ``worker``
    exactly when Task does, and when the prompt carries the delegation routing
    (``workflow_guidance``) the workflow coverage and limit rules ride Swarm's
    own docs. Fixed at server build, so the CLI's tool list stays byte-stable.
    """
    from fluid.tools.builtins import swarm as swarm_mod
    from fluid.tools.fragments import SWARM_SCOPE_RULES

    # The bridge withholds Swarm without Task, so with workflow guidance the
    # prompt's "# Background work" block states the park sentence (unless the
    # host cannot guarantee that block reaches the model: park_in_prompt).
    park = workflow_guidance if park_in_prompt is None else park_in_prompt
    description = swarm_mod.describe(park_in_prompt=park)
    if workflow_guidance:
        description = f"{description} {SWARM_SCOPE_RULES}"
    worker = ((task_contract.input_schema or {}).get("properties") or {}).get("worker")
    return description, swarm_mod.input_schema(worker)


def _swarm_bridge_tool(
    tool: Any,
    task_contract: Any,
    *,
    session_id: Optional[str],
    profile_id: Optional[str],
    provider_id: Optional[str],
    cwd: Optional[str],
    agent_registry: Optional[Dict[str, Any]],
    workflow_guidance: bool,
    filter_slot: Optional[Dict[str, Any]] = None,
    park_in_prompt: bool | None = None,
) -> Any:
    """``mcp__builtins__Swarm``: fluid's Swarm handler on a per-call ctx.

    The ctx carries what the native leg's engine ctx carries for Swarm: the
    app's coordinator host (``app.core.swarm.make_handler``) and the Task
    dispatcher (``task_dispatch.make_fluid_dispatcher``) with this session's
    profile and provider, the file/plugin agents the bridged Task dispatches
    to, and the CLI's id for this call, so every item's worker card joins this
    Swarm call as it does on the native leg. Coordinators, ``swarm.updated``
    events, the one completion wake and cancel-on-close are app-session state
    (``app.core.swarm``), so nothing here differs by leg.
    """
    from fluid.tools.builtins import swarm as swarm_mod
    from fluid.tools.registry import ToolCtx, current_tool_use_id

    description, schema = swarm_bridge_spec(
        task_contract, workflow_guidance=workflow_guidance, park_in_prompt=park_in_prompt,
    )

    async def swarm_tool(args: dict) -> dict:
        if not session_id:
            return _fluid_outcome_result(_swarm_unavailable())
        from app.core.swarm import make_handler
        from app.core.task_dispatch import make_fluid_dispatcher

        ctx = ToolCtx(cwd=cwd or ".", session_id=session_id)
        ctx.extra["swarm"] = make_handler(lambda: session_id)
        ctx.extra["task_dispatch"] = make_fluid_dispatcher(
            session_id, profile_id=profile_id, provider_id=provider_id,
        )
        if agent_registry:
            ctx.extra["agent_registry"] = agent_registry
        tool_use_id = current_tool_use_id.get()
        if tool_use_id:
            ctx.extra["tool_use_id"] = tool_use_id
        # fluid's handler refuses a start when Task is not permitted, as on
        # the native leg (whose engine sets tool_filter). The bridge already
        # withholds Swarm then; this is the defence in depth.
        tool_filter = (filter_slot or {}).get("tool_filter")
        if tool_filter is not None:
            ctx.extra["tool_filter"] = tool_filter
        return _fluid_outcome_result(await swarm_mod.handler(args, ctx))

    return tool("Swarm", description, schema)(swarm_tool)


def _swarm_unavailable() -> Any:
    from fluid.tools.registry import ToolOutcome

    return ToolOutcome(text="Swarm requires an active session context.", is_error=True)


def _build_memory_bridge_tools(
    tool: Any, *, session_id: Optional[str], cwd: Optional[str]
) -> list:
    """The app-memory tools for the delegated (claude CLI) leg.

    Remember, Recall and Forget share the native leg's owner-scoped store and
    builtin handlers. Explicit writes commit before returning; neither a
    native engine nor a background learner is required. SessionSearch and
    SessionView remain separate database-backed conversation tools.
    """
    from app.core.config import settings

    tools: list = []
    db_on = settings.managed_database_available()
    frozen = frozenset({"Remember", "Recall", "Forget"} | ({"SessionSearch", "SessionView"} if db_on else set()))

    def _err(message: str) -> dict:
        return {"content": [{"type": "text", "text": message}], "isError": True}

    def _fluid_ctx() -> Any:
        from fluid.tools.registry import ToolCtx
        return ToolCtx(cwd=cwd or ".", session_id=session_id)

    from fluid.tools.builtins import remember, recall, forget

    def _memory_bridge(module):
        async def handler(args: dict) -> dict:
            try:
                from app.core.fluid_memory import session_memory
                store, project = session_memory(session_id, cwd)
                ctx = _fluid_ctx()
                ctx.extra.update(memory_store=store, recall_store=store, memory_project=project)
                return _fluid_outcome_result(await module.handler(args, ctx))
            except Exception:
                logger.exception("Memory bridge failed")
                return {"content": [{"type": "text", "text": "Memory storage is unavailable; no successful save or deletion is confirmed."}], "isError": True}
        return tool(module.SPEC.name, module.SPEC.description, module.SPEC.input_schema)(handler)

    tools.extend(_memory_bridge(module) for module in (remember, recall, forget))

    if db_on:
        from fluid.tools.builtins import session_search as session_search_mod
        from fluid.tools.builtins import session_view as session_view_mod

        # The session store keys conversations by the fluid session id
        # (sessions.sdk_session_id, e.g. ses_…), not the app id this server
        # was built with, and SessionSearch excludes the caller by
        # ctx.session_id. Resolved once, off the event loop; the app id stays
        # the fallback while the fluid id is not yet recorded.
        store_session_id: Dict[str, str] = {}

        async def _store_session_id() -> Optional[str]:
            if not session_id:
                return session_id
            cached = store_session_id.get("id")
            if cached:
                return cached
            try:
                from app.db import sessions as sessions_db

                row = await asyncio.to_thread(sessions_db.get_session, session_id)
            except Exception:  # noqa: BLE001 — exclusion is best effort
                logger.debug("SessionSearch: session lookup failed", exc_info=True)
                row = None
            sdk_id = (row or {}).get("sdk_session_id") if isinstance(row, dict) else None
            if isinstance(sdk_id, str) and sdk_id:
                store_session_id["id"] = sdk_id
                return sdk_id
            return session_id

        async def _session_ctx() -> Any:
            from app.core.provider.fluid_pg_store import PgFluidStore

            store = PgFluidStore()
            ctx = _fluid_ctx()
            ctx.session_id = await _store_session_id()
            ctx.extra["session_search"] = store.search
            ctx.extra["session_recent"] = store.recent_sessions
            ctx.extra["session_view"] = store.session_slice
            return ctx

        @tool(
            "SessionSearch",
            session_search_mod.describe(frozen),
            session_search_mod.SPEC.input_schema,
        )
        async def session_search_tool(args: dict) -> dict:
            from app.core.provider.fluid_pg_store import SessionSearchTimedOut

            try:
                outcome = await session_search_mod.handler(args, await _session_ctx())
                return _fluid_outcome_result(outcome)
            except SessionSearchTimedOut as e:
                # An expected, retryable condition with its own advice, not a crash.
                logger.warning("SessionSearch cut off: %s", e)
                return {"content": [{"type": "text", "text": str(e)}]}
            except Exception as e:  # noqa: BLE001
                logger.exception("SessionSearch bridge failed")
                return _err(f"session search failed: {e}")

        tools.append(session_search_tool)

        @tool(
            "SessionView",
            session_view_mod.describe(frozen),
            session_view_mod.SPEC.input_schema,
        )
        async def session_view_tool(args: dict) -> dict:
            try:
                outcome = await session_view_mod.handler(args, await _session_ctx())
                return _fluid_outcome_result(outcome)
            except Exception as e:  # noqa: BLE001
                logger.exception("SessionView bridge failed")
                return _err(f"session view failed: {e}")

        tools.append(session_view_tool)

    return tools


# ============================================================================
# Tool factory
# ============================================================================

def _build_show_page_tool(tool: Any, pages: PageFiles, *, session_id: Optional[str],
                          profile_id: Optional[str], cwd: Optional[str]) -> Any:
    """ShowPage: a page rendered inline in the chat (``app.core.show_page``).

    Its description is the one place the page's layout and theme rules are
    stated, and the one place a call from inside ``run_python`` learns that the
    reply still needs the answer in text: such a cell need not print the result.
    The chat instructions say when to call it.
    """
    @tool(
        "ShowPage",
        "Show the reader a page inline in the chat, right where you call this: a chart, "
        "diagram, mockup, dashboard or small interactive demo. The app keeps its own copy, so "
        "write no file for it. Some readers get only your text: also state the answer and its key "
        "numbers there in a sentence or two, but put none of them in a table. The page is as wide "
        "as the reply and as tall as its content: no outer card, page background, font-family, vh "
        "or 100% heights. Leave room for labels, and wrap a wide table in overflow-x:auto. Prefer "
        "theme CSS vars with fallbacks: var(--foreground, #111), --background, --muted-foreground, "
        "--border, --primary, --chart-1 to --chart-5. It is sandboxed: inline CSS, JavaScript, SVG "
        "and data: images only; no external resources, sibling files, network requests, forms, "
        "popups or storage.",
        {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "A few words naming the page."},
                "html": {"type": "string", "description": "The page: a fragment or a full document, under 2 MiB."},
                "path": {"type": "string", "description": "Instead of html: an existing .html file in "
                                                          "this chat's working or scratch folder."},
            },
            "required": ["title"],
            "additionalProperties": False,
        },
    )
    async def show_page_tool(args: dict) -> dict:
        def failed(message: str) -> dict:
            return {**_err(message), "isError": True}

        if not session_id:
            return failed("ShowPage needs a chat session")
        try:
            result = await asyncio.to_thread(
                show_page, args, pages, cwd=cwd, session_id=session_id, profile_id=profile_id)
        except PageError as exc:
            return failed(str(exc))
        except Exception:  # noqa: BLE001 - the agent gets a next step, the log the cause
            logger.warning("ShowPage could not store a page for %s", session_id, exc_info=True)
            return failed("The app could not store the page. Try again once; if it fails again, "
                          "answer without it.")
        return _ok(result)

    return show_page_tool


def create_builtin_tools_server(
    session_id: Optional[str] = None,
    profile_id: Optional[str] = None,
    project_id: Optional[str] = None,
    is_admin: bool = False,
    model: Optional[str] = None,
    provider_id: Optional[str] = None,
    cwd: Optional[str] = None,
    workflow_guidance: bool = False,
    runtime_model_supplier: Callable[[], tuple[str | None, str | None]] | None = None,
    park_in_prompt: bool | None = None,
    owner_session: bool | None = None,
    agent_settings: bool = True,
    work_run: Optional[dict] = None,
    agent_task: bool = True,
    google_tools: bool = True,
    pages: Optional[PageFiles] = PageFiles(),
) -> Optional[Any]:
    """
    Build the ``mcp__builtins__*`` MCP server for a session.

    ``agent_settings=False`` (a turn a watch started) leaves out the owner
    agent's ``AgentSettings`` even in its own conversation (#2261), and
    ``agent_task=False`` (a chat-lane turn) leaves out ``AgentTask``.

    Args:
        session_id: The current AI Shuffle session (used by ScheduleWakeup to
            target the wakeup prompt back at the correct session).
        profile_id: Profile to use when firing scheduled/wake prompts.
        project_id: Project context for worktree and cron tools.
        is_admin: Whether the caller is the owner (``False`` for an API
            key's session). The automation tools (Cron*, RemoteTrigger) and
            the install-wide logs (GetAppErrors, GetAppLogs) have no
            per-key ownership, so they refuse non-owner sessions.
        model: The current turn's effective model, persisted by ScheduleWakeup
            so the wake replays it instead of running on the profile default.
        provider_id: The current turn's effective model-provider row. ``None``
            means native Claude. Used to build and enforce Task's subagent
            roster without exposing cross-provider targets.
        cwd: The session's resolved working directory. Task uses it to discover
            the file/plugin agent definitions this session can delegate to —
            the delegated (CLI) leg has no fluid engine to publish them, so
            without it those agents are advertised but not dispatchable.
        workflow_guidance: The host prompt supplies delegation/checkout rules;
            omit those duplicates from Task. False keeps standalone callers safe.
        runtime_model_supplier: Current applied host model/provider, including
            successful hot-swaps when this server survives pooled-client reuse.
        park_in_prompt: Every system prompt the model sees carries the
            "# Background work" block, so Monitor and Swarm omit its park
            sentence. ``None`` follows ``workflow_guidance``; pass False where a
            resumed session can gain Monitor without a new system prompt.
        owner_session: Whether the session is the owner's top-level chat.
            False omits WorkingRecord, which refuses every other session;
            ``None`` (no session, e.g. the catalog inventory) keeps it.
        work_run: A duty's background run (its ``_assistant_proactive``
            metadata, #2261). The server then carries only the tools that
            run's ceiling grants (``session_modes.work_run_ceiling``), plus
            GitHubRead when granted and the run's ``DutyOutcome`` tool.
            Every call is still checked by the run's dispatch fence.
        google_tools: False on an Antigravity model: the owner agent's
            conversation gets Google's sign-in status only, never its Gmail,
            Calendar or Drive tools (``google_workspace.tools.conversation_tools``).
        pages: The files ShowPage's ``path`` may come from. ``None`` leaves
            ShowPage out: a Task worker's reply is not shown in the chat.

    Returns:
        In-process MCP server config, or ``None`` if the tool helpers are
        unavailable.
    """
    try:
        from app.mcp.inproc import tool, create_tool_server
    except ImportError:
        logger.debug("Fluid tool helpers not available — builtin tools disabled")
        return None

    from app.mcp.sdk_compat import patch_sdk_server

    all_tools: list = []
    from app.core.watches import tools as watch_tools

    all_tools.extend(watch_tools(session_id))
    agent_settings_tools: list = []
    agent_task_tools: list = []
    if owner_session is not False and agent_settings:
        # Only the owner agent's own conversation gets AgentSettings (#2261).
        from app.core.agent_settings import tools as _agent_settings_tools

        agent_settings_tools = _agent_settings_tools(session_id)
        # And PrepareAction and DecideAction, on the same terms (app.core.action_tools).
        from app.core.action_tools import tools as _action_tools

        # And AgentTask, on the same terms (app.core.agent_tasks).
        from app.core.agent_tasks import tools as _agent_task_tools

        agent_task_tools = _agent_task_tools(session_id) if agent_task else []
        agent_settings_tools = [*agent_settings_tools, *_action_tools(session_id), *agent_task_tools]
        all_tools.extend(agent_settings_tools)

    # Native Android tools are visible in NORMAL sessions. Identity comes only
    # from this runtime session id, never from model-supplied account/admin flags.
    @tool(
        "AndroidDevices",
        "List only Android devices authorized for this session, with supported tools, "
        "foreground heartbeat and enabled state. No devices/offline is a normal result.",
        {"type": "object", "properties": {}, "additionalProperties": False},
    )
    async def android_devices(args: dict) -> dict:
        from app.services import mobile_tools
        try:
            outcome = await asyncio.to_thread(mobile_tools.list_devices, session_id)
            return _ok({**outcome, "success": not bool(outcome.get("error"))})
        except mobile_tools.CommandError as exc:
            return _ok({"success": False, "error": str(exc)})
        except Exception:
            return _ok({"success": False, "error": "android_service_unavailable"})

    from app.services.mobile_tools import FIELDS as android_fields
    android_variants = []
    for android_name, (required_fields, optional_fields) in android_fields.items():
        android_variants.append({
            "type": "object",
            "properties": {
                "device_id": {"type": "string", "minLength": 1, "maxLength": 256},
                "name": {"const": android_name},
                "arguments": {
                    "type": "object",
                    "properties": {key: {"type": "integer" if kind is int else "string"}
                                   for key, kind in (required_fields | optional_fields).items()},
                    "required": list(required_fields), "additionalProperties": False,
                },
                "timeout_seconds": {"type": "number", "exclusiveMinimum": 0, "maximum": 25},
            },
            "required": ["device_id", "name", "arguments"], "additionalProperties": False,
        })

    @tool(
        "AndroidAction",
        "Run a supported native action on ONE explicitly selected Android device. "
        "Use AndroidDevices first. Tools must be enabled on the phone, and most "
        "actions wait for the user to approve them there. "
        "System intents report launched_confirmation, NOT completion of the external action. "
        "Returns actual device result; waits at most 25 seconds. Cancellation cannot undo "
        "a side effect already performed. Calendar times must include a timezone.",
        {"type": "object", "oneOf": android_variants,
         "properties": {"device_id": {"type": "string"}, "name": {"type": "string", "enum": list(android_fields)},
                        "arguments": {"type": "object"}, "timeout_seconds": {"type": "number", "maximum": 25}},
         "required": ["device_id", "name", "arguments"], "additionalProperties": False},
    )
    async def android_action(args: dict) -> dict:
        from app.services import mobile_tools
        if set(args) - {"device_id", "name", "arguments", "timeout_seconds"}:
            return _ok({"success": False, "error": "invalid_arguments"})
        try:
            outcome = await mobile_tools.execute(
                session_id, args.get("device_id"), args.get("name"), args.get("arguments"),
                args.get("timeout_seconds", 25),
            )
            result = outcome.get("result", {})
            success = (not outcome.get("error") and not result.get("error")
                       and result.get("ok") is not False and result.get("success") is not False)
            return _ok({**outcome, "success": success})
        except Exception:
            return _ok({"success": False, "error": "android_service_unavailable",
                        "outcome_unknown": True,
                        "message": "The action may have run. Verify device state before retrying."})

    all_tools.extend([android_devices, android_action])

    # ------------------------------------------------------------------
    # ScheduleWakeup — pause + resume session after a delay
    # ------------------------------------------------------------------
    @tool(
        "ScheduleWakeup",
        "Schedule this session to resume after a delay by re-firing a prompt (the /loop "
        "input) on wake-up. Use when you want to stop now and continue work later on a timer. "
        "delaySeconds is clamped to 60-3600.",
        {
            "type": "object",
            "properties": {
                "delaySeconds": {"type": "number", "description": "Seconds from now (60-3600)."},
                "prompt": {"type": "string", "description": "Prompt to fire on wake-up."},
                "reason": {"type": "string", "description": "Short explanation of the chosen delay."},
            },
            "required": ["delaySeconds", "prompt"],
        },
    )
    async def schedule_wakeup(args: dict) -> dict:
        if not session_id or not profile_id:
            return _err("ScheduleWakeup requires an active session context.")
        try:
            delay = float(args.get("delaySeconds") or 0)
        except (TypeError, ValueError):
            return _err("delaySeconds must be a number.")
        delay = max(60.0, min(3600.0, delay))
        prompt = (args.get("prompt") or "").strip()
        if not prompt:
            return _err("prompt is required.")
        reason = (args.get("reason") or "").strip()

        # Persist the wake BEFORE arming its timer so an app restart
        # rehydrates and re-arms it (a bare in-process asyncio.sleep task
        # would be dropped on restart). wakeup_service owns the claim-on-fire
        # + boot rehydration; the actual wake still re-fires through
        # execute_query_with_failover (a genuine CLI-owned new turn).
        from app.core import turn_scheduler, wakeup_service

        row = await wakeup_service.schedule(
            session_id=session_id,
            profile_id=profile_id,
            project_id=project_id,
            prompt=prompt,
            delay_seconds=delay,
            reason=reason or None,
            model=model,
            source="schedule_wakeup",
            **await asyncio.to_thread(turn_scheduler.armed_run, session_id, model, provider_id),
        )
        result = {
            "scheduled": True,
            "delay_seconds": delay,
            "fire_at_unix": row.get("fire_at"),
            "wakeup_id": row.get("id"),
            "reason": reason,
            "model": model,
        }
        # Subscription mode: the wake runs on the user's Claude plan while
        # they may be away. Say so where the user sees the wake being armed.
        try:
            from app.core import loop_guard
            from app.core.profiles import get_profile

            notice = await asyncio.to_thread(
                lambda: loop_guard.scheduled_run_guidance(
                    get_profile(profile_id) if profile_id else None, model=model or None)
            )
        except Exception:  # noqa: BLE001 — advice never fails the tool
            notice = None
        if notice:
            result["notice"] = notice
        return _ok(result)

    all_tools.append(schedule_wakeup)

    # ------------------------------------------------------------------
    # Task — dispatch work to a subagent (see app.core.task_dispatch).
    # Delegated-leg surface (mcp__builtins__Task); native legs get fluid's
    # bare-named Task builtin instead (the bridge filters this copy out).
    # ------------------------------------------------------------------
    from app.core.agent_provider_models import (
        build_task_contract,
        file_subagent_targets,
    )

    agent_registry = _discover_agent_registry(cwd)
    task_contract = build_task_contract(
        profile_id,
        provider_id,
        file_subagent_targets(agent_registry, model),
        workflow_guidance=workflow_guidance,
        session_id=session_id,
        cwd=cwd,
    )

    @tool("Task", task_contract.description, task_contract.input_schema)
    async def task_tool(args: dict) -> dict:
        if not session_id:
            payload = {
                "ok": False,
                "error": "Task requires an active session context.",
            }
        else:
            from app.core.task_dispatch import dispatch_task_tool
            from fluid.tools.registry import current_tool_use_id

            payload = await dispatch_task_tool(
                args,
                caller_session_id=session_id,
                caller_profile_id=profile_id,
                caller_provider_id=provider_id,
                # The CLI's id for this call, forwarded by the bundled bridge:
                # the worker card absorbs this launch card by it.
                launch_tool_use_id=current_tool_use_id.get(),
                # Fluid file/plugin definitions have no DB provider map. They
                # remain a fallback and borrow this exact caller binding.
                agent_registry=agent_registry,
            )
        import json as _json

        return {
            "content": [{
                "type": "text",
                "text": _json.dumps(payload, default=_json_default),
            }],
            "isError": not bool(payload.get("ok")),
            "structuredContent": payload,
        }

    all_tools.append(task_tool)

    # Swarm — the same workflow coordinator the native leg runs (fluid's Swarm
    # handler over app.core.swarm), dispatching every item through the Task
    # dispatcher above. Delegated-leg surface (mcp__builtins__Swarm); native
    # legs get fluid's bare-named Swarm instead (the bridge filters this copy).
    # The session's final tool surface is known only at connect, after this
    # server is built: the harness fills this slot (BRIDGE_TOOL_FILTER_KEY).
    bridge_filter: Dict[str, Any] = {}
    all_tools.append(_swarm_bridge_tool(
        tool, task_contract,
        session_id=session_id, profile_id=profile_id, provider_id=provider_id,
        cwd=cwd, agent_registry=agent_registry, workflow_guidance=workflow_guidance,
        filter_slot=bridge_filter, park_in_prompt=park_in_prompt,
    ))

    # Same host-owned top-level coordination on delegated CLI legs.
    from fluid.tools.builtins.session_orchestration import SPECS as orchestration_specs
    from fluid.tools.registry import ToolCtx
    from app.core.session_orchestration import make_handler as orchestration_handler
    from app.core.session_orchestration import start_session_spec

    def _orchestration_bridge(spec, handler):
        if spec.name == "StartSession":
            spec = start_session_spec(session_id)  # the subagent default as an example (#1830)
        async def invoke(args: dict) -> dict:
            ctx = ToolCtx(cwd=cwd or ".", session_id=session_id)
            ctx.extra["session_orchestration"] = orchestration_handler(lambda: session_id)
            ctx.extra["session_runtime_model"] = runtime_model_supplier or (lambda: (model, provider_id))
            return _fluid_outcome_result(await handler(args, ctx))
        bridged = tool(spec.name, spec.description, spec.input_schema)(invoke)
        bridged.discoverable = spec.discoverable
        return bridged

    all_tools.extend(_orchestration_bridge(spec, handler)
                     for spec, handler in orchestration_specs)

    # ListAgents / SendMessage — talk to this session's Task workers (and,
    # from a worker, to the parent as `main`). The native leg wires fluid's
    # bare-named originals through agent_roster / agent_message on the engine
    # ctx; the delegated CLI can only reach them through this server, and the
    # session orchestration tools above refuse worker sessions.
    from fluid.tools.builtins import list_agents as list_agents_mod
    from fluid.tools.builtins import send_message as send_message_mod
    from app.core.agent_messaging import make_message, make_roster

    def _messaging_bridge(module):
        async def invoke(args: dict) -> dict:
            ctx = ToolCtx(cwd=cwd or ".", session_id=session_id)
            ctx.extra["agent_roster"] = make_roster(lambda: session_id)
            ctx.extra["agent_message"] = make_message(lambda: session_id)
            return _fluid_outcome_result(await module.handler(args, ctx))
        spec = module.SPEC
        return tool(spec.name, spec.description, spec.input_schema)(invoke)

    all_tools.extend(_messaging_bridge(module)
                     for module in (list_agents_mod, send_message_mod))

    # ------------------------------------------------------------------
    # NotifyDevices (formerly PushNotification)
    # ------------------------------------------------------------------
    @tool(
        "NotifyDevices",
        "Notify the owner's devices ONLY when you explicitly need their input or action. "
        "Never for completions, parking, progress, errors, watches, expiry or updates. "
        "Question, approval and access cards notify on their own; do not double-notify. "
        "One alert per episode. The push shows fixed text, never chat titles or tool input. "
        "sent means the relay accepted it, not that it was seen. sent: false (reason "
        "not_linked: this worker is not signed in and linked to HobbyCoders) means ask in chat.",
        {"type": "object", "properties": {
            "title": {"type": "string", "description": "Why you need the owner (not sent to the lock screen)."},
            "body": {"type": "string", "description": "The input or action you need (not sent to the lock screen)."},
            "data": {"type": "object", "description": "Ignored; private data is never sent."},
        }, "required": ["title", "body"]},
    )
    async def push_notification(args: dict) -> dict:
        if not session_id:
            return _err("NotifyDevices requires a chat session.")
        from fluid.tools.registry import current_tool_use_id
        from app.services.attention_dispatcher import dispatcher
        tool_use_id = current_tool_use_id.get()
        if not tool_use_id:
            # The CLI's in-process MCP transport has no ToolCtx. Its pre-tool
            # hook has already appended the canonical tool.use to the event log.
            from app.services.attention_dispatcher import latest_notify_tool_id
            tool_use_id = await asyncio.to_thread(latest_notify_tool_id, session_id)
        if not tool_use_id:
            return _err("No stable tool-use id; nothing sent. Ask the owner in chat instead.")
        try:
            return _ok(await dispatcher.reconcile(session_id, explicit_id=tool_use_id))
        except Exception:
            logger.exception("NotifyDevices failed")
            return _err("Push could not be sent; ask the owner in chat instead.")

    all_tools.append(push_notification)

    # ------------------------------------------------------------------
    # CronCreate / CronList / CronDelete (bridge to automations)
    # ------------------------------------------------------------------
    @tool(
        "CronCreate",
        "Create a recurring scheduled prompt (backed by an AI Shuffle automation). "
        "Use 5-field cron expressions (e.g. '0 9 * * 1-5' = weekdays at 9am). "
        "On Fluid native this schedules one model call (text only). For native tools, "
        "use createAutomation if available and allow enough max_turns for results and a final answer.",
        {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "expression": {"type": "string", "description": "5-field cron expression."},
                "prompt": {"type": "string", "description": "Prompt to run on each fire."},
                "timezone": {"type": "string", "description": "IANA timezone (default UTC)."},
                "max_cost_per_run": {"type": "number", "description": AUTOMATION_COST_WARNING},
                "max_runs_per_day": {"type": "integer"},
                "model": {
                    "type": "string",
                    "description": "Model each run uses: a Claude model (e.g. 'sonnet') or "
                                   "'prov:<providerId>:<modelId>'. Omit to use the app "
                                   "default, the model a new chat uses.",
                },
                "permission_mode": {
                    "type": "string",
                    "enum": ["default", "acceptEdits", "auto", "bypassPermissions"],
                    "description": "Mode each run starts in (default 'bypassPermissions').",
                },
            },
            "required": ["name", "expression", "prompt"],
        },
    )
    async def cron_create(args: dict) -> dict:
        if not is_admin:
            return _err("CronCreate requires an owner session.")
        if not profile_id:
            return _err("CronCreate requires a profile context.")
        name = (args.get("name") or "").strip()
        expression = (args.get("expression") or "").strip()
        prompt = (args.get("prompt") or "").strip()
        if not name or not expression or not prompt:
            return _err("name, expression, and prompt are required.")
        try:
            from app.core.automation_service import (
                DEFAULT_AUTOMATION_PERMISSION_MODE, normalize_model_choice,
                normalize_permission_mode_choice,
            )

            model, model_provider_id = await asyncio.to_thread(
                normalize_model_choice, args.get("model")
            )
            run_permission_mode = normalize_permission_mode_choice(
                args.get("permission_mode"), default=DEFAULT_AUTOMATION_PERMISSION_MODE,
            )
        except ValueError as e:
            return _err(str(e))
        try:
            from app.db import automations as auto_db
            from app.core.automation_manager import automation_manager
            automation_id = str(uuid.uuid4())
            trigger_config = {
                "expression": expression,
                "timezone": args.get("timezone") or "UTC",
            }
            row = await asyncio.to_thread(
                auto_db.create_automation,
                automation_id=automation_id,
                name=name,
                trigger_type="cron",
                trigger_config=trigger_config,
                profile_id=profile_id,
                prompt=prompt,
                project_id=project_id,
                max_cost_per_run=args.get("max_cost_per_run"),
                max_runs_per_day=args.get("max_runs_per_day"),
                model=model,
                provider_id=model_provider_id,
                permission_mode=run_permission_mode,
            )
            if not row:
                return _err("automation not created.")
            # Register with the scheduler so it actually runs.
            try:
                await automation_manager.schedule_automation(automation_id)
            except Exception:
                logger.exception("Failed to register cron with scheduler")
            result = {"automation_id": automation_id, "name": name, "expression": expression,
                      "permission_mode": run_permission_mode}
            try:
                from app.core.automation_service import describe_automation_model

                result["runs_on"] = await asyncio.to_thread(describe_automation_model, row)
            except Exception:  # noqa: BLE001 — a report only; the cron exists
                logger.debug("Could not describe the cron's model", exc_info=True)
            return _ok(result)
        except Exception as e:
            logger.exception("CronCreate failed")
            return _err(f"create failed: {e}")

    all_tools.append(cron_create)

    @tool(
        "CronList",
        "List existing scheduled automations (cron-triggered).",
        {"type": "object", "properties": {}},
    )
    async def cron_list(args: dict) -> dict:
        if not is_admin:
            return _err("CronList requires an owner session.")
        try:
            from app.db import automations as auto_db
            rows = await asyncio.to_thread(auto_db.get_all_automations)
            out = []
            for r in rows or []:
                triggers = r.get("triggers") or []
                cron_triggers = [t for t in triggers if t.get("type") == "cron"]
                if not cron_triggers:
                    continue
                out.append({
                    "id": r.get("id"),
                    "name": r.get("name"),
                    "status": r.get("status"),
                    "expressions": [t.get("config", {}).get("expression") for t in cron_triggers],
                    "last_run_at": r.get("last_run_at"),
                })
            return _ok({"crons": out, "count": len(out)})
        except Exception as e:
            logger.exception("CronList failed")
            return _err(f"list failed: {e}")

    all_tools.append(cron_list)

    @tool(
        "CronDelete",
        "Delete a scheduled automation by ID. Requires confirm=true.",
        {
            "type": "object",
            "properties": {
                "automation_id": {"type": "string"},
                "confirm": {"type": "boolean"},
            },
            "required": ["automation_id"],
        },
    )
    async def cron_delete(args: dict) -> dict:
        if not is_admin:
            return _err("CronDelete requires admin session.")
        if not args.get("confirm"):
            return _err("confirm=true required for delete.")
        aid = (args.get("automation_id") or "").strip()
        if not aid:
            return _err("automation_id is required.")
        try:
            from app.db import automations as auto_db
            from app.core.automation_manager import automation_manager
            try:
                await automation_manager.unschedule_automation(aid)
            except AttributeError:
                pass  # older impl
            except Exception:
                logger.exception("Failed to unregister cron from scheduler")
            ok = await asyncio.to_thread(auto_db.delete_automation, aid)
            return _ok({"deleted": ok, "automation_id": aid})
        except Exception as e:
            logger.exception("CronDelete failed")
            return _err(f"delete failed: {e}")

    all_tools.append(cron_delete)

    # ------------------------------------------------------------------
    # RemoteTrigger — fire an existing automation on demand
    # ------------------------------------------------------------------
    @tool(
        "RemoteTrigger",
        "Trigger an existing automation immediately. Use for ad-hoc runs of scheduled agents.",
        {
            "type": "object",
            "properties": {
                "automation_id": {"type": "string"},
            },
            "required": ["automation_id"],
        },
    )
    async def remote_trigger(args: dict) -> dict:
        if not is_admin:
            return _err("RemoteTrigger requires an owner session.")
        aid = (args.get("automation_id") or "").strip()
        if not aid:
            return _err("automation_id is required.")
        try:
            from app.core.automation_manager import AutomationTriggerRefused, automation_manager
            try:
                result = await automation_manager.trigger_manual(aid)
            except AutomationTriggerRefused as disabled:
                return _err(f"{disabled}. Nothing was run.", automation_id=aid)
            if result is None:
                return _err("automation not found.", automation_id=aid)
            return _ok(result)
        except Exception as e:
            logger.exception("RemoteTrigger failed")
            return _err(f"trigger failed: {e}")

    all_tools.append(remote_trigger)

    # ------------------------------------------------------------------
    # Monitor / TaskOutput / TaskStop — background shell
    # ------------------------------------------------------------------
    @tool(
        "Monitor",
        _monitor_description(
            park_in_prompt=workflow_guidance if park_in_prompt is None else park_in_prompt,
        ),
        {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "cwd": {
                    "type": "string",
                    "description": "Working directory for this command (default: the session's own); use it instead of cd.",
                },
                "serves": {"type": "boolean", "description": "A process meant to stay up: no deadline, no park; you are notified if it exits."},
                "wait_seconds": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": MAX_WAIT_SECONDS,
                    "description": WAIT_SECONDS_PARAM,
                },
            },
            "required": ["command"],
        },
    )
    async def monitor(args: dict) -> dict:
        from types import SimpleNamespace
        from app.core.monitor_spawn import make_fluid_monitor_spawner
        from fluid.tools.registry import current_tool_use_id

        # The CLI's id for this call (forwarded by the bundled bridge) keys
        # the shell's task row, so its completion chip joins this card.
        launch_tool_use_id = current_tool_use_id.get()
        extra = {"tool_use_id": launch_tool_use_id} if launch_tool_use_id else {}
        try:
            outcome = await make_fluid_monitor_spawner(session_id)(
                args, SimpleNamespace(cwd=cwd, extra=extra),
            )
            if outcome.is_error:
                return _err(outcome.text)
            payload = dict(outcome.ui or {})
            # An inline-settled command's receipt (``outcome.text``) already
            # carries its output inside the untrusted-result fence. Sending
            # the ui copy as well handed the model the same output twice.
            payload.pop("output", None)
            return _ok({**payload, "message": outcome.text})
        except Exception as e:
            logger.exception("Monitor spawn failed")
            return _err(f"spawn failed: {e}")

    all_tools.append(monitor)

    @tool(
        "TaskOutput",
        "Read the tail of a background Monitor task's buffered stdout/stderr output: the last "
        f"{_TASK_OUTPUT_DEFAULT_LINES} lines by default. Pass lines=N or full=true (the whole "
        "buffer) only when the exit code and the summary did not already answer you. "
        "since_line returns only lines after that index.",
        {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "since_line": {"type": "integer", "description": "Line index to start from (exclusive)."},
                "lines": {"type": "integer", "description": f"How many newest lines (default {_TASK_OUTPUT_DEFAULT_LINES})."},
                "full": {"type": "boolean", "description": "Every buffered line; overrides lines."},
                "tail": {"type": "integer", "description": "Older spelling of lines."},
            },
            "required": ["task_id"],
        },
    )
    async def task_output(args: dict) -> dict:
        tid = (args.get("task_id") or "").strip()
        # SCOPED: the buffer belongs to a session, so no session can read
        # another's. A worker's own task stays readable by the parent that
        # dispatched it, so the parent never has to re-run the work itself.
        task, owner_session_id, relation = _resolve_task_scope(tid, session_id)
        if relation == "foreign" and task is None:
            return _foreign_task_error(tid, owner_session_id)
        if not task:
            # Not a Monitor shell task — it may be a background AGENT task tracked
            # in the registry. Agent tasks have no buffered stdout here (their
            # output arrives via <task-notification> + the subagent transcript),
            # so return their live status/summary rather than a confusing
            # "not found" for an id the agent legitimately saw via TaskList.
            lookup_session = owner_session_id if relation == "lineage" else session_id
            if lookup_session:
                from app.core.task_registry import task_registry
                record = task_registry.get_task(lookup_session, tid)
                if record is not None:
                    payload = {
                        "task_id": tid,
                        "kind": record.get("kind"),
                        "status": record.get("status"),
                        "summary": record.get("summary"),
                        "lines": [],
                    }
                    # Task-tool workers (kind=agent, task id == worker session
                    # id): serve the worker's report from its durable event
                    # log so background dispatches are collectable.
                    if record.get("kind") == "agent":
                        try:
                            from app.core import provider_agent as pa

                            outcome = await asyncio.to_thread(pa.final_turn_outcome, tid)
                            if outcome.get("terminal_found"):
                                payload["worker_status"] = (
                                    "interrupted" if outcome.get("interrupted")
                                    else ("error" if outcome.get("error") else "completed")
                                )
                                if outcome.get("error"):
                                    payload["worker_error"] = outcome["error"]
                                report = await asyncio.to_thread(pa.final_assistant_text, tid)
                                if report:
                                    payload["report"], payload["truncated"] = pa.bound_report(report)
                            else:
                                payload["note"] = (
                                    "Worker still running or no report yet. "
                                    "Completion is announced automatically; "
                                    "continue useful work instead of polling."
                                )
                        except Exception:  # noqa: BLE001
                            payload["note"] = (
                                "Background agent task — report unavailable; "
                                "see the worker session transcript."
                            )
                    else:
                        payload["note"] = (
                            "Background agent task — output is delivered via "
                            "<task-notification> and the subagent transcript; no "
                            "buffered stdout is available here."
                        )
                    if relation == "lineage":
                        payload["owner_session_id"] = lookup_session
                        payload["scope_note"] = _WORKER_TASK_SCOPE_NOTE
                    return _ok(payload)
            if owner_session_id:
                return _foreign_task_error(tid, owner_session_id)
            return _task_not_found(tid, session_id)
        lines = task.lines
        since = int(args.get("since_line") or 0)
        if since > 0:
            lines = lines[since:]
        available = len(lines)
        # Default to a tail: a whole-buffer default makes models pull large
        # buffers after the exit code is already known. ``tail`` is the older
        # spelling of ``lines``.
        limit: Optional[int] = _TASK_OUTPUT_DEFAULT_LINES
        if args.get("full"):
            limit = None
        else:
            for key in ("lines", "tail"):
                if args.get(key) is not None:
                    try:
                        limit = max(0, int(args[key]))
                    except (TypeError, ValueError):
                        pass
                    break
        if limit is not None and available > limit:
            lines = lines[-limit:] if limit else []
        payload = {
            "task_id": tid,
            "running": task.is_running(),
            "exit_code": task.exit_code,
            "total_lines": len(task.lines),
            "shown_lines": len(lines),
            "lines": lines,
        }
        if len(lines) < available:
            payload["note"] = (
                f"Showing the last {len(lines)} of {available} lines. Pass "
                "lines=N for a longer tail or full=true for the whole buffer."
            )
        if relation == "lineage":
            payload["owner_session_id"] = owner_session_id
            payload["scope_note"] = _WORKER_TASK_SCOPE_NOTE
        return _ok(payload)

    all_tools.append(task_output)

    @tool(
        "TaskStop",
        "Stop a background task spawned by Monitor, or a subagent this "
        "session started with Task (on this worker or another one). A "
        "stopped subagent cannot be resumed with SendMessage.",
        {
            "type": "object",
            "properties": {"task_id": {"type": "string"}},
            "required": ["task_id"],
        },
    )
    async def task_stop(args: dict) -> dict:
        tid = (args.get("task_id") or "").strip()
        result = await stop_background_shell_task(tid, session_id=session_id)
        if result is None:
            if session_id:
                from app.core.task_registry import task_registry
                record = task_registry.get_task(session_id, tid)
                if record is not None and record.get("kind") == "agent":
                    return await _stop_own_subagent(session_id, tid, record)
                if record is not None:
                    return _err(
                        "Agent tasks are run by the harness and tracked in the "
                        "app's task registry; TaskStop cannot stop them. They "
                        "finish on their own and notify via <task-notification>. "
                        "Only Monitor shell tasks support TaskStop.",
                        task_id=tid,
                        kind=record.get("kind"),
                        status=record.get("status"),
                    )
            owners = [s for s in _sessions_holding_task(tid) if s != session_id]
            if session_id and owners:
                return _err(
                    "This task belongs to a different session, so it cannot be "
                    "stopped from here.",
                    task_id=tid,
                    owner_session_id=owners[0],
                )
            return _task_not_found(tid, session_id)
        if result.get("survivors"):
            # Never claim a stop the OS did not give us: answering
            # success/running:false while a descendant still holds its port
            # would make the model believe the server is down.
            return _err(
                result["warning"],
                task_id=tid,
                running=True,
                survivors=result["survivors"],
            )
        return _ok({
            "task_id": tid,
            "running": result["running"],
            "exit_code": result["exit_code"],
        })

    all_tools.append(task_stop)

    # ------------------------------------------------------------------
    # TaskList — live view of this session's background tasks
    # ------------------------------------------------------------------
    @tool(
        "TaskList",
        "List this session's background tasks: subagents (agent tasks from Task), swarms and Monitor "
        "shell commands. A running agent, or swarm member, shows doing (its latest step) and "
        "last_active. A completion wakes this session and says which task finished, so call this only after a "
        "wake or when the user asks what is running; never poll with it or use it to "
        "decide whether to keep waiting.",
        {
            "type": "object",
            "properties": {
                "include_finished": {
                    "type": "boolean",
                    "description": "Include recently-finished tasks (default true).",
                },
            },
        },
    )
    async def task_list(args: dict) -> dict:
        if not session_id:
            return _err("TaskList requires an active session context.")
        from app.core.task_registry import task_registry

        # After a restart the registry starts empty; without this a parent
        # whose workers were interrupted got an empty list back.
        await task_registry.ensure_hydrated(session_id)
        include_finished = args.get("include_finished", True)
        if include_finished:
            tasks = task_registry.get_all(session_id)
            # get_all keeps the 50 most recently updated records, so a
            # long-running task can sit behind 50 newer finished ones. Every
            # running task is listed (and counted) whatever that window holds.
            listed = {t.get("id") or t.get("task_id") for t in tasks}
            tasks = [
                t for t in task_registry.get_active(session_id)
                if (t.get("id") or t.get("task_id")) not in listed
            ] + tasks
        else:
            tasks = task_registry.get_active(session_id)
        activity = await _running_activity(session_id, tasks)
        tasks = [{**t, **activity.get(str(t.get("id")), {})} for t in tasks]
        running_count = sum(1 for t in tasks if t.get("status") == "running")
        payload: Dict[str, Any] = {**_bound_task_list(tasks), "running_count": running_count}
        if _all_still_running(tasks):
            # Nothing here that a wake had not already told the caller. Say so
            # at the top of the result so the answer to "should I call this
            # again?" is in the same breath as the empty answer.
            payload = {"note": _PARK_NUDGE, **payload}
        return _ok_compact(payload)

    all_tools.append(task_list)

    # ------------------------------------------------------------------
    # TaskGet — inspect ONE background task in detail
    # ------------------------------------------------------------------
    @tool(
        "TaskGet",
        "Get the details of ONE background task by task_id (agent task or Monitor shell command); "
        "TaskList has the ids. A completed agent task returns report_head (the start and end "
        "of the worker's report), report_chars and report_path (the full report: Read it only "
        "if report_head does not answer your question; null when no report file is readable). "
        "A shell task returns whether it is running, its exit code and the tail of its "
        "output. Completions wake this session on their own: inspect a task you were just "
        "woken about or one the user asked about, and never poll.\n"
        "A task of a worker you dispatched comes back with owner_session_id: its completion "
        "wakes that worker, not you, so never park on it. Any other session's task is refused.",
        {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "tail": {
                    "type": "integer",
                    "description": "Shell tasks: how many newest output lines (default 20).",
                },
            },
            "required": ["task_id"],
        },
    )
    async def task_get(args: dict) -> dict:
        if not session_id:
            return _err("TaskGet requires an active session context.")
        tid = (args.get("task_id") or "").strip()
        if not tid:
            return _err("task_id is required.")
        from app.core.task_registry import task_registry

        # After a restart the registry starts empty: rebuild this session's
        # finished and interrupted tasks before the scope check reads it.
        await task_registry.ensure_hydrated(session_id)
        # SCOPED. ``_background_tasks`` is process-global, and a parent that
        # names an id from a WORKER's report must not be told "you will be
        # woken on completion" by a task nothing subscribed it to. A
        # worker's task is still readable here (the parent dispatched it), but
        # it is labelled as the worker's and never carries the park nudge.
        shell, owner_session_id, relation = _resolve_task_scope(tid, session_id)
        if relation == "foreign" and shell is None:
            return _foreign_task_error(tid, owner_session_id)
        # ``durable=True``: the whole point of this call is a parent that was
        # WOKEN about a finished task, and the wake can land long after the
        # in-memory record has been evicted with its session. The registry
        # resolves live → retained snapshot → durable row, so "task not found"
        # means genuinely never seen rather than merely no longer resident.
        lookup_session = owner_session_id if relation == "lineage" else session_id
        record = task_registry.get_task(lookup_session, tid, durable=True)
        if record is None and shell is None:
            if owner_session_id and owner_session_id != session_id:
                return _foreign_task_error(tid, owner_session_id)
            return _task_not_found(tid, session_id)

        out: Dict[str, Any] = {"task": _task_for_reader(record) if record is not None else None}
        if record is not None and record.get("status") == "running":
            out["task"].update((await _running_activity(lookup_session, [record])).get(tid, {}))
        if relation == "lineage":
            out["owner_session_id"] = owner_session_id
        # Enrich with live process detail for Monitor shell tasks.
        if shell is not None:
            try:
                tail_raw = args.get("tail")
                tail_n = 20 if tail_raw is None else int(tail_raw)
            except (TypeError, ValueError):
                tail_n = 20
            out["running"] = shell.is_running()
            out["exit_code"] = shell.exit_code
            out["total_lines"] = len(shell.lines)
            out["lines"] = shell.lines[-tail_n:] if tail_n > 0 else []
        # A finished agent worker's actual output. This is the whole point of
        # the call for a parent that was just woken about its child.
        if record is not None and record.get("kind") == "agent":
            if record.get("status") == "completed":
                out.update(await asyncio.to_thread(_agent_report_fields, tid, record))
            # ALWAYS present, null when there is no readable file, so a
            # caller's `j['report_path']` never raises KeyError (which, in a
            # code cell, would take the rest of the cell with it).
            out.setdefault("report_path", None)
            _drop_task_report_echo(out)
        still_running = (
            out.get("running") if shell is not None else _all_still_running([record])
        )
        if still_running:
            # The nudge is a PROMISE that a completion will wake this session.
            # It is only true for this session's own work: a worker's task
            # wakes the worker.
            out = {
                "note": (
                    _WORKER_TASK_SCOPE_NOTE if relation == "lineage" else _PARK_NUDGE
                ),
                **out,
            }
        return _ok_compact(out)

    all_tools.append(task_get)

    # ------------------------------------------------------------------
    # ToolSearch — search local tool registry
    # ------------------------------------------------------------------
    @tool(
        "ToolSearch",
        "Search available tools by keyword or exact name. Returns tool metadata (name, category, description).",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keywords or 'select:Name1,Name2' for exact match."},
                "max_results": {"type": "integer", "description": "Default 5."},
            },
            "required": ["query"],
        },
    )
    async def tool_search(args: dict) -> dict:
        query = (args.get("query") or "").strip()
        if not query:
            return _err("query is required.")
        max_results = int(args.get("max_results") or 5)
        try:
            # The live surface: fluid's builtins plus the app's own
            # bridge tools. Deliberately NOT the MCP groups — enumerating those
            # spawns every configured server, which is far too much for a
            # keyword lookup inside a turn.
            from app.core.tool_catalog import app_tools, harness_tools

            catalog = {
                row["name"]: {
                    "name": row["name"],
                    "category": category,
                    "description": row.get("description") or "",
                    "risk": row.get("risk"),
                }
                for category, rows in (
                    ("builtin", harness_tools()),
                    ("app", app_tools()),
                )
                for row in rows
            }

            if query.startswith("select:"):
                names = [n.strip() for n in query[len("select:"):].split(",") if n.strip()]
                hits = [catalog[n] for n in names if n in catalog]
            else:
                terms = [t for t in query.lower().split() if t]
                scored: list = []
                for t in catalog.values():
                    hay = f"{t['name']} {t.get('description', '')}".lower()
                    score = sum(1 for term in terms if term in hay)
                    if score:
                        scored.append((score, t))
                scored.sort(key=lambda x: (-x[0], x[1]["name"]))
                hits = [t for _, t in scored[:max_results]]
            return _ok({"results": hits, "count": len(hits)})
        except Exception as e:
            logger.exception("ToolSearch failed")
            return _err(f"search failed: {e}")

    all_tools.append(tool_search)

    # ------------------------------------------------------------------
    # GetAppErrors — read the durable app error log
    # ------------------------------------------------------------------
    @tool(
        "GetAppErrors",
        "Read AI Shuffle's durable error log (frontend, backend, API, WebSocket) to debug "
        "what the user just hit. Newest first; entries carry source, level, message, "
        "occurrence_count, detail (stack trace), url and status_code when available.\n"
        "Empty does not mean nothing went wrong: many real failures log at WARNING, so retry with "
        "min_level WARNING before calling the app healthy. `truncated` flags clipped traces "
        "or omitted entries: page a clipped trace with error_id, offset and max_chars; for "
        "omitted entries narrow with source / since_minutes / this_session_only rather than "
        "raising limit.",
        {
            "type": "object",
            "properties": {
                "error_id": {"type": "string", "description": "Read this entry's whole trace, in pages."},
                "offset": {"type": "integer", "description": "With error_id: character to start from."},
                "max_chars": {"type": "integer", "description": "With error_id: page size (default 4000, max 12000)."},
                "limit": {"type": "integer", "description": "Default 10, max 50."},
                "min_level": {
                    "type": "string",
                    "enum": ["ERROR", "WARNING"],
                    "description": "Default ERROR, which includes CRITICAL.",
                },
                "source": {"type": "string", "description": "frontend, backend, ws or api."},
                "this_session_only": {"type": "boolean", "description": "Only errors from this chat."},
                "since_minutes": {"type": "integer", "description": "Only the last N minutes."},
                "worker": {
                    "type": "string",
                    "description": "Another of the owner's online workers, by exact name or device id (default this one). Offline or unknown is refused.",
                },
            },
            "required": [],
        },
    )
    async def get_app_errors(args: dict) -> dict:
        if not is_admin:
            return _err("GetAppErrors requires an owner session.")
        if args.get("worker") is not None:
            return await _app_read_on_worker("errors", args, session_id)
        try:
            return _ok_compact(await _read_app_errors(args, session_id))
        except ValueError as e:
            return _err(str(e))
        except Exception as e:
            logger.exception("GetAppErrors failed")
            return _err(f"failed to read errors: {e}")

    all_tools.append(get_app_errors)

    # ------------------------------------------------------------------
    # GetAppLogs — read the in-memory runtime log ring buffer
    # ------------------------------------------------------------------
    @tool(
        "GetAppLogs",
        "Read AI Shuffle's own live runtime log (an in-memory ring buffer: every level "
        "including INFO and DEBUG, the last ~5000 lines, lost on restart) to see what the "
        "server did: which code path ran, what a background task or wake did. Use it when "
        "GetAppErrors (durable ERROR/WARNING) is empty but something happened. Newest first. Filter first: `search` (a "
        "session id, task id or function name) keeps the answer small. Output is capped; page a clipped line with its record_id, offset and max_chars.",
        {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": f"Lines (default {_APP_LOGS_DEFAULT_LIMIT}, max {_APP_LOGS_MAX_LIMIT}).",
                },
                "record_id": {"type": "string", "description": "Read this one buffered line whole, in pages."},
                "offset": {"type": "integer", "description": "With record_id: character to start from."},
                "max_chars": {"type": "integer", "description": "With record_id: page size (default 4000, max 12000)."},
                "level": {
                    "type": "string",
                    "description": "One exact level: DEBUG, INFO, WARNING, ERROR or CRITICAL (default all).",
                },
                "search": {
                    "type": "string",
                    "description": "Text the line must contain, any case: a session id, task id or phrase.",
                },
                "since_minutes": {
                    "type": "number",
                    "description": "Only the last N minutes.",
                },
                "worker": {
                    "type": "string",
                    "description": "Another of the owner's online workers, by exact name or device id (default this one). Offline or unknown is refused.",
                },
            },
            "required": [],
        },
    )
    async def get_app_logs(args: dict) -> dict:
        if not is_admin:
            return _err("GetAppLogs requires an owner session.")
        if args.get("worker") is not None:
            return await _app_read_on_worker("logs", args, session_id)
        try:
            return _ok_compact(await _read_app_logs(args))
        except ValueError as e:
            return _err(str(e))
        except Exception as e:
            logger.exception("GetAppLogs failed")
            return _err(f"failed to read logs: {e}")

    all_tools.append(get_app_logs)

    # Cache-only usage inspection for the delegated leg. The native leg uses
    # Fluid's bare GetUsage builtin with the same host callback; this copy is
    # needed because the Claude CLI receives app tools through MCP.
    @tool(
        "GetUsage",
        "Read the latest cached subscription and provider usage: percent left (used_percent "
        "is 100 minus left), reset times, source, freshness and what is unavailable. Quote "
        "percentages as 'left', as the Usage popover does; some API-key windows and Settings "
        "meters show used. Read-only: it never refreshes providers or reads credentials.",
        {"type": "object", "properties": {}, "additionalProperties": False},
    )
    async def get_usage(args: dict) -> dict:
        if not is_admin:
            # Owner account data with no per-key subset (see app.api.usage).
            from app.api.usage import key_denied_usage_result

            return _ok(key_denied_usage_result())
        try:
            from app.api.usage import get_cached_usage_payload, with_assistant_spend
            from fluid.tools.builtins.usage import _payload as format_usage_payload

            raw = await with_assistant_spend(await get_cached_usage_payload(), session_id)
            return _ok_compact(format_usage_payload(raw))
        except Exception:  # noqa: BLE001 — usage is informational
            logger.debug("GetUsage failed", exc_info=True)
            return _ok({
                "available": False,
                "source": "host_snapshot",
                "freshness": "unavailable",
                "windows": [],
                "accounts": [],
                "providers": [],
                "session_usage": {"available": False},
                "reason": "usage snapshot is unavailable",
            })

    all_tools.append(get_usage)

    # Spend one banked subscription reset. The owner's say-so and the
    # under-10%-left rule are enforced in app.core.agent_usage_reset.
    @tool(
        "UseUsageReset",
        "Spend ONE of the owner's subscription usage resets (Claude, ChatGPT/Codex "
        "or SuperGrok). A spent reset cannot be given back. Call it only when the "
        "owner explicitly told you to use a reset; never on your own initiative, "
        "and never suggest it as done before it is. The host checks both rules: a "
        "limit the reset clears must have less than 10% left, and the owner's "
        "newest message must be a plain request naming the provider, such as "
        "'use a Claude reset' (otherwise the owner gets an approval prompt). One message allows one "
        "reset per provider. A refusal says why: relay it, do not retry.",
        {
            "type": "object",
            "properties": {
                "provider": {
                    "type": "string",
                    "enum": ["claude", "chatgpt", "grok"],
                    "description": "Whose reset. The reset is for the account in use.",
                },
            },
            "required": ["provider"],
            "additionalProperties": False,
        },
    )
    async def use_usage_reset(args: dict) -> dict:
        if not is_admin:
            return _err("Usage resets belong to the owner; an API key's session cannot use them")
        if not session_id:
            return _err("UseUsageReset needs a chat session")
        from app.core import agent_usage_reset

        try:
            return _ok(await agent_usage_reset.use_reset(
                session_id, profile_id, str(args.get("provider") or "")))
        except agent_usage_reset.Refused as exc:
            return _err(str(exc))
        except Exception:  # noqa: BLE001 - never let an upstream detail into the chat
            logger.exception("UseUsageReset failed")
            return _err("The reset request failed inside the app. Do not retry; check Settings > Usage.")

    all_tools.append(use_usage_reset)

    # Where a merged change is live: each worker's revision against origin/main.
    @tool(
        "DeployStatus",
        "Report which paired workers run a change: per worker the running "
        "revision, app version, update channel, commits behind origin/main, "
        "whether it contains the given PR or commit, and the next action "
        "(up to date / update this worker / publish edge first). Also says "
        "whether Android needs a new Play build (only for android/ changes). "
        "Read-only. Pass pr OR commit; with neither it reports drift from main. "
        "Call it when the owner asks whether a change is live, not as a "
        "routine step after a merge. source_checkouts are this worker's local "
        "checkouts: before live-app diagnosis, compare their head and dirty with the TARGET "
        "worker's runtime revision; follow source_guidance on mismatch.",
        {
            "type": "object",
            "properties": {
                "pr": {"type": "integer", "minimum": 1, "description": "Merged PR number."},
                "commit": {"type": "string", "description": "Commit SHA (7-40 hex)."},
            },
            "additionalProperties": False,
        },
    )
    async def deploy_status_tool(args: dict) -> dict:
        if not is_admin:
            return _err("DeployStatus reports the owner's workers; API-key sessions cannot read it")
        pr, commit = args.get("pr"), args.get("commit")
        if pr is not None and (type(pr) is not int or pr < 1):
            return _err("pr must be a positive integer")
        if commit is not None and not isinstance(commit, str):
            return _err("commit must be a string")
        if pr is not None and commit:
            return _err("pass pr or commit, not both")
        from app.core.deploy_status import deploy_status

        report = await deploy_status(pr=pr, commit=(commit or "").strip() or None)
        # Compact: drop empty fields so the model reads only what matters.
        report["workers"] = [{k: v for k, v in row.items() if v is not None and k != "device_id"}
                             for row in report["workers"]]
        return _ok({k: v for k, v in report.items() if v is not None})

    all_tools.append(deploy_status_tool)

    # Report-only worktree janitor: what can be reclaimed, and why not.
    @tool(
        "WorktreeReport",
        "List this worker's app-managed git worktrees per project with what "
        "decides whether each can be removed: bound sessions, PR state, "
        "uncommitted changes, unpushed commits, integration proof. cleanup is "
        "the automatic cleanup's verdict. Read-only; it never deletes. Removal "
        "stays with the app — never git worktree remove or rm -rf a worktree.",
        {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Optional project name, id or path."},
                "reclaimable_only": {"type": "boolean", "description": "List only removable worktrees."},
                "include_retired": {"type": "boolean", "description": "Also list retired registrations."},
            },
            "additionalProperties": False,
        },
    )
    async def worktree_report_tool(args: dict) -> dict:
        if not is_admin:
            return _err("WorktreeReport reads the owner's checkouts; API-key sessions cannot read it")
        from app.core.worktree_report import report
        from app.db.async_database import run_sync

        result = await run_sync(report, (args.get("project") or "").strip() or None,
                                include_retired=bool(args.get("include_retired")))
        if args.get("reclaimable_only"):
            for project in result["projects"]:
                project["worktrees"] = [row for row in project["worktrees"] if row["reclaimable"]]
        return _ok(result)

    all_tools.append(worktree_report_tool)

    # Agent-requested hand-off to another worker, run when this turn ends.
    @tool(
        "HandOffSession",
        "Queue moving THIS session to another of the owner's workers so they can continue "
        "there (e.g. 'wrap up and hand off to DesktopWorker'). The move waits for this turn, "
        "queued messages and every running subagent and background task (Monitors, CI "
        "watches, shells); still busy after 10 minutes, it is cancelled. So first reach a stop "
        "point (in a Git checkout, commit and push) and stop or wait out that work, then call "
        "this once and end the turn without a wrap-up summary. The app pushes any branch, "
        "syncs the target and moves the whole session; the chat resumes there with your note, "
        "and you restart background work there. A failed move is reported back to you unless "
        "the chat is stopped. Pass the worker's name as shown in the app (or its device id) and "
        "an optional one-line note.",
        {
            "type": "object",
            "properties": {
                "worker": {"type": "string", "description": "Target worker name or device id."},
                "note": {"type": "string", "description": "One line on what was in progress; absolute dates."},
                "cancel": {"type": "boolean", "description": "Cancel a queued hand-off instead."},
            },
            "additionalProperties": False,
        },
    )
    async def hand_off_session_tool(args: dict) -> dict:
        if not session_id:
            return _err("HandOffSession needs a chat session")
        if not is_admin:
            return _err("Only the owner's sessions can be handed off between workers")
        from app.core import session_handoff

        try:
            if args.get("cancel"):
                return _ok(await session_handoff.cancel_move(session_id))
            from app.db.async_database import run_sync
            result = await run_sync(session_handoff.request, session_id,
                                    str(args.get("worker") or ""), str(args.get("note") or ""))
            # request persists off-loop. Start waiting on this loop, including
            # when the turn later ends through the draining path.
            session_handoff.schedule(session_id)
            return _ok(result)
        except ValueError as exc:
            return _err(str(exc))

    all_tools.append(hand_off_session_tool)

    if pages is not None:
        all_tools.append(_build_show_page_tool(
            tool, pages, session_id=session_id, profile_id=profile_id, cwd=cwd))

    from app.mcp.working_record_tools import build_tools as build_working_record_tools
    working_record_tools = build_working_record_tools(
        tool, is_admin=is_admin, session_id=session_id, owner_session=owner_session)
    all_tools.extend(working_record_tools)

    # Plugins: find one, check one, install one switched off for the owner
    # to review and enable in Settings (app/mcp/plugin_tools.py).
    try:
        from app.mcp.plugin_tools import build_plugin_tools

        all_tools.extend(build_plugin_tools(
            tool, is_admin=is_admin, cwd=cwd, session_id=session_id, profile_id=profile_id,
        ))
    except Exception:  # noqa: BLE001 — plugin tools never block a session
        logger.warning("plugin tool registration failed", exc_info=True)

    # ------------------------------------------------------------------
    # App-memory bridge — Remember / Recall / SessionSearch / SessionView.
    # These exist for the DELEGATED (claude CLI) leg, which otherwise sees
    # none of the app's memory (see docs/MEMORY_ARCHITECTURE.md): the CLI
    # subprocess only receives tools via MCP, so the fluid builtins backed by
    # the same stores are re-exposed here. On native legs the bridged copies
    # are shadowed (fluid_tool_bridge.NATIVE_SHADOWED_BUILTINS) in favor of
    # fluid's bare-named originals.
    # ------------------------------------------------------------------
    try:
        all_tools.extend(
            _build_memory_bridge_tools(tool, session_id=session_id, cwd=cwd)
        )
    except Exception:  # noqa: BLE001 — memory is context, never a blocker
        logger.warning("memory bridge tool registration failed", exc_info=True)

    # ------------------------------------------------------------------
    # Connector action-gateway tools ({type}_actions / {type}_invoke) —
    # registered ONLY when this AI session is linked to a gateway-enabled
    # connector session. This is the seam that makes connector capabilities
    # available to connector sessions (and to nobody else).
    # ------------------------------------------------------------------
    if session_id:
        try:
            from app.mcp.connector_gateway_sdk import build_gateway_tools
            all_tools.extend(build_gateway_tools(session_id))
        except Exception:
            logger.debug("Connector gateway tool registration skipped", exc_info=True)

    if work_run is None:
        # Google's Gmail, Calendar and Drive read/draft tools: only in the
        # owner agent's conversation (app/core/google_workspace/tools.py).
        from app.core.google_workspace.tools import conversation_tools
        all_tools = conversation_tools(all_tools, session_id, owner_session, google_tools=google_tools)
    if work_run is not None:
        all_tools = _work_run_tools(all_tools, work_run, session_id)

    # ------------------------------------------------------------------
    # Server assembly
    # ------------------------------------------------------------------
    logger.info(
        "Registering %d builtin tool(s) as MCP tools (session=%s, project=%s, admin=%s)",
        len(all_tools), session_id, project_id, is_admin,
    )
    server = patch_sdk_server(
        create_tool_server(name="builtins", version="1.0.0", tools=all_tools),
        all_tools,
    )
    server[BRIDGE_TOOL_FILTER_KEY] = bridge_filter
    # Ownership can change under a pooled client (a fork's parent is deleted),
    # and the pool compares SDK servers by name and this signature only: a
    # session that gains or loses WorkingRecord needs a fresh server.
    # The same holds for the owner agent's conversation and AgentSettings,
    # and for a duty's work run, which has its own surface.
    from app.core.google_workspace.tools import signature as google_signature
    server["schema_signature"] = "work-run" if work_run is not None else (
        ("working-record" if working_record_tools else "no-working-record")
        + ("+agent-task" if agent_task_tools else "")
        + google_signature(all_tools)
        + ("+agent-settings" if agent_settings_tools else ""))
    return server


def _work_run_tools(all_tools: list, work_run: dict, session_id: Optional[str]) -> list:
    """Only what a duty's run may call: its ceiling's tools, GitHubRead when
    granted, and its outcome and PrepareAction tools. A ceiling that cannot be
    built gives none."""
    from app.core.session_modes import WORK_OUTCOME_TOOL, WORK_PREPARE_TOOL, work_run_ceiling

    try:
        granted = work_run_ceiling(
            work_run.get("capabilities"), work_run.get("scratch_dir")
        ).tools
    except (ValueError, TypeError):
        logger.warning("Work run %s: no ceiling, so no tools", session_id)
        return []
    extra: list = []
    if "GitHubRead" in granted:
        from app.core.github_read import tools as github_tools

        extra.extend(github_tools())
    if WORK_OUTCOME_TOOL in granted:
        from app.core.duty_runs import outcome_tools

        extra.extend(outcome_tools(session_id))
    if WORK_PREPARE_TOOL in granted:
        from app.core.action_tools import run_tools as prepare_tools

        extra.extend(prepare_tools(session_id))
    # Google's tools for the granted capabilities; one mail family only.
    from app.core.google_workspace.tools import work_run_tools as google_tools
    candidates = google_tools([*all_tools, *extra], granted)
    return [t for t in candidates if getattr(t, "name", None) in granted]


#: The builtins server config's slot for the session's tool filter. On the
#: delegated leg ``HarnessAdapter`` stores ``{"tool_filter": (bare name) ->
#: bool}`` there at connect (``_install_bridge_tool_filter``), and the bridged
#: Swarm hands it to fluid's handler as the native engine does.
BRIDGE_TOOL_FILTER_KEY = "aih_bridge_tool_filter"


def get_builtin_tool_names() -> List[str]:
    """Return MCP tool names so they can be added to ``allowed_tools``.

    Every tool ``create_builtin_tools_server`` can register must be listed:
    the delegated leg grants its ``safe`` tools to the CLI from this list, so
    a tool missing here prompts in Ask mode even though it is read-only.
    """
    names = [
        "mcp__builtins__AndroidDevices",
        "mcp__builtins__AndroidAction",
        "mcp__builtins__ScheduleWakeup",
        "mcp__builtins__Task",
        "mcp__builtins__Swarm",
        # Top-level session coordination and Task-worker messaging.
        "mcp__builtins__ListSessions",
        "mcp__builtins__MessageSession",
        "mcp__builtins__StartSession",
        "mcp__builtins__SettleSession",
        "mcp__builtins__UnsettleSession",
        # Permission spelling for cached contexts, not a discoverable schema.
        "mcp__builtins__ArchiveSession",
        "mcp__builtins__HandOffSession",
        "mcp__builtins__WorktreeReport",
        "mcp__builtins__ShowPage",
        "mcp__builtins__WorkingRecord",
        "mcp__builtins__ListAgents",
        "mcp__builtins__SendMessage",
        "mcp__builtins__NotifyDevices",
        "mcp__builtins__CreateWatch",
        "mcp__builtins__ListWatches",
        "mcp__builtins__PauseWatch",
        "mcp__builtins__StopWatch",
        "mcp__builtins__AgentSettings",
        "mcp__builtins__PrepareAction",
        "mcp__builtins__DecideAction",
        "mcp__builtins__AgentTask",
        "mcp__builtins__CronCreate",
        "mcp__builtins__CronList",
        "mcp__builtins__CronDelete",
        "mcp__builtins__RemoteTrigger",
        "mcp__builtins__Monitor",
        "mcp__builtins__TaskOutput",
        "mcp__builtins__TaskStop",
        "mcp__builtins__TaskList",
        "mcp__builtins__TaskGet",
        "mcp__builtins__ToolSearch",
        "mcp__builtins__GetAppErrors",
        "mcp__builtins__GetAppLogs",
        "mcp__builtins__GetUsage",
        "mcp__builtins__UseUsageReset",
        "mcp__builtins__DeployStatus",
        "mcp__builtins__FindPlugins",
        "mcp__builtins__CheckPlugin",
        "mcp__builtins__InstallPlugin",
        # The app-memory bridge (delegated leg; shadowed on native legs where
        # fluid's bare-named builtins serve the same stores). Allow-listed
        # unconditionally — per-session registration gates real availability.
        "mcp__builtins__Remember",
        "mcp__builtins__Recall",
        "mcp__builtins__Forget",
        "mcp__builtins__SessionSearch",
        "mcp__builtins__SessionView",
        # Only on a duty's background run (``_work_run_tools``).
        "mcp__builtins__GitHubRead",
        "mcp__builtins__DutyOutcome",
    ]
    # Google's read/draft tools and its status tool (google_workspace.tools):
    # registered only in the owner agent's conversation and duty runs.
    from app.core.google_workspace.tools import MODEL_TOOLS, STATUS_TOOL
    names.extend(f"mcp__builtins__{name}" for name in (*MODEL_TOOLS, STATUS_TOOL))
    # Connector gateway tools share the `builtins` server namespace. Allow-list
    # them unconditionally — per-session REGISTRATION (only for linked
    # sessions, in create_builtin_tools_server) is what gates real availability.
    try:
        from app.mcp.connector_gateway_sdk import get_gateway_tool_names
        names.extend(get_gateway_tool_names())
    except Exception:
        logger.debug("Could not add connector gateway tool names to allowed_tools", exc_info=True)
    return names

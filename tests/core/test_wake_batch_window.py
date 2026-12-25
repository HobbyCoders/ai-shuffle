"""When a finished task's queued wake starts: at once if nothing else can report
to the chat, else after the batch window, exactly as without the early close."""

import ast
import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.api import chat_ws_handler
from app.core import provider_agent, provider_agent_supervisor, session_runtime, turn_claim, turn_scheduler, vault_access
from app.core.task_registry import task_registry
from app.db import remote_tasks, sessions, turns
from app.db.base import get_db

SID = "waiting-chat"
WINDOW = 1.2


@pytest.fixture(autouse=True)
def kicks(mock_db, monkeypatch):
    """A resting chat; records what its wake carried when it was started."""
    task_registry.reset_all()
    provider_agent_supervisor.reset()
    turn_scheduler._batch_kick_tasks.clear()
    monkeypatch.setattr(vault_access, "broker", vault_access.Broker())
    monkeypatch.setattr(turn_scheduler, "_restart_notices_due", False)
    monkeypatch.setattr(turn_scheduler, "TERMINAL_BATCH_WINDOW_SECONDS", WINDOW)
    sessions.create_session(SID, None)
    started = []

    def kick(session_id):
        for wake in [t for t in turns.get_queued_turns(session_id) if t["source"] == "unpark"]:
            started.append(sorted(wake["payload"]["task_ids"]))
            turns.settle_turn(wake["id"], "completed")

    monkeypatch.setattr(turn_scheduler, "kick", kick)
    monkeypatch.setattr(provider_agent, "_PENDING_RETRIES", {})
    with patch("app.core.session_pool.get_session_pool", lambda: SimpleNamespace(peek=lambda sid: None)):
        yield started
    turn_scheduler._batch_kick_tasks.clear()
    provider_agent_supervisor.reset()
    task_registry.reset_all()


def _start(*task_ids, serves=False):
    for task_id in task_ids:
        task_registry.start_task(SID, task_id, "shell", task_id, tool_use_id=task_id)
        task_registry.mark_monitor_shell_task(SID, task_id, serves=serves)


async def _deliver(task_id):
    await turn_scheduler.on_task_terminal(
        SID, {"task_id": task_id, "status": "completed", "kind": "shell", "summary": f"{task_id} done"})


async def _finish(task_id):
    task_registry.complete_task(SID, task_id, "completed")
    await _deliver(task_id)


async def _started_within(kicks, seconds, count=1):
    for _ in range(int(seconds / 0.01)):
        if len(kicks) >= count:
            return True
        await asyncio.sleep(0.01)
    return False


async def _runs_its_full_length(kicks, before=0):
    return (not await _started_within(kicks, WINDOW * 0.6, before + 1)
            and await _started_within(kicks, WINDOW, before + 1))


# --- One list of sources --------------------------------------------------


def _callers(tree, name):
    """Names of the top-level functions that call ``name``."""
    return {fn.name for fn in tree.body if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
            for node in ast.walk(fn) if isinstance(node, ast.Call)
            and getattr(node.func, "id", getattr(node.func, "attr", None)) == name}


def test_every_way_a_report_reaches_a_chat_is_in_the_list():
    """A new way in must say when nothing more can come through it (``@_reports``)."""
    app = Path(turn_scheduler.__file__).parents[1]
    tree = ast.parse(Path(turn_scheduler.__file__).read_text(encoding="utf-8"))
    delivery = {"_on_task_terminal_locked"}
    ways_in = _callers(tree, "_on_task_terminal_locked") | _callers(tree, "_kick_after_batch_window") - delivery
    assert ways_in == set(turn_scheduler.REPORT_SOURCES)
    outside = [str(path) for path in app.rglob("*.py") if path.name != "turn_scheduler.py"
               and any(name in path.read_text(encoding="utf-8")
                       for name in ("_on_task_terminal_locked", "_kick_after_batch_window"))]
    assert outside == []


# --- Nothing else can report ----------------------------------------------


async def test_a_lone_completion_wakes_at_once(kicks):
    _start("a")
    await _finish("a")
    assert await _started_within(kicks, WINDOW * 0.6)
    assert kicks == [["a"]]


async def test_the_next_lone_completion_wakes_at_once_too(kicks):
    """A task an earlier wake reported, and one the user stopped, hold nothing."""
    _start("a", "stopped")
    task_registry.complete_task(SID, "stopped", "killed")
    task_registry.suppress_wake(SID, "stopped")
    await _finish("a")
    assert await _started_within(kicks, WINDOW * 0.6)
    task_registry.mark_background_notification_delivered(SID, "a")
    _start("b")
    await _finish("b")
    assert await _started_within(kicks, WINDOW * 0.6, count=2)
    assert kicks == [["a"], ["b"]]


async def test_a_burst_makes_one_wake_that_starts_with_the_last_of_it(kicks):
    tasks = [f"t{n}" for n in range(10)]
    _start(*tasks)
    for task_id in tasks:
        assert not kicks
        await _finish(task_id)
        await asyncio.sleep(0.01)
    assert await _started_within(kicks, WINDOW * 0.6)
    assert kicks == [sorted(tasks)]


async def test_a_result_on_its_way_joins_the_wake(kicks):
    """Its end is recorded before its report is handed over."""
    _start("a", "b")
    task_registry.complete_task(SID, "b", "completed")
    await _finish("a")
    await asyncio.sleep(0.3)
    assert not kicks
    await _deliver("b")
    assert await _started_within(kicks, WINDOW * 0.5)
    assert kicks == [["a", "b"]]


# --- Something can, or might ----------------------------------------------


def _running_task():
    _start("slow")


def _serving_monitor():
    """Its exit, clean or not, is reported."""
    _start("server", serves=True)


def _row_left_by_a_restart():
    with get_db() as conn:
        conn.cursor().execute(
            "INSERT INTO background_tasks (session_id, task_id, kind, status, started_at, updated_at) "
            "VALUES (%s, 'old', 'shell', 'running', %s, %s)", (SID, *[datetime.now(timezone.utc)] * 2))


def _quiet_worker_the_watchdog_gave_up_on():
    provider_agent_supervisor.register_worker(provider_agent_supervisor.WorkerRecord(
        parent_session_id=SID, worker_session_id="quiet", task_id="quiet", tool_use_id="quiet", background=True))


def _quiet_nested_worker():
    """The same, for a chat that is itself a subagent: supervised under the main chat."""
    task_registry.start_task(SID, "nested", "agent", "nested", tool_use_id="nested")
    task_registry.mark_background_launch(SID, "nested")
    task_registry.complete_task(SID, "nested", "killed")
    task_registry.mark_background_notification_delivered(SID, "nested")
    provider_agent_supervisor.register_worker(provider_agent_supervisor.WorkerRecord(
        parent_session_id="main-chat", worker_session_id="nested", task_id="nested", tool_use_id="nested",
        background=True))


def _launch_without_a_row():
    task_registry.mark_background_launch(SID, "launching")


def _worker_between_two_attempts():
    provider_agent.hold_pending_retry(SID, "first-attempt", "worker")


def _subagent_on_another_worker():
    """Even a finished one: a message resumes it there."""
    remote_tasks.record_dispatch(
        worker_session_id="far", target_device_id="d", owner_session_id=SID, root_session_id=SID,
        tool_use_id=None, mode="background", label="far", agent="a")
    remote_tasks.mark_delivered("far", completion_id="c", status="completed", report_path=None)


def _started_chat():
    """Even at rest: it reports after each of its turns."""
    sessions.create_session("child", None)
    turn = turns.enqueue_turn("child", "agent_message", prompt="go", command_id="orchestration:start:1",
                              payload={"orchestration_sender": SID})
    turns.settle_turn(turn["id"], "completed")


def _boot_not_done():
    """The tasks a restart cut off are settled just before their notice is queued."""
    turn_scheduler._restart_notices_due = True


def _open_service_card():
    """Asked by any chat: a subagent's answer goes to its main chat."""
    vault_access.broker.requests["r"] = SimpleNamespace(kind="service", session_id="some-subagent")


def _service_answer_on_its_way():
    task = asyncio.get_running_loop().create_task(asyncio.sleep(WINDOW))
    vault_access.broker._notifications.add(task)


@pytest.mark.parametrize("source", [
    _running_task, _serving_monitor, _row_left_by_a_restart, _quiet_worker_the_watchdog_gave_up_on,
    _quiet_nested_worker, _launch_without_a_row, _worker_between_two_attempts, _subagent_on_another_worker, _started_chat, _boot_not_done, _open_service_card, _service_answer_on_its_way,
])
async def test_the_window_runs_its_full_length(kicks, source):
    _start("a")
    source()
    await _finish("a")
    assert await _runs_its_full_length(kicks)
    assert kicks == [["a"]]


async def test_a_server_that_exits_after_a_command_joins_its_wake(kicks):
    _start("a")
    _serving_monitor()
    await _finish("a")
    await asyncio.sleep(0.3)
    await _finish("server")
    assert await _started_within(kicks, WINDOW * 0.6)
    assert kicks == [["a", "server"]]


def _fail(task_id):
    """The task fails; returns the chat layer's notice, which has not run yet."""
    before = asyncio.all_tasks()
    task_registry.complete_task(SID, task_id, "error")
    (notice,) = asyncio.all_tasks() - before
    return notice


async def test_a_failure_notice_counts_from_the_moment_it_is_scheduled():
    task_registry.set_terminal_notification_callback(chat_ws_handler._on_task_terminal)
    _start("a")
    # No await in between: a check can run before the notice's first line.
    notice = _fail("a")
    assert turn_scheduler._own_task_here(SID, {"a"})
    await notice
    await asyncio.sleep(0)
    assert not turn_scheduler._own_task_here(SID, {"a"})


@pytest.mark.parametrize("ending", ["delivered", "failed", "cancelled", "cancelled before it ran"])
async def test_a_failure_notice_is_released_however_it_ends(monkeypatch, ending):
    release = asyncio.Event()

    async def surface(*_):
        await release.wait()
        if ending == "failed":
            raise RuntimeError("no notice")

    monkeypatch.setattr(chat_ws_handler, "_surface_terminal_notification", surface)
    task_registry.set_terminal_notification_callback(chat_ws_handler._on_task_terminal)
    _start("a", "b")
    first, second = _fail("a"), _fail("b")
    if ending != "cancelled before it ran":
        await asyncio.sleep(0)
    for left, notice in ((1, first), (0, second)):
        if ending.startswith("cancelled"):
            notice.cancel()
        elif left:
            release.set()
        await asyncio.wait([notice])
        await asyncio.sleep(0)
        if ending.startswith("cancelled"):
            assert turn_scheduler._own_task_here(SID, {"a", "b"}) is bool(left)
    assert SID not in turn_scheduler._notices_on_the_way


async def test_a_failing_check_leaves_the_window_alone(kicks, monkeypatch):
    def broken(_session_id, _carried):
        raise RuntimeError("no answer")

    monkeypatch.setitem(turn_scheduler.REPORT_SOURCES, "on_access_outcome",
                        turn_scheduler._ReportSource(broken, lambda *_: False))
    _start("a")
    await _finish("a")
    assert await _runs_its_full_length(kicks)


async def test_an_unreadable_registry_leaves_the_window_alone(kicks, monkeypatch):
    def broken(_session_id):
        raise RuntimeError("no answer")

    _start("a")
    task_registry.complete_task(SID, "a", "completed")
    await _deliver("a")
    monkeypatch.setattr(task_registry, "get_active", broken)
    assert await _runs_its_full_length(kicks)
    assert kicks == [["a"]]


# --- A check that gets no answer --------------------------------------------


@pytest.fixture
def blocked_check(monkeypatch):
    """The stored check waits, as for a busy database, until ``release`` is set."""
    release, asked = threading.Event(), threading.Event()
    asked.release, asked.sessions = release, []

    def stored(_cursor, session_id, _carried):
        asked.sessions.append(session_id)
        asked.set()
        release.wait(20)
        return False

    monkeypatch.setitem(turn_scheduler.REPORT_SOURCES, "on_remote_task_terminal",
                        turn_scheduler._ReportSource(lambda *_: False, stored))
    yield asked
    release.set()
    with turn_scheduler._early_close_busy:  # its thread has ended the read
        pass


async def test_a_blocked_check_never_outlasts_the_window(kicks, blocked_check):
    _start("a")
    began = time.monotonic()
    await _finish("a")
    assert await _started_within(kicks, WINDOW * 2)
    assert blocked_check.is_set()
    assert WINDOW * 0.9 < time.monotonic() - began < WINDOW * 1.6
    assert kicks == [["a"]]


async def test_a_claim_during_a_blocked_check_starts_the_wake_at_once(kicks, blocked_check, monkeypatch):
    monkeypatch.setattr(turns, "list_claimable_sessions", lambda: [SID])
    monkeypatch.setattr("app.core.placement.resolve_placement", lambda row: SimpleNamespace(
        kind="runner", runner_id=turn_claim.settings.effective_instance_id, reason="test"))
    _start("a")
    await _finish("a")
    await asyncio.to_thread(blocked_check.wait, 1)
    assert not kicks
    assert await turn_claim.claim_once() == 1
    assert kicks == [["a"]]
    await asyncio.sleep(WINDOW * 1.2)
    assert kicks == [["a"]]


async def test_a_blocked_check_holds_up_no_other_chat(kicks, blocked_check, monkeypatch):
    """Even with a single shared thread left for real work: the check runs beside
    it, only once in the whole app, and until its read has really ended."""
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
    started = []

    async def execute(turn):
        started.append(turn["session_id"])

    monkeypatch.setattr(session_runtime, "execute", execute)
    _start("a")
    await _finish("a")
    await asyncio.to_thread(blocked_check.wait, 1)

    others = [f"other-{n}" for n in range(10)]
    for session_id in others:
        sessions.create_session(session_id, None)
        task_registry.start_task(session_id, session_id, "shell", "x", tool_use_id=session_id)
        task_registry.mark_monitor_shell_task(session_id, session_id)
        task_registry.complete_task(session_id, session_id, "completed")
        await turn_scheduler.on_task_terminal(
            session_id, {"task_id": session_id, "status": "completed", "kind": "shell", "summary": "done"})
    began = time.monotonic()
    await asyncio.gather(*(turn_scheduler._kick_impl(session_id) for session_id in others))
    assert sorted(started) == others
    assert time.monotonic() - began < WINDOW * 0.6

    # The caller of the blocked read is long gone, the read is not.
    assert await _started_within(kicks, WINDOW * 2, count=11)
    assert blocked_check.sessions == [SID]
    _start("b")
    await _finish("b")
    assert await _runs_its_full_length(kicks, before=11)
    assert blocked_check.sessions == [SID]

    blocked_check.release.set()
    await asyncio.sleep(0.1)
    for told in "ab":
        task_registry.mark_background_notification_delivered(SID, told)
    _start("c")
    await _finish("c")
    assert await _started_within(kicks, WINDOW * 0.6, count=13)
    assert blocked_check.sessions == [SID, SID]

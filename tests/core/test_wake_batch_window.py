"""When a finished task's queued wake starts: at once if nothing else can still
report to the chat, else after the batch window, so a burst makes one wake."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.core import turn_claim, turn_scheduler
from app.core.task_registry import task_registry
from app.db import remote_tasks, sessions, turns
from app.db.base import get_db

SID = "waiting-chat"


@pytest.fixture(autouse=True)
def kicks(mock_db, monkeypatch):
    """A resting chat; records what its wake carried when it was started."""
    task_registry.reset_all()
    turn_scheduler._batch_kick_tasks.clear()
    monkeypatch.setattr(turn_scheduler, "TERMINAL_BATCH_WINDOW_SECONDS", 1.5)
    sessions.create_session(SID, None)
    started = []

    def kick(session_id):
        wakes = [t for t in turns.get_queued_turns(session_id) if t["source"] == "unpark"]
        for wake in wakes:
            started.append(sorted(wake["payload"]["task_ids"]))
            turns.settle_turn(wake["id"], "completed")

    monkeypatch.setattr(turn_scheduler, "kick", kick)
    with patch("app.core.session_pool.get_session_pool", lambda: SimpleNamespace(peek=lambda sid: None)):
        yield started
    turn_scheduler._batch_kick_tasks.clear()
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


async def test_a_lone_completion_wakes_at_once(kicks):
    _start("server", serves=True)  # A serving process never reports.
    _start("stopped", "a")
    task_registry.suppress_wake(SID, "stopped")
    await _finish("a")
    assert await _started_within(kicks, 0.7)
    assert kicks == [["a"]]


async def test_a_burst_makes_one_wake_that_starts_with_the_last_of_it(kicks):
    tasks = [f"t{n}" for n in range(10)]
    _start(*tasks)
    for task_id in tasks:
        await _finish(task_id)
        await asyncio.sleep(0.02)
        assert not kicks or task_id == tasks[-1]
    assert await _started_within(kicks, 0.7)
    assert kicks == [sorted(tasks)]


async def test_a_result_on_its_way_joins_the_wake(kicks):
    """Its end is recorded before its report is handed over."""
    _start("a", "b")
    task_registry.complete_task(SID, "b", "completed")
    await _finish("a")
    await asyncio.sleep(0.3)
    assert not kicks
    await _deliver("b")
    assert await _started_within(kicks, 0.7)
    assert kicks == [["a", "b"]]


async def test_a_task_that_keeps_running_holds_the_wake_no_longer_than_the_window(kicks):
    _start("a", "slow")
    await _finish("a")
    assert not await _started_within(kicks, 1.0)
    assert await _started_within(kicks, 1.5)
    await _finish("slow")
    assert await _started_within(kicks, 0.7, count=2)
    assert kicks == [["a"], ["slow"]]


async def _claimed(monkeypatch):
    monkeypatch.setattr(turns, "list_claimable_sessions", lambda: [SID])
    monkeypatch.setattr("app.core.placement.resolve_placement", lambda row: SimpleNamespace(
        kind="runner", runner_id=turn_claim.settings.effective_instance_id, reason="test"))
    return await turn_claim.claim_once()


async def test_the_claim_sweep_does_not_split_a_burst(kicks, monkeypatch):
    _start("a", "b", "slow")
    await _finish("a")
    assert await _claimed(monkeypatch) == 0
    await asyncio.sleep(0.2)
    await _finish("b")
    # The sweep asked for it, so a pause ends the wait although "slow" still runs.
    assert await _started_within(kicks, 1.0)
    assert kicks == [["a", "b"]]
    turns.enqueue_turn(SID, "unpark", prompt="later", payload={"task_ids": ["later"]})
    assert await _claimed(monkeypatch) == 1  # No window is open: claimed as before.


def _remote_child():
    remote_tasks.record_dispatch(
        worker_session_id="far", target_device_id="d", owner_session_id=SID, root_session_id=SID,
        tool_use_id=None, mode="background", label="far", agent="a")


def _started_chat():
    sessions.create_session("child", None)
    turns.enqueue_turn("child", "agent_message", prompt="go", command_id="orchestration:start:1",
                       payload={"orchestration_sender": SID})


def _row_left_by_a_restart():
    with get_db() as conn:
        conn.cursor().execute(
            "INSERT INTO background_tasks (session_id, task_id, kind, status, started_at, updated_at) "
            "VALUES (%s, 'old', 'shell', 'running', %s, %s)", (SID, *[datetime.now(timezone.utc)] * 2))


@pytest.mark.parametrize("other_work", [_remote_child, _started_chat, _row_left_by_a_restart])
async def test_work_the_registry_does_not_hold_keeps_the_window_open(kicks, other_work):
    other_work()
    _start("a")
    await _finish("a")
    assert not await _started_within(kicks, 0.5)
    assert await _started_within(kicks, 2)


async def test_work_elsewhere_that_ended_long_ago_does_not(kicks):
    _started_chat()
    [turn] = turns.get_queued_turns("child")
    turns.settle_turn(turn["id"], "completed")
    with get_db() as conn:
        conn.cursor().execute("UPDATE turns SET ended_at=%s WHERE id=%s",
                              (datetime.now(timezone.utc) - timedelta(minutes=5), turn["id"]))
    _start("a")
    await _finish("a")
    assert await _started_within(kicks, 0.7)

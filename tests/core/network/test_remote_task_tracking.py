"""The parent tracks a Task child on another worker like a local background Task (S7).

Two in-process workers over the real signed control endpoint: ServerWorker runs the
child, Windows runs the parent chat. No provider, no second machine.
"""
import asyncio
import concurrent.futures
import copy
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fluid.tools.registry import ToolCtx

from app.core import agent_messaging, provider_agent, provider_agent_supervisor, remote_task, startup_reconcile
from app.core import swarm, task_dispatch, task_persistence, turn_scheduler
from app.core.provider_agent_feed import get_feed_group, reset_feed_groups
from app.core.task_registry import task_registry
from app.db import background_tasks, database, remote_tasks, session_events, turns
from app.db.base import get_db
from app.network import catalog, control
from tests.core.network.harness import converge
from tests.core.network.test_remote_task_control import (
    UNRAID_URL, all_turns, dispatch, finish_child, network, started_child, wakes,
)
from tests.core.network.test_transport import ServedBy


@pytest.fixture
def kicks(monkeypatch):
    seen = []
    monkeypatch.setattr(turn_scheduler, "kick", seen.append)
    monkeypatch.setattr(turn_scheduler, "_kick_after_batch_window", lambda sid: None)
    return seen


@pytest.fixture(autouse=True)
def _clean_tracking():
    yield
    provider_agent_supervisor.reset()
    reset_feed_groups()
    swarm.coordinators.clear()
    swarm.workers.clear()
    swarm.worker_jobs.clear()
    swarm._locks.clear()


def caller_events(event_type=None):
    rows = session_events.get_events("caller", 0, 1000)
    return [r for r in rows if event_type is None or r["event_type"] == event_type]


def flush():
    asyncio.run(task_persistence.flush())


def deliver(a, child, **kwargs):
    with a.active():
        finish_child(child, **kwargs)
        asyncio.run(remote_task.on_child_settled(child))
        asyncio.run(remote_task.deliver_due())


def restart_parent():
    """Everything in memory goes; the database stays."""
    task_registry.reset_all()
    provider_agent_supervisor.reset()
    reset_feed_groups()
    task_persistence.reset()


# --- listing --------------------------------------------------------------------

def test_a_remote_child_is_listed_like_a_local_background_task(workers, monkeypatch, kicks):
    a, b, _ = network(workers, monkeypatch)
    child = started_child(a, b)
    with b.active():
        [task] = task_registry.get_all("caller")
        assert task["id"] == child and task["status"] == "running" and task["kind"] == "agent"
        assert task["subject"] == "Task · Default" and task["toolUseId"] == child
        assert task["worker"] == {"deviceId": a.device_id, "name": "ServerWorker"}
        # The park gate and the pool's busy signal count it, and its
        # completion is the caller's own background work (the wake lane).
        assert [t["id"] for t in task_registry.get_active_background_work("caller")] == [child]
        assert task_registry.is_own_background_task("caller", child)
        record = provider_agent_supervisor.get_worker("caller", child)
        assert record.remote_device_id == a.device_id and record.background
        # ListAgents names the worker.
        [row] = agent_messaging.peer_rows("caller")
        assert row["worker_session_id"] == child and row["worker"] == "ServerWorker"
        assert row["status"] == "running"
        # The card exists, with a running chip, like a local worker's.
        assert len(caller_events("subagent.started")) == 1
        flush()
        durable = background_tasks.get_background_task(child, "caller")
        assert durable["status"] == "running" and durable["remote_device_id"] == a.device_id
        # The session's running-task count includes it.
        presence = background_tasks.get_running_task_presence(["caller"])
        assert presence["caller"]["has_running_tasks"] is True


def test_the_card_shows_progress_from_the_mirrored_child(workers, monkeypatch, kicks):
    a, b, _ = network(workers, monkeypatch)
    child = started_child(a, b)
    with a.active():
        session_events.append_events(child, [
            {"type": "assistant.text_delta", "payload": {"text": "Looking at the disk."}},
            {"type": "tool.use", "payload": {"tool_use_id": "t1", "name": "Bash", "input": {"command": "df"}}},
        ])
        catalog.publish_owned()
    converge([a, b])
    with b.active():
        assert session_events.get_max_seq(child) >= 2  # the mirror arrived
        emitted = asyncio.run(get_feed_group("caller").tick())
        assert emitted == 2
        progress = caller_events("subagent.progress")
        assert len(progress) == 2
        assert "Looking at the disk." in str(progress[0]["payload"])
        assert "Bash" in str(progress[1]["payload"])
        # Nothing new: nothing forwarded twice.
        assert asyncio.run(get_feed_group("caller").tick()) == 0


# --- status transitions -----------------------------------------------------------

def test_the_report_settles_the_record_card_and_supervisor_then_wakes_once(workers, monkeypatch, kicks):
    a, b, _ = network(workers, monkeypatch)
    child = started_child(a, b)
    deliver(a, child, text="Disk is 40% full.\nDetails follow.")
    with b.active():
        task = task_registry.get_task("caller", child)
        assert task["status"] == "completed" and task["summary"] == "Disk is 40% full."
        assert task["reportPath"] and task["reportChars"] == len("Disk is 40% full.\nDetails follow.")
        assert task["worker"]["name"] == "ServerWorker"
        assert provider_agent_supervisor.get_worker("caller", child) is None
        assert task_registry.get_active_background_work("caller") == []
        assert not task_registry.has_unresolved_background_launches("caller")
        [done] = caller_events("subagent.completed")
        assert "Disk is 40% full." in str(done["payload"])
        assert len(wakes()) == 1
        flush()
        assert background_tasks.get_background_task(child, "caller")["status"] == "completed"
        assert background_tasks.get_running_task_presence(["caller"])["caller"]["has_running_tasks"] is False


@pytest.mark.parametrize("report,expected,truncated", [
    ("x" * 61000, "x" * 61000, False),
    ("x" * 65536, "x" * 65536, False),
    ("x" * 66000, "x" * 65536, True),
    ("é" * 33000, "é" * 32768, True),
    ("a" * 61000 + "\n\n" + "b" * 10000, "a" * 61000, True),
], ids=["above-task-cap", "exact-byte-cap", "above-byte-cap", "multibyte", "paragraph"])
@pytest.mark.parametrize("outcome", ["completed", "aborted"])
def test_remote_card_report_keeps_its_own_bound_and_flag(
    workers, monkeypatch, kicks, report, expected, truncated, outcome,
):
    import json
    from app.api.events import _frame
    from app.core.provider_agent import bound_report

    a, b, _ = network(workers, monkeypatch)
    child = started_child(a, b)
    with a.active():
        finish_child(child, text=report, outcome=outcome)
        body = remote_task.build_child_report(child)
        assert body["card_result"] == expected
        assert body["card_result_truncated"] is truncated
        assert (body["report"], body["truncated"]) == bound_report(report)
        asyncio.run(remote_task.on_child_settled(child))
        asyncio.run(remote_task.deliver_due())
    with b.active():
        [done] = caller_events("subagent.completed")
        live = json.loads(_frame(done).split("data: ", 1)[1])
        [replay] = caller_events("subagent.completed")
        assert json.loads(_frame(replay).split("data: ", 1)[1]) == live
        assert live["result"] == expected
        assert live["result_truncated"] is truncated
        assert live["status"] == ("completed" if outcome == "completed" else "failed")
        assert live["result_preview"] == body["report"][:1999] + "…"
        assert asyncio.run(remote_task.handle_task_report(body, a.device_id))["duplicate"]
        assert len(caller_events("subagent.completed")) == 1


def test_legacy_remote_card_report_keeps_its_truncation_flag(workers, monkeypatch, kicks):
    a, b, _ = network(workers, monkeypatch)
    child = started_child(a, b)
    with a.active():
        finish_child(child, text="x" * 61000)
        body = remote_task.build_child_report(child)
    body.pop("card_result")
    body.pop("card_result_truncated")
    with b.active():
        asyncio.run(remote_task.handle_task_report(body, a.device_id))
        [done] = caller_events("subagent.completed")
        assert done["payload"]["result"] == body["report"]
        assert done["payload"]["result_truncated"] is True


def test_a_failed_child_settles_as_an_error(workers, monkeypatch, kicks):
    a, b, _ = network(workers, monkeypatch)
    child = started_child(a, b)
    deliver(a, child, text="The provider refused the request.", outcome="aborted")
    with b.active():
        assert task_registry.get_task("caller", child)["status"] == "error"
        assert "<status>error</status>" in wakes()[0]["prompt"]


@pytest.mark.parametrize("parked", [False, True])
def test_a_child_stopped_here_keeps_its_status_and_its_report_wakes_nobody(workers, monkeypatch, kicks, parked):
    a, b, _ = network(workers, monkeypatch)
    child = started_child(a, b)
    if parked:
        with a.active():
            [turn] = all_turns(child)
            assert turns.start_turn(turn["id"])
            task_registry.start_task(child, "monitor", "shell", "background checks")
            task_registry.mark_monitor_shell_task(child, "monitor")
            assert turns.park_turn(turn["id"], ["monitor"])
            assert not remote_task.owe_if_finished(child)

    async def no_local_kill(*args, **kwargs):
        raise AssertionError("a remote child has nothing to kill on this worker")
    monkeypatch.setattr(provider_agent_supervisor, "_kill_worker_session", no_local_kill)
    monkeypatch.setattr(provider_agent_supervisor, "settle_killed_worker", no_local_kill)
    with b.active():
        record = provider_agent_supervisor.get_worker("caller", child)
        result = asyncio.run(provider_agent_supervisor.teardown_worker(
            record, reason="user_stopped_all", summary="Stopped by user (stop all workers)",
            preview="Stopped by the user."))
        assert result["outcome"] == "remote_stopped" and "detail" not in result
        assert task_registry.get_task("caller", child)["status"] == "killed"
        assert remote_tasks.get_dispatch(child)["stop_state"] == remote_tasks.STOP_SENT
    with a.active():
        # Stopped on its worker: its queued turn is aborted and it reports so.
        assert remote_tasks.get_child(child)["stop_requested_at"]
        assert asyncio.run(remote_task.sweep()) == 1
        assert remote_tasks.get_child(child)["report"]["status"] == "stopped"
    with b.active():
        assert task_registry.get_task("caller", child)["status"] == "killed"
        assert wakes() == []
        # The report is still stored and its delivery recorded.
        assert remote_tasks.get_dispatch(child)["completion_id"]


# --- restart recovery ----------------------------------------------------------------

def test_a_parent_restart_keeps_the_child_running_and_re_attaches_it(workers, monkeypatch, kicks):
    a, b, _ = network(workers, monkeypatch)
    child = started_child(a, b)
    with a.active():
        session_events.append_events(child, [
            {"type": "assistant.text_delta", "payload": {"text": "Before the restart."}}])
        catalog.publish_owned()
    converge([a, b])
    with b.active():
        flush()
        # A local worker of the same session, also running when the process died.
        task_registry.start_task("caller", "local-1", "agent", "Local job")
        flush()
        with get_db() as conn:
            conn.cursor().execute("UPDATE sessions SET parked_task_kind='agent' WHERE id='caller'")
        progress_before = len(caller_events("subagent.progress"))
        restart_parent()

        # Boot reconcile: the local row dies with the process, the remote one
        # does not, and the park it holds stays.
        startup_reconcile._clear_stale_parked_markers()
        assert database.get_session("caller")["parked_task_kind"] == "agent"
        asyncio.run(startup_reconcile._mark_stale_background_task_rows())
        assert background_tasks.get_background_task("local-1", "caller")["status"] == "killed"
        assert background_tasks.get_background_task(child, "caller")["status"] == "running"

        assert asyncio.run(remote_task.reattach_all()) == 1
        assert asyncio.run(remote_task.reattach_all()) == 0  # idempotent
        task = task_registry.get_task("caller", child)
        assert task["status"] == "running" and task["worker"]["name"] == "ServerWorker"
        assert task_registry.get_task("caller", "local-1")["status"] == "interrupted"
        assert [t["id"] for t in task_registry.get_active_background_work("caller")] == [child]
        assert provider_agent_supervisor.get_worker("caller", child).remote_device_id == a.device_id
        # The card is resumed, not restarted, and nothing is forwarded twice.
        assert len(caller_events("subagent.started")) == 1
        assert asyncio.run(get_feed_group("caller").tick()) == 0
        assert len(caller_events("subagent.progress")) == progress_before
    deliver(a, child, text="Done after the restart.")
    with b.active():
        assert task_registry.get_task("caller", child)["status"] == "completed"
        [wake] = wakes()
        assert "Done after the restart." in wake["prompt"]
        assert len(caller_events("subagent.completed")) == 1


def test_a_report_that_arrives_before_re_attach_still_settles_the_record(workers, monkeypatch, kicks):
    a, b, _ = network(workers, monkeypatch)
    child = started_child(a, b)
    with b.active():
        flush()
        restart_parent()
    deliver(a, child, text="Arrived first.")
    with b.active():
        task = task_registry.get_task("caller", child)
        assert task["status"] == "completed" and task["worker"]["name"] == "ServerWorker"
        assert len(wakes()) == 1
        assert asyncio.run(remote_task.reattach_all()) == 0


# --- quiet target ------------------------------------------------------------------

def test_a_quiet_target_is_marked_unreachable_and_cleared_when_it_answers(workers, monkeypatch, kicks):
    a, b, router = network(workers, monkeypatch)
    child = started_child(a, b)
    router.down.add(UNRAID_URL)
    with b.active():
        assert asyncio.run(remote_task.check_targets()) == 1
        since = remote_tasks.get_dispatch(child)["unreachable_since"]
        assert since
        task = task_registry.get_task("caller", child)
        assert task["unreachableSince"] == since
        # Still running: the park holds and the report is still accepted.
        assert task["status"] == "running"
        assert task_registry.get_active_background_work("caller")
        [row] = agent_messaging.peer_rows("caller")
        assert row["unreachable_since"] == since
        # A second silent check keeps the first time it went quiet.
        assert asyncio.run(remote_task.check_targets()) == 1
        assert remote_tasks.get_dispatch(child)["unreachable_since"] == since
    router.down.clear()
    with b.active():
        assert asyncio.run(remote_task.check_targets()) == 0
        dispatch = remote_tasks.get_dispatch(child)
        assert dispatch["unreachable_since"] is None and dispatch["last_contact_at"]
        assert dispatch["target_state"] == remote_tasks.RUNNING
        assert "unreachableSince" not in task_registry.get_task("caller", child)


def test_a_quiet_target_shows_no_stale_worker_state(workers, monkeypatch, kicks):
    """The mirror of a stopped worker still says "working"; while the worker is
    unreachable the record reports only that, not the stale state (#1808)."""
    a, b, router = network(workers, monkeypatch)
    child = started_child(a, b)
    monkeypatch.setattr(remote_task, "_mirrored_states", lambda ids: {i: "working" for i in ids})
    with b.active():
        assert asyncio.run(remote_task.check_targets()) == 0
        assert task_registry.get_task("caller", child)["workerState"] == "working"
    router.down.add(UNRAID_URL)
    with b.active():
        assert asyncio.run(remote_task.check_targets()) == 1
        task = task_registry.get_task("caller", child)
        assert task["unreachableSince"]
        assert "workerState" not in task
    router.down.clear()
    with b.active():
        assert asyncio.run(remote_task.check_targets()) == 0
        task = task_registry.get_task("caller", child)
        assert "unreachableSince" not in task and task["workerState"] == "working"


def test_task_status_answers_only_for_the_asking_workers_children(workers, monkeypatch, kicks):
    a, b, _ = network(workers, monkeypatch)
    child = started_child(a, b)
    with a.active():
        answer = asyncio.run(control.handle(
            remote_task.TASK_STATUS_ACTION,
            {"version": remote_task.WIRE_VERSION, "worker_session_ids": [child, "someone-else"]},
            from_device=b.device_id))
        assert answer == {"children": {child: {"state": "running"},
                                       "someone-else": {"state": remote_task.CHILD_UNKNOWN}}}
        with pytest.raises(PermissionError):
            remote_task.answer_task_status(
                {"version": remote_task.WIRE_VERSION, "worker_session_ids": [child]},
                from_device="not-a-member")
        with pytest.raises(ValueError):
            remote_task.answer_task_status(
                {"version": remote_task.WIRE_VERSION, "worker_session_ids": []},
                from_device=b.device_id)


def test_an_older_target_that_refuses_task_status_counts_as_reachable(workers, monkeypatch, kicks):
    a, b, _ = network(workers, monkeypatch)
    child = started_child(a, b)
    monkeypatch.setattr(control, "known_action", lambda action: action != remote_task.TASK_STATUS_ACTION)
    monkeypatch.delitem(control._LAZY_HANDLERS, remote_task.TASK_STATUS_ACTION)
    monkeypatch.setattr(remote_task, "_tracking_started", None)
    now = datetime.now().astimezone()
    with b.active():
        assert asyncio.run(remote_task.check_targets(now=now)) == 0
        assert asyncio.run(remote_task.check_targets(
            now=now + timedelta(seconds=remote_task.OFFLINE_NOTICE_SECONDS + 1))) == 0
        dispatch = remote_tasks.get_dispatch(child)
        assert dispatch["unreachable_since"] is None
        assert dispatch["unconfirmed_start_at"] is None
        assert dispatch["offline_notice_at"] is None
        assert task_registry.get_task("caller", child)["status"] == "running"
        assert wakes() == []
    deliver(a, child)
    with b.active():
        assert task_registry.get_task("caller", child)["status"] == "completed"
        assert asyncio.run(remote_task.check_targets(
            now=now + timedelta(seconds=remote_task.OFFLINE_NOTICE_SECONDS + 2))) == 0
        assert len(wakes()) == 1


# --- a start that may have applied (timeout, dropped answer, any 5xx) ---------------------

START_PATH = "/api/v1/network/peer/control/task-start"


async def previous_release_task_status(body, from_device):
    """task-status as the release before ``unconfirmed_ids``: no start fence."""
    from app.db.async_database import run_sync

    return await run_sync(remote_task.answer_task_status, body, from_device)


def answer_start_with_502(router, monkeypatch, *, after_start):
    """ServerWorker's task-start answers HTTP 502 (a proxy in front of it),
    after its handler started the child or without reaching it. Returns the
    start bodies the parent sent."""
    served = router.served[UNRAID_URL]
    real_handler = served.handler

    def handler(request):
        if str(request.url).split("?")[0].endswith(START_PATH):
            if after_start:
                assert real_handler(request).status_code == 200
            return httpx.Response(502, json={"detail": "Bad gateway"})
        return real_handler(request)
    monkeypatch.setattr(served, "handler", handler)
    sent = []
    real_call = control.call

    async def call(device_id, action, body, **kwargs):
        if action == remote_task.TASK_START_ACTION:
            sent.append(copy.deepcopy(body))
        return await real_call(device_id, action, body, **kwargs)
    monkeypatch.setattr(control, "call", call)
    return sent


def assert_unconfirmed_receipt(result):
    assert result["ok"] is True, result
    note = result["note"]
    assert "did not confirm the subagent" in note and "unconfirmed" in note
    assert remote_task.NOT_DISPATCHED not in note


def test_a_5xx_after_the_child_started_keeps_the_record_and_takes_its_report(workers, monkeypatch, kicks):
    a, b, router = network(workers, monkeypatch)
    sent = answer_start_with_502(router, monkeypatch, after_start=True)
    with b.active():
        result = dispatch(a, b)
    assert_unconfirmed_receipt(result)
    child = result["worker_session_id"]
    assert len(sent) == 1
    with b.active():
        row = remote_tasks.get_dispatch(child)
        assert row is not None and row["unconfirmed_start_at"]
        assert task_registry.get_task("caller", child)["status"] == "running"
        # The poll asks by id: the child exists, so the start is confirmed.
        assert asyncio.run(remote_task.check_targets()) == 0
        row = remote_tasks.get_dispatch(child)
        assert row["unconfirmed_start_at"] is None and row["target_state"] == remote_tasks.RUNNING
        assert wakes() == []
    deliver(a, child, text="Disk is 40% full.")
    with b.active():
        task = task_registry.get_task("caller", child)
        assert task["status"] == "completed" and task["summary"] == "Disk is 40% full."
        assert len(wakes()) == 1
        assert asyncio.run(remote_task.check_targets()) == 0
        assert len(wakes()) == 1
    with a.active():
        assert remote_tasks.get_child(child)["parent_device_id"] == b.device_id
        assert [t for t in all_turns(child) if t["source"] == "provider_agent"]


def test_a_5xx_where_the_child_never_started_ends_once_and_cannot_start_later(workers, monkeypatch, kicks):
    a, b, router = network(workers, monkeypatch)
    sent = answer_start_with_502(router, monkeypatch, after_start=False)
    with b.active():
        result = dispatch(a, b)
    assert_unconfirmed_receipt(result)
    child = result["worker_session_id"]
    with b.active():
        assert remote_tasks.get_dispatch(child)["unconfirmed_start_at"]
        assert asyncio.run(remote_task.check_targets()) == 0
        row = remote_tasks.get_dispatch(child)
        assert row["completion_id"] == remote_tasks.NEVER_STARTED_COMPLETION
        task = task_registry.get_task("caller", child)
        assert task["status"] == "error" and task["reason"] == remote_task.NEVER_STARTED_REASON
        assert provider_agent_supervisor.get_worker("caller", child) is None
        [wake] = wakes()
        assert "never started this subagent" in wake["prompt"]
    with a.active():
        assert remote_tasks.get_child(child) is None
        assert database.get_session(child) is None
    # The original start, arriving late (a slow proxy), is refused: no
    # duplicate child behind the caller's back.
    monkeypatch.setattr(router.served[UNRAID_URL], "handler", ServedBy(a, UNRAID_URL).handler)
    with b.active():
        with pytest.raises(control.ControlRefused, match="never started here"):
            asyncio.run(control.call(a.device_id, remote_task.TASK_START_ACTION, sent[0]))
    with a.active():
        assert remote_tasks.get_child(child) is None
    with b.active():
        assert asyncio.run(remote_task.check_targets()) == 0
        restart_parent()
        assert asyncio.run(remote_task.reattach_all()) == 0
        assert asyncio.run(remote_task.check_targets()) == 0
        assert len(wakes()) == 1


def test_a_timeout_before_the_child_started_ends_even_across_a_parent_restart(workers, monkeypatch, kicks):
    a, b, router = network(workers, monkeypatch)

    async def call(device_id, action, body, **kwargs):
        if action == remote_task.TASK_START_ACTION:
            raise control.MaybeApplied("ServerWorker did not answer in time. It may still have been applied.")
        return await real_call(device_id, action, body, **kwargs)
    real_call = control.call
    monkeypatch.setattr(control, "call", call)
    with b.active():
        result = dispatch(a, b)
    assert_unconfirmed_receipt(result)
    child = result["worker_session_id"]
    with b.active():
        flush()
        restart_parent()
        # Back as running after the restart, and still resolved by the poll.
        assert asyncio.run(remote_task.reattach_all()) == 1
        assert task_registry.get_task("caller", child)["status"] == "running"
        assert asyncio.run(remote_task.check_targets()) == 0
        assert remote_tasks.get_dispatch(child)["completion_id"] == remote_tasks.NEVER_STARTED_COMPLETION
        assert task_registry.get_task("caller", child)["status"] == "error"
        assert len(wakes()) == 1
        restart_parent()
        assert asyncio.run(remote_task.reattach_all()) == 0
        assert asyncio.run(remote_task.check_targets()) == 0
        assert len(wakes()) == 1


@pytest.mark.parametrize("peer", ["previous-release", "no-task-status", "unreachable"])
def test_an_unconfirmed_start_without_a_final_answer_ends_with_one_notice(workers, monkeypatch, kicks, peer):
    a, b, router = network(workers, monkeypatch)
    answer_start_with_502(router, monkeypatch, after_start=False)
    if peer == "previous-release":
        monkeypatch.setitem(control._LAZY_HANDLERS, remote_task.TASK_STATUS_ACTION,
                            lambda: previous_release_task_status)
    elif peer == "no-task-status":
        monkeypatch.setattr(control, "known_action", lambda action: action != remote_task.TASK_STATUS_ACTION)
        monkeypatch.delitem(control._LAZY_HANDLERS, remote_task.TASK_STATUS_ACTION)
    monkeypatch.setattr(remote_task, "_tracking_started", None)
    with b.active():
        result = dispatch(a, b)
    assert_unconfirmed_receipt(result)
    child = result["worker_session_id"]
    if peer == "unreachable":
        router.down.add(UNRAID_URL)
    quiet = 1 if peer == "unreachable" else 0
    now = datetime.now().astimezone()
    late = now + timedelta(seconds=remote_task.OFFLINE_NOTICE_SECONDS + 5)
    with b.active():
        # Within the grace: still waiting, no error, no wake.
        assert asyncio.run(remote_task.check_targets(now=now)) == quiet
        assert task_registry.get_task("caller", child)["status"] == "running"
        assert wakes() == []
        assert asyncio.run(remote_task.check_targets(now=late)) == quiet
        task = task_registry.get_task("caller", child)
        assert task["status"] == "error"
        expected = remote_task.OFFLINE_REASON if peer == "unreachable" else remote_task.UNCONFIRMED_START_REASON
        assert task["reason"] == expected
        [wake] = wakes()
        if peer != "unreachable":
            assert "reachable but still knows no subagent" in wake["prompt"]
            assert "Swarm" not in wake["prompt"]
        # Later passes say nothing more.
        assert asyncio.run(remote_task.check_targets(now=late + timedelta(seconds=60))) == quiet
        assert asyncio.run(remote_task.check_targets(now=late + timedelta(seconds=120))) == quiet
        assert len(wakes()) == 1
        # A parent restart does not bring it back as running.
        flush()
        restart_parent()
        assert asyncio.run(remote_task.reattach_all()) == 0
        assert task_registry.get_task("caller", child)["status"] == "error"
        asyncio.run(remote_task.check_targets(now=late + timedelta(seconds=180)))
        assert len(wakes()) == 1


def test_a_status_ask_during_a_start_in_flight_is_not_final(workers, monkeypatch, kicks):
    a, b, _ = network(workers, monkeypatch)
    body = {"version": remote_task.WIRE_VERSION, "worker_session_ids": ["in-flight"],
            "unconfirmed_ids": ["in-flight"]}

    async def ask_while_starting():
        async with remote_task._start_lock("in-flight"):
            return await control.handle(remote_task.TASK_STATUS_ACTION, body, from_device=b.device_id)
    with a.active():
        answer = asyncio.run(ask_while_starting())
        assert answer == {"children": {"in-flight": {"state": remote_task.CHILD_UNKNOWN}}}
        assert not remote_tasks.is_fenced_never_started("in-flight")
        answer = asyncio.run(control.handle(remote_task.TASK_STATUS_ACTION, body, from_device=b.device_id))
        assert answer == {"children": {"in-flight": {"state": remote_task.CHILD_UNKNOWN, "never_started": True}}}
        assert remote_tasks.is_fenced_never_started("in-flight")


class _Crash(Exception):
    """The parent process dies here (the test restarts it next)."""


def _crash(*args, **kwargs):
    raise _Crash()


@pytest.mark.parametrize("crash", ["before_wake", "after_wake"])
def test_a_restart_between_the_never_started_close_and_its_wake_still_wakes_once(
        workers, monkeypatch, kicks, crash):
    a, b, router = network(workers, monkeypatch)
    answer_start_with_502(router, monkeypatch, after_start=False)
    with b.active():
        result = dispatch(a, b)
    child = result["worker_session_id"]
    # The close is durable; the process dies before the wake, or after it
    # but before the close was marked finished (during the branch release).
    owner, name = ((turn_scheduler, "on_remote_task_terminal") if crash == "before_wake"
                   else (remote_tasks, "finish_never_started"))
    real = getattr(owner, name)
    monkeypatch.setattr(owner, name, _crash)
    with b.active():
        asyncio.run(remote_task.check_targets())
        assert remote_tasks.get_dispatch(child)["completion_id"] == remote_tasks.NEVER_STARTED_COMPLETION
        assert len(wakes()) == (0 if crash == "before_wake" else 1)
        flush()
        restart_parent()
        monkeypatch.setattr(owner, name, real)
        assert asyncio.run(remote_task.reattach_all()) == 0
        asyncio.run(remote_task.check_targets())
        [wake] = wakes()
        assert "never started this subagent" in wake["prompt"]
        task = task_registry.get_task("caller", child)
        assert task["status"] == "error" and task["reason"] == remote_task.NEVER_STARTED_REASON
        assert remote_tasks.get_dispatch(child)["delivered_at"]
        assert remote_tasks.unfinished_never_started() == []
        # Once finished, later passes and restarts say nothing more.
        flush()
        restart_parent()
        assert asyncio.run(remote_task.reattach_all()) == 0
        asyncio.run(remote_task.check_targets())
        assert len(wakes()) == 1


def boot_parent():
    """A parent restart through the boot reconcile steps that touch Task rows."""
    restart_parent()
    asyncio.run(startup_reconcile._mark_stale_background_task_rows())
    return asyncio.run(startup_reconcile._settle_never_started_remote_rows())


def handoff_blocked(session_id):
    from app.network import handoff

    with get_db() as conn:
        return handoff._has_live_tasks(conn.cursor(), session_id)


def test_a_never_started_close_whose_snapshot_was_lost_is_ended_at_boot(workers, monkeypatch, kicks):
    a, b, router = network(workers, monkeypatch)
    answer_start_with_502(router, monkeypatch, after_start=False)
    with b.active():
        result = dispatch(a, b)
    child = result["worker_session_id"]
    with b.active():
        flush()
        assert background_tasks.get_background_task(child, "caller")["status"] == "running"
        # The close is delivered, then the parent dies before the queued
        # terminal snapshot is written.
        real_enqueue = task_persistence.enqueue_task_snapshot
        monkeypatch.setattr(task_persistence, "enqueue_task_snapshot", lambda *args, **kwargs: None)
        asyncio.run(remote_task.check_targets())
        assert remote_tasks.get_dispatch(child)["delivered_at"]
        assert len(wakes()) == 1
        assert background_tasks.get_background_task(child, "caller")["status"] == "running"
        monkeypatch.setattr(task_persistence, "enqueue_task_snapshot", real_enqueue)
        repaired = boot_parent()
        assert handoff_blocked("caller") is False
        row = background_tasks.get_background_task(child, "caller")
        assert (row["status"], row["reason"]) == ("error", remote_task.NEVER_STARTED_REASON)
        assert row["terminal_notified"] and repaired == 1
        assert asyncio.run(remote_task.reattach_all()) == 0
        asyncio.run(task_registry.ensure_hydrated("caller"))
        assert task_registry.get_task("caller", child)["status"] == "error"
        assert not handoff_blocked("caller")
        asyncio.run(remote_task.check_targets())
        assert len(wakes()) == 1
        # The next boot finds nothing left to repair.
        assert boot_parent() == 0
        asyncio.run(remote_task.check_targets())
        assert background_tasks.get_background_task(child, "caller")["status"] == "error"
        assert len(wakes()) == 1


def seed_closed_dispatch(child, *, delivered=True, root="root-chat", owner="caller"):
    remote_tasks.record_dispatch(worker_session_id=child, target_device_id="device-target",
                                 owner_session_id=owner, root_session_id=root, tool_use_id=None,
                                 mode="none", label="Check", agent="general", unconfirmed=True)
    assert remote_tasks.close_never_started(child) is not None
    if delivered:
        remote_tasks.finish_never_started(child)


def seed_task_row(child, session_id, status, reason=None, remote="device-target"):
    background_tasks.upsert_background_task({
        "task_id": child, "session_id": session_id, "kind": "agent", "status": status,
        "reason": reason, "remote_device_id": remote, "title": "Check"})


def test_the_boot_repair_ends_only_delivered_never_started_rows(workers, monkeypatch, kicks):
    a, b, _ = network(workers, monkeypatch)
    with b.active():
        # Only the caller's row is stale; the root's already ended.
        seed_closed_dispatch("child-caller-stale")
        seed_task_row("child-caller-stale", "root-chat", "error", remote_task.NEVER_STARTED_REASON)
        seed_task_row("child-caller-stale", "caller", "running")
        # Already terminal with another outcome: kept.
        seed_closed_dispatch("child-already-ended")
        seed_task_row("child-already-ended", "caller", "killed", "user_stop")
        # Closed but not delivered yet: the tracking replay's to finish.
        seed_closed_dispatch("child-undelivered", delivered=False)
        seed_task_row("child-undelivered", "caller", "running")
        # Really running on the other worker: no never-started dispatch.
        remote_tasks.record_dispatch(worker_session_id="child-live", target_device_id="device-target",
                                     owner_session_id="caller", root_session_id="caller", tool_use_id=None,
                                     mode="none", label="Check", agent="general")
        seed_task_row("child-live", "other-chat", "running")
        assert boot_parent() == 1

        def outcome(child, session_id):
            row = background_tasks.get_background_task(child, session_id)
            return row["status"], row["reason"]
        assert outcome("child-caller-stale", "caller") == ("error", remote_task.NEVER_STARTED_REASON)
        assert outcome("child-caller-stale", "root-chat") == ("error", remote_task.NEVER_STARTED_REASON)
        assert outcome("child-already-ended", "caller") == ("killed", "user_stop")
        assert outcome("child-undelivered", "caller") == ("running", None)
        assert remote_tasks.get_dispatch("child-undelivered")["delivered_at"] is None
        assert outcome("child-live", "other-chat") == ("running", None)
        assert handoff_blocked("other-chat")
        assert boot_parent() == 0


def test_a_parent_restart_while_the_start_is_in_flight_resolves_it_by_id(workers, monkeypatch, kicks):
    a, b, _ = network(workers, monkeypatch)
    real_call = control.call

    async def call(device_id, action, body, **kwargs):
        if action == remote_task.TASK_START_ACTION:
            _crash()  # a proxy holds the start; the parent dies before it times out
        return await real_call(device_id, action, body, **kwargs)
    monkeypatch.setattr(control, "call", call)
    with b.active():
        with pytest.raises(_Crash):
            dispatch(a, b)
        [row] = remote_tasks.tracked_dispatches()
        child = row["worker_session_id"]
        assert row["unconfirmed_start_at"] and child not in remote_task._starting
        restart_parent()
        monkeypatch.setattr(control, "call", real_call)
        asyncio.run(remote_task.reattach_all())
        asyncio.run(remote_task.check_targets())
        assert remote_tasks.get_dispatch(child)["completion_id"] == remote_tasks.NEVER_STARTED_COMPLETION
        [wake] = wakes()
        assert "never started this subagent" in wake["prompt"]
        assert task_registry.get_task("caller", child)["status"] == "error"
        asyncio.run(remote_task.check_targets())
        assert len(wakes()) == 1
    with a.active():
        assert remote_tasks.get_child(child) is None
        assert remote_tasks.is_fenced_never_started(child)


def test_a_poll_while_the_start_is_in_flight_leaves_that_start_alone(workers, monkeypatch, kicks):
    a, b, _ = network(workers, monkeypatch)
    real_call = control.call
    polled = []

    async def call(device_id, action, body, **kwargs):
        if action == remote_task.TASK_START_ACTION:
            # The tracking pass runs while the start is still on its way.
            polled.append(await remote_task.check_targets())
        return await real_call(device_id, action, body, **kwargs)
    monkeypatch.setattr(control, "call", call)
    with b.active():
        result = dispatch(a, b)
    assert result["ok"] is True and "did not confirm" not in result["note"], result
    child = result["worker_session_id"]
    assert polled == [0]
    with b.active():
        row = remote_tasks.get_dispatch(child)
        assert row["completion_id"] is None and row["unconfirmed_start_at"] is None
        assert row["target_state"] == remote_tasks.RUNNING
        assert wakes() == []
    with a.active():
        assert remote_tasks.get_child(child) is not None
        assert not remote_tasks.is_fenced_never_started(child)


# --- a local-only session is unaffected ---------------------------------------------------

def test_a_local_task_keeps_its_shape_and_nothing_is_checked(workers, monkeypatch, kicks):
    a, b, router = network(workers, monkeypatch)
    with b.active():
        task_registry.start_task("caller", "local-1", "agent", "Local job", tool_use_id="local-1")
        wire = task_registry.get_task("caller", "local-1")
        assert not {"worker", "workerState", "unreachableSince"} & set(wire)
        assert task_registry.update_remote_status("caller", "local-1", unreachable_since="x") is False
        assert "unreachableSince" not in task_registry.get_task("caller", "local-1")
        before = list(router.requests(UNRAID_URL))
        assert asyncio.run(remote_task.check_targets()) == 0
        assert asyncio.run(remote_task.reattach_all()) == 0
        assert router.requests(UNRAID_URL) == before
        # A running local row is still not brought back after a restart.
        flush()
        restart_parent()
        assert asyncio.run(task_registry.ensure_hydrated("caller")) == 0
        assert task_registry.get_task("caller", "local-1") is None


# --- remote Swarm: real dispatcher, signed control and report producer -----------

def swarm_network(workers: Any, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any, Any]:
    a, b, router = network(workers, monkeypatch)
    for worker in (a, b):
        with worker.active():
            from app.db import mobile_tool_identity
            mobile_tool_identity.init_schema()
            # #553: these report/routing fixtures have no coding project. Use
            # an observation-only helper instead of relying on the legacy shell.
            database.create_profile("helper", "Helper", None, {
                "model": "sonnet", "tool_selection_mode": "custom", "allowed_tools": ["Read"],
            })
            from app.network import engine
            engine.publish_presence(capabilities={"remote_task": 1})
    converge([a, b])
    return a, b, router


async def start_swarm(monkeypatch, *, dependent=True, extra_tasks=()):
    published = asyncio.Queue()
    persist = swarm.persist

    async def publish(snapshot):
        await persist(snapshot)
        published.put_nowait(copy.deepcopy(snapshot))

    monkeypatch.setattr(swarm, "persist", publish)
    ctx = ToolCtx(extra={"task_dispatch": task_dispatch.make_fluid_dispatcher("caller")})
    outcome = await swarm.make_handler(lambda: "caller")({"action": "start", "max_parallel": 1,
        "tasks": [
            {"id": "first", "agent": "helper", "worker": "ServerWorker", "prompt": "Check the disk."},
            {"id": "second", "agent": "helper", "worker": "ServerWorker", "prompt": "Review findings.",
             "depends_on": ["first"] if dependent else []},
        ] + list(extra_tasks)}, ctx)
    assert not outcome.is_error, outcome.text
    key = outcome.background_task.task_id
    return swarm.coordinators["caller"], key, published


async def admitted(published, index):
    async def next_receipt():
        while True:
            snapshot = await published.get()
            row = snapshot["tasks"][index]
            if row["task_id"] or snapshot["status"] in swarm.TERMINAL_STATUSES:
                assert row["task_id"], str(snapshot)
                return snapshot
    return await asyncio.wait_for(next_receipt(), 5)


async def provider_turn(worker, child):
    """Admission publishes an id before task-start commits the target's turn."""
    async def visible():
        while True:
            # Worker.active also swaps process globals: never hold it across
            # an await while the dispatcher is still running as the parent.
            with worker.active():
                rows = [t for t in all_turns(child) if t["source"] == "provider_agent"]
            if rows:
                [turn] = rows  # Duplicate turns are still a failure.
                return turn
            await asyncio.sleep(0.001)
    return await asyncio.wait_for(visible(), 5)


def run_as(worker, make_coro):
    """Run ``make_coro()`` to the end as ``worker``, on its own loop and thread.

    ``Worker.active()`` swaps process-wide globals (device identity, network
    context, DATA_DIR); only the database follows the task's context. Held
    across an ``await`` on the parent's loop, it let the parent's Swarm
    coordinator, woken by the very report being delivered, resume as the
    target and dispatch its next item to itself. The parent's loop is blocked
    until the target is done, as if the two workers were separate processes.
    """
    def target():
        with worker.active():
            return asyncio.run(make_coro())

    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        return pool.submit(target).result()


async def report_from_target(a, child, **kwargs):
    await provider_turn(a, child)
    with a.active():
        finish_child(child, **kwargs)
        assert remote_task.owe_if_finished(child)
        body = remote_tasks.get_child(child)["report"]
    assert run_as(a, remote_task.deliver_due) == 1
    return body


def test_target_side_delivery_never_lends_its_globals_to_the_parent_loop(workers, monkeypatch, kicks):
    """Regression: a parent task must never run while the target's globals are active."""
    from app.network import identity

    a, b, _ = network(workers, monkeypatch)
    child = started_child(a, b)
    seen = set()

    async def scenario():
        with b.active():
            stop = asyncio.Event()

            async def parent_task():  # stands in for the parent's Swarm coordinator
                while not stop.is_set():
                    seen.add(identity._cached.device_id)
                    await asyncio.sleep(0)

            watcher = asyncio.create_task(parent_task())
            await asyncio.sleep(0)
            body = await report_from_target(a, child, text="Delivered from the target.")
            stop.set()
            await watcher
            return body

    assert asyncio.run(scenario())["report"] == "Delivered from the target."
    assert seen == {b.device_id}
    with b.active():
        assert task_registry.get_task("caller", child)["status"] == "completed"


def test_provider_turn_waits_for_target_commit_after_admission(workers, monkeypatch):
    from app.db import turns
    worker = workers("target")
    with worker.active():
        database.create_session(session_id="child", profile_id="default", project_id=None,
                                title="Child", is_active=True)
    read_turns = all_turns

    async def scenario():
        observed_empty = asyncio.Event()

        def observe(child):
            rows = read_turns(child)
            if not rows:
                observed_empty.set()
            return rows

        monkeypatch.setattr(f"{__name__}.all_turns", observe)

        async def enqueue_after_read():
            await observed_empty.wait()
            with worker.active():
                return turns.enqueue_turn("child", "provider_agent", prompt="Dependency report.")

        producer = asyncio.create_task(enqueue_after_read())
        turn = await provider_turn(worker, "child")
        assert turn["id"] == (await producer)["id"]
        assert turn["prompt"] == "Dependency report."

    asyncio.run(scenario())


@pytest.mark.parametrize("ending", ["immediate", "monitor", "monitor_probe_race"])
def test_remote_swarm_reports_only_the_final_turn(workers, monkeypatch, kicks, ending):
    """A Monitor park is not a report, even if its wake finishes during a probe."""
    a, b, router = swarm_network(workers, monkeypatch)
    final = "Finished the checks after collecting the background result."

    async def scenario():
        with b.active():
            coordinator, key, published = await start_swarm(monkeypatch)
            snapshot = await admitted(published, 0)
            child = snapshot["tasks"][0]["worker_session_id"]
            initial = await provider_turn(a, child)
            if ending == "immediate":
                body = await report_from_target(a, child, text=final)
            else:
                with a.active():
                    assert turns.start_turn(initial["id"])
                    session_events.append_events(child, [{
                        "type": "assistant.text_delta", "turn_id": initial["id"],
                        "payload": {"text": "Parked; I will collect the result when woken."},
                    }])
                    task_registry.start_task(child, "monitor", "shell", "background checks")
                    task_registry.mark_monitor_shell_task(child, "monitor")
                    assert turns.park_turn(initial["id"], ["monitor"])
                    assert not remote_task.owe_if_finished(child)
                    assert remote_tasks.get_child(child)["state"] == remote_tasks.RUNNING
                assert run_as(a, remote_task.deliver_due) == 0
                assert coordinator.swarms[key]["tasks"][0]["status"] == "running"
                assert coordinator.swarms[key]["tasks"][1]["status"] == "queued"
                assert sum(path.endswith("/task-start") for _, path in router.requests(UNRAID_URL)) == 1

                async def wake_and_finish():
                    task_registry.complete_task(child, "monitor", "completed")
                    # Terminal shell status is not yet a published wake.
                    assert not remote_task.owe_if_finished(child)
                    await turn_scheduler.on_task_terminal(child, {
                        "task_id": "monitor", "kind": "shell", "status": "completed",
                        "summary": "Background checks passed.",
                    })
                    [wake] = turns.get_queued_turns(child)
                    # The SQLite network shim timestamps have second resolution;
                    # keep the real wake newer than its park, not UUID-ordered.
                    with get_db() as conn:
                        conn.cursor().execute("UPDATE turns SET created_at=%s WHERE id=%s", (
                            (datetime.fromisoformat(initial["created_at"]) + timedelta(seconds=1)).isoformat(),
                            wake["id"],
                        ))
                    assert not remote_task.owe_if_finished(child)
                    assert turns.start_turn(wake["id"])
                    assert not remote_task.owe_if_finished(child)
                    session_events.append_events(child, [{
                        "type": "assistant.text_delta", "turn_id": wake["id"],
                        "payload": {"text": final},
                    }])
                    assert turns.settle_turn(wake["id"], "completed")

                if ending == "monitor_probe_race":
                    # The sweep and Monitor watcher run independently. Pause the
                    # sweep at its background-work probe while the wake runs to
                    # completion; do not mock either the wake or report builder.
                    probe = provider_agent._active_worker_background_work
                    raced = False

                    def finish_during_probe(sid):
                        nonlocal raced
                        if sid == child and not raced:
                            raced = True
                            asyncio.run(wake_and_finish())
                        return probe(sid)

                    with monkeypatch.context() as patch:
                        patch.setattr(provider_agent, "_active_worker_background_work", finish_during_probe)
                        assert run_as(a, lambda: asyncio.to_thread(remote_task.owe_if_finished, child))
                    assert raced
                else:
                    run_as(a, wake_and_finish)
                    with a.active():
                        assert remote_task.owe_if_finished(child)
                with a.active():
                    body = remote_tasks.get_child(child)["report"]
                assert run_as(a, remote_task.deliver_due) == 1
            assert body["status"] == "completed" and body["report"] == final
            snapshot = await admitted(published, 1)
            assert snapshot["tasks"][0]["status"] == "completed"
            assert snapshot["tasks"][0]["result"] == final
            second = snapshot["tasks"][1]["worker_session_id"]
            await report_from_target(a, second, text="Reviewed the final checks.")
            await asyncio.wait_for(coordinator.jobs[key], 5)

    asyncio.run(scenario())


@pytest.mark.parametrize("dependent", [False, True])
def test_remote_swarm_holds_slot_routes_messages_and_uses_actual_report(workers, monkeypatch, kicks, dependent):
    a, b, router = swarm_network(workers, monkeypatch)
    local_resume = AsyncMock(side_effect=AssertionError("remote child must never resume locally"))
    monkeypatch.setattr(agent_messaging, "resume_unavailable", local_resume)

    async def scenario():
        with b.active():
            coordinator, key, published = await start_swarm(monkeypatch, dependent=dependent)
            first_snapshot = await admitted(published, 0)
            first, second = first_snapshot["tasks"]
            child = first["worker_session_id"]
            assert first["status"] == "running" and second["status"] == "queued"
            assert second["worker_session_id"] is None
            assert not coordinator.jobs[key].done() and wakes() == []
            assert sum(path.endswith("/task-start") for _, path in router.requests(UNRAID_URL)) == 1
            peers = await agent_messaging.make_roster(lambda: "caller")({"running_only": True}, None)
            [peer] = [row for row in peers if row["worker_session_id"] == child]
            assert peer["name"] == "first" and peer["worker"] == "ServerWorker" and peer["status"] == "running"
            for address in ("first", child):
                message = await agent_messaging.make_message(lambda: "caller")(
                    {"to": address, "message": "Also check the logs."}, None)
                assert not message.is_error, message.text
            assert ("POST", "/api/v1/network/peer/control/task-message") in router.requests(UNRAID_URL)
            with a.active():
                assert any("Also check the logs." in t["prompt"] for t in all_turns(child)
                           if t["source"] == "agent_message")
                # Model messages consumed by the mocked child's live turn, not
                # separate blank runs that could become its latest report turn.
                from app.db import turns
                for turn in all_turns(child):
                    if turn["source"] == "agent_message":
                        assert turns.absorb_queued_turn(turn["id"])
                assert all(t["stop_reason"] == "steered" for t in all_turns(child)
                           if t["source"] == "agent_message")
            body = await report_from_target(a, child, text="Actual disk findings, not a launch receipt.")
            assert body["report"] == "Actual disk findings, not a launch receipt."
            assert wakes() == []  # child's report belongs to the aggregate
            snapshot = await admitted(published, 1)
            assert snapshot["tasks"][0]["result"] == body["report"]
            second_child = snapshot["tasks"][1]["worker_session_id"]
            assert snapshot["tasks"][1]["status"] == "running"
            turn = await provider_turn(a, second_child)
            with a.active():
                prompt = remote_task.report_owed(second_child)
                assert prompt["owner_session_id"] == "caller"
                assert (body["report"] in turn["prompt"]) is dependent
            assert (await remote_task.handle_task_report(body, a.device_id))["duplicate"]
            assert wakes() == []
            second_body = await report_from_target(a, second_child, text="Actual review report.")
            assert second_body["report"] == "Actual review report."
            await asyncio.wait_for(coordinator.jobs[key], 5)
            snapshot = coordinator.snapshot(key)
            assert snapshot["status"] == "completed"
            assert [t["result"] for t in snapshot["tasks"]] == [body["report"], second_body["report"]]
            [wake] = wakes()
            assert key in wake["payload"]["task_ids"]
            assert "Actual disk findings" in wake["prompt"] and "Actual review report" in wake["prompt"]
            assert (await remote_task.handle_task_report(second_body, a.device_id))["duplicate"]
            assert len(wakes()) == 1
            local_resume.assert_not_awaited()
            await task_persistence.flush()

    asyncio.run(scenario())


@pytest.mark.parametrize("ending", ["failed", "cancelled"])
def test_remote_swarm_failure_and_cancel_block_successor_and_wake_once(workers, monkeypatch, kicks, ending):
    a, b, router = swarm_network(workers, monkeypatch)
    local_kill = AsyncMock(side_effect=AssertionError("remote child must never be killed locally"))
    monkeypatch.setattr(provider_agent_supervisor, "_kill_worker_session", local_kill)

    async def scenario():
        with b.active():
            coordinator, key, published = await start_swarm(monkeypatch)
            snapshot = await admitted(published, 0)
            child = snapshot["tasks"][0]["worker_session_id"]
            if ending == "failed":
                body = await report_from_target(a, child, text="Provider refused the request.", outcome="aborted")
            else:
                await coordinator.cancel(key)
                assert ("POST", "/api/v1/network/peer/control/task-stop") in router.requests(UNRAID_URL)
                with a.active():
                    assert remote_tasks.get_child(child)["stop_requested_at"]
                    assert remote_task.owe_if_finished(child)
                    body = remote_tasks.get_child(child)["report"]
                    assert body["status"] == "stopped"
                assert run_as(a, remote_task.deliver_due) == 1
            await asyncio.wait_for(coordinator.jobs[key], 5)
            snapshot = coordinator.snapshot(key)
            assert snapshot["status"] == ending
            assert snapshot["tasks"][0]["status"] == ending
            assert snapshot["tasks"][1]["status"] == ("blocked" if ending == "failed" else "cancelled")
            assert snapshot["tasks"][1]["worker_session_id"] is None
            assert sum(path.endswith("/task-start") for _, path in router.requests(UNRAID_URL)) == 1
            assert (await remote_task.handle_task_report(body, a.device_id))["duplicate"]
            assert len(wakes()) == 1
            local_kill.assert_not_awaited()
            await task_persistence.flush()

    asyncio.run(scenario())


@pytest.mark.parametrize("answer_kind", ["fast_report", "invalid", "timeout", "refused", "unreachable"])
def test_remote_swarm_start_races_keep_report_and_routing_ownership(workers, monkeypatch, kicks, answer_kind):
    a, b, _ = swarm_network(workers, monkeypatch)
    real_call = control.call
    starts, early_reports = [], []

    async def call(device_id, action, body, **kwargs):
        if action != remote_task.TASK_START_ACTION or starts:
            return await real_call(device_id, action, body, **kwargs)
        starts.append(body)
        if answer_kind == "refused":
            raise control.ControlRefused("Nothing was started")
        if answer_kind == "unreachable":
            raise control.RunnerUnreachable("Could not connect")
        answer = await real_call(device_id, action, body, **kwargs)
        if answer_kind == "fast_report":
            early_reports.append(await report_from_target(a, body["worker_session_id"], text="Finished before receipt."))
        elif answer_kind == "invalid":
            return {}
        elif answer_kind == "timeout":
            raise control.MaybeApplied("ServerWorker did not answer in time. It may still have been applied.")
        return answer

    monkeypatch.setattr(control, "call", call)

    async def scenario():
        with b.active():
            coordinator, key, published = await start_swarm(monkeypatch)
            if answer_kind in {"refused", "unreachable"}:
                await asyncio.wait_for(coordinator.jobs[key], 5)
                snapshot = coordinator.snapshot(key)
                assert snapshot["status"] == "failed"
                assert [t["status"] for t in snapshot["tasks"]] == ["failed", "blocked"]
                assert snapshot["tasks"][0]["worker_session_id"] is None
                assert not swarm.workers
                assert remote_tasks.get_dispatch(starts[0]["worker_session_id"]) is None
            else:
                if answer_kind != "fast_report":
                    snapshot = await admitted(published, 0)
                    assert snapshot["tasks"][0]["status"] == "running"
                    assert snapshot["tasks"][1]["status"] == "queued"
                    child = snapshot["tasks"][0]["worker_session_id"]
                    assert swarm.peer_rows("caller")[0]["worker"] == "ServerWorker"
                    assert task_registry.get_task("caller", child)["status"] == "running"
                    early_reports.append(await report_from_target(a, child, text="Report after uncertain start."))
                snapshot = await admitted(published, 1)
                assert snapshot["tasks"][0]["result"] == early_reports[0]["report"]
                assert wakes() == []
                child = snapshot["tasks"][1]["worker_session_id"]
                turn = await provider_turn(a, child)
                assert early_reports[0]["report"] in turn["prompt"]
                await report_from_target(a, child, text="Successor finished.")
                await asyncio.wait_for(coordinator.jobs[key], 5)
                assert coordinator.snapshot(key)["status"] == "completed"
                assert (await remote_task.handle_task_report(early_reports[0], a.device_id))["duplicate"]
            assert len(wakes()) == 1
            await task_persistence.flush()

    asyncio.run(scenario())


@pytest.mark.parametrize("answer_kind", ["invalid", "timeout"])
@pytest.mark.parametrize("ending", ["expires", "late_report"])
@pytest.mark.parametrize("status_supported", [True, False], ids=["status-supported", "older-target"])
def test_uncertain_swarm_start_unknown_grace_is_bounded(
    workers, monkeypatch, kicks, answer_kind, ending, status_supported,
):
    a, b, router = swarm_network(workers, monkeypatch)
    real_call = control.call
    starts = []
    monkeypatch.setattr(remote_task, "_tracking_started", None)

    async def call(device_id, action, body, **kwargs):
        if action != remote_task.TASK_START_ACTION or starts:
            return await real_call(device_id, action, body, **kwargs)
        starts.append(body)
        # The request may have been sent, but no child exists on the target.
        if answer_kind == "invalid":
            return {}
        raise control.MaybeApplied("ServerWorker did not answer in time. It may still have been applied.")

    monkeypatch.setattr(control, "call", call)
    if status_supported:
        # A peer of the previous release: it answers task-status but cannot
        # say a start never happened (it ignores ``unconfirmed_ids``).
        monkeypatch.setitem(control._LAZY_HANDLERS, remote_task.TASK_STATUS_ACTION,
                            lambda: previous_release_task_status)
    else:
        # The signed endpoint of an older reachable peer refuses task-status.
        monkeypatch.setattr(control, "known_action", lambda action: action != remote_task.TASK_STATUS_ACTION)
        monkeypatch.delitem(control._LAZY_HANDLERS, remote_task.TASK_STATUS_ACTION)

    async def scenario():
        with b.active():
            independent = [{"id": "independent", "agent": "helper", "worker": "ServerWorker",
                            "prompt": "Unrelated work."}]
            coordinator, key, published = await start_swarm(monkeypatch, extra_tasks=independent)
            snapshot = await admitted(published, 0)
            child = snapshot["tasks"][0]["worker_session_id"]
            dispatch = remote_tasks.get_dispatch(child)
            started = datetime.fromisoformat(dispatch["unconfirmed_start_at"])
            deadline = started + timedelta(seconds=remote_task.OFFLINE_NOTICE_SECONDS)
            with a.active():
                assert remote_tasks.get_child(child) is None
            # Real signed task-status returns CHILD_UNKNOWN while reachable.
            assert await remote_task.check_targets(now=started) == 0
            assert await remote_task.check_targets(now=deadline - timedelta(seconds=1)) == 0
            dispatch = remote_tasks.get_dispatch(child)
            assert dispatch["last_contact_at"] and dispatch["unreachable_since"] is None
            assert dispatch["unconfirmed_start_at"] == started.isoformat()
            assert dispatch["offline_notice_at"] is None
            assert task_registry.get_task("caller", child)["status"] == "running"
            assert coordinator.snapshot(key)["tasks"][1]["status"] == "queued"
            assert wakes() == []
            assert ("POST", "/api/v1/network/peer/control/task-status") in router.requests(UNRAID_URL)

            if ending == "late_report":
                assert dispatch["target_state"] == remote_task.CHILD_UNKNOWN
                # A delayed start/report within grace still completes normally.
                assert (await real_call(a.device_id, remote_task.TASK_START_ACTION, starts[0]))["worker_session_id"] == child
                assert await remote_task.check_targets(now=deadline - timedelta(seconds=1)) == 0
                if status_supported:
                    assert remote_tasks.get_dispatch(child)["unconfirmed_start_at"] is None
                    # A stale unknown-status pass cannot fail a now-confirmed child.
                    assert not await remote_task.notice_offline(dispatch, started.isoformat(), unknown_start=True)
                else:
                    assert remote_tasks.get_dispatch(child)["unconfirmed_start_at"] == started.isoformat()
                body = await report_from_target(a, child, text="Delayed disk report within grace.")
                assert body["report"] == "Delayed disk report within grace."
                snapshot = await admitted(published, 1)
                assert snapshot["tasks"][0]["result"] == body["report"]
                second_child = snapshot["tasks"][1]["worker_session_id"]
                turn = await provider_turn(a, second_child)
                assert body["report"] in turn["prompt"]
                await report_from_target(a, second_child, text="Dependent report.")
                expected_status = "completed"
            else:
                # Repeated unknown answers after grace end the item once.
                assert await remote_task.check_targets(now=deadline + timedelta(seconds=1)) == 0
                assert coordinator.snapshot(key)["tasks"][0]["status"] == "failed"
                assert remote_tasks.get_dispatch(child)["target_state"] == remote_task.CHILD_UNKNOWN
                snapshot = await admitted(published, 2)
                assert snapshot["tasks"][0]["status"] == "failed"
                assert "reachable but still knows no subagent" in snapshot["tasks"][0]["error"]
                assert snapshot["tasks"][1]["status"] == "blocked"
                assert snapshot["tasks"][1]["worker_session_id"] is None
                assert task_registry.get_task("caller", child)["status"] == "error"
                assert task_registry.get_task("caller", child)["reason"] == remote_task.UNCONFIRMED_START_REASON
                assert remote_tasks.get_dispatch(child)["offline_notice_at"]
                assert provider_agent_supervisor.get_worker("caller", child) is None
                assert await remote_task.check_targets(now=deadline + timedelta(seconds=60)) == 0
                expected_status = "failed"

            # In both cases the held max_parallel=1 slot is freed for unrelated work.
            if ending == "late_report":
                snapshot = await admitted(published, 2)
            assert snapshot["tasks"][2]["status"] == "running"
            assert wakes() == []
            await report_from_target(a, snapshot["tasks"][2]["worker_session_id"], text="Independent report.")
            await asyncio.wait_for(coordinator.jobs[key], 5)
            assert coordinator.snapshot(key)["status"] == expected_status
            [wake] = wakes()
            assert key in wake["payload"]["task_ids"]
            if ending == "expires":
                assert "reachable but still knows no subagent" in wake["prompt"]
            assert await remote_task.check_targets(now=deadline + timedelta(seconds=120)) == 0
            assert len(wakes()) == 1
            await task_persistence.flush()

    asyncio.run(scenario())



def test_existing_remote_task_table_adds_uncertain_start_marker(workers):
    worker = workers("schema-upgrade")
    with worker.active():
        from app.db.base import column_exists

        old_schema = remote_tasks._PARENT_DDL.replace(",\n    unconfirmed_start_at TEXT", "")
        assert old_schema != remote_tasks._PARENT_DDL
        with get_db() as conn:
            conn.cursor().execute(old_schema)
            assert not column_exists(conn.cursor(), "remote_tasks", "unconfirmed_start_at")
        remote_tasks.record_dispatch(worker_session_id="uncertain", target_device_id="remote",
            owner_session_id="caller", root_session_id="caller", tool_use_id=None,
            mode="background", label="Check disk", agent="helper")
        assert remote_tasks.get_dispatch("uncertain")["unconfirmed_start_at"] is None
        remote_tasks.mark_start_unconfirmed("uncertain")
        stamp = remote_tasks.get_dispatch("uncertain")["unconfirmed_start_at"]
        assert stamp
        remote_tasks.note_contact({"uncertain": remote_task.CHILD_UNKNOWN})
        assert remote_tasks.get_dispatch("uncertain")["unconfirmed_start_at"] == stamp
        remote_tasks.note_contact({"uncertain": None})
        assert remote_tasks.get_dispatch("uncertain")["unconfirmed_start_at"] == stamp
        remote_tasks.note_contact({"uncertain": remote_tasks.RUNNING})
        assert remote_tasks.get_dispatch("uncertain")["unconfirmed_start_at"] is None

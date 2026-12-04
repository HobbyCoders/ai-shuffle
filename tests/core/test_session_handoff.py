"""Agent-queued hand-off to another worker, run when the session is idle."""
import re
import asyncio
import sqlite3
import threading
import time
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from tests.pg_shim import ShimConnectionClosedError

from app.core import session_handoff as sh

DIRECTORY = {"runners": [
    {"device_id": "dev-unraid", "device_name": "ServerWorker", "online": True, "is_self": True},
    {"device_id": "dev-gaming", "device_name": "DesktopWorker", "online": True, "is_self": False},
    {"device_id": "dev-laptop", "device_name": "Laptop", "online": False, "is_self": False},
]}


async def _drain_runners():
    import asyncio

    sh._pending.clear()  # Prevent finally -> schedule from spawning more.
    tasks = list(sh._tasks)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    # An all-done gather need not yield. Let queued discard callbacks run
    # before asserting ownership is empty; this is not a timed retry.
    await asyncio.sleep(0)
    assert not sh._tasks


@pytest.mark.parametrize("by, reason", [
    ("agent", ", as you requested with HandOffSession."),
    ("owner", " at the owner's request."),
    ("unknown", " at the owner's request."),
])
def test_handoff_context_attributes_the_actual_requester(by, reason):
    pending = sh.PendingHandoff("dev-gaming", "DesktopWorker", "Keep the note", time.time(), by=by)
    with patch.object(sh, "_self_label", return_value="Source"), \
            patch("fluid.context.time_awareness.absolute_time", return_value="2026-11-09 12:00:00 UTC +0000 (UTC)"):
        assert sh._handoff_context(pending, "Target") == (
            f"[hand-off] Moved from Source to Target{reason} At 2026-11-09 12:00:00 UTC +0000 (UTC). Your hand-off note: Keep the note")


async def test_cleanup_drains_callbacks_of_already_finished_runners():
    import asyncio

    async def finished():
        return "done"

    task = asyncio.create_task(finished())
    await task
    sh._tasks.add(task)
    task.add_done_callback(sh._tasks.discard)
    # gather() may finish synchronously when every runner is already done.
    await _drain_runners()
    assert not sh._tasks


@pytest.fixture(autouse=True)
async def _clean(tmp_path, mock_db):
    sh._pending.clear()
    sh._running.clear()
    sh._waiting.clear()
    sh._moving.clear()
    sh._delivering.clear()
    store = tmp_path / "pending-handoffs.json"
    with patch.object(sh, "_workers", return_value=DIRECTORY), \
            patch.object(sh, "_store_path", lambda: store, create=True), \
            patch.object(sh, "_queue_changed", AsyncMock()), \
            patch("app.core.turn_manager._kick"):
        try:
            yield
        finally:
            # Drain runners before their loop/DB closes or another test reuses
            # s1. An old run_pending finally used to pop the NEW test's waiting
            # move when GC collected its closed loop, making cancel return False.
            await _drain_runners()
            sh._waiting.clear()
            sh._moving.clear()
            sh._running.clear()
            sh._delivering.clear()
            sh._cancelling.clear()


@pytest.mark.parametrize("error", [
    sqlite3.ProgrammingError("Cannot operate on a closed database"),
    ShimConnectionClosedError("pg_shim: connection closed (teardown in progress)"),
])
async def test_on_boot_logs_revoked_transfer_recovery_failure(error, caplog):
    with patch.object(sh, "resume_queued", AsyncMock()) as resume, \
            patch.object(sh, "announce_dropped", AsyncMock()) as announce, \
            patch("app.network.handoff.recover_revoked_transfers", side_effect=error) as recover:
        await sh.on_boot()

    resume.assert_awaited_once()
    announce.assert_awaited_once()
    recover.assert_called_once_with()
    [warning] = [r for r in caplog.records if r.message == "Could not recover revoked transfers"]
    assert warning.levelname == "WARNING"
    assert warning.exc_info[1] is error


def test_immediate_app_shutdown_after_revoked_transfer_recovery_failure(
        mock_db, _api_unit_credentials, caplog):
    from app.main import app

    finished = threading.Event()
    on_boot = sh.on_boot
    error = sqlite3.ProgrammingError("Cannot operate on a closed database")

    async def boot():
        try:
            await on_boot()
        finally:
            finished.set()

    with patch.object(sh, "on_boot", boot), \
            patch("app.core.cluster.register_self", return_value=True), \
            patch("app.network.handoff.recover_revoked_transfers", side_effect=error) as recover:
        # No requests: exit as soon as the real startup task has run recovery.
        # The event makes the teardown race deterministic without a sleep.
        with TestClient(app):
            assert finished.wait(timeout=5), "handoff boot task did not finish"

    recover.assert_called_once_with()
    assert any(r.message == "Could not recover revoked transfers" and r.exc_info[1] is error
               for r in caplog.records)


def test_move_wake_barrier_schema_upgrade_is_idempotent(mock_db):
    from app.db import database, session_moves
    from tests.db.migration_helpers import column_names
    from tests.pg_shim import ShimCursor

    session_moves.save("legacy", target_id="dev-gaming", label="DesktopWorker", note="", requested_by="owner",
                       requested_at=1, expires_at=2)
    session_moves.append_held("legacy", {"id": "held-legacy", "prompt": "keep me"})
    mock_db.execute("ALTER TABLE session_moves DROP COLUMN handoff_id")
    mock_db.execute("ALTER TABLE session_moves DROP COLUMN wake_token")
    mock_db.execute("ALTER TABLE session_moves DROP COLUMN wakes_superseded")
    mock_db.execute("DROP TABLE handoff_wakes")
    mock_db.commit()
    for _ in range(2):
        database._run_column_migrations(ShimCursor(mock_db.cursor()))
    assert {"handoff_id", "wake_token", "wakes_superseded"} <= column_names(mock_db, "session_moves")
    assert {"token", "session_id", "source_id", "branch", "wakes", "superseded", "keep_peer", "finalized"} <= column_names(mock_db, "handoff_wakes")
    row = session_moves.get("legacy")
    assert row["held"] == [{"id": "held-legacy", "prompt": "keep me"}]
    assert row["wake_token"] is None
    assert row["wakes_superseded"]


@pytest.mark.parametrize("revoke_during_retry", [False, True])
async def test_revoked_source_stops_retrying_and_keeps_human_evidence(mock_db, monkeypatch, revoke_during_retry):
    from types import SimpleNamespace
    from app.db import session_moves
    from app.network import control, engine

    session_moves.save("s1", target_id="dev-gaming", label="DesktopWorker", note="", requested_by="owner",
                       requested_at=1, expires_at=time.time() + 600)
    session_moves.set_wake_token("s1", "old-token")
    held = {"id": "undelivered", "source": "user", "prompt": "preserve my human message"}
    session_moves.append_held("s1", held)
    member = SimpleNamespace(status="active" if revoke_during_retry else "revoked")
    ctx = SimpleNamespace(device_id="self", member=lambda device: member)
    monkeypatch.setattr(engine, "context", lambda: ctx)
    async def rejected(*args, **kwargs):
        member.status = "revoked"
        raise control.ControlRefused("source revoked")
    call = AsyncMock(side_effect=rejected)
    monkeypatch.setattr(control, "call", call)
    monkeypatch.setattr(sh, "FORWARD_RETRY_S", 0)
    record, notify, spawn = AsyncMock(), AsyncMock(), []
    monkeypatch.setattr(sh, "_record", record)
    monkeypatch.setattr(sh, "_notify", notify)
    monkeypatch.setattr(sh, "_spawn", spawn.append)
    await sh._deliver("s1", "dev-gaming", "DesktopWorker")
    assert call.await_count == int(revoke_during_retry)
    assert session_moves.get("s1")["held"] == [held]
    assert record.await_args.args[2]["reason"] == "source_revoked"
    assert "preserve my human message" in record.await_args.args[1]
    assert notify.await_args.args[1] == [held]
    # A subsequent boot reports the retained evidence, but spawns no delivery.
    monkeypatch.setattr("app.db.database.get_session", lambda sid: {"id": sid, "owner_device_id": "dev-gaming"})
    assert await sh.resume_queued() == 0
    assert spawn == []
    assert call.await_count == int(revoke_during_retry)
    assert session_moves.get("s1")["held"] == [held]


def test_resolves_by_name_or_device_id_and_refuses_offline_or_self():
    assert sh.resolve_worker("desktopworker")["device_id"] == "dev-gaming"
    assert sh.resolve_worker("dev-gaming")["device_name"] == "DesktopWorker"
    with pytest.raises(ValueError, match="offline"):
        sh.resolve_worker("Laptop")
    with pytest.raises(ValueError, match="ServerWorker is this worker"):
        sh.resolve_worker("ServerWorker")
    with pytest.raises(ValueError, match=r"Unknown worker 'Desktop'.*DesktopWorker \(online\)"):
        sh.resolve_worker("Desktop")
    with pytest.raises(ValueError, match="Name the worker"):
        sh.resolve_worker("  ")


@pytest.mark.parametrize("replacement", ["agent", "owner"])
async def test_cancel_records_before_same_worker_replacement_can_be_accepted(replacement):
    import asyncio
    from uuid import UUID
    from app.db import session_moves

    entered, release = asyncio.Event(), asyncio.Event()
    rows = []

    async def record(sid, text, data):
        if data["status"] == "cancelled":
            entered.set()
            await release.wait()
        rows.append(data)

    with patch.object(sh, "schedule"), patch.object(sh, "busy_state", _Busy()), \
            patch.object(sh, "_record", record):
        first = await sh.queue_move("s1", "DesktopWorker")
        assert UUID(first["handoff_id"]).version == 4
        assert sh.request("s1", "DesktopWorker")["handoff_id"] == first["handoff_id"]
        cancel = asyncio.create_task(sh.cancel_move("s1"))
        await asyncio.wait_for(entered.wait(), 2)
        try:
            assert session_moves.get("s1") is None  # the old race window
            with pytest.raises(ValueError, match="being cancelled"):
                if replacement == "agent":
                    await asyncio.to_thread(sh.request, "s1", "DesktopWorker")
                else:
                    await sh.queue_move("s1", "DesktopWorker")
        finally:
            release.set()
            cancelled = await cancel
        assert cancelled == {"cancelled": True, "handoff_id": first["handoff_id"]}
        second = await sh.queue_move("s1", "DesktopWorker")
        assert UUID(second["handoff_id"]).version == 4
        assert second["handoff_id"] != first["handoff_id"]
        assert [(r["status"], r["handoff_id"]) for r in rows] == [
            ("queued", first["handoff_id"]), ("cancelled", first["handoff_id"]),
            ("queued", second["handoff_id"]),
        ]
        assert session_moves.get("s1")["handoff_id"] == second["handoff_id"]


@pytest.mark.parametrize("failure", ["move", "timeout", "open_prompt"])
async def test_failure_records_keep_request_identity(failure):
    result = sh.request("s1", "DesktopWorker")
    if failure == "timeout":
        sh.pending_for("s1").expires_at = 1
    with patch.object(sh, "_busy", return_value=False), \
            patch.object(sh, "_open_prompt", return_value=failure == "open_prompt"), \
            patch.object(sh, "_record", AsyncMock()) as record, \
            patch("app.api.sessions.move_session_to", AsyncMock(side_effect=HTTPException(409, "refused"))), \
            patch.object(sh, "_owner_now", return_value=None):
        await sh.run_pending("s1")
    assert record.await_args_list
    assert {call.args[2]["handoff_id"] for call in record.await_args_list} == {result["handoff_id"]}
    assert record.await_args.args[2]["status"] == ("timeout" if failure == "timeout" else "failed")


@pytest.mark.parametrize("failure", [None, "held", "resume"])
async def test_produced_destination_notes_keep_request_identity(failure):
    from types import SimpleNamespace
    from app.network import control, engine

    _chat()
    result = sh.request("s1", "DesktopWorker", "continue here")
    if failure == "held":
        sh.hold("s1", "user", {"prompt": "held message"})
    events = []
    context = SimpleNamespace(member=lambda device: SimpleNamespace(kind="worker", status="active"))

    async def receive_note(device, action, body, **kwargs):
        assert device == "dev-gaming" and action == "session-move"
        # Exercise the receiver's filtering and recording, not just a fixture
        # with a pre-seeded handoff_id.
        with patch.object(engine, "require_context", return_value=context), \
                patch.object(control, "_require_owned", return_value={"id": "s1"}):
            return await sh.handle_control(body, "dev-unraid")

    async def record(sid, event):
        events.append(event)

    submit = AsyncMock(side_effect=control.ControlRefused("refused") if failure else None)
    with _moving(GAMING_RESUME, receive_note), \
            patch.object(control, "submit_turn", submit), \
            patch("app.core.turn_recorder.record_drained_event", record):
        await sh.run_pending("s1")
    expected = ["started", "moved"] + ([failure + "_failed"] if failure else [])
    assert [event["data"]["status"] for event in events] == expected
    assert {event["data"]["handoff_id"] for event in events} == {result["handoff_id"]}
    assert all(event["subtype"] == "handoff" for event in events)


def test_request_queues_and_cancel_drops_it():
    result = sh.request("s1", "DesktopWorker", "  tests pass;\n next: wire the UI ")
    assert result["queued"] and result["worker"] == "DesktopWorker"
    assert sh.pending_for("s1").note == "tests pass; next: wire the UI"
    assert sh.cancel("s1") and sh.pending_for("s1") is None


async def test_runs_the_move_when_idle_and_records_the_outcome():
    result = sh.request("s1", "DesktopWorker", "halfway")
    move = AsyncMock()
    with patch.object(sh, "_busy", return_value=False), \
            patch.object(sh, "_record", AsyncMock()) as record, \
            patch("app.api.sessions.move_session_to", move), \
            patch("app.db.database.get_session", return_value={"id": "s1"}):
        outcome = await sh.run_pending("s1")
    move.assert_awaited_once_with("s1", {"id": "s1"}, "dev-gaming")
    assert outcome.startswith("Handed off to DesktopWorker")
    texts = [call.args[1] for call in record.await_args_list]
    assert texts[0] == "Handing off to DesktopWorker. Note: halfway"
    assert {call.args[2]["handoff_id"] for call in record.await_args_list} == {result["handoff_id"]}
    assert sh.pending_for("s1") is None


async def test_a_refused_move_is_reported_not_raised():
    sh.request("s1", "DesktopWorker")
    with patch.object(sh, "_busy", return_value=False), \
            patch.object(sh, "_record", AsyncMock()), \
            patch("app.api.sessions.move_session_to",
                  AsyncMock(side_effect=HTTPException(409, "project isn't checked out on DesktopWorker"))), \
            patch("app.db.database.get_session", return_value={"id": "s1"}):
        outcome = await sh.run_pending("s1")
    assert outcome == "Hand-off to DesktopWorker failed: project isn't checked out on DesktopWorker"


async def test_gives_up_when_the_session_stays_busy():
    with patch.object(sh, "busy_state", return_value={"running": True, "tasks": []}), \
            patch.object(sh, "IDLE_TIMEOUT_S", 0), \
            patch.object(sh, "_record", AsyncMock()), \
            patch("app.api.sessions.move_session_to", AsyncMock()) as move:
        sh.request("s1", "DesktopWorker")
        outcome = await sh.run_pending("s1")
    assert "still busy" in outcome
    move.assert_not_awaited()


async def test_nothing_queued_is_a_no_op():
    assert await sh.run_pending("nobody") is None


# #1819: the owner's move of a running or parked chat queues the same hand-off.

class _Busy:
    """A session that stays busy until ``idle`` is set."""
    def __init__(self):
        self.idle = False

    def __call__(self, _sid):
        return {"running": not self.idle, "tasks": []}


async def _settle(predicate, rounds=200):
    import asyncio
    for _ in range(rounds):
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return False


async def test_owner_move_is_queued_while_running_and_runs_when_the_turn_ends():
    busy = _Busy()
    move = AsyncMock()
    with patch.object(sh, "busy_state", busy), patch.object(sh, "POLL_S", 0.01), \
            patch.object(sh, "_record", AsyncMock()) as record, \
            patch("app.api.sessions.move_session_to", move), \
            patch("app.db.database.get_session", return_value={"id": "s1"}):
        result = await sh.queue_move("s1", "dev-gaming")
        assert result == {"queued": True, "worker": "DesktopWorker", "after": "turn",
                          "handoff_id": sh.pending_for("s1").handoff_id}
        assert record.await_args_list[0].args[1] == "Move to DesktopWorker queued for when this turn ends."
        assert record.await_args_list[0].args[2] == {"status": "queued", "worker": "DesktopWorker", "by": "owner",
                                                     "after": "turn", "handoff_id": result["handoff_id"]}
        assert not await _settle(lambda: move.await_count, rounds=10)
        assert sh.pending_for("s1").by == "owner"
        state = await sh.owner_op("s1", "status")
        assert state["pending"] == {"worker": "DesktopWorker", "target_id": "dev-gaming", "by": "owner",
                                    "moving": False, "handoff_id": result["handoff_id"], "progress": None}
        assert state["busy"]["running"] is True
        busy.idle = True
        assert await _settle(lambda: move.await_count and sh.pending_for("s1") is None)
    move.assert_awaited_once_with("s1", {"id": "s1"}, "dev-gaming")
    assert sh.pending_for("s1") is None


@pytest.mark.parametrize("draining", [False, True])
@pytest.mark.parametrize("linger_run", [False, True])
async def test_agent_move_starts_after_turn_finalization_without_more_input(draining, linger_run, monkeypatch, caplog):
    """Drive the durable turn state and real finalizer, not a fake idle flag."""
    import logging
    from app.core import turn_finalize, session_pr_state, pg_session_store, streaming_status
    from app.db import turns, runs

    _chat()
    run = runs.claim_run("s1", "handoff-worker", 600) if linger_run else None
    tid = turns.enqueue_turn("s1", "user", prompt="move after this turn")["id"]
    assert turns.start_turn(tid, run_id=run["id"] if run else "handoff-turn")
    monkeypatch.setattr(streaming_status, "CACHE_TTL_SECONDS", 0)
    settled_but_active = threading.Event()
    busy_state = sh.busy_state

    def observe_busy(sid):
        state = busy_state(sid)
        if not turns.session_has_unsettled_turns(sid) and state["running"]:
            settled_but_active.set()
        return state

    monkeypatch.setattr(sh, "busy_state", observe_busy)
    if draining:
        turns.interrupt_turn("s1", "stop")
        assert turns.escalate_to_draining(tid)
    monkeypatch.setattr(sh, "POLL_S", 0.01)
    monkeypatch.setattr(turn_finalize, "_write_parked_task_kind", AsyncMock())
    monkeypatch.setattr(session_pr_state, "schedule_session_pr_reconcile", lambda *a, **kw: None)
    monkeypatch.setattr(pg_session_store, "flush_summary_folds", lambda *a: None)
    move = AsyncMock()
    with patch.object(sh, "_record", AsyncMock()), \
            patch.object(sh, "_open_prompt", return_value=False), \
            patch.object(sh, "_moved", AsyncMock(return_value="moved")), \
            patch("app.api.sessions.move_session_to", move), \
            caplog.at_level(logging.INFO, logger=sh.__name__):
        sh.request("s1", "DesktopWorker")
        # Finalization can be called before the reader releases a draining turn.
        await turn_finalize.persist_turn_end_state("s1", resync_branch=False)
        assert await _settle(lambda: any("Hand-off waiting for session s1: the turn" in r.message
                                         for r in caplog.records))
        move.assert_not_awaited()
        assert turns.settle_turn(tid, "aborted" if draining else "completed")
        if run:
            # Settlement alone must not bypass a still-valid runner lease.
            assert await _settle(settled_but_active.is_set)
            move.assert_not_awaited()
            assert runs.release_run(run["id"], run["fence_token"])
        assert await _settle(lambda: move.await_count == 1)
    assert turns.get_queued_turns("s1") == []
    move.assert_awaited_once()


async def test_owner_move_of_an_idle_chat_runs_at_once():
    busy = _Busy()
    busy.idle = True
    move = AsyncMock()
    with patch.object(sh, "busy_state", busy), \
            patch.object(sh, "_record", AsyncMock()), \
            patch("app.api.sessions.move_session_to", move), \
            patch("app.db.database.get_session", return_value={"id": "s1"}):
        await sh.queue_move("s1", "DesktopWorker")
        assert await _settle(lambda: move.await_count)


async def test_cancel_stops_a_waiting_move_and_says_so():
    busy = _Busy()
    move = AsyncMock()
    with patch.object(sh, "busy_state", busy), patch.object(sh, "POLL_S", 0.01), \
            patch.object(sh, "_record", AsyncMock()) as record, \
            patch("app.api.sessions.move_session_to", move):
        await sh.queue_move("s1", "DesktopWorker")
        assert await _settle(lambda: "s1" in sh._waiting)
        handoff_id = sh.pending_for("s1").handoff_id
        assert await sh.owner_op("s1", "cancel") == {"cancelled": True, "handoff_id": handoff_id}
        assert record.await_args_list[-1].args[2] == {"status": "cancelled", "worker": "DesktopWorker", "by": "owner",
                                                                  "handoff_id": handoff_id}
        assert await _settle(lambda: "s1" not in sh._running)
        busy.idle = True
        assert (await sh.owner_op("s1", "status"))["pending"] is None
    move.assert_not_awaited()


async def test_cancel_with_nothing_queued_still_clears_the_chat():
    with patch.object(sh, "_record", AsyncMock()) as record:
        assert await sh.cancel_move("s1") == {"cancelled": False, "handoff_id": None}
    assert record.await_args.args[2]["status"] == "cancelled"


async def test_a_second_queued_move_is_refused_until_the_first_is_cancelled():
    with patch.object(sh, "busy_state", _Busy()), patch.object(sh, "_record", AsyncMock()):
        await sh.queue_move("s1", "DesktopWorker")
        with pytest.raises(ValueError, match="already queued"):
            await sh.queue_move("s1", "DesktopWorker")
        sh.cancel("s1")


async def test_stop_and_move_stops_the_work_first():
    stop = AsyncMock()
    with patch.object(sh, "busy_state", _Busy()), patch.object(sh, "_record", AsyncMock()), \
            patch("app.core.desktop_lifecycle.stop_session_work", stop):
        await sh.queue_move("s1", "DesktopWorker", stop=True)
        sh.cancel("s1")
    stop.assert_awaited_once_with("s1", source="session_handoff")


async def test_route_asks_the_owning_worker():
    from app.network import control
    call = AsyncMock(return_value={"queued": True, "worker": "DesktopWorker"})
    with patch.object(control, "owner_of", return_value="dev-unraid"), patch.object(control, "call", call):
        await sh.route({"id": "s1"}, "queue", "dev-gaming", stop=True)
    call.assert_awaited_once_with("dev-unraid", "session-move",
                                  {"session_id": "s1", "op": "queue", "target": "dev-gaming", "stop": True})


def test_busy_state_names_running_tasks():
    from app.core.task_registry import task_registry
    with patch("app.core.streaming_status.has_active_run", return_value=False), \
            patch("app.db.turns.session_has_unsettled_turns", return_value=False), \
            patch.object(task_registry, "get_active", return_value=[{"subject": "Run tests"}, {"agent": "explore"}]):
        assert sh.busy_state("s1") == {"running": False, "tasks": ["Run tests", "explore"],
                                       "queued": 0, "wake": False}


def test_a_queued_turn_keeps_the_session_busy():
    """A message waiting in the turn queue holds the hand-off like a live turn.

    The move itself refuses while a turn is queued (network/handoff._idle), so
    treating the session as idle made a queued hand-off fail instead of wait.
    """
    from app.core.task_registry import task_registry
    with patch("app.core.streaming_status.has_active_run", return_value=False), \
            patch("app.db.turns.get_live_turn", return_value=None), \
            patch("app.db.turns.get_queued_turns", return_value=[{"id": "t1", "state": "queued"}]), \
            patch("app.db.turns.session_has_unsettled_turns", return_value=True), \
            patch.object(task_registry, "get_active", return_value=[]):
        assert sh.busy_state("s1") == {"running": True, "tasks": [], "queued": 1, "wake": False}
        assert sh._busy("s1") is True


@pytest.mark.parametrize("status", ["pending", "running"])
def test_background_idle_gate_matches_transfer_gate_after_registry_loss(status):
    from app.core.task_registry import task_registry
    from app.db import background_tasks, database

    database.create_session("remote-task-chat", "default")
    snapshot = {"task_id": "remote-child", "session_id": "remote-task-chat", "kind": "agent",
                "status": status, "remote_device_id": "dev-gaming"}
    background_tasks.upsert_background_task(snapshot)
    with patch.object(task_registry, "get_active", return_value=[]), \
            patch("app.core.streaming_status.has_active_run", return_value=False):
        assert sh.busy_state("remote-task-chat")["tasks"] == ["Background task (task remote-child, running on another worker)"]
        assert sh._busy("remote-task-chat") is True
        background_tasks.upsert_background_task({**snapshot, "status": "completed"})
        assert sh._busy("remote-task-chat") is False


def test_background_refusal_names_the_process_and_the_stop_path():
    """A running test server refused a move with no name (session audit F5).

    The refusal must say which task blocks and what to do about it.
    """
    from app.core.task_registry import task_registry
    from app.db import background_tasks, database
    from app.db.base import get_db
    from app.network import handoff

    database.create_session("server-chat", "default")
    background_tasks.upsert_background_task({"task_id": "remote-child", "session_id": "server-chat", "kind": "agent",
                                             "status": "running", "remote_device_id": "dev-gaming",
                                             "title": "Build the docs"})
    server = {"id": "bg_7", "subject": "npm run dev", "kind": "shell"}
    with patch.object(task_registry, "get_active_background_work", return_value=[server]), \
            patch.object(task_registry, "is_sdk_background_task", side_effect=lambda sid, tid: tid == "bg_7"), \
            get_db() as conn, pytest.raises(ValueError) as raised:
        handoff._idle(conn.cursor(), "server-chat")
    assert str(raised.value) == (
        'This chat\'s background work is still running: "npm run dev" (task bg_7) and "Build the docs" '
        "(task remote-child, running on another worker). Moving now would orphan it. "
        "A background command stops only when it ends: wait for it, or ask the agent to stop it. "
        "Wait for the others to finish, or stop them from the chat's background tasks. Nothing was moved.")
    # Stop them and move now would mark the command stopped while it still runs.
    assert "Stop them and move now" not in str(raised.value)
    # The log line leaves the subjects out: a subject can be a command line.
    assert raised.value.log_text == "background work is still running (2 tasks)"


def test_a_background_command_alone_is_not_offered_a_stop_that_only_clears_its_record():
    """The task Stop settles an agent-started shell's row without ending the process."""
    from app.network import handoff

    message = handoff.background_refusal([('"npm run dev" (task bg_7)', True)])
    assert "Stop them and move now" not in message and "background tasks," not in message
    assert "wait for it, or ask the agent to stop it" in message


def test_a_monitor_test_server_is_offered_the_stop_that_ends_it():
    """An app-run Monitor shell (the usual test server) has a working task Stop: offer it."""
    from app.core.task_registry import task_registry
    from app.db import background_tasks, database
    from app.db.base import get_db
    from app.network import handoff

    database.create_session("monitor-chat", "default")
    background_tasks.upsert_background_task({"task_id": "mon_1", "session_id": "monitor-chat", "kind": "shell",
                                             "status": "running", "title": "pytest -x"})
    record = {"id": "mon_1", "kind": "shell", "status": "running", "subject": "pytest -x"}
    with patch.object(task_registry, "get_active_background_work", return_value=[]), \
            patch.object(task_registry, "get_task", return_value=record), \
            patch.object(task_registry, "is_sdk_background_task", return_value=False), \
            get_db() as conn, pytest.raises(ValueError) as raised:
        handoff._idle(conn.cursor(), "monitor-chat")
    assert str(raised.value) == (
        'This chat\'s background work is still running: "pytest -x" (task mon_1). Moving now would orphan it. '
        "Wait for it to finish, stop it from the chat's background tasks, or choose Stop them and move now "
        "in the move menu. Nothing was moved.")


def test_background_labels_redact_credentials_and_stay_short():
    """A label can be a command line, and it reaches logs and the chat."""
    from app.network import handoff

    label = handoff._task_label("curl -H 'Authorization: Bearer abcdefghijklmnop1234' https://example.com", "bg_1")
    assert "abcdefghijklmnop1234" not in label
    long = handoff._task_label("x" * 500, "bg_2")
    assert long == '"' + "x" * 77 + '..." (task bg_2)'
    many = handoff.background_refusal([(f'"t{i}" (task {i})', False) for i in range(7)])
    assert '"t0" (task 0), "t1" (task 1), "t2" (task 2), "t3" (task 3), "t4" (task 4) and 2 more.' in many


async def test_expired_move_names_background_work_and_the_stop_path():
    _chat()
    state = {"running": False, "tasks": ["npm run dev"], "queued": 0, "wake": False}
    with patch.object(sh, "busy_state", return_value=state), patch.object(sh, "POLL_S", 0.01), \
            patch.object(sh, "_open_prompt", return_value=False), \
            patch.object(sh, "_record", AsyncMock()) as record, \
            patch("app.api.sessions.move_session_to", AsyncMock()) as move:
        await sh.queue_move("s1", "DesktopWorker")
        sh.pending_for("s1").expires_at = time.time()
        assert await _settle(lambda: record.await_args.args[2]["status"] == "timeout")
    move.assert_not_awaited()
    assert record.await_args.args[1] == (
        "Move to DesktopWorker cancelled: this chat was still busy after 10 minutes. Still running: npm run dev. "
        "Let that work finish or stop it, then move again.")


def test_an_unreadable_turn_queue_does_not_hold_the_hand_off_forever():
    from app.core.task_registry import task_registry
    with patch("app.core.streaming_status.has_active_run", return_value=False), \
            patch("app.db.turns.session_has_unsettled_turns", side_effect=RuntimeError("db down")), \
            patch.object(task_registry, "get_active", return_value=[]):
        assert sh.busy_state("s1") == {"running": False, "tasks": [], "queued": 0, "wake": False}

@pytest.mark.parametrize("stop", [False, True])
async def test_peer_owner_move_refuses_subagent_on_owning_worker(stop):
    from types import SimpleNamespace
    from app.network import control, engine
    member = SimpleNamespace(kind="worker", status="active")
    context = SimpleNamespace(member=lambda device: member)
    row = {"id": "child", "is_worker": True}
    queue = AsyncMock()
    with patch.object(engine, "require_context", return_value=context), \
            patch.object(control, "_require_owned", return_value=row) as owned, \
            patch.object(sh, "queue_move", queue):
        with pytest.raises(PermissionError, match="subagent"):
            await sh.handle_control({"session_id": "child", "op": "queue",
                                     "target": "dev-gaming", "stop": stop}, "dev-viewer")
    owned.assert_called_once_with("child")
    queue.assert_not_awaited()


@pytest.mark.parametrize("op", ["status", "cancel"])
async def test_peer_subagent_move_status_and_cancel_remain_available(op):
    from types import SimpleNamespace
    from app.network import control, engine
    context = SimpleNamespace(member=lambda device: SimpleNamespace(kind="worker", status="active"))
    operation = AsyncMock(return_value={"ok": True})
    with patch.object(engine, "require_context", return_value=context), \
            patch.object(control, "_require_owned", return_value={"id": "child", "is_worker": True}), \
            patch.object(sh, "owner_op", operation):
        assert await sh.handle_control({"session_id": "child", "op": op}, "dev-viewer") == {"ok": True}
    operation.assert_awaited_once_with("child", op, None, stop=False)


@pytest.mark.parametrize("is_worker", [False, None])
async def test_peer_owner_move_of_main_chat_remains_available(is_worker):
    from types import SimpleNamespace
    from app.network import control, engine
    context = SimpleNamespace(member=lambda device: SimpleNamespace(kind="worker", status="active"))
    queue = AsyncMock(return_value={"queued": True})
    with patch.object(engine, "require_context", return_value=context), \
            patch.object(control, "_require_owned", return_value={"id": "main", "is_worker": is_worker}), \
            patch.object(sh, "queue_move", queue):
        assert await sh.handle_control({"session_id": "main", "op": "queue",
                                        "target": "dev-gaming"}, "dev-viewer") == {"queued": True}
    queue.assert_awaited_once_with("main", "dev-gaming", stop=False)


async def test_agent_subagent_handoff_still_runs():
    row = {"id": "child", "is_worker": True}
    move = AsyncMock()
    sh.request("child", "DesktopWorker", "Tests pass")
    assert sh.pending_for("child").by == "agent"
    with patch.object(sh, "_busy", return_value=False), \
            patch.object(sh, "_record", AsyncMock()), \
            patch("app.api.sessions.move_session_to", move), \
            patch("app.db.database.get_session", return_value=row):
        assert (await sh.run_pending("child")).startswith("Handed off to DesktopWorker")
    move.assert_awaited_once_with("child", row, "dev-gaming")



# ---------------------------------------------------------------------------
# #1819 rules: queued messages, held messages, wakes, open prompts, restart,
# time limit. Each test names its rule.
# ---------------------------------------------------------------------------

def _chat(session_id="s1"):
    from app.db import database
    database.create_session(session_id=session_id, profile_id="default", title="t")


def _queued_prompts(session_id="s1"):
    from app.db import turns
    return [turn["prompt"] for turn in turns.get_queued_turns(session_id)]


def test_rule1_queued_turns_and_a_due_wake_keep_the_chat_busy():
    from app.core.task_registry import task_registry
    from app.db import wakeups
    _chat()
    from app.db import turns
    turns.enqueue_turn("s1", "user", prompt="first")
    turns.enqueue_turn("s1", "user", prompt="second")
    with patch("app.core.streaming_status.has_active_run", return_value=False), \
            patch.object(task_registry, "get_active", return_value=[]):
        state = sh.busy_state("s1")
        assert state["running"] and state["queued"] == 2
        assert sh._busy_words(state) == "the turn and 2 queued messages"
        with patch("app.db.turns.session_has_unsettled_turns", return_value=False):
            wakeups.create_wakeup(id="w-later", session_id="s1", prompt="later", fire_at=time.time() + 3600)
            assert sh.busy_state("s1")["wake"] is False
            wakeups.create_wakeup(id="w-soon", session_id="s1", prompt="soon", fire_at=time.time() + 5)
            state = sh.busy_state("s1")
            assert state["wake"] is True and sh._is_busy(state)
            assert sh._busy_words(state) == "a scheduled wake-up"


async def test_rule1_a_move_behind_queued_messages_says_so():
    state = {"running": True, "tasks": [], "queued": 2, "wake": False}
    with patch.object(sh, "busy_state", return_value=state), patch.object(sh, "_open_prompt", return_value=False), \
            patch.object(sh, "_record", AsyncMock()) as record:
        result = await sh.queue_move("s1", "DesktopWorker")
        assert result["after"] == "queued"
        assert record.await_args.args[1] == "Move to DesktopWorker queued for after the queued messages."
        assert record.await_args.args[2]["after"] == "queued"
        sh.cancel("s1")


async def test_rule2_held_message_is_sent_on_the_new_worker_after_the_move():
    from app.core import turn_manager
    from app.db import session_moves
    _chat()
    busy = _Busy()
    move = AsyncMock()
    submit = AsyncMock()
    with patch.object(sh, "busy_state", busy), patch.object(sh, "POLL_S", 0.01), \
            patch.object(sh, "_open_prompt", return_value=False), \
            patch.object(sh, "_record", AsyncMock()) as record, \
            patch("app.api.sessions.move_session_to", move), \
            patch("app.network.control.submit_turn", submit):
        await sh.queue_move("s1", "DesktopWorker")
        assert sh.holds("s1")
        first = turn_manager._submit_blocking("s1", "user", prompt="one", profile_id="default")
        second = turn_manager._submit_blocking("s1", "queue", prompt="two", profile_id="default",
                                               explicit_permission=True)
        assert first.startswith(sh.HELD_PREFIX) and second.startswith(sh.HELD_PREFIX)
        # Not queued here; shown as queue chips instead.
        assert _queued_prompts() == []
        assert [entry["prompt"] for entry in sh.held_view("s1")] == ["one", "two"]
        # An agent's own turn is not held.
        assert not turn_manager._submit_blocking("s1", "agent_message", prompt="peer").startswith(sh.HELD_PREFIX)
        busy.idle = True
        assert await _settle(lambda: submit.await_count == 2 and session_moves.get("s1") is None)
    move.assert_awaited_once()
    assert [call.kwargs["prompt"] for call in submit.await_args_list] == ["one", "two"]
    assert [call.args for call in submit.await_args_list] == [("dev-gaming", "s1")] * 2
    assert [call.kwargs["source"] for call in submit.await_args_list] == ["user", "queue"]
    assert [call.kwargs["owner_send"] for call in submit.await_args_list] == [False, True]
    assert _queued_prompts() == ["peer"]
    assert session_moves.get("s1") is None
    assert "held_failed" not in [call.args[2]["status"] for call in record.await_args_list]


async def test_rule2_a_held_message_the_new_worker_refuses_is_reported():
    from app.db import session_moves
    from app.network import control
    _chat()
    busy = _Busy()
    submit = AsyncMock(side_effect=control.ControlRefused("This chat is archived"))
    with patch.object(sh, "busy_state", busy), patch.object(sh, "POLL_S", 0.01), \
            patch.object(sh, "_open_prompt", return_value=False), \
            patch.object(sh, "_record", AsyncMock()) as record, \
            patch("app.api.sessions.move_session_to", AsyncMock()), \
            patch("app.network.control.submit_turn", submit):
        await sh.queue_move("s1", "DesktopWorker")
        assert sh.hold("s1", "user", {"prompt": "one"})
        busy.idle = True
        assert await _settle(lambda: record.await_args.args[2]["status"] == "held_failed")
    # A refusal is final: sent once, named in the chat with its text.
    assert submit.await_count == 1
    assert record.await_args.args[1] == ("Could not send 1 of your messages to DesktopWorker (This chat is archived): "
                                         "“one”. Send them again there.")
    assert record.await_args.args[2]["messages"] == ["one"]
    assert session_moves.get("s1") is None


async def test_rule2_held_messages_are_retried_while_the_new_worker_is_unreachable():
    """Nothing was dispatched: resent until the window ends, then named in the chat."""
    from app.db import session_moves
    from app.network import control
    _chat()
    session_moves.save("s1", target_id="dev-gaming", label="DesktopWorker", note="", requested_by="owner",
                       requested_at=time.time(), expires_at=time.time() + 600)
    session_moves.append_held("s1", {"id": "held-1", "source": "user", "prompt": "one"})
    submit = AsyncMock(side_effect=[control.RunnerUnreachable("no route"), {"turn_id": "t1"}])
    with patch.object(sh, "FORWARD_RETRY_S", 0), patch("app.network.control.submit_turn", submit), \
            patch.object(sh, "_record", AsyncMock()) as record:
        await sh.deliver_held("s1", "dev-gaming", "DesktopWorker")
    assert submit.await_count == 2 and not record.await_count
    assert session_moves.get("s1") is None
    session_moves.save("s1", target_id="dev-gaming", label="DesktopWorker", note="", requested_by="owner",
                       requested_at=time.time(), expires_at=time.time() + 600)
    session_moves.append_held("s1", {"id": "held-2", "source": "user", "prompt": "two"})
    with patch.object(sh, "FORWARD_WINDOW_S", 0), patch.object(sh, "_record", AsyncMock()) as record, \
            patch("app.network.control.submit_turn", AsyncMock(side_effect=control.RunnerUnreachable("down"))):
        await sh.deliver_held("s1", "dev-gaming", "DesktopWorker")
    assert record.await_args.args[1] == ("Could not send 1 of your messages to DesktopWorker (it did not answer for "
                                         "1 minute): “two”. Send them again there.")


async def test_scheduled_move_is_retained_while_waiting(monkeypatch):
    """A runner must survive GC even when only its awaited future refers to it."""
    import asyncio
    import gc
    import weakref

    entered = asyncio.Event()
    runners = []

    async def wait_idle(sid, pending):
        runners.append(weakref.ref(asyncio.current_task()))
        entered.set()
        await asyncio.Future()

    monkeypatch.setattr(sh, "_wait_idle", wait_idle)
    with patch.object(sh, "busy_state", _Busy()), patch.object(sh, "_record", AsyncMock()):
        await sh.queue_move("s1", "DesktopWorker")
        await asyncio.wait_for(entered.wait(), 2)
        gc.collect()
        assert runners[0]() is not None
        assert sh.pending_for("s1") is not None
        assert (await sh.cancel_move("s1"))["cancelled"] is True
        task = runners[0]()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_rule2_held_messages_are_sent_here_when_the_move_is_cancelled():
    from app.core import turn_manager
    _chat()
    move = AsyncMock()
    with patch.object(sh, "busy_state", _Busy()), patch.object(sh, "POLL_S", 0.01), \
            patch.object(sh, "_open_prompt", return_value=False), \
            patch.object(sh, "_record", AsyncMock()) as record, \
            patch.object(turn_manager, "_kick") as kick, \
            patch("app.api.sessions.move_session_to", move):
        await sh.queue_move("s1", "DesktopWorker")
        turn_manager._submit_blocking("s1", "user", prompt="one", profile_id="default")
        turn_manager._submit_blocking("s1", "user", prompt="two", profile_id="default")
        assert _queued_prompts() == []
        handoff_id = sh.pending_for("s1").handoff_id
        assert await sh.cancel_move("s1") == {"cancelled": True, "handoff_id": handoff_id}
        assert record.await_args.args[1] == "Queued move to DesktopWorker cancelled. Your 2 messages were sent here."
        kick.assert_called_with("s1")
        # Sent here in order; new messages are no longer held.
        assert _queued_prompts() == ["one", "two"]
        assert not sh.holds("s1")
        assert not turn_manager._submit_blocking("s1", "user", prompt="three",
                                                 profile_id="default").startswith(sh.HELD_PREFIX)
    move.assert_not_awaited()


async def test_rule2_a_removed_held_message_is_never_sent():
    _chat()
    with patch.object(sh, "busy_state", _Busy()), patch.object(sh, "_open_prompt", return_value=False), \
            patch.object(sh, "_record", AsyncMock()):
        await sh.queue_move("s1", "DesktopWorker")
        held = sh.hold("s1", "user", {"prompt": "oops", "profile_id": "default"})
        assert sh.drop_held("s1", held)
        await sh.cancel_move("s1")
    assert _queued_prompts() == []


async def test_rule2_held_messages_are_sent_here_when_the_move_fails():
    _chat()
    busy = _Busy()
    with patch.object(sh, "busy_state", busy), patch.object(sh, "POLL_S", 0.01), \
            patch.object(sh, "_open_prompt", return_value=False), \
            patch.object(sh, "_record", AsyncMock()) as record, \
            patch("app.api.sessions.move_session_to",
                  AsyncMock(side_effect=HTTPException(409, "DesktopWorker went offline"))):
        await sh.queue_move("s1", "DesktopWorker")
        sh.hold("s1", "user", {"prompt": "one", "profile_id": "default"})
        busy.idle = True
        assert await _settle(lambda: record.await_args.args[2]["status"] == "failed")
    assert record.await_args.args[1] == ("Move to DesktopWorker failed: DesktopWorker went offline "
                                         "Your message was sent here.")
    assert _queued_prompts() == ["one"]


async def test_rule4_an_open_prompt_refuses_the_move_when_queued_and_when_it_runs():
    from app.db import interactions
    _chat()
    with patch.object(sh, "_record", AsyncMock()) as record, \
            patch("app.api.sessions.move_session_to", AsyncMock()) as move:
        interactions.create_interaction("s1", "permission", {"tool_name": "Bash"}, None, interaction_id="card")
        with pytest.raises(ValueError, match="^Answer or dismiss the open prompt first.$"):
            await sh.queue_move("s1", "DesktopWorker")
        assert sh.pending_for("s1") is None
        interactions.cancel_interaction("card")
        # Queued without a card; a question opens before the turn ends.
        busy = _Busy()
        with patch.object(sh, "busy_state", busy), patch.object(sh, "POLL_S", 0.01):
            await sh.queue_move("s1", "DesktopWorker")
            sh.hold("s1", "user", {"prompt": "one", "profile_id": "default"})
            interactions.create_interaction("s1", "question", {"q": "Which?"}, None, interaction_id="q")
            busy.idle = True
            assert await _settle(lambda: record.await_args.args[2]["status"] == "failed")
    move.assert_not_awaited()
    assert record.await_args.args[1] == ("Move to DesktopWorker cancelled. Answer or dismiss the open prompt first. "
                                         "Your message was sent here.")
    assert record.await_args.args[2]["reason"] == "open_prompt"
    assert _queued_prompts() == ["one"]


def test_rule4_an_open_vault_card_counts_as_an_open_prompt():
    with patch("app.core.vault_access.broker.pending_count", return_value=1):
        assert sh._open_prompt("s1") is True
    with patch("app.core.vault_access.broker.pending_count", return_value=0):
        assert sh._open_prompt("s1") is False


async def test_rule5_a_queued_move_survives_a_restart_with_its_held_messages():
    from app.db import session_moves
    _chat()
    with patch.object(sh, "busy_state", _Busy()), patch.object(sh, "_open_prompt", return_value=False), \
            patch.object(sh, "_record", AsyncMock()):
        await sh.queue_move("s1", "DesktopWorker")
        sh.hold("s1", "user", {"prompt": "one", "profile_id": "default"})
    stored = session_moves.get("s1")
    assert stored["target_id"] == "dev-gaming" and stored["requested_by"] == "owner"
    assert [entry["prompt"] for entry in stored["held"]] == ["one"]
    # The restart: memory is gone, the row is not.
    for task_state in (sh._pending, sh._waiting, sh._moving):
        task_state.clear()
    sh._running.clear()
    busy = _Busy()
    move = AsyncMock()
    submit = AsyncMock()
    with patch.object(sh, "busy_state", busy), patch.object(sh, "POLL_S", 0.01), \
            patch.object(sh, "_open_prompt", return_value=False), \
            patch.object(sh, "_record", AsyncMock()) as record, \
            patch("app.api.sessions.move_session_to", move), \
            patch("app.network.control.submit_turn", submit):
        assert await sh.resume_queued() == 1
        assert sh.pending_for("s1").by == "owner" and sh.holds("s1")
        assert sh.pending_for("s1").handoff_id == stored["handoff_id"]
        assert (await sh.owner_op("s1", "status"))["pending"]["worker"] == "DesktopWorker"
        busy.idle = True
        assert await _settle(lambda: submit.await_count == 1)
    move.assert_awaited_once()
    assert submit.await_args.kwargs["prompt"] == "one"
    record.assert_any_await("s1", "Handed off to DesktopWorker. Open this chat there to continue on the same branch.",
                            {"status": "moved", "worker": "DesktopWorker", "handoff_id": stored["handoff_id"]})


async def test_rule5_a_restart_clears_moves_that_no_longer_exist():
    from app.db import session_moves
    _chat("gone-elsewhere")
    session_moves.save("deleted", target_id="dev-gaming", label="DesktopWorker", note="", requested_by="owner",
                       requested_at=time.time(), expires_at=time.time() + 600)
    session_moves.save("gone-elsewhere", target_id="dev-gaming", label="DesktopWorker", note="", requested_by="owner",
                       requested_at=time.time(), expires_at=time.time() + 600)
    session_moves.append_held("gone-elsewhere", {"id": "held-1", "source": "user", "prompt": "one"})
    submit = AsyncMock()
    with patch("app.network.control.owner_of",
               side_effect=lambda session: "dev-gaming" if session["id"] == "gone-elsewhere" else None), \
            patch("app.network.control.submit_turn", submit):
        assert await sh.resume_queued() == 0
        # The held message is sent in the background, kept until it is.
        assert await _settle(lambda: not sh._tasks)
    assert session_moves.list_all() == []
    assert sh.pending_for("deleted") is None and sh.pending_for("gone-elsewhere") is None
    # The move had finished: its held message goes to the new owner.
    assert submit.await_args.args == ("dev-gaming", "gone-elsewhere")
    assert submit.await_args.kwargs["prompt"] == "one"


async def test_rule5_the_legacy_file_note_still_ends_the_queued_state():
    import json
    sh._store_path().write_text(json.dumps({"s1": {"worker": "DesktopWorker", "by": "owner"}}))
    _chat()
    with patch.object(sh, "_record", AsyncMock()) as record:
        assert await sh.announce_dropped() == 1
    assert record.await_args.args[2]["status"] == "cancelled"
    assert not sh._store_path().exists()


async def test_rule6_a_move_waits_at_most_ten_minutes_then_runs_messages_here():
    _chat()
    assert sh.IDLE_TIMEOUT_S == 600
    state = {"running": True, "tasks": ["Build"], "queued": 0, "wake": False}
    move = AsyncMock()
    with patch.object(sh, "busy_state", return_value=state), patch.object(sh, "POLL_S", 0.01), \
            patch.object(sh, "_open_prompt", return_value=False), \
            patch.object(sh, "_record", AsyncMock()) as record, \
            patch("app.api.sessions.move_session_to", move):
        await sh.queue_move("s1", "DesktopWorker")
        sh.hold("s1", "user", {"prompt": "one", "profile_id": "default"})
        pending = sh.pending_for("s1")
        assert pending.expires_at == pytest.approx(pending.requested_at + 600)
        assert not await _settle(lambda: record.await_args.args[2]["status"] == "timeout", rounds=5)
        pending.expires_at = time.time()  # ten minutes pass
        assert await _settle(lambda: record.await_args.args[2]["status"] == "timeout")
    move.assert_not_awaited()
    assert record.await_args.args[1] == ("Move to DesktopWorker cancelled: this chat was still busy after 10 minutes. "
                                         "Still running: the turn and Build. Your message was sent here.")
    assert record.await_args.args[2]["still"] == "the turn and Build"
    assert _queued_prompts() == ["one"]
    assert sh.pending_for("s1") is None and not sh.holds("s1")


async def test_rule6_a_restart_after_the_time_limit_cancels_and_sends_here():
    from app.db import session_moves
    _chat()
    session_moves.save("s1", target_id="dev-gaming", label="DesktopWorker", note="", requested_by="owner",
                       requested_at=time.time() - 700, expires_at=time.time() - 100)
    session_moves.append_held("s1", {"id": "held-1", "source": "user", "prompt": "one", "profile_id": "default"})
    with patch.object(sh, "busy_state", return_value={"running": False, "tasks": [], "queued": 0, "wake": False}), \
            patch.object(sh, "_record", AsyncMock()) as record:
        assert await sh.resume_queued() == 0
    assert record.await_args.args[2]["status"] == "timeout"
    assert _queued_prompts() == ["one"]
    assert session_moves.get("s1") is None


# ---------------------------------------------------------------------------
# Review of #1954: failure paths of the move and of the held messages.
# ---------------------------------------------------------------------------

GAMING_NEW = {"device_id": "dev-gaming", "device_name": "DesktopWorker", "capabilities": {"move_wakes": 1}}
GAMING_OLD = {"device_id": "dev-gaming", "device_name": "DesktopWorker", "capabilities": {"git_resume": 1}}


def _held_row(*prompts):
    from app.db import session_moves
    session_moves.save("s1", target_id="dev-gaming", label="DesktopWorker", note="", requested_by="owner",
                       requested_at=time.time(), expires_at=time.time() + 600)
    for number, prompt in enumerate(prompts, 1):
        session_moves.append_held("s1", {"id": f"held-{number}", "source": "user", "prompt": prompt,
                                         "profile_id": "default"})


def _new_worker(lost_replies):
    """``control.call`` as the new worker answers it. This test's database plays
    that worker: the real ``control._turns`` takes each send, and the first
    ``lost_replies`` replies are lost after it did."""
    from app.network import control
    sends = []

    async def call(device, action, body, **kwargs):
        if action != "turns":
            raise control.ControlRefused("Unknown move operation")
        sends.append(body)
        reply = await control._turns(body, "dev-unraid")
        if len(sends) <= lost_replies:
            raise control.MaybeApplied("DesktopWorker did not answer in time. It may still have been applied.")
        return reply
    return call, sends


async def test_a_held_message_whose_reply_was_lost_runs_exactly_once():
    """F1: the new worker took the message but its reply timed out."""
    from app.db import session_moves
    _chat()
    _held_row("one", "two")
    call, sends = _new_worker(lost_replies=1)
    with patch("app.network.control.call", call), patch("app.network.runners.find", return_value=GAMING_NEW), \
            patch.object(sh, "FORWARD_RETRY_S", 0), patch.object(sh, "_record", AsyncMock()) as record:
        await sh.deliver_held("s1", "dev-gaming", "DesktopWorker")
    # "one" was sent twice (its first reply was lost) but is queued once.
    assert [body["prompt"] for body in sends] == ["one", "one", "two"]
    assert sends[0]["command_id"] == sends[1]["command_id"] == "held-1"
    assert _queued_prompts() == ["one", "two"]
    assert session_moves.get("s1") is None
    record.assert_not_awaited()


async def test_an_older_worker_gets_a_held_message_once_and_the_chat_says_it_was_not_confirmed():
    """F1: a worker that cannot drop a repeat is never sent the message twice."""
    _chat()
    _held_row("one", "two")
    call, sends = _new_worker(lost_replies=1)
    with patch("app.network.control.call", call), patch("app.network.runners.find", return_value=GAMING_OLD), \
            patch.object(sh, "FORWARD_RETRY_S", 0), patch.object(sh, "_record", AsyncMock()) as record:
        await sh.deliver_held("s1", "dev-gaming", "DesktopWorker")
    assert [body["prompt"] for body in sends] == ["one", "two"]
    assert _queued_prompts() == ["one", "two"]
    assert record.await_args.args[1] == ("DesktopWorker did not confirm 1 of your messages: “one”. "
                                         "Check there before sending them again.")
    assert record.await_args.args[2]["unconfirmed"] == 1


async def _crash_while_sending_the_first_held_message():
    """The worker dies while the first of two held messages is on its way."""
    import asyncio
    from app.db import session_moves
    _chat()
    started = asyncio.Event()

    async def hang(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()
    sh.request("s1", "DesktopWorker")
    sh.hold("s1", "user", {"prompt": "one", "profile_id": "default"})
    sh.hold("s1", "user", {"prompt": "two", "profile_id": "default"})
    with patch.object(sh, "_busy", return_value=False), patch.object(sh, "_open_prompt", return_value=False), \
            patch.object(sh, "_record", AsyncMock()), \
            patch("app.api.sessions.move_session_to", AsyncMock()), \
            patch("app.network.control.submit_turn", hang):
        task = asyncio.get_running_loop().create_task(sh.run_pending("s1"))
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()  # the process dies here
        with pytest.raises(asyncio.CancelledError):
            await task
    sh._delivering.clear()
    held = session_moves.get("s1")["held"]
    assert [entry["prompt"] for entry in held] == ["one", "two"]
    return [entry["id"] for entry in held]


async def _boot_and_deliver(found):
    from app.db import session_moves
    submit = AsyncMock()
    with patch("app.network.control.owner_of", return_value="dev-gaming"), \
            patch("app.network.runners.find", return_value=found), \
            patch("app.network.control.submit_turn", submit), patch.object(sh, "_record", AsyncMock()) as record:
        assert await sh.resume_queued() == 0
        assert await _settle(lambda: not sh._tasks)
    assert session_moves.get("s1") is None
    return submit, record


async def test_a_crash_between_the_move_and_the_held_messages_loses_nothing():
    """F2: the worker dies while it sends the held messages; the next boot sends them."""
    ids = await _crash_while_sending_the_first_held_message()
    submit, record = await _boot_and_deliver(GAMING_NEW)
    # The one that was on its way goes again with its id: the new worker drops a repeat.
    assert [call.kwargs["prompt"] for call in submit.await_args_list] == ["one", "two"]
    assert [call.kwargs["command_id"] for call in submit.await_args_list] == ids
    record.assert_not_awaited()


async def test_after_a_crash_mid_send_an_older_worker_is_not_sent_the_message_again():
    """A worker that cannot drop a repeat may already have the one on its way: named, not resent."""
    await _crash_while_sending_the_first_held_message()
    submit, record = await _boot_and_deliver(GAMING_OLD)
    assert [call.kwargs["prompt"] for call in submit.await_args_list] == ["two"]
    assert record.await_args.args[1] == ("DesktopWorker did not confirm 1 of your messages: “one”. "
                                         "Check there before sending them again.")
    assert record.await_args.args[2]["count"] == 0 and record.await_args.args[2]["unconfirmed"] == 1


async def test_another_restart_while_the_rest_waits_for_a_retry_still_names_the_unconfirmed_one():
    """The message not sent again stays held, marked, until the chat is told."""
    import asyncio
    from app.db import session_moves
    from app.network import control
    await _crash_while_sending_the_first_held_message()
    tried = asyncio.Event()

    async def unreachable(*args, **kwargs):
        tried.set()
        raise control.RunnerUnreachable("Couldn't reach DesktopWorker")
    with patch("app.network.control.owner_of", return_value="dev-gaming"), \
            patch("app.network.runners.find", return_value=GAMING_OLD), \
            patch("app.network.control.submit_turn", unreachable), patch.object(sh, "FORWARD_RETRY_S", 30), \
            patch.object(sh, "_record", AsyncMock()) as record:
        await sh.resume_queued()
        await asyncio.wait_for(tried.wait(), 5)
        # The failed send is settled (its mark cleared) and "two" waits for its retry.
        assert await _settle(lambda: not any(entry.get(sh.ATTEMPTED_KEY) for entry in session_moves.get("s1")["held"]
                                             if entry["prompt"] == "two"))
        for task in list(sh._tasks):
            task.cancel()  # the process dies again while "two" waits for its retry
        assert await _settle(lambda: not sh._tasks)
    record.assert_not_awaited()
    sh._delivering.clear()
    held = session_moves.get("s1")["held"]
    assert [entry["prompt"] for entry in held] == ["one", "two"]
    assert held[0].get(sh.ATTEMPTED_KEY) and not held[1].get(sh.ATTEMPTED_KEY)
    submit, record = await _boot_and_deliver(GAMING_OLD)
    assert [call.kwargs["prompt"] for call in submit.await_args_list] == ["two"]
    assert record.await_args.args[1] == ("DesktopWorker did not confirm 1 of your messages: “one”. "
                                         "Check there before sending them again.")


async def test_held_messages_the_new_worker_never_takes_after_a_restart_are_named():
    """F2: a boot-time delivery that fails says so in the chat, never silently."""
    from app.network import control
    _chat()
    _held_row("one")
    with patch("app.network.control.owner_of", return_value="dev-gaming"), \
            patch("app.network.control.submit_turn", AsyncMock(side_effect=control.ControlRefused("Unknown session"))), \
            patch.object(sh, "_record", AsyncMock()) as record:
        await sh.resume_queued()
        assert await _settle(lambda: not sh._tasks)
    assert record.await_args.args[2]["status"] == "held_failed"
    assert "“one”" in record.await_args.args[1]


async def test_a_cancel_racing_the_start_of_the_move_is_refused():
    """F6: from the moment the wait ends, a cancel or a second move is refused,
    and new messages are still held."""
    import threading
    _chat()
    gate, entered = threading.Event(), threading.Event()
    checks = []

    def open_prompt(session_id):
        checks.append(session_id)
        if len(checks) > 1:  # the check as the move starts (the first is queue_move's)
            entered.set()
            gate.wait(5)
        return False
    move = AsyncMock()
    with patch.object(sh, "_busy", return_value=False), patch.object(sh, "_open_prompt", open_prompt), \
            patch.object(sh, "_record", AsyncMock()) as record, \
            patch("app.api.sessions.move_session_to", move), \
            patch("app.network.control.submit_turn", AsyncMock()):
        await sh.queue_move("s1", "DesktopWorker")
        assert await _settle(entered.is_set)
        try:
            with pytest.raises(ValueError, match="has already started"):
                await sh.cancel_move("s1")
            with pytest.raises(ValueError, match="already queued"):
                await sh.queue_move("s1", "DesktopWorker")
            assert sh.holds("s1")
        finally:
            gate.set()
        assert await _settle(lambda: move.await_count == 1 and "s1" not in sh._running)
    statuses = [call.args[2]["status"] for call in record.await_args_list]
    assert "cancelled" not in statuses and "moved" in statuses


async def test_rule2_after_an_ambiguous_move_failure_held_messages_follow_the_new_owner():
    """F3: the move raised, but the new worker had committed it."""
    _chat()
    committed = []

    async def move(*args):
        committed.append(True)
        raise HTTPException(504, "DesktopWorker did not answer in time")
    submit = AsyncMock()
    sh.request("s1", "DesktopWorker")
    sh.hold("s1", "user", {"prompt": "one", "profile_id": "default"})
    with patch.object(sh, "_busy", return_value=False), patch.object(sh, "_open_prompt", return_value=False), \
            patch.object(sh, "_record", AsyncMock()) as record, \
            patch("app.api.sessions.move_session_to", move), \
            patch("app.network.control.owner_of", side_effect=lambda session: "dev-gaming" if committed else None), \
            patch("app.network.control.submit_turn", submit):
        outcome = await sh.run_pending("s1")
    assert outcome.startswith("Handed off to DesktopWorker")
    assert submit.await_args.args == ("dev-gaming", "s1") and submit.await_args.kwargs["prompt"] == "one"
    assert _queued_prompts() == []
    assert [call.args[2]["status"] for call in record.await_args_list] == ["started", "moved"]


async def test_the_outcome_is_recorded_on_the_worker_that_now_runs_the_chat():
    """F7: the old worker's rows do not reach the chat on the new one."""
    call = AsyncMock(return_value={"recorded": True})
    result = sh.request("s1", "DesktopWorker")
    with patch.object(sh, "_busy", return_value=False), patch.object(sh, "_open_prompt", return_value=False), \
            patch.object(sh, "_record", AsyncMock()) as record, \
            patch("app.api.sessions.move_session_to", AsyncMock()), \
            patch("app.db.database.get_session", return_value={"id": "s1"}), \
            patch("app.network.control.call", call):
        await sh.run_pending("s1")
    # DesktopWorker has not reported its capabilities: no resume, and the row says so (#2012).
    call.assert_awaited_once_with("dev-gaming", "session-move", {
        "session_id": "s1", "op": "note",
        "content": ("Handed off to DesktopWorker. Open this chat there to continue on the same branch. DesktopWorker has "
                    "not reported that it can resume it by itself: send a message there."),
        "data": {"status": "moved", "worker": "DesktopWorker", "resume": "unknown",
                 "handoff_id": result["handoff_id"]}})
    assert [c.args[2]["status"] for c in record.await_args_list] == ["started"]


async def test_the_note_operation_records_the_old_owners_row_here():
    from types import SimpleNamespace
    from app.network import control, engine
    context = SimpleNamespace(member=lambda device: SimpleNamespace(kind="worker", status="active"))
    with patch.object(engine, "require_context", return_value=context), \
            patch.object(control, "_require_owned", return_value={"id": "s1"}), \
            patch.object(sh, "_record", AsyncMock()) as record:
        await sh.handle_control({"session_id": "s1", "op": "note", "content": "Handed off to DesktopWorker.",
                                 "data": {"status": "moved", "worker": "DesktopWorker", "other": "x"}}, "dev-unraid")
        record.assert_awaited_once_with("s1", "Handed off to DesktopWorker.", {"status": "moved", "worker": "DesktopWorker"})
        # #2012: the resume plan and a refused resume reach the new owner's chat.
        await sh.handle_control({"session_id": "s1", "op": "note", "content": "Could not continue.",
                                 "data": {"status": "resume_failed", "worker": "DesktopWorker", "reason": "x",
                                          "resume": "send"}}, "dev-unraid")
        assert record.await_args.args[2] == {"status": "resume_failed", "worker": "DesktopWorker", "reason": "x",
                                             "resume": "send"}
        with pytest.raises(ValueError, match="Unknown hand-off note"):
            await sh.handle_control({"session_id": "s1", "op": "note", "content": "x",
                                     "data": {"status": "queued"}}, "dev-unraid")


@pytest.mark.parametrize("moving", [False, True])
def test_rule3_a_held_message_supersedes_wakes_only_before_transfer(moving):
    """Held input can unblock a queued wake wait, not an in-flight transfer."""
    from app.core import turn_manager
    from app.db import wakeups
    _chat()
    wakeups.create_wakeup(id="w-soon", session_id="s1", prompt="check CI", fire_at=time.time() + 30)
    sh.request("s1", "DesktopWorker")
    if moving:
        pending = sh._pending.pop("s1")
        sh._waiting["s1"] = pending
        assert sh._claim("s1", pending)
    held = turn_manager._submit_blocking("s1", "user", prompt="new plan", profile_id="default")
    assert held.startswith(sh.HELD_PREFIX)
    wakes = wakeups.get_session_wakeups("s1")
    assert [row["id"] for row in wakes] == (["w-soon"] if moving else [])
    if not moving:
        sh.cancel("s1")


class _SendsOnExit:
    """``lock``, but the first time it is left ``send`` runs (another thread's send)."""

    def __init__(self, lock, send):
        self.lock, self.send, self.sent = lock, send, False

    def __enter__(self):
        return self.lock.__enter__()

    def __exit__(self, *exc):
        result = self.lock.__exit__(*exc)
        if not self.sent:
            self.sent = True
            self.send()
        return result


@pytest.mark.parametrize("moment", ["after the cancel", "during the release"])
def test_a_message_sent_while_a_cancel_releases_the_held_ones_runs_after_them(moment):
    """N2: between the cancel and the release a newer message must not be
    queued ahead of the older held ones."""
    import threading
    from app.core import turn_manager
    from app.db import session_moves
    _chat()
    sh.request("s1", "DesktopWorker")
    assert turn_manager._submit_blocking("s1", "user", prompt="older", profile_id="default").startswith(
        sh.HELD_PREFIX)
    sender = []

    def send():
        # The person sends again; it waits at most 0.5 s for the cancel.
        thread = threading.Thread(target=turn_manager._submit_blocking, args=("s1", "user"),
                                  kwargs={"prompt": "newer", "profile_id": "default"})
        sender.append(thread)
        thread.start()
        thread.join(0.5)
    if moment == "after the cancel":
        patcher = patch.object(sh, "_state_lock", _SendsOnExit(sh._state_lock, send))
    else:
        original_take = session_moves.take

        def take(session_id):
            send()
            return original_take(session_id)
        patcher = patch.object(session_moves, "take", take)
    with patcher:
        assert sh.cancel("s1")
    sender[0].join(5)
    assert _queued_prompts() == ["older", "newer"]


async def test_a_cancel_landing_as_the_wait_ends_stops_the_move():
    """N7: the cancel comes after the last busy check but before the move starts."""
    _chat()
    sh.request("s1", "DesktopWorker")

    def busy(session_id):
        sh.cancel(session_id)
        return False
    move = AsyncMock()
    with patch.object(sh, "_busy", busy), patch("app.api.sessions.move_session_to", move), \
            patch.object(sh, "_record", AsyncMock()) as record:
        assert await sh.run_pending("s1") is None
    move.assert_not_awaited()
    record.assert_not_awaited()
    assert sh.pending_for("s1") is None


async def test_a_peers_note_is_kept_to_a_bounded_size():
    """N6: another worker's note cannot write an unbounded row here."""
    from types import SimpleNamespace
    from app.network import control, engine
    context = SimpleNamespace(member=lambda device: SimpleNamespace(kind="worker", status="active"))
    with patch.object(engine, "require_context", return_value=context), \
            patch.object(control, "_require_owned", return_value={"id": "s1"}), \
            patch.object(sh, "_record", AsyncMock()) as record:
        await sh.handle_control({"session_id": "s1", "op": "note", "content": "Could not send.",
                                 "data": {"status": "held_failed", "messages": ["x" * 100_000] * 1000}},
                                "dev-unraid")
        kept = record.await_args.args[2]["messages"]
        assert len(kept) == sh.NOTE_MESSAGES and {len(text) for text in kept} == {sh.NOTE_MESSAGE_CHARS}
        with pytest.raises(ValueError, match="too large"):
            await sh.handle_control({"session_id": "s1", "op": "note", "content": "x",
                                     "data": {"status": "moved", "worker": "w" * 200_000}}, "dev-unraid")


async def test_large_non_ascii_undelivered_note_is_recorded_on_the_new_worker():
    """#1964: drive failed delivery, its peer note, and the receiving recorder."""
    from types import SimpleNamespace
    from app.network import control, engine
    _chat()
    prompts = ["漢字" * 1000] * 50
    _held_row(*prompts)
    context = SimpleNamespace(member=lambda device: SimpleNamespace(kind="worker", status="active"))
    notes = []

    async def receive_note(device, action, body, **kwargs):
        assert device == "dev-gaming" and action == "session-move"
        notes.append(body)
        return await sh.handle_control(body, "dev-unraid")

    with patch.object(control, "submit_turn", AsyncMock(side_effect=control.ControlRefused("refused"))), \
            patch.object(control, "call", receive_note), \
            patch.object(control, "_require_owned", return_value={"id": "s1"}), \
            patch.object(engine, "require_context", return_value=context), \
            patch.object(sh, "_record", AsyncMock()) as record, \
            patch.object(sh, "_notify", AsyncMock()) as notify:
        await sh.deliver_held("s1", "dev-gaming", "DesktopWorker")
    assert len(notes) == 1 and len(notes[0]["content"]) > 8000
    record.assert_awaited_once()
    sid, content, data = record.await_args.args
    assert sid == "s1" and len(content) == 8000 and content.endswith("…")
    assert data["count"] == 50 and data["messages"] == prompts
    notify.assert_not_awaited()


async def test_held_messages_of_a_legacy_archived_chat_are_sent_not_dropped():
    """Legacy archive state must not discard messages held during a move."""
    from app.db.base import get_db
    _chat()
    sh.request("s1", "DesktopWorker")
    sh.hold("s1", "user", {"prompt": "one", "profile_id": "default"})
    with get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET status='archived' WHERE id=%s", ("s1",))
    with patch.object(sh, "_record", AsyncMock()) as record, \
            patch("app.services.notification_service.emit_notification", AsyncMock()) as notify:
        handoff_id = sh.pending_for("s1").handoff_id
        assert await sh.cancel_move("s1") == {"cancelled": True, "handoff_id": handoff_id}
    record.assert_awaited_once()
    assert record.await_args.args[1] == "Queued move to DesktopWorker cancelled. Your message was sent here."
    assert record.await_args.args[2]["status"] == "cancelled"
    notify.assert_not_awaited()
    assert _queued_prompts() == ["one"]


def test_the_agent_cannot_replace_a_queued_move():
    """F10: request() refuses a move to another worker while one is queued."""
    directory = {"runners": DIRECTORY["runners"] + [
        {"device_id": "dev-mac", "device_name": "Mac", "online": True, "is_self": False}]}
    with patch.object(sh, "_workers", return_value=directory):
        sh.request("s1", "DesktopWorker", "first")
        with pytest.raises(ValueError, match="A move to DesktopWorker is already queued"):
            sh.request("s1", "Mac")
        again = sh.request("s1", "DesktopWorker", "second")
    assert again["queued"] and "already queued" in again["message"]
    assert sh.pending_for("s1").note == "first"


async def test_rule6_a_restart_keeps_the_original_ten_minute_limit():
    """The limit runs from when the move was queued, not from the restart."""
    from app.db import session_moves
    _chat()
    now = time.time()
    session_moves.save("s1", target_id="dev-gaming", label="DesktopWorker", note="", requested_by="owner",
                       requested_at=now - 599.5, expires_at=now + 0.5)
    session_moves.append_held("s1", {"id": "held-1", "source": "user", "prompt": "one", "profile_id": "default"})
    state = {"running": True, "tasks": [], "queued": 0, "wake": False}
    with patch.object(sh, "busy_state", return_value=state), patch.object(sh, "POLL_S", 0.01), \
            patch.object(sh, "_record", AsyncMock()) as record:
        assert await sh.resume_queued() == 1
        assert sh.pending_for("s1").expires_at == pytest.approx(now + 0.5)
        assert await _settle(lambda: record.await_count and record.await_args.args[2]["status"] == "timeout",
                             rounds=300)
    assert _queued_prompts() == ["one"]


# ---------------------------------------------------------------------------
# #2012: an agent's hand-off resumes the chat on the new worker.
# ---------------------------------------------------------------------------

GAMING_RESUME = {"device_id": "dev-gaming", "device_name": "DesktopWorker", "capabilities": {"move_wakes": 2}}
UNRAID_ROW = {"device_id": "dev-unraid", "device_name": "ServerWorker", "capabilities": {"move_wakes": 2}}


def _runners(gaming):
    return lambda device: {"dev-gaming": gaming, "dev-unraid": UNRAID_ROW}.get(device)


def _gaming():
    """``control.call`` as DesktopWorker answers it; this test's database plays it."""
    from app.network import control
    turns_sent, notes = [], []

    async def call(device, action, body, **kwargs):
        if action == "session-move" and body.get("op") == "note":
            notes.append(body)
            return {"recorded": True}
        if action == "turns":
            turns_sent.append(body)
            return await control._turns(body, "dev-unraid")
        raise control.ControlRefused("Unknown move operation")
    return call, turns_sent, notes


def _queued(session_id="s1"):
    from app.db import turns
    return [(turn["source"], turn["prompt"]) for turn in turns.get_queued_turns(session_id)]


def _moving(gaming, call, move=None):
    """Patches for a move to DesktopWorker that lands, seen from ServerWorker."""
    from contextlib import ExitStack
    from types import SimpleNamespace
    stack = ExitStack()
    stack.enter_context(patch.object(sh, "_busy", return_value=False))
    stack.enter_context(patch.object(sh, "_open_prompt", return_value=False))
    stack.enter_context(patch.object(sh, "FORWARD_RETRY_S", 0))
    stack.enter_context(patch("app.api.sessions.move_session_to", move or AsyncMock()))
    stack.enter_context(patch("app.network.runners.find", side_effect=_runners(gaming)))
    from app.network.engine import BOOTSTRAP_SYNCING
    # Routing-only network double: membership writes are locally pending.
    context = SimpleNamespace(device_id="dev-unraid", bootstrap_state=BOOTSTRAP_SYNCING,
                              member=lambda device: SimpleNamespace(kind="worker", status="active"))
    stack.enter_context(patch("app.network.engine.context", return_value=context))
    stack.enter_context(patch("app.network.control.call", call))
    stack.enter_context(patch("fluid.context.time_awareness.absolute_time", return_value="2026-11-09 12:00:00 UTC +0000 (UTC)"))
    return stack


RESUME_PROMPT = ("[hand-off] Moved from ServerWorker to DesktopWorker, as you requested with HandOffSession. At 2026-11-09 12:00:00 UTC +0000 (UTC). Your hand-off note: "
                 "tests pass; next: wire the UI Your whole conversation moved with you: carry on from your "
                 "last step. Processes, servers and browser sessions on the old worker did not move, so "
                 "check the current state (git status and log in a checkout) before relying on it. Judge "
                 "what is left against the owner's request, not your last message. Do not redo finished "
                 "steps or invent new work; if nothing is left, say so in one line.")


async def test_2012_an_agent_hand_off_resumes_the_chat_there_with_its_note():
    """(a) No held messages: exactly one resume turn, carrying the note."""
    from app.db import session_moves
    _chat()
    call, turns_sent, notes = _gaming()
    result = sh.request("s1", "DesktopWorker", "tests pass; next: wire the UI")
    with _moving(GAMING_RESUME, call), patch.object(sh, "_record", AsyncMock()) as record:
        outcome = await sh.run_pending("s1")
    assert outcome == "Handed off to DesktopWorker. This chat continues there on the same branch."
    assert [body["data"] for body in notes] == [{"status": "moved", "worker": "DesktopWorker", "resume": "send",
                                                  "handoff_id": result["handoff_id"]}]
    assert [c.args[2]["status"] for c in record.await_args_list] == ["started"]
    assert len(turns_sent) == 1
    body = turns_sent[0]
    assert body["source"] == "wakeup" and body["prompt"] == RESUME_PROMPT
    assert body["profile_id"] == "default" and "owner_send" not in body
    assert body["command_id"].startswith(sh.RESUME_COMMAND_PREFIX)
    assert body["payload"] == {sh.RESUME_PAYLOAD: {"from": "ServerWorker", "note": "tests pass; next: wire the UI",
                                                "handoff_id": result["handoff_id"]}}
    assert _queued() == [("wakeup", RESUME_PROMPT)]
    assert session_moves.get("s1") is None


async def test_2012_held_messages_go_first_then_the_resume():
    """(b) The owner's held messages run before the resume, in order."""
    _chat()
    call, turns_sent, _notes = _gaming()
    result = sh.request("s1", "DesktopWorker", "tests pass; next: wire the UI")
    sh.hold("s1", "user", {"prompt": "one", "profile_id": "default"})
    sh.hold("s1", "queue", {"prompt": "two", "profile_id": "default"})
    with _moving(GAMING_RESUME, call), patch.object(sh, "_record", AsyncMock()):
        await sh.run_pending("s1")
    assert [body["prompt"] for body in turns_sent] == ["one", "two", RESUME_PROMPT]
    assert _queued() == [("user", "one"), ("queue", "two"), ("wakeup", RESUME_PROMPT)]
    from app.db import database
    assert database.get_session("s1")["is_active"]


async def test_2012_the_owners_own_move_of_an_idle_chat_gets_no_resume():
    """(c) A move from the worker selector stays as it was: no turn there."""
    _chat()
    call, turns_sent, notes = _gaming()
    move = AsyncMock()
    idle = _Busy()
    idle.idle = True
    with _moving(GAMING_RESUME, call, move), patch.object(sh, "busy_state", idle), \
            patch.object(sh, "_record", AsyncMock()):
        result = await sh.queue_move("s1", "DesktopWorker")
        assert await _settle(lambda: move.await_count and notes)
        assert await _settle(lambda: "s1" not in sh._running)
    assert turns_sent == [] and _queued() == []
    assert notes[0]["content"] == "Handed off to DesktopWorker. Open this chat there to continue on the same branch."
    assert notes[0]["data"] == {"status": "moved", "worker": "DesktopWorker", "handoff_id": result["handoff_id"]}


async def test_2012_a_cancelled_or_failed_hand_off_gets_no_resume():
    """(d) Neither a cancelled nor a failed hand-off resumes anything."""
    _chat()
    call, turns_sent, _notes = _gaming()
    submit = AsyncMock()
    result = sh.request("s1", "DesktopWorker", "halfway")
    assert sh.cancel("s1")
    with _moving(GAMING_RESUME, call), patch("app.network.control.submit_turn", submit), \
            patch.object(sh, "_record", AsyncMock()):
        assert await sh.run_pending("s1") is None
    result = sh.request("s1", "DesktopWorker", "halfway")
    with _moving(GAMING_RESUME, call, AsyncMock(side_effect=HTTPException(409, "DesktopWorker went offline"))), \
            patch("app.network.control.submit_turn", submit), patch.object(sh, "_record", AsyncMock()) as record:
        outcome = await sh.run_pending("s1")
    assert outcome == "Hand-off to DesktopWorker failed: DesktopWorker went offline"
    assert record.await_args.args[2] == {"status": "failed", "worker": "DesktopWorker", "handoff_id": result["handoff_id"]}
    submit.assert_not_awaited()
    # Nothing resumes there; here the agent is told its hand-off failed (#1419).
    assert turns_sent == []
    assert await _settle(lambda: [(source, prompt.split(":")[0]) for source, prompt in _queued()] == [
        ("wakeup", "[hand-off] Your HandOffSession move did not happen")])
    # A pending hand-off cancelled after it was read never resumes either.
    pending = sh.PendingHandoff("dev-gaming", "DesktopWorker", "", time.time(), by="agent")
    pending.cancelled = True
    with patch("app.network.runners.find", side_effect=_runners(GAMING_RESUME)):
        assert sh.resume_plan("s1", pending, "dev-gaming") is None


async def test_2012_a_chat_the_owner_stopped_is_not_resumed():
    """A Stop here before the move ends, or there before the resume lands, wins."""
    from app.core.task_registry import task_registry
    _chat()
    call, turns_sent, notes = _gaming()
    result = sh.request("s1", "DesktopWorker", "halfway")
    task_registry.mark_user_stopped("s1")
    try:
        with _moving(GAMING_RESUME, call), patch.object(sh, "_record", AsyncMock()):
            await sh.run_pending("s1")
        assert turns_sent == []
        assert notes[0]["data"] == {"status": "moved", "worker": "DesktopWorker", "handoff_id": result["handoff_id"]}
        # The new worker drops a resume that reaches a chat stopped there.
        from app.network import control
        resume = {"session_id": "s1", "source": "wakeup", "prompt": "resume", "profile_id": "default",
                  "payload": {sh.RESUME_PAYLOAD: {"from": "ServerWorker", "note": ""}}, "command_id": "handoff-resume-1"}
        reply = await control._turns(resume, "dev-unraid")
        assert reply["dropped"] == "stopped" and reply["turn_id"] is None
        assert _queued() == []
        # Any other forwarded turn is unaffected by this rule.
        assert not sh.drop_resume("s1", {"forwarded_by_device": "dev-unraid"})
    finally:
        task_registry.clear_user_stop("s1")


async def test_2012_an_older_or_silent_new_worker_degrades_and_the_outcome_says_so():
    """(e) No resume capability there: the move still lands, as before, with a note why."""
    expected = {
        "unsupported": (GAMING_NEW, ("Handed off to DesktopWorker. Open this chat there to continue on the same "
                                     "branch. DesktopWorker runs an older version that cannot resume it by itself: "
                                     "send a message there.")),
        "unknown": ({"device_id": "dev-gaming", "device_name": "DesktopWorker"},
                    ("Handed off to DesktopWorker. Open this chat there to continue on the same branch. DesktopWorker has "
                     "not reported that it can resume it by itself: send a message there.")),
    }
    for plan, (gaming, text) in expected.items():
        sh._pending.clear()
        _chat(f"s-{plan}")
        call, turns_sent, notes = _gaming()
        result = sh.request(f"s-{plan}", "DesktopWorker", "halfway")
        with _moving(gaming, call), patch.object(sh, "_record", AsyncMock()):
            outcome = await sh.run_pending(f"s-{plan}")
        assert outcome == text
        assert notes[0]["data"] == {"status": "moved", "worker": "DesktopWorker", "resume": plan,
                                    "handoff_id": result["handoff_id"]}
        assert turns_sent == [] and _queued(f"s-{plan}") == []


async def test_2012_a_resume_whose_reply_was_lost_or_resent_after_a_restart_runs_once():
    """The resume reuses one command_id, so the new worker drops every repeat."""
    from app.db import session_moves
    from app.network import control
    _chat()
    sends = []

    async def call(device, action, body, **kwargs):
        if action == "session-move":
            return {"recorded": True}
        sends.append(body)
        with patch("app.network.control.owner_of", return_value=None):  # DesktopWorker owns it there
            reply = await control._turns(body, "dev-unraid")
        if len(sends) == 1:
            raise control.MaybeApplied("DesktopWorker did not answer in time. It may still have been applied.")
        return reply
    result = sh.request("s1", "DesktopWorker", "halfway")
    with _moving(GAMING_RESUME, call), patch.object(sh, "_record", AsyncMock()):
        await sh.run_pending("s1")
    assert len(sends) == 2 and sends[0]["command_id"] == sends[1]["command_id"]
    assert [source for source, _prompt in _queued()] == ["wakeup"]
    # The process died after the resume landed but before the row was cleared:
    # the next boot resends it and the new worker drops the repeat.
    session_moves.save("s1", target_id="dev-gaming", label="DesktopWorker", note="halfway", requested_by="agent",
                       requested_at=time.time(), expires_at=time.time() + 600,
                       handoff_id=result["handoff_id"])
    with _moving(GAMING_RESUME, call), patch("app.network.control.owner_of", return_value="dev-gaming"), \
            patch.object(sh, "_record", AsyncMock()) as record:
        assert await sh.resume_queued() == 0
        assert await _settle(lambda: not sh._tasks)
    assert len(sends) == 3 and sends[2]["command_id"] == sends[0]["command_id"]
    assert [source for source, _prompt in _queued()] == ["wakeup"]
    assert session_moves.get("s1") is None
    record.assert_not_awaited()


async def test_2012_a_resume_the_new_worker_refuses_is_reported_there():
    from app.network import control
    _chat()
    notes = []

    async def call(device, action, body, **kwargs):
        if action == "session-move":
            notes.append(body)
            return {"recorded": True}
        raise control.ControlRefused("This chat is archived")
    result = sh.request("s1", "DesktopWorker", "halfway")
    with _moving(GAMING_RESUME, call), patch.object(sh, "_record", AsyncMock()):
        await sh.run_pending("s1")
    assert notes[-1]["content"] == ("Could not continue this chat on DesktopWorker (This chat is archived). "
                                    "Send a message there to continue.")
    assert notes[-1]["data"] == {"status": "resume_failed", "worker": "DesktopWorker", "reason": "This chat is archived",
                                 "handoff_id": result["handoff_id"]}


# ---------------------------------------------------------------------------
# #1416: the queued result names what holds the move besides the calling turn.
# ---------------------------------------------------------------------------

def test_1416_a_queued_hand_off_names_the_background_work_holding_it():
    from app.core.task_registry import task_registry
    _chat()
    task_registry.start_task("s1", "rev-1", "agent", "Review the PR", tool_use_id="rev-1")
    task_registry.start_task("s1", "ci-1", "shell", "Watch CI", tool_use_id="ci-1")
    try:
        # The calling turn itself is always running; it is not named.
        with patch("app.core.streaming_status.has_active_run", return_value=True):
            queued = sh.request("s1", "DesktopWorker")
            again = sh.request("s1", "DesktopWorker")
    finally:
        task_registry.clear_session("s1")
    for result in (queued, again):
        # Both tasks can start in the same clock tick (Windows), so either order is fine.
        assert re.search(r"Held by 2 background tasks: (Watch CI, Review the PR|Review the PR, Watch CI)\.",
                         result["message"]), result["message"]
        assert "at most 10 minutes" in result["message"]
        assert "the turn" not in result["message"].split("Held by")[1]
    assert queued["message"].startswith("Hand-off to DesktopWorker is queued.")
    assert again["message"].startswith("Hand-off to DesktopWorker is already queued.")


def test_a_queued_hand_off_does_not_ask_for_a_wrap_up_summary():
    """A summary written as the last message before the move reads as finished
    work on the new worker, so the result says the conversation moves instead."""
    _chat()
    with patch("app.core.streaming_status.has_active_run", return_value=True):
        result = sh.request("s1", "DesktopWorker")
    assert "do not summarize the work, your whole conversation moves with you" in result["message"]
    assert "short summary" not in result["message"]


def test_1416_a_queued_hand_off_says_when_nothing_else_holds_it():
    _chat()
    with patch("app.core.streaming_status.has_active_run", return_value=True):
        result = sh.request("s1", "DesktopWorker")
    assert "Nothing else holds it now." in result["message"]
    assert "Held by" not in result["message"]


# ---------------------------------------------------------------------------
# #1419: an agent's hand-off that ends here without moving is reported back to
# the agent in one wake-up turn, after the held messages.
# ---------------------------------------------------------------------------

def _queued_rows(session_id="s1"):
    from app.db import turns
    return turns.get_queued_turns(session_id)


def _notices(session_id="s1"):
    return [turn for turn in _queued_rows(session_id) if (turn.get("payload") or {}).get(sh.FAILED_PAYLOAD)]


async def _notice_runs():
    """The notice is an ordinary wake-up: wait for its timer to queue its turn."""
    assert await _settle(lambda: len(_notices()) == 1)
    return _notices()[0]


async def _agent_move_ends(failure, *, owner=None, archived=False, queued=None):
    """Queue an agent hand-off of s1, call ``queued()``, and let it end by ``failure``."""
    result = sh.request("s1", "DesktopWorker", "halfway")
    if queued:
        queued()
    if failure == "timeout":
        sh.pending_for("s1").expires_at = 1
    with patch.object(sh, "busy_state", return_value={"running": False, "tasks": [], "queued": 0, "wake": False}), \
            patch.object(sh, "_open_prompt", return_value=failure == "open_prompt"), \
            patch.object(sh, "_record", AsyncMock()), \
            patch("app.api.sessions.move_session_to",
                  AsyncMock(side_effect=HTTPException(409, "project isn't checked out on DesktopWorker"))), \
            patch.object(sh, "_owner_now", return_value=owner), \
            patch.object(sh, "_moved", AsyncMock(return_value="Handed off")), \
            patch("app.core.archive_guard.is_archived", return_value=archived):
        await sh.run_pending("s1")
    return result


async def _restart():
    """This worker stops and starts again: its timers and memory are gone."""
    from app.core import wakeup_service
    from app.core.task_registry import task_registry
    for task in list(wakeup_service._timers.values()):
        task.cancel()
    wakeup_service._timers.clear()
    task_registry.clear_user_stop("s1")
    sh._pending.clear(), sh._waiting.clear(), sh._moving.clear(), sh._running.clear()
    with patch.object(sh, "_record", AsyncMock()), \
            patch("app.network.handoff.recover_history_staging", return_value=False), \
            patch("app.network.handoff.recover_revoked_transfers"):
        await sh.on_boot()
    await wakeup_service.rehydrate_pending()


@contextmanager
def _submit_for_notice(decide):
    """Every submit of the notice asks ``decide()``: "real", "none" (refused
    admission, no turn id) or "raise". Covers the sync and the async submit."""
    from app.core import turn_manager
    real_sync, real_async = turn_manager.submit, turn_manager.submit_async

    def _notice(kwargs):
        return str(kwargs.get("command_id") or "").startswith(sh.FAILED_COMMAND_PREFIX)

    def _answer():
        verdict = decide()
        if verdict == "raise":
            raise RuntimeError("database unavailable")
        if verdict == "cancel":  # the process stops while the notice is being submitted
            raise asyncio.CancelledError()
        return verdict

    def _sync(session_id, source, **kwargs):
        if _notice(kwargs) and _answer() == "none":
            return None
        return real_sync(session_id, source, **kwargs)

    async def _async(session_id, source, **kwargs):
        if _notice(kwargs) and _answer() == "none":
            return None
        return await real_async(session_id, source, **kwargs)

    with patch.object(turn_manager, "submit", side_effect=_sync), \
            patch.object(turn_manager, "submit_async", side_effect=_async):
        yield


@contextmanager
def _after_held(prompt, then):
    """Run ``then()`` once, right after the held message ``prompt`` is published here."""
    from app.core import turn_manager
    outer, done = turn_manager.submit, []

    def _submit(session_id, source, **kwargs):
        turn_id = outer(session_id, source, **kwargs)
        if kwargs.get("prompt") == prompt and not done:
            done.append(then())
        return turn_id

    with patch.object(turn_manager, "submit", side_effect=_submit):
        yield


def _never_delivered():
    return "raise"


@pytest.mark.parametrize("failure, reason", [
    ("timeout", "still busy after 10 minutes"),
    ("open_prompt", "Answer or dismiss the open prompt first."),
    ("move", "failed: project isn't checked out on DesktopWorker"),
])
async def test_1419_a_failed_agent_hand_off_starts_one_turn_telling_the_agent(failure, reason):
    _chat()
    result = await _agent_move_ends(failure)
    notice = await _notice_runs()
    assert notice["source"] == "wakeup"
    assert notice["command_id"] == sh.FAILED_COMMAND_PREFIX + result["handoff_id"]
    assert notice["payload"][sh.FAILED_PAYLOAD]["handoff_id"] == result["handoff_id"]
    assert reason in notice["prompt"]
    assert "call HandOffSession again, or tell the owner why you cannot" in notice["prompt"]


async def test_1419_the_notice_runs_after_the_held_messages_and_only_once():
    from app.db import session_moves
    _chat()
    sh.request("s1", "DesktopWorker")
    pending = sh.pending_for("s1")
    session_moves.append_held("s1", {"id": "held-1", "source": "user", "prompt": "one", "profile_id": "default"})
    pending.expires_at = 1
    with patch.object(sh, "busy_state", return_value={"running": True, "tasks": [], "queued": 0, "wake": False}), \
            patch.object(sh, "_record", AsyncMock()):
        await sh.run_pending("s1")
        await _notice_runs()
        # The same failed hand-off ended again (a retry or a restart) adds nothing.
        await sh._end_here("s1", pending, "Hand-off to DesktopWorker failed: again.", release=False)
        await _settle(lambda: False, rounds=20)
    prompts = _queued_prompts()
    assert prompts[0] == "one" and len(prompts) == 2 and "still busy" in prompts[1]


@pytest.mark.parametrize("stop_seq", [0, None])  # None: a row an older build queued
async def test_1419_an_expired_agent_move_found_at_restart_tells_the_agent_once(stop_seq):
    from app.db import session_moves, wakeups
    _chat()
    session_moves.save("s1", target_id="dev-gaming", label="DesktopWorker", note="", requested_by="agent",
                       requested_at=time.time() - 700, expires_at=time.time() - 100, handoff_id="move-1",
                       stop_seq=stop_seq)
    with patch.object(sh, "busy_state", return_value={"running": False, "tasks": [], "queued": 0, "wake": False}), \
            patch.object(sh, "_record", AsyncMock()):
        await sh.resume_queued()
        await sh.resume_queued()
    if stop_seq is None:  # no Stop boundary to place a notice against: none, as before #1419
        await _settle(lambda: False, rounds=20)
        assert _notices() == [] and wakeups.get_session_wakeups("s1") == [] and session_moves.get("s1") is None
        return
    notice = await _notice_runs()
    assert notice["command_id"] == sh.FAILED_COMMAND_PREFIX + "move-1"


@pytest.mark.parametrize("case", ["owner", "stopped", "archived", "moved"])
async def test_1419_no_notice_for_an_owner_move_a_stopped_or_archived_chat_or_a_move_that_landed(case):
    from app.core.task_registry import task_registry
    from app.db import wakeups
    _chat()
    if case == "owner":
        with patch.object(sh, "busy_state", return_value={"running": False, "tasks": [], "queued": 0, "wake": False}), \
                patch.object(sh, "_open_prompt", return_value=False), \
                patch.object(sh, "_record", AsyncMock()), \
                patch("app.api.sessions.move_session_to", AsyncMock(side_effect=HTTPException(409, "offline"))), \
                patch.object(sh, "_owner_now", return_value=None):
            await sh.queue_move("s1", "DesktopWorker")
            assert await _settle(lambda: sh.pending_for("s1") is None and "s1" not in sh._running)
    elif case == "stopped":
        from app.db import turns

        def _stop():  # the owner presses Stop after the agent asked for the move
            turns.read_stop_receipt("s1")
            task_registry.mark_user_stopped("s1")
        try:
            await _agent_move_ends("move", queued=_stop)
        finally:
            task_registry.clear_user_stop("s1")
    elif case == "archived":
        await _agent_move_ends("move", archived=True)  # archived after the move was queued
    else:
        await _agent_move_ends("move", owner="dev-gaming")
    await _settle(lambda: False, rounds=20)
    assert _notices() == [] and wakeups.get_session_wakeups("s1") == []


async def test_1419_a_hand_off_the_agent_cancelled_starts_no_turn():
    from app.db import wakeups
    _chat()
    sh.request("s1", "DesktopWorker")
    pending = sh.pending_for("s1")
    assert sh.cancel("s1")
    await sh._end_here("s1", pending, "Hand-off to DesktopWorker failed: x", release=False)
    assert _notices() == [] and wakeups.get_session_wakeups("s1") == []


@pytest.mark.parametrize("published", ["notice", "held"])
@pytest.mark.parametrize("failure", ["timeout", "move"])
async def test_1419_a_retry_the_moment_a_turn_is_published_queues_a_new_move(failure, published):
    """A claimer may start the notice (or a held message) the instant it is
    inserted, before any kick: HandOffSession there must queue a new move,
    and that move must outlive the end of the failed one."""
    from app.db import session_moves
    _chat()
    retries = []

    def _retry():
        retries.append(sh.request("s1", "DesktopWorker"))

    def _notice_published():
        if published == "notice" and not retries:
            _retry()  # the instant the notice is published
        return "real"

    sh.request("s1", "DesktopWorker")
    if published == "held":
        session_moves.append_held("s1", {"id": "held-1", "source": "user", "prompt": "one", "profile_id": "default"})
    with _submit_for_notice(_notice_published), _after_held("one", _retry):
        first = await _agent_move_ends(failure)
        await _notice_runs()
    [retry] = retries
    assert retry["handoff_id"] != first["handoff_id"]
    assert "is queued" in retry["message"]
    assert sh.pending_for("s1") is not None and sh.pending_for("s1").handoff_id == retry["handoff_id"]
    assert (session_moves.get("s1") or {}).get("handoff_id") == retry["handoff_id"]


async def test_1419_a_held_list_is_sent_here_whole_when_its_first_message_queues_a_new_move():
    """Held messages A and B: A's turn calls HandOffSession the moment A is
    published. B still goes here, as the outcome says, not into the new move."""
    from app.db import session_moves
    _chat()
    retries = []
    sh.request("s1", "DesktopWorker")
    for n, text in enumerate(("one", "two")):
        session_moves.append_held("s1", {"id": f"held-{n}", "source": "user", "prompt": text, "profile_id": "default"})
    with _after_held("one", lambda: retries.append(sh.request("s1", "DesktopWorker"))):
        await _agent_move_ends("move")
        await _notice_runs()
    [retry] = retries
    assert _queued_prompts()[:2] == ["one", "two"]
    assert (session_moves.get("s1") or {}).get("handoff_id") == retry["handoff_id"]
    assert session_moves.get("s1")["held"] == []


async def test_1419_an_end_whose_database_write_fails_once_is_retried_and_tells_the_agent():
    from app.db import session_moves
    _chat()
    real = session_moves.take_ended
    calls = []

    def _flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("database unavailable")
        return real(*args, **kwargs)

    with patch.object(session_moves, "take_ended", side_effect=_flaky), \
            patch.object(sh, "END_RETRY_DELAYS", (0,), create=True):
        result = await _agent_move_ends("move")
        notice = await _notice_runs()
    assert notice["command_id"] == sh.FAILED_COMMAND_PREFIX + result["handoff_id"]
    assert session_moves.get("s1") is None and sh.pending_for("s1") is None
    # A restart finds no move to resume and no second notice to send.
    with patch("app.api.sessions.move_session_to", AsyncMock()) as move:
        await _restart()
        await _settle(lambda: False, rounds=20)
    move.assert_not_awaited()
    assert len(_notices()) == 1


async def test_1419_a_notice_refused_admission_is_retried_and_delivered_once():
    from app.core import wakeup_service
    _chat()
    refused = []

    def _once_no_turn():
        refused.append(1)
        return "none" if len(refused) == 1 else "real"  # e.g. the missing working directory breaker

    with _submit_for_notice(_once_no_turn), patch.object(wakeup_service, "_RETRY_BASE_SECONDS", 0.01):
        result = await _agent_move_ends("move")
        notice = await _notice_runs()
        await _settle(lambda: False, rounds=20)
    assert refused and len(_notices()) == 1
    assert notice["command_id"] == sh.FAILED_COMMAND_PREFIX + result["handoff_id"]


async def test_1419_a_stop_before_the_notice_runs_holds_across_a_restart():
    from app.core.task_registry import task_registry
    from app.db import turns
    _chat()
    with _submit_for_notice(_never_delivered):
        await _agent_move_ends("move")
        await _settle(lambda: False, rounds=20)
    assert _notices() == []
    # The owner presses Stop before the notice ran; then the worker restarts.
    turns.read_stop_receipt("s1")
    task_registry.mark_user_stopped("s1")
    await _restart()
    await _settle(lambda: False, rounds=30)
    assert _notices() == []


def _rows_of(session_id):
    """Every table that still has a row of ``session_id``."""
    from app.db.base import get_db
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
        left = []
        for table in [row["name"] for row in cursor.fetchall()]:
            cursor.execute(f"PRAGMA table_info({table})")
            if any(column["name"] == "session_id" for column in cursor.fetchall()):
                cursor.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE session_id=%s", (session_id,))
                if cursor.fetchone()["n"]:
                    left.append(table)
    return left


async def test_1419_deleting_the_chat_with_the_notice_pending_leaves_nothing():
    from app.db import sessions
    _chat()
    with _submit_for_notice(_never_delivered):
        await _agent_move_ends("move")
        await _settle(lambda: False, rounds=20)
    assert sessions.delete_session("s1")
    assert _rows_of("s1") == []
    await _restart()
    await _settle(lambda: False, rounds=30)
    assert _rows_of("s1") == []


# Review round 4 of #1419: the notice survives every interruption until its
# turn exists, and is placed against the Stop at the time of the request.

_IDLE = {"running": False, "tasks": [], "queued": 0, "wake": False}


def _expire_queued_move():
    from app.db.base import get_db
    with get_db() as conn:
        conn.cursor().execute("UPDATE session_moves SET expires_at=1 WHERE session_id=%s", ("s1",))


async def test_1419_a_notice_interrupted_before_its_turn_exists_is_delivered_once():
    from app.core import wakeup_service
    from app.db import wakeups
    _chat()
    verdicts = iter(["cancel"])
    with _submit_for_notice(lambda: next(verdicts, "real")):
        await _agent_move_ends("move")
        await _settle(lambda: False, rounds=20)
        assert _notices() == []
        await _restart()
        notice = await _notice_runs()
        # Two firers at once (a timer and a rehydration), and a firer that
        # finds the row its admitted turn did not retire: still one turn.
        wake = wakeups.create_wakeup(id=notice["command_id"], session_id="s1", prompt=notice["prompt"],
                                     fire_at=time.time(), source=sh.FAILED_PAYLOAD, stop_seq=0)
        await asyncio.gather(wakeup_service._fire(wake), wakeup_service._fire(wake))
        await _settle(lambda: False, rounds=20)
    assert len(_notices()) == 1 and wakeups.get_session_wakeups("s1") == []


async def test_1419_a_notice_refused_more_than_five_times_is_still_delivered():
    from app.core import wakeup_service
    from app.db import wakeups
    _chat()
    refusals = []

    def _refused_seven_times():
        refusals.append(1)
        return "none" if len(refusals) <= 7 else "real"

    with _submit_for_notice(_refused_seven_times), patch.object(wakeup_service, "_RETRY_BASE_SECONDS", 0.01), \
            patch.object(wakeup_service, "_RETRY_MAX_SECONDS", 0.02):
        await _agent_move_ends("move")
        await _notice_runs()
        await _settle(lambda: False, rounds=20)
    assert len(refusals) == 8 and len(_notices()) == 1 and wakeups.get_session_wakeups("s1") == []


async def test_1419_a_stop_after_the_request_holds_across_a_restart_and_one_before_it_does_not():
    from app.core.task_registry import task_registry
    from app.db import session_moves, turns, wakeups
    _chat()
    sh.request("s1", "DesktopWorker")
    turns.read_stop_receipt("s1")  # Stop after the request, then shut down before the move ended
    task_registry.mark_user_stopped("s1")
    with patch.object(sh, "busy_state", return_value={"running": True, "tasks": [], "queued": 0, "wake": False}), \
            patch.object(sh, "POLL_S", 0.01), patch.object(sh, "_record", AsyncMock()):
        await _restart()  # the Stop latch is memory: gone; the move is queued again
        sh.pending_for("s1").expires_at = 1  # and runs out of time on this run
        assert await _settle(lambda: sh.pending_for("s1") is None and session_moves.get("s1") is None
                             and not wakeups.get_session_wakeups("s1"))
        await _settle(lambda: _notices(), rounds=100)  # an old-style claim deletes before it submits
    assert _notices() == []
    # A Stop before the agent asked (it asked from a later turn) does not cancel it.
    await _agent_move_ends("move")
    await _notice_runs()


async def test_1419_an_end_committed_with_its_reply_lost_still_arms_the_notice():
    from app.db import session_moves
    _chat()
    real, calls = session_moves.take_ended, []

    def _committed_then_raised(*args, **kwargs):
        calls.append(1)
        result = real(*args, **kwargs)
        if len(calls) == 1:
            raise RuntimeError("connection lost after commit")
        return result

    with patch.object(session_moves, "take_ended", side_effect=_committed_then_raised), \
            patch.object(sh, "END_RETRY_DELAYS", (0,)):
        await _agent_move_ends("move")
        await _notice_runs()
        await _settle(lambda: False, rounds=20)
    assert len(calls) == 2 and len(_notices()) == 1


async def test_1419_a_rehydration_between_the_end_and_the_held_release_queues_the_notice_last():
    from app.core import wakeup_service
    from app.db import session_moves
    _chat()
    loop = asyncio.get_running_loop()
    real = session_moves.take_ended

    def _rehydrate_after_commit(*args, **kwargs):
        result = real(*args, **kwargs)
        asyncio.run_coroutine_threadsafe(wakeup_service.rehydrate_pending(), loop).result(5)
        deadline = time.time() + 0.5
        while time.time() < deadline and not _notices():
            time.sleep(0.01)  # a firer that does not wait would queue the notice now
        return result

    sh.request("s1", "DesktopWorker")
    session_moves.append_held("s1", {"id": "held-1", "source": "user", "prompt": "one", "profile_id": "default"})
    with patch.object(session_moves, "take_ended", side_effect=_rehydrate_after_commit):
        sh.pending_for("s1").expires_at = 1
        with patch.object(sh, "busy_state", return_value=_IDLE), patch.object(sh, "_record", AsyncMock()):
            await sh.run_pending("s1")
        await _notice_runs()
    prompts = _queued_prompts()
    assert prompts[0] == "one" and len(prompts) == 2 and "still busy" in prompts[1]


async def test_1419_no_notice_unless_this_worker_still_owns_the_chat():
    from app.db import session_moves, sessions, wakeups
    _chat()
    # The move landed but raised, and the first ownership read failed.
    sh.request("s1", "DesktopWorker")
    moved = AsyncMock(return_value="Handed off")
    with patch.object(sh, "_owner_now", side_effect=[RuntimeError("database unavailable"), "dev-gaming"]), \
            patch.object(sh, "_moved", moved), patch.object(sh, "END_RETRY_DELAYS", (0,)), \
            patch.object(sh, "busy_state", return_value=_IDLE), patch.object(sh, "_open_prompt", return_value=False), \
            patch.object(sh, "_record", AsyncMock()), \
            patch("app.api.sessions.move_session_to", AsyncMock(side_effect=HTTPException(502, "no reply"))):
        await sh.run_pending("s1")
    moved.assert_awaited_once()
    assert sh.pending_for("s1") is None and _notices() == [] and wakeups.get_session_wakeups("s1") == []
    # The end transaction itself finds the chat owned elsewhere: no notice.
    session_moves.take("s1")
    with patch("app.network.control.owner_of", return_value="dev-gaming"):
        await _agent_move_ends("move")
    await _settle(lambda: False, rounds=20)
    assert _notices() == [] and wakeups.get_session_wakeups("s1") == []
    # The chat is deleted just before the end transaction: nothing is left.
    real = session_moves.take_ended

    def _deleted_first(*args, **kwargs):
        sessions.delete_session("s1")
        return real(*args, **kwargs)

    with patch.object(session_moves, "take_ended", side_effect=_deleted_first):
        await _agent_move_ends("move")
    await _settle(lambda: False, rounds=20)
    assert _rows_of("s1") == []


async def test_1419_a_boot_expiry_still_closing_refuses_a_new_hand_off_and_never_takes_a_newer_move():
    import threading
    from app.db import session_moves
    _chat()
    session_moves.save("s1", target_id="dev-gaming", label="DesktopWorker", note="", requested_by="agent",
                       requested_at=time.time() - 700, expires_at=time.time() - 100, handoff_id="move-1")
    _expire_queued_move()
    real, calls, go = session_moves.take_ended, [], threading.Event()

    def _fails_until_go(*args, **kwargs):
        calls.append(1)
        if not go.is_set():
            raise RuntimeError("database unavailable")
        return real(*args, **kwargs)

    with patch.object(session_moves, "take_ended", side_effect=_fails_until_go), \
            patch.object(sh, "END_RETRY_DELAYS", (0.02,)), patch.object(sh, "busy_state", return_value=_IDLE), \
            patch.object(sh, "_record", AsyncMock()):
        boot = asyncio.ensure_future(sh.resume_queued())
        assert await _settle(lambda: calls)
        with pytest.raises(ValueError, match="still being closed"):
            sh.request("s1", "DesktopWorker")
        # A newer move's row (another path saved it): the old end must not take it.
        session_moves.save("s1", target_id="dev-gaming", label="DesktopWorker", note="", requested_by="agent",
                           requested_at=time.time(), expires_at=time.time() + 600, handoff_id="move-2")
        go.set()
        await asyncio.wait_for(boot, timeout=5)
    await _settle(lambda: False, rounds=20)
    assert session_moves.get("s1")["handoff_id"] == "move-2" and _notices() == []


async def test_1419_a_pending_notice_never_travels_with_a_later_move_and_is_dropped_here():
    from app.core import wakeup_service
    from app.db import wakeups
    from app.network import handoff
    _chat()
    with _submit_for_notice(lambda: "none"), patch.object(wakeup_service, "_RETRY_BASE_SECONDS", 30):
        await _agent_move_ends("move")  # its admission is refused: the notice stays pending
        assert await _settle(lambda: wakeups.get_session_wakeups("s1", source=sh.FAILED_PAYLOAD))
    wakeups.create_wakeup(id="w-1", session_id="s1", prompt="later", fire_at=time.time() + 600)
    assert [wake["id"] for wake in handoff._session_wakes("s1")] == ["w-1"]
    # A later move landed: the notice left here is dropped at its next fire.
    wake = wakeups.get_session_wakeups("s1", source=sh.FAILED_PAYLOAD)[0]
    with patch("app.network.control.owner_of", return_value="dev-gaming"):
        await wakeup_service._fire(wake)
    assert _notices() == [] and wakeups.get_session_wakeups("s1", source=sh.FAILED_PAYLOAD) == []


async def test_1419_a_notice_whose_eligibility_read_fails_once_is_retried_and_delivered_once():
    from app.core import wakeup_service
    from app.db import wakeups
    _chat()
    real, calls = wakeups.pending_not_stopped, []

    def _fails_once(wakeup_id):
        calls.append(wakeup_id)
        if len(calls) == 1:
            raise RuntimeError("database unavailable")
        return real(wakeup_id)

    with patch.object(wakeups, "pending_not_stopped", side_effect=_fails_once), \
            patch.object(wakeup_service, "_RETRY_BASE_SECONDS", 0.01):
        await _agent_move_ends("move")
        await _notice_runs()
        await _settle(lambda: False, rounds=20)
    assert len(calls) >= 2 and len(_notices()) == 1 and wakeups.get_session_wakeups("s1") == []

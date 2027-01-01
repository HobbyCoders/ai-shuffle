"""Park watchdog vs. Task workers that are still working (#417).

A coordinator parked on background Task workers was force-settled after
``park_watchdog_force_seconds`` even though every worker was alive and
progressing: all three task rows went ``killed``, the workers' real reports
were never delivered and SendMessage refused them as not resumable.

The force stage now leaves a worker alone while its session shows progress
(a recent transcript event, or a park of its own on live work), still reaps
a worker that went quiet, and lets a forced worker's late report through.
These run the real watchdog, ``task_registry``, ``turn_scheduler`` and wake
path against the SQLite test DB; only the engine that would run the wake turn
(``session_runtime.execute``) is stubbed.
"""

import asyncio
import threading
import time
from unittest.mock import patch

import pytest

from app.core import provider_agent, session_runtime, turn_manager, turn_scheduler, wakeup_service
from app.core import startup_reconcile as sr
from app.core.task_registry import task_registry
from app.db import database, session_events
from app.db import turns as turns_db
from app.db.background_tasks import get_background_task, upsert_background_task
from app.db.base import get_db

_OLD_TS = "2000-01-01 00:00:00"
_WINDOW = 0.1
_WAKE_TIMEOUT = 2.0


@pytest.fixture(autouse=True)
def _state(monkeypatch):
    from app.core import provider_agent_supervisor

    monkeypatch.setattr(turn_scheduler, "TERMINAL_BATCH_WINDOW_SECONDS", _WINDOW)
    provider_agent_supervisor.reset()
    task_registry.reset_all()
    sr._park_warned.clear()
    sr._park_deferred.clear()
    sr._park_checked_in.clear()
    turn_scheduler.watchdog_acted_on.clear()
    session_runtime.register_scheduler(None)
    turn_manager.register_kick(turn_scheduler.kick)
    turn_scheduler._kick_tasks.clear()
    yield
    for task in list(wakeup_service._timers.values()):
        task.cancel()
    wakeup_service._timers.clear()
    turn_manager.register_kick(None)
    turn_scheduler._kick_tasks.clear()
    task_registry.reset_all()
    sr._park_warned.clear()
    sr._park_deferred.clear()
    sr._park_checked_in.clear()
    turn_scheduler.watchdog_acted_on.clear()


class _Engine:
    """Stands in for ``session_runtime.execute``; records the turns it ran."""

    def __init__(self):
        self.started = []

    async def __call__(self, turn, *args, **kwargs):
        self.started.append(turn)
        turns_db.start_turn(turn["id"], None, "runner")
        turns_db.settle_turn(turn["id"], "completed")
        return "completed"


async def _wait_for_starts(engine, count, *, timeout=_WAKE_TIMEOUT):
    deadline = time.monotonic() + timeout
    while len(engine.started) < count and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    # Give a wrongly duplicated wake the same chance to show up.
    await asyncio.sleep(_WINDOW * 3)
    return list(engine.started)


def _backdate_turn(turn_id):
    with get_db() as conn:
        conn.cursor().execute(
            "UPDATE turns SET created_at=%s, ended_at=%s WHERE id=%s",
            (_OLD_TS, _OLD_TS, turn_id),
        )


def _park(session_id, task_ids):
    """A session whose turn parked on ``task_ids`` long ago."""
    from app.core.config import settings

    turn = turns_db.enqueue_turn(session_id, "user", prompt="Delegate", profile_id="profile")
    # The watchdog only reads this install's turns.
    turns_db.start_turn(turn["id"], None, settings.effective_instance_id)
    turns_db.park_turn(turn["id"], list(task_ids))
    _backdate_turn(turn["id"])
    return turn


def _dispatch_worker(parent_id, worker_id, launch_key):
    """Register a background Task worker the way ``dispatch_worker`` does:
    a ``kind="agent"`` row keyed by the worker's session id, a recorded
    background launch, the worker's own session, and the durable mirror."""
    task_registry.start_task(parent_id, worker_id, "agent", "fix", tool_use_id=launch_key)
    task_registry.mark_background_launch(parent_id, launch_key)
    database.create_session(
        session_id=worker_id, profile_id=None, title="worker", parent_session_id=parent_id,
    )
    upsert_background_task({
        "task_id": worker_id, "session_id": parent_id, "kind": "agent",
        "tool_use_id": launch_key, "title": "fix", "status": "running",
        "started_at": _OLD_TS, "updated_at": _OLD_TS,
    })


def _worker_writes(worker_id, *, old=False):
    """The worker's transcript gets an event (now, or long ago)."""
    session_events.append_events(worker_id, [
        {"type": "message.assistant", "payload": {"text": "pushing the fix"}},
    ])
    if old:
        with get_db() as conn:
            conn.cursor().execute(
                "UPDATE session_events SET created_at=%s WHERE session_id=%s",
                (_OLD_TS, worker_id),
            )


def _coordinator(session_id, workers):
    database.create_session(session_id=session_id, profile_id=None, title="coordinator")
    for worker_id, launch_key in workers:
        _dispatch_worker(session_id, worker_id, launch_key)
    return _park(session_id, [w for w, _ in workers])


def _turn_state(turn_id):
    return (turns_db.get_turn(turn_id) or {}).get("state")


@pytest.mark.parametrize("report_first", [False, True])
async def test_a_late_watchdog_kill_joins_the_wake_of_the_real_report(
    mock_db, monkeypatch, report_first,
):
    """The watchdog's kill is announced twice: by the watchdog once its settle
    frame is written, and by the chat layer once its transcript write is done.
    The real report arrives between the two, or before both; whichever comes
    after it must still find its wake waiting."""
    from app.api import chat_ws_handler
    from app.core import provider_agent_supervisor, turn_recorder

    monkeypatch.setattr(turn_scheduler, "TERMINAL_BATCH_WINDOW_SECONDS", 3.0)
    monkeypatch.setattr(turn_scheduler, "_restart_notices_due", False)
    _coordinator("fq-coord", [("fq-worker", "fq-worker")])
    _worker_writes("fq-worker", old=True)
    provider_agent_supervisor.register_worker(provider_agent_supervisor.WorkerRecord(
        parent_session_id="fq-coord", worker_session_id="fq-worker", task_id="fq-worker",
        tool_use_id="fq-worker", background=True))
    # A live record is never settled; this one is about a settle that happened.
    monkeypatch.setattr(sr, "_still_here", lambda *_: False)

    settling, settle = asyncio.Event(), asyncio.Event()
    writing, write = threading.Event(), threading.Event()
    settle_frame, add_message = turn_recorder.record_task_settle_frame, database.add_session_message

    async def held_settle_frame(*args, **kwargs):
        settling.set()
        await asyncio.wait_for(settle.wait(), 10)
        return await settle_frame(*args, **kwargs)

    def held_write(*args, **kwargs):
        if (kwargs.get("metadata") or {}).get("subtype") == "task_updated":
            writing.set()
            write.wait(10)
        return add_message(*args, **kwargs)

    monkeypatch.setattr(turn_recorder, "record_task_settle_frame", held_settle_frame)
    monkeypatch.setattr(database, "add_session_message", held_write)
    task_registry.set_terminal_notification_callback(chat_ws_handler._on_task_terminal)
    if not report_first:
        settle.set()
    engine = _Engine()
    try:
        with patch.object(session_runtime, "execute", new=engine), _read_no_output_file():
            sweep = asyncio.create_task(sr.sweep_stalled_parks(warn_seconds=60, force_seconds=120))
            await asyncio.wait_for(settling.wait(), 5)
            if not report_first:
                assert await sweep == 1
            await _report("fq-coord", "fq-worker", "fq-worker", "real report: all green")
            settle.set()
            assert await sweep == 1
            assert await asyncio.to_thread(writing.wait, 5)
            await asyncio.sleep(0.6)
            write.set()
            started = await _wait_for_starts(engine, 1, timeout=6)
    finally:
        settle.set()
        write.set()

    # A second wake would still be queued, waiting out a window of its own.
    second = turn_scheduler._queued_unpark_turn("fq-coord")
    assert second is None, second["prompt"]
    assert len(started) == 1
    assert "real report: all green" in started[0]["prompt"]
    assert "no progress" not in started[0]["prompt"]


def _read_no_output_file():
    return patch("app.core.query_engine._read_task_output_file", return_value="")


async def _report(parent_id, worker_id, launch_key, summary):
    """The worker's real completion, as ``dispatch_worker``'s finally sends it."""
    task_registry.complete_task(parent_id, worker_id, "completed", summary=summary)
    await provider_agent._notify_caller_terminal(
        parent_id, worker_id, launch_key, "completed", summary,
    )


# =============================================================================
# Live, progressing workers are not killed
# =============================================================================

async def test_progressing_worker_is_not_forced_and_its_report_wakes_once(mock_db):
    parked = _coordinator("lw-coord", [("lw-worker", "tu-lw")])
    _worker_writes("lw-worker")
    engine = _Engine()

    with patch.object(session_runtime, "execute", new=engine), _read_no_output_file():
        assert await sr.sweep_stalled_parks(warn_seconds=60, force_seconds=120) == 0
        # The chat is told what it is doing, once; nothing is settled.
        started = await _wait_for_starts(engine, 1)
        assert [t["source"] for t in started] == ["unpark"]
        assert "Agents at work:\n- lw-worker: fix (last active under a minute ago" in started[0]["prompt"]
        # Past the ceiling on the next tick too: still waiting, not forced.
        assert not await sr._force_stalled_park("lw-coord", parked["id"], 999, progress_window=60)
        assert len(await _wait_for_starts(engine, 1)) == 1
        assert get_background_task("lw-worker", "lw-coord")["status"] == "running"
        assert task_registry.get_task("lw-coord", "lw-worker")["status"] == "running"

        # The worker finishes; a duplicate delivery must not wake twice.
        await _report("lw-coord", "lw-worker", "tu-lw", "PR #9 green")
        await _report("lw-coord", "lw-worker", "tu-lw", "PR #9 green")
        started = await _wait_for_starts(engine, 2)

    assert len(started) == 2, "the worker's report must wake the parent exactly once"
    wake = started[1]
    assert wake["source"] == "unpark"
    assert "<task-id>lw-worker</task-id>" in wake["prompt"]
    assert "PR #9 green" in wake["prompt"]


async def test_worker_parked_on_its_own_live_work_is_not_forced(mock_db):
    """A worker watching CI in a Monitor writes nothing while it waits; its own
    park on running work is the progress evidence (and is bounded by the same
    watchdog on the worker's session)."""
    _coordinator("lw-coord2", [("lw-ci-worker", "tu-ci")])
    _worker_writes("lw-ci-worker", old=True)
    _park("lw-ci-worker", ["monitor-ci"])
    upsert_background_task({
        "task_id": "monitor-ci", "session_id": "lw-ci-worker", "kind": "shell",
        "title": "gh pr checks --watch", "status": "running",
        "started_at": _OLD_TS, "updated_at": _OLD_TS,
    })

    with patch("app.core.turn_scheduler.on_task_terminal") as wake:
        assert not await sr._force_stalled_park(
            "lw-coord2", "t", 999, progress_window=60,
        )

    wake.assert_not_called()
    assert get_background_task("lw-ci-worker", "lw-coord2")["status"] == "running"


# =============================================================================
# Dead or stalled workers are still settled
# =============================================================================

@pytest.mark.parametrize("has_session", [True, False])
async def test_quiet_or_missing_worker_is_still_forced(mock_db, has_session):
    parked = _coordinator("dw-coord", [("dw-worker", "tu-dw")])
    if has_session:
        _worker_writes("dw-worker", old=True)  # last wrote long ago, then nothing
    else:
        with get_db() as conn:
            conn.cursor().execute("DELETE FROM sessions WHERE id=%s", ("dw-worker",))
    engine = _Engine()

    with patch.object(session_runtime, "execute", new=engine), _read_no_output_file():
        forced = await sr.sweep_stalled_parks(warn_seconds=60, force_seconds=120)
        started = await _wait_for_starts(engine, 1)

    assert forced == 1
    assert get_background_task("dw-worker", "dw-coord")["status"] == "killed"
    assert task_registry.get_task("dw-coord", "dw-worker")["status"] == "killed"
    assert _turn_state(parked["id"]) == "completed"
    assert len(started) == 1
    assert "<task-id>dw-worker</task-id>" in started[0]["prompt"]
    assert "no progress" in started[0]["prompt"]


async def test_only_the_stalled_worker_of_a_mixed_park_is_settled(mock_db):
    _coordinator("mx-coord", [("mx-live", "tu-live"), ("mx-dead", "tu-dead")])
    _worker_writes("mx-live")
    _worker_writes("mx-dead", old=True)

    with patch("app.core.turn_recorder.record_task_settle_frame"), \
            patch("app.core.turn_scheduler.on_task_terminal") as wake:
        forced = await sr.sweep_stalled_parks(warn_seconds=60, force_seconds=120)

    assert forced == 1
    assert get_background_task("mx-dead", "mx-coord")["status"] == "killed"
    assert get_background_task("mx-live", "mx-coord")["status"] == "running"
    assert task_registry.get_task("mx-coord", "mx-live")["status"] == "running"
    assert [c.args[1]["task_id"] for c in wake.call_args_list] == ["mx-dead"]


async def test_shell_tasks_keep_the_original_force(mock_db):
    """Only a Task worker has a session to read; a shell row with a session-like
    id that happens to have fresh events is still forced as before."""
    from tests.shared_fixtures import seed_session

    seed_session("sh-task")
    database.create_session(session_id="sh-coord", profile_id=None, title="c")
    _park("sh-coord", ["sh-task"])
    upsert_background_task({
        "task_id": "sh-task", "session_id": "sh-coord", "kind": "shell",
        "title": "sleep", "status": "running",
        "started_at": _OLD_TS, "updated_at": _OLD_TS,
    })
    _worker_writes("sh-task")

    with patch("app.core.turn_recorder.record_task_settle_frame"), \
            patch("app.core.turn_scheduler.on_task_terminal"):
        assert await sr.sweep_stalled_parks(warn_seconds=60, force_seconds=120) == 1
    assert get_background_task("sh-task", "sh-coord")["status"] == "killed"


# =============================================================================
# A report that arrives after a forced settle is still delivered
# =============================================================================

async def test_late_report_after_a_forced_settle_is_delivered_once(mock_db):
    _coordinator("lt-coord", [("lt-worker", "tu-lt")])
    _worker_writes("lt-worker", old=True)
    engine = _Engine()

    with patch.object(session_runtime, "execute", new=engine), _read_no_output_file():
        assert await sr.sweep_stalled_parks(warn_seconds=60, force_seconds=120) == 1
        forced_wake = await _wait_for_starts(engine, 1)
        assert len(forced_wake) == 1

        # The worker was only quiet. Its real report arrives afterwards.
        await _report("lt-coord", "lt-worker", "tu-lt", "late but done: PR #12")
        await _report("lt-coord", "lt-worker", "tu-lt", "late but done: PR #12")
        started = await _wait_for_starts(engine, 2)

    assert len(started) == 2, "the late report wakes the parent once, no more"
    assert "late but done: PR #12" in started[1]["prompt"]
    assert get_background_task("lt-worker", "lt-coord")["status"] == "completed"
    assert task_registry.get_task("lt-coord", "lt-worker")["status"] == "completed"


async def test_late_report_replaces_a_forced_frame_still_queued(mock_db):
    """The forced wake has not run yet when the real report lands: the queued
    wake carries the real report instead of the app's stand-in."""
    _coordinator("lq-coord", [("lq-worker", "tu-lq")])
    _worker_writes("lq-worker", old=True)

    with patch.object(turn_scheduler, "_kick_after_batch_window"), _read_no_output_file():
        assert await sr.sweep_stalled_parks(warn_seconds=60, force_seconds=120) == 1
        queued = turn_scheduler._queued_unpark_turn("lq-coord")
        assert queued is not None and "no progress" in queued["prompt"]

        await _report("lq-coord", "lq-worker", "tu-lq", "real report: all green")

    queued = turn_scheduler._queued_unpark_turn("lq-coord")
    assert "real report: all green" in queued["prompt"]
    assert "no progress" not in queued["prompt"]
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT COUNT(*) AS n FROM turns WHERE session_id=%s AND source='unpark'",
            ("lq-coord",),
        )
        assert cur.fetchone()["n"] == 1


# =============================================================================
# A Swarm is judged by its members, not by its own id
# =============================================================================

def _swarm(session_id, members, *, updated_at=_OLD_TS, status="running"):
    """A chat parked long ago on a Swarm whose published snapshot is ``members``."""
    swarm_id = f"swarm_{session_id}"
    database.create_session(session_id=session_id, profile_id=None, title="coordinator")
    task_registry.start_task(session_id, swarm_id, "agent", "batch", tool_use_id=swarm_id)
    task_registry.mark_background_launch(session_id, swarm_id)
    # The chat's own start event then restamps it a shell.
    task_registry.start_task(session_id, swarm_id, "shell", None)
    # Real dispatch lists every member as a task of the chat as well.
    for member in members:
        worker_id = member["worker_session_id"]
        if not member.get("worker"):
            database.create_session(
                session_id=worker_id, profile_id=None, title="member", parent_session_id=session_id)
        task_registry.start_task(session_id, worker_id, "agent", "member", tool_use_id=worker_id)
        upsert_background_task({
            "task_id": worker_id, "session_id": session_id, "kind": "agent",
            "tool_use_id": worker_id, "title": "member",
            "status": "completed" if member["status"] == "completed" else "running",
            "remote_device_id": "dev-b" if member.get("worker") else None,
            "started_at": _OLD_TS, "updated_at": _OLD_TS,
        })
    upsert_background_task({
        "task_id": swarm_id, "session_id": session_id, "kind": "shell",
        "tool_use_id": swarm_id, "title": "batch", "status": "running",
        "started_at": _OLD_TS, "updated_at": _OLD_TS,
    })
    session_events.append_events(session_id, [{"type": "swarm.updated", "payload": {"swarm": {
        "id": swarm_id, "status": status, "updated_at": updated_at, "tasks": members}}}])
    return swarm_id, _park(session_id, [swarm_id])


def _member(worker_id, status="running", **extra):
    return {"id": worker_id, "status": status, "task_id": worker_id,
            "worker_session_id": worker_id, **extra}


async def test_swarm_with_one_working_member_is_not_forced(mock_db):
    """Three members finished and one still works: the reported case."""
    swarm_id, parked = _swarm("sw-live", [
        _member("sw-done-1", "completed"), _member("sw-done-2", "completed"),
        _member("sw-busy")])
    _worker_writes("sw-busy")

    with patch("app.core.turn_scheduler.on_task_terminal") as wake:
        assert await sr.sweep_stalled_parks(warn_seconds=60, force_seconds=120) == 0

    wake.assert_not_called()
    assert get_background_task(swarm_id, "sw-live")["status"] == "running"
    assert _turn_state(parked["id"]) == "parked"


async def test_a_hung_member_waits_for_its_swarm_then_both_are_settled(mock_db):
    """Settling the hung member alone would wake nobody and end the park, so the
    Swarm would never be checked again once its last working member went quiet."""
    swarm_id, parked = _swarm("sw-mixed", [_member("mx-hung"), _member("mx-busy")])
    _worker_writes("mx-hung", old=True)
    _worker_writes("mx-busy")
    engine = _Engine()

    with patch.object(session_runtime, "execute", new=engine), _read_no_output_file():
        with patch.object(sr, "_check_in"):  # its turn would end this park
            assert await sr.sweep_stalled_parks(warn_seconds=60, force_seconds=120) == 0
        assert get_background_task("mx-hung", "sw-mixed")["status"] == "running"
        assert _turn_state(parked["id"]) == "parked"

        _worker_writes("mx-busy", old=True)  # now nobody works
        assert await sr.sweep_stalled_parks(warn_seconds=60, force_seconds=120) == 1
        started = await _wait_for_starts(engine, 1)
    assert get_background_task(swarm_id, "sw-mixed")["status"] == "killed"
    assert any(swarm_id in turn["prompt"] for turn in started)


async def test_swarm_moving_between_members_is_not_forced(mock_db):
    from fluid.swarm import now

    swarm_id, _ = _swarm("sw-between", [_member("sw-first", "completed")], updated_at=now())

    assert await sr.sweep_stalled_parks(warn_seconds=60, force_seconds=120) == 0
    assert get_background_task(swarm_id, "sw-between")["status"] == "running"


@pytest.mark.parametrize("status", ["running", "completed"])
async def test_quiet_or_finished_swarm_is_still_forced(mock_db, status):
    """A finished member that wrote recently is no evidence for a quiet one."""
    swarm_id, _ = _swarm("sw-quiet", [
        _member("sw-hung"), _member("sw-ended", "completed")], status=status)
    _worker_writes("sw-hung", old=True)
    _worker_writes("sw-ended")

    with patch("app.core.turn_scheduler.on_task_terminal"):
        assert await sr.sweep_stalled_parks(warn_seconds=60, force_seconds=120) == 1
    assert get_background_task(swarm_id, "sw-quiet")["status"] == "killed"


@pytest.mark.parametrize("contact,alive", [("recent", True), ("old", False), ("missed", True), ("lost", False)])
async def test_member_on_another_device_counts_while_its_device_reports_it(mock_db, contact, alive):
    from app.db import remote_tasks

    remote_tasks.record_dispatch(
        worker_session_id="sw-far", target_device_id="dev-b", owner_session_id="sw-remote",
        root_session_id="sw-remote", tool_use_id="tu", mode="background", label="far", agent="a")
    remote_tasks.note_contact({"sw-far": remote_tasks.RUNNING})
    if contact in ("missed", "lost"):
        remote_tasks.note_unreachable(["sw-far"])
    if contact in ("old", "lost"):
        with get_db() as conn:
            conn.cursor().execute("UPDATE remote_tasks SET last_contact_at=%s", (_OLD_TS,))
    _swarm("sw-remote", [_member("sw-far", worker={"name": "other"})])

    with patch("app.core.turn_scheduler.on_task_terminal"):
        forced = await sr.sweep_stalled_parks(warn_seconds=60, force_seconds=120)
    assert forced == (0 if alive else 1)


@pytest.mark.parametrize("waiting,evidence", [(True, "parked_on_own_work"), (False, None)])
async def test_an_idle_agent_on_another_device_is_quiet_unless_it_waits(mock_db, monkeypatch, waiting, evidence):
    from app.core import background_activity
    from app.db import remote_tasks

    remote_tasks.record_dispatch(
        worker_session_id="far-idle", target_device_id="dev-b", owner_session_id="far-chat",
        root_session_id="far-chat", tool_use_id="tu", mode="background", label="far", agent="a")
    remote_tasks.note_contact({"far-idle": remote_tasks.RUNNING})
    monkeypatch.setattr(background_activity, "_remote", {
        "far-idle": {"last_active": _OLD_TS, "waiting": waiting}})

    assert sr._live_worker_evidence(
        {"task_id": "far-idle", "kind": "agent", "remote_device_id": "dev-b"}, 60) == evidence


# =============================================================================
# A command whose process still runs is kept, with one check-in
# =============================================================================

def _command(session_id, task_id):
    task_registry.start_task(session_id, task_id, "shell", "long job")
    task_registry.mark_monitor_shell_task(session_id, task_id)
    upsert_background_task({
        "task_id": task_id, "session_id": session_id, "kind": "shell",
        "title": "long job", "status": "running",
        "started_at": _OLD_TS, "updated_at": _OLD_TS,
    })


@pytest.mark.parametrize("worker_works", [True, False])
async def test_a_command_beside_a_worker_is_checked_in_on(mock_db, worker_works):
    _coordinator("cw-coord", [("cw-worker", "tu-cw")])
    _worker_writes("cw-worker", old=not worker_works)
    _command("cw-coord", "cw-cmd")

    with patch("app.mcp.builtin_tools.is_background_shell_running", side_effect=lambda t: t == "cw-cmd"), \
            patch("app.core.turn_scheduler.kick"), patch("app.core.turn_scheduler.on_task_terminal"):
        await sr.sweep_stalled_parks(warn_seconds=60, force_seconds=120)

    wakes = [t for t in turns_db.get_queued_turns("cw-coord") if "STILL RUNNING" in t["prompt"]]
    assert len(wakes) == 1 and "cw-cmd" in wakes[0]["prompt"]
    assert get_background_task("cw-cmd", "cw-coord")["status"] == "running"


async def test_a_serving_process_gets_no_check_in(mock_db):
    _coordinator("sv-coord", [("sv-worker", "tu-sv")])
    _worker_writes("sv-worker")
    _command("sv-coord", "sv-server")
    task_registry.mark_monitor_shell_task("sv-coord", "sv-server", serves=True)

    with patch("app.mcp.builtin_tools.is_background_shell_running", return_value=True), \
            patch("app.core.turn_scheduler.kick"):
        assert await sr.sweep_stalled_parks(warn_seconds=60, force_seconds=120) == 0
    [check_in] = turns_db.get_queued_turns("sv-coord")  # about the worker only
    assert "sv-worker" in check_in["prompt"] and "sv-server" not in check_in["prompt"]
    assert get_background_task("sv-server", "sv-coord")["status"] == "running"


async def test_a_held_progress_note_does_not_hide_a_park(mock_db):
    _coordinator("hp-coord", [("hp-worker", "tu-hp")])
    _worker_writes("hp-worker", old=True)
    _park("hp-worker", ["hp-cmd"])
    _command("hp-worker", "hp-cmd")
    for session_id in ("hp-coord", "hp-worker"):
        note = turns_db.enqueue_turn(session_id, "agent_message", prompt="note")
        with get_db() as conn:
            conn.cursor().execute(
                "UPDATE turns SET state='aborted', stop_reason='held_progress' WHERE id=%s", (note["id"],))

    assert {"hp-coord", "hp-worker"} <= {r["session_id"] for r in turns_db.list_stalled_parked_turns(60)}
    assert sr._live_worker_evidence(
        {"task_id": "hp-worker", "kind": "agent", "remote_device_id": None}, 60) == "parked_on_own_work"


def _assert_hidden_from_the_chat(prompt):
    """A check-in is for the agent: no reader of the chat gets a message for it."""
    from app.api.sessions_helpers import project_event_messages
    from app.core.cost_utils import attach_cost_metadata
    from app.core.transcript_replay import _wire

    def row(seq, event_type, **payload):
        return {"id": f"e{seq}", "seq": seq, "turn_id": "t1", "event_type": event_type, "payload": payload}

    check_in = row(3, "message.user", content=prompt, source="unpark")
    wire = _wire(check_in)
    assert wire["content"] == "" and wire["app_note"] is True
    assert check_in["payload"] == {"content": prompt, "source": "unpark"}
    shown = project_event_messages("s", [
        row(1, "message.user", content="Run it", source="user"),
        row(2, "assistant.text_delta", text="Running."), check_in,
        row(4, "assistant.text_delta", text="Still running."),
        row(5, "message.user", content="And now?", source="user"),
        row(6, "assistant.text_delta", text="Done."),
    ])
    assert [m["content"] for m in shown] == ["Run it", "Running.", "Still running.", "And now?", "Done."]
    # The check-in's run has a usage booking of its own, so each reply keeps its cost.
    usage = [{"cost_usd": cost, "duration_ms": 1, "cumulative_cost_usd": total}
             for cost, total in ((1.0, 1.0), (2.0, 3.0), (4.0, 7.0))]
    attach_cost_metadata(shown, "s", usage_entries=usage)
    replies = [m["metadata"] for m in shown if m["role"] == "assistant"]
    assert [m["cost_usd"] for m in replies] == [1.0, 2.0, 4.0]
    assert replies[-1]["total_cost_usd"] == 7.0


async def test_running_command_is_kept_and_checked_in_on_once(mock_db):
    database.create_session(session_id="cmd-coord", profile_id=None, title="c")
    task_registry.start_task("cmd-coord", "cmd-1", "shell", "long job")
    task_registry.mark_monitor_shell_task("cmd-coord", "cmd-1")
    parked = _park("cmd-coord", ["cmd-1"])
    upsert_background_task({
        "task_id": "cmd-1", "session_id": "cmd-coord", "kind": "shell",
        "title": "long job", "status": "running",
        "started_at": _OLD_TS, "updated_at": _OLD_TS,
    })
    engine = _Engine()

    with patch("app.mcp.builtin_tools.is_background_shell_running", return_value=True), \
            patch.object(session_runtime, "execute", new=engine), _read_no_output_file():
        assert await sr.sweep_stalled_parks(warn_seconds=60, force_seconds=120) == 0
        started = await _wait_for_starts(engine, 1)
        assert len(started) == 1
        assert "STILL RUNNING" in started[0]["prompt"] and "cmd-1" in started[0]["prompt"]
        _assert_hidden_from_the_chat(started[0]["prompt"])
        assert get_background_task("cmd-1", "cmd-coord")["status"] == "running"

        # Parked on it again an hour later: no second check-in.
        assert not await sr._force_stalled_park("cmd-coord", parked["id"], 999, progress_window=60)
        assert len(await _wait_for_starts(engine, 1)) == 1

        # Its real result still reaches the chat.
        task_registry.complete_task("cmd-coord", "cmd-1", "completed", summary="all 12 passed")
        await turn_scheduler.on_task_terminal("cmd-coord", {
            "task_id": "cmd-1", "status": "completed", "summary": "all 12 passed", "kind": "shell"})
        started = await _wait_for_starts(engine, 2)
    assert len(started) == 2
    assert "all 12 passed" in started[1]["prompt"]


@pytest.mark.parametrize("launcher_works", [True, False])
async def test_a_nested_swarms_quiet_member_is_left_to_its_launcher(mock_db, launcher_works):
    """The root lists a worker's Swarm members too, but never dispatched them."""
    from types import SimpleNamespace

    from app.core import swarm

    _coordinator("ns-root", [("ns-lead", "tu-lead"), ("ns-quiet", "tu-quiet")])
    _worker_writes("ns-lead", old=not launcher_works)
    _worker_writes("ns-quiet", old=True)
    launch = SimpleNamespace(swarm_id="swarm_ns", coordinator=SimpleNamespace(
        session_id="ns-lead", swarms={"swarm_ns": {"status": "running"}}))

    with patch.dict(swarm.workers, {"ns-quiet": launch}), \
            patch("app.core.turn_scheduler.on_task_terminal") as wake:
        forced = await sr.sweep_stalled_parks(warn_seconds=60, force_seconds=120)

    assert forced == (0 if launcher_works else 1)
    assert [c.args[1]["task_id"] for c in wake.call_args_list] == ([] if launcher_works else ["ns-lead"])
    assert get_background_task("ns-quiet", "ns-root")["status"] == "running"


# =============================================================================
# An agent that still exists is never lost, however quiet it is
# =============================================================================

def _live_agent(worker_id, monkeypatch):
    from app.core import provider_agent_supervisor as supervisor

    _coordinator("nl-chat", [(worker_id, worker_id)])
    supervisor.register_worker(supervisor.WorkerRecord(
        parent_session_id="nl-chat", worker_session_id=worker_id, task_id=worker_id,
        tool_use_id=worker_id, background=True))
    return worker_id


def _live_swarm(worker_id, monkeypatch):
    from types import SimpleNamespace

    from app.core import swarm

    swarm_id, _ = _swarm("nl-chat", [_member(worker_id), _member("nl-next", "queued")])
    monkeypatch.setitem(swarm.coordinators, "nl-chat", SimpleNamespace(
        jobs={swarm_id: SimpleNamespace(done=lambda: False)}, swarms={}))
    return swarm_id


def _live_elsewhere(worker_id, monkeypatch):
    from app.core import background_activity
    from app.db import remote_tasks

    database.create_session(session_id="nl-chat", profile_id=None, title="chat")
    remote_tasks.record_dispatch(
        worker_session_id=worker_id, target_device_id="dev-b", owner_session_id="nl-chat",
        root_session_id="nl-chat", tool_use_id="tu", mode="background", label="far", agent="a")
    # Its device answers every minute; the agent itself has long been quiet.
    remote_tasks.note_contact({worker_id: remote_tasks.RUNNING})
    upsert_background_task({
        "task_id": worker_id, "session_id": "nl-chat", "kind": "agent", "remote_device_id": "dev-b",
        "tool_use_id": "tu", "title": "far", "status": "running",
        "started_at": _OLD_TS, "updated_at": _OLD_TS,
    })
    monkeypatch.setattr(background_activity, "_remote", {
        worker_id: {"last_active": _OLD_TS, "doing": "Bash: npm test"}})
    _park("nl-chat", [worker_id])
    return worker_id


@pytest.mark.parametrize("launch", [_live_agent, _live_swarm, _live_elsewhere])
async def test_a_quiet_agent_that_still_exists_is_kept_and_reported_every_time(
    mock_db, monkeypatch, launch,
):
    task_id = launch("nl-worker", monkeypatch)
    if launch is not _live_elsewhere:
        session_events.append_events("nl-worker", [{"type": "tool.use", "payload": {
            "tool_use_id": "t", "name": "Bash", "input": {"command": "npm test"}}}])
        _worker_writes("nl-worker", old=True)
        with get_db() as conn:
            conn.cursor().execute(
                "DELETE FROM session_events WHERE session_id='nl-worker' AND event_type='message.assistant'")

    with patch("app.core.turn_scheduler.kick"), \
            patch("app.core.turn_scheduler.on_task_terminal") as wake:
        assert await sr.sweep_stalled_parks(warn_seconds=60, force_seconds=120) == 0
        # Another hour of silence: told again, still not settled.
        assert not await sr._force_stalled_park("nl-chat", "t", 7200, progress_window=60)

    wake.assert_not_called()
    assert get_background_task(task_id, "nl-chat")["status"] == "running"
    prompts = [t["prompt"] for t in turns_db.get_queued_turns("nl-chat") if "STILL RUNNING" in t["prompt"]]
    assert len(prompts) == 2
    for prompt in prompts:
        assert "Agents with no recent activity" in prompt and task_id in prompt
        assert "latest step: Bash: npm test" in prompt


async def test_a_later_check_in_leaves_out_work_it_already_told_of(mock_db, monkeypatch):
    """Only the quiet agent is news every time."""
    _live_agent("nl-quiet", monkeypatch)
    _worker_writes("nl-quiet", old=True)
    _dispatch_worker("nl-chat", "nl-busy", "nl-busy")
    _worker_writes("nl-busy")
    _command("nl-chat", "nl-cmd")

    with patch("app.mcp.builtin_tools.is_background_shell_running", side_effect=lambda t: t == "nl-cmd"), \
            patch("app.core.turn_scheduler.kick"):
        for _ in range(2):
            await sr._force_stalled_park("nl-chat", "t", 7200, progress_window=60)

    first, second = [t["prompt"] for t in turns_db.get_queued_turns("nl-chat")]
    assert all(task in first for task in ("nl-quiet", "nl-busy", "nl-cmd"))
    assert "nl-quiet" in second and "nl-busy" not in second and "nl-cmd" not in second


async def test_a_quiet_member_is_reported_while_its_swarm_goes_on(mock_db):
    """The busy one keeps the Swarm alive; it must not hide the stuck one."""
    swarm_id, _ = _swarm("qm-chat", [_member("qm-stuck"), _member("qm-busy")])
    _worker_writes("qm-stuck")
    _worker_writes("qm-busy")

    with patch("app.core.turn_scheduler.kick"), patch("app.core.turn_scheduler.on_task_terminal") as wake:
        for _ in range(2):  # healthy: told once
            await sr._force_stalled_park("qm-chat", "t", 7200, progress_window=60)
        assert len(turns_db.get_queued_turns("qm-chat")) == 1
        with get_db() as conn:
            conn.cursor().execute(
                "UPDATE session_events SET created_at=%s WHERE session_id='qm-stuck'", (_OLD_TS,))
        for _ in range(2):  # one stuck: told every time
            await sr._force_stalled_park("qm-chat", "t", 7200, progress_window=60)

    wake.assert_not_called()
    healthy, *stuck = [t["prompt"] for t in turns_db.get_queued_turns("qm-chat")]
    assert "Agents at work" in healthy and len(stuck) == 2
    for prompt in stuck:
        assert "no recent activity" in prompt and swarm_id in prompt and "- qm-stuck: last active" in prompt


async def test_a_resumed_agent_is_told_of_again(mock_db):
    _coordinator("ra-chat", [("ra-agent", "tu-ra")])
    _worker_writes("ra-agent")

    with patch("app.core.turn_scheduler.kick"):
        for started_at in ("2026-01-01T00:00:00+00:00", "2026-01-02T00:00:00+00:00"):
            task_registry._tasks["ra-chat"]["ra-agent"]["started_at"] = started_at
            for _ in range(2):
                await sr._force_stalled_park("ra-chat", "t", 7200, progress_window=60)
    assert len(turns_db.get_queued_turns("ra-chat")) == 2


async def test_a_check_in_keeps_what_a_waiting_agent_already_found(mock_db):
    """An agent that reports, waits on its own agents and is checked in on
    still sends the whole report."""
    from app.core.provider.harness_adapter import fluid_turn_source

    _coordinator("rp-agent", [("rp-child", "rp-child")])
    _worker_writes("rp-child")
    with patch("app.core.turn_scheduler.kick"):
        await sr._force_stalled_park("rp-agent", "t", 7200, progress_window=60)
    [check_in] = turns_db.get_queued_turns("rp-agent")

    def turn(turn_id, source, text):
        return [{"turn_id": turn_id, "event_type": kind, "payload": payload} for kind, payload in (
            ("turn.started", {"source": source}), ("message.user", {"source": source, "content": "p"}),
            ("assistant.text_delta", {"text": text}), ("turn.completed", {}))]

    events = (turn("t1", "user", "Found two bugs.") + turn("t2", fluid_turn_source(check_in["source"]), "Waiting.")
              + turn("t3", "unpark", "All done."))
    assert provider_agent.closing_text(events, "t3")[0] == ["Found two bugs.", "Waiting.", "All done."]


async def test_a_settled_result_and_a_check_in_both_reach_the_chat(mock_db):
    _coordinator("bt-chat", [("bt-gone", "tu-gone"), ("bt-busy", "tu-busy")])
    _worker_writes("bt-gone", old=True)
    _worker_writes("bt-busy")

    with patch("app.core.turn_scheduler.kick"), patch.object(turn_scheduler, "_kick_after_batch_window"):
        assert await sr.sweep_stalled_parks(warn_seconds=60, force_seconds=120) == 1
    settled, check_in = [t["prompt"] for t in turns_db.get_queued_turns("bt-chat")]
    assert "<task-id>bt-gone</task-id>" in settled
    assert "Agents at work:\n- bt-busy" in check_in


async def test_an_agent_that_is_gone_is_reported_with_its_last_step(mock_db):
    _coordinator("gone-chat", [("gone-worker", "tu-gone")])
    _worker_writes("gone-worker", old=True)

    with patch("app.core.turn_scheduler.on_task_terminal") as wake:
        assert await sr.sweep_stalled_parks(warn_seconds=60, force_seconds=120) == 1
    summary = wake.call_args.args[1]["summary"]
    assert "no longer running anywhere" in summary and "last active" in summary


@pytest.mark.parametrize("reason,delivered", [(sr.PARK_WATCHDOG_REASON, 0), ("reaped", 1)])
async def test_the_chats_terminal_surface_does_not_repeat_a_forced_frame(mock_db, reason, delivered):
    """The repeat arrived after the rearm and used up the genuine report's wake."""
    from app.api.chat_ws_handler import _surface_terminal_notification

    database.create_session(session_id="sf-chat", profile_id=None, title="c")
    with patch("app.core.turn_scheduler.on_task_terminal") as wake:
        await _surface_terminal_notification("sf-chat", {
            "id": "sf-task", "status": "killed", "reason": reason, "kind": "agent", "title": "t"})
    assert wake.await_count == delivered

"""Admission waits for actual executor work, independently of engine phases."""

import ast
import asyncio
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from app.core.provider import session_admission as admission
from app.db import async_database as adb


async def test_close_reaps_already_completed_work_without_delaying_release():
    admission.clear()
    lease = await admission.acquire("completed-before-close")
    future = asyncio.get_running_loop().create_future()
    lease.work.add(future)
    future.set_result(None)
    try:
        admission.close(lease)
        assert lease.exited.is_set()
        assert not lease.work.pending
    finally:
        await asyncio.sleep(0)
        admission.clear()


async def _raw_executor(fn):
    return await asyncio.get_running_loop().run_in_executor(None, fn)


async def _raw_custom_executor(fn):
    return await asyncio.get_running_loop().run_in_executor(adb._event_executor, fn)


@pytest.mark.parametrize("dispatch", [
    adb.run_sync, adb.run_event_write, adb.run_lease, asyncio.to_thread,
    _raw_executor, _raw_custom_executor,
])
@pytest.mark.parametrize("cancel_release", ["none", "before_start", "during"])
async def test_cancelled_thread_still_owns_admission(monkeypatch, dispatch, cancel_release):
    admission.clear()
    monkeypatch.setattr(admission, "get_session_pool", lambda: SimpleNamespace(peek=lambda sid: None))
    started, release, returned = threading.Event(), threading.Event(), threading.Event()
    lease = await admission.acquire("thread-owner")

    def write():
        started.set()
        assert release.wait(5)
        returned.set()

    issuing = asyncio.create_task(dispatch(write))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        issuing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await issuing
        assert lease.work.pending, "caller cancellation hid the still-running thread"
        admission.close(lease)
        if cancel_release != "none":
            owners = [t for t in admission._unattended if t.get_coro().__name__ == "_close_after_writes"]
            assert len(owners) == 1
            if cancel_release == "during":
                await asyncio.sleep(0)
            owners[0].cancel()
            if cancel_release == "during":
                await asyncio.sleep(0)
                owners[0].cancel()
        assert not lease.exited.is_set()
        with pytest.raises(admission.SessionBusyError):
            await admission.acquire("thread-owner")
        release.set()
        await asyncio.wait_for(lease.exited.wait(), 5)
        assert returned.is_set()
        assert not lease.work.pending
        successor = await admission.acquire("thread-owner")
        admission.close(successor)
    finally:
        release.set()
        admission.close(lease)
        await asyncio.wait_for(lease.exited.wait(), 5)
        admission.clear()


async def test_detached_write_producer_is_included_in_release(monkeypatch):
    admission.clear()
    monkeypatch.setattr(admission, "get_session_pool", lambda: SimpleNamespace(peek=lambda sid: None))
    lease = await admission.acquire("detached-producer")
    start = asyncio.Event()
    writes = []

    async def producer():
        await start.wait()
        await adb.run_sync(writes.append, "settled")

    producing = asyncio.create_task(producer())
    adb.keep_in_turn(producing)
    try:
        admission.close(lease)
        assert not lease.exited.is_set()
        start.set()
        await asyncio.wait_for(lease.exited.wait(), 5)
        assert producing.done()
        assert writes == ["settled"]
        assert not lease.work.pending
    finally:
        start.set()
        await asyncio.wait_for(producing, 5)
        await asyncio.wait_for(lease.exited.wait(), 5)
        admission.clear()


@pytest.mark.parametrize("relative", [
    "app/core/provider/harness_adapter.py",
    "app/core/query_engine.py",
    "app/core/query_persistence.py",
    "app/core/user_question_handler.py",
    "app/core/memory_sync.py",
])
def test_turn_app_threads_use_tracked_dispatch(relative):
    root = Path(__file__).resolve().parents[2]
    tree = ast.parse((root / relative).read_text())
    bypasses = [node.lineno for node in ast.walk(tree)
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"to_thread", "run_in_executor"}]
    assert not bypasses, f"Use tracked async_database.run_sync for turn app work: {relative}:{bypasses}"


async def test_nested_event_loop_threads_are_drained_on_the_admission_loop(monkeypatch):
    """The real watch-authorization shape: run_sync -> asyncio.run -> run_sync."""
    admission.clear()
    monkeypatch.setattr(admission, "get_session_pool", lambda: SimpleNamespace(peek=lambda sid: None))
    started, release, outer_returned = threading.Event(), threading.Event(), threading.Event()
    writes = []
    lease = await admission.acquire("nested-loop")
    owner_loop = asyncio.get_running_loop()

    def write():
        started.set()
        assert release.wait(5)
        writes.append("A")

    def sync_watch_check():
        try:
            asyncio.run(adb.run_sync(write))
        finally:
            outer_returned.set()

    issuing = asyncio.create_task(adb.run_sync(sync_watch_check))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        issuing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await issuing
        admission.close(lease)
        await asyncio.sleep(0.02)
        released_with_live_thread = lease.exited.is_set()
        if released_with_live_thread:
            writes.append("B")
        else:
            with pytest.raises(admission.SessionBusyError):
                await admission.acquire("nested-loop")
        pending_loops = {future.get_loop() for future in lease.work.pending}
        release.set()
        assert await asyncio.to_thread(outer_returned.wait, 5)
        await asyncio.wait_for(lease.exited.wait(), 5)
        if not released_with_live_thread:
            successor = await admission.acquire("nested-loop")
            writes.append("B")
            admission.close(successor)
        assert writes == ["A", "B"], "a foreign-loop drain failure admitted B before A's write"
        assert not released_with_live_thread
        assert pending_loops == {owner_loop}
    finally:
        release.set()
        assert await asyncio.to_thread(outer_returned.wait, 5)
        admission.close(lease)
        await asyncio.wait_for(lease.exited.wait(), 5)
        admission.clear()


async def test_failed_drain_does_not_release_admission(monkeypatch, caplog):
    from unittest.mock import AsyncMock

    admission.clear()
    monkeypatch.setattr(admission, "get_session_pool", lambda: SimpleNamespace(peek=lambda sid: None))
    started, release = threading.Event(), threading.Event()
    lease = await admission.acquire("failed-drain")

    def write():
        started.set()
        assert release.wait(5)

    writing = asyncio.create_task(adb.run_sync(write))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        monkeypatch.setattr(lease.work, "drain", AsyncMock(side_effect=RuntimeError("broken drain")))
        admission.close(lease)
        owners = [task for task in admission._unattended
                  if task.get_coro().__name__ == "_close_after_writes"]
        assert len(owners) == 1
        await asyncio.gather(*owners, return_exceptions=True)
        assert not lease.exited.is_set(), "drain failure must fail closed, not admit a successor"
        with pytest.raises(admission.SessionBusyError):
            await admission.acquire("failed-drain")
        assert "keeping admission held" in caplog.text
        lease.work.drain.assert_awaited_once()
        release.set()
        await asyncio.wait_for(writing, 5)
        # Thread recovery alone cannot re-establish a failed ownership proof.
        admission.close(lease)
        assert not lease.exited.is_set()
        with pytest.raises(admission.SessionBusyError, match="Session is busy"):
            await admission.acquire("failed-drain")
    finally:
        release.set()
        await asyncio.wait_for(writing, 5)
        # Explicit recovery, only after the actual write has returned.
        admission._close_now(lease)
        admission.clear()


@pytest.mark.parametrize("terminal", ["done", "interrupted", "error"])
async def test_terminal_reader_queues_followup_behind_its_finishing_route(monkeypatch, terminal):
    admission.clear()
    monkeypatch.setattr(admission, "get_session_pool", lambda: SimpleNamespace(peek=lambda sid: None))
    async def events(lease):
        yield {"type": terminal}

    reader = admission.stream_turn("terminal-followup", events)
    assert (await anext(reader))["type"] == terminal
    lease = admission._holders["terminal-followup"]
    following = asyncio.create_task(admission.acquire("terminal-followup"))
    try:
        await asyncio.sleep(0)
        assert not following.done(), "an announced terminal must wait, not refuse its followup"
        await reader.aclose()
        admission.close(await asyncio.wait_for(following, 5))
    finally:
        await reader.aclose()
        await asyncio.wait_for(lease.exited.wait(), 5)
        result = (await asyncio.gather(following, return_exceptions=True))[0]
        if isinstance(result, admission.Lease):
            admission.close(result)
        admission.clear()


@pytest.mark.parametrize("route", ["direct", "headless", "background"])
async def test_owning_route_waits_for_actual_write_release(monkeypatch, route):
    from unittest.mock import AsyncMock
    from app.core import query_background, query_engine
    from app.core.turn_recorder import TurnRecorder

    admission.clear()
    monkeypatch.setattr(admission, "get_session_pool", lambda: SimpleNamespace(peek=lambda sid: None))
    started, release, returned = threading.Event(), threading.Event(), threading.Event()
    body_done = asyncio.Event()
    sid = "route-release"

    def write():
        started.set()
        assert release.wait(5)
        returned.set()

    async def body(*args, **kwargs):
        writing = asyncio.create_task(adb.run_sync(write))
        assert await asyncio.to_thread(started.wait, 5)
        writing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await writing
        body_done.set()
        return {"type": "done"}

    async def events(lease):
        yield await body()

    if route == "direct":
        async def request():
            return [event async for event in admission.stream_turn(sid, events)]
    elif route == "headless":
        monkeypatch.setattr(query_engine, "_execute_query_turn", body)
        async def request():
            return await query_engine.execute_query("hello", "test", session_id=sid)
    else:
        lease = await admission.acquire(sid)
        monkeypatch.setattr(TurnRecorder, "maybe_create", AsyncMock(return_value=None))
        monkeypatch.setattr(query_background, "_run_background_query_impl", body)
        async def request():
            return await query_background._run_background_query(
                sid, "hello", {}, None, None, None, None, None, lease=lease,
            )

    requesting = asyncio.create_task(request())
    try:
        await asyncio.wait_for(body_done.wait(), 5)
        await asyncio.sleep(0.02)
        assert not requesting.done(), "the owning route returned before its write settled"
        assert not returned.is_set()
        release.set()
        await asyncio.wait_for(requesting, 5)
        assert returned.is_set()
        assert sid not in admission._holders
    finally:
        release.set()
        await asyncio.wait_for(requesting, 5)
        if sid in admission._holders:
            lease = admission._holders[sid]
            admission.close(lease)
            await asyncio.wait_for(lease.exited.wait(), 5)
        admission.clear()


async def test_inherited_watcher_later_calls_do_not_reopen_or_accumulate_admission(monkeypatch):
    admission.clear()
    monkeypatch.setattr(admission, "get_session_pool", lambda: SimpleNamespace(peek=lambda sid: None))
    go = asyncio.Event()
    started, release = threading.Event(), threading.Event()
    lease = await admission.acquire("watcher-context")

    def read():
        started.set()
        assert release.wait(5)
        return 1

    async def watcher():
        await go.wait()
        # This task retains A's context, but is not a registered turn producer.
        assert adb._turn_work.get() is lease.work
        for _ in range(3):
            assert await adb.run_sync(read) == 1

    watching = asyncio.create_task(watcher())
    try:
        admission.close(lease)
        assert lease.exited.is_set() and not watching.done()
        successor = await admission.acquire("watcher-context")
        go.set()
        assert await asyncio.to_thread(started.wait, 5)
        assert lease.work.pending, "a late call still inherits the old tracker"
        assert admission.is_current(successor)
        admission.close(successor)
        assert successor.exited.is_set(), "an old watcher must not block its successor"
        assert lease.exited.is_set(), "late dispatch must not reopen old admission"
        release.set()
        await asyncio.wait_for(watching, 5)
        lease.work.reap_done()
        assert not lease.work.pending, "completed late calls must not pile up"
    finally:
        go.set()
        release.set()
        await asyncio.wait_for(watching, 5)
        admission.clear()


async def test_shutdown_wait_does_not_release_a_shielded_live_thread(monkeypatch):
    admission.clear()
    monkeypatch.setattr(admission, "get_session_pool", lambda: SimpleNamespace(peek=lambda sid: None))
    monkeypatch.setattr(admission, "_SHUTDOWN_WAIT_SECONDS", 0.02)
    started, release, returned = threading.Event(), threading.Event(), threading.Event()
    lease = await admission.acquire("shutdown-thread")

    def write():
        started.set()
        assert release.wait(5)
        returned.set()

    writing = asyncio.create_task(adb.run_sync(write))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        writing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await writing
        admission.close(lease)
        await asyncio.sleep(0)
        await asyncio.wait_for(admission.stop_unattended(), 1)
        assert not returned.is_set()
        assert not lease.exited.is_set(), "shutdown must not admit B over a live thread"
        release.set()
        await asyncio.wait_for(lease.exited.wait(), 5)
        assert returned.is_set()
    finally:
        release.set()
        admission.close(lease)
        await asyncio.wait_for(lease.exited.wait(), 5)
        admission.clear()

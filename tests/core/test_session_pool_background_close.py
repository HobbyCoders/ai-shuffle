"""An evicted chat closes in the background: the chat that needed its slot does
not wait, the evicted chat waits for its own old process, and shutdown leaves
no process behind."""

import asyncio
import os
import subprocess
import sys
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import psutil
import pytest

import app.core.session_pool as sp
from app.core.session_context import get_current_session_id, set_current_session_id
from app.core.session_pool import SessionPool, SessionState, retire_if_replaced
from app.core.task_registry import task_registry


@pytest.fixture(autouse=True)
def _isolate():
    task_registry.reset_all()
    sp._terminated_trees.clear()
    yield
    task_registry.reset_all()
    sp._terminated_trees.clear()


def _state(release: "asyncio.Event | None" = None, pid=None) -> SessionState:
    """A pooled client whose disconnect ends only when ``release`` is set."""
    adapter = MagicMock()
    adapter.is_alive.return_value = True
    adapter.subprocess_pid.return_value = pid
    adapter.replaced_by_another_engine = AsyncMock(return_value=False)

    async def disconnect(*args, **kwargs):
        adapter.closing_as = get_current_session_id()
        if release is not None:
            await release.wait()

    adapter.disconnect = AsyncMock(side_effect=disconnect)
    adapter.disconnect_transport = AsyncMock(side_effect=disconnect)
    return SessionState(adapter=adapter, is_connected=True, last_activity=datetime.now(timezone.utc))


async def _started(state):
    while not state.adapter.disconnect.await_count:
        await asyncio.sleep(0.001)


def _process():
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])


@pytest.mark.asyncio
async def test_a_starting_chat_does_not_wait_for_the_evicted_one():
    release = asyncio.Event()
    pool = SessionPool(max_size=1)
    old = _state(release)
    pool.put("old", old)
    set_current_session_id("new")
    try:
        assert await asyncio.wait_for(pool.evict_if_needed(), 2) == "old"
        assert pool.peek("old") is None and old.is_connected is False
        await asyncio.wait_for(_started(old), 2)
        # Its errors name the chat that is closing, not the one that evicted it.
        assert old.adapter.closing_as == "old"
        assert get_current_session_id() == "new"
    finally:
        release.set()
        set_current_session_id(None)
    await asyncio.wait_for(pool.wait_closed("old"), 2)
    assert not pool._closing and not pool._background_teardowns


@pytest.mark.asyncio
async def test_the_evicted_chat_waits_for_its_own_process_and_cleanup():
    release, order = asyncio.Event(), []
    pool = SessionPool(max_size=1)

    async def cleanup(session_id, reason):
        order.append(f"cleaned {session_id}")

    pool.set_eviction_callback(cleanup)
    pool.put("old", _state(release))
    await pool.evict_if_needed()

    async def come_back(session_id):
        await retire_if_replaced(pool, session_id)
        order.append(f"{session_id} reconnects")

    back = asyncio.create_task(come_back("old"))
    await asyncio.wait_for(come_back("other"), 2)
    await asyncio.sleep(0.02)
    assert order == ["other reconnects"]
    release.set()
    await asyncio.wait_for(back, 2)
    assert order == ["other reconnects", "cleaned old", "old reconnects"]


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", ["remove", "contains"])
async def test_a_caller_that_needs_the_process_gone_still_gets_that(caller):
    """Checkout cleanup and rewind go on to delete files the process may use."""
    release = asyncio.Event()
    pool = SessionPool(max_size=1)
    pool.put("old", _state(release))
    await pool.evict_if_needed()
    assert pool.contains("old") and "old" not in pool
    removal = asyncio.create_task(pool.remove("old"))
    await asyncio.sleep(0.02)
    assert not removal.done()
    release.set()
    assert await asyncio.wait_for(removal, 2) is None
    assert not pool.contains("old")


@pytest.mark.asyncio
async def test_a_burst_of_starts_cannot_pile_up_closing_processes():
    pool = SessionPool(max_size=5)
    releases = [asyncio.Event() for _ in range(5)]
    for index, release in enumerate(releases):
        pool.put(f"old-{index}", _state(release))
    started = []

    async def start(index):
        await pool.evict_if_needed()
        started.append(index)
        pool.put(f"new-{index}", _state())
        pool.peek(f"new-{index}").is_streaming = True

    starts = [asyncio.create_task(start(index)) for index in range(5)]
    await asyncio.sleep(0.05)
    # Two may start beside a closing process; the others wait for an exit.
    assert len(started) == pool.MAX_OVERLAPPING_CLOSES == 2
    releases[0].set()
    await asyncio.wait_for(asyncio.gather(*starts), 2)
    assert len(started) == 5
    for release in releases:
        release.set()
    await asyncio.gather(*pool._closing)


@pytest.mark.asyncio
async def test_a_start_never_waits_past_its_own_victim():
    pool = SessionPool(max_size=1)
    never, mine = asyncio.Event(), asyncio.Event()
    for index in range(3):
        pool.put(f"broken-{index}", _state(never))
        await pool.remove_broken(f"broken-{index}")
    pool.put("old", _state(mine))
    start = asyncio.create_task(pool.evict_if_needed())
    await asyncio.sleep(0.02)
    assert not start.done()
    mine.set()
    assert await asyncio.wait_for(start, 2) == "old"
    assert len(pool._closing) == 3
    never.set()
    await asyncio.gather(*pool._closing)


@pytest.mark.asyncio
async def test_a_cancelled_start_leaves_the_teardown_running():
    release = asyncio.Event()
    pool = SessionPool(max_size=1)
    old = _state(release)
    pool.put("old", old)
    evict = asyncio.create_task(pool._do_evict("old", old))
    await asyncio.wait_for(_started(old), 2)
    evict.cancel()
    with pytest.raises(asyncio.CancelledError):
        await evict
    assert pool.contains("old")
    release.set()
    await asyncio.wait_for(pool.wait_closed("old"), 2)


@pytest.mark.asyncio
async def test_a_process_that_will_not_close_is_killed_before_its_chat_goes_on(monkeypatch):
    process, release = _process(), asyncio.Event()
    monkeypatch.setattr(SessionPool, "CLOSE_WAIT_SECONDS", 0.05)
    pool = SessionPool(max_size=1)
    try:
        pool.put("old", _state(release, pid=process.pid))
        await pool.evict_if_needed()
        assert pool.closing_pids() == {process.pid}
        await asyncio.wait_for(pool.wait_closed("old"), 5)
        assert process.wait(timeout=5) != 0
    finally:
        release.set()
        process.kill()
        process.wait()


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["evicted", "broken"])
async def test_shutdown_waits_for_or_kills_a_client_still_closing(monkeypatch, how):
    monkeypatch.setattr(SessionPool, "SHUTDOWN_CLOSE_SECONDS", 0.4)
    pool = SessionPool(max_size=1)
    release = asyncio.Event()

    async def close(session_id):
        await (pool.evict_if_needed() if how == "evicted" else pool.remove_broken(session_id))

    # One that closes in time is waited for.
    quick = _state(release)
    pool.put("quick", quick)
    await close("quick")
    asyncio.get_running_loop().call_later(0.05, release.set)
    await asyncio.wait_for(pool.shutdown(), 5)
    assert release.is_set() and not pool._closing

    process = _process()
    try:
        pool.put("stuck", _state(asyncio.Event(), pid=process.pid))
        await close("stuck")
        await asyncio.wait_for(pool.shutdown(), 5)
        assert process.wait(timeout=5) != 0
    finally:
        process.kill()
        process.wait()


def test_a_reused_pid_is_never_killed():
    process = _process()
    try:
        client = sp._ClosingClient("old", "delegated", process.pid, evicted=True)
        client.started -= 100  # the number now belongs to a later process
        client.descendants = [(process.pid, client.started)]
        sp._kill_process_tree(client)
        assert psutil.Process(process.pid).is_running() and process.poll() is None
    finally:
        process.kill()
        process.wait()


@pytest.mark.asyncio
async def test_a_closing_cli_is_counted_and_not_reported_as_a_leak(monkeypatch):
    from app.core import resource_monitor

    release, seen = asyncio.Event(), []
    pool = SessionPool(max_size=1)
    pool.put("old", _state(release, pid=os.getpid()))
    monkeypatch.setattr(sp, "_session_pool", pool)
    monkeypatch.setattr(resource_monitor, "_untracked_session_clis",
                        lambda pids: (seen.append(pids), (0, 0))[1])
    monkeypatch.setattr(sp, "snapshot_descendants", lambda pid: [])
    monkeypatch.setattr(sp, "reap_closed_subprocess", AsyncMock())
    await pool.evict_if_needed()
    try:
        metrics = await resource_monitor._collect_metrics()
    finally:
        release.set()
    assert metrics["pool_closing"] == 1 and metrics["pool_delegated"] == 0
    assert seen == [{os.getpid()}]
    await pool.wait_closed("old")

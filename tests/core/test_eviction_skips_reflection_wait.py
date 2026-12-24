"""Making room for a new chat waits for the old CLI to stop, not for its reflection.

An eviction used to hold the incoming chat until the evicted chat's session
reflection answered, up to the five-second close grace. Reflection starts only
after the CLI is gone, so nothing the new chat needs depends on it. Everything
else about the close is still waited for: these tests use a real process.
"""

from __future__ import annotations

import asyncio
import sys
import threading

import psutil
import pytest
from fluid.codemode import journal
from fluid.engine.delegated import DelegatedLoop
from fluid.store.base import MemoryStore
from fluid.tools.registry import ToolRegistry

from app.core.provider import session_admission
from app.core.provider.harness_adapter import HarnessAdapter
from app.core.session_pool import SessionPool, SessionState, subprocess_pid

# Like the CLI: exits by itself a moment after its stdin closes.
_CLI = "import sys, time; sys.stdin.read(); time.sleep(0.3)"


class _Reflection:
    """A learner drain that runs until released, noting whether the CLI still ran."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.release = threading.Event()
        self.cli_running_at_start: bool | None = None
        self.finished = False

    async def aclose(self) -> None:
        self.cli_running_at_start = psutil.pid_exists(self.pid)
        # Off the loop, as saving a learned fact is.
        await asyncio.to_thread(self.release.wait, 10)
        self.finished = True


async def _pooled_chat(pool: SessionPool, session_id: str) -> tuple[int, _Reflection]:
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", _CLI,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    loop = DelegatedLoop(store=MemoryStore(), model="opus", registry=ToolRegistry(), claude_cmd=["claude"])
    loop._proc = proc
    loop._journal = reflection = _Reflection(proc.pid)
    adapter = HarnessAdapter()
    adapter._engine, adapter._connected = loop, True
    adapter._provider_kind, adapter._is_delegated = "delegated", True
    state = SessionState(adapter=adapter, is_connected=True)
    pool.put(session_id, state)
    assert subprocess_pid(state) == proc.pid
    return proc.pid, reflection


@pytest.mark.asyncio
async def test_an_eviction_returns_when_the_cli_is_gone_and_cleanup_ran_not_when_reflection_ends():
    pool = SessionPool(max_size=1)
    cleaned: list[tuple[str, bool]] = []
    pid, reflection = await _pooled_chat(pool, "old")

    async def cleanup(session_id: str, _reason: str) -> None:
        cleaned.append((session_id, psutil.pid_exists(pid)))

    pool.set_eviction_callback(cleanup)
    try:
        # Well inside the five-second grace a waiting close would use up.
        assert await asyncio.wait_for(pool.evict_if_needed(), 4) == "old"

        assert not psutil.pid_exists(pid)
        assert cleaned == [("old", False)]
        assert reflection.cli_running_at_start is False
        assert not reflection.finished
    finally:
        reflection.release.set()
    # App shutdown still waits for a reflection an eviction left running.
    await pool.shutdown()
    assert reflection.finished


@pytest.mark.asyncio
async def test_the_incoming_turn_can_end_while_the_evicted_chats_reflection_runs():
    pool = SessionPool(max_size=1)
    _pid, reflection = await _pooled_chat(pool, "old")
    lease = await session_admission.acquire("new")
    try:
        await asyncio.wait_for(pool.evict_if_needed(), 4)
        assert session_admission._current_lease.get() is lease
        # The turn's release waits for every thread it started; the evicted
        # chat's reflection must not be one of them.
        await asyncio.wait_for(session_admission.close_and_wait(lease), 2)
        assert not reflection.finished
    finally:
        reflection.release.set()
        await journal.finish_drains(budget=2)


@pytest.mark.asyncio
async def test_a_cancelled_start_still_stops_the_evicted_cli():
    pool = SessionPool(max_size=1)
    pid, reflection = await _pooled_chat(pool, "old")
    engine = pool.peek("old").adapter._engine
    starting = asyncio.create_task(pool.evict_if_needed())
    while engine._proc is not None:  # until the close has begun stopping the CLI
        await asyncio.sleep(0.01)
    starting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(starting, 5)
    assert not psutil.pid_exists(pid)
    reflection.release.set()
    await journal.finish_drains(budget=2)

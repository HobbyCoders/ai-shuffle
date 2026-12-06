"""A delegated loop must give back its OS resources however its close ends.

The app closes a loop under a deadline (``HarnessAdapter.disconnect_transport``).
When the CLI was slow to exit, that deadline cancelled ``aclose()`` before it
closed the bridge's socket server, and the loop was then dropped. uvloop keeps
only TCP servers alive, so the garbage collector took the unix one: Python's
socket finalizer closed the descriptor, then uvloop's handle closed the same
number again. A file a worker thread opened in that gap lost its descriptor,
which is how a static-asset response came out the wrong length.
"""

from __future__ import annotations

import asyncio
import gc
import os
import shutil
import sys
import warnings
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from fluid.engine import delegated
from fluid.engine.delegated import DelegatedLoop
from fluid.events.model import ErrorEvent
from fluid.events.ops import UserTurn
from fluid.store.base import MemoryStore
from fluid.tools.registry import ToolOutcome, ToolRegistry, ToolSpec

from app.core.provider.fluid_pg_store import PgFluidStore
from app.core.provider.harness_adapter import HarnessAdapter
from app.core.session_pool import SessionPool, SessionState

posix_only = pytest.mark.skipif(os.name == "nt", reason="exercises unix sockets and process groups")

# A stand-in CLI that does not exit when its stdin closes.
_STUBBORN = "import time\nprint('up', flush=True)\ntime.sleep(60)\n"


def _registry() -> ToolRegistry:
    async def handler(input, ctx):
        return ToolOutcome(text="ok")

    registry = ToolRegistry()
    registry.register_builtin(
        ToolSpec(name="mcp__builtins__Probe", description="Probe", input_schema={}), handler,
    )
    return registry


async def _loop_with_bridge() -> DelegatedLoop:
    loop = DelegatedLoop(store=MemoryStore(), model="opus", registry=_registry(), claude_cmd=["claude"])
    await loop._start_bundled_server()
    assert loop._socket_server is not None and loop._socket_server.is_serving()
    assert os.path.exists(loop._socket_path)
    return loop


async def _spawn(loop: DelegatedLoop, source: str) -> asyncio.subprocess.Process:
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", source,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    loop._proc = proc
    return proc


def _assert_released(loop: DelegatedLoop, socket_path: str, tmpdir: str) -> None:
    assert not loop._socket_server.is_serving()
    assert loop._socket_server not in delegated._OPEN_BRIDGE_SERVERS
    assert not os.path.exists(socket_path)
    assert not Path(tmpdir).exists()


@posix_only
@pytest.mark.asyncio
async def test_a_failing_process_stop_still_frees_the_bridge(monkeypatch):
    loop = await _loop_with_bridge()
    socket_path, tmpdir = loop._socket_path, loop._tmpdir

    async def boom(**_kwargs):
        raise RuntimeError("stop failed")

    monkeypatch.setattr(loop, "_stop_process", boom)
    with pytest.raises(RuntimeError, match="stop failed"):
        await loop.aclose()

    _assert_released(loop, socket_path, tmpdir)


@posix_only
def test_a_dropped_loop_leaves_uvloop_no_unclosed_server_to_collect():
    """The failing shape itself: real uvloop, close cut short, loop dropped."""
    uvloop = pytest.importorskip("uvloop")

    async def scenario() -> None:
        loop = await _loop_with_bridge()
        proc = await _spawn(loop, _STUBBORN)
        await proc.stdout.readline()
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(loop.aclose(), timeout=0.3)
        del loop, proc
        gc.collect()
        await asyncio.sleep(0)

    event_loop = uvloop.new_event_loop()
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            event_loop.run_until_complete(scenario())
            gc.collect()
    finally:
        event_loop.close()

    unclosed = [str(w.message) for w in caught if "Server" in str(w.message) and "unclosed" in str(w.message)]
    assert not unclosed, unclosed


class _SlowJournal:
    def __init__(self, seconds: float = 30) -> None:
        self.started = False
        self.finished = False
        self.seconds = seconds

    async def aclose(self) -> None:
        self.started = True
        await asyncio.sleep(self.seconds)
        self.finished = True


@asynccontextmanager
async def _resumed_turn_reading_its_cli(monkeypatch):
    """A resumed turn waiting on its CLI's first frame, as a rejected handle looks."""
    store = MemoryStore()
    sid = (await store.create_session()).session_id
    await store.set_cli_session_id(sid, "good-handle")
    loop = DelegatedLoop(
        store=store, model="opus", registry=_registry(), claude_cmd=["claude"],
        session_id=sid, cli_session_id="good-handle",
    )
    await loop._start_bundled_server()
    spawned = []

    async def fake_ensure_process():
        if loop._proc is None:
            loop._spawn_resume = loop.cli_session_id
            spawned.append(await _spawn(loop, "import sys\nsys.stdin.read()\n"))
        return loop._proc

    monkeypatch.setattr(loop, "_ensure_process", fake_ensure_process)
    await loop.submit(UserTurn(content="hello"))
    turn = loop._turn_task
    try:
        async with asyncio.timeout(10):
            while loop._live_mapper is None:
                assert not turn.done(), f"the turn never reached its CLI: {loop.bus.log(sid)}"
                await asyncio.sleep(0.01)
        yield SimpleNamespace(loop=loop, store=store, sid=sid, turn=turn, spawned=spawned)
    finally:
        # Here, so a failure cannot hang on what it left running.
        turn.cancel()
        await asyncio.gather(turn, return_exceptions=True)
        for proc in spawned:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        loop._release_bridge_resources()


async def _assert_only_the_turn_ended(run: SimpleNamespace) -> None:
    # A turn wrongly left running gets its chance to retry before the checks.
    await asyncio.sleep(0.2)
    assert run.turn.cancelled(), "the turn outlived the close"
    assert len(run.spawned) == 1, "stopping the CLI started another one"
    assert run.spawned[0].returncode is not None
    assert run.loop._proc is None
    assert run.loop.cli_session_id == "good-handle"
    assert (await run.store.get_session(run.sid)).cli_session_id == "good-handle"


@posix_only
@pytest.mark.asyncio
async def test_dropping_a_session_mid_turn_keeps_its_resume_handle(monkeypatch):
    """Stopping the CLI under a resumed turn must not look like a refused resume.

    The turn sees end of output before any frame, which is how a rejected
    ``--resume`` looks. If it took that at face value it would clear a good
    handle and leave a new CLI running after the session was dropped.
    """
    async with _resumed_turn_reading_its_cli(monkeypatch) as run:
        loop = run.loop
        socket_path, tmpdir = loop._socket_path, loop._tmpdir
        flushes = []

        async def spy_flush(session_id):
            flushes.append(session_id)

        monkeypatch.setattr(loop, "_flush_events", spy_flush)
        published = len(loop.bus.log(run.sid))
        adapter = HarnessAdapter()
        adapter._engine = loop
        pool = SessionPool()
        pool.put("dead", SessionState(adapter=adapter, is_connected=True))
        await pool.remove_dead("dead")
        await asyncio.gather(*pool._background_teardowns)

        await _assert_only_the_turn_ended(run)
        assert len(loop.bus.log(run.sid)) == published
        assert not flushes
        _assert_released(loop, socket_path, tmpdir)


@posix_only
@pytest.mark.asyncio
async def test_an_abandoned_loop_starts_and_publishes_nothing_more():
    loop = await _loop_with_bridge()
    meta = await loop._ensure_session()
    wake = asyncio.create_task(asyncio.sleep(60))
    loop._background_wake_task = wake
    question_wake = asyncio.create_task(asyncio.sleep(60))
    loop._question_wake_task = question_wake
    retry = asyncio.get_running_loop().call_later(60, lambda: None)
    loop._background_wake_retry = retry
    loop._background_completions = {"task": object()}

    await loop.release_abandoned()

    assert wake.cancelled() and question_wake.cancelled()
    assert retry.cancelled() and loop._background_wake_retry is None
    loop._background_wake_task = None
    loop._kick_background_wake()
    assert loop._background_wake_task is None, "a wake could still spawn a CLI"
    with pytest.raises(RuntimeError, match="released"):
        await loop.submit(UserTurn(content="hello"))
    assert loop._turn_task is None
    before = len(loop.bus.log(meta.session_id))
    await loop._emit(ErrorEvent(session_id=meta.session_id, turn_id="turn", message="late"))
    assert len(loop.bus.log(meta.session_id)) == before


@pytest.mark.asyncio
async def test_an_abandoned_loops_held_deltas_stay_uncommitted(monkeypatch):
    """A read flushes the store's batch, and nothing should reach the database
    from an engine another may have replaced."""

    async def no_write(*args, **kwargs):
        raise AssertionError("an abandoned loop's deltas reached the database")

    monkeypatch.setattr("app.core.provider.fluid_pg_store.run_event_write", no_write)
    store = PgFluidStore()
    loop = DelegatedLoop(store=store, model="opus", registry=_registry(), claude_cmd=["claude"])
    sid = "abandoned"
    loop._session = SimpleNamespace(session_id=sid)
    store._pending_events[sid] = [object()]
    store._pending_since[sid] = 0.0
    store._pending_bytes[sid] = 4

    await loop.release_abandoned()
    await store.flush_events(sid)

    assert sid not in store._pending_events
    assert sid not in store._pending_since
    assert sid not in store._pending_bytes


@posix_only
@pytest.mark.asyncio
async def test_a_close_from_an_already_cancelled_task_still_finishes():
    """A turn's ``finally`` can close the loop; only a new cancel may cut it short."""
    loop = await _loop_with_bridge()
    loop._journal = journal = _SlowJournal()
    journal.aclose = _noted_quick_close(journal)
    loop._turn_task = asyncio.create_task(asyncio.sleep(30))
    await asyncio.sleep(0)

    async def closer():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await loop.aclose()
            raise

    task = asyncio.create_task(closer())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert loop._turn_task.cancelled()
    assert journal.finished


def _noted_quick_close(journal: _SlowJournal):
    async def aclose() -> None:
        journal.started = journal.finished = True

    return aclose


@posix_only
def test_a_bridge_nobody_closed_is_kept_from_the_collector():
    """Whatever path drops a loop unclosed, uvloop must not collect its server."""
    uvloop = pytest.importorskip("uvloop")

    async def scenario() -> None:
        already_open = set(delegated._OPEN_BRIDGE_SERVERS)
        loop = await _loop_with_bridge()
        socket_path, tmpdir = loop._socket_path, loop._tmpdir
        del loop
        gc.collect()
        await asyncio.sleep(0)
        try:
            _, writer = await asyncio.open_unix_connection(socket_path)
            writer.close()
        finally:
            for server in delegated._OPEN_BRIDGE_SERVERS - already_open:
                server.close()
                delegated._OPEN_BRIDGE_SERVERS.discard(server)
            shutil.rmtree(tmpdir, ignore_errors=True)

    event_loop = uvloop.new_event_loop()
    try:
        event_loop.run_until_complete(scenario())
    finally:
        event_loop.close()

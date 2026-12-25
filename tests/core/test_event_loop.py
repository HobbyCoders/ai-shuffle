"""Child processes on the server's loop: same behaviour as asyncio, without fork()."""
import asyncio
import os
import signal
import subprocess
import sys

import psutil
import pytest

if not sys.platform.startswith("linux"):
    pytest.skip("the server uses this loop on Linux only", allow_module_level=True)

from app.core import event_loop

PIPE = asyncio.subprocess.PIPE


def run(main):
    return asyncio.run(main(), loop_factory=event_loop.Loop)


@pytest.fixture(params=["pidfd", "thread"], autouse=True)
def exit_notice(request, monkeypatch):
    if request.param == "thread":
        def unavailable(pid, flags=0):
            raise OSError("not on this kernel")
        monkeypatch.setattr(event_loop.os, "pidfd_open", unavailable)


def test_children_start_through_popen_and_keep_their_streams_env_and_directory(tmp_path):
    async def main():
        proc = await asyncio.create_subprocess_exec(
            "/bin/sh", "-c", "cat; pwd; echo $ONLY; echo oops >&2; exit 7",
            stdin=PIPE, stdout=PIPE, stderr=PIPE, cwd=tmp_path, env={"ONLY": "this"},
            start_new_session=True)
        assert isinstance(proc._transport.get_extra_info("subprocess"), subprocess.Popen)
        assert os.getsid(proc.pid) == proc.pid
        big = b"x" * 1_000_000 + b"\n"
        out, err = await proc.communicate(big)
        return out == big + f"{tmp_path}\nthis\n".encode(), err, proc.returncode
    assert subprocess._USE_VFORK
    assert run(main) == (True, b"oops\n", 7)


def test_shell_and_many_at_once():
    async def one(n):
        proc = await asyncio.create_subprocess_shell(f"echo {n}; exit {n % 5}", stdout=PIPE)
        out, _ = await proc.communicate()
        return int(out), proc.returncode

    async def main():
        await one(0)  # the loop opens its own machinery with the first child
        descriptors = len(os.listdir("/proc/self/fd"))
        results = await asyncio.gather(*(one(n) for n in range(60)))
        await asyncio.sleep(0.05)
        return results, len(os.listdir("/proc/self/fd")) - descriptors
    results, leaked = run(main)
    assert results == [(n, n % 5) for n in range(60)]
    assert leaked <= 0


def test_signals_report_the_real_status_even_when_popen_reaps_first():
    async def main():
        codes = []
        for stop in ("kill", "terminate"):
            proc = await asyncio.create_subprocess_exec("/bin/sleep", "60")
            getattr(proc, stop)()
            codes.append(await asyncio.wait_for(proc.wait(), 5))
        proc = await asyncio.create_subprocess_exec("/bin/sh", "-c", "exit 3")
        # Popen.send_signal polls: it may collect the exit before the loop hears of it.
        while proc._transport.get_extra_info("subprocess").poll() is None:
            pass
        codes.append(await asyncio.wait_for(proc.wait(), 5))
        with pytest.raises(ProcessLookupError):
            proc.kill()
        return codes
    assert run(main) == [-signal.SIGKILL, -signal.SIGTERM, 3]


def test_a_program_that_does_not_exist_raises_and_leaves_the_loop_working():
    async def main():
        with pytest.raises(FileNotFoundError):
            await asyncio.create_subprocess_exec("/no/such/program", stdout=PIPE)
        proc = await asyncio.create_subprocess_exec("/bin/true")
        return await proc.wait()
    assert run(main) == 0


def test_only_libuv_closes_a_pipe_it_was_given(monkeypatch):
    """A second close would hit whatever another thread opened under that number."""
    handed, closed = [], []
    fileno, close = event_loop._End.fileno, os.close
    monkeypatch.setattr(event_loop._End, "fileno", lambda end: handed.append(fileno(end)) or handed[-1])
    monkeypatch.setattr(event_loop.os, "close", lambda fd: (closed.append(fd), close(fd)))

    async def main():
        proc = await asyncio.create_subprocess_exec("/bin/cat", stdin=PIPE, stdout=PIPE, stderr=PIPE)
        ours = set(handed)
        closed.clear()
        assert await proc.communicate(b"hi") == (b"hi", b"")
        await asyncio.sleep(0.05)
        return ours & set(closed), [fd for fd in ours if os.path.exists(f"/proc/self/fd/{fd}")]
    assert run(main) == (set(), [])
    assert len(handed) == 3


def test_a_killed_child_is_waited_for_even_if_nobody_reads_its_output():
    async def main():
        proc = await asyncio.create_subprocess_exec(
            "/bin/sh", "-c", "yes & exec sleep 60", stdout=PIPE, start_new_session=True)
        await asyncio.sleep(0.2)  # the reader is paused with its buffer full
        try:
            proc.kill()
            return await asyncio.wait_for(proc.wait(), 5)
        finally:
            os.killpg(proc.pid, signal.SIGKILL)  # yes still holds the pipe
    assert run(main) == -signal.SIGKILL


@pytest.mark.parametrize("yields", range(6))
def test_cancelling_a_spawn_kills_the_child_and_frees_its_pipes(monkeypatch, yields):
    started = []
    popen = subprocess.Popen
    monkeypatch.setattr(event_loop.subprocess, "Popen",
                        lambda *a, **k: started.append(popen(*a, **k)) or started[-1])

    async def main():
        # libuv keeps one spare descriptor from the first pipe on.
        await (await asyncio.create_subprocess_exec("/bin/true", stdout=PIPE)).communicate()
        descriptors = len(os.listdir("/proc/self/fd"))
        spawn = asyncio.create_task(asyncio.create_subprocess_exec(
            "/bin/sleep", "60", stdin=PIPE, stdout=PIPE, stderr=PIPE))
        for _ in range(yields):
            await asyncio.sleep(0)
        spawn.cancel()
        result = (await asyncio.gather(spawn, return_exceptions=True))[0]
        if not isinstance(result, asyncio.CancelledError):  # it finished first
            result.kill()
            await result.communicate()
            del result
        del spawn
        await asyncio.sleep(0.2)
        assert all(proc.poll() == -signal.SIGKILL for proc in started[1:])
        return len(os.listdir("/proc/self/fd")) - descriptors
    assert run(main) <= 0


def test_a_loop_closed_over_a_running_child_ends_at_once_and_frees_its_descriptors():
    event_loop.Loop().close()  # the first loop of a process opens a pipe that libuv keeps
    before = len(os.listdir("/proc/self/fd"))

    async def main():
        proc = await asyncio.create_subprocess_exec("/bin/sleep", "60", stdout=PIPE)
        asyncio.get_running_loop().create_task(
            asyncio.create_subprocess_exec("/bin/sleep", "60", stdout=PIPE))
        await asyncio.sleep(0)
        return proc.pid
    pid = asyncio.run(asyncio.wait_for(main(), 5), loop_factory=event_loop.Loop)
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    assert len(os.listdir("/proc/self/fd")) <= before


def test_cancelling_a_wait_leaves_the_child_and_its_status_intact():
    async def main():
        proc = await asyncio.create_subprocess_exec("/bin/sleep", "0.3")
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(proc.wait(), 0.05)
        return await asyncio.wait_for(proc.wait(), 5)
    assert run(main) == 0


def test_a_child_that_is_done_before_the_caller_hears_of_it_loses_nothing(monkeypatch):
    """Output and exit can both arrive while the other pipes are still connecting."""
    connect = event_loop._Child.connect

    async def slow(child, fd, end):
        await connect(child, fd, end)
        await asyncio.sleep(0.1)

    monkeypatch.setattr(event_loop._Child, "connect", slow)

    async def main():
        proc = await asyncio.create_subprocess_exec(
            "/bin/sh", "-c", "echo out; echo err >&2; exit 4", stdout=PIPE, stderr=PIPE)
        return await asyncio.wait_for(proc.communicate(), 5), proc.returncode
    assert run(main) == ((b"out\n", b"err\n"), 4)

    told, done = [], None

    class Recorder(asyncio.SubprocessProtocol):
        def pipe_data_received(self, fd, data):
            told.append((fd, data))

        def pipe_connection_lost(self, fd, exc):
            told.append((fd, None))

        def connection_lost(self, exc):
            told.append("lost")
            done.set()

    async def record():
        nonlocal done
        done = asyncio.Event()
        await asyncio.get_running_loop().subprocess_exec(
            Recorder, "/bin/sh", "-c", "echo out; echo err >&2", stdin=None)
        await asyncio.wait_for(done.wait(), 5)
        await asyncio.sleep(0.05)
    run(record)
    assert told[-1] == "lost" and sorted(told[:-1], key=repr) == [
        (1, None), (1, b"out\n"), (2, None), (2, b"err\n")]


def test_a_caller_that_fails_to_take_the_child_does_not_leave_it_running():
    async def main():
        before = set(psutil.Process().children())
        with pytest.raises(ValueError):
            await asyncio.create_subprocess_exec("/bin/sleep", "60", stdout=PIPE, limit=0)
        for _ in range(100):
            if set(psutil.Process().children()) == before:
                return
            await asyncio.sleep(0.02)
        pytest.fail("the child is still running")
    run(main)

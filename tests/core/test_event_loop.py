"""Child processes on the server's loop: same behaviour as asyncio, without fork()."""
import asyncio
import os
import signal
import subprocess
import sys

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


def test_cancelling_a_wait_leaves_the_child_and_its_status_intact():
    async def main():
        proc = await asyncio.create_subprocess_exec("/bin/sleep", "0.3")
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(proc.wait(), 0.05)
        return await asyncio.wait_for(proc.wait(), 5)
    assert run(main) == 0

"""The server's event loop: uvloop, but starting child processes the cheap way.

uvloop starts a child with a plain ``fork()`` on the loop's own thread, and the
kernel copies this process's page tables first. The cost grows with our memory:
20 ms per child at 600 MB, and nothing else on the loop runs meanwhile. Every
shell command, git call and agent CLI paid that, for every open chat.

``subprocess.Popen`` uses ``vfork``, which copies nothing (0.6 ms at any size), so
on Linux children start through Popen, with their pipes and exit served by this loop.
macOS and Windows already start children without copying, and cannot import this.
"""
from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import threading
from typing import Any, Callable

import uvloop

logger = logging.getLogger(__name__)


class _End:
    """Our end of a pipe on its way to libuv, which then alone may close it.

    uvloop also calls ``close()`` on the object it was given, after libuv closed the
    descriptor. By then the number can belong to a file another thread just opened,
    so closing here does nothing once libuv has asked for the number.
    """

    def __init__(self, fd: int) -> None:
        self._fd = fd
        self._ours = True

    def fileno(self) -> int:
        self._ours = False
        return self._fd

    def close(self) -> None:
        if self._ours:
            self._ours = False
            os.close(self._fd)


class _Pipe(asyncio.Protocol):
    def __init__(self, child: "_Child", fd: int) -> None:
        self._child, self._fd = child, fd

    def data_received(self, data: bytes) -> None:
        self._child.tell("pipe_data_received", self._fd, data)

    def connection_lost(self, exc: Exception | None) -> None:
        self._child.pipe_lost(self._fd, exc)

    def pause_writing(self) -> None:
        self._child.protocol.pause_writing()

    def resume_writing(self) -> None:
        self._child.protocol.resume_writing()


class _Child(asyncio.SubprocessTransport):
    """What asyncio.subprocess.Process talks to; behaves like uvloop's own transport."""

    def __init__(self, loop: "Loop", protocol: Any, proc: subprocess.Popen, pipes: set[int]) -> None:
        super().__init__({"subprocess": proc})
        self._loop, self.protocol, self._proc = loop, protocol, proc
        self._returncode: int | None = None
        self._waiters: list[asyncio.Future] = []
        self._pipes: dict[int, Any] = {}
        self._open_pipes = pipes  # all of them from the start, connected or not
        self._closed = self._lost = False
        # What happened before the caller knew of this child, in order.
        self._untold: list[tuple] | None = []

    def tell(self, event: str, *args: Any) -> None:
        if self._untold is not None:
            self._untold.append((event, *args))
        else:
            self._loop.call_soon(getattr(self.protocol, event), *args)

    def introduce(self) -> None:
        self.protocol.connection_made(self)
        untold, self._untold = self._untold or [], None
        for event in untold:
            self.tell(*event)

    # -- exit ---------------------------------------------------------------

    def watch_exit(self) -> None:
        pid = self._proc.pid
        try:
            fd = os.pidfd_open(pid)
        except OSError:  # an old kernel, or no descriptor left
            threading.Thread(target=self._wait_in_thread, name=f"child-exit-{pid}", daemon=True).start()
            return
        self._loop.exit_fds.add(fd)
        self._loop.add_reader(fd, self._on_pidfd, fd)

    def _on_pidfd(self, fd: int) -> None:
        # poll(), not waitpid(): Popen reaps under its own lock, and send_signal()
        # may already have done it. Only Popen then still knows the exit status.
        returncode = self._proc.poll()
        if returncode is None:
            return
        self._loop.remove_reader(fd)
        self._loop.exit_fds.discard(fd)
        os.close(fd)
        self._exited(returncode)

    def _wait_in_thread(self) -> None:
        returncode = self._proc.wait()
        try:
            self._loop.call_soon_threadsafe(self._exited, returncode)
        except RuntimeError:  # the loop closed first: nobody is left to tell
            logger.debug("Child %s exited after its loop closed", self._proc.pid)

    def _exited(self, returncode: int) -> None:
        # Waiters wake on the exit alone. A pipe can stay open long after it: a
        # grandchild holds it, or nobody reads what is still in it.
        self._returncode = returncode
        for waiter in self._waiters:
            if not waiter.done():
                waiter.set_result(None)
        self._waiters.clear()
        self.tell("process_exited")
        self._finish_if_done()

    async def _wait(self) -> int:
        if self._returncode is None:
            waiter = self._loop.create_future()
            self._waiters.append(waiter)
            await waiter
        assert self._returncode is not None
        return self._returncode

    # -- pipes --------------------------------------------------------------

    async def connect(self, fd: int, end: _End) -> None:
        connect = self._loop.connect_write_pipe if fd == 0 else self._loop.connect_read_pipe
        self._pipes[fd], _ = await connect(lambda: _Pipe(self, fd), end)

    def pipe_lost(self, fd: int, exc: Exception | None) -> None:
        self._open_pipes.discard(fd)
        self.tell("pipe_connection_lost", fd, exc)
        self._finish_if_done()

    def _finish_if_done(self) -> None:
        if self._returncode is not None and not self._open_pipes and not self._lost:
            self._lost = True
            self.tell("connection_lost", None)

    # -- asyncio.SubprocessTransport ----------------------------------------

    def get_pid(self) -> int:
        return self._proc.pid

    def get_returncode(self) -> int | None:
        return self._returncode

    def get_pipe_transport(self, fd: int) -> Any:
        return self._pipes.get(fd)

    def get_protocol(self) -> Any:
        return self.protocol

    def set_protocol(self, protocol: Any) -> None:
        self.protocol = protocol

    def send_signal(self, signal: int) -> None:
        if self._returncode is not None:
            raise ProcessLookupError()
        self._proc.send_signal(signal)

    def terminate(self) -> None:
        if self._returncode is not None:
            raise ProcessLookupError()
        self._proc.terminate()

    def kill(self) -> None:
        if self._returncode is not None:
            raise ProcessLookupError()
        self._proc.kill()

    def is_closing(self) -> bool:
        return self._closed

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for pipe in self._pipes.values():
            pipe.close()
        if self._returncode is None:
            try:
                self._proc.kill()
            except OSError:
                pass


class Loop(uvloop.Loop):
    def __init__(self) -> None:
        super().__init__()
        self.exit_fds: set[int] = set()

    def close(self) -> None:
        super().close()
        while self.exit_fds:  # children that outlive the loop
            os.close(self.exit_fds.pop())

    async def _spawn(self, protocol_factory: Callable[[], Any], command: Any, shell: bool,
                     stdin: Any, stdout: Any, stderr: Any, env: Any = None, **kwargs: Any) -> tuple[Any, Any]:
        for name, only in (("universal_newlines", False), ("text", None), ("encoding", None),
                           ("errors", None), ("bufsize", 0)):
            if kwargs.pop(name, only) not in (only, False):
                raise ValueError(f"{name} is not supported")
        protocol = protocol_factory()
        ends: dict[int, _End] = {}
        child_ends: list[int] = []
        try:
            streams = [stdin, stdout, stderr]
            try:
                for fd, wanted in enumerate(streams):
                    if wanted == subprocess.PIPE:
                        read, write = os.pipe()
                        ours, streams[fd] = (write, read) if fd == 0 else (read, write)
                        ends[fd] = _End(ours)
                        child_ends.append(streams[fd])
                proc = subprocess.Popen(command, shell=shell, bufsize=0, stdin=streams[0],
                                        stdout=streams[1], stderr=streams[2],
                                        env=env, **kwargs)  # the caller's choice, passed on
            finally:
                for fd in child_ends:
                    os.close(fd)
            child = _Child(self, protocol, proc, set(ends))
            try:
                child.watch_exit()
                for fd, end in ends.items():
                    await child.connect(fd, end)
                child.introduce()
            except BaseException:
                child.close()
                raise
        finally:
            for end in ends.values():
                end.close()  # only those libuv never took
        return child, protocol

    async def subprocess_exec(self, protocol_factory: Callable[[], Any], program: Any, *args: Any,
                              stdin: Any = subprocess.PIPE, stdout: Any = subprocess.PIPE,
                              stderr: Any = subprocess.PIPE, **kwargs: Any) -> tuple[Any, Any]:
        if kwargs.pop("shell", False):
            raise ValueError("shell must be False")
        return await self._spawn(protocol_factory, (program, *args), False, stdin, stdout, stderr, **kwargs)

    async def subprocess_shell(self, protocol_factory: Callable[[], Any], cmd: Any, *,
                               stdin: Any = subprocess.PIPE, stdout: Any = subprocess.PIPE,
                               stderr: Any = subprocess.PIPE, **kwargs: Any) -> tuple[Any, Any]:
        if not kwargs.pop("shell", True):
            raise ValueError("shell must be True")
        return await self._spawn(protocol_factory, cmd, True, stdin, stdout, stderr, **kwargs)


class Policy(uvloop.EventLoopPolicy):
    def _loop_factory(self) -> Loop:
        return Loop()


def install() -> None:
    """Use this loop from here on. Linux only: see the module docstring."""
    asyncio.set_event_loop_policy(Policy())

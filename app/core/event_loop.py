"""The server's event loop: uvloop, but starting child processes the cheap way.

uvloop starts a child with a plain ``fork()`` on the loop's own thread, and the
kernel copies this process's page tables first. The cost grows with our memory:
20 ms per child at 600 MB, and nothing else on the loop runs meanwhile. Every
shell command, git call and agent CLI paid that, for every open chat.

``subprocess.Popen`` uses ``vfork``, which copies nothing (0.6 ms at any size), so
on Linux children start through asyncio's own Popen-based transport on this loop.
macOS and Windows already start children without copying, and cannot import this.
"""
from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import threading
from asyncio import unix_events
from typing import Any, Callable

import uvloop

logger = logging.getLogger(__name__)


class _Transport(unix_events._UnixSubprocessTransport):
    """asyncio's transport, told about the exit by a pidfd instead of a watcher."""

    def watch_exit(self) -> None:
        pid = self._proc.pid
        try:
            fd = os.pidfd_open(pid)
        except OSError:  # an old kernel, or no descriptor left
            threading.Thread(target=self._wait_in_thread, name=f"child-exit-{pid}", daemon=True).start()
            return
        self._loop.add_reader(fd, self._on_exit, fd)

    def _on_exit(self, fd: int) -> None:
        # poll(), not waitpid(): Popen reaps under its own lock, and send_signal()
        # may already have done it. Only Popen then still knows the exit status.
        returncode = self._proc.poll()
        if returncode is None:
            return
        self._loop.remove_reader(fd)
        os.close(fd)
        self._process_exited(returncode)

    def _wait_in_thread(self) -> None:
        returncode = self._proc.wait()
        try:
            self._loop.call_soon_threadsafe(self._process_exited, returncode)
        except RuntimeError:  # the loop closed first: nobody is left to tell
            logger.debug("Child %s exited after its loop closed", self._proc.pid)


class Loop(uvloop.Loop):
    async def _spawn(self, protocol_factory: Callable[[], Any], command: Any, shell: bool,
                     stdin: Any, stdout: Any, stderr: Any, **kwargs: Any) -> tuple[Any, Any]:
        for name, only in (("universal_newlines", False), ("text", None), ("encoding", None),
                           ("errors", None), ("bufsize", 0)):
            if kwargs.pop(name, only) not in (only, False):
                raise ValueError(f"{name} is not supported")
        protocol = protocol_factory()
        waiter = self.create_future()
        transport = _Transport(self, protocol, command, shell, stdin, stdout, stderr, 0,
                               waiter=waiter, **kwargs)
        transport.watch_exit()
        try:
            await waiter
        except BaseException:
            transport.close()
            await transport._wait()
            raise
        return transport, protocol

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

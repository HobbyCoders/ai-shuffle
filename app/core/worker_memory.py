"""Keep the worker's memory flat between bursts, on its own.

Started with the app and running until it stops: nothing to press or to schedule.
What each step does and why is documented where it lives.
"""
from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable

from app.core import claude_cli_home, page_cache
from app.core.config import settings
from app.core.owner_auth import container_marker_present
from app.core.private_storage import AGENT_ISOLATION_FLAG
from app.db import base

logger = logging.getLogger(__name__)

_LONGEST_PAUSE_SECONDS = 3600.0


def _steps(stop: Callable[[], bool]) -> dict[str, Callable[[], object]]:
    # Every platform: a connection costs memory wherever PostgreSQL runs.
    steps: dict[str, Callable[[], object]] = {"idle database connections": base.close_idle_connections}
    # Cached files count as a container's memory, and only there.
    if container_marker_present():
        # The CLI writes to its own home, which CLAUDE_CONFIG_DIR may move. Often both are one folder.
        for folder in {os.path.realpath(path): path for path in (
                settings.get_claude_projects_dir, claude_cli_home.default_dir() / "projects")}.values():
            steps[f"finished transcripts in {folder}"] = functools.partial(
                page_cache.Transcripts().run_once, folder, stop)
    return steps


def _ceiling_command() -> list[str] | None:
    """With agent isolation on, this account cannot open the database's files, and
    the container supervisor holds the ceiling."""
    if not container_marker_present() or os.environ.get(AGENT_ISOLATION_FLAG) == "on":
        return None
    return [sys.executable, "-I", page_cache.__file__,
            *map(str, page_cache.postgres_folders(settings.effective_data_dir))]


async def _hold_file_cache() -> None:
    """The ceiling on cached database files, in a process of its own (about 7 MB).

    A thread here would have to wait for the interpreter after each file it asked about,
    and while the app computes, a look at the whole database took 18 seconds instead of
    0.05. In the app's process group and at its priority; it ends with the app, however
    that ends. It gets no environment: it needs none, and this one holds keys.
    """
    if (command := _ceiling_command()) is None:
        return
    pause = page_cache.INTERVAL_SECONDS
    while True:
        began, child = time.monotonic(), None
        # Of several failures in a row only the first is worth more than a debug line.
        level = logging.WARNING if pause == page_cache.INTERVAL_SECONDS else logging.DEBUG
        try:
            child = await asyncio.create_subprocess_exec(
                *command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env={})
            async for line in child.stdout:
                text = line.decode(errors="replace").rstrip()
                logger.log(logging.INFO if text.startswith("[FileCache] gave back") else
                           logging.WARNING if text.startswith("[FileCache]") else level, "%s", text)
            reason: object = f"it ended with {await child.wait()}"
        except (OSError, ValueError) as error:  # it cannot be started, or a line without end
            reason = error
        finally:
            if child is not None and child.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    child.kill()  # it only reads: nothing is left half done
                await child.communicate()
        if time.monotonic() - began >= _LONGEST_PAUSE_SECONDS:
            pause, level = page_cache.INTERVAL_SECONDS, logging.WARNING
        logger.log(level, "Worker memory: nothing holds down the cached database files for now, "
                   "as the process for it does not run (%s). Next try in %d s", reason, pause)
        await asyncio.sleep(pause)
        pause = min(2 * pause, _LONGEST_PAUSE_SECONDS)


async def maintain_worker_memory() -> None:
    # Cancelling this task does not reach a step that is running in its thread.
    stopping = threading.Event()
    steps, failed = _steps(stopping.is_set), set()
    ceiling = asyncio.create_task(_hold_file_cache(), name="file-cache")
    try:
        while True:
            await asyncio.sleep(page_cache.INTERVAL_SECONDS)
            for name, step in steps.items():
                try:
                    await asyncio.to_thread(step)
                    failed.discard(name)
                except Exception:
                    logger.log(logging.DEBUG if name in failed else logging.WARNING,
                               "Worker memory: %s could not be given back this time", name, exc_info=True)
                    failed.add(name)
    finally:
        stopping.set()
        ceiling.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await ceiling

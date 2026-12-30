"""Keep the worker's memory flat between bursts, on its own.

Started with the app and running until it stops: nothing to press or to schedule.
What each step does and why is documented where it lives.
"""
from __future__ import annotations

import asyncio
import functools
import logging
import os
import threading
from collections.abc import Callable

from app.core import claude_cli_home, page_cache
from app.core.config import settings
from app.core.owner_auth import container_marker_present
from app.core.private_storage import AGENT_ISOLATION_FLAG
from app.db import base

logger = logging.getLogger(__name__)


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


def _hold_file_cache(stopping: threading.Event) -> None:
    """With agent isolation on, this account cannot open the database's files, and
    the container supervisor holds the ceiling."""
    if container_marker_present() and os.environ.get(AGENT_ISOLATION_FLAG) != "on":
        page_cache.FileCacheCeiling(page_cache.postgres_folders(settings.effective_data_dir)).hold(
            stopping, lambda error: logger.warning(
                "Worker memory: cached database files could not be given back this time", exc_info=error))


async def maintain_worker_memory() -> None:
    # Cancelling this task does not reach a step that is running in its thread.
    stopping = threading.Event()
    steps, failed = _steps(stopping.is_set), set()
    _hold_file_cache(stopping)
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

"""An engine close that outlasts its deadline only because the learner is
still reflecting is an INFO line, not a WARNING.

On a real install the WARNING "[HarnessAdapter] engine.aclose() timed out
after 5.0s" came about 40 times a day, every one followed (median 2.9 s,
at most 23 s later) by the learner's session-reflection pass finishing. That
drain is shielded and has its own budget: the deadline ends only the close's
wait. A close that timed out on anything else (the CLI still stopping, a
steer check, a bridge request still being answered) keeps the WARNING, even
when reflection has already started.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from typing import Any

import pytest
from fluid.engine.claude_mod_compaction import COMPACT_PATH
from fluid.engine.delegated import DelegatedLoop
from fluid.store.base import MemoryStore
from fluid.tools.registry import ToolRegistry

from app.core.provider.harness_adapter import HarnessAdapter

posix_only = pytest.mark.skipif(os.name == "nt", reason="exercises unix sockets and process groups")
LOGGER = "app.core.provider.harness_adapter"
_STUBBORN = "import time\nprint('up', flush=True)\ntime.sleep(60)\n"


class _SlowJournal:
    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.finished = False

    async def aclose(self) -> None:
        await asyncio.sleep(self.seconds)
        self.finished = True


def _close_lines(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == LOGGER and "close" in r.getMessage().lower()]


async def _adapter(loop: DelegatedLoop) -> HarnessAdapter:
    adapter = HarnessAdapter()
    adapter._engine = loop
    return adapter


async def _learner_only(caplog) -> None:
    loop = DelegatedLoop(store=MemoryStore(), model="opus", registry=ToolRegistry(), claude_cmd=["claude"])
    loop._journal = journal = _SlowJournal(seconds=0.6)

    await (await _adapter(loop)).disconnect_transport(grace_period=0.2)

    lines = _close_lines(caplog)
    assert [r.levelno for r in lines] == [logging.INFO], caplog.text
    assert "reflection is still finishing" in lines[0].getMessage()
    await asyncio.wait_for(asyncio.shield(journal._drain_task), timeout=5)
    assert journal.finished


async def _still_stopping_the_cli(caplog) -> None:
    loop = DelegatedLoop(store=MemoryStore(), model="opus", registry=ToolRegistry(), claude_cmd=["claude"])
    loop._journal = _SlowJournal(seconds=0.6)
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", _STUBBORN,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, start_new_session=True,
    )
    loop._proc = proc
    await proc.stdout.readline()

    await (await _adapter(loop)).disconnect_transport(grace_period=0.2)

    lines = _close_lines(caplog)
    assert [r.levelno for r in lines] == [logging.WARNING], caplog.text
    assert "timed out" in lines[0].getMessage()


async def _still_answering_a_bridge_request(caplog) -> None:
    release = asyncio.Event()
    loop = DelegatedLoop(store=MemoryStore(), model="opus", registry=ToolRegistry(), claude_cmd=["claude"])

    async def slow_compaction(body: Any) -> dict[str, Any]:
        await release.wait()
        return {"skip": "x"}

    loop._compact_mod_messages = slow_compaction
    await loop._ensure_session()
    await loop._start_bundled_server()
    loop._journal = _SlowJournal(seconds=0.6)
    _, writer = await asyncio.open_unix_connection(loop._socket_path)
    raw = json.dumps({"v": 1, "messages": []}).encode()
    writer.write((
        f"POST {COMPACT_PATH} HTTP/1.1\r\nHost: localhost\r\n"
        f"Authorization: Bearer {loop._mod_token}\r\n"
        f"Content-Type: application/json\r\nContent-Length: {len(raw)}\r\n\r\n"
    ).encode() + raw)
    await writer.drain()
    for _ in range(500):
        if loop.bridge_work.oldest_age() is not None:
            break
        await asyncio.sleep(0.01)
    try:
        await (await _adapter(loop)).disconnect_transport(grace_period=0.2)
    finally:
        release.set()
        writer.close()

    lines = _close_lines(caplog)
    assert [r.levelno for r in lines] == [logging.WARNING], caplog.text


async def _reflection_started_but_close_still_busy(caplog) -> None:
    # The close has started reflection, then times out waiting for a steer
    # check still reading a transcript: not "only the learner is left".
    loop = DelegatedLoop(store=MemoryStore(), model="opus", registry=ToolRegistry(), claude_cmd=["claude"])
    loop._journal = journal = _SlowJournal(seconds=0.6)
    scan = asyncio.create_task(asyncio.sleep(30))
    loop._steer_scans.add(scan)
    try:
        await (await _adapter(loop)).disconnect_transport(grace_period=0.2)
        assert journal._drain_task is not None and not journal._drain_task.done()
    finally:
        scan.cancel()

    lines = _close_lines(caplog)
    assert [r.levelno for r in lines] == [logging.WARNING], caplog.text


@posix_only
@pytest.mark.asyncio
async def test_only_a_close_left_with_the_learner_drain_is_downgraded(caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    for scenario in (
        _learner_only, _still_stopping_the_cli, _still_answering_a_bridge_request,
        _reflection_started_but_close_still_busy,
    ):
        caplog.clear()
        await scenario(caplog)

"""A real Claude Code loop's bridge keeps its session in a real pool.

End to end on the producing path: the DelegatedLoop's own bundled server
answers the Claude mod's compaction POST, the adapter reads the loop's
``bridge_work``, and the session pool's idle decision sees it. Before the fix
the pool evicted this session while the compaction was still running (seen on
a real install: evicted at 06:50:52.653, compaction finished 70 ms later).
"""

import asyncio
import json
import types
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.provider.harness_adapter import HarnessAdapter
from app.core.session_pool import IdlePolicy, SessionPool, SessionState
from fluid.engine.claude_mod_compaction import COMPACT_PATH
from fluid.engine.delegated import DelegatedLoop
from fluid.store.base import MemoryStore
from fluid.tools.registry import ToolRegistry


async def _until(predicate, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("timed out")
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_pool_does_not_evict_a_session_mid_compaction():
    release = asyncio.Event()
    loop = DelegatedLoop(store=MemoryStore(), model="m", registry=ToolRegistry())

    async def slow_compaction(body: Any) -> dict[str, Any]:
        await release.wait()
        return {"skip": "x"}

    loop._compact_mod_messages = slow_compaction
    await loop._ensure_session()
    await loop._start_bundled_server()

    adapter = MagicMock()
    adapter.disconnect = AsyncMock()
    adapter.subprocess_pid.return_value = None
    # The adapter's real accessor, reading this real loop.
    adapter.bridge_work_age = partial(
        HarnessAdapter.bridge_work_age, types.SimpleNamespace(_engine=loop)
    )
    now = datetime.now(timezone.utc)
    pool = SessionPool(max_size=8, idle_policy=IdlePolicy(
        hot_size=2, hot_idle_seconds=1800, cold_idle_seconds=420,
        detached_grace_seconds=180, min_idle_floor_seconds=60,
    ))
    pool.set_attachment_probe(lambda _sid: False)  # nobody watching it
    pool._pool["s"] = SessionState(
        adapter=adapter, is_connected=True,
        last_activity=now - timedelta(seconds=62),
        detached_since=now - timedelta(seconds=600),
    )
    try:
        reader, writer = await asyncio.open_unix_connection(loop._socket_path)
        raw = json.dumps({"v": 1, "messages": []}).encode()
        writer.write((
            f"POST {COMPACT_PATH} HTTP/1.1\r\nHost: localhost\r\n"
            f"Authorization: Bearer {loop._mod_token}\r\n"
            f"Content-Type: application/json\r\nContent-Length: {len(raw)}\r\n\r\n"
        ).encode() + raw)
        await writer.drain()
        await _until(lambda: loop.bridge_work.oldest_age() is not None)

        assert await pool.evict_idle() == []  # mid-compaction: kept
        adapter.disconnect.assert_not_awaited()

        release.set()
        assert b"200" in await reader.readline()  # the CLI got its answer
        writer.close()
        await _until(lambda: loop.bridge_work.oldest_age() is None)

        assert await pool.evict_idle() == ["s"]  # then the intended limits apply
    finally:
        release.set()
        await loop.aclose()

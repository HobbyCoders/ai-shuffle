"""The bridge says which requests it is still answering.

Seen on a real install: the host's session pool idle-evicted a Claude Code
session 70 ms before Fluid finished the compaction the CLI's mod had asked
for, because nothing told the pool that work was running on the session's
behalf. ``BridgeWork`` is that signal: one entry per request being answered,
removed when the request's own work ends, caller or no caller. The connection
the CLI's tool server keeps open between calls is not work.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from typing import Any

import pytest

from fluid.engine.claude_mod_compaction import COMPACT_PATH
from fluid.engine.delegated import DelegatedLoop
from fluid.store.base import MemoryStore
from fluid.tools.mcp.bundled_server import BridgeWork, JsonHttpRoute, serve_registry_socket
from fluid.tools.registry import ToolCtx, ToolOutcome, ToolRegistry, ToolSpec


@pytest.fixture
def sock_dir():
    # AF_UNIX paths are short; pytest's tmp_path can exceed the limit.
    path = tempfile.mkdtemp(prefix="fl-work-", dir="/tmp")
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


async def _until(predicate, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("timed out")
        await asyncio.sleep(0.01)


def _post(body: dict[str, Any], token: str) -> bytes:
    raw = json.dumps(body).encode()
    return (
        f"POST {COMPACT_PATH} HTTP/1.1\r\nHost: localhost\r\n"
        f"Authorization: Bearer {token}\r\nContent-Type: application/json\r\n"
        f"Content-Length: {len(raw)}\r\n\r\n"
    ).encode() + raw


def _blocking_registry(release: asyncio.Event, ran: list[str]) -> ToolRegistry:
    reg = ToolRegistry()

    async def effect(args: dict, ctx: ToolCtx) -> ToolOutcome:
        await release.wait()
        ran.append("ran")
        return ToolOutcome(text="Done")

    reg.register_builtin(
        ToolSpec(name="Effect", description="d", input_schema={"type": "object", "properties": {}}),
        effect,
    )
    return reg


async def test_a_compaction_post_counts_while_answered_and_clears_after(sock_dir):
    release = asyncio.Event()
    work = BridgeWork()

    async def route(body: Any) -> dict[str, Any]:
        await release.wait()
        return {"skip": "x"}

    path = os.path.join(sock_dir, "b.sock")
    server = await serve_registry_socket(
        ToolRegistry(), path, token="tool-token", http_token="mod-token",
        http_routes={COMPACT_PATH: JsonHttpRoute(route, 1 << 20)}, work=work,
    )
    try:
        reader, writer = await asyncio.open_unix_connection(path)
        writer.write(_post({"v": 1}, "mod-token"))
        await writer.drain()
        await _until(lambda: work.oldest_age() is not None)
        release.set()
        assert b"200" in await reader.readline()
        await _until(lambda: work.oldest_age() is None)
        writer.close()
    finally:
        server.close()
        await server.wait_closed()


async def test_an_open_connection_between_calls_is_not_work(sock_dir):
    """The CLI's tool server holds its connection for the whole session."""
    release = asyncio.Event()
    ran: list[str] = []
    work = BridgeWork()
    path = os.path.join(sock_dir, "t.sock")
    server = await serve_registry_socket(
        _blocking_registry(release, ran), path, ToolCtx(), token="tok", work=work,
    )
    try:
        reader, writer = await asyncio.open_unix_connection(path)
        await asyncio.sleep(0.05)
        assert work.oldest_age() is None  # connected, asking nothing

        writer.write((json.dumps(
            {"op": "call", "name": "Effect", "arguments": {}, "token": "tok"}
        ) + "\n").encode())
        await writer.drain()
        await _until(lambda: work.oldest_age() is not None)
        release.set()
        assert json.loads(await reader.readline())
        await _until(lambda: work.oldest_age() is None)
        await asyncio.sleep(0.05)
        assert work.oldest_age() is None  # still connected, idle again
        writer.close()
    finally:
        server.close()
        await server.wait_closed()


async def test_work_clears_when_the_caller_died_mid_call(sock_dir):
    """A stopped CLI does not leave a request counted forever: the entry goes
    when the call's own work ends, though its answer has nowhere to go."""
    release = asyncio.Event()
    ran: list[str] = []
    work = BridgeWork()
    path = os.path.join(sock_dir, "t.sock")
    server = await serve_registry_socket(
        _blocking_registry(release, ran), path, ToolCtx(), token="tok", work=work,
    )
    try:
        _, writer = await asyncio.open_unix_connection(path)
        writer.write((json.dumps(
            {"op": "call", "name": "Effect", "arguments": {}, "token": "tok"}
        ) + "\n").encode())
        await writer.drain()
        await _until(lambda: work.oldest_age() is not None)
        writer.close()
        await writer.wait_closed()
        await asyncio.sleep(0.05)
        release.set()
        await _until(lambda: ran == ["ran"] and work.oldest_age() is None)
    finally:
        server.close()
        await server.wait_closed()


async def test_a_cancelled_request_clears():
    work = BridgeWork()
    started = asyncio.Event()

    async def request() -> None:
        with work.track():
            started.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(request())
    await started.wait()
    assert work.oldest_age() is not None
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert work.oldest_age() is None


async def test_the_delegated_loop_reports_its_compaction_route_in_flight():
    """The producing path: the loop's own bridge, its own compaction route."""
    release = asyncio.Event()
    loop = DelegatedLoop(store=MemoryStore(), model="m", registry=ToolRegistry())

    async def slow_compaction(body: Any) -> dict[str, Any]:
        await release.wait()
        return {"skip": "x"}

    loop._compact_mod_messages = slow_compaction  # type: ignore[method-assign]
    await loop._ensure_session()
    await loop._start_bundled_server()
    try:
        assert loop.bridge_work.oldest_age() is None
        reader, writer = await asyncio.open_unix_connection(loop._socket_path)
        writer.write(_post({"v": 1, "messages": []}, loop._mod_token))
        await writer.drain()
        await _until(lambda: loop.bridge_work.oldest_age() is not None)
        release.set()
        assert b"200" in await reader.readline()
        await _until(lambda: loop.bridge_work.oldest_age() is None)
        writer.close()
    finally:
        await loop.aclose()

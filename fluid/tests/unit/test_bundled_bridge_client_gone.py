"""A bridge client that leaves before its answer is one quiet line, not a crash.

Seen on a real install: the session pool stopped a Claude Code CLI while
Fluid was still answering the mod's compaction POST. Writing the 200 answer
raised ``ConnectionResetError``; the route's failure path then wrote a 500 to
the closed transport and raised again, and asyncio logged "Unhandled
exception in client_connected_cb" (twice). The same applies to a tool call
whose CLI went away while the tool ran: the tool's effect has happened, only
its answer has nowhere to go.

The other direction: the parent closing the socket before it answers a call
used to reach the CLI as an empty *successful* result.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import tempfile
from contextlib import asynccontextmanager
from typing import Any

import pytest

from fluid.tools.mcp.bundled_server import (
    JsonHttpRoute,
    _reply_result,
    _socket_rpc,
    serve_registry_socket,
)
from fluid.tools.registry import ToolCtx, ToolOutcome, ToolRegistry, ToolSpec

try:
    import uvloop
except ImportError:  # pragma: no cover - the app installs it
    uvloop = None

LOOPS = ["asyncio"] + (["uvloop"] if uvloop is not None else [])


@pytest.fixture(params=LOOPS)
def run(request):
    """Run a coroutine on a fresh loop of each kind.

    The installed app runs on uvloop, whose closed transport raises
    RuntimeError on write; the stdlib loop raises ConnectionResetError.
    """
    if request.param == "uvloop":
        return uvloop.run
    return asyncio.run


@pytest.fixture
def sock_dir():
    # AF_UNIX paths are short; pytest's tmp_path can exceed the limit.
    path = tempfile.mkdtemp(prefix="fl-gone-", dir="/tmp")
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@asynccontextmanager
async def _capture_loop_errors():
    loop = asyncio.get_running_loop()
    errors: list[dict[str, Any]] = []
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: errors.append(context))
    try:
        yield errors
    finally:
        loop.set_exception_handler(previous)


async def _hang_up(sock_path: str, payload: bytes) -> None:
    """Send ``payload`` and close at once, as a CLI that is stopped does."""
    reader, writer = await asyncio.open_unix_connection(sock_path)
    writer.write(payload)
    await writer.drain()
    writer.close()
    await writer.wait_closed()


async def _until(predicate, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("timed out")
        await asyncio.sleep(0.01)


def test_http_client_gone_mid_answer_is_one_quiet_line(run, sock_dir, caplog):
    caplog.set_level(logging.DEBUG, logger="fluid.tools.mcp.bundled_server")
    async def scenario() -> None:
        release = asyncio.Event()
        answered = asyncio.Event()

        async def route(body: Any) -> dict[str, Any]:
            await release.wait()
            answered.set()
            return {"messages": ["x" * 200_000]}

        path = os.path.join(sock_dir, "b.sock")
        server = await serve_registry_socket(
            ToolRegistry(), path, token="tool-token", http_token="mod-token",
            http_routes={"/claude-mod/compact": JsonHttpRoute(route, 1 << 20)},
        )
        try:
            async with _capture_loop_errors() as errors:
                raw = json.dumps({"v": 1}).encode()
                await _hang_up(path, (
                    "POST /claude-mod/compact HTTP/1.1\r\nHost: localhost\r\n"
                    "Authorization: Bearer mod-token\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {len(raw)}\r\n\r\n"
                ).encode() + raw)
                await asyncio.sleep(0.05)
                release.set()
                await answered.wait()
                await _until(lambda: "client left" in caplog.text or errors)
                await asyncio.sleep(0.05)
            assert errors == []
            gone = [r for r in caplog.records if "client left" in r.getMessage()]
            assert len(gone) == 1, caplog.text
            assert gone[0].levelno == logging.INFO
            assert not [r for r in caplog.records if r.levelno >= logging.WARNING], caplog.text
        finally:
            server.close()
            await server.wait_closed()

    run(scenario())


@pytest.mark.parametrize("reply", ["y" * 200_000, "Done"], ids=["long", "short"])
def test_tool_call_client_gone_runs_once_and_logs_one_line(run, sock_dir, caplog, reply):
    caplog.set_level(logging.DEBUG, logger="fluid.tools.mcp.bundled_server")
    async def scenario() -> None:
        release = asyncio.Event()
        runs: list[str] = []
        reg = ToolRegistry()

        async def effect(args: dict, ctx: ToolCtx) -> ToolOutcome:
            await release.wait()
            runs.append("ran")
            return ToolOutcome(text=reply)

        reg.register_builtin(
            ToolSpec(name="Effect", description="d", input_schema={"type": "object", "properties": {}}),
            effect,
        )
        path = os.path.join(sock_dir, "t.sock")
        server = await serve_registry_socket(reg, path, ToolCtx(), token="tok")
        try:
            async with _capture_loop_errors() as errors:
                await _hang_up(path, (json.dumps(
                    {"op": "call", "name": "Effect", "arguments": {}, "token": "tok"}
                ) + "\n").encode())
                await asyncio.sleep(0.05)
                release.set()
                await _until(lambda: "client left" in caplog.text or errors)
                await asyncio.sleep(0.05)
            assert errors == []
            assert runs == ["ran"]  # the effect happened once; nothing re-ran it
            gone = [r for r in caplog.records if "client left" in r.getMessage()]
            assert len(gone) == 1, caplog.text
            assert gone[0].levelno == logging.INFO
            assert "Effect" in gone[0].getMessage()
        finally:
            server.close()
            await server.wait_closed()

    run(scenario())


def test_parent_closing_before_its_answer_is_an_error_not_an_empty_success(run, sock_dir):
    import mcp.types as t
    async def scenario() -> None:

        path = os.path.join(sock_dir, "p.sock")

        async def close_after_request(reader, writer):
            await reader.readline()
            writer.close()

        server = await asyncio.start_unix_server(close_after_request, path=path)
        try:
            data = await _socket_rpc(path, {"op": "call", "name": "Effect", "arguments": {}}, "tok")
        finally:
            server.close()
            await server.wait_closed()
        result = _reply_result(t, data)
        is_error = getattr(result, "isError", None)
        if is_error is None:
            is_error = getattr(result, "is_error")
        assert is_error is True
        text = result.content[0].text
        assert "may have run" in text

    run(scenario())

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
import contextlib
import json
import os
import shutil
import tempfile

import pytest

from fluid.tools.mcp.bundled_server import client_gone, ends_with_client, serve_registry_socket
from fluid.tools.registry import ToolCtx, ToolOutcome, ToolRegistry, ToolSpec
from tests.unit.bridge_client import running_child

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


def test_parent_closing_before_its_answer_is_an_error_not_an_empty_success(run, sock_dir):
    async def scenario() -> None:
        path = os.path.join(sock_dir, "p.sock")

        async def close_after_request(reader, writer):
            await reader.readline()
            writer.close()

        server = await asyncio.start_unix_server(close_after_request, path=path)
        try:
            async with running_child(path, "tok") as child:
                result = await child.call("Effect")
        finally:
            server.close()
            await server.wait_closed()
        assert result["isError"] is True
        assert "may have run" in result["content"][0]["text"]

    run(scenario())


@pytest.mark.parametrize("ends", [True, False])
def test_only_a_call_that_asks_for_it_ends_with_its_client(run, sock_dir, ends):
    """A stopped CLI only closes its connection. A call waiting for a stored
    generation job would hand its result to nobody and count it as shown;
    another provider's image has no stored job, so its call must finish."""
    async def scenario() -> None:
        started, release, seen = asyncio.Event(), asyncio.Event(), []
        unhandled: list[dict] = []
        asyncio.get_running_loop().set_exception_handler(lambda _loop, context: unhandled.append(context))

        async def handler(_args, _ctx):
            started.set()
            try:
                with ends_with_client() if ends else contextlib.nullcontext():
                    await release.wait()
            except asyncio.CancelledError:
                seen.append("cancelled")
                raise
            seen.append("ran" if client_gone() else "its client is still there")
            return ToolOutcome(text="Done")

        registry = ToolRegistry()
        registry.register_builtin(ToolSpec(name="mcp__ai-tools__generateImage", description="d", input_schema={"type": "object"}), handler)
        path = os.path.join(sock_dir, "g.sock")
        server = await serve_registry_socket(registry, path, ToolCtx(), token="tok")
        try:
            _, writer = await asyncio.open_unix_connection(path)
            writer.write((json.dumps({"op": "call", "name": "mcp__ai-tools__generateImage", "arguments": {}, "token": "tok"}) + "\n").encode())
            await writer.drain()
            await asyncio.wait_for(started.wait(), 5)
            await asyncio.sleep(0.4)
            assert seen == []  # its client is there: nothing ends it
            writer.close()
            await asyncio.sleep(0.6)
            assert seen == (["cancelled"] if ends else [])
            release.set()
            await asyncio.sleep(0.1)
            assert seen == (["cancelled"] if ends else ["ran"])
            assert unhandled == []
        finally:
            release.set()
            server.close()
            await server.wait_closed()

    run(scenario())

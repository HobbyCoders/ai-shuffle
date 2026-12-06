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
import os
import shutil
import tempfile

import pytest

from fluid.tools.mcp.bundled_server import _reply_result, _socket_rpc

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

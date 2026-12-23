"""Test clients for the bundled bridge: the socket as the child uses it, and the
real child process as a CLI starts it."""
from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fluid.tools.child_env import child_env_with_overlay
from fluid.tools.mcp import bridge_child
from fluid.tools.mcp.bundled_server import bundled_server_config


async def socket_rpc(address: str, request: dict[str, Any], token: str | None = None) -> dict[str, Any]:
    def ask() -> dict[str, Any]:
        with bridge_child.dial(address) as sock:
            return bridge_child.exchange(sock, request, token)

    return await asyncio.to_thread(ask)


class Child:
    """Raw MCP lines to and from one child process; replies are plain dicts."""

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process
        self._asked = 0

    def tell(self, method: str, params: Any, **extra: Any) -> None:
        assert self.process.stdin is not None
        message = {"jsonrpc": "2.0", "method": method, "params": params, **extra}
        self.process.stdin.write(json.dumps(message).encode() + b"\n")

    def ask(self, method: str, params: dict[str, Any] | None = None) -> int:
        self._asked += 1
        self.tell(method, {} if params is None else params, id=self._asked)
        return self._asked

    async def reply(self) -> dict[str, Any]:
        """The next line, whichever request it answers."""
        assert self.process.stdout is not None
        line = await asyncio.wait_for(self.process.stdout.readline(), 10)
        assert line, "the child closed its output"
        return json.loads(line)

    async def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        asked = self.ask(method, params)
        reply = await self.reply()
        assert reply["id"] == asked
        return reply

    async def reply_to(self, asked: int) -> str:
        """The next line, which must answer ``asked``: its text."""
        reply = await self.reply()
        assert reply["id"] == asked
        return reply["result"]["content"][0]["text"]

    async def tools(self) -> list[dict[str, Any]]:
        return (await self.request("tools/list"))["result"]["tools"]

    async def call(self, name: str, arguments: dict[str, Any] | None = None,
                   meta: dict[str, Any] | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {"name": name, "arguments": arguments or {}}
        if meta:
            params["_meta"] = meta
        return (await self.request("tools/call", params))["result"]


@asynccontextmanager
async def running_child(address: str, token: str | None = None, **spawn: Any) -> AsyncIterator[Child]:
    config = bundled_server_config(address, token)
    process = await asyncio.create_subprocess_exec(
        config["command"], *config["args"], env=child_env_with_overlay(config["env"]),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        limit=16 * 1024 * 1024, **spawn)
    try:
        yield Child(process)
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()


@asynccontextmanager
async def child_of(server: asyncio.Server, token: str | None = None) -> AsyncIterator[Child]:
    """A child of a parent bridge listening on loopback TCP."""
    async with running_child(f"tcp:127.0.0.1:{server.sockets[0].getsockname()[1]}", token) as child:
        yield child

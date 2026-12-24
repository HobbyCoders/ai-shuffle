"""McpManager — owns MCP client connections and maps results to ToolOutcomes.

The registry talks to the manager; the manager owns one ``McpClient`` per
server.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fluid.tools.mcp.client import McpClient, ToolDescriptor


class McpManager:
    def __init__(self) -> None:
        self._clients: dict[str, McpClient] = {}

    async def connect(self, name: str, config: dict[str, Any]) -> list[ToolDescriptor]:
        # A reconnect under the same name closes the old client first, so its
        # actor task and child process do not outlive the replacement.
        old = self._clients.pop(name, None)
        if old is not None:
            await old.aclose()
        client = McpClient(name, config)
        # One ``connect_timeout`` covers the start and the first listing: a
        # server that shakes hands and then falls silent is as unusable as one
        # that never answers. A failed listing closes the half-open client.
        clock = asyncio.get_running_loop().time
        deadline = clock() + client.connect_timeout
        await client.start()
        try:
            tools = await client.list_tools(timeout=max(0.0, deadline - clock()))
        except BaseException:
            await client.aclose()
            raise
        self._clients[name] = client
        return tools

    async def refresh(self, name: str) -> list[ToolDescriptor]:
        return await self._clients[name].list_tools()

    def client(self, name: str) -> McpClient | None:
        return self._clients.get(name)

    async def dispatch(
        self,
        server: str,
        tool: str,
        input: dict[str, Any],
        *,
        input_responses: Any = None,
        request_state: str | None = None,
    ) -> Any:
        # Imported here to avoid a cycle (registry imports the manager).
        from fluid.tools.registry import InputRequired, ToolOutcome, _normalized_result

        client = self._clients.get(server)
        if client is None:
            return ToolOutcome(
                text=f"MCP server not connected: {server}", is_error=True,
                error_code="unavailable",
            )
        raw = await client.call_tool(
            tool, input, input_responses=input_responses, request_state=request_state
        )
        if raw.get("kind") == "input_required":
            marker = InputRequired(
                server=server, tool=tool,
                request_state=raw.get("request_state"),
                requests=raw.get("requests", {}),
            )
            # Callers resolve the marker via fluid.tools.mrtr.resolve_input_required
            # and re-dispatch with input_responses/request_state.
            return ToolOutcome(
                text=f"[input_required] server {server} needs input before completing {tool}",
                input_required=marker,
            )
        return _normalized_result(raw)

    async def aclose(self) -> None:
        for client in self._clients.values():
            await client.aclose()
        self._clients.clear()

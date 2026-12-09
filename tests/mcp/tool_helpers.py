"""Helpers for calling MCP tools in tests. Import what you need explicitly."""
import json
from unittest.mock import patch


def get_tool(tools: list, name: str):
    """The tool called ``name`` in ``tools`` (KeyError when absent)."""
    for t in tools:
        if t.name == name:
            return t
    raise KeyError(f"Tool '{name}' not found in tool list")


def tool_result_json(result: dict) -> dict:
    """Decode the JSON text of an MCP tool result envelope."""
    return json.loads(result["content"][0]["text"])


def builtin_tools_by_name(session_id="session-1", cwd=None):
    """The in-process builtin tools server's tools by name, built for ``session_id`` and ``cwd``."""
    import app.mcp.inproc as sdk

    from app.mcp import builtin_tools

    captured = {}
    real_create = sdk.create_tool_server

    def _spy(name, version, tools):
        captured["tools"] = tools
        return real_create(name=name, version=version, tools=tools)

    with patch.object(sdk, "create_tool_server", side_effect=_spy):
        builtin_tools.create_builtin_tools_server(session_id=session_id, cwd=cwd)

    return {tool.name: tool for tool in captured["tools"]}


def builtin_handlers(session_id="session-parent"):
    """As ``builtin_tools_by_name``, without passing ``cwd`` to the server."""
    import app.mcp.inproc as sdk

    from app.mcp import builtin_tools

    captured = {}
    real_create = sdk.create_tool_server

    def _spy(name, version, tools):
        captured["tools"] = tools
        return real_create(name=name, version=version, tools=tools)

    with patch.object(sdk, "create_tool_server", side_effect=_spy):
        builtin_tools.create_builtin_tools_server(session_id=session_id)

    return {tool.name: tool for tool in captured["tools"]}

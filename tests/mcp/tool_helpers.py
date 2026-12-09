"""Helpers for calling MCP tools in tests. Import what you need explicitly."""
import json


def get_tool(tools: list, name: str):
    """The tool called ``name`` in ``tools`` (KeyError when absent).

    An old app-config name (``listHooks``) resolves to its alias tool, the
    one the app-config server registers: it runs through the merged tool's
    action, so a test written against the old name drives the alias path.
    """
    for t in tools:
        if t.name == name:
            return t
    from app.mcp.action_tools import legacy_alias_tools
    from app.mcp.tool_aliases import APP_CONFIG_ALIASES

    for t in legacy_alias_tools(tools, list(APP_CONFIG_ALIASES)):
        if t.name == name:
            return t
    raise KeyError(f"Tool '{name}' not found in tool list")


def tool_result_json(result: dict) -> dict:
    """Decode the JSON text of an MCP tool result envelope."""
    return json.loads(result["content"][0]["text"])

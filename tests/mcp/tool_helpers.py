"""Helpers for calling MCP tools in tests. Import what you need explicitly."""
import json
from unittest.mock import MagicMock, patch


def get_tool(tools: list, name: str):
    """The tool called ``name`` in ``tools`` (KeyError when absent)."""
    for t in tools:
        if t.name == name:
            return t
    raise KeyError(f"Tool '{name}' not found in tool list")


def tool_result_json(result: dict) -> dict:
    """Decode the JSON text of an MCP tool result envelope."""
    return json.loads(result["content"][0]["text"])


def builtin_tools_by_name(session_id="session-1", cwd=None, **options):
    """The tools registered on the real in-process builtins server for this session."""
    from app.mcp import builtin_tools

    server = builtin_tools.create_builtin_tools_server(session_id=session_id, cwd=cwd, **options)
    return {tool.name: tool for tool in server["instance"].tools}


def builtin_handlers(session_id="session-parent"):
    return builtin_tools_by_name(session_id)


def patched_connector_db(connector_type=None, bound_chat=None):
    """Patch the gateway's session lookup for a linked chat or global connectors."""
    sessions = [{"connector_id": "c1", "platform_chat_id": bound_chat}] if connector_type else []
    return patch.multiple(
        "app.db.database",
        get_connector_sessions_for_ai_session=MagicMock(return_value=sessions),
        get_connector=MagicMock(return_value={"type": connector_type} if connector_type else None),
    )

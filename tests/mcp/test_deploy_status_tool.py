"""DeployStatus builtin: registered, allow-listed, read-only and compact."""
import asyncio
import json

from tests.mcp.tool_helpers import builtin_tools_by_name


def _handlers(is_admin=True):
    return builtin_tools_by_name("deploy-test", is_admin=is_admin)


def test_registered_allowlisted_and_safe():
    from app.core.provider.fluid_tool_bridge import BUILTINS_RISK_MAP, NATIVE_SHADOWED_BUILTINS
    from app.mcp.builtin_tools import get_builtin_tool_names

    assert "DeployStatus" in _handlers()
    assert "mcp__builtins__DeployStatus" in get_builtin_tool_names()
    # Read-only: never prompts in Ask mode on either leg.
    assert BUILTINS_RISK_MAP["DeployStatus"] == "safe"
    assert "DeployStatus" not in NATIVE_SHADOWED_BUILTINS


def _body(result):
    return json.loads(result["content"][0]["text"])


def test_rejects_bad_input_and_api_key_sessions():
    handlers = _handlers()
    assert _body(asyncio.run(handlers["DeployStatus"].handler({"pr": 1, "commit": "abc1234"})))["success"] is False
    assert _body(asyncio.run(handlers["DeployStatus"].handler({"pr": "1"})))["success"] is False
    denied = _body(asyncio.run(_handlers(is_admin=False)["DeployStatus"].handler({})))
    assert denied["success"] is False

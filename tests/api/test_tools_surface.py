"""GET /api/v1/tools/surface — the one live inventory (rulings T1, T8).

The harness assertion iterates fluid's own registry, so adding a builtin
upstream is caught here without anyone editing this file.
"""

from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.auth import require_auth
from app.api.tools import router
from app.core import tool_catalog
from app.core.mcp_service import McpServerConfig, McpServerType


@pytest.fixture(autouse=True)
def _clean_cache():
    tool_catalog.clear_mcp_cache()
    yield
    tool_catalog.clear_mcp_cache()


def _stdio(name):
    """A spawnable stdio server config — enough for the fluid MCP client config
    translation to accept it, so the ``tools/list`` call is actually attempted."""
    return McpServerConfig(
        name=name, type=McpServerType.STDIO, command="node", args=["server.js"]
    )


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_auth] = lambda: "test-session-token"
    with TestClient(app) as test_client:
        yield test_client


def _surface(client, **params):
    response = client.get("/api/v1/tools/surface", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def _group(surface, gid):
    for group in surface["groups"]:
        if group["id"] == gid:
            return group
    raise AssertionError(f"no {gid!r} group in {[g['id'] for g in surface['groups']]}")


def test_response_shape(client):
    surface = _surface(client)
    assert set(surface) >= {"groups", "discovered_at", "errors"}
    assert isinstance(surface["errors"], list)
    for group in surface["groups"]:
        assert set(group) >= {
            "id", "label", "kind", "server", "available", "admin_only", "tools",
        }
        assert group["kind"] in (
            "harness", "app", "vault", "ai", "computer_use", "browser",
            "app_config", "mcp",
        )
        for entry in group["tools"]:
            assert set(entry) >= {"name", "description", "risk"}
            assert entry["risk"] in (None, "read", "write", "exec", "network")


def test_every_fluid_builtin_is_present(client):
    """Iterates ``register_builtins`` rather than naming tools, so a builtin
    added upstream is caught with no edit here."""
    from fluid.tools.builtins import register_builtins
    from fluid.tools.registry import ToolRegistry

    registry = ToolRegistry()
    register_builtins(registry)
    expected = {spec.name for spec in registry.list_tools(loaded_only=False)}
    assert expected  # the registry is not empty, or this test proves nothing

    harness = _group(_surface(client), "harness")
    assert {t["name"] for t in harness["tools"]} == expected


def test_gateway_reasons_name_only_the_types_pinned_elsewhere(monkeypatch):
    """A connector type whose every active row runs on another install cannot
    be reached from here; one that is ours or unclaimed still can."""
    import app.db.database as database
    from app.core.config import Settings, settings
    from app.mcp import connector_gateway_sdk

    monkeypatch.setattr(
        connector_gateway_sdk,
        "get_gateway_tool_names",
        lambda: [
            "mcp__builtins__discord_actions",
            "mcp__builtins__discord_invoke",
            "mcp__builtins__homeassistant_actions",
            "mcp__builtins__homeassistant_invoke",
            "mcp__builtins__gmail_actions",
            "mcp__builtins__gmail_invoke",
        ],
    )
    monkeypatch.setattr(
        database,
        "get_active_connectors",
        lambda: [
            {"id": "1", "type": "discord", "runner_id": "other-install"},
            {"id": "2", "type": "homeassistant", "runner_id": None},
            {"id": "3", "type": "gmail", "runner_id": "this-install"},
        ],
    )
    monkeypatch.setattr(
        Settings, "effective_instance_id", property(lambda self: "this-install")
    )
    assert settings.effective_instance_id == "this-install"

    reasons = tool_catalog._gateway_unavailable_reasons()
    assert set(reasons) == {
        "mcp__builtins__discord_actions",
        "mcp__builtins__discord_invoke",
    }
    assert all(r == "The discord connector runs on another install." for r in reasons.values())


def test_gateway_reasons_are_empty_when_the_lookup_fails(monkeypatch):
    """Availability marking is best-effort: a broken DB must not break
    discovery."""
    import app.db.database as database

    def _boom():
        raise RuntimeError("no database")

    monkeypatch.setattr(database, "get_active_connectors", _boom)
    assert tool_catalog._gateway_unavailable_reasons() == {}


def test_computer_use_group_unavailable_while_global_toggle_off(client):
    from unittest.mock import patch

    from app.db.settings import set_system_setting

    set_system_setting("computer_use_enabled", "false")
    # Patch the lazy import target: computer_use_tools re-imports it at call time.
    with patch(
        "app.mcp.computer_use.scaling.computer_use_available",
        return_value=(True, "ok"),
    ):
        surface = _surface(client)
    group = _group(surface, "computer_use")
    assert group["available"] is False
    assert any(
        e["group"] == "computer_use" and "Settings" in e["message"]
        for e in surface["errors"]
    )


def test_computer_use_group_available_when_toggle_on(client):
    from unittest.mock import patch

    from app.db.settings import set_system_setting

    set_system_setting("computer_use_enabled", "true")
    with patch(
        "app.mcp.computer_use.scaling.computer_use_available",
        return_value=(True, "ok"),
    ):
        group = _group(_surface(client), "computer_use")
    assert group["available"] is True


def test_a_failing_mcp_server_becomes_an_error_group_not_a_silent_drop(client):
    with patch.object(
        tool_catalog,
        "_configured_mcp_servers",
        new=lambda errors: (None, {"broken": _stdio("broken")}),
    ), patch.object(
        tool_catalog,
        "_list_mcp_tools",
        new=AsyncMock(side_effect=RuntimeError("spawn failed")),
    ):
        surface = _surface(client)

    group = _group(surface, "mcp:broken")
    assert group["tools"] == []
    assert any(e["group"] == "mcp:broken" for e in surface["errors"])

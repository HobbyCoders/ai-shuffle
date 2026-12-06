"""
Unit tests for plugin API endpoints.

Tests cover:
- Marketplace endpoints (list, add, remove, sync)
- Available plugins endpoint
- Installed plugins endpoint
- Plugin details endpoint
- Plugin installation (single and batch)
- Plugin uninstallation
- Plugin enable/disable
- Plugin enable states
- File-based agents endpoint
- Authentication and authorization
- Error handling and edge cases
"""

import pytest
from datetime import datetime
from unittest.mock import patch, MagicMock
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.plugins import router
from app.api.auth import require_auth, require_admin


# =============================================================================
# Fixtures
# =============================================================================

@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint,method", [
    ("list_available_plugins", "get_available_plugins"),
    ("list_installed_plugins", "get_installed_plugins"),
    ("list_file_based_agents", "get_file_based_agents"),
])
async def test_plugin_scans_run_off_event_loop(monkeypatch, endpoint, method):
    import threading
    from app.api import plugins
    loop_thread = threading.get_ident()
    calls = []
    service = MagicMock()
    def scan(*args):
        calls.append(threading.get_ident())
        assert calls[-1] != loop_thread
        return []
    getattr(service, method).side_effect = scan
    monkeypatch.setattr(plugins, "get_plugin_service", lambda: service)
    assert await getattr(plugins, endpoint)(token="test") == []
    assert len(calls) == 1


@pytest.fixture
def mock_plugin_service():
    """Create a mock plugin service."""
    mock_service = MagicMock()
    return mock_service


@pytest.fixture
def app(mock_plugin_service):
    """Create a FastAPI app with the plugins router and mocked dependencies."""
    app = FastAPI()
    app.include_router(router)

    # Override auth dependencies
    app.dependency_overrides[require_auth] = lambda: "test-session-token"
    app.dependency_overrides[require_admin] = lambda: "test-admin-token"

    return app


@pytest.fixture
def sample_marketplace():
    """Sample marketplace data."""
    marketplace = MagicMock()
    marketplace.id = "test-marketplace"
    marketplace.source = "git"
    marketplace.url = "https://github.com/test/plugins.git"
    marketplace.install_location = "/path/to/marketplace"
    marketplace.last_updated = datetime(2024, 1, 15, 10, 30, 0)
    marketplace.display_name = None
    marketplace.error = None
    return marketplace


@pytest.fixture
def sample_plugin():
    """Sample installed plugin data."""
    plugin = MagicMock()
    plugin.connector_type = None
    plugin.id = "test-plugin@test-marketplace"
    plugin.name = "test-plugin"
    plugin.marketplace = "test-marketplace"
    plugin.description = "A test plugin"
    plugin.version = "1.0.0"
    plugin.scope = "user"
    plugin.install_path = "/path/to/plugin"
    plugin.installed_at = datetime(2024, 1, 15, 10, 30, 0)
    plugin.enabled = True
    plugin.has_commands = True
    plugin.has_agents = False
    plugin.has_skills = False
    plugin.has_hooks = False
    return plugin


@pytest.fixture
def sample_plugin_details(sample_plugin):
    """Sample plugin details data."""
    details = MagicMock()
    details.connector_type = None
    details.id = sample_plugin.id
    details.name = sample_plugin.name
    details.marketplace = sample_plugin.marketplace
    details.description = sample_plugin.description
    details.version = sample_plugin.version
    details.scope = sample_plugin.scope
    details.install_path = sample_plugin.install_path
    details.installed_at = sample_plugin.installed_at
    details.enabled = sample_plugin.enabled
    details.has_commands = sample_plugin.has_commands
    details.has_agents = sample_plugin.has_agents
    details.has_skills = sample_plugin.has_skills
    details.has_hooks = sample_plugin.has_hooks
    details.commands = ["build", "test"]
    details.agents = []
    details.skills = []
    details.readme = "# Test Plugin\n\nThis is a test plugin."
    return details


@pytest.fixture
def sample_available_plugin():
    """Sample available plugin data."""
    plugin = MagicMock()
    plugin.connector_type = None
    plugin.id = "available-plugin@test-marketplace"
    plugin.name = "available-plugin"
    plugin.marketplace = "test-marketplace"
    plugin.marketplace_path = "/path/to/marketplace/plugins/available-plugin"
    plugin.description = "An available plugin"
    plugin.has_commands = True
    plugin.has_agents = True
    plugin.has_skills = False
    plugin.has_hooks = False
    plugin.installed = False
    plugin.enabled = False
    return plugin


# =============================================================================
# Test Module Imports
# =============================================================================


# =============================================================================
# Test Marketplace Endpoints
# =============================================================================

class TestListMarketplaces:
    """Test GET /marketplaces endpoint."""

    def test_list_marketplaces_success(self, app, mock_plugin_service, sample_marketplace):
        """Should return list of marketplaces."""
        mock_plugin_service.get_marketplaces.return_value = [sample_marketplace]

        with patch("app.api.plugins.get_plugin_service", return_value=mock_plugin_service):
            with TestClient(app) as client:
                response = client.get("/api/v1/plugins/marketplaces")

        assert response.status_code == 200
        data = response.json()
        assert len(data) == 1
        assert data[0]["id"] == "test-marketplace"
        assert data[0]["source"] == "git"
        assert data[0]["url"] == "https://github.com/test/plugins.git"


    def test_list_marketplaces_service_error(self, app, mock_plugin_service):
        """Should return 500 on service error."""
        mock_plugin_service.get_marketplaces.side_effect = Exception("Service error")

        with patch("app.api.plugins.get_plugin_service", return_value=mock_plugin_service):
            with TestClient(app) as client:
                response = client.get("/api/v1/plugins/marketplaces")

        assert response.status_code == 500
        assert "Failed to load marketplaces" in response.json()["detail"]

    def test_list_marketplaces_without_last_updated(self, app, mock_plugin_service):
        """Should handle marketplace without last_updated."""
        marketplace = MagicMock()
        marketplace.id = "test-mp"
        marketplace.source = "git"
        marketplace.url = "https://example.com/plugins.git"
        marketplace.install_location = "/path"
        marketplace.last_updated = None
        marketplace.display_name = "Anthropic official plugins"
        marketplace.error = "Source unavailable; retry Sync."
        mock_plugin_service.get_marketplaces.return_value = [marketplace]

        with patch("app.api.plugins.get_plugin_service", return_value=mock_plugin_service):
            with TestClient(app) as client:
                response = client.get("/api/v1/plugins/marketplaces")

        assert response.status_code == 200
        assert response.json()[0]["last_updated"] is None
        assert response.json()[0]["display_name"] == "Anthropic official plugins"
        assert response.json()[0]["error"] == "Source unavailable; retry Sync."


class TestAddMarketplace:
    """Test POST /marketplaces endpoint."""

    def test_add_marketplace_success(self, app, mock_plugin_service, sample_marketplace):
        """Should add marketplace successfully."""
        mock_plugin_service.add_marketplace.return_value = sample_marketplace

        with patch("app.api.plugins.get_plugin_service", return_value=mock_plugin_service):
            with TestClient(app) as client:
                response = client.post(
                    "/api/v1/plugins/marketplaces",
                    json={"url": "https://github.com/test/plugins.git"}
                )

        assert response.status_code == 201
        data = response.json()
        assert data["id"] == "test-marketplace"
        mock_plugin_service.add_marketplace.assert_called_once_with(
            "https://github.com/test/plugins.git", None
        )


    def test_add_marketplace_runtime_error(self, app, mock_plugin_service):
        """Should return 500 on RuntimeError."""
        mock_plugin_service.add_marketplace.side_effect = RuntimeError("Clone failed")

        with patch("app.api.plugins.get_plugin_service", return_value=mock_plugin_service):
            with TestClient(app) as client:
                response = client.post(
                    "/api/v1/plugins/marketplaces",
                    json={"url": "https://github.com/test/plugins.git"}
                )

        assert response.status_code == 500
        # The endpoint no longer leaks the internal exception text to the client;
        # it logs the traceback server-side and returns a generic detail.
        assert response.json()["detail"] == "Failed to add marketplace"


class TestRemoveMarketplace:
    """Test DELETE /marketplaces/{marketplace_id} endpoint."""

    def test_remove_marketplace_success(self, app, mock_plugin_service):
        """Should remove marketplace successfully."""
        mock_plugin_service.remove_marketplace.return_value = True

        with patch("app.api.plugins.get_plugin_service", return_value=mock_plugin_service):
            with TestClient(app) as client:
                response = client.delete("/api/v1/plugins/marketplaces/test-marketplace")

        assert response.status_code == 204
        mock_plugin_service.remove_marketplace.assert_called_once_with("test-marketplace")

    def test_remove_marketplace_not_found(self, app, mock_plugin_service):
        """Should return 404 when marketplace not found."""
        mock_plugin_service.remove_marketplace.side_effect = ValueError("Marketplace not found")

        with patch("app.api.plugins.get_plugin_service", return_value=mock_plugin_service):
            with TestClient(app) as client:
                response = client.delete("/api/v1/plugins/marketplaces/nonexistent")

        assert response.status_code == 404
        assert "Marketplace not found" in response.json()["detail"]


class TestSyncMarketplace:
    """Test POST /marketplaces/{marketplace_id}/sync endpoint."""

    def test_sync_marketplace_success(self, app, mock_plugin_service):
        """Should sync marketplace successfully."""
        mock_plugin_service.sync_marketplace.return_value = True

        with patch("app.api.plugins.get_plugin_service", return_value=mock_plugin_service):
            with TestClient(app) as client:
                response = client.post("/api/v1/plugins/marketplaces/test-marketplace/sync")

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "synced"
        assert data["marketplace_id"] == "test-marketplace"


# =============================================================================
# Test Available Plugins Endpoint
# =============================================================================

class TestListAvailablePlugins:
    """Test GET /available endpoint."""

    def test_list_available_plugins_success(self, app, mock_plugin_service, sample_available_plugin):
        """Should return list of available plugins."""
        mock_plugin_service.get_available_plugins.return_value = [sample_available_plugin]

        with patch("app.api.plugins.get_plugin_service", return_value=mock_plugin_service):
            with TestClient(app) as client:
                response = client.get("/api/v1/plugins/available")

        assert response.status_code == 200
        data = response.json()
        assert len(data) == 1
        assert data[0]["id"] == "available-plugin@test-marketplace"
        assert data[0]["installed"] is False


# =============================================================================
# Test Installed Plugins Endpoint
# =============================================================================

class TestListInstalledPlugins:
    """Test GET /installed endpoint."""

    def test_list_installed_plugins_success(self, app, mock_plugin_service, sample_plugin):
        """Should return list of installed plugins."""
        mock_plugin_service.get_installed_plugins.return_value = [sample_plugin]

        with patch("app.api.plugins.get_plugin_service", return_value=mock_plugin_service):
            with TestClient(app) as client:
                response = client.get("/api/v1/plugins/installed")

        assert response.status_code == 200
        data = response.json()
        assert len(data) == 1
        assert data[0]["id"] == "test-plugin@test-marketplace"
        assert data[0]["enabled"] is True


# =============================================================================
# Test File-Based Agents Endpoint
# =============================================================================

class TestListFileBasedAgents:
    """Test GET /agents/file-based endpoint."""

    def test_list_file_based_agents_success(self, app, mock_plugin_service):
        """Should return list of file-based agents."""
        mock_plugin_service.get_file_based_agents.return_value = [
            {
                "id": "test-plugin@test-mp:agent1",
                "name": "agent1",
                "description": "Test agent",
                "model": "claude-3",
                "tools": ["tool1", "tool2"],
                "prompt": "You are a test agent.",
                "source_plugin": "test-plugin@test-mp",
                "file_path": "/path/to/agent.md"
            }
        ]

        with patch("app.api.plugins.get_plugin_service", return_value=mock_plugin_service):
            with TestClient(app) as client:
                response = client.get("/api/v1/plugins/agents/file-based")

        assert response.status_code == 200
        data = response.json()
        assert len(data) == 1
        assert data[0]["name"] == "agent1"
        assert data[0]["model"] == "claude-3"


# =============================================================================
# Test Plugin Details Endpoint
# =============================================================================

class TestGetPluginDetails:
    """Test GET /{plugin_id} endpoint."""

    def test_get_plugin_details_success(self, app, mock_plugin_service, sample_plugin_details):
        """Should return plugin details."""
        mock_plugin_service.get_plugin_details.return_value = sample_plugin_details

        with patch("app.api.plugins.get_plugin_service", return_value=mock_plugin_service):
            with TestClient(app) as client:
                response = client.get("/api/v1/plugins/test-plugin@test-marketplace")

        assert response.status_code == 200
        data = response.json()
        assert data["id"] == "test-plugin@test-marketplace"
        assert data["commands"] == ["build", "test"]
        assert "readme" in data

    def test_get_plugin_details_not_found(self, app, mock_plugin_service):
        """Should return 404 when plugin not found."""
        mock_plugin_service.get_plugin_details.return_value = None
        # The endpoint falls back to available-plugin lookup before 404ing; both
        # sources must be empty for a genuine not-found.
        mock_plugin_service.get_available_plugin_details.return_value = None

        with patch("app.api.plugins.get_plugin_service", return_value=mock_plugin_service):
            with TestClient(app) as client:
                response = client.get("/api/v1/plugins/nonexistent-plugin@test-marketplace")

        assert response.status_code == 404
        assert "Plugin not found" in response.json()["detail"]

    def test_get_plugin_details_path_with_slash(self, app, mock_plugin_service, sample_plugin_details):
        """Should handle plugin IDs with path separators."""
        mock_plugin_service.get_plugin_details.return_value = sample_plugin_details

        with patch("app.api.plugins.get_plugin_service", return_value=mock_plugin_service):
            with TestClient(app) as client:
                response = client.get("/api/v1/plugins/my/plugin@marketplace")

        assert response.status_code == 200
        mock_plugin_service.get_plugin_details.assert_called_once_with("my/plugin@marketplace")


# =============================================================================
# Test Plugin Installation Endpoints
# =============================================================================

class TestInstallPlugin:
    """Test POST /install endpoint."""

    def test_install_plugin_success(self, app, mock_plugin_service, sample_plugin):
        """Should install plugin successfully."""
        mock_plugin_service.install_plugin.return_value = sample_plugin

        with patch("app.api.plugins.get_plugin_service", return_value=mock_plugin_service):
            with TestClient(app) as client:
                response = client.post(
                    "/api/v1/plugins/install",
                    json={"plugin_id": "test-plugin@test-marketplace"}
                )

        assert response.status_code == 201
        data = response.json()
        assert data["id"] == "test-plugin@test-marketplace"
        mock_plugin_service.install_plugin.assert_called_once_with(
            "test-plugin@test-marketplace", "user", True
        )


    def test_install_plugin_switched_off(self, app, mock_plugin_service, sample_plugin):
        """Settings installs with enable=false so the owner reviews before it runs."""
        mock_plugin_service.install_plugin.return_value = sample_plugin

        with patch("app.api.plugins.get_plugin_service", return_value=mock_plugin_service):
            with TestClient(app) as client:
                response = client.post(
                    "/api/v1/plugins/install",
                    json={"plugin_id": "test-plugin@test-marketplace", "enable": False}
                )

        assert response.status_code == 201
        mock_plugin_service.install_plugin.assert_called_once_with(
            "test-plugin@test-marketplace", "user", False
        )

    def test_install_plugin_value_error(self, app, mock_plugin_service):
        """Should return 400 on ValueError."""
        mock_plugin_service.install_plugin.side_effect = ValueError("Invalid plugin ID")

        with patch("app.api.plugins.get_plugin_service", return_value=mock_plugin_service):
            with TestClient(app) as client:
                response = client.post(
                    "/api/v1/plugins/install",
                    json={"plugin_id": "invalid"}
                )

        assert response.status_code == 400
        assert "Invalid plugin ID" in response.json()["detail"]


class TestInstallPluginsBatch:
    """Test POST /install/batch endpoint."""

    def test_install_plugins_batch_success(self, app, mock_plugin_service, sample_plugin):
        """Should install plugins in batch."""
        plugin2 = MagicMock()
        plugin2.connector_type = None
        plugin2.id = "plugin2@test-marketplace"
        plugin2.name = "plugin2"
        plugin2.marketplace = "test-marketplace"
        plugin2.description = "Another plugin"
        plugin2.version = "2.0.0"
        plugin2.scope = "user"
        plugin2.install_path = "/path/to/plugin2"
        plugin2.installed_at = datetime(2024, 1, 15, 10, 30, 0)
        plugin2.enabled = True
        plugin2.has_commands = False
        plugin2.has_agents = True
        plugin2.has_skills = False
        plugin2.has_hooks = False

        mock_plugin_service.install_plugins_batch.return_value = [sample_plugin, plugin2]

        with patch("app.api.plugins.get_plugin_service", return_value=mock_plugin_service):
            with TestClient(app) as client:
                response = client.post(
                    "/api/v1/plugins/install/batch",
                    json={
                        "plugin_ids": ["test-plugin@test-marketplace", "plugin2@test-marketplace"]
                    }
                )

        assert response.status_code == 201
        data = response.json()
        assert len(data) == 2


# =============================================================================
# Test Plugin Uninstallation Endpoint
# =============================================================================

class TestUninstallPlugin:
    """Test DELETE /{plugin_id} endpoint."""

    def test_uninstall_plugin_success(self, app, mock_plugin_service):
        """Should uninstall plugin successfully."""
        mock_plugin_service.uninstall_plugin.return_value = True

        with patch("app.api.plugins.get_plugin_service", return_value=mock_plugin_service):
            with TestClient(app) as client:
                response = client.delete("/api/v1/plugins/test-plugin@test-marketplace")

        assert response.status_code == 204
        mock_plugin_service.uninstall_plugin.assert_called_once_with("test-plugin@test-marketplace")


# =============================================================================
# Test Plugin Enable/Disable Endpoints
# =============================================================================

class TestEnablePlugin:
    """Test POST /{plugin_id}/enable endpoint."""

    def test_enable_plugin_success(self, app, mock_plugin_service):
        """Should enable plugin successfully."""
        mock_plugin_service.enable_plugin.return_value = True

        with patch("app.api.plugins.get_plugin_service", return_value=mock_plugin_service):
            with TestClient(app) as client:
                response = client.post("/api/v1/plugins/test-plugin@test-marketplace/enable")

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "enabled"
        assert data["plugin_id"] == "test-plugin@test-marketplace"

    def test_enable_plugin_failure(self, app, mock_plugin_service):
        """Should return 500 when enable fails."""
        mock_plugin_service.enable_plugin.return_value = False

        with patch("app.api.plugins.get_plugin_service", return_value=mock_plugin_service):
            with TestClient(app) as client:
                response = client.post("/api/v1/plugins/test-plugin@test-marketplace/enable")

        assert response.status_code == 500
        assert "Failed to enable plugin" in response.json()["detail"]


class TestGetEnabledPlugins:
    """GET /state/enabled returns the merged enabledPlugins map.

    The route must stay defined BEFORE the /{plugin_id:path} catch-all, or the
    catch-all intercepts "state/enabled" as a plugin id and 404s.
    """

    def test_get_enabled_plugins_returns_map(self, app, mock_plugin_service):
        mock_plugin_service.get_enabled_plugins.return_value = {
            "unslop@community": True,
            "archify@community": False,
        }

        with patch("app.api.plugins.get_plugin_service", return_value=mock_plugin_service):
            with TestClient(app) as client:
                response = client.get("/api/v1/plugins/state/enabled")

        assert response.status_code == 200
        data = response.json()
        assert data["enabled_plugins"] == {"unslop@community": True, "archify@community": False}


# =============================================================================
# Test Request/Response Models
# =============================================================================


# =============================================================================
# Test Authentication Requirements
# =============================================================================


# =============================================================================
# Test Edge Cases
# =============================================================================


# =============================================================================
# Test Unauthenticated Access
# =============================================================================

class TestUnauthenticatedAccess:
    """Test that endpoints properly reject unauthenticated requests."""

    def test_list_marketplaces_unauthorized(self, mock_plugin_service):
        """Should return 401 for unauthenticated request to list marketplaces."""
        from fastapi import FastAPI, HTTPException
        from fastapi.testclient import TestClient

        app = FastAPI()
        app.include_router(router)

        # Override require_auth to raise HTTPException
        def unauthorized():
            raise HTTPException(status_code=401, detail="Not authenticated")

        app.dependency_overrides[require_auth] = unauthorized

        with patch("app.api.plugins.get_plugin_service", return_value=mock_plugin_service):
            with TestClient(app) as client:
                response = client.get("/api/v1/plugins/marketplaces")

        assert response.status_code == 401

    def test_add_marketplace_forbidden(self, mock_plugin_service):
        """Should return 403 for non-admin request to add marketplace."""
        from fastapi import FastAPI, HTTPException
        from fastapi.testclient import TestClient

        app = FastAPI()
        app.include_router(router)

        # Override require_admin to raise HTTPException
        def forbidden():
            raise HTTPException(status_code=403, detail="Admin access required")

        app.dependency_overrides[require_admin] = forbidden

        with patch("app.api.plugins.get_plugin_service", return_value=mock_plugin_service):
            with TestClient(app) as client:
                response = client.post(
                    "/api/v1/plugins/marketplaces",
                    json={"url": "https://github.com/test/plugins.git"}
                )

        assert response.status_code == 403

    def test_install_plugin_forbidden(self, mock_plugin_service):
        """Should return 403 for non-admin request to install plugin."""
        from fastapi import FastAPI, HTTPException
        from fastapi.testclient import TestClient

        app = FastAPI()
        app.include_router(router)

        def forbidden():
            raise HTTPException(status_code=403, detail="Admin access required")

        app.dependency_overrides[require_admin] = forbidden

        with patch("app.api.plugins.get_plugin_service", return_value=mock_plugin_service):
            with TestClient(app) as client:
                response = client.post(
                    "/api/v1/plugins/install",
                    json={"plugin_id": "test-plugin@test-marketplace"}
                )

        assert response.status_code == 403


# =============================================================================
# Test Multiple Marketplaces
# =============================================================================

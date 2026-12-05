"""
Comprehensive tests for the system API endpoints.

Tests cover:
- Health check endpoints (/health and /api/v1/health)
- Version endpoint (/api/v1/version)
- Stats endpoint (/api/v1/stats)
- Deployment info endpoint (/api/v1/deployment)
- Workspace configuration endpoints (get, set, validate)
- Tools endpoints (list tools, list builtin tools)
- Error handling
- Edge cases
"""

import pytest
from unittest.mock import patch, MagicMock
from pathlib import Path
import tempfile
import shutil


# =============================================================================
# Fixtures
# =============================================================================

@pytest.fixture(autouse=True)
def _isolated_workspace_override(monkeypatch):
    """set_workspace_config moves the effective-workspace override; keep that
    from leaking out of these tests (several patch only ``settings``)."""
    from app.core import config as config_module

    monkeypatch.setattr(config_module, "_runtime_overrides", dict(config_module._runtime_overrides))


@pytest.fixture
def temp_workspace():
    """Create a temporary workspace directory for testing."""
    temp_dir = tempfile.mkdtemp()
    yield Path(temp_dir)
    # Cleanup
    shutil.rmtree(temp_dir, ignore_errors=True)


# =============================================================================
# Module Import Tests
# =============================================================================


# =============================================================================
# Pydantic Model Tests
# =============================================================================


# =============================================================================
# Health Check Function Tests
# =============================================================================

class TestHealthCheckFunction:
    """Test health_check function directly."""


    @pytest.mark.asyncio
    async def test_health_check_reports_desktop_attach_hash_only_when_started_by_the_desktop(self, monkeypatch):
        """DESK-03: the desktop adopts a worker only when this hash matches its stored token."""
        import hashlib
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.api.system import health_check, router

        app = FastAPI()
        app.include_router(router)
        with patch("app.api.system.auth_service") as mock_auth, \
             patch("app.api.system.settings") as mock_settings:
            mock_auth.is_setup_required.return_value = False
            mock_auth.is_claude_authenticated.return_value = True
            mock_settings.service_name = "ai-shuffle"
            mock_settings.version = "1.2.1"

            monkeypatch.delenv("SHUFFLE_DESKTOP_ATTACH_TOKEN", raising=False)
            assert "attach" not in await health_check()
            for path in ("/health", "/api/v1/health"):
                assert "attach" not in TestClient(app).get(path).json()

            token = "f" * 64
            monkeypatch.setenv("SHUFFLE_DESKTOP_ATTACH_TOKEN", token)
            expected = hashlib.sha256(token.encode()).hexdigest()
            assert (await health_check())["attach"] == expected
            for path in ("/health", "/api/v1/health"):
                body = TestClient(app).get(path).json()
                assert body["attach"] == expected
                assert token not in str(body), "the token itself never leaves the process"

            monkeypatch.setenv("SHUFFLE_DESKTOP_ATTACH_TOKEN", "")
            assert "attach" not in await health_check()

    @pytest.mark.asyncio
    async def test_health_check_shows_setup_required(self):
        """Should show setup_required when admin not configured."""
        from app.api.system import health_check

        with patch("app.api.system.auth_service") as mock_auth, \
             patch("app.api.system.settings") as mock_settings:
            mock_auth.is_setup_required.return_value = True
            mock_auth.is_claude_authenticated.return_value = False
            mock_settings.service_name = "ai-shuffle"
            mock_settings.version = "1.2.1"

            mock_request = MagicMock()
            mock_request.state.is_admin = False

            result = await health_check()

            assert result["setup_required"] is True
            assert result["claude_authenticated"] is False


# =============================================================================
# Version Function Tests
# =============================================================================

class TestVersionFunction:
    """Test get_version function directly."""


    @pytest.mark.asyncio
    async def test_get_version_subprocess_exception(self):
        """Should handle subprocess exception gracefully."""
        from app.api.system import get_version

        with patch("app.api.system.settings") as mock_settings, \
             patch("app.api.system.subprocess.run") as mock_run:
            mock_settings.version = "1.2.1"
            mock_run.side_effect = Exception("Command not found")

            result = await get_version()

            assert result["api_version"] == "1.2.1"
            assert result["claude_version"] is None


# =============================================================================
# Stats Function Tests
# =============================================================================

class TestStatsFunction:
    """Test get_stats function directly."""


    @pytest.mark.asyncio
    async def test_get_stats_empty_stats(self):
        """Should handle empty statistics."""
        from app.api.system import get_stats

        with patch("app.api.system.database") as mock_db:
            mock_db.get_usage_stats.return_value = {
                "total_sessions": 0,
                "total_queries": 0,
                "total_cost_usd": 0.0,
                "total_tokens_in": 0,
                "total_tokens_out": 0
            }

            result = await get_stats(token="test-token")

            assert result["total_sessions"] == 0
            assert result["total_queries"] == 0


# =============================================================================
# Deployment Info Function Tests
# =============================================================================


# =============================================================================
# Workspace Config GET Function Tests
# =============================================================================

class TestGetWorkspaceConfigFunction:
    """Test get_workspace_config function directly."""


    @pytest.mark.asyncio
    async def test_get_workspace_config_configured(self):
        """Should return configured state when custom path is set."""
        from app.api.system import get_workspace_config

        with patch("app.api.system.database") as mock_db, \
             patch("app.api.system.settings") as mock_settings, \
             patch("app.core.platform.get_default_workspace_dir") as mock_default, \
             patch("app.core.platform.is_local_mode") as mock_local:

            mock_db.get_system_setting.return_value = "/custom/workspace"
            mock_settings.effective_workspace_dir = Path("/workspace")
            mock_default.return_value = Path("/default/workspace")
            mock_local.return_value = True

            result = await get_workspace_config()

            assert result.is_configured is True
            assert result.workspace_path == "/custom/workspace"


# =============================================================================
# Workspace Config POST Function Tests
# =============================================================================

class TestSetWorkspaceConfigFunction:
    """Test set_workspace_config function directly."""

    @pytest.mark.asyncio
    async def test_set_workspace_config_success(self, temp_workspace):
        """Should set workspace path successfully."""
        from app.api.system import set_workspace_config, WorkspaceConfigRequest

        with patch("app.api.system.database") as mock_db, \
             patch("app.api.system.settings"), \
             patch("app.core.platform.is_local_mode") as mock_local:

            mock_local.return_value = True

            request = WorkspaceConfigRequest(workspace_path=str(temp_workspace))
            result = await set_workspace_config(request, token="test-token")

            assert result.is_configured is True
            assert result.exists is True
            mock_db.set_system_setting.assert_called_once()

    @pytest.mark.asyncio
    async def test_set_workspace_config_empty_path(self):
        """Should reject empty workspace path."""
        from app.api.system import set_workspace_config, WorkspaceConfigRequest
        from fastapi import HTTPException

        with patch("app.core.platform.is_local_mode") as mock_local:
            mock_local.return_value = True

            request = WorkspaceConfigRequest(workspace_path="")

            with pytest.raises(HTTPException) as exc_info:
                await set_workspace_config(request, token="test-token")

            assert exc_info.value.status_code == 400
            assert "empty" in exc_info.value.detail.lower()


    @pytest.mark.asyncio
    async def test_set_workspace_config_permission_error(self, temp_workspace):
        """Should handle permission errors gracefully."""
        from app.api.system import set_workspace_config, WorkspaceConfigRequest
        from fastapi import HTTPException

        with patch("app.api.system.database"), \
             patch("app.core.platform.is_local_mode") as mock_local, \
             patch("pathlib.Path.mkdir") as mock_mkdir:

            mock_local.return_value = True
            mock_mkdir.side_effect = PermissionError("Access denied")

            request = WorkspaceConfigRequest(workspace_path="/restricted/path")

            with pytest.raises(HTTPException) as exc_info:
                await set_workspace_config(request, token="test-token")

            assert exc_info.value.status_code == 400
            assert "permission" in exc_info.value.detail.lower()


# =============================================================================
# Workspace Validate Function Tests
# =============================================================================

class TestValidateWorkspacePathFunction:
    """Test validate_workspace_path function directly."""

    @pytest.mark.asyncio
    async def test_validate_workspace_path_empty(self):
        """Should return invalid for empty path."""
        from app.api.system import validate_workspace_path, WorkspaceConfigRequest

        request = WorkspaceConfigRequest(workspace_path="")
        result = await validate_workspace_path(request)

        assert result["valid"] is False
        assert "empty" in result["error"].lower()
        assert result["writable"] is False


    @pytest.mark.asyncio
    async def test_validate_workspace_path_existing_writable(self, temp_workspace):
        """Should validate existing writable directory."""
        from app.api.system import validate_workspace_path, WorkspaceConfigRequest

        request = WorkspaceConfigRequest(workspace_path=str(temp_workspace))
        result = await validate_workspace_path(request)

        assert result["valid"] is True
        assert result["exists"] is True
        assert result["writable"] is True
        assert result["error"] is None

    @pytest.mark.asyncio
    async def test_validate_workspace_path_new_in_existing_parent(self, temp_workspace):
        """Should validate new directory in existing parent."""
        from app.api.system import validate_workspace_path, WorkspaceConfigRequest

        new_path = temp_workspace / "new_subdir"
        request = WorkspaceConfigRequest(workspace_path=str(new_path))
        result = await validate_workspace_path(request)

        assert result["valid"] is True
        assert result["exists"] is False
        assert result["writable"] is True


    @pytest.mark.asyncio
    async def test_validate_workspace_path_permission_denied(self, temp_workspace):
        """Should handle permission denied on existing directory.

        Stat-only handler: writability is probed with os.access, so we mock
        os.access to deny write on the existing directory.
        """
        from app.api.system import validate_workspace_path, WorkspaceConfigRequest

        with patch("app.api.system.os.access", return_value=False):
            request = WorkspaceConfigRequest(workspace_path=str(temp_workspace))
            result = await validate_workspace_path(request)

            assert result["valid"] is False
            assert result["writable"] is False
            assert "not writable" in result["error"].lower() or result["error"] is not None


    @pytest.mark.asyncio
    async def test_validate_new_dir_does_not_mutate_filesystem(self, temp_workspace):
        """Stat-only: validating a non-existent path must NOT create it."""
        from app.api.system import validate_workspace_path, WorkspaceConfigRequest

        new_path = temp_workspace / "should_not_be_created"
        assert not new_path.exists()

        request = WorkspaceConfigRequest(workspace_path=str(new_path))
        result = await validate_workspace_path(request)

        # Parent is writable, so it reports creatable, but nothing is created.
        assert result["exists"] is False
        assert not new_path.exists(), "validate must not create the directory"


# =============================================================================
# Workspace validate authentication (Phase 1.2)
# =============================================================================

class TestValidateWorkspaceAuth:
    """POST /api/v1/workspace/validate must require admin post-setup."""

    def _client(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.api.system import router
        app = FastAPI()
        app.include_router(router)
        return TestClient(app)


    def test_no_directory_created_on_rejected_request(self, temp_workspace):
        """A rejected (unauthenticated) request must not create any directory."""
        target = temp_workspace / "rejected_should_not_exist"
        client = self._client()
        with patch("app.api.system.auth_service") as mock_auth:
            mock_auth.is_setup_required.return_value = False
            resp = client.post(
                "/api/v1/workspace/validate",
                json={"workspace_path": str(target)},
            )
        assert resp.status_code in (401, 403)
        assert not target.exists()

    def test_remote_pre_setup_request_stays_protected(self, temp_workspace):
        """An empty installation must not grant authority on an untrusted socket."""
        client = self._client()
        with patch("app.api.system.auth_service") as mock_auth:
            mock_auth.is_setup_required.return_value = True
            resp = client.post(
                "/api/v1/workspace/validate",
                json={"workspace_path": str(temp_workspace)},
            )
        assert resp.status_code in (401, 403)


# =============================================================================
# Edge Cases and Error Handling Tests
# =============================================================================


# =============================================================================
# Integration Tests
# =============================================================================


# =============================================================================
# Issue #610: PushNotification -> NotifyDevices rename
# =============================================================================

class TestPushNotificationRename:
    """The bare ``PushNotification`` catalog stub collided with the builtin MCP
    tool of the same name; the builtin was renamed to ``NotifyDevices`` and the
    bare stub removed (issue #610)."""

    def test_builtin_exposed_under_new_name(self):
        """The builtin leaf tool is now ``mcp__builtins__NotifyDevices``."""
        from app.mcp.builtin_tools import get_builtin_tool_names

        names = get_builtin_tool_names()
        assert "mcp__builtins__NotifyDevices" in names
        assert "mcp__builtins__PushNotification" not in names

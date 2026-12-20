"""
Comprehensive tests for app/main.py - FastAPI application entry point.

Tests cover:
- Application lifecycle (startup/shutdown via lifespan)
- Middleware registration (SecurityHeaders, LimitRequestBody, CORS)
- Route mounting and static files
- Health check endpoints
- Exception handlers
- CORS configuration (wildcard vs specific origins)
"""

import asyncio

import pytest
from unittest.mock import patch, MagicMock, AsyncMock, DEFAULT


# =============================================================================
# Module Import Tests
# =============================================================================

class TestMainModuleImports:
    """Verify main module can be imported correctly."""


    def test_api_docs_are_off_by_default(self):
        """Interactive docs and the OpenAPI schema are unauthenticated, so they
        stay off unless API_DOCS_ENABLED is set."""
        from app.core.config import settings
        from app.main import app
        assert settings.api_docs_enabled is False
        assert app.docs_url is None
        assert app.redoc_url is None
        assert app.openapi_url is None


# =============================================================================
# Middleware Classes Tests
# =============================================================================

class TestSecurityHeadersMiddleware:
    """Test SecurityHeadersMiddleware class."""

    @pytest.fixture
    def middleware(self):
        """Create middleware instance."""
        from app.main import SecurityHeadersMiddleware
        mock_app = MagicMock()
        return SecurityHeadersMiddleware(mock_app)

    @pytest.fixture
    def mock_request_api(self):
        """Create mock request for API path."""
        request = MagicMock()
        request.url.path = "/api/v1/query"
        return request

    @pytest.fixture
    def mock_request_non_api(self):
        """Create mock request for non-API path."""
        request = MagicMock()
        request.url.path = "/chat"
        return request

    @pytest.mark.asyncio
    async def test_adds_security_headers(self, middleware, mock_request_non_api):
        """Should add security headers to response."""
        mock_response = MagicMock()
        mock_response.headers = {}

        async def mock_call_next(request):
            return mock_response

        response = await middleware.dispatch(mock_request_non_api, mock_call_next)

        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["X-Frame-Options"] == "SAMEORIGIN"
        assert response.headers["X-XSS-Protection"] == "1; mode=block"
        assert response.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
        assert "Content-Security-Policy" in response.headers

    @pytest.mark.asyncio
    async def test_adds_cache_control_for_api(self, middleware, mock_request_api):
        """Should add no-cache headers for API paths."""
        mock_response = MagicMock()
        mock_response.headers = {}

        async def mock_call_next(request):
            return mock_response

        response = await middleware.dispatch(mock_request_api, mock_call_next)

        assert response.headers["Cache-Control"] == "no-store, no-cache, must-revalidate, max-age=0"
        assert response.headers["Pragma"] == "no-cache"


    @pytest.mark.asyncio
    @pytest.mark.parametrize("route", ["/", "/chat", "/chat/session-1", "/settings", "/static/index.html"])
    async def test_html_entrypoints_are_not_cached(self, middleware, route):
        from starlette.requests import Request
        from starlette.responses import HTMLResponse

        request = Request({"type": "http", "path": route, "headers": []})

        async def respond(_request):
            return HTMLResponse('<script src="/_app/immutable/new-revision.js"></script>')

        response = await middleware.dispatch(request, respond)
        assert response.headers["Cache-Control"] == "no-store, no-cache, must-revalidate, max-age=0"
        assert response.headers["Pragma"] == "no-cache"

    @pytest.mark.asyncio
    async def test_hashed_asset_keeps_its_cache_policy(self, middleware):
        from starlette.requests import Request
        from starlette.responses import Response

        request = Request({"type": "http", "path": "/_app/immutable/new-revision.js", "headers": []})

        async def respond(_request):
            return Response("export {};", media_type="application/javascript",
                            headers={"Cache-Control": "public, max-age=31536000, immutable"})

        response = await middleware.dispatch(request, respond)
        assert response.headers["Cache-Control"] == "public, max-age=31536000, immutable"
        assert "Pragma" not in response.headers

    @pytest.mark.asyncio
    async def test_csp_header_content(self, middleware, mock_request_non_api):
        """CSP header should have correct directives."""
        mock_response = MagicMock()
        mock_response.headers = {}

        async def mock_call_next(request):
            return mock_response

        response = await middleware.dispatch(mock_request_non_api, mock_call_next)

        csp = response.headers["Content-Security-Policy"]
        assert "default-src 'self'" in csp
        assert "script-src 'self' 'unsafe-inline' https://static.cloudflareinsights.com" in csp
        assert "style-src 'self' 'unsafe-inline'" in csp
        assert "img-src 'self' data: blob: https: http:" in csp
        assert "connect-src 'self' ws: wss: https://*.cloudflareaccess.com" in csp
        assert "font-src 'self'" in csp
        assert "frame-ancestors 'self'" in csp


class TestLimitRequestBodyMiddleware:
    """Test LimitRequestBodyMiddleware class."""

    @pytest.fixture
    def middleware(self):
        """Create middleware instance."""
        from app.main import LimitRequestBodyMiddleware
        mock_app = MagicMock()
        return LimitRequestBodyMiddleware(mock_app)


    @pytest.mark.asyncio
    async def test_rejects_large_request(self, middleware):
        """Should reject requests exceeding size limit."""
        mock_request = MagicMock()
        # 100MB in bytes
        mock_request.headers.get.return_value = str(100 * 1024 * 1024)

        async def mock_call_next(request):
            return MagicMock()

        with patch("app.main.settings") as mock_settings:
            mock_settings.max_request_body_mb = 50

            response = await middleware.dispatch(mock_request, mock_call_next)
            assert response.status_code == 413

    @pytest.mark.asyncio
    async def test_allows_request_without_content_length(self, middleware):
        """Should allow requests without Content-Length header."""
        mock_request = MagicMock()
        mock_request.headers.get.return_value = None
        mock_response = MagicMock()

        async def mock_call_next(request):
            return mock_response

        with patch("app.main.settings") as mock_settings:
            mock_settings.max_request_body_mb = 50

            response = await middleware.dispatch(mock_request, mock_call_next)
            assert response == mock_response


# =============================================================================
# Lifespan Tests
# =============================================================================

class TestLifespan:
    """Test application lifespan (startup/shutdown)."""


    @pytest.mark.asyncio
    @pytest.mark.parametrize("runner_approved", [True, False])
    @pytest.mark.parametrize("scratch_enabled", [True, False])
    async def test_loop_watchdog_lifecycle(self, runner_approved, scratch_enabled, monkeypatch):
        from app.main import lifespan

        if scratch_enabled:
            monkeypatch.delenv("AI_SHUFFLE_SCRATCH_REAPER", raising=False)
        else:
            monkeypatch.setenv("AI_SHUFFLE_SCRATCH_REAPER", "0")

        with patch.multiple(
                 "app.core.startup", init_core=DEFAULT,
                 init_encryption_and_sessions=DEFAULT, init_workspace=DEFAULT,
                 check_prerequisites=DEFAULT, install_v2_turns_wiring=DEFAULT), \
             patch("app.core.cluster.register_self", return_value=runner_approved), \
             patch("app.network.startup.initialize"), \
             patch("app.network.startup.start", AsyncMock(return_value=[])), \
             patch("app.core.startup_reconcile.reconcile_at_boot", AsyncMock()), \
             patch("app.core.startup.start_services", AsyncMock()), \
             patch("app.core.startup.shutdown_services", AsyncMock()), \
             patch("app.core.startup.start_background_tasks", return_value=[]), \
             patch("app.core.fluid_memory.maintain_memories", AsyncMock()), \
             patch("app.core.resource_monitor.reconcile_orphans_once", AsyncMock()), \
             patch("app.core.resource_monitor.start_resource_monitor", AsyncMock(return_value=None)), \
             patch("app.core.plugin_auto_update.start_plugin_auto_update", return_value=None), \
             patch("app.core.provider_usage.provider_usage_monitor.start"), \
             patch("app.core.provider_usage.provider_usage_monitor.stop", AsyncMock()), \
             patch("app.core.scratch_reaper.maintain_scratch", AsyncMock()) as maintain_scratch, \
             patch("app.core.fsmonitor_cleanup.cleanup_once", AsyncMock()) as cleanup_fsmonitor, \
             patch("app.core.loop_watchdog.start_loop_watchdog") as start_watchdog, \
             patch("app.core.loop_watchdog.stop_loop_watchdog") as stop_watchdog:
            async with lifespan(MagicMock()):
                start_watchdog.assert_called_once()
                stop_watchdog.assert_not_called()
            stop_watchdog.assert_called_once()
            assert maintain_scratch.call_count == int(runner_approved and scratch_enabled)
            assert cleanup_fsmonitor.call_count == int(runner_approved)

    @pytest.mark.asyncio
    async def test_failed_boot_task_does_not_interrupt_shutdown(self, caplog):
        from app.main import lifespan

        async def failed_boot():
            raise RuntimeError("boot task failed")

        async def remaining_loop():
            await asyncio.Event().wait()

        tasks = []

        def start_tasks():
            tasks.extend([
                asyncio.create_task(failed_boot(), name="failed-boot"),
                asyncio.create_task(remaining_loop(), name="remaining-loop"),
            ])
            return tasks

        plugin_task, monitor_task = MagicMock(), MagicMock()
        with patch("app.core.startup.init_core"), \
             patch("app.core.startup.init_encryption_and_sessions"), \
             patch("app.core.startup.init_workspace"), \
             patch("app.core.startup.check_prerequisites"), \
             patch("app.core.cluster.register_self", return_value=True), \
             patch("app.network.startup.start", AsyncMock(return_value=[])), \
             patch("app.core.startup.start_services", AsyncMock()), \
             patch("app.core.startup.shutdown_services", AsyncMock()) as shutdown, \
             patch("app.core.startup.start_background_tasks", side_effect=start_tasks), \
             patch("app.core.fluid_memory.maintain_memories", AsyncMock()), \
             patch("app.core.resource_monitor.reconcile_orphans_once", AsyncMock()), \
             patch("app.core.resource_monitor.start_resource_monitor",
                   AsyncMock(return_value=monitor_task)), \
             patch("app.core.resource_monitor.stop_resource_monitor", AsyncMock()) as stop_monitor, \
             patch("app.core.plugin_auto_update.start_plugin_auto_update", return_value=plugin_task), \
             patch("app.core.plugin_auto_update.stop_plugin_auto_update", AsyncMock()) as stop_plugin, \
             patch("app.core.loop_watchdog.start_loop_watchdog"), \
             patch("app.core.loop_watchdog.stop_loop_watchdog") as stop_watchdog:
            async with lifespan(MagicMock()):
                # Leave the exception for lifespan to collect, not the test.
                done, _ = await asyncio.wait([tasks[0]], timeout=5)
                assert tasks[0] in done

        assert tasks[1].cancelled()
        stop_plugin.assert_awaited_once_with(plugin_task)
        stop_monitor.assert_awaited_once_with(monitor_task)
        stop_watchdog.assert_called_once()
        shutdown.assert_awaited_once()
        [failure] = [r for r in caplog.records
                     if r.message == "Background task failed-boot failed during shutdown"]
        assert failure.levelname == "ERROR"
        assert isinstance(failure.exc_info[1], RuntimeError)

    @pytest.mark.asyncio
    async def test_lifespan_preserves_sessions_when_credential_recovery_required(self):
        """Key recovery is independent of device/session authentication."""
        import app.core.startup  # noqa: F401
        from app.core.startup import init_encryption_and_sessions

        with patch("app.core.startup.encryption") as mock_encryption, \
             patch("app.core.startup.database") as mock_database:

            mock_encryption.initialize_server_key.return_value = False
            mock_encryption.credential_key_status.return_value = {'ready': False, 'state': 'recovery_required'}

            init_encryption_and_sessions()
            mock_encryption.initialize_server_key.assert_called_once_with(mock_database)
            mock_database.clear_all_sessions.assert_not_called()


# =============================================================================
# CORS Configuration Tests
# =============================================================================

class TestCorsConfiguration:
    """Test CORS middleware configuration."""


    def test_cors_middleware_registered(self):
        """CORS middleware should be registered on app."""
        from app.main import app
        from starlette.middleware.cors import CORSMiddleware

        # Check that middleware is registered
        has_cors = False
        for middleware in app.user_middleware:
            if middleware.cls == CORSMiddleware:
                has_cors = True
                break
        assert has_cors, "CORS middleware should be registered"


# =============================================================================
# Router Registration Tests
# =============================================================================

class TestRouterRegistration:
    """Test that all routers are registered."""


    def test_path_router_preserves_routes_and_registration_order(self):
        from fastapi import APIRouter, FastAPI
        from fastapi.testclient import TestClient
        from app.main import _PathRouter

        router = APIRouter()

        @router.get("/devices/{device}")
        def get_device(device: str):
            return {"device": device}

        direct, wrapped = FastAPI(), FastAPI()
        direct.include_router(router)
        wrapped.include_router(_PathRouter(router))

        @router.post("/late")
        def late():
            return "registered"

        assert direct.openapi() == wrapped.openapi()
        with TestClient(direct) as expected, TestClient(wrapped) as actual:
            for method, path in (("GET", "/devices/test"), ("POST", "/devices/test"),
                                 ("POST", "/late"), ("GET", "/missing")):
                baseline = expected.request(method, path)
                response = actual.request(method, path)
                assert (response.status_code, response.json()) == (baseline.status_code, baseline.json())
            assert actual.post("/late").json() == "registered"

    def test_startup_requests_skip_unrelated_routes(self, monkeypatch):
        """Even a cold match must not walk the session or project route trees."""
        from fastapi.routing import APIRoute
        from starlette.routing import Match

        from app.main import app

        visited = []
        match = APIRoute.matches

        def record(route, scope):
            if route.path.startswith(("/api/v1/sessions", "/api/v1/projects")):
                visited.append(route.path)
            return match(route, scope)

        monkeypatch.setattr(APIRoute, "matches", record)
        for path in ("network/status", "settings/voice", "terminals/targets", "watches"):
            scope = {"type": "http", "method": "GET", "root_path": "/root",
                     "path": f"/root/api/v1/{path}"}
            assert any(route.matches(scope)[0] == Match.FULL for route in app.routes)
        assert len(visited) == 0

    def test_auth_router_registered(self):
        """Auth router should be registered without any owner login endpoint."""
        from starlette.routing import NoMatchFound
        from app.main import app
        assert str(app.url_path_for("get_auth_status")) == "/api/v1/auth/status"
        assert str(app.url_path_for("configure_local_install")) == "/api/v1/auth/setup"
        # Shuffle never asks its owner to sign in: no password, account or recovery login route exists.
        for name in ("retired_password_login", "start_account_login", "poll_account_login", "local_recovery"):
            with pytest.raises(NoMatchFound):
                app.url_path_for(name)


# =============================================================================
# Health Check Integration Tests (via TestClient)
# Note: These tests are covered by unit tests above and tests/api/test_system.py
# The integration tests require the full database schema which is tested in
# the dedicated system API tests.
# =============================================================================


# =============================================================================
# Middleware Integration Tests (Unit-based)
# =============================================================================


# =============================================================================
# Static Files Tests
# =============================================================================


# =============================================================================
# App Attribute Tests
# =============================================================================


# =============================================================================
# Middleware Stack Order Tests
# =============================================================================

class TestMiddlewareOrder:
    """Test middleware is added in correct order."""


    def test_security_headers_middleware_present(self):
        """SecurityHeadersMiddleware should be registered."""
        from app.main import app, SecurityHeadersMiddleware

        has_security = any(
            m.cls == SecurityHeadersMiddleware
            for m in app.user_middleware
        )
        assert has_security

    def test_limit_request_body_middleware_present(self):
        """LimitRequestBodyMiddleware should be registered."""
        from app.main import app, LimitRequestBodyMiddleware

        has_limit = any(
            m.cls == LimitRequestBodyMiddleware
            for m in app.user_middleware
        )
        assert has_limit


# =============================================================================
# Edge Cases and Error Handling
# =============================================================================


# =============================================================================
# Main Block Tests
# =============================================================================


# =============================================================================
# Additional Coverage Tests
# =============================================================================


class TestLimitRequestBodyMiddlewareEdgeCases:
    """Additional tests for LimitRequestBodyMiddleware."""

    @pytest.fixture
    def middleware(self):
        """Create middleware instance."""
        from app.main import LimitRequestBodyMiddleware
        mock_app = MagicMock()
        return LimitRequestBodyMiddleware(mock_app)

    @pytest.mark.asyncio
    async def test_exact_limit_allowed(self, middleware):
        """Request at exact limit should be allowed."""
        mock_request = MagicMock()
        # Exactly 50MB
        mock_request.headers.get.return_value = str(50 * 1024 * 1024)
        mock_response = MagicMock()

        async def mock_call_next(request):
            return mock_response

        with patch("app.main.settings") as mock_settings:
            mock_settings.max_request_body_mb = 50

            response = await middleware.dispatch(mock_request, mock_call_next)
            assert response == mock_response

    @pytest.mark.asyncio
    async def test_one_byte_over_rejected(self, middleware):
        """Request one byte over limit should be rejected."""
        mock_request = MagicMock()
        # 50MB + 1 byte
        mock_request.headers.get.return_value = str(50 * 1024 * 1024 + 1)

        async def mock_call_next(request):
            return MagicMock()

        with patch("app.main.settings") as mock_settings:
            mock_settings.max_request_body_mb = 50

            response = await middleware.dispatch(mock_request, mock_call_next)
            assert response.status_code == 413

"""
Tests for WebSocket API endpoints.

This module tests the WebSocket routes in app/api/websocket.py including:
- Primary chat WebSocket (/ws/chat)
- Legacy session sync WebSocket (/ws/sessions/{session_id})
- Global sync WebSocket (/ws/global)
- Authentication and authorization
- Message handling and streaming
- Error handling and edge cases
"""

import asyncio
import pytest
import hashlib
from unittest.mock import patch, MagicMock, AsyncMock


# =============================================================================
# Test Module Imports
# =============================================================================


# =============================================================================
# Test WebSocket Routes Registration
# =============================================================================

class TestWebSocketRoutesRegistration:
    """Tests for WebSocket route registration."""

    def test_chat_websocket_route_exists(self):
        """Chat WebSocket route should be registered."""
        from app.api.websocket import router

        url = router.url_path_for("chat_websocket").make_absolute_url("http://testserver")
        assert str(url) == "ws://testserver/api/v1/ws/chat"

    def test_session_sync_websocket_route_exists(self):
        """Session sync WebSocket route should be registered."""
        from app.api.websocket import router

        url = router.url_path_for(
            "session_sync_websocket", session_id="registration-test"
        ).make_absolute_url("http://testserver")
        assert str(url) == "ws://testserver/api/v1/ws/sessions/registration-test"

    def test_global_websocket_route_exists(self):
        """Global WebSocket route should be registered."""
        from app.api.websocket import router

        url = router.url_path_for("global_sync_websocket").make_absolute_url("http://testserver")
        assert str(url) == "ws://testserver/api/v1/ws/global"

    def test_cli_bridge_websocket_route_is_gone(self):
        """R10-1: /ws/cli/{session_id} authenticated any API key and then ran
        ``claude --resume`` on any session (the owner's included) with the
        owner's CLI login. No client used it, so the route was removed; make
        sure nothing registers it again."""
        from starlette.routing import NoMatchFound

        from app.api.websocket import router

        with pytest.raises(NoMatchFound):
            router.url_path_for("cli_websocket", session_id="registration-test")
        # The same lookup still finds the sub-router's surviving routes.
        assert router.url_path_for("global_sync_websocket") == "/api/v1/ws/global"


# =============================================================================
# Test Authentication
# =============================================================================

class TestAuthenticateWebSocket:
    """Tests for WebSocket authentication."""

    @pytest.fixture
    def mock_websocket(self, monkeypatch):
        """Model explicit localhost recovery with automatic LAN access disabled."""
        from app.core.config import settings
        monkeypatch.setattr(settings, 'shuffle_local_access', False)
        ws = AsyncMock()
        ws.cookies = {}
        ws.scope = {'type': 'websocket', 'shuffle.ingress': 'local'}
        ws.headers = {'host': 'localhost', 'origin': 'http://localhost'}
        ws.client = MagicMock(host='127.0.0.1')
        ws.url = MagicMock(scheme='ws')
        return ws

    @pytest.mark.asyncio
    async def test_authenticate_with_valid_session_token(self, mock_websocket):
        """A valid console recovery session works only on explicit loopback ingress."""
        from app.api.websocket import authenticate_websocket

        # authenticate_websocket lives in app.api.ws_auth and reads `database`
        # from that module's namespace, so patch it there (not app.api.websocket).
        with patch("app.api.ws_auth.database"), \
                patch("app.core.owner_auth.owner_session", return_value=True):
            is_auth, api_user = await authenticate_websocket(mock_websocket, "test-token")

            assert is_auth is True
            assert api_user is None  # Admin user

    @pytest.mark.asyncio
    async def test_authenticate_with_paired_controller_token(self, mock_websocket):
        """A live shc_ controller token authenticates without becoming an API user."""
        from app.api.websocket import authenticate_websocket

        client = {"id": "paired-client-1", "device_name": "Tablet", "scopes": ["controller"]}
        with patch("app.api.auth.get_paired_client_from_token", return_value=client),                 patch("app.core.mobile_tool_identity.pairing.get_paired_client_by_session_hash", return_value=client),                 patch("app.core.account_hub.check_paired_client"),                 patch("app.db.mobile_hub.ownership", return_value=None):
            is_auth, api_user = await authenticate_websocket(
                mock_websocket, "shc_controller-token"
            )

        assert is_auth is True
        assert api_user is None
        assert mock_websocket.state.mobile_tool_principal["kind"] == "paired"

    @pytest.mark.asyncio
    async def test_authenticate_with_raw_api_key(self, mock_websocket):
        """Should authenticate with raw API key (hashed)."""
        from app.api.websocket import authenticate_websocket

        raw_key = "sk-test-api-key-12345"
        key_hash = hashlib.sha256(raw_key.encode()).hexdigest()

        with patch("app.api.ws_auth.database") as mock_db:
            mock_db.get_auth_session.return_value = None
            mock_db.get_api_user_by_key_hash.return_value = {"id": "user-456", "is_active": True}

            is_auth, api_user = await authenticate_websocket(mock_websocket, raw_key)

            assert is_auth is True
            assert api_user["id"] == "user-456"
            mock_db.get_api_user_by_key_hash.assert_called_once_with(key_hash)

    @pytest.mark.asyncio
    async def test_authenticate_with_cookie_session(self, mock_websocket):
        """A same-origin console recovery cookie works on explicit loopback ingress."""
        from app.api.websocket import authenticate_websocket

        mock_websocket.cookies = {"session": "cookie-session-token"}

        with patch("app.api.ws_auth.database") as mock_db:
            # When token=None, only cookie path is checked (no side_effect needed)
            mock_db.get_auth_session.return_value = {"id": "session-1"}

            is_auth, api_user = await authenticate_websocket(mock_websocket, None)

            assert is_auth is True

    @pytest.mark.asyncio
    async def test_authenticate_fails_with_invalid_token(self, mock_websocket):
        """Should fail authentication with invalid token."""
        from app.api.websocket import authenticate_websocket

        with patch("app.api.ws_auth.database") as mock_db:
            mock_db.get_auth_session.return_value = None
            mock_db.get_api_user_by_key_hash.return_value = None

            is_auth, api_user = await authenticate_websocket(mock_websocket, "invalid-token")

            assert is_auth is False
            assert api_user is None

    @pytest.mark.asyncio
    async def test_authenticate_with_no_credentials(self, mock_websocket):
        """Should fail authentication with no credentials."""
        from app.api.websocket import authenticate_websocket

        mock_websocket.cookies = {}

        with patch("app.api.ws_auth.database") as mock_db:
            mock_db.get_auth_session.return_value = None

            is_auth, api_user = await authenticate_websocket(mock_websocket, None)

            assert is_auth is False
            assert api_user is None


# =============================================================================
# Test Ping Loop
# =============================================================================

class TestPingLoop:
    """Tests for WebSocket ping loop."""

    @pytest.mark.asyncio
    async def test_ping_loop_sends_pings(self):
        """Ping loop should send ping messages."""
        from app.api.websocket import ping_loop
        from fastapi.websockets import WebSocketState

        mock_ws = AsyncMock()
        mock_ws.client_state = WebSocketState.CONNECTED
        mock_ws.send_json = AsyncMock()

        # Run for a short time and cancel. ping_loop now lives in app.api.ws_utils;
        # patch the sleep there.
        with patch("app.api.ws_utils.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            mock_sleep.side_effect = [None, asyncio.CancelledError()]

            try:
                await ping_loop(mock_ws)
            except asyncio.CancelledError:
                pass

            # Verify ping was sent after first sleep. The ping payload uses the
            # 'type' key (the client only handles msg.type === 'ping'); the old
            # 'event_type' key was the bug fixed in commit 53243e4f.
            assert mock_ws.send_json.called
            call_args = mock_ws.send_json.call_args[0][0]
            assert call_args["type"] == "ping"

    @pytest.mark.asyncio
    async def test_ping_loop_stops_on_disconnect(self):
        """Ping loop should stop when WebSocket disconnects."""
        from app.api.websocket import ping_loop
        from fastapi.websockets import WebSocketState

        mock_ws = AsyncMock()
        mock_ws.client_state = WebSocketState.DISCONNECTED
        mock_ws.send_json = AsyncMock()

        with patch("app.api.ws_utils.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            mock_sleep.return_value = None

            await ping_loop(mock_ws)

            # Should not have sent any pings
            assert not mock_ws.send_json.called

    @pytest.mark.asyncio
    async def test_ping_loop_handles_send_error(self):
        """Ping loop should handle send errors gracefully."""
        from app.api.websocket import ping_loop
        from fastapi.websockets import WebSocketState

        mock_ws = AsyncMock()
        mock_ws.client_state = WebSocketState.CONNECTED
        mock_ws.send_json = AsyncMock(side_effect=Exception("Connection closed"))

        with patch("app.api.ws_utils.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            mock_sleep.return_value = None

            # Should exit gracefully without raising
            await ping_loop(mock_ws)


# =============================================================================
# Test Chat WebSocket Message Types
# =============================================================================


# =============================================================================
# Test Session Loading
# =============================================================================


# =============================================================================
# Test Permission Handling
# =============================================================================


# =============================================================================
# Test User Question Handling
# =============================================================================


# =============================================================================
# Test Event Types
# =============================================================================


# =============================================================================
# Test Subagent Events
# =============================================================================


# =============================================================================
# Test Stream Block Events
# =============================================================================


# =============================================================================
# Test Session Sync WebSocket
# =============================================================================


# =============================================================================
# Test Global Sync WebSocket
# =============================================================================


# =============================================================================
# Test Worktree Validation
# =============================================================================


# =============================================================================
# Test Session Created Event
# =============================================================================


# =============================================================================
# Test Interrupt For Query (two-phase interrupt+query)
# =============================================================================


# =============================================================================
# Test Close Session
# =============================================================================


# =============================================================================
# Test JSON Parsing Errors
# =============================================================================


# =============================================================================
# Integration Tests with Mocked Dependencies
# =============================================================================


# =============================================================================
# Test WebSocket State Management
# =============================================================================


# =============================================================================
# Test Error Handling
# =============================================================================


# =============================================================================
# Test Timeout Handling
# =============================================================================


# =============================================================================
# Test Webhook Dispatch
# =============================================================================


# =============================================================================
# Test JSONL Parsing
# =============================================================================


# =============================================================================
# Test Streaming State
# =============================================================================


# =============================================================================
# Test Query Execution Flow
# =============================================================================


# =============================================================================
# Test Multi-Device Sync
# =============================================================================


# =============================================================================
# Test Connection Cleanup
# =============================================================================


# =============================================================================
# Test System Events
# =============================================================================


# =============================================================================
# Test Pong Handler
# =============================================================================


# =============================================================================
# Additional Functional Tests for Higher Coverage
# =============================================================================

class TestAuthenticateWebSocketEdgeCases:
    """Additional edge case tests for authentication."""

    @pytest.fixture
    def mock_websocket(self, monkeypatch):
        """Model explicit localhost recovery with automatic LAN access disabled."""
        from app.core.config import settings
        monkeypatch.setattr(settings, 'shuffle_local_access', False)
        ws = AsyncMock()
        ws.cookies = {}
        ws.scope = {'type': 'websocket', 'shuffle.ingress': 'local'}
        ws.headers = {'host': 'localhost', 'origin': 'http://localhost'}
        ws.client = MagicMock(host='127.0.0.1')
        ws.url = MagicMock(scheme='ws')
        return ws


    @pytest.mark.asyncio
    async def test_authenticate_with_cookie_api_key(self, mock_websocket):
        """Should authenticate an API key carried by the session cookie."""
        from app.api.websocket import authenticate_websocket

        mock_websocket.cookies = {"session": "cookie-api-session"}

        with patch("app.api.ws_auth.database") as mock_db:
            mock_db.get_auth_session.return_value = None  # Not admin session
            mock_db.get_api_user_by_key_hash.return_value = {"id": "api-user-1", "is_active": True}

            is_auth, api_user = await authenticate_websocket(mock_websocket, None)

            assert is_auth is True
            assert api_user["id"] == "api-user-1"

    @pytest.mark.asyncio
    async def test_authenticate_with_raw_api_key_inactive(self, mock_websocket):
        """Should fail when API user from raw key is inactive."""
        from app.api.websocket import authenticate_websocket

        raw_key = "sk-test-inactive-key"

        with patch("app.api.ws_auth.database") as mock_db:
            mock_db.get_auth_session.return_value = None
            mock_db.get_api_user_by_key_hash.return_value = {"id": "user-789", "is_active": False}

            is_auth, api_user = await authenticate_websocket(mock_websocket, raw_key)

            assert is_auth is False


# =============================================================================
# WebSocket Endpoint Integration Tests with TestClient
# =============================================================================


# =============================================================================
# Test Helper Functions
# =============================================================================


# =============================================================================
# Test Profile and Project Resolution
# =============================================================================


# =============================================================================
# Test Metadata and Stats
# =============================================================================


# =============================================================================
# Test API User Access Control
# =============================================================================


# =============================================================================
# Test Worktree Integration
# =============================================================================


# =============================================================================
# Test Override Handling
# =============================================================================


# =============================================================================
# Test Connection State Transitions
# =============================================================================


# =============================================================================
# Test api_error_status ResultMessage → api_error WS frame (SDK 0.1.81+)
# =============================================================================

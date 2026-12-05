"""
Unit tests for audit_service module.

Tests cover:
- AuditEventType constants
- Client IP extraction from request headers
- User-Agent extraction
- log_event function with all code paths
- The log_logout convenience helper
- Error handling when database fails
"""

import pytest
from unittest.mock import MagicMock, patch
from app.core.config import settings

from app.core.audit_service import AuditEventType, get_client_ip, log_event


# =============================================================================
# Test Fixtures
# =============================================================================

@pytest.fixture
def mock_request():
    """Create a mock FastAPI Request object."""
    request = MagicMock()
    request.headers = {}
    request.client = MagicMock()
    request.client.host = "127.0.0.1"
    return request


@pytest.fixture
def mock_request_with_proxy_headers():
    """Create a mock request with proxy headers."""
    request = MagicMock()
    request.headers = {
        "X-Forwarded-For": "203.0.113.195, 70.41.3.18, 150.172.238.178",
        "X-Real-IP": "203.0.113.100",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    }
    request.client = MagicMock()
    request.client.host = "10.0.0.1"
    return request


@pytest.fixture
def mock_db_create_audit_log():
    """Mock the database create_audit_log function."""
    with patch("app.core.audit_service.db.create_audit_log") as mock:
        mock.return_value = {
            "id": "test-event-id",
            "event_type": "test_event",
            "user_id": "test-user",
            "user_type": "admin",
            "ip_address": "127.0.0.1",
            "user_agent": "test-agent",
            "details": {}
        }
        yield mock


# =============================================================================
# Test AuditEventType Constants
# =============================================================================


# =============================================================================
# Test get_client_ip
# =============================================================================

class TestGetClientIp:
    """Test client IP extraction from request."""

    def test_public_client_cannot_spoof_audit_address(self, mock_request):
        mock_request.client.host = "8.8.4.4"
        mock_request.headers = {"X-Forwarded-For": "127.0.0.1", "X-Real-IP": "127.0.0.1"}
        assert get_client_ip(mock_request) == "8.8.4.4"

    def test_get_client_ip_from_x_forwarded_for(self, mock_request_with_proxy_headers, monkeypatch):
        """Behind a configured proxy, the nearest untrusted hop is the client.

        Earlier entries were written by the client itself and are not believed.
        """
        monkeypatch.setattr(settings, "trusted_proxies", "10.0.0.0/8")
        ip = get_client_ip(mock_request_with_proxy_headers)
        assert ip == "150.172.238.178"


    def test_private_peer_is_not_a_proxy_unless_configured(self, mock_request, monkeypatch):
        """A LAN host cannot choose its own rate-limit key or audit address."""
        monkeypatch.setattr(settings, "trusted_proxies", "")
        for host in ("10.0.0.1", "192.168.1.66", "172.17.0.1", "fd00::5"):
            mock_request.client.host = host
            mock_request.headers = {"X-Forwarded-For": "203.0.113.1", "X-Real-IP": "203.0.113.2"}
            assert get_client_ip(mock_request) == host
        monkeypatch.setattr(settings, "trusted_proxies", "not-an-address,192.168.1.0/24")
        mock_request.client.host = "192.168.1.66"
        assert get_client_ip(mock_request) == "203.0.113.1"


# =============================================================================
# Test get_user_agent
# =============================================================================


# =============================================================================
# Test log_event
# =============================================================================

class TestLogEvent:
    """Test the core log_event function."""

    def test_log_event_basic(self, mock_db_create_audit_log):
        """Should create audit log with basic parameters."""
        result = log_event(
            event_type=AuditEventType.LOGIN_SUCCESS,
            user_id="test-user"
        )

        mock_db_create_audit_log.assert_called_once()
        call_kwargs = mock_db_create_audit_log.call_args[1]
        assert call_kwargs["event_type"] == "login_success"
        assert call_kwargs["user_id"] == "test-user"
        assert call_kwargs["user_type"] == "admin"
        assert "id" in result


    def test_log_event_with_explicit_ip_and_ua(self, mock_request, mock_db_create_audit_log):
        """Should use explicit IP and UA over request extraction."""
        mock_request.headers = {"User-Agent": "RequestAgent"}
        mock_request.client.host = "10.0.0.1"

        log_event(
            event_type=AuditEventType.LOGIN_SUCCESS,
            request=mock_request,
            user_id="test-user",
            ip_address="8.8.8.8",
            user_agent="ExplicitAgent"
        )

        call_kwargs = mock_db_create_audit_log.call_args[1]
        assert call_kwargs["ip_address"] == "8.8.8.8"
        assert call_kwargs["user_agent"] == "ExplicitAgent"


    def test_log_event_database_error_returns_partial_entry(self):
        """Should return partial entry when database fails."""
        with patch("app.core.audit_service.db.create_audit_log") as mock_db:
            mock_db.side_effect = Exception("Database connection failed")

            result = log_event(
                event_type=AuditEventType.LOGIN_FAILURE,
                user_id="test-user"
            )

            assert "error" in result
            assert result["event_type"] == "login_failure"
            assert result["user_id"] == "test-user"
            assert "Database connection failed" in result["error"]


# =============================================================================
# Test Convenience Logging Functions
# =============================================================================


# =============================================================================
# Integration-style Tests
# =============================================================================

class TestLogEventIntegration:
    """Integration tests for log_event with various scenarios."""


    def test_log_event_extracts_from_request_when_explicit_not_provided(
        self, mock_request, mock_db_create_audit_log
    ):
        """Should extract IP/UA from request when not explicitly provided."""
        mock_request.headers = {
            "X-Forwarded-For": "192.168.100.100",
            "User-Agent": "Browser/1.0"
        }

        log_event(
            event_type=AuditEventType.LOGOUT,
            request=mock_request,
            user_id="user-123"
        )

        call_kwargs = mock_db_create_audit_log.call_args[1]
        assert call_kwargs["ip_address"] == "192.168.100.100"
        assert call_kwargs["user_agent"] == "Browser/1.0"

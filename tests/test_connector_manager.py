"""
Tests for ConnectorManager — lifecycle, public accessors, encryption helpers.
"""

import pytest
from unittest.mock import AsyncMock, patch

from app.core.connectors.manager import ConnectorManager
from app.core.connectors.base import BaseConnector, ConnectorStatus


# =============================================================================
# Fixtures
# =============================================================================


@pytest.fixture
def manager():
    """Fresh ConnectorManager instance for each test."""
    return ConnectorManager()


class FakeConnector(BaseConnector):
    """Minimal concrete connector for testing."""

    def __init__(self, connector_id="fake-1", connector_type="webhook", **kwargs):
        config = kwargs.pop("config", {})
        on_incoming = kwargs.pop("on_incoming_message", AsyncMock())
        on_perm = kwargs.pop("on_permission_response", AsyncMock())
        super().__init__(connector_id, connector_type, config, on_incoming, on_perm)
        self._connected = True

    async def connect(self) -> bool:
        self._status = ConnectorStatus.CONNECTED
        return self._connected

    async def disconnect(self) -> None:
        self._status = ConnectorStatus.DISCONNECTED

    async def send_message(self, message) -> bool:
        return True

    async def send_permission_prompt(self, platform_chat_id, prompt) -> bool:
        return True

    async def send_notification(self, platform_chat_id, event_type, data) -> bool:
        return True

    async def test_connection(self):
        return {"success": True, "message": "OK"}


# =============================================================================
# Public Accessors
# =============================================================================


class TestPublicAccessors:


    def test_get_running_connectors_by_type(self, manager):
        fake1 = FakeConnector(connector_id="c1", connector_type="webhook")
        fake2 = FakeConnector(connector_id="c2", connector_type="telegram")
        manager._connectors = {"c1": fake1, "c2": fake2}

        result = list(manager.get_running_connectors("webhook"))
        assert len(result) == 1
        assert result[0][0] == "c1"


# =============================================================================
# Connector context (system-prompt append)
# =============================================================================


class TestConnectorContext:
    def test_connector_instructions_appended(self):
        fake = FakeConnector(connector_id="d1", connector_type="discord")
        fake.get_context_instructions = lambda chat_id: (
            f"Use discord_actions/discord_invoke in chat {chat_id}."
        )
        ctx = ConnectorManager._build_connector_context(
            {"type": "discord", "name": "My Bot"}, fake, "12345"
        )
        assert "discord_actions/discord_invoke in chat 12345" in ctx


# =============================================================================
# Status Helpers
# =============================================================================


# =============================================================================
# Start / Stop Connector
# =============================================================================


# =============================================================================
# Decrypt Config
# =============================================================================


class TestDecryptConfig:
    def test_decrypt_encrypted_field(self, mock_encryption):
        with patch("app.core.encryption.is_encrypted", return_value=True):
            config = {"bot_token": "encrypted:secret123"}
            result = ConnectorManager._decrypt_config(config, "telegram")
            assert result["bot_token"] == "secret123"


    def test_decrypt_failure_sets_none(self, mock_encryption):
        with patch("app.core.encryption.is_encrypted", return_value=True):
            with patch("app.core.encryption.decrypt_value", side_effect=Exception("decrypt failed")):
                config = {"bot_token": "encrypted:bad"}
                result = ConnectorManager._decrypt_config(config, "telegram")
                assert result["bot_token"] is None


# =============================================================================
# Encrypt Config
# =============================================================================


class TestEncryptConfig:
    def test_encrypt_plaintext_field(self, mock_encryption):
        config = {"bot_token": "my-token"}
        result = ConnectorManager._encrypt_config(config, "telegram")
        assert result["bot_token"] == "encrypted:my-token"

    def test_encrypt_already_encrypted_skipped(self, mock_encryption):
        with patch("app.core.encryption.is_encrypted", return_value=True):
            config = {"bot_token": "encrypted:already"}
            result = ConnectorManager._encrypt_config(config, "telegram")
            assert result["bot_token"] == "encrypted:already"


# =============================================================================
# Shutdown
# =============================================================================


class TestShutdown:
    @pytest.mark.asyncio
    async def test_shutdown_all(self, manager, mock_db):
        fake = FakeConnector(connector_id="test-1")
        manager._connectors["test-1"] = fake

        await manager.shutdown_all()
        assert len(manager._connectors) == 0


# =============================================================================
# Permission Response Forwarding
# =============================================================================


class TestPermissionResponse:
    """Tool approvals are answered in the owner's app; chat answers are dropped."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("approved", [True, False])
    async def test_chat_answers_never_reach_the_permission_handler(self, manager, approved):
        with patch(
            "app.core.permission_handler.permission_handler.respond",
            new=AsyncMock(return_value={"resolved": True}),
        ) as mock_respond:
            await manager.handle_permission_response("req-1", "sess-1", approved)

        mock_respond.assert_not_awaited()

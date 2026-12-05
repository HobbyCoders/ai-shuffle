"""
Tests for connector service — business logic, config handling, CRUD operations.
"""

import types

import pytest

pytestmark = pytest.mark.usefixtures("bundled_connector_catalog")
from unittest.mock import patch, MagicMock

from app.core.connector_service import get_sensitive_fields, normalize_config, encrypt_config, decrypt_config, mask_config, get_connector_type_info


# =============================================================================
# Sensitive Fields
# =============================================================================


class TestGetSensitiveFields:


    def test_slack_sensitive_fields(self):
        assert get_sensitive_fields("slack") == ["bot_token", "app_token"]


# =============================================================================
# Config Normalization
# =============================================================================


class TestNormalizeConfig:
    def test_string_to_list_conversion(self):
        config = {"allowed_chat_ids": "123, 456, 789"}
        result = normalize_config(config, "telegram")
        assert result["allowed_chat_ids"] == ["123", "456", "789"]


# =============================================================================
# Config Encryption / Decryption / Masking
# =============================================================================


class TestEncryptConfig:
    def test_encrypt_sensitive_field(self, mock_encryption):
        config = {"bot_token": "my-secret-token"}
        result = encrypt_config(config, "telegram")
        assert result["bot_token"] == "encrypted:my-secret-token"

    def test_skip_already_encrypted(self, mock_encryption):
        with patch("app.core.encryption.is_encrypted", return_value=True):
            config = {"bot_token": "encrypted:already"}
            result = encrypt_config(config, "telegram")
            assert result["bot_token"] == "encrypted:already"

    def test_non_sensitive_fields_unchanged(self, mock_encryption):
        config = {"bot_token": "secret", "allowed_chat_ids": ["123"]}
        result = encrypt_config(config, "telegram")
        assert result["allowed_chat_ids"] == ["123"]


class TestDecryptConfig:
    def test_decrypt_sensitive_field(self, mock_encryption):
        with patch("app.core.encryption.is_encrypted", return_value=True):
            config = {"bot_token": "encrypted:my-token"}
            result = decrypt_config(config, "telegram")
            assert result["bot_token"] == "my-token"

    def test_plaintext_unchanged(self, mock_encryption):
        with patch("app.core.encryption.is_encrypted", return_value=False):
            config = {"bot_token": "plaintext-token"}
            result = decrypt_config(config, "telegram")
            assert result["bot_token"] == "plaintext-token"


class TestMaskConfig:
    def test_mask_long_value(self):
        config = {"bot_token": "1234567890abcdef"}
        result = mask_config(config, "telegram")
        assert result["bot_token"] == "****cdef"


    def test_mask_encrypted_value(self):
        with patch("app.core.encryption.is_encrypted", return_value=True):
            config = {"bot_token": "enc:v1:base64data"}
            result = mask_config(config, "telegram")
            assert result["bot_token"] == "****"


# =============================================================================
# _get_list_fields (uses get_connector_type_info)
# =============================================================================


# =============================================================================
# get_connector_type_info
# =============================================================================


class TestGetConnectorTypeInfo:


    def test_all_types_have_required_fields(self):
        types = get_connector_type_info()
        for t in types:
            assert "type" in t
            assert "name" in t
            assert "description" in t
            assert "config_fields" in t

    def test_type_names_exclude_unavailable_teams(self):
        types = get_connector_type_info()
        type_names = {t["type"] for t in types}
        expected = {
            "telegram", "discord", "whatsapp", "webhook", "slack", "line",
            "signal", "imessage", "bluebubbles", "spotify",
            "hue", "homeassistant", "gmail", "plaid",
        }
        assert type_names == expected


# =============================================================================
# CRUD Integration Tests
# =============================================================================


class TestCreateConnector:
    @pytest.mark.asyncio
    async def test_create_connector_basic(self, mock_db, mock_encryption):
        from app.core.connector_service import create_connector

        result = await create_connector(
            name="Test Bot",
            connector_type="telegram",
            config={"bot_token": "test-token-12345678"},
            events=["session.complete"],
        )

        assert result is not None
        assert result["name"] == "Test Bot"
        assert result["type"] == "telegram"
        # Config should be masked in response
        assert "****" in result["config"]["bot_token"]

    @pytest.mark.asyncio
    async def test_create_connector_invalid_events(self, mock_db, mock_encryption):
        from app.core.connector_service import create_connector

        with pytest.raises(ValueError, match="Invalid event types"):
            await create_connector(
                name="Test Bot",
                connector_type="telegram",
                config={"bot_token": "test-token"},
                events=["invalid.event"],
            )

    @pytest.mark.asyncio
    async def test_create_connector_with_api_user(self, mock_db, mock_encryption):
        from app.core.connector_service import create_connector
        from app.db import database

        # Create an API user first
        database.create_api_user(
            user_id="existing-user",
            name="Existing User",
            api_key_hash="fakehash",
        )

        result = await create_connector(
            name="Test Bot",
            connector_type="telegram",
            config={"bot_token": "test-token-12345678"},
            events=[],
            api_user_id="existing-user",
        )

        assert result["api_user_id"] == "existing-user"

    @pytest.mark.asyncio
    async def test_create_connector_invalid_api_user(self, mock_db, mock_encryption):
        from app.core.connector_service import create_connector

        with pytest.raises(ValueError, match="API user not found"):
            await create_connector(
                name="Test Bot",
                connector_type="telegram",
                config={"bot_token": "test-token"},
                events=[],
                api_user_id="nonexistent",
            )


# =============================================================================
# Discord Guided-Setup Schema Metadata
# =============================================================================


# =============================================================================
# discover_resources (Discord discovery)
# =============================================================================


class _FakeTextChannel:
    def __init__(self, cid, name):
        self.id = cid
        self.name = name


class _FakeVoiceChannel:
    """A non-text channel that discovery must filter out."""
    def __init__(self, cid, name):
        self.id = cid
        self.name = name


def _make_fake_discord(client_factory):
    """Build a stand-in for the ``discord`` module used by discord_connector.

    Exception classes are plain ``Exception`` subclasses so the tests can raise
    them and the ``except`` clauses in ``discover_resources`` still catch them.
    """
    class FakeLoginFailure(Exception):
        pass

    class FakeForbidden(Exception):
        pass

    class FakeHTTPException(Exception):
        pass

    intents = MagicMock()
    intents.none.return_value = MagicMock()

    return types.SimpleNamespace(
        Client=client_factory,
        Intents=intents,
        LoginFailure=FakeLoginFailure,
        Forbidden=FakeForbidden,
        HTTPException=FakeHTTPException,
        TextChannel=_FakeTextChannel,
    ), FakeLoginFailure, FakeForbidden, FakeHTTPException


class TestDiscoverResources:
    @pytest.mark.asyncio
    async def test_discover_happy_path(self):
        from app.core.connectors import discord_connector

        closed = {"value": False}

        class FakeClient:
            def __init__(self, intents=None):
                self.user = types.SimpleNamespace(id=111, name="TestBot")

            async def login(self, token):
                assert token == "tok"

            async def application_info(self):
                return types.SimpleNamespace(id=222)

            async def fetch_guilds(self, *, limit=200):
                for g in [types.SimpleNamespace(id=333, name="Server A")]:
                    yield g

            async def fetch_guild(self, gid):
                async def fetch_channels():
                    return [
                        _FakeTextChannel(444, "general"),
                        _FakeVoiceChannel(445, "Voice"),  # filtered out
                    ]
                return types.SimpleNamespace(fetch_channels=fetch_channels)

            async def close(self):
                closed["value"] = True

        fake_discord, *_ = _make_fake_discord(FakeClient)
        with patch.dict("sys.modules", {"discord": fake_discord}), \
             patch.object(discord_connector, "DISCORD_AVAILABLE", True):
            result = await discord_connector.discover_resources("tok")

        assert result == {
            "bot": {"id": "111", "name": "TestBot"},
            "application_id": "222",
            "guilds": [
                {
                    "id": "333",
                    "name": "Server A",
                    "channels": [{"id": "444", "name": "general"}],
                    "error": None,
                }
            ],
        }
        # All IDs are strings (snowflakes overflow JS numbers).
        assert isinstance(result["bot"]["id"], str)
        assert isinstance(result["guilds"][0]["channels"][0]["id"], str)
        # Client is always closed.
        assert closed["value"] is True

    @pytest.mark.asyncio
    async def test_discover_invalid_token_raises_valueerror(self):
        from app.core.connectors import discord_connector

        holder = {}

        class FakeClient:
            def __init__(self, intents=None):
                self.user = None

            async def login(self, token):
                raise holder["LoginFailure"]("bad")

            async def close(self):
                holder["closed"] = True

        fake_discord, LoginFailure, _, _ = _make_fake_discord(FakeClient)
        holder["LoginFailure"] = LoginFailure
        with patch.dict("sys.modules", {"discord": fake_discord}), \
             patch.object(discord_connector, "DISCORD_AVAILABLE", True):
            with pytest.raises(ValueError, match="Invalid bot token"):
                await discord_connector.discover_resources("tok")
        assert holder.get("closed") is True

    @pytest.mark.asyncio
    async def test_discover_forbidden_guild_included_with_error(self):
        from app.core.connectors import discord_connector

        holder = {}

        class FakeClient:
            def __init__(self, intents=None):
                self.user = types.SimpleNamespace(id=1, name="B")

            async def login(self, token):
                pass

            async def application_info(self):
                return types.SimpleNamespace(id=2)

            async def fetch_guilds(self, *, limit=200):
                for g in [types.SimpleNamespace(id=9, name="Locked")]:
                    yield g

            async def fetch_guild(self, gid):
                raise holder["Forbidden"]("no access")

            async def close(self):
                pass

        fake_discord, _, Forbidden, _ = _make_fake_discord(FakeClient)
        holder["Forbidden"] = Forbidden
        with patch.dict("sys.modules", {"discord": fake_discord}), \
             patch.object(discord_connector, "DISCORD_AVAILABLE", True):
            result = await discord_connector.discover_resources("tok")

        guild = result["guilds"][0]
        assert guild["channels"] == []
        assert guild["error"] == "no access"

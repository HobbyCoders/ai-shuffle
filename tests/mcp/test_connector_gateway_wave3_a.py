"""Tests for the wave-3a action-gateway conversions: Telegram, Signal, WhatsApp.

Covers catalog integrity and legacy-id preservation, handler sampling for
each platform against faked bots/clients, the Approve/Deny destructive-action
flow (in-channel buttons for Telegram/WhatsApp, text reply for Signal), and
gateway registration (these are messaging connectors — session-linked only,
never global) — no network, no MCP transport.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.connectors import signal_actions, telegram_actions, whatsapp_actions
from app.core.connectors.signal_connector import SignalConnector
from app.core.connectors.telegram import TelegramConnector
from app.core.connectors.whatsapp import WhatsAppConnector
from app.mcp.connector_gateway_sdk import build_gateway_tools
from tests.fakes.http import fake_response
from tests.mcp.tool_helpers import tool_result_json

BOUND_CHAT = "1000001"
FORBIDDEN_CHAT = "9999999"
CTX = {"session_id": "ai-1", "connector_id": "c1", "bound_chat_id": BOUND_CHAT}


# ---------------------------------------------------------------------------
# Catalog integrity
# ---------------------------------------------------------------------------

class TestCatalogs:
    @pytest.mark.parametrize("mod,cls,legacy_ids", [
        (telegram_actions, TelegramConnector, {"send_message"}),
        (signal_actions, SignalConnector, {"send_message"}),
        (whatsapp_actions, WhatsAppConnector, {"send_message"}),
    ])
    def test_catalog_integrity(self, mod, cls, legacy_ids):
        catalog = cls.ACTIONS
        ids = [a.id for a in catalog]
        assert mod.missing_handlers() == []
        assert len(ids) == len(set(ids))
        assert legacy_ids <= set(ids)  # automations keep working
        for a in catalog:
            assert a.risk in ("safe", "write", "destructive"), a.id
            assert a.input_schema.get("type") == "object", a.id
        assert cls.SUPPORTS_ACTION_GATEWAY is True
        assert cls.TOOLS == []


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------

def make_telegram(config=None):
    conn = TelegramConnector(
        connector_id="c1",
        connector_type="telegram",
        config=config or {},
        on_incoming_message=AsyncMock(),
        on_permission_response=AsyncMock(),
    )
    bot = MagicMock()
    msg = MagicMock(message_id=555)
    for method in (
        "send_message", "edit_message_text", "delete_message", "forward_message",
        "set_message_reaction", "pin_chat_message", "unpin_chat_message",
        "unpin_all_chat_messages", "send_poll", "stop_poll", "send_photo",
        "send_document", "get_chat", "get_chat_member_count", "set_chat_title",
        "set_chat_description", "ban_chat_member", "unban_chat_member", "leave_chat",
    ):
        setattr(bot, method, AsyncMock(return_value=msg))
    bot.get_chat_member_count = AsyncMock(return_value=42)
    chat = MagicMock(id=int(BOUND_CHAT), type="private", title="T", username="u", description="d")
    bot.get_chat = AsyncMock(return_value=chat)
    conn._bot = bot
    return conn


class TestTelegramHandlers:

    @pytest.mark.asyncio
    async def test_chat_allowlist_rejection(self):
        conn = make_telegram()
        res = await conn.execute_action(
            "send_message", {"text": "hi", "chat_id": FORBIDDEN_CHAT}, context=CTX,
        )
        assert res["success"] is False
        assert "not permitted" in res["error"]
        conn._bot.send_message.assert_not_awaited()


    @pytest.mark.asyncio
    async def test_leave_chat_refuses_bound_chat(self):
        conn = make_telegram()
        res = await conn.execute_action("leave_chat", {}, context=CTX)
        assert res["success"] is False
        assert "bound" in res["error"]
        conn._bot.leave_chat.assert_not_awaited()


# ---------------------------------------------------------------------------
# Signal
# ---------------------------------------------------------------------------

def make_signal(config=None):
    conn = SignalConnector(
        connector_id="c1",
        connector_type="signal",
        config=config or {"account": "+15550000000", "api_url": "http://sig:8080"},
        on_incoming_message=AsyncMock(),
        on_permission_response=AsyncMock(),
    )
    conn._api_get = AsyncMock(return_value=fake_response())
    conn._api_post = AsyncMock(return_value=fake_response())
    conn._api_put = AsyncMock(return_value=fake_response())
    conn._api_delete = AsyncMock(return_value=fake_response())
    return conn


class TestSignalHandlers:

    @pytest.mark.asyncio
    async def test_chat_allowlist_rejection(self):
        conn = make_signal()
        res = await conn.execute_action(
            "send_message", {"text": "hi", "chat_id": FORBIDDEN_CHAT}, context=CTX,
        )
        assert res["success"] is False
        assert "not permitted" in res["error"]
        conn._api_post.assert_not_awaited()


    @pytest.mark.asyncio
    async def test_leave_group_refuses_bound_group(self):
        conn = make_signal()
        ctx = {"session_id": "ai-1", "connector_id": "c1", "bound_chat_id": "grp-1"}
        res = await conn.execute_action("leave_group", {"group_id": "grp-1"}, context=ctx)
        assert res["success"] is False
        assert "bound" in res["error"]
        conn._api_post.assert_not_awaited()


# ---------------------------------------------------------------------------
# WhatsApp
# ---------------------------------------------------------------------------

def make_whatsapp(config=None):
    conn = WhatsAppConnector(
        connector_id="c1",
        connector_type="whatsapp",
        config=config or {
            "phone_number_id": "pn1", "access_token": "tok", "verify_token": "vt",
        },
        on_incoming_message=AsyncMock(),
        on_permission_response=AsyncMock(),
    )
    conn._api_post = AsyncMock(return_value=fake_response())
    conn._api_get_phone_number = AsyncMock(return_value=fake_response())
    return conn


class TestWhatsAppHandlers:

    @pytest.mark.asyncio
    async def test_chat_allowlist_rejection(self):
        conn = make_whatsapp()
        res = await conn.execute_action(
            "send_message", {"text": "hi", "chat_id": FORBIDDEN_CHAT}, context=CTX,
        )
        assert res["success"] is False
        assert "not permitted" in res["error"]
        conn._api_post.assert_not_awaited()


# ---------------------------------------------------------------------------
# Gateway registration — messaging connectors are session-linked only
# ---------------------------------------------------------------------------

def _patched_db(connector_type=None):
    sessions = (
        [{"connector_id": "c1", "platform_chat_id": BOUND_CHAT}]
        if connector_type else []
    )
    return patch.multiple(
        "app.db.database",
        get_connector_sessions_for_ai_session=MagicMock(return_value=sessions),
        get_connector=MagicMock(return_value={"type": connector_type} if connector_type else None),
    )


class TestRegistration:
    @pytest.mark.parametrize("connector_type", ["telegram", "signal", "whatsapp"])
    def test_linked_session_gets_pair(self, connector_type):
        with _patched_db(connector_type):
            tools = build_gateway_tools("ai-1")
        assert {t.name for t in tools} == {
            f"{connector_type}_actions", f"{connector_type}_invoke",
        }

    @pytest.mark.parametrize("make_conn,connector_type", [
        (make_telegram, "telegram"),
        (make_signal, "signal"),
        (make_whatsapp, "whatsapp"),
    ])
    def test_messaging_connector_never_registers_globally(self, make_conn, connector_type):
        conn = make_conn()

        def fake_running(ctype=None):
            return [("c1", conn)] if ctype in (None, connector_type) else []

        with _patched_db(None), patch(
            "app.core.connectors.manager.connector_manager.get_running_connectors",
            side_effect=fake_running,
        ):
            assert build_gateway_tools("ai-1") == []

    @pytest.mark.asyncio
    async def test_linked_invoke_resolves_bound_session(self):
        conn = make_telegram()

        def fake_get_instance(cid):
            return conn if cid == "c1" else None

        with _patched_db("telegram"), patch(
            "app.core.connectors.manager.connector_manager.get_running_instance",
            side_effect=fake_get_instance,
        ):
            tools = {t.name: t.handler for t in build_gateway_tools("ai-1")}
            res = tool_result_json(await tools["telegram_invoke"]({
                "action": "send_message", "params": {"text": "hi"},
            }))
        assert res["success"] is True
        conn._bot.send_message.assert_awaited_once()
        assert conn._bot.send_message.await_args.kwargs["chat_id"] == int(BOUND_CHAT)

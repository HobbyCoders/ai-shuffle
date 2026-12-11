"""TelegramConnector — Telegram bot integration via aiogram."""

import asyncio
import json
import logging
import uuid
from typing import Any, Dict, List, Optional, Tuple

from app.core.connectors.base import (
    ActionDef,
    BaseConnector,
    ConnectorCapabilities,
    ConnectorStatus,
    IncomingMessage,
    OutgoingMessage,
    PermissionPrompt,
    IncomingMessageCallback,
    PermissionResponseCallback,
    TriggerDef,
    chunk_text,
)
from app.core.connectors import telegram_actions

logger = logging.getLogger(__name__)

from importlib.util import find_spec

AIOGRAM_AVAILABLE = find_spec("aiogram") is not None

#: Any of these set means the text was not typed by the sender: a forward
#: (current and older Bot API fields), a channel's automatic forward, or an
#: inline bot's message sent from the sender's account.
_NOT_TYPED_FIELDS = ("forward_origin", "forward_from", "forward_from_chat", "forward_sender_name",
                     "forward_date", "is_automatic_forward", "via_bot")


class TelegramConnector(BaseConnector):
    """
    Connector for Telegram using the aiogram async framework.

    Config keys:
        bot_token (str): Telegram bot API token.
        allowed_chat_ids (list[str], optional): If set, only messages from
            these chat IDs will be processed.
    """

    MAX_MESSAGE_LENGTH = 4096
    CAPABILITIES = ConnectorCapabilities(
        typing_indicator=True, reactions=True, buttons=True,
        rich_text=True, file_upload=True,
    )

    TRIGGERS = [
        TriggerDef(
            id="message_received",
            name="Message Received",
            description="Fires when a new message is received",
            payload_schema={
                "type": "object",
                "properties": {
                    "platform_chat_id": {"type": "string"},
                    "platform_user_id": {"type": "string"},
                    "platform_user_name": {"type": "string"},
                    "text": {"type": "string"},
                },
            },
        ),
        TriggerDef(
            id="command_received",
            name="Command Received",
            description="Fires when a bot command is received",
            payload_schema={
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "args": {"type": "string"},
                    "platform_chat_id": {"type": "string"},
                    "platform_user_id": {"type": "string"},
                },
            },
        ),
    ]

    # Full declarative action catalog (see telegram_actions.py). Exposed to
    # the AI through the generic telegram_actions/telegram_invoke gateway
    # tool pair.
    ACTIONS = telegram_actions.TELEGRAM_ACTIONS

    # No per-tool MCP registration: the action gateway replaces the legacy
    # globally-exposed `telegram_send` tool.
    TOOLS: List[Any] = []

    SUPPORTS_ACTION_GATEWAY = True

    def __init__(
        self,
        connector_id: str,
        connector_type: str,
        config: Dict[str, Any],
        on_incoming_message: IncomingMessageCallback,
        on_permission_response: PermissionResponseCallback,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            connector_id, connector_type, config,
            on_incoming_message, on_permission_response,
            **kwargs,
        )
        self._bot: Optional[Any] = None
        self._dp: Optional[Any] = None
        self._permission_sessions: Dict[str, str] = {}  # request_id -> session_id
        self._pending_action_approvals: Dict[str, asyncio.Future] = {}  # request_id -> Future[bool]
        self._chat_tasks: set[asyncio.Task[None]] = set()
        self._stopping = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    _SDK_AVAILABLE = AIOGRAM_AVAILABLE
    _SDK_NAME = "aiogram"
    MAX_CHAT_TASKS = 32

    async def _do_connect(self) -> None:
        """Start the Telegram bot and begin polling for updates."""
        from aiogram import Bot, Dispatcher

        self._stopping = False
        token = self.config["bot_token"]

        self._bot = Bot(token=token)
        self._dp = Dispatcher()

        # Register handlers
        self._dp.message.register(self._handle_message)
        self._dp.callback_query.register(self._handle_callback_query)

        self._task = asyncio.create_task(self._run_polling())

    async def _run_polling(self) -> None:
        """Background task that runs the aiogram polling loop."""
        try:
            # aiogram advances getUpdates.offset after each yielded update.
            # Await ingress before requesting/acknowledging the next batch.
            await self._dp.start_polling(self._bot, handle_as_tasks=False)
        except asyncio.CancelledError:
            logger.info("TelegramConnector %s polling cancelled", self.connector_id)
        except Exception as exc:
            self._status = ConnectorStatus.ERROR
            self._status_message = str(exc)
            logger.exception("TelegramConnector %s polling error", self.connector_id)
            try:
                from app.db import database
                from app.db.async_database import run_sync
                await run_sync(database.update_connector_status, self.connector_id, "error", error=str(exc))
            except Exception:
                logger.debug("Failed to update DB status after polling error", exc_info=True)

    async def disconnect(self) -> None:
        """Cancel tracked chat execution, stop polling and close the bot session."""
        self._stopping = True
        tasks = tuple(self._chat_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        try:
            if self._dp is not None:
                await self._dp.stop_polling()
            if self._bot is not None:
                await self._bot.session.close()
            if self._task is not None and not self._task.done():
                self._task.cancel()
                try:
                    await self._task
                except asyncio.CancelledError:
                    pass
        except Exception as exc:
            logger.warning("Error during TelegramConnector disconnect: %s", exc)
        finally:
            self._status = ConnectorStatus.DISCONNECTED
            self._status_message = None
            logger.info("TelegramConnector %s disconnected", self.connector_id)

    # ------------------------------------------------------------------
    # Incoming handlers
    # ------------------------------------------------------------------

    async def _handle_message(self, message: Any) -> None:
        """Commit ingress before allowing aiogram to advance its update offset."""
        chat_id = str(message.chat.id)
        if not self._chat_allowed(chat_id):
            logger.debug("Ignoring message from non-allowed chat %s", chat_id)
            return
        user = message.from_user
        msg = IncomingMessage(
            connector_id=self.connector_id,
            platform_chat_id=chat_id,
            platform_user_id=str(user.id) if user else "unknown",
            platform_user_name=user.full_name if user else "Unknown",
            text=message.text or "",
            platform_message_id=str(message.message_id),
            # "forwarded": words the owner did not type himself (a forward, or
            # an inline bot's text sent in his name), which can never decide
            # an approval in the agent's chat (app.core.agent_chat).
            metadata={"chat_type": message.chat.type, "forwarded": any(
                getattr(message, field, None) for field in _NOT_TYPED_FIELDS)},
        )
        await self.emit_durable_trigger("watch_message_received", {
            "message_id": chat_id + ":" + str(message.message_id),
            "platform_chat_id": chat_id,
            "platform_user_id": msg.platform_user_id,
            "platform_user_name": msg.platform_user_name,
            "text": msg.text,
        })
        if self._stopping:
            return
        if len(self._chat_tasks) >= self.MAX_CHAT_TASKS:
            # Never wait for a chat slot here: its turn may need an approval
            # arriving on this same sequential polling loop.
            logger.warning("Telegram chat capacity reached for %s", self.connector_id)
            try:
                await asyncio.wait_for(self.send_message(OutgoingMessage(
                    platform_chat_id=chat_id,
                    text="Too many chats are running. Please try again after one finishes.",
                )), timeout=5)
            except Exception:
                logger.exception("Could not send Telegram chat capacity notice")
            return
        task = asyncio.create_task(self._dispatch_chat(msg), name="telegram-chat")
        self._chat_tasks.add(task)
        task.add_done_callback(self._chat_tasks.discard)

    async def _dispatch_chat(self, message: IncomingMessage) -> None:
        """Keep polling free for approvals while a journaled message runs a turn."""
        try:
            await self._on_incoming_message(message)
        except Exception:
            logger.exception("Error handling journaled Telegram message")

    def _chat_allowed(self, chat_id: Optional[str]) -> bool:
        """True when ``chat_id`` passes the connector's allowlist (if any)."""
        allowed = self.config.get("allowed_chat_ids")
        if not allowed:
            return True
        return chat_id is not None and chat_id in [str(cid) for cid in allowed]

    async def _handle_callback_query(self, callback_query: Any) -> None:
        """Handle inline-keyboard button presses (permission responses)."""
        try:
            data = callback_query.data or ""

            # A button press is a separate update from the message that carried
            # it: re-check the allowlist, or anyone who can reach the button
            # (a forwarded message, a group member) could approve tool calls.
            if data.startswith(("actreq:", "perm:")):
                message = getattr(callback_query, "message", None)
                chat = getattr(message, "chat", None)
                user = getattr(callback_query, "from_user", None)
                chat_id = getattr(chat, "id", None)
                if chat_id is None:
                    chat_id = getattr(user, "id", None)
                if not self._chat_allowed(str(chat_id) if chat_id is not None else None):
                    logger.warning("Ignoring Telegram approval from non-allowed chat %s", chat_id)
                    await callback_query.answer(text="Not allowed")
                    return

            # Destructive-action approval buttons (action gateway)
            if data.startswith("actreq:"):
                parts = data.split(":")
                if len(parts) == 3:
                    _, request_id, decision = parts
                    fut = self._pending_action_approvals.get(request_id)
                    if fut is not None and not fut.done():
                        fut.set_result(decision == "approve")
                    label = "Approved" if decision == "approve" else "Denied"
                    await callback_query.answer(text=f"Action {label}")
                return

            if not data.startswith("perm:"):
                return

            parts = data.split(":")
            if len(parts) != 3:
                logger.warning("Invalid callback_data format: %s", data)
                return

            _, request_id, decision = parts
            approved = decision == "approve"

            session_id = self._permission_sessions.get(request_id, "")

            await self._on_permission_response(request_id, session_id, approved)

            status_text = "Approved" if approved else "Denied"
            await callback_query.answer(text=f"Permission {status_text}")

        except Exception as exc:
            logger.exception("Error handling Telegram callback query: %s", exc)

    # ------------------------------------------------------------------
    # Outgoing
    # ------------------------------------------------------------------

    async def send_message(self, message: OutgoingMessage) -> bool:
        """Send a text message to a Telegram chat."""
        if self._bot is None:
            logger.error("Cannot send message: bot is not initialised")
            return False

        try:
            from aiogram.enums import ParseMode
            from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

            parse_mode = None
            if message.parse_mode == "markdown":
                parse_mode = ParseMode.MARKDOWN_V2

            keyboard = None
            if message.buttons:
                keyboard = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=btn["label"],
                                callback_data=btn["callback_data"],
                            )
                        ]
                        for btn in message.buttons
                    ]
                )

            chunks = chunk_text(message.text, self.MAX_MESSAGE_LENGTH)
            for i, text in enumerate(chunks):
                await self._bot.send_message(
                    chat_id=int(message.platform_chat_id),
                    text=text,
                    parse_mode=parse_mode,
                    # Only attach keyboard to the last chunk
                    reply_markup=keyboard if i == len(chunks) - 1 else None,
                )
            return True

        except Exception as exc:
            logger.exception(
                "Failed to send Telegram message to %s: %s",
                message.platform_chat_id, exc,
            )
            return False

    async def send_typing_indicator(self, platform_chat_id: str) -> None:
        """Send a 'typing' chat action."""
        if self._bot and AIOGRAM_AVAILABLE:
            try:
                await self._bot.send_chat_action(
                    chat_id=int(platform_chat_id), action="typing"
                )
            except Exception:
                logger.debug("Telegram typing indicator failed", exc_info=True)

    async def send_ack_reaction(
        self, platform_chat_id: str, platform_message_id: str
    ) -> None:
        """React with an eyes emoji to acknowledge receipt."""
        if self._bot and AIOGRAM_AVAILABLE:
            try:
                from aiogram import types

                await self._bot.set_message_reaction(
                    chat_id=int(platform_chat_id),
                    message_id=int(platform_message_id),
                    reaction=[types.ReactionTypeEmoji(emoji="\U0001F440")],
                )
            except Exception:
                # setMessageReaction requires Bot API 7.2+
                logger.debug("Telegram ack reaction failed (may need Bot API 7.2+)", exc_info=True)

    async def send_permission_prompt(
        self, platform_chat_id: str, prompt: PermissionPrompt
    ) -> bool:
        """Send an interactive permission prompt with Approve / Deny buttons."""
        if self._bot is None:
            logger.error("Cannot send permission prompt: bot is not initialised")
            return False

        try:
            from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

            # Store session mapping so we can look it up in the callback
            self._permission_sessions[prompt.request_id] = prompt.session_id

            text = (
                f"Permission Request\n\n"
                f"Tool: {prompt.tool_name}\n"
                f"Description: {prompt.description}"
            )

            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="Approve",
                            callback_data=f"perm:{prompt.request_id}:approve",
                        ),
                        InlineKeyboardButton(
                            text="Deny",
                            callback_data=f"perm:{prompt.request_id}:deny",
                        ),
                    ]
                ]
            )

            await self._bot.send_message(
                chat_id=int(platform_chat_id),
                text=text,
                reply_markup=keyboard,
            )
            return True

        except Exception as exc:
            logger.exception(
                "Failed to send Telegram permission prompt to %s: %s",
                platform_chat_id, exc,
            )
            return False

    async def send_notification(
        self, platform_chat_id: str, event_type: str, data: Dict[str, Any]
    ) -> bool:
        """Send a notification message about a system event."""
        if self._bot is None:
            logger.error("Cannot send notification: bot is not initialised")
            return False

        try:
            indicators = {
                "session.started": "\u25b6\ufe0f",
                "session.complete": "\u2705",
                "session.error": "\u274c",
                "permission.requested": "\ud83d\udd10",
            }
            icon = indicators.get(event_type, "\ud83d\udce3")

            if event_type == "session.complete":
                duration = data.get("duration_seconds", 0)
                cost = data.get("total_cost", 0)
                text = (
                    f"{icon} Session Complete\n\n"
                    f"Duration: {duration:.1f}s\n"
                    f"Cost: ${cost:.4f}"
                )
            elif event_type == "session.error":
                error_msg = data.get("error_message", "Unknown error")
                text = f"{icon} Session Error\n\n{error_msg}"
            else:
                text = f"{icon} {event_type}\n\n{data}"

            await self._bot.send_message(
                chat_id=int(platform_chat_id),
                text=text,
            )
            return True

        except Exception as exc:
            logger.exception(
                "Failed to send Telegram notification to %s: %s",
                platform_chat_id, exc,
            )
            return False

    # ------------------------------------------------------------------
    # Actions & Tools
    # ------------------------------------------------------------------

    async def execute_action(
        self,
        action_id: str,
        params: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Execute a catalog action (see telegram_actions.py)."""
        return await telegram_actions.execute(self, action_id, params, context)

    async def execute_tool(self, tool_id: str, params: Dict[str, Any]) -> Dict[str, Any]:
        """Legacy tool entry point — kept for back-compat with old callers."""
        if tool_id == "telegram_send":
            return await self.execute_action("send_message", params)
        return {"success": False, "error": f"Unknown tool: {tool_id}"}

    # ------------------------------------------------------------------
    # Action gateway hooks
    # ------------------------------------------------------------------

    def get_context_instructions(self, platform_chat_id: str) -> Optional[str]:
        return (
            "TELEGRAM TOOLS: You are a full Telegram bot participant. Call "
            "telegram_actions to discover everything you can do here "
            "(messages, reactions, pins, polls, media, chat info, group "
            "moderation) along with each action's input schema, then call "
            "telegram_invoke with {action, params} to act. Message actions "
            "work on this chat and the connector's allowed chats only. "
            "Group-admin actions (chat title/description, bans, leaving) "
            "require the bot to be an admin in that chat and will fail "
            "otherwise. Destructive actions (message deletion, bans, "
            "leaving a chat) show the user an in-channel Approve/Deny "
            "prompt before running."
        )

    async def request_action_approval(
        self,
        platform_chat_id: str,
        action: ActionDef,
        params: Dict[str, Any],
        timeout: float = 120.0,
    ) -> Tuple[bool, str]:
        """Post an inline-keyboard Approve/Deny prompt for a destructive action."""
        if self._bot is None:
            return False, "Telegram bot is not running."
        if not platform_chat_id:
            return False, "No chat available for the approval prompt."

        request_id = uuid.uuid4().hex[:12]
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending_action_approvals[request_id] = fut

        try:
            from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

            params_preview = json.dumps(params, default=str)[:900]
            text = (
                f"Destructive Action Approval\n\n"
                f"The AI wants to run {action.name} ({action.id}).\n"
                f"{params_preview}"
            )
            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="Approve",
                            callback_data=f"actreq:{request_id}:approve",
                        ),
                        InlineKeyboardButton(
                            text="Deny",
                            callback_data=f"actreq:{request_id}:deny",
                        ),
                    ]
                ]
            )
            await self._bot.send_message(
                chat_id=telegram_actions._chat_id_value(str(platform_chat_id)),
                text=text,
                reply_markup=keyboard,
            )

            try:
                approved = await asyncio.wait_for(fut, timeout=timeout)
            except asyncio.TimeoutError:
                return False, f"No approval response within {timeout:.0f}s — action cancelled."
            return (True, "Approved by user.") if approved else (False, "Denied by user.")
        except Exception as exc:
            logger.exception("Failed to run Telegram action approval flow")
            return False, f"Approval flow failed: {exc}"
        finally:
            self._pending_action_approvals.pop(request_id, None)

    # ------------------------------------------------------------------
    # Test
    # ------------------------------------------------------------------

    async def test_connection(self) -> Dict[str, Any]:
        """Validate the bot token by calling getMe."""
        if not AIOGRAM_AVAILABLE:
            return {"success": False, "message": "aiogram is not installed"}

        try:
            from aiogram import Bot

            bot = Bot(token=self.config["bot_token"])
            try:
                me = await bot.get_me()
                return {
                    "success": True,
                    "message": f"Authenticated as @{me.username}",
                }
            finally:
                await bot.session.close()
        except Exception as exc:
            return {"success": False, "message": str(exc)}

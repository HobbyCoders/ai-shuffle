"""The owner agent's linked Telegram chat: a second window onto its conversation.

Issue #2261, phase 3. The owner sends ``/agent`` to his Telegram bot from one
of his own accounts and that private chat is linked to the agent:

- **Out:** every post the agent makes (``agent_posts``, never the transcript)
  is sent there once, after it is posted in the conversation. A post held for
  quiet hours goes when its release posts it.
- **In:** a message he sends there is a turn in the agent's conversation,
  and the agent's reply to it is sent back to the chat.
- **Everyone else** who messages a linked bot, and anyone but the owner who
  sends ``/agent``, gets :data:`STRANGER_LINE` and nothing more: never a turn,
  never stored, at most once per :data:`STRANGER_QUIET` per sender.

Who the owner is: only the connector's verified sender
(``connector_service.sender_is_owner``: the platform's immutable user id,
saved by the owner on the connector), read fresh on every message, never a
name or anything in the text. Linking also needs a private chat (Telegram
``chat.type`` ``private``, whose chat id is the sender's own id), the
connector running on this worker and this worker holding the active agent.
A group chat is never linked. ``/agent off`` unlinks; retiring the agent (or
an account merge setting it aside) unlinks on the next pass.

The turn an owner message starts is NOT the owner typing in the app:
- its source is ``connector`` (:data:`SOURCE`), which is not one of the app's
  owner entry sources (``turns.OWNER_ENTRY_SOURCES``) and never carries
  ``person_entered``, so whatever needs the owner's own typing in the app
  (``DecideAction``) refuses it;
- it is stamped with the caller ``unknown`` (``session_modes.CALLER_KEY``),
  which keeps the app's owner chat ceiling on both lanes
  (``session_modes.owner_workspace_chat`` is False): no shell and no file
  changes; file reads only inside registered projects, and the coordination
  tools wait for the owner's yes in the app;
- the ``connector`` source pins its permission mode to Ask
  (``turn_manager``). A forwarded or quoted message is only text in it.

Exactly once: posts and replies go through ``agent_chat_outbox``, one row
per message per linked chat, sent in order by :func:`run_once` (the watch
manager loop's pass) and marked sent as soon as Telegram accepts it. A
restart re-sends nothing that was marked and loses nothing that was not.
The one window no app can close is a crash after Telegram accepted a
message and before the mark commits: that message is sent again (a
duplicate rather than a loss). A repeated delivery of the same Telegram
message is claimed once (``agent_chat_inbound``) and is one turn. A
message Telegram refuses :data:`MAX_ATTEMPTS` times, or one still waiting
after ``store.STALE_AFTER`` (the connector stopped), is given up and logged:
the chat is a live window, and everything stays in the app.

A post changed after it was mirrored (files attached, text updated) is not
sent again. A task's progress line is mirrored once, when it is done.

Attachments and voice notes are refused with a sentence for now.

Approving by reply (the approval part, after the outbox): each action waiting
on the owner is sent to the chat, once its post is posted, as its own
message(s) showing the summary, the reason, every field of its card and its
four-digit code (the code the app card shows). A long one is split into
numbered parts, never cut. ``agent_chat_shown`` keeps, per chat, which
version (``payload_hash``) went under which code. The owner replies ``send
4821`` or ``skip 4821`` (``done``/``dismiss`` for a hand-off he must do
himself); that calls ``agent_actions.decide(..., via="chat_app",
expected_hash=<the hash that chat was shown>)``, so a version the chat was not
shown is never approved: a changed or replaced action is shown again with its
code instead. Only the message's own text counts, and only when it starts with
the command: the reply comes from the verified owner in his linked chat (the
rest of this module), is claimed once by its message id (a repeated delivery
decides once), and is refused when forwarded, carrying an attachment, missing
its id, or carrying more words after the code (an edit: the owner tells the
agent the change, which makes a replacement with a new code). A bare "send
it" never approves. ``yes 4821``/``no 4821`` stay the connector's permission
replies and go to them first; action codes are drawn apart from those
(``app.db.agent_actions._draw_code``).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from datetime import timedelta
from typing import Any

from app.db import agent_chat as store
from app.db.async_database import run_sync
from app.db.event_blocks import DamagedBlockError

logger = logging.getLogger(__name__)

#: The only connector type that can be linked.
CONNECTOR_TYPE = "telegram"
#: The turn source of an owner message from the linked chat (see the module doc).
SOURCE = "connector"
LINK_COMMAND = "/agent"
UNLINK_ARGS = frozenset({"off", "stop", "unlink"})

STRANGER_LINE = "This chat takes messages only from its owner."
GROUP_REFUSAL = ("A group chat can't be linked to your agent. Send /agent to the bot "
                 "in your private chat with it.")
NO_AGENT = "You don't have an agent yet. Start it in the app, then send /agent again."
ATTACHMENT_REFUSAL = ("Photos, files and voice notes can't reach the agent from here yet. "
                      "Send it as text, or use the app.")
NO_MESSAGE_ID = ("Telegram didn't identify that message, so it wasn't sent to the agent "
                 "(it couldn't be told from a repeat). Send it again.")
NOT_LINKED = "This chat isn't linked to your agent. Send /agent to link it."
BUSY = "Couldn't pass that to the agent just now. Send it again in a moment."
REFUSED = "The agent can't take messages right now. Open the app to see why."
RETIRED_NOTICE = "Your agent was retired, so this chat is no longer linked to it."
EMPTY_REPLY = "The agent finished without a written reply. The details are in the app."
UNREADABLE_REPLY = "The agent's reply can't be read: the stored chat is damaged. The app's log says where."
FAILED_REPLY = "The agent couldn't answer that. The details are in the app."
STOPPED_REPLY = "The agent was stopped before it answered."
CUT = "\n\n… The rest is in the app."

# Approving by reply: what the chat is told (one sentence each).
NO_ID_APPROVAL = ("Telegram didn't identify that message, so nothing was decided "
                  "(it couldn't be told from a repeat); send it again.")
FORWARDED_APPROVAL = "A forwarded message can't decide anything; type the reply yourself."
#: The connector runtime predates the forwarded flag, so a forward can't be told apart.
UPDATE_PLUGIN = ("Nothing was decided, because the Telegram plugin needs an update before replies here "
                 "can decide: update it in Plugins, and decide in the app meanwhile.")
ATTACHMENT_APPROVAL = ("Nothing was decided, because a reply that decides has to be text on its own; "
                       "send it again without the attachment.")
EDIT_REFUSAL = ("Nothing was decided, because changes can't be made by reply: tell the agent the change "
                "(it makes a new version with a new code), or reply {verb} {code} with nothing after it.")
NO_SUCH_CODE = "Nothing has code {code}; check the code on the card."
NOT_SHOWN = ("Nothing was decided, because #{code} hasn't been shown in this chat yet; it comes here "
             "once it's posted, so read it and then reply.")
CHANGED = ("Nothing was sent, because #{code} changed after it was shown here; read the new version "
           "that follows, then reply again.")
GIVEN_UP = ("Nothing was decided, because #{code} couldn't be shown in this chat (Telegram "
            "didn't take it in time); decide it in the app.")
REPLACED = ("Nothing was sent, because #{code} was replaced by a newer version, #{new}; read #{new} "
            "here first, then reply send {new}.")
REPLACED_UNPOSTED = ("Nothing was sent, because #{code} was replaced by a newer version, which comes "
                     "here once it's posted.")
REPLACED_DECIDED = ("Nothing was sent, because #{code} was replaced by a newer version, #{new}, which "
                    "was already decided. {already}")
REPLACED_ENDED = ("Nothing was sent, because #{code} was replaced by a newer version, #{new}, which is "
                  "no longer waiting; see it in the app.")
REPLACED_GIVEN_UP = ("Nothing was sent, because #{code} was replaced by a newer version, #{new}, which "
                     "couldn't be shown in this chat; decide it in the app.")
DECIDE_FAILED = "Couldn't record that just now, so nothing was decided; send it again in a moment."
YES_NO_HINT = ("Nothing was approved: for #{code} reply send {code} or skip {code} "
               "(yes and no answer only permission questions).")
DECIDED = {
    "approve": "Approved #{code}: the app sends exactly what was shown here.",
    "skip": "Skipped #{code}; nothing was sent.",
    "done": "Marked #{code} done.",
    "dismiss": "Dismissed #{code}.",
}

#: One stranger hears :data:`STRANGER_LINE` at most once in this long.
STRANGER_QUIET = 600.0
#: And a connector sends at most this many such lines a minute in all.
STRANGER_LINES_PER_MINUTE = 10
#: Telegram's limit for one message, in UTF-16 code units.
TELEGRAM_LIMIT = 4096
#: The longest a pass waits for one send before treating it as failed.
SEND_TIMEOUT_SECONDS = 20.0
#: How long a turn's reply waiter wakes the pass for (the pass checks anyway).
REPLY_WAIT_SECONDS = 3600.0
#: Sends of one message before it is given up (marked ``failed``), so one
#: message Telegram never takes cannot hold back the chat. With the backoff
#: (15 s doubling), the last try is about 8 minutes after the first. A refusal is not told apart from a passing outage
#: (the connector reports only that a send failed), so the link is kept:
#: if the owner blocked the bot, each later message is given up the same way
#: until he unblocks it or sends ``/agent off``.
MAX_ATTEMPTS = 6
_MAX_BACKOFF = timedelta(minutes=10)

_told: dict[tuple[str, str], float] = {}
_lines: dict[str, deque[float]] = {}
_waiters: set[asyncio.Task[Any]] = set()


# ---------------------------------------------------------------------------
# Small rules
# ---------------------------------------------------------------------------

def command(text: str | None) -> tuple[str | None, str]:
    """``("/agent", "off")`` for ``/agent off`` (also ``/agent@SomeBot off``); else ``(None, "")``."""
    words = str(text or "").strip().split(None, 1)
    if not words or not words[0].startswith("/"):
        return None, ""
    name = words[0].split("@", 1)[0].lower()
    return name, (words[1].strip().lower() if len(words) > 1 else "")


def fit(text: str, limit: int = TELEGRAM_LIMIT) -> str:
    """``text`` cut to ``limit`` UTF-16 units, ending with :data:`CUT` when cut."""
    def units(value: str) -> int:
        return len(value.encode("utf-16-le", errors="surrogatepass")) // 2

    if units(text) <= limit:
        return text
    room = limit - units(CUT)
    out, used = [], 0
    for char in text:
        width = units(char)
        if used + width > room:
            break
        out.append(char)
        used += width
    return "".join(out).rstrip() + CUT


def _private(message: Any) -> bool:
    """A one-to-one chat with the sender: Telegram's ``private`` type, whose id is the sender's."""
    chat_type = (getattr(message, "metadata", None) or {}).get("chat_type")
    return chat_type == "private" and str(message.platform_chat_id) == str(message.platform_user_id)


def _may_tell_stranger(connector_id: str, sender: str, now: float | None = None) -> bool:
    """Whether a stranger may hear the line now; records it when so."""
    now = time.monotonic() if now is None else now
    key = (connector_id, sender)
    if now - _told.get(key, -STRANGER_QUIET) < STRANGER_QUIET:
        return False
    recent = _lines.setdefault(connector_id, deque())
    while recent and now - recent[0] >= 60.0:
        recent.popleft()
    if len(recent) >= STRANGER_LINES_PER_MINUTE:
        return False
    recent.append(now)
    if len(_told) > 4096:
        for stale in [k for k, at in _told.items() if now - at >= STRANGER_QUIET]:
            del _told[stale]
    _told[key] = now
    return True


# ---------------------------------------------------------------------------
# Inbound: one entry point, called by the connector manager for every message
# ---------------------------------------------------------------------------

PASS = "pass"          # Not ours: the connector's ordinary path handles it.
DROP = "drop"          # Ours, nothing to say (a check could not be made).
STRANGER = "stranger"  # Anyone but the owner on a linked bot, or sending /agent.
SAY = "say"            # Answer with ``text`` (link, unlink, refusals).
OWNER = "owner"        # The verified owner in his linked chat.


HERE = "here"            # A Telegram connector this worker owns.
GONE = "gone"            # Deleted, or no longer a Telegram connector.
ELSEWHERE = "elsewhere"  # Another worker owns it.


def connector_place(connector_id: str) -> str:
    """Where the connector is: :data:`HERE`, :data:`GONE` or :data:`ELSEWHERE` (blocking).

    The one check a message (:func:`_route`) and a pass (:func:`_plan`)
    both make, so they never disagree about a connector.
    """
    from app.db import database
    from app.network import ownership

    row = database.get_connector(connector_id)
    if not row or row.get("type") != CONNECTOR_TYPE:
        return GONE
    if ownership.enrolled() and not ownership.owns(row):
        return ELSEWHERE
    return HERE


def _route(message: Any) -> dict[str, Any]:
    """Decide what a message is (blocking). The link command is carried out here."""
    from app.core import owner_agent
    from app.core.connector_service import sender_is_owner

    if connector_place(message.connector_id) != HERE:
        return {"kind": PASS}  # Not this worker's Telegram connector: the manager's to handle.
    owner = sender_is_owner(message.connector_id, message.platform_user_id)
    name, arg = command(message.text)
    active = owner_agent.local_active()
    link = store.get_link(message.connector_id, message.platform_chat_id)
    if link is not None and (active is None or active["id"] != link["agent_id"]):
        store.unlink(link["id"])  # Its agent was retired or set aside.
        link = None
    if link is not None and owner and str(message.platform_user_id) == link["platform_user_id"]:
        return {"kind": OWNER, "link": link, "agent": active}
    if name == LINK_COMMAND:
        if not owner:
            return {"kind": STRANGER}
        if arg in UNLINK_ARGS:
            return {"kind": SAY, "text": NOT_LINKED, "claim": True}
        return {"kind": SAY, "text": _link(message, active), "claim": True}
    if active is not None and store.connector_linked(message.connector_id):
        if owner:
            return {"kind": SAY, "text": _elsewhere(active), "claim": True}
        return {"kind": STRANGER}
    return {"kind": PASS}


def _elsewhere(agent: dict[str, Any]) -> str:
    return (f"This bot is linked to {agent.get('name') or 'your agent'} in your private chat "
            "with it. Write there.")


def _link(message: Any, agent: dict[str, Any] | None) -> str:
    """Link the owner's private chat to the agent held here (blocking); the line to send."""
    from app.core import owner_agent, watch_placement

    if not _private(message):
        return GROUP_REFUSAL
    if agent is None:
        remote = owner_agent.remote_active()
        if remote is None:
            return NO_AGENT
        label = watch_placement.label(remote["placement_device_id"])
        return (f"Your agent runs on {label}. Run this Telegram connector on {label}, "
                "then send /agent again.")
    _row, created = store.link(agent["id"], message.connector_id, str(message.platform_chat_id),
                               str(message.platform_user_id))
    name = agent.get("name") or "your agent"
    if not created:
        return f"This chat is already linked to {name}."
    logger.info("Agent %s linked to chat %s of connector %s", agent["id"],
                message.platform_chat_id, message.connector_id)
    return (f"Linked. {name}'s posts now show up here, and what you send here goes to {name}. "
            "Send /agent off to stop.")


async def intercept(message: Any, place: Any = None) -> bool:
    """Handle ``message`` if it belongs to the agent's chat; True when it did.

    Called by ``ConnectorManager.handle_incoming_message`` for every message,
    before tool-approval replies and before the connector's own API-user
    path; False hands the message back to them. ``place`` is the chat's
    position in the manager's per-chat queue, taken on arrival: an owner
    message waits for it, so his messages become turns in the order sent,
    and is decided again after the wait. Never raises.
    """
    from app.core.connectors.manager import connector_manager

    instance = connector_manager.get_running_instance(message.connector_id)
    if instance is None or getattr(instance, "connector_type", None) != CONNECTOR_TYPE:
        return False
    route = await _decide(message)
    if route["kind"] == OWNER and _permission_reply(message):
        # "yes 1234" answering a permission request is answered now, never
        # behind the chat: the turn holding the chat may be the one waiting
        # for it. Only a code that is one of this chat's actions waits.
        if await _yes_no_hint_or_none(route["link"], message.text) is None:
            from app.core import connector_permissions

            if await connector_permissions.answer_from_chat(message):
                return True
    if route["kind"] == OWNER and place is not None:
        await place
        # Decided again once the messages before it have run: one of them may
        # have unlinked the chat (/agent off), or the agent may have been
        # retired or the owner's id removed while this one waited. What it
        # is now is what counts, never what it was on arrival.
        route = await _decide(message)
    kind = route["kind"]
    if kind == DROP:
        return True
    if kind == PASS:
        return False
    if kind == STRANGER:
        if _may_tell_stranger(message.connector_id, str(message.platform_user_id or "")):
            await _say(instance, message.platform_chat_id, STRANGER_LINE)
        return True
    if kind == OWNER and _permission_reply(message):
        # Only a code that is an action's here gets the reply to send; any
        # other goes on below as the owner's message. A linked chat's owner
        # message never goes back to the connector's API-user path.
        hint = await _yes_no_hint_or_none(route["link"], message.text)
        if hint is not None:
            if await _claim(message, route["link"]["id"]):
                await _say(instance, message.platform_chat_id, hint)
            return True
    try:
        if kind == SAY:
            # Not queued behind the chat: a link is never a turn, and an
            # API-user turn still running in this chat may hold it for long.
            if await _claim(message, None):
                await _say(instance, message.platform_chat_id, route["text"])
            return True
        await _owner_message(instance, route["link"], route["agent"], message)
    except Exception:  # noqa: BLE001 - one message's failure never breaks the chat
        logger.warning("Agent chat message failed", exc_info=True)
    return True


async def _decide(message: Any) -> dict[str, Any]:
    """:func:`_route` off the loop; :data:`DROP` when the check itself failed."""
    try:
        return await run_sync(_route, message)
    except Exception:  # noqa: BLE001 - fail closed: nothing reaches a model unchecked
        logger.warning("Agent chat could not check a message; dropped", exc_info=True)
        return {"kind": DROP}


async def _claim(message: Any, link_id: str | None) -> bool:
    """Claim the owner's message once; False for a repeat (told nothing)."""
    message_id = str(message.platform_message_id or "").strip()
    if not message_id:
        return True  # Nothing to tell a repeat by; the caller decides.
    return await run_sync(store.claim_message, message.connector_id,
                          str(message.platform_chat_id), message_id, link_id)


async def _owner_message(instance: Any, link: dict[str, Any], agent: dict[str, Any],
                         message: Any) -> None:
    """The owner's message in his linked chat: a command, a refusal or a turn."""
    chat = str(message.platform_chat_id)
    message_id = str(message.platform_message_id or "").strip()
    if not message_id:
        await _say(instance, chat, NO_ID_APPROVAL if approval(message.text) else NO_MESSAGE_ID)
        return
    if not await _claim(message, link["id"]):
        return  # A repeated delivery: it was handled the first time.
    reply = await _command_reply(link, agent, message)
    if reply is not None:
        await _say(instance, chat, reply)
        return
    if message.attachments or not str(message.text or "").strip():
        # Telegram passes a photo, file or voice note with no text.
        await _say(instance, chat, ATTACHMENT_REFUSAL)
        return
    try:
        # The turn's command id is recorded on the claim first, so a pass can
        # find the turn even if this stops between submitting and recording it.
        await run_sync(store.set_command, message.connector_id, chat, message_id,
                       command_id(message.connector_id, chat, message_id))
        turn_id = await _submit(agent, message)
    except Exception:  # noqa: BLE001 - the claim is released, so a repeat can try again
        logger.warning("Agent chat could not start a turn", exc_info=True)
        await run_sync(store.release_message, message.connector_id, chat, message_id)
        await _say(instance, chat, BUSY)
        return
    if not turn_id:
        # No turn will ever carry the id: nothing for a pass to look for.
        await run_sync(store.set_command, message.connector_id, chat, message_id, None)
        await _say(instance, chat, REFUSED)
        return
    await run_sync(store.set_turn, message.connector_id, chat, message_id, turn_id)
    _wake_when_settled(turn_id)


async def _command_reply(link: dict[str, Any], agent: dict[str, Any], message: Any) -> str | None:
    """What a command in the linked chat answers, or None when the message is not one.

    Commands are handled here, before a message becomes a turn, after the
    message was claimed: ``send 4821`` and ``skip 4821`` (approving by reply)
    and ``/agent``.
    """
    parsed = approval(message.text)
    if parsed is not None:
        return await _approval_reply(link, agent, message, parsed)
    name, arg = command(message.text)
    if name == LINK_COMMAND:
        if arg in UNLINK_ARGS:
            await run_sync(store.unlink, link["id"])
            logger.info("Agent chat %s unlinked by the owner", link["id"])
            return (f"Unlinked. This chat no longer gets {agent.get('name') or 'your agent'}'s posts. "
                    "Send /agent to link it again.")
        return f"This chat is already linked to {agent.get('name') or 'your agent'}."
    if name in ("/start", "/help"):
        return (f"This chat is linked to {agent.get('name') or 'your agent'}: its posts show up here "
                "and what you send goes to it. Send /agent off to unlink.")
    return None


def command_id(connector_id: str, platform_chat_id: str, message_id: str) -> str:
    """The ``command_id`` of the turn one inbound message starts: the same on every try."""
    return f"agent-chat:{connector_id}:{platform_chat_id}:{message_id}"


async def _submit(agent: dict[str, Any], message: Any) -> str | None:
    """Enqueue the owner's message as a turn in the agent's conversation."""
    from app.core import owner_agent, turn_manager
    from app.core.session_modes import CALLER_KEY, CALLER_UNKNOWN
    from app.db import database

    session_id, created = await run_sync(owner_agent.ensure_conversation, agent)
    if not session_id:
        return None
    if created:
        await owner_agent._broadcast_created(session_id)
    session = await run_sync(database.get_session, session_id)
    return await turn_manager.submit_async(
        session_id,
        SOURCE,
        prompt=str(message.text),
        profile_id=(session or {}).get("profile_id") or agent.get("profile_id"),
        # Not the authenticated owner in the app: the chat ceiling.
        overrides={CALLER_KEY: CALLER_UNKNOWN},
        command_id=command_id(message.connector_id, str(message.platform_chat_id),
                              str(message.platform_message_id)),
        payload={
            "connector_sender": {
                "connector_id": message.connector_id,
                "platform_user_id": str(message.platform_user_id),
            },
            "agent_chat": {"chat": str(message.platform_chat_id),
                           "message_id": str(message.platform_message_id)},
        },
    )


def _wake_when_settled(turn_id: str) -> None:
    """Wake the pass as soon as the turn settles, so the reply goes at once."""
    async def wait() -> None:
        from app.core import turn_manager
        from app.core.watch_manager import watch_manager

        try:
            await turn_manager.wait_settled(turn_id, timeout=REPLY_WAIT_SECONDS)
        finally:
            watch_manager.notify()

    task = asyncio.create_task(wait(), name="agent-chat-reply")
    _waiters.add(task)
    task.add_done_callback(_waiters.discard)


async def _say(instance: Any, chat: str, text: str) -> bool:
    from app.core.connectors.base import OutgoingMessage

    try:
        async with asyncio.timeout(SEND_TIMEOUT_SECONDS):
            return bool(await instance.send_message(OutgoingMessage(platform_chat_id=str(chat), text=fit(text))))
    except Exception:  # noqa: BLE001 - best effort
        logger.warning("Agent chat could not send to chat %s", chat, exc_info=True)
        return False


# ---------------------------------------------------------------------------
# Out: the pass
# ---------------------------------------------------------------------------

def _plan() -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], list[dict[str, Any]]]]]:
    """Unlink what lost its agent or connector, queue new posts and replies (blocking).

    Returns ``(retired links, [(link, due rows)])``; a retired link's chat is
    told why. A link whose connector was deleted or now runs on another
    worker is unlinked without a word (nothing here can reach the chat): it
    worked only where the agent and the connector meet, and kept, it would
    only pile up messages to send in one burst if the connector came back.
    The owner links again with ``/agent``. A link whose owner account is no
    longer the connector's verified owner is kept but sent nothing until it
    is again.
    """
    from app.core import owner_agent
    from app.core.connector_service import sender_is_owner

    links = store.links()
    active = owner_agent.local_active() if links else None
    dropped, plan = [], []
    for link in links:
        if active is None or active["id"] != link["agent_id"]:
            if store.unlink(link["id"]):
                dropped.append(link)
            continue
        place = connector_place(link["connector_id"])
        if place != HERE:
            if store.unlink(link["id"]):
                logger.info("Agent chat %s unlinked: its connector %s", link["id"],
                            "was deleted" if place == GONE else "runs on another worker")
            continue
        if not sender_is_owner(link["connector_id"], link["platform_user_id"]):
            continue
        if active.get("conversation_session_id"):
            store.reconcile_turns(link, active["conversation_session_id"])
        store.queue_posts(link)
        store.queue_replies(link)
        store.queue_actions(link)
        if expired := store.expire(link["id"]):
            logger.warning("Agent chat %s: %d message(s) not sent within %s, given up",
                           link["id"], expired, store.STALE_AFTER)
        rows = store.due(link["id"])
        if rows:
            plan.append((link, rows))
    return dropped, plan


def _post_text(post_id: str) -> str | None:
    """A post as the chat shows it; None when there is nothing to show (blocking)."""
    from app.core import agent_actions, agent_poster
    from app.db import agent_posts, owner_agents

    if post_id.startswith(agent_actions.POST_PREFIX):
        return None  # Only an action's card: the action's own message shows all of it.
    post = agent_posts.get(post_id)
    if post is None or agent_poster.is_blank(post):
        return None
    agent = owner_agents.get(post["agent_id"]) or {}
    head = agent.get("name") or "Agent"
    if post.get("kind") == agent_posts.KIND_BRIEF:
        head = f"{head} · Morning brief"
    elif duty := agent_poster.duty_name(post.get("watch_id")):
        head = f"{head} · {duty}"
    # Its actions follow as their own messages (outbox kind ``action``).
    return f"{head}\n\n{agent_poster.visible_text(post['text']).strip()}"


def _reply_text(link: dict[str, Any], ref_id: str) -> str | None:
    """The agent's reply to one of the owner's messages (blocking)."""
    from app.core import turn_outcome
    from app.db import turns

    inbound = store.get_inbound(link["connector_id"], ref_id)
    turn = turns.get_turn(inbound["turn_id"]) if inbound and inbound.get("turn_id") else None
    if turn is None:
        return None
    session_id = turn["session_id"]
    try:
        text = turn_outcome.extract_final_assistant_text(session_id, turn["id"])
        if text:
            return text
        outcome = turn_outcome.final_turn_outcome(session_id, turn["id"])
    except DamagedBlockError as exc:
        # The rest of the outbox waits behind this reply.
        logger.error("Agent chat reply of %s: %s", session_id, exc)
        return UNREADABLE_REPLY
    if outcome["interrupted"]:
        return STOPPED_REPLY
    return FAILED_REPLY if outcome["error"] or turn.get("state") == "aborted" else EMPTY_REPLY


def _text_for(link: dict[str, Any], row: dict[str, Any]) -> str | None:
    if row["kind"] == store.KIND_POST:
        return _post_text(row["ref_id"])
    return _reply_text(link, row["ref_id"])


def _backoff(attempts: int) -> timedelta:
    return min(timedelta(seconds=15 * (2 ** min(attempts, 8))), _MAX_BACKOFF)


async def run_once() -> int:
    """One pass: send what is waiting for each linked chat; how many went. Never raises."""
    try:
        return await _run_once()
    except Exception:  # noqa: BLE001 - the next pass tries again
        logger.warning("Agent chat pass failed", exc_info=True)
        return 0


async def _run_once() -> int:
    from app.core.connectors.manager import connector_manager

    dropped, plan = await run_sync(_plan)
    for link in dropped:
        logger.info("Agent chat %s unlinked: its agent is no longer active", link["id"])
        instance = connector_manager.get_running_instance(link["connector_id"])
        if instance is not None:
            await _say(instance, link["platform_chat_id"], RETIRED_NOTICE)
    sent = 0
    for link, rows in plan:
        instance = connector_manager.get_running_instance(link["connector_id"])
        if instance is None:
            continue  # Not running here now: everything waits, in order.
        for row in rows:
            key = (link["id"], row["kind"], row["ref_id"])
            if row["kind"] == store.KIND_ACTION:
                went = await _send_action(instance, link, row["ref_id"])
                if went is False:
                    attempts = int(row.get("attempts") or 0) + 1
                    if attempts < MAX_ATTEMPTS:
                        await run_sync(store.retry_later, *key, _backoff(attempts - 1))
                        break  # Keep the order, as below.
                    # Given up like any message; a reply to its code says to decide in the app.
                    logger.warning("Agent chat %s: action %s refused %d times, given up",
                                   link["id"], row["ref_id"], attempts)
                    if not await run_sync(store.mark, *key, store.FAILED):
                        break
                    continue
                if not await run_sync(store.mark, *key, store.SENT if went else store.SKIPPED):
                    break  # Unlinked meanwhile: nothing more goes to this chat.
                sent += 1 if went else 0
                continue
            text = await run_sync(_text_for, link, row)
            if text is None:
                if not await run_sync(store.mark, *key, store.SKIPPED):
                    break  # Unlinked meanwhile: nothing more goes to this chat.
                continue
            if not await _say(instance, link["platform_chat_id"], text):
                attempts = int(row.get("attempts") or 0) + 1
                if attempts < MAX_ATTEMPTS:
                    await run_sync(store.retry_later, *key, _backoff(attempts - 1))
                    break  # Keep the order: the rest wait behind this one.
                # Telegram keeps refusing it (a malformed message, or the bot
                # blocked): give it up so the rest are not held behind it.
                logger.warning("Agent chat %s: %s %s refused %d times, given up",
                               link["id"], row["kind"], row["ref_id"], attempts)
                if not await run_sync(store.mark, *key, store.FAILED):
                    break
                continue
            if not await run_sync(store.mark, *key, store.SENT):
                break  # Unlinked while it was sent: send nothing more after it.
            sent += 1
    return sent


# ---------------------------------------------------------------------------
# Approving by reply: actions out, ``send 4821`` / ``skip 4821`` in
# ---------------------------------------------------------------------------

_VERBS = {"send": "approve", "skip": "skip", "done": "done", "dismiss": "dismiss"}
#: The command must be the message's first word; nothing before it counts.
_COMMAND = re.compile(r"(send|skip|done|dismiss)\b(.*)", re.ASCII | re.IGNORECASE | re.DOTALL)
_CODED = re.compile(r"#?([0-9]{4})(?![0-9])[.!]*(.*)", re.ASCII | re.DOTALL)
_BARE = re.compile(r"(?:(?:it|this|that|them|all|both)\b)?\s*[.!]*", re.ASCII | re.IGNORECASE)
_BODY_KEYS = ("body", "text", "message", "content")


def approval(text: str | None) -> dict[str, Any] | None:
    """The approval command a message is, or None when it is an ordinary message.

    ``send 4821`` -> ``{"verb": "send", "code": "4821", "extra": ""}``; words
    after the code land in ``extra`` (refused as an edit); ``send it`` has no
    code (refused, naming the codes). Anything else that starts with a verb
    ("send Dana's reply") is an ordinary message to the agent.
    """
    match = _COMMAND.fullmatch(str(text or "").strip())
    if match is None:
        return None
    verb, rest = match[1].lower(), match[2].strip()
    coded = _CODED.fullmatch(rest)
    if coded is not None:
        return {"verb": verb, "code": coded[1], "extra": coded[2].strip()}
    if _BARE.fullmatch(rest):
        return {"verb": verb, "code": None, "extra": ""}
    return None


def _yes_no(text: str | None) -> bool:
    from app.core.connector_permissions import _CODED_REPLY

    return _CODED_REPLY.fullmatch(text or "") is not None


def _permission_reply(message: Any) -> bool:
    """``yes 4821`` / ``no 4821`` as text alone (an attachment makes it the owner's message)."""
    return not message.attachments and _yes_no(message.text)


async def _yes_no_hint_or_none(link: dict[str, Any], text: str) -> str | None:
    try:
        return await run_sync(_yes_no_hint, link, text)
    except Exception:  # noqa: BLE001 - nothing decided; the permission path reads it
        logger.warning("Agent chat could not read a yes/no code", exc_info=True)
        return None


def _yes_no_hint(link: dict[str, Any], text: str) -> str | None:
    """For ``yes 4821`` naming one of this chat's actions, the reply to send instead (blocking).

    None (the permission path answers it) whenever the code is an open
    permission request's in this chat: those replies always run first.
    """
    from app.core.connector_permissions import _CODED_REPLY, _chat_key
    from app.db import interactions

    code = _CODED_REPLY.fullmatch(text or "")[2]
    if code in interactions.open_chat_codes(_chat_key(link["connector_id"], link["platform_chat_id"])):
        return None
    if store.shown_by_code(link["id"], code) is None:
        row = store.action_by_code(link["agent_id"], code)
        if row is None or row["status"] not in store.SHOWN_STATUSES:
            return None
    return YES_NO_HINT.format(code=code)


def _value(value: Any) -> str:
    import json

    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, str):
        return value.strip("\n")
    if isinstance(value, list) and all(not isinstance(item, (dict, list)) for item in value):
        return ", ".join(_value(item) for item in value if _value(item))
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, indent=2)
    return str(value)


def card_lines(card: dict[str, Any]) -> list[str]:
    """Every field of an action's card as text: short fields first, the body (and any
    multi-line field) after them in full. Nothing is left out or shortened."""
    fields = {key: value for key, value in (card or {}).items() if key != "type"}
    if set(fields) == {"fields"} and isinstance(fields["fields"], dict):
        fields = fields["fields"]  # A hand-off or an unavailable card: the payload itself.
    head: list[str] = []
    tail: list[str] = []
    for key, value in fields.items():
        text = _value(value)
        if not text.strip():
            continue
        label = str(key).replace("_", " ").strip().capitalize()
        if str(key).lower() in _BODY_KEYS or "\n" in text:
            tail += ["", f"{label}:", text]
        else:
            head.append(f"{label}: {text}")
    return head + tail


def action_text(agent_name: str, action: dict[str, Any]) -> str:
    """The whole message for one waiting (or handed) action, before any split."""
    from app.core import agent_actions

    code = action["code"]
    handed = action["status"] == "handed"
    # The agent's own words (summary, why) are kept to one line each, so they can
    # never draw a fake To: or Body: above the card's real fields.
    lines = [f"{agent_name} · #{code} · " + ("yours to do" if handed else "waiting for your approval"),
             "", " ".join(str(action["summary"]).split())]
    if action.get("why"):
        lines += ["", "Why: " + " ".join(str(action["why"]).split())]
    body = card_lines(agent_actions.card(action))
    if body:
        lines += [""] + body
    if handed:
        lines += ["", (f"The agent can't do this for you. Reply done {code} once you've done it, "
                       f"or dismiss {code}.")]
    else:
        lines += ["", f"Reply send {code} to approve exactly this, or skip {code}."]
    return "\n".join(lines)


def _units(text: str) -> int:
    return len(text.encode("utf-16-le", errors="surrogatepass")) // 2


def _take(text: str, room: int) -> tuple[str, str]:
    """The longest head of ``text`` within ``room`` UTF-16 units (whole code points), and the rest."""
    used = 0
    for index, char in enumerate(text):
        used += _units(char)
        if used > room:
            return text[:index], text[index:]
    return text, ""


def split_parts(text: str, code: str, limit: int = TELEGRAM_LIMIT) -> list[str]:
    """``text`` as one message, or numbered parts each within ``limit``, split at
    line ends where possible. Every character is kept: nothing is ever cut."""
    if _units(text) <= limit:
        return [text]
    room = limit - _units(f"#{code} · part 999 of 999\n\n")
    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        while _units(line) > room:
            if current:
                chunks.append(current)
                current = ""
            head, line = _take(line, room)
            chunks.append(head)
        if _units(current) + _units(line) > room:
            chunks.append(current)
            current = line
        else:
            current += line
    if current:
        chunks.append(current)
    total = len(chunks)
    return [f"#{code} · part {n} of {total}\n\n{chunk}" for n, chunk in enumerate(chunks, 1)]


def _action_parts(link: dict[str, Any], action_id: str,
                  shown_hash: str) -> tuple[str, list[str], str, int] | None:
    """``(code, parts, text hash, parts already sent)`` for one queued version; None
    when it is no longer the version waiting on the owner (blocking)."""
    import hashlib

    from app.db import agent_actions as actions_store
    from app.db import owner_agents

    row = actions_store.get(action_id)
    if (row is None or row["agent_id"] != link["agent_id"] or row["status"] not in store.SHOWN_STATUSES
            or row["payload_hash"] != shown_hash):
        return None  # Decided, replaced or changed since: a newer version is queued on its own.
    name = (owner_agents.get(row["agent_id"]) or {}).get("name") or "Agent"
    text = action_text(name, row)
    text_hash = hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()
    parts = split_parts(text, row["code"])
    return row["code"], parts, text_hash, store.parts_sent(link["id"], action_id, shown_hash, text_hash)


async def _send_action(instance: Any, link: dict[str, Any], ref_id: str) -> bool | None:
    """Send one version of an action, resuming after the parts of the same text that
    went; None when there is nothing to show, False when a part failed (retried later)."""
    action_id, _, shown_hash = ref_id.partition(":")
    plan = await run_sync(_action_parts, link, action_id, shown_hash)
    if plan is None:
        return None
    code, parts, text_hash, done = plan
    record = (link["id"], action_id, shown_hash, code)
    start = min(done, len(parts))
    for index in range(start, len(parts)):
        if index > start and not await run_sync(store.still_showable, link["id"], action_id, shown_hash):
            return None  # Unlinked, decided or changed between parts: send no more of it.
        if not await _say(instance, link["platform_chat_id"], parts[index]):
            return False
        # The hash is recorded with the parts it went with; the last part makes it decidable.
        await run_sync(store.record_part, *record, index + 1, len(parts), text_hash)
    if done >= len(parts):
        await run_sync(store.record_part, *record, len(parts), len(parts), text_hash)
    return True


def _wake() -> None:
    from app.core.watch_manager import watch_manager

    watch_manager.notify()


def _bare_reply(agent: dict[str, Any], verb: str) -> str | None:
    """``send it`` with no code: the codes to choose from; None (a turn) when nothing waits."""
    status = "handed" if verb in ("done", "dismiss") else "waiting"
    codes = store.open_codes(agent["id"], status)
    if not codes:
        return None
    if len(codes) == 1:
        return f"Nothing was decided, because a reply here needs the code: reply {verb} {codes[0]}."
    return (f"Nothing was decided, because {len(codes)} are waiting ({', '.join('#' + c for c in codes)}): "
            f"reply {verb} with the code of the one you mean, like {verb} {codes[0]}.")


def _lookup(link: dict[str, Any], agent: dict[str, Any], code: str) -> dict[str, Any]:
    """What ``code`` names for this chat (blocking): the version shown here, or the
    action with that code when this chat was never shown it."""
    from app.db import agent_actions as actions_store

    shown = store.shown_by_code(link["id"], code)
    if shown is not None:
        row = actions_store.get(shown["action_id"])
        if row is not None and row["agent_id"] == agent["id"]:
            return {"shown": shown, "action": row}
    return {"shown": None, "action": store.action_by_code(agent["id"], code)}


def _unshown_reply(link: dict[str, Any], row: dict[str, Any] | None, code: str) -> str:
    from app.core import agent_actions

    if row is None:
        return NO_SUCH_CODE.format(code=code)
    if row["status"] == "replaced":
        return _replaced_reply(link, row, code)
    if row.get("decision"):
        return agent_actions.already_sentence(row)
    if row["status"] not in store.SHOWN_STATUSES:
        return f"#{code} is no longer waiting for a decision, so nothing was decided."
    if store.action_given_up(link["id"], row["id"], row["payload_hash"]):
        return GIVEN_UP.format(code=code)
    return NOT_SHOWN.format(code=code)


def _replaced_reply(link: dict[str, Any], row: dict[str, Any], code: str) -> str:
    """Blocking. Judged by the newest version in the chain of replacements.

    Its code is named only once this chat was shown it; a newer version not
    shown yet is promised only while it can still come; one already decided
    or ended is said so, with nothing promised.
    """
    from app.core import agent_actions

    newer = store.latest_replacement(row["id"])  # Follows the chain, bounded, never loops.
    if newer is None:
        return REPLACED_UNPOSTED.format(code=code)
    new = newer["code"]
    if newer["status"] not in store.SHOWN_STATUSES:
        if newer.get("decision"):
            return REPLACED_DECIDED.format(code=code, new=new, already=agent_actions.already_sentence(newer))
        return REPLACED_ENDED.format(code=code, new=new)
    shown = store.shown_by_code(link["id"], new)
    if (shown is not None and shown["action_id"] == newer["id"] and shown["payload_hash"] == newer["payload_hash"]
            and store.post_posted(newer["post_id"])):
        return REPLACED.format(code=code, new=new)
    if store.action_given_up(link["id"], newer["id"], newer["payload_hash"]):
        return REPLACED_GIVEN_UP.format(code=code, new=new)
    return REPLACED_UNPOSTED.format(code=code)


def _already_reply(action_id: str, fallback: str) -> str:
    """When and where it was decided (blocking: it reads the owner's time zone)."""
    from app.core import agent_actions
    from app.db import agent_actions as actions_store

    row = actions_store.get(action_id)
    return agent_actions.already_sentence(row) if row else fallback


def _refused_reply(link: dict[str, Any], row: dict[str, Any] | None, code: str, sentence: str) -> str:
    """Blocking (a replaced row reads its replacement)."""
    status = (row or {}).get("status")
    if status == "replaced":
        return _replaced_reply(link, row, code)
    if status == "handed":
        return (f"#{code} is yours to do, so it can't be sent from here: reply done {code} once you've "
                f"done it, or dismiss {code}.")
    if status == "waiting":
        return f"#{code} is waiting for your approval: reply send {code} or skip {code}."
    return sentence


async def _approval_reply(link: dict[str, Any], agent: dict[str, Any], message: Any,
                          parsed: dict[str, Any]) -> str | None:
    """Carry out ``send 4821`` / ``skip 4821`` from the verified owner, already claimed.

    Decides only the version this chat was shown under that code, with the
    hash it showed. None leaves the message an ordinary turn (``send it``
    when nothing waits).
    """
    from app.core import agent_actions
    from app.core.owner_services import assistant_id

    verb, code = parsed["verb"], parsed["code"]
    forwarded = (getattr(message, "metadata", None) or {}).get("forwarded")
    if forwarded is True:
        return FORWARDED_APPROVAL
    if message.attachments:
        return ATTACHMENT_APPROVAL
    if code is None:
        return await run_sync(_bare_reply, agent, verb)
    if forwarded is not False:
        # Fail closed: only a runtime that reports forwards can say this one
        # was typed by the owner. An older one keeps running until updated.
        return UPDATE_PLUGIN
    if parsed["extra"]:
        return EDIT_REFUSAL.format(verb=verb, code=code)
    found = await run_sync(_lookup, link, agent, code)
    shown = found["shown"]
    if shown is None:
        _wake()  # Queue it now if it is waiting and posted.
        return await run_sync(_unshown_reply, link, found["action"], code)
    decision = _VERBS[verb]
    request_id = f"chat:{message.connector_id}:{message.platform_chat_id}:{message.platform_message_id}"
    try:
        decided = await agent_actions.decide(
            shown["action_id"], decision, via="chat_app", expected_hash=shown["payload_hash"],
            by=assistant_id(), request_id=request_id,
        )
    except agent_actions.NeedsCard as exc:
        _wake()  # The version waiting now is queued for this chat on the next pass.
        row = exc.action or found["action"]
        if row is not None and row["status"] == "replaced":
            return await run_sync(_replaced_reply, link, row, code)
        return CHANGED.format(code=code)
    except agent_actions.AlreadyDecided as exc:
        return str(exc)
    except agent_actions.NotFound:
        return NO_SUCH_CODE.format(code=code)
    except agent_actions.DecideRefused as exc:
        return await run_sync(_refused_reply, link, exc.action, code, str(exc))
    except Exception:  # noqa: BLE001 - released, so the same reply can try again
        logger.warning("Agent chat could not record a decision", exc_info=True)
        await run_sync(store.release_message, message.connector_id, str(message.platform_chat_id),
                       str(message.platform_message_id))
        return DECIDE_FAILED
    if decided.get("already"):
        return await run_sync(_already_reply, shown["action_id"], DECIDED[decision].format(code=code))
    logger.info("Action %s %s from the linked chat", shown["action_id"], decision)
    return DECIDED[decision].format(code=code)

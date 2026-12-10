"""Needs you only: real DB producers with a fake relay transport."""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from app.db import database as db, interactions, session_events
from app.db.base import get_db
from app.services import attention_dispatcher as attention
from app.services.push_notification import NotificationResult


@pytest.fixture
def chat(mock_db, monkeypatch):
    db.create_session("push-chat", "default", title="Review")
    with get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET owner_device_id=%s WHERE id=%s", ("worker-a", "push-chat"))
    sender = AsyncMock()
    sender.send_to_all_devices.return_value = [NotificationResult(True)]
    dispatcher = attention.AttentionDispatcher(sender)
    monkeypatch.setattr(dispatcher, "worker_id", lambda: "worker-a")
    monkeypatch.setattr(dispatcher, "private_needs", lambda sid: set())
    return dispatcher, sender


def commands(sender):
    return [call.kwargs["data"] for call in sender.send_to_all_devices.call_args_list]


@pytest.mark.asyncio
async def test_zero_nonzero_extra_clear_and_new_episode(chat):
    dispatcher, sender = chat
    first = interactions.create_interaction("push-chat", "question", {"question": "private text"}, 120)
    await dispatcher.reconcile("push-chat")
    second = interactions.create_interaction("push-chat", "permission", {"owner_confirm": True}, None)
    await dispatcher.reconcile("push-chat")
    assert [c["action"] for c in commands(sender)] == ["alert", "update"]
    assert commands(sender)[0]["episode"] == commands(sender)[1]["episode"]
    assert "private text" not in json.dumps(commands(sender))
    assert commands(sender)[0]["body"] == "A chat needs you"
    assert "Review" not in json.dumps(commands(sender))
    # Renaming a chat cannot change an attention episode or create another send.
    with get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET title=%s WHERE id=%s", ("Renamed private chat", "push-chat"))
    await dispatcher.reconcile("push-chat")
    assert len(commands(sender)) == 2
    interactions.answer_interaction(first["id"], {})
    await dispatcher.reconcile("push-chat")
    interactions.cancel_interaction(second["id"])
    await dispatcher.reconcile("push-chat")
    assert commands(sender)[-1]["action"] == "clear"
    interactions.create_interaction("push-chat", "question", {}, 120)
    await dispatcher.reconcile("push-chat")
    assert commands(sender)[-1]["action"] == "alert"
    assert commands(sender)[-1]["episode"] != commands(sender)[0]["episode"]


@pytest.mark.asyncio
async def test_restart_reconnect_retry_and_mirror(chat, monkeypatch):
    dispatcher, sender = chat
    interactions.create_interaction("push-chat", "permission", {}, 120)
    sender.send_to_all_devices.return_value = [NotificationResult(False)]
    await dispatcher.reconcile("push-chat")
    first = commands(sender)[0]
    sender.send_to_all_devices.return_value = [NotificationResult(True)]
    await dispatcher.reconcile("push-chat")
    assert commands(sender)[-1] == first  # Same durable version/episode on retry.
    await dispatcher.reconcile("push-chat")
    replacement = attention.AttentionDispatcher(sender)
    monkeypatch.setattr(replacement, "worker_id", lambda: "worker-a")
    monkeypatch.setattr(replacement, "private_needs", lambda sid: set())
    await replacement.reconcile("push-chat")
    monkeypatch.setattr(replacement, "worker_id", lambda: "mirror")
    result = await replacement.reconcile("push-chat", explicit_id="mirror-call")
    assert not result["sent"]
    assert len(commands(sender)) == 2


@pytest.mark.asyncio
async def test_explicit_tool_id_dedupe_survives_reply_and_restart(chat):
    dispatcher, sender = chat
    await dispatcher.reconcile("push-chat", explicit_id="tool-1")
    await dispatcher.reconcile("push-chat", explicit_id="tool-1")
    await dispatcher.reconcile("push-chat", explicit_id="tool-2")
    assert [c["action"] for c in commands(sender)] == ["alert", "update"]
    session_events.append_events("push-chat", [{"type": "message.user", "payload": {"content": "Here is my answer"}}])
    await dispatcher.reconcile("push-chat")
    assert commands(sender)[-1]["action"] == "clear"
    await dispatcher.reconcile("push-chat", explicit_id="tool-1")
    assert len(commands(sender)) == 3
    await dispatcher.reconcile("push-chat", explicit_id="tool-3")
    assert commands(sender)[-1]["action"] == "alert"


@pytest.mark.asyncio
async def test_later_explicit_tool_alerts_after_settle_at_same_user_position(chat):
    dispatcher, sender = chat
    await dispatcher.reconcile("push-chat", explicit_id="tool-1")
    session_events.append_events("push-chat", [
        {"type": "system.note", "payload": {"subtype": "session_settled"}}])
    await dispatcher.reconcile("push-chat")
    session_events.append_events("push-chat", [{"type": "turn.started", "payload": {}}])
    await dispatcher.reconcile("push-chat", explicit_id="tool-2")
    assert [c["action"] for c in commands(sender)] == ["alert", "clear", "alert"]
    assert commands(sender)[-1]["episode"] != commands(sender)[0]["episode"]


@pytest.mark.asyncio
async def test_explicit_tool_retry_after_settle_and_restart_is_silent(chat, monkeypatch):
    dispatcher, sender = chat
    await dispatcher.reconcile("push-chat", explicit_id="tool-1")
    session_events.append_events("push-chat", [
        {"type": "system.note", "payload": {"subtype": "session_settled"}}])
    await dispatcher.reconcile("push-chat")
    replacement = attention.AttentionDispatcher(sender)
    monkeypatch.setattr(replacement, "worker_id", lambda: "worker-a")
    monkeypatch.setattr(replacement, "private_needs", lambda sid: set())
    session_events.append_events("push-chat", [{"type": "turn.started", "payload": {}}])
    await replacement.reconcile("push-chat", explicit_id="tool-1")
    assert [c["action"] for c in commands(sender)] == ["alert", "clear"]


@pytest.mark.asyncio
async def test_agent_post_after_settle_alerts_without_a_new_owner_message(chat):
    """#2261 S5: Done, back to Active, no new message; an agent post alerts."""
    dispatcher, sender = chat
    session_events.append_events("push-chat", [
        {"type": "turn.started", "payload": {}},
        {"type": "assistant.text_delta", "payload": {"text": "Shall I go on?"}},
        {"type": "turn.completed", "payload": {}},
    ])
    await dispatcher.reconcile("push-chat")
    session_events.append_events("push-chat", [
        {"type": "system.note", "payload": {"subtype": "session_settled"}}])
    db.set_session_active("push-chat", False)
    await dispatcher.reconcile("push-chat")
    db.set_session_active("push-chat", True)
    session_events.append_events("push-chat", [{"id": "agent-post:p1", "type": "system.note",
        "payload": {"subtype": "agent_post", "data": {"text": "Overnight"}}}])
    await dispatcher.reconcile("push-chat", explicit_id="agent-post:p1")
    assert [c["action"] for c in commands(sender)] == ["alert", "clear", "alert"]
    # Only the post's own request: the settled question did not come back.
    state = attention._state(db.get_session("push-chat"))
    assert state["needs"] == ["explicit:agent-post:p1"]


@pytest.mark.asyncio
async def test_settled_ordinary_chat_still_never_alerts_on_an_explicit_request(chat):
    """The S5 boundary is the agent's post only: other chats are unchanged."""
    dispatcher, sender = chat
    session_events.append_events("push-chat", [
        {"type": "system.note", "payload": {"subtype": "session_settled"}},
        {"type": "system.note", "payload": {"subtype": "model_info"}}])
    await dispatcher.reconcile("push-chat", explicit_id="tool-1")
    sender.send_to_all_devices.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_fresh_explicit_request_alerts_while_an_earlier_one_waits(chat):
    """The agent's one morning alert starts its own episode, once."""
    dispatcher, sender = chat
    await dispatcher.reconcile("push-chat", explicit_id="agent-post:evening")
    await dispatcher.reconcile("push-chat", explicit_id="agent-post:later")
    await dispatcher.reconcile("push-chat", explicit_id="agent-release:r1", fresh=True)
    await dispatcher.reconcile("push-chat", explicit_id="agent-release:r1", fresh=True)  # Restart.
    assert [c["action"] for c in commands(sender)] == ["alert", "update", "alert"]
    assert len({c["episode"] for c in commands(sender)}) == 2


@pytest.mark.asyncio
async def test_the_morning_alert_is_not_lost_behind_a_trailing_question(chat):
    """A question the agent asked before bed still waits: the morning still alerts, once."""
    dispatcher, sender = chat
    session_events.append_events("push-chat", [
        {"type": "turn.started", "payload": {}},
        {"type": "assistant.text_delta", "payload": {"text": "Want me to watch the deploy too?"}},
        {"type": "turn.completed", "payload": {}},
    ])
    await dispatcher.reconcile("push-chat")
    session_events.append_events("push-chat", [{"id": "agent-post:b1", "type": "system.note",
        "payload": {"subtype": "agent_post", "data": {"text": "Good morning"}}}])
    await dispatcher.reconcile("push-chat", explicit_id="agent-release:r1", fresh=True)
    await dispatcher.reconcile("push-chat", explicit_id="agent-release:r1", fresh=True)  # Restart.
    await dispatcher.reconcile("push-chat")  # Any later wake.
    assert [c["action"] for c in commands(sender)] == ["alert", "alert"]
    assert len({c["episode"] for c in commands(sender)}) == 2
    # The question still owns the wait: answering it clears attention.
    session_events.append_events("push-chat", [{"type": "message.user", "payload": {"content": "No"}}])
    await dispatcher.reconcile("push-chat")
    assert commands(sender)[-1]["action"] == "clear"


@pytest.mark.asyncio
async def test_the_morning_alert_is_not_lost_behind_an_open_card(chat):
    dispatcher, sender = chat
    card = interactions.create_interaction("push-chat", "permission", {}, None)
    await dispatcher.reconcile("push-chat")
    await dispatcher.reconcile("push-chat", explicit_id="agent-release:r1", fresh=True)
    await dispatcher.reconcile("push-chat", explicit_id="agent-release:r1", fresh=True)
    assert [c["action"] for c in commands(sender)] == ["alert", "alert"]
    interactions.cancel_interaction(card["id"])
    await dispatcher.reconcile("push-chat")
    assert commands(sender)[-1]["action"] == "clear"  # The morning request does not keep it open.


@pytest.mark.asyncio
async def test_an_ordinary_explicit_request_behind_a_waiting_card_still_only_updates(chat):
    """Without ``fresh`` nothing changes: a waiting chat is not alerted again."""
    dispatcher, sender = chat
    interactions.create_interaction("push-chat", "question", {}, 120)
    await dispatcher.reconcile("push-chat")
    await dispatcher.reconcile("push-chat", explicit_id="agent-post:p1")
    await dispatcher.reconcile("push-chat", explicit_id="agent-post:p2")
    assert [c["action"] for c in commands(sender)] == ["alert", "update", "update"]


@pytest.mark.asyncio
async def test_trailing_prose_producing_path_and_owner_answer(chat):
    dispatcher, sender = chat
    session_events.append_events("push-chat", [
        {"type": "turn.started", "payload": {}},
        {"type": "assistant.text_delta", "payload": {"text": "Will you approve the plan?"}},
    ])
    await dispatcher.reconcile("push-chat")
    sender.send_to_all_devices.assert_not_awaited()  # Not streaming punctuation.
    session_events.append_events("push-chat", [{"type": "turn.completed", "payload": {}}])
    await dispatcher.reconcile("push-chat")
    assert commands(sender)[-1]["action"] == "alert"
    session_events.append_events("push-chat", [{"type": "message.user", "payload": {"content": "Yes"}}])
    await dispatcher.reconcile("push-chat")
    assert commands(sender)[-1]["action"] == "clear"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["turn.completed", "turn.parked", "turn.aborted", "error", "system.note"])
async def test_lifecycle_and_settle_never_alert(chat, kind):
    dispatcher, sender = chat
    session_events.append_events("push-chat", [{"type": kind, "payload": {"subtype": "session_settled"}}])
    await dispatcher.reconcile("push-chat")
    db.set_session_active("push-chat", False)
    await dispatcher.reconcile("push-chat")
    sender.send_to_all_devices.assert_not_awaited()


@pytest.mark.asyncio
async def test_expired_interaction_and_api_user_do_not_notify(chat):
    dispatcher, sender = chat
    interactions.create_interaction("push-chat", "question", {}, -1)
    await dispatcher.reconcile("push-chat")
    sender.send_to_all_devices.assert_not_awaited()
    db.create_api_user("someone-else", "Someone else", "different-hash")
    with get_db() as conn:
        # A foreign principal must never reach the owner's phone.
        conn.cursor().execute("UPDATE sessions SET api_user_id=%s WHERE id=%s", ("someone-else", "push-chat"))
    await dispatcher.reconcile("push-chat", explicit_id="tool-foreign")
    sender.send_to_all_devices.assert_not_awaited()


def test_replayed_need_identity_after_zero_is_silent():
    state, _ = attention.reduce_attention({}, {"question:one"}, [None, None])
    state, _ = attention.reduce_attention(state, set(), [None, None])
    state, changed = attention.reduce_attention(state, {"question:one"}, [None, None])
    assert changed and state["action"] == "update"


@pytest.mark.asyncio
async def test_vault_waits_and_approvals_use_executing_session(chat, monkeypatch):
    from app.core import vault_access
    broker = vault_access.Broker()
    monkeypatch.setattr(vault_access, "broker", broker)
    monkeypatch.setattr(vault_access, "session_owner", AsyncMock(return_value=("worker-a", "runner", None)))
    dispatcher, sender = chat
    monkeypatch.setattr(dispatcher, "private_needs", attention.AttentionDispatcher.private_needs)
    # Service preparation returns its real pending card without making any request
    # to the service. The purpose must never appear in phone commands.
    from fluid.tools.registry import current_tool_use_id
    token = current_tool_use_id.set("tool-private-1")
    await broker.request("push-chat", "service", "Vault purpose")
    try:
        assert broker.requests
        await dispatcher.reconcile("push-chat")
        broker.dismiss_pending("push-chat")
        await dispatcher.reconcile("push-chat")
        assert [c["action"] for c in commands(sender)] == ["alert", "clear"]
        assert "Vault purpose" not in json.dumps(commands(sender))
        # The in-memory card can be recreated with a different ID after restart.
        # Its canonical tool use is still the same need and cannot re-alert.
        await broker.request("push-chat", "service", "Vault purpose")
        await dispatcher.reconcile("push-chat")
        assert commands(sender)[-1]["action"] == "update"
    finally:
        current_tool_use_id.reset(token)
        broker.dismiss_pending("push-chat")
        await asyncio.gather(*list(broker._notifications))


@pytest.mark.asyncio
async def test_not_linked_is_not_a_future_alert_backlog(chat):
    dispatcher, sender = chat
    sender.send_to_all_devices.return_value = [NotificationResult(False, not_linked=True)]
    interactions.create_interaction("push-chat", "question", {}, 120)
    assert await dispatcher.reconcile("push-chat") == {"sent": False, "reason": "not_linked"}
    sender.send_to_all_devices.return_value = [NotificationResult(True)]
    await dispatcher.reconcile("push-chat")
    assert len(commands(sender)) == 1


def test_cli_canonical_tool_use_id_is_read_without_private_input(chat):
    session_events.append_events("push-chat", [{"type": "tool.use", "payload": {
        "id": "cli-notify-1", "name": "mcp__ai_shuffle__NotifyDevices", "input": {"body": "private"}}}])
    assert attention.latest_notify_tool_id("push-chat") == "cli-notify-1"
    session_events.append_events("push-chat", [{"type": "tool.use", "payload": {"id": "other", "name": "Bash"}}])
    assert attention.latest_notify_tool_id("push-chat") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_first", [True, False])
async def test_explicit_and_automatic_need_share_one_clearable_episode(chat, explicit_first):
    dispatcher, sender = chat
    if explicit_first:
        await dispatcher.reconcile("push-chat", explicit_id="one-call")
    question = interactions.create_interaction("push-chat", "question", {}, 120)
    await dispatcher.reconcile("push-chat", explicit_id=None if explicit_first else "one-call")
    interactions.answer_interaction(question["id"], {})
    await dispatcher.reconcile("push-chat")
    assert [c["action"] for c in commands(sender)].count("alert") == 1
    assert commands(sender)[-1]["action"] == "clear"


@pytest.mark.asyncio
async def test_legacy_api_user_child_cannot_notify_the_owner(chat):
    dispatcher, sender = chat
    db.create_api_user("foreign-key", "Other user", "foreign-hash")
    db.create_session("key-parent", "default", title="Key chat")
    with get_db() as conn:
        c = conn.cursor()
        c.execute("UPDATE sessions SET api_user_id=%s WHERE id=%s", ("foreign-key", "key-parent"))
        c.execute("UPDATE sessions SET is_worker=TRUE, parent_session_id=%s WHERE id=%s", ("key-parent", "push-chat"))
    result = await dispatcher.reconcile("push-chat", explicit_id="foreign-child-tool")
    assert not result["sent"]
    assert attention.current_command("push-chat", "worker-a") is None
    sender.send_to_all_devices.assert_not_awaited()


def test_shutdown_wake_cannot_fail_a_committed_session_write():
    from types import SimpleNamespace
    dispatcher = attention.AttentionDispatcher()
    queued = []
    dispatcher.loop = SimpleNamespace(call_soon_threadsafe=queued.append)
    dispatcher.wakeup = asyncio.Event()
    dispatcher.wake("chat")
    dispatcher.wakeup = asyncio.Event()  # A new lifecycle starts before old callback runs.
    queued.pop()()
    assert dispatcher.dirty == set()
    assert not dispatcher.wakeup.is_set()
    def closed(callback):
        raise RuntimeError("Event loop is closed")
    dispatcher.loop = SimpleNamespace(call_soon_threadsafe=closed)
    dispatcher.wake("chat")  # Background notification cannot break the producer.
    assert dispatcher.dirty == set()

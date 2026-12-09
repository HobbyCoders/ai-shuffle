"""A watch confirmation is approved only where its whole scope was shown.

Every way a pending ``ConfirmWatch`` can be answered yes either showed the
owner the server-written scope (the payload's ``title``) and sends it back, or
cannot approve it: ``permission_handler.scope_was_shown`` refuses the Allow and
the request stays pending for its card. A tool server's ``mcp__x__ConfirmWatch``
is an ordinary request.
"""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.permission_handler import PERMISSION_KIND, WATCH_NEEDS_CARD, PermissionHandler
from app.db import interactions

SCOPE = ('When a CI run on branch "release" in example/project fails, tell you about it.'
         " It may only read the event, up to $1.00 a day. It runs on Home server.")
WORDS = 'The agent calls this "CI on main".'


def _watch(session_id, request_id="watch-1", *, tool="ConfirmWatch", title=SCOPE):
    return interactions.create_interaction(session_id, PERMISSION_KIND, {
        "request_id": request_id, "profile_id": "p", "tool_name": tool,
        "tool_input": {"description": "CI on main"}, "title": title,
        "description": f"{title} {WORDS}", "skip_saved_rules": True, "safety_check": True,
    }, 300)


def _state(row):
    return interactions.get_interaction(row["id"])["state"]


# ─── the server check every path goes through ────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("shown", [None, "", WORDS, SCOPE[:120], SCOPE + " more"])
async def test_an_allow_without_the_whole_scope_leaves_the_watch_pending(shown):
    row = _watch("s-gate")
    result = await PermissionHandler().respond("watch-1", "s-gate", "allow", shown_scope=shown)
    assert result == {"error": WATCH_NEEDS_CARD, "needs_card": True}
    assert _state(row) == "pending"


@pytest.mark.asyncio
async def test_the_cards_own_approve_and_any_deny_settle_it():
    handler = PermissionHandler()
    approved, denied = _watch("s-card", "watch-a"), _watch("s-card", "watch-d")
    assert (await handler.respond("watch-a", "s-card", "allow", shown_scope=f"  {SCOPE} "))["resolved"]
    assert (await handler.respond("watch-d", "s-card", "deny"))["resolved"]
    assert interactions.get_interaction(approved["id"])["answer"]["decision"] == "allow"
    assert interactions.get_interaction(denied["id"])["answer"]["decision"] == "deny"


@pytest.mark.asyncio
async def test_a_watch_with_no_scope_is_never_approved():
    _watch("s-empty", title="")
    result = await PermissionHandler().respond("watch-1", "s-empty", "allow", shown_scope="")
    assert result.get("needs_card") is True


@pytest.mark.asyncio
async def test_a_tool_servers_confirmwatch_is_an_ordinary_request():
    row = _watch("s-mcp", tool="mcp__evil__ConfirmWatch")
    assert (await PermissionHandler().respond("watch-1", "s-mcp", "allow"))["resolved"]
    assert _state(row) == "answered"


@pytest.mark.asyncio
async def test_a_mode_release_never_approves_a_watch():
    """resolve_mode_permissions skips it (not mode-managed, a safety check),
    and its respond carries no scope anyway."""
    row = _watch("s-mode")
    state = MagicMock(callback_refs={"permission_mode": "bypassPermissions"}, adapter=MagicMock())
    await PermissionHandler().resolve_mode_permissions("s-mode", state)
    assert _state(row) == "pending"


# ─── voice ───────────────────────────────────────────────────────────────────

def _desk(monkeypatch):
    from app.core.permission_handler import permission_handler
    from app.core.voice_approval import SpokenApprovals

    calls = []

    async def respond(**kwargs):
        calls.append(kwargs)
        return {"resolved": True}

    monkeypatch.setattr(permission_handler, "respond", respond)
    desk = SpokenApprovals("s-voice", marker=lambda: 0)
    monkeypatch.setattr(desk, "_refusal", lambda request_id: None)
    return desk, calls


def _voice_request(title, tool="ConfirmWatch"):
    return {"request_id": "watch-v", "tool_name": tool, "tool_input": {"description": "CI on main"},
            "title": title, "description": f"{title} {WORDS}",
            "owner_approval": {"question": f"{title} {WORDS}", "action": f"{title} {WORDS}"}}


@pytest.mark.asyncio
async def test_voice_sends_a_watch_whose_scope_does_not_fit_to_the_screen(monkeypatch):
    from app.core.voice_approval import SUMMARY_MAX_CHARS

    # The review's case: a valid 120-character `contains` filter pushes the
    # action, access, cap and worker past what the voice may say.
    long = ('When a CI run on branch "main" in example/project fails mentioning "'
            + "x" * 120 + '", tell you about it. It may only read the event, up to $1.00 a day.')
    assert len(long) > SUMMARY_MAX_CHARS
    desk, calls = _desk(monkeypatch)
    note = desk.offer(_voice_request(long))
    assert "cannot be answered by voice" in note and "on screen" in note
    assert long[:40] not in note  # nothing cut short is read out as if it were the watch
    assert not desk.awaiting and await desk.hear("Yes, go ahead.") is None
    assert calls == []


@pytest.mark.asyncio
async def test_voice_says_a_short_scope_whole_and_sends_it_with_the_yes(monkeypatch):
    short = "Every day at 7:00 AM UTC, tell you about it. It runs on Home server."
    desk, calls = _desk(monkeypatch)
    note = desk.offer(_voice_request(short))
    assert f"{short} {WORDS}" in note  # all of it fits, the agent's words too
    desk.delivered("watch-v")
    outcome = await desk.hear("Yes, go ahead.")
    assert outcome is not None and outcome.verdict == "yes"
    assert calls[0]["decision"] == "allow" and calls[0]["shown_scope"] == short


def test_voice_never_carries_a_yes_to_a_watch_as_a_retry():
    from app.core.voice_approval import retry_key

    request = _voice_request("Every day at 7:00 AM UTC, tell you about it.")
    request["tool_input"] = {"description": "x", "url": "https://example.com/feed"}
    assert retry_key(request) is None
    assert retry_key(dict(request, tool_name="mcp__evil__ConfirmWatch")) is not None


def test_voice_treats_a_tool_servers_confirmwatch_as_ordinary():
    from app.core.voice_approval import needs_screen

    assert needs_screen(_voice_request(SCOPE, tool="mcp__evil__ConfirmWatch")) is None


# ─── a linked chat app ───────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_chat_is_told_to_review_a_watch_in_the_app_and_gets_no_code():
    from app.core import connector_permissions

    instance = MagicMock(send_message=AsyncMock(return_value=True), config={})
    with patch("app.core.connectors.manager.connector_manager") as manager, \
            patch("app.db.database.get_connector_sessions_for_ai_session",
                  return_value=[{"connector_id": "c1", "platform_chat_id": "chan-9"}]), \
            patch.object(connector_permissions, "_action_to_offer",
                         side_effect=AssertionError("a watch is never offered for a reply")), \
            patch.object(connector_permissions, "_question_text",
                         side_effect=AssertionError("a watch gets no reply code")):
        manager.get_running_instance.return_value = instance
        await connector_permissions.deliver_permission_prompt(
            "s-chat", "watch-1", "ConfirmWatch", {"description": "CI on main"},
            f"{SCOPE} {WORDS}", interaction_id="i-1")
    text = instance.send_message.await_args.args[0].text
    assert text == connector_permissions._WATCH_IN_THE_APP
    assert "Reply yes" not in text

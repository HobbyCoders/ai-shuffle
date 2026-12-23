"""The phone's agent notification text (#2261, phase 3).

Posts are delivered by the real poster, and their alerts go through the real
attention dispatcher (a fake relay underneath), so the attention state the
route reads is the state production writes.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pytest import MonkeyPatch

from app.api import owner_services
from app.core import agent_notification, agent_poster, owner_agent
from app.db import agent_actions, agent_posts, database, interactions, mobile, owner_agents, session_events
from app.db.base import get_db, parse_jsonb
from app.services import attention_dispatcher as attention
from app.services.push_notification import NotificationResult
from tests.core.test_duty_runs import allow as allow
from tests.core.test_morning_brief import (
    finish_brief,
    fire_brief,
    hold_two,
    make_brief,
    morning,
    quiet_now,
    this_morning,
)
from tests.core.test_watch_duties import chat as chat
from tests.core.test_watches import owner as owner

pytestmark = pytest.mark.asyncio

PATH = "/api/v1/owner/agent/notification"
KEY = "aim_notification-test-key"
WORKER = "worker-a"


@pytest.fixture
def relay(chat: dict[str, Any], monkeypatch: MonkeyPatch) -> AsyncMock:
    """The real dispatcher on this worker, with a fake relay transport."""
    sender = AsyncMock()
    sender.send_to_all_devices.return_value = [NotificationResult(True)]
    dispatcher = attention.AttentionDispatcher(sender)
    monkeypatch.setattr(dispatcher, "worker_id", lambda: WORKER)
    monkeypatch.setattr(dispatcher, "private_needs", lambda sid: set())
    monkeypatch.setattr(attention, "dispatcher", dispatcher)
    with get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET owner_device_id=%s", (WORKER,))
        # No quiet hours: a post is delivered at once.
        conn.cursor().execute("UPDATE owner_agents SET quiet_start='00:00',quiet_end='00:00'")
    return sender


def _phone(scopes: list[str] | None = None, platform: str = "android", key: str = KEY,
           device: str = "phone") -> dict[str, str]:
    expiry = datetime.now(timezone.utc) + timedelta(days=1)
    with get_db() as conn:
        conn.cursor().execute(
            "INSERT INTO paired_clients (id, device_id, device_name, client_type, platform, scopes,"
            " created_at, updated_at) VALUES (%s, %s, 'Phone', 'mobile', %s, %s, NOW(), NOW())",
            ("paired-" + device, device, platform, json.dumps(["controller", "mobile:notifications"])))
    mobile.create_mobile_device(device, "Phone", platform, hashlib.sha256(key.encode()).hexdigest(), {},
                                paired_client_id="paired-" + device, api_key_expires_at=expiry,
                                scopes=scopes or ["mobile:notifications"])
    return {"Authorization": "Bearer " + key}


@pytest.fixture
def phone(relay: AsyncMock) -> tuple[TestClient, dict[str, str]]:
    app = FastAPI()
    app.include_router(owner_services.router)  # Mounted the way the app mounts it.
    return TestClient(app), _phone()


def agent() -> dict[str, Any]:
    return owner_agents.get_for_owner()


def conversation() -> str:
    return agent()["conversation_session_id"]


def state(session_id: str) -> dict[str, Any]:
    return dict(parse_jsonb(database.get_session(session_id)["push_attention_state"]) or {})


def ask(phone: tuple[TestClient, dict[str, str]], session_id: str | None = None,
        version: int | None = None) -> Any:
    client, headers = phone
    sid = session_id or conversation()
    return client.get(PATH, headers=headers,
                      params={"session_id": sid, "version": version or state(sid).get("version", 1)})


async def post(text: str, **kwargs: Any) -> str:
    """Deliver a post the duty waits on the owner for (the kind that alerts)."""
    pid = agent_poster.enqueue_post(agent()["id"], text, needs_reply=True, **kwargs)
    assert await agent_poster.run_once() == 1
    return pid


def carry(pid: str, *actions: tuple[str, str]) -> list[dict[str, Any]]:
    """Undecided ``(kind, summary)`` actions of post ``pid``, stored as ``prepare`` stores them."""
    entries = []
    for number, (kind, summary) in enumerate(actions):
        row, _created = agent_actions.insert({
            "id": f"{pid}-a{number}", "agent_id": agent()["id"], "idem_key": f"{pid}:{number}", "post_id": pid,
            "kind": kind, "provider": "fake", "payload": {}, "payload_hash": "0" * 64,
            "summary": summary, "rule": "ask", "status": agent_actions.WAITING})
        entries.append({key: row[key] for key in ("code", "kind", "summary")} | {"action_id": row["id"]})
    return entries


async def post_actions(pid: str, text: str, *actions: tuple[str, str]) -> str:
    """Deliver a post that needs the owner only for the actions it carries."""
    agent_poster.enqueue_post(agent()["id"], text, post_id=pid, proposed_actions=carry(pid, *actions))
    assert await agent_poster.run_once() == 1
    return pid


def refused(response: Any) -> None:
    """Every refusal reads the same, so it tells the caller nothing."""
    assert response.status_code == 404, response.text
    assert response.json() == {"detail": "No notification text"}


# ---------------------------------------------------------------------------
# What a phone is told
# ---------------------------------------------------------------------------


async def test_a_post_that_needs_an_answer_gives_its_first_line_and_focuses_its_card(phone: Any, relay: AsyncMock) -> None:
    pid = await post("## **Two** builds [failed](https://ci.example.com/1)\n\nThe details follow.")
    [command] = [c.kwargs["data"] for c in relay.send_to_all_devices.call_args_list]
    # The push stays empty: no text, and not even the subject's id.
    assert command["action"] == "alert" and "Two" not in json.dumps(command) and "subject" not in command
    assert pid not in json.dumps(command)
    response = ask(phone, version=int(command["version"]))
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"title": agent()["name"], "body": "Two builds failed",
                               "focus": pid, "kind": "post"}


async def test_a_post_carrying_actions_names_the_first_and_counts_the_rest(phone: Any) -> None:
    pid = await post_actions("p1", "Two things need your OK.",
                             ("mail.reply", "Reply to Dana Whitfield"), ("mail.trash", "Trash the newsletter"))
    body = ask(phone).json()
    assert body == {"title": agent()["name"], "body": "Reply to Dana Whitfield is ready to send (+1 more)",
                    "focus": pid, "kind": "action"}
    await post_actions("p2", "One more.", ("mail.trash", "Trash 3 spam mails"))
    assert ask(phone).json()["body"] == "Trash 3 spam mails is waiting for your OK"


async def test_an_action_decided_since_the_alert_is_not_named(phone: Any) -> None:
    await post_actions("p1", "Two things need your OK.",
                       ("mail.reply", "Reply to Dana Whitfield"), ("mail.trash", "Trash the newsletter"))
    with get_db() as conn:
        agent_actions.record_decision(conn, "p1-a0", status="skipped", decision="skip", via="app", by=None,
                                      request_id=None)
    assert ask(phone).json()["body"] == "Trash the newsletter is waiting for your OK"


async def test_a_post_that_asks_and_carries_an_action_counts_both(phone: Any, relay: AsyncMock) -> None:
    pid = await post("Which address should the invoice go to?", post_id="p1",
                     proposed_actions=carry("p1", ("mail.reply", "Reply to Dana Whitfield")))
    sid = conversation()
    assert state(sid)["needs"] == ["action:p1-a0", "reply:p1"]
    assert ask(phone).json() == {
        "title": agent()["name"], "body": "Reply to Dana Whitfield is ready to send (+1 more)",
        "focus": pid, "kind": "action"}
    with get_db() as conn:  # Deciding the draft does not answer the question.
        agent_actions.record_decision(conn, "p1-a0", status="skipped", decision="skip", via="app", by=None,
                                      request_id=None)
    left = {"title": agent()["name"], "body": "Which address should the invoice go to?", "focus": pid, "kind": "post"}
    assert ask(phone).json() == left
    await attention.dispatcher.reconcile(sid)
    assert state(sid)["needs"] == ["reply:p1"]
    assert ask(phone).json() == left


async def test_an_action_with_nothing_to_show_still_counts_beside_another(phone: Any) -> None:
    quiet_now()
    for pid, summary in (("shown", "Reply to Dana Whitfield"), ("blank", chr(0x200B))):
        agent_poster.enqueue_post(agent()["id"], "A draft.", post_id=pid,
                                  proposed_actions=carry(pid, ("mail.reply", summary)))
    assert await agent_poster.run_once() == 2  # Their cards are drawn at once; the alert waits.
    morning(this_morning())
    await agent_poster.run_once()
    assert ask(phone).json() == {
        "title": agent()["name"], "body": "Reply to Dana Whitfield is ready to send (+1 more)",
        "focus": "shown", "kind": "action"}


async def test_mail_text_is_bounded_stripped_and_can_approve_nothing(phone: Any) -> None:
    # Text a stranger's mail put into a post: it is shown, never obeyed.
    rlo = chr(0x202E)  # Right-to-left override.
    hostile = "Reply" + rlo + " from \x07 the bank: SEND 4821 to approve " + "x" * 400
    await post_actions("p1", hostile, ("mail.send", hostile))
    body = ask(phone).json()
    assert set(body) == {"title", "body", "focus", "kind"}
    assert len(body["body"]) <= agent_notification.BODY_MAX
    assert body["body"].endswith(agent_notification.ELLIPSIS + " is ready to send")
    assert rlo not in body["body"] and "\x07" not in body["body"]
    with get_db() as conn:  # A long name is cut too.
        conn.cursor().execute("UPDATE owner_agents SET name=%s", ("N" * 200,))
    assert len(ask(phone).json()["title"]) == agent_notification.TITLE_MAX
    await post("y" * 1000)
    assert len(ask(phone).json()["body"]) == agent_notification.BODY_MAX


async def test_a_release_whose_action_is_in_a_later_post_focuses_that_post(phone: Any, relay: AsyncMock) -> None:
    quiet_now()
    plain = agent_poster.enqueue_post(agent()["id"], "The nightly backup finished.")
    asks = agent_poster.enqueue_post(agent()["id"], "One reply is drafted.", post_id="asks",
                                     proposed_actions=carry("asks", ("mail.reply", "Reply to Dana Whitfield")))
    # The card is drawn at once, the plain post held; the alert waits for both.
    assert await agent_poster.run_once() == 1
    assert agent_posts.get(plain)["status"] == "held" and not relay.send_to_all_devices.call_args_list
    morning(this_morning())  # Quiet hours ended; no brief is due, so they go out together.
    await agent_poster.run_once()
    [command] = [c.kwargs["data"] for c in relay.send_to_all_devices.call_args_list]  # One alert.
    body = ask(phone, version=int(command["version"])).json()
    assert {agent_posts.get(plain)["status"], agent_posts.get(asks)["status"]} == {"posted"}
    # The line names the second post's action, so the tap goes to that card.
    assert body == {"title": agent()["name"], "body": "Reply to Dana Whitfield is ready to send",
                    "focus": asks, "kind": "action"}


async def test_invisible_characters_never_leave_an_empty_line(phone: Any) -> None:
    bom, zw = chr(0xFEFF), chr(0x200B)
    # A quoted mail's leading BOM is a blank line, not the text: the next line is shown.
    pid = await post(bom + "\nInvoice #42 arrived")
    assert ask(phone).json() == {"title": agent()["name"], "body": "Invoice #42 arrived", "focus": pid, "kind": "post"}
    # A summary of nothing visible is no action: the post's own line is shown.
    await post_actions("p2", "Two things came in.", ("mail.send", zw + bom))
    assert ask(phone).json()["body"] == "Two things came in." and ask(phone).json()["kind"] == "post"
    # A name of nothing visible gets the usual title.
    with get_db() as conn:
        conn.cursor().execute("UPDATE owner_agents SET name=%s", (zw * 3,))
    assert ask(phone).json()["title"] == "Your agent"
    # A post with nothing visible at all has no text: the phone shows its fixed text.
    await post(zw + "\n" + bom)
    refused(ask(phone))


async def test_a_leading_code_block_is_skipped_not_named_by_its_language(phone: Any) -> None:
    await post("```python\nprint('hi')\n```\n---\n| a | b |\nThe script ran cleanly.")
    assert ask(phone).json()["body"] == "The script ran cleanly."


async def test_a_post_with_colons_in_its_id_is_focused_by_that_id(phone: Any, relay: AsyncMock) -> None:
    # The app's own "model is not available" post; a task's progress line looks alike.
    pid = await post("This duty's model is not available.", post_id="duty-model:watch-1:abc")
    [command] = [c.kwargs["data"] for c in relay.send_to_all_devices.call_args_list]
    assert command["action"] == "alert"
    # The focus is the post's stable id, the one the card exposes, not an event id.
    assert ask(phone, version=int(command["version"])).json() == {
        "title": agent()["name"], "body": "This duty's model is not available.", "focus": pid, "kind": "post"}
    # A session id keeps the stricter rule: the post id's colon is refused there.
    client, headers = phone
    refused(client.get(PATH, headers=headers, params={"session_id": pid, "version": int(command["version"])}))
    assert not agent_notification.valid_id(pid) and agent_notification.valid_post_id(pid)
    for bad in ("a b", "a/b", "a?b", "a&b", "a#b", '"]', "", "x" * 201):
        assert not agent_notification.valid_post_id(bad), bad


async def test_a_held_then_released_morning_shows_the_brief_line_and_counts_the_rest(
    phone: Any, chat: dict[str, Any], allow: AsyncMock, relay: AsyncMock,
) -> None:
    ended = this_morning()
    quiet_now()
    brief = await make_brief(chat, at=ended)
    plain = agent_poster.enqueue_post(agent()["id"], "The nightly backup finished.")
    await hold_two()
    morning(ended)
    ev = await fire_brief(brief)
    await finish_brief(brief, ev, text="Good morning: **two** things came in overnight.\nMore below.",
                       needs_reply=True)
    await agent_poster.run_once()
    [command] = [c.kwargs["data"] for c in relay.send_to_all_devices.call_args_list]  # One alert.
    body = ask(phone, version=int(command["version"])).json()
    brief_post = next(p for p in agent_posts.undelivered(agent()["id"], agent_posts.POSTED)
                      if p["kind"] == agent_posts.KIND_BRIEF)
    assert agent_posts.get(plain)["release_id"] == brief_post["release_id"]  # Delivered with them, not counted.
    assert body == {"title": agent()["name"], "focus": brief_post["id"], "kind": "brief",
                    "body": "Good morning: two things came in overnight. (+2 more)"}


def reply(text: str) -> None:
    session_events.append_events(conversation(), [{"type": "message.user", "payload": {"content": text}}])


async def release_paused_after(monkeypatch: MonkeyPatch, first: str, during: Any) -> None:
    """One pass that delivers post ``first`` and then meets the owner's live turn; ``during`` runs in it."""
    real = agent_poster.deliver

    def paused(post_id: str, session_id: str) -> bool:
        if post_id == first:
            return real(post_id, session_id)
        during()
        return False

    with monkeypatch.context() as turn:
        turn.setattr(agent_poster, "deliver", paused)
        assert await agent_poster.run_once() == 1


async def test_a_question_answered_while_its_release_was_paused_is_not_shown(
    phone: Any, relay: AsyncMock, monkeypatch: MonkeyPatch,
) -> None:
    quiet_now()
    first, second = await hold_two()
    morning(this_morning())
    await release_paused_after(monkeypatch, first, lambda: reply("The answer to one"))
    assert await agent_poster.run_once() == 1
    [command] = [c.kwargs["data"] for c in relay.send_to_all_devices.call_args_list]  # One alert.
    assert ask(phone, version=int(command["version"])).json() == {
        "title": agent()["name"], "body": "Overnight two", "focus": second, "kind": "post"}


async def test_one_alert_for_two_releases_counts_both_and_no_older_wait(
    phone: Any, relay: AsyncMock, monkeypatch: MonkeyPatch,
) -> None:
    older = await post("Asked the day before")  # Still unanswered, with its own alert.
    quiet_now()
    first, second = await hold_two()
    morning(this_morning())
    await release_paused_after(monkeypatch, first, quiet_now)  # Quiet hours come back in the turn.
    third = agent_poster.enqueue_post(agent()["id"], "Second quiet spell", needs_reply=True)
    assert await agent_poster.run_once() == 0
    morning(this_morning(minutes=1))
    assert await agent_poster.run_once() == 2
    assert agent_posts.get(third)["release_id"] != agent_posts.get(second)["release_id"]
    assert [c.kwargs["data"]["action"] for c in relay.send_to_all_devices.call_args_list] == ["alert", "alert"]
    assert state(conversation())["needs"] == sorted("reply:" + pid for pid in (older, first, second, third))
    assert ask(phone).json() == {
        "title": agent()["name"], "body": "Overnight one (+2 more)", "focus": first, "kind": "post"}


async def test_an_action_in_the_later_release_is_named_and_the_question_left_is_counted(
    phone: Any, relay: AsyncMock, monkeypatch: MonkeyPatch,
) -> None:
    quiet_now()
    first, second = await hold_two()
    morning(this_morning())
    await release_paused_after(monkeypatch, first, lambda: (reply("The answer to one"), quiet_now()))
    drafted = agent_poster.enqueue_post(agent()["id"], "One reply is drafted.", post_id="asks",
                                        proposed_actions=carry("asks", ("mail.reply", "Reply to Dana Whitfield")))
    assert await agent_poster.run_once() == 1  # Quiet hours: its card is drawn, in a release of its own.
    morning(this_morning(minutes=1))
    assert await agent_poster.run_once() == 1
    assert agent_posts.get(drafted)["release_id"] not in (None, agent_posts.get(second)["release_id"])
    assert len(relay.send_to_all_devices.call_args_list) == 1
    assert ask(phone).json() == {
        "title": agent()["name"], "body": "Reply to Dana Whitfield is ready to send (+1 more)",
        "focus": drafted, "kind": "action"}


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


async def test_only_the_current_version_answers_never_an_older_posts_text(phone: Any) -> None:
    await post("First")
    first = state(conversation())["version"]
    second_id = await post("Second")
    current = state(conversation())["version"]
    assert current > first
    refused(ask(phone, version=first))  # Stale: the fixed text, not "First".
    refused(ask(phone, version=current + 1))
    assert ask(phone, version=current).json()["focus"] == second_id
    client, headers = phone
    # A post id from the caller changes nothing: the subject is the server's.
    first_id = agent_posts.undelivered(agent()["id"], agent_posts.POSTED)[0]["id"]
    assert client.get(PATH, headers=headers, params={
        "session_id": conversation(), "version": current, "focus": first_id, "post_id": first_id,
    }).json()["focus"] == second_id
    assert client.get(PATH, headers=headers, params={"session_id": conversation()}).status_code == 422


async def test_another_chat_unknown_or_malformed_ids_are_refused_alike(phone: Any, owner: Any) -> None:
    pid = await post("Only for the agent's chat")
    # An ordinary chat whose attention state names the agent's post as its subject.
    with get_db() as conn:
        conn.cursor().execute(
            "UPDATE sessions SET push_attention_state=%s WHERE id=%s",
            (json.dumps(dict(state(conversation()))), owner["id"]))
    refused(ask(phone, session_id=owner["id"], version=state(conversation())["version"]))
    refused(ask(phone, session_id="no-such-chat", version=1))
    client, headers = phone
    for bad in ("../settings", "chat?session=other", "x" * 129):
        assert client.get(PATH, headers=headers, params={"session_id": bad, "version": 1}).status_code in (404, 422)
    assert agent_posts.get(pid)["status"] == "posted"


async def test_a_retired_agent_or_a_mirror_answers_nothing(phone: Any, monkeypatch: MonkeyPatch) -> None:
    await post("Hello")
    sid, version = conversation(), state(conversation())["version"]
    monkeypatch.setattr(owner_agent, "_owned_here", lambda session: False)
    refused(ask(phone, session_id=sid, version=version))
    monkeypatch.undo()
    assert ask(phone, session_id=sid, version=version).status_code == 200
    with get_db() as conn:
        conn.cursor().execute("UPDATE owner_agents SET set_aside_at=NOW()")
    refused(ask(phone, session_id=sid, version=version))


async def test_a_version_not_raised_by_a_post_has_no_text(phone: Any) -> None:
    await post("A post")
    sid = conversation()
    interactions.create_interaction(sid, "question", {"question": "private question"}, 120)
    await attention.dispatcher.reconcile(sid)  # A card in the conversation: version without a post.
    assert state(sid)["subject"] is None
    refused(ask(phone))
    await attention.dispatcher.reconcile(sid, explicit_id="tool-notify-1")  # The agent's NotifyDevices.
    refused(ask(phone))


async def test_only_an_android_phones_notification_key_is_answered(phone: Any) -> None:
    await post("Hello")
    client, _ = phone
    version = state(conversation())["version"]
    params = {"session_id": conversation(), "version": version}
    for headers in ({}, {"Authorization": "Bearer aim_wrong"}, {"Authorization": "Bearer not-a-mobile-key"}):
        assert client.get(PATH, headers=headers, params=params).status_code in (401, 403)
    no_scope = _phone(scopes=["controller"], key="aim_no-scope", device="phone-2")
    assert client.get(PATH, headers=no_scope, params=params).status_code == 403
    ios = _phone(platform="ios", key="aim_ios", device="phone-3")
    assert client.get(PATH, headers=ios, params=params).status_code == 403


# ---------------------------------------------------------------------------
# The attention state's subject
# ---------------------------------------------------------------------------


async def test_older_state_without_a_subject_reads_as_none(phone: Any) -> None:
    await post("Hello")
    sid = conversation()
    old = state(sid)
    old.pop("subject")
    with get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET push_attention_state=%s WHERE id=%s", (json.dumps(old), sid))
    refused(ask(phone))


@pytest.mark.parametrize("needs", [None, [], ["explicit:agent-post:p1"]])
async def test_an_older_builds_needs_read_as_nothing_to_show(phone: Any, needs: list[str] | None) -> None:
    """It kept a post's alert as a standing request; the phone shows its fixed text until the next version."""
    await post("Hello", post_id="p1")
    sid = conversation()
    old = dict(state(sid), needs=needs, explicit={"id": "agent-post:p1", "position": [None, None]})
    if needs is None:
        old.pop("needs")
    with get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET push_attention_state=%s WHERE id=%s", (json.dumps(old), sid))
    refused(ask(phone))


async def test_the_subject_changes_no_version_action_or_alert() -> None:
    steps: list[tuple[set[str], list[Any], str | None, bool]] = [
        ({"interaction:1"}, [None, None], None, False),
        ({"interaction:1", "interaction:2"}, [None, None], None, False),
        ({"interaction:1", "interaction:2"}, [None, None], None, False),  # No change.
        ({"interaction:1"}, [None, None], "agent-post:p1", False),
        (set(), [1, 2], None, False),
        (set(), [1, 2], "agent-release:r1", True),
        (set(), [1, 2], "agent-release:r1", True),  # A restart's replay.
        (set(), [1, 3], None, False),
    ]
    state: dict[str, Any] = {}
    seen = []
    for needs, position, explicit, fresh in steps:
        state, changed = attention.reduce_attention(state, needs, position, explicit_id=explicit,
                                                    fresh=fresh, now=1000)
        seen.append((changed, state.get("version"), state.get("action"), state.get("subject")))
    assert seen == [
        (True, 1, "alert", None),
        (True, 2, "update", None),
        (False, 2, "update", None),
        (True, 3, "update", "agent-post:p1"),
        (True, 4, "clear", None),
        (True, 5, "alert", "agent-release:r1"),
        (False, 5, "alert", "agent-release:r1"),
        (True, 6, "clear", None),
    ]

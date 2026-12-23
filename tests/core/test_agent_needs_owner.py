"""When the agent's conversation needs the owner, and when it stops needing him.

Real producing paths on the test database: a duty made by talking runs and
reports through its ``DutyOutcome`` tool, the watch manager settles it, the
poster delivers its post, and the real attention dispatcher (a fake relay
underneath) decides what the phone is told. The rule: only a question,
permission or Vault card, an undecided action, the agent's own NotifyDevices,
or a post saying the work cannot go on without him. Everything else is news.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pytest import MonkeyPatch

from app.core import agent_actions, agent_poster, duty_runs, owner_agent, working_record
from app.core.session_modes import work_session_id
from app.core.watch_manager import WatchManager
from app.db import agent_actions as action_store
from app.db import agent_posts, database, interactions, session_events
from app.db import watches as store
from app.db.base import get_db
from app.services import attention_dispatcher as attention
from tests.api.test_agent_notification import WORKER, conversation, state
from tests.api.test_agent_notification import relay as relay
from tests.core.test_agent_actions import KIND, MAIL
from tests.core.test_agent_actions import mail as mail
from tests.core.test_duty_model_check import listed as listed
from tests.core.test_duty_model_check import offered as offered
from tests.core.test_duty_runs import (
    agent_id,
    book,
    duty_data,
    end,
    fire,
    make_duty,
    outcome_tool,
    pending_event,
    run_turn,
    settle_pass,
)
from tests.core.test_duty_runs import allow as allow
from tests.core.test_morning_brief import morning, quiet_now, this_morning
from tests.core.test_watch_duties import chat as chat
from tests.core.test_watches import owner as owner

pytestmark = pytest.mark.asyncio

LIST = "Three new entries matched:\n1. North\n2. South\n3. East\n\nWant me to sort them?"
QUESTION = [
    {"type": "turn.started", "payload": {}},
    {"type": "assistant.text_delta", "payload": {"text": "All filed. Do you want me to sort them as well?"}},
    {"type": "turn.completed", "payload": {}},
]


def sent(relay: AsyncMock) -> list[str]:
    return [call.kwargs["data"]["action"] for call in relay.send_to_all_devices.call_args_list]


def says_needs_you() -> bool:
    """What the sidebar's agent row is told (the Agent GET)."""
    entry = owner_agent.view(owner_agent.local_active())
    return bool(entry["waiting_count"] or entry["needs_reply"])


async def scan() -> None:
    """One dispatcher pass over the agent's conversation, as the 15 s scan makes it."""
    await attention.dispatcher.reconcile(conversation())


def reply(text: str = "Use the first one") -> None:
    session_events.append_events(conversation(), [{"type": "message.user", "payload": {"content": text}}])


async def finish_run(watch: dict[str, Any], ev: dict[str, Any], **args: Any) -> str:
    """The run reports ``args`` through its tool and settles; its post is delivered."""
    turn = run_turn(ev)
    result = await outcome_tool(ev, watch)[duty_runs.OUTCOME_TOOL].handler(args)
    assert not result.get("is_error"), result
    book(work_session_id(ev["id"]), turn, 0.01)
    end(turn)
    assert (await settle_pass(watch, ev))["status"] == "delivered"
    await agent_poster.run_once()
    return duty_runs.post_id(ev["id"])


async def run_duty(chat: dict[str, Any], **args: Any) -> str:
    watch = await make_duty(chat)
    return await finish_run(watch, await fire(watch, pending_event(watch)), **args)


async def run_with_action(chat: dict[str, Any], count: int = 1) -> tuple[str, list[dict[str, Any]]]:
    """A duty run that prepared ``count`` mails for the owner to decide."""
    watch = await make_duty(chat)
    ev = await fire(watch, pending_event(watch))
    actions = [await agent_actions.prepare(
        agent_id(), KIND, dict(MAIL, subject=f"Mail {n}"), summary=f"Reply {n}", why=None,
        idem_key=f"{ev['id']}:{n}", event_id=ev["id"], watch_id=watch["id"]) for n in range(count)]
    return await finish_run(watch, ev, outcome="post", text="Drafted for you."), actions


async def decide(action: dict[str, Any], decision: str = "skip") -> None:
    await agent_actions.decide(action["id"], decision, via="app", expected_hash=action["payload_hash"])


# ---------------------------------------------------------------------------
# A duty's post
# ---------------------------------------------------------------------------


async def test_a_duty_that_reports_a_list_is_shown_and_alerts_nobody(
    chat: dict[str, Any], allow: AsyncMock, relay: AsyncMock,
) -> None:
    pid = await run_duty(chat, outcome="post", text=LIST)
    assert agent_posts.get(pid)["status"] == "posted" and agent_posts.get(pid)["session_id"] == conversation()
    await scan()
    assert sent(relay) == [] and not state(conversation()).get("needs")
    assert not says_needs_you()


async def test_a_post_the_duty_waits_on_alerts_once_and_clears_on_the_owners_reply(
    chat: dict[str, Any], allow: AsyncMock, relay: AsyncMock,
) -> None:
    pid = await run_duty(chat, outcome="post", text="Which folder should I file these in?", needs_reply=True)
    assert sent(relay) == ["alert"] and says_needs_you()
    assert state(conversation())["needs"] == ["reply:" + pid]
    # Later passes, and a dispatcher started again, never alert it twice.
    await agent_poster.run_once()
    replacement = attention.AttentionDispatcher(relay)
    replacement.worker_id = lambda: WORKER  # type: ignore[method-assign]
    await replacement.reconcile(conversation(), explicit_id=agent_posts.event_id_for(pid))
    await replacement.reconcile(conversation())
    assert sent(relay).count("alert") == 1
    reply()
    await scan()
    assert sent(relay)[-1] == "clear" and not says_needs_you()
    # Delivered again after his answer (files attached, say), it is not asked again.
    with get_db() as conn:
        conn.cursor().execute("UPDATE agent_posts SET status='pending',revision=1,event_id=%s WHERE id=%s",
                              (agent_posts.event_id_for(pid) + ":1", pid))
    assert await agent_poster.run_once() == 1
    await scan()
    assert sent(relay).count("alert") == 1 and not says_needs_you()


async def test_the_flag_survives_a_restart_between_the_report_and_the_post(
    chat: dict[str, Any], allow: AsyncMock, relay: AsyncMock, monkeypatch: MonkeyPatch,
) -> None:
    watch = await make_duty(chat)
    ev = await fire(watch, pending_event(watch))
    turn = run_turn(ev)
    await outcome_tool(ev, watch)[duty_runs.OUTCOME_TOOL].handler(
        {"outcome": "post", "text": "Which one?", "needs_reply": True})
    book(work_session_id(ev["id"]), turn, 0.01)
    end(turn)
    real = duty_runs._post
    monkeypatch.setattr(duty_runs, "_post", lambda *_a: (_ for _ in ()).throw(RuntimeError("process killed")))
    with pytest.raises(RuntimeError):
        await settle_pass(watch, ev)
    assert agent_posts.get(duty_runs.post_id(ev["id"])) is None
    monkeypatch.setattr(duty_runs, "_post", real)
    with get_db() as conn:  # The restarted manager holds a new lease.
        conn.cursor().execute("UPDATE watch_events SET lease_until=NULL,lease_owner=NULL WHERE id=%s", (ev["id"],))
    await settle_pass(watch, ev)
    assert agent_posts.get(duty_runs.post_id(ev["id"]))["needs_reply"] is True
    await agent_poster.run_once()
    assert sent(relay) == ["alert"]


async def test_the_tool_takes_the_flag_only_with_a_post(chat: dict[str, Any], allow: AsyncMock) -> None:
    watch = await make_duty(chat)
    ev = await fire(watch, pending_event(watch))
    run_turn(ev)
    tool = outcome_tool(ev, watch)[duty_runs.OUTCOME_TOOL].handler
    for args, message in (
        ({"outcome": "nothing", "needs_reply": True}, "use outcome 'post'"),
        ({"outcome": "post", "text": "Which one?", "needs_reply": "yes"}, "true or false"),
    ):
        refused = await tool(args)
        assert refused["is_error"] and message in refused["content"][0]["text"]
    assert store.outcome(ev["id"]) is None  # Nothing recorded: the run can still correct itself.
    assert not (await tool({"outcome": "post", "text": "Which one?", "needs_reply": True})).get("is_error")
    # The first record wins, its flag included.
    assert (await tool({"outcome": "post", "text": "Which one?"}))["is_error"]
    assert store.outcome(ev["id"])["needs_reply"]


async def test_a_failed_run_and_the_pause_after_three_are_news(
    chat: dict[str, Any], allow: AsyncMock, relay: AsyncMock,
) -> None:
    watch = await make_duty(chat)
    for _ in range(3):
        ev = await fire(store.get(watch["id"]), pending_event(watch))
        turn = run_turn(ev)
        book(work_session_id(ev["id"]), turn, 0.001)
        end(turn, "aborted", stop_reason="error", error="provider failed")
        await settle_pass(watch, ev)
        await agent_poster.run_once()
    assert agent_posts.get(duty_runs.post_id(ev["id"]))["text"].endswith("so I paused this duty.")
    assert sent(relay) == [] and not says_needs_you()


async def test_a_duty_stuck_without_its_model_needs_an_answer(
    chat: dict[str, Any], allow: AsyncMock, offered: set[str], relay: AsyncMock,
) -> None:
    watch = await make_duty(chat, duty=dict(duty_data()["duty"], model="claude-opus-4-6"))
    offered.add("claude-opus-4-6")  # No longer offered here.
    pending_event(watch)
    await WatchManager().run_once()
    await agent_poster.run_once()
    assert sent(relay) == ["alert"] and says_needs_you()
    reply("Use haiku")
    await scan()
    assert sent(relay) == ["alert", "clear"] and not says_needs_you()


async def test_a_later_request_alerts_again_once_the_owner_has_written(
    chat: dict[str, Any], allow: AsyncMock, relay: AsyncMock, mail: Any,
) -> None:
    """An undecided card can wait for days: it does not swallow what comes after his next message."""
    await run_with_action(chat)
    agent_poster.enqueue_post(agent_id(), "Which folder?", needs_reply=True)
    await agent_poster.run_once()
    assert sent(relay) == ["alert", "update"]  # Still the same unanswered episode.
    reply("The first folder")
    await scan()
    agent_poster.enqueue_post(agent_id(), "Which year?", needs_reply=True)
    await agent_poster.run_once()
    assert sent(relay) == ["alert", "update", "update", "alert"]


async def test_a_rewind_does_not_bring_back_an_answered_post(
    chat: dict[str, Any], allow: AsyncMock, relay: AsyncMock,
) -> None:
    await run_duty(chat, outcome="post", text="Which folder?", needs_reply=True)
    seq = session_events.append_events(conversation(), [
        {"type": "message.user", "payload": {"content": "The first"}}])[0]
    await scan()
    with get_db() as conn:  # His answer is later than the post (this clock only counts seconds).
        conn.cursor().execute("UPDATE agent_posts SET posted_at='2026-01-01 08:00:00'")
    session_events.append_events(conversation(), [{"type": "transcript.rewound", "payload": {"from_seq": seq}}])
    assert database.get_session(conversation())["last_user_message_seq"] is None
    await scan()
    assert sent(relay) == ["alert", "clear"] and not says_needs_you()


# ---------------------------------------------------------------------------
# An action card
# ---------------------------------------------------------------------------


async def test_deciding_the_last_action_clears_without_a_reply(
    chat: dict[str, Any], allow: AsyncMock, relay: AsyncMock, mail: Any, monkeypatch: MonkeyPatch,
) -> None:
    _pid, (first, second) = await run_with_action(chat, count=2)
    assert sent(relay) == ["alert"] and says_needs_you()
    woken: list[str] = []
    monkeypatch.setattr(attention, "wake", woken.append)
    await decide(first)
    assert woken == [conversation()]  # Not left to the next scan.
    await scan()
    assert sent(relay) == ["alert", "update"] and says_needs_you()
    await decide(second)
    await scan()
    assert sent(relay) == ["alert", "update", "clear"] and not says_needs_you()
    assert state(conversation())["needs"] == []


async def test_open_screens_read_the_agent_again_when_a_post_or_a_decision_changes_it(
    chat: dict[str, Any], allow: AsyncMock, relay: AsyncMock, mail: Any, monkeypatch: MonkeyPatch,
) -> None:
    """The row must not lag the phone until its next poll, here or on a paired worker."""
    from app.core.global_events import global_events
    from app.network import startup

    told: list[tuple[Any, ...]] = []
    monkeypatch.setattr(global_events, "resources_changed", lambda *names, **_kw: told.append(names))
    _pid, (action,) = await run_with_action(chat)
    assert (owner_agent.RESOURCE,) in told
    told.clear()
    await decide(action)
    assert (owner_agent.RESOURCE,) in told
    told.clear()
    await agent_poster.run_once()
    assert (owner_agent.RESOURCE,) not in told  # Nothing delivered, nothing said.
    startup._on_applied([("system_settings", owner_agent.DIRECTORY_PREFIX + "dev_other", "upsert")])
    assert (owner_agent.RESOURCE,) in told


async def test_an_approved_action_is_no_longer_waiting(
    chat: dict[str, Any], allow: AsyncMock, relay: AsyncMock, mail: Any,
) -> None:
    _pid, (action,) = await run_with_action(chat)
    await decide(action, "approve")
    await scan()
    assert sent(relay) == ["alert", "clear"]
    # Nobody could confirm the send: it needs him again, under the same alert.
    with get_db() as conn:
        conn.cursor().execute("UPDATE agent_actions SET status=%s WHERE id=%s", (action_store.UNSURE, action["id"]))
    assert says_needs_you()
    await scan()
    assert state(conversation())["needs"] == ["action:" + action["id"]]


async def test_an_action_decided_in_quiet_hours_leaves_the_morning_silent(
    chat: dict[str, Any], allow: AsyncMock, relay: AsyncMock, mail: Any,
) -> None:
    quiet_now()
    _pid, (action,) = await run_with_action(chat)  # The card is drawn at once.
    await scan()
    assert sent(relay) == [] and says_needs_you()  # Its alert waits; the row says so already.
    await decide(action)
    morning(this_morning())
    await agent_poster.run_once()
    await scan()
    assert sent(relay) == [] and not says_needs_you()


# ---------------------------------------------------------------------------
# Typed questions, cards and NotifyDevices in the conversation
# ---------------------------------------------------------------------------


async def test_a_typed_question_alerts_in_an_ordinary_chat_and_not_in_the_agents(
    chat: dict[str, Any], owner: dict[str, Any], relay: AsyncMock,
) -> None:
    for sid in (conversation(), owner["id"]):
        session_events.append_events(sid, QUESTION)
        await attention.dispatcher.reconcile(sid)
    [command] = [call.kwargs["data"] for call in relay.send_to_all_devices.call_args_list]
    assert (command["session_id"], command["action"]) == (owner["id"], "alert")
    assert state(owner["id"])["needs"][0].startswith("prose:") and not state(conversation()).get("needs")
    # The projection itself is untouched: only its readers leave the agent's chat out.
    assert database.get_session(conversation())["last_assistant_question_seq"] is not None
    # Retired, the conversation is an ordinary chat again.
    assert (await owner_agent.retire_here())["retired"]
    await attention.dispatcher.reconcile(chat["id"])
    assert state(chat["id"])["needs"][0].startswith("prose:") and sent(relay) == ["alert", "alert"]


def recorded(session_id: str) -> str:
    return {row["session"]: row["state"] for row in working_record.live_sessions()}[session_id]


async def test_the_working_record_follows_the_rule_here_and_after_a_retire(
    chat: dict[str, Any], owner: dict[str, Any],
) -> None:
    for sid in (chat["id"], owner["id"]):
        session_events.append_events(sid, QUESTION)
    assert (recorded(chat["id"]), recorded(owner["id"])) == ("in_flight", "needs_owner")
    card = interactions.create_interaction(chat["id"], "question", {"question": "Which one?"}, 120)
    assert recorded(chat["id"]) == "needs_owner"  # A question card still is one.
    interactions.cancel_interaction(card["id"])
    assert (await owner_agent.retire_here())["retired"]
    assert recorded(chat["id"]) == "needs_owner"


async def test_the_working_record_follows_the_rule_for_a_mirrored_agent_chat(
    chat: dict[str, Any], owner: dict[str, Any], monkeypatch: MonkeyPatch,
) -> None:
    """The agent lives on a paired worker: this one knows its chat by the published copy."""
    session_events.append_events(owner["id"], QUESTION)
    assert recorded(owner["id"]) == "needs_owner"
    database.set_system_setting(owner_agent.DIRECTORY_PREFIX + "dev_paired", json.dumps([{
        "id": "agent-remote", "name": "Agent", "conversation_session_id": owner["id"],
        "created_at": "2026-12-01T00:00:00+00:00"}]))
    monkeypatch.setattr(owner_agent, "_member_ids", lambda: {"dev_paired"})
    assert recorded(owner["id"]) == "in_flight"


async def test_a_question_card_and_the_agents_own_notification_still_alert(
    chat: dict[str, Any], relay: AsyncMock,
) -> None:
    card = interactions.create_interaction(conversation(), "question", {"question": "Which one?"}, 120)
    await scan()
    interactions.answer_interaction(card["id"], {})
    await scan()
    assert sent(relay) == ["alert", "clear"]
    await attention.dispatcher.reconcile(conversation(), explicit_id="tool-notify-1")
    # As before it waits for his message: a scan, or news, does not end it.
    agent_poster.enqueue_post(agent_id(), "The nightly backup finished.")
    await agent_poster.run_once()
    await scan()
    assert sent(relay) == ["alert", "clear", "alert"]
    assert state(conversation())["needs"] == ["explicit:tool-notify-1"]
    reply("Thanks")
    await scan()
    assert sent(relay)[-1] == "clear"


# ---------------------------------------------------------------------------
# State an older build left behind
# ---------------------------------------------------------------------------


def left_behind(needs: set[str], explicit_id: str | None = None) -> None:
    """The conversation's attention state as the build before this one stored it, delivered."""
    session = database.get_session(conversation())
    position = [session["last_user_message_epoch"], session["last_user_message_seq"]]
    old, changed = attention.reduce_attention({}, needs, position, explicit_id=explicit_id)
    assert changed and old["needs"]
    with get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET push_attention_state=%s WHERE id=%s",
                              (json.dumps(dict(old, pending=False)), conversation()))


async def test_a_conversation_stuck_on_a_typed_question_clears_by_itself(
    chat: dict[str, Any], relay: AsyncMock,
) -> None:
    session_events.append_events(conversation(), QUESTION)
    row = database.get_session(conversation())
    left_behind({f"prose:{row['last_assistant_question_epoch']}:{row['last_assistant_question_seq']}"})
    await scan()
    assert sent(relay) == ["clear"] and state(conversation())["needs"] == []
    await scan()
    assert sent(relay) == ["clear"]


@pytest.mark.parametrize("released", [False, True])
async def test_a_plain_posts_old_request_clears_by_itself(
    chat: dict[str, Any], allow: AsyncMock, relay: AsyncMock, released: bool,
) -> None:
    pid = await run_duty(chat, outcome="post", text=LIST)
    left_behind(set(), "agent-release:r1" if released else agent_posts.event_id_for(pid))
    await scan()
    assert sent(relay) == ["clear"] and state(conversation())["needs"] == []


async def test_an_old_request_for_an_undecided_action_keeps_waiting_for_the_decision(
    chat: dict[str, Any], allow: AsyncMock, relay: AsyncMock, mail: Any,
) -> None:
    pid, (action,) = await run_with_action(chat)
    left_behind(set(), agent_posts.event_id_for(pid))
    relay.send_to_all_devices.reset_mock()
    await scan()
    assert state(conversation())["needs"] == ["action:" + action["id"]]
    assert "alert" not in sent(relay)  # He was told by the build before.
    await decide(action)
    await scan()
    assert sent(relay)[-1] == "clear"


async def test_a_notification_an_older_build_raised_still_waits_for_the_owner(
    chat: dict[str, Any], relay: AsyncMock,
) -> None:
    left_behind(set(), "tool-notify-1")
    await scan()
    assert sent(relay) == [] and state(conversation())["needs"] == ["explicit:tool-notify-1"]


async def test_a_retired_agents_old_request_does_not_stay_on_its_chat(
    chat: dict[str, Any], allow: AsyncMock, relay: AsyncMock,
) -> None:
    pid = await run_duty(chat, outcome="post", text="Which folder?", needs_reply=True)
    left_behind(set(), agent_posts.event_id_for(pid))
    relay.send_to_all_devices.reset_mock()
    assert (await owner_agent.retire_here())["retired"]
    await attention.dispatcher.reconcile(chat["id"])
    assert sent(relay) == ["clear"]

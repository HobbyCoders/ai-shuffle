"""When the agent's conversation needs the owner, and when it stops needing him.

Real producing paths on the test database: a duty made by talking runs and
reports through its ``DutyOutcome`` tool, the watch manager settles it, the
poster delivers its post, and the real attention dispatcher (a fake relay
underneath) decides what the phone is told. The rule: only a question,
permission or Vault card, an undecided action, the agent's own NotifyDevices,
or a post saying the work cannot go on without him. Everything else is news.
"""

from __future__ import annotations

import contextlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pytest import MonkeyPatch

from app.core import agent_actions, agent_poster, duty_runs, owner_agent, working_record
from app.core.session_modes import work_session_id
from app.core.watch_manager import WatchManager
from app.db import agent_actions as action_store
from app.db import agent_posts, database, interactions, session_events, turns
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


async def run_with_action(chat: dict[str, Any], count: int = 1, **args: Any) -> tuple[str, list[dict[str, Any]]]:
    """A duty run that prepared ``count`` mails for the owner to decide."""
    watch = await make_duty(chat)
    ev = await fire(watch, pending_event(watch))
    actions = [await agent_actions.prepare(
        agent_id(), KIND, dict(MAIL, subject=f"Mail {n}"), summary=f"Reply {n}", why=None,
        idem_key=f"{ev['id']}:{n}", event_id=ev["id"], watch_id=watch["id"]) for n in range(count)]
    return await finish_run(watch, ev, outcome="post", text="Drafted for you.", **args), actions


def unsure(action: dict[str, Any]) -> None:
    """Nobody could confirm that the approved action was carried out."""
    with get_db() as conn:
        conn.cursor().execute("UPDATE agent_actions SET status=%s WHERE id=%s", (action_store.UNSURE, action["id"]))


def rewind(from_seq: int) -> None:
    session_events.append_events(conversation(), [{"type": "transcript.rewound", "payload": {"from_seq": from_seq}}])


def post_seq(pid: str) -> int:
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT seq FROM session_events WHERE id=%s", (agent_posts.get(pid)["event_id"],))
        return c.fetchone()["seq"]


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
        conn.cursor().execute("UPDATE session_events SET created_at='2026-01-01 08:00:00' WHERE id LIKE 'agent-post:%%'")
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


@pytest.mark.parametrize("broken", ["publish", "wake", "conversation"])
async def test_a_decision_stands_when_telling_the_phone_fails(
    chat: dict[str, Any], allow: AsyncMock, relay: AsyncMock, mail: Any, monkeypatch: MonkeyPatch, broken: str,
) -> None:
    """It is already saved: an error after it would read as a failed decision."""
    _pid, (action,) = await run_with_action(chat)
    woken: list[str] = []
    monkeypatch.setattr(attention, "wake", woken.append)

    def fail(*_args: Any) -> None:
        raise RuntimeError("not now")

    if broken == "publish":
        monkeypatch.setattr(owner_agent, "publish", fail)
    elif broken == "wake":
        monkeypatch.setattr(attention, "wake", fail)
    else:
        monkeypatch.setattr(owner_agent, "local_active", lambda: {"id": action["agent_id"]})
    await decide(action)
    assert action_store.get(action["id"])["status"] == action_store.SKIPPED
    # A failed copy does not hold back the alert; without a conversation there is none.
    assert woken == ([conversation()] if broken == "publish" else [])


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
    unsure(action)
    assert says_needs_you()
    await agent_poster.run_once()
    await scan()
    assert state(conversation())["needs"] == ["action:" + action["id"]]
    assert sent(relay) == ["alert", "clear", "update"]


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


def recorded(session_id: str) -> str | None:
    """The state the working record shows other chats for ``session_id``, or None."""
    return {row["session"]: row["state"] for row in working_record.live_sessions()}.get(session_id)


async def test_the_working_record_leaves_the_agent_out_until_it_retires(
    chat: dict[str, Any], owner: dict[str, Any],
) -> None:
    for sid in (chat["id"], owner["id"]):
        session_events.append_events(sid, QUESTION)
    assert (recorded(chat["id"]), recorded(owner["id"])) == (None, "needs_owner")
    card = interactions.create_interaction(chat["id"], "question", {"question": "Which one?"}, 120)
    assert recorded(chat["id"]) is None  # His sidebar and phone say so, not other chats.
    interactions.cancel_interaction(card["id"])
    assert (await owner_agent.retire_here())["retired"]
    assert recorded(chat["id"]) == "needs_owner"


def publish_as_remote_agent(session_id: str, monkeypatch: MonkeyPatch) -> None:
    """The agent lives on a paired worker: this one knows its chat by the published copy."""
    database.set_system_setting(owner_agent.DIRECTORY_PREFIX + "dev_paired", json.dumps([{
        "id": "agent-remote", "name": "Agent", "conversation_session_id": session_id,
        "created_at": "2026-12-01T00:00:00+00:00"}]))
    monkeypatch.setattr(owner_agent, "_member_ids", lambda: {"dev_paired"})


async def test_the_working_record_leaves_a_mirrored_agent_chat_out(
    chat: dict[str, Any], owner: dict[str, Any], monkeypatch: MonkeyPatch,
) -> None:
    session_events.append_events(owner["id"], QUESTION)
    assert recorded(owner["id"]) == "needs_owner"
    publish_as_remote_agent(owner["id"], monkeypatch)
    assert recorded(owner["id"]) is None


async def record_tool(session_id: str, **args: Any) -> dict[str, Any]:
    from app.mcp.inproc import tool
    from app.mcp.working_record_tools import build_tools

    [registered] = build_tools(tool, is_admin=True, session_id=session_id)
    result = await registered.handler(args)
    text = result["content"][0]["text"]
    return {"error": text} if result.get("isError") else json.loads(text)


@pytest.mark.parametrize("remote", [False, True])
async def test_the_agents_replies_reach_no_other_chats_working_record(
    chat: dict[str, Any], owner: dict[str, Any], monkeypatch: MonkeyPatch, remote: bool,
) -> None:
    """#2339: the record rides in every owner chat's turn, so the agent's chat id
    and what it told the owner showed up in chats that may not discover it."""
    reader, peer = "ordinary-chat", "peer-chat"
    for sid in (reader, peer):
        database.create_session(sid, owner["profile_id"], title=sid, mode="chat", is_active=True)
    agent = chat["id"]
    if remote:
        agent = owner["id"]
        publish_as_remote_agent(agent, monkeypatch)
    for sid, words in ((agent, "PRIVATE-REPLY"), (peer, "PEER-REPLY")):
        working_record.record_report(sid, {
            "task_id": sid, "agent_message_turn_id": "turn-1", "status": "completed",
            "summary": words, "title": sid, "needs_owner": [words + "-NEED"]})
    # A chat the agent started reports as the ordinary chat it is.
    working_record.record_report(agent, {
        "task_id": "started-by-agent", "agent_message_turn_id": "turn-1",
        "status": "completed", "summary": "STARTED-WORK"})
    shared = (await record_tool(agent, action="add", kind="decision", content="SHARED-DECISION"))["item_id"]

    page = await record_tool(reader, action="list", limit=100)
    for text in (json.dumps(page), working_record.turn_note(reader)):
        assert "PRIVATE-REPLY" not in text and agent not in text
        for kept in ("PEER-REPLY", "PEER-REPLY-NEED", "STARTED-WORK", "SHARED-DECISION", peer):
            assert kept in text
    # One directory read serves the live sessions and the items alike.
    lookup, reads = owner_agent.private_conversation_ids, []
    monkeypatch.setattr(owner_agent, "private_conversation_ids", lambda: reads.append(1) or lookup())
    working_record.summary(reader)
    working_record.snapshot(reader)
    assert len(reads) == 2
    # Paging counts only what the reader can see.
    first = await record_tool(reader, action="list", limit=len(page["items"]))
    assert len(first["items"]) == len(page["items"]) and first["next_offset"] is None
    detail = await record_tool(reader, action="get", item_id=shared)
    assert (detail["content"], detail["session"], detail["turn"]) == ("SHARED-DECISION", None, None)

    own = (await record_tool(agent, action="list", limit=100))["items"]
    private = [item["id"] for item in own if "PRIVATE-REPLY" in item["text"]]
    assert len(private) == 2  # The agent still has its own report and need.
    for item_id in private:
        assert "error" in await record_tool(reader, action="get", item_id=item_id)
        assert await record_tool(reader, action="resolve", item_id=item_id) == {"resolved": False}
        assert await record_tool(agent, action="resolve", item_id=item_id) == {"resolved": True}
    assert await record_tool(reader, action="resolve", item_id=shared) == {"resolved": True}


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


# ---------------------------------------------------------------------------
# The agent's own NotifyDevices request on the row
# ---------------------------------------------------------------------------


async def test_the_row_says_needs_you_while_the_agents_own_request_stands(
    chat: dict[str, Any], relay: AsyncMock, monkeypatch: MonkeyPatch,
) -> None:
    from app.core.global_events import global_events

    told: list[tuple[Any, ...]] = []
    monkeypatch.setattr(global_events, "resources_changed", lambda *names, **_kw: told.append(names))
    assert not says_needs_you()
    await attention.dispatcher.reconcile(conversation(), explicit_id="tool-notify-1")
    assert sent(relay) == ["alert"] and says_needs_you()
    # The copy other workers draw the row from says the same, and screens read it now.
    assert owner_agent.directory_entry(owner_agent.local_active())["needs_reply"] is True
    assert told.count((owner_agent.RESOURCE,)) == 1
    reply("On it")
    assert not says_needs_you()  # At once, not at the dispatcher's next scan.
    await scan()
    assert sent(relay) == ["alert", "clear"] and not says_needs_you()
    assert told.count((owner_agent.RESOURCE,)) == 2


async def test_a_posts_old_request_does_not_hold_the_row(
    chat: dict[str, Any], allow: AsyncMock, relay: AsyncMock,
) -> None:
    pid = await run_duty(chat, outcome="post", text=LIST)
    left_behind(set(), agent_posts.event_id_for(pid))
    assert not says_needs_you()


# ---------------------------------------------------------------------------
# An alert that is cut off
# ---------------------------------------------------------------------------


class WorkerStopped(BaseException):
    """The process ends here: nothing after it runs, as an error handler would."""


@pytest.mark.parametrize("released", [False, True])
@pytest.mark.parametrize("committed", [False, True])
async def test_a_scan_between_a_cut_off_alert_and_its_retry_changes_nothing(
    chat: dict[str, Any], relay: AsyncMock, monkeypatch: MonkeyPatch, released: bool, committed: bool,
) -> None:
    """The worker stops as the alert is raised: before its transaction commits, or right after."""
    if released:
        quiet_now()
    pid = agent_poster.enqueue_post(agent_id(), "Which folder?", needs_reply=True)
    if released:
        await agent_poster.run_once()
        morning(this_morning())

    async def stopped(session_id: str, explicit_id: str, *, fresh: bool = False) -> None:
        with monkeypatch.context() as cut:
            if not committed:
                cut.setattr(attention, "reduce_attention", lambda *a, **k: (_ for _ in ()).throw(RuntimeError()))
            with contextlib.suppress(RuntimeError):
                attention._transition(session_id, WORKER, set(), explicit_id, fresh)
        raise WorkerStopped

    with monkeypatch.context() as running, pytest.raises(WorkerStopped):
        running.setattr(attention.dispatcher, "reconcile", stopped)
        await agent_poster.run_once()
    assert agent_posts.get(pid)["status"] == "posted" and sent(relay) == []
    assert bool(agent_posts.get(pid)["alerted_at"]) is committed
    await scan()  # The dispatcher starts first.
    await agent_poster.run_once()
    await scan()
    await agent_poster.run_once()
    assert sent(relay) == ["alert"] and state(conversation())["needs"] == ["reply:" + pid]
    reply()
    await scan()
    assert sent(relay) == ["alert", "clear"]


async def test_an_alert_that_failed_is_tried_again(
    chat: dict[str, Any], relay: AsyncMock, monkeypatch: MonkeyPatch,
) -> None:
    pid = agent_poster.enqueue_post(agent_id(), "Which folder?", needs_reply=True)
    with monkeypatch.context() as broken:
        broken.setattr(attention, "reduce_attention", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("database")))
        await agent_poster.run_once()
    assert agent_posts.get(pid)["status"] == "posted" and not agent_posts.get(pid)["alerted_at"]
    await agent_poster.run_once()
    await agent_poster.run_once()
    assert sent(relay) == ["alert"] and agent_posts.get(pid)["alerted_at"]


async def test_a_push_the_relay_refused_is_sent_again_without_a_second_alert(
    chat: dict[str, Any], relay: AsyncMock,
) -> None:
    taken = relay.send_to_all_devices.return_value
    relay.send_to_all_devices.side_effect = RuntimeError("relay down")
    agent_poster.enqueue_post(agent_id(), "Which folder?", needs_reply=True)
    await agent_poster.run_once()
    assert state(conversation())["pending"] is True
    relay.send_to_all_devices.side_effect = None
    relay.send_to_all_devices.return_value = taken
    await agent_poster.run_once()
    await scan()
    await scan()
    episodes = [call.kwargs["data"]["episode"] for call in relay.send_to_all_devices.call_args_list]
    assert sent(relay) == ["alert", "alert"] and len(set(episodes)) == 1  # The same one, tried twice.


@pytest.mark.parametrize("released", [False, True])
@pytest.mark.parametrize("worker", [None, "another-worker"])
async def test_a_worker_that_cannot_alert_tries_once_and_keeps_no_backlog(
    chat: dict[str, Any], relay: AsyncMock, monkeypatch: MonkeyPatch, released: bool, worker: str | None,
) -> None:
    """Not in a network, or no longer the conversation's worker."""
    if released:
        quiet_now()
    pid = agent_poster.enqueue_post(agent_id(), "Which folder?", needs_reply=True)
    if released:
        await agent_poster.run_once()
        morning(this_morning())
    monkeypatch.setattr(attention.dispatcher, "worker_id", lambda: worker)
    await agent_poster.run_once()
    assert agent_posts.get(pid)["alerted_at"] and says_needs_you()
    assert agent_posts.alerts_due(agent_id(), conversation()) == []
    monkeypatch.setattr(attention.dispatcher, "worker_id", lambda: WORKER)
    await agent_poster.run_once()
    await scan()
    assert "alert" not in sent(relay)


# ---------------------------------------------------------------------------
# Rewinds
# ---------------------------------------------------------------------------


async def test_a_post_the_owner_rewound_away_stops_waiting(
    chat: dict[str, Any], allow: AsyncMock, relay: AsyncMock,
) -> None:
    pid = await run_duty(chat, outcome="post", text="Which folder?", needs_reply=True)
    rewind(post_seq(pid) + 1)  # After it: the card is still there.
    await scan()
    assert says_needs_you() and sent(relay) == ["alert"]
    rewind(post_seq(pid))
    assert not says_needs_you()
    await scan()
    assert sent(relay) == ["alert", "clear"]


async def test_a_post_shown_again_after_the_rewind_waits_again(
    chat: dict[str, Any], allow: AsyncMock, relay: AsyncMock,
) -> None:
    pid = await run_duty(chat, outcome="post", text="Which folder?", needs_reply=True)
    rewind(post_seq(pid))
    assert not says_needs_you()
    agent_posts.attach(pid, [{"hash": "a" * 64, "name": "list.csv", "size": 3, "mime": "text/csv"}])
    await agent_poster.run_once()
    assert says_needs_you()


async def test_a_post_changed_twice_is_not_asked_again(
    chat: dict[str, Any], allow: AsyncMock, relay: AsyncMock,
) -> None:
    pid = agent_poster.enqueue_post(agent_id(), "Which folder?", needs_reply=True)
    for number in range(3):  # Its first event is already revision 1.
        agent_posts.attach(pid, [{"hash": str(number) * 64, "name": f"{number}.csv", "size": 3, "mime": "text/csv"}])
        await agent_poster.run_once()
        assert says_needs_you() is (number == 0)
        if number == 0:
            reply()
    await scan()
    assert sent(relay) == ["alert", "clear"]


async def test_a_rewound_card_still_waits_because_the_strip_still_offers_it(
    chat: dict[str, Any], allow: AsyncMock, relay: AsyncMock, mail: Any,
) -> None:
    pid, (action,) = await run_with_action(chat)
    rewind(post_seq(pid))
    await scan()
    assert says_needs_you() and state(conversation())["needs"] == ["action:" + action["id"]]
    await decide(action)
    await scan()
    assert not says_needs_you() and sent(relay) == ["alert", "clear"]


# ---------------------------------------------------------------------------
# Releases: what still waits in the morning, and what turns up after
# ---------------------------------------------------------------------------


async def test_the_morning_alert_is_for_what_still_waits(
    chat: dict[str, Any], allow: AsyncMock, relay: AsyncMock, mail: Any,
) -> None:
    """Two cards drawn in the night, the first dealt with before morning: the second still alerts."""
    quiet_now()
    first, (done,) = await run_with_action(chat, needs_reply=True)
    reply("Skip that one")
    await decide(done)
    second, (waits,) = await run_with_action(chat)
    morning(this_morning())
    await agent_poster.run_once()
    await scan()
    assert sent(relay) == ["alert"] and state(conversation())["needs"] == ["action:" + waits["id"]]
    assert agent_posts.get(second)["alerted_at"] and not agent_posts.get(first)["alerted_at"]
    await decide(waits)
    await scan()
    assert sent(relay) == ["alert", "clear"]


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
async def test_two_nights_waits_share_one_alert_and_end_in_either_order(
    chat: dict[str, Any], allow: AsyncMock, relay: AsyncMock, mail: Any, order: tuple[int, int],
) -> None:
    quiet_now()
    actions = [(await run_with_action(chat))[1][0] for _ in range(2)]
    morning(this_morning())
    await agent_poster.run_once()
    await scan()
    assert sent(relay) == ["alert"]
    assert state(conversation())["needs"] == sorted("action:" + a["id"] for a in actions)
    await decide(actions[order[0]])
    await scan()
    assert says_needs_you()
    await decide(actions[order[1]])
    await scan()
    assert sent(relay) == ["alert", "update", "clear"] and not says_needs_you()


async def test_an_action_that_turns_unsure_after_a_silent_release_alerts_once(
    chat: dict[str, Any], allow: AsyncMock, relay: AsyncMock, mail: Any,
) -> None:
    quiet_now()
    pid, (action,) = await run_with_action(chat)
    await decide(action, "approve")
    morning(this_morning())
    await agent_poster.run_once()
    assert sent(relay) == [] and not agent_posts.get(pid)["alerted_at"]
    unsure(action)
    quiet_now()
    await agent_poster.run_once()
    await scan()
    assert sent(relay) == [] and says_needs_you()  # Quiet hours hold this alert too.
    morning(this_morning())
    await agent_poster.run_once()
    await agent_poster.run_once()
    await scan()
    assert sent(relay) == ["alert"]
    await decide(action, "done")
    await scan()
    assert sent(relay) == ["alert", "clear"]


async def test_the_morning_alert_comes_through_an_open_card(
    chat: dict[str, Any], relay: AsyncMock,
) -> None:
    card = interactions.create_interaction(conversation(), "permission", {}, None)
    await scan()
    quiet_now()
    agent_poster.enqueue_post(agent_id(), "Which folder?", needs_reply=True)
    await agent_poster.run_once()
    assert sent(relay) == ["alert"]
    morning(this_morning())
    await agent_poster.run_once()
    await agent_poster.run_once()
    assert sent(relay) == ["alert", "alert"]
    interactions.cancel_interaction(card["id"])
    await scan()
    assert state(conversation())["needs"][0].startswith("reply:")
    reply()
    await scan()
    assert sent(relay)[-1] == "clear"


def quiet_off() -> None:
    """``AgentSettings`` turns quiet hours off by making both ends equal."""
    with get_db() as conn:
        conn.cursor().execute("UPDATE owner_agents SET quiet_start='00:00',quiet_end='00:00'")


@pytest.mark.parametrize(("since_first", "then"), [
    (timedelta(0), "update"),  # The same end of quiet hours: one alert.
    (agent_poster.RELEASE_GRACE + timedelta(minutes=1), "alert"),  # Long over: a release of its own.
])
async def test_quiet_hours_switched_off_from_the_chat_alert_once(
    chat: dict[str, Any], allow: AsyncMock, relay: AsyncMock, mail: Any, since_first: timedelta, then: str,
) -> None:
    """The turn that switches them off holds the night's posts, but not a card already drawn."""
    quiet_now()
    plain = await run_duty(chat, outcome="post", text=LIST)
    asked = await run_duty(chat, outcome="post", text="Which folder?", needs_reply=True)
    _pid, (action,) = await run_with_action(chat)
    assert sent(relay) == []
    reply("Turn quiet hours off")
    turn = turns.start_turn(turns.enqueue_turn(conversation(), "owner", prompt="Turn quiet hours off")["id"])
    quiet_off()
    await agent_poster.run_once()
    assert sent(relay) == ["alert"] and agent_posts.get(asked)["status"] != "posted"
    assert state(conversation())["needs"] == ["action:" + action["id"]]
    with get_db() as conn:
        conn.cursor().execute("UPDATE agent_post_releases SET announced_at=%s WHERE announced_at IS NOT NULL",
                              (datetime.now(timezone.utc) - since_first,))
    end(turn)
    await agent_poster.run_once()
    await agent_poster.run_once()
    await scan()
    assert {agent_posts.get(p)["status"] for p in (plain, asked)} == {"posted"}
    assert sent(relay) == ["alert", then]
    # Both wait, each until it is dealt with.
    assert state(conversation())["needs"] == ["action:" + action["id"], "reply:" + asked]
    await decide(action)
    await scan()
    assert state(conversation())["needs"] == ["reply:" + asked] and says_needs_you()
    reply()
    await scan()
    assert sent(relay)[-1] == "clear" and not says_needs_you()


async def test_a_lone_release_alerts_with_quiet_hours_off(chat: dict[str, Any], relay: AsyncMock) -> None:
    card = interactions.create_interaction(conversation(), "permission", {}, None)
    await scan()
    quiet_now()
    asked = agent_poster.enqueue_post(agent_id(), "Which folder?", needs_reply=True)
    await agent_poster.run_once()
    quiet_off()
    await agent_poster.run_once()
    assert sent(relay) == ["alert", "alert"]  # Even through a card that already waits.
    interactions.cancel_interaction(card["id"])
    await scan()
    assert state(conversation())["needs"] == ["reply:" + asked]


async def test_a_replaced_conversation_does_not_repeat_an_alert(
    chat: dict[str, Any], allow: AsyncMock, relay: AsyncMock, mail: Any,
) -> None:
    _pid, (action,) = await run_with_action(chat)
    asked = agent_poster.enqueue_post(agent_id(), "Which folder?", needs_reply=True)
    await agent_poster.run_once()
    old = conversation()
    database.delete_session(old)
    agent_poster.enqueue_post(agent_id(), "The nightly backup finished.")
    await agent_poster.run_once()
    assert conversation() != old
    with get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET owner_device_id=%s", (WORKER,))
    relay.send_to_all_devices.reset_mock()
    await scan()
    # The card can still be decided; the question went with the old conversation.
    assert state(conversation())["needs"] == ["action:" + action["id"]]
    assert "alert" not in sent(relay) and agent_posts.get(asked)["alerted_at"]
    await decide(action)
    await scan()
    assert not says_needs_you() and state(conversation())["needs"] == []

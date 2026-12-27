"""The owner's always-on agent (#2261 S1) and its post outbox and poster (S3a).

Real producing paths on the test database: ``owner_agent.ensure`` creates the
agent and its conversation, ``agent_poster.enqueue_post`` queues posts and
``agent_poster.run_once`` (the watch manager loop's pass) delivers them.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from collections.abc import Iterator
from unittest.mock import AsyncMock

import pytest
from pytest import MonkeyPatch

from app.core import agent_poster, owner_agent, watch_placement
from app.core.config import settings
from app.db import agent_actions, agent_posts, database, owner_agents, turns
from app.db.base import get_db
from app.network import engine, policy
from app.services import attention_dispatcher
from tests.core.helpers import take_alert


@pytest.fixture
def agent_env(monkeypatch: MonkeyPatch) -> Iterator[AsyncMock]:
    monkeypatch.setattr(settings, "instance_id", "agent-home")
    database.create_profile("owner-agent-profile", "Owner agent", "custom", {})
    # Place on this worker; default placement has its own two-worker coverage.
    database.set_system_setting(watch_placement.PREFERENCE, settings.effective_instance_id)
    attention = AsyncMock(side_effect=take_alert)
    monkeypatch.setattr(attention_dispatcher.dispatcher, "reconcile", attention)
    yield attention


def _events(session_id: str) -> list[dict[str, Any]]:
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT * FROM session_events WHERE session_id=%s ORDER BY seq", (session_id,))
        rows = [dict(row) for row in c.fetchall()]
    for row in rows:
        if isinstance(row["payload"], str):
            row["payload"] = json.loads(row["payload"])
    return rows


def _turn_count(session_id: str) -> int:
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT COUNT(*) AS n FROM turns WHERE session_id=%s", (session_id,))
        return int(c.fetchone()["n"])


def _quiet_around_now(agent_id: str, inside: bool) -> None:
    now = datetime.now(timezone.utc)
    centre = now if inside else now + timedelta(hours=12)
    start = (centre - timedelta(hours=1)).strftime("%H:%M")
    end = (centre + timedelta(hours=1)).strftime("%H:%M")
    with get_db() as conn:
        conn.cursor().execute(
            "UPDATE owner_agents SET quiet_start=%s,quiet_end=%s WHERE id=%s",
            (start, end, agent_id),
        )


def _no_quiet(agent_id: str) -> None:
    _quiet_around_now(agent_id, inside=False)


# ---------------------------------------------------------------------------
# S1: agent identity and conversation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dormant_until_created(agent_env: AsyncMock) -> None:
    assert await owner_agent.read() is None
    assert await agent_poster.run_once() == 0
    owner_agent.publish()
    assert owner_agents.get_for_owner() is None
    assert owner_agent.cached_entries() == []


@pytest.mark.asyncio
async def test_create_then_ensure_again_returns_the_same_agent(agent_env: AsyncMock) -> None:
    first = await owner_agent.ensure()
    assert first["name"] == "Agent"
    assert (first["quiet_start"], first["quiet_end"]) == ("22:00", "07:00")
    # No spending cap of its own: the owner's limits in Settings > Usage cover it.
    assert "daily_cap_usd" not in first
    assert first["triage_model"] is None and first["draft_model"] is None
    assert first["status"] in ("idle", "quiet") and first["waiting_count"] == 0
    again = await owner_agent.ensure()
    assert again["id"] == first["id"]
    assert again["conversation_session_id"] == first["conversation_session_id"]
    assert (await owner_agent.read())["id"] == first["id"]
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT COUNT(*) AS n FROM owner_agents")
        assert c.fetchone()["n"] == 1


@pytest.mark.asyncio
async def test_conversation_is_a_no_project_owner_chat_pinned_to_the_home_worker(
    agent_env: AsyncMock,
) -> None:
    from app.core.session_orchestration import is_owner_session

    agent = await owner_agent.ensure()
    session = database.get_session(agent["conversation_session_id"])
    placement = session["placement"]
    placement = json.loads(placement) if isinstance(placement, str) else placement
    assert placement == {"where": "runner:" + settings.effective_instance_id}
    assert session["instance_id"] == settings.effective_instance_id
    assert session["mode"] == "chat" and session["is_active"]
    assert not session["hidden"]
    assert not session["project_id"] and not session["project_v2_id"]
    assert session["title"] == "Agent"
    assert is_owner_session(session)
    assert agent["home_device_id"] == settings.effective_instance_id


@pytest.mark.asyncio
async def test_deleted_conversation_is_replaced_and_the_agent_survives(
    agent_env: AsyncMock,
) -> None:
    agent = await owner_agent.ensure()
    old = agent["conversation_session_id"]
    post_id = agent_poster.enqueue_post(agent["id"], "Kept across the delete")
    database.delete_session(old)
    again = await owner_agent.ensure()
    assert again["id"] == agent["id"]
    assert again["conversation_session_id"] not in (None, old)
    assert database.get_session(again["conversation_session_id"])
    assert owner_agents.get(agent["id"])["conversation_session_id"] == again["conversation_session_id"]
    assert agent_posts.get(post_id)["agent_id"] == agent["id"]


@pytest.mark.asyncio
async def test_display_copy_is_published_as_a_shared_device_setting(
    agent_env: AsyncMock, monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(engine, "cached_context", lambda: SimpleNamespace(device_id="dev_home"))
    agent = await owner_agent.ensure()
    _no_quiet(agent["id"])
    agent_poster.enqueue_post(agent["id"], "Waiting")
    owner_agent.publish()
    key = owner_agent.DIRECTORY_PREFIX + "dev_home"
    assert key == "agent_directory:dev_home" and policy.is_shared_setting_key(key)
    published = json.loads(database.get_system_setting(key))
    assert published == [{
        "id": agent["id"], "name": "Agent",
        "conversation_session_id": agent["conversation_session_id"],
        "home_device_id": agent["home_device_id"], "created_at": agent["created_at"],
        # Actions waiting for the owner (phase 2); a queued post is not one.
        "status": "idle", "waiting_count": 0,
        # No delivered post asks for the owner's answer.
        "needs_reply": False,
    }]
    assert owner_agent.posts_waiting_count(agent) == 1
    assert agent["created_at"]
    assert owner_agent.cached_entries() == [dict(published[0], placement_device_id="dev_home")]


def test_quiet_hours_wrap_midnight_in_the_owner_time_zone(
    agent_env: AsyncMock, monkeypatch: MonkeyPatch,
) -> None:
    from zoneinfo import ZoneInfo
    from app.core import spending_limits

    agent = {"quiet_start": "22:00", "quiet_end": "07:00"}
    utc = datetime(2026, 12, 8, tzinfo=timezone.utc)
    assert owner_agent.in_quiet_hours(agent, utc.replace(hour=23))
    assert owner_agent.in_quiet_hours(agent, utc.replace(hour=6, minute=59))
    assert not owner_agent.in_quiet_hours(agent, utc.replace(hour=7))
    assert not owner_agent.in_quiet_hours(agent, utc.replace(hour=12))
    assert not owner_agent.in_quiet_hours({"quiet_start": "09:00", "quiet_end": "09:00"}, utc)
    zone = ZoneInfo("America/New_York")
    monkeypatch.setattr(spending_limits, "owner_timezone", lambda: (zone, "America/New_York"))
    # 03:00 UTC is 22:00 in New York the evening before.
    assert owner_agent.in_quiet_hours(agent, utc.replace(hour=3))
    assert not owner_agent.in_quiet_hours(agent, utc.replace(hour=13))


# ---------------------------------------------------------------------------
# S3a: post outbox and poster
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_post_is_delivered_once_by_its_stable_id_without_a_turn(
    agent_env: AsyncMock,
) -> None:
    agent = await owner_agent.ensure()
    _no_quiet(agent["id"])
    sid = agent["conversation_session_id"]
    turns_before = _turn_count(sid)
    post_id = agent_poster.enqueue_post(
        agent["id"], "Two new pull requests need review.", post_id="run-1",
        watch_id="watch-1", run_session_id="run-session-1", trigger="schedule",
        duration_ms=1200, cost_usd=0.02, needs_reply=True,
    )
    # A retried run enqueues the same outcome again: still one post.
    assert agent_poster.enqueue_post(agent["id"], "duplicate", post_id="run-1") == post_id
    assert await agent_poster.run_once() == 1
    assert await agent_poster.run_once() == 0  # A restart's pass finds nothing to send.
    assert agent_poster.deliver(post_id, sid) is True  # A retry is a no-op.
    notes = [e for e in _events(sid) if e["event_type"] == "system.note"]
    assert [e["id"] for e in notes] == ["agent-post:run-1"]
    assert notes[0]["payload"] == {"subtype": "agent_post", "data": {
        "post_id": "run-1", "agent_id": agent["id"], "watch_id": "watch-1",
        "duty_name": None,  # No such watch: the card leaves the duty out.
        "run_session_id": "run-session-1", "trigger": "schedule", "duration_ms": 1200,
        "cost_usd": 0.02, "text": "Two new pull requests need review.",
        "proposed_actions": None,
    }}
    post = agent_posts.get(post_id)
    assert post["status"] == "posted" and post["session_id"] == sid and post["posted_at"]
    assert post["text"] == "Two new pull requests need review."
    assert _turn_count(sid) == turns_before == 0
    agent_env.assert_awaited_once_with(sid, explicit_id="agent-post:run-1", fresh=False)


@pytest.mark.asyncio
async def test_post_carries_its_duty_name_read_from_the_watch_at_delivery(
    agent_env: AsyncMock,
) -> None:
    from app.db import watches

    agent = await owner_agent.ensure()
    _no_quiet(agent["id"])
    sid = agent["conversation_session_id"]
    watch_id = watches.create(
        owner="admin", creating_session_id=sid, worker_id=settings.effective_instance_id,
        agent_id=agent["profile_id"], description="the support inbox",
        source={"kind": "schedule", "every_seconds": 900}, filter={}, action="alert",
        permissions={}, daily_budget_usd=1.0,
    )
    agent_poster.enqueue_post(agent["id"], "Two replies drafted.", post_id="duty-1", watch_id=watch_id)
    assert await agent_poster.run_once() == 1
    with get_db() as conn:
        conn.cursor().execute("UPDATE watches SET description='renamed' WHERE id=%s", (watch_id,))
    note = next(e for e in _events(sid) if e["id"] == "agent-post:duty-1")
    # Stored in the event: a later rename leaves the posted card as it was.
    assert note["payload"]["data"]["duty_name"] == "the support inbox"
    assert note["payload"]["data"]["watch_id"] == watch_id
    assert agent_poster.duty_name(None) is None
    assert agent_poster.duty_name("no-such-watch") is None


def test_a_non_home_worker_refuses_deleting_or_settling_the_mirrored_conversation(
    agent_env: AsyncMock, monkeypatch: MonkeyPatch,
) -> None:
    """No local agent: the directory copy of a current member decides; others never do."""
    database.set_system_setting(owner_agent.DIRECTORY_PREFIX + "dev_home", json.dumps([{
        "id": "agent-remote", "name": "Agent", "conversation_session_id": "remote-chat",
        "created_at": "2026-12-01T00:00:00+00:00",
    }]))
    members = {"dev_home"}
    lookups = []

    def member_ids() -> set[str]:
        lookups.append(1)
        return set(members)

    monkeypatch.setattr(owner_agent, "_member_ids", member_ids)
    for refuse in (owner_agent.refuse_delete, owner_agent.refuse_settle):
        with pytest.raises(PermissionError, match="agent's conversation"):
            refuse("remote-chat")
    # An ordinary chat is answered without reading the account's membership.
    lookups.clear()
    owner_agent.refuse_delete("ordinary-chat")
    owner_agent.refuse_settle("ordinary-chat")
    assert not lookups
    # Its home worker left the account: the copy no longer decides.
    members.clear()
    owner_agent.refuse_delete("remote-chat")
    owner_agent.refuse_settle("remote-chat")


def _reminder_block() -> str:
    from app.core.agent_state import HEADER

    tag = "system" + chr(45) + "reminder"
    return f"<{tag}>\n{HEADER} echoed by the run)\nNow: 09:00\n</{tag}>"


@pytest.mark.asyncio
async def test_post_text_loses_an_echoed_harness_reminder_block_when_queued(
    agent_env: AsyncMock,
) -> None:
    """Stripped in enqueue_post: never in the outbox (or the agent's state note), never on a card."""
    from app.core.agent_state import HEADER

    agent = await owner_agent.ensure()
    _no_quiet(agent["id"])
    sid = agent["conversation_session_id"]
    block = _reminder_block()
    post_id = agent_poster.enqueue_post(
        agent["id"], f"Main is green.\n\n{block}\n\nNothing else.", post_id="echo-1",
        trigger=f"CI finished\n{block}")
    queued = agent_posts.get(post_id)
    assert HEADER not in queued["text"] and HEADER not in queued["trigger"]
    assert queued["text"].startswith("Main is green.") and queued["text"].endswith("Nothing else.")
    assert queued["trigger"] == "CI finished"
    assert await agent_poster.run_once() == 1
    data = next(e for e in _events(sid) if e["id"] == "agent-post:echo-1")["payload"]["data"]
    assert (data["text"], data["trigger"]) == (queued["text"], "CI finished")


@pytest.mark.parametrize("fence", ["```", "~~~", "````"])
@pytest.mark.asyncio
async def test_a_fenced_example_of_a_reminder_block_stays_in_a_post(
    agent_env: AsyncMock, fence: str,
) -> None:
    """A duty quoting a snippet keeps it; a real block after the example still goes."""
    agent = await owner_agent.ensure()
    _no_quiet(agent["id"])
    sid = agent["conversation_session_id"]
    block = _reminder_block()
    # A longer fence holds a shorter one: the inner ``` does not close it.
    inner = f"```\n{block}\n```" if fence == "````" else block
    example = f"The log showed this:\n\n{fence}text\n{inner}\n{fence}\n\nWorth a look."
    only_example = f"{fence}\n{block}\n{fence}"
    agent_poster.enqueue_post(agent["id"], example, post_id=f"ex-{len(fence)}{fence[0]}")
    agent_poster.enqueue_post(agent["id"], f"{example}\n\n{block}", post_id=f"tail-{len(fence)}{fence[0]}",
                              trigger=f"{fence}\n{block}\n{fence}")
    agent_poster.enqueue_post(agent["id"], only_example, post_id=f"only-{len(fence)}{fence[0]}")
    assert await agent_poster.run_once() == 3
    texts = {e["id"].split(":", 1)[1]: e["payload"]["data"]
             for e in _events(sid) if e["event_type"] == "system.note"}
    assert texts[f"ex-{len(fence)}{fence[0]}"]["text"] == example
    assert texts[f"tail-{len(fence)}{fence[0]}"]["text"] == example  # Only the real block went.
    assert texts[f"tail-{len(fence)}{fence[0]}"]["trigger"] == f"{fence}\n{block}\n{fence}"
    assert texts[f"only-{len(fence)}{fence[0]}"]["text"] == only_example


@pytest.mark.asyncio
async def test_a_post_of_only_reminder_blocks_is_refused_when_queued(agent_env: AsyncMock) -> None:
    agent = await owner_agent.ensure()
    block = _reminder_block()
    with pytest.raises(ValueError, match="needs text"):
        agent_poster.enqueue_post(agent["id"], f"\n{block}\n\n{block}\n", post_id="blank-1")
    assert agent_posts.get("blank-1") is None


@pytest.mark.asyncio
async def test_a_queued_row_that_strips_to_nothing_is_posted_without_a_card_or_attention(
    agent_env: AsyncMock,
) -> None:
    """A row queued before enqueue_post stripped: no blank card, no push, order kept."""
    agent = await owner_agent.ensure()
    _no_quiet(agent["id"])
    sid = agent["conversation_session_id"]
    blank = agent_posts.insert(agent["id"], _reminder_block(), post_id="old-blank")
    agent_poster.enqueue_post(agent["id"], "Which build should I use?", post_id="after-blank", needs_reply=True)
    assert await agent_poster.run_once() == 1
    notes = [e["id"] for e in _events(sid) if e["event_type"] == "system.note"]
    assert notes == ["agent-post:after-blank"]
    row = agent_posts.get(blank)
    assert row["status"] == "posted" and row["session_id"] == sid
    agent_env.assert_awaited_once_with(sid, explicit_id="agent-post:after-blank", fresh=False)
    assert agent_poster.deliver(blank, sid) is True  # A retry stays a no-op.
    assert await agent_poster.run_once() == 0


@pytest.mark.asyncio
async def test_replayed_event_id_does_not_add_a_second_note(agent_env: AsyncMock) -> None:
    from app.db import session_events

    agent = await owner_agent.ensure()
    _no_quiet(agent["id"])
    sid = agent["conversation_session_id"]
    post_id = agent_poster.enqueue_post(agent["id"], "Once")
    post = agent_posts.get(post_id)
    session_events.append_events(sid, [{
        "id": post["event_id"], "type": "system.note",
        "payload": {"subtype": "agent_post", "data": agent_poster.note_data(post)},
    }])
    assert await agent_poster.run_once() == 1
    assert [e["id"] for e in _events(sid)] == [post["event_id"]]


@pytest.mark.asyncio
async def test_post_waits_while_a_turn_is_live(agent_env: AsyncMock) -> None:
    agent = await owner_agent.ensure()
    _no_quiet(agent["id"])
    sid = agent["conversation_session_id"]
    turn = turns.enqueue_turn(sid, "user", prompt="hello", profile_id=agent["profile_id"])
    post_id = agent_poster.enqueue_post(agent["id"], "After the reply")
    assert await agent_poster.run_once() == 0
    assert agent_posts.get(post_id)["status"] == "pending"
    assert not [e for e in _events(sid) if e["event_type"] == "system.note"]
    agent_env.assert_not_awaited()
    with get_db() as conn:
        conn.cursor().execute("UPDATE turns SET state='completed' WHERE id=%s", (turn["id"],))
    assert await agent_poster.run_once() == 1
    assert agent_posts.get(post_id)["status"] == "posted"
    assert _turn_count(sid) == 1  # Only the owner's own turn.


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["completed", "stopped", "refused", "parked"])
async def test_turn_end_wakes_the_poster_without_waiting_for_the_watch_timeout(
    agent_env: AsyncMock, monkeypatch: MonkeyPatch, ending: str,
) -> None:
    from app.core.watch_manager import watch_manager

    agent = await owner_agent.ensure()
    _no_quiet(agent["id"])
    sid = agent["conversation_session_id"]
    tid = turns.enqueue_turn(sid, "user", prompt="hello", profile_id=agent["profile_id"])["id"]
    if ending != "refused":
        assert turns.start_turn(tid)
    post_id = agent_poster.enqueue_post(agent["id"], "After the reply")
    monkeypatch.setattr(watch_manager, "_wake", asyncio.Event())
    assert await agent_poster.run_once() == 0
    assert not watch_manager._wake.is_set()
    assert agent_posts.get(post_id)["status"] == "pending"

    if ending == "refused":
        assert await asyncio.to_thread(turns.remove_queued_turn, tid)
    elif ending == "parked":
        assert await asyncio.to_thread(turns.park_turn, tid, ["task"])
    elif ending == "stopped":
        assert await asyncio.to_thread(turns.settle_turn, tid, "aborted", "interrupted")
    else:
        assert await asyncio.to_thread(turns.settle_turn, tid, "completed")
    await asyncio.wait_for(watch_manager._wake.wait(), timeout=1)
    assert await agent_poster.run_once() == 1
    assert agent_posts.get(post_id)["status"] == "posted"


@pytest.mark.asyncio
async def test_missing_conversation_is_recreated_and_the_post_goes_there(
    agent_env: AsyncMock,
) -> None:
    agent = await owner_agent.ensure()
    _no_quiet(agent["id"])
    old = agent["conversation_session_id"]
    database.delete_session(old)
    post_id = agent_poster.enqueue_post(agent["id"], "Still here")
    assert await agent_poster.run_once() == 1
    fresh = owner_agents.get(agent["id"])["conversation_session_id"]
    assert fresh != old and database.get_session(fresh)
    assert agent_posts.get(post_id)["session_id"] == fresh
    assert [e["id"] for e in _events(fresh)] == [agent_posts.event_id_for(post_id)]
    assert _turn_count(fresh) == 0


@pytest.mark.asyncio
async def test_quiet_hours_hold_posts_and_release_them_afterwards(
    agent_env: AsyncMock,
) -> None:
    agent = await owner_agent.ensure()
    sid = agent["conversation_session_id"]
    _quiet_around_now(agent["id"], inside=True)
    first = agent_poster.enqueue_post(agent["id"], "Overnight one")
    second = agent_poster.enqueue_post(agent["id"], "Overnight two")
    assert await agent_poster.run_once() == 0
    assert {agent_posts.get(p)["status"] for p in (first, second)} == {"held"}
    assert (await owner_agent.read())["status"] == "quiet"
    assert owner_agent.posts_waiting_count(agent) == 2
    assert (await owner_agent.read())["waiting_count"] == 0  # Held posts are not counted.
    assert not _events(sid)
    # Still quiet: the next pass keeps them held.
    assert await agent_poster.run_once() == 0
    assert agent_posts.get(first)["status"] == "held"
    # Quiet hours end: released and delivered in order.
    _no_quiet(agent["id"])
    assert await agent_poster.run_once() == 2
    assert [e["payload"]["data"]["text"] for e in _events(sid)] == ["Overnight one", "Overnight two"]
    assert _turn_count(sid) == 0
    agent_env.assert_not_awaited()  # Plain posts are information.


def _with_action(agent_id: str, post_id: str, code: str, kind: str, summary: str) -> list[dict[str, Any]]:
    """An undecided action of post ``post_id``, stored as ``agent_actions.prepare`` stores it."""
    row, _created = agent_actions.insert({
        "id": "act-" + post_id, "agent_id": agent_id, "idem_key": post_id, "post_id": post_id, "kind": kind,
        "provider": "owner", "payload": {}, "payload_hash": "0" * 64, "summary": summary, "rule": "ask",
        "status": agent_actions.WAITING})
    return [{"action_id": row["id"], "code": code, "kind": kind, "summary": summary}]


@pytest.mark.asyncio
async def test_quiet_hours_draw_an_action_card_at_once_and_hold_only_its_alert(
    agent_env: AsyncMock,
) -> None:
    """Quiet hours hold the alert, never the card: a post carrying an action
    card is drawn at once; ordinary posts stay held; the one alert comes when
    quiet hours end."""
    agent = await owner_agent.ensure()
    sid = agent["conversation_session_id"]
    _quiet_around_now(agent["id"], inside=True)
    card = agent_poster.enqueue_post(agent["id"], "Pay the plumber's invoice INV-7", post_id="pay",
                                     proposed_actions=_with_action(agent["id"], "pay", "3450", "money.pay", "Pay INV-7"))
    plain = agent_poster.enqueue_post(agent["id"], "Overnight note")
    assert await agent_poster.run_once() == 1
    assert agent_posts.get(card)["status"] == "posted"
    assert agent_posts.get(plain)["status"] == "held"
    assert [e["id"] for e in _events(sid)] == [agent_posts.event_id_for(card)]
    assert await agent_poster.run_once() == 0  # Still quiet: nothing more, and no alert.
    agent_env.assert_not_awaited()
    _no_quiet(agent["id"])
    assert await agent_poster.run_once() == 1
    assert [e["payload"]["data"]["text"] for e in _events(sid)] == [
        "Pay the plumber's invoice INV-7", "Overnight note"]
    assert agent_env.await_count == 1  # One alert for the morning, the card's included.
    assert agent_posts.get(card)["alerted_at"] is not None


async def test_a_morning_brief_with_a_card_is_drawn_in_quiet_hours_and_alerts_once_after(
    agent_env: AsyncMock,
) -> None:
    agent = await owner_agent.ensure()
    sid = agent["conversation_session_id"]
    _quiet_around_now(agent["id"], inside=True)
    brief = agent_poster.enqueue_post(
        agent["id"], "This morning: one reply drafted", kind=agent_posts.KIND_BRIEF, post_id="brief",
        proposed_actions=_with_action(agent["id"], "brief", "4821", "mail.reply", "Reply to Dana"))
    assert await agent_poster.run_once() == 1
    assert agent_posts.get(brief)["status"] == "posted"
    assert [e["id"] for e in _events(sid)] == [agent_posts.event_id_for(brief)]
    assert await agent_poster.run_once() == 0
    agent_env.assert_not_awaited()  # Its alert waits for the release rule.
    _no_quiet(agent["id"])
    await agent_poster.run_once()
    await agent_poster.run_once()
    assert agent_env.await_count == 1


@pytest.fixture
def two_workers(test_db: Any, monkeypatch: MonkeyPatch) -> Iterator[Any]:
    """A desktop and an always-on server worker, each with its own database."""
    import sqlite3
    from contextlib import contextmanager

    from app.db import base
    from app.network import control, runners
    from tests.pg_shim import ShimConnection

    database.create_profile("owner-agent-profile", "Owner agent", "custom", {})
    database.delete_system_setting(watch_placement.PREFERENCE)
    remotes = []
    for _ in range(2):
        remote = sqlite3.connect(":memory:", check_same_thread=False)
        remote.row_factory = sqlite3.Row
        test_db.backup(remote)
        remotes.append(remote)
    shims = {"DesktopWorker": ShimConnection(test_db), "ServerWorker": ShimConnection(remotes[0]),
             "AtticWorker": ShimConnection(remotes[1])}
    devices = {"DesktopWorker": "dev_desktop", "ServerWorker": "dev_server",
               "AtticWorker": "dev_attic"}
    current = ["DesktopWorker"]
    monkeypatch.setattr(settings, "instance_id", current[0])
    monkeypatch.setattr(base, "get_connection", lambda: shims[current[0]])
    monkeypatch.setattr(database, "get_connection", lambda: shims[current[0]])
    monkeypatch.setattr(runners, "self_device_id", lambda: devices[current[0]])
    monkeypatch.setattr(engine, "cached_context",
                        lambda: SimpleNamespace(device_id=devices[current[0]]))

    @contextmanager
    def on(worker: str) -> Iterator[None]:
        previous = current[0]
        current[0] = worker
        monkeypatch.setattr(settings, "instance_id", worker)
        try:
            yield
        finally:
            current[0] = previous
            monkeypatch.setattr(settings, "instance_id", previous)

    # Workers that are offline, or still on a version without the agent.
    on.offline = set()  # type: ignore[attr-defined]
    on.older = set()  # type: ignore[attr-defined]
    # The account's members, in directory order (a worker not listed is
    # standalone).
    on.roster = ["DesktopWorker", "ServerWorker"]  # type: ignore[attr-defined]
    platforms = {"DesktopWorker": "windows", "ServerWorker": "linux", "AtticWorker": "windows"}

    def directory() -> dict[str, Any]:
        names = on.roster if current[0] in on.roster else [current[0]]
        return {"runners": [
            dict(id=devices[name], online=name not in on.offline, is_self=name == current[0],
                 legacy_instance_id=name, platform=platforms[name], capabilities={}, device_name=name)
            for name in names
        ]}

    async def rpc(device_id: str, action: str, body: dict[str, Any]) -> dict[str, Any]:
        assert action == owner_agent.CONTROL_ACTION and control.known_action(action)
        sender = devices[current[0]]
        receiver = next(name for name, device in devices.items() if device == device_id)
        if receiver in on.offline:
            raise control.RunnerUnreachable("offline")
        if receiver in on.older:
            refused = control.ControlRefused("Unknown control action")
            refused.status, refused.unknown_action = 404, True
            raise refused
        with on(receiver):
            return await control.handle(action, body, from_device=sender)

    monkeypatch.setattr(runners, "directory", directory)
    monkeypatch.setattr(control, "call", rpc)
    monkeypatch.setattr(attention_dispatcher.dispatcher, "reconcile", AsyncMock())
    yield on
    for remote in remotes:
        remote.close()


@pytest.mark.asyncio
async def test_created_from_a_desktop_the_agent_lives_on_the_always_on_worker(
    two_workers: Any,
) -> None:
    created = await owner_agent.ensure()
    assert created["remote"] is True and created["home_device_id"] == "dev_server"
    assert owner_agents.get_for_owner() is None  # Nothing on the desktop.
    with two_workers("ServerWorker"):
        agent = owner_agents.get_for_owner()
        assert agent["id"] == created["id"]
        session = database.get_session(agent["conversation_session_id"])
        assert session["instance_id"] == "ServerWorker"
        published = database.get_system_setting("agent_directory:dev_server")
    assert published and json.loads(published)[0]["id"] == created["id"]
    # Settings sync carries the display copy to the desktop.
    database.set_system_setting("agent_directory:dev_server", published)
    seen = await owner_agent.read()
    assert seen["remote"] is True and seen["id"] == created["id"]
    assert seen["conversation_session_id"] == agent["conversation_session_id"]
    assert seen["placement_device_id"] == "dev_server"
    # A second create from the desktop reaches the same agent, not a new one.
    assert (await owner_agent.ensure())["id"] == created["id"]
    with two_workers("ServerWorker"):
        with get_db() as conn:
            c = conn.cursor()
            c.execute("SELECT COUNT(*) AS n FROM owner_agents")
            assert c.fetchone()["n"] == 1


def _agent_rows() -> int:
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT COUNT(*) AS n FROM owner_agents")
        return int(c.fetchone()["n"])


@pytest.mark.asyncio
async def test_create_refuses_while_another_worker_cannot_be_asked(two_workers: Any) -> None:
    # S1: the owner picks the desktop while the server is offline. The server
    # might already hold the agent, so nothing is created.
    two_workers.offline.add("ServerWorker")
    with pytest.raises(ValueError, match="Can't confirm no agent exists yet: ServerWorker is offline"):
        await owner_agent.ensure("dev_desktop")
    assert _agent_rows() == 0  # The claim was withdrawn.


@pytest.mark.asyncio
async def test_create_returns_the_agent_another_worker_holds_without_a_directory_entry(
    two_workers: Any,
) -> None:
    # S1: the agent exists on the server, but its display copy never synced.
    with two_workers("ServerWorker"):
        held = await owner_agent.ensure_here()
    assert owner_agent.cached_entries() == []
    got = await owner_agent.ensure("dev_desktop")
    assert got["id"] == held["id"] and got["remote"] is True
    assert _agent_rows() == 0  # No second agent on the desktop.


@pytest.mark.asyncio
async def test_two_creates_at_once_never_leave_two_agents(two_workers: Any) -> None:
    # S1: both workers inserted their claim before asking the other. Each
    # sees the other's claim and backs off; a retry then creates exactly one.
    desktop_claim = owner_agent._claim(None)
    with two_workers("ServerWorker"):
        owner_agent._claim(None)
    with pytest.raises(ValueError, match="being created on ServerWorker"):
        await owner_agent.ensure_here()
    assert _agent_rows() == 0
    assert owner_agents.get(desktop_claim["id"]) is None
    with two_workers("ServerWorker"):
        # The server's claim survived (as after a crash): its next create
        # finishes it.
        created = await owner_agent.ensure_here()
        assert owner_agents.get_for_owner()["id"] == created["id"]
    # A create from the desktop now finds that agent instead of a second one.
    assert (await owner_agent.ensure("dev_desktop"))["id"] == created["id"]
    assert _agent_rows() == 0


@pytest.mark.asyncio
async def test_an_older_home_worker_is_reported_as_needing_an_update(two_workers: Any) -> None:
    # S4: the server has not been updated. Its "unknown control action" on the
    # check means it holds no agent; on the create it means "update it", and
    # no other home is picked.
    two_workers.older.add("ServerWorker")
    with pytest.raises(ValueError, match="ServerWorker needs an AI Shuffle update"):
        await owner_agent.ensure()
    assert _agent_rows() == 0


def _set_created(agent_id: str, value: str) -> None:
    with get_db() as conn:
        conn.cursor().execute("UPDATE owner_agents SET created_at=%s WHERE id=%s", (value, agent_id))


DEVICES = {"DesktopWorker": "dev_desktop", "ServerWorker": "dev_server", "AtticWorker": "dev_attic"}


def _publish(on: Any, name: str) -> str | None:
    with on(name):
        owner_agent.publish()
        return database.get_system_setting(owner_agent.DIRECTORY_PREFIX + DEVICES[name])


def _deliver_setting(on: Any, source: str, value: str | None, *targets: str) -> None:
    for target in targets:
        with on(target):
            if value is not None:
                database.set_system_setting(owner_agent.DIRECTORY_PREFIX + DEVICES[source], value)


def _sync_directories(on: Any, names: tuple[str, ...]) -> None:
    """One round of settings sync for the agent display copies."""
    values = {name: _publish(on, name) for name in names}
    for name, value in values.items():
        _deliver_setting(on, name, value, *names)


async def _settle(on: Any, *names: str) -> None:
    """The watch manager loop's settle step on each worker."""
    for name in names:
        with on(name):
            await owner_agent.settle()


def _live_rows() -> int:
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT COUNT(*) AS n FROM owner_agents WHERE set_aside_at IS NULL")
        return int(c.fetchone()["n"])


async def _three_paired_agents(on: Any) -> dict[str, dict[str, Any]]:
    """Agents made on three standalone workers, A < B < C by created_at, then paired."""
    on.roster = []
    agents = {}
    for name, created in (("AtticWorker", "2026-01-01 08:00:00"),
                          ("ServerWorker", "2026-01-02 08:00:00"),
                          ("DesktopWorker", "2026-01-03 08:00:00")):
        with on(name):
            agents[name] = await owner_agent.ensure_here()
            _set_created(agents[name]["id"], created)
            _no_quiet(agents[name]["id"])
    on.roster = ["AtticWorker", "DesktopWorker", "ServerWorker"]
    return agents


@pytest.mark.asyncio
async def test_paired_agents_settle_on_the_earliest_and_never_revive(two_workers: Any) -> None:
    # S1, S9: A (Attic) < B (Server) < C (Desktop). C hears of B before A.
    agents = await _three_paired_agents(two_workers)
    names = ("AtticWorker", "DesktopWorker", "ServerWorker")
    _deliver_setting(two_workers, "ServerWorker", _publish(two_workers, "ServerWorker"), "DesktopWorker")
    await _settle(two_workers, "DesktopWorker")
    assert owner_agent.local_active() is None  # The desktop sets itself aside on B alone.
    _sync_directories(two_workers, names)
    await _settle(two_workers, *names)
    _sync_directories(two_workers, names)
    for name in names:
        with two_workers(name):
            assert (await owner_agent.read())["id"] == agents["AtticWorker"]["id"], name
    for name in ("DesktopWorker", "ServerWorker"):
        with two_workers(name):
            set_aside = owner_agents.get(agents[name]["id"])
            assert set_aside["set_aside_at"] and database.get_session(set_aside["conversation_session_id"])
            assert database.get_system_setting(owner_agent.DIRECTORY_PREFIX + DEVICES[name]) == "[]"
            agent_posts.insert(agents[name]["id"], "Stays in the outbox", post_id=f"kept-{name}")
            owner_agent.refuse_move(set_aside["conversation_session_id"])  # An ordinary chat.
    # A leaves the account. Set-aside agents stay set aside (as after a
    # restart: the state is stored), so the account has no agent.
    two_workers.roster = ["DesktopWorker", "ServerWorker"]
    for name in ("DesktopWorker", "ServerWorker"):
        with two_workers(name):
            assert await owner_agent.read() is None, name
            assert await agent_poster.run_once() == 0, name
            assert agent_posts.get(f"kept-{name}")["status"] == "pending"
            assert owner_agent.local_active() is None
    # A new create goes through the normal check and makes exactly one agent.
    created = await owner_agent.ensure()
    live = 0
    for name in ("DesktopWorker", "ServerWorker"):
        with two_workers(name):
            live += _live_rows()
            assert owner_agents.get(agents[name]["id"])["set_aside_at"]  # Never revived.
    assert live == 1
    assert created["id"] not in {agent["id"] for agent in agents.values()}


@pytest.mark.asyncio
async def test_a_set_aside_worker_forwards_create_to_the_home_worker_which_repairs_the_chat(
    two_workers: Any,
) -> None:
    # S10: the server's agent is earlier; the desktop's is set aside. The
    # server's chat was deleted; a create from the desktop gets a fresh one.
    two_workers.roster = []
    desktop = await owner_agent.ensure_here()
    _set_created(desktop["id"], "2026-01-02 08:00:00")
    with two_workers("ServerWorker"):
        server = await owner_agent.ensure_here()
        _set_created(server["id"], "2026-01-01 08:00:00")
    two_workers.roster = ["DesktopWorker", "ServerWorker"]
    _sync_directories(two_workers, ("DesktopWorker", "ServerWorker"))
    await _settle(two_workers, "DesktopWorker")
    with two_workers("ServerWorker"):
        database.delete_session(server["conversation_session_id"])
    got = await owner_agent.ensure()
    assert got["id"] == server["id"] and got["remote"] is True
    assert got["conversation_session_id"] != server["conversation_session_id"]
    with two_workers("ServerWorker"):
        assert database.get_session(got["conversation_session_id"])
    assert owner_agents.get(desktop["id"])["set_aside_at"]
    assert _live_rows() == 0


async def _stale_entry_of_a_set_aside_agent(on: Any) -> tuple[dict[str, Any], str]:
    """B (the server) published its agent, then set it aside (A, since removed, was earlier).

    Returns B's agent and its old display copy, which some workers still have.
    """
    on.roster = ["AtticWorker", "DesktopWorker", "ServerWorker"]
    with on("ServerWorker"):
        agent = await owner_agent.ensure_here()
        _set_created(agent["id"], "2026-01-01 08:00:00")
    stale = _publish(on, "ServerWorker")
    with on("ServerWorker"):
        assert owner_agents.set_aside(agent["id"])
    return agent, stale


@pytest.mark.asyncio
async def test_a_stale_copy_never_retires_an_agent_created_since(two_workers: Any) -> None:
    # S11: the attic (taking the POST) has B's withdrawal; the requested home,
    # the desktop, still has B's old copy, which ranks earlier than any new agent.
    b_agent, stale = await _stale_entry_of_a_set_aside_agent(two_workers)
    _deliver_setting(two_workers, "ServerWorker", stale, "DesktopWorker")
    _deliver_setting(two_workers, "ServerWorker", _publish(two_workers, "ServerWorker"), "AtticWorker")
    with two_workers("AtticWorker"):
        created = await owner_agent.ensure("dev_desktop")
    assert created["home_device_id"] == "dev_desktop" and created["id"] != b_agent["id"]
    await _settle(two_workers, "DesktopWorker")  # B answers that it holds no agent.
    assert owner_agents.get(created["id"])["set_aside_at"] is None
    assert (await owner_agent.read())["id"] == created["id"]
    assert (await owner_agent.ensure())["id"] == created["id"]


@pytest.mark.asyncio
async def test_a_later_agent_retires_only_when_the_earlier_home_confirms(two_workers: Any) -> None:
    # S11: two standalone agents meet; the server's is earlier.
    two_workers.roster = []
    desktop = await owner_agent.ensure_here()
    _set_created(desktop["id"], "2026-01-02 08:00:00")
    _no_quiet(desktop["id"])
    with two_workers("ServerWorker"):
        server = await owner_agent.ensure_here()
        _set_created(server["id"], "2026-01-01 08:00:00")
    two_workers.roster = ["DesktopWorker", "ServerWorker"]
    _sync_directories(two_workers, ("DesktopWorker", "ServerWorker"))
    agent_posts.insert(desktop["id"], "Still the agent here", post_id="unconfirmed")
    for unconfirmed in ("offline", "older"):
        getattr(two_workers, unconfirmed).add("ServerWorker")
        assert await owner_agent.settle() is False, unconfirmed
        getattr(two_workers, unconfirmed).clear()
        # Until confirmed, the desktop's agent is served and posts as before.
        assert (await owner_agent.read())["id"] == desktop["id"]
    assert await agent_poster.run_once() == 1
    assert await owner_agent.settle() is True
    assert owner_agents.get(desktop["id"])["set_aside_at"]
    assert (await owner_agent.read())["id"] == server["id"]


@pytest.mark.asyncio
async def test_setting_an_agent_aside_stops_its_duties_and_drops_its_posts(two_workers: Any) -> None:
    """After an account merge the later agent goes the way a retire does, saying why."""
    from app.db import watches

    two_workers.roster = []
    desktop = await owner_agent.ensure_here()
    _set_created(desktop["id"], "2026-01-02 08:00:00")
    with two_workers("ServerWorker"):
        server = await owner_agent.ensure_here()
        _set_created(server["id"], "2026-01-01 08:00:00")
    duty = _watch(desktop, "work", "the CI duty")
    alert = _watch(desktop, "alert", "an alert the owner made here")
    agent_posts.insert(desktop["id"], "Not delivered yet", post_id="undelivered")
    two_workers.roster = ["DesktopWorker", "ServerWorker"]
    _sync_directories(two_workers, ("DesktopWorker", "ServerWorker"))
    assert await owner_agent.settle() is True
    assert owner_agents.get(desktop["id"])["set_aside_at"]
    stopped = watches.get(duty)
    assert (stopped["status"], stopped["reason"], stopped["failures"]) == (
        "stopped", owner_agent.SET_ASIDE_REASON, 0)
    assert watches.get(alert)["status"] == "active"
    assert agent_posts.get("undelivered") is None
    assert await agent_poster.run_once() == 0
    assert (await owner_agent.ensure())["id"] == server["id"]
    assert await agent_poster.run_once() == 0


@pytest.mark.asyncio
async def test_create_forwarded_on_a_stale_copy_keeps_the_chosen_home(two_workers: Any) -> None:
    # S12: the attic still has B's old copy and B is reachable, but B no
    # longer holds that agent. The owner chose the desktop.
    b_agent, stale = await _stale_entry_of_a_set_aside_agent(two_workers)
    _deliver_setting(two_workers, "ServerWorker", stale, "AtticWorker")
    with two_workers("AtticWorker"):
        created = await owner_agent.ensure("dev_desktop")
    assert created["home_device_id"] == "dev_desktop" and created["id"] != b_agent["id"]
    with two_workers("ServerWorker"):
        assert _live_rows() == 0  # B created nothing.
    assert owner_agents.get_for_owner()["id"] == created["id"]
    _sync_directories(two_workers, ("AtticWorker", "DesktopWorker", "ServerWorker"))
    with two_workers("AtticWorker"):
        assert (await owner_agent.ensure("dev_desktop"))["id"] == created["id"]


@pytest.mark.asyncio
async def test_create_repairs_the_replacement_agent_the_survey_finds(two_workers: Any) -> None:
    # S14: the attic still has B's retired agent; B now holds a replacement
    # whose chat the owner deleted.
    _retired, stale = await _stale_entry_of_a_set_aside_agent(two_workers)
    with two_workers("ServerWorker"):
        replacement = await owner_agent.ensure_here()
        database.delete_session(replacement["conversation_session_id"])
    _deliver_setting(two_workers, "ServerWorker", stale, "AtticWorker")
    with two_workers("AtticWorker"):
        got = await owner_agent.ensure()
    assert got["id"] == replacement["id"] and got["remote"] is True
    assert got["conversation_session_id"] != replacement["conversation_session_id"]
    with two_workers("ServerWorker"):
        assert database.get_session(got["conversation_session_id"])


@pytest.mark.asyncio
async def test_a_stalled_peer_never_holds_up_the_watch_loop_or_the_poster(
    two_workers: Any, monkeypatch: MonkeyPatch,
) -> None:
    # S13: the earlier agent's worker accepts the confirmation call and hangs.
    import asyncio

    from app.core.watch_manager import WatchManager
    from app.network import control

    two_workers.roster = []
    desktop = await owner_agent.ensure_here()
    _set_created(desktop["id"], "2026-01-02 08:00:00")
    _no_quiet(desktop["id"])
    with two_workers("ServerWorker"):
        server = await owner_agent.ensure_here()
        _set_created(server["id"], "2026-01-01 08:00:00")
    two_workers.roster = ["DesktopWorker", "ServerWorker"]
    _sync_directories(two_workers, ("DesktopWorker", "ServerWorker"))
    agent_posts.insert(desktop["id"], "Not held up", post_id="on-time")
    gate, answer = asyncio.Event(), control.call

    async def stalled(device_id: str, action: str, body: dict[str, Any]) -> dict[str, Any]:
        await gate.wait()
        return await answer(device_id, action, body)

    monkeypatch.setattr(control, "call", stalled)
    manager = WatchManager()
    await asyncio.wait_for(manager.run_agent(), timeout=2)
    assert agent_posts.get("on-time")["status"] == "posted"
    settling = manager._settle_task
    await asyncio.wait_for(manager.run_agent(), timeout=2)  # The next pass: still one in flight.
    assert manager._settle_task is settling and not settling.done()
    gate.set()
    await asyncio.wait_for(settling, timeout=2)
    assert owner_agents.get(desktop["id"])["set_aside_at"]
    assert (await owner_agent.read())["id"] == server["id"]
    await manager.shutdown()


@pytest.mark.asyncio
async def test_a_hanging_earlier_peer_does_not_stop_the_next_being_asked(
    two_workers: Any, monkeypatch: MonkeyPatch,
) -> None:
    # S15: A (attic) < B (server) < C (desktop). A hangs; B answers; C retires to B.
    import asyncio

    from app.network import control

    agents = await _three_paired_agents(two_workers)
    _sync_directories(two_workers, ("AtticWorker", "DesktopWorker", "ServerWorker"))
    answer = control.call

    async def attic_hangs(device_id: str, action: str, body: dict[str, Any]) -> dict[str, Any]:
        if device_id == "dev_attic":
            await asyncio.Event().wait()
        return await answer(device_id, action, body)

    monkeypatch.setattr(control, "call", attic_hangs)
    monkeypatch.setattr(owner_agent, "PROBE_TIMEOUT_SECONDS", 0.05)
    assert await asyncio.wait_for(owner_agent.settle(), timeout=2) is True
    assert owner_agents.get(agents["DesktopWorker"]["id"])["set_aside_at"]
    with two_workers("ServerWorker"):
        assert owner_agents.get(agents["ServerWorker"]["id"])["set_aside_at"] is None


def test_the_active_agent_rule_compares_stored_values_only() -> None:
    dated = {"id": "b", "created_at": "2026-01-01T09:00:00+01:00"}
    same_moment = {"id": "a", "created_at": "2026-01-01 08:00:00"}
    undated = {"id": "0", "created_at": None}
    later = {"id": "0", "created_at": "2026-01-02T00:00:00+00:00"}
    # Same instant in two spellings: the smaller id wins. No created_at ranks last.
    assert owner_agent.earliest([dated, undated, later, same_moment]) is same_moment
    assert owner_agent.earliest([undated, later]) is later


@pytest.mark.asyncio
async def test_an_offline_worker_does_not_hide_an_agent_another_worker_holds(
    two_workers: Any,
) -> None:
    # S6: from the desktop, an unrelated worker listed first is offline while
    # the server holds the agent.
    with two_workers("ServerWorker"):
        held = await owner_agent.ensure_here()
    two_workers.roster = ["AtticWorker", "DesktopWorker", "ServerWorker"]
    two_workers.offline.add("AtticWorker")
    got = await owner_agent.ensure()
    assert got["id"] == held["id"] and got["remote"] is True
    assert _agent_rows() == 0


@pytest.mark.asyncio
async def test_first_creation_announces_the_new_chat(
    agent_env: AsyncMock, monkeypatch: MonkeyPatch,
) -> None:
    # S7: the home worker's open sidebar learns about the new conversation.
    announce = AsyncMock()
    monkeypatch.setattr(owner_agent, "_broadcast_created", announce)
    agent = await owner_agent.ensure()
    announce.assert_awaited_once_with(agent["conversation_session_id"])
    await owner_agent.ensure()
    announce.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_crash_between_chat_and_claim_leaves_one_chat(
    two_workers: Any, monkeypatch: MonkeyPatch,
) -> None:
    # S8: the worker dies after saving the chat, before finishing the claim;
    # the first retry finds the server offline and drops the claim.
    finish = owner_agents.finish_claim

    def crash(*_args: Any, **_kwargs: Any) -> bool:
        raise RuntimeError("worker stopped")

    monkeypatch.setattr(owner_agents, "finish_claim", crash)
    with pytest.raises(RuntimeError):
        await owner_agent.ensure_here()
    monkeypatch.setattr(owner_agents, "finish_claim", finish)
    two_workers.offline.add("ServerWorker")
    with pytest.raises(ValueError, match="ServerWorker is offline"):
        await owner_agent.ensure_here()
    two_workers.offline.clear()
    agent = await owner_agent.ensure_here()
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT id FROM sessions")
        assert [row["id"] for row in c.fetchall()] == [agent["conversation_session_id"]]


@pytest.mark.asyncio
async def test_the_agent_conversation_cannot_be_moved_or_unpinned(agent_env: AsyncMock) -> None:
    # S2: every move and resume-here reaches the owner's export, which refuses.
    from app.network import handoff

    agent = await owner_agent.ensure()
    sid = agent["conversation_session_id"]
    with pytest.raises(ValueError, match="agent's conversation"):
        handoff.begin(sid, "dev_elsewhere")
    with pytest.raises(ValueError, match="agent's conversation"):
        owner_agent.refuse_move(sid)
    other = str(uuid.uuid4())
    database.create_session(other, agent["profile_id"], title="Ordinary chat")
    owner_agent.refuse_move(other)  # Other chats move as before.


@pytest.mark.asyncio
async def test_a_conversation_owned_elsewhere_is_never_marked_delivered(
    agent_env: AsyncMock, monkeypatch: MonkeyPatch,
) -> None:
    # S2: the conversation moved away before moves were refused. This worker
    # only holds a mirror, so the post goes to a fresh conversation here.
    from app.network import control

    agent = await owner_agent.ensure()
    _no_quiet(agent["id"])
    moved = agent["conversation_session_id"]
    monkeypatch.setattr(control, "owner_of",
                        lambda row: "dev_elsewhere" if row["id"] == moved else None)
    post_id = agent_poster.enqueue_post(agent["id"], "Not into a mirror")
    assert agent_poster.deliver(post_id, moved) is False
    assert agent_posts.get(post_id)["status"] == "pending"
    assert await agent_poster.run_once() == 1
    fresh = owner_agents.get(agent["id"])["conversation_session_id"]
    assert fresh != moved
    assert agent_posts.get(post_id)["session_id"] == fresh
    assert not _events(moved)


@pytest.mark.asyncio
async def test_quiet_hours_starting_mid_backlog_hold_the_rest(
    agent_env: AsyncMock, monkeypatch: MonkeyPatch,
) -> None:
    # S3: quiet hours begin after the first post of a three-post backlog.
    agent = await owner_agent.ensure()
    sid = agent["conversation_session_id"]
    posts = [agent_poster.enqueue_post(agent["id"], f"Backlog {n}", needs_reply=True) for n in range(3)]
    answers = iter([False, False])
    monkeypatch.setattr(owner_agent, "in_quiet_hours", lambda *_a, **_k: next(answers, True))
    assert await agent_poster.run_once() == 1
    assert [agent_posts.get(p)["status"] for p in posts] == ["posted", "held", "held"]
    assert [e["payload"]["data"]["text"] for e in _events(sid)] == ["Backlog 0"]
    agent_env.assert_awaited_once()


@pytest.mark.asyncio
async def test_enqueue_refuses_an_unknown_agent_or_empty_text(agent_env: AsyncMock) -> None:
    with pytest.raises(ValueError, match="does not exist"):
        agent_poster.enqueue_post(str(uuid.uuid4()), "text")
    agent = await owner_agent.ensure()
    with pytest.raises(ValueError, match="needs text"):
        agent_poster.enqueue_post(agent["id"], "   ")


# ---------------------------------------------------------------------------
# Retiring the agent (the owner's way back)
# ---------------------------------------------------------------------------


def _watch(agent: dict[str, Any], action: str, description: str) -> str:
    from app.db import agent_duties, watches

    wid = watches.create(
        owner="admin", creating_session_id=agent["conversation_session_id"],
        worker_id=settings.effective_instance_id, agent_id=agent["profile_id"],
        description=description, source={"kind": "schedule", "every_seconds": 900}, filter={},
        action=action, permissions={}, daily_budget_usd=1.0,
    )
    if action == "work":
        with get_db() as conn:
            agent_duties.create(conn, wid, {"agent_id": agent["id"], "instruction": "Check CI",
                                            "model": "gpt-6-luna", "per_run_cap_usd": 0.5})
    return wid


@pytest.fixture
def fresh_retired(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(owner_agent, "_RETIRED_HERE", set())
    monkeypatch.setattr(owner_agent, "_RENAMED_HERE", {})


@pytest.mark.asyncio
async def test_retire_on_the_home_worker_stops_duties_drops_posts_and_frees_the_chat(
    agent_env: AsyncMock, fresh_retired: None, monkeypatch: MonkeyPatch,
) -> None:
    from app.api import sessions
    from app.db import watches
    from app.network import session_active

    monkeypatch.setattr(engine, "cached_context", lambda: SimpleNamespace(device_id="dev_home"))
    agent = await owner_agent.ensure()
    sid = agent["conversation_session_id"]
    duty = _watch(agent, "work", "the CI duty")
    alert = _watch(agent, "alert", "an alert the owner made here")
    pending = agent_poster.enqueue_post(agent["id"], "Not delivered yet")
    held = agent_poster.enqueue_post(agent["id"], "Held for the morning")
    agent_posts.hold_pending(agent["id"])
    agent_poster.enqueue_post(agent["id"], "Still pending")
    owner_agent.publish()
    assert json.loads(database.get_system_setting("agent_directory:dev_home"))

    assert await owner_agent.retire() == {"retired": True}
    assert await owner_agent.retire() == {"retired": False}  # A repeat answers cleanly.
    assert owner_agents.get(agent["id"])["set_aside_at"]
    assert await owner_agent.read() is None
    assert database.get_system_setting("agent_directory:dev_home") == "[]"
    stopped = watches.get(duty)
    assert (stopped["status"], stopped["reason"]) == ("stopped", owner_agent.RETIRED_REASON)
    assert watches.get(alert)["status"] == "active"  # An ordinary watch stays.
    assert agent_posts.get(pending) is None and agent_posts.get(held) is None
    assert owner_agent.waiting_count(agent) == 0
    assert await agent_poster.run_once() == 0
    with pytest.raises(ValueError, match="does not exist"):
        agent_poster.enqueue_post(agent["id"], "A run that finished after the retire")
    # The settle pass leaves it set aside; nothing revives it.
    assert await owner_agent.settle() is False
    assert owner_agents.get_for_owner() is None

    # The conversation is an ordinary chat now: it settles and deletes.
    assert not owner_agent.is_conversation(sid)
    row = await session_active.update_membership(database.get_session(sid), False)
    assert not row["is_active"]
    from fastapi import BackgroundTasks
    await sessions._delete_session(database.get_session(sid), BackgroundTasks())
    assert database.get_session(sid) is None

    # A new agent is a fresh one with a fresh conversation.
    again = await owner_agent.ensure()
    assert again["id"] != agent["id"]
    assert again["conversation_session_id"] not in (None, sid)
    assert database.get_session(again["conversation_session_id"])["title"] == "Agent"
    assert owner_agents.get(agent["id"])["set_aside_at"]  # Never revived.


@pytest.mark.asyncio
async def test_retire_from_another_worker_goes_to_the_home_worker(
    two_workers: Any, fresh_retired: None,
) -> None:
    created = await owner_agent.ensure()
    with two_workers("ServerWorker"):
        published = database.get_system_setting("agent_directory:dev_server")
    database.set_system_setting("agent_directory:dev_server", published)  # Synced here.
    assert (await owner_agent.read())["remote"] is True

    assert await owner_agent.retire() == {"retired": True}
    with two_workers("ServerWorker"):
        assert owner_agents.get(created["id"])["set_aside_at"]
        assert database.get_system_setting("agent_directory:dev_server") == "[]"
    # The withdrawn copy has not synced here yet: the row is gone anyway.
    assert await owner_agent.read() is None
    assert not owner_agent.is_conversation(created["conversation_session_id"])
    assert await owner_agent.retire() == {"retired": False}
    # A new agent is created, not the retired one repaired.
    again = await owner_agent.ensure()
    assert again["id"] != created["id"]


@pytest.mark.asyncio
async def test_retire_refuses_while_the_home_worker_is_offline_or_too_old(
    two_workers: Any, fresh_retired: None,
) -> None:
    created = await owner_agent.ensure()
    with two_workers("ServerWorker"):
        published = database.get_system_setting("agent_directory:dev_server")
    database.set_system_setting("agent_directory:dev_server", published)
    two_workers.offline.add("ServerWorker")
    with pytest.raises(ValueError, match="The agent's worker .* is offline"):
        await owner_agent.retire()
    two_workers.offline.clear()
    two_workers.older.add("ServerWorker")
    with pytest.raises(ValueError, match="needs an AI Shuffle update before its agent can be retired"):
        await owner_agent.retire()
    two_workers.older.clear()
    with two_workers("ServerWorker"):
        assert owner_agents.get(created["id"])["set_aside_at"] is None
    assert (await owner_agent.read())["id"] == created["id"]


@pytest.mark.asyncio
async def test_a_forwarded_retire_on_a_stale_copy_retires_nothing(
    two_workers: Any, fresh_retired: None,
) -> None:
    with two_workers("ServerWorker"):
        held = await owner_agent.ensure_here()
        assert await owner_agent.handle({"operation": "retire", "agent_id": "another-agent"},
                                        "dev_desktop") == {"retired": False}
        assert owner_agents.get(held["id"])["set_aside_at"] is None
        with pytest.raises(ValueError, match="agent_id is required"):
            await owner_agent.handle({"operation": "retire"}, "dev_desktop")


async def _synced_agent_from_the_server(two_workers: Any) -> dict[str, Any]:
    """An agent living on the server, its display copy synced to the desktop."""
    created = await owner_agent.ensure()
    with two_workers("ServerWorker"):
        published = database.get_system_setting("agent_directory:dev_server")
    database.set_system_setting("agent_directory:dev_server", published)
    return created


def _frees_the_chat(sid: str) -> None:
    """The owner's delete and settle of ``sid`` pass on this worker."""
    from app.network import session_active

    owner_agent.refuse_delete(sid)
    owner_agent.refuse_settle(sid)
    session_active.refuse_agent_settle(sid, False)


@pytest.mark.asyncio
async def test_a_retry_after_a_lost_answer_still_frees_the_chat_here(
    two_workers: Any, fresh_retired: None,
) -> None:
    # S17: the home worker applied the first retire, but its answer never came back.
    created = await _synced_agent_from_the_server(two_workers)
    sid = created["conversation_session_id"]
    with pytest.raises(PermissionError):
        owner_agent.refuse_delete(sid)
    with two_workers("ServerWorker"):
        assert await owner_agent.handle({"operation": "retire", "agent_id": created["id"]},
                                        "dev_desktop") == {"retired": True}
    assert (await owner_agent.read())["id"] == created["id"]  # The stale copy is still here.

    # Asked again, the home worker says it no longer holds that agent.
    assert await owner_agent.retire() == {"retired": False}
    assert await owner_agent.read() is None
    _frees_the_chat(sid)
    assert await owner_agent.retire() == {"retired": False}


@pytest.mark.asyncio
async def test_a_third_worker_retiring_after_another_frees_the_chat_there(
    two_workers: Any, fresh_retired: None,
) -> None:
    # S17: the desktop retired it; the attic still has the copy from before.
    created = await _synced_agent_from_the_server(two_workers)
    sid = created["conversation_session_id"]
    with two_workers("ServerWorker"):
        published = database.get_system_setting("agent_directory:dev_server")
    two_workers.roster.append("AtticWorker")
    with two_workers("AtticWorker"):
        database.set_system_setting("agent_directory:dev_server", published)
    assert await owner_agent.retire() == {"retired": True}
    owner_agent._RETIRED_HERE.clear()  # The attic is another process: it never saw that.

    with two_workers("AtticWorker"):
        assert (await owner_agent.read())["id"] == created["id"]
        assert await owner_agent.retire() == {"retired": False}
        assert await owner_agent.read() is None
        _frees_the_chat(sid)


@pytest.mark.asyncio
async def test_an_answer_that_is_not_a_yes_or_no_hides_nothing(
    two_workers: Any, fresh_retired: None, monkeypatch: MonkeyPatch,
) -> None:
    from app.network import control

    created = await _synced_agent_from_the_server(two_workers)

    async def garbled(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"retired": "maybe"}

    monkeypatch.setattr(control, "call", garbled)
    with pytest.raises(ValueError, match="could not read"):
        await owner_agent.retire()
    assert (await owner_agent.read())["id"] == created["id"]


def _names(agent: dict[str, Any]) -> tuple[str, str]:
    """What this worker holds: the agent's name and its conversation's title."""
    return (owner_agents.get(agent["id"])["name"],
            database.get_session(agent["conversation_session_id"])["title"])


@pytest.mark.asyncio
async def test_rename_on_the_home_worker_reaches_every_place_that_names_the_agent(
    agent_env: AsyncMock, monkeypatch: MonkeyPatch,
) -> None:
    from app.core import agent_identity, agent_state
    from app.core.global_events import global_events

    monkeypatch.setattr(engine, "cached_context", lambda: SimpleNamespace(device_id="dev_home"))
    agent = await owner_agent.ensure()
    sid = agent["conversation_session_id"]
    told: list[tuple[Any, ...]] = []
    monkeypatch.setattr(global_events, "resources_changed", lambda *names, **_kw: told.append(names))

    name = "\u00c9" * owner_agent.NAME_MAX  # The longest name, in two-byte letters.
    renamed = await owner_agent.rename(f"  {name} ")
    assert renamed["name"] == name and renamed["id"] == agent["id"]
    assert _names(agent) == (name, name)
    assert json.loads(database.get_system_setting("agent_directory:dev_home"))[0]["name"] == name
    assert (owner_agent.RESOURCE,) in told
    # The agent is told it whole, in its instruction and in its state note.
    assert f'"{name}"' in agent_identity.standing_instruction(sid)
    assert f'Name: "{name}" ' in agent_state.render(owner_agents.get(agent["id"]))

    # Clearing the conversation keeps it, and so does a replaced conversation.
    database.clear_session_conversation(sid)
    assert _names(agent) == (name, name)
    database.delete_session(sid)
    again = await owner_agent.ensure()
    assert again["id"] == agent["id"] and _names(again) == (name, name)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [
    "", "   ", "x" * 81, "two\nlines", "nul\x00", "\ud800", "\u200b", None, 7,
])
async def test_a_bad_name_renames_nothing(agent_env: AsyncMock, name: Any) -> None:
    agent = await owner_agent.ensure()
    with pytest.raises(ValueError, match="The agent's name must be"):
        await owner_agent.rename(name)
    with pytest.raises(ValueError, match="The agent's name must be"):
        await owner_agent.handle(
            {"operation": "rename", "agent_id": agent["id"], "name": name}, "dev_desktop")
    assert _names(agent) == ("Agent", "Agent")


@pytest.mark.asyncio
async def test_rename_without_an_agent_says_so(agent_env: AsyncMock) -> None:
    with pytest.raises(ValueError, match="There is no agent to rename"):
        await owner_agent.rename("Juno")
    assert owner_agents.get_any_for_owner() is None


@pytest.mark.asyncio
async def test_rename_from_another_worker_goes_to_the_home_worker(
    two_workers: Any, fresh_retired: None, monkeypatch: MonkeyPatch,
) -> None:
    from app.core import agent_settings

    created = await _synced_agent_from_the_server(two_workers)
    retitled: list[tuple[str, str]] = []

    async def retitle(session_id: str, name: str) -> None:
        retitled.append((settings.instance_id, name))

    monkeypatch.setattr(agent_settings, "retitle_conversation", retitle)
    renamed = await owner_agent.rename("Juno")
    assert renamed["id"] == created["id"] and renamed["name"] == "Juno" and renamed["remote"] is True
    # The home worker's chat, then this worker's copy of it.
    assert retitled == [("ServerWorker", "Juno"), ("DesktopWorker", "Juno")]
    assert owner_agents.get_any_for_owner() is None  # Nothing on the desktop.
    with two_workers("ServerWorker"):
        assert owner_agents.get(created["id"])["name"] == "Juno"
        published = database.get_system_setting("agent_directory:dev_server")
    # The new copy has not synced here yet: the old name never comes back.
    assert (await owner_agent.read())["name"] == "Juno"
    assert (await owner_agent.rename("Scout"))["name"] == "Scout"
    assert (await owner_agent.read())["name"] == "Scout"
    database.set_system_setting("agent_directory:dev_server", published)  # Juno's copy, late.
    assert (await owner_agent.read())["name"] == "Scout"
    with two_workers("ServerWorker"):
        latest = database.get_system_setting("agent_directory:dev_server")
    database.set_system_setting("agent_directory:dev_server", latest)
    assert (await owner_agent.read())["name"] == "Scout"
    # Once it arrived, a name given elsewhere shows at once, an earlier one too.
    database.set_system_setting("agent_directory:dev_server", published)
    assert (await owner_agent.read())["name"] == "Juno"


@pytest.mark.asyncio
async def test_a_name_given_here_gives_way_when_its_copy_never_comes(
    two_workers: Any, fresh_retired: None, monkeypatch: MonkeyPatch,
) -> None:
    # Named back on the home worker before the copy left it: nothing changes here.
    await _synced_agent_from_the_server(two_workers)
    await owner_agent.rename("Juno")
    assert (await owner_agent.read())["name"] == "Juno"
    late = owner_agent.clock.monotonic() + owner_agent.RENAME_SYNC_SECONDS
    monkeypatch.setattr(owner_agent, "clock", SimpleNamespace(monotonic=lambda: late))
    assert (await owner_agent.read())["name"] == "Agent"


@pytest.mark.asyncio
async def test_rename_changes_nothing_while_the_home_worker_is_offline_or_too_old(
    two_workers: Any, fresh_retired: None, monkeypatch: MonkeyPatch,
) -> None:
    from app.network import control

    created = await _synced_agent_from_the_server(two_workers)
    two_workers.offline.add("ServerWorker")
    with pytest.raises(ValueError, match="The agent's worker .* is offline"):
        await owner_agent.rename("Juno")
    two_workers.offline.clear()
    two_workers.older.add("ServerWorker")
    with pytest.raises(ValueError, match="needs an AI Shuffle update before its agent can be renamed"):
        await owner_agent.rename("Juno")
    two_workers.older.clear()

    # A version with the agent but without rename refuses the operation itself.
    answers: list[Exception] = [
        control.ControlRefused("Unknown owner agent control operation"),
        control.MaybeApplied("timed out"),
    ]

    async def refuse(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise answers.pop(0)

    with monkeypatch.context() as patched:
        patched.setattr(control, "call", refuse)
        with pytest.raises(ValueError, match="needs an AI Shuffle update before its agent can be renamed"):
            await owner_agent.rename("Juno")
        with pytest.raises(ValueError, match="did not confirm the new name"):
            await owner_agent.rename("Juno")
    assert (await owner_agent.read())["name"] == "Agent"
    with two_workers("ServerWorker"):
        assert _names(created) == ("Agent", "Agent")


@pytest.mark.asyncio
async def test_a_forwarded_rename_on_a_stale_copy_renames_nothing(two_workers: Any) -> None:
    with two_workers("ServerWorker"):
        held = await owner_agent.ensure_here()
        assert await owner_agent.handle(
            {"operation": "rename", "agent_id": "another-agent", "name": "Juno"},
            "dev_desktop") == {"agent": None}
        with pytest.raises(ValueError, match="agent_id is required"):
            await owner_agent.handle({"operation": "rename", "name": "Juno"}, "dev_desktop")
        assert _names(held) == ("Agent", "Agent")


class _FailingCursor:
    """A cursor that fails the ``nth`` statement containing ``marker``."""

    def __init__(self, cursor: Any, plan: dict[str, Any]) -> None:
        self._cursor, self._plan = cursor, plan

    def execute(self, sql: str, params: Any = ()) -> Any:
        plan = self._plan
        if plan["armed"] and plan["marker"] in sql:
            plan["seen"] += 1
            if plan["seen"] == plan["nth"]:
                raise RuntimeError(f"injected failure at {plan['marker']}")
        return self._cursor.execute(sql, params)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)


class _FailingConnection:
    def __init__(self, conn: Any, plan: dict[str, Any]) -> None:
        self._conn, self._plan = conn, plan

    def cursor(self, *args: Any, **kwargs: Any) -> _FailingCursor:
        return _FailingCursor(self._conn.cursor(*args, **kwargs), self._plan)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


@pytest.mark.asyncio
@pytest.mark.parametrize("marker,nth", [
    ("UPDATE owner_agents", 1),      # setting the agent aside
    ("UPDATE watches", 2),           # the second duty, after the first one stopped
    ("UPDATE watch_events", 1),      # cancelling a duty's pending events
    ("DELETE FROM agent_posts", 1),  # dropping the undelivered posts
])
async def test_a_retire_that_fails_part_way_changes_nothing_and_a_retry_finishes(
    agent_env: AsyncMock, fresh_retired: None, monkeypatch: MonkeyPatch, marker: str, nth: int,
) -> None:
    # S18: one transaction. A failure at any step leaves the agent live with
    # every duty and post as it was, and asking again does all of it.
    from contextlib import contextmanager

    from app.db import watches

    monkeypatch.setattr(engine, "cached_context", lambda: SimpleNamespace(device_id="dev_home"))
    agent = await owner_agent.ensure()
    duties = [_watch(agent, "work", f"duty {n}") for n in range(2)]
    watches.append_events(watches.get(duties[0]), [("tick-1", {"at": "07:00"})])
    post = agent_poster.enqueue_post(agent["id"], "Not delivered yet")
    owner_agent.publish()

    plan = {"armed": True, "marker": marker, "nth": nth, "seen": 0}
    real_get_db = owner_agents.get_db

    @contextmanager
    def failing_db() -> Iterator[Any]:
        with real_get_db() as conn:
            yield _FailingConnection(conn, plan)

    # Every store a retire writes through, however it splits the work.
    for module in (owner_agents, watches, agent_posts):
        monkeypatch.setattr(module, "get_db", failing_db)
    with pytest.raises(RuntimeError, match="injected failure"):
        await owner_agent.retire()
    assert plan["seen"] == nth
    plan["armed"] = False

    assert owner_agents.get(agent["id"])["set_aside_at"] is None
    assert (await owner_agent.read())["id"] == agent["id"]
    assert [watches.get(w)["status"] for w in duties] == ["active", "active"]
    assert [e["status"] for e in watches.events(duties[0])] == ["pending"]
    assert agent_posts.get(post) is not None
    assert json.loads(database.get_system_setting("agent_directory:dev_home"))

    assert await owner_agent.retire() == {"retired": True}
    assert owner_agents.get(agent["id"])["set_aside_at"]
    assert [(watches.get(w)["status"], watches.get(w)["reason"]) for w in duties] == [
        ("stopped", owner_agent.RETIRED_REASON)] * 2
    assert watches.events(duties[0]) == []
    assert agent_posts.get(post) is None
    assert database.get_system_setting("agent_directory:dev_home") == "[]"


@pytest.mark.asyncio
async def test_a_retire_cut_off_before_withdrawing_the_copy_withdraws_it_when_asked_again(
    agent_env: AsyncMock, fresh_retired: None, monkeypatch: MonkeyPatch,
) -> None:
    # S18: the transaction committed, then the worker stopped before publishing.
    monkeypatch.setattr(engine, "cached_context", lambda: SimpleNamespace(device_id="dev_home"))
    agent = await owner_agent.ensure()
    owner_agent.publish()
    real_publish = owner_agent.publish

    def cut_off() -> None:
        raise RuntimeError("worker stopped")

    monkeypatch.setattr(owner_agent, "publish", cut_off)
    with pytest.raises(RuntimeError, match="worker stopped"):
        await owner_agent.retire()
    assert owner_agents.get(agent["id"])["set_aside_at"]
    assert json.loads(database.get_system_setting("agent_directory:dev_home"))  # Still listed.

    monkeypatch.setattr(owner_agent, "publish", real_publish)
    assert await owner_agent.retire() == {"retired": False}
    assert database.get_system_setting("agent_directory:dev_home") == "[]"


@pytest.mark.asyncio
async def test_a_set_aside_agent_gets_no_new_conversation(agent_env: AsyncMock) -> None:
    # S19: its chat was deleted, then it was retired while a repair was on its way.
    agent = await owner_agent.ensure()
    old = agent["conversation_session_id"]
    database.delete_session(old)
    assert owner_agents.set_aside(agent["id"])
    before = _session_count()
    assert owner_agent.ensure_conversation(agent) == (old, False)
    assert owner_agents.get(agent["id"])["conversation_session_id"] == old
    assert _session_count() == before  # The fresh chat was deleted again.


def _session_count() -> int:
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT COUNT(*) AS n FROM sessions")
        return int(c.fetchone()["n"])


@pytest.mark.asyncio
async def test_a_repair_waits_for_a_retire_on_the_same_worker(agent_env: AsyncMock) -> None:
    # S19: a peer's repair that arrives while this worker retires sees the result.
    import asyncio

    agent = await owner_agent.ensure()
    async with owner_agent._creation_lock():
        repair = asyncio.create_task(owner_agent.repair_here(agent["id"]))
        await asyncio.sleep(0.05)
        assert not repair.done()
        assert owner_agents.retire(agent["id"], owner_agent.RETIRED_REASON) is not None
    assert await repair is None

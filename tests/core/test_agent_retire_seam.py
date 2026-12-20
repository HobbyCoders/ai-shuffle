"""Retiring the agent against the work run engine (#2261: retire x S4).

The same real paths as ``test_duty_runs``: duties created by talking in the
agent's conversation, fired by the watch manager, admitted and started by
``duty_runs``; the retire is ``owner_agent.retire_here`` (what
``DELETE /api/v1/owner/agent`` runs on the agent's worker).
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from pytest import MonkeyPatch

from app.core import agent_settings, agent_state, duty_runs, owner_agent, spending_limits, watches
from app.core.agent_types import PermissionResultAllow
from app.core.permission_handler import permission_handler
from app.core.session_modes import work_session_id
from app.db import database, owner_agents
from app.db import watches as store
from tests.core.test_duty_runs import (
    allow as allow,
    book,
    duty_data,
    end,
    event,
    fire,
    make_duty,
    pending_event,
    posts,
    run_turn,
    settle_pass,
    stops as stops,
)
from tests.core.test_watch_duties import chat as chat
from tests.core.test_watches import owner as owner


def _spent(agent_id: str) -> float:
    _, start, _, _ = spending_limits.day_window()
    return store.agent_spent(agent_id, start)


async def test_a_run_that_already_reported_settles_quietly_after_a_retire(
    owner: dict[str, Any], chat: dict[str, Any], allow: AsyncMock, stops: AsyncMock,
) -> None:
    watch = await make_duty(chat)
    agent = owner_agents.get_for_owner()
    ev = await fire(watch, pending_event(watch))
    sid = work_session_id(ev["id"])
    turn = run_turn(ev)
    store.record_outcome(ev["id"], store.OUTCOME_POST, "Main is green again")
    assert await owner_agent.retire_here() == {"retired": True}
    book(sid, turn, 0.2)
    end(turn, "completed")
    await settle_pass(store.get(watch["id"]), ev)
    settled = event(ev["id"])
    assert settled["status"] == "delivered" and settled["cost_usd"] == pytest.approx(0.2)
    row = store.get(watch["id"])
    assert (row["status"], row["reason"], row["failures"]) == ("stopped", owner_agent.RETIRED_REASON, 0)
    assert posts(agent["id"]) == []  # Dropped: the agent posts nothing any more.
    assert _spent(agent["id"]) == pytest.approx(0.2)  # What it already spent still counts.


async def test_events_waiting_or_admitted_at_a_retire_never_run_or_hold_money(
    owner: dict[str, Any], chat: dict[str, Any], allow: AsyncMock,
) -> None:
    watch = await make_duty(chat)
    agent = owner_agents.get_for_owner()
    admitted = pending_event(watch)
    assert await duty_runs.admit(watch, event(admitted["id"]))
    waiting = pending_event(watch)
    assert _spent(agent["id"]) == pytest.approx(duty_runs.WORK_RESERVE_USD)  # The admitted run's reservation.

    assert await owner_agent.retire_here() == {"retired": True}
    assert event(waiting["id"])["status"] == "cancelled"
    await settle_pass(store.get(watch["id"]), admitted)
    assert event(admitted["id"])["status"] == "cancelled"
    assert database.get_session(work_session_id(admitted["id"])) is None  # Never started.
    assert _spent(agent["id"]) == 0

    # An event that slipped in anyway is refused at admission, and the stopped
    # duty is never admitted from again (the manager skips stopped watches).
    late = pending_event(watch)
    assert await duty_runs.admit(store.get(watch["id"]), event(late["id"])) is False
    assert store.get(watch["id"])["status"] == "stopped"
    assert _spent(agent["id"]) == 0


async def test_after_a_retire_no_work_duty_is_created_resumed_or_finished_by_the_old_chat(
    owner: dict[str, Any], chat: dict[str, Any], allow: AsyncMock, monkeypatch: MonkeyPatch,
) -> None:
    watch = await make_duty(chat)
    assert await owner_agent.retire_here() == {"retired": True}
    with pytest.raises(ValueError, match="you don't have one yet"):
        await watches.create_from_conversation(chat["id"], duty_data(description="another duty"))
    store.set_status(watch["id"], watch["owner"], "active")  # Resume: a stop is final.
    assert store.get(watch["id"])["status"] == "stopped"


async def test_a_retire_while_the_duty_card_is_open_creates_nothing(
    owner: dict[str, Any], chat: dict[str, Any], monkeypatch: MonkeyPatch,
) -> None:
    # A turn still streaming in the conversation asked for a duty; the owner
    # retires the agent before answering the card, then approves it.
    async def retire_then_approve(*_args: Any, **_kwargs: Any) -> Any:
        assert await owner_agent.retire_here() == {"retired": True}
        return PermissionResultAllow()

    monkeypatch.setattr(permission_handler, "request_permission", AsyncMock(side_effect=retire_then_approve))
    with pytest.raises(ValueError, match="you don't have one yet"):
        await watches.create_from_conversation(chat["id"], duty_data())
    assert [row for row in store.list_watches() if row["action"] == watches.ACTION_WORK] == []


async def test_a_new_agent_after_a_retire_starts_with_nothing_of_the_old_one(
    owner: dict[str, Any], chat: dict[str, Any], allow: AsyncMock, stops: AsyncMock,
) -> None:
    watch = await make_duty(chat)
    old = owner_agents.get_for_owner()
    ev = await fire(watch, pending_event(watch))
    run_sid = work_session_id(ev["id"])
    turn = run_turn(ev)
    book(run_sid, turn, 0.3)
    assert await owner_agent.retire_here() == {"retired": True}

    new = await owner_agent.ensure()
    assert new["id"] != old["id"] and new["conversation_session_id"] != chat["id"]
    assert _spent(new["id"]) == 0
    note = agent_state.render(owner_agents.get(new["id"]))
    assert "my usage this week" not in note and "running since" not in note
    assert "Background spend today: $0.00" in note
    report = agent_settings.spend_report(owner_agents.get(new["id"]))
    assert (report["total_usd"], report["by_duty"]) == (0, [])
    # The retired agent's run session stays hidden; it never becomes a chat.
    assert database.get_session(run_sid)["hidden"]


async def test_retiring_mid_run_stops_it_as_an_owner_stop_and_counts_no_failure(
    owner: dict[str, Any], chat: dict[str, Any], allow: AsyncMock, stops: AsyncMock,
    monkeypatch: MonkeyPatch,
) -> None:
    from app.core import agent_poster

    watch = await make_duty(chat)
    agent = owner_agents.get_for_owner()
    ev = await fire(watch, pending_event(watch))
    sid = work_session_id(ev["id"])
    turn = run_turn(ev)
    assert await owner_agent.retire_here() == {"retired": True}
    await duty_runs.enforce()
    stops.assert_awaited_once_with(sid, "stop", turn_id=turn["id"], source="watch")
    assert store.outcome(ev["id"])["kind"] == store.OUTCOME_CANCELLED
    tried = []
    monkeypatch.setattr(agent_poster, "enqueue_post", lambda *a, **k: tried.append(a))
    book(sid, turn, 0.1)
    end(turn, "aborted", stop_reason="interrupted")
    for _ in range(2):  # A second settle pass changes nothing.
        await settle_pass(store.get(watch["id"]), ev)
        settled = event(ev["id"])
        assert settled["status"] == "delivered" and settled["cost_usd"] == pytest.approx(0.1)
        row = store.get(watch["id"])
        assert (row["status"], row["reason"], row["failures"]) == (
            "stopped", owner_agent.RETIRED_REASON, 0)
    assert tried == [] and posts(agent["id"]) == []  # No post was even tried.
    assert _spent(agent["id"]) == pytest.approx(0.1)  # Only what it had already spent.
    # What the owner sees on the duty (ListWatches, the watches panel): stopped
    # because the agent was retired, not a run that failed.
    shown = next(r for r in watches.panel_rows() if r["id"] == watch["id"])
    assert (shown["status"], shown["reason"], shown["can_stop"]) == (
        "stopped", owner_agent.RETIRED_REASON, False)

"""A duty's model: one rule with the agent settings, checked again before each run.

A duty is created or changed by talking in the agent's conversation
(``watches.create_from_conversation``): its model must pass the agent
settings' rule (``agent_settings.clean_model``), and a refusal names what is
offered so the model can correct its call in the same turn. A saved duty whose
model is no longer offered (a row an earlier build wrote, a model since
disabled for pickers) is fired by the real watch manager pass and runs
nothing; the agent's conversation is told once. A run whose provider says its
model does not exist reports that cause in plain words.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pytest import MonkeyPatch

from app.core import duty_runs, watches
from app.core import watch_manager as manager
from app.core.session_modes import work_session_id
from app.db import agent_duties, database, turns
from app.db import watches as store
from app.db.base import get_db
from app.db.session_events import append_events
from tests.core.test_duty_runs import (
    agent_id,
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
)
from tests.core.test_duty_runs import allow as allow
from tests.core.test_watch_duties import chat as chat
from tests.core.test_watches import owner as owner

ALIASES = "haiku, sonnet, opus or fable"
PROVIDER_FORM = "'prov:<providerId>:<modelId>'"


@pytest.fixture
def offered(monkeypatch: MonkeyPatch) -> set[str]:
    """What this install offers: the aliases, two versions a subscription CLI
    lists, minus any the owner disabled for pickers (the returned set), and
    one provider model (``prov:p1:gpt-6-luna``)."""
    from app.core import claude_cli_models, model_registry, provider_agent

    disabled: set[str] = set()
    monkeypatch.setattr(claude_cli_models, "versioned_entries",
                        lambda: [{"value": "claude-mythos-5-1"}, {"value": "claude-opus-4-6"}])
    monkeypatch.setattr(model_registry, "_disabled_subscription_models", lambda *a: set(disabled))
    monkeypatch.setattr(provider_agent, "validate_provider_model",
                        lambda pid, mid, **kw: SimpleNamespace(
                            ok=(pid, mid) == ("p1", "gpt-6-luna"), reason=f"'{mid}' is not listed"))
    return disabled


def prepare_model(chat: dict[str, Any], model: str, **duty: Any) -> str:
    data = duty_data()
    data["duty"] = dict(data["duty"], model=model, **duty)
    return watches.prepare(chat["id"], data)["duty"]["model"]


# ---------------------------------------------------------------------------
# Creating and changing a duty
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model", ["claude-sonnet-4-5", "claude-made-up", "gpt-6"])
def test_an_unknown_bare_id_is_refused_with_what_is_offered(
    owner: dict[str, Any], chat: dict[str, Any], offered: set[str], model: str,
) -> None:
    with pytest.raises(ValueError) as refused:
        prepare_model(chat, model)
    message = str(refused.value)
    assert message.startswith(f"duty.model: '{model}' is not a model this install offers.")
    assert ALIASES in message and PROVIDER_FORM in message


def test_aliases_offered_versions_and_listed_provider_models_pass(
    owner: dict[str, Any], chat: dict[str, Any], offered: set[str],
) -> None:
    assert prepare_model(chat, "sonnet") == "sonnet"
    assert prepare_model(chat, "claude-mythos-5-1") == "claude-mythos-5-1"
    assert prepare_model(chat, "prov:p1:gpt-6-luna") == "prov:p1:gpt-6-luna"
    assert prepare_model(chat, "gpt-6-luna", provider_id="p1") == "prov:p1:gpt-6-luna"
    # A provider model passes only when an enabled provider lists it.
    for model, extra in (("prov:p2:gpt-6-luna", {}), ("gpt-made-up", {"provider_id": "p1"})):
        with pytest.raises(ValueError) as refused:
            prepare_model(chat, model, **extra)
        assert "is not listed" in str(refused.value) and ALIASES in str(refused.value)


def test_a_model_the_owner_disabled_for_pickers_is_refused(
    owner: dict[str, Any], chat: dict[str, Any], offered: set[str],
) -> None:
    assert prepare_model(chat, "claude-opus-4-6") == "claude-opus-4-6"
    offered.add("claude-opus-4-6")
    with pytest.raises(ValueError, match="'claude-opus-4-6' is not a model this install offers"):
        prepare_model(chat, "claude-opus-4-6")
    # A disabled alias is not suggested either.
    offered.add("fable")
    with pytest.raises(ValueError) as refused:
        prepare_model(chat, "claude-made-up")
    assert "an alias (haiku, sonnet or opus)" in str(refused.value)


async def test_an_unknown_id_never_reaches_the_owners_card(
    owner: dict[str, Any], chat: dict[str, Any], offered: set[str], allow: AsyncMock,
) -> None:
    """Create, change (replace) and a brief defaulted to the drafting model:
    the refusal comes back to the model and no card shows the raw id."""
    bad = duty_data()
    bad["duty"] = dict(bad["duty"], model="claude-sonnet-4-5")
    [create] = [t for t in watches.tools(chat["id"]) if t.name == "CreateWatch"]
    result = await create.handler(bad)
    assert result["is_error"] and ALIASES in result["content"][0]["text"]
    allow.assert_not_awaited()
    # The same call with an alias goes through to the card.
    watch = await make_duty(chat)
    assert allow.await_count == 1
    with pytest.raises(ValueError, match="'claude-sonnet-4-5' is not a model this install"):
        await watches.create_from_conversation(chat["id"], dict(bad, replace_watch_id=watch["id"]))
    assert allow.await_count == 1 and store.get(watch["id"])["status"] == "active"
    # A drafting model saved by an earlier build is not offered now.
    with get_db() as conn:
        conn.cursor().execute("UPDATE owner_agents SET draft_model='claude-sonnet-4-5' WHERE id=%s",
                              (agent_id(),))
    brief = duty_data(source={"kind": "schedule"})
    brief["duty"] = {"kind": "brief", "instruction": "Write my brief", "capabilities": [],
                     "per_run_cap_usd": 0.25}
    with pytest.raises(ValueError, match="duty.model: 'claude-sonnet-4-5' is not a model"):
        await watches.create_from_conversation(chat["id"], brief)
    # No card was asked for after the first: _model_label never saw the raw id.
    assert allow.await_count == 1


def test_the_tool_text_names_the_aliases_first() -> None:
    from app.core.agent_settings import offered_hint

    [create] = [t for t in watches.tools("any-session") if t.name == "CreateWatch"]
    assert "model (haiku, sonnet, opus, fable or 'prov:<providerId>:<modelId>')" in (
        create.description
    )
    assert offered_hint().startswith(f"Use an alias ({ALIASES})")


# ---------------------------------------------------------------------------
# A saved duty whose model is no longer offered
# ---------------------------------------------------------------------------


def _session_exists(ev: dict[str, Any]) -> bool:
    return database.get_session(work_session_id(ev["id"])) is not None


async def test_a_saved_duty_with_a_model_no_longer_offered_runs_nothing_and_posts_once(
    owner: dict[str, Any], chat: dict[str, Any], offered: set[str], allow: AsyncMock,
) -> None:
    watch = await make_duty(chat, duty=dict(duty_data()["duty"], model="claude-opus-4-6"))
    assert agent_duties.get(watch["id"])["model"] == "claude-opus-4-6"
    offered.add("claude-opus-4-6")  # The owner turned it off for pickers since.
    first = pending_event(watch)
    for _ in range(3):  # Several ticks of the real watch manager pass.
        await manager.WatchManager().run_once()
    second, third = pending_event(watch), pending_event(watch)  # Two more scheduled fires.
    await manager.WatchManager().run_once()
    await manager.WatchManager().run_once()
    for ev in (first, second, third):
        row = event(ev["id"])
        assert row["status"] == "cancelled" and row["reserved_usd"] in (None, 0)
        assert not _session_exists(ev)
        assert turns.get_turn_by_command(work_session_id(ev["id"]), ev["id"]) is None
    assert store.agent_spent(agent_id(), store.now().replace(year=2000)) == 0
    [post] = posts(agent_id())
    assert post["text"] == (
        "I can't run \"my usage this week\": its model \"claude-opus-4-6\" is not available on"
        " this install, so its runs are skipped. To fix it, tell me which model to use and"
        " I'll change the duty."
    )
    assert post["watch_id"] == watch["id"]
    # Not counted as a failure: the duty stays active, and runs again once fixed.
    current = store.get(watch["id"])
    assert (current["status"], current["failures"]) == ("active", 0)
    offered.discard("claude-opus-4-6")
    ev = await fire(store.get(watch["id"]), pending_event(watch))
    assert ev["status"] == "running" and _session_exists(ev)
    assert len(posts(agent_id())) == 1


async def test_a_row_an_earlier_build_wrote_is_checked_and_changing_the_model_fixes_it(
    owner: dict[str, Any], chat: dict[str, Any], offered: set[str], allow: AsyncMock,
) -> None:
    """The owner's case: ``claude-sonnet-4-5`` stored without any check. The
    agent changes the duty (replace) to an alias and the next fire runs."""
    watch = await make_duty(chat)
    with get_db() as conn:
        conn.cursor().execute("UPDATE agent_duties SET model='claude-sonnet-4-5' WHERE watch_id=%s",
                              (watch["id"],))
    ev = pending_event(watch)
    assert not await duty_runs.admit(store.get(watch["id"]), event(ev["id"]))
    assert event(ev["id"])["status"] == "cancelled" and not _session_exists(ev)
    assert not await duty_runs.admit(store.get(watch["id"]), pending_event(watch))
    [post] = posts(agent_id())
    assert '"claude-sonnet-4-5" is not available' in post["text"]
    replaced = await watches.create_from_conversation(
        chat["id"], dict(duty_data(), replace_watch_id=watch["id"]),
    )
    new = store.get(replaced["watch"]["id"])
    ran = await fire(new, pending_event(new))
    assert ran["status"] == "running"
    assert database.get_session(work_session_id(ran["id"]))["model"] == "haiku"


async def test_an_event_admitted_before_its_model_went_away_is_freed_unrun(
    owner: dict[str, Any], chat: dict[str, Any], offered: set[str], allow: AsyncMock,
) -> None:
    watch = await make_duty(chat, duty=dict(duty_data()["duty"], model="claude-opus-4-6"))
    ev = pending_event(watch)
    assert await duty_runs.admit(watch, event(ev["id"]))
    offered.add("claude-opus-4-6")
    await manager.WatchManager()._deliver(store.get(watch["id"]), event(ev["id"]))
    assert event(ev["id"])["status"] == "cancelled" and not _session_exists(ev)
    assert len(posts(agent_id())) == 1


# ---------------------------------------------------------------------------
# A run the provider refused: its model does not exist
# ---------------------------------------------------------------------------

NOT_FOUND = (
    "provider returned HTTP 404: There's an issue with the selected model (claude-opus-4-6). It"
    " may not exist or you may not have access to it. Run --model to pick a different model."
)


@pytest.mark.parametrize("ending", ["result", "error"])
async def test_a_provider_model_not_found_is_said_in_plain_words(
    owner: dict[str, Any], chat: dict[str, Any], offered: set[str], allow: AsyncMock,
    ending: str,
) -> None:
    """``result``: a delegated CLI's failed result frame (the row keeps only a
    safe summary; the words are on ``turn.completed``). ``error``: an error
    terminal, whose message is the row's error."""
    watch = await make_duty(chat, duty=dict(duty_data()["duty"], model="claude-opus-4-6"))
    ev = await fire(watch, pending_event(watch))
    sid = work_session_id(ev["id"])
    turn = run_turn(ev)
    book(sid, turn, 0.0)
    if ending == "result":
        append_events(sid, [{"type": "turn.completed", "turn_id": turn["id"], "payload": {
            "is_error": True, "errors": [NOT_FOUND], "api_error_status": 404}}])
        end(turn, error="Provider returned status 404")
    else:
        append_events(sid, [{"type": "turn.aborted", "turn_id": turn["id"],
                             "payload": {"reason": "error", "message": NOT_FOUND}}])
        end(turn, "aborted", stop_reason="error", error=NOT_FOUND)
    await settle_pass(watch, ev)
    [post] = posts(agent_id())
    assert post["text"] == (
        "I couldn't finish \"my usage this week\": the provider could not find its model"
        " \"claude-opus-4-6\" (it may not exist, or this account cannot use it). To fix it,"
        " tell me which model to use and I'll change the duty."
    )
    current = store.get(watch["id"])
    assert current["failures"] == 1 and "could not find its model" in current["reason"]


async def test_other_provider_failures_keep_their_wording(
    owner: dict[str, Any], chat: dict[str, Any], allow: AsyncMock,
) -> None:
    watch = await make_duty(chat)
    ev = await fire(watch, pending_event(watch))
    sid = work_session_id(ev["id"])
    turn = run_turn(ev)
    book(sid, turn, 0.0)
    append_events(sid, [{"type": "turn.completed", "turn_id": turn["id"], "payload": {
        "is_error": True, "errors": ["provider returned HTTP 529: Overloaded"],
        "api_error_status": 529}}])
    end(turn, error="Provider returned status 529")
    await settle_pass(watch, ev)
    [post] = posts(agent_id())
    assert post["text"] == "I couldn't finish \"my usage this week\": the model run failed."

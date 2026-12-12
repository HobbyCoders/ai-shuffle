"""A duty's model: one rule with the agent settings, checked again before each run.

A duty is created or changed by talking in the agent's conversation
(``watches.create_from_conversation``): its model must pass the agent
settings' rule (``agent_settings.clean_model``), and a refusal names what is
offered so the model can correct its call in the same turn. A saved duty whose
model is no longer offered (a row an earlier build wrote, a model since
disabled for pickers) is fired by the real watch manager pass and runs
nothing; the agent's conversation is told once. Only a known absence skips: a
model list that cannot be read right now lets the run go. A run whose
provider says its model does not exist reports that cause in plain words.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pytest import MonkeyPatch

from app.core import (
    agent_settings,
    claude_api_models,
    claude_auth_mode,
    claude_cli_models,
    claude_cli_status,
    duty_runs,
    watches,
)
from app.core import claude_api_provider as cap
from app.core import watch_manager as manager
from app.core.session_modes import work_session_id
from app.db import agent_duties, database, turns
from app.db import watches as store
from app.db.base import get_db
from app.db.session_events import append_events
from tests.core.test_agent_settings import SIGNED_IN
from tests.core.test_agent_settings import listed as listed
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
def offered(listed: set[str], monkeypatch: MonkeyPatch) -> set[str]:
    """What this install offers: the aliases, two versions a subscription CLI
    lists, minus any the owner disabled for pickers (the returned set), and
    one provider model (``prov:p1:gpt-6-luna``)."""
    from app.core import provider_agent

    disabled = listed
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


def test_only_the_exact_target_of_an_enabled_alias_passes(
    owner: dict[str, Any], chat: dict[str, Any], offered: set[str],
) -> None:
    model = "claude-opus-5-5"
    assert prepare_model(chat, model) == model
    for other in (model + "[1m]", model + "-20260101", "claude-opus-5"):
        with pytest.raises(ValueError, match="not a model this install offers"):
            prepare_model(chat, other)
    for disabled in ("opus", model):
        offered.add(disabled)
        with pytest.raises(ValueError, match="not a model this install offers"):
            prepare_model(chat, model)
        offered.remove(disabled)


def test_cloud_uses_its_own_alias_target_not_subscription_or_api_ids(
    owner: dict[str, Any], chat: dict[str, Any], offered: set[str], monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(claude_auth_mode, "current_mode", lambda: claude_auth_mode.MODE_CLOUD)
    assert prepare_model(chat, "claude-haiku-4-5") == "claude-haiku-4-5"
    for other in ("claude-haiku-5-5", "claude-opus-5-5"):
        with pytest.raises(ValueError, match="not a model this install offers"):
            prepare_model(chat, other)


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


async def test_a_saved_duty_runs_on_the_current_target_of_an_offered_alias(
    owner: dict[str, Any], chat: dict[str, Any], offered: set[str], allow: AsyncMock,
) -> None:
    watch = await make_duty(chat)
    _set_model(watch, "claude-opus-5-5")
    admitted, row = await _admits(watch)
    assert admitted and row["status"] == "admitted"
    offered.add("opus")
    assert (await _admits(watch))[1]["status"] == "cancelled"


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


def test_an_empty_saved_model_is_a_problem() -> None:
    problem = agent_settings.model_problem("")
    assert problem is not None and ALIASES in problem


# ---------------------------------------------------------------------------
# A model the install cannot check right now runs: only a known absence skips
# ---------------------------------------------------------------------------


def _set_model(watch: dict[str, Any], model: str) -> None:
    with get_db() as conn:
        conn.cursor().execute("UPDATE agent_duties SET model=%s WHERE watch_id=%s",
                              (model, watch["id"]))


async def _admits(watch: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    """Fire ``watch`` once through the admission gate: (admitted, event row)."""
    ev = pending_event(watch)
    admitted = await duty_runs.admit(store.get(watch["id"]), event(ev["id"]))
    row = event(ev["id"])
    if admitted:  # Free the reservation, so the next fire is judged alone.
        store.release_admission(ev["id"], "cancelled")
    return admitted, row


def _join_probe() -> None:
    """Wait for the background sign-in read to end (it must, before teardown)."""
    probe = agent_settings._probe
    if probe is not None:
        probe.join(5)
        assert not probe.is_alive()


async def test_a_dropped_sign_in_is_read_in_the_background_while_the_run_goes_ahead(
    owner: dict[str, Any], chat: dict[str, Any], listed: set[str], allow: AsyncMock,
    monkeypatch: MonkeyPatch,
) -> None:
    """A 401 or a saved-login switch drops the sign-in (``invalidate``), which
    hides the list: the fire runs at once and the sign-in is read in the
    background, after which the list judges again: the owner's
    ``claude-sonnet-4-5``, which it does not hold, skips and posts."""
    watch = await make_duty(chat, duty=dict(duty_data()["duty"], model="claude-mythos-5-1"))
    _set_model(watch, "claude-sonnet-4-5")  # As an earlier build wrote it.
    probes: list[int] = []
    monkeypatch.setattr(claude_cli_status, "probe",
                        lambda resolver=None: probes.append(1) or SIGNED_IN)
    claude_cli_status.invalidate()
    assert claude_cli_models.catalog() is None
    admitted, row = await _admits(watch)
    assert admitted and row["reserved_usd"] > 0 and posts(agent_id()) == []
    _join_probe()
    assert probes == [1] and claude_cli_models.catalog() is not None
    admitted, row = await _admits(watch)
    assert not admitted and row["status"] == "cancelled"
    [post] = posts(agent_id())
    assert '"claude-sonnet-4-5" is not available' in post["text"]
    _set_model(watch, "claude-mythos-5-1")
    assert (await _admits(watch))[0] and probes == [1]


async def test_a_slow_sign_in_read_never_holds_the_watch_pass(
    owner: dict[str, Any], chat: dict[str, Any], listed: set[str], allow: AsyncMock,
    monkeypatch: MonkeyPatch,
) -> None:
    """Two duties due together while ``claude auth status`` hangs: the real
    watch pass admits and starts both (admit and deliver each check the
    model) without waiting on it, one read is started in all, a second pass
    starts no other, and no notice is spent."""
    first = await make_duty(chat, duty=dict(duty_data()["duty"], model="claude-mythos-5-1"))
    second = await make_duty(chat, description="my open pull requests",
                             duty=dict(duty_data()["duty"], model="claude-opus-4-6"))
    gate, probes = threading.Event(), []

    def slow(resolver: Any = None) -> Any:
        probes.append(1)
        gate.wait(10)
        return SIGNED_IN

    monkeypatch.setattr(claude_cli_status, "probe", slow)
    claude_cli_status.invalidate()
    try:
        for _ in range(2):
            events = [pending_event(first), pending_event(second)]
            started = time.monotonic()
            await manager.WatchManager().run_once()
            assert time.monotonic() - started < 3  # The read alone would hold it 10 s.
            assert [event(ev["id"])["status"] for ev in events] == ["running", "running"]
            for ev in events:
                store.release_admission(ev["id"], "cancelled")
        assert probes == [1] and posts(agent_id()) == []
    finally:
        gate.set()
        _join_probe()
    assert claude_cli_models.catalog() is not None


async def test_an_id_the_owner_turned_off_is_refused_while_the_list_is_unknown(
    owner: dict[str, Any], chat: dict[str, Any], listed: set[str], allow: AsyncMock,
    monkeypatch: MonkeyPatch,
) -> None:
    """No list captured yet (a fresh install starting up): a version still
    runs, but one the owner turned off for pickers is known not to be offered."""
    watch = await make_duty(chat, duty=dict(duty_data()["duty"], model="claude-opus-4-6"))
    monkeypatch.setattr(claude_cli_models, "_snapshot", None)
    assert claude_cli_models.catalog() is None
    assert (await _admits(watch))[0] and posts(agent_id()) == []
    listed.add("claude-opus-4-6")
    admitted, row = await _admits(watch)
    assert not admitted and row["status"] == "cancelled" and row["reserved_usd"] in (None, 0)
    [post] = posts(agent_id())
    assert '"claude-opus-4-6" is not available' in post["text"]


async def test_a_claude_api_model_runs_while_the_keys_list_cannot_be_read(
    owner: dict[str, Any], chat: dict[str, Any], listed: set[str], allow: AsyncMock,
    monkeypatch: MonkeyPatch,
) -> None:
    """The key's own catalog was never read and reading it fails: the row's
    built-in list cannot say the model is gone, so the run goes ahead. Once
    the key's catalog is read and does not list it, the fire skips and posts."""
    monkeypatch.setattr(claude_auth_mode, "key_pin", lambda: None)
    monkeypatch.setattr(claude_auth_mode, "stored_api_key", lambda: "sk-ant-test-key")
    monkeypatch.setattr(cap, "_refresh_tried", {})
    reads: list[str] = []

    async def list_models(key: str, *, client: Any = None) -> list[dict[str, str]]:
        reads.append(key)
        raise claude_api_models.CatalogError("Could not read the model list from Anthropic.")

    monkeypatch.setattr(claude_api_models, "list_models", list_models)
    watch = await make_duty(chat)
    _set_model(watch, "prov:claude-api:claude-new-only")
    for _ in range(2):  # The failed read is not retried within its cooldown.
        admitted, row = await _admits(watch)
        assert admitted and row["reserved_usd"] > 0
    assert reads == ["sk-ant-test-key"] and posts(agent_id()) == []
    cap.remember_models("sk-ant-test-key", [{"id": "claude-other", "label": "Other"}])
    admitted, row = await _admits(watch)
    assert not admitted and row["status"] == "cancelled"
    [post] = posts(agent_id())
    assert '"prov:claude-api:claude-new-only" is not available' in post["text"]


def test_a_prefixed_model_under_another_provider_is_a_mismatch(
    monkeypatch: MonkeyPatch,
) -> None:
    """``prov:claude-api:<id>`` sent with another ``provider_id`` (and the
    other way round) is the provider mismatch, even while the key's list is
    unread: not "cannot be checked"."""
    monkeypatch.setattr(cap, "models_unread", lambda: True)
    for model, provider in (("prov:claude-api:claude-new-only", "p1"),
                            ("prov:p1:gpt-6-luna", "claude-api")):
        with pytest.raises(ValueError) as refused:
            agent_settings.clean_model("duty.model", model, provider)
        assert not isinstance(refused.value, agent_settings.ModelUnchecked)
        assert "belongs to provider" in str(refused.value)
    with pytest.raises(agent_settings.ModelUnchecked):
        agent_settings.clean_model("duty.model", "claude-new-only", "claude-api")


def test_creating_while_the_list_is_unknown_says_so(
    owner: dict[str, Any], chat: dict[str, Any], listed: set[str], monkeypatch: MonkeyPatch,
) -> None:
    """Creation stays strict, but its refusal does not claim the model is not
    offered: it says the list is not loaded, and names the aliases, which
    always pass."""
    monkeypatch.setattr(claude_cli_models, "_snapshot", None)
    with pytest.raises(agent_settings.ModelUnchecked) as refused:
        prepare_model(chat, "claude-mythos-5-1")
    message = str(refused.value)
    assert message.startswith("duty.model: 'claude-mythos-5-1' cannot be checked right now: the"
                              " Claude model list is not loaded.")
    assert ALIASES in message and "not a model this install offers" not in message
    assert prepare_model(chat, "opus") == "opus"
    # Neither the API id nor the delegated fallback stands in for a missing CLI list.
    for model in ("claude-opus-5-5", "claude-opus-5"):
        with pytest.raises(agent_settings.ModelUnchecked):
            prepare_model(chat, model)


def test_a_list_loaded_midway_through_a_check_never_reads_as_not_offered(
    listed: set[str], monkeypatch: MonkeyPatch,
) -> None:
    """The background read loads the list between the check's "is it offered"
    and "is the list loaded" reads: the check keeps one view, so a listed
    version is "cannot be checked" (and runs), never "not offered"."""
    loaded = claude_cli_models._snapshot
    monkeypatch.setattr(claude_cli_models, "_snapshot", None)
    offered_natively = agent_settings.offered_natively

    def then_load(selection: str) -> bool:
        answer = offered_natively(selection)
        claude_cli_models._snapshot = loaded  # The read lands now (restored by monkeypatch).
        return answer

    monkeypatch.setattr(agent_settings, "offered_natively", then_load)
    with pytest.raises(agent_settings.ModelUnchecked):
        agent_settings.clean_model("duty.model", "claude-mythos-5-1", None)
    assert agent_settings.model_problem("claude-mythos-5-1") is None  # The list is loaded now.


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


@pytest.mark.parametrize("messages", [
    (NOT_FOUND,),
    ('{"type":"error","error":{"type":"not_found_error","message":"model: claude-sonnet-4-5"}}',),
    ("The model `gpt-9` does not exist or you do not have access to it.",),
    ("Error code: 404 - {'error': {'code': 'model_not_found'}}",),
    ("Provider returned status 404", "model 'claude-made-up' not found"),
    (("models/gemini-2.5-pro is not found for API version v1beta, or is not supported for"
      " generateContent."),),
])
def test_a_missing_model_is_recognised(messages: tuple[str, ...]) -> None:
    assert duty_runs.says_model_missing(*messages)


@pytest.mark.parametrize("messages", [
    ("The selected model does not support images.",),
    ("Rate limit exceeded for the selected model.",),
    ("Provider returned status 404", "Rate limit exceeded for the model, try again later."),
    # Joined on one line these would read "model claude-opus-4-6 Not found".
    ("Tool error in model claude-opus-4-6", "Not found: notes.txt"),
    ("The model's tool call failed: file not found",),
    ("provider returned HTTP 529: Overloaded",),
    ("Resource has been exhausted (e.g. check quota) for models/gemini-2.5-pro.",),
    ("Permission denied on models/gemini-2.5-pro: the API key is not found in this project.",),
])
def test_other_failures_naming_a_model_are_not_a_missing_model(messages: tuple[str, ...]) -> None:
    assert not duty_runs.says_model_missing(*messages)


async def test_a_404_with_an_unrelated_model_message_keeps_the_plain_wording(
    owner: dict[str, Any], chat: dict[str, Any], allow: AsyncMock,
) -> None:
    watch = await make_duty(chat)
    ev = await fire(watch, pending_event(watch))
    sid = work_session_id(ev["id"])
    turn = run_turn(ev)
    book(sid, turn, 0.0)
    append_events(sid, [{"type": "turn.completed", "turn_id": turn["id"], "payload": {
        "is_error": True, "errors": ["Rate limit exceeded for the selected model."],
        "api_error_status": 404}}])
    end(turn, error="Provider returned status 404")
    await settle_pass(watch, ev)
    [post] = posts(agent_id())
    assert post["text"] == "I couldn't finish \"my usage this week\": the model run failed."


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

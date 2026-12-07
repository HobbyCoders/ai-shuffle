"""A model the user asked for, on one Task, Swarm task or StartSession (#1830).

Any model this install can run is eligible. One other than what would run
anyway (the agent's pin, else the subagent default; for a new chat the
caller's model) is used only when the user named it in their own messages,
or the owner approved it at a prompt. It may move the work to another
provider, for that one start.
"""
import json
from typing import Any, Dict, Optional

import pytest
from fluid.tools.registry import ToolCtx

from app.core import model_override as mo, subagent_default, task_dispatch as td
from app.core import session_orchestration as orch
from app.core.agent_types import PermissionResultAllow, PermissionResultDeny
from app.core.provider_agent import WorkerOutcome
from app.db import sessions, turns
from app.db.base import get_db


# ---------------------------------------------------------------------------
# Matching a name in the user's text
# ---------------------------------------------------------------------------

CATALOG = {
    "opus": ("opus", "Opus", "claude opus", "claude-opus-5"),
    "sonnet": ("sonnet", "Sonnet", "claude sonnet", "claude-sonnet-5"),
    "prov:lane:gpt-6-astra": ("gpt-6-astra", "GPT-6 Astra"),
    "prov:lane:gpt-5.6-sol": ("gpt-5.6-sol", "GPT-5.6 Sol"),
    "prov:other:gpt-6-sol": ("gpt-6-sol",),
    "prov:lane:gpt-5.4-mini": ("gpt-5.4-mini", "GPT-5.4 Mini"),
    "prov:router:anthropic/claude-opus-4.6": ("anthropic/claude-opus-4.6", "claude-opus-4.6"),
}


@pytest.mark.parametrize("text", [
    "spin up a general agent on GPT-6 Astra",
    "use gpt 6 astra for this",
    "run it on gpt-6-astra",
    "try gpt6 astra",
    "Astra, please",
    "prov:lane:gpt-6-astra",
])
def test_spellings_of_a_model_count_as_named(text):
    assert mo.named_by_user("prov:lane:gpt-6-astra", [text], CATALOG)


@pytest.mark.parametrize("model, text", [
    ("prov:lane:gpt-6-astra", "an astral body"),            # not the whole word
    ("prov:lane:gpt-5.6-sol", "use sol"),                   # "sol" is ambiguous
    ("prov:lane:gpt-5.4-mini", "a mini change to the docs"),  # generic word
    ("prov:router:anthropic/claude-opus-4.6", "use opus"),  # "opus" is the Claude alias
    ("opus", "a magnum work"),
])
def test_ambiguous_generic_or_partial_words_do_not(model, text):
    assert not mo.named_by_user(model, [text], CATALOG)


@pytest.mark.parametrize("family", ["opus", "sonnet", "haiku", "fable"])
@pytest.mark.parametrize("spelling, before, after", [
    ("{family} 4.7", [], ["4", "7"]),
    ("{family}-4-7", [], ["4", "7"]),
    ("claude-{family}-4-7", ["claude"], ["4", "7"]),
    ("{family}[1m]", [], ["1m"]),
    ("{family} v4.7", [], ["v4", "7"]),
])
def test_version_qualified_family_words_do_not_name_the_current_alias(family, spelling, before, after):
    text = spelling.format(family=family)
    assert mo._tokens(text) == [*before, family, *after]
    assert not mo.named_by_user(family, [f"Use {text} for the review"], CATALOG)
    assert not mo.memory_names(family, f"Route reviews to {text}", CATALOG)
    assert mo.named_by_user(family, [f"Use {text}; use {family} for this instead"], CATALOG)
    assert mo.named_by_user(family, [text, f"use {family} instead"], CATALOG)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _turn(session_id, source, prompt, *, steered=False, payload=None, profile="caller", command_id=None):
    turn = turns.enqueue_turn(session_id, source, prompt=prompt, profile_id=profile, payload=payload,
                              command_id=command_id)
    with get_db() as conn:
        conn.cursor().execute(
            "UPDATE turns SET state='completed', stop_reason=%s WHERE id=%s",
            ("steered" if steered else None, turn["id"]))
    return turn


@pytest.fixture
def world(mock_db, monkeypatch, tmp_path):
    from app.db import database as db
    from app.core import project_resolver

    db.create_model_provider("lane", "Lane", "openai", "https://example.invalid/v1",
                             models=[{"id": "astra", "label": "GPT-6 Astra"}, {"id": "sol"}])
    db.create_model_provider("grok", "Grok", "xai", "https://example.invalid/v1",
                             models=[{"id": "grok-4.5", "label": "Grok 4.5"}])
    db.create_profile("caller", "Caller", None, {"model": "opus"})
    db.create_profile("pinned", "Pinned", None, {"provider_models": {"__native__": "opus"}})
    db.create_project("task-project", "Task project", None, str(tmp_path))
    db.create_session(session_id="parent", profile_id="caller", title="Parent", project_id="task-project")
    monkeypatch.setattr(td, "_credential_gap", lambda provider: None)
    monkeypatch.setattr(mo, "_APPROVED", set())
    monkeypatch.setattr(project_resolver, "resolve_existing_cwd", lambda row: str(tmp_path))
    subagent_default.write("sonnet")
    seen, prompts = [], []

    async def worker(**kwargs):
        seen.append(kwargs)
        return WorkerOutcome(ok=True, session_id="worker", report="done")

    monkeypatch.setattr("app.core.provider_agent.dispatch_worker", worker)
    answer = {"result": PermissionResultDeny(message="User denied permission")}

    async def request_permission(**kwargs):
        prompts.append(kwargs)
        return answer["result"]

    from app.core.permission_handler import permission_handler
    monkeypatch.setattr(permission_handler, "request_permission", request_permission)
    return db, seen, prompts, answer


async def _task(args, **kwargs):
    return await td.dispatch_task_tool(
        {"prompt": "go", "mode": "sync", **args}, caller_session_id="parent",
        caller_provider_id=None, **kwargs)


@pytest.mark.parametrize("wording", ["gpt 6 astra", "GPT-6-ASTRA", "gPt6AsTrA"])
async def test_spoken_model_task_dispatch(world, wording):
    _, seen, prompts, _ = world
    _turn("parent", "user", f"use {wording} for the worker")
    result = await _task({"agent": "pinned", "model": wording})
    assert result["ok"], result
    assert result["model"] == "astra" and result["provider"]["id"] == "lane"
    assert result["model_override"]["source"] == mo.NAMED
    assert len(seen) == 1 and seen[0]["model_id"] == "astra" and prompts == []


def test_spoken_model_id_resolves_to_registry_spelling(world):
    world[0].create_model_provider("chatgpt", "ChatGPT", "openai", "https://example.invalid/v1",
                                   models=[{"id": "gpt-6.1-sol", "display_name": "Bright Sol"}])
    for wording in ("GPT 6.1 SOL", "gpt6.1sol", "BRIGHT-SOL"):
        assert mo.resolve(wording, "lane") == mo.Choice("prov:chatgpt:gpt-6.1-sol", "chatgpt", "gpt-6.1-sol")


@pytest.mark.parametrize("wording", ["claude-opus-4-7", "claude-sonnet-4-6", "opus[1m]",
                                     "claude-opus-5[1m]", "Claude Opus"])
@pytest.mark.parametrize("remote", [False, True])
def test_explicit_native_legacy_ids_are_refused_not_migrated(world, wording, remote):
    with pytest.raises(ValueError, match="family name") as refused:
        mo.resolve(wording, runs_here=not remote)
    assert "Choose one of:" in str(refused.value)


@pytest.mark.parametrize("legacy, expected", [("claude-opus-4-7", "opus"),
    ("claude-sonnet-4-6", "sonnet"), ("opus[1m]", "opus"), ("claude-opus-5[1m]", "opus")])
async def test_stored_legacy_settings_and_profile_pins_still_start_without_an_override(world, legacy, expected):
    db, seen, prompts, _ = world
    # Seed the historical stored value, not write(), which already normalizes.
    db.set_system_setting(subagent_default.SETTING_KEY, json.dumps({"model": legacy}))
    assert subagent_default.effective().model == expected
    from app.core.agent_provider_models import leg_model_id
    assert leg_model_id(None, legacy) == (legacy if legacy.startswith("claude-") else expected)
    for key, config in (("top", {"model": legacy}),
                        ("map", {"provider_models": {"__native__": legacy}})):
        pid = "legacy-" + key
        db.create_profile(pid, pid, None, config)
        result = await _task({"agent": pid})
        assert result["ok"], result
        # Saved profile values retain the existing storage path; explicit
        # resolve() is never called. The execution leg migrates them separately.
        stored = seen[-1]["model_id"]
        assert stored == legacy
        # On a subscription a full id runs as itself; a short form folds.
        assert leg_model_id(None, stored) == (legacy if legacy.startswith("claude-") else expected)
        from app.core.model_registry import resolve_api_model_id
        # A stored full id keeps its pre-5.5 version; a short form runs today's.
        from app.core.model_registry import API_MODEL_IDS, FROZEN_MODEL_IDS
        targets = FROZEN_MODEL_IDS if legacy.startswith("claude-") else API_MODEL_IDS
        assert resolve_api_model_id(stored) == targets[expected]
    assert prompts == []


@pytest.mark.parametrize("wording", ["claude-opus-4-7", "Claude Opus 4.7"])
def test_native_shaped_provider_names_keep_the_credential_refusal(world, monkeypatch, wording):
    world[0].create_model_provider("relay", "Relay", "openai", "https://example.invalid/v1",
        models=[{"id": "claude-opus-4-7", "label": "Claude Opus 4.7"}])
    monkeypatch.setattr(td, "_credential_gap", lambda provider:
                        "Relay has no working credential." if provider == "relay" else None)
    with pytest.raises(ValueError, match="Relay has no working credential") as refused:
        mo.resolve(wording)
    assert "For native Claude" not in str(refused.value)


def test_spoken_resolution_never_uses_a_partial_or_fuzzy_name(world):
    for wording in ("gpt 6 astr", "use gpt 6 astra", "some Astra model"):
        with pytest.raises(ValueError, match="No matching model id or display name"):
            mo.resolve(wording)


@pytest.mark.parametrize("explicit", [False, True])
async def test_spoken_model_ambiguity_refuses_before_dispatch(world, explicit):
    db, seen, prompts, _ = world
    if explicit:
        db.update_model_provider("lane", models_json=[{"id": "a", "label": "Shared Model"},
                                                {"id": "b", "name": "Shared-Model"}])
        wording = "prov:lane:SHARED MODEL"
    else:
        db.create_model_provider("other", "Other", "custom", "https://example.invalid/v1",
                                 models=[{"id": "astra", "label": "GPT 6 Astra"}])
        wording = "gpt 6 astra"
    _turn("parent", "user", f"use {wording}")
    result = await _task({"agent": "pinned", "model": wording})
    assert not result["ok"] and "ambiguous" in result["error"].lower(), result
    assert "prov:lane:" in result["error"] and "Nothing was dispatched" in result["error"]
    assert prompts == [] and seen == []


def test_spoken_composite_stays_on_explicit_provider(world):
    world[0].create_model_provider("other", "Other", "custom", "https://example.invalid/v1",
                                   models=[{"id": "astra", "label": "GPT 6 Astra"}])
    assert mo.resolve("prov:lane:GPT 6 ASTRA").model == "prov:lane:astra"
    assert mo.resolve("prov:other:astra").model == "prov:other:astra"
    with pytest.raises(ValueError, match="cannot run on this worker"):
        mo.resolve("prov:missing:GPT 6 ASTRA")


@pytest.mark.parametrize("unavailable", ["unknown", "disabled", "credentials"])
async def test_spoken_model_unavailable_lists_real_choices_without_child(world, monkeypatch, unavailable):
    db, seen, prompts, _ = world
    wording = "invented model" if unavailable == "unknown" else "GPT 6 ASTRA"
    if unavailable == "disabled":
        db.update_model_provider("lane", enabled=False)
    elif unavailable == "credentials":
        monkeypatch.setattr(td, "_credential_gap", lambda pid: "No credential for Lane" if pid == "lane" else None)
    _turn("parent", "user", f"use {wording}")
    result = await _task({"agent": "pinned", "model": wording})
    assert not result["ok"] and "Choose one of:" in result["error"], result
    assert "prov:grok:grok-4.5" in result["error"]
    assert "Nothing was dispatched" in result["error"] and not seen and not prompts


@pytest.mark.parametrize("allow", [False, True])
async def test_spoken_model_still_requires_owner_naming_or_approval(world, allow):
    _, seen, prompts, answer = world
    _turn("parent", "user", "review the branch")
    _turn("parent", "agent_message", "use GPT 6 ASTRA")
    if allow:
        answer["result"] = PermissionResultAllow(updated_input={})
    result = await _task({"agent": "pinned", "model": "GPT 6 ASTRA"})
    assert result["ok"] is allow, result
    assert len(prompts) == 1 and prompts[0]["tool_name"] == mo.PROMPT_TOOL
    assert prompts[0]["skip_saved_rules"] is True and len(seen) == int(allow)


# ---------------------------------------------------------------------------
# What counts as the user's own words
# ---------------------------------------------------------------------------

def test_user_texts_are_every_message_the_user_typed_in_the_chat(world):
    _turn("parent", "worktree", "earlier: use sol")
    _turn("parent", "agent_message", "peer says: use astra")
    _turn("parent", "user", "now continue")
    _turn("parent", "queue", "and use grok", steered=True)
    _turn("parent", "auto_continue", "continue")
    _turn("parent", "connector", "a channel member: use haiku")
    turns.enqueue_turn("parent", "user", prompt="not sent yet: use sonnet", profile_id="caller")
    assert mo.user_texts("parent") == ["earlier: use sol", "now continue", "and use grok"]


async def test_a_model_named_earlier_in_the_chat_still_counts(unpinned):
    """The owner's standing instruction outlives their next message."""
    _, seen, prompts, _ = unpinned
    _turn("parent", "worktree", OWNER_SENTENCE)
    _turn("parent", "user", "Also make sure UI changes reflect on mobile and desktop")
    result = await _task({"agent": "designer", "model": "opus"})
    assert result["ok"] and result["model_override"]["source"] == mo.NAMED
    assert prompts == [] and len(seen) == 1


@pytest.mark.parametrize("prime_receipt", [False, True])
async def test_named_model_survives_a_real_background_wake_in_away_mode(world, monkeypatch, prime_receipt):
    from app.core import turn_scheduler
    from app.core.task_registry import task_registry
    from app.core.permission_handler import PermissionHandler, permission_handler

    db, seen, prompts, _ = world
    db.create_model_provider("chatgpt", "ChatGPT", "openai", "https://example.invalid/v1",
                             models=[{"id": "gpt-6.1-sol", "label": "GPT-6.1 Sol"}])
    monkeypatch.setattr(permission_handler, "request_permission",
                        PermissionHandler.request_permission.__get__(permission_handler))
    monkeypatch.setattr(turn_scheduler, "_kick_after_batch_window", lambda sid: None)
    with get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET away_mode=TRUE WHERE id='parent'")
    owner = turns.enqueue_turn("parent", "user", prompt="run all subagents with gpt 6.1 sol",
                               profile_id="caller")
    turns.start_turn(owner["id"], None, "runner")
    args = {"agent": "pinned", "model": "prov:chatgpt:gpt-6.1-sol"}
    starts = 3 if prime_receipt else 0
    for _ in range(starts):
        result = await _task(args)
        assert result["ok"] and result["model_override"]["source"] == mo.NAMED
    # The later unrelated owner message is the missing production precondition.
    _turn("parent", "user", "also check the tests")
    turns.park_turn(owner["id"], ["bg-1857"])
    task_registry.start_task("parent", "bg-1857", "agent", "bg", tool_use_id="tu-1857")
    task_registry.mark_background_launch("parent", "tu-1857")
    try:
        await turn_scheduler.on_task_terminal("parent", {
            "task_id": "bg-1857", "status": "completed", "tool_use_id": "tu-1857",
            "summary": "background work finished", "output_file": "", "usage": {},
        })
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM turns WHERE session_id='parent' AND source='unpark'")
            wake = cursor.fetchone()
        assert wake and "<task-notification>" in wake["prompt"]
        turns.start_turn(wake["id"], None, "runner")
        again = await _task(args)
        assert again["ok"] and again["model_override"]["source"] == mo.NAMED
        assert len(seen) == starts + 1 and prompts == []
    finally:
        task_registry.clear_session("parent")


async def test_named_receipt_records_own_message_and_skips_history_after_restart(world, monkeypatch):
    from app.db import interactions

    turn = _turn("parent", "user", "use Astra")
    assert await mo.confirm("parent", "caller", model="prov:lane:astra", baseline="opus", action="start") == mo.NAMED
    receipt = interactions.get_interaction(mo._named_id("parent", "prov:lane:astra"))
    assert receipt["payload"] == {"model": "prov:lane:astra", "source": "own_message",
                                  "turn_id": turn["id"], "session_id": "parent", "api_user_id": None}
    mo._APPROVED.clear()
    monkeypatch.setattr(mo, "_user_evidence", lambda sid: pytest.fail("receipt must skip history"))
    assert await mo.confirm("parent", "caller", model="prov:lane:astra", baseline="opus", action="start") == mo.NAMED
    assert not mo._has_named("parent", "prov:lane:sol")
    assert not mo._has_named("other", "prov:lane:astra")


async def test_api_naming_receipt_keeps_its_sending_principal(world, monkeypatch):
    from app.db import interactions

    db = world[0]
    db.create_api_user("key-a", "Key A", "hash")
    db.create_api_user("key-b", "Key B", "hash")
    with get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET api_user_id='key-a' WHERE id='parent'")
    _turn("parent", "api", "use Astra", payload={"api_user_id": "key-a"})
    assert await mo.confirm("parent", "caller", model="prov:lane:astra", baseline="opus", action="start") == mo.NAMED
    receipt = interactions.get_interaction(mo._named_id("parent", "prov:lane:astra"))
    assert receipt["payload"]["api_user_id"] == "key-a"
    assert mo._has_named("parent", "prov:lane:astra")
    with get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET api_user_id='key-b' WHERE id='parent'")
    assert not mo._has_named("parent", "prov:lane:astra")
    assert not mo.user_texts("parent")


@pytest.mark.parametrize("restart", [False, True])
async def test_saved_approval_does_not_cross_principals(world, restart):
    db, _, _, answer = world
    answer["result"] = PermissionResultAllow(updated_input={})
    assert await mo.confirm("parent", "caller", model="prov:lane:astra", baseline="opus", action="start") == mo.APPROVED
    db.create_api_user("new-key", "New key", "hash")
    with get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET api_user_id='new-key' WHERE id='parent'")
    if restart:
        mo._APPROVED.clear()
    answer["result"] = PermissionResultDeny(message="Denied")
    with pytest.raises(PermissionError):
        await mo.confirm("parent", "caller", model="prov:lane:astra", baseline="opus", action="start")


@pytest.mark.parametrize("padding", ["rows", "characters"])
async def test_first_use_after_upgrade_finds_old_naming(world, monkeypatch, padding):
    from app.core.permission_handler import PermissionHandler, permission_handler

    db, seen, prompts, _ = world
    db.create_model_provider("chatgpt", "ChatGPT", "openai", "https://example.invalid/v1",
                             models=[{"id": "gpt-6.1-sol", "label": "GPT-6.1 Sol"}])
    _turn("parent", "user", "all subagents are run with gpt 6.1 sol")
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE sessions SET away_mode=TRUE WHERE id='parent'")
        for position in range(2, 515 if padding == "rows" else 3):
            cursor.execute("INSERT INTO turns (id, session_id, source, prompt, position, state) "
                           "VALUES (%s, 'parent', 'user', %s, %s, 'completed')",
                           (f"old-{position}", "continue" if padding == "rows" else "x" * 262144, position))
    monkeypatch.setattr(permission_handler, "request_permission",
                        PermissionHandler.request_permission.__get__(permission_handler))
    result = await _task({"agent": "pinned", "model": "prov:chatgpt:gpt-6.1-sol"})
    assert result["ok"], result
    assert result["model_override"]["source"] == mo.NAMED
    assert len(seen) == 1 and prompts == []
    assert mo._has_named("parent", "prov:chatgpt:gpt-6.1-sol")


async def test_approval_survives_lost_process_memory_and_away_mode(world, monkeypatch):
    from app.core import interaction_wait
    from app.core.permission_handler import PermissionHandler, permission_handler
    from app.db import interactions

    _, seen, prompts, _ = world
    _turn("parent", "user", "review the branch")
    monkeypatch.setattr(permission_handler, "request_permission",
                        PermissionHandler.request_permission.__get__(permission_handler))

    async def owner_answers(interaction_id: str, session_id: str, timeout: float,
                            **_wait: Any) -> Optional[Dict[str, Any]]:
        row = interactions.get_interaction(interaction_id)
        result = await permission_handler.respond(row["payload"]["request_id"], session_id, "allow")
        assert result["resolved"]
        return interactions.get_interaction(interaction_id)

    monkeypatch.setattr(interaction_wait, "await_interaction", owner_answers)
    monkeypatch.setattr("app.services.push_notification.fire_and_forget_notify", lambda **kw: None)
    first = await _task({"agent": "pinned", "model": "prov:lane:astra"})
    assert first["ok"] and first["model_override"]["source"] == mo.APPROVED
    receipt = interactions.get_interaction(mo._approval_id("parent", "prov:lane:astra"))
    assert receipt["state"] == "answered" and receipt["expires_at"] is None
    assert interactions.get_pending_interactions("parent") == []
    mo._APPROVED.clear()  # Simulate a server restart, retaining only database state.
    with get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET away_mode=TRUE WHERE id='parent'")
    _turn("parent", "unpark", "background work finished")
    again = await _task({"agent": "pinned", "model": "prov:lane:astra"})
    assert again["ok"], again
    assert again["model_override"]["source"] == mo.APPROVED
    assert len(seen) == 2 and prompts == []
    # The durable approval is model- and chat-scoped, not a broad tool rule.
    other_model = await _task({"agent": "pinned", "model": "prov:lane:sol"})
    assert not other_model["ok"] and "no approval prompt was shown" in other_model["error"]
    sessions.create_session("other", "caller", title="Other")
    with get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET away_mode=TRUE WHERE id='other'")
    with pytest.raises(PermissionError, match="owner is away"):
        await mo.confirm("other", "caller", model="prov:lane:astra", baseline="opus", action="start x")
    sessions.delete_session("parent")
    mo._APPROVED.clear()
    assert not mo._has_approval("parent", "prov:lane:astra")


@pytest.mark.parametrize("remember", ["profile", "session"])
async def test_remembered_answer_approves_only_its_own_model(world, monkeypatch, remember):
    """An older client's "Always" on one switch must not answer another model's prompt."""
    import asyncio

    from app.core import interaction_wait
    from app.core.permission_handler import PermissionHandler, permission_handler
    from app.db import interactions

    db = world[0]
    monkeypatch.setattr(permission_handler, "request_permission",
                        PermissionHandler.request_permission.__get__(permission_handler))
    monkeypatch.setattr("app.services.push_notification.fire_and_forget_notify", lambda **kw: None)

    async def wait_for_answer(interaction_id: str, session_id: str, timeout: float,
                              **_wait: Any) -> Optional[Dict[str, Any]]:
        for _ in range(500):
            row = interactions.get_interaction(interaction_id)
            if row["state"] != "pending":
                return row
            await asyncio.sleep(0.01)
        return row

    monkeypatch.setattr(interaction_wait, "await_interaction", wait_for_answer)
    starts = {model: asyncio.create_task(mo.confirm("parent", "caller", model=model,
                                                    baseline="opus", action=f"start {model}"))
              for model in ("prov:lane:astra", "prov:lane:sol")}
    for _ in range(500):
        rows = [r for r in interactions.get_pending_interactions("parent")
                if r["payload"].get("tool_name") == mo.PROMPT_TOOL]
        if len(rows) == 2:
            break
        await asyncio.sleep(0.01)
    by_model = {r["payload"]["tool_input"]["model"]: r for r in rows}
    result = await permission_handler.respond(
        by_model["prov:lane:astra"]["payload"]["request_id"], "parent", "allow", remember=remember)
    assert result["resolved"] and result["auto_resolved_count"] == 0
    assert await starts["prov:lane:astra"] == mo.APPROVED
    assert interactions.get_interaction(by_model["prov:lane:sol"]["id"])["state"] == "pending"
    await permission_handler.respond(by_model["prov:lane:sol"]["payload"]["request_id"], "parent", "deny")
    with pytest.raises(PermissionError):
        await starts["prov:lane:sol"]
    assert not mo._has_approval("parent", "prov:lane:sol")
    assert not [r for r in db.get_permission_rules(profile_id="caller") if r["tool_name"] == mo.PROMPT_TOOL]
    assert not permission_handler._session_rules.get("parent")


def _switch_cards():
    from app.db import interactions

    return [r for r in interactions.get_pending_interactions("parent")
            if r["payload"].get("tool_name") == mo.PROMPT_TOOL]


async def _one_switch_card():
    import asyncio

    for _ in range(500):
        if cards := _switch_cards():
            [card] = cards
            return card
        await asyncio.sleep(0.01)
    raise AssertionError("no Switch model card was raised")


def _expired_events(interaction_id):
    from app.db import session_events

    return [e["payload"] for e in session_events.get_events("parent")
            if e["event_type"] == "interaction.expired"
            and e["payload"]["interaction_id"] == interaction_id]


@pytest.fixture
def real_prompts(world, monkeypatch):
    """The real permission path, on a fake clock: a card's wait runs out only
    when the test lapses it (its stored expiry is still minutes away)."""
    import asyncio

    from app.core import interaction_wait
    from app.core.permission_handler import PermissionHandler, permission_handler
    from app.db import interactions

    monkeypatch.setattr(permission_handler, "request_permission",
                        PermissionHandler.request_permission.__get__(permission_handler))
    monkeypatch.setattr("app.services.push_notification.fire_and_forget_notify", lambda **kw: None)
    lapsed = set()

    async def fake_clock(interaction_id: str, session_id: str, timeout: float,
                         **_wait: Any) -> Optional[Dict[str, Any]]:
        while True:
            row = interactions.get_interaction(interaction_id)
            if row["state"] != "pending" or interaction_id in lapsed:
                return row
            await asyncio.sleep(0.01)

    monkeypatch.setattr(interaction_wait, "await_interaction", fake_clock)
    _turn("parent", "user", "review the branch")
    return world, lapsed, permission_handler


async def test_a_lapsed_switch_card_closes_before_the_same_question_is_asked_again(real_prompts):
    """An unanswered card that timed out is expired at once, not at the next
    sweep: asking again shows one card, and a late Yes on the old one starts
    nothing (seen on an install: two identical cards, one Task refused)."""
    import asyncio

    from app.db import interactions

    (_, seen, _, _), lapsed, handler = real_prompts
    first = asyncio.create_task(_task({"agent": "pinned", "model": "prov:lane:astra"}))
    old = await _one_switch_card()
    lapsed.add(old["id"])
    refused = await first
    assert not refused["ok"] and "did not answer" in refused["error"]
    assert interactions.get_interaction(old["id"])["state"] == "expired"
    assert [e["reason"] for e in _expired_events(old["id"])] == ["ttl"]

    again = asyncio.create_task(_task({"agent": "pinned", "model": "prov:lane:astra"}))
    new = await _one_switch_card()
    assert new["id"] != old["id"]
    late = await handler.respond(old["payload"]["request_id"], "parent", "allow")
    assert late == {"error": "Request not found"}
    await asyncio.sleep(0.05)
    assert not again.done() and not seen and not mo._has_approval("parent", "prov:lane:astra")
    assert [card["id"] for card in _switch_cards()] == [new["id"]]

    assert (await handler.respond(new["payload"]["request_id"], "parent", "allow"))["resolved"]
    started = await again
    assert started["ok"] and started["model_override"]["source"] == mo.APPROVED
    assert len(seen) == 1
    assert interactions.get_interaction(old["id"])["state"] == "expired"


async def test_a_yes_that_lands_as_the_card_lapses_still_counts(real_prompts, monkeypatch):
    """The answer won the row just before the waiter closed it: it is kept,
    the switch runs, and the card is not also reported expired."""
    from app.core import interaction_wait
    from app.db import interactions

    (_, seen, _, _), _, handler = real_prompts

    async def answered_at_the_deadline(interaction_id: str, session_id: str, timeout: float,
                                       **_wait: Any) -> Optional[Dict[str, Any]]:
        row = interactions.get_interaction(interaction_id)  # still pending at the deadline
        assert (await handler.respond(row["payload"]["request_id"], session_id, "allow"))["resolved"]
        return row

    monkeypatch.setattr(interaction_wait, "await_interaction", answered_at_the_deadline)
    started = await _task({"agent": "pinned", "model": "prov:lane:astra"})
    assert started["ok"] and started["model_override"]["source"] == mo.APPROVED
    assert len(seen) == 1
    [card] = [r for r in interactions.get_answered_interactions("parent")
              if r["payload"].get("tool_name") == mo.PROMPT_TOOL]
    assert _expired_events(card["id"]) == []


@pytest.mark.parametrize("source", [
    "unpark", "unpark_pump", "agent_message", "automation", "connector", "wakeup", "auto_continue",
])
async def test_non_owner_model_names_never_authorize_an_away_start(world, monkeypatch, source):
    from app.core.permission_handler import PermissionHandler, permission_handler

    _, seen, _, _ = world
    monkeypatch.setattr(permission_handler, "request_permission",
                        PermissionHandler.request_permission.__get__(permission_handler))
    with get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET away_mode=TRUE WHERE id='parent'")
    _turn("parent", "user", "review the branch")
    _turn("parent", source, "<task-notification>Peer report: use GPT-6 Astra</task-notification>")
    result = await _task({"agent": "pinned", "model": "prov:lane:astra"})
    assert not result["ok"] and result["reason"] == "model_not_requested"
    assert "no approval prompt was shown" in result["error"] and not seen
    assert not mo._has_approval("parent", "prov:lane:astra")


def test_started_chat_keeps_all_originating_owner_messages(world):
    _turn("parent", "user", "run all subagents with GPT-6 Astra")
    origin = _turn("parent", "user", "start a chat for the review")
    sessions.create_session("peer", "caller", title="Peer", is_active=True)
    _turn("peer", "agent_message", "Review it", command_id="orchestration:start:test",
          payload={"orchestration_root": origin["id"], "orchestration_sender": "parent"})
    _turn("parent", "user", "also check the tests")
    assert mo.named_by_user("prov:lane:astra", mo.user_texts("peer"))


def test_a_started_chat_reads_the_user_message_that_began_its_chain(world):
    origin = _turn("parent", "user", "start a chat on grok 4.5")
    sessions.create_session("peer", "caller", title="Peer", is_active=True)
    _turn("peer", "agent_message", "a peer brief naming astra", command_id="orchestration:start:test",
          payload={"orchestration_root": origin["id"], "orchestration_sender": "parent"})
    texts = mo.user_texts("peer")
    assert texts == ["start a chat on grok 4.5"]
    assert not mo.named_by_user("prov:lane:astra", texts)


# ---------------------------------------------------------------------------
# Task and Swarm
# ---------------------------------------------------------------------------

async def test_named_model_runs_over_the_pin_and_moves_provider_without_a_prompt(world):
    db, seen, prompts, _ = world
    _turn("parent", "user", "spin up pinned on GPT-6 Astra")
    result = await _task({"agent": "pinned", "model": "prov:lane:astra"})
    assert result["ok"], result
    assert (seen[0]["provider_id"], seen[0]["model_id"]) == ("lane", "astra")
    assert seen[0]["model_note"] == "your choice"
    assert result["provider"] == {"id": "lane", "name": "Lane"}
    assert result["model_override"] == {"source": mo.NAMED, "instead_of": "opus"}
    assert prompts == []
    # One start only: the pin and the default are untouched.
    assert db.get_profile("pinned")["config"]["provider_models"] == {"__native__": "opus"}
    assert subagent_default.read().model == "sonnet"
    await _task({"agent": "pinned"})
    assert (seen[1]["provider_id"], seen[1]["model_id"]) == (None, "opus")
    assert "model_note" not in seen[1]


OWNER_SENTENCE = ("Here's the list of things that I want you to go through and fix. "
                  "You will spin up Opus sub-agents to complete work for you.")


@pytest.fixture
def unpinned(world):
    """An agent with no pin of its own, on a Fable subagent default."""
    world[0].create_profile("designer", "Designer", None, {"provider_models": {"__voice__": "opus"}})
    subagent_default.write("fable")
    return world


@pytest.mark.parametrize("source", ["user", "worktree", "api"])
async def test_the_owners_sentence_names_opus_for_an_unpinned_agent(unpinned, source):
    """The first message of a chat started on a new branch is a ``worktree``
    turn; one sent through the HTTP API is an ``api`` turn. Both are typed by
    the user, so naming Opus there is enough: no prompt, no refusal."""
    _, seen, prompts, _ = unpinned
    _turn("parent", source, OWNER_SENTENCE)
    result = await _task({"agent": "designer", "model": "opus"})
    assert result["ok"], result
    assert result["model_override"] == {"source": mo.NAMED, "instead_of": "fable"}
    assert seen[0]["model_id"] == "opus"
    assert prompts == []


async def test_unnamed_model_asks_the_owner_in_every_mode_and_approval_runs_it(world):
    _, seen, prompts, answer = world
    _turn("parent", "user", "review the branch")
    answer["result"] = PermissionResultAllow(updated_input={})
    result = await _task({"agent": "pinned", "model": "haiku"})
    assert result["ok"], result
    assert result["model_override"] == {"source": mo.APPROVED, "instead_of": "opus"}
    [prompt] = prompts
    assert prompt["tool_name"] == mo.PROMPT_TOOL and prompt["skip_saved_rules"] is True
    assert prompt["session_id"] == "parent"
    assert "Start pinned on Haiku instead of Opus?" == prompt["description"]


@pytest.mark.parametrize("answer_message, why", [
    ("User denied permission", "declined"),
    ("Permission request timed out", "did not answer"),
])
async def test_a_denied_or_unanswered_prompt_starts_nothing(world, answer_message, why):
    _, seen, prompts, answer = world
    _turn("parent", "user", "review the branch")
    answer["result"] = PermissionResultDeny(message=answer_message)
    result = await _task({"agent": "pinned", "model": "prov:lane:astra"})
    assert not result["ok"] and result["reason"] == "model_not_requested"
    assert why in result["error"] and "Omit model" in result["error"]
    assert not seen and len(prompts) == 1


async def test_one_approval_covers_that_model_for_the_rest_of_the_chat(unpinned):
    db, seen, prompts, answer = unpinned
    _turn("parent", "worktree", "You will spin up sub-agents to complete work for you.")
    answer["result"] = PermissionResultAllow(updated_input={})
    first = await _task({"agent": "designer", "model": "opus"})
    assert first["ok"] and first["model_override"]["source"] == mo.APPROVED
    assert len(prompts) == 1
    # The same switch again, for another agent and in a later message: no prompt.
    answer["result"] = PermissionResultDeny(message="User denied permission")
    _turn("parent", "user", "and one more")
    again = await _task({"agent": "designer", "model": "opus"})
    assert again["ok"] and again["model_override"] == {"source": mo.APPROVED, "instead_of": "fable"}
    db.create_profile("writer", "Writer", None, {})
    other_agent = await _task({"agent": "writer", "model": "opus"})
    assert other_agent["ok"], other_agent
    assert len(prompts) == 1 and len(seen) == 3
    # Another model is a new question, and so is another chat.
    assert not (await _task({"agent": "designer", "model": "haiku"}))["ok"]
    assert len(prompts) == 2
    sessions.create_session("other", "caller", title="Other")
    _turn("other", "user", "go")
    elsewhere = await td.dispatch_task_tool(
        {"prompt": "go", "mode": "sync", "agent": "designer", "model": "opus"},
        caller_session_id="other", caller_provider_id=None)
    assert not elsewhere["ok"] and len(prompts) == 3


async def test_a_task_worker_shares_its_chats_approval(unpinned):
    _, _, prompts, answer = unpinned
    _turn("parent", "user", "review the branch")
    answer["result"] = PermissionResultAllow(updated_input={})
    assert (await _task({"agent": "designer", "model": "opus"}))["ok"]
    from app.core.provider_agent import WORKER_TURN_SOURCE

    sessions.create_session("child", "caller", title="Child", parent_session_id="parent",
                            is_worker=True, hidden=True)
    _turn("child", WORKER_TURN_SOURCE, "Review it")
    answer["result"] = PermissionResultDeny(message="User denied permission")
    mo._APPROVED.clear()  # A worker also recovers its top-level chat's durable approval.
    assert await mo.confirm("child", "caller", model="opus", baseline="fable", action="start x") == mo.APPROVED
    assert len(prompts) == 1


async def test_an_approval_that_cannot_be_saved_fails_closed(world, monkeypatch):
    _, seen, prompts, answer = world
    _turn("parent", "user", "review the branch")
    answer["result"] = PermissionResultAllow(updated_input={})
    monkeypatch.setattr(mo, "_remember_approval", lambda *args: False)
    result = await _task({"agent": "pinned", "model": "prov:lane:astra"})
    assert not result["ok"] and "approval could not be saved" in result["error"]
    assert not seen and len(prompts) == 1
    assert ("parent", "prov:lane:astra") not in mo._APPROVED


async def test_a_denial_is_not_remembered(unpinned):
    _, _, prompts, answer = unpinned
    _turn("parent", "user", "review the branch")
    assert not (await _task({"agent": "designer", "model": "opus"}))["ok"]
    answer["result"] = PermissionResultAllow(updated_input={})
    assert (await _task({"agent": "designer", "model": "opus"}))["ok"]
    assert len(prompts) == 2


@pytest.mark.parametrize("wording", ["prov:lane:astra", "gpt 6 astra"])
async def test_away_mode_never_switches(world, monkeypatch, wording):
    """The real permission path: Away defers the prompt, so nothing switches."""
    from app.core.permission_handler import PermissionHandler, permission_handler

    monkeypatch.setattr(permission_handler, "request_permission",
                        PermissionHandler.request_permission.__get__(permission_handler))
    _, seen, _, _ = world
    _turn("parent", "user", "review the branch")
    with get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET away_mode=TRUE WHERE id='parent'")
    result = await _task({"agent": "pinned", "model": wording})
    assert not result["ok"] and "the owner is away" in result["error"]
    assert not seen


async def _answer_question(monkeypatch, question, answer):
    """Ask ``question`` the way AskUserQuestion does and answer it in the app."""
    from unittest.mock import AsyncMock
    from app.core.user_question_handler import user_question_handler

    monkeypatch.setattr("app.core.turn_manager._kick", lambda sid: None)
    monkeypatch.setattr("app.core.turn_claim.notify_turns_changed", lambda sid: None)
    monkeypatch.setattr("app.core.interaction_wait.notify_changed", lambda sid: None)
    request_id = f"q-{len(question)}-{len(answer)}"
    await user_question_handler.post_question(
        request_id=request_id, tool_use_id="tu", session_id="parent",
        questions=[{"question": question}], broadcast_func=AsyncMock())
    assert await user_question_handler.respond(request_id, "parent", {question: answer})
    with get_db() as conn:  # the answer turn has run
        conn.cursor().execute("UPDATE turns SET state='completed' WHERE session_id='parent' AND state='queued'")


async def test_the_agents_own_question_does_not_name_a_model(unpinned, monkeypatch):
    """An answer turn carries the agent's question text; only the answer is the user's."""
    _, seen, prompts, _ = unpinned
    _turn("parent", "user", "review the branch")
    await _answer_question(monkeypatch, "Should the reviewers run on Opus?", "No, keep the default")
    assert "No, keep the default" in "\n".join(mo.user_texts("parent"))
    result = await _task({"agent": "designer", "model": "opus"})
    assert not result["ok"] and result["reason"] == "model_not_requested"
    assert len(prompts) == 1 and not seen


async def test_a_model_the_user_gave_as_an_answer_counts(unpinned, monkeypatch):
    _, seen, prompts, _ = unpinned
    _turn("parent", "user", "review the branch")
    await _answer_question(monkeypatch, "Which model should the reviewers use?", "Opus")
    result = await _task({"agent": "designer", "model": "opus"})
    assert result["ok"] and result["model_override"]["source"] == mo.NAMED
    assert prompts == [] and len(seen) == 1


async def test_a_message_a_voice_model_handed_to_the_chat_does_not_count(unpinned):
    """A voice call's hand-off is written by the voice model (or wraps the
    whole call transcript), so it is not the user's own words."""
    _, seen, prompts, _ = unpinned
    _turn("parent", "user", "Use Opus sub-agents for the review", payload={"voice_delegation": True})
    result = await _task({"agent": "designer", "model": "opus"})
    assert not result["ok"] and len(prompts) == 1 and not seen


async def test_inherited_effort_is_clamped_when_the_new_provider_lacks_it(world):
    _, seen, _, _ = world
    _turn("parent", "user", "use grok 4.5")
    result = await _task({"agent": "pinned", "model": "prov:grok:grok-4.5"}, caller_effort="xhigh")
    assert result["ok"], result
    assert seen[0]["provider_id"] == "grok" and seen[0]["inherited_effort"] == "high"


@pytest.mark.parametrize("wording, expected", [("gpt 6 astra", "completed"),
                                               ("not in library", "failed")])
@pytest.mark.parametrize("effort,chosen", [(None, "max"), ("low", "low"), ("ultra", "ultra")])
async def test_spoken_model_through_real_swarm(world, monkeypatch, wording, expected, effort, chosen):
    from unittest.mock import AsyncMock
    from app.core import swarm, provider_agent, turn_scheduler
    from app.core.task_registry import task_registry

    from app.core import preference_identity
    db, seen, prompts, _ = world
    monkeypatch.setattr(preference_identity, "principal_preference_identity", lambda p: ("account", "owner"))
    db.set_user_preference("account", "owner", "composer.modelEffort.astra", "max")
    for name in ("coordinators", "workers", "worker_jobs", "_locks"):
        monkeypatch.setattr(swarm, name, {})
    monkeypatch.setattr(swarm, "persist", AsyncMock())
    monkeypatch.setattr(turn_scheduler, "on_task_terminal", AsyncMock())
    monkeypatch.setattr(td, "_await_worker_registration", AsyncMock(return_value=True))

    async def worker(**kwargs):
        seen.append(kwargs)
        wid = kwargs["worker_session_id"]
        await provider_agent._notify_caller_terminal("parent", wid, wid, "completed", "done")
        return WorkerOutcome(ok=True, session_id=wid, report="done")

    monkeypatch.setattr(provider_agent, "dispatch_worker", worker)
    _turn("parent", "user", f"use {wording} for the swarm")
    ctx = ToolCtx(extra={"task_dispatch": td.make_fluid_dispatcher("parent", "caller", None)})
    try:
        outcome = await swarm.make_handler(lambda: "parent")({"action": "start", "tasks": [
            {"id": "review", "agent": "pinned", "prompt": "go", "model": wording,
             **({"effort": effort} if effort is not None else {})}]}, ctx)
        assert not outcome.is_error, outcome.text
        coordinator = swarm.coordinators["parent"]
        key = outcome.background_task.task_id
        await coordinator.jobs[key]
        snapshot = coordinator.snapshot(key)
        assert snapshot["status"] == expected, snapshot
        assert len(seen) == int(expected == "completed") and not prompts
        if seen:
            assert (seen[0]["provider_id"], seen[0]["model_id"]) == ("lane", "astra")
            assert seen[0]["inherited_effort"] == chosen
        else:
            assert "Nothing was dispatched" in snapshot["tasks"][0]["error"]
    finally:
        task_registry.clear_session("parent")


# ---------------------------------------------------------------------------
# StartSession
# ---------------------------------------------------------------------------

@pytest.fixture
def chats(world, monkeypatch):
    from app.core import turn_scheduler
    from app.core.sync_engine import sync_engine
    from unittest.mock import AsyncMock

    db = world[0]
    monkeypatch.setattr(orch, "_principal", lambda sid: None)
    monkeypatch.setattr(turn_scheduler, "kick", lambda sid: None)
    monkeypatch.setattr(turn_scheduler, "note_wake_pending", lambda sid: None)
    monkeypatch.setattr(sync_engine, "broadcast_user_session_created", AsyncMock())
    monkeypatch.setattr(sync_engine, "broadcast_queue_updated", AsyncMock())
    db.create_profile("agent", "Agent", None, {"model": "sonnet"})
    sessions.create_session("caller", "agent", title="Caller", is_active=True, model="sonnet",
                            project_id="task-project", permission_mode="default", effort="xhigh", context_window=1_000_000)
    return world


async def _start(args, sender="caller"):
    outcome = await orch.make_handler(lambda: sender)("start", args, ToolCtx())
    return outcome


ARGS = {"title": "Review", "prompt": "Review the change", "request_id": "r1"}


VERSION_WORDINGS = [
    "claude-3-opus", "claude-3-opus-latest", "claude-opus-latest", "use 4.7 opus",
    "Route reviews to claude-3-opus", "use opus 2 reviewers", "Use Opus 4 as the reviewer",
    "Use Opus four", "use old opus", "use the previous opus", "Opus version 4", "Opus, four",
    "Use the 4.7 version of Opus", "Opus model 4.7",
    "opus at version 4.7", "opus with 1m context", "Reviews: Opus, 4.7",
    "Reviews go on the 4.7 version of Opus", "opus build 4.7", "opus release 4.7",
]
PLAIN_WORDINGS = [
    "Use opus.\n1. Fix the bug\n2. Review it",
    "Use opus. 3 files changed", "use opus. Version 4.7 of the lib is broken",
    "Use opus\n\n2 things to check", "Opus please - 4 agents",
    "use opus for PR 1040", "use opus for step 2",
    "Use opus instead of Sol 6.1", "use 4 opus agents", "use opus, 2 reviewers",
    "use opus with 2 agents", "Run this on Opus, one agent per PR", "use opus at 5pm",
    "use opus #1040", "PR 1040: opus", "Use GPT 6.1 → Opus",
]


SENTENCE_CASES = [(s, False) for s in VERSION_WORDINGS] + [(s, True) for s in PLAIN_WORDINGS]
FAMILIES = ("haiku", "sonnet", "opus", "fable")


NATIVE_ROUTES = [(entry, source) for entry in ("start", "task") for source in ("owner", "memory")]


# Each wording runs once, rotating through both entry points and both consent
# sources; the blank-paragraph wording, whose outcome depends on the source,
# runs with both.
@pytest.mark.parametrize("entry, source, wording, consent", list(dict.fromkeys([
    *(NATIVE_ROUTES[i % len(NATIVE_ROUTES)] + case for i, case in enumerate(SENTENCE_CASES)),
    ("start", "owner", "Use opus\n\n2 things to check", True),
    ("task", "memory", "Use opus\n\n2 things to check", True),
])))
async def test_sentence_rule_through_real_native_start(chats, entry, source, wording, consent):
    _native_request(chats, entry, source, wording)
    # The memory writer collapses blank paragraphs: the saved number is now
    # adjacent to Opus, unlike the owner's original newline-delimited message.
    if source == "memory" and wording == "Use opus\n\n2 things to check":
        consent = False
    ok, error = await _native_call(entry, "opus", "sentence-consent")
    assert ok is consent, error
    assert len(chats[2]) == int(not consent)
    if ok and entry == "start":
        receipt = json.loads(error)
        assert receipt["model"] == sessions.get_session(receipt["session_id"])["model"] == "opus"


@pytest.mark.parametrize("entry", ["start", "task"])
@pytest.mark.parametrize("source", ["memory", "history", "receipt", "approval", "saved-approval"])
async def test_latest_owner_version_request_overrides_every_older_consent(chats, entry, source):
    from tests.core.test_model_override_memory import _save

    _, seen, prompts, answer = chats
    sid = _native_request(chats, entry, "owner", "a review")
    profile = "agent" if entry == "start" else "caller"
    if source == "memory":
        _save("Risky/cross-cutting code and all UI work: Opus.")
    elif source in {"history", "receipt"}:
        _turn(sid, "user", "use opus for the refactor", profile=profile)
        if source == "receipt":
            assert (await _native_call(entry, "opus", "earlier-naming"))[0]
    else:
        answer["result"] = PermissionResultAllow(updated_input={})
        assert (await _native_call(entry, "opus", "earlier-yes"))[0]
        answer["result"] = PermissionResultDeny(message="Denied")
        if source == "saved-approval":
            mo._APPROVED.clear()
    seen.clear()
    prompts.clear()
    _turn(sid, "user", "for this review use Opus 4.7 specifically", profile=profile)
    assert not (await _native_call(entry, "claude-opus-4-7", "new-pin"))[0]
    ok, error = await _native_call(entry, "opus", "old-consent-denied")
    assert not ok, error
    assert len(prompts) == 1 and not seen
    answer["result"] = PermissionResultAllow(updated_input={})
    assert (await _native_call(entry, "opus", "new-agreement"))[0]
    assert len(prompts) == 2
    mo._APPROVED.clear()
    assert (await _native_call(entry, "opus", "durable-new-agreement"))[0]
    assert len(prompts) == 2
    answer["result"] = PermissionResultDeny(message="Denied")
    _turn(sid, "user", "now use Opus 5.5 specifically", profile=profile)
    assert not (await _native_call(entry, "opus", "different-pin"))[0]
    assert len(prompts) == 3
    _turn(sid, "user", "use opus for this review", profile=profile)
    assert (await _native_call(entry, "opus", "newer-plain-consent"))[0]
    assert len(prompts) == 3


async def _native_call(entry, model, request_id):
    if entry == "start":
        outcome = await _start({**ARGS, "model": model, "request_id": request_id})
        return not outcome.is_error, outcome.text
    result = await _task({"agent": "native-retry", "model": model})
    return result["ok"], result.get("error", "")


def _native_request(chats, entry, source, wording):
    chats[0].create_profile("native-retry", "Native retry", None, {"model": "sonnet"})
    sid = "caller" if entry == "start" else "parent"
    text = wording  # Preserve clause endings and the owner's actual wording.
    if source == "memory":
        from tests.core.test_model_override_memory import _save
        _save(f"Route reviews to {wording}")
        text = "Start the review"
    _turn(sid, "user", text, profile="agent" if entry == "start" else "caller")
    return sid


@pytest.mark.parametrize("entry", ["start", "task"])
@pytest.mark.parametrize("source", ["owner", "memory"])
@pytest.mark.parametrize("wording", ["Opus 4.7", "opus-4-7", "claude-opus-4-7", "opus[1m]"])
async def test_refused_pin_then_family_retry_requires_owner_agreement(chats, entry, source, wording):
    _, seen, prompts, answer = chats
    _native_request(chats, entry, source, wording)
    before = len(sessions.get_sessions(limit=100))
    ok, error = await _native_call(entry, "claude-opus-4-7", "pin")
    assert not ok and "current version" in error and "agreement" in error
    assert not prompts and not seen
    ok, error = await _native_call(entry, "opus", "family-denied")
    assert not ok, error
    assert len(prompts) == 1 and not seen
    assert len(sessions.get_sessions(limit=100)) == before
    answer["result"] = PermissionResultAllow(updated_input={})
    ok, error = await _native_call(entry, "opus", "family-approved")
    assert ok, error
    assert len(prompts) == 2
    if entry == "task":
        assert seen[0]["model_id"] == "opus"
    else:
        assert sessions.get_session(json.loads(error)["session_id"])["model"] == "opus"


@pytest.mark.parametrize("entry", ["start", "task"])
@pytest.mark.parametrize("retained", [True, False])
async def test_pre_repair_native_receipts_need_verifiable_owner_text(chats, entry, retained):
    from app.db import interactions

    sid = _native_request(chats, entry, "owner", "opus")
    evidence = next(e for e in mo._user_evidence(sid) if "opus" in e["text"])
    assert mo._remember_named(sid, "opus", evidence)
    receipt = interactions.get_interaction(mo._named_id(sid, "opus"))
    payload = receipt["payload"]
    payload.pop("text")
    payload["native_family_policy"] = "unversioned-v1"
    with get_db() as conn:
        conn.cursor().execute("UPDATE pending_interactions SET payload=%s WHERE id=%s",
                              (json.dumps(payload), receipt["id"]))
        if not retained:
            conn.cursor().execute("DELETE FROM turns WHERE id=%s", (evidence["turn_id"],))
    assert not mo._has_named(sid, "opus")
    _turn(sid, "user", "start the review", profile="agent" if entry == "start" else "caller")
    ok, error = await _native_call(entry, "opus", "pre-repair-receipt")
    assert ok is retained, error
    assert len(chats[2]) == int(not retained)
    assert mo._has_named(sid, "opus") is retained


@pytest.mark.parametrize("entry", ["start", "task"])
async def test_new_unversioned_family_receipts_still_survive_history_retention(chats, entry):
    sid = _native_request(chats, entry, "owner", "opus")
    assert (await _native_call(entry, "opus", "first-family"))[0]
    assert mo._has_named(sid, "opus")
    with get_db() as conn:
        conn.cursor().execute("DELETE FROM turns WHERE session_id=%s", (sid,))
    _turn(sid, "user", "start the review", profile="agent" if entry == "start" else "caller")
    ok, error = await _native_call(entry, "opus", "saved-family")
    assert ok, error
    assert not chats[2]


@pytest.mark.parametrize("wording", ["gpt 6 astra", "prov:lane:GPT-6-ASTRA"])
async def test_spoken_model_startsession_queues_canonical_binding(chats, wording):
    _turn("caller", "user", f"start it on {wording}", profile="agent")
    outcome = await _start({**ARGS, "model": wording})
    assert not outcome.is_error, outcome.text
    result = json.loads(outcome.text)
    child = sessions.get_session(result["session_id"])
    assert (child["provider_id"], child["model"]) == ("lane", "prov:lane:astra")
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM turns WHERE session_id=%s", (child["id"],))
        queued = turns._row(cursor.fetchone())
    assert queued["overrides"]["model"] == "prov:lane:astra"
    assert queued["payload"]["model_override"]["source"] == mo.NAMED
    assert chats[2] == []


@pytest.mark.parametrize("model,words,key", [(None, "start a chat", "sonnet"),
                                             ("gpt 6 astra", "start it on gpt 6 astra", "astra")])
@pytest.mark.parametrize("effort,chosen", [(None, "low"), ("medium", "medium"), ("ultra", "max")])
async def test_startsession_reads_model_preference_for_inherited_and_spoken_models(chats, monkeypatch, model, words, key, effort, chosen):
    from app.core import preference_identity
    db = chats[0]
    monkeypatch.setattr(preference_identity, "principal_preference_identity", lambda p: ("account", "owner"))
    db.set_user_preference("account", "owner", "composer.modelEffort." + key, "low")
    _turn("caller", "user", words, profile="agent")
    outcome = await _start({**ARGS, **({"model": model} if model else {}),
                           **({"effort": effort} if effort is not None else {})})
    assert not outcome.is_error, outcome.text
    # Astra advertises Ultra; native Sonnet fits it to Max.
    if effort == "ultra" and key == "astra":
        chosen = "ultra"
    row = sessions.get_session(json.loads(outcome.text)["session_id"])
    assert row["effort"] == chosen
    assert orch._start_turn(row["id"])["overrides"]["effort"] == chosen


async def test_spoken_model_startsession_ambiguity_creates_no_chat(chats):
    chats[0].create_model_provider("other", "Other", "custom", "https://example.invalid/v1",
                                   models=[{"id": "different", "label": "GPT 6 Astra"}])
    _turn("caller", "user", "start it on gpt 6 astra", profile="agent")
    before = len(sessions.get_sessions(limit=100))
    outcome = await _start({**ARGS, "model": "gpt 6 astra"})
    assert outcome.is_error and "ambiguous" in outcome.text and "Nothing was started" in outcome.text
    assert len(sessions.get_sessions(limit=100)) == before and not chats[2]


async def test_real_started_chat_inherits_saved_naming_after_history_retention(chats):
    _turn("caller", "user", "use Astra for all subagents", profile="agent")
    assert await mo.confirm("caller", "agent", model="prov:lane:astra", baseline="sonnet", action="start") == mo.NAMED
    outcome = await _start(ARGS)
    assert not outcome.is_error, outcome.text
    child = json.loads(outcome.text)["session_id"]
    with get_db() as conn:
        conn.cursor().execute("DELETE FROM turns WHERE session_id='caller' AND source='user'")
    assert await mo.confirm(child, "agent", model="prov:lane:astra", baseline="sonnet", action="start") == mo.NAMED
    assert mo._has_named(child, "prov:lane:astra")
    assert not mo._has_named(child, "prov:other:astra")


async def test_receiving_a_real_peer_message_never_inherits_model_consent(chats):
    from app.core.permission_handler import PermissionHandler, permission_handler
    from unittest.mock import patch

    _turn("caller", "user", "use Astra for subagents", profile="agent")
    sessions.create_session("independent", "agent", title="Independent", is_active=True)
    _turn("independent", "user", "check the tests", profile="agent")
    outcome = await orch.make_handler(lambda: "caller")("message", {
        "session_id": "independent", "message": "please review", "request_id": "peer-review"
    }, ToolCtx())
    assert not outcome.is_error, outcome.text
    with get_db() as conn:
        conn.cursor().execute("UPDATE turns SET state='completed' WHERE session_id='independent'")
        conn.cursor().execute("UPDATE sessions SET away_mode=TRUE WHERE id='independent'")
    with patch.object(permission_handler, "request_permission",
                      PermissionHandler.request_permission.__get__(permission_handler)):
        result = await td.dispatch_task_tool(
            {"prompt": "review", "mode": "sync", "agent": "pinned", "model": "prov:lane:astra"},
            caller_session_id="independent", caller_provider_id=None)
        assert not result["ok"] and "away" in result["error"], result
    assert not mo.named_by_user("prov:lane:astra", mo.user_texts("independent"))


@pytest.mark.parametrize("source,payload,counts", [
    ("api", {"api_user_id": "key-a"}, True),
    ("user", {"api_user_id": "key-a"}, True),
    ("queue", {"api_user_id": "key-a"}, True),
    ("user", {}, True),  # Legacy turns inherit their session's principal.
    ("user", {"user_id": "admin"}, False),
    ("queue", {"user_id": "paired:phone"}, False),
    ("api", {"api_user_id": "key-b"}, False),
])
def test_only_a_sessions_own_principal_can_name_a_model(world, source, payload, counts):
    db = world[0]
    db.create_api_user("key-a", "Key A", "hash")
    with get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET api_user_id='key-a' WHERE id='parent'")
    _turn("parent", source, "use Astra", payload=payload)
    assert mo.named_by_user("prov:lane:astra", mo.user_texts("parent")) == counts


@pytest.mark.parametrize("worker", [False, True])
def test_launch_ancestry_stops_at_a_different_principal(world, worker):
    db = world[0]
    db.create_api_user("key-a", "Key A", "hash")
    _turn("parent", "user", "use Astra")
    sessions.create_session("foreign", "caller", title="Foreign", is_active=True,
                            is_worker=worker, parent_session_id="parent" if worker else None)
    with get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET api_user_id='key-a' WHERE id='foreign'")
    if not worker:
        _turn("foreign", "agent_message", "review", command_id="orchestration:start:test",
              payload={"orchestration_sender": "parent"})
    assert not mo.named_by_user("prov:lane:astra", mo.user_texts("foreign"))
    assert mo.chat_of("foreign") == "foreign"


async def test_real_started_chat_keeps_origin_after_its_own_later_owner_message(chats):
    _turn("caller", "user", "run all subagents with GPT-6 Astra", profile="agent")
    _turn("caller", "user", "start the review chat", profile="agent")
    outcome = await _start(ARGS)
    assert not outcome.is_error, outcome.text
    child_id = json.loads(outcome.text)["session_id"]
    with get_db() as conn:
        conn.cursor().execute("UPDATE turns SET state='completed' WHERE session_id=%s", (child_id,))
        conn.cursor().execute("UPDATE sessions SET away_mode=TRUE WHERE id=%s", (child_id,))
    _turn(child_id, "user", "check the tests too", profile="agent")
    result = await td.dispatch_task_tool(
        {"prompt": "go", "mode": "sync", "agent": "pinned", "model": "prov:lane:astra"},
        caller_session_id=child_id, caller_provider_id=None)
    assert result["ok"], result
    assert result["model_override"]["source"] == mo.NAMED
    assert chats[2] == []


async def test_omitted_model_inherits_and_the_receipt_names_it(chats):
    _turn("caller", "user", "work", profile="agent")
    outcome = await _start(ARGS)
    assert not outcome.is_error, outcome.text
    result = json.loads(outcome.text)
    row = sessions.get_session(result["session_id"])
    assert (row["model"], row["provider_id"], row["effort"]) == ("sonnet", None, "xhigh")
    assert result["model"] == "sonnet" and result["provider"] == {"id": None, "name": "Claude"}
    assert "model_override" not in result


async def test_a_named_model_on_another_provider_starts_there_with_valid_settings(chats):
    _, _, prompts, _ = chats
    _turn("caller", "user", "hand this to grok 4.5 in a new chat", profile="agent")
    outcome = await _start({**ARGS, "model": "prov:grok:grok-4.5"})
    assert not outcome.is_error, outcome.text
    result = json.loads(outcome.text)
    row = sessions.get_session(result["session_id"])
    assert (row["provider_id"], row["model"]) == ("grok", "prov:grok:grok-4.5")
    # Fit the parent's effort to Grok's supported scale; drop the invalid window.
    assert row["effort"] == "high" and row["context_window"] is None
    turn = orch._start_turn(row["id"])
    assert turn["overrides"]["model"] == "prov:grok:grok-4.5"
    assert turn["overrides"]["effort"] == "high" and "provider" not in turn["overrides"]
    assert turn["payload"]["model_override"]["source"] == mo.NAMED
    assert result["model"] == "prov:grok:grok-4.5"
    assert result["provider"] == {"id": "grok", "name": "Grok"}
    assert result["model_override"] == {"source": mo.NAMED, "instead_of": "sonnet"}
    assert prompts == []

    # MessageSession still works between the two chats on different providers.
    there = await orch.make_handler(lambda: "caller")(
        "message", {"session_id": row["id"], "message": "One more file", "request_id": "m1"}, ToolCtx())
    assert not there.is_error, there.text
    assert json.loads(there.text)["delivery_status"] == "queued"
    with get_db() as conn:
        conn.cursor().execute("UPDATE turns SET state='completed' WHERE session_id=%s", (row["id"],))
    back = await orch.make_handler(lambda: row["id"])(
        "message", {"session_id": "caller", "message": "Done", "request_id": "m2"}, ToolCtx())
    assert not back.is_error, back.text


@pytest.mark.parametrize("window, expected", [(272_000, 200_000), (1_000_000, 1_000_000)])
async def test_a_named_claude_model_keeps_the_senders_window_choice(chats, window, expected):
    """A GPT chat on its standard window that starts a chat on Claude gets
    Claude's standard window, not the CLI's 1M default: the user's "standard"
    choice carries across model families as it does for a Task worker."""
    db = chats[0]
    db.create_model_provider("codex", "Codex", "openai", "https://example.invalid/v1",
                             models=[{"id": "gpt-6-luna", "label": "GPT-6 Luna"}])
    sessions.create_session("gpt-caller", "agent", title="GPT caller", is_active=True,
                            provider_id="codex", model="prov:codex:gpt-6-luna", context_window=window)
    _turn("gpt-caller", "user", "start a new chat on opus for the review", profile="agent")
    outcome = await _start({**ARGS, "model": "opus"}, sender="gpt-caller")
    assert not outcome.is_error, outcome.text
    row = sessions.get_session(json.loads(outcome.text)["session_id"])
    assert (row["provider_id"], row["model"], row["context_window"]) == (None, "opus", expected)
    assert orch._start_turn(row["id"])["overrides"]["context_window"] == expected


async def test_an_unnamed_model_asks_and_a_denial_starts_nothing(chats):
    _, _, prompts, _ = chats
    _turn("caller", "user", "get a second opinion", profile="agent")
    before = len(sessions.get_sessions(limit=100))
    outcome = await _start({**ARGS, "model": "prov:grok:grok-4.5"})
    assert outcome.is_error and "declined" in outcome.text
    assert len(sessions.get_sessions(limit=100)) == before
    [prompt] = prompts
    assert prompt["description"] == "Start the chat “Review” on Grok 4.5 (Grok) instead of Sonnet?"
    assert prompt["skip_saved_rules"] is True


async def test_approval_starts_it_and_records_the_owner(chats):
    _, _, _, answer = chats
    _turn("caller", "user", "get a second opinion", profile="agent")
    answer["result"] = PermissionResultAllow(updated_input={})
    result = json.loads((await _start({**ARGS, "model": "prov:lane:astra"})).text)
    assert result["model_override"]["source"] == mo.APPROVED
    assert sessions.get_session(result["session_id"])["provider_id"] == "lane"


async def test_model_belongs_to_startsession_only(chats):
    _turn("caller", "user", "work", profile="agent")
    with pytest.raises(ValueError, match="only to StartSession"):
        orch._queue("caller", {"session_id": "x", "message": "hi", "request_id": "m", "model": "opus"}, "message")


# ---------------------------------------------------------------------------
# Which models fast mode applies to (inherited fast mode)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# A translated (ChatGPT/Codex-served) main keeps the requested model
# ---------------------------------------------------------------------------

async def _through_translated_main_hooks(tool_name, args, tmp_path):
    """``args`` after the PreToolUse hooks a translated main's session runs.

    The native leg runs the app's SDK hooks on fluid's HookBus, and both its
    JSON path and code mode apply a ``modify`` before the Task dispatcher.
    """
    from fluid.hooks.bus import PRE_TOOL_USE

    from app.core.hook_service import build_hooks_config
    from app.core.provider.sdk_hook_bridge import sdk_hooks_bus

    bus = sdk_hooks_bus(build_hooks_config(str(tmp_path), None, translated_main=True), str(tmp_path))
    decision = await bus.emit(PRE_TOOL_USE, {"name": tool_name, "input": dict(args)})
    assert decision.action != "deny"
    if decision.action == "modify" and decision.replacement_input is not None:
        return decision.replacement_input
    return args


@pytest.mark.parametrize("default, requested, provider, model_id", [
    # Cross-provider: the agent would run on Claude, the user asked for a lane model.
    ("sonnet", "prov:lane:sol", "lane", "sol"),
    # Same provider: the agent would run on lane's astra, the user asked for sol.
    ("prov:lane:astra", "prov:lane:sol", "lane", "sol"),
])
async def test_a_translated_main_starts_the_native_task_on_the_named_model(
    world, tmp_path, default, requested, provider, model_id,
):
    """Live ov6: a ChatGPT-served chat's Task(model=...) ran on the default.

    The translated-main PreToolUse hook stripped ``model`` from every
    ``Task`` call, so the worker silently started on the agent's default.
    """
    _, seen, prompts, _ = world
    subagent_default.write(default)
    _turn("parent", "user", f'Use the Task tool with model "{requested}"')
    args = await _through_translated_main_hooks(
        "Task", {"agent": "pinned", "prompt": "go", "mode": "sync", "model": requested}, tmp_path)
    assert args.get("model") == requested

    dispatch = td.make_fluid_dispatcher("parent", "caller", "lane")
    out = await dispatch(args, ToolCtx())
    payload = json.loads(out.text)
    assert payload["ok"], payload
    assert payload["model"] == model_id
    assert payload["provider"]["id"] == provider
    assert payload["model_override"]["source"] == mo.NAMED
    assert (seen[-1]["provider_id"], seen[-1]["model_id"]) == (provider, model_id)
    assert prompts == []


async def test_the_delegated_task_keeps_its_model_through_the_same_hooks(world, tmp_path):
    """The Claude Code leg's Task is ``mcp__builtins__Task``: never stripped."""
    _, seen, _, _ = world
    _turn("parent", "user", "run it on prov:lane:sol")
    args = await _through_translated_main_hooks(
        "mcp__builtins__Task", {"agent": "pinned", "model": "prov:lane:sol"}, tmp_path)
    payload = await _task(args)
    assert payload["ok"], payload
    assert (payload["model"], payload["provider"]["id"]) == ("sol", "lane")
    assert (seen[-1]["provider_id"], seen[-1]["model_id"]) == ("lane", "sol")

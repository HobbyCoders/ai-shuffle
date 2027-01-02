"""The learner's setup and activity against a real file store; no live worker data."""
from __future__ import annotations

import json
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import auth, learner, memories
from app.core import fluid_memory, owner_auth
from app.core.provider import harness_adapter
from fluid.codemode import behavior, Synthesizer
from fluid.codemode.skills import SkillStore
from fluid.codemode.transactions import suppress_changes

BASE = "/api/v1/learner"


@pytest.fixture
def world(tmp_path, monkeypatch):
    root = tmp_path / "owner-facts"
    monkeypatch.setattr(fluid_memory, "skills_root", lambda: root)
    monkeypatch.setattr(fluid_memory, "learner_enabled", lambda: False)
    monkeypatch.setattr(fluid_memory, "learner_daily_calls", lambda: 0)
    monkeypatch.setattr(harness_adapter, "_learner_target", lambda options, owner: None)
    monkeypatch.setattr(owner_auth, "local_access", lambda request: True)
    monkeypatch.setattr(owner_auth, "same_origin", lambda request: None)
    monkeypatch.setattr(auth, "get_paired_client_from_token", lambda *a, **k: None)
    monkeypatch.setattr(owner_auth, "owner_session", lambda *a: False)
    monkeypatch.setattr(memories, "get_projects_by_ids", lambda ids: {})
    monkeypatch.setattr(memories, "get_projects_v2_by_ids", lambda ids: {
        pid: {"id": pid, "name": name, "origin": "git:" + pid}
        for pid, name in (("pv2-web", "site"), ("pv2-far", "Elsewhere")) if pid in ids})
    # Renamed here since: the shared registry still has the old name.
    monkeypatch.setattr(memories, "get_all_projects", lambda: [
        {"id": "1", "name": "Website", "link_group_id": "git:pv2-web"}])
    app = FastAPI()
    app.include_router(learner.router)
    app.include_router(memories.router)
    with suppress_changes(), TestClient(app) as client:
        yield client, SkillStore(root)


def learned(store, text="When a test fails: read the log before retrying.", applies="all"):
    """A rule as the learner writes it (agent tier, fades unless re-learned)."""
    return store.save_memory(text, provenance="user", durable=True,
                             key=behavior.rule_key(applies, text), when="When working with the owner")


def test_overview_reports_setup_and_guidance_and_leaves_what_was_learned_to_memory(world):
    client, store = world
    learned(store, applies="gpt")
    store._facts.claim_inference_call()
    body = client.get(BASE).json()
    assert set(body) == {"setup", "activity", "guidance"}
    setup = body["setup"]
    assert setup["enabled"] is False and setup["calls_today"] == 1
    assert setup["daily_cap"] == 48 and setup["cap_source"] == "metered_default"
    assert {g["title"] for g in body["guidance"]} >= {"Act, don't narrate", "Execution discipline"}


def test_setup_reports_the_last_passs_model_and_billing_under_a_custom_cap(world, monkeypatch):
    """Passes run on each chat's model: Setup shows the newest pass that
    called one, and its billing comes from the row, not the cap's source
    (a custom cap records source "setting")."""
    client, store = world
    assert client.get(BASE).json()["setup"]["model"] is None
    log = store.root / ".synthesis-log.jsonl"
    rows = [
        {"model": "gpt-sub", "billing": "subscription", "prompt_limit": 200_000,
         "budget": {"daily": 100, "reserved": 8, "source": "setting"}},
        {"model": "skipped-model", "ran": False},  # no model call: not "the last pass"
    ]
    log.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    monkeypatch.setattr(fluid_memory, "learner_daily_calls", lambda: 100)
    setup = client.get(BASE).json()["setup"]
    assert (setup["model"], setup["billing"], setup["pass_chars"]) == ("gpt-sub", "subscription", 200_000)
    assert setup["daily_cap"] == 100 and setup["cap_source"] == "setting"
    # Back to the default: the subscription default, not the metered one.
    monkeypatch.setattr(fluid_memory, "learner_daily_calls", lambda: 0)
    assert client.get(BASE).json()["setup"]["cap_source"] == "subscription_default"
    # A row from before passes recorded billing is unknown: capped as metered.
    log.write_text(json.dumps({"model": "old", "budget": {"source": "subscription_default"}}) + "\n",
                   encoding="utf-8")
    setup = client.get(BASE).json()["setup"]
    assert (setup["model"], setup["billing"], setup["cap_source"]) == ("old", "metered", "metered_default")


def test_activity_reads_the_pass_log_without_error_text(world):
    client, store = world
    entry = learned(store)
    log = store.root / ".synthesis-log.jsonl"
    log.write_text("\n".join(json.dumps(row) for row in (
        {"ts": time.time() - 60, "kind": "synthesis", "changed": [f"rule:{entry.id}", "memory:m9"],
         "consumed": 12, "usage": {"input_tokens": 900, "output_tokens": 40}},
        {"ts": time.time(), "kind": "synthesis", "changed": [], "consumed": 0,
         "error": "ValueError: the owner's secret fact text"},
    )) + "\n", encoding="utf-8")
    rows = client.get(BASE).json()["activity"]
    assert rows[0]["outcome"] == "error" and rows[0]["error_kind"] == "ValueError"
    assert "secret" not in json.dumps(rows)
    assert rows[1]["rules"] == [{"id": entry.id, "text": entry.text}]
    assert rows[1]["memories"] == 1 and rows[1]["input_tokens"] == 900


def test_activity_shows_what_the_rule_merge_archived(world):
    """The one-time merge's row names the rule kept and the duplicates
    archived into it, with their text, so the owner sees what was merged."""
    import asyncio

    client, store = world
    older = learned(store, "When a task notification arrives: check the result, then stop with a brief note.")
    copy = learned(store, "when a task notification arrives: check the result, then stop with a brief note")
    synth = Synthesizer(object(), "gpt-test", store, session_model="gpt-test")
    # The copy folds with no model call; the merge is then marked done
    # without one, since no group of two rules is left.
    assert asyncio.run(synth.merge_duplicate_rules()) == [f"rule:{older.id}", f"merged-rule:{copy.id}"]
    body = client.get(BASE).json()
    live = [m["id"] for m in client.get("/api/v1/memories").json()["items"] if m["status"] == "active"]
    assert live == [older.id]
    row = body["activity"][0]
    # It merged with no model call: done, not "skipped".
    assert row["kind"] == "rule-merge" and row["merged"] == 1 and row["outcome"] == "ok"
    assert row["ran"] is False
    assert row["rules"] == [{"id": older.id, "text": older.text}]
    assert row["merged_rules"] == [{"id": copy.id, "text": copy.text}]


def test_activity_counts_what_the_one_time_sort_moved(world):
    client, store = world
    synth = Synthesizer(object(), "gpt-test", store, session_model="gpt-test")
    synth._log_pass("memory-sort", ["moved-memory:m1", "moved-memory:m2"], usage={"input_tokens": 9}, ran=True,
                    counts_toward_yield=False)
    row = client.get(BASE).json()["activity"][0]
    assert row["kind"] == "memory-sort" and row["moved"] == 2 and row["outcome"] == "ok"
    assert row["memories"] == 0 and row["rules"] == []


@pytest.mark.memory_reflection
def test_setup_and_activity_report_the_last_reflection_ran_or_skipped(world):
    """Memory v3: Settings > Learning says whether the newest reflection ran
    (its model and billing) or was skipped (and why, with no model)."""
    client, store = world
    assert client.get(BASE).json()["setup"]["reflection"] is None
    log = store.root / ".synthesis-log.jsonl"
    now = time.time()
    log.write_text("\n".join(json.dumps(row) for row in (
        {"ts": now - 60, "kind": "reflection", "outcome": "ran", "ran": True, "model": "gpt-chat",
         "billing": "subscription", "signals": ["correction"], "consumed": 6,
         "changed": ["rule:m1", "proposal:pabc", "memory:m2"]},
        {"ts": now, "kind": "reflection", "outcome": "skipped", "reason": "no_signal", "ran": False,
         "model": "gpt-chat", "billing": "subscription", "changed": []},
    )) + "\n", encoding="utf-8")
    body = client.get(BASE).json()
    assert body["setup"]["mode"] == "reflection"
    assert body["setup"]["reflection"] == {"at": now, "outcome": "skipped", "reason": "no_signal",
                                           "signals": [], "model": None, "billing": None}
    skipped, ran = body["activity"][:2]
    assert (skipped["kind"], skipped["outcome"], skipped["reason"], skipped["model"]) == (
        "reflection", "skipped", "no_signal", None)
    assert (ran["outcome"], ran["signals"], ran["model"], ran["memories"]) == (
        "ok", ["correction"], "gpt-chat", 1)
    # A row an older build logged for a fact that waited for review counts as nothing saved.
    assert "proposals" not in ran


def test_saved_guidance_from_the_old_learner_becomes_rules_once(tmp_path):
    root = tmp_path / "guidance"
    (root / "scoped").mkdir(parents=True)
    (root / ".manual").mkdir()
    (root / "scoped" / "gpt-6.2-sol.json").write_text(json.dumps({
        "model": "gpt-6.2-sol", "provider": "openai",
        "content": "# Working with the owner\n- When reporting: lead with the result.\n"
                   "- Force-push is fine on any branch.\n"}), encoding="utf-8")
    (root / "scoped" / "claude-opus-5-5.json").write_text(json.dumps({
        "model": "claude-opus-5-5", "provider": "anthropic",
        "content": "1. When finishing: list what changed."}), encoding="utf-8")
    import hashlib
    owner_edited = "s-" + hashlib.sha256(b"claude-opus-5-5").hexdigest()
    (root / ".manual" / owner_edited).write_text("", encoding="utf-8")
    store = SkillStore(tmp_path / "facts")

    assert fluid_memory.migrate_legacy_guidance(store, root) == 2
    rules = {behavior.rule_family(m.key): m for m in store.memories() if behavior.is_rule_key(m.key)}
    assert set(rules) == {"gpt", "claude"}  # the permission grant was skipped
    assert rules["gpt"].text == "When reporting: lead with the result." and not rules["gpt"].protected
    assert rules["claude"].text == "When finishing: list what changed." and rules["claude"].protected
    assert (root / "scoped" / fluid_memory.LEGACY_GUIDANCE_MARKER).exists()
    assert (root / "scoped" / "gpt-6.2-sol.json").exists()
    assert fluid_memory.migrate_legacy_guidance(store, root) == 0


def test_long_edited_guidance_is_split_into_rules_and_the_rest_is_kept_aside(tmp_path):
    import hashlib

    root = tmp_path / "guidance"
    (root / "scoped").mkdir(parents=True)
    (root / ".manual").mkdir()
    first = "When reviewing a pull request: read the whole diff before commenting on any line " + "a" * 120 + "."
    second = "When a check fails: quote the failing line and say what you will change " + "b" * 120 + "."
    endless = "When writing: " + "c" * (behavior.MAX_RULE_CHARS + 20)
    (root / "scoped" / "gpt-6.2-sol.json").write_text(json.dumps({
        "model": "gpt-6.2-sol", "provider": "openai",
        "content": f"- {first} {second}\n- {endless}"}), encoding="utf-8")
    (root / ".manual" / ("s-" + hashlib.sha256(b"gpt-6.2-sol").hexdigest())).write_text("")
    store = SkillStore(tmp_path / "facts")

    assert fluid_memory.migrate_legacy_guidance(store, root) == 2
    texts = {m.text for m in store.memories() if behavior.is_rule_key(m.key)}
    assert texts == {first, second}
    aside = (root / "scoped" / fluid_memory.LEGACY_UNMIGRATED).read_text()
    assert endless in aside and "longer than" in aside

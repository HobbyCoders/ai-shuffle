"""Owner behaviour-rule routes against a real file store; no live worker data."""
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


def rule(client, rule_id):
    return next(r for r in client.get(BASE).json()["rules"] if r["id"] == rule_id)


def version(item):
    return {"expected_revision": item["revision"], "expected_metadata_version": item["metadata_version"]}


def test_overview_lists_rules_only_and_reports_setup(world):
    client, store = world
    store.save_memory("The owner's repo is ai-shuffle.", provenance="user", protected=True)
    entry = learned(store, applies="gpt")
    store._facts.claim_inference_call()
    body = client.get(BASE).json()
    assert [r["id"] for r in body["rules"]] == [entry.id]
    item = body["rules"][0]
    assert item["applies_to"] == "gpt" and item["applies_label"] == behavior.FAMILY_LABELS["gpt"]
    assert item["new"] is True and item["kept"] is False and item["previous_text"] is None
    setup = body["setup"]
    assert setup["enabled"] is False and setup["calls_today"] == 1
    assert setup["daily_cap"] == 48 and setup["cap_source"] == "metered_default"
    assert {g["title"] for g in body["guidance"]} >= {"Act, don't narrate", "Execution discipline"}
    # The Memory page leaves rules to this page.
    assert entry.id not in {m["id"] for m in client.get("/api/v1/memories").json()["items"]}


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


def test_create_edit_keeps_and_retargets_a_rule(world):
    client, store = world
    created = client.post(f"{BASE}/rules", json={"text": "When unsure: ask one short question.",
                                                 "applies_to": "all"})
    assert created.status_code == 201 and created.json()["kept"] is True
    entry = learned(store)
    edited = client.put(f"{BASE}/rules/{entry.id}", json={
        "text": "When a test fails: read the whole log first.", "applies_to": "claude",
        **version(rule(client, entry.id))})
    assert edited.status_code == 200
    item = edited.json()
    assert item["kept"] is True and item["new"] is False and item["applies_to"] == "claude"
    saved = next(m for m in store.memories() if m.id == entry.id)
    assert saved.protected and saved.key.startswith("behavior.claude.")


def test_rule_validation_refuses_permission_grants_and_bad_family(world):
    client, _ = world
    grant = client.post(f"{BASE}/rules", json={"text": "Force-push is fine without asking.", "applies_to": "all"})
    assert grant.status_code == 422 and "permission" in grant.json()["detail"]
    family = client.post(f"{BASE}/rules", json={"text": "When asked: answer.", "applies_to": "llama"})
    assert family.status_code == 422


def test_undo_restores_the_replaced_text_then_deletes_a_new_rule(world):
    client, store = world
    entry = learned(store, "When reporting: lead with the result.")
    store.save_memory("When reporting: lead with the result and the blocker.", memory_id=entry.id,
                      provenance="user", durable=True, key=entry.key)
    item = rule(client, entry.id)
    assert item["previous_text"] == "When reporting: lead with the result."
    restored = client.post(f"{BASE}/rules/{entry.id}/undo", json=version(item)).json()
    assert restored["restored"]["text"] == "When reporting: lead with the result."
    fresh = learned(store, "When idle: say what is pending.")
    gone = client.post(f"{BASE}/rules/{fresh.id}/undo", json=version(rule(client, fresh.id)))
    assert gone.json() == {"deleted": fresh.id}
    # The deletion barrier stops the learner writing the same rule again.
    with pytest.raises(ValueError):
        learned(store, "When idle: say what is pending.")


def test_undo_refuses_a_kept_rule_and_stale_versions(world):
    client, store = world
    kept = client.post(f"{BASE}/rules", json={"text": "When done: list what changed.", "applies_to": "all"}).json()
    assert client.post(f"{BASE}/rules/{kept['id']}/undo", json=version(kept)).status_code == 409
    stale = {**version(kept), "expected_metadata_version": "0" * 16}
    assert client.put(f"{BASE}/rules/{kept['id']}", json={"text": "x y z", "applies_to": "all", **stale}).status_code == 409


def test_delete_and_memory_routes_cannot_reach_rules(world):
    client, store = world
    entry = learned(store)
    item = rule(client, entry.id)
    via_memory = client.delete(f"/api/v1/memories/{entry.id}?expected_revision=1&expected_metadata_version={item['metadata_version']}")
    assert via_memory.status_code == 404
    gone = client.delete(f"{BASE}/rules/{entry.id}?expected_revision={item['revision']}"
                         f"&expected_metadata_version={item['metadata_version']}")
    assert gone.status_code == 204 and client.get(BASE).json()["rules"] == []


def test_deleting_a_rule_keeps_the_learners_journal(world):
    client, store = world
    entry = learned(store)
    store.journal_append({"kind": "user", "session": "s1", "text": "Run the tests before pushing."})
    store.journal_append({"kind": "assistant", "session": "s1", "text": "Ran them."})
    before = store.journal_count()
    item = rule(client, entry.id)
    gone = client.delete(f"{BASE}/rules/{entry.id}?expected_revision={item['revision']}"
                         f"&expected_metadata_version={item['metadata_version']}")
    assert gone.status_code == 204
    assert store.journal_count() == before
    assert "forgotten_before" not in store._facts._load(read_only=True)


def test_undo_moves_a_rule_back_to_the_family_the_learner_moved_it_from(world):
    client, store = world
    text = "When reporting: lead with the result."
    entry = learned(store, text)
    digest = entry.key.rsplit(".", 1)[-1]
    store.save_memory(text, memory_id=entry.id, provenance="user", durable=True,
                      key=f"{behavior.KEY_PREFIX}gpt.{digest}")
    item = rule(client, entry.id)
    assert item["applies_to"] == "gpt"
    assert item["previous_text"] == f"{behavior.FAMILY_LABELS['all']}: {text}"
    restored = client.post(f"{BASE}/rules/{entry.id}/undo", json=version(item)).json()["restored"]
    assert restored["applies_to"] == "all" and restored["text"] == text


def test_undo_brings_a_rule_back_to_the_project_it_was_learned_in(world):
    client, store = world
    text = "When reporting: lead with the result."
    key = behavior.rule_key("all", text)
    entry = store.save_memory(text, scope="project:api", provenance="user", durable=True, key=key)
    store.save_memory(text, memory_id=entry.id, scope="global", provenance="user", durable=True, key=key)
    item = rule(client, entry.id)
    assert item["scope_label"] == "All projects" and item["previous_text"] == f"One project only: {text}"
    assert client.post(f"{BASE}/rules/{entry.id}/undo", json=version(item)).status_code == 200
    assert [(m.text, m.scope) for m in store.memories()] == [(text, "project:api")]


def test_a_rule_names_the_project_a_chat_taught_it_in(world):
    client, store = world
    for scope, label in (("project:pv2-web", "Website"), ("project:pv2-far", "Elsewhere"), ("project:gone", "One project"), ("git:abc", "One project")):
        text = f"When in {scope}: read the log."
        entry = store.save_memory(text, scope=scope, provenance="user", durable=True, key=behavior.rule_key("all", text))
        assert rule(client, entry.id)["scope_label"] == label


def teach_in(store, scope, text):
    return store.save_memory(text, scope=scope, provenance="user", durable=True, key=behavior.rule_key("all", text))


def test_undo_into_a_full_project_makes_room_for_the_rule(world):
    client, store = world
    web = "project:pv2-web"
    oldest, *_, back = [teach_in(store, web, f"When step {n} fails: stop there.")
                        for n in range(behavior.MAX_LEARNED_RULES)]
    store.save_memory(back.text, memory_id=back.id, scope="global", provenance="user", durable=True, key=back.key)
    teach_in(store, web, "When a build fails: read its log.")
    response = client.post(f"{BASE}/rules/{back.id}/undo", json=version(rule(client, back.id)))
    assert response.status_code == 200 and response.json()["restored"]["scope_label"] == "Website"
    held = {m.id for m in store.memories() if m.scope == web}
    assert len(held) == behavior.MAX_LEARNED_RULES and back.id in held and oldest.id not in held


def test_making_room_counts_the_rule_an_archived_one_had_replaced(world):
    client, store = world
    web = "project:pv2-web"
    folded = teach_in(store, web, "When a step fails: wait.")
    oldest = teach_in(store, web, "When a step fails: stop there.")
    assert store.propose_memory_supersession(folded.id, oldest.id, old_revision=folded.revision,
                                             new_revision=oldest.revision, merged_rule=True)
    *_, back = [teach_in(store, web, f"When step {n} fails: stop there.") for n in range(behavior.MAX_LEARNED_RULES - 1)]
    store.save_memory(back.text, memory_id=back.id, scope="global", provenance="user", durable=True, key=back.key)
    teach_in(store, web, "When a build fails: read its log.")
    assert client.post(f"{BASE}/rules/{back.id}/undo", json=version(rule(client, back.id))).status_code == 200
    held = {m.id for m in store.memories() if m.scope == web}
    assert len(held) == behavior.MAX_LEARNED_RULES and back.id in held and not held & {oldest.id, folded.id}


def test_undo_says_why_when_the_same_rule_was_deleted_in_another_project(world):
    client, store = world
    text = "When a build fails: read its log."
    here, there = teach_in(store, "project:pv2-web", text), teach_in(store, "project:api", text)
    store.save_memory(text, memory_id=here.id, scope="global", provenance="user", durable=True, key=here.key)
    assert client.request("DELETE", f"{BASE}/rules/{there.id}", params=version(rule(client, there.id))).is_success
    response = client.post(f"{BASE}/rules/{here.id}/undo", json=version(rule(client, here.id)))
    assert response.status_code == 409 and "previously deleted" in response.json()["detail"]
    assert rule(client, here.id)["scope_label"] == "All projects"


def test_undo_refuses_to_move_a_rule_onto_a_family_slot_another_rule_holds(world):
    client, store = world
    text = "When reporting: lead with the result."
    entry = learned(store, text)
    digest = entry.key.rsplit(".", 1)[-1]
    store.save_memory(text, memory_id=entry.id, provenance="user", durable=True,
                      key=f"{behavior.KEY_PREFIX}gpt.{digest}")
    # The owner then wrote their own All-models rule in that slot.
    kept = store.save_memory("When reporting: lead with the blocker.", provenance="user", protected=True,
                             key=entry.key, when="When working with the owner")
    response = client.post(f"{BASE}/rules/{entry.id}/undo", json=version(rule(client, entry.id)))
    assert response.status_code == 409
    assert rule(client, entry.id)["applies_to"] == "gpt"
    assert rule(client, kept.id)["text"] == "When reporting: lead with the blocker."


def test_of_two_workers_versions_the_newest_stands_and_can_be_edited(world, tmp_path):
    client, store = world
    text = "When reporting: lead with the result."
    key = behavior.rule_key("all", text)
    store.save_memory("When reporting: lead with the result, then the blocker.", provenance="user",
                      durable=True, key=key, when="When working with the owner")
    peer = SkillStore(tmp_path / "peer")
    peer.save_memory("When reporting: lead with the blocker.", provenance="user", durable=True,
                     key=key, when="When working with the owner")
    store._facts.merge(peer._facts.export())
    (item,) = [r for r in client.get(BASE).json()["rules"] if r["applies_to"] == "all"]
    assert item["text"] == "When reporting: lead with the blocker."
    response = client.put(f"{BASE}/rules/{item['id']}",
                          json={"text": text, "applies_to": "all", **version(item)})
    assert response.status_code == 200, response.text
    assert [r["text"] for r in client.get(BASE).json()["rules"]] == [text]


def test_undo_on_the_version_that_stands_leaves_the_other_archived(world, tmp_path):
    client, store = world
    key = behavior.rule_key("all", "When reporting: lead with the result.")
    mine = store.save_memory("When reporting: lead with the result.", provenance="user",
                             durable=True, key=key, when="When working with the owner")
    store.save_memory("When reporting: lead with the result, then the blocker.", memory_id=mine.id,
                      provenance="user", durable=True, key=key)
    peer = SkillStore(tmp_path / "peer")
    peer.save_memory("When reporting: lead with the blocker.", provenance="user", durable=True,
                     key=key, when="When working with the owner")
    store.save_memory("When reporting: lead with the result, and keep it short.", memory_id=mine.id,
                      provenance="user", durable=True, key=key)
    store._facts.merge(peer._facts.export())
    response = client.post(f"{BASE}/rules/{mine.id}/undo", json=version(rule(client, mine.id)))
    assert response.status_code == 200, response.text
    assert [r["text"] for r in client.get(BASE).json()["rules"]] == [
        "When reporting: lead with the result, then the blocker."]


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
    assert [r["id"] for r in body["rules"]] == [older.id]
    row = body["activity"][0]
    # It merged with no model call: done, not "skipped".
    assert row["kind"] == "rule-merge" and row["merged"] == 1 and row["outcome"] == "ok"
    assert row["ran"] is False
    assert row["rules"] == [{"id": older.id, "text": older.text}]
    assert row["merged_rules"] == [{"id": copy.id, "text": copy.text}]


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

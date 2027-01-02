"""What the learner picked up, on the one memory API: listed, edited, undone
and deleted like any memory. A real file store; no live worker data."""
from __future__ import annotations

import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import auth, memories
from app.core import fluid_memory, owner_auth
from fluid.codemode import behavior, facts
from fluid.codemode.skills import SkillStore
from fluid.codemode.transactions import suppress_changes

MEMORIES = "/api/v1/memories"


@pytest.fixture
def world(tmp_path, monkeypatch):
    root = tmp_path / "owner-facts"
    monkeypatch.setattr(fluid_memory, "skills_root", lambda: root)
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
    app.include_router(memories.router)
    with suppress_changes(), TestClient(app) as client:
        yield client, SkillStore(root)


def learned(store, text="When a test fails: read the log before retrying.", applies="all"):
    """A rule as the learner writes it (agent tier, fades unless re-learned)."""
    return store.save_memory(text, provenance="user", durable=True, automatic=True,
                             key=behavior.rule_key(applies, text), when="When working with the owner")


def rule(client, rule_id):
    return next(r for r in client.get(MEMORIES).json()["items"] if r["id"] == rule_id)


def active(client):
    return [m for m in client.get(MEMORIES).json()["items"] if m["status"] == "active"]


def undo(client, item):
    return client.post(f"{MEMORIES}/{item['id']}/undo", json=version(item))


def version(item):
    return {"expected_revision": item["revision"], "expected_metadata_version": item["metadata_version"]}


def test_create_edit_keeps_and_retargets_a_rule(world):
    client, store = world
    created = client.post(MEMORIES, json={"text": "When unsure: ask one short question.",
                                                 "applies_to": "all"})
    assert created.status_code == 201 and created.json()["tier"] == "user"
    entry = learned(store)
    edited = client.put(f"{MEMORIES}/{entry.id}", json={
        "text": "When a test fails: read the whole log first.", "applies_to": "claude", "when": None,
        **version(rule(client, entry.id))})
    assert edited.status_code == 200
    item = edited.json()
    assert item["tier"] == "user" and item["new"] is False and item["rule"]["applies_to"] == "claude"
    saved = next(m for m in store.memories() if m.id == entry.id)
    assert saved.protected and saved.key.startswith("behavior.claude.")


def test_rule_validation_refuses_permission_grants_and_bad_family(world):
    client, _ = world
    grant = client.post(MEMORIES, json={"text": "Force-push is fine without asking.", "applies_to": "all"})
    assert grant.status_code == 422 and "without asking" in grant.json()["detail"]
    family = client.post(MEMORIES, json={"text": "When asked: answer.", "applies_to": "llama"})
    assert family.status_code == 422


def test_undo_restores_the_replaced_text_then_deletes_a_new_rule(world):
    client, store = world
    entry = learned(store, "When reporting: lead with the result.")
    store.save_memory("When reporting: lead with the result and the blocker.", memory_id=entry.id, expected_revision=entry.revision,
                      provenance="user", durable=True, automatic=True, key=entry.key)
    item = rule(client, entry.id)
    assert item["previous_text"] == "When reporting: lead with the result."
    restored = client.post(f"{MEMORIES}/{entry.id}/undo", json=version(item)).json()
    assert restored["restored"]["text"] == "When reporting: lead with the result."
    fresh = learned(store, "When idle: say what is pending.")
    gone = client.post(f"{MEMORIES}/{fresh.id}/undo", json=version(rule(client, fresh.id)))
    assert gone.json() == {"deleted": fresh.id}
    # The deletion barrier stops the learner writing the same rule again.
    with pytest.raises(ValueError):
        learned(store, "When idle: say what is pending.")


def test_undo_refuses_a_kept_rule_and_stale_versions(world):
    client, store = world
    kept = client.post(MEMORIES, json={"text": "When done: list what changed.", "applies_to": "all"}).json()
    assert client.post(f"{MEMORIES}/{kept['id']}/undo", json=version(kept)).status_code == 409
    stale = {**version(kept), "expected_metadata_version": "0" * 16}
    assert client.put(f"{MEMORIES}/{kept['id']}", json={"text": "x y z", "when": None, **stale}).status_code == 409


def test_deleting_a_rule_keeps_the_learners_journal(world):
    client, store = world
    entry = learned(store)
    store.journal_append({"kind": "user", "session": "s1", "text": "Run the tests before pushing."})
    store.journal_append({"kind": "assistant", "session": "s1", "text": "Ran them."})
    before = store.journal_count()
    item = rule(client, entry.id)
    gone = client.delete(f"{MEMORIES}/{entry.id}?expected_revision={item['revision']}"
                         f"&expected_metadata_version={item['metadata_version']}")
    assert gone.status_code == 204
    assert store.journal_count() == before
    assert "forgotten_before" not in store._facts._load(read_only=True)


def test_undo_moves_a_rule_back_to_the_family_the_learner_moved_it_from(world):
    client, store = world
    text = "When reporting: lead with the result."
    entry = learned(store, text)
    digest = entry.key.rsplit(".", 1)[-1]
    store.save_memory(text, memory_id=entry.id, expected_revision=entry.revision, provenance="user", durable=True, automatic=True,
                      key=f"{behavior.KEY_PREFIX}gpt.{digest}")
    item = rule(client, entry.id)
    assert item["rule"]["applies_to"] == "gpt"
    assert item["previous_text"] == f"{behavior.FAMILY_LABELS['all']}: {text}"
    restored = client.post(f"{MEMORIES}/{entry.id}/undo", json=version(item)).json()["restored"]
    assert restored["rule"]["applies_to"] == "all" and restored["text"] == text


def test_undo_brings_a_rule_back_to_the_project_it_was_learned_in(world):
    client, store = world
    text = "When reporting: lead with the result."
    key = behavior.rule_key("all", text)
    entry = store.save_memory(text, scope="project:api", provenance="user", durable=True, automatic=True, key=key)
    store.save_memory(text, memory_id=entry.id, expected_revision=entry.revision, scope="global", provenance="user", durable=True, automatic=True, key=key)
    item = rule(client, entry.id)
    assert item["scope_label"] == "All projects" and item["previous_text"] == f"Other project: {text}"
    assert client.post(f"{MEMORIES}/{entry.id}/undo", json=version(item)).status_code == 200
    assert [(m.text, m.scope) for m in store.memories()] == [(text, "project:api")]


def test_a_rule_names_the_project_a_chat_taught_it_in(world):
    client, store = world
    for scope, label in (("project:pv2-web", "Website"), ("project:pv2-far", "Elsewhere"), ("project:gone", "Other project"), ("git:abc", "Other project")):
        text = f"When in {scope}: read the log."
        entry = store.save_memory(text, scope=scope, provenance="user", durable=True, automatic=True, key=behavior.rule_key("all", text))
        assert rule(client, entry.id)["scope_label"] == label


def teach_in(store, scope, text):
    return store.save_memory(text, scope=scope, provenance="user", durable=True, automatic=True, key=behavior.rule_key("all", text))


def test_undo_into_a_full_project_makes_room_for_the_rule(world):
    client, store = world
    web = "project:pv2-web"
    oldest, *_, back = [teach_in(store, web, f"When step {n} fails: stop there.")
                        for n in range(behavior.MAX_LEARNED_RULES)]
    store.save_memory(back.text, memory_id=back.id, expected_revision=back.revision, scope="global", provenance="user", durable=True, automatic=True, key=back.key)
    teach_in(store, web, "When a build fails: read its log.")
    response = client.post(f"{MEMORIES}/{back.id}/undo", json=version(rule(client, back.id)))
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
    store.save_memory(back.text, memory_id=back.id, expected_revision=back.revision, scope="global", provenance="user", durable=True, automatic=True, key=back.key)
    teach_in(store, web, "When a build fails: read its log.")
    assert client.post(f"{MEMORIES}/{back.id}/undo", json=version(rule(client, back.id))).status_code == 200
    held = {m.id for m in store.memories() if m.scope == web}
    assert len(held) == behavior.MAX_LEARNED_RULES and back.id in held and not held & {oldest.id, folded.id}


def test_undo_says_why_when_the_same_rule_was_deleted_in_another_project(world):
    client, store = world
    text = "When a build fails: read its log."
    here, there = teach_in(store, "project:pv2-web", text), teach_in(store, "project:api", text)
    store.save_memory(text, memory_id=here.id, expected_revision=here.revision, scope="global", provenance="user", durable=True, automatic=True, key=here.key)
    assert client.request("DELETE", f"{MEMORIES}/{there.id}", params=version(rule(client, there.id))).is_success
    response = client.post(f"{MEMORIES}/{here.id}/undo", json=version(rule(client, here.id)))
    assert response.status_code == 409 and "previously deleted" in response.json()["detail"]
    assert rule(client, here.id)["scope_label"] == "All projects"


def test_undo_refuses_to_move_a_rule_onto_a_family_slot_another_rule_holds(world):
    client, store = world
    text = "When reporting: lead with the result."
    entry = learned(store, text)
    digest = entry.key.rsplit(".", 1)[-1]
    store.save_memory(text, memory_id=entry.id, expected_revision=entry.revision, provenance="user", durable=True, automatic=True,
                      key=f"{behavior.KEY_PREFIX}gpt.{digest}")
    # The owner then wrote their own All-models rule in that slot.
    kept = store.save_memory("When reporting: lead with the blocker.", provenance="user", protected=True,
                             key=entry.key, when="When working with the owner")
    response = client.post(f"{MEMORIES}/{entry.id}/undo", json=version(rule(client, entry.id)))
    assert response.status_code == 409
    assert rule(client, entry.id)["rule"]["applies_to"] == "gpt"
    assert rule(client, kept.id)["text"] == "When reporting: lead with the blocker."


def test_of_two_workers_versions_the_newest_stands_and_can_be_edited(world, tmp_path):
    client, store = world
    text = "When reporting: lead with the result."
    key = behavior.rule_key("all", text)
    store.save_memory("When reporting: lead with the result, then the blocker.", provenance="user",
                      durable=True, key=key, when="When working with the owner")
    peer = SkillStore(tmp_path / "peer")
    peer.save_memory("When reporting: lead with the blocker.", provenance="user", durable=True, automatic=True,
                     key=key, when="When working with the owner")
    store._facts.merge(peer._facts.export())
    (item,) = [r for r in active(client) if r["rule"]["applies_to"] == "all"]
    assert item["text"] == "When reporting: lead with the blocker."
    response = client.put(f"{MEMORIES}/{item['id']}",
                          json={"text": text, "when": None, "applies_to": "all", **version(item)})
    assert response.status_code == 200, response.text
    assert [r["text"] for r in active(client)] == [text]


def test_undo_on_the_version_that_stands_leaves_the_other_archived(world, tmp_path):
    client, store = world
    key = behavior.rule_key("all", "When reporting: lead with the result.")
    mine = store.save_memory("When reporting: lead with the result.", provenance="user",
                             durable=True, key=key, when="When working with the owner")
    then = store.save_memory("When reporting: lead with the result, then the blocker.", memory_id=mine.id, expected_revision=mine.revision,
                      provenance="user", durable=True, automatic=True, key=key)
    peer = SkillStore(tmp_path / "peer")
    peer.save_memory("When reporting: lead with the blocker.", provenance="user", durable=True, automatic=True,
                     key=key, when="When working with the owner")
    store.save_memory("When reporting: lead with the result, and keep it short.", memory_id=mine.id, expected_revision=then.revision,
                      provenance="user", durable=True, automatic=True, key=key)
    store._facts.merge(peer._facts.export())
    response = client.post(f"{MEMORIES}/{mine.id}/undo", json=version(rule(client, mine.id)))
    assert response.status_code == 200, response.text
    assert [r["text"] for r in active(client)] == [
        "When reporting: lead with the result, then the blocker."]


def test_everything_remembered_is_one_list_that_says_where_it_came_from(world):
    client, store = world
    said = store.save_memory("The owner's repo is ai-shuffle.", provenance="user", protected=True)
    told = store.save_memory("The build needs Node 22.", durable=True)
    picked_up = store.save_memory("The site deploys from main.", durable=True, automatic=True)
    lesson = learned(store, applies="gpt")
    rows = {m["id"]: m for m in client.get(MEMORIES).json()["items"]}
    assert {i: (m["tier"], m["new"]) for i, m in rows.items()} == {
        said.id: ("user", False), told.id: ("agent", False), picked_up.id: ("learned", True), lesson.id: ("learned", True)}
    assert rows[lesson.id]["rule"] == {"applies_to": "gpt", "applies_label": behavior.FAMILY_LABELS["gpt"]}
    assert rows[lesson.id]["when"] is None and rows[told.id]["rule"] is None


def test_what_was_learned_stops_being_new_and_undoable(world, monkeypatch):
    client, store = world
    item = rule(client, learned(store).id)
    later = time.time() + memories.NEW_FOR_SECONDS + 60
    monkeypatch.setattr(memories.time, "time", lambda: later)
    assert rule(client, item["id"])["new"] is False
    assert undo(client, item).status_code == 409


def test_undo_works_on_a_learned_fact_that_is_no_rule(world):
    client, store = world
    fact = store.save_memory("The site deploys from main.", durable=True, automatic=True, when="When deploying the site")
    store.save_memory("The site deploys from release.", memory_id=fact.id, expected_revision=fact.revision,
                      durable=True, automatic=True, when="When deploying")
    item = rule(client, fact.id)
    assert item["new"] and item["previous_text"] == "The site deploys from main."
    back = undo(client, item).json()["restored"]
    assert (back["text"], back["when"], back["tier"]) == ("The site deploys from main.", "When deploying the site", "learned")
    # His Undo is not news: it offers nothing back, least of all the words he refused.
    assert back["new"] is False and back["previous_text"] is None and undo(client, back).status_code == 409
    only = store.save_memory("The cache lives in tmp.", durable=True, automatic=True)
    assert undo(client, rule(client, only.id)).json() == {"deleted": only.id}
    with pytest.raises(ValueError):
        store.save_memory("The cache lives in tmp.", durable=True, automatic=True)


def test_what_an_agent_or_the_owner_saved_has_nothing_to_undo(world):
    client, store = world
    for entry in (store.save_memory("The build needs Node 22.", durable=True),
                  store.save_memory("Ship on Fridays.", provenance="user", protected=True)):
        assert undo(client, rule(client, entry.id)).status_code == 409


def test_added_without_a_when_every_chat_is_told_and_with_one_it_is_looked_up(world):
    client, store = world
    every = client.post(MEMORIES, json={"text": "Lead with  the answer."})
    some = client.post(MEMORIES, json={"text": "Releases go out on Fridays. " * 20, "when": "When planning a release"})
    assert (every.status_code, some.status_code) == (201, 201)
    assert every.json()["rule"]["applies_to"] == "all" and every.json()["tier"] == "user"
    assert some.json()["rule"] is None and some.json()["when"] == "When planning a release"
    section = behavior.render_section(store.memories(), project=None)
    assert "Lead with the answer." in section and "Releases" not in section
    long = client.post(MEMORIES, json={"text": "Lead with the answer. " * 20})
    assert long.status_code == 422 and "say when it applies" in long.json()["detail"]


def test_a_rule_keeps_its_models_when_an_edit_does_not_name_them(world):
    client, store = world
    entry = learned(store, applies="gpt")
    body = {"text": "When a test fails: read the whole log.", "when": None, **version(rule(client, entry.id))}
    assert client.put(f"{MEMORIES}/{entry.id}", json=body).json()["rule"]["applies_to"] == "gpt"


def test_an_archived_rule_is_listed_and_saving_it_brings_it_back(world):
    client, store = world
    gone, folded, into = (learned(store, f"When step {n} fails: stop there.") for n in range(3))
    assert store.retire_memory(gone.id, reason="test", expected_revision=gone.revision)
    assert store.propose_memory_supersession(folded.id, into.id, old_revision=folded.revision,
                                             new_revision=into.revision, merged_rule=True)
    assert [m["id"] for m in active(client)] == [into.id]
    for entry in (gone, folded):
        item = rule(client, entry.id)
        assert item["status"] == "archived" and item["new"] is False
        saved = client.put(f"{MEMORIES}/{entry.id}", json={"text": entry.text, "when": None, **version(item)})
        assert saved.status_code == 200, saved.text
        assert (saved.json()["status"], saved.json()["tier"], saved.json()["text"]) == ("active", "user", entry.text)
    assert {m.text for m in store.memories()} == {e.text for e in (gone, folded, into)}


def test_deleting_a_rule_stops_it_being_learned_again(world):
    client, store = world
    item = rule(client, learned(store).id)
    assert client.request("DELETE", f"{MEMORIES}/{item['id']}", params=version(item)).status_code == 204
    assert client.get(MEMORIES).json()["items"] == []
    with pytest.raises(ValueError):
        learned(store)


def test_undo_brings_a_fact_back_to_its_project_and_to_who_saved_it(world):
    client, store = world
    fact = store.save_memory("Deploys go out from main.", scope="project:pv2-web", durable=True)
    store.save_memory("Every site deploys from release.", memory_id=fact.id, expected_revision=fact.revision,
                      scope="global", durable=True, automatic=True)
    item = rule(client, fact.id)
    assert (item["tier"], item["scope_label"], item["previous_text"]) == (
        "learned", "All projects", "Website: Deploys go out from main.")
    back = undo(client, item).json()["restored"]
    assert (back["text"], back["scope"], back["tier"], back["new"]) == (
        "Deploys go out from main.", "project:pv2-web", "agent", False)


def test_a_rule_put_back_is_not_new_until_it_is_learned_anew(world):
    client, store = world
    entry = learned(store, "When done: say so.")
    key = entry.key
    store.save_memory("When done: list everything.", memory_id=entry.id, expected_revision=entry.revision, provenance="user", durable=True, automatic=True, key=key)
    back = undo(client, rule(client, entry.id)).json()["restored"]
    assert (back["text"], back["tier"], back["new"]) == ("When done: say so.", "learned", False)
    store.save_memory("When done: say so briefly.", memory_id=entry.id, expected_revision=back["revision"], provenance="user", durable=True, automatic=True, key=key)
    assert rule(client, entry.id)["new"] is True


def test_adding_what_another_memory_already_says_names_the_problem(world):
    client, store = world
    first = {"text": "The release train leaves on Friday.", "when": "When planning a release"}
    assert client.post(MEMORIES, json=first).status_code == 201
    assert client.post(MEMORIES, json=first).status_code == 201
    again = client.post(MEMORIES, json={**first, "when": "When booking travel"})
    assert again.status_code == 409 and "already says this" in again.json()["detail"]
    assert [m["when"] for m in active(client)] == [first["when"]]


def test_adding_an_older_version_points_to_the_memory_that_stands(world, tmp_path):
    client, store = world
    other = SkillStore(tmp_path / "other")
    fact = store.save_memory("Deploys go to staging.", durable=True)
    other._facts.merge(store._facts.export())
    for side, text in ((store, "Deploys go to Alpha."), (other, "Deploys go to Beta.")):
        side.save_memory(text, memory_id=side.memories()[0].id, expected_revision=fact.revision, durable=True)
    store._facts.merge(other._facts.export())
    past = next(m for m in client.get(MEMORIES).json()["items"] if m["status"] == "archived")
    added = client.post(MEMORIES, json={"text": past["text"], "when": "When deploying"})
    assert added.status_code == 409 and "Edit that memory" in added.json()["detail"]


def test_undo_brings_back_what_the_words_rest_on(world):
    client, store = world
    fact = store.save_memory("The cache lives in tmp.", provenance="tool", automatic=True)
    store.save_memory("The cache lives in var.", memory_id=fact.id, expected_revision=fact.revision,
                      provenance="user", automatic=True)
    assert undo(client, rule(client, fact.id)).json()["restored"]["source"] == "tool"


def test_a_rule_learned_again_from_the_archive_is_new_and_undo_removes_it(world):
    client, store = world
    entry = learned(store, "When done: say so.")
    key = entry.key
    store.save_memory("When done: list everything.", memory_id=entry.id, expected_revision=entry.revision,
                      provenance="user", durable=True, automatic=True, key=key)
    back = undo(client, rule(client, entry.id)).json()["restored"]
    assert store.retire_memory(entry.id, reason="test", expected_revision=back["revision"])
    store.save_memory("When done: say so.", provenance="user", durable=True, automatic=True, key=key)
    item = rule(client, entry.id)
    assert (item["status"], item["new"], item["previous_text"]) == ("active", True, None)
    assert undo(client, item).json() == {"deleted": entry.id}
    assert store.memories() == []


@pytest.mark.parametrize("gone", ["retired", "expired"])
@pytest.mark.parametrize("durable", [True, False])
def test_no_way_back_from_the_archive_revives_words_he_undid(world, gone, durable):
    client, store = world
    fact = store.save_memory("The cache lives in tmp.", durable=durable, automatic=True)
    store.save_memory("The cache lives in var.", memory_id=fact.id, expected_revision=fact.revision, automatic=True)
    back = undo(client, rule(client, fact.id)).json()["restored"]
    assert (back["text"], back["new"]) == ("The cache lives in tmp.", False)
    if gone == "retired":
        assert store.retire_memory(fact.id, reason="test", expected_revision=back["revision"])
    else:
        doc = store._facts._prepare()
        next(e for e in doc["entries"] if e["id"] == fact.id)["expires_at"] = time.time() - 60
        store._facts._write(doc)
    assert store.memories() == []
    # Reflection learns the same words again, and always saves them durable.
    store.save_memory("The cache lives in tmp.", durable=True, automatic=True)
    item = rule(client, fact.id)
    assert (item["status"], item["new"], item["previous_text"]) == ("active", True, None)
    assert undo(client, item).json() == {"deleted": fact.id}


def test_learning_an_agents_words_again_from_the_archive_is_learning(world):
    client, store = world
    fact = store.save_memory("The cache lives in tmp.", durable=True)
    store.save_memory("The cache lives in var.", memory_id=fact.id, expected_revision=fact.revision,
                      durable=True, automatic=True)
    back = undo(client, rule(client, fact.id)).json()["restored"]
    assert (back["tier"], back["new"]) == ("agent", False)
    assert store.retire_memory(fact.id, reason="test", expected_revision=back["revision"])
    store.save_memory("The cache lives in tmp.", durable=True, automatic=True)
    item = rule(client, fact.id)
    assert (item["tier"], item["new"], item["previous_text"]) == ("learned", True, None)


def test_undo_never_goes_back_past_the_change_it_undoes(world):
    client, store = world
    fact = store.save_memory("The cache lives in tmp.", durable=True, automatic=True)
    now = store.save_memory("The cache lives in var.", memory_id=fact.id, expected_revision=fact.revision,
                            durable=True, automatic=True)
    assert store.retire_memory(fact.id, reason="test", expected_revision=now.revision)
    store.save_memory("The cache lives in var.", durable=True, automatic=True)
    item = rule(client, fact.id)
    assert (item["new"], item["previous_text"]) == (True, None)
    assert undo(client, item).json() == {"deleted": fact.id}


def test_a_sync_neither_makes_an_undo_news_nor_loses_what_is(world, tmp_path):
    client, store = world
    peer = SkillStore(tmp_path / "peer")
    fact = store.save_memory("The cache lives in tmp.", durable=True, automatic=True)
    peer._facts.merge(store._facts.export())
    there = peer.memories()[0]
    peer.save_memory("The cache lives in opt.", memory_id=there.id, expected_revision=there.revision,
                     durable=True, automatic=True)
    store.save_memory("The cache lives in var.", memory_id=fact.id, expected_revision=fact.revision,
                      durable=True, automatic=True)
    undone = undo(client, rule(client, fact.id)).json()["restored"]
    store._facts.merge(peer._facts.export())
    item = rule(client, fact.id)
    assert (item["text"], item["new"]) == ("The cache lives in tmp.", False)
    assert item["revision"] > undone["revision"]  # the sync moved it, and taught nothing
    # A change that was learned stays undoable on the worker it synced to.
    there = peer.save_memory("The cache lives in run.", durable=True, automatic=True, key="project.cache")
    peer.save_memory("The cache lives in shm.", memory_id=there.id, expected_revision=there.revision,
                     durable=True, automatic=True, key="project.cache")
    store._facts.merge(peer._facts.export())
    synced = next(m for m in active(client) if m["text"] == "The cache lives in shm.")
    assert (synced["new"], synced["previous_text"]) == (True, "The cache lives in run.")
    assert undo(client, synced).json()["restored"]["text"] == "The cache lives in run."


def test_a_detected_name_is_learned_and_can_be_undone(world):
    client, store = world
    assert fluid_memory.save_detected_owner_fact("The owner's preferred name is Ada.", "profile.name", "detected")
    (item,) = active(client)
    assert (item["tier"], item["new"]) == ("learned", True)
    assert undo(client, item).json() == {"deleted": item["id"]}


def test_undo_restores_the_live_words_not_an_older_workers_open_wording(world):
    client, store = world
    entry = learned(store, "When done: say so.")
    doc = store._facts._prepare()
    held = next(e for e in doc["entries"] if e["id"] == entry.id)
    held.update(conflicted=True, alternatives=["When done: say nothing.", "When done: say so."])
    store._facts._write(doc)
    live = rule(client, entry.id)
    store.save_memory("When done: list everything.", memory_id=entry.id, expected_revision=live["revision"],
                      provenance="user", durable=True, automatic=True, key=entry.key)
    assert rule(client, entry.id)["previous_text"] == "When done: say so."


def test_the_same_words_learned_apart_offer_the_same_on_both_workers(world, tmp_path):
    client, store = world
    peer = SkillStore(tmp_path / "peer")
    first = store.save_memory("The cache lives in tmp.", durable=True, automatic=True, key="project.cache")
    peer._facts.merge(store._facts.export())
    there = peer.memories()[0]
    store.save_memory("The cache lives in var.", memory_id=first.id, expected_revision=first.revision,
                      durable=True, automatic=True, key="project.cache")
    assert peer.retire_memory(there.id, reason="test", expected_revision=there.revision)
    peer.save_memory("The cache lives in var.", durable=True, automatic=True, key="project.cache")
    mine, theirs = store._facts.export(), peer._facts.export()
    for _ in range(2):
        store._facts.merge(theirs)
        peer._facts.merge(mine)
        mine, theirs = store._facts.export(), peer._facts.export()
    for side in (store, peer):
        (entry,) = side._facts.snapshot(read_only=True)["entries"]
        assert entry["text"] == "The cache lives in var." and facts.learned_change(entry) is None
    assert active(client)[0]["new"] is False


@pytest.mark.parametrize("asked", [True, False])
def test_a_memory_sorted_to_its_project_is_new_and_goes_back_as_it_was(world, asked):
    client, store = world
    saved = store.save_memory("The website deploys with make release.", when="When deploying", source_session="chat",
                              protected=asked, durable=not asked)
    was = rule(client, saved.id)
    assert store.place_memory(saved.id, "project:pv2-web", expected_revision=saved.revision)
    moved = rule(client, saved.id)
    assert moved["new"] and moved["scope_label"] == "Website" and moved["tier"] == was["tier"]
    assert moved["moved_from"] == "All projects" and moved["previous_text"] is None
    assert undo(client, moved).status_code == 200
    back = rule(client, saved.id)
    assert {k: back[k] for k in ("text", "when", "tier", "scope", "new")} == {
        k: was[k] for k in ("text", "when", "tier", "scope", "new")}
    assert undo(client, back).status_code == 409


def test_an_edit_keeps_a_sorted_memory_in_its_project_and_ends_undo(world):
    client, store = world
    saved = store.save_memory("The website deploys with make release.", when="When deploying", protected=True,
                              source_session="chat")
    store.place_memory(saved.id, "project:pv2-web", expected_revision=saved.revision)
    edited = client.put(f"{MEMORIES}/{saved.id}", json={
        "text": "The website deploys with make ship.", "when": "When deploying", **version(rule(client, saved.id))})
    assert edited.status_code == 200, edited.text
    assert edited.json()["scope_label"] == "Website" and edited.json()["new"] is False


@pytest.mark.parametrize("text", ["When reporting: lead with the result.", "When reporting: lead with the blocker."])
def test_undoing_a_widened_rule_takes_it_back_to_the_project_it_was_sorted_to(world, text):
    client, store = world
    first = "When reporting: lead with the result."
    entry = store.save_memory(first, provenance="user", durable=True, key=behavior.rule_key("all", first))
    store.place_memory(entry.id, "project:pv2-web", expected_revision=entry.revision)
    store.save_memory(text, memory_id=entry.id, expected_revision=entry.revision, scope="global", provenance="user",
                      durable=True, automatic=True, key=entry.key)
    item = rule(client, entry.id)
    assert item["new"] and item["scope_label"] == "All projects" and item["previous_text"] == f"Website: {first}"
    assert undo(client, item).status_code == 200
    back = rule(client, entry.id)
    assert (back["text"], back["scope_label"], back["new"]) == (first, "Website", False)

"""The one-time sort of what was saved for every project (fluid.codemode.sorting)."""
from __future__ import annotations

import json
import re
import time

import pytest
from fluid.codemode import SkillStore, behavior, facts, jit_delivery, memory_health, reflection, sorting
from fluid.providers.base import StreamChunk
from fluid.tools.builtins.remember import handler as remember

from .test_memory_replaces import ctx
from .test_rule_dedupe import Reply, synth
from .test_standing_permission import LEAVE, give

SITE, SHOP = "project:site", "project:shop"
PROJECTS = {SITE: "Website", SHOP: "Shop"}


def save(store, text, *, asked=True, **kw):
    """A memory an agent saved, at the user's request unless ``asked`` is False."""
    fields = {"when": "When deploying", "source_session": "chat", "provenance": "session",
              "protected": asked, "durable": not asked, **kw}
    return store.save_memory(text, **fields)


def about(**places):
    """Answers with the project each memory that says so is about."""
    def answer(prompt):
        numbers = {name: f"P{n}" for n, name in re.findall(r"^P(\d+) (.+)$", prompt, re.M)}
        rows = re.findall(r"^\[(\S+)\] .*\n(.+)$", prompt, re.M)
        return "\n".join(f'<about id="{i}" project="{numbers[name]}"/>'
                         for i, text in rows for word, name in places.items() if word in text) or "NO_CHANGES"
    return Reply(answer)


async def sort(store, provider, projects=PROJECTS):
    return await synth(store, provider, projects=lambda: projects)._sort_safe()


def entry(store, memory_id):
    return next(e for e in store._facts.snapshot()["entries"] if e["id"] == memory_id)


def where(store, memory_id):
    return facts.counts_in(entry(store, memory_id))


def sync(a, b):
    ours, theirs = a._facts.export(), b._facts.export()
    a._facts.merge(theirs)
    b._facts.merge(ours)


async def test_what_is_about_one_project_counts_there_and_nothing_else_changes(tmp_path):
    store = SkillStore(tmp_path)
    site = save(store, "The website deploys with make release.")
    agent = save(store, "The website cache lives in /srv/cache.", asked=False)
    style = save(store, "Write short commit messages.")
    text = "When changing the website: check it on a phone."
    rule = store.save_memory(text, provenance="user", durable=True, key=behavior.rule_key("all", text),
                             when="When working with the owner", source_session="chat")
    before = {m.id: entry(store, m.id) for m in store.memories()}
    moved = await sort(store, about(website="Website"))
    assert sorted(moved) == sorted(f"moved-memory:{m.id}" for m in (site, agent, rule))
    for old in before.values():
        new = entry(store, old["id"])
        assert facts.counts_in(new) == ("global" if old["id"] == style.id else SITE)
        assert {k: v for k, v in new.items() if k not in ("about", "about_at")} == old
    # Whatever picks memories for a chat goes by it: what it is told at the
    # start, before a command, by Recall and as a rule.
    for project, count in ((SITE, 4), (SHOP, 1)):
        assert len(jit_delivery._build(store, project, None, ()).by_id) == count
        assert len(store.search_memories("website commit messages", limit=9, project=project)) == count
        assert len(store.memories_by_id(list(before), project=project)) == count
        assert len(behavior.rules_for(store.memories(), project=project)) == (project == SITE)
    row = json.loads((tmp_path / ".synthesis-log.jsonl").read_text().splitlines()[-1])
    assert row["kind"] == "memory-sort" and len(row["changed"]) == 3


async def test_it_runs_once(tmp_path):
    store = SkillStore(tmp_path)
    save(store, "The website deploys with make release.")
    await sort(store, about())
    later, model = save(store, "The website needs Node 24."), about(website="Website")
    assert await sort(store, model) == [] and model.prompts == []
    assert where(store, later.id) == "global"


async def test_what_someone_placed_on_purpose_is_not_listed(tmp_path):
    store = SkillStore(tmp_path)
    # Written on the Memory page: no chat behind it.
    store.save_memory("The website is mine alone.", provenance="user", protected=True, when="When asked")
    widened = save(store, "The website style is for everything.", asked=False, scope=SITE)
    save(store, widened.text, asked=False, scope="global", memory_id=widened.id, expected_revision=widened.revision)
    save(store, "The website port is 8080.", asked=False, per_worker=True)
    save(store, "The website is in the shop.", scope=SHOP)
    model = about(website="Website")
    assert await sort(store, model) == [] and model.prompts == []


async def test_permissions_are_neither_listed_nor_changed(tmp_path):
    store = SkillStore(tmp_path)
    await give(store)
    save(store, "The website deploys with make release.")
    before, model = store._facts.grants(), about(website="Website")
    assert before and len(await sort(store, model)) == 1
    assert store._facts.grants() == before and LEAVE not in model.prompts[0]


async def test_projects_that_share_a_name_are_not_offered(tmp_path):
    store = SkillStore(tmp_path)
    save(store, "The website deploys with make release.")
    model = about()
    await sort(store, model, {SITE: "Website", "project:fork": "website", SHOP: "Shop"})
    assert "Shop" in model.prompts[0] and "P2" not in model.prompts[0]


@pytest.mark.parametrize("tag", ['<about id="{id}" project="P9"/>', '<about id="{id}" project="P0"/>',
                                 '<about id="m999" project="P1"/>', '<about id="{id}" project="Website"/>'])
async def test_an_answer_that_names_nothing_listed_moves_nothing(tmp_path, tag):
    store = SkillStore(tmp_path)
    kept = save(store, "The website deploys with make release.")
    assert await sort(store, Reply(lambda p: tag.format(id=kept.id))) == []
    assert where(store, kept.id) == "global"


async def test_a_failed_call_waits_and_goes_on_from_there(tmp_path, monkeypatch):
    monkeypatch.setattr(sorting, "PROMPT_CHARS", 10)  # one memory a call
    store = SkillStore(tmp_path)
    first, second = save(store, "The website deploys by hand."), save(store, "The shop sells tea.")
    failing = about(website="Website", shop="Shop")
    failing.fail = {2}
    await sort(store, failing)
    assert where(store, first.id) == SITE and where(store, second.id) == "global"
    again = about(website="Website", shop="Shop")
    assert await sort(store, again) == [] and again.prompts == []  # waits
    store.set_memory_sort({**store.memory_sort(), "retry_at": 0})
    assert await sort(store, again) == [f"moved-memory:{second.id}"] and len(again.prompts) == 1


async def test_a_memory_changed_during_the_call_is_left_alone(tmp_path):
    store = SkillStore(tmp_path)
    kept = save(store, "The website deploys with make release.")

    def meanwhile(prompt):
        save(store, "The website deploys with make ship.", memory_id=kept.id, expected_revision=kept.revision)
        return f'<about id="{kept.id}" project="P2"/>'
    assert await sort(store, Reply(meanwhile)) == []
    assert where(store, kept.id) == "global"


@pytest.mark.parametrize("first", ["a", "b"])
async def test_each_worker_sorts_what_was_made_on_it_and_an_undo_anywhere_holds(tmp_path, first):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    kept = save(a, "The website deploys with make release.")
    sync(a, b)
    theirs = about(website="Website")
    assert await sort(b, theirs) == [] and theirs.prompts == []
    assert await sort(a, about(website="Website")) == [f"moved-memory:{kept.id}"]
    sync(a, b)
    there, = b._facts.snapshot()["entries"]
    assert facts.counts_in(there) == SITE
    assert b.place_memory(there["id"], "", expected_revision=there["revision"])
    for _ in range(2):
        sync(*((a, b) if first == "a" else (b, a)))
    assert {facts.counts_in(e) for s in (a, b) for e in s._facts.snapshot()["entries"]} == {"global"}
    a.set_memory_sort({})
    again = about(website="Website")
    assert await sort(a, again) == [] and again.prompts == []


@pytest.mark.parametrize("asked", [True, False])
async def test_a_correction_made_apart_from_the_move_keeps_both(tmp_path, asked):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    save(a, "The website deploys with make release.", asked=asked)
    sync(a, b)
    await sort(a, about(website="Website"))
    other = next(e for e in b._facts.snapshot()["entries"])
    save(b, "The website deploys with make ship.", asked=asked, memory_id=other["id"], expected_revision=other["revision"])
    sync(a, b)
    sync(a, b)
    for store in (a, b):
        only, = store._facts.snapshot()["entries"]
        assert (only["text"], facts.counts_in(only)) == ("The website deploys with make ship.", SITE)


async def test_a_move_that_could_not_be_written_is_tried_again(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    kept = save(store, "The website deploys with make release.")
    move = SkillStore.place_memory

    def full(*a, **k):
        raise facts.MemoryStorageError("disk full")
    monkeypatch.setattr(SkillStore, "place_memory", full)
    await sort(store, about(website="Website"))
    monkeypatch.setattr(SkillStore, "place_memory", move)
    assert "version" not in store.memory_sort() and store.memory_sort()["read"] == []
    store.set_memory_sort({**store.memory_sort(), "retry_at": 0})
    assert await sort(store, about(website="Website")) == [f"moved-memory:{kept.id}"]


async def test_a_memory_is_read_whole(tmp_path):
    store = SkillStore(tmp_path)
    save(store, "The website deploys with make release. " + "Then wait a while. " * 90 + "The shop does the same.")
    model = about()
    await sort(store, model)
    assert "The shop does the same." in model.prompts[0]


async def test_two_projects_for_one_memory_move_it_to_neither(tmp_path):
    store = SkillStore(tmp_path)
    kept = save(store, "The website and the shop deploy with make release.")
    both = "\n".join(f'<about id="{kept.id}" project="P{n}"/>' for n in (1, 2))
    assert await sort(store, Reply(lambda p: both)) == []
    assert where(store, kept.id) == "global"


async def test_what_landed_before_a_failure_is_on_the_record(tmp_path, monkeypatch):
    monkeypatch.setattr(sorting, "PROMPT_CHARS", 10)
    store = SkillStore(tmp_path)
    first = save(store, "The website deploys by hand.")
    save(store, "The shop sells tea.")
    failing = about(website="Website", shop="Shop")
    failing.fail = {2}
    assert await sort(store, failing) == [f"moved-memory:{first.id}"]
    row = json.loads((tmp_path / ".synthesis-log.jsonl").read_text().splitlines()[-1])
    assert row["changed"] == [f"moved-memory:{first.id}"] and row["error"] and row["usage"]


async def test_a_call_counts_as_made_when_it_reports_no_usage(tmp_path):
    store = SkillStore(tmp_path)
    save(store, "The website deploys with make release.")

    class Silent(Reply):
        async def stream(self, request):
            async for chunk in super().stream(request):
                if chunk.kind == "text_delta":
                    yield chunk
            yield StreamChunk("message_stop", {})
    await sort(store, Silent())
    row = json.loads((tmp_path / ".synthesis-log.jsonl").read_text().splitlines()[-1])
    assert row["kind"] == "memory-sort" and not row.get("error") and not row.get("usage") and row.get("ran") is not False


@pytest.mark.parametrize("protected", [True, False])
@pytest.mark.parametrize("old_scope", ["global", SHOP])
async def test_what_it_replaced_does_not_come_back(tmp_path, protected, old_scope):
    store = SkillStore(tmp_path)
    old = save(store, "The website deploys by hand.", asked=protected, scope=old_scope)
    new = save(store, "The website deploys with make release.", asked=protected, replaces=[old.id])
    current = [m.id for m in store.memories() if not m.superseded_by]
    assert await sort(store, about(website="Website")) == [f"moved-memory:{new.id}"]
    assert [m.id for m in store.memories() if not m.superseded_by] == current == [new.id]
    assert store.place_memory(new.id, "", expected_revision=new.revision)
    assert [m.id for m in store.memories() if not m.superseded_by] == [new.id]


@pytest.mark.parametrize("first", ["a", "b"])
@pytest.mark.parametrize("both", [True, False])
async def test_a_duplicate_merged_on_another_worker_does_not_come_back(tmp_path, first, both):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    texts = ["When changing the website: check it on a phone.", "When changing the website: look at it on a phone."]
    keeper, twin = (b.save_memory(t, provenance="user", durable=True, key=behavior.rule_key("all", t),
                                  when="When working with the owner", source_session="chat") for t in texts)
    sync(a, b)
    here = {e["text"]: e["id"] for e in a._facts.snapshot()["entries"]}
    merging = synth(a, Reply(lambda p: f'<merge-rules keep="{here[texts[0]]}" replaces="{here[texts[1]]}"/>'))
    assert f"merged-rule:{here[texts[1]]}" in await merging.merge_duplicate_rules()
    tags = "".join(f'<about id="{m.id}" project="P2"/>' for m in ((keeper, twin) if both else (keeper,)))
    assert len(await sort(b, Reply(lambda p: tags), {SHOP: "Shop", SITE: "Website"})) == 1 + both
    for _ in range(3):
        sync(*((a, b) if first == "a" else (b, a)))
    for store in (a, b):
        assert [(e["text"], facts.counts_in(e)) for e in store._facts.snapshot()["entries"]] == [(texts[0], SITE)]


async def test_a_worker_that_predates_the_note_passes_it_on(tmp_path):
    """It merges the fields it knows and keeps the rest of its own copy."""
    a, old = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    gone = save(a, "The website deploys by hand.")
    kept = save(a, "The website deploys with make release.", replaces=[gone.id])
    sync(a, old)
    await sort(a, about(website="Website"))
    plain = a._facts.export()
    for e in [*plain["entries"], *plain.get("archived", [])]:
        e.pop("about", None), e.pop("about_at", None)
    old._facts.merge(plain)
    there, = old._facts.snapshot()["entries"]
    save(old, "The website deploys with make ship.", memory_id=there["id"], expected_revision=there["revision"])
    a._facts.merge(old._facts.export())
    only, = a._facts.snapshot()["entries"]
    assert (only["id"], only["text"], facts.counts_in(only)) == (kept.id, "The website deploys with make ship.", SITE)


async def test_saving_it_for_another_place_ends_the_note(tmp_path):
    store = SkillStore(tmp_path)
    text = "The website deploys with make release."
    kept = save(store, text)
    await sort(store, about(website="Website"))
    # A correction without a place, or the same words for it, leaves it there.
    kept = save(store, "The website deploys with make ship.", memory_id=kept.id, expected_revision=kept.revision)
    kept = save(store, kept.text, memory_id=kept.id, expected_revision=kept.revision, scope=SITE)
    assert where(store, kept.id) == SITE and kept.scope == "global"
    # Said to hold everywhere, or saved again from another project's chat.
    save(store, kept.text, memory_id=kept.id, expected_revision=kept.revision, scope="global")
    assert where(store, kept.id) == "global"
    assert store.place_memory(kept.id, SITE, expected_revision=kept.revision)
    save(store, kept.text, asked=False, scope="global")
    assert where(store, kept.id) == "global"
    assert store.place_memory(kept.id, SITE, expected_revision=kept.revision)
    # One for that project alone is stored as the project's.
    kept = save(store, text, memory_id=kept.id, expected_revision=kept.revision, scope=SITE)
    assert (kept.scope, entry(store, kept.id).get("about")) == (SITE, None)


async def test_a_rule_learned_again_keeps_its_project_unless_it_holds_everywhere(tmp_path):
    store = SkillStore(tmp_path)
    text = "When changing the website: check it on a phone."
    rule = store.save_memory(text, provenance="user", durable=True, key=behavior.rule_key("all", text),
                             when="When working with the owner", source_session="chat")
    await sort(store, about(website="Website"))
    learner = synth(store, Reply(), project=SITE)
    assert learner._same_live_rule(text, "all", SITE).id == rule.id
    assert learner._same_live_rule(text, "all", SHOP).id == rule.id  # its own project's, which widens
    assert synth(store, Reply(), project=SHOP)._same_live_rule(text, "all", SHOP) is None


def learn(store, tag, body, meanwhile=lambda: None):
    """A pass in the website's chat that answers with one rule tag."""
    said = "no, always check every page on a phone first"
    learner, errors = synth(store, project=SITE), []
    learner._rule_lines()
    meanwhile()
    changed = learner._apply_rules(f'<rule {tag} applies_to="all" quote="{said}">{body}</rule>',
                                   [{"kind": "user", "by": "owner", "session": "s1", "text": said}], errors)
    return changed, errors


def rules(store, *texts):
    return [store.save_memory(t, provenance="user", durable=True, key=behavior.rule_key("all", t),
                              when="When working with the owner", source_session="chat") for t in texts]


@pytest.mark.parametrize("tag", ["", 'scope="project"', 'id="m1" scope="project"'])
async def test_learning_a_sorted_rule_again_brings_back_none_merged_into_it(tmp_path, tag):
    store = SkillStore(tmp_path)
    text = "When changing the website: check it on a phone"
    keeper, twin = rules(store, text, text + ".")
    assert keeper.id == "m1" and store.propose_memory_supersession(
        twin.id, keeper.id, old_revision=twin.revision, new_revision=keeper.revision, merged_rule=True)
    await sort(store, about(website="Website"))
    changed, errors = learn(store, tag, text)
    store.reap()
    assert not errors and changed == ["rule:m1"]
    assert [(m.id, m.scope, m.counts_in) for m in store.memories()] == [("m1", "global", SITE)]


async def test_two_sorted_rules_merge_when_the_learner_names_their_project(tmp_path):
    store = SkillStore(tmp_path)
    keeper, other = rules(store, "When changing the website: check it on a phone.",
                          "When editing the website: look at it on a phone.")
    await sort(store, about(website="Website"))
    body = "When changing the website: check every page on a phone first."
    changed, errors = learn(store, f'id="{keeper.id}" replaces="{other.id}" scope="project"', body)
    store.reap()
    assert not errors and changed == [f"rule:{keeper.id}", f"merged-rule:{other.id}"]
    assert [(m.text, m.counts_in) for m in store.memories()] == [(body, SITE)]


@pytest.mark.parametrize("undone", ["m1", "m2"])
@pytest.mark.parametrize("tag", ['id="m1" replaces="m2" scope="project"', 'id="m1" replaces="m2"', 'replaces="m1 m2"',
                                 'id="{}" scope="project"'])
async def test_an_undo_while_the_learner_reads_leaves_every_rule_as_it_was(tmp_path, tag, undone):
    store = SkillStore(tmp_path)
    rules(store, "When changing the website: check it on a phone.", "When editing the website: look at it on a phone.")
    await sort(store, about(website="Website"))
    after = []

    def undo():
        assert store.place_memory(undone, "", expected_revision=entry(store, undone)["revision"])
        after.extend(store._facts.snapshot()["entries"])

    changed, errors = learn(store, tag.format(undone), "When changing the website: check every page on a phone first.", undo)
    assert not changed and "moved to another scope" in errors[0]
    assert store._facts.snapshot()["entries"] == after


async def test_a_preference_a_moved_rule_already_says_is_not_saved_again(tmp_path):
    store = SkillStore(tmp_path)
    rule, = rules(store, "When changing the website: check it on a phone.")
    await sort(store, about(website="Website"))
    learner, errors = synth(store, project=SITE), []
    learner._rule_lines()
    assert store.place_memory(rule.id, "", expected_revision=rule.revision)
    changed, counts = await reflection.apply_output(
        learner, '<fact kind="owner_preference" quote="always check it on a phone" when="When changing the website">'
        "Check it on a phone.</fact>", [{"kind": "user", "by": "owner", "session": "s1", "text": "always check it on a phone"}],
        "s1", reflection.ProposalInbox(store.root), errors)
    assert not errors and changed == [f"rule:{rule.id}"] and counts["facts"] == 0
    assert [(m.text, m.counts_in) for m in store.memories()] == [(rule.text, "global")]


async def test_one_that_later_replaces_what_counts_everywhere_counts_everywhere(tmp_path):
    store = SkillStore(tmp_path)
    kept, there = save(store, "The website deploys with make release."), save(store, "The website builds with make.")
    other = save(store, "Releases need a tag.")
    await sort(store, about(website="Website"))
    kept = save(store, "The website deploys with make ship.", memory_id=kept.id, expected_revision=kept.revision,
                replaces=[there.id])
    assert where(store, kept.id) == SITE
    kept = save(store, "Releases need a tag and make ship.", memory_id=kept.id, expected_revision=kept.revision,
                replaces=[other.id])
    assert where(store, kept.id) == "global" and [m.id for m in store.memories()] == [kept.id]


async def test_a_rule_for_every_project_is_not_merged_into_one_placed_in_a_project(tmp_path):
    store = SkillStore(tmp_path)
    for text in ("When changing the website: check it on a phone.", "When changing a page: look at it on a phone."):
        store.save_memory(text, provenance="user", durable=True, key=behavior.rule_key("all", text),
                          when="When working with the owner", source_session="chat")
    assert synth(store)._rule_groups()
    await sort(store, about(website="Website"))
    assert not synth(store)._rule_groups()


@pytest.mark.parametrize("first", ["a", "b"])
@pytest.mark.parametrize("edited_too", [False, True])
async def test_an_undo_holds_when_the_owner_edits_the_words_elsewhere(tmp_path, first, edited_too):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    save(a, "The website deploys with make release.", asked=False)
    await sort(a, about(website="Website"))
    sync(a, b)
    (here,), (there,) = a.memories(), b.memories()
    b.save_memory("The website deploys with make ship.", memory_id=there.id, expected_revision=there.revision,
                  protected=True, provenance="user", when="When deploying")
    assert a.place_memory(here.id, "", expected_revision=here.revision)
    if edited_too:
        save(a, "The website deploys with make all.", asked=False, memory_id=here.id, expected_revision=here.revision)
    for _ in range(3):
        sync(*((a, b) if first == "a" else (b, a)))
    for store in (a, b):
        only, = store._facts.snapshot()["entries"]
        assert (only["text"], facts.counts_in(only)) == ("The website deploys with make ship.", "global")


async def test_a_refused_save_leaves_it_where_it_was(tmp_path):
    store = SkillStore(tmp_path)
    text = "The website deploys with make release."
    kept = save(store, text, asked=False)
    await sort(store, about(website="Website"))
    before = entry(store, kept.id)
    for refused in ({"replaces": ["m999"]}, {"memory_id": kept.id, "expected_revision": 9}):
        with pytest.raises(ValueError):
            save(store, text, asked=False, scope="global", **refused)
        assert entry(store, kept.id) == before


async def test_tidying_does_not_drop_the_copy_other_projects_are_told(tmp_path):
    store = SkillStore(tmp_path)
    text = "The website deploys with make release."
    placed = save(store, text)
    await sort(store, about(website="Website"))
    doc = store._facts.snapshot()
    twin = {**doc["entries"][0], "id": "other:m1", "origin": "other", "clock": {"other": 1}, "protected": False, "durable": True}
    twin.pop("about"), twin.pop("about_at")
    assert memory_health._exact_duplicate_groups([doc["entries"][0], dict(twin, about=SITE)])
    assert not memory_health._exact_duplicate_groups([doc["entries"][0], twin])
    assert where(store, placed.id) == SITE


@pytest.mark.parametrize("keep_placed", [True, False])
async def test_rules_stored_apart_are_refused_before_the_keeper_is_rewritten(tmp_path, keep_placed):
    store = SkillStore(tmp_path)
    texts = ["When changing the website: check it on a phone.", "When changing a page: look at it on a phone."]
    placed, own = (store.save_memory(t, provenance="user", durable=True, key=behavior.rule_key("all", t), scope=s,
                                     when="When working with the owner", source_session="chat")
                   for t, s in zip(texts, ("global", SITE)))
    await sort(store, about(website="Website"))
    keeper, other = (placed, own) if keep_placed else (own, placed)
    said = "no, always check every page on a phone first"
    learner = synth(store, project=SITE)
    learner._rule_lines()
    errors = []
    learner._apply_rules(f'<rule id="{keeper.id}" replaces="{other.id}" applies_to="all" quote="{said}">'
                         "When changing a page: check it on a phone first.</rule>",
                         [{"kind": "user", "by": "owner", "session": "s1", "text": said}], errors)
    assert any("another scope" in e for e in errors) and sorted(m.text for m in store.memories()) == sorted(texts)


async def test_remember_hints_only_at_what_the_chat_is_told(tmp_path):
    store = SkillStore(tmp_path)
    save(store, "The website staging server deploys nightly from the release branch with make.")
    await sort(store, about(website="Website"))
    for project, hints in ((SHOP, 0), (SITE, 1)):
        receipt = {}
        save(store, f"The staging server deploys nightly from the release branch with {project[8:]} make.", asked=False,
             scope="global", correction_project=project, receipt=receipt)
        assert len([s for s in receipt["similar"] if "website" in s["text"]]) == hints


async def test_remember_says_where_a_corrected_memory_counts(tmp_path):
    store = SkillStore(tmp_path)
    kept = save(store, "The website deploys with make release.", asked=False)
    await sort(store, about(website="Website"))
    out = await remember({"text": "The website deploys with make ship.", "when": "When deploying", "memory_id": kept.id,
                          "expected_revision": kept.revision}, ctx(store))
    assert not out.is_error and f"({SITE}; " in out.text


async def test_tidying_does_not_bring_back_what_a_sorted_memory_replaced(tmp_path):
    store = SkillStore(tmp_path)
    old = save(store, "The website deploys by hand.", asked=False)
    new = save(store, "The website deploys with make release.", asked=False, replaces=[old.id])
    save(store, new.text, scope=SITE)
    await sort(store, about(website="Website"))
    before = store._facts.snapshot()["entries"]
    assert where(store, new.id) == SITE and old.id not in [m.id for m in store.memories()]
    assert memory_health.repair(store) == []
    assert store._facts.snapshot()["entries"] == before


@pytest.mark.parametrize("asked", [True, False])
async def test_the_learner_repeating_what_was_replaced_changes_nothing(tmp_path, asked):
    store = SkillStore(tmp_path)
    old = save(store, "The website deploys by hand.", asked=asked)
    await sort(store, about(website="Website"))
    save(store, "The website deploys with make release.", asked=asked, replaces=[old.id])
    before = store._facts.snapshot()
    await synth(store, project=SITE)._apply(f'<memory scope="global">{old.text}</memory>')
    after = store._facts.snapshot()
    assert (after["entries"], after["archived"]) == (before["entries"], before["archived"])


async def test_saying_the_same_elsewhere_in_other_capitals_makes_it_count_there_too(tmp_path):
    store = SkillStore(tmp_path)
    kept = save(store, "The website deploys with make release.", asked=False)
    await sort(store, about(website="Website"))
    out = await remember({"text": "the website  deploys with Make release.", "when": "When deploying"}, ctx(store, SHOP))
    assert not out.is_error and [(m.id, m.counts_in) for m in store.memories()] == [(kept.id, "global")]


@pytest.mark.parametrize("words", ["The website deploys by hand.", "the website  deploys by Hand."])
@pytest.mark.parametrize("learned", [True, False])
@pytest.mark.parametrize("project", [SHOP, SITE])
async def test_remembering_what_was_replaced_changes_nothing(tmp_path, words, learned, project):
    store = SkillStore(tmp_path)
    old = save(store, "The website deploys by hand.", asked=False, durable=not learned)
    other = save(store, "The website cache lives in /srv/cache.", asked=False)
    await sort(store, about(website="Website"))
    save(store, "The website deploys with make release.", asked=False, replaces=[old.id])
    before = store._facts.snapshot()
    for replaces in ({}, {"replaces": [other.id]}):
        out = await remember({"text": words, "when": "When deploying", **replaces}, ctx(store, project))
        after = store._facts.snapshot()
        assert out.is_error
        assert (after["entries"], after["archived"]) == (before["entries"], before["archived"])


async def test_a_fact_with_a_name_is_not_sorted(tmp_path):
    """A name holds one value for every project, whoever corrects it."""
    store = SkillStore(tmp_path)
    kept = save(store, "The website deploys to alpha.", asked=False, key="deploy.target")
    assert not sorting.sortable(entry(store, kept.id))
    await sort(store, about(website="Website"))
    assert where(store, kept.id) == "global" and not store.place_memory(kept.id, SITE, expected_revision=kept.revision)
    for project, text in ((SHOP, "The website deploys to beta."), (None, "The website deploys to gamma.")):
        out = await remember({"text": text, "when": "When deploying", "key": "deploy.target"}, ctx(store, project))
        assert not out.is_error and [(m.id, m.text, m.counts_in) for m in store.memories()] == [(kept.id, text, "global")]


@pytest.mark.parametrize("scope", ["global", SITE])
async def test_naming_a_sorted_memory_ends_the_note(tmp_path, scope):
    store = SkillStore(tmp_path)
    kept = save(store, "The website deploys to alpha.", asked=False)
    await sort(store, about(website="Website"))
    save(store, "The website deploys to beta.", asked=False, memory_id=kept.id, expected_revision=kept.revision,
         key="deploy.target", scope=scope)
    only, = store._facts.snapshot()["entries"]
    assert (only["scope"], only.get("about"), facts.counts_in(only)) == (scope, None, scope)
    # Named on a worker that had not heard of the move: the name decides.
    assert facts.counts_in({**only, "scope": "global", "about": SHOP}) == "global"


@pytest.mark.parametrize("scope", [{}, {"scope": "global"}])
async def test_an_update_from_its_own_project_leaves_it_there(tmp_path, scope):
    store = SkillStore(tmp_path)
    kept = save(store, "The website deploys to alpha.", asked=False)
    await sort(store, about(website="Website"))
    for text in ("The website deploys to alpha.", "the website  deploys to Alpha."):
        out = await remember({"text": text, "when": "When deploying", **scope}, ctx(store, SITE))
        assert not out.is_error
        assert [(m.id, m.counts_in) for m in store.memories()] == [(kept.id, scope.get("scope", SITE))]


@pytest.mark.parametrize("first", ["a", "b"])
async def test_editing_a_sorted_rule_leaves_the_copy_other_projects_are_told(tmp_path, first):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    text = "When changing the website: check it on a phone."
    here, there = (s.save_memory(text, provenance="user", protected=True, key=behavior.rule_key("all", text),
                                 when="When working with the owner", source_session="chat") for s in (a, b))
    await sort(a, about(website="Website"))
    sync(a, b)
    a.save_memory("When changing the website: check it on a tablet.", memory_id=here.id, expected_revision=here.revision,
                  provenance="user", protected=True)
    for _ in range(3):
        sync(*((a, b) if first == "a" else (b, a)))
    for store in (a, b):
        assert {(e["text"], facts.counts_in(e)) for e in store._facts.snapshot()["entries"]} == {
            (text, "global"), ("When changing the website: check it on a tablet.", SITE)}


@pytest.mark.parametrize("asked", [True, False])
async def test_a_replaced_memory_keeps_its_place_when_an_agent_says_it_replaces_another(tmp_path, asked):
    store = SkillStore(tmp_path)
    old = save(store, "The website deploys by hand.", asked=asked)
    other = save(store, "Write short commit messages.", asked=False)
    await sort(store, about(website="Website"))
    save(store, "The website deploys with make release.", asked=asked, replaces=[old.id])
    before = store._facts.snapshot()
    out = await remember({"text": old.text, "when": "When deploying", "replaces": [other.id]}, ctx(store, SHOP))
    after = store._facts.snapshot()
    assert out.is_error and (after["entries"], after["archived"]) == (before["entries"], before["archived"])


@pytest.mark.parametrize("first", ["a", "b"])
async def test_a_memory_named_while_it_was_sorted_elsewhere_is_moved_where_a_correction_says(tmp_path, first):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    here = save(a, "The website deploys to alpha.", asked=False)
    sync(a, b)
    there, = b.memories()
    await sort(a, about(website="Website"))
    save(b, "The website deploys to beta.", asked=False, memory_id=there.id, expected_revision=there.revision,
         key="deploy.target")
    for _ in range(2):
        sync(*((a, b) if first == "a" else (b, a)))
    only, = a.memories()
    assert (only.id, only.key, only.counts_in) == (here.id, "deploy.target", "global")
    out = await remember({"text": "The website deploys to gamma.", "memory_id": only.id, "scope": "project",
                          "expected_revision": only.revision}, ctx(a, SITE))
    assert not out.is_error and [(m.text, m.scope, m.counts_in) for m in a.memories()] == [
        ("The website deploys to gamma.", SITE, SITE)]


async def test_repeating_what_the_owner_replaced_in_his_own_words_changes_nothing(tmp_path):
    store = SkillStore(tmp_path)
    old = save(store, "The website deployment target is alpha.")
    other = save(store, "Write short commit messages.", asked=False)
    await sort(store, about(website="Website"))
    save(store, "The website deployment target is beta, replacing alpha.")
    before = store._facts.snapshot()
    was = next(e for e in before["entries"] + before["archived"] if e["id"] == old.id)
    assert facts.is_superseded(was) and facts.counts_in(was) == SITE
    out = await remember({"text": old.text, "when": "When deploying", "replaces": [other.id]}, ctx(store, SHOP))
    after = store._facts.snapshot()
    assert out.is_error and (after["entries"], after["archived"]) == (before["entries"], before["archived"])


async def test_sorting_a_rule_beside_an_edited_one_of_that_project_keeps_both(tmp_path):
    store = SkillStore(tmp_path)
    text = "When changing the website: check it on a phone."
    fields = {"key": behavior.rule_key("all", text), "when": "When working with the owner", "source_session": "chat",
              "provenance": "user"}
    own = store.save_memory(text, scope=SITE, protected=True, **fields)
    store.save_memory("When changing the website: check it on a tablet.", memory_id=own.id, protected=True,
                      expected_revision=own.revision, provenance="user")
    learned = store.save_memory(text, scope="global", durable=True, **fields)
    await sort(store, about(website="Website"))
    store.reap()
    assert where(store, learned.id) == "global" and {m.id for m in store.memories()} == {own.id, learned.id}


@pytest.mark.parametrize("first", ["a", "b"])
async def test_a_rule_is_not_sorted_onto_the_projects_own_version_of_it(tmp_path, first):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    text = "When changing the website: check it on a phone."
    fields = {"key": behavior.rule_key("all", text), "when": "When working with the owner", "source_session": "chat",
              "provenance": "user"}
    ours = a.save_memory(text, protected=True, **fields)
    await sort(a, about(website="Website"))
    a.save_memory("When changing the website: check it on a tablet.", memory_id=ours.id, protected=True, scope=SITE,
                  expected_revision=ours.revision, provenance="user")
    theirs = b.save_memory(text, durable=True, **fields)
    sync(*((a, b) if first == "a" else (b, a)))
    await sort(b, about(website="Website"))
    sync(a, b)
    for store in (a, b):
        assert sorted((e["text"][-7:], facts.counts_in(e)) for e in store._facts.snapshot()["entries"]) == [
            (" phone.", "global"), ("tablet.", SITE)]
    assert where(b, theirs.id) == "global"


async def correct(store, kept, text, **kw):
    """The correction of a sorted memory, from its project and for it alone."""
    return await remember({"text": text, "memory_id": kept.id, "expected_revision": kept.revision, "scope": "project",
                           **kw}, ctx(store, SITE))


async def test_a_correction_for_one_project_takes_no_name_that_holds_for_all(tmp_path):
    store = SkillStore(tmp_path)
    alex = save(store, "The user's preferred name is Alex.")
    sam = save(store, "On the website, the user goes by Sam.")
    await sort(store, about(website="Website"))
    out = await correct(store, sam, "The user's preferred name is Pat on the website.", user_requested=True)
    assert not out.is_error and {m.id: (m.key, m.counts_in) for m in store.memories()} == {
        alex.id: ("profile.name", "global"), sam.id: (None, SITE)}


@pytest.mark.parametrize("scope", [{"scope": "project"}, {}])
@pytest.mark.parametrize("elsewhere", [SHOP, "global"])
async def test_a_sorted_memory_replaces_nothing_told_outside_its_project(tmp_path, elsewhere, scope):
    store = SkillStore(tmp_path)
    theirs = save(store, "The shop deployment target is alpha.", asked=False, scope=elsewhere)
    ours = save(store, "The website deployment target is alpha.", asked=False)
    await sort(store, about(website="Website"))
    out = await correct(store, ours, "The website deployment target is beta, replacing alpha.", replaces=[theirs.id])
    assert out.is_error and f"scoped to {elsewhere}" in out.text
    out = await remember({"text": "The website deployment target is beta, replacing alpha.", "memory_id": ours.id,
                          "expected_revision": ours.revision, **scope}, ctx(store, SITE))
    store.reap()
    assert not out.is_error and {m.id: m.counts_in for m in store.memories()} == {theirs.id: elsewhere, ours.id: SITE}


async def test_a_sorted_memory_still_replaces_what_its_project_is_told(tmp_path):
    store = SkillStore(tmp_path)
    old = save(store, "The website deployment target is alpha.", asked=False)
    other = save(store, "The website cache lives in run.", asked=False)
    ours = save(store, "The website is served by nginx.", asked=False)
    await sort(store, about(website="Website"))
    text = "The website deployment target is beta, replacing alpha."
    # A project's own memory replaces none saved for every project.
    out = await correct(store, ours, text, replaces=[other.id])
    assert out.is_error and "memory_id" in out.text
    out = await remember({"text": text, "memory_id": ours.id, "expected_revision": ours.revision,
                          "replaces": [other.id]}, ctx(store, SITE))
    assert not out.is_error and [(m.id, m.counts_in) for m in store.memories()] == [(ours.id, SITE)]
    assert old.id not in [m.id for m in store.memories()]


async def test_the_learner_replaces_nothing_told_elsewhere_with_a_projects_correction(tmp_path):
    store = SkillStore(tmp_path)
    default = save(store, "The default deployment target is alpha.", asked=False)
    site = save(store, "The website deployment target is alpha.", asked=False)
    assert store.place_memory(site.id, SITE, expected_revision=site.revision)
    assert not (await correct(store, site, "The website deployment target is beta, replacing alpha.")).is_error
    before = store._facts.snapshot()["entries"]
    assert not store.propose_memory_supersession(default.id, site.id, old_revision=default.revision,
                                                 new_revision=entry(store, site.id)["revision"])
    assert store._facts.snapshot()["entries"] == before


@pytest.mark.parametrize("named", [True, False])
@pytest.mark.parametrize("scope", [{}, {"scope": SITE}])
async def test_a_projects_rule_never_moves_onto_one_told_everywhere(tmp_path, scope, named):
    store, other = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    text = "When changing the website: check it on a phone."
    fields = {"key": behavior.rule_key("all", text), "when": "When working with the owner", "source_session": "chat",
              "provenance": "user"}
    learned = store.save_memory(text, durable=True, **fields)
    assert store.place_memory(learned.id, SITE, expected_revision=learned.revision)
    learned = store.save_memory("When changing the website: check it on a tablet.", memory_id=learned.id, durable=True,
                                expected_revision=learned.revision, provenance="user", **scope)
    other.save_memory(text, protected=True, **fields)
    sync(store, other)
    before = store._facts.snapshot()
    assert sorted((e["text"][-7:], facts.counts_in(e)) for e in before["entries"]) == [(" phone.", "global"), ("tablet.", SITE)]
    with pytest.raises(ValueError, match="already holds"):
        store.save_memory(learned.text, memory_id=learned.id, expected_revision=learned.revision, scope="global",
                          durable=True, automatic=True, provenance="user", key=fields["key"] if named or scope else None)
    if not scope:
        with pytest.raises(ValueError, match="already holds"):
            store.place_memory(learned.id, "", expected_revision=learned.revision)
    assert store._facts.snapshot()["entries"] == before["entries"]


@pytest.mark.parametrize("scope", [{}, {"scope": "global"}])
async def test_a_sorted_memory_takes_a_key_only_to_hold_everywhere(tmp_path, scope):
    store = SkillStore(tmp_path)
    kept = save(store, "The website deploys to alpha.", asked=False)
    await sort(store, about(website="Website"))
    before = store._facts.snapshot()["entries"]
    for call in ({"text": kept.text}, {"text": "The website deploys to beta.", "memory_id": kept.id,
                                       "expected_revision": kept.revision}):
        out = await remember({"when": "When deploying", "key": "deploy.target", **call, **scope}, ctx(store, SITE))
        if not scope:
            assert out.is_error and "without the key" in out.text and store._facts.snapshot()["entries"] == before
    if scope:
        assert not out.is_error and where(store, kept.id) == "global"
    else:
        out = await remember({"text": "The user's preferred name is Pat on the website.", "memory_id": kept.id,
                              "expected_revision": kept.revision}, ctx(store, SITE))
        assert not out.is_error and [(m.key, m.counts_in) for m in store.memories()] == [(None, SITE)]


async def test_a_rule_a_project_has_its_own_version_of_can_still_be_learned_for_all(tmp_path):
    store = SkillStore(tmp_path)
    text = "When changing the website: check it on a phone."
    fields = {"key": behavior.rule_key("all", text), "when": "When working with the owner", "source_session": "chat",
              "provenance": "user"}
    own = store.save_memory(text, protected=True, **fields)
    await sort(store, about(website="Website"))
    store.save_memory("When changing the website: check it on a tablet.", memory_id=own.id, protected=True, scope=SITE,
                      expected_revision=own.revision, provenance="user")
    learned = store.save_memory(text, durable=True, automatic=True, **fields)
    store.reap()
    assert {m.id: (m.text[-7:], m.counts_in) for m in store.memories()} == {
        own.id: ("tablet.", SITE), learned.id: (" phone.", "global")}


@pytest.mark.parametrize("scope", [{}, {"scope": "project"}, {"scope": "global"}])
async def test_a_sorted_memory_takes_the_users_name_only_when_told_for_everywhere(tmp_path, scope):
    store = SkillStore(tmp_path)
    kept = save(store, "On the website, the user goes by Sam.")
    alex = save(store, "The user's preferred name is Alex.")
    await sort(store, about(website="Website"))
    call = {"text": "The user's preferred name is Pat on the website.", "user_requested": True,
            "memory_id": kept.id, "expected_revision": kept.revision, **scope}
    out = await remember(call, ctx(store, SITE))
    everywhere = scope.get("scope") == "global"
    if everywhere:  # the name he has there is corrected by its own ID
        assert out.is_error and f"profile.name exists as [{alex.id} r1]" in out.text
        out = await remember({**call, "memory_id": alex.id, "expected_revision": 1}, ctx(store, SITE))
    assert not out.is_error
    assert {m.text: m.key for m in store.memories()} == {
        call["text"]: "profile.name" if everywhere else None,
        **({kept.text: None} if everywhere else {alex.text: "profile.name"})}

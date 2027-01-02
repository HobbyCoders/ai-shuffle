"""The one-time sort of what was saved for every project (fluid.codemode.sorting)."""
from __future__ import annotations

import json
import re
import time

import pytest
from fluid.codemode import SkillStore, behavior, facts, sorting
from fluid.providers.base import StreamChunk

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
        assert new["scope"] == ("global" if old["id"] == style.id else SITE)
        for field in ("text", "when", "protected", "provenance", "saved_by", "key", "updated_at", "expires_at", "durable"):
            assert new.get(field) == old.get(field), field
    # Shown as new, with where it was to go back to, also when the user asked for it.
    assert facts.learned_change(entry(store, site.id))["before"]["scope"] == "global"
    assert facts.learned_change(entry(store, style.id)) is None
    row = json.loads((tmp_path / ".synthesis-log.jsonl").read_text().splitlines()[-1])
    assert row["kind"] == "memory-sort" and len(row["changed"]) == 3


async def test_it_runs_once(tmp_path):
    store = SkillStore(tmp_path)
    save(store, "The website deploys with make release.")
    await sort(store, about())
    later, model = save(store, "The website needs Node 24."), about(website="Website")
    assert await sort(store, model) == [] and model.prompts == []
    assert entry(store, later.id)["scope"] == "global"


async def test_what_someone_placed_on_purpose_is_not_listed(tmp_path):
    store = SkillStore(tmp_path)
    # Written on the Memory page: no chat behind it.
    store.save_memory("The website is mine alone.", provenance="user", protected=True, when="When asked")
    widened = save(store, "The website style is for everything.", asked=False, scope=SITE)
    store.move_memory(widened.id, "global", expected_revision=widened.revision)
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
    assert entry(store, kept.id)["scope"] == "global"


async def test_a_failed_call_waits_and_goes_on_from_there(tmp_path, monkeypatch):
    monkeypatch.setattr(sorting, "PROMPT_CHARS", 10)  # one memory a call
    store = SkillStore(tmp_path)
    first, second = save(store, "The website deploys by hand."), save(store, "The shop sells tea.")
    failing = about(website="Website", shop="Shop")
    failing.fail = {2}
    await sort(store, failing)
    assert entry(store, first.id)["scope"] == SITE and entry(store, second.id)["scope"] == "global"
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
    assert entry(store, kept.id)["scope"] == "global"


async def test_it_stays_when_it_has_no_place_there(tmp_path):
    store = SkillStore(tmp_path)
    taken = save(store, "The website port is 8080.", asked=False, key="web.port")
    save(store, "The website port is 9090.", asked=False, key="web.port", scope=SITE)
    gone = save(store, "The website host is alpha.", asked=False, key="web.host")
    there = save(store, "The website host is beta.", asked=False, key="web.host", scope=SITE)
    store.delete_memory(there.id, explicit=True)
    for n in range(behavior.MAX_LEARNED_RULES):
        text = f"When doing task {n}: do it well."
        store.save_memory(text, provenance="user", durable=True, key=behavior.rule_key("all", text), scope=SITE,
                          when="When working with the owner")
    text = "When changing the website: check it on a phone."
    rule = store.save_memory(text, provenance="user", durable=True, key=behavior.rule_key("all", text),
                             when="When working with the owner")
    assert await sort(store, about(website="Website")) == []
    assert {entry(store, m.id)["scope"] for m in (taken, gone, rule)} == {"global"}


@pytest.mark.parametrize("asked", [True, False])
async def test_workers_agree_and_an_undo_is_not_sorted_again(tmp_path, asked):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    kept = save(a, "The website deploys with make release.", asked=asked)
    sync(a, b)
    await sort(a, about(website="Website"))
    sync(a, b)
    theirs = next(e for e in b._facts.snapshot()["entries"])
    assert theirs["scope"] == SITE and facts.learned_change(theirs)
    assert a.move_memory(kept.id, "global", expected_revision=entry(a, kept.id)["revision"], undo=True)
    sync(a, b)
    model = about(website="Website")
    assert await sort(b, model) == [] and model.prompts == []
    for store in (a, b):
        only, = store._facts.snapshot()["entries"]
        assert only["scope"] == "global" and facts.learned_change(only) is None


@pytest.mark.parametrize("asked", [True, False])
async def test_a_correction_made_apart_from_the_move_keeps_its_words(tmp_path, asked):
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
        assert only["text"] == "The website deploys with make ship."
    assert len({e["scope"] for s in (a, b) for e in s._facts.snapshot()["entries"]}) == 1


async def test_each_worker_sorts_only_what_was_made_on_it(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    kept = save(a, "The website deploys with make release.")
    sync(a, b)
    theirs = about(website="Website")
    assert await sort(b, theirs) == [] and theirs.prompts == []
    assert await sort(a, about(website="Website")) == [f"moved-memory:{kept.id}"]
    sync(a, b)
    for store in (a, b):
        only, = store._facts.snapshot()["entries"]
        assert only["scope"] == SITE and facts.learned_change(only)
    assert b.move_memory(only["id"], "global", expected_revision=only["revision"], undo=True)
    sync(a, b)
    assert {e["scope"] for s in (a, b) for e in s._facts.snapshot()["entries"]} == {"global"}


async def test_what_it_replaced_does_not_come_back(tmp_path):
    store = SkillStore(tmp_path)
    old = save(store, "The website deploys by hand.")
    new = save(store, "The website deploys with make release.", replaces=[old.id])
    assert await sort(store, about(website="Website")) == [f"moved-memory:{new.id}"]
    assert [m.id for m in store.memories()] == [new.id]
    assert store.move_memory(new.id, "global", expected_revision=entry(store, new.id)["revision"], undo=True)
    assert [m.id for m in store.memories()] == [new.id]


@pytest.mark.parametrize("first", ["a", "b"])
async def test_a_duplicate_merged_on_another_worker_does_not_come_back(tmp_path, first):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    texts = ["When changing the website: check it on a phone.", "When changing the website: look at it on a phone."]
    keeper, twin = (b.save_memory(t, provenance="user", durable=True, key=behavior.rule_key("all", t),
                                  when="When working with the owner", source_session="chat") for t in texts)
    sync(a, b)
    here = {e["text"]: e["id"] for e in a._facts.snapshot()["entries"]}
    merging = synth(a, Reply(lambda p: f'<merge-rules keep="{here[texts[0]]}" replaces="{here[texts[1]]}"/>'))
    assert f"merged-rule:{here[texts[1]]}" in await merging.merge_duplicate_rules()
    only_keeper = Reply(lambda p: f'<about id="{keeper.id}" project="P2"/>')
    assert await sort(b, only_keeper, {SHOP: "Shop", SITE: "Website"}) == [f"moved-memory:{keeper.id}"]
    for _ in range(3):
        sync(*((a, b) if first == "a" else (b, a)))
    for store in (a, b):
        assert [(e["text"], e["scope"]) for e in store._facts.snapshot()["entries"]] == [(texts[0], SITE)]


@pytest.mark.parametrize("first", ["a", "b"])
async def test_an_undo_holds_over_a_late_worker(tmp_path, first, monkeypatch):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    kept = save(a, "The website deploys with make release.")
    sync(a, b)
    await sort(a, about(website="Website"))
    sync(a, b)
    # B changes something other than its words or place while it is away.
    with facts.file_transaction(b._facts.lock):
        doc = b._facts._prepare()
        b._facts._bump_metadata(doc, doc["entries"][0])
        b._facts._write(doc)
    assert a.move_memory(kept.id, "global", expected_revision=entry(a, kept.id)["revision"], undo=True)
    later = time.time() + facts.HISTORY_TTL + 86400
    monkeypatch.setattr(facts.time, "time", lambda: later)
    for _ in range(2):
        sync(*((a, b) if first == "a" else (b, a)))
    assert {e["scope"] for s in (a, b) for e in s._facts.snapshot()["entries"]} == {"global"}


async def test_a_memory_from_before_scopes_goes_back_to_everywhere(tmp_path):
    store = SkillStore(tmp_path)
    kept = save(store, "The website deploys with make release.")
    doc = store._facts.snapshot()
    doc["entries"][0].pop("scope")
    store._save_memories(doc)
    assert await sort(store, about(website="Website"))
    assert facts.learned_change(entry(store, kept.id))["before"]["scope"] == "global"


async def test_a_move_that_could_not_be_written_is_tried_again(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    kept = save(store, "The website deploys with make release.")
    move = SkillStore.move_memory

    def full(*a, **k):
        raise facts.MemoryStorageError("disk full")
    monkeypatch.setattr(SkillStore, "move_memory", full)
    await sort(store, about(website="Website"))
    monkeypatch.setattr(SkillStore, "move_memory", move)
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
    assert entry(store, kept.id)["scope"] == "global"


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

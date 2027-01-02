"""One current memory per topic: explicit replaces, key-slot collisions and
write-time overlap hints. There is no special pref.* style: an owner rule is
an ordinary memory with a when-line (see test_memory_when_index.py)."""
from __future__ import annotations

import re

import pytest

from fluid.codemode.behavior import rule_key
from fluid.codemode.facts import global_id
from fluid.codemode.skills import SkillStore
from fluid.tools.builtins.recall import handler as recall
from fluid.tools.builtins.remember import handler as remember
from fluid.tools.registry import ToolCtx

from tests.fixtures.memory_routing import PREFERENCE, ROUTING, UNRELATED, UNRELATED_RULE

ROUTING_WORDS = re.compile(r"\b(?:opus|sol|astra|sonnet|fable)\b", re.I)
WHEN = "When choosing a model for a subagent"


def ctx(store, project=None):
    extra = {"memory_store": store, "recall_store": store}
    if project:
        extra["memory_project"] = project
    return ToolCtx(extra=extra)


def seed(store):
    """The routing rows and unrelated facts, saved the way they were in the live store."""
    ids = []
    for text, key, protected in ROUTING:
        tier = {"protected": True} if protected else {"durable": True}
        ids.append(store.save_memory(text, key=key, **tier).id)
    for text in UNRELATED:
        store.save_memory(text, protected=True)
    return ids


def live_routing(store):
    return [e for e in store.memories() if ROUTING_WORDS.search(e.text) and not e.superseded_by]


def entry(store, mid):
    return next(e for e in store.memories() + store.archived_memories() if e.id == mid)


async def test_update_path_leaves_exactly_one_live_routing_preference(tmp_path):
    store = SkillStore(tmp_path)
    ids = seed(store)
    assert len(live_routing(store)) == len(ROUTING)

    # A first save of the folded rule: nothing changes, but the receipt points
    # at the rows on the same subject.
    first = await remember({"text": PREFERENCE, "key": "subagent_models", "when": WHEN,
                            "user_requested": True}, ctx(store))
    assert not first.is_error
    assert "Similar saved facts: [" in first.text and "replaces=[" in first.text
    hinted = re.findall(r"\[(m\d+) r\d+\]", first.text.split("Similar saved facts:", 1)[1])
    assert 1 <= len(hinted) <= 3 and set(hinted) <= set(ids)
    assert len(live_routing(store)) == len(ROUTING) + 1  # a hint is not a change

    # The retry the hint asks for folds every older row in.
    done = await remember({"text": PREFERENCE, "key": "subagent_models", "when": WHEN,
                           "user_requested": True, "replaces": ids}, ctx(store))
    assert not done.is_error, done.text
    assert "Replaced (archived" in done.text
    assert all(f"[{mid}]" in done.text.split("Replaced", 1)[1] for mid in ids)
    [pref] = live_routing(store)
    assert pref.key == "subagent_models" and pref.protected

    # Archived, not deleted: text, revision history and the link stay.
    for mid, (text, _, protected) in zip(ids, ROUTING):
        old = entry(store, mid)
        assert old.text == text and old.protected == protected
        assert old.superseded_by == global_id(vars(pref)) and old.supersession_confirmed
        assert mid in {e.id for e in store.archived_memories()}
    doc = store._facts.snapshot()
    assert not doc["tombstones"] and not doc.get("forgotten")

    # Recall still finds them, labelled with the local successor ID.
    found = await recall({"query": "Astra subagent", "limit": 10}, ctx(store))
    assert f"superseded by [{pref.id}]; not current" in found.text

    # The snapshot lists one routing memory, by its when-line.
    section = store.render_memory_section()
    assert section.count(WHEN) == 1 and f"[{pref.id} r1; session] {WHEN}" in section
    assert not any(ROUTING_WORDS.search(line) for line in section.splitlines())
    assert "conflict" not in section


async def test_new_save_on_an_existing_pref_key_names_the_slot_for_one_retry(tmp_path):
    store = SkillStore(tmp_path)
    first = store.save_memory(PREFERENCE, key="subagent_models", protected=True)
    out = await remember({"text": PREFERENCE + " Haiku for eligibility checks.", "when": WHEN,
                          "key": "subagent_models", "user_requested": True}, ctx(store))
    assert out.is_error
    assert (f"subagent_models exists as [{first.id} r1]; pass memory_id={first.id} "
            "expected_revision=1 to update it") in out.text
    retry = await remember({"text": PREFERENCE + " Haiku for eligibility checks.",
                            "key": "subagent_models", "user_requested": True,
                            "memory_id": first.id, "expected_revision": 1}, ctx(store))
    assert not retry.is_error and f"Saved [{first.id}] revision 2" in retry.text
    assert [e.id for e in store.memories() if e.key == "subagent_models"] == [first.id]


async def test_key_correction_targets_the_current_slot_not_archived_predecessors(tmp_path):
    store = SkillStore(tmp_path)
    old = store.save_memory("Deploy rule: ask before every deploy.", key="deploy",
                            protected=True)
    new = store.save_memory("Deploy rule: deploy from main without asking.",
                            key="deploy_rules", protected=True, replaces=[old.id])
    # Renaming the successor's slot leaves the archived predecessor under the
    # same key: the key-addressed correction must pick the current value.
    new = store.save_memory(new.text + " Verify live.", key="deploy", protected=True,
                            memory_id=new.id, expected_revision=new.revision)
    assert new.key == "deploy"
    out = await remember({"text": "Deploy rule: deploy from main without asking; verify live.",
                          "key": "deploy", "expected_revision": new.revision,
                          "user_requested": True}, ctx(store))
    assert not out.is_error, out.text
    assert f"Saved [{new.id}]" in out.text
    assert entry(store, old.id).text == "Deploy rule: ask before every deploy."


async def test_agent_save_cannot_replace_an_owner_saved_fact(tmp_path):
    store = SkillStore(tmp_path)
    owner = store.save_memory(ROUTING[0][0], protected=True)
    agent = store.save_memory(ROUTING[5][0], durable=True)
    before = store._facts.snapshot()
    out = await remember({"text": PREFERENCE, "replaces": [owner.id, agent.id]}, ctx(store))
    assert out.is_error
    assert f"[{owner.id}] was saved at the user's request" in out.text
    assert "user_requested=true" in out.text and "Nothing was saved" in out.text
    after = store._facts.snapshot()
    assert after["entries"] == before["entries"] and after["next_id"] == before["next_id"]

    # Agent-saved targets are the agent's to replace.
    ok = await remember({"text": PREFERENCE, "when": WHEN, "replaces": [agent.id]}, ctx(store))
    assert not ok.is_error and f"[{agent.id}]" in ok.text.split("Replaced", 1)[1]
    assert entry(store, agent.id).superseded_by
    assert not entry(store, owner.id).superseded_by


async def test_replaces_refuses_unknown_ids_and_incompatible_scopes(tmp_path):
    store = SkillStore(tmp_path)
    shared = store.save_memory(ROUTING[0][0], protected=True)
    local = store.save_memory(ROUTING[1][0], protected=True, scope="project:one")
    out = await remember({"text": PREFERENCE, "user_requested": True,
                          "replaces": ["m999"]}, ctx(store))
    assert out.is_error and "unknown memory ID [m999]" in out.text
    # A project exception cannot supersede a global rule ...
    out = await remember({"text": PREFERENCE, "user_requested": True, "scope": "project",
                          "replaces": [shared.id]}, ctx(store, "project:one"))
    assert out.is_error and "scoped to global" in out.text
    assert not entry(store, shared.id).superseded_by
    # ... while a global rule can replace a project one.
    out = await remember({"text": PREFERENCE, "user_requested": True, "when": WHEN,
                          "replaces": [local.id]}, ctx(store, "project:one"))
    assert not out.is_error and entry(store, local.id).superseded_by
    out = await remember({"text": "x" * 10, "replaces": "m1"}, ctx(store))
    assert out.is_error


def test_replacement_replicates_and_forget_restores_the_predecessors(tmp_path):
    a = SkillStore(tmp_path / "a")
    b = SkillStore(tmp_path / "b")
    ids = seed(a)
    b._facts.merge(a._facts.export())
    # A replica-origin fact is addressed by the ID that store shows for it.
    b_rule = b.save_memory("Owner rule: route doc-only subagent work to GPT 6.1 Sol.",
                           protected=True)
    a._facts.merge(b._facts.export())
    foreign = next(e.id for e in a.memories() if e.text == b_rule.text)
    assert ":" in foreign
    pref = a.save_memory(PREFERENCE, key="subagent_models", protected=True,
                         replaces=ids + [foreign])
    b._facts.merge(a._facts.export())
    for store in (a, b):
        assert [e.text for e in live_routing(store)] == [PREFERENCE]
        archived = {e.text: e for e in store.archived_memories()}
        for text, _, _ in ROUTING:
            assert archived[text].superseded_by == global_id(vars(pref))
            assert archived[text].supersession_confirmed
        assert archived[b_rule.text].superseded_by == global_id(vars(pref))
    # Merging back is a no-op, not a conflict.
    a._facts.merge(b._facts.export())
    assert [e.text for e in live_routing(a)] == [PREFERENCE]

    # Forget of the replacement is the only deletion; the old rows come back.
    assert a.delete_memory(pref.id, explicit=True)
    assert len(live_routing(a)) == len(ROUTING) + 1


def test_receipt_lists_only_links_that_survived(tmp_path):
    store = SkillStore(tmp_path)
    old = store.save_memory(ROUTING[0][0], protected=True)
    receipt: dict = {}
    pref = store.save_memory(PREFERENCE, protected=True, key="subagent_models",
                             replaces=[old.id], receipt=receipt)
    assert receipt["replaced"] == [old.id]
    again: dict = {}
    store.save_memory(PREFERENCE + " Sonnet for docs.", protected=True, memory_id=pref.id,
                      expected_revision=pref.revision, replaces=[old.id], receipt=again)
    assert again["replaced"] == [] and again["skipped"] == [f"[{old.id}] was already replaced"]


def test_learner_saves_cannot_replace(tmp_path):
    store = SkillStore(tmp_path)
    old = store.save_memory(ROUTING[5][0])
    with pytest.raises(ValueError, match="Only a Remember save"):
        store.save_memory(PREFERENCE, replaces=[old.id])


async def test_overlap_hint_fires_on_routing_rows_and_not_on_unrelated_facts(tmp_path):
    store = SkillStore(tmp_path)
    seed(store)
    unrelated = await remember({"text": UNRELATED_RULE, "key": "ci_policy", "when": "When running CI",
                                "user_requested": True}, ctx(store))
    assert not unrelated.is_error and "Similar saved facts" not in unrelated.text
    # Agent saves on routing get the hint too.
    agent = await remember({"text": "Subagent models: bounded backend code and review on "
                                    "GPT 6.1 Sol, risky or cross-cutting code and UI on Opus.",
                            "when": WHEN}, ctx(store))
    assert "Similar saved facts: [" in agent.text
    # Each fixture routing row, saved anew, points at at least one other.
    for text, _, _ in ROUTING[:5]:
        receipt: dict = {}
        store.save_memory(text + " (restated)", protected=True, receipt=receipt)
        assert receipt["similar"], text
    # Unrelated facts restated point at nothing on routing.
    for text in UNRELATED:
        receipt = {}
        store.save_memory(text + " (restated)", protected=True, receipt=receipt)
        assert not any(ROUTING_WORDS.search(s["text"]) for s in receipt["similar"]), text


async def test_corrections_get_no_overlap_hint(tmp_path):
    store = SkillStore(tmp_path)
    seed(store)
    pref = store.save_memory(PREFERENCE, key="subagent_models", protected=True)
    out = await remember({"text": PREFERENCE + " Haiku for eligibility checks.",
                          "memory_id": pref.id, "expected_revision": pref.revision,
                          "user_requested": True}, ctx(store))
    assert not out.is_error and "Similar saved facts" not in out.text


async def named(store, text, asked, **kw):
    """A save under one name, as an agent's tool call."""
    return await remember({"text": text, "when": "When deploying", "user_requested": asked, **kw}, ctx(store))


def told(store):
    return sorted((m.text, m.key or "", m.protected) for m in store.memories() if not m.superseded_by)


@pytest.mark.parametrize("asked", [True, False])
async def test_a_new_value_under_a_replaced_ones_name_is_told(tmp_path, asked):
    store = SkillStore(tmp_path)
    await named(store, "The deploy target is alpha.", asked, key="deploy.target")
    await named(store, "Deploys go to beta now.", asked, replaces=["m1"])
    before = entry(store, "m1")
    out = await named(store, "The deploy target is gamma.", asked, key="deploy.target")
    assert not out.is_error and told(store) == [
        ("Deploys go to beta now.", "", asked), ("The deploy target is gamma.", "deploy.target", asked)]
    assert entry(store, "m1") == before


@pytest.mark.parametrize("through", [True, False])
async def test_an_agent_saves_nothing_under_a_name_whose_value_the_owner_replaced(tmp_path, through):
    store = SkillStore(tmp_path)
    await named(store, "The deploy target is alpha.", False, key="deploy.target")
    if through:
        await named(store, "Deploys go to alpha two.", False, replaces=["m1"])
    await named(store, "Deploys go to beta now.", True, replaces=["m2" if through else "m1"])
    before = store._facts.snapshot()
    out = await named(store, "The deploy target is gamma.", False, key="deploy.target")
    assert out.is_error and "was itself replaced by" in out.text and store._facts.snapshot() == before
    assert not (await named(store, "The deploy target is gamma.", True, key="deploy.target")).is_error
    assert told(store) == [("Deploys go to beta now.", "", True), ("The deploy target is gamma.", "deploy.target", True)]


async def test_an_agent_cannot_write_over_a_replaced_value_by_its_id(tmp_path):
    store = SkillStore(tmp_path)
    await named(store, "The deploy target is alpha.", False, key="deploy.target")
    await named(store, "Deploys go to beta now.", False, replaces=["m1"])
    before = store._facts.snapshot()
    out = await named(store, "The deploy target is gamma.", False, memory_id="m1", expected_revision=entry(store, "m1").revision)
    assert out.is_error and "correct that fact instead" in out.text and store._facts.snapshot() == before


@pytest.mark.parametrize("words_first", [True, False])
@pytest.mark.parametrize("words, held, new", [(w, h, n) for w in (True, False) for h in (True, False) for n in (True, False)])
async def test_a_name_goes_to_its_holder_before_a_memory_in_the_same_words(tmp_path, words_first, words, held, new):
    store = SkillStore(tmp_path)
    cache, target = "The cache lives in tmp.", "The deploy target is alpha."
    saves = [lambda: named(store, cache, words), lambda: named(store, target, held, key="deploy.target")]
    for make in saves if words_first else saves[::-1]:
        assert not (await make()).is_error
    before = store._facts.snapshot()
    out = await named(store, cache, new, key="deploy.target")
    if held:  # the owner's value is replaced only by its ID and revision
        assert out.is_error and store._facts.snapshot() == before
        assert not new or "deploy.target exists as [" in out.text
    else:
        assert not out.is_error and told(store) == [(cache, "", words), (cache, "deploy.target", new)]


async def test_an_old_value_does_not_take_its_name_back_from_the_owners(tmp_path):
    store = SkillStore(tmp_path)
    await named(store, "The deploy target is alpha.", False, key="deploy.target")
    await named(store, "Deploys go to beta now.", False, replaces=["m1"])
    await named(store, "The deploy target is gamma.", True, key="deploy.target")
    before = store._facts.snapshot()
    out = await named(store, "The deploy target is alpha.", True)
    assert out.is_error and "deploy.target exists as [m3 r1]" in out.text and store._facts.snapshot() == before


async def test_the_learner_saves_nothing_under_a_replaced_ones_name(tmp_path):
    store = SkillStore(tmp_path)
    await named(store, "The deploy target is alpha.", False, key="deploy.target")
    await named(store, "Deploys go to beta now.", False, replaces=["m1"])
    before = store._facts.snapshot()
    with pytest.raises(ValueError, match="was itself replaced by"):
        store.save_memory("The deploy target is gamma.", key="deploy.target", provenance="session", automatic=True)
    assert store._facts.snapshot() == before


def sync(a, b):
    ours, theirs = a._facts.export(), b._facts.export()
    a._facts.merge(theirs)
    b._facts.merge(ours)


@pytest.mark.parametrize("new", ["The deploy target is gamma.", "The deploy target is ALPHA."])
@pytest.mark.parametrize("owner_first", [True, False])
async def test_the_owners_copy_of_a_name_answers_for_it_after_a_sync(tmp_path, owner_first, new):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    alpha = "The deploy target is alpha."
    first, second = (b, a) if owner_first else (a, b)
    if "gamma" in new:
        await named(a, new, True)
    await named(a, alpha, False, key="deploy.target")
    await named(b, alpha, True, key="deploy.target")
    first._facts.merge(second._facts.export())
    before = first._facts.snapshot()
    out = await named(first, new, True, key="deploy.target")
    assert out.is_error and "deploy.target exists as [" in out.text and first._facts.snapshot() == before


@pytest.mark.parametrize("by_id", [True, False])
async def test_a_value_that_lost_a_sync_does_not_take_its_name_back(tmp_path, by_id):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    alpha = a.save_memory("The deploy target is alpha.", key="deploy.target", protected=True)
    sync(a, b)
    a.save_memory("The deploy target is alpha two.", memory_id=alpha.id, expected_revision=1, protected=True)
    there, = b.memories()
    b.save_memory("The deploy target is beta.", memory_id=there.id, expected_revision=1, protected=True)
    a._facts.merge(b._facts.export())
    assert b.delete_memory(b.memories()[0].id, explicit=True)
    b.save_memory("Deploys are done by hand.", key="deploy.target", protected=True, restore=True)
    sync(a, b)
    (held,), (past,) = a.memories(), a.archived_memories()
    assert held.text == "Deploys are done by hand." and held.protected
    before = a._facts.snapshot()
    with pytest.raises(ValueError, match="deploy.target exists as"):
        a.save_memory(past.text, protected=True)
    assert a._facts.snapshot() == before
    # Named by its ID, or naming the one it replaces, it comes back.
    call = {"memory_id": past.id, "expected_revision": past.revision} if by_id else {"replaces": [held.id]}
    assert a.save_memory(past.text, protected=True, **call).text == past.text
    assert [m.text for m in a.memories()] == [past.text]


@pytest.mark.parametrize("durable", [True, False])
async def test_a_memory_in_the_same_words_is_no_way_to_a_name_the_owner_replaced(tmp_path, durable):
    store = SkillStore(tmp_path)
    await named(store, "The deploy target is alpha.", False, key="deploy.target")
    await named(store, "Deploys go to beta now.", True, replaces=["m1"])
    store.save_memory("The deploy target is gamma.", provenance="session", automatic=not durable, durable=durable)
    out = await named(store, "The deploy target is gamma.", False, key="deploy.target")
    # Its own save already says it, so that one is renewed as it is.
    assert out.is_error != durable and ("was itself replaced by" in out.text) != durable
    assert [m.key for m in store.memories()] == [None, None]


async def test_archived_words_can_be_saved_under_a_free_name(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    await named(a, "The deploy target is alpha.", False, key="deploy.target")
    a.retire_memory("m1", reason="low-value", expected_revision=1)
    await named(b, "The deploy target is beta.", True, key="deploy.target")
    sync(a, b)
    refused = await named(a, "The deploy target is alpha.", True)
    assert refused.is_error and "deploy.target exists as [" in refused.text
    for asked in (False, True):
        out = await named(a, "The deploy target is alpha.", asked, key="deploy.backup")
        assert not out.is_error and told(a) == [("The deploy target is alpha.", "deploy.backup", asked),
                                                ("The deploy target is beta.", "deploy.target", True)]


async def test_a_synced_copy_of_a_replaced_value_does_not_take_its_name_back(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    alpha = "The deploy target is alpha."
    await named(a, alpha, False, key="deploy.target")
    await named(a, "Deploys go to beta now.", True, replaces=["m1"])
    b.save_memory(alpha, provenance="session", automatic=True)
    a._facts.merge(b._facts.export())
    before = a._facts.snapshot()
    out = await named(a, alpha, False, key="deploy.target")
    assert out.is_error and "was itself replaced by" in out.text and a._facts.snapshot() == before


async def test_an_archived_value_does_not_bring_back_a_name_the_owner_replaced(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    await named(a, "The deploy target is gamma.", False, key="deploy.target")
    a.retire_memory("m1", reason="low-value", expected_revision=1)
    await named(b, "The deploy target is alpha.", False, key="deploy.target")
    await named(b, "Deploys go to beta now.", True, replaces=["m1"])
    sync(a, b)
    before = a._facts.snapshot()
    out = await named(a, "The deploy target is gamma.", False)
    assert out.is_error and "was itself replaced by" in out.text and a._facts.snapshot() == before


@pytest.mark.parametrize("mine, asked", [(False, False), (False, True), (True, True)])
async def test_a_memory_does_not_move_onto_a_name_another_of_the_owners_has(tmp_path, mine, asked):
    store = SkillStore(tmp_path)
    await named(store, "The cache lives in tmp.", mine)
    await named(store, "The deploy target is alpha.", True, key="deploy.target")
    before = store._facts.snapshot()
    call = {"memory_id": "m1", "expected_revision": 1}
    out = await named(store, "The cache lives in run.", asked, key="deploy.target", **call)
    assert out.is_error and "deploy.target exists as [m2 r1]" in out.text and store._facts.snapshot() == before
    assert not (await named(store, "The cache lives in run.", asked, key="cache.place", **call)).is_error


async def test_saving_a_replaced_value_again_names_the_one_that_stands(tmp_path):
    store = SkillStore(tmp_path)
    await named(store, "The deploy target is alpha.", False, key="deploy.target")
    await named(store, "Deploys go to beta now.", True, replaces=["m1"])
    out = await named(store, "The deploy target is alpha.", False, key="deploy.target")
    assert out.is_error and "[m2 r1] stays the current fact" in out.text


async def test_an_archived_memory_does_not_come_back_under_another_name_than_asked(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    gamma = "The deploy target is gamma."
    await named(a, gamma, False, key="deploy.target")
    a.retire_memory("m1", reason="low-value", expected_revision=1)
    await named(b, "The deploy target is alpha.", False, key="deploy.target")
    await named(b, "Deploys go to beta now.", True, replaces=["m1"])
    sync(a, b)
    assert not (await named(a, gamma, False, key="deploy.backup")).is_error
    assert {m.text: m.key for m in a.memories()} == {"Deploys go to beta now.": None, gamma: "deploy.backup"}


@pytest.mark.parametrize("key", [{}, {"key": "deploy.target"}])
async def test_a_memory_does_not_move_to_where_another_of_the_owners_has_its_name(tmp_path, key):
    store = SkillStore(tmp_path)
    store.save_memory("Here deploys go to one.", key="deploy.target", scope="project:one", protected=True)
    await named(store, "The deploy target is alpha.", True, key="deploy.target", scope="global")
    before = store._facts.snapshot()
    call = {"memory_id": "m1", "expected_revision": 1, "scope": "global"}
    out = await named(store, "Deploys go to one everywhere.", True, **call, **key)
    assert out.is_error and "deploy.target exists as [m2 r1]" in out.text and store._facts.snapshot() == before


async def test_an_agent_moves_no_memory_onto_a_name_whose_value_the_owner_replaced(tmp_path):
    store = SkillStore(tmp_path)
    await named(store, "The deploy target is alpha.", False, key="deploy.target")
    await named(store, "Deploys go to beta now.", True, replaces=["m1"])
    await named(store, "The cache lives in tmp.", False)
    before, call = store._facts.snapshot(), {"memory_id": "m3", "expected_revision": 1, "key": "deploy.target"}
    out = await named(store, "The deploy target is gamma.", False, **call)
    assert out.is_error and "was itself replaced by" in out.text and store._facts.snapshot() == before
    assert not (await named(store, "The deploy target is gamma.", True, **call)).is_error


async def test_a_revision_alone_names_no_memory_of_the_owners(tmp_path):
    store = SkillStore(tmp_path)
    await named(store, "The user's preferred name is Alex.", True)
    before = store._facts.snapshot()
    out = await named(store, "The user's preferred name is Pat.", True, expected_revision=1)
    assert out.is_error and "profile.name exists as [m1 r1]" in out.text and store._facts.snapshot() == before


async def test_a_memory_moves_onto_a_name_whose_value_it_replaces_or_an_agent_gave(tmp_path):
    for owners in (True, False):
        store = SkillStore(tmp_path / str(owners))
        await named(store, "The cache lives in tmp.", True)
        await named(store, "The deploy target is alpha.", owners, key="deploy.target")
        call = {"memory_id": "m1", "expected_revision": 1, **({"replaces": ["m2"]} if owners else {})}
        assert not (await named(store, "Deploys go to beta now.", True, key="deploy.target", **call)).is_error
        assert [(m.text, m.key) for m in store.memories()] == [("Deploys go to beta now.", "deploy.target")]


async def test_an_agent_corrects_its_own_value_under_a_name_once_replaced(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    await named(a, "The deploy target is alpha.", False, key="deploy.target")
    await named(a, "Deploys go to beta now.", True, replaces=["m1"])
    await named(b, "The deploy target is gamma.", False, key="deploy.target")
    sync(a, b)
    call = {"memory_id": "m1", "expected_revision": 1, "key": "deploy.target"}
    assert not (await named(b, "The deploy target is delta.", False, **call)).is_error


async def test_an_archived_memory_without_a_name_comes_back_as_itself(tmp_path):
    store = SkillStore(tmp_path)
    await named(store, "The deploy target is alpha.", False)
    store.retire_memory("m1", reason="low-value", expected_revision=1)
    assert not (await named(store, "The deploy target is alpha.", True, key="deploy.target")).is_error
    assert [(m.id, m.key) for m in store.memories()] == [("m1", "deploy.target")]


async def test_repeating_what_is_saved_changes_no_name(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    alpha = "The deploy target is alpha."
    await named(a, alpha, False, key="deploy.target")
    await named(b, alpha, True, key="deploy.target")
    sync(a, b)
    for store in (a, b):
        ids = {m.id for m in store.memories()}
        for key in ("deploy.target", "deploy.backup"):
            assert not (await named(store, alpha, False, key=key)).is_error
        assert {m.id for m in store.memories()} == ids and {m.key for m in store.memories()} == {"deploy.target"}


async def test_an_agent_brings_no_old_value_back_under_a_new_name(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    await named(a, "The deploy target is alpha.", False, key="deploy.target")
    await named(a, "Deploys go to beta now.", True, replaces=["m1"])
    out = await named(a, "The deploy target is alpha.", False, key="deploy.backup")
    assert out.is_error and "[m2 r1] stays the current fact" in out.text
    await named(b, "The cache lives in tmp.", False, key="cache.place")
    c = SkillStore(tmp_path / "c")
    await named(c, "The cache lives in run.", True, key="cache.place")
    sync(b, c)
    out = await named(b, "The cache lives in tmp.", False, key="cache.old")
    assert out.is_error and "an older version of" in out.text


@pytest.mark.parametrize("theirs, older, newer", [
    ("The deploy target is gamma.", "The deploy target is alpha.", "Deploys go to beta now."),
    ("Use Opus for code reviews.", "Use Sonnet for code reviews, replacing Opus.", "Use Haiku for code reviews."),
])
async def test_no_save_brings_an_older_value_back_in_place_of_the_owners(tmp_path, theirs, older, newer):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    await named(a, theirs, True, key="deploy.target")
    await named(b, older, True, key="deploy.target")
    await named(b, newer, True, replaces=["m1"])
    sync(a, b)
    before = b._facts.snapshot()
    move = {"memory_id": "m2", "expected_revision": 1, "scope": "project:one", "protected": True}
    with pytest.raises(ValueError, match=r"deploy.target exists as .* would bring \[m1\] back .* Forget \[m1\] first"):
        b.save_memory("Here it is as before.", **move)
    assert b._facts.snapshot() == before
    assert b.delete_memory("m1", explicit=True)
    b.save_memory("Here it is as before.", **move)
    assert theirs in {m.text for m in b.memories()}


async def test_a_chain_of_older_values_is_followed_to_its_end(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    theirs = "Use Sonnet for code reviews, replacing Opus."
    await named(a, theirs, True, key="review.model")
    await named(b, "Use Haiku for code reviews, replacing Sonnet.", True, key="review.model")
    await named(b, "Use Sonnet for code reviews, replacing Opus. Now.", True, replaces=["m1"])
    await named(b, "Use Opus for code reviews. Then.", True, key="review.model")
    await named(b, "Use Haiku for code reviews, replacing Sonnet. Later.", True, replaces=["m3"])
    sync(a, b)
    before = b._facts.snapshot()
    with pytest.raises(ValueError, match="review.model exists as"):
        b.save_memory("Use Haiku for code reviews, replacing Sonnet.", memory_id="m4", expected_revision=1,
                      scope="project:one", protected=True)
    assert b._facts.snapshot() == before and theirs in {m.text for m in b.memories()}


async def test_an_agent_brings_no_value_back_to_a_name_the_owner_cleared(tmp_path):
    store = SkillStore(tmp_path)
    await named(store, "The deploy target is alpha.", False, key="deploy.target")
    await named(store, "Deploys go to beta now.", False, replaces=["m1"])
    move = {"memory_id": "m2", "expected_revision": 1, "scope": "project:one"}
    before = store._facts.snapshot()
    with pytest.raises(ValueError, match="was itself replaced by"):
        store.save_memory("Here deploys go to beta.", automatic=True, **move)
    assert store._facts.snapshot() == before
    await named(store, "The deploy target is gamma.", True, key="deploy.target")
    await named(store, "Deploys go to delta now.", True, replaces=["m3"])
    before = store._facts.snapshot()
    with pytest.raises(ValueError, match="was itself replaced by"):
        store.save_memory("Here deploys go to beta.", durable=True, **move)
    assert store._facts.snapshot() == before
    store.save_memory("Here deploys go to beta.", protected=True, **move)


def test_a_long_chain_is_settled_before_it_is_checked(tmp_path):
    store = SkillStore(tmp_path)
    last = store.save_memory("Original destination.", key="deploy.old", durable=True)
    for i in range(12):
        draft = store.save_memory(f"Draft destination {i}.", durable=True)
        last = store.save_memory(f"Destination {i}.", memory_id=draft.id, expected_revision=1, key="deploy.target",
                                 durable=True, replaces=[last.id])
    other = store.save_memory("Project destination.", scope="project:one", key="deploy.target", durable=True)
    before = store._facts.snapshot()
    with pytest.raises(ValueError, match="was itself replaced by"):
        store.save_memory("New global destination.", memory_id=other.id, expected_revision=1, scope="global", automatic=True)
    assert store._facts.snapshot() == before


async def test_an_agent_spreads_no_rule_the_owner_replaced_by_repeating_his_copy(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    text = "Prefer short replies."
    for store in (a, b):
        store.save_memory(text, key=rule_key("all", text), when="When deploying", protected=True)
    a.place_memory("m1", "project:one", expected_revision=1)
    b.save_memory("Long replies are fine.", protected=True, replaces=["m1"])
    sync(a, b)
    copy = next(m for m in a.memories() if m.text == text)
    before = a._facts.snapshot()
    call = {"memory_id": copy.id, "expected_revision": copy.revision, "scope": "global"}
    out = await named(a, text, False, **call)
    assert out.is_error and "was itself replaced by" in out.text and a._facts.snapshot() == before
    assert not (await named(a, text, True, **call)).is_error


def test_a_rule_can_be_edited_beside_its_copy_from_another_worker(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    for store, text in ((a, "Prefer short replies."), (b, "prefer short replies.")):
        store.save_memory(text, key=rule_key("claude", text), protected=True)
    sync(a, b)
    a.save_memory("Prefer short replies", memory_id="m1", expected_revision=1, protected=True)
    assert sorted(m.text for m in a.memories()) == ["Prefer short replies", "prefer short replies."]


async def test_words_that_say_they_replace_a_value_do_not_name_it(tmp_path):
    store = SkillStore(tmp_path)
    await named(store, "Use Opus for code reviews.", True, key="review.model")
    await named(store, "The cache lives in tmp.", True)
    before = store._facts.snapshot()
    out = await named(store, "Use Sonnet for code reviews, replacing Opus.", True, memory_id="m2", expected_revision=1,
                      key="review.model")
    assert out.is_error and "review.model exists as [m1 r1]" in out.text and store._facts.snapshot() == before

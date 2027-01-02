"""Memory lifecycle contracts: exercise writes before retrieval, never seed consumers."""
from concurrent.futures import ThreadPoolExecutor
import json
import random

import pytest

from fluid.codemode import facts, skills, triggers
from fluid.codemode.facts import global_id, written_when
from fluid.codemode.skills import SkillStore
from fluid.codemode.continual import Synthesizer
from fluid.tools.builtins import remember, recall, forget
from fluid.tools.registry import ToolCtx
from tests.fixtures.memory_doc import read_doc, stored_text, write_doc

MAX_MEMORIES = facts.MAX_AGENT_LIVE


def ctx(store, project="project:one", session="source-one"):
    return ToolCtx(session_id=session, extra={"memory_store": store, "recall_store": store, "memory_project": project})


@pytest.mark.asyncio
async def test_save_receipt_means_immediate_durability_without_learner(tmp_path):
    store = SkillStore(tmp_path)
    out = await remember.handler({"when": "When testing memory", "text": "The user's name is AuditName.", "user_requested": True}, ctx(store))
    assert not out.is_error and "Saved" in out.text
    assert store.journal_count() == 0
    fresh = SkillStore(tmp_path)
    assert fresh.memories()[0].protected
    # An identity fact (canonical key profile.name) is listed by its text in
    # every snapshot, not by its when-line.
    assert fresh.memories()[0].key == "profile.name"
    assert "- [m1 r1; session] The user's name is AuditName." in fresh.render_memory_section()
    out = await recall.handler({"query": "name"}, ctx(fresh, session="new-session"))
    assert "AuditName" in out.text and "revision: 1" in out.text


@pytest.mark.asyncio
async def test_correct_forget_and_restore_through_tools(tmp_path):
    store = SkillStore(tmp_path)
    c = ctx(store)
    await remember.handler({"when": "When testing memory", "text": "The user's name is Before.", "user_requested": True}, c)
    old = store.memories()[0]
    bad = await remember.handler({"when": "When testing memory", "text": "The user's name is After.", "user_requested": True}, c)
    assert bad.is_error and "revision" in bad.text
    out = await remember.handler({"text": "The user's name is After.", "memory_id": old.id, "user_requested": True,
                                   "expected_revision": old.revision}, c)
    assert not out.is_error
    assert len(store.memories()) == 1
    assert "Before" not in store.render_memory_section()
    assert not store.search_memories("Before")
    current = store.memories()[0]
    out = await forget.handler({"memory_id": current.id, "expected_revision": current.revision, "confirm": True}, c)
    assert not out.is_error and "Forgotten" in out.text
    assert not store.search_memories("After")
    raw = stored_text(tmp_path)
    assert "Before" not in raw and "After" not in raw
    denied = await remember.handler({"when": "When testing memory", "text": "The user's name is After."}, c)
    assert denied.is_error
    restored = await remember.handler({"when": "When testing memory", "text": "The user's name is After.", "restore": True}, c)
    assert not restored.is_error
    assert store.memories()[0].id != current.id


@pytest.mark.asyncio
async def test_remember_tier_follows_user_requested(tmp_path):
    store = SkillStore(tmp_path)
    c = ctx(store)
    own = await remember.handler({"when": "When testing memory", "text": "Vite moves to the next free port when busy."}, c)
    assert not own.is_error and "agent-saved" in own.text
    asked = await remember.handler({"when": "When testing memory", "text": "The user prefers dark mode.", "user_requested": True}, c)
    assert not asked.is_error and "kept until the user changes it" in asked.text
    tiers = {e.text: (e.protected, e.durable) for e in store.memories()}
    assert tiers == {"Vite moves to the next free port when busy.": (False, True),
                     "The user prefers dark mode.": (True, False)}
    out = await recall.handler({"query": "vite"}, c)
    assert "agent-saved" in out.text and "updated: " in out.text
    dark = next(e for e in store.memories() if e.protected)
    refused = await remember.handler({"text": "The user prefers light mode.", "memory_id": dark.id}, c)
    assert refused.is_error and "user's request" in refused.text


@pytest.mark.asyncio
async def test_new_fact_saves_even_when_a_revision_is_supplied(tmp_path):
    # GPT-6-Luna sends expected_revision=1 with an empty memory_id for a new
    # fact; the guard used to refuse it as "Memory changed since it was read".
    store = SkillStore(tmp_path)
    c = ctx(store)
    out = await remember.handler({"when": "When testing memory", "text": "Prefers short answers.", "key": "profile.response_style",
                                   "scope": "global", "memory_id": "", "expected_revision": 1}, c)
    assert not out.is_error and "Saved" in out.text
    saved = store.memories()[0]
    assert saved.key == "profile.response_style" and saved.revision == 1
    stale = await remember.handler({"when": "When testing memory", "text": "Prefers long answers.", "key": "profile.response_style",
                                     "memory_id": saved.id, "expected_revision": 7}, c)
    assert stale.is_error and "changed since it was read" in stale.text


def test_retry_is_idempotent_and_scope_is_part_of_identity(tmp_path):
    store = SkillStore(tmp_path)
    first = store.save_memory("A durable preference", protected=True)
    retry = store.save_memory("A durable preference", protected=True)
    assert (first.id, first.revision) == (retry.id, retry.revision)
    other = store.save_memory("A durable preference", protected=True, scope="project:two")
    assert first.id != other.id


def test_parallel_writes_and_usage_do_not_lose_successful_records(tmp_path):
    def write(i):
        store = SkillStore(tmp_path)
        entry = store.save_memory(f"Explicit concurrent fact {i}", protected=True)
        store.note_memories_recalled([entry.id])
        return entry.id
    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(write, range(24)))
    assert len(set(ids)) == 24
    assert len(SkillStore(tmp_path).memories()) == 24
    assert all(e.uses == 1 for e in SkillStore(tmp_path).memories())


def test_protected_fact_survives_inference_flood_and_prompt_has_budget(tmp_path):
    store = SkillStore(tmp_path)
    name = store.save_memory("The user's name is Protected.", protected=True)
    for i in range(MAX_MEMORIES + 10):
        store.save_memory(f"Temporary project observation {i}", scope="project:one")
    assert any(e.id == name.id for e in store.memories())
    assert "Protected" in store.render_memory_section("project:one")
    assert len([e for e in store.memories() if not e.protected]) == MAX_MEMORIES
    assert not store.delete_memory(name.id)
    with pytest.raises(ValueError, match="explicitly saved"):
        store.save_memory("A curator rewrite", memory_id=name.id)


def test_six_live_shaped_unprotected_facts_all_render_under_a_protected_flood(tmp_path):
    # The verified claim is "0 of 6 to 6 of 6": the desktop store's six
    # in-scope unprotected facts, at its median line length of about 306
    # chars, four of them tool-harvested with the 80-char hint. Together
    # they need about 2.2k chars, more than the first 2,000-char reserve.
    store = SkillStore(tmp_path)
    scope = "project:pv2-5ed440e85cf268c371bfd3db"
    for i in range(92):
        store.save_memory(f"Explicit project note {i} " + "x" * 280, protected=True, scope=scope)
    for i in range(92, 140):  # the index fits ~4x more lines than full text did
        store.save_memory(f"Explicit project note {i} " + "x" * 280, protected=True, scope=scope)
    unprotected = [
        ("user", None, scope),
        ("tool", "env.pytest", scope),
        ("tool", "env.node_modules", scope),
        ("tool", "env.browser_host", scope),
        ("tool", None, scope),
        ("session", None, scope),
    ]
    for n, (provenance, key, where) in enumerate(unprotected):
        store.save_memory(
            f"Unprotected fact {n} " + "y" * 255, provenance=provenance, key=key, scope=where,
        )
    out = store.render_memory_section(scope)
    shown = [n for n in range(6) if f"Unprotected fact {n} " in out]
    assert shown == list(range(6))
    assert "Explicit project note" in out  # protected still fills the rest
    body = out.split("\n\n")[1]
    # Act-time summaries (the env.* harvests here) have their own allowance
    # on top of the index budget; every other character stays within it.
    extra = store.memory_snapshot_plan(scope)["act_summary_chars"]
    assert extra <= skills.ACT_SUMMARY_CHARS
    assert len(body) - extra <= facts.MAX_PROMPT_CHARS


def test_a_fact_larger_than_the_budget_is_not_reported_as_no_facts(tmp_path, monkeypatch):
    # A fact line longer than the whole budget used to produce "(no saved
    # facts yet)" next to "1 saved fact omitted for space".
    monkeypatch.setattr(facts, "MAX_PROMPT_CHARS", 40)
    store = SkillStore(tmp_path)
    store.save_memory("Long note " + "z" * 300, protected=True)
    out = store.render_memory_section()
    assert "(no saved facts yet)" not in out
    assert "(no saved fact fits in this snapshot)" in out
    assert "(1 saved fact omitted for space; Recall finds it by keyword.)" in out


def test_memory_footer_counts_scope_and_space_drops_separately(tmp_path):
    store = SkillStore(tmp_path)
    store.save_memory("A fact about another project.", protected=True, scope="project:other")
    for i in range(120):
        store.save_memory(f"Explicit project note {i} " + "x" * 280, protected=True, scope="project:x")
    out = store.render_memory_section("project:x")
    rendered = sum(1 for line in out.splitlines() if line.startswith("- ["))
    dropped = 120 - rendered
    assert 0 < dropped < 120
    assert "(1 entry scoped to other projects not shown.)" in out
    assert f"({dropped} saved facts omitted for space; Recall finds them by keyword.)" in out
    # Without a project nothing is out of scope; the drops are all for space.
    everything = store.render_memory_section()
    assert "scoped to other projects" not in everything
    assert "saved facts omitted for space" in everything


def test_agent_and_learned_saves_never_refuse_for_room(tmp_path, monkeypatch):
    monkeypatch.setattr(facts, "MAX_AGENT_LIVE", 3)
    store = SkillStore(tmp_path)
    for i in range(10):
        store.save_memory(f"Agent fact {i}", durable=True)
        store.save_memory(f"Learned fact {i}")
    live = store.memories()
    # Agent-saved and learned facts share one pool.
    assert len(live) == 3
    assert len(store.archived_memories()) == 17
    # The fact saved last is never the one archived to make room for itself.
    assert {"Agent fact 9", "Learned fact 9"} <= {e.text for e in live}


def test_durable_tier_lifetime_renews_on_recall_and_resave(tmp_path, monkeypatch):
    clock = [1_000_000.0]
    monkeypatch.setattr(facts.time, "time", lambda: clock[0])
    store = SkillStore(tmp_path)
    saved = store.save_memory("Pytest lives at /usr/local/bin/pytest", durable=True)
    assert saved.durable and not saved.protected
    assert saved.expires_at == clock[0] + facts.AGENT_TTL
    clock[0] += facts.AGENT_TTL - 86400
    store.search_memories("pytest")  # a recall renews it
    clock[0] += facts.AGENT_TTL - 86400
    again = store.save_memory("Pytest lives at /usr/local/bin/pytest", durable=True)
    assert again.revision == saved.revision  # renewal is not an edit
    assert again.expires_at == clock[0] + facts.AGENT_TTL
    clock[0] += facts.AGENT_TTL + 1  # nothing touched it for a whole TTL
    assert store.memories() == [] and [e.id for e in store.archived_memories()] == [saved.id]
    clock[0] += facts.ARCHIVE_RETENTION
    assert store.archived_memories() == []


def test_branch_specific_facts_get_a_short_lifetime(tmp_path, monkeypatch):
    clock = [1_000_000.0]
    monkeypatch.setattr(facts.time, "time", lambda: clock[0])
    store = SkillStore(tmp_path)
    receipt = store.save_memory("fix/swarm-docs-drift-links has its own .venv with pytest.", durable=True)
    named = store.save_memory("The fix-allow-provider-task-models Linux worktree has its own .venv.", durable=True)
    general = store.save_memory("In a fresh frontend checkout, run npx svelte-kit sync before npm test.",
                                durable=True)
    path = store.save_memory("Docs live in docs/content and tests/test_docs.py checks them.", durable=True)
    assert receipt.expires_at == named.expires_at == clock[0] + facts.VOLATILE_TTL
    assert general.expires_at == path.expires_at == clock[0] + facts.AGENT_TTL
    # An explicit fact never expires, whatever it mentions.
    assert store.save_memory("User wants fix/x merged first.", protected=True).expires_at == 0


def test_agent_save_cannot_downgrade_or_rewrite_a_user_requested_fact(tmp_path):
    store = SkillStore(tmp_path)
    user = store.save_memory("The user's name is Kept.", protected=True)
    same = store.save_memory("The user's name is Kept.", durable=True)
    assert same.id == user.id and same.protected
    with pytest.raises(ValueError, match="user's request"):
        store.save_memory("The user's name is Changed.", durable=True)
    # The learner never downgrades an agent save either.
    agent = store.save_memory("Builds use make", durable=True, key="build.tool")
    rewritten = store.save_memory("Builds use make release", key="build.tool")
    assert rewritten.id == agent.id and rewritten.durable
    # An agent fact the user then asks to keep becomes explicit.
    upgraded = store.save_memory("Builds use make release", protected=True, key="build.tool")
    assert upgraded.protected and not upgraded.durable


def test_legacy_explicit_facts_split_into_user_and_agent_tiers(tmp_path):
    store = SkillStore(tmp_path)
    store.save_memory("placeholder", protected=True)
    doc = read_doc(tmp_path)
    base = doc["entries"][0]
    legacy = [
        ("m1", "The user prefers tabs over spaces.", None),
        ("m2", "User wants the Git panel inline.", None),
        ("m3", "Ships to Play through the internal track.", "career.goal"),
        ("m4", "Tdarr on ServerWorker uses an AMD Ryzen AI MAX+ 395 for transcodes.", "unraid.tdarr-setup"),
        ("m5", "pytest is installed at /usr/local/bin/pytest.", None),
    ]
    doc["entries"] = []
    for mid, text, key in legacy:
        entry = {k: v for k, v in base.items() if k not in ("saved_by", "durable")}
        entry.update(id=mid, text=text, key=key, clock={base["origin"]: 1}, revision=1)
        doc["entries"].append(entry)
    write_doc(tmp_path, doc)
    tiers = {e.id: (e.protected, e.durable) for e in SkillStore(tmp_path).memories()}
    assert tiers == {"m1": (True, False), "m2": (True, False), "m3": (True, False),
                     "m4": (False, True), "m5": (False, True)}
    migrated = read_doc(tmp_path)["entries"]
    # Classification is local and deterministic; it never bumps the clock,
    # so it cannot replicate as an edit that overrides another worker.
    assert all(e["clock"] == {base["origin"]: 1} and e["revision"] == 1 for e in migrated)
    assert all(e["expires_at"] > 0 for e in migrated if e.get("durable"))


def test_learner_budget_leaves_room_for_consolidation(tmp_path, monkeypatch):
    monkeypatch.setattr(facts, "MAX_INFERENCE_CALLS_PER_DAY", 3)
    store = SkillStore(tmp_path)
    assert store._facts.claim_inference_call(reserve=2)
    assert not store._facts.claim_inference_call(reserve=2)
    assert store._facts.claim_inference_call()
    assert store._facts.claim_inference_call()
    assert not store._facts.claim_inference_call()


def test_expiry_is_not_refreshed_by_reads_or_replay(tmp_path, monkeypatch):
    monkeypatch.setattr(facts, "AGENT_TTL", 10)
    now = 1000.0
    monkeypatch.setattr(facts.time, "time", lambda: now)
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    a.save_memory("Time-bound observation")
    stale = a._facts.export()
    a.search_memories("observation")
    now = 1011.0
    assert not a.memories()
    b._facts.merge(stale)
    assert not b.memories()
    # Expired facts wait in the archive on both sides until retention ends.
    assert [e.text for e in a.archived_memories()] == ["Time-bound observation"]
    assert [e.text for e in b.archived_memories()] == ["Time-bound observation"]


def test_sync_retains_archive_and_applies_ingress_limits(tmp_path):
    a, b, consumer = (SkillStore(tmp_path / s) for s in ("a", "b", "consumer"))
    for i in range(MAX_MEMORIES):
        a.save_memory(f"Peer a fact {i}")
        b.save_memory(f"Peer b fact {i}")
    consumer._facts.merge(a._facts.export())
    consumer._facts.merge(b._facts.export())
    assert len(consumer.memories()) == MAX_MEMORIES
    assert len(consumer.archived_memories()) == MAX_MEMORIES
    assert len(consumer._facts.export()["entries"]) == MAX_MEMORIES * 2
    assert not consumer._facts.export()["tombstones"]


def test_old_replica_cannot_resurrect_a_forgotten_fact(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    first = a.save_memory("Synthetic forgotten original", protected=True)
    stale = a._facts.export()
    assert a.delete_memory(first.id, explicit=True)
    second = a.save_memory("Another fact to delete", protected=True)
    assert a.delete_memory(second.id, explicit=True)
    # Tombstones are rows kept for TOMBSTONE_RETENTION, with no count cap.
    assert len(a._facts.snapshot()["tombstones"]) == 2
    b._facts.merge(a._facts.export())
    b._facts.merge(stale)
    assert not b.memories()
    assert not b.search_memories("original")


def test_tombstones_expire_after_their_retention(tmp_path, monkeypatch):
    clock = [1_000_000.0]
    monkeypatch.setattr(facts.time, "time", lambda: clock[0])
    store = SkillStore(tmp_path)
    gone = store.save_memory("Synthetic fact to forget", provenance="session", durable=True)
    # One the owner saved never expires, and nor does a copy elsewhere.
    saved = store.save_memory("Synthetic fact the owner saved", protected=True)
    for memory in (gone, saved):
        assert store.delete_memory(memory.id, explicit=True)
    clock[0] += facts.TOMBSTONE_RETENTION - 86400
    store.save_memory("A later fact", protected=True)
    assert len(store._facts.snapshot()["tombstones"]) == 2
    clock[0] += 2 * 86400
    store.save_memory("A much later fact", protected=True)
    assert [t["id"] for t in store._facts.snapshot()["tombstones"]] == [saved.id]


def test_of_two_corrections_made_apart_the_later_one_stands(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    first = a.save_memory("The user's name is Initial.", protected=True)
    b._facts.merge(a._facts.export())
    peer_id = b.memories()[0].id
    a.save_memory("The user's name is Alpha.", memory_id=first.id, expected_revision=1, protected=True)
    b.save_memory("The user's name is Beta.", memory_id=peer_id, expected_revision=1, protected=True)
    a._facts.merge(b._facts.export())
    b._facts.merge(a._facts.export())
    for store in (a, b):
        assert [m.text for m in store.memories()] == ["The user's name is Beta."]
        assert "Beta" in store.render_memory_section() and "Alpha" not in store.render_memory_section()


def test_what_the_owner_said_stands_over_an_agents_later_save(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    a.save_memory("The user's name is Alpha.", protected=True)
    b.save_memory("The user's name is Beta.", provenance="session")
    for one, other in ((a, b), (b, a), (a, b)):
        one._facts.merge(other._facts.export())
    for store in (a, b):
        assert [m.text for m in store.memories()] == ["The user's name is Alpha."]


def _sync(*stores, times=3):
    for _ in range(times):
        for one in stores:
            for other in stores:
                if one is not other:
                    one._facts.merge(other._facts.export())


def _pair(tmp_path, text="Deploys go to staging.", names="ab", **save):
    stores = [SkillStore(tmp_path / n) for n in names]
    stores[0].save_memory(text, provenance="session", durable=True, **save)
    _sync(*stores, times=1)
    return stores


def _edit(store, text, protected=True, **save):
    (fact,) = store.memories()
    return store.save_memory(text, memory_id=fact.id, expected_revision=fact.revision, provenance="user" if protected
                             else "session", protected=protected, durable=None if protected else True, **save)


def _view(store):
    doc = store._facts.snapshot(read_only=True)
    return sorted((global_id(e), e["text"], bool(e.get("protected")), e["revision"], e["updated_at"], e.get("summary"),
                   bool(e.get("retired_at"))) for e in doc["entries"] + doc["archived"])


@pytest.mark.parametrize("seed", range(30))
def test_every_order_of_syncing_gives_every_worker_the_same_memory(tmp_path, seed):
    """Three workers edit one fact, some of them more than once, and fill one
    slot apart, and sync in a random order with stale copies replayed: all end
    up with the same facts, and every wording the owner gave is still there."""
    rng = random.Random(seed)
    stores = _pair(tmp_path, names="abc")
    said, packets = set(), []
    for n, store in enumerate(rng.sample(stores, 3)):
        for turn in range(rng.randint(1, 3)):
            fact = next(m for m in store.memories() if m.key != "profile.name")
            text, owner = f"Deploys go to target {n} {turn}.", fact.protected or rng.random() < 0.5
            store.save_memory(text, memory_id=fact.id, expected_revision=fact.revision, provenance="session",
                              durable=True, protected=owner, summary=f"Deploy to {n} {turn}")
            said |= {text} if owner else set()
            packets.append(store._facts.export())
        store.save_memory(f"The owner's name is Name{n}.", key="profile.name", provenance="session",
                          protected=rng.random() < 0.4)
        packets.append(store._facts.export())
    for _ in range(12):
        rng.choice(stores)._facts.merge(rng.choice(packets + [rng.choice(stores)._facts.export()]))
    _sync(*stores)
    views = [_view(s) for s in stores]
    assert views[0] == views[1] == views[2]
    live = [v for v in views[0] if not v[-1]]
    assert len(live) == 2
    for store in stores:
        doc = store._facts.snapshot(read_only=True)
        records = doc["entries"] + doc["archived"]
        assert said <= {e["text"] for e in records} | {h["text"] for e in records for h in e.get("history") or []}
    for _, text, *_, summary, _ in live:
        assert summary is None or text.endswith(summary.removeprefix("Deploy to ") + ".")
    _sync(*stores)
    assert [_view(s) for s in stores] == views  # nothing is exchanged for ever


def test_both_of_the_owners_versions_can_be_found(tmp_path):
    a, b = _pair(tmp_path)
    _edit(a, "Deploys go to Alpha.")
    _edit(b, "Deploys go to Beta.")
    _sync(a, b)
    for store in (a, b):
        assert [m.text for m in store.memories()] == ["Deploys go to Beta."]
        (past,) = store.archived_memories()
        assert past.text == "Deploys go to Alpha." and past.protected
        assert "Alpha" not in store.render_memory_section()
    # Brought back, it stands everywhere and the other one is the past.
    (past,) = a.archived_memories()
    a.save_memory(past.text, memory_id=past.id, expected_revision=past.revision, protected=True, provenance="user")
    _sync(a, b)
    for store in (a, b):
        assert [m.text for m in store.memories()] == ["Deploys go to Alpha."]
        assert "Deploys go to Beta." in [m.text for m in store.archived_memories()]


def test_forgetting_the_version_that_stands_forgets_the_others(tmp_path):
    a, b, late = _pair(tmp_path, names="abc")
    _edit(a, "Deploys go to Alpha.")
    _edit(b, "Deploys go to Beta.")
    _sync(a, b)
    late._facts.merge(a._facts.export())
    assert a.delete_memory(a.memories()[0].id, explicit=True)
    _sync(a, b, late)
    for store in (a, b, late):
        assert not store.memories() and not store.archived_memories()


def test_forgetting_a_past_version_leaves_the_one_that_stands(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    a.save_memory("The user's name is Alpha.", protected=True)
    b.save_memory("The user's name is Beta.", protected=True)
    _sync(a, b)
    (now,), (past,) = a.memories(), a.archived_memories()
    assert a.delete_memory(past.id, explicit=True)
    _sync(a, b)
    fixed = b.save_memory("The user's name is Betty.", memory_id=b.memories()[0].id,
                          expected_revision=b.memories()[0].revision, protected=True)
    _sync(a, b)
    assert now.text == "The user's name is Beta." and [m.text for m in a.memories()] == [fixed.text]


def test_a_correction_by_key_reaches_the_version_that_stands(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    a.save_memory("The user's name is Alpha.", key="profile.name", protected=True)
    b.save_memory("The user's name is Beta.", key="profile.name", protected=True)
    _sync(a, b)
    a.save_memory("The user's name is Betty.", key="profile.name", protected=True,
                  expected_revision=a.memories()[0].revision)
    assert [m.text for m in a.memories()] == ["The user's name is Betty."]


@pytest.mark.parametrize("owner_first", [True, False])
def test_an_older_workers_open_conflict_never_beats_the_owner(tmp_path, owner_first):
    """An older worker joins both clocks, keeps its own text and waits for an
    answer: its packet is newer than the owner's edit without replacing it."""
    a, b = _pair(tmp_path)
    _edit(a, "Deploys go to Alpha.")
    _edit(b, "Deploys go to Beta.", protected=False)
    mine, theirs = (s._facts.export()["entries"][0] for s in (a, b))
    clock = {k: max(mine["clock"].get(k, 0), theirs["clock"].get(k, 0)) for k in {**mine["clock"], **theirs["clock"]}}
    def asks(kept):
        return dict(b._facts.export(), entries=[dict(
            kept, origin=mine["origin"], id=mine["id"], clock=clock, conflicted=True,
            alternatives=sorted([mine["text"], theirs["text"]]))])
    packet = asks(theirs)
    if not owner_first:
        # Another older worker holds the owner's side of the same question.
        a._facts.merge(asks(mine))
    a._facts.merge(packet)
    assert [m.text for m in a.memories()] == ["Deploys go to Alpha."]
    answer = a._facts.export()["entries"][0]
    assert not answer.get("conflicted") and sum(answer["clock"].values()) == sum(clock.values()) + 1  # it is told once
    before = _view(a)
    a._facts.merge(packet)
    assert _view(a) == before


def test_equal_edits_apart_count_as_one_and_as_new_as_the_newest(tmp_path, monkeypatch):
    a, b, c = _pair(tmp_path, names="abc")
    at = {"now": 0.0}
    monkeypatch.setattr(facts.FactStore, "_write_time", staticmethod(lambda doc, now: at["now"]))
    for when, store, text in ((3e9, a, "Blue."), (5e9, b, "Blue."), (4e9, c, "Green.")):
        at["now"] = when
        _edit(store, text)
    packets = [s._facts.export() for s in (a, b, c)]
    a._facts.merge(packets[1])
    b._facts.merge(packets[0])
    _sync(a, b, c)
    assert [[m.text for m in s.memories()] for s in (a, b, c)] == [["Blue."]] * 3


def test_a_forgotten_rule_does_not_return_by_its_past_versions_id(tmp_path):
    from fluid.codemode import behavior

    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    key = behavior.rule_key("all", "When reporting: lead.")
    for store, text in ((a, "When reporting: lead with the result."), (b, "When reporting: lead with the blocker.")):
        store.save_memory(text, key=key, provenance="user", durable=True)
    _sync(a, b)
    (past,) = a.archived_memories()
    assert a.delete_memory(a.memories()[0].id, explicit=True)
    _sync(a, b)
    for store in (a, b):
        assert not store.memories() and not store.archived_memories()
        with pytest.raises(ValueError, match="forgotten"):
            store.save_memory(past.text, key=key, provenance="user", durable=True)


def _joined(mine, theirs):
    return {k: max(mine["clock"].get(k, 0), theirs["clock"].get(k, 0)) for k in {**mine["clock"], **theirs["clock"]}}


@pytest.mark.parametrize("path", ["relayed", "upgraded"])
def test_an_open_conflict_is_not_settled_by_a_worker_that_never_saw_the_owners_side(tmp_path, path):
    """An older worker's question reaches the owner's worker through a third
    one, or stays in the older worker's own store while it is updated."""
    a, b, c = _pair(tmp_path, names="abc")
    _edit(a, "Deploys go to Alpha.")
    _edit(b, "Deploys go to Beta.", protected=False)
    mine, theirs = a._facts.export()["entries"][0], b._facts.export()["entries"][0]
    asked = dict(theirs, clock=_joined(mine, theirs), conflicted=True,
                 alternatives=sorted([mine["text"], theirs["text"]]))
    relay = c if path == "relayed" else b
    with facts.file_transaction(b._facts.lock):
        doc = b._facts._prepare()
        doc["entries"] = [dict(asked, edits=None)]
        b._facts._write(doc)
    relay._facts.merge(b._facts.export()) if relay is c else None
    relay.save_memory("The build cache is warm.", provenance="session", durable=True)  # maintenance runs
    a._facts.merge(relay._facts.export())
    _sync(a, b, c)
    for store in (a, b, c):
        assert "Deploys go to Alpha." in [m.text for m in store.memories()]
        assert "Deploys go to Beta." not in [m.text for m in store.memories()]
        assert not any(e.get("conflicted") for e in store._facts.snapshot()["entries"])


def test_an_owners_words_are_kept_even_if_an_earlier_revision_said_the_same(tmp_path):
    a, b = _pair(tmp_path)
    _edit(a, "Deploys go to staging.")
    _edit(b, "Deploys go to production.")
    _sync(a, b)
    for store in (a, b):
        assert [m.text for m in store.memories()] == ["Deploys go to production."]
        assert [(m.text, m.protected) for m in store.archived_memories()] == [("Deploys go to staging.", True)]


@pytest.mark.parametrize("replaced", [True, False])
def test_a_losing_edits_guidance_never_reaches_the_owners_words(tmp_path, replaced):
    a, b = _pair(tmp_path)
    _edit(a, "Never deploy automatically.", summary="Never deploy automatically")
    _edit(b, "Deploy at once.", protected=False, summary="Deploy immediately")
    if replaced:
        b.save_memory("Releases are cut weekly.", durable=True, provenance="session", replaces=[b.memories()[0].id])
    stale = b._facts.export()
    _sync(a, b)
    a._facts.merge(stale)
    for store in (a, b):
        fact = next(m for m in store.memories() if m.text == "Never deploy automatically.")
        assert fact.summary == "Never deploy automatically"


def test_deleting_a_past_spelling_leaves_the_current_one_editable(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    a.save_memory("The user's name is ALEX.", protected=True)
    b.save_memory("The user's name is Alex.", protected=True)
    _sync(a, b)
    (now,), (past,) = a.memories(), a.archived_memories()
    assert a.delete_memory(past.id, explicit=True)
    a.save_memory(now.text, memory_id=now.id, expected_revision=now.revision, protected=True,
                  when="When greeting the user")
    assert [m.when for m in a.memories()] == ["When greeting the user"]


def test_versions_saved_apart_for_one_slot_are_forgotten_together(tmp_path):
    a, b, c, late = (SkillStore(tmp_path / n) for n in ("a", "b", "c", "late"))
    for store, text in ((a, "Call me Alex."), (b, "Call me Blake."), (c, "Call me Casey.")):
        store.save_memory(text, key="profile.nickname", protected=True)
    _sync(a, b)
    late._facts.merge(a._facts.export())
    _sync(a, b, c)  # what stood now lost in turn: still one memory
    (now,) = a.memories()
    assert now.text == "Call me Casey." and len(a.archived_memories()) == 2
    assert a.delete_memory(now.id, explicit=True)
    _sync(a, b, c, late)
    for store in (a, b, c, late):
        assert not store.memories() and not store.archived_memories()


def test_forgetting_one_memory_spares_a_newer_one_it_lost_to_elsewhere(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    first = a.save_memory("Call me Alex.", key="profile.nickname", protected=True)
    forgotten = SkillStore(tmp_path / "c")
    forgotten._facts.merge(a._facts.export())
    b.save_memory("Call me Blake.", key="profile.nickname", protected=True)
    _sync(a, b)
    assert forgotten.delete_memory(next(m.id for m in forgotten.memories()), explicit=True)
    _sync(a, b, forgotten)
    for store in (a, b, forgotten):
        assert [m.text for m in store.memories()] == ["Call me Blake."]
        assert first.text not in [m.text for m in store.archived_memories()]


def test_one_version_of_a_memory_stands_even_under_another_key(tmp_path):
    a, b = _pair(tmp_path, "The user goes by Al.")
    _edit(a, "The user's name is Alex.")
    _edit(b, "Call me Blake.")
    _sync(a, b)
    (past,) = a.archived_memories()
    assert past.text == "The user's name is Alex." and past.key == "profile.name"
    a.save_memory(past.text, memory_id=past.id, expected_revision=past.revision, protected=True, provenance="user")
    _sync(a, b)
    for store in (a, b):
        assert [m.text for m in store.memories()] == ["The user's name is Alex."]


def test_an_always_choice_survives_corrections_made_offline(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    fact = a.save_memory("Replies are short.", protected=True)
    b._facts.merge(a._facts.export())
    a.save_memory(fact.text, memory_id=fact.id, expected_revision=fact.revision, protected=True, always=True)
    for n in range(6):
        _edit(b, f"Replies are at most {n + 1} lines.")
    _sync(a, b)
    for store in (a, b):
        assert [(m.text, m.always) for m in store.memories()] == [("Replies are at most 6 lines.", True)]


def test_a_losing_edit_keeps_its_own_undo_history(tmp_path):
    a, b = _pair(tmp_path)
    _edit(a, "Deploys go to Alpha.")
    _edit(a, "Deploys go to Beta.")
    _edit(b, "Deploys go to Gamma.")
    _sync(a, b)
    for store in (a, b):
        (past,) = store._facts.snapshot()["archived"]
        assert past["text"] == "Deploys go to Beta." and "Deploys go to Alpha." in [h["text"] for h in past["history"]]


def test_a_wording_deleted_once_can_be_said_and_lose_again(tmp_path):
    a, b = _pair(tmp_path)
    for n in range(14):  # IDs stay within what a peer accepts, however often
        _edit(a, "Deploys go to Alpha.", restore=True)
        _edit(b, f"Deploys go to Beta {n}.", restore=True)
        _sync(a, b)
        (past,) = b.archived_memories()
        assert past.text == "Deploys go to Alpha." and len(past.id) < 70
        assert b.delete_memory(past.id, explicit=True)
        _sync(a, b)
        assert not a.archived_memories()


def test_an_unused_owner_memory_makes_room_before_a_used_one(tmp_path, monkeypatch):
    monkeypatch.setattr(facts, "MAX_EXPLICIT", 8)
    store = SkillStore(tmp_path)
    used = [store.save_memory(f"Used fact number {n}.", protected=True).id for n in range(7)]
    store._facts.note_recalled(used)
    unused = store.save_memory("A fact nothing used.", protected=True)
    store.save_memory("The newest fact.", protected=True)
    assert [m.id for m in store.archived_memories()] == [unused.id]


def test_owner_and_project_filters_apply_before_search(tmp_path):
    a = SkillStore(tmp_path / "a", owner="api:a")
    b = SkillStore(tmp_path / "b", owner="api:b")
    a.save_memory("Private project word", scope="project:private")
    assert not a.search_memories("word", project="project:other")
    with pytest.raises(ValueError, match="owner"):
        b._facts.merge(a._facts.export())
    assert not b.memories()


def test_legacy_archive_migration_is_atomic_and_idempotent(tmp_path):
    archive = tmp_path / ".archive" / "memories-archive.jsonl"
    archive.parent.mkdir()
    archive.write_text(json.dumps({"id": "m2", "text": "Legacy archive fact", "provenance": "tool"}) + "\n")
    (tmp_path / "memories.json").write_text(json.dumps({"next_id": 3, "entries": [{"id": "m1", "text": "Legacy live fact"}]}))
    store = SkillStore(tmp_path)
    assert len(store.memories()) == 1
    assert len(store.archived_memories()) == 1
    assert store.archived_memories()[0].provenance == "tool"
    store._facts.snapshot()  # reads never write; the first writer imports
    assert not archive.exists()
    assert len(SkillStore(tmp_path).archived_memories()) == 1


@pytest.mark.asyncio
async def test_failed_commit_never_returns_saved_receipt(tmp_path, monkeypatch):
    import sqlite3
    store = SkillStore(tmp_path)
    store.save_memory("Existing durable value", protected=True)
    def fail(*args):
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(store._facts._db, "write", fail)
    out = await remember.handler({"when": "When testing memory", "text": "New value"}, ctx(store))
    assert out.is_error and "Not saved" in out.text
    assert len(store.memories()) == 1


def test_unprocessed_journal_has_a_hard_ceiling(tmp_path, monkeypatch):
    from fluid.codemode import skills
    monkeypatch.setattr(skills, "JOURNAL_MAX_BYTES", 1024)
    store = SkillStore(tmp_path)
    for i in range(30):
        store.journal_append({"kind": "user", "text": "Synthetic event " * 10})
    assert (tmp_path / "journal.jsonl").stat().st_size <= 1024


@pytest.mark.asyncio
async def test_curator_cannot_delete_protected_or_insert_unknown(tmp_path):
    from fluid.providers.base import StreamChunk
    class Provider:
        async def stream(self, request):
            yield StreamChunk(kind="text_delta", payload={"text": '<delete-memory id="m1"/><memory id="m999">New</memory>'})
    store = SkillStore(tmp_path)
    await remember.handler({"when": "When testing memory", "text": "The user's name is StillHere.", "user_requested": True}, ctx(store))
    await Synthesizer(Provider(), "test", store).consolidate()
    assert len(store.memories()) == 1
    assert "StillHere" in store.memories()[0].text


def test_causal_clock_detects_unequal_length_concurrent_edits(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    initial = a.save_memory("Initial preference", protected=True)
    b._facts.merge(a._facts.export())
    peer_id = b.memories()[0].id
    a.save_memory("First local correction", memory_id=initial.id, expected_revision=1, protected=True)
    a.save_memory("Second local correction", memory_id=initial.id, expected_revision=2, protected=True)
    b.save_memory("Concurrent remote correction", memory_id=peer_id, expected_revision=1, protected=True)
    a._facts.merge(b._facts.export())
    assert [m.text for m in a.memories()] == ["Concurrent remote correction"]
    assert a.memories()[0].revision == 4
    a.save_memory("User-resolved preference", memory_id=initial.id, expected_revision=4, protected=True)
    b._facts.merge(a._facts.export())
    assert b.memories()[0].text == "User-resolved preference"


@pytest.mark.asyncio
async def test_daily_learning_budget_does_not_block_explicit_save(tmp_path, monkeypatch):
    monkeypatch.setattr(facts, "MAX_INFERENCE_CALLS_PER_DAY", 1)
    store = SkillStore(tmp_path)
    assert store._facts.claim_inference_call()
    assert not store._facts.claim_inference_call()
    out = await remember.handler({"when": "When testing memory", "text": "Still saved without a learner"}, ctx(store))
    assert not out.is_error and len(store.memories()) == 1


@pytest.mark.asyncio
async def test_forget_invalidates_inflight_inference_and_purges_raw_evidence(tmp_path):
    from fluid.providers.base import StreamChunk
    store = SkillStore(tmp_path)
    await remember.handler({"when": "When testing memory", "text": "Sensitive synthetic phrase"}, ctx(store))
    entry = store.memories()[0]
    store.journal_append({"kind": "user", "text": "Sensitive synthetic phrase"})
    (tmp_path / ".synthesis-log.jsonl").write_text('{"output_head":"Sensitive synthetic phrase"}\n')
    class Provider:
        async def stream(self, request):
            store.delete_memory(entry.id, explicit=True)
            yield StreamChunk(kind="text_delta", payload={"text": "<memory>Sensitive synthetic phrase</memory>"})
    await Synthesizer(Provider(), "test", store).run()
    assert not store.memories()
    assert not store.journal_entries()
    assert "Sensitive synthetic phrase" not in stored_text(tmp_path)
    log = tmp_path / ".synthesis-log.jsonl"
    assert not log.exists() or "Sensitive synthetic phrase" not in log.read_text()


@pytest.mark.asyncio
async def test_inference_resolves_each_source_project_not_current_project(tmp_path):
    from fluid.providers.base import StreamChunk
    store = SkillStore(tmp_path)
    for project in ("project:one", "project:two"):
        store.journal_context(session_id=project, project=project)
        store.journal_append({"kind": "user", "text": "A project-only convention"})
    class Provider:
        async def stream(self, request):
            yield StreamChunk(kind="text_delta", payload={"text": '<memory scope="project">Project convention</memory>'})
    await Synthesizer(Provider(), "test", store, project="project:unrelated").run()
    assert {e.scope for e in store.memories()} == {"project:one", "project:two"}


def test_a_failed_write_rolls_back_and_keeps_the_committed_facts(tmp_path, monkeypatch):
    import sqlite3
    from fluid.codemode import fact_db
    store = SkillStore(tmp_path)
    store.save_memory("Original committed fact", protected=True)

    def busy(cls, con):
        # Fails after the fact rows were written, inside the transaction.
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(fact_db.FactDB, "_bump", classmethod(busy))
    with pytest.raises(facts.MemoryStorageError):
        store.save_memory("Uncommitted fact", protected=True)
    monkeypatch.undo()
    assert [e.text for e in SkillStore(tmp_path).memories()] == ["Original committed fact"]
    assert "Uncommitted fact" not in stored_text(tmp_path)


def _conflict_from_an_older_worker(kept, *others):
    """What an older build stores when two edits meet: its own copy, both
    clocks, and the wordings it waits for an answer about."""
    clock = {}
    for e in (kept, *others):
        clock = {k: max(clock.get(k, 0), e["clock"].get(k, 0)) for k in {**clock, **e["clock"]}}
    asked = {k: v for k, v in kept.items() if k != "edits"}
    return dict(asked, clock=clock, conflicted=True, alternatives=sorted({e["text"] for e in (kept, *others)}))


def test_an_earlier_copy_with_the_owners_words_does_not_answer_for_him(tmp_path):
    """The third worker still holds the agent's original, worded like what the
    owner then chose to keep."""
    a, b, c = _pair(tmp_path, names="abc")
    _edit(a, "Deploys go to staging.")
    _edit(b, "Deploys go to production.", protected=False)
    mine, theirs = a._facts.export()["entries"][0], b._facts.export()["entries"][0]
    packet = dict(b._facts.export(), entries=[dict(
        _conflict_from_an_older_worker(theirs, mine), id=mine["id"], origin=mine["origin"])])
    c._facts.merge(packet)
    a._facts.merge(c._facts.export())
    _sync(a, c)
    for store in (a, c):
        assert [(m.text, m.protected) for m in store.memories()] == [("Deploys go to staging.", True)]


def test_the_owners_keep_of_the_same_words_is_not_lost_to_an_open_conflict(tmp_path):
    a, b = _pair(tmp_path)
    _edit(a, "Deploys go to staging.")
    mine, theirs = a._facts.export()["entries"][0], b._facts.export()["entries"][0]
    b_clock = {**theirs["clock"], "b" * 32: 1}
    packet = dict(b._facts.export(), entries=[dict(
        _conflict_from_an_older_worker(dict(theirs, clock=b_clock, revision=2), mine), id=mine["id"],
        origin=mine["origin"])])
    a._facts.merge(packet)
    assert [(m.text, m.protected) for m in a.memories()] == [("Deploys go to staging.", True)]


def test_a_version_restored_on_one_worker_and_edited_on_another_keeps_both(tmp_path):
    a, b = _pair(tmp_path)
    _edit(a, "Deploy at once.", summary="Deploy immediately")
    _edit(b, "Deploys go to Beta.")
    _sync(a, b)
    def past(store):
        return next(m for m in store.archived_memories() if m.text == "Deploy at once.")
    one, two = past(a), past(b)
    restored = a.save_memory(one.text, memory_id=one.id, expected_revision=one.revision, protected=True,
                             provenance="user")
    b.save_memory("Wait for approval.", memory_id=two.id, expected_revision=two.revision, protected=True,
                  provenance="user", summary="Wait for approval")
    a.save_memory(one.text, memory_id=restored.id, expected_revision=restored.revision, protected=True,
                  provenance="user", summary="Deploy right away")
    _sync(a, b)
    for store in (a, b):
        assert [(m.text, m.summary) for m in store.memories()] == [("Wait for approval.", "Wait for approval")]
        assert "Deploy at once." in [m.text for m in store.archived_memories()]


def test_an_older_workers_rewrite_back_to_the_same_words_is_a_new_edit(tmp_path):
    store = SkillStore(tmp_path)
    store.save_memory("Alpha stands.", protected=True)
    (entry,) = store._facts.export()["entries"]
    back = dict(entry, revision=3, history=[{"text": "Alpha stands.", "revision": 1, "at": 1.0},
                                            {"text": "Beta stands.", "revision": 2, "at": 2.0}])
    assert facts._edits(back)[:1] == entry["edits"] and facts._edits(back)[-1] != entry["edits"][-1]
    # Only the revision moved (a retirement undone, a merge): the same edit.
    assert facts._edits(dict(entry, revision=3)) == entry["edits"]


def test_a_memory_that_stands_can_be_corrected_after_another_of_its_slot_was_forgotten(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    a.save_memory("The user's name is BLAKE.", protected=True)
    b.save_memory("The user's name is Blake.", protected=True)
    packet = a._facts.export()
    assert a.delete_memory(a.memories()[0].id, explicit=True)
    b._facts.merge(packet)
    _sync(a, b)
    for store in (a, b):
        (now,) = store.memories()
        now = store.save_memory(now.text, memory_id=now.id, expected_revision=now.revision, protected=True,
                                when=f"When greeting the user on {store is a}")
        store.save_memory("The user's name is Blakely.", memory_id=now.id, expected_revision=now.revision,
                          protected=True)
    with pytest.raises(ValueError, match="forgotten"):
        b.save_memory("The user's name is BLAKE.", provenance="session")


@pytest.mark.parametrize("older", [True, False])
def test_an_always_choice_survives_even_if_the_first_edits_are_gone(tmp_path, older):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    fact = a.save_memory("Replies are short.", protected=True)
    b._facts.merge(a._facts.export())
    a.save_memory(fact.text, memory_id=fact.id, expected_revision=fact.revision, protected=True, always=True)
    for n in range(4 if older else facts.MAX_EDITS + 2):
        _edit(b, f"Replies are at most {n + 1} lines.")
    packet = b._facts.export()
    if older:
        packet["entries"] = [{k: v for k, v in e.items() if k != "edits"} for e in packet["entries"]]
    a._facts.merge(packet)
    assert [m.always for m in a.memories()] == [True]


def test_an_agents_edit_is_never_taken_for_one_made_from_the_owners(tmp_path):
    """The older worker's agent wrote the owner's words on the way to others."""
    a, b = _pair(tmp_path)
    _edit(a, "Deploys go to Alpha.")
    _edit(b, "Deploys go to Alpha.", protected=False)
    _edit(b, "Deploys go to Beta.", protected=False)
    mine, theirs = a._facts.export()["entries"][0], b._facts.export()["entries"][0]
    a._facts.merge(dict(b._facts.export(), entries=[dict(
        _conflict_from_an_older_worker(theirs, mine), id=mine["id"], origin=mine["origin"])]))
    assert [(m.text, m.protected) for m in a.memories()] == [("Deploys go to Alpha.", True)]


def test_undo_history_a_version_brought_along_is_not_its_own_past(tmp_path):
    a, b = _pair(tmp_path)
    _edit(a, "Deploys go to Alpha.", summary="Deploy to Alpha")
    _edit(a, "Deploys go to Beta.", summary="Deploy to Beta")
    _edit(b, "Deploys go to Gamma.")
    _sync(a, b)
    for store, text in ((a, "Deploys go to Alpha."), (b, "Deploys go to Delta.")):
        (past,) = store.archived_memories()
        store.save_memory(text, memory_id=past.id, expected_revision=past.revision, protected=True,
                          provenance="user", summary="Deploy to " + text.split()[-1][:-1])
    _sync(a, b)
    for store in (a, b):
        assert [(m.text, m.summary) for m in store.memories()] == [("Deploys go to Delta.", "Deploy to Delta")]
        assert "Deploys go to Alpha." in [m.text for m in store.archived_memories()]


def test_a_rejected_summary_does_not_return_through_a_third_worker(tmp_path):
    a, b, c = _pair(tmp_path, names="abc")
    for store in (a, b, c):  # from before edits were recorded, its history expired
        with facts.file_transaction(store._facts.lock):
            doc = store._facts._prepare()
            for e in doc["entries"]:
                e.pop("edits", None)
                e.update(revision=2, clock={e["origin"]: 2}, history=[], protected=True)
            store._facts._write(doc)
    _edit(a, "Deploy at once.", summary="Deploy immediately")
    _edit(b, "Deploy on Friday.")
    c._facts.merge(b._facts.export())
    c._facts.merge(a._facts.export())
    _edit(b, "Wait for approval.", summary="Wait for approval")
    c._facts.merge(b._facts.export())
    a._facts.merge(c._facts.export())
    _sync(a, b, c)
    for store in (a, b, c):
        assert [(m.text, m.summary) for m in store.memories()] == [("Wait for approval.", "Wait for approval")]


def test_an_always_choice_holds_whichever_order_three_workers_meet(tmp_path):
    for n, order in enumerate(((0, 1), (1, 0))):
        a, b, c = (SkillStore(tmp_path / f"{n}{name}") for name in "abc")
        fact = a.save_memory("Replies are short.", protected=True)
        for store in (b, c):
            store._facts.merge(a._facts.export())
        a.save_memory(fact.text, memory_id=fact.id, expected_revision=fact.revision, protected=True, always=True)
        _edit(b, "Replies are brief.")
        for turn in range(3):
            _edit(c, f"Replies are at most {turn + 1} lines.")
        for i in order:
            c._facts.merge((a, b)[i]._facts.export())
        _sync(a, b, c)
        for store in (a, b, c):
            assert [(m.text, m.always) for m in store.memories()] == [("Replies are at most 3 lines.", True)]


@pytest.mark.parametrize("deletion_first", [True, False])
def test_forgetting_a_memory_takes_an_edit_made_meanwhile(tmp_path, deletion_first):
    """As for any memory: a deletion wins, here over a version brought back."""
    a, b, c = (SkillStore(tmp_path / n) for n in "abc")
    a.save_memory("Call me Alex.", key="profile.nickname", protected=True)
    old = a._facts.export()
    b.save_memory("Call me Blake.", key="profile.nickname", protected=True)
    a._facts.merge(b._facts.export())
    c._facts.merge(a._facts.export())
    assert b.delete_memory(b.memories()[0].id, explicit=True)
    (past,) = c.archived_memories()
    c.save_memory("Call me Casey.", memory_id=past.id, expected_revision=past.revision, protected=True,
                  provenance="user")
    for store in ((b, c) if deletion_first else (c, b)):
        a._facts.merge(store._facts.export())
    _sync(a, b, c)
    for store in (a, b, c):
        store._facts.merge(old)
        assert store.memories() == []
        assert "Call me Blake." not in [m.text for m in store.archived_memories()]


def test_a_memory_keeps_its_id_when_a_past_version_comes_back(tmp_path):
    a, b = _pair(tmp_path, protected=True)
    _edit(b, "Deploys go to Alpha.", when="When deploying on a Friday")
    _edit(a, "Deploys go to Beta.", when="When deploying at night")
    _sync(a, b)
    (stands,), (past,) = a.memories(), a.archived_memories()
    back = a.save_memory(past.text, memory_id=past.id, expected_revision=past.revision, protected=True)
    assert (back.id, back.text, back.when) == (stands.id, "Deploys go to Alpha.", "When deploying on a Friday")
    _sync(a, b)
    for store in (a, b):
        assert [(m.text, m.when) for m in store.memories()] == [(back.text, back.when)]
        assert [(m.text, m.when) for m in store.archived_memories()] == [
            ("Deploys go to Beta.", "When deploying at night")]
    (past,) = a.archived_memories()
    a.save_memory(past.text, memory_id=past.id, expected_revision=past.revision, protected=True, when="When deploying")
    _sync(a, b)
    for store in (a, b):  # what was brought back is not listed beside what it became
        assert [(m.text, m.when) for m in store.memories()] == [("Deploys go to Beta.", "When deploying")]
        assert [(m.text, m.when) for m in store.archived_memories()] == [(back.text, back.when)]
    assert _view(a) == _view(b)


@pytest.mark.parametrize("upgraded", [True, False])
@pytest.mark.parametrize("between", [True, False])
@pytest.mark.parametrize("older_too", [True, False])
def test_an_older_history_never_proves_which_edit_a_summary_was_for(tmp_path, upgraded, between, older_too):
    a, b = _pair(tmp_path)
    _edit(b, "Deploy on Friday.", protected=False)
    if not between:
        _edit(b, "Wait for approval.", summary="Wait for approval")
    with facts.file_transaction(b._facts.lock):
        doc = b._facts._prepare()
        for e in doc["entries"]:
            e.pop("edits", None)
        b._facts._write(doc)
    if upgraded or between:
        _edit(b, "Wait for a clear approval.", summary="Wait for approval")
    _edit(a, "Deploy on Friday.", protected=False, summary="Deploy immediately")
    if older_too:
        with facts.file_transaction(a._facts.lock):
            doc = a._facts._prepare()
            for e in doc["entries"]:
                e.pop("edits", None)
            a._facts._write(doc)
    _sync(a, b)
    for store in (a, b):
        assert [m.summary for m in store.memories()] == ["Wait for approval"]


def test_forgetting_leaves_a_version_it_never_saw_archived(tmp_path):
    """Nothing the owner said goes without him having forgotten it there, and
    it does not stand again either, in whichever order the three sync."""
    for n, order in enumerate(("ba ca", "ab ba ca", "ca ba")):
        stores = {name: SkillStore(tmp_path / f"{n}{name}") for name in "abc"}
        a, b, c = stores.values()
        a.save_memory("Call me Al.", key="profile.nickname", protected=True)
        c._facts.merge(a._facts.export())
        _edit(c, "Call me Carrie.")
        _edit(a, "Call me Alex.")
        live = a._facts.export()
        c._facts.merge(live)  # Alex stands there, with both clocks
        b.save_memory("Call me Blake.", key="profile.nickname", protected=True)
        a._facts.merge(b._facts.export())
        assert b.delete_memory(b.memories()[0].id, explicit=True)
        for source, target in order.split():
            stores[target]._facts.merge(stores[source]._facts.export())
        _sync(a, b, c)
        for store in (a, b, c):
            store._facts.merge(live)
            assert not store.memories()
            assert sorted(m.text for m in store.archived_memories()) == ["Call me Alex.", "Call me Carrie."]
            with pytest.raises(ValueError, match="forgotten"):
                store.save_memory("Call me Blake.", provenance="session")


def test_a_replay_never_takes_a_later_correction_with_it(tmp_path):
    a, b, c = (SkillStore(tmp_path / n) for n in "abc")
    a.save_memory("Call me Al.", key="profile.nickname", protected=True)
    c._facts.merge(a._facts.export())
    _edit(c, "Call me Casey.")
    _edit(a, "Call me Alex.")
    replay = a._facts.export()
    b.save_memory("Call me Blake.", key="profile.nickname", protected=True)
    a._facts.merge(b._facts.export())
    assert b.delete_memory(b.memories()[0].id, explicit=True)
    a._facts.merge(b._facts.export())
    c._facts.merge(a._facts.export())
    c._facts.merge(replay)
    _sync(a, b, c)
    for store in (a, b, c):
        assert "Call me Casey." in [m.text for m in store.memories() + store.archived_memories()]


def test_a_version_brought_back_keeps_the_memorys_always_choice(tmp_path):
    a, b = _pair(tmp_path)
    _edit(a, "Deploys go to Alpha.")
    _edit(b, "Deploys go to Beta.", always=True)
    _sync(a, b)
    def restore(store, text, **choice):
        past = next(m for m in store.archived_memories() if m.text == text)
        store.save_memory(past.text, memory_id=past.id, expected_revision=past.revision, protected=True,
                          provenance="user", **choice)
        _sync(a, b)
        return [[(m.text, m.always) for m in s.memories()] for s in (a, b)]
    assert restore(a, "Deploys go to Alpha.") == [[("Deploys go to Alpha.", True)]] * 2
    assert restore(b, "Deploys go to Beta.", always=False) == [[("Deploys go to Beta.", False)]] * 2
    assert restore(a, "Deploys go to Alpha.") == [[("Deploys go to Alpha.", False)]] * 2


def test_an_always_choice_never_reaches_another_memory(tmp_path):
    for n, order in enumerate(("ba ca", "ca ba")):
        stores = {name: SkillStore(tmp_path / f"{n}{name}") for name in "abc"}
        a, b, c = stores.values()
        a.save_memory("Call me Alex.", key="profile.name", protected=True, always=True)
        c._facts.merge(a._facts.export())
        (fact,) = c.memories()
        c.save_memory("Call me Lex.", memory_id=fact.id, expected_revision=fact.revision, key="profile.nickname",
                      protected=True)
        b.save_memory("The user's name is Alexander.", protected=True)
        for source, target in order.split():
            stores[target]._facts.merge(stores[source]._facts.export())
        _sync(a, b, c)
        for store in (a, b, c):
            assert {m.text: m.always for m in store.memories()} == {
                "Call me Lex.": True, "The user's name is Alexander.": False}


def test_an_older_workers_restore_of_the_same_words_is_kept(tmp_path):
    """An older build brings a version back without naming the edit."""
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    a.save_memory("Call me Alex.", key="profile.nickname", protected=True)
    b.save_memory("Call me Blake.", key="profile.nickname", protected=True)
    a._facts.merge(b._facts.export())
    packet = a._facts.export()
    past = next(e for e in packet["entries"] if e.get("retired_at"))
    restored = {k: v for k, v in past.items() if k not in ("retired_at", "retired_reason")}
    restored.update(clock={**past["clock"], "c" * 32: 1}, revision=past["revision"] + 1)
    assert b.delete_memory(b.memories()[0].id, explicit=True)
    a._facts.merge(b._facts.export())
    a._facts.merge(dict(packet, store_id="c" * 32, entries=[dict(restored)]))
    assert [m.text for m in a.memories()] == ["Call me Alex."]


def test_a_past_version_forgotten_by_id_does_not_stand_under_the_memorys_own(tmp_path):
    a, b, c = _pair(tmp_path, names="abc")
    _edit(c, "Deploys go to staging two.", protected=False)
    _edit(b, "Deploys go to Alpha.")
    _edit(a, "Deploys go to Beta.")
    theirs = b._facts.export()
    a._facts.merge(theirs)
    (past,) = a.archived_memories()
    assert a.delete_memory(past.id, explicit=True)
    c._facts.merge(theirs)
    (now,) = a.memories()
    a.save_memory("Releases go out on Friday.", protected=True, provenance="user", replaces=[now.id])
    a._facts.merge(c._facts.export())
    _sync(a, b, c)
    for store in (a, b, c):
        assert [m.text for m in store.memories()] == ["Releases go out on Friday."]
        assert "Deploys go to Alpha." not in [m.text for m in store.archived_memories()]


def test_an_older_workers_restore_stands_though_two_workers_archived_it(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    a.save_memory("Call me Alex.", key="profile.nickname", protected=True, provenance="user")
    b.save_memory("Call me Blake.", key="profile.nickname", protected=True, provenance="user")
    first, second = a._facts.export(), b._facts.export()
    a._facts.merge(second)
    b._facts.merge(first)
    packet = b._facts.export()
    past = next(e for e in packet["entries"] if e.get("retired_at"))
    restored = {k: v for k, v in past.items() if k not in ("retired_at", "retired_reason")}
    restored.update(clock={**past["clock"], "c" * 32: 1}, revision=past["revision"] + 1)
    # The older worker forgot Blake, by its ID alone, and then brought Alex back.
    gone = facts.FactStore._tombstone(next(e for e in packet["entries"] if not e.get("retired_at")), 1e10)
    theirs = dict(packet, store_id="c" * 32, entries=[restored], tombstones=[gone])
    a._facts.merge(theirs)
    b._facts.merge(theirs)
    _sync(a, b)
    for store in (a, b):
        assert [m.text for m in store.memories()] == ["Call me Alex."]


def test_a_choice_given_while_bringing_a_version_back_is_the_newest(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    a.save_memory("Call me Alex.", key="profile.nickname", protected=True, provenance="user")
    b.save_memory("Call me Blake.", key="profile.nickname", protected=True, provenance="user", always=True)
    _sync(a, b)
    for choice in ({"always": False}, {}):
        (past,) = a.archived_memories()
        assert not any(facts.always_applies(e) for e in a._facts.snapshot()["archived"])
        a.save_memory(past.text, memory_id=past.id, expected_revision=past.revision, protected=True,
                      provenance="user", **choice)
        _sync(a, b)
        assert [[m.always for m in s.memories()] for s in (a, b)] == [[False], [False]]


def _as_an_older_worker_left_it(*stores):
    for store in stores:
        with facts.file_transaction(store._facts.lock):
            doc = store._facts._prepare()
            for e in doc["entries"]:
                e.pop("edits", None)
            store._facts._write(doc)


def test_a_forgotten_edit_stays_gone_though_an_older_worker_raised_its_revision(tmp_path):
    a, b, c = _pair(tmp_path, names="abc")
    _as_an_older_worker_left_it(a, b, c)
    _edit(b, "Deploys go to Alpha.")
    _as_an_older_worker_left_it(b)
    _edit(a, "Deploys go to Beta.")
    a._facts.merge(b._facts.export())
    (past,) = a.archived_memories()
    assert a.delete_memory(past.id, explicit=True)
    _edit(c, "Deploys go to staging two.", protected=False)
    _edit(c, "Deploys go to staging three.", protected=False)
    mine, theirs = b._facts.export()["entries"][0], c._facts.export()["entries"][0]
    joined = dict(_conflict_from_an_older_worker(mine, theirs), revision=3)
    (now,) = a.memories()
    a.save_memory("Releases go out on Friday.", protected=True, provenance="user", replaces=[now.id])
    a._facts.merge(dict(b._facts.export(), entries=[joined]))
    assert [m.text for m in a.memories()] == ["Releases go out on Friday."]
    assert "Deploys go to Alpha." not in [m.text for m in a.archived_memories()]


@pytest.mark.parametrize("swap", [True, False])
@pytest.mark.parametrize("relayed", [True, False])
def test_the_same_words_said_again_outlive_the_ones_forgotten(tmp_path, swap, relayed):
    a, b, c = _pair(tmp_path, names="abc")
    if swap:
        b, c = c, b  # whichever worker's name sorts first
    _edit(b, "Deploys go to Alpha.")
    _edit(a, "Deploys go to Beta.")
    theirs = b._facts.export()
    a._facts.merge(theirs)
    assert a.delete_memory(a.archived_memories()[0].id, explicit=True)
    _edit(c, "Deploys go to Alpha.", when="When deploying on a Friday")
    if relayed:
        c._facts.merge(theirs)
        b._facts.merge(c._facts.export())
    _sync(a, b, c)
    for store in (a, b, c):
        assert [(m.text, m.when) for m in store.memories()] == [("Deploys go to Alpha.", "When deploying on a Friday")]


def test_a_when_line_set_on_an_existing_memory_survives_another_workers_correction(tmp_path):
    a, b = _pair(tmp_path, protected=True)
    _as_an_older_worker_left_it(a, b)
    (fact,) = a.memories()
    a.save_memory(fact.text, memory_id=fact.id, expected_revision=fact.revision, protected=True,
                  when="When deploying the website")
    _edit(b, "Deploys go to production.")
    _sync(a, b)
    for store in (a, b):
        assert [(m.text, m.when) for m in store.memories()] == [
            ("Deploys go to production.", "When deploying the website")]


def test_bringing_a_version_back_with_a_new_choice_needs_its_revision(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    a.save_memory("Call me Alex.", key="profile.nickname", protected=True)
    b.save_memory("Call me Blake.", key="profile.nickname", protected=True)
    _sync(a, b)
    (past,) = a.archived_memories()
    with pytest.raises(ValueError):
        a.save_memory(past.text, memory_id=past.id, protected=True, always=True)
    assert [m.text for m in a.memories()] == ["Call me Blake."]
    a.save_memory(past.text, memory_id=past.id, expected_revision=past.revision, protected=True, always=True)
    assert [(m.text, m.always) for m in a.memories()] == [("Call me Alex.", True)]


def _set_when(store, when):
    (fact,) = store.memories()
    store.save_memory(fact.text, memory_id=fact.id, expected_revision=fact.revision, protected=True, when=when)


@pytest.mark.parametrize("swap", [True, False])
@pytest.mark.parametrize("c_first", [True, False])
@pytest.mark.parametrize("met", [True, False])
def test_an_instruction_added_to_the_same_words_outlives_the_ones_forgotten(tmp_path, swap, c_first, met):
    """Only the edit A held was forgotten; C wrote the words for itself."""
    a, b, c = _pair(tmp_path, names="abc")
    if swap:
        b, c = c, b
    for store in (c, b) if c_first else (b, c):
        _edit(store, "Deploys go to Alpha.")
    _edit(a, "Deploys go to Beta.")
    a._facts.merge(b._facts.export())
    assert a.delete_memory(a.archived_memories()[0].id, explicit=True)
    _set_when(c, "When deploying on a Friday")
    if met:
        _sync(b, c)
    _sync(a, b, c)
    for store in (a, b, c):
        assert ("Deploys go to Alpha.", "When deploying on a Friday") in [
            (m.text, m.when) for m in store.memories() + store.archived_memories()]
    assert _view(a) == _view(b) == _view(c)


def test_forgetting_words_two_workers_wrote_forgets_both_edits(tmp_path):
    a, b, c, d = _pair(tmp_path, names="abcd")
    for store in (b, c):
        _edit(store, "Deploys go to Alpha.")
    _edit(a, "Deploys go to Beta.")
    alone = [b._facts.export(), c._facts.export()]
    b._facts.merge(c._facts.export())
    a._facts.merge(b._facts.export())
    for past in a.archived_memories():
        a.delete_memory(past.id, explicit=True)
    for packet in (*alone, b._facts.export()):
        d._facts.merge(packet)
    _sync(a, b, c, d)
    for store in (a, b, c, d):
        assert [m.text for m in store.memories()] == ["Deploys go to Beta."]
        assert "Deploys go to Alpha." not in [m.text for m in store.archived_memories()]


@pytest.mark.parametrize("swap", [True, False])
def test_the_same_words_reached_by_different_ways_are_known_alike(tmp_path, swap):
    a, b = _pair(tmp_path, protected=True)
    if swap:
        a, b = b, a
    for text in ("Deploys go to P.", "Deploys go to Q.", "Deploys go to Alpha."):
        _edit(a, text)
    _edit(b, "Deploys go to Alpha.")
    first, second = a._facts.export(), b._facts.export()
    a._facts.merge(second)
    b._facts.merge(first)
    assert a._facts.export()["entries"][0]["edits"] == b._facts.export()["entries"][0]["edits"]
    assert facts._edits(a._facts.export()["entries"][0]) == facts._edits(b._facts.export()["entries"][0])
    _set_when(a, "When deploying on a Friday")
    _edit(b, "Deploys go to Beta.")
    _sync(a, b)
    for store in (a, b):
        assert [(m.text, m.when) for m in store.memories()] == [("Deploys go to Beta.", "When deploying on a Friday")]


def test_a_choice_given_now_is_newer_than_one_from_a_fast_clock(tmp_path, monkeypatch):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    a.save_memory("Call me Alex.", key="profile.nickname", protected=True, always=True)
    now = facts.time.time
    monkeypatch.setattr(facts.time, "time", lambda: now() + 3600)
    b.save_memory("Call me Blake.", key="profile.nickname", protected=True, always=True)
    monkeypatch.undo()
    _sync(a, b)
    (past,) = a.archived_memories()
    assert past.text == "Call me Alex."
    a.save_memory(past.text, memory_id=past.id, expected_revision=past.revision, protected=True, always=False)
    _sync(a, b)
    (past,) = a.archived_memories()
    assert past.text == "Call me Blake."
    a.save_memory(past.text, memory_id=past.id, expected_revision=past.revision, protected=True)
    _sync(a, b)
    for store in (a, b):
        assert [(m.text, bool(m.always)) for m in store.memories()] == [("Call me Blake.", False)]


def test_copies_that_already_agree_are_left_as_they_are(tmp_path):
    a, b = _pair(tmp_path, protected=True)
    _as_an_older_worker_left_it(a, b)
    before = a._facts.export()["entries"]
    a._facts.merge(b._facts.export())
    assert a._facts.export()["entries"] == before


ALPHA, FRIDAY = "Deploys go to Alpha.", "When deploying on a Friday"


def _written_apart(tmp_path, swap):
    """B and C each write the same words, C with an instruction; A writes other ones last."""
    a, b, c = _pair(tmp_path, names="abc")
    if swap:
        b, c = c, b
    _edit(b, "Deploys go to P.")
    _edit(b, ALPHA)
    _edit(c, ALPHA, when=FRIDAY)
    _edit(a, "Deploys go to Beta.")
    return a, b, c


@pytest.mark.parametrize("swap", [True, False])
def test_an_archived_edit_outlives_another_with_its_words_forgotten_elsewhere(tmp_path, swap):
    a, b, c = _written_apart(tmp_path, swap)
    for to, source in ((a, b), (b, c), (b, a), (c, b)):
        to._facts.merge(source._facts.export())
    (past,) = a.archived_memories()
    assert a.delete_memory(past.id, explicit=True)
    _sync(a, b, c)
    for store in (a, b, c):
        assert [m.text for m in store.memories()] == ["Deploys go to Beta."]
        assert (ALPHA, FRIDAY) in [(m.text, m.when) for m in store.archived_memories()]
    assert _view(a) == _view(b) == _view(c)


@pytest.mark.parametrize("swap", [True, False])
def test_forgetting_archived_words_spares_a_record_that_says_something_else_now(tmp_path, swap):
    a, b, c = _written_apart(tmp_path, swap)
    for to, source in ((a, c), (b, c), (a, b)):
        to._facts.merge(source._facts.export())
    past = a.archived_memories()[0]
    a.save_memory("Deploys go to Delta.", memory_id=past.id, expected_revision=past.revision, protected=True)
    for past in a.archived_memories():
        if past.text == ALPHA:
            a.delete_memory(past.id, explicit=True)
    _sync(a, b, c)
    for store in (a, b, c):
        assert [m.text for m in store.memories()] == ["Deploys go to Delta."]
        assert ALPHA not in [m.text for m in store.archived_memories()]
    assert _view(a) == _view(b) == _view(c)


def test_an_edit_made_apart_is_archived_though_its_words_led_to_the_ones_that_stand(tmp_path):
    a, b = _pair(tmp_path)
    _edit(b, ALPHA)
    _edit(a, "Deploys go to P.")
    _edit(a, ALPHA)
    a._facts.merge(b._facts.export())
    for text in ("Deploys go to Q.", "Deploys go to R.", "Deploys go to Beta."):
        _edit(b, text)
    _sync(a, b)
    for store in (a, b):
        assert [m.text for m in store.memories()] == ["Deploys go to Beta."]
        assert [m.text for m in store.archived_memories()] == [ALPHA]
    assert _view(a) == _view(b)


def test_an_older_worker_writing_the_same_words_again_made_an_edit_of_its_own(tmp_path):
    a, b = _pair(tmp_path)
    _edit(a, ALPHA)
    _edit(b, ALPHA)
    _sync(a, b)
    joined = b._facts.export()["entries"][0]
    assert joined["twins"]
    _edit(b, "Deploys go to Gamma.")
    _edit(b, ALPHA, summary="Use Alpha for deploys.")
    with facts.file_transaction(b._facts.lock):
        doc = b._facts._prepare()
        for e in doc["entries"]:  # an older build passes these on as they were
            e.update(edits=joined["edits"], twins=joined["twins"])
        b._facts._write(doc)
    _edit(a, "Deploys go to Beta.")
    _sync(a, b)
    for store in (a, b):
        assert [(m.text, m.summary) for m in store.memories()] == [("Deploys go to Beta.", None)]
        assert [m.text for m in store.archived_memories()] == [ALPHA]
    assert _view(a) == _view(b)


@pytest.mark.parametrize("seed", range(40))
def test_nothing_the_owner_said_is_lost_and_nothing_forgotten_returns(tmp_path, seed):
    """Three workers write, bring back, forget and sync one memory in any
    order, often in the same words. Who knew of which edit is kept beside them:
    one nobody replaced or forgot is still found on every worker."""
    r = random.Random(seed)
    stores = [s._facts for s in _pair(tmp_path, names="abc")]
    said, known, gone, replaced, wiped = [], [set(), set(), set()], set(), set(), False

    def look(store):
        doc = store.snapshot(read_only=True)
        return doc["entries"], facts.listed_archive(doc)

    for step in range(r.randint(8, 16)):
        i = r.randrange(3)
        store, x = stores[i], r.random()
        live, archive = look(store)
        past = [e for e in archive if e["text"] not in {m["text"] for m in live}]
        if x < .5 and (live or past):
            e = r.choice(past) if past and (x < .1 or not live) else live[0]
            text = f"Pool {r.randint(1, 3)}." if r.random() < .7 else f"Once {step}."
            try:
                store.save(text, memory_id=e["id"], expected_revision=e["revision"], provenance="user", protected=True)
            except ValueError as refused:
                assert "was forgotten" in str(refused)
                continue
            if text != e["text"]:
                replaced |= {n for n in known[i] if said[n] == e["text"]}
            elif e in live and e.get("protected"):
                continue  # what stands already says so: no edit
            said.append(text)
            known[i].add(len(said) - 1)
        elif x < .53 and live:
            store.forget(live[0]["id"], explicit=True)
            gone |= known[i]
            wiped = True
        elif x < .63 and past:
            e = r.choice(past)
            store.forget(e["id"], explicit=True)
            gone |= {n for n in known[i] if said[n] == e["text"]}
            replaced |= {n for n in known[i] if said[n] in {h["text"] for h in e["history"]}}
        else:
            j = r.choice([k for k in range(3) if k != i])
            store.merge(stores[j].export())
            known[i] |= known[j]
    for _ in range(4):
        for one in stores:
            for other in stores:
                if one is not other:
                    one.merge(other.export())
    views = []
    for store in stores:
        doc = store.snapshot(read_only=True)
        rows = doc["entries"] + doc["archived"]
        found = {e["text"] for e in doc["entries"] + facts.listed_archive(doc)}
        views.append(sorted((global_id(e), e["text"], e["revision"], bool(e.get("retired_at"))) for e in rows))
        assert wiped or not {t for n, t in enumerate(said) if n not in gone | replaced} - found
        assert not {e["text"] for e in rows} & {t for t in said if all(
            n in gone for n, other in enumerate(said) if other == t)}
    assert views[0] == views[1] == views[2]


@pytest.mark.parametrize("whole", [True, False])
def test_forgetting_a_value_that_lost_its_slot_spares_a_later_correction_of_it(tmp_path, whole):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    a.save_memory("Call me Alex.", key="profile.nickname", provenance="session", durable=True)
    early = a._facts.export()
    (fact,) = a.memories()
    a.save_memory("Call me Casey.", memory_id=fact.id, expected_revision=fact.revision, protected=True)
    b.save_memory("Call me Blake.", key="profile.nickname", provenance="session", durable=True)
    b._facts.merge(early)
    (stands,), (past,) = b.memories(), b.archived_memories()
    assert b.delete_memory(stands.id if whole else past.id, explicit=True)
    _sync(a, b)
    for store in (a, b):
        store._facts.merge(early)
        assert [m.text for m in store.memories()] == ["Call me Casey."]
        assert past.text not in [m.text for m in store.archived_memories()]
    assert _view(a) == _view(b)


def _bring_back(store, text, **save):
    past = next(m for m in store.archived_memories() if m.text == text)
    return store.save_memory(save.pop("now", text), memory_id=past.id, expected_revision=past.revision,
                             protected=True, **save)


def test_forgetting_archived_words_leaves_the_others_they_replaced(tmp_path):
    a, b, c = (SkillStore(tmp_path / n) for n in "abc")
    a.save_memory("Call me Ali.", key="profile.nickname", provenance="session", durable=True)
    b._facts.merge(a._facts.export())
    _edit(a, "Call me Alex.")
    _edit(b, "Call me Blake.")
    _sync(a, b)
    _bring_back(a, "Call me Alex.")
    c.save_memory("Call me Casey.", key="profile.nickname", protected=True)
    _sync(a, b, c)
    assert [m.text for m in a.memories()] == ["Call me Casey."]
    (past,) = [m for m in a.archived_memories() if m.text == "Call me Alex."]
    assert a.delete_memory(past.id, explicit=True)
    _sync(a, b, c)
    for store in (a, b, c):
        assert [m.text for m in store.memories()] == ["Call me Casey."]
        assert [m.text for m in store.archived_memories()] == ["Call me Blake."]


def test_saying_an_older_version_again_names_it_instead_of_reviving_its_record(tmp_path):
    a, b = _pair(tmp_path)
    _edit(a, "Deploys go to Alpha.")
    _edit(b, "Deploys go to Beta.")
    _sync(a, b)
    (stands,), (past,) = a.memories(), a.archived_memories()
    with pytest.raises(ValueError, match=f"{past.id} r{past.revision}.*older version of .{stands.id}"):
        a.save_memory(past.text, protected=True)
    assert [m.id for m in a.memories()] == [stands.id]


def test_a_version_brought_back_when_nothing_stands_is_forgotten_everywhere(tmp_path):
    a, b, c = _pair(tmp_path, names="abc")
    for store, text in ((a, "Deploys go to Alpha."), (b, "Deploys go to Bravo."), (c, "Deploys go to Charlie.")):
        _edit(store, text)
    a._facts.merge(b._facts.export())
    a._facts.merge(c._facts.export())
    assert c.delete_memory(c.memories()[0].id, explicit=True)
    _sync(a, b, c)
    assert a.memories() == []
    assert {m.text for m in a.archived_memories()} == {"Deploys go to Alpha.", "Deploys go to Bravo."}
    back = _bring_back(a, "Deploys go to Alpha.")
    assert not facts._PAST_ID.search(back.id)
    _sync(a, b, c)
    _bring_back(a, "Deploys go to Bravo.")
    assert b.delete_memory(b.memories()[0].id, explicit=True)
    _sync(a, b, c)
    for store in (a, b, c):
        assert "Deploys go to Alpha." not in [m.text for m in store.memories() + store.archived_memories()]


def test_a_version_comes_back_to_the_project_it_was_written_for(tmp_path):
    a, b = _pair(tmp_path, scope="project:site", key="deploy.target")
    _edit(a, "Deploys of the site go to Alpha.")
    _edit(b, "Deploys go to Beta.", scope="global")
    _sync(a, b)
    assert [(m.text, m.scope) for m in a.memories()] == [("Deploys go to Beta.", "global")]
    back = _bring_back(a, "Deploys of the site go to Alpha.", when="When deploying the site")
    assert (back.scope, back.key) == ("project:site", "deploy.target")
    _sync(a, b)
    for store in (a, b):
        assert [(m.text, m.scope) for m in store.memories()] == [("Deploys of the site go to Alpha.", "project:site")]


def test_an_older_workers_edit_of_a_version_brought_back_is_listed(tmp_path):
    a, b = _pair(tmp_path)
    _edit(a, "Deploys go to Alpha.")
    _edit(b, "Deploys go to Beta.")
    _sync(a, b)
    _bring_back(a, "Deploys go to Alpha.", now="Deploys go to Gamma.")
    _sync(a, b)
    with facts.file_transaction(b._facts.lock):  # an older build edits the record itself, and passes the rest on
        doc = b._facts._prepare()
        past = next(e for e in doc["archived"] if e.get("brought_back"))
        past.update(text="Deploys go to Delta.", revision=past["revision"] + 1, updated_at=past["updated_at"] + .001,
                    clock={**past["clock"], b._facts.store_id(): 1}, history=[{"text": past["text"], "at": 1.0, "revision": 1}])
        past.pop("retired_at"), past.pop("retired_reason")
        doc["archived"].remove(past)
        doc["entries"].append(past)
        b._facts._write(doc)
    _edit(a, "Deploys go to Epsilon.")
    a._facts.merge(b._facts.export())
    assert [m.text for m in a.memories()] == ["Deploys go to Epsilon."]
    assert "Deploys go to Delta." in [m.text for m in a.archived_memories()]


def test_bringing_an_ordinary_memory_back_never_writes_a_behaviour_rule(tmp_path):
    a, b = _pair(tmp_path)
    _edit(a, "Keep replies short.")
    (fact,) = b.memories()
    b.save_memory("When replying: use two sentences.", memory_id=fact.id, expected_revision=fact.revision,
                  key="behavior.all.replies", protected=True)
    _sync(a, b)
    (rule,) = a.memories()
    back = _bring_back(a, "Keep replies short.", when="When writing a reply")
    assert back.id != rule.id and back.key != rule.key
    _sync(a, b)
    for store in (a, b):
        assert {(m.text, m.key) for m in store.memories()} == {(rule.text, rule.key), ("Keep replies short.", back.key)}


def test_bringing_back_the_same_words_brings_their_instruction(tmp_path):
    a, b = _pair(tmp_path)
    _edit(a, "Deploys go to Alpha.", when="When deploying on a Friday", summary="Alpha on Friday")
    _edit(b, "Deploys go to Beta.")
    _sync(a, b)
    _edit(a, "Deploys go to Alpha.", when="When deploying on a Saturday", summary="Alpha on Saturday")
    (stands,), friday = a.memories(), next(m for m in a.archived_memories() if m.when == "When deploying on a Friday")
    back = a.save_memory(friday.text, memory_id=friday.id, expected_revision=friday.revision, protected=True)
    assert (back.id, back.when, back.summary) == (stands.id, "When deploying on a Friday", "Alpha on Friday")
    (saturday,) = [m for m in a.archived_memories() if m.text == friday.text]
    assert saturday.when == "When deploying on a Saturday"
    assert a.delete_memory(saturday.id, explicit=True)  # and forgetting that one leaves what stands
    _sync(a, b)
    for store in (a, b):
        assert [(m.text, m.when) for m in store.memories()] == [(friday.text, friday.when)]


def test_forgetting_archived_words_takes_each_time_they_were_written_and_replaced(tmp_path):
    a, b, c = _pair(tmp_path, names="abc")
    _edit(a, "Deploys go to Alpha.")
    first = a._facts.export()
    _edit(b, "Deploys go to Alpha.")
    _edit(a, "Deploys go to Beta.")
    a._facts.merge(b._facts.export())
    _edit(c, "Deploys go to Gamma.")
    c._facts.merge(first)
    (past,) = a.archived_memories()
    assert a.delete_memory(past.id, explicit=True)
    _sync(a, b, c)
    for store in (a, b, c):
        assert "Deploys go to Alpha." not in [m.text for m in store.memories() + store.archived_memories()]
        assert len(store.memories()) == 1


def _said(store):
    return sorted(m.text for m in store.memories() + store.archived_memories())


def _only_archived(tmp_path, **save):
    """Two workers on which one of the owner's wordings is left and nothing
    stands: b forgot the one that did before it had heard of this one."""
    a, b = _pair(tmp_path)
    _edit(a, "Deploys go to Alpha.", **save)
    _edit(b, "Deploys go to Beta.")
    a._facts.merge(b._facts.export())
    assert b.delete_memory(b.memories()[0].id, explicit=True)
    _sync(a, b)
    (past,) = a.archived_memories()
    assert a.memories() == [] and past.text == "Deploys go to Alpha."
    return a, b, past


def test_a_key_does_not_reach_a_past_version(tmp_path):
    a, b = _pair(tmp_path, scope="project:site", key="deploy.target")
    _edit(a, "Deploys of the site go to Alpha.")
    _edit(b, "Deploys go to Beta.", scope="global")
    _sync(a, b)
    with pytest.raises(ValueError, match="supply memory_id"):
        a.save_memory("Deploys of the site go to Gamma.", key="deploy.target", scope="project:site",
                      expected_revision=1, protected=True)
    back = _bring_back(a, "Deploys of the site go to Alpha.", now="Deploys of the site go to Gamma.")
    assert not facts._PAST_ID.search(back.id)
    (past,) = [m for m in b.archived_memories() if m.text == "Deploys of the site go to Alpha."]
    assert b.delete_memory(past.id, explicit=True)
    _sync(a, b)
    for store in (a, b):
        assert [m.text for m in store.memories()] == ["Deploys of the site go to Gamma."]


def test_a_past_version_cannot_be_replaced_by_name(tmp_path):
    a, b = _pair(tmp_path)
    _edit(a, "Deploys go to Alpha.")
    _edit(b, "Deploys go to Beta.")
    _sync(a, b)
    (past,), receipt = a.archived_memories(), {}
    a.save_memory("Releases go out on Friday.", protected=True, replaces=[past.id], receipt=receipt)
    assert receipt["replaced"] == [] and past.id in receipt["skipped"][0]
    assert a.archived_memories() == [past]


@pytest.mark.parametrize("words", ["Deploys go to Gamma.", "Deploys go to Alpha."])
@pytest.mark.parametrize("named", [True, False])
@pytest.mark.parametrize("stands", [True, False])
def test_an_agent_cannot_put_its_words_over_an_archived_one_of_the_owners(tmp_path, words, named, stands):
    a, b, past = _only_archived(tmp_path)
    if stands:
        a, b = _pair(tmp_path / "both")
        _edit(a, "Deploys go to Alpha.")
        _edit(b, "Deploys go to Beta.")
        _sync(a, b)
        (past,) = a.archived_memories()
    target = {"memory_id": past.id, "expected_revision": past.revision} if named else {}
    if named or words == past.text:
        for tier in ({"durable": True}, {}):
            with pytest.raises(ValueError):
                a.save_memory(words, provenance="session", when="When deploying", **target, **tier)
    else:
        a.save_memory(words, provenance="session", when="When deploying", durable=True)
    assert past in a.archived_memories()


def test_saying_the_only_version_left_again_brings_it_back(tmp_path):
    a, b, past = _only_archived(tmp_path, when="When deploying")
    back = a.save_memory(past.text, protected=True, provenance="user")
    assert (back.text, back.when) == (past.text, past.when) and not facts._PAST_ID.search(back.id)
    assert _said(a) == [past.text]
    assert a.delete_memory(back.id, explicit=True)
    _sync(a, b)
    assert _said(a) == _said(b) == []


@pytest.mark.parametrize("key", [None, "deploy.target"])
@pytest.mark.parametrize("replaced", [True, False])
def test_what_is_listed_can_be_edited_though_its_words_were_forgotten_elsewhere(tmp_path, key, replaced):
    a, b = _pair(tmp_path, key=key)
    _edit(a, "Deploys go to Alpha.")
    if replaced:
        fact = a.save_memory("Deploys go to Alpha.", key=key, scope="project:site", protected=True, provenance="user")
        new = a.save_memory("The site is deployed by hand.", scope="project:site", protected=True, replaces=[fact.id])
        assert a.delete_memory(next(m.id for m in a.memories() if m.id != new.id), explicit=True)
    else:
        _edit(b, "Deploys go to Alpha.")
        _edit(b, "Deploys go to Beta.")
        a._facts.merge(b._facts.export())
        assert b.delete_memory(b.memories()[0].id, explicit=True)
    _sync(a, b)
    (fact,) = a.archived_memories()
    assert (fact.text, fact.key) == ("Deploys go to Alpha.", key)
    with pytest.raises(ValueError):
        a.save_memory(fact.text, memory_id=fact.id, expected_revision=fact.revision, provenance="session", durable=True,
                      when="When deploying on a Friday")
    back = a.save_memory(fact.text, memory_id=fact.id, expected_revision=fact.revision, protected=True,
                         when="When deploying on a Friday")
    assert (back.text, back.when, back.key) == (fact.text, "When deploying on a Friday", key)
    _sync(a, b)
    for store in (a, b):
        assert fact.text in [m.text for m in store.memories()]


def test_a_version_without_a_slot_takes_none_when_it_comes_back(tmp_path):
    a, b = _pair(tmp_path, scope="project:site")
    _edit(a, "Deploys of the site go to Alpha.")
    _edit(b, "Deploys go to Beta.", scope="global", key="deploy.target")
    _sync(a, b)
    a.save_memory("The site is deployed by hand.", key="deploy.target", scope="project:site", protected=True)
    back = _bring_back(a, "Deploys of the site go to Alpha.")
    assert back.key is None
    _sync(a, b)
    for store in (a, b):
        assert sorted(m.text for m in store.memories()) == [
            "Deploys of the site go to Alpha.", "The site is deployed by hand."]


@pytest.mark.parametrize("own", [True, False])
def test_a_version_comes_back_to_a_slot_another_memory_took(tmp_path, own):
    a, b = _pair(tmp_path, scope="project:site", key="deploy.target")
    _edit(a, "Deploys of the site go to Alpha.", protected=own)
    _edit(b, "Deploys go to Beta.", scope="global")
    a._facts.merge(b._facts.export())
    assert b.delete_memory(b.memories()[0].id, explicit=True)
    b.save_memory("The site is deployed by hand.", key="deploy.target", scope="project:site", protected=True,
                  restore=True)
    _sync(a, b)
    (held,), (past,) = a.memories(), a.archived_memories()
    assert (held.text, past.text) == ("The site is deployed by hand.", "Deploys of the site go to Alpha.")
    if not own:
        with pytest.raises(ValueError, match=held.id):
            a.save_memory(past.text, memory_id=past.id, expected_revision=past.revision, provenance="session", durable=True)
    back = _bring_back(a, past.text, **({} if own else {"provenance": "user"}))
    assert back.id != held.id
    _sync(a, b)
    for store in (a, b):
        assert [m.text for m in store.memories()] == [past.text]
        assert [m.text for m in store.archived_memories()] == [held.text]


def test_forgetting_a_version_keeps_the_ones_it_replaced_editable(tmp_path):
    a, b, c = (SkillStore(tmp_path / n) for n in "abc")
    a.save_memory("Call me Ali.", key="profile.nickname", provenance="session", durable=True)
    b._facts.merge(a._facts.export())
    _edit(a, "Call me Alex.")
    _edit(b, "Call me Blake.")
    _sync(a, b)
    _bring_back(a, "Call me Alex.")
    c.save_memory("Call me Casey.", key="profile.nickname", protected=True)
    _sync(a, b, c)
    (alex,) = [m for m in a.archived_memories() if m.text == "Call me Alex."]
    assert a.delete_memory(alex.id, explicit=True)
    _sync(a, b, c)
    back = _bring_back(b, "Call me Blake.", when="When greeting me")
    assert (back.text, back.when) == ("Call me Blake.", "When greeting me")
    _sync(a, b, c)
    for store in (a, b, c):
        assert [m.text for m in store.memories()] == ["Call me Blake."]
        assert "Call me Alex." not in _said(store)


def test_forgetting_a_slot_loser_two_workers_wrote_forgets_both_edits(tmp_path):
    a, b, c = (SkillStore(tmp_path / n) for n in "abc")
    a.save_memory("Call me Ali.", key="profile.nickname", provenance="session", durable=True)
    b._facts.merge(a._facts.export())
    _edit(a, "Call me Alex.")
    _edit(b, "Call me Alex.")
    _sync(a, b)
    c.save_memory("Call me Blake.", key="profile.nickname", protected=True)
    _sync(a, b, c)
    (alex,) = a.archived_memories()
    assert alex.text == "Call me Alex." and not facts._PAST_ID.search(alex.id)
    assert a.delete_memory(alex.id, explicit=True)
    _sync(a, b, c)
    for store in (a, b, c):
        assert _said(store) == ["Call me Blake."]


@pytest.mark.parametrize("dotted", [False, True])
def test_forgetting_archived_words_takes_an_earlier_edit_an_offline_worker_holds(tmp_path, dotted):
    a, b, c = (SkillStore(tmp_path / n) for n in "abc")
    a.save_memory("Call me Alex.", key="profile.nickname", provenance="session", durable=True)
    b._facts.merge(a._facts.export())
    _edit(a, "Call me Alex.")
    if dotted:  # and then corrected it, while another worker wrote Alex as well
        d = SkillStore(tmp_path / "d")
        d._facts.merge(b._facts.export())
        _edit(d, "Call me Al.")
        _edit(d, "Call me Alex.")
        _edit(a, "Call me Ali.")
        _sync(a, d)
    c.save_memory("Call me Blake.", key="profile.nickname", protected=True)
    _sync(a, c)
    (alex,) = [m for m in a.archived_memories() if m.text == "Call me Alex."]
    assert bool(facts._PAST_ID.search(alex.id)) == dotted
    assert a.delete_memory(alex.id, explicit=True)
    _sync(a, b, c)
    for store in (a, b, c):
        assert _said(store) == (["Call me Ali.", "Call me Blake."] if dotted else ["Call me Blake."])


def test_forgetting_a_slot_loser_keeps_what_it_was_corrected_from_away(tmp_path):
    a, b, c = (SkillStore(tmp_path / n) for n in "abc")
    a.save_memory("Call me Al.", key="profile.nickname", protected=True)
    b._facts.merge(a._facts.export())
    _edit(a, "Call me Alex.")
    c.save_memory("Call me Blake.", key="profile.nickname", protected=True)
    _sync(a, c)
    assert a.delete_memory(a.archived_memories()[0].id, explicit=True)
    assert a.delete_memory(a.memories()[0].id, explicit=True)
    _sync(a, b, c)
    for store in (a, b, c):
        assert _said(store) == []


def test_an_early_copy_of_a_version_that_is_kept_does_not_return(tmp_path):
    a, b, c, d = (SkillStore(tmp_path / n) for n in "abcd")
    a.save_memory("Call me Al.", key="profile.nickname", protected=True)
    b._facts.merge(a._facts.export())
    _edit(a, "Call me Alex.")
    early = a._facts.export()
    _edit(a, "Call me Ali.")
    _edit(b, "Call me Bo.")
    _sync(a, b)
    c.save_memory("Call me Blake.", key="profile.nickname", protected=True)
    _sync(a, b, c)
    (slot,) = [m for m in a.archived_memories() if not facts._PAST_ID.search(m.id)]
    (kept,) = [m for m in a.archived_memories() if m.id != slot.id]
    assert (slot.text, kept.text) == ("Call me Bo.", "Call me Ali.")
    assert a.delete_memory(slot.id, explicit=True)
    d._facts.merge(early)
    _sync(a, b, c, d)
    for store in (a, b, c, d):
        assert _said(store) == ["Call me Ali.", "Call me Blake."]


def test_forgetting_archived_words_reaches_an_earlier_edit_archived_elsewhere(tmp_path):
    a, b, c = _pair(tmp_path, names="abc")
    _edit(a, "Deploys go to Alpha.", protected=False)
    c._facts.merge(a._facts.export())
    _edit(a, "Deploys go to Alpha.")
    _edit(b, "Deploys go to Beta.")
    a._facts.merge(b._facts.export())
    c._facts.merge(b._facts.export())
    (past,), (earlier,) = a.archived_memories(), c.archived_memories()
    assert past.text == earlier.text and past.id != earlier.id
    assert a.delete_memory(past.id, explicit=True)
    _sync(a, b, c)
    for store in (a, b, c):
        assert _said(store) == ["Deploys go to Beta."]


def test_words_replaced_on_one_worker_and_edited_on_another_are_archived(tmp_path):
    a, b = _pair(tmp_path)
    _edit(a, "Deploys go to Alpha.", protected=False)
    a.save_memory("Releases go out on Friday.", protected=True, replaces=[a.memories()[0].id])
    _edit(b, "Deploys go to Beta.")
    _sync(a, b)
    for store in (a, b):
        assert sorted(m.text for m in store.memories()) == ["Deploys go to Beta.", "Releases go out on Friday."]
        assert [m.text for m in store.archived_memories()] == ["Deploys go to Alpha."]


def test_background_learning_does_not_take_a_slot_by_repeating_another_memory(tmp_path):
    (store,) = [SkillStore(tmp_path / "a")]
    store.save_memory("Deploys are done by hand.", provenance="session", durable=True)
    store.save_memory("Deploys go to Alpha.", key="deploy.target", provenance="session", durable=True)
    before = store.memories()
    with pytest.raises(ValueError, match="already holds another value"):
        store.save_memory("Deploys are done by hand.", key="deploy.target", provenance="session", durable=True, automatic=True)
    assert store.memories() == before


def test_words_brought_back_outlast_copies_from_before_others_were_forgotten(tmp_path):
    a, b, c = _pair(tmp_path, names="abc")
    _edit(b, "Deploys go to Zeta.")
    a._facts.merge(b._facts.export())
    c._facts.merge(b._facts.export())
    for text in ("Deploys go to Eta.", "Deploys go to Theta.", "Deploys go to Gamma."):
        _edit(c, text)
    _edit(b, "Deploys go to Beta.")
    _edit(a, "Deploys go to Alpha.")
    a._facts.merge(b._facts.export())
    c._facts.merge(b._facts.export())
    early = [s._facts.export() for s in (a, b, c)]
    (beta,) = a.archived_memories()
    assert beta.text == "Deploys go to Beta." and a.delete_memory(beta.id, explicit=True)
    _sync(a, b, c)
    assert [m.text for m in c.memories()] == ["Deploys go to Alpha."]
    _bring_back(c, "Deploys go to Gamma.")  # as it was first written here
    for packet in early:
        for store in (a, b, c):
            store._facts.merge(packet)
    _sync(a, b, c)
    for store in (a, b, c):
        assert [m.text for m in store.memories()] == ["Deploys go to Gamma."]
        assert _said(store) == ["Deploys go to Alpha.", "Deploys go to Gamma."]


@pytest.mark.parametrize("field, value", [
    ("when", "When deploying the website"), ("summary", "Website deploys"), ("triggers", {"tools": ["Bash"]})])
def test_an_instruction_for_words_corrected_elsewhere_reaches_the_ones_that_stand(tmp_path, field, value):
    a, b, c = _pair(tmp_path, names="abc")
    _edit(a, "Deploys go to staging.")
    _sync(a, b, c)
    _edit(a, "Deploys go to Alpha.")
    _edit(b, "Deploys go to Beta.")
    _sync(a, b)
    _edit(c, "Deploys go to staging.", **{field: value})
    _sync(a, b, c)
    for store in (a, b, c):
        (live,) = store._facts.snapshot(read_only=True)["entries"]
        assert (live["text"], live[field]) == ("Deploys go to Beta.", value)


@pytest.mark.parametrize("forgotten", [True, False])
def test_an_instruction_for_a_displaced_version_does_not_reach_the_one_brought_back(tmp_path, forgotten):
    a, b = _pair(tmp_path, when="When pushing code", triggers={"tools": ["Bash"]})
    _edit(a, "Ask before pushing.", protected=False)
    _edit(b, "Push straight away.", protected=False)
    _sync(a, b)
    _edit(b, "Push straight away.", protected=False, summary="Push straight away")
    _bring_back(a, "Ask before pushing.", provenance="user")
    if forgotten:
        (push,) = [m for m in a.archived_memories() if m.text == "Push straight away."]
        assert a.delete_memory(push.id, explicit=True)
    _sync(a, b)
    for store in (a, b):
        (live,) = store._facts.snapshot(read_only=True)["entries"]
        assert (live["text"], live["when"]) == ("Ask before pushing.", "When pushing code")
        assert "Push straight" not in facts.act_line(live)


@pytest.mark.parametrize("field, value", [
    ("when", "When pushing to a disposable test branch only"), ("summary", "Push test branches straight away"),
    ("triggers", {"tools": ["Edit"]})])
@pytest.mark.parametrize("hears_first", ["a", "b"])
def test_an_instruction_for_a_displaced_version_stays_with_it_in_the_archive(tmp_path, field, value, hears_first):
    a, b = _pair(tmp_path, when="When pushing code", triggers={"tools": ["Bash"]})
    _edit(a, "Ask before pushing.")
    _edit(b, "Push straight away.")
    _sync(a, b)
    _bring_back(a, "Ask before pushing.", provenance="user")
    _edit(b, "Push straight away.", **{field: value})
    _sync(*((a, b) if hears_first == "a" else (b, a)))
    for store in (a, b):
        doc = store._facts.snapshot(read_only=True)
        (live,), (past,) = doc["entries"], [e for e in doc["archived"] if e["text"] == "Push straight away."]
        assert live["text"] == "Ask before pushing." and live.get(field) != value
        assert past[field] == value
    _bring_back(b, "Push straight away.", provenance="user")
    _sync(a, b)
    for store in (a, b):
        (live,) = store._facts.snapshot(read_only=True)["entries"]
        assert (live["text"], live[field]) == ("Push straight away.", value)


def test_an_instruction_reaches_a_later_version_with_the_same_words(tmp_path):
    a, b = _pair(tmp_path, protected=True, when="When deploying")
    _edit(b, "Deploys go to Beta.")
    _edit(a, "Deploys go to Alpha.")
    a._facts.merge(b._facts.export())
    _bring_back(a, next(m.text for m in a.archived_memories()), provenance="user")
    if a.memories()[0].text == "Deploys go to Alpha.":
        _bring_back(a, "Deploys go to Beta.", provenance="user")
    _edit(b, "Deploys go to Beta.", when="When deploying the website")
    _bring_back(a, "Deploys go to Alpha.", provenance="user")
    _sync(a, b)
    for store in (a, b):
        assert [m.text for m in store.memories()] == ["Deploys go to Alpha."]
        assert [(m.text, m.when) for m in store.archived_memories()] == [
            ("Deploys go to Beta.", "When deploying the website")]


def test_bringing_back_words_keeps_the_instruction_they_were_listed_with(tmp_path):
    a, b = _pair(tmp_path, when="When deploying")
    _edit(a, "Deploys go to staging.", when="When deploying the app")
    _edit(b, "Deploys go to staging.", when="When deploying the website")
    _edit(b, "Deploys go to Beta.")
    _sync(a, b)
    (app,) = [m for m in b.archived_memories() if m.when == "When deploying the app"]
    b.save_memory(app.text, memory_id=app.id, expected_revision=app.revision, provenance="user", protected=True)
    _sync(a, b)
    for store in (a, b):
        assert [(m.text, m.when) for m in store.memories()] == [("Deploys go to staging.", "When deploying the app")]


def test_an_instruction_for_what_words_brought_back_replaced_does_not_reach_them(tmp_path):
    a, b, c = _pair(tmp_path, protected=True, names="abc", when="When deploying")
    _edit(a, "Deploys go to Alpha.")
    _edit(b, "Deploys go to Beta.")
    _edit(c, "Deploys go to Beta.")
    _sync(a, b)
    (other,) = a.archived_memories()
    replaced = a.memories()[0].text
    _edit(a, "Deploys go to Gamma.")
    _bring_back(a, other.text, provenance="user")
    _edit(b, replaced, when="When deploying the website")
    _sync(a, b, c)
    for store in (a, b, c):
        assert [(m.text, m.when) for m in store.memories()] == [(other.text, "When deploying")]


def _apart(tmp_path):
    """One slot filled on two workers that had not met; b's words, said last, stand."""
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    for store, text in ((a, "Ask before pushing."), (b, "Push straight away.")):
        store.save_memory(text, key="push.policy", provenance="user", protected=True,
                          when="When pushing code", triggers={"tools": ["Bash"]})
    return a, b


@pytest.mark.parametrize("forgotten", [True, False])
def test_an_instruction_for_a_version_saved_apart_does_not_reach_the_one_brought_back(tmp_path, forgotten):
    a, b = _apart(tmp_path)
    _sync(a, b)
    assert [m.text for m in a.memories()] == ["Push straight away."]
    _bring_back(a, "Ask before pushing.", provenance="user")
    if forgotten:
        (push,) = [m for m in a.archived_memories() if m.text == "Push straight away."]
        assert a.delete_memory(push.id, explicit=True)
    _edit(b, "Push straight away.", summary="Push straight away")
    _sync(a, b)
    for store in (a, b):
        (live,) = store._facts.snapshot(read_only=True)["entries"]
        assert live["text"] == "Ask before pushing." and "Push straight" not in facts.act_line(live)
        assert [m.summary for m in store.archived_memories()] == ([] if forgotten else ["Push straight away"])


def test_an_instruction_for_a_version_saved_apart_reaches_it_where_it_was_brought_back(tmp_path):
    a, b = _apart(tmp_path)
    b._facts.merge(a._facts.export())
    _bring_back(b, "Ask before pushing.", provenance="user")
    _edit(a, "Ask before pushing.", when="When pushing to production only")
    _sync(a, b)
    for store in (a, b):
        assert [(m.text, m.when) for m in store.memories()] == [
            ("Ask before pushing.", "When pushing to production only")]


@pytest.mark.parametrize("field, value, changed", [
    ("summary", "Ask only for production pushes", ""), ("triggers", {"tools": ["Edit"]}, {}),
    ("when", "When pushing to production", "When pushing code")])
def test_what_is_changed_on_bringing_words_back_stays_changed(tmp_path, field, value, changed):
    a, b = _apart(tmp_path)
    _edit(b, "Push straight away.", triggers={})
    _edit(a, "Ask before pushing.", **{field: value})
    _sync(a, b)
    _bring_back(a, "Ask before pushing.", provenance="user", **{field: changed})
    _sync(a, b)
    for store in (a, b):
        (live,) = store._facts.snapshot(read_only=True)["entries"]
        assert live["text"] == "Ask before pushing." and (live.get(field) or type(changed)()) == changed


def test_bringing_words_back_without_a_when_line_clears_none(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    a.save_memory("Ask before pushing.", key="push.policy", provenance="user", protected=True, triggers={"tools": ["Bash"]})
    b.save_memory("Push straight away.", key="push.policy", provenance="user", protected=True, when="When pushing code")
    b._facts.merge(a._facts.export())
    _edit(a, "Ask before pushing.", when="When pushing to production only")
    _bring_back(b, "Ask before pushing.", provenance="user", summary="Ask before production pushes")
    _sync(a, b)
    for store in (a, b):
        assert [(m.text, m.when, m.summary) for m in store.memories()] == [
            ("Ask before pushing.", "When pushing to production only", "Ask before production pushes")]


def test_a_derived_when_line_stays_one_when_its_words_are_brought_back(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    a.save_memory("Ask before pushing.", key="push.policy", provenance="user", protected=True)
    (fact,) = a.memories()
    a._facts.annotate(fact.id, when="When pushing code", expected_revision=fact.revision)
    (derived,) = a._facts.snapshot(read_only=True)["entries"]
    assert derived["when_basis"]
    b.save_memory("Push straight away.", key="push.policy", provenance="user", protected=True)
    _sync(a, b)
    _bring_back(b, "Ask before pushing.", provenance="user")
    (live,) = b._facts.snapshot(read_only=True)["entries"]
    assert [live[k] for k in ("when", "when_at", "when_basis")] == [derived[k] for k in ("when", "when_at", "when_basis")]


def test_reworded_when_brought_back_a_memory_is_delivered_by_its_new_words(tmp_path):
    a, b = _pair(tmp_path, "Use the short release checklist.", protected=True)
    (fact,) = a.memories()
    a._facts.annotate(fact.id, when="When preparing a release", expected_revision=fact.revision)
    _sync(a, b)
    _edit(a, "Run pytest before release.")
    _edit(b, "Run the release checklist in CI.")
    _sync(a, b)
    (stands,), (past,) = b.memories(), b.archived_memories()
    b.save_memory("Run pytest with two workers before release.", memory_id=past.id, expected_revision=past.revision,
                  provenance="user", protected=True)
    (live,) = b._facts.snapshot(read_only=True)["entries"]
    assert live["id"] == stands.id and written_when(live) is None and triggers.is_act_time(live)
    (ready,) = triggers.prepare([live])
    assert ready.triggers.command == triggers.derive_triggers("", live["text"]).command != ()


@pytest.mark.parametrize("apart", [True, False])
def test_an_agent_does_not_change_the_owners_instruction_through_an_older_copy(tmp_path, apart):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    a.save_memory("Ask before pushing.", key="push.policy", provenance="session", durable=True, when="When pushing code")
    if apart:
        b.save_memory("Push straight away.", key="push.policy", provenance="user", protected=True, when="When pushing code")
        b._facts.merge(a._facts.export())
        _bring_back(b, "Ask before pushing.", provenance="user", when="When pushing to production only")
    else:
        b._facts.merge(a._facts.export())
        _edit(b, "Ask me before pushing.", when="When pushing to production only")
    _edit(a, "Ask before pushing.", protected=False, when="When pushing any branch")
    _sync(a, b)
    for store in (a, b):
        assert [m.when for m in store.memories()] == ["When pushing to production only"]


def test_an_agents_instruction_does_not_become_the_owners_on_a_third_worker(tmp_path):
    a, b, c = _pair(tmp_path, names="abc")
    _edit(c, "Ask me before deploying.")
    a._facts.merge(c._facts.export())
    _edit(c, "Ask me twice before deploying.", when="When deploying to production only")
    _edit(b, "Deploys go to staging.", protected=False, when="When deploying anywhere")
    a._facts.merge(b._facts.export())
    _sync(a, b, c)
    for store in (a, b, c):
        assert [(m.text, m.when) for m in store.memories()] == [
            ("Ask me twice before deploying.", "When deploying to production only")]


def test_an_archived_version_takes_its_newest_instruction_from_another_workers_copy(tmp_path):
    a, b = _apart(tmp_path)
    b._facts.merge(a._facts.export())
    _bring_back(b, "Ask before pushing.", provenance="user")
    _edit(b, "Ask twice before pushing.")
    a._facts.merge(b._facts.export())
    _edit(b, "Ask twice before pushing.", when="When pushing to production only")
    for store in (a, b):  # each archives it for itself
        _bring_back(store, "Push straight away.", provenance="user")
    _sync(a, b)
    for store in (a, b):
        assert {m.text for m in store.memories()} == {"Push straight away."}
        assert [m.when for m in store.archived_memories() if m.text == "Ask twice before pushing."] == [
            "When pushing to production only"]


def test_an_instruction_reaches_words_brought_back_as_a_new_memory(tmp_path):
    a, b, past = _only_archived(tmp_path, when="When deploying")
    early = SkillStore(tmp_path / "c")
    early._facts.merge(a._facts.export())
    a.save_memory(past.text, memory_id=past.id, expected_revision=past.revision, provenance="user", protected=True)
    early.save_memory(past.text, memory_id=early.archived_memories()[0].id, provenance="user", protected=True,
                      expected_revision=past.revision, when="When deploying the website")
    _sync(a, b, early)
    for store in (a, b, early):
        assert [(m.text, m.when) for m in store.memories()] == [(past.text, "When deploying the website")]


@pytest.mark.parametrize("forgotten", [True, False])
def test_an_instruction_for_the_same_words_listed_apart_stays_with_its_own(tmp_path, forgotten):
    a, b = _pair(tmp_path)
    _edit(a, "Deploys go to Alpha.", when="When deploying on a Friday", summary="Alpha on Friday")
    _edit(b, "Deploys go to Beta.")
    _sync(a, b)
    _edit(a, "Deploys go to Alpha.", when="When deploying on a Saturday", summary="Alpha on Saturday")
    _sync(a, b)
    friday = next(m for m in a.archived_memories() if m.when == "When deploying on a Friday")
    a.save_memory(friday.text, memory_id=friday.id, expected_revision=friday.revision, provenance="user", protected=True)
    _edit(b, "Deploys go to Alpha.", summary="Deploy to Alpha on Saturdays only")
    if forgotten:
        (saturday,) = [m for m in a.archived_memories() if m.text == friday.text]
        assert a.delete_memory(saturday.id, explicit=True)
    _sync(a, b)
    for store in (a, b):
        assert [(m.when, m.summary) for m in store.memories()] == [("When deploying on a Friday", "Alpha on Friday")]
        assert [(m.when, m.summary) for m in store.archived_memories() if m.text == friday.text] == (
            [] if forgotten else [("When deploying on a Saturday", "Deploy to Alpha on Saturdays only")])


def test_an_instruction_for_a_forgotten_version_goes_with_it(tmp_path):
    a, b = _pair(tmp_path, when="When pushing code")
    _edit(a, "Ask before pushing.")
    _edit(b, "Push straight away.")
    _sync(a, b)
    _bring_back(a, "Ask before pushing.", provenance="user")
    (push,) = [m for m in a.archived_memories() if m.text == "Push straight away."]
    assert a.delete_memory(push.id, explicit=True)
    _edit(b, "Push straight away.", when="When pushing to a disposable test branch only")
    _sync(a, b)
    for store in (a, b):
        assert _said(store) == ["Ask before pushing."]
        assert [m.when for m in store.memories()] == ["When pushing code"]


@pytest.mark.parametrize("first", [True, False])
def test_the_same_words_written_last_elsewhere_stand_over_a_correction_of_the_first(tmp_path, first):
    a, b, c = _pair(tmp_path, names="abc")
    _edit(a, "Deploys go to Blue.")
    c._facts.merge(a._facts.export())
    _edit(a, "Deploys go to Green.")
    _edit(b, "Deploys go to Blue.")
    if first:
        b._facts.merge(c._facts.export())
    a._facts.merge(b._facts.export())
    _sync(a, b, c)
    for store in (a, b, c):
        assert [m.text for m in store.memories()] == ["Deploys go to Blue."]
        assert [m.text for m in store.archived_memories()] == ["Deploys go to Green."]


@pytest.mark.parametrize("synced", [True, False])
def test_words_corrected_before_go_with_the_correction_whenever_the_workers_met(tmp_path, synced):
    a, b, c = (SkillStore(tmp_path / n) for n in "abc")
    a.save_memory("Call me Al.", key="profile.nickname", protected=True)
    b._facts.merge(a._facts.export())
    _edit(a, "Call me Alex.")
    c.save_memory("Call me Blake.", key="profile.nickname", protected=True)
    a._facts.merge(c._facts.export())
    b._facts.merge(c._facts.export())
    assert _said(b) == ["Call me Al.", "Call me Blake."]
    if synced:
        _sync(a, b, c)
        assert _said(b) == ["Call me Alex.", "Call me Blake."]
    (alex,) = a.archived_memories()
    assert a.delete_memory(alex.id, explicit=True)
    _sync(a, b, c)
    for store in (a, b, c):
        assert _said(store) == ["Call me Blake."]


def test_an_early_copy_archives_nothing_that_was_corrected_since(tmp_path):
    a, b = _pair(tmp_path)
    _edit(a, "Deploys go to Alpha.")
    early = a._facts.export()
    _edit(a, "Deploys go to Gamma.")
    _edit(b, "Deploys go to Beta.")
    _sync(a, b)
    b._facts.merge(early)
    assert _said(b) == ["Deploys go to Beta.", "Deploys go to Gamma."]
    assert b.delete_memory(b.archived_memories()[0].id, explicit=True)
    b._facts.merge(early)
    _sync(a, b)
    assert _said(a) == _said(b) == ["Deploys go to Beta."]


def test_an_edit_kept_in_the_archive_does_not_stand_again_by_an_early_copy(tmp_path):
    a, b, c = (SkillStore(tmp_path / n) for n in "abc")
    a.save_memory("Call me Al.", key="profile.nickname", protected=True)
    b._facts.merge(a._facts.export())
    _edit(a, "Call me Alex.")
    _edit(b, "Call me Bo.")
    b._facts.merge(a._facts.export())  # and a stays offline
    c.save_memory("Call me Casey.", key="profile.nickname", protected=True)
    b._facts.merge(c._facts.export())
    assert c.delete_memory(c.memories()[0].id, explicit=True)
    b._facts.merge(c._facts.export())
    (bo,) = [m for m in b.archived_memories() if m.text == "Call me Bo."]
    assert b.delete_memory(bo.id, explicit=True)
    _sync(a, b, c)
    for store in (a, b, c):
        assert store.memories() == [] and _said(store) == ["Call me Alex."]


def _whole_memory_archived(tmp_path, holder):
    """Alpha lost its slot to another memory, since forgotten, and a third
    one, an agent's, holds it now."""
    a, b, c = (SkillStore(tmp_path / n) for n in "abc")
    slot = {"key": "deploy.target", "scope": "project:site", "durable": True, "provenance": "session"}
    a.save_memory("Deploys go to Alpha.", **slot)
    b.save_memory("Deploys go to Beta.", **slot)
    a._facts.merge(b._facts.export())
    assert b.delete_memory(b.memories()[0].id, explicit=True)
    a._facts.merge(b._facts.export())
    c.save_memory(holder, **slot)
    a._facts.merge(c._facts.export())
    (held,) = a.memories()
    past = a._facts.snapshot(read_only=True)["archived"][0]
    assert (held.text, past["text"]) == (holder, "Deploys go to Alpha.") and not facts._PAST_ID.search(past["id"])
    return a, c, held, past


def test_background_learning_does_not_displace_a_value_by_repeating_a_whole_memory(tmp_path):
    a, _, held, past = _whole_memory_archived(tmp_path, "Deploys are done by hand.")
    with pytest.raises(ValueError):
        a.save_memory(past["text"], scope="project:site", automatic=True, durable=True, provenance="session")
    assert a.memories() == [held]


def test_bringing_back_a_whole_memory_its_slot_already_says_leaves_one(tmp_path):
    a, c, _, past = _whole_memory_archived(tmp_path, "Deploys go to Alpha.")
    a.save_memory(past["text"], memory_id=past["id"], expected_revision=past["revision"], protected=True,
                  when="When deploying")
    _sync(a, c)
    for store in (a, c):
        assert [(m.text, m.when) for m in store.memories()] == [(past["text"], "When deploying")]


def _slot_taken(tmp_path, text, **save):
    """Alpha is archived and another memory holds its slot."""
    a, b = _pair(tmp_path, scope="project:site", key="deploy.target")
    _edit(a, "Deploys of the site go to Alpha.", protected=False)
    _edit(b, "Deploys go to Beta.", scope="global")
    a._facts.merge(b._facts.export())
    assert b.delete_memory(b.memories()[0].id, explicit=True)
    b.save_memory(text, key="deploy.target", scope="project:site", **save)
    return a, b


def test_background_learning_does_not_displace_a_value_by_repeating_an_archived_one(tmp_path):
    a, b = _slot_taken(tmp_path, "The site is deployed by hand.", durable=True, provenance="session",
                       protected=True, restore=True)
    with facts.file_transaction(b._facts.lock):
        doc = b._facts._prepare()
        doc["entries"][0].update(protected=False, durable=True, expires_at=4e9)
        b._facts._write(doc)
    _sync(a, b)
    (held,), (past,) = a.memories(), a.archived_memories()
    assert not held.protected and past.text == "Deploys of the site go to Alpha."
    for named in ({}, {"memory_id": past.id, "expected_revision": past.revision}):
        with pytest.raises(ValueError):
            a.save_memory(past.text, scope="project:site", automatic=True, durable=True, provenance="session", **named)
    assert (a.memories(), a.archived_memories()) == ([held], [past])


def test_bringing_back_what_its_slot_already_says_leaves_one(tmp_path):
    a, b = _pair(tmp_path, scope="project:site", key="deploy.target")
    _edit(a, "Deploys of the site go to Alpha.")
    _edit(b, "Deploys go to Beta.", scope="global")
    a._facts.merge(b._facts.export())
    (past,) = a.archived_memories()
    assert b.delete_memory(b.memories()[0].id, explicit=True)
    b.save_memory(past.text, key="deploy.target", scope="project:site", protected=True, restore=True)
    a._facts.merge({**b._facts.export()})
    a.save_memory(past.text, memory_id=past.id, expected_revision=past.revision, protected=True, when="When deploying")
    _sync(a, b)
    for store in (a, b):
        assert [(m.text, m.when) for m in store.memories()] == [(past.text, "When deploying")]
    (fact,) = b.memories()
    b.save_memory("Deploys of the site go to Gamma.", key="deploy.target", scope="project:site",
                  expected_revision=fact.revision, protected=True)
    assert b.delete_memory(b.memories()[0].id, explicit=True)
    _sync(a, b)
    assert _said(a) == _said(b) == []


def test_forgetting_a_memory_reaches_past_a_version_forgotten_before(tmp_path):
    a, b, c = (SkillStore(tmp_path / n) for n in "abc")
    a.save_memory("Call me Ali.", key="profile.nickname", provenance="session", durable=True)
    b._facts.merge(a._facts.export())
    _edit(a, "Call me Alex.")
    _edit(b, "Call me Blake.")
    _sync(a, b)
    c.save_memory("Call me Casey.", key="profile.nickname", protected=True)
    _sync(a, b, c)
    assert [m.text for m in a.memories()] == ["Call me Casey."]
    (blake,) = [m for m in a.archived_memories() if m.text == "Call me Blake."]
    assert a.delete_memory(blake.id, explicit=True)
    assert a.delete_memory(a.memories()[0].id, explicit=True)
    _sync(a, b, c)
    for store in (a, b, c):
        assert _said(store) == []


@pytest.mark.parametrize("seed", range(40))
def test_no_way_of_saving_reaches_around_the_rules_of_the_archive(tmp_path, seed):
    """Owner and agent save by ID, by key, by the same words and over named
    memories, in two scopes of one slot, between partial syncs."""
    r = random.Random(seed)
    packets, said, known, doomed = [], [], [set(), set(), set()], set()
    stores = [s._facts for s in _pair(tmp_path, names="abc", key="deploy.target" if seed % 2 else None)]

    def look(store):
        doc = store.snapshot(read_only=True)
        return doc["entries"], facts.listed_archive(doc)

    def owners(store):
        return {e["text"] for some in look(store) for e in some if e.get("protected")}

    # Half the time everything is about one slot, in rounds: edits of what
    # stands, the owner confirming an agent's words and rival values; then a
    # few syncs; then one worker forgets, before the others have heard.
    dense = seed % 4 > 1
    for step in range(r.randint(15, 30)):
        i = r.randrange(3)
        store, x = stores[i], r.random()
        live, archive = look(store)
        rows = live + archive
        own = r.random() < .6
        before = owners(store)
        who = {"protected": True, "provenance": "user"} if own else {
            "durable": r.random() < .5 or None, "provenance": "session", "automatic": r.random() < .5}
        if dense:
            x = .6 if step % 8 == 7 else 1 if step % 8 > 3 or x > .7 else 0
        if dense and x < .5:
            e = r.choice(live) if live and r.random() < .9 else None
            text = e["text"] if e and own and not e.get("protected") and r.random() < .6 else f"Words {step}."
            how = {"memory_id": e["id"], "expected_revision": e["revision"]} if e else {}
            who.pop("automatic", None)
            try:
                fact = store.save(text, key="deploy.target", scope="global", **how, **who)
            except ValueError:
                assert look(store) == (live, archive)
            else:
                mine = next((o for some in look(store) for o in some if o["id"] == fact.id), None)
                said.append((text, global_id(mine) if mine else None))
                known[i].add(len(said) - 1)
                doomed.discard(text)
        elif x < .5 and rows:
            e = r.choice(archive if archive and r.random() < .6 else rows)
            scope, key = (e["scope"], e.get("key")) if r.random() < .6 else (
                r.choice([None, "global", "project:site"]), r.choice([None, "deploy.target"]))
            text = e["text"] if r.random() < .4 else f"Words {step}."
            how = r.choice([{"memory_id": e["id"], "expected_revision": e["revision"]}, {"expected_revision": 1}, {},
                            {"replaces": [e["id"]]} if own or who["durable"] else {}])
            try:
                fact = store.save(text, scope=scope, key=key, **how, **who)
            except ValueError:
                assert look(store) == (live, archive)
            else:
                said.append((text, global_id(next(o for o in look(store)[0] + look(store)[1] if o["id"] == fact.id))
                             if fact.id in {o["id"] for some in look(store) for o in some} else None))
                known[i].add(len(said) - 1)
                doomed.discard(text)
                if not own:
                    assert before <= owners(store)
                if who.get("automatic") and "memory_id" not in how:
                    now = {o["id"]: o["text"] for o in look(store)[0]}
                    assert all(now.get(o["id"]) == o["text"] for o in live if o["id"] not in how.get("replaces", ()))
        elif x < .7 and rows:
            e = r.choice(archive if dense and archive else live if live and r.random() < .6 else rows)
            gone = store.snapshot(read_only=True)["tombstones"]
            held = facts._families(rows + gone)
            store.forget(e["id"], explicit=True)
            left = [o for some in look(store) for o in some]
            # Every time these words were said, for this memory, is known here
            # (a memory forgotten before takes no more news).
            times = {n for n, (text, _) in enumerate(said) if text == e["text"]}
            taken = bool(times) and times <= known[i] and e["text"] not in {o["text"] for o in left} and all(
                said[n][1] and held(said[n][1]) == held(global_id(e)) for n in times) and not [
                t for t in gone if held(global_id(t)) == held(global_id(e)) and not facts._PAST_ID.search(t["id"])]
            if taken:
                doomed.add(e["text"])
            said.append((None, None))  # forgetting is news too
            known[i].add(len(said) - 1)
            # A copy from a worker that knew nothing more brings nothing back.
            probe = SkillStore(tmp_path / f"probe{step}")._facts
            probe.merge(store.export())
            stands = {o["text"] for o in look(probe)[0]}
            for packet, knew in packets:
                if knew <= known[i]:
                    probe.merge(packet)
                    now, rest = look(probe)
                    assert {o["text"] for o in now} <= stands
                    assert not taken or e["text"] not in {o["text"] for o in now + rest}
            if e in live:
                assert not [o for o in left if held(global_id(o)) == held(global_id(e))]
        else:
            j = r.choice([k for k in range(3) if k != i])
            store.merge(stores[j].export())
            known[i] |= known[j]
        for one in stores:
            assert not [e["id"] for e in look(one)[0] if facts._PAST_ID.search(e["id"])]
        packets.append((store.export(), set(known[i])))

    def agree():
        for _ in range(4):
            for one in stores:
                for other in stores:
                    if one is not other:
                        one.merge(other.export())
        views = [sorted((global_id(e), e["text"], e["revision"], bool(e.get("retired_at"))) for some in look(s) for e in some)
                 for s in stores]
        assert views[0] == views[1] == views[2]
        # An earlier copy, back from a worker that was offline, says nothing new.
        def found(store):
            return [sorted({e["text"] for e in some}) for some in look(store)]
        was = found(stores[0])
        for packet, _ in r.sample(packets, min(6, len(packets))):
            stores[0].merge(packet)
            assert found(stores[0]) == was

    def words():
        """What is found, by the memory it belongs to."""
        doc = stores[0].snapshot(read_only=True)
        named = facts._families(doc["entries"] + doc["archived"] + doc["tombstones"])
        return {(global_id(e), e["text"]) for some in look(stores[0]) for e in some}, named

    agree()
    assert not doomed & {e["text"] for some in look(stores[0]) for e in some}
    for _ in range(4):
        # Every worker knows the same now: forgetting takes that and no more,
        # everywhere, and any version left can be brought back.
        store = r.choice(stores)
        live, archive = look(store)
        if not live + archive:
            break
        e = r.choice(archive if archive and r.random() < .7 else live + archive)
        mine, text, was = global_id(e), e["text"], words()[0]
        if r.random() < .5:
            store.forget(e["id"], explicit=True)
            agree()
            now, named = words()
            family = {w for w in was if named(w[0]) == named(mine)}
            # The memory itself, which another one may have replaced, or one
            # of its versions.
            whole = e in live or (e["retired_reason"] != facts.NOT_STANDING
                                  and not [m for m in live if named(global_id(m)) == named(mine)])
            if whole:
                assert not {w for w in now if named(w[0]) == named(mine)}
                assert {t for _, t in was - family} == {t for _, t in now}
            else:
                standing = {m["text"] for m in live if named(global_id(m)) == named(mine)}
                assert {t for _, t in now} == {t for _, t in was if (_, t) not in family or t != text or t in standing}
        elif e not in live:
            store.save(text, memory_id=e["id"], expected_revision=e["revision"], protected=True, provenance="user")
            agree()
            assert text in {m["text"] for m in look(store)[0]}
            assert {t for _, t in was} == {t for _, t in words()[0]}


@pytest.mark.parametrize("seed", range(60))
def test_what_was_written_for_some_words_stays_with_them(tmp_path, seed):
    """Three workers reword one memory, say when it applies and sum it up, or
    clear that, bring versions back and forget some, syncing now and then.
    Each when-line and summary names the words it was written for: it may pass
    to words made from those, and never to others. The words that stand have
    the last one written for them, and the last when-line is still there for
    any others, unless they were forgotten. An agent's replaces none of the
    owner's."""
    rng = random.Random(seed)
    owned = seed % 4 != 1  # or else each worker's first save there makes the words the owner's, apart
    def first(k):  # some start without a when-line
        return {} if seed % 8 > 3 else {"when": f"When doing {k} first"}

    if seed % 4 == 3:  # one slot, filled by each of them apart
        stores = [SkillStore(tmp_path / n) for n in "abc"]
        for k, store in enumerate(stores):
            store.save_memory(f"Words {100 + k}.", key="doing.words", provenance="user", protected=True, **first(100 + k))
    else:
        stores = _pair(tmp_path, "Words 0.", names="abc", **first(0))
        if owned:
            _edit(stores[0], "Words 0.")
            _sync(*stores, times=1)
    parents = {f"Words {k}.": set() for k in (0, 100, 101, 102)}
    last, summed, seen_sum, gone, replaced = {}, {}, {}, set(), set()

    def number(line):
        return 0 if not line or line.endswith("first") else -1 if "agent" in line else int(line.split()[-1])

    def sum_up(text, n, shown):
        value = rng.choice([f"Do {text.split()[1][:-1]} at {n}"] * 2 + [""] * bool(shown))  # only what is there is cleared
        summed.setdefault(text, []).append((n, value))
        seen_sum[text] = n
        return value

    for n in range(1, rng.randint(5, 13)):
        store = rng.choice(stores)
        live, past = store.memories(), store.archived_memories()
        act = rng.choice(["reword", "when", "when", "sum", "back", "forget", "sync", "sync"])
        alone = live[0] if len(live) == 1 else None
        about = alone and alone.text.split()[1][:-1]
        if act == "reword" and alone:
            text = f"Words {n}."
            parents[text] = parents[alone.text] | {alone.text}
            _edit(store, text)
        elif act == "when" and alone and not alone.protected and rng.random() < .6:
            _edit(store, alone.text, protected=False, when=f"When doing {about} agent {n}")
        elif act == "when" and alone:
            last[alone.text] = (n, f"When doing {about} at {n}")
            replaced.add(alone.when)
            _edit(store, alone.text, when=last[alone.text][1])
        elif act == "sum" and alone and owned:
            _edit(store, alone.text, summary=sum_up(alone.text, n, alone.summary))
        elif act == "back" and past:
            text, change = rng.choice(past).text, {}
            if owned and rng.random() < .4:
                change["summary"] = sum_up(text, n, next(m for m in past if m.text == text).summary)
            _bring_back(store, text, provenance="user", **change)
            stands = next(m for m in store.memories() if m.text == text)
            if text in last and stands.when:  # what he saw there is what he chose
                last[text] = (number(stands.when), stands.when)
            if text in summed and not change:
                seen_sum[text] = min([k for k, v in summed[text] if v == (stands.summary or "")], default=0)
        elif act == "forget" and past and rng.random() < .5:
            words = rng.choice(past)
            gone |= {words.text} | parents[words.text]  # what it came from goes with it
            store.delete_memory(words.id, explicit=True)
        elif act == "sync":
            one, other = rng.sample(stores, 2)
            one._facts.merge(other._facts.export())
    _sync(*stores, times=4)
    seen = []
    for store in stores:
        doc = store._facts.snapshot(read_only=True)
        seen.append(sorted((e["text"], e.get("when") or "", e.get("summary") or "", bool(e.get("retired_at")),
                            e["id"].split(":")[-1]) for e in doc["entries"] + doc["archived"]))
        listed = store.memories() + store.archived_memories()
        at = {m.id: number(m.when) for m in listed}
        for m in listed:
            for line in filter(None, (m.when, m.summary)):
                assert f"Words {line.split()[-3 if line[-1].isdigit() else -2]}." in {m.text} | parents[m.text], (m.text, line)
        for text in {m.text for m in store.memories()} if owned else ():
            same = [m for m in store.memories() if m.text == text]  # brought back on two workers, they can stand twice
            wrote, line = last.get(text, (0, None))
            # Or he forgot them elsewhere, or replaced the line once reworded, or it went with a rewording.
            assert max(at[m.id] for m in same) >= wrote or text in gone or line in replaced or any(
                m.when == line and text in parents[m.text] for m in store.archived_memories()), (text, line)
            if text in summed:
                newer = {v for t in {text} | parents[text] for k, v in summed.get(t, ())
                         if k > seen_sum[text] or (t == text and k == seen_sum[text])} | ({""} if not seen_sum[text] else set())
                assert {m.summary or "" for m in same} & newer, (text, [m.summary for m in same], summed[text], seen_sum[text])
        for text in {m.text for m in listed} & set(last) - gone:
            assert max(at[m.id] for m in listed if text in {m.text} | parents[m.text]) >= last[text][0], (text, last[text])
    assert seen[0] == seen[1] == seen[2]

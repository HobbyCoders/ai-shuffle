"""Aggregate counts do not churn; real fact/safety changes still round-trip."""
import json
from pathlib import Path
import pytest
from app.core import memory_reminder as mr
from fluid.codemode.skills import SkillStore
from scripts.measure_memory_churn import controlled_sections
from tests.core.test_memory_reminder import _adapter, _turn, _memory_kinds, _Recording, _section, FACTS
from fluid.engine.native import NativeLoop
from fluid.store.base import MemoryStore


@pytest.mark.parametrize("line", [
    "(1 conflicted entry held back; Recall names it and asks for the user's answer.)",
    "- [an entry was withheld — suspected injection pattern(s): override.]",
    "- [m1 r2; conflict] User-kept fact has a newer replacement [m2].",
    "(2 saved facts omitted for space; Recall finds them by keyword.) EXTRA WARNING",
    "(2 saved facts omitted for space; Recall finds them by keyword.)\nUnknown status.",
    "(unknown aggregate warning)",
])
def test_safety_conflict_and_unknown_lines_are_not_suppressed(line):
    old = _section(*FACTS)
    held = mr.HeldMemory(frozenset(mr.section_items(old)), 0, "fixture")
    assert mr.plan_memory_note(old + "\n\n" + line, held).kind != "none"


@pytest.mark.asyncio
async def test_actual_store_native_prefix_and_pending_counts(tmp_path, monkeypatch):
    store = SkillStore(tmp_path / "facts")
    provider = _Recording()
    loop = NativeLoop(provider=provider, store=MemoryStore(), model="fake")
    memory = {"section": ""}
    adapter, loop = await _adapter(monkeypatch, memory, loop=loop)
    monkeypatch.setattr(adapter, "_memory_eligible_lines", lambda: [])
    prior = []
    try:
        for i, section in enumerate(controlled_sections(store)):
            memory["section"] = section  # produced by the real save/delete immediately before submit
            await _turn(adapter, f"Backend pytest review turn {i}")
            request = [message.to_dict() for message in provider.requests[-1].messages]
            assert request[:len(prior)] == prior
            prior = request
        kinds = await _memory_kinds(loop)
        assert kinds.count("full") == 1 and kinds.count("changes") == 2
        held = await adapter._memory_held()
        assert held.items == frozenset(mr.section_items(memory["section"]))
        assert "24 entries scoped" in "\n".join(held.items)
        # Count-only updates stay deferred after real deltas too.
        store.save_memory("Another unrelated project convention.", scope="project:foreign", protected=True)
        memory["section"] = store.render_memory_section("project:fixture")
        await _turn(adapter)
        assert (await _memory_kinds(loop))[-1] is None
    finally:
        await adapter.disconnect()


def test_one_more_rule_past_a_full_list_is_no_change(tmp_path, monkeypatch):
    from fluid.codemode import behavior

    monkeypatch.setattr(behavior, "RULES_PROMPT_CHARS", 200)
    store = SkillStore(tmp_path)

    def teach(text, **kw):
        store.save_memory(text, provenance="user", key=behavior.rule_key("all", text), **kw)

    teach("When shipping: " + "tag the build and say so. " * 5, protected=True)
    for n in range(2):
        teach(f"When step {n} fails: stop there and ask what to do about it.", durable=True)
    old = store.render_memory_section(None)
    held = mr.HeldMemory(frozenset(mr.section_items(old)), 0, "fixture")
    teach("When step 9 fails: stop there and ask what to do about it.", durable=True)
    new = store.render_memory_section(None)
    assert "(2 more not shown" in old and "(3 more not shown" in new
    assert mr.plan_memory_note(new, held).kind == "none"
    teach("When asked to stop: stop.", protected=True)
    assert mr.plan_memory_note(store.render_memory_section(None), held).kind != "none"


def test_omitted_off_task_same_project_fact_does_not_trigger_delta(tmp_path):
    store = SkillStore(tmp_path)
    fixture = Path(__file__).resolve().parents[2] / "fluid/tests/fixtures/memory_budget.json"
    for raw in json.loads(fixture.read_text()):
        row = dict(raw)
        row.pop("label", None)
        store.save_memory(**row)
    query = "memory backend delegated approval"
    old = store.render_memory_section("project:fixture", task_query=query)
    held = mr.HeldMemory(frozenset(mr.section_items(old)), 0, "fixture")
    entry = store.save_memory("Career biography and employment background. " * 10,
                              key="profile.career_new", scope="project:fixture", protected=True)
    new = store.render_memory_section("project:fixture", task_query=query)
    assert entry.id not in store.memory_snapshot_plan("project:fixture", task_query=query)["shown_ids"]
    assert mr.plan_memory_note(new, held).kind == "none"


@pytest.mark.parametrize("action", ["expire", "retire"])
def test_actual_store_removal_and_archive_count_still_deliver(tmp_path, monkeypatch, action):
    import fluid.codemode.facts as facts
    clock = [1_790_000_000.0]
    monkeypatch.setattr(facts.time, "time", lambda: clock[0])
    store = SkillStore(tmp_path)
    list(controlled_sections(store))
    entry = store.save_memory("Backend pytest temporary environment observation.", scope="project:fixture")
    old = store.render_memory_section("project:fixture")
    assert f"[{entry.id} " in old
    held = mr.HeldMemory(frozenset(mr.section_items(old)), 0, "fixture")
    if action == "expire":
        clock[0] = entry.expires_at + 1
    else:
        assert store.retire_memory(entry.id, reason="obsolete environment", expected_revision=entry.revision)
    new = store.render_memory_section("project:fixture")
    assert f"[{entry.id} " not in new
    plan = mr.plan_memory_note(new, held)
    assert plan.kind == "changes"
    _, body = mr.memory_blocks(plan.note)[0]
    assert mr._REMOVED_IDS + entry.id in body
    assert set(mr.apply_changes(sorted(held.items), body)) == set(mr.section_items(new))

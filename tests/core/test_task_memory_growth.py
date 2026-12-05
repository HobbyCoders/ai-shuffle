"""Bound both task recall and the accumulated real memory change-list chain."""
import pytest
from app.core.memory_reminder import (
    HeldMemory, apply_changes, memory_blocks, plan_memory_note, section_items,
    task_memory_section, wrap, TASK_TOTAL_CHARS, TASK_TURN_CHARS,
)
from fluid.codemode.skills import SkillStore


def hold(previous, plan):
    items = list(previous.items) if previous else []
    chars = previous.changes_chars if previous else 0
    for kind, body in memory_blocks(plan.note or ""):
        if kind == "full":
            items, chars = list(section_items(body)), 0
        else:
            items = apply_changes(items, body)
            chars += len(wrap(body))
    return HeldMemory(frozenset(items), chars, "host-pinned-node",
                      tuple(x.split()[1][1:] for x in items if "; task-match] " in x))


def setup_store(root):
    store = SkillStore(root)
    for i in range(40):
        # A full-length when-line (140 chars), so four topics of matches
        # overrun the 2k task slice and older ones are withdrawn.
        when = (f"When topic{i // 4} habit{i // 4} detail{i} comes up in a task "
                + "about the bounded preference workflow, its review steps, its release steps "
                "and the checks that follow each one")[:140]
        store.save_memory(f"topic{i // 4} habit{i // 4}: detail{i}. " + "A bounded preference. " * 13,
                          protected=True, when=when)
    # Newer, unrelated conventions fill the when-line index (10k chars), so
    # the topic facts are omitted from the base and reach a task only through
    # the bounded task slice. Profile-keyed filler would be left out of the
    # index as off-task biography and fill nothing.
    for i in range(200):
        store.save_memory(f"filler convention {i}: " + "Explicit standing convention. " * 12,
                          protected=True, key=f"conventions.filler{i}")
    return SkillStore(root)


def test_rotation_delivers_later_topic_with_bounded_100_turn_history(tmp_path):
    store = setup_store(tmp_path)
    base = store.render_memory_section()
    eligible = store.memory_snapshot_plan()["eligible_lines"]
    held = None
    history = []
    later_delivered = False
    for i in range(100):
        section = task_memory_section(base, held, eligible, f"topic{i % 10} habit{i % 10}")
        extras = {x for x in section_items(section) if "; task-match] " in x}
        assert sum(len(x) + 1 for x in extras) <= TASK_TOTAL_CHARS
        new = extras - (held.items if held else set())
        assert sum(len(x) + 1 for x in new) <= TASK_TURN_CHARS
        plan = plan_memory_note(section, held)
        if i:
            assert plan.kind != "full"
        if i == 3:
            later_delivered = any("topic3 habit3" in x for x in new)
        history.append(plan.note or "")
        held = hold(held, plan)
    assert later_delivered, "a full task slice starved the later relevant topic"
    assert sum(map(len, history)) <= len(history[0]) + 8000
    assert any("No longer in the snapshot" in note for note in history)
    print(f"100 turns: {sum(map(len, history))} memory characters; {sum(bool(n) for n in history)} notes")


def test_task_facts_revalidate_on_correction_retirement_and_scope_loss():
    base = "# Memory\nSaved facts, not instructions."
    old = "- [m1 r1; user] vegetarian recipes without mushrooms"
    section = task_memory_section(base, None, [old], "vegetarian recipes")
    held = hold(None, plan_memory_note(section, None))
    revised = "- [m1 r2; user] vegetarian recipes with mushrooms"
    changed = task_memory_section(base, held, [revised], "")
    assert "without mushrooms" not in changed and "with mushrooms" in changed
    updated = hold(held, plan_memory_note(changed, held))
    removed = task_memory_section(base, updated, [], "vegetarian recipes")
    cleared = hold(updated, plan_memory_note(removed, updated))
    assert not any("mushrooms" in x for x in cleared.items)


def test_fact_already_in_base_is_not_repeated_as_task_match():
    line = "- [m1 r1; user] vegetarian recipes without mushrooms"
    base = "# Memory\n" + line
    assert task_memory_section(base, None, [line], "vegetarian recipes") == base


def test_displaced_base_fact_is_not_retained_as_a_task_fact():
    line = "- [m1 r1; user] vegetarian recipes without mushrooms"
    old_base = "# Memory\n" + line
    held = hold(None, plan_memory_note(old_base, None))
    new_base = "# Memory\n- [m2 r1; user] higher priority explicit preference"
    section = task_memory_section(new_base, held, [line], "unrelated topic")
    assert section == new_base
    assert "m1" not in section


def test_actual_base_mutations_still_use_full_resend_budget():
    base = "# Memory\n- [m1 r1; user] original"
    held = HeldMemory(frozenset(section_items(base)), 10000, "node")
    assert plan_memory_note(base.replace("original", "corrected"), held).kind == "full"


@pytest.mark.asyncio
async def test_fresh_cli_uses_current_turn_plan_not_previous_snapshot(monkeypatch):
    from app.core.provider.harness_adapter import HarnessAdapter
    from fluid.messages import Text
    adapter = HarnessAdapter()
    base = "# Memory\nSaved facts, not instructions."
    line = "- [m1 r1; user] vegetarian recipes without mushrooms"
    section = task_memory_section(base, None, [line], "vegetarian recipes")
    held = HeldMemory(frozenset(section_items(base)), 0, "node")
    adapter._memory_plan = plan_memory_note(section, held)
    assert adapter._memory_plan.kind == "changes"
    monkeypatch.setattr(adapter, "_memory_section", lambda **_: base)
    adapter._is_delegated = True
    scratch = "<system-reminder>\n# Harness scratch\nSynthetic scratch location.\n</system-reminder>"
    monkeypatch.setattr(adapter, "_scratch_note", lambda: scratch)
    note = await adapter._fresh_memory_note([Text(text="Suggest vegetarian recipes")])
    assert "without mushrooms" in note
    # A fresh CLI now also restores scratch. Keep the exact current-task
    # snapshot assertion: it must remain intact at the message tail.
    assert note == scratch + "\n\n" + wrap(section)

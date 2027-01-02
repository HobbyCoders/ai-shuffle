"""A lesson the owner taught stays, and the chats it applies to are shown it."""
import time

from fluid.codemode import behavior, continual, facts, reflection, skills
from fluid.codemode.continual import Synthesizer
from fluid.codemode.skills import SkillStore
from fluid.engine.delegated import COMPACT_CONTEXT_MAX_CHARS

HERE = "project:here"


def teach(store, text, **kw):
    return store.save_memory(text, provenance="user", durable=True, key=behavior.rule_key("all", text),
                             when="When working with the owner (learned behaviour rule)", scope=HERE, **kw)


def lesson(n):
    return (f"When step {n} of a release is due: read its checklist to the end, do each line in order, "
            "and say plainly which ones you could not do and why before you go on.")


def section(store, task=""):
    return store.render_memory_section(HERE, task_query=task)


def test_the_first_lesson_of_fifty_is_still_kept_and_shown(tmp_path):
    store = SkillStore(tmp_path)
    first = teach(store, "When given a task: do the work yourself, no subagents.")
    for n in range(50):
        teach(store, lesson(n))
    assert first.id in {m.id for m in store.memories()}
    assert first.text in section(store) and "not shown for space" not in section(store)


def test_a_full_list_keeps_what_fits_the_request_and_says_what_it_left_out(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    kept = teach(store, "When shipping: tag the build.", protected=True)
    design = teach(store, "When designing a screen: load the frontend design skill first.")
    for n in range(12):
        teach(store, lesson(n))
        time.sleep(0.002)
    monkeypatch.setattr(behavior, "RULES_PROMPT_CHARS", 700)
    plain, asked = section(store), section(store, "Redesign the settings screen")
    assert kept.text in plain and kept.text in asked
    assert lesson(11) in plain and design.text not in plain
    assert design.text in asked
    shown = plain.count("\n- When ")
    assert f"({14 - shown} more not shown for space; Recall finds them by keyword.)" in plain


def test_the_learner_sees_the_rules_nearest_to_what_was_said(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    design = teach(store, "When designing a screen: load the frontend design skill first.")
    for n in range(8):
        teach(store, lesson(n))
    monkeypatch.setattr(behavior, "RULES_PROMPT_CHARS", 500)
    synth = Synthesizer(None, "model", store, project=HERE)
    synth._rule_lines()
    assert design.id not in synth._rule_revisions
    assert design.text in "\n".join(synth._rule_lines("you forgot the design skill again"))
    assert design.id in synth._rule_revisions


def rules_of(store):
    return {m.text for m in store.memories() if behavior.is_rule_key(m.key)}


def sync(a, b):
    b._facts.merge(a._facts.export())
    a._facts.merge(b._facts.export())


def test_a_worker_with_the_old_limit_takes_no_lesson_from_the_others(tmp_path):
    new, old = SkillStore(tmp_path / "new"), SkillStore(tmp_path / "old")
    for n in range(30):
        teach(new, lesson(n))
    sync(new, old)
    # What the old build did when it learned one more: archive the oldest, as an edit every worker takes.
    stale = next(m for m in old.memories() if m.text == lesson(0))
    assert old.retire_memory(stale.id, reason=facts.OLD_RULE_ROOM, automatic=True)
    for _ in range(2):
        sync(new, old)
        assert lesson(0) in rules_of(new) and len(rules_of(new)) == 30


def test_a_lesson_archived_for_the_old_limit_comes_back_and_a_withdrawn_one_does_not(tmp_path):
    store = SkillStore(tmp_path)
    for n, why in enumerate((facts.OLD_RULE_ROOM, "no longer true", "past the limit of learned rules")):
        assert store.retire_memory(teach(store, lesson(n)).id, reason=why, automatic=True)
    assert rules_of(store) == {lesson(0)}
    teach(store, lesson(3))  # a write keeps it
    assert rules_of(SkillStore(tmp_path)) == {lesson(0), lesson(3)}


def test_a_lesson_does_not_expire_for_being_read_in_every_chat(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    teach(store, lesson(0))
    store.save_memory("The web service listens on port 8080.", provenance="session", durable=True)
    real = time.time
    monkeypatch.setattr(facts.time, "time", lambda: real() + 3 * facts.AGENT_TTL)
    assert {m.text for m in store.memories()} == {lesson(0)}
    teach(store, lesson(1))
    assert rules_of(store) == {lesson(0), lesson(1)}


def owner(text):
    return {"kind": "user", "by": "owner", "text": text, "ts": time.time()}


def synth_at(store, limit):
    synth = Synthesizer(None, "model", store, project=HERE)
    synth._prompt_limit = limit
    return synth


def test_a_long_rule_list_leaves_a_small_request_its_conversation(tmp_path):
    store = SkillStore(tmp_path)
    for n in range(60):
        teach(store, lesson(n))
    for n in range(40):
        store.save_memory(f"Fact {n}: " + "detail " * 30, provenance="session", durable=True, scope=HERE)
    said = [owner(f"Correction number {n}. " + "word " * 290) for n in range(13)]
    small = reflection.build_input(synth_at(store, 32_000), said, ["correction"], 32_000)
    large = reflection.build_input(synth_at(store, 96_000), said, ["correction"], 96_000)
    assert "Correction number 0." in small and len(small) <= 32_000
    assert large.count("] applies_to=") > 2 * small.count("] applies_to=")


def test_one_pass_fits_every_projects_rules(tmp_path):
    """A slice is sized once and then read project by project."""
    store = SkillStore(tmp_path)
    for n in range(60):
        teach(store, lesson(n))
    for limit in (32_000, 96_000):
        empty = Synthesizer(None, "model", store, project="project:empty")
        empty._prompt_limit = limit
        here = synth_at(store, limit)
        listed = len("\n".join(here._rule_lines()))
        assert empty._journal_budget() + continual.MEMORY_PROMPT_CHARS + listed <= limit


def test_the_correction_at_the_end_ranks_the_rules(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    design = teach(store, "When designing a screen: load the frontend design skill first.")
    for n in range(40):
        teach(store, lesson(n))
    said = [owner(" ".join(f"subject{i}x{n}" for i in range(40))) for n in range(5)]
    said.append(owner("No, you forgot the design skill again."))
    assert design.text in reflection.build_input(synth_at(store, 32_000), said, ["correction"], 32_000)


def test_a_group_too_long_for_one_merge_call_is_listed_in_parts(tmp_path):
    store = SkillStore(tmp_path)
    for n in range(150):
        teach(store, lesson(n))
    members = [m for m in store.memories()]
    left, seen = {("all", HERE): members}, []
    while left:
        text, shown, left = continual._rule_merge_listing(left)
        assert len(text) <= continual.RULE_MERGE_PROMPT_CHARS
        for group in shown.values():
            assert all(f"[{m.id}] {m.text}" in text for m in group)
            seen += [m.id for m in group]
    assert len(seen) == len(set(seen)) >= 149


def test_a_compaction_has_room_to_put_all_of_it_back():
    """Memory at every limit, and 4,000 characters for what goes back after it."""
    memory = (facts.MAX_PROMPT_CHARS + facts.ALWAYS_CHARS + skills.ACT_SUMMARY_CHARS + behavior.RULES_PROMPT_CHARS)
    assert memory + 4_000 <= COMPACT_CONTEXT_MAX_CHARS

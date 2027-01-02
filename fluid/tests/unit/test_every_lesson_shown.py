"""A lesson the owner taught stays, and the chats it applies to are shown it."""
import time

from fluid.codemode import behavior, continual, facts, reflection
from fluid.codemode.continual import Synthesizer
from fluid.codemode.skills import SkillStore
from fluid.engine.compact_restore import RestorationQueue, RestorationSection
from fluid.engine.delegated import COMPACT_CONTEXT_MAX_CHARS, HOOK_CONTEXT_INLINE_CHARS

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
        newest = teach(store, lesson(n))
        assert continual.make_room_for_rules(store, HERE, {newest.id}) == []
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


def test_a_lesson_does_not_expire_for_being_read_in_every_chat(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    teach(store, lesson(0))
    store.save_memory("The web service listens on port 8080.", provenance="session", durable=True)
    real = time.time
    monkeypatch.setattr(facts.time, "time", lambda: real() + 3 * facts.AGENT_TTL)
    assert {m.text for m in store.memories()} == {lesson(0)}
    teach(store, lesson(1))
    assert rules_of(store) == {lesson(0), lesson(1)}


def test_a_lesson_replaced_long_after_it_was_taught_can_still_be_brought_back(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    old, other = teach(store, lesson(0)), teach(store, lesson(1))
    real = time.time
    late = [facts.AGENT_TTL + 2 * facts.ARCHIVE_RETENTION]
    monkeypatch.setattr(facts.time, "time", lambda: real() + late[0])
    for memory in (old, other):
        store.retire_memory(memory.id, reason="made room for a newer learned rule", automatic=True)
    teach(store, lesson(2))
    assert [archived for _, archived in store.memories_by_id([old.id, other.id])] == [True, True]
    assert teach(store, lesson(0)).id == old.id and rules_of(store) == {lesson(0), lesson(2)}
    section(store)
    late[0] += facts.ARCHIVE_RETENTION + 60
    teach(store, lesson(3))
    assert rules_of(store) == {lesson(0), lesson(2), lesson(3)}
    assert store.memories_by_id([other.id]) == []


def test_an_old_lesson_returns_when_the_one_that_replaced_it_is_taken_back(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    old = teach(store, lesson(0))
    real = time.time
    monkeypatch.setattr(facts.time, "time", lambda: real() + 2 * facts.AGENT_TTL)
    new = store.save_memory(lesson(1), provenance="user", durable=True, key=behavior.rule_key("all", lesson(1)),
                            scope=HERE, replaces=[old.id])
    assert rules_of(store) == {lesson(1)}
    store.retire_memory(new.id, reason="no longer true", automatic=True)
    assert rules_of(store) == {lesson(0)}


def test_only_a_lesson_in_use_is_permanent():
    """The Memory page shows an archived one's date; a prompt is drawn again when it goes."""
    entry = {"key": behavior.rule_key("all", lesson(0)), "text": lesson(0), "expires_at": 1.0}
    assert facts.lasting(entry) and not facts.expired(entry, 2.0)
    for ended in ({"retired_at": 1.0}, {"superseded_by": "other:m1"}, {"text": "When on branch feat/login: squash."}):
        assert not facts.lasting({**entry, **ended}) and facts.expired({**entry, **ended}, 2.0)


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


def test_an_expired_date_neither_ends_a_lesson_nor_wears_out_the_copy_kept_of_the_list(tmp_path, monkeypatch):
    """A copy a worker on an older build sends late carries the old date."""
    store, other = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    teach(store, lesson(0))
    gone = teach(store, lesson(1))
    store.retire_memory(gone.id, reason="no longer true", automatic=True)
    packet = store._facts.export()
    real = time.time
    monkeypatch.setattr(facts.time, "time", lambda: real() + 2 * facts.AGENT_TTL)
    other._facts.merge(packet)
    assert rules_of(other) == {lesson(0)}
    assert other._facts.export() == other._facts.export()  # nothing to publish again
    drawn = []
    monkeypatch.setattr(SkillStore, "_render_memory", lambda self, *a, _real=SkillStore._render_memory: (
        drawn.append(1), _real(self, *a))[1])
    assert lesson(0) in section(other) and section(other) and len(drawn) == 1


def test_a_compaction_puts_back_memory_at_every_limit(tmp_path):
    store = SkillStore(tmp_path)
    for n in range(facts.ALWAYS_CHARS // 75):
        store.save_memory(f"Always rule {n:02d}: " + "x" * 60, provenance="user", protected=True, always=True, scope=HERE)
    for n in range(facts.MAX_AGENT_LIVE):
        store.save_memory(f"Fact {n} about the build", when=f"When running `make target{n}` " + "y" * 90,
                          provenance="session", durable=True, scope=HERE)
    for n in range(90):
        teach(store, lesson(n))
    memory = section(store)
    assert "more not shown for space" in memory and "omitted for space" in memory
    queue = RestorationQueue("cmp", COMPACT_CONTEXT_MAX_CHARS)
    queue.add([RestorationSection(name="instructions", text="i" * 8_000, cuttable=True),
               RestorationSection(name="memory", text=memory, priority=3, cuttable=True)])
    sent = ""
    while queue.waiting:
        sent += queue.take(HOOK_CONTEXT_INLINE_CHARS)
        queue.acknowledge()
    assert "more not shown for space" in sent and len(memory) > 24_000

"""A lesson the owner taught stays, and the chats it applies to are shown it."""
import time

import pytest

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


def pass_time(monkeypatch, seconds):
    now = time.time
    monkeypatch.setattr(facts.time, "time", lambda: now() + seconds)


YEARS = facts.AGENT_TTL + 2 * facts.ARCHIVE_RETENTION


def test_a_withdrawn_lesson_stays_withdrawn_when_an_old_copy_arrives_years_later(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    gone = teach(store, lesson(0))
    fact = store.save_memory("The web service listens on port 8080.", provenance="session", durable=True)
    before = store._facts.export()
    store.retire_memory(gone.id, reason="no longer true", automatic=True)
    store.retire_memory(fact.id, reason="no longer true", automatic=True)
    pass_time(monkeypatch, YEARS)
    teach(store, lesson(1))
    store._facts.merge(before)
    assert rules_of(store) == {lesson(1)}
    assert [archived for _, archived in store.memories_by_id([gone.id])] == [True]
    assert store.memories_by_id([fact.id]) == []  # a fact still goes a year after it expired
    assert teach(store, lesson(0)).id == gone.id and rules_of(store) == {lesson(0), lesson(1)}


def test_workers_that_each_withdrew_a_lesson_keep_agreeing(tmp_path, monkeypatch):
    one, two = SkillStore(tmp_path / "1"), SkillStore(tmp_path / "2")
    here = teach(one, lesson(0))
    two._facts.merge(one._facts.export())
    there = next(m for m in two.memories())
    one.retire_memory(here.id, reason="no longer true", automatic=True)
    pass_time(monkeypatch, 60 * 86400)
    two.retire_memory(there.id, reason="no longer true", automatic=True)
    first, second = one._facts.export(), two._facts.export()
    for _ in range(3):
        one._facts.merge(second)
        two._facts.merge(first)
        first, second = one._facts.export(), two._facts.export()
    for later in (facts.AGENT_TTL + facts.ARCHIVE_RETENTION - 30 * 86400, YEARS):
        pass_time(monkeypatch, later)
        assert not rules_of(one) and not rules_of(two)
        assert one.memories_by_id([here.id]) and two.memories_by_id([there.id])


def fold(store):
    synth = Synthesizer(None, "model", store, project=HERE)
    for members in synth._rule_groups().values():
        for keeper, copies in continual._copy_sets(members):
            synth._merge_into(keeper, copies, [], {})


@pytest.mark.parametrize("since", ["nothing", "placed", "widened", "reworded"])
def test_deleting_a_lesson_two_workers_learned_deletes_both_copies(tmp_path, since):
    one, two = SkillStore(tmp_path / "1"), SkillStore(tmp_path / "2")
    for store in (one, two):
        store.save_memory(lesson(0), provenance="user", durable=True, key=behavior.rule_key("all", lesson(0)),
                          scope=HERE if since == "widened" else "global")
    before = two._facts.export()
    one._facts.merge(before)
    fold(one)
    [stays] = one.memories()
    assert len(one.archived_memories()) == 1
    # What can happen to the one that stayed before the owner deletes it.
    if since == "placed":
        assert one.place_memory(stays.id, HERE, expected_revision=stays.revision)
    elif since != "nothing":
        one.save_memory(lesson(0) if since == "widened" else lesson(1), memory_id=stays.id, scope="global",
                        provenance="user", durable=True, key=stays.key, expected_revision=stays.revision)
    [stays] = one.memories()
    assert one.delete_memory(stays.id, explicit=True, purge_evidence=False)
    one._facts.merge(before)
    assert not one.memories() and not one.archived_memories()
    two._facts.merge(one._facts.export())
    assert not two.memories() and not two.archived_memories()


def test_a_copy_folded_on_one_worker_is_deleted_with_the_lesson_on_another(tmp_path):
    one, two = SkillStore(tmp_path / "1"), SkillStore(tmp_path / "2")
    teach(one, lesson(0))
    teach(two, lesson(0))
    one._facts.merge(two._facts.export())
    fold(one)
    two._facts.merge(one._facts.export())
    [stays] = two.memories()
    assert two.delete_memory(stays.id, explicit=True, purge_evidence=False)
    one._facts.merge(two._facts.export())
    for store in (one, two):
        assert not store.memories() and not store.archived_memories()


def told(store, words, family="all", scope=HERE, **kw):
    return store.save_memory(words, provenance="user", durable=True, key=behavior.rule_key(family, words), scope=scope, **kw)


REPLACES = "When deploying the dashboard: pnpm replaces npm."


@pytest.mark.parametrize("first, second", [(("claude", HERE), ("gpt", HERE)), (("all", HERE), ("all", "global")),
                                           (("all", "placed"), ("all", "global"))])
def test_the_same_words_for_other_models_or_another_place_are_a_lesson_of_their_own(tmp_path, first, second):
    store, other = SkillStore(tmp_path / "1"), SkillStore(tmp_path / "2")
    stays = told(store, REPLACES, first[0], "global" if first[1] == "placed" else first[1])
    if first[1] == "placed":
        assert store.place_memory(stays.id, HERE, expected_revision=stays.revision)
    time.sleep(0.002)
    told(other, REPLACES, *second)
    store._facts.merge(other._facts.export())
    store.curate(force=True)
    fold(store)
    [goes] = [m for m in store.memories() if m.id != stays.id]
    store.delete_memory(goes.id, explicit=True, purge_evidence=False)
    assert [m.id for m in store.memories()] == [stays.id]


def test_a_weekly_check_before_the_fold_does_not_take_a_copy_for_a_replacement(tmp_path):
    one, two = SkillStore(tmp_path / "1"), SkillStore(tmp_path / "2")
    told(one, REPLACES)
    time.sleep(0.002)
    told(two, REPLACES)
    one._facts.merge(two._facts.export())
    one.curate(force=True)
    fold(one)
    [stays] = one.memories()
    one.delete_memory(stays.id, explicit=True, purge_evidence=False)
    assert not one.memories() and not one.archived_memories()


NPM = "When deploying the dashboard: install with npm."


def folded_pair(tmp_path):
    store, other = SkillStore(tmp_path / "1"), SkillStore(tmp_path / "2")
    told(store, NPM)
    told(other, NPM)
    store._facts.merge(other._facts.export())
    fold(store)
    [stays], [copy] = store.memories(), store.archived_memories()
    return store, stays, copy


def reword(store, memory, words, **kw):
    revision = next(m.revision for m, _ in store.memories_by_id([memory.id]))
    store.save_memory(words, memory_id=memory.id, key=behavior.rule_key("all", words), scope=HERE, provenance="user",
                      expected_revision=revision, **kw)


def test_a_copy_the_owner_restored_and_reworded_is_no_copy_any_more(tmp_path):
    store, stays, copy = folded_pair(tmp_path)
    reword(store, copy, lesson(1), protected=True)
    reword(store, stays, lesson(2), protected=True, replaces=[copy.id])
    assert rules_of(store) == {lesson(2)}
    store.delete_memory(stays.id, explicit=True, purge_evidence=False)
    assert rules_of(store) == {lesson(1)}


@pytest.mark.parametrize("linked_by", ["its words", "the learner"])
def test_a_copy_that_stood_in_for_its_lesson_is_no_copy_any_more(tmp_path, linked_by):
    store, stays, copy = folded_pair(tmp_path)
    store.retire_memory(stays.id, reason="no longer true", automatic=True)
    assert [m.id for m in store.memories()] == [copy.id]
    time.sleep(0.002)
    words = REPLACES if linked_by == "its words" else lesson(1)
    reword(store, stays, words, durable=True)
    if linked_by == "the learner":  # it judged two wordings to be one lesson
        pair = {m.id: m for m in store.memories()}
        Synthesizer(None, "model", store, project=HERE)._merge_into(pair[stays.id], [pair[copy.id]], [], {})
    store.curate(force=True)
    assert rules_of(store) == {words}
    store.delete_memory(stays.id, explicit=True, purge_evidence=False)
    assert rules_of(store) == {NPM}


def test_a_lesson_given_the_words_of_one_merged_into_it_takes_that_one_along(tmp_path):
    store = SkillStore(tmp_path)
    stays, merged = told(store, lesson(0)), told(store, lesson(1))
    Synthesizer(None, "model", store, project=HERE)._merge_into(stays, [merged], [], {})
    reword(store, stays, lesson(1), durable=True)
    store.delete_memory(stays.id, explicit=True, purge_evidence=False)
    assert not store.memories() and not store.archived_memories()


def test_deleted_words_do_not_return_when_a_lesson_between_is_deleted_too(tmp_path):
    store = SkillStore(tmp_path)
    first, between, last = (told(store, lesson(n)) for n in range(3))
    synth = Synthesizer(None, "model", store, project=HERE)
    for keeper, merged in ((between, first), (last, between)):
        pair = {m.id: m for m in store.memories()}
        synth._merge_into(pair[keeper.id], [pair[merged.id]], [], {})
    reword(store, last, lesson(0), durable=True)
    store.delete_memory(last.id, explicit=True, purge_evidence=False)
    assert rules_of(store) == {lesson(1)}  # in other words, so it comes back
    store.delete_memory(between.id, explicit=True, purge_evidence=False)
    assert not store.memories() and not store.archived_memories()


def test_deleted_words_do_not_return_with_a_lesson_they_were_merged_into(tmp_path):
    store = SkillStore(tmp_path)
    merged, into = told(store, lesson(0)), told(store, lesson(1))
    Synthesizer(None, "model", store, project=HERE)._merge_into(into, [merged], [], {})
    again = told(store, lesson(2))
    reword(store, again, lesson(0), durable=True)
    store.delete_memory(again.id, explicit=True, purge_evidence=False)
    store.delete_memory(into.id, explicit=True, purge_evidence=False)
    assert not store.memories() and not store.archived_memories()


@pytest.mark.parametrize("family, scope, placed", [("gpt", HERE, False), ("all", "global", False), ("all", "global", True)])
def test_deleting_words_for_other_models_or_another_place_keeps_the_archived_ones(tmp_path, family, scope, placed):
    store, other = SkillStore(tmp_path / "1"), SkillStore(tmp_path / "2")
    merged, into = (told(store, lesson(n), scope="global" if placed else HERE) for n in range(2))
    Synthesizer(None, "model", store, project=HERE)._merge_into(into, [merged], [], {})
    if placed:  # the sort finds the one that stayed is about one project
        [into] = store.memories()
        assert store.place_memory(into.id, HERE, expected_revision=into.revision)
        doc = store._facts.snapshot()
        assert [e.get("about") for e in doc["entries"]] == [HERE]
    told(other, lesson(0), family, scope)
    store._facts.merge(other._facts.export())
    [elsewhere] = [m for m in store.memories() if m.id != into.id]
    store.delete_memory(elsewhere.id, explicit=True, purge_evidence=False)
    store.delete_memory(into.id, explicit=True, purge_evidence=False)
    # Told everywhere, and deleted everywhere: only then is it the same lesson.
    assert [m.id for m in store.memories()] == ([] if placed else [merged.id])


def test_deleted_words_do_not_return_from_a_lesson_the_owner_wrote_and_replaced(tmp_path):
    """One the owner wrote is not archived when it is replaced, only hidden."""
    store = SkillStore(tmp_path)
    wrote, after = (store.save_memory(words, provenance="user", protected=True, key=behavior.rule_key("all", words), scope=HERE)
                    for words in (NPM, REPLACES))
    shown = {m.id for m in store.memories() if not facts.is_superseded(m)}
    assert shown == {after.id} and wrote.id in {m.id for m in store.memories()}
    store.save_memory(NPM, memory_id=after.id, key=after.key, scope=HERE, provenance="user", protected=True,
                      expected_revision=after.revision)
    store.delete_memory(after.id, explicit=True, purge_evidence=False)
    assert not store.memories() and not store.archived_memories()


def test_a_deleted_lesson_stays_deleted_when_an_old_copy_arrives_years_later(tmp_path, monkeypatch):
    one, two = SkillStore(tmp_path / "1"), SkillStore(tmp_path / "2")
    gone = teach(one, lesson(0))
    fact = one.save_memory("The web service listens on port 8080.", provenance="session", durable=True)
    before = one._facts.export()
    two._facts.merge(before)
    for memory in (gone, fact):
        one.delete_memory(memory.id, explicit=True, purge_evidence=False)
    two._facts.merge(one._facts.export())
    pass_time(monkeypatch, YEARS)
    for store in (one, two):
        teach(store, lesson(1))
        store._facts.merge(before)
        assert rules_of(store) == {lesson(1)} and not store.archived_memories()
        assert len(store._facts.snapshot()["tombstones"]) == 1  # the ordinary fact's record is gone


def test_the_lesson_a_sync_has_no_room_for_is_archived_not_lost(tmp_path, monkeypatch):
    monkeypatch.setattr(behavior, "MAX_LEARNED_RULES", 3)
    one, two = SkillStore(tmp_path / "1"), SkillStore(tmp_path / "2")
    oldest = teach(one, lesson(0))
    teach(one, lesson(1))
    two._facts.merge(one._facts.export())
    pass_time(monkeypatch, YEARS)
    teach(one, lesson(2))
    teach(two, lesson(3))
    one._facts.merge(two._facts.export())
    assert rules_of(one) == {lesson(1), lesson(2), lesson(3)}
    teach(one, lesson(3))
    assert [archived for _, archived in one.memories_by_id([oldest.id])] == [True]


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


def test_two_workers_versions_of_one_lesson_settle_to_one_even_years_later(tmp_path, monkeypatch):
    one, two = SkillStore(tmp_path / "1"), SkillStore(tmp_path / "2")
    key = behavior.rule_key("all", lesson(0))
    for store, words in ((one, lesson(1)), (two, lesson(2))):
        store.save_memory(words, provenance="user", durable=True, key=key, scope=HERE)
    pass_time(monkeypatch, YEARS)
    first, second = one._facts.export(), two._facts.export()
    one._facts.merge(second)
    two._facts.merge(first)
    assert len(rules_of(one)) == 1 and rules_of(one) == rules_of(two)


def test_a_lesson_about_a_branch_ends_with_it(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    gone = teach(store, "When on branch feat/login: squash the commits.")
    teach(store, lesson(0))
    pass_time(monkeypatch, YEARS)
    teach(store, lesson(1))
    assert rules_of(store) == {lesson(0), lesson(1)} and store.memories_by_id([gone.id]) == []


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
            assert len(group) >= 2  # one alone has nothing to be compared with
            assert all(f"[{m.id}] {m.text}" in text for m in group)
            seen += [m.id for m in group]
    assert sorted(seen) == sorted(m.id for m in members)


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

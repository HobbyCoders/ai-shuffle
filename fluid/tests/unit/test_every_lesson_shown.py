"""A lesson the owner taught stays, and the chats it applies to are shown it."""
import time

from fluid.codemode import behavior
from fluid.codemode.continual import Synthesizer
from fluid.codemode.skills import SkillStore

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

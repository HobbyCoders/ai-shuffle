"""A request the owner repeats in another chat is a habit the learner is told of."""
import json
import time

import pytest
from fluid.codemode import SkillStore, echoes

from tests.unit.test_reflection import Scripted, chat, learner, reflections

pytestmark = pytest.mark.memory_reflection
SAID = "Do the work yourself no subagents"
RULE = ('<rule applies_to="all" quote="do thje work yourself, no subagents">'
        "When given a task: do the work yourself, no subagents.</rule>")


def asks(text):
    return [("user", text), ("assistant", "On it.")]


async def close(store, provider, session, text):
    chat(store, session, asks(text))
    await learner(store, provider, session).drain()


async def test_a_habit_said_plainly_twice_is_learned(tmp_path):
    store, provider = SkillStore(tmp_path), Scripted(RULE)
    await close(store, provider, "ses_1", f"Why does the box cover the page? {SAID}.")
    assert provider.prompts == []  # one chat alone is one task's choice
    await close(store, provider, "ses_2", "Fix the red build. do thje work yourself, no subagents")
    (prompt,) = provider.prompts
    assert "said before" in prompt.splitlines()[0]
    assert "also in 1 earlier chat:" in prompt and "subag" in prompt
    assert [m.text for m in store.memories()] == ["When given a task: do the work yourself, no subagents."]


OTHER = ("Explain what the parser returns for empty input", "The export button sits too low on the phone",
         "Check why the upload stops at half", "Add a search field to the billing table",
         "What does the nightly publish", "Move the account menu to the left corner",
         "Speed up opening a long chat", "Write a migration for the invoice column",
         "Which worker ran the last backup", "Make the sidebar colours follow the theme")


async def test_a_habit_repeated_inside_two_different_tasks_is_noticed(tmp_path):
    store, provider = SkillStore(tmp_path), Scripted(RULE)
    await close(store, provider, "ses_1", "Tidy the changelog. Do it yourself and skip subagents.")
    for n, text in enumerate(OTHER):
        await close(store, provider, f"ses_other{n}", text)
    assert provider.prompts == []
    await close(store, provider, "ses_2", "Rename the logo file. Do it yourself, no subagents please.")
    (prompt,) = provider.prompts
    assert "also in 1 earlier chat: subagent, yourself" in prompt


async def test_no_message_leaves_its_chat_or_is_kept(tmp_path):
    """Another chat may run on another provider: it is told words, not text."""
    store, provider = SkillStore(tmp_path), Scripted()
    await close(store, provider, "ses_1", f"The patient is called Rosalind. {SAID}, token sk-proj-{'a1B2' * 12}")
    await close(store, provider, "ses_2", f"Fix the build. {SAID}")
    (prompt,) = provider.prompts
    assert "patient" not in prompt.casefold() and "rosalind" not in prompt.casefold()
    kept = (store.root / echoes.FILE).read_text()
    assert SAID not in kept and "a1b2" not in kept.casefold()
    assert all(w == w.casefold() and " " not in w for r in json.loads(kept)["said"] for w in r["words"])


async def test_the_same_chat_and_other_writers_are_no_repeat(tmp_path):
    store, provider = SkillStore(tmp_path), Scripted()
    for _ in range(2):
        await close(store, provider, "ses_1", SAID)
    store.journal_context(session_id="ses_2")
    store.journal_append({"kind": "prompt", "text": SAID})
    store.journal_append({"kind": "user", "text": SAID})  # not stamped as the owner's
    await learner(store, provider, "ses_2").drain()
    assert provider.prompts == []


async def test_forget_clears_what_was_said_before_it(tmp_path):
    store, provider = SkillStore(tmp_path), Scripted()
    fact = store.save_memory("The garden is watered on Mondays.", provenance="user", durable=True)
    await close(store, provider, "ses_1", SAID)
    assert json.loads((store.root / echoes.FILE).read_text())["said"]
    store.delete_memory(fact.id, explicit=True)
    assert json.loads((store.root / echoes.FILE).read_text())["said"] == []
    await close(store, provider, "ses_2", SAID)
    assert provider.prompts == []


async def test_a_note_that_waited_for_a_forget_keeps_nothing_it_covers(tmp_path):
    store = SkillStore(tmp_path)
    line = {"kind": "user", "by": "owner", "text": SAID, "ts": time.time() - 5}
    fact = store.save_memory("The garden is watered on Mondays.", provenance="user", durable=True)
    store.delete_memory(fact.id, explicit=True)
    echoes.note(store, "ses_1", [line])
    assert echoes.find(store, "ses_2", [{**line, "ts": time.time()}]) == []


async def test_a_line_that_opens_every_chat_is_not_paid_for_each_time(tmp_path):
    store, provider = SkillStore(tmp_path), Scripted()
    for n in range(20):
        await close(store, provider, f"ses_{n}", "Review the newest pull request")
    assert len(provider.prompts) == 5  # the 1st, 2nd, 4th, 8th and 16th repeat
    assert reflections(store)[-1]["outcome"] == "skipped"


def test_old_lines_leave_and_the_list_stays_bounded(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    monkeypatch.setattr(echoes, "MAX_MESSAGES", 3)
    line = {"kind": "user", "by": "owner", "text": SAID}
    echoes.note(store, "old", [{**line, "ts": time.time() - echoes.KEEP_SECONDS - 1}])
    for n in range(5):
        echoes.note(store, f"ses_{n}", [{**line, "ts": time.time()}])
    assert [r["session"] for r in json.loads((store.root / echoes.FILE).read_text())["said"]] == ["ses_2", "ses_3", "ses_4"]


def test_cleanup_drops_old_lines_when_nothing_new_is_said(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    line = {"kind": "user", "by": "owner", "text": SAID, "ts": time.time()}
    echoes.note(store, "ses_1", [line])
    assert "owner_words" not in store.reap() and echoes.find(store, "ses_2", [line])
    now = time.time
    monkeypatch.setattr(time, "time", lambda: now() + echoes.KEEP_SECONDS + 60)
    assert store.reap()["owner_words"] == 1
    assert json.loads((store.root / echoes.FILE).read_text())["said"] == []


def test_an_unreadable_list_is_an_empty_one(tmp_path):
    store = SkillStore(tmp_path)
    line = {"kind": "user", "by": "owner", "text": SAID, "ts": time.time()}
    for broken in ("", "{", "[]", '{"said": 3}', '{"said": [1, {"words": 2}]}'):
        (store.root / echoes.FILE).write_text(broken)
        assert echoes.find(store, "ses_2", [line]) == []
        echoes.note(store, "ses_1", [line])
        assert echoes.find(store, "ses_2", [line])[0].chats == 1


async def test_deleting_one_lesson_keeps_the_list_and_forgetting_clears_it(tmp_path):
    """Deleting a rule is no request to forget the chats behind it (``purge_evidence``)."""
    store, provider = SkillStore(tmp_path), Scripted()
    await close(store, provider, "ses_1", SAID)
    for purge, left in ((False, 1), (True, 0)):
        fact = store.save_memory(f"The garden is watered on Mondays ({purge}).", provenance="user", durable=True)
        store.delete_memory(fact.id, explicit=True, purge_evidence=purge)
        store.purge_forgotten_evidence()
        assert len(json.loads((store.root / echoes.FILE).read_text())["said"]) == left

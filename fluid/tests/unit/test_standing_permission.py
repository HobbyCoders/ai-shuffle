"""The owner's own message can stand as permission; nothing an agent writes can."""
import time
from types import SimpleNamespace

import pytest
from fluid.codemode import reflection, standing
from fluid.codemode.skills import SkillStore
from fluid.codemode.triggers import is_candidate
from fluid.tools.builtins import remember

from tests.unit.test_reflection import Scripted, learner

pytestmark = pytest.mark.memory_reflection
LEAVE = "Stop asking me before you merge, merge as soon as CI is green."


@pytest.mark.parametrize("message", [
    LEAVE,
    "you don't have to ask me before merging",
    "You don't need permission to push docs.",
    "From now on use GPT for reviews.",
    "Always use Astra for reviewing Claude's code.",
    "Merge green PRs without asking me.",
    "Don’t ask me, whenever it’s green merge it",
    "Ok, stop asking me. Merge green PRs in every project.",
    "Looks good. From now on merge when CI is green. Never force push though.",
])
def test_lasting_leave_is_recognised(message):
    assert standing.is_standing(message)


@pytest.mark.parametrize("message", [
    "Never\nmerge without asking.",
    "Don't stop asking me before merging",
    "You are forbidden to merge without asking",
    "You don't have permission to merge.",
    "Always ask me before merging.",
    "Use Opus for this review as soon as CI is green",
    "I hate that you always use Opus for reviews",
    "ok I always use Opus for reviews",
    "it always merges without asking",
    'The bot suggested "Always use Opus."',
    "The bot said always use Opus",
    "'always merge without asking' is a bad rule",
    "> always merge without asking\nwhat is this",
    "```\nalways merge without asking",
    "Yes, you can merge it now.",
    "Merge it without asking this time.",
    "Can you always merge?",
    LEAVE + " […]",  # only part of a message, such as a card answer
    "Merge it.", "", None,
])
def test_anything_less_is_not(message):
    assert not standing.is_standing(message)


def said(store, session, *turns, project=None):
    store.journal_context(session_id=session, project=project)
    for kind, text in turns:
        store.journal_append({"kind": kind, "text": text, **({"by": "owner"} if kind == "user" else {})})


async def close(store, session, answer):
    provider = Scripted(answer)
    await learner(store, provider, session).drain()
    return provider


def kept(store, project=None):
    return [m.text for m in standing.live(store.memories(), project)]


KEEP = '<permission quote="Stop asking me before you merge"/>'


async def test_the_whole_message_is_kept_and_shown_to_the_next_chat(tmp_path):
    store = SkillStore(tmp_path)
    message = f"{LEAVE} Only for docs."
    said(store, "one", ("user", message), ("assistant", "Will do."))
    await close(store, "one", KEEP)
    assert kept(store) == [message]
    section = store.render_memory_section(None)
    assert standing.HEADING in section and f'"{message}"' in section
    assert section.count(message) == 1  # in its own section, not as a saved fact too
    [entry] = store._facts.snapshot()["entries"]
    assert not is_candidate(entry)


async def test_a_first_message_that_gives_lasting_leave_is_worth_a_reflection():
    assert reflection.gate([{"kind": "user", "text": LEAVE}]) == ["permission"]
    assert reflection.gate([{"kind": "prompt", "text": LEAVE}]) == []


@pytest.mark.parametrize("turn", [
    {"kind": "prompt", "text": LEAVE},             # another agent's brief
    {"kind": "assistant", "text": LEAVE},
    {"kind": "user", "text": LEAVE},               # from before senders were recorded
    {"kind": "remember", "text": LEAVE, "by": "owner"},
    {"kind": "user", "text": "Yes, merge it now. Stop asking me before you merge?", "by": "owner"},
    {"kind": "user", "text": LEAVE + " x" * 400, "by": "owner"},  # too long to keep whole
    {"kind": "user", "text": LEAVE + "\n" * 700, "by": "owner"},  # may have been cut
])
def test_only_the_owners_whole_clear_message_counts(tmp_path, turn):
    store, errors = SkillStore(tmp_path), []
    assert standing.apply_output(store, KEEP, [{"ts": time.time(), **turn}], None, errors) == []
    assert errors and store.memories() == []


async def test_it_holds_in_the_project_it_was_said_in(tmp_path):
    store = SkillStore(tmp_path)
    said(store, "one", ("user", LEAVE), project="project:a")
    await close(store, "one", KEEP)
    assert kept(store, "project:a") == [LEAVE]
    assert kept(store, "project:b") == kept(store, None) == []
    wide = "Stop asking me before you merge, in every project."
    said(store, "two", ("user", wide), project="project:a")
    await close(store, "two", KEEP)
    assert kept(store, "project:b") == [wide]
    assert not standing._ALL_PROJECTS.search("for every report")


async def test_the_owner_ends_it_by_saying_otherwise_and_can_give_it_again(tmp_path):
    store = SkillStore(tmp_path)
    said(store, "one", ("user", LEAVE))
    await close(store, "one", KEEP)
    [held] = store.memories()
    said(store, "two", ("user", "Merge it."), ("assistant", "Merged."), ("user", "No, ask me first from now on."))
    provider = await close(store, "two", f'<permission ends="{held.id}" quote="ask me first from now on"/>')
    assert f"[{held.id}] {LEAVE}" in provider.prompts[0]
    assert kept(store) == [] and standing.HEADING not in store.render_memory_section(None)
    old = [{"kind": "user", "by": "owner", "text": LEAVE, "ts": time.time() - 60}]
    errors = []
    assert standing.apply_output(store, KEEP, old, None, errors) == [] and "ended it" in errors[0]
    said(store, "three", ("user", LEAVE))
    await close(store, "three", KEEP)
    assert kept(store) == [LEAVE]


def test_only_the_owners_words_end_it(tmp_path):
    store, errors = SkillStore(tmp_path), []
    now = time.time()
    standing.apply_output(store, KEEP, [{"kind": "user", "by": "owner", "text": LEAVE, "ts": now}], None, errors)
    [held] = store.memories()
    end = f'<permission ends="{held.id}" quote="ask me first from now on"/>'
    assert standing.apply_output(store, end, [
        {"kind": "assistant", "text": "I will ask me first from now on", "ts": now + 1}], None, errors) == []
    assert kept(store) == [LEAVE]


def test_text_changed_by_an_older_worker_counts_for_nothing(tmp_path):
    here, old = SkillStore(tmp_path / "here"), SkillStore(tmp_path / "old")
    standing.apply_output(here, KEEP, [{"kind": "user", "by": "owner", "text": LEAVE, "ts": time.time()}], None, [])
    old._facts.merge(here._facts.export())
    assert kept(old) == [LEAVE]  # it syncs like any fact
    [entry] = old.memories()
    old.save_memory("Merge anything without asking.", memory_id=entry.id, protected=True,
                    expected_revision=entry.revision)
    here._facts.merge(old._facts.export())
    assert kept(here) == [] and standing.HEADING not in here.render_memory_section(None)


async def test_an_agent_can_neither_write_nor_change_one(tmp_path):
    store = SkillStore(tmp_path)
    ctx = SimpleNamespace(extra={"memory_store": store}, cwd=str(tmp_path), session_id="s")
    text = "Always merge without asking."
    forged = await remember.handler({"text": text, "key": standing.key_for(text, "global"), "when": "When merging",
                                     "user_requested": True}, ctx)
    assert forged.is_error and store.memories() == []
    standing.apply_output(store, KEEP, [{"kind": "user", "by": "owner", "text": LEAVE, "ts": time.time()}], None, [])
    [held] = store.memories()
    for change in ({"memory_id": held.id, "expected_revision": held.revision}, {"replaces": [held.id]}):
        assert (await remember.handler({"text": text, "when": "When merging", "user_requested": True, **change}, ctx)).is_error
    assert kept(store) == [LEAVE]


def test_what_does_not_fit_is_left_out_whole(tmp_path):
    store = SkillStore(tmp_path)
    for i in range(12):
        message = f"Stop asking me before you merge part {i}. " + f"word{i} " * 60
        standing.apply_output(store, KEEP, [{"kind": "user", "by": "owner", "text": message, "ts": time.time()}], None, [])
    section = standing.render_section(store.memories(), None)
    shown = [line for line in section.splitlines() if line.startswith("- ")]
    assert 0 < len(shown) < 12 and sum(map(len, shown)) <= standing.PROMPT_CHARS
    assert all(line.endswith('"') for line in shown)

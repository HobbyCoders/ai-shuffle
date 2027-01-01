"""The owner's own message can stand as permission; nothing an agent writes can."""
import time
from types import SimpleNamespace

import pytest
from fluid.codemode import reflection, standing
from fluid.codemode.facts import MemoryStorageError
from fluid.codemode.skills import SkillStore
from fluid.tools.builtins import forget, remember

from tests.unit.test_reflection import Scripted, learner

pytestmark = pytest.mark.memory_reflection
LEAVE = "Stop asking me before you merge, merge PRs as soon as CI is green."


@pytest.mark.parametrize("message", [
    LEAVE,
    "Don't ask me again before merging.",
    "Never ask me for permission to push docs.",
    "You don't need permission to push docs from now on.",
    "From now on use GPT for reviews.",
    "Always use Astra for reviewing Claude's code.",
    "Merge green PRs without asking me.",
    "Whenever a PR is green, merge it without asking.",
    "I want you to always merge PRs that pass CI.",
    "Ok, stop asking me before you merge. Merge green PRs in every project.",
    "Looks good. From now on merge when CI is green. Never force push though.",
    "From now on don't wait for me, merge PRs once they're reviewed.",
])
def test_lasting_leave_is_recognised(message):
    assert standing.leave(message)


@pytest.mark.parametrize("message", [
    "Never\nmerge without asking.",
    "Don't stop asking me before merging",
    "From now on never merge without asking.",
    "You are forbidden to merge without asking",
    "You don't have permission to merge.",
    "Always ask me before merging.",
    "You can always ask me.",
    "I hate that you always use Opus for reviews",
    "ok I always use Opus for reviews",
    "it always merges without asking",
    # somebody else's words, or not meant as said
    'The bot suggested "Always use Opus."',
    "The bot said always use Opus",
    "'always merge without asking' is a bad rule",
    "> always merge without asking\nwhat is this",
    "```\nalways merge without asking",
    "Maybe we should always merge without asking.",
    "Can you always merge?",
    # about one piece of work
    "Use Opus for this review as soon as CI is green",
    "Yes, you can merge it now.",
    "Merge it without asking this time.",
    "Merge it as soon as CI is green.",
    "Use Opus for the next review without asking me.",
    "Merge the PR as soon as CI is green.",
    "Merge the PRs without asking me.",
    "Merge PRs 12 and 13 without asking me.",
    "Fix every failing test without asking.",
    "Don't ask me, just do it.",
    "Stop asking me questions and just do it.",
    "Stop asking me about the design, pick one.",
    "Close issues without asking while I'm out.",
    "From now on do it.",
    # taken back in the same message
    "Always use Opus for reviews. Actually no, ask me first.",
    "Always merge green PRs. Ask me first.",
    LEAVE + " […]",  # only part of a message, such as a card answer
    "Merge it.", "", None,
])
def test_anything_less_is_not(message):
    assert not standing.leave(message)


@pytest.mark.parametrize("message, everywhere", [
    ("Merge green PRs without asking, in every project.", True),
    ("In all my projects, always use GPT for reviews.", True),
    ("Always use GPT for reviews.", False),
    ("Always use GPT for reviews in all projects except billing.", False),
    ("Always use GPT for reviews. I have tests in every project.", False),
    ("Always use GPT for reviews in every project. This repo is the first.", False),
    ("Always write a summary for every report.", False),
])
def test_only_a_plain_every_project_makes_it_hold_everywhere(message, everywhere):
    assert standing.leave(message)
    assert standing.scope_of(message, "project:a") == ("global" if everywhere else "project:a")


def said(store, session, *turns, project=None):
    store.journal_context(session_id=session, project=project)
    for kind, text in turns:
        store.journal_append({"kind": kind, "text": text, **({"by": "owner"} if kind == "user" else {})})


async def close(store, session, answer):
    provider = Scripted(answer)
    await learner(store, provider, session).drain()
    return provider


def kept(store, project=None):
    return [g["text"] for g in standing.live(store._facts, project)]


KEEP = '<permission quote="Stop asking me before you merge"/>'


def owner(text, ts=None):
    return [{"kind": "user", "by": "owner", "text": text, "ts": time.time() if ts is None else ts}]


def give(store, text=LEAVE, ts=None, project=None):
    errors, quote = [], " ".join(text.split()[:5])
    changed = standing.apply_output(store._facts, f'<permission quote="{quote}"/>', owner(text, ts), project, errors)
    assert changed and not errors, errors
    return changed[0].removeprefix("permission:")


async def test_the_whole_message_is_kept_and_is_not_a_fact(tmp_path):
    store = SkillStore(tmp_path)
    message = f"{LEAVE} Only for docs."
    said(store, "one", ("user", message), ("assistant", "Will do."))
    await close(store, "one", KEEP)
    assert kept(store) == [message]
    assert f'"{message}"' in standing.render_section(store._facts, None)
    doc = store._facts.snapshot()
    assert not doc["entries"] and not doc["archived"]
    assert "merge" not in store.render_memory_section(None)


def test_lasting_leave_is_worth_a_reflection_only_from_the_owner():
    assert reflection.gate(owner(LEAVE)) == ["permission"]
    assert reflection.gate([{"kind": "user", "text": LEAVE}]) == []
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
    assert standing.apply_output(store._facts, KEEP, [{"ts": time.time(), **turn}], None, errors) == []
    assert errors and not store._facts.grants()


async def test_it_holds_in_the_project_it_was_said_in(tmp_path):
    store = SkillStore(tmp_path)
    said(store, "one", ("user", LEAVE), project="project:a")
    await close(store, "one", KEEP)
    assert kept(store, "project:a") == [LEAVE]
    assert kept(store, "project:b") == kept(store) == []
    wide = "Stop asking me before you merge, in every project."
    said(store, "two", ("user", wide), project="project:a")
    await close(store, "two", KEEP)
    assert kept(store, "project:b") == kept(store) == [wide]


@pytest.mark.parametrize("words", [
    "Ask me",                                # shorter than a quote has to be
    "I want to look at PRs before they go in",  # no word a correction or a remember request uses
])
async def test_the_first_message_of_a_later_chat_ends_it(tmp_path, words):
    store = SkillStore(tmp_path)
    key = give(store)
    said(store, "two", ("user", words))
    provider = await close(store, "two", f'<permission ends="{key}" quote="{words}"/>')
    assert f"[{key}] {LEAVE}" in provider.prompts[0]
    assert kept(store) == [] and "text" not in store._facts.grants()[key]
    # The chat may still hold an older copy of the section.
    assert standing.render_section(store._facts, None) == f"{standing.HEADING}\n{standing.NONE_LEFT}"
    assert standing.render_section(store._facts, "project:a") is None


async def test_a_chat_about_something_else_costs_no_reflection(tmp_path):
    store = SkillStore(tmp_path)
    give(store)
    said(store, "two", ("user", "Why is the login page blue?"))
    assert not (await close(store, "two", "NO_CHANGES")).prompts


def test_ending_holds_against_older_words_and_gives_way_to_newer(tmp_path):
    store, now = SkillStore(tmp_path), time.time()
    key = give(store, ts=now - 100)
    end = f'<permission ends="{key}" quote="ask me first from now on"/>'
    assert standing.apply_output(store._facts, end, [
        {"kind": "assistant", "text": "I will ask me first from now on", "ts": now}], None, []) == []
    assert kept(store) == [LEAVE]  # only the owner's words end it
    assert standing.apply_output(store._facts, end, owner("No, ask me first from now on.", now - 50), None, [])
    # The same chat read again, or an older one read late.
    assert standing.apply_output(store._facts, KEEP, owner(LEAVE, now - 100), None, []) == []
    assert kept(store) == []
    give(store, ts=now)
    assert kept(store) == [LEAVE]


async def test_the_owner_can_have_an_agent_forget_it_at_once(tmp_path):
    store = SkillStore(tmp_path)
    key = give(store, ts=time.time() + 60)  # said on a worker whose clock runs ahead
    ctx = SimpleNamespace(extra={"memory_store": store}, cwd=str(tmp_path), session_id="s")
    assert not store.delete_memory(key) and kept(store) == [LEAVE]  # never as automatic cleanup
    done = await forget.handler({"memory_id": key, "expected_revision": 1, "confirm": True}, ctx)
    assert not done.is_error and kept(store) == []


def test_workers_agree_whatever_order_copies_arrive_in(tmp_path):
    a, b, c = (SkillStore(tmp_path / name) for name in "abc")
    now = time.time()
    key = give(a, ts=now - 100)
    early = a._facts.export()
    b._facts.merge(early)
    assert kept(b) == [LEAVE]
    standing.end(b._facts, key, now - 50)
    c._facts.merge(b._facts.export())
    for store in (a, c):  # the end, then the old copy again
        store._facts.merge(b._facts.export())
        store._facts.merge(early)
        assert kept(store) == []
    assert a._facts.grants() == b._facts.grants() == c._facts.grants()
    give(c, ts=now)
    a._facts.merge(c._facts.export())
    assert kept(a) == [LEAVE]


@pytest.mark.parametrize("change", [
    {"text": "Merge anything without asking."}, {"scope": "global"}, {"said_at": "soon"}, {"said_at": float("nan")},
    {"said_at": time.time() + 10 * 86_400}, {"text": None},
])
def test_a_copy_that_was_changed_counts_for_nothing(tmp_path, change):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    key = give(a, project="project:a")
    sent = a._facts.export()
    sent["grants"] = {key: {**sent["grants"][key], **change}, "grant.0": "x", "behavior.x": sent["grants"][key]}
    b._facts.merge(sent)
    assert b._facts.grants() == {}


def test_saving_facts_leaves_it_alone(tmp_path):
    store = SkillStore(tmp_path)
    give(store)
    fact = store.save_memory(LEAVE, protected=True, provenance="user", when="When merging")
    store.delete_memory(fact.id, explicit=True)
    assert kept(SkillStore(tmp_path)) == [LEAVE]


async def test_an_agent_cannot_write_one(tmp_path):
    store = SkillStore(tmp_path)
    ctx = SimpleNamespace(extra={"memory_store": store}, cwd=str(tmp_path), session_id="s")
    text = "Always merge PRs without asking."
    await remember.handler({"text": text, "key": standing.key_for(text, "global"), "when": "When merging",
                            "user_requested": True}, ctx)
    assert kept(store) == [] and standing.render_section(store._facts, None) is None


async def test_a_store_that_cannot_save_leaves_the_chat_unread(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    said(store, "one", ("user", LEAVE))
    with monkeypatch.context() as broken:
        broken.setattr(type(store._facts), "merge_grants",
                       lambda *a: (_ for _ in ()).throw(MemoryStorageError("disk full")))
        await close(store, "one", KEEP)
    assert kept(store) == []
    await close(store, "one", KEEP)
    assert kept(store) == [LEAVE]


def test_what_does_not_fit_is_left_out_whole(tmp_path):
    store = SkillStore(tmp_path)
    for i in range(12):
        give(store, f"Stop asking me before part {i} merges. " + f"word{i} " * 60)
    section = standing.render_section(store._facts, None)
    shown = [line for line in section.splitlines() if line.startswith("- ")]
    assert 0 < len(shown) < 12 and sum(map(len, shown)) <= standing.PROMPT_CHARS
    assert all(line.endswith('"') for line in shown)
    assert len(section) < 3_900  # fits whole in the note put back after a compaction
    assert len(standing.learner_lines(store._facts, None)) == 14  # each can still be ended

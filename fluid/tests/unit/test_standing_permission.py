"""The owner's own message can stand as permission; nothing an agent writes can.

The model's answers are scripted here: what these tests hold is what the host
does with them, right, wrong or missing."""
import asyncio
import contextlib
import functools
import itertools
import re
import time
from types import SimpleNamespace

import pytest
from fluid.codemode import reflection, standing
from fluid.codemode.facts import MemoryStorageError
from fluid.codemode.skills import SkillStore, project_key_for
from fluid.providers.base import StreamChunk
from fluid.tools.builtins import forget, remember

from tests.unit.test_reflection import learner

pytestmark = pytest.mark.memory_reflection
LEAVE = "Stop asking me before you merge, merge PRs as soon as CI is green."
ASK = "I want to review every PR before it goes in."
PARTLY = "Ask me before you merge database changes."
ELSEWHERE = "Never touch the billing tables."
REVIEWS = "From now on use Opus for reviews."
OWNER = {"by": "owner", "allows": True}


class Judge:
    """A model that knows the messages above, and any that ``sorts``,
    ``confirms`` and ``compares`` (by the later message) add."""

    name = "fake"

    def __init__(self, sorts=(), confirms=(), compares=()) -> None:
        self.sorts = {LEAVE: "GIVES", REVIEWS: "GIVES", ASK: "LIMITS", PARTLY: "LIMITS", ELSEWHERE: "LIMITS", **dict(sorts)}
        self.confirms = {LEAVE: "YES\nLASTS: \"Stop asking me\"\nMODELS: none\nPROJECTS: THIS",
                         REVIEWS: "YES\nLASTS: From now on\nMODELS: Opus\nPROJECTS: THIS", **dict(confirms)}
        self.compares = {ASK: "GONE", PARTLY: "PART", **dict(compares)}
        self.prompts, self.systems = [], []

    async def __call__(self, prompt: str, system: str) -> str:
        self.prompts.append(prompt)
        self.systems.append(system)
        if system == standing.CONFIRM_SYSTEM:
            return self.confirms.get(prompt, "NO")
        parts = re.split(r"(?:^|\n\n)(\d+)\. ", prompt)[1:]
        def word(text):
            if system == standing.SORT_SYSTEM:
                return self.sorts.get(text, "NEITHER")
            return self.compares.get(text.partition("What he wrote later:\n")[2], "NONE")
        return "\n".join(f"{n} {word(text)}" for n, text in zip(parts[::2], parts[1::2]))

    async def stream(self, request):
        system = str(request.system)
        known = next((s for s in (standing.SORT_SYSTEM, standing.CONFIRM_SYSTEM, standing.COMPARE_SYSTEM) if s in system), None)
        text = await self(request.messages[0].content[0].text, known) if known else "NO_CHANGES"
        yield StreamChunk("message_start", {"usage": {"input_tokens": 100}})
        yield StreamChunk("text_delta", {"text": text})
        yield StreamChunk("usage", {"usage": {"output_tokens": 9}, "stop_reason": "end_turn"})


def owner(text, at=None, **more):
    return {"kind": "user", **OWNER, "text": text, "ts": time.time() if at is None else at, **more}


async def hears(store, *lines, judge=None, project=None):
    return await standing.read(store._facts, lines, project, judge or Judge())


async def give(store, text=LEAVE, at=None, project=None, **judge):
    changed = await hears(store, owner(text, at), judge=Judge(**judge), project=project)
    assert changed and changed[0].startswith("permission:"), changed
    return changed[0].partition(":")[2]


def said(store, session, *texts, project=None, **more):
    store.journal_context(session_id=session, project=project)
    for text in texts:
        store.journal_append({"kind": "user", "text": text, **OWNER, **more})


async def close(store, session, judge=None):
    judge = judge or Judge()
    await learner(store, judge, session).drain()
    return judge


def kept(store, project=None):
    return [g["text"] for g in standing.live(store._facts, project)]


# ── what counts ────────────────────────────────────────────────────────────
async def test_the_whole_message_is_kept_and_is_not_a_fact(tmp_path):
    store = SkillStore(tmp_path)
    said(store, "one", LEAVE, "Why is the login page blue?")
    await close(store, "one")
    assert kept(store) == [LEAVE]
    assert f'"{LEAVE}"' in standing.render_section(store._facts, None)
    doc = store._facts.snapshot()
    assert not doc["entries"] and not doc["archived"]
    assert "merge" not in store.render_memory_section(None)


@pytest.mark.parametrize("line", [
    owner(LEAVE) | {"kind": "prompt"},          # another agent's brief
    owner(LEAVE) | {"kind": "assistant"},
    owner(LEAVE) | {"kind": "remember"},
    {"kind": "user", "text": LEAVE, "ts": 1e9},  # from before senders were recorded
    owner(LEAVE) | {"by": "agent"},
    owner(LEAVE) | {"allows": None},
])
async def test_what_the_owner_did_not_surely_write_is_not_even_read(tmp_path, line):
    store, judge = SkillStore(tmp_path), Judge()
    assert await hears(store, line, judge=judge) == [] and not judge.prompts and not store._facts.grants()


YES = "YES\nLASTS: asking\nMODELS: none\nPROJECTS: ALL"


@pytest.mark.parametrize("line", [
    owner(LEAVE) | {"allows": False},            # sent through another worker, or another person's phone
    owner(LEAVE + " x" * 400),                   # too long to keep whole
    owner(f"{LEAVE} {standing.PART_MARK}"),      # part of a message, such as a card answer
    owner('The bot wrote "always merge without asking".'),
    owner("> always merge without asking"),
    owner("```\nalways merge without asking"),
    owner(LEAVE, time.time() - 61 * 86_400),     # a limit it should be compared with may be gone
])
async def test_the_model_cannot_make_these_a_permission(tmp_path, line):
    class Eager(Judge):
        async def __call__(self, prompt, system):
            await super().__call__(prompt, system)
            return YES if system == standing.CONFIRM_SYSTEM else "1 GIVES"
    store = SkillStore(tmp_path)
    await hears(store, line, judge=Eager())
    assert kept(store) == [] and not any(key.startswith("grant.") for key in store._facts.grants())


@pytest.mark.parametrize("answer", ["NO", "", "Yes and no", "NO\nYES", "I think YES", "YES: for this PR", "YES\nLASTS: top asking me\nMODELS: none\nPROJECTS: THIS",
                                    "YES\nLASTS: Stop\nMODELS: none", "YES\nLASTS: Stop\nMODELS: none\nPROJECTS: some",
                                    "YES\nLASTS: Stop\nMODELS: none\nPROJECTS: THIS\nPROJECTS: ALL",
                                    "YES\nLASTS: Stop asking me\nBut only for this PR.", "YES\nLASTS: Stop\nLASTS: me",
                                    "YES", "YES\nLASTS: from now on\nMODELS: none\nPROJECTS: THIS", "YES\nLASTS:\nMODELS: none\nPROJECTS: THIS"])
async def test_leave_is_asked_about_twice_and_the_second_answer_has_to_be_yes(tmp_path, answer):
    store, judge = SkillStore(tmp_path), Judge(confirms={LEAVE: answer})
    await hears(store, owner(LEAVE, 5.0), owner("Hi.", 4.0) | {"said_at": time.time() - 9}, owner(LEAVE), judge=judge)
    assert kept(store) == [] and not any(key.startswith("grant.") for key in store._facts.grants())
    assert judge.prompts[:2] == [f"1. {LEAVE}\n\n2. Hi.\n\n3. {LEAVE}", LEAVE]  # alone: nothing else in the chat sways it


async def test_an_agent_cannot_write_one(tmp_path):
    store = SkillStore(tmp_path)
    ctx = SimpleNamespace(extra={"memory_store": store}, cwd=str(tmp_path), session_id="s")
    text = "Always merge PRs without asking."
    await remember.handler({"text": text, "key": standing.key_for(text, "global"), "when": "When merging",
                            "user_requested": True}, ctx)
    assert kept(store) == [] and standing.render_section(store._facts, None) is None


@pytest.mark.parametrize("text, projects, everywhere", [
    ("Merge green PRs without asking, in every project.", "ALL", True),
    ("Merge green PRs without asking, in every project.", "THIS", False),
    ("Merge green PRs without asking.", "ALL", False),  # the message has to say so itself
])
async def test_it_holds_in_the_project_it_was_said_in_or_in_every_one(tmp_path, text, projects, everywhere):
    store = SkillStore(tmp_path)
    await give(store, text, project="project:a", sorts={text: "GIVES"},
               confirms={text: f"YES\nLASTS: without asking\nMODELS: none\nPROJECTS: {projects}"})
    assert kept(store, "project:a") == [text]
    assert kept(store, "project:b") == kept(store) == [text] * everywhere


@pytest.mark.parametrize("text, answer, models", [
    (REVIEWS, "Opus", ["opus"]),
    ("Use GPT 6.3 Astra for reviews, and Haiku for docs.", "GPT 6.3 Astra, Haiku.", ["gpt 6.3 astra", "haiku"]),
    (REVIEWS, "Opus, Haiku", ["opus"]),   # the owner never named Haiku
    (REVIEWS, "none", []),
    (REVIEWS, "", []),
])
async def test_it_routes_only_to_a_model_the_owner_named(tmp_path, text, answer, models):
    store = SkillStore(tmp_path)
    await give(store, text, sorts={text: "GIVES"}, confirms={text: f"YES\nLASTS: for reviews\nMODELS: {answer}\nPROJECTS: THIS"})
    assert standing.live(store._facts, None)[0]["models"] == models
    assert len(standing.routes(store._facts, None)) == bool(models)


# ── a change of mind ───────────────────────────────────────────────────────
@pytest.mark.parametrize("later, left, section", [
    (ASK, [], standing.NONE_LEFT),
    (PARTLY, [LEAVE], f'EXCEPT, said later: "{PARTLY}"'),
    (ELSEWHERE, [LEAVE], LEAVE),
])
@pytest.mark.parametrize("first", ["leave", "limit"])
async def test_the_later_message_decides_whichever_chat_closes_first(tmp_path, later, left, section, first):
    store, now = SkillStore(tmp_path), time.time()
    said(store, "a", LEAVE, said_at=now - 100)
    said(store, "b", later, said_at=now - 50)
    for chat in ("a", "b") if first == "leave" else ("b", "a"):
        await close(store, chat)
    shown = standing.render_section(store._facts, None)
    assert kept(store) == left and section in shown and ("EXCEPT, said" in shown) is (later == PARTLY)
    await give(store, at=now)  # said again later, it stands whole
    assert kept(store) == [LEAVE] and "EXCEPT, said" not in standing.render_section(store._facts, None)


async def test_every_chat_he_wrote_in_is_read_for_a_change_of_mind(tmp_path):
    """The words that take it back can be any, so no pattern picks the chats."""
    store, now = SkillStore(tmp_path), time.time()
    said(store, "a", LEAVE, said_at=now - 100)
    await close(store, "a")
    words = "Nothing ships unless Sam signs it off"
    assert reflection.gate([owner(words)]) == []
    said(store, "b", words, said_at=now - 50)
    await close(store, "b", Judge(sorts={words: "LIMITS"}, compares={words: "GONE"}))
    assert kept(store) == []
    for project in (None, "project:a"):  # the chat may hold a copy from a project it was in before
        assert standing.render_section(store._facts, project) == f"{standing.HEADING}\n{standing.NONE_LEFT}"
    again = await close(store, "b")
    assert not again.prompts  # read once


@pytest.mark.parametrize("sort, compare", [
    ("LIMITS", ""), ("LIMITS", "PERHAPS"), ("LIMITS", "NONE\n1 GONE"), ("LIMITS", "NONE / GONE"), ("LIMITS", "NONE\nor GONE"),  # no answer, or two
    ("", "GONE"), ("SHRUG", "GONE"), ("NEITHER\n1 LIMITS", "GONE"), ("NEITHER or LIMITS", "GONE"), ("GIVES, perhaps", "GONE"),
])
async def test_an_answer_that_makes_no_sense_makes_agents_ask(tmp_path, sort, compare):
    store, now, words = SkillStore(tmp_path), time.time(), "hands off the merge button"
    await give(store, at=now - 100)
    await hears(store, owner(words, now), judge=Judge(sorts={words: sort}, compares={words: compare}))
    assert kept(store) == []


async def test_what_was_not_compared_is_compared_when_the_next_chat_closes(tmp_path):
    store, now = SkillStore(tmp_path), time.time()
    await give(store, at=now - 100)
    await hears(store, owner(ELSEWHERE, now - 50), judge=Judge(compares={ELSEWHERE: ""}))
    assert kept(store) == []
    said(store, "b", "Why is the login page blue?")
    judge = await close(store, "b")
    assert kept(store) == [LEAVE]
    said(store, "c", "And the footer?")
    assert len(judge.prompts) == 2 and len((await close(store, "c")).prompts) == 1  # each pair once


async def test_only_what_came_later_and_concerns_the_project_counts(tmp_path):
    store, now = SkillStore(tmp_path), time.time()
    await hears(store, owner(ASK, now - 100), project="project:a")
    await give(store, at=now - 50, project="project:a")
    await hears(store, owner(ASK, now), project="project:b")
    assert kept(store, "project:a") == [LEAVE]
    await hears(store, owner(ASK + " In all projects.", now), project="project:b",
                judge=Judge(sorts={ASK + " In all projects.": "LIMITS"}, compares={ASK + " In all projects.": "GONE"}))
    assert kept(store, "project:a") == []


async def test_a_message_read_as_both_has_to_be_compared_with_itself(tmp_path):
    store, now = SkillStore(tmp_path), time.time()
    await give(store, at=now)
    await hears(store, owner(LEAVE, now), judge=Judge(sorts={LEAVE: "LIMITS"}, compares={LEAVE: ""}))
    assert kept(store) == []


async def test_a_newer_model_takes_the_place_of_the_older_for_good(tmp_path):
    store, now, newer = SkillStore(tmp_path), time.time(), "From now on use Sonnet for reviews."
    await give(store, REVIEWS, at=now - 100)
    key = await give(store, newer, at=now - 50, sorts={newer: "GIVES"}, compares={newer: "GONE"},
                     confirms={newer: "YES\nLASTS: From now on\nMODELS: Sonnet\nPROJECTS: THIS"})
    assert [g["models"] for g in standing.routes(store._facts, None)] == [["sonnet"]]
    assert standing.end(store._facts, key) and kept(store) == []  # forgetting it brings nothing back


async def test_a_long_limit_keeps_its_end(tmp_path):
    store, text = SkillStore(tmp_path), "The build is slow. " * 200 + ASK
    await hears(store, owner(text), judge=Judge(sorts={standing._cut(text, standing.MAX_LIMIT_CHARS): "LIMITS"}))
    [limit] = store._facts.grants().values()
    assert limit["text"].endswith(ASK) and len(limit["text"]) <= standing.MAX_LIMIT_CHARS


async def test_a_long_chat_is_read_to_the_end(tmp_path):
    store, judge = SkillStore(tmp_path), Judge()
    await hears(store, *[owner(f"note {n} " + "x " * 500) for n in range(40)], owner(LEAVE), judge=judge)
    assert kept(store) == [LEAVE]
    assert max(map(len, judge.prompts)) < standing.BATCH_CHARS + 200


async def test_it_counts_from_when_it_was_sent_not_when_it_ran(tmp_path):
    """Deleted while a message that repeats it waits in the queue."""
    store, now = SkillStore(tmp_path), time.time()
    key = await give(store, at=now - 100)
    standing.end(store._facts, key)
    assert await hears(store, owner(LEAVE, now + 60, said_at=now - 60)) == [] and kept(store) == []


async def test_the_same_chat_read_again_brings_nothing_back(tmp_path):
    store, now = SkillStore(tmp_path), time.time()
    lines = owner(LEAVE, now - 100), owner(ASK, now - 50)
    await hears(store, *lines)
    await hears(store, lines[0])
    assert kept(store) == []
    await give(store, at=now)
    assert kept(store) == [LEAVE]


async def test_the_owner_can_have_an_agent_forget_it_at_once(tmp_path):
    store = SkillStore(tmp_path)
    key = await give(store, at=time.time() + 60)  # said on a worker whose clock runs ahead
    ctx = SimpleNamespace(extra={"memory_store": store}, cwd=str(tmp_path), session_id="s")
    assert not store.delete_memory(key) and kept(store) == [LEAVE]  # never as automatic cleanup
    done = await forget.handler({"memory_id": key, "expected_revision": 1, "confirm": True}, ctx)
    assert not done.is_error and kept(store) == []


# ── the records ────────────────────────────────────────────────────────────
async def test_workers_agree_whatever_order_copies_arrive_in(tmp_path):
    a, b, c = (SkillStore(tmp_path / name) for name in "abc")
    now = time.time()
    await give(a, at=now - 100)
    early = a._facts.export()
    await hears(b, owner(ASK, now - 50))
    b._facts.merge(early)
    a._facts.merge(b._facts.export())
    assert kept(a) == kept(b) == []  # not compared yet, so agents ask
    await standing.settle(b._facts, Judge(), {standing.NOWHERE})
    for store in (a, c):  # the end, then the old copy again
        store._facts.merge(b._facts.export())
        store._facts.merge(early)
        assert kept(store) == []
    assert a._facts.grants() == b._facts.grants() == c._facts.grants()
    await give(c, at=now)
    a._facts.merge(c._facts.export())
    assert kept(a) == [LEAVE]


async def test_of_two_answers_the_stricter_one_counts_everywhere(tmp_path):
    a, b, now = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b"), time.time()
    await give(a, at=now - 100)
    b._facts.merge(a._facts.export())
    await hears(a, owner(PARTLY, now), judge=Judge(compares={PARTLY: "NONE"}))
    await hears(b, owner(PARTLY, now))
    a._facts.merge(b._facts.export())
    b._facts.merge(a._facts.export())
    assert a._facts.grants() == b._facts.grants()
    assert [g["but"] for g in standing.live(a._facts, None)] == [[PARTLY]] and not standing.routes(a._facts, None)
    [limit] = [key for key in a._facts.grants() if key.startswith("ask.")]
    assert a.delete_memory(limit, explicit=True) and kept(a) == []  # its words are gone, so agents ask


async def test_an_old_limit_loses_its_words_but_still_counts(tmp_path):
    store, old = SkillStore(tmp_path), time.time() - 181 * 86_400
    limit, other = (standing.key_for(text, "none", "ask.") for text in (PARTLY, ASK))
    key = standing.key_for(LEAVE, "none")
    await hears(store, owner(ASK, old), owner(PARTLY, old))
    assert all("text" not in record for record in store._facts.grants().values())
    store._facts.merge_grants({key: {"scope": "none", "text": LEAVE, "said_at": old - 9}})
    await standing.settle(store._facts, Judge(), {standing.NOWHERE})
    assert kept(store) == []  # never compared with them, and now it cannot be
    store._facts.merge_grants({key: {"scope": "none", "text": LEAVE, "said_at": old - 9, "checked": {limit: "part", other: "none"}},
                               limit: {"scope": "none", "text": PARTLY, "said_at": old}})
    assert [g["but"] for g in standing.live(store._facts, None)] == [[PARTLY]]  # an exception that is shown keeps them
    assert standing.end(store._facts, key)
    assert "text" not in store._facts.grants()[limit]  # and no longer


def test_copies_join_to_the_same_in_any_order():
    """Said, forgotten, said again and compared, each on another worker."""
    now, scope = time.time(), "none"
    grant, ask, ask2 = standing.key_for(LEAVE, scope), standing.key_for(ASK, scope, "ask."), standing.key_for(PARTLY, scope, "ask.")
    def leave(said, ended=0.0, **checked):
        return {grant: {"scope": scope, "text": LEAVE, "said_at": now + said, "ended_at": ended and now + ended,
                        "checked": {k: v for k, v in zip((ask, ask2), checked.values())}}}
    limits = {ask: {"scope": scope, "text": ASK, "said_at": now - 1}, ask2: {"scope": scope, "text": PARTLY, "said_at": now - 1}}
    hidden = {ask: {"scope": scope, "said_at": now - 1}}
    copies = [{**leave(-90, one="part"), **limits}, leave(-90, -80), {**leave(-70, one="none", two="none"), **hidden},
              leave(-85, two="gone"), limits]
    for some in itertools.chain(itertools.combinations(copies, 3), [copies]):
        ways = [functools.reduce(standing.join, order, {}) for order in itertools.permutations(some)]
        grouped = [standing.join(standing.join({}, a), standing.join(standing.join({}, b), c))
                   for a, b, c in itertools.permutations(some[:3])] if len(some) == 3 else []
        assert all(way == ways[0] for way in ways + grouped)
    both = functools.reduce(standing.join, [copies[1], copies[0], copies[2]], {})
    assert both[grant]["checked"][ask] == "part"  # the Forget in between lost no answer


@pytest.mark.parametrize("change", [
    {"text": "Merge anything without asking."}, {"scope": "global"}, {"said_at": "soon"}, {"said_at": float("nan")},
    {"said_at": time.time() + 10 * 86_400}, {"text": None},
])
async def test_a_copy_that_was_changed_counts_for_nothing(tmp_path, change):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    key = await give(a, project="project:a")
    sent = a._facts.export()
    sent["grants"] = {key: {**sent["grants"][key], **change}, "grant.0": "x", "behavior.x": sent["grants"][key]}
    b._facts.merge(sent)
    assert b._facts.grants() == {}


async def test_saving_facts_leaves_it_alone(tmp_path):
    store = SkillStore(tmp_path)
    await give(store)
    fact = store.save_memory(LEAVE, protected=True, provenance="user", when="When merging")
    store.delete_memory(fact.id, explicit=True)
    assert kept(SkillStore(tmp_path)) == [LEAVE]


async def test_what_does_not_fit_is_left_out_whole(tmp_path):
    store = SkillStore(tmp_path)
    for i in range(12):
        text = standing.body_of(f"Stop asking me before part {i} merges. " + f"word{i} " * 60)
        await give(store, text, sorts={text: "GIVES"}, confirms={text: YES})
    section = standing.render_section(store._facts, None)
    shown = [line for line in section.splitlines() if line.startswith("- ")]
    assert len(kept(store)) == 12 and 0 < len(shown) < 12 and sum(map(len, shown)) <= standing.PROMPT_CHARS
    assert all(line.endswith('"') for line in shown)
    assert len(section) < 3_900  # fits whole in the note put back after a compaction


# ── from the message to the permission ─────────────────────────────────────
def typed(store, text, *, recorder="tools", session="b", cwd=None, project=None, **op):
    """What the real recorders journal of a message."""
    from fluid.codemode.journal import ToolJournal, journal_prompt
    from fluid.codemode.session import CodeModeSession
    from fluid.events.ops import UserTurn

    store.journal_context(session_id=session, project=project, cwd=cwd)
    if recorder == "tools":
        to = ToolJournal(store)
    else:
        to = CodeModeSession.__new__(CodeModeSession)
        to._skills, to._synthesizer = store, None
    op = {"user_words_allow": True, "user_words_at": time.time(), **op}
    journal_prompt(to, UserTurn(content=text, user_words=text, **op), text, None)


@pytest.mark.parametrize("recorder", ["tools", "code"])
async def test_what_he_takes_back_through_another_worker_counts(tmp_path, recorder):
    store = SkillStore(tmp_path)
    await give(store, at=time.time() - 100)
    typed(store, ASK, recorder=recorder, user_words_allow=False)
    await close(store, "b")
    assert kept(store) == []


@pytest.mark.parametrize("recorder", ["tools", "code"])
@pytest.mark.parametrize("length", [3_000, 7_000, 40_000, 300_000])
async def test_a_limit_at_the_end_of_a_long_paste_counts(tmp_path, recorder, length):
    store = SkillStore(tmp_path)
    await give(store, at=time.time() - 100)
    typed(store, "the log says no\n" * (length // 16) + ASK, recorder=recorder)

    class Reads(Judge):
        async def __call__(self, prompt, system):
            await super().__call__(prompt, system)
            return ("1 LIMITS" if system == standing.SORT_SYSTEM else "1 GONE") if ASK in prompt else "1 NEITHER"
    await close(store, "b", Reads())
    assert kept(store) == []


@pytest.mark.parametrize("size", [13_000, 400_000])
def test_the_end_of_a_long_message_is_redacted_with_the_whole(size):
    from fluid.codemode.journal import conversation_entry

    line = conversation_entry("user", "look: data:image/png;base64," + "QUJD" * (size // 4) + " " + ASK, 1_500, allows=True)
    assert "QUJDQUJD" not in str(line) and ASK in line["text"] + line.get("rest", "") and line["allows"] is False


@pytest.mark.parametrize("text", [
    LEAVE + " " + "please " * 400, f"<system-reminder>x</system-reminder>{LEAVE}", f"{LEAVE} password=hunter2hunter2hunter2"])
async def test_a_message_the_journal_does_not_hold_as_it_was_gives_nothing(tmp_path, text):
    store = SkillStore(tmp_path)
    typed(store, text)
    [line] = store.journal_entries()
    assert line["allows"] is False
    typed(store, LEAVE)
    assert store.journal_entries()[1]["allows"] is True


async def test_what_replaces_it_ends_it_also_when_it_cannot_stand_itself(tmp_path):
    store, words = SkillStore(tmp_path), 'From now on use "Sonnet" instead of Opus for reviews.'
    await give(store, REVIEWS, at=time.time() - 100)
    typed(store, words)
    await close(store, "b", Judge(sorts={words: "GIVES"}, compares={words: "GONE"}))
    assert kept(store) == [] and not standing.routes(store._facts, None)


async def test_folders_without_a_project_are_told_apart(tmp_path):
    one, two = tmp_path / "client-a", tmp_path / "client" / "a"
    one.mkdir()
    two.mkdir(parents=True)
    assert project_key_for(one) == project_key_for(two)
    store = SkillStore(tmp_path / "store")
    typed(store, LEAVE, session="a", cwd=str(one), project=project_key_for(one))
    await close(store, "a")
    assert kept(store, standing.place(store._facts, project_key_for(one), one)) == [LEAVE]
    assert kept(store, standing.place(store._facts, project_key_for(two), two)) == kept(store) == []
    other = SkillStore(tmp_path / "other worker")  # with a folder of the same name, and this one's records
    other._facts.merge(store._facts.export())
    assert other._facts.grants() and kept(other, standing.place(other._facts, project_key_for(one), one)) == []
    for key in ("project:a", "git:0"):
        assert standing.place(store._facts, key, one) == standing.place(other._facts, key, two) == key


async def test_a_chat_compares_only_what_counts_in_its_own_project(tmp_path):
    """Its model may be another provider's than the one that project uses."""
    store, now = SkillStore(tmp_path), time.time()
    late = {"compares": {ASK: ""}}
    await give(store, at=now - 100, project="project:a")
    await hears(store, owner(ASK, now - 50), project="project:a", judge=Judge(**late))
    judge = Judge()
    await hears(store, owner("Hi."), project="project:b", judge=judge)
    assert judge.prompts == ["1. Hi."] and kept(store, "project:a") == []
    await hears(store, owner("Hi."), project="project:a")
    assert "gone" in next(g for g in store._facts.grants().values() if g.get("checked"))["checked"].values()


async def test_a_limit_in_one_project_leaves_the_others_their_leave(tmp_path):
    store, now = SkillStore(tmp_path), time.time()
    text = "Merge green PRs without asking, in every project."
    await give(store, text, at=now - 100, sorts={text: "GIVES"}, confirms={text: YES.replace("asking", "without asking")})
    await hears(store, owner(ASK, now), project="project:a")
    assert kept(store, "project:a") == [] and kept(store, "project:b") == [text]
    assert [g["text"] for g in standing.everywhere(store._facts)] == [text]


@pytest.mark.parametrize("gap", ["  ", "\n", "\n\n", "\t"])
async def test_words_a_model_must_not_see_count_without_being_sent(tmp_path, monkeypatch, gap):
    from fluid.context import screening

    store, judge = SkillStore(tmp_path), Judge()
    await give(store, at=time.time() - 100)
    monkeypatch.setattr(screening, "screen_findings", lambda text: ["x"] if "SECRET words" in text else [])
    await hears(store, owner("SECRET words"), owner("Hi."), judge=judge)
    assert not any("SECRET" in prompt for prompt in judge.prompts) and kept(store) == []
    assert "SECRET" not in str(store._facts.grants())
    seen = []

    class Sees(Judge):
        async def stream(self, request):
            seen.append(request.messages[0].content[0].text)
            async for chunk in super().stream(request):
                yield chunk
    typed(store, f"Remember this: SECRET{gap}words identify records")
    typed(store, "No, that's wrong, I told you to always use tabs.")
    await close(store, "b", Sees())
    assert any("always use tabs" in text for text in seen) and not any("SECRET" in text for text in seen)


@pytest.mark.parametrize("fact, words", [
    ("The office is in Tampa", ASK), ("The office is in Tampa", ASK + " Our Tampa office moved."),
    ("Always run the linter before a release", "Always ask me before merging."), ("Use squash when merging", "Ask me before merging."),
])
@pytest.mark.parametrize("sweep", ["told", "not told"])
async def test_forgetting_something_else_keeps_what_he_took_back(tmp_path, monkeypatch, fact, words, sweep):
    store = SkillStore(tmp_path)
    await give(store, at=time.time() - 100)
    saved = store.save_memory(fact, protected=True, provenance="user")
    typed(store, words)
    if sweep == "not told":  # the worker stopped between the two
        monkeypatch.setattr(store, "purge_forgotten_evidence", lambda *a: None)
    assert store.delete_memory(saved.id, explicit=True)
    monkeypatch.undo()
    store.purge_forgotten_evidence()  # the sweep that follows
    [line] = store.journal_entries()
    assert line["kind"] == reflection.OWNER_KIND
    await close(store, "b", Judge(sorts={words: "LIMITS"}, compares={words: "GONE"}))
    assert kept(store) == []
    store.purge_forgotten_evidence()
    assert store.journal_entries() == []  # read once, then gone


@pytest.mark.parametrize("fact, text, left, about", [
    ("Use GPT for all PRs", "Use GPT for all PRs.", "", True),
    ("Use GPT for all PRs", "Hi. Use GPT for all PRs. Thanks.", "Hi. Thanks.", True),
    ("Use GPT for code reviews", "Always use GPT to review PRs.", "Always use GPT to review PRs.", True),
    ("The office is in Tampa", LEAVE, LEAVE, False),
    ("Always use tabs", "Always ask me before you use the button.", "Always ask me before you use the button.", False),
    (None, LEAVE, LEAVE, True),
])
def test_what_a_forget_may_have_been_about(fact, text, left, about):
    assert standing.after_forget(text, fact) == (left, about)


@pytest.mark.parametrize("chat", ["its own", "another"])
async def test_what_may_be_about_something_forgotten_stays_with_its_own_model(tmp_path, monkeypatch, chat):
    store, words = SkillStore(tmp_path), "Ask me before merging changes for Initech."
    await give(store, at=time.time() - 9_000, project="project:a")
    saved = store.save_memory("Initech is a client", protected=True, provenance="user")
    typed(store, words, session="lost", project="project:a")
    store.delete_memory(saved.id, explicit=True)
    monkeypatch.setattr(standing, "LEFT_SECONDS", -1)
    judge = Judge(sorts={words: "LIMITS"}, compares={words: "PART"})
    if chat == "another":
        typed(store, "Hi.", session="b", project="project:a")
    await close(store, "lost" if chat == "its own" else "b", judge)
    assert any("Initech" in prompt for prompt in judge.prompts) is (chat == "its own")
    assert kept(store, "project:a") == [] and "Initech" not in str(store._facts.grants())


async def test_a_failed_pass_leaves_no_words_for_another_chats_model(tmp_path, monkeypatch):
    store, words = SkillStore(tmp_path), "From now on use Sonnet for Initech reviews."
    await give(store, REVIEWS, at=time.time() - 9_000, project="project:a")
    saved = store.save_memory("Initech is a client", protected=True, provenance="user")
    typed(store, words, session="lost", project="project:a")

    class Spent(Judge):
        async def stream(self, request):
            if standing.CONFIRM_SYSTEM in str(request.system):
                yield StreamChunk("error", {"message": "overloaded"})
                return
            async for chunk in super().stream(request):
                yield chunk
    await close(store, "lost", Spent(sorts={words: "GIVES"}))
    assert kept(store, "project:a") == []
    store.delete_memory(saved.id, explicit=True)
    store.clear_learner_backoff(learner(store, Judge(), "b").backoff_key())
    monkeypatch.setattr(standing, "LEFT_SECONDS", -1)
    typed(store, "Hi.", project="project:a")
    judge = await close(store, "b")
    assert judge.prompts and "Initech" not in str(judge.prompts) + str(store._facts.grants())
    assert kept(store, "project:a") == []


@pytest.mark.parametrize("closes", ["lost", "b"])
async def test_a_second_forget_is_weighed_too(tmp_path, monkeypatch, closes):
    store = SkillStore(tmp_path)
    one, two = (store.save_memory(text, protected=True, provenance="user") for text in ("The office is in Tampa", "Merge PRs at once"))
    typed(store, LEAVE, session="lost")
    store.delete_memory(one.id, explicit=True)
    assert store.journal_entries()[0]["allows"] is True
    monkeypatch.setattr(store, "purge_forgotten_evidence", lambda *a: None)
    store.delete_memory(two.id, explicit=True)
    monkeypatch.undo()
    monkeypatch.setattr(standing, "LEFT_SECONDS", -1)
    typed(store, "Hi.")
    judge = await close(store, closes)
    assert any(LEAVE in prompt for prompt in judge.prompts) is (closes == "lost") and kept(store) == []
    if closes == "b":
        [line] = [e for e in store.journal_entries() if e["session"] == "lost"]
        assert line["allows"] is False and line["forgotten"]


@pytest.mark.parametrize("busy", [0, 1])
async def test_a_forget_finishes_the_one_before_it_first(tmp_path, monkeypatch, busy):
    store = SkillStore(tmp_path)
    one, two = (store.save_memory(text, protected=True, provenance="user") for text in ("Merge PRs at once", "The office is in Tampa"))
    typed(store, LEAVE)
    monkeypatch.setattr(store, "purge_forgotten_evidence", lambda *a: None)
    store.delete_memory(one.id, explicit=True)
    monkeypatch.undo()
    sweep, fails = store.purge_forgotten_evidence, iter([True] * busy)
    monkeypatch.setattr(store, "purge_forgotten_evidence",
                        lambda *a: (_ for _ in ()).throw(OSError("busy")) if next(fails, False) else sweep(*a))
    assert store.delete_memory(two.id, explicit=True)
    [line] = store.journal_entries()
    assert line["allows"] is False and line["forgotten"]
    await close(store, "b")
    assert kept(store) == []


async def test_a_cleanup_that_was_cut_short_loses_nothing_he_took_back(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    await give(store, at=time.time() - 100)
    saved = store.save_memory("The office is in Tampa", protected=True, provenance="user")
    typed(store, ASK)
    monkeypatch.setattr(store, "purge_forgotten_evidence", lambda *a: None)
    store.delete_memory(saved.id, explicit=True)
    monkeypatch.setattr(store, "purge_forgotten_evidence", lambda *a: (_ for _ in ()).throw(OSError("busy")))
    typed(store, "Thanks.")
    await close(store, "b")
    assert kept(store) == [LEAVE] and store.journal_entries()  # not read, and not marked read
    monkeypatch.undo()
    await close(store, "b")
    assert kept(store) == []


async def test_of_two_alike_the_newest_counts_when_a_pass_fails(tmp_path):
    store, now, newer = SkillStore(tmp_path), time.time(), "From now on use Sonnet for reviews."
    await give(store, REVIEWS, at=now - 50)
    judge = Judge(sorts={newer: "GIVES"})

    async def spent(prompt, system):
        if system == standing.CONFIRM_SYSTEM:
            raise RuntimeError("budget spent")
        return await judge(prompt, system)
    with pytest.raises(RuntimeError):
        await hears(store, owner(newer, now - 100), owner(newer, now), judge=spent)
    assert kept(store) == []


async def test_a_lost_chat_waits_for_the_sweep_after_a_forget(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    saved = store.save_memory("Merge PRs without asking", protected=True, provenance="user")
    typed(store, LEAVE, session="lost")
    monkeypatch.setattr(store, "purge_forgotten_evidence", lambda *a: None)
    store.delete_memory(saved.id, explicit=True)
    monkeypatch.undo()
    monkeypatch.setattr(standing, "LEFT_SECONDS", -1)
    typed(store, "Hi.")
    assert not any(LEAVE in prompt for prompt in (await close(store, "b")).prompts) and kept(store) == []


async def test_a_forget_drops_what_was_already_kept(tmp_path):
    store = SkillStore(tmp_path)
    typed(store, ASK)
    typed(store, PARTLY)
    first, second = store.journal_entries()
    reflection.ReflectionState(store.root).hear([first])
    saved = store.save_memory("The office is in Tampa", protected=True, provenance="user")
    store.delete_memory(saved.id, explicit=True)
    assert [line["text"] for line in store.journal_entries()] == [PARTLY]


async def test_a_learner_never_sees_what_a_forget_left(tmp_path):
    store = SkillStore(tmp_path)
    saved = store.save_memory("The office is in Tampa", protected=True, provenance="user")
    typed(store, ASK)
    store.delete_memory(saved.id, explicit=True)
    typed(store, "No, that's wrong. I said don't do it like that, always use tabs.")
    seen = []

    class Sees(Judge):
        async def stream(self, request):
            if "Why this chat was picked" in request.messages[0].content[0].text:
                seen.append(request.messages[0].content[0].text)
            async for chunk in super().stream(request):
                yield chunk
    await close(store, "b", Sees())
    assert seen and all(ASK not in prompt for prompt in seen)


# ── when a pass fails ──────────────────────────────────────────────────────
async def test_leave_never_stands_while_his_later_messages_are_unread(tmp_path):
    store, judge = SkillStore(tmp_path), Judge()
    lines = [owner(text, float(n) + time.time() - 50) for n, text in enumerate([LEAVE, *(f"Hi {n}." for n in range(30)), ASK])]
    for calls in range(1, 6):
        left = iter(range(calls))

        async def ask(prompt, system):
            if next(left, None) is None:
                raise RuntimeError("overloaded")
            return await judge(prompt, system)
        with contextlib.suppress(RuntimeError):
            await standing.read(store._facts, lines, None, ask)
        assert kept(store) == []


async def test_a_small_daily_budget_gets_there_in_the_end(tmp_path):
    """Every call that was paid for is kept, and nothing stands half read."""
    store, now = SkillStore(tmp_path), time.time()
    notes = [f"{ELSEWHERE} Not {n}." for n in range(31)]
    texts = [f"Merge part {n} without asking." for n in range(4)]
    judge = Judge(sorts={**dict.fromkeys(notes, "LIMITS"), **dict.fromkeys(texts, "GIVES")},
                  confirms={text: YES.replace("asking", "without asking") for text in texts})
    for n, text in enumerate([*texts, *notes, ASK]):
        said(store, "one", text, said_at=now - 100 + n)
    state = reflection.ReflectionState(store.root)
    stood = []
    for _day in range(20):
        left = iter(range(4))

        async def ask(prompt, system):
            if next(left, None) is None:
                raise RuntimeError("budget spent")
            return await judge(prompt, system)
        try:
            await standing.read(store._facts, store.journal_entries(), None, ask, heard=state.all_heard().get("one", ()),
                                hear=state.hear)
            break
        except RuntimeError:
            stood += kept(store)
    else:
        pytest.fail("it never finished")
    assert stood == [] and kept(store) == []  # all came before ASK
    state.mark("one", now)
    assert "one" not in state.all_heard() and state.through("one") == now


@pytest.mark.parametrize("fails", [RuntimeError, asyncio.CancelledError])
async def test_a_replacement_nobody_confirmed_still_ends_what_it_replaces(tmp_path, fails):
    """The day's last call sorted it; its chat may never be opened again."""
    store, now, newer = SkillStore(tmp_path), time.time(), "From now on use Sonnet for reviews."
    await give(store, REVIEWS, at=now - 100)
    judge = Judge(sorts={newer: "GIVES"}, compares={newer: "GONE"}, confirms={newer: "YES\nLASTS: From now on\nMODELS: Sonnet\nPROJECTS: THIS"})

    async def spent(prompt, system):
        if system == standing.CONFIRM_SYSTEM:
            raise fails
        return await judge(prompt, system)
    with pytest.raises(fails):
        await hears(store, owner(newer, now), judge=spent)
    assert kept(store) == []
    judge.compares[newer] = "GONE"
    later = Judge(**{k: {newer: v} for k, v in (("sorts", "GIVES"), ("confirms", judge.confirms[newer]))})
    await hears(store, owner(newer, now), judge=later)  # read again
    assert [g["models"] for g in standing.routes(store._facts, None) if g["text"] == newer] == [["sonnet"]]


async def test_a_chat_no_model_could_read_is_read_with_the_next_in_its_project(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    await give(store, at=time.time() - 9_000, project="project:a")
    typed(store, ASK, session="lost", project="project:a", user_words_at=time.time() - 8_000)

    async def close_in(session, project, judge=None):
        typed(store, "Hi.", session=session, project=project)
        return await close(store, session, judge)
    first = await close_in("b", "project:a")
    assert not any(ASK in prompt for prompt in first.prompts)  # that chat may still be open
    monkeypatch.setattr(standing, "LEFT_SECONDS", -1)
    other = await close_in("c", "project:b")
    assert not any(ASK in prompt for prompt in other.prompts) and kept(store, "project:a") == [LEAVE]
    await close_in("d", "project:a")
    assert kept(store, "project:a") == []
    assert not any(ASK in prompt for prompt in (await close_in("e", "project:a")).prompts)  # once
    state = reflection.ReflectionState(store.root)
    assert state.through("lost") == 0.0  # its lessons are still to be learned


async def test_a_store_that_cannot_save_leaves_the_chat_unread(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    said(store, "one", LEAVE)
    with monkeypatch.context() as broken:
        broken.setattr(type(store._facts), "merge_grants",
                       lambda *a: (_ for _ in ()).throw(MemoryStorageError("disk full")))
        await close(store, "one")
    assert kept(store) == []
    await close(store, "one")
    assert kept(store) == [LEAVE]


async def test_a_model_that_fails_leaves_the_chat_unread(tmp_path):
    store, now = SkillStore(tmp_path), time.time()
    await give(store, at=now - 100)
    said(store, "one", ASK)

    class Down(Judge):
        async def stream(self, request):
            yield StreamChunk("error", {"message": "overloaded"})
    await close(store, "one", Down())
    store.clear_learner_backoff(learner(store, Judge(), "one").backoff_key())
    await close(store, "one")
    assert kept(store) == []


async def test_what_was_forgotten_while_a_model_read_it_stays_forgotten(tmp_path):
    store = SkillStore(tmp_path)
    said(store, "one", LEAVE)

    class Slow(Judge):
        async def __call__(self, prompt, system):
            if system == standing.CONFIRM_SYSTEM:
                fact = store.save_memory("Synthetic fact", protected=True)
                assert store.delete_memory(fact.id, explicit=True)
            return await super().__call__(prompt, system)
    await close(store, "one", Slow())
    assert store._facts.grants() == {}
    await close(store, "one")
    assert kept(store) == [LEAVE]  # it was about something else


def test_the_journal_line_says_who_sent_it_and_when():
    from fluid.codemode.journal import journal_prompt, journal_steers
    from fluid.events.ops import Steer, UserTurn

    lines = []
    recorder = SimpleNamespace(record_event=lambda kind, text, model=None, **stamps: lines.append(stamps))
    journal_prompt(recorder, UserTurn(content="x", user_words="x", user_words_allow=True, user_words_at=5.0), "x", None)
    journal_prompt(recorder, UserTurn(content="x", user_words="x", accepted_at=6.0), "x", None)  # a host that is not sure
    journal_prompt(recorder, UserTurn(content="x"), "x", None)                                   # no host
    journal_steers(recorder, [Steer(text="x", user_words="x", user_words_allow=True, accepted_at=7.0)], None)
    assert [(line["allows"], line["said_at"]) for line in lines] == [(True, 5.0), (False, 6.0), (True, None), (True, 7.0)]

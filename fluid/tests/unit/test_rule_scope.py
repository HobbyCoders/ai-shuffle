"""Where a learned lesson counts: the project it was learned in, unless the
owner's own words say everywhere."""
from __future__ import annotations

import pytest
from fluid.codemode import SkillStore, Synthesizer, behavior
from fluid.codemode.skills import project_key_for

from .test_fact_contracts import _sync
from .test_rule_dedupe import Reply

HERE, THERE = "project:here", "project:there"
RULE = "When a build fails: read its log before changing code."
AGAIN = "When a build or test fails: read its log before changing code."
SAID = "no, read the log first"
EVERYWHERE = "do that in every project"


def teach(store, project, *tags, said=(f"{SAID}, and {EVERYWHERE}",)):
    """One pass of a chat in ``project``: (changed, errors)."""
    synth, errors = Synthesizer(Reply(), "gpt-5.5", store, project=project), []
    synth._rule_lines()
    entries = [{"kind": "user", "by": "owner", "text": text, "session": f"chat-{project}"} for text in said]
    return synth._apply_rules("".join(tags), entries, errors), errors


def rule(text=RULE, quote=SAID, **attrs) -> str:
    extra = "".join(f' {k}="{v}"' for k, v in attrs.items())
    return f'<rule applies_to="all" quote="{quote}"{extra}>{text}</rule>'


def scopes(store) -> dict[str, str]:
    return {m.text: m.scope for m in store.memories()}


@pytest.mark.parametrize("attrs", [{}, {"scope": "global"}, {"everywhere": "in all projects"}])
def test_a_lesson_counts_where_it_was_learned_whatever_the_model_claims(tmp_path, attrs):
    store = SkillStore(tmp_path)
    changed, errors = teach(store, HERE, rule(**attrs))
    assert changed and not errors
    assert scopes(store) == {RULE: HERE}
    assert behavior.render_section(store.memories(), project=THERE) is None
    assert RULE in behavior.render_section(store.memories(), project=HERE)


@pytest.mark.parametrize("said, words, everywhere", [
    # Closing the lesson's own sentence, or opening it.
    ("no, read the log first, and do that in every project", "in every project", True),
    ("read the log first in every project, not just this one", "in every project", True),
    ("read the log first in every project I work on with you, please.", "every project I work on", True),
    ("read the log first no matter which project it is", "no matter which project", True),
    ("The header is off.\n\nread the log first in every repo", "in every repo", True),
    ("In all of my repos, read the log first.", "in all of my repos", True),
    ("No, in every project: read the log first, then change code.", "in every project", True),
    # In a sentence that says nothing else.
    ("You guessed, read the log first. Do that in every project.", "in every project", True),
    ("Don't guess, read the log first. Do that in every project.", "in every project", False),
    ("read the log first\n\nDo that in every project please.", "in every project", True),
    ("read the log first. I want this for all my projects from now on!", "for all my projects", True),
    # About another instruction, or maybe so.
    ("read the log first. Keep replies short in every project.", "in every project", False),
    ("read the log first. Don't guess. In every project", "In every project", False),
    ("read the log first for the dashboard, and run tests in every project.", "in every project", False),
    ("read the log first for the dashboard and run tests in every project.", "in every project", False),
    ("read the log first for the dashboard\nRun tests in every project.", "in every project", False),
    ("read the log first for the dashboard - run tests in every project.", "in every project", False),
    ("read the log first for the dashboard like you did in every project", "in every project", False),
    ("Run the tests. Do that in every project. Then read the log first.", "in every project", False),
    ("Run the tests. Do that in every project.\nread the log first", "in every project", False),
    ("read the log first. Is this in every project?", "in every project", False),
    ("read the log first. is this in every project", "in every project", False),
    # Not words about every project, or not surely.
    ("read the log first, always", "always", False),
    ("read the log first, no matter which worker builds it", "no matter which worker", False),
    ("read the log first in all these projects", "in all these projects", False),
    ("read the log first. Do that everywhere.", "everywhere", False),
    ("read the log first in every chat", "in every chat", False),
    ("whatever you're working on, read the log first", "whatever you're working on", False),
    # Limited to this one or to some.
    ("read the log first in every chat in this project", "every chat in this project", False),
    ("read the log first in every chat for the website.", "in every chat", False),
    ("for this repo, read the log first in every project", "in every project", False),
    ("read the log first here, not in every project", "in every project", False),
    ("read the log first in every project that uses pnpm", "in every project", False),
    ("read the log first in every repo we deploy to Vercel.", "in every repo", False),
    ("In every repo we deploy to Vercel, read the log first.", "in every repo", False),
    ("read the log first in every project where we have a staging server.", "in every project", False),
    ("read the log first in every project I have on the server", "in every project", False),
    ("read the log first in every project, except the website", "in every project", False),
    ("read the log first in every project\nexcept the website", "in every project", False),
    ("read the log first in every project. Not the website though.", "in every project", False),
    ("read the log first in every project. This repo is different.", "in every project", False),
    ("read the log first in every project. The website is an exception.", "in every project", False),
    ("read the log first in every project.\nThe website is an exception.", "in every project", False),
    ("read the log first in every project. Actually, only for the website.", "in every project", False),
    ("read the log first in every project\nwe deploy to Vercel.", "in every project", False),
    ("except for the website, read the log first in every project", "in every project", False),
    ("In every project, read the log first, but not on the website.", "in every project", False),
    ("In every project, read the log first\n- not on the website though.", "In every project", False),
    ("In every project, read the log first - not on the website though.", "In every project", False),
    ("In every project, read the log first not on the website though", "In every project", False),
    ("read the log first, not on the website. Do that in every project.", "in every project", False),
    ("No, the website is the only exception to this rule:\nread the log first in every project.", "in every project", False),
    ("No, the website is an exception.\n\nread the log first in every project.", "in every project", False),
    ("No, not the website:\nread the log first in every project.", "in every project", False),
    ("read the log first except on the website. Do that in every project.", "in every project", False),
    # More to come, which may take it back.
    ("read the log first in every project.\nActually, not the website.", "in every project", False),
    ("read the log first in every project.\nActually, just the ones we deploy.", "in every project", False),
    ("read the log first in every project.\n\nThe website stays as it is.", "in every project", False),
    # Negated or asked.
    ("no need to read the log first in every project.", "in every project", False),
    ("read the log first here. Don't do it in any other project", "any other project", False),
    ("read the log first for the dashboard, not in any repo you happen to open.", "in any repo", False),
    ("read the log first for the dashboard, no need to do that in every project.", "in every project", False),
    ("read the log first for the dashboard no need to do that in every project", "in every project", False),
    ("read the log first, I don't want that in all projects", "in all projects", False),
    ("read the log first, I dont want that in all projects", "in all projects", False),
    ("read the log first. Not in every project.", "in every project", False),
    ("read the log first in every project?", "in every project", False),
])
def test_only_words_that_say_every_project_make_a_lesson_count_everywhere(tmp_path, said, words, everywhere):
    store = SkillStore(tmp_path)
    teach(store, HERE, rule(quote="read the log first", everywhere=words), said=[said])
    assert scopes(store) == {RULE: "global" if everywhere else HERE}


@pytest.mark.parametrize("gap", [" ", "\n", "\n\n", "\n- "])
@pytest.mark.parametrize("exception", [
    "the website is the only exception to this rule:", "the website is not covered by this rule:", "not the website:",
    "don't do this on the website:", "the website isn't part of this.", "never on the website.", "skip the website.",
    "no pnpm on the website.", "pnpm on the website is a hard no.", "on the website it's a no, as I said.", "pnpm on the website; no.",
    "stop using pnpm on the website.", "stop using pnpm, not on the website.",
    "stop applying the pnpm rule to the website.", "stop switching the website to pnpm.", "stop changing website-two.",
    "stop asking me in Sandbox.", "stop sending me Atlas builds.", "stop sending me Atlas.",
    "stop using pnpm; it breaks the website.", "stop switching\nthe website to pnpm.",
    "the website can keep npm. For the rest:", "the website is exempt.", "this repo is different.", "the website stays as it is though."])
def test_an_exception_keeps_a_lesson_in_its_project_wherever_it_stands(exception, gap):
    plain, opened = "use pnpm in every project.", "in every project, use pnpm."
    apart = f"use pnpm.{gap}do that in every project."
    for lesson in (plain, opened, apart):
        for said in (f"No, {exception}{gap}{lesson}", f"No.{gap}{exception}{gap}{lesson}", f"{lesson}{gap}{exception}",
                     f"{exception}{gap}You used npm again.{gap}{lesson}"):
            for quote in ("use pnpm", lesson, said):
                entry = {"kind": "user", "by": "owner", "text": said}
                assert not behavior.said_everywhere("in every project", quote, [entry]), (said, quote)
    for said in (f"No, you used npm again.{gap}{plain}", f"no you used npm again.{gap}{apart}", f"No.{gap}{opened}",
                 f"Stop guessing.{gap}{plain}", f"Stop giving me essays.{gap}{opened}", f"Stop giving me such long essays!{gap}{plain}", f"No, stop using npm.{gap}{apart}"):
        assert behavior.said_everywhere("in every project", "use pnpm", [{"kind": "user", "by": "owner", "text": said}]), said


@pytest.mark.parametrize("said, quote, everywhere", [
    # The sentence that says it, all of it or the instruction in it.
    ("Too long. In every project, lead with the answer, then details.", "In every project, lead with the answer, then details.", True),
    ("Too long. In every project, lead with the answer, then details.", "lead with the answer", True),
    ("No, lead with the answer. Do that in every project please.", "Do that in every project please.", True),
    ("No, lead with the answer. Do that in every project please.", "lead with the answer. Do that in every project", True),
    ("Lead with the answer in every project.", "Lead with the answer in every project.", True),
    ("In every project, don't push to main.", "don't push to main", True),
    ("No, never push to main. I want that in every project.", "never push to main", True),
    ("No, don't use pnpm on the website, run tests before committing. Do that in every project.", "don't use pnpm on the website", False),
    ("No, never push to main. I want that in every project.", "never push to main. I want that in every project.", True),
    # More than that sentence, or less than the instruction: it may be about the rest.
    ("Use pnpm for the dashboard. In every project, run the tests.", "Use pnpm for the dashboard. In every project, run the tests.", False),
    ("Use pnpm for the dashboard. Run the tests in every project.", "Use pnpm for the dashboard. Run the tests in every project.", False),
    ("Use pnpm for the dashboard, and run the tests in every project.", "Use pnpm for the dashboard, and run the tests in every project.", False),
    ("Use pnpm for the dashboard in every project", "Use pnpm", False),
    ("No. Use pnpm in every project.", "No.", False),
    ("No. In every project, use pnpm.", "No.", False),
    ("No, use pnpm\nrun the tests in every project.", "use pnpm run the tests in every project.", False),
])
def test_the_lesson_is_the_one_the_words_speak_of(tmp_path, said, quote, everywhere):
    words = "In every project" if "In every" in said else "in every project"
    assert behavior.said_everywhere(words, quote, [{"kind": "user", "by": "owner", "text": said}]) is everywhere


def test_words_about_every_project_in_another_message_say_nothing_of_this_lesson(tmp_path):
    store = SkillStore(tmp_path)
    teach(store, HERE, rule(everywhere=EVERYWHERE), said=[SAID, f"short replies, {EVERYWHERE}"])
    assert scopes(store) == {RULE: HERE}


@pytest.mark.parametrize("attrs", [{}, {"scope": "project"}])
@pytest.mark.parametrize("project", [None, "a folder", "legacy:unassigned"])
def test_a_chat_in_no_project_has_nowhere_narrower(tmp_path, project, attrs):
    store = SkillStore(tmp_path)
    teach(store, project_key_for(tmp_path) if project == "a folder" else project, rule(**attrs))
    assert scopes(store) == {RULE: "global"}


@pytest.mark.parametrize("address", ["id", "replaces", None])
def test_the_owner_can_widen_a_lesson_later(tmp_path, address):
    store = SkillStore(tmp_path)
    teach(store, HERE, rule())
    (first,) = store.memories()
    tag = rule(AGAIN, everywhere=EVERYWHERE, **{address: first.id}) if address else rule(everywhere=EVERYWHERE)
    changed, errors = teach(store, HERE, tag)
    assert changed == [f"rule:{first.id}"] and not errors
    assert scopes(store) == {AGAIN if address else RULE: "global"}


def test_rewriting_or_replacing_a_rule_that_counts_everywhere_keeps_it_there(tmp_path):
    store = SkillStore(tmp_path)
    teach(store, HERE, rule(everywhere=EVERYWHERE))
    (first,) = store.memories()
    teach(store, HERE, rule(AGAIN, id=first.id))
    assert scopes(store) == {AGAIN: "global"}
    teach(store, HERE, rule(RULE, replaces=first.id))
    teach(store, HERE, rule(RULE))
    assert scopes(store) == {RULE: "global"}


def test_a_learner_sees_and_changes_nothing_of_another_project(tmp_path):
    store = SkillStore(tmp_path)
    teach(store, HERE, rule())
    (first,) = store.memories()
    assert not any("read its log" in line for line in Synthesizer(Reply(), "gpt-5.5", store, project=THERE)._rule_lines())
    teach(store, THERE, rule(AGAIN, id=first.id), rule(AGAIN, replaces=first.id))
    assert scopes(store) == {RULE: HERE, AGAIN: THERE}


def test_one_projects_lessons_take_no_room_from_anothers(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    teach(a, THERE, rule())
    for n in range(behavior.MAX_LEARNED_RULES + 2):
        teach(a, HERE, rule(f"When step {n} fails: stop there."))
    _sync(a, b)
    for store in (a, b):
        held = [m.scope for m in store.memories()]
        assert held.count(HERE) == behavior.MAX_LEARNED_RULES and held.count(THERE) == 1


def test_room_is_made_only_after_every_lesson_of_a_pass_is_saved(tmp_path, monkeypatch):
    monkeypatch.setattr(behavior, "MAX_LEARNED_RULES", 24)  # so the learner is shown every rule
    store = SkillStore(tmp_path)
    teach(store, HERE, rule())
    (oldest,) = store.memories()
    for n in range(behavior.MAX_LEARNED_RULES - 1):
        teach(store, HERE, rule(f"When step {n} fails: stop there."))
    changed, errors = teach(store, HERE, rule("When all fails: ask."), rule(AGAIN, id=oldest.id))
    assert not errors and f"rule:{oldest.id}" in changed
    assert {AGAIN, "When all fails: ask."} <= set(scopes(store))
    assert len(store.memories()) == behavior.MAX_LEARNED_RULES


@pytest.mark.memory_reflection
async def test_a_preference_does_not_push_out_a_rule_the_same_chat_taught_again(tmp_path):
    store = SkillStore(tmp_path)
    teach(store, HERE, rule())
    (oldest,) = store.memories()
    for n in range(behavior.MAX_LEARNED_RULES - 1):
        teach(store, HERE, rule(f"When step {n} fails: stop there."))
    store.journal_context(session_id="ses_p", project=HERE)
    for kind, said in [("user", "Build it."), ("assistant", "It failed."), ("user", f"{SAID}. I prefer one line.")]:
        store.journal_append({"kind": kind, "text": said, "by": "owner"})
    provider = Reply(lambda prompt: rule(id=oldest.id) + (
        '<fact kind="owner_preference" quote="I prefer one line" when="When reporting">Reply in one line.</fact>'))
    await Synthesizer(provider, "gpt-test", store, session_id="ses_p", own_session="ses_p").drain()
    assert {RULE, "When reporting: Reply in one line."} <= set(scopes(store))
    assert len(store.memories()) == behavior.MAX_LEARNED_RULES


@pytest.mark.memory_reflection
@pytest.mark.parametrize("said, everywhere, counts_in", [
    ("I prefer one-line replies in every repo.", "in every repo", "global"),
    ("I prefer one-line replies in every repo we deploy to Vercel.", "in every repo", HERE),
    ("I prefer one-line replies in every chat for the website.", "in every chat", HERE),
    ("I prefer one-line replies in every project where we have a staging server.", "in every project", HERE),
    ("I prefer one-line replies for the dashboard, not in any repo you happen to open.", "in any repo", HERE),
    ("I prefer one-line replies for the dashboard, no need to do that in every project.", "in every project", HERE),
    ("I prefer one-line replies in every project. The website is an exception.", "in every project", HERE),
])
async def test_a_preference_for_some_projects_stays_in_this_one(tmp_path, said, everywhere, counts_in):
    store = SkillStore(tmp_path)
    store.journal_context(session_id="ses_p", project=HERE)
    for kind, text in [("user", "Check it."), ("assistant", "Done, see the long log below."), ("user", said)]:
        store.journal_append({"kind": kind, "text": text, "by": "owner"})
    provider = Reply(lambda prompt: ('<fact kind="owner_preference" quote="I prefer one-line replies" '
                                     f'when="When replying" everywhere="{everywhere}">Reply in one line.</fact>'))
    await Synthesizer(provider, "gpt-test", store, session_id="ses_p", own_session="ses_p").drain()
    assert list(scopes(store).values()) == [counts_in]


@pytest.mark.parametrize("full", [True, False])
@pytest.mark.parametrize("how", ["archived for room", "deleted", "deleted by the learner"])
def test_a_rule_that_goes_gives_back_the_one_it_replaced_only_where_there_is_room(tmp_path, how, full):
    store = SkillStore(tmp_path)
    teach(store, HERE, rule("When a step fails: wait."))
    (folded,) = store.memories()
    teach(store, HERE, rule())
    keeper = next(m for m in store.memories() if m.text == RULE)
    assert store.propose_memory_supersession(folded.id, keeper.id, old_revision=folded.revision,
                                             new_revision=keeper.revision, merged_rule=True)
    teach(store, HERE, rule(everywhere=EVERYWHERE))  # the keeper now counts everywhere
    for n in range(behavior.MAX_LEARNED_RULES - (0 if full else 1)):
        teach(store, HERE, rule(f"When step {n} fails: stop there."))
    if how == "archived for room":
        for n in range(behavior.MAX_LEARNED_RULES):
            teach(store, None, rule(f"When check {n} fails: stop there."))
    else:
        keeper = next(m for m in store.memories() if m.text == RULE)
        assert store.delete_memory(keeper.id, explicit=how == "deleted", expected_revision=keeper.revision)
    held = scopes(store)
    assert RULE not in held and ("When a step fails: wait." in held) is not full
    assert list(held.values()).count(HERE) == behavior.MAX_LEARNED_RULES


def test_two_workers_that_replaced_one_rule_apart_agree_on_what_replaced_it(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    first, second, folded = "When a build fails: stop.", "When a test fails: stop.", "When a step fails: wait."
    teach(a, HERE, rule(first), rule(second), rule(folded))
    for n in range(behavior.MAX_LEARNED_RULES - 3):
        teach(a, HERE, rule(f"When step {n} fails: stop there."))
    _sync(a, b)

    def fold(store, into):
        by_text = {m.text: m for m in store.memories()}
        old, keeper = by_text[folded], by_text[into]
        assert store.propose_memory_supersession(old.id, keeper.id, old_revision=old.revision,
                                                 new_revision=keeper.revision, merged_rule=True)
        return keeper.id

    gone = fold(a, first)
    teach(a, HERE, rule("When one more fails: stop there."))
    store_rule = next(m for m in a.memories() if m.id == gone)
    a.save_memory(first, memory_id=gone, expected_revision=store_rule.revision, scope="global", provenance="user",
                  durable=True, key=store_rule.key)
    teach(a, HERE, rule("When another one fails: stop there."))
    assert a.delete_memory(gone, explicit=True)  # its project is full: nothing comes back
    fold(b, second)
    from_a, from_b = a._facts.export(), b._facts.export()
    a._facts.merge(from_b)
    b._facts.merge(from_a)
    for _ in range(2):
        _sync(a, b)

    def archived(store):
        return [(e.get("superseded_by"), e.get("retired_reason")) for e in store._facts.snapshot()["archived"]
                if e["text"] == folded]

    assert archived(a) == archived(b) and len(archived(a)) == 1
    assert scopes(a) == scopes(b)


@pytest.mark.parametrize("who", ["the owner", "the learner"])
def test_a_wording_he_corrected_stays_gone_after_another_worker_folded_its_copy(tmp_path, who):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    npm, pnpm = "When installing dependencies: use npm.", "When installing dependencies: use pnpm."
    for store in (a, b):
        teach(store, HERE, rule(npm))
    _sync(a, b)
    older, copy = sorted(b.memories(), key=lambda m: (m.created_at, m.id))
    assert b.propose_memory_supersession(copy.id, older.id, old_revision=copy.revision,
                                         new_revision=older.revision, merged_rule=True)
    kept = next(m for m in a.memories() if (m.created_at, m.text) == (older.created_at, npm))
    a.save_memory(pnpm, memory_id=kept.id, expected_revision=kept.revision, scope=HERE, provenance="user",
                  key=kept.key, **({"protected": True} if who == "the owner" else {"durable": True}))
    _sync(a, b)
    assert scopes(a) == scopes(b) == {pnpm: HERE}
    (left,) = a.memories()
    assert a.delete_memory(left.id, explicit=True, expected_revision=left.revision)
    for _ in range(3):
        _sync(a, b)
        assert scopes(a) == scopes(b) == {}


def test_every_worker_learns_that_a_lesson_counts_everywhere(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    teach(a, HERE, rule())
    _sync(a, b)
    teach(a, HERE, rule(everywhere=EVERYWHERE))
    _sync(a, b)
    assert scopes(a) == scopes(b) == {RULE: "global"}


def test_a_rule_never_moves_onto_one_that_already_counts_there(tmp_path):
    store = SkillStore(tmp_path)
    key = behavior.rule_key("all", RULE)
    here = store.save_memory(RULE, scope=HERE, provenance="user", durable=True, key=key)
    store.save_memory("When a build fails: ask for its log.", scope="global", provenance="user", protected=True, key=key)
    with pytest.raises(ValueError, match="already holds"):
        store.save_memory(RULE, memory_id=here.id, expected_revision=here.revision, scope="global",
                          provenance="user", durable=True, key=key, automatic=True)
    assert scopes(store) == {RULE: HERE, "When a build fails: ask for its log.": "global"}


@pytest.mark.memory_reflection
@pytest.mark.parametrize("text", ["Reply in one line.", "Reply in one line, no need to ask."])  # the second is saved nowhere
@pytest.mark.parametrize("scope", ["global", "project"])
@pytest.mark.parametrize("project, everywhere, counts_in", [
    (HERE, "", HERE), (HERE, "in every project", "global"), (HERE, "always", HERE), ("home-me-Downloads", "", "global")])
async def test_a_preference_from_a_closed_chat_counts_where_it_was_said(tmp_path, project, everywhere, counts_in, text, scope):
    store = SkillStore(tmp_path)
    store.journal_context(session_id="ses_p", project=project)
    for kind, said in [("user", "Check the deploy."), ("assistant", "Deployed; logs attached below."),
                       ("user", "No, I always prefer one-line status replies, in every project.")]:
        store.journal_append({"kind": kind, "text": said, "by": "owner"})
    provider = Reply(lambda prompt: (
        f'<fact kind="owner_preference" scope="{scope}" quote="prefer one-line status replies" '
        f'when="When reporting status" everywhere="{everywhere}">{text}</fact>'))
    await Synthesizer(provider, "gpt-test", store, session_id="ses_p", own_session="ses_p").drain()
    assert scopes(store) == ({} if "ask" in text else {f"When reporting status: {text}": counts_in})


@pytest.mark.memory_reflection
@pytest.mark.parametrize("everywhere, counts_in", [("", HERE), ("in every project", "global")])
async def test_a_preference_too_long_for_a_rule_counts_in_the_same_place(tmp_path, everywhere, counts_in):
    store = SkillStore(tmp_path)
    store.journal_context(session_id="ses_p", project=HERE)
    for kind, said in [("user", "Check the deploy."), ("assistant", "Deployed."),
                       ("user", "No, I prefer full status replies, in every project.")]:
        store.journal_append({"kind": kind, "text": said, "by": "owner"})
    text = "The owner wants a status reply to name " + ", ".join(f"part {n} of the work" for n in range(18)) + "."
    provider = Reply(lambda prompt: (
        f'<fact kind="owner_preference" quote="I prefer full status replies" everywhere="{everywhere}">{text}</fact>'))
    await Synthesizer(provider, "gpt-test", store, session_id="ses_p", own_session="ses_p").drain()
    (fact,) = store.memories()
    assert not behavior.is_rule_key(fact.key) and fact.scope == counts_in

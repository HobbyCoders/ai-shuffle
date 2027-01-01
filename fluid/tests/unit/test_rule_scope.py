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
    # In the lesson's own sentence.
    ("no, read the log first, and do that in every project", "in every project", True),
    ("In all of my repos, read the log first.", "in all of my repos", True),
    ("read the log first in every project, not just this one", "in every project", True),
    ("read the log first in every project I work on with you", "every project I work on", True),
    ("read the log first, whatever you're working on", "whatever you're working on", True),
    ("read the log first no matter which project it is", "no matter which project", True),
    ("read the log first for every chat", "for every chat", True),
    ("never skip it, read the log first in any project", "in any project", True),
    ("read the log first, everywhere please", "everywhere please", True),
    ("read the log first in every project. Don't use pnpm in every project", "in every project", True),
    # In a sentence of its own.
    ("read the log first. Don't guess. In every project", "In every project", True),
    ("read the log first\n\nDo that in every project please.", "in every project", True),
    ("read the log first. I want this everywhere!", "everywhere", True),
    # In a sentence about something else.
    ("read the log first. Keep replies short in every project.", "in every project", False),
    ("read the log first. There are warnings everywhere.", "everywhere", False),
    ("you left warnings everywhere, read the log first", "everywhere", False),
    # Not words about every project.
    ("read the log first, always", "always", False),
    ("read the log first, no matter which worker builds it", "no matter which worker", False),
    ("read the log first on every page", "on every page", False),
    ("read the log first in all these projects", "in all these projects", False),
    # Limited to this one or to some.
    ("read the log first in every chat in this project", "every chat in this project", False),
    ("for this repo, read the log first in every chat", "in every chat", False),
    ("read the log first here, not in every project", "in every project", False),
    ("read the log first in every project that uses pnpm", "in every project", False),
    ("read the log first in every project, except the website", "in every project", False),
    ("read the log first in every project\nexcept the website", "in every project", False),
    ("read the log first in every project. Not the website though.", "in every project", False),
    ("read the log first everywhere except the website", "everywhere", False),
    # Negated or asked.
    ("read the log first here. Don't do it in any other project", "any other project", False),
    ("read the log first, I don't want that in all projects", "in all projects", False),
    ("read the log first, I dont want that in all projects", "in all projects", False),
    ("read the log first. Not in every project.", "in every project", False),
    ("read the log first in every project?", "in every project", False),
])
def test_only_words_that_say_every_project_make_a_lesson_count_everywhere(tmp_path, said, words, everywhere):
    store = SkillStore(tmp_path)
    teach(store, HERE, rule(quote="read the log first", everywhere=words), said=[said])
    assert scopes(store) == {RULE: "global" if everywhere else HERE}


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


def test_room_is_made_only_after_every_lesson_of_a_pass_is_saved(tmp_path):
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

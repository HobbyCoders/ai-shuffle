"""Where a learned lesson counts: the project it was learned in, unless the
owner's own words say everywhere or a second project teaches it again."""
from __future__ import annotations

import pytest
from fluid.codemode import SkillStore, Synthesizer, behavior

from .test_fact_contracts import _sync
from .test_rule_dedupe import Reply

HERE, THERE = "project:here", "project:there"
RULE = "When a build fails: read its log before changing code."
SAID = "no, read the log first"
EVERYWHERE = "do that in every project"


def learner(store, project) -> Synthesizer:
    return Synthesizer(Reply(), "gpt-5.5", store, project=project)


def teach(store, project, tag, said=f"{SAID}, and {EVERYWHERE}"):
    """One pass of a chat in ``project``: (changed, errors)."""
    synth, errors = learner(store, project), []
    synth._rule_lines()
    entries = [{"kind": "user", "by": "owner", "text": said, "session": f"chat-{project}"}]
    return synth._apply_rules(tag, entries, errors), errors


def rule(text=RULE, **attrs) -> str:
    extra = "".join(f' {k}="{v}"' for k, v in attrs.items())
    return f'<rule applies_to="all" quote="{SAID}"{extra}>{text}</rule>'


def scopes(store) -> dict[str, str]:
    return {m.text: m.scope for m in store.memories()}


@pytest.mark.parametrize("attrs", [{}, {"scope": "global"}, {"everywhere": "it holds everywhere"}])
def test_a_lesson_counts_where_it_was_learned_whatever_the_model_claims(tmp_path, attrs):
    store = SkillStore(tmp_path)
    changed, errors = teach(store, HERE, rule(**attrs))
    assert changed and not errors
    assert scopes(store) == {RULE: HERE}
    assert behavior.render_section(store.memories(), project=THERE) is None
    assert RULE in behavior.render_section(store.memories(), project=HERE)


def test_the_owners_own_words_make_a_lesson_count_everywhere(tmp_path):
    store = SkillStore(tmp_path)
    teach(store, HERE, rule(everywhere=EVERYWHERE))
    assert scopes(store) == {RULE: "global"}


def test_a_chat_in_no_project_has_nowhere_narrower(tmp_path):
    store = SkillStore(tmp_path)
    teach(store, None, rule())
    assert scopes(store) == {RULE: "global"}


@pytest.mark.parametrize("by_id", [True, False])
def test_a_second_project_teaching_it_makes_it_count_everywhere(tmp_path, by_id):
    store = SkillStore(tmp_path)
    teach(store, HERE, rule())
    (first,) = store.memories()
    assert any(RULE in line for line in learner(store, THERE)._rule_lines())
    tag = rule("When anything breaks: give up.", id=first.id) if by_id else rule()
    changed, errors = teach(store, THERE, tag)
    assert changed == [f"rule:{first.id}"] and not errors
    assert scopes(store) == {RULE: "global"}  # in its own words, and once


def test_the_same_project_teaching_it_again_changes_nothing(tmp_path):
    store = SkillStore(tmp_path)
    teach(store, HERE, rule())
    teach(store, HERE, rule())
    assert scopes(store) == {RULE: HERE}


async def test_another_projects_rule_cannot_be_deleted_or_folded_from_here(tmp_path):
    store = SkillStore(tmp_path)
    teach(store, HERE, rule())
    (first,) = store.memories()
    synth = learner(store, THERE)
    synth._rule_lines()
    await synth._apply(f'<delete-memory id="{first.id}"/>', [])
    assert scopes(store) == {RULE: HERE}
    other = "When a test fails: run it alone."
    teach(store, THERE, rule(other, replaces=first.id))
    assert scopes(store) == {RULE: HERE, other: THERE}


def test_a_rule_the_owner_kept_in_one_project_stays_there(tmp_path):
    store = SkillStore(tmp_path)
    store.save_memory(RULE, scope=HERE, provenance="user", protected=True, key=behavior.rule_key("all", RULE))
    teach(store, THERE, rule())
    assert sorted(m.scope for m in store.memories()) == [HERE, THERE]


def test_rewriting_or_replacing_a_rule_that_counts_everywhere_keeps_it_there(tmp_path):
    store = SkillStore(tmp_path)
    teach(store, HERE, rule(everywhere=EVERYWHERE))
    (first,) = store.memories()
    again = "When a build or test fails: read its log before changing code."
    teach(store, HERE, rule(again, id=first.id))
    assert scopes(store) == {again: "global"}
    teach(store, HERE, rule(RULE, replaces=first.id))
    assert scopes(store) == {RULE: "global"}


@pytest.mark.memory_reflection
@pytest.mark.parametrize("everywhere, counts_in", [("", HERE), ("in every project", "global"), ("always", HERE)])
async def test_a_preference_from_a_closed_chat_counts_where_it_was_said(tmp_path, everywhere, counts_in):
    store = SkillStore(tmp_path)
    store.journal_context(session_id="ses_p", project=HERE)
    for kind, text in [("user", "Check the deploy."), ("assistant", "Deployed; logs attached below."),
                       ("user", "No, I prefer one-line status replies, in every project.")]:
        store.journal_append({"kind": kind, "text": text, "by": "owner"})
    provider = Reply(lambda prompt: (
        '<fact kind="owner_preference" scope="global" quote="I prefer one-line status replies" '
        f'when="When reporting status" everywhere="{everywhere}">Reply in one line.</fact>'))
    await Synthesizer(provider, "gpt-test", store, session_id="ses_p", own_session="ses_p").drain()
    assert scopes(store) == {"When reporting status: Reply in one line.": counts_in}


@pytest.mark.parametrize("both", [False, True])
def test_every_worker_learns_that_a_lesson_counts_everywhere(tmp_path, both):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    teach(a, HERE, rule())
    _sync(a, b)
    teach(a, THERE, rule())
    if both:  # a third project taught it on the other worker meanwhile
        teach(b, "project:third", rule())
    _sync(a, b)
    assert scopes(a) == scopes(b) == {RULE: "global"}
    assert len(a.memories()) == len(b.memories()) == 1


def test_a_rule_never_moves_onto_one_that_already_counts_there(tmp_path):
    store = SkillStore(tmp_path)
    key = behavior.rule_key("all", RULE)
    here = store.save_memory(RULE, scope=HERE, provenance="user", durable=True, key=key)
    store.save_memory("When a build fails: ask for its log.", scope="global", provenance="user", protected=True, key=key)
    with pytest.raises(ValueError, match="already holds"):
        store.save_memory(RULE, memory_id=here.id, expected_revision=here.revision, scope="global",
                          provenance="user", durable=True, key=key, automatic=True)
    assert scopes(store) == {RULE: HERE, "When a build fails: ask for its log.": "global"}

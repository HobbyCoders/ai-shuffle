"""Near-duplicate behaviour rules: the learner updates a rule instead of
adding a copy, and a one-time merge folds the copies a store already holds.

The rule texts are paraphrases of a real duplicate set (six variants of one
review rule, two of one notification rule), all sent in every prompt before
this change."""
from __future__ import annotations

import re

import pytest
from fluid.codemode import SkillStore, Synthesizer, behavior, facts
from fluid.codemode import continual as continual_mod
from fluid.providers.base import StreamChunk

from .test_learner_coverage import NoChanges, rows

OWNER_WHEN = "When working with the owner (learned behaviour rule)"

# Six learned variants of one rule, each a separate row before this change.
REVIEW = [
    "When a later review round is scoped to a diff: assess only that diff and defects it introduces; "
    "do not reopen earlier resolved or declined findings.",
    "When the owner explicitly scopes a review to a diff: assess only the named findings and defects "
    "that diff introduces.",
    "When the user limits a review to one commit diff and a named finding: assess only that finding "
    "and defects the diff introduces; do not reopen resolved items.",
    "When the user limits an extra review round to one change: review only that change and do not "
    "reopen earlier resolved or declined findings.",
    "When a review round is limited to a diff: check only that diff and do not reopen findings "
    "already resolved.",
    "When the owner scopes a follow-up review to named findings: assess only those findings and do "
    "not reopen resolved items.",
]
# Two learned variants with the same situation: merged with no model call.
NOTIFY = [
    "When a completed task notification arrives: inspect the result and any truncated output, finish "
    "requested work that remains outstanding, and otherwise stop with a brief acknowledgement.",
    "When a completed task notification arrives: check whether its outcome is already reflected, "
    "finish any requested outstanding work, and otherwise stop with a brief acknowledgement.",
]
UNRELATED = "When starting a long-running server: confirm the port responds before saying it runs."
OWNER_REVIEW = "When the owner limits a review to one change: review only that change."


class Reply(NoChanges):
    """Answers each call with ``answer(prompt)``; a status in ``fail``
    fails that call number instead."""

    def __init__(self, answer=lambda prompt: "NO_CHANGES", fail=()) -> None:
        super().__init__()
        self.answer = answer
        self.fail = set(fail)

    async def stream(self, request):
        prompt = request.messages[0].content[0].text
        self.prompts.append(prompt)
        yield StreamChunk("message_start", {"usage": {"input_tokens": 100}})
        if len(self.prompts) in self.fail:
            yield StreamChunk("error", {"status": 500, "message": "upstream failed"})
            return
        yield StreamChunk("text_delta", {"text": self.answer(prompt)})
        yield StreamChunk("usage", {"usage": {"output_tokens": 20}, "stop_reason": "end_turn"})


def merge_reviews(prompt: str, extra: str = "") -> str:
    """What a model answers for the review set: keep the first variant, by
    text, so every worker's answer names its own copies' ids."""
    listed = dict((text, rid) for rid, text in re.findall(r"^\[(\S+)\] (.+)$", prompt, re.M))
    if REVIEW[0] not in listed:
        return "NO_CHANGES"
    others = " ".join(listed[t] for t in REVIEW[1:] if t in listed)
    return f'<merge-rules keep="{listed[REVIEW[0]]}" replaces="{others} {extra}".strip()/>'.replace(
        '".strip()', '"')


def learned(store, text, applies="all"):
    return store.save_memory(text, provenance="user", durable=True,
                             key=behavior.rule_key(applies, text), when=OWNER_WHEN)


def owner_rule(store, text, applies="all"):
    return store.save_memory(text, provenance="user", protected=True,
                             key=behavior.rule_key(applies, text), when=OWNER_WHEN)


def live_rules(store) -> list:
    return [m for m in store.memories() if behavior.is_rule_key(m.key)]


def archived(store) -> dict[str, dict]:
    return {e["id"]: e for e in store._facts.snapshot()["archived"]}


def seed(store):
    reviews = [learned(store, t) for t in REVIEW]
    notifies = [learned(store, t) for t in NOTIFY]
    return reviews, notifies, learned(store, UNRELATED), owner_rule(store, OWNER_REVIEW)


def synth(store, provider=None, **kw) -> Synthesizer:
    return Synthesizer(provider or Reply(), "gpt-test", store, session_model="gpt-6.2-sol", **kw)


# ─── same_rule ──────────────────────────────────────────────────────────────

def test_same_situation_and_mostly_the_same_action_is_the_same_rule():
    assert behavior.same_rule(*NOTIFY)
    # Articles and user/owner aside, the situation must match word for word.
    assert behavior.same_rule("When the user asks for a PR: open a real PR, never a draft PR.",
                              "When an owner asks for a PR: always open a real PR, not a draft.")


@pytest.mark.parametrize("a, b", [
    # A generic situation many preference rules share: the action decides.
    ("When working with the owner: lead with the result.",
     "When working with the owner: keep status reports short."),
    # The review variants word their situations differently: the model call merges those.
    (REVIEW[0], REVIEW[3]),
    ("No situation here: lead with the result.", "Another one: lead with the result."),
    ("Lead with the result", "Lead with the result"),
])
def test_different_rules_are_not_the_same(a, b):
    assert not behavior.same_rule(a, b)


# ─── the learner's writes ───────────────────────────────────────────────────

ENTRIES = [{"kind": "user", "session": "s1",
            "text": "Review only that diff, and when a task finishes just stop with a short ack."}]


def apply(store, tag):
    learner = synth(store)
    learner._rule_lines()  # the rules a pass lists
    errors: list[str] = []
    return learner._apply_rules(tag, ENTRIES, errors), errors


def test_a_new_rule_that_repeats_a_live_one_rewrites_it(tmp_path):
    store = SkillStore(tmp_path)
    first = learned(store, NOTIFY[0])
    changed, errors = apply(store, f'<rule applies_to="all" quote="stop with a short ack">{NOTIFY[1]}</rule>')
    assert changed == [f"rule:{first.id}"] and not errors
    (rule,) = live_rules(store)
    assert (rule.id, rule.text, rule.revision) == (first.id, NOTIFY[1], first.revision + 1)


def test_a_new_rule_the_owners_own_rule_already_says_is_refused(tmp_path):
    store = SkillStore(tmp_path)
    kept = owner_rule(store, NOTIFY[0])
    changed, errors = apply(store, f'<rule applies_to="all" quote="stop with a short ack">{NOTIFY[1]}</rule>')
    assert changed == [] and behavior.OWNER_SAYS_THIS in errors[0]
    assert [(m.id, m.text, m.revision) for m in live_rules(store)] == [(kept.id, kept.text, kept.revision)]


def test_a_rule_for_other_models_or_a_different_action_is_still_added(tmp_path):
    store = SkillStore(tmp_path)
    learned(store, NOTIFY[0], applies="gpt")
    learned(store, "When working with the owner: lead with the result.")
    changed, errors = apply(store, (
        f'<rule applies_to="all" quote="stop with a short ack">{NOTIFY[1]}</rule>'
        '<rule applies_to="all" quote="Review only that diff">When working with the owner: '
        'keep status reports short.</rule>'))
    assert len(changed) == 2 and not errors and len(live_rules(store)) == 4


def test_replaces_folds_listed_duplicates_into_the_rule_and_archives_them(tmp_path):
    store = SkillStore(tmp_path)
    reviews = [learned(store, t) for t in REVIEW[:3]]
    kept = owner_rule(store, OWNER_REVIEW)
    other_family = learned(store, REVIEW[4], applies="gpt")
    keeper, *folded = reviews
    changed, errors = apply(store, (
        f'<rule id="{keeper.id}" replaces="{folded[0].id} {folded[1].id} {kept.id} {other_family.id}" '
        f'applies_to="all" quote="Review only that diff">{REVIEW[0]}</rule>'))
    assert changed == [f"rule:{keeper.id}", *(f"merged-rule:{m.id}" for m in folded)]
    assert any("kept by the owner" in e for e in errors)
    assert any("same models" in e for e in errors)
    live = {m.id for m in live_rules(store)}
    assert live == {keeper.id, kept.id, other_family.id}
    pointer = facts.global_id(next(e for e in store._facts.snapshot()["entries"] if e["id"] == keeper.id))
    gone = archived(store)
    # Archived, never deleted: each keeps its text and points at the rule it was merged into.
    assert {i: (gone[i]["text"], gone[i]["superseded_by"]) for i in (folded[0].id, folded[1].id)} == {
        folded[0].id: (REVIEW[1], pointer), folded[1].id: (REVIEW[2], pointer)}


def test_a_new_rule_with_replaces_rewrites_the_first_rule_it_names(tmp_path):
    store = SkillStore(tmp_path)
    first, second = learned(store, REVIEW[1]), learned(store, REVIEW[2])
    changed, errors = apply(store, (
        f'<rule replaces="{first.id} {second.id}" applies_to="all" quote="Review only that diff">'
        f'{REVIEW[0]}</rule>'))
    assert changed == [f"rule:{first.id}", f"merged-rule:{second.id}"] and not errors
    assert [(m.id, m.text) for m in live_rules(store)] == [(first.id, REVIEW[0])]


# ─── the one-time merge ─────────────────────────────────────────────────────

async def test_six_review_variants_end_as_one_rule_and_the_owners_rule_is_untouched(tmp_path):
    store = SkillStore(tmp_path)
    reviews, notifies, unrelated, kept = seed(store)
    provider = Reply(lambda prompt: merge_reviews(prompt, extra=kept.id))
    changed = await synth(store, provider).merge_duplicate_rules()

    live = {m.text for m in live_rules(store)}
    assert live == {REVIEW[0], NOTIFY[1], UNRELATED, OWNER_REVIEW}
    assert next(m for m in live_rules(store) if m.id == kept.id).revision == kept.revision
    # One model call, for the rules the deterministic merge left; the owner's rule is not shown.
    (prompt,) = provider.prompts
    assert OWNER_REVIEW not in prompt and NOTIFY[0] not in prompt and REVIEW[0] in prompt
    gone = archived(store)
    review_keeper = facts.global_id(next(e for e in store._facts.snapshot()["entries"]
                                         if e["id"] == reviews[0].id))
    assert {gone[m.id]["superseded_by"] for m in reviews[1:]} == {review_keeper}
    assert gone[notifies[0].id]["text"] == NOTIFY[0]
    assert set(changed) >= {f"merged-rule:{m.id}" for m in [*reviews[1:], notifies[0]]}
    # What was merged is on record, for the owner and for the Learner page's activity.
    record = store.rule_merge()
    assert record["version"] == continual_mod.RULE_MERGE_VERSION
    assert record["merged"] == {reviews[0].id: [m.id for m in reviews[1:]], notifies[1].id: [notifies[0].id]}
    (row,) = [r for r in rows(store) if r["kind"] == continual_mod.RULE_MERGE_KIND]
    assert row["merged"] == record["merged"] and f"rule:{reviews[0].id}" in row["changed"]


async def test_the_merge_runs_once(tmp_path):
    store = SkillStore(tmp_path)
    seed(store)
    await synth(store, Reply(merge_reviews)).merge_duplicate_rules()
    learned(store, "When a later review round is scoped to a diff: assess only that diff.")
    again = Reply(merge_reviews)
    assert await synth(store, again).merge_duplicate_rules() == [] and again.prompts == []


async def test_an_interrupted_merge_finishes_later_without_redoing_its_work(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    reviews, notifies, _, _ = seed(store)
    failing = Reply(merge_reviews, fail={1})
    await synth(store, failing).merge_duplicate_rules()
    # The deterministic merge landed; the failed call leaves the merge to run again later.
    assert notifies[0].id in archived(store) and reviews[1].id not in archived(store)
    record = store.rule_merge()
    assert "version" not in record and record["retry_at"] > 0
    retry = Reply(merge_reviews)
    assert await synth(store, retry).merge_duplicate_rules() == [] and retry.prompts == []  # waits
    store.set_rule_merge({**record, "retry_at": 0})
    await synth(store, retry).merge_duplicate_rules()
    assert {m.text for m in live_rules(store)} == {REVIEW[0], NOTIFY[1], UNRELATED, OWNER_REVIEW}
    # The archived notification rule is not listed or merged a second time.
    assert NOTIFY[0] not in retry.prompts[0]
    assert store.rule_merge()["merged"][notifies[1].id] == [notifies[0].id]


async def test_two_workers_that_both_merge_their_synced_copies_agree(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    seed(a)
    b._facts.merge(a._facts.export())
    await synth(a, Reply(merge_reviews)).merge_duplicate_rules()
    await synth(b, Reply(merge_reviews)).merge_duplicate_rules()
    a._facts.merge(b._facts.export())
    b._facts.merge(a._facts.export())
    for store in (a, b):
        rules = live_rules(store)
        assert sorted(m.text for m in rules) == sorted([REVIEW[0], NOTIFY[1], UNRELATED, OWNER_REVIEW])
        assert not any(m.conflicted for m in rules)


async def test_two_workers_that_kept_each_others_rule_lose_neither(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    first, second = learned(a, REVIEW[0]), learned(a, REVIEW[1])
    b._facts.merge(a._facts.export())
    b_first = next(m.id for m in b.memories() if m.text == REVIEW[0])
    b_second = next(m.id for m in b.memories() if m.text == REVIEW[1])
    await synth(a, Reply(lambda p: f'<merge-rules keep="{first.id}" replaces="{second.id}"/>')
                ).merge_duplicate_rules()
    await synth(b, Reply(lambda p: f'<merge-rules keep="{b_second}" replaces="{b_first}"/>')
                ).merge_duplicate_rules()
    a._facts.merge(b._facts.export())
    assert sorted(m.text for m in live_rules(a)) == sorted(REVIEW[:2])


async def test_no_merge_while_the_learner_is_off(tmp_path):
    store = SkillStore(tmp_path)
    seed(store)
    provider = Reply(merge_reviews)
    assert await synth(store, provider, enabled=False).merge_duplicate_rules() == []
    assert provider.prompts == [] and store.rule_merge() == {} and len(live_rules(store)) == 10


async def test_a_store_without_duplicates_records_the_merge_with_no_call(tmp_path):
    store = SkillStore(tmp_path)
    learned(store, UNRELATED)
    owner_rule(store, OWNER_REVIEW)
    provider = Reply(merge_reviews)
    assert await synth(store, provider).merge_duplicate_rules() == []
    assert provider.prompts == [] and store.rule_merge()["version"] == continual_mod.RULE_MERGE_VERSION


async def test_the_merge_follows_a_chat_reflection(tmp_path, monkeypatch):
    """It runs after the learner's pass when a chat settles."""
    store = SkillStore(tmp_path)
    seed(store)

    async def reflected(_synth):
        return []

    monkeypatch.setattr(continual_mod.reflection, "reflect", reflected)
    changed = await synth(store, Reply(merge_reviews))._reflect_safe()
    assert {m.text for m in live_rules(store)} == {REVIEW[0], NOTIFY[1], UNRELATED, OWNER_REVIEW}
    assert any(c.startswith("merged-rule:") for c in changed)


async def test_a_rule_merge_answer_cannot_cross_groups_or_reuse_a_rule(tmp_path):
    store = SkillStore(tmp_path)
    first, second, third = (learned(store, t) for t in REVIEW[:3])
    gpt = learned(store, REVIEW[3], applies="gpt")
    gpt_two = learned(store, REVIEW[4], applies="gpt")
    answer = (f'<merge-rules keep="{first.id}" replaces="{second.id} {gpt.id}"/>'
              f'<merge-rules keep="{third.id}" replaces="{second.id}"/>'
              f'<merge-rules keep="{gpt_two.id}" replaces="m999"/>')
    await synth(store, Reply(lambda p: answer)).merge_duplicate_rules()
    assert {m.id for m in live_rules(store)} == {first.id, third.id, gpt.id, gpt_two.id}

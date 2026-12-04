"""Near-duplicate behaviour rules: the learner updates a rule instead of
adding a copy, and a one-time merge folds the copies a store already holds.

The rule texts are paraphrases of a real duplicate set (six variants of one
review rule, two of one notification rule), all sent in every prompt before
this change."""
from __future__ import annotations

import asyncio
import re

import pytest
from fluid.codemode import SkillStore, Synthesizer, behavior, facts
from fluid.codemode import continual as continual_mod
from fluid.providers.base import StreamChunk

from .test_learner_coverage import NoChanges, rows

OWNER_WHEN = "When working with the owner (learned behaviour rule)"

# Six learned variants of one rule, each a separate row before this change.
# Their situations are worded differently: the model call merges them.
REVIEW = [
    "When a later review round is scoped to a diff: assess only that diff and defects it introduces; "
    "do not reopen resolved or declined findings.",
    "When the owner scopes a review to a diff: assess only the named findings and defects the diff "
    "introduces.",
    "When the user limits a review to a diff and a named finding: assess only that finding and "
    "defects the diff introduces; do not reopen resolved findings.",
    "When the user limits a later review round to one change: review only that change and do not "
    "reopen resolved or declined findings.",
    "When a review round is limited to a diff: check only that diff and do not reopen resolved "
    "findings.",
    "When the owner scopes a later review to named findings: assess only those findings and do not "
    "reopen resolved findings.",
]
# The one rule a merge writes for them: every word of each, no new ones.
REVIEW_MERGED = (
    "When the owner scopes or limits a later review round to one diff, change or named findings, or a "
    "review is scoped or limited to that: assess, check or review only that diff, change or the named "
    "findings and defects it introduces; do not reopen resolved or declined findings.")
# Two learned variants with the same situation, each with a detail the other
# lacks: neither may be archived into the other as it stands.
NOTIFY = [
    "When a completed task notification arrives: inspect the result and any truncated output, finish "
    "requested work that remains outstanding, and otherwise stop with a brief acknowledgement.",
    "When a completed task notification arrives: check whether its outcome is already reflected, "
    "finish any requested outstanding work, and otherwise stop with a brief acknowledgement.",
]
# The wording a merge gives the kept notification rule: both rules' words.
NOTIFY_MERGED = (
    "When a completed task notification arrives: inspect the result and any truncated output, check "
    "whether its outcome is already reflected, finish requested work that remains outstanding, and "
    "otherwise stop with a brief acknowledgement.")
# A narrower copy NOTIFY[1] says all of: merged with no model call.
NOTIFY_PART = "When a completed task notification arrives: check whether its outcome is already reflected."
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


def listed_ids(prompt: str) -> dict[str, str]:
    return {text: rid for rid, text in re.findall(r"^\[(\S+)\] (.+)$", prompt, re.M)}


def merge_reviews(prompt: str, extra: str = "", review=REVIEW_MERGED, notify=NOTIFY_MERGED) -> str:
    """What a model answers: one wording for the six review variants, one
    for the two notification rules. By text, so every worker's answer names
    its own copies' ids."""
    listed = listed_ids(prompt)
    tags = []
    if REVIEW[0] in listed:
        others = " ".join([*(listed[t] for t in REVIEW[1:] if t in listed), *([extra] if extra else [])])
        tags.append(f'<merge-rules keep="{listed[REVIEW[0]]}" replaces="{others}">{review}</merge-rules>')
    if NOTIFY[0] in listed and NOTIFY[1] in listed:
        tags.append(f'<merge-rules keep="{listed[NOTIFY[1]]}" replaces="{listed[NOTIFY[0]]}">'
                    f'{notify}</merge-rules>')
    return "\n".join(tags) or "NO_CHANGES"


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


def pointer(store, memory_id) -> str:
    snapshot = store._facts.snapshot()
    return facts.global_id(next(e for e in snapshot["entries"] + snapshot["archived"]
                                if e["id"] == memory_id))


FINAL = {REVIEW_MERGED, NOTIFY_MERGED, UNRELATED, OWNER_REVIEW}


def rule_with(store, text):
    return next(m for m in live_rules(store) if m.text == text)


def seed(store):
    reviews = [learned(store, t) for t in REVIEW]
    notifies = [learned(store, t) for t in NOTIFY]
    part = learned(store, NOTIFY_PART)
    return reviews, notifies, part, learned(store, UNRELATED), owner_rule(store, OWNER_REVIEW)


def synth(store, provider=None, **kw) -> Synthesizer:
    return Synthesizer(provider or Reply(), "gpt-test", store, session_model="gpt-6.2-sol", **kw)


# ─── rule_covers ────────────────────────────────────────────────────────────

def test_a_rule_covers_one_whose_every_instruction_it_also_gives():
    assert behavior.rule_covers(NOTIFY[1], NOTIFY_PART)
    assert behavior.rule_covers(NOTIFY_MERGED, NOTIFY[0])
    # Articles and user/owner aside, the situation must match word for word.
    assert behavior.rule_covers("When the user asks for a PR: open a real PR, never a draft.",
                                "When an owner asks for a PR: open a real PR.")


@pytest.mark.parametrize("a, b", [
    # Each says something the other does not: archiving either loses it.
    (NOTIFY[0], NOTIFY[1]),
    (NOTIFY[1], NOTIFY[0]),
    # A restriction the broader-looking rule lacks.
    ("When posting a summary: post it in the project channel.",
     "When posting a summary: post it in the project channel, but never include customer names."),
    # A generic situation many preference rules share: the action decides.
    ("When working with the owner: lead with the result.",
     "When working with the owner: keep status reports short."),
    # The same words in another order ask for something else.
    ("When publishing a report: show totals before caveats.",
     "When publishing a report: show caveats before totals."),
    # A merged wording keeps every word, not the order: only a model merge,
    # checked word by word, may archive into it.
    (NOTIFY_MERGED, NOTIFY[1]),
    # The review variants word their situations differently.
    (REVIEW[0], REVIEW[4]),
    ("No situation here: lead with the result.", "Another one: lead with the result."),
    ("Lead with the result", "Lead with the result"),
])
def test_a_rule_does_not_cover_one_that_says_more_or_else(a, b):
    assert not behavior.rule_covers(a, b)


def test_a_merged_wording_may_join_rules_but_not_add_to_them():
    assert behavior.adds_words(NOTIFY_MERGED, NOTIFY) == []
    assert behavior.adds_words(REVIEW_MERGED, REVIEW) == []
    assert behavior.adds_words(NOTIFY_MERGED + " Never skip it.", NOTIFY) == ["never", "skip"]


def test_a_merged_wording_must_keep_each_rules_situation_and_instruction():
    assert all(behavior.rule_includes(REVIEW_MERGED, t) for t in REVIEW)
    assert all(behavior.rule_includes(NOTIFY_MERGED, t) for t in NOTIFY)
    # A wording may not move an instruction to another situation.
    assert not behavior.rule_includes("When reviewing Python: run unit tests and lint.",
                                      "When reviewing JavaScript: run lint.")
    assert not behavior.rule_includes(REVIEW[0], REVIEW[1])


# ─── the learner's writes ───────────────────────────────────────────────────

ENTRIES = [{"kind": "user", "session": "s1",
            "text": "Review only that diff, and when a task finishes just stop with a short ack."}]


def apply(store, tag):
    learner = synth(store)
    learner._rule_lines()  # the rules a pass lists
    errors: list[str] = []
    return learner._apply_rules(tag, ENTRIES, errors), errors


def rule_tag(text, **attrs):
    extra = "".join(f' {k}="{v}"' for k, v in attrs.items())
    return f'<rule applies_to="all"{extra} quote="stop with a short ack">{text}</rule>'


def test_a_new_rule_that_says_all_a_learned_rule_says_rewrites_it(tmp_path):
    store = SkillStore(tmp_path)
    first = learned(store, NOTIFY_PART)
    changed, errors = apply(store, rule_tag(NOTIFY[1]))
    assert changed == [f"rule:{first.id}"] and not errors
    (rule,) = live_rules(store)
    assert (rule.id, rule.text, rule.revision) == (first.id, NOTIFY[1], first.revision + 1)


def test_a_new_rule_a_learned_rule_already_says_relearns_it_as_it_stands(tmp_path):
    store = SkillStore(tmp_path)
    first = learned(store, NOTIFY[1])
    changed, errors = apply(store, rule_tag(NOTIFY_PART))
    assert changed == [f"rule:{first.id}"] and not errors
    (rule,) = live_rules(store)
    assert (rule.id, rule.text, rule.revision) == (first.id, NOTIFY[1], first.revision)
    # Saved again as a use: its lifetime is renewed, as for any re-learned rule.
    (entry,) = [e for e in store._facts.snapshot()["entries"] if e["id"] == first.id]
    assert entry.get("last_recalled_at")


def test_a_new_rule_with_a_detail_the_live_rule_lacks_is_added_not_folded(tmp_path):
    store = SkillStore(tmp_path)
    learned(store, NOTIFY[0])
    changed, errors = apply(store, rule_tag(NOTIFY[1]))
    assert len(changed) == 1 and not errors
    assert sorted(m.text for m in live_rules(store)) == sorted(NOTIFY)


def test_a_new_rule_the_owners_own_rule_already_says_is_refused(tmp_path):
    store = SkillStore(tmp_path)
    kept = owner_rule(store, NOTIFY[1])
    changed, errors = apply(store, rule_tag(NOTIFY_PART))
    assert changed == [] and behavior.ALREADY_SAID in errors[0]
    assert [(m.id, m.text, m.revision) for m in live_rules(store)] == [(kept.id, kept.text, kept.revision)]


def test_the_owners_own_rule_is_never_rewritten_by_a_broader_one(tmp_path):
    store = SkillStore(tmp_path)
    kept = owner_rule(store, NOTIFY_PART)
    changed, errors = apply(store, rule_tag(NOTIFY[1]))
    assert len(changed) == 1 and not errors
    assert next(m for m in live_rules(store) if m.id == kept.id).revision == kept.revision
    assert sorted(m.text for m in live_rules(store)) == sorted([NOTIFY_PART, NOTIFY[1]])


def test_a_rule_for_other_models_or_a_different_action_is_still_added(tmp_path):
    store = SkillStore(tmp_path)
    learned(store, NOTIFY_PART, applies="gpt")
    learned(store, "When working with the owner: lead with the result.")
    changed, errors = apply(store, (
        rule_tag(NOTIFY[1])
        + '<rule applies_to="all" quote="Review only that diff">When working with the owner: '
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
        f'applies_to="all" quote="Review only that diff">{REVIEW_MERGED}</rule>'))
    assert changed == [f"rule:{keeper.id}", *(f"merged-rule:{m.id}" for m in folded)]
    assert any("kept by the owner" in e for e in errors)
    assert any("same models" in e for e in errors)
    live = {m.id for m in live_rules(store)}
    assert live == {keeper.id, kept.id, other_family.id}
    to = pointer(store, keeper.id)
    gone = archived(store)
    # Archived, never deleted: each keeps its text and points at the rule it was merged into.
    assert {i: (gone[i]["text"], gone[i]["superseded_by"]) for i in (folded[0].id, folded[1].id)} == {
        folded[0].id: (REVIEW[1], to), folded[1].id: (REVIEW[2], to)}


def test_replaces_archives_only_a_rule_the_new_wording_keeps_every_word_of(tmp_path):
    store = SkillStore(tmp_path)
    first, second = learned(store, REVIEW[0]), learned(store, REVIEW[1])
    changed, errors = apply(store, (
        f'<rule id="{first.id}" replaces="{second.id}" applies_to="all" quote="Review only that diff">'
        f'{REVIEW[0]}</rule>'))
    # REVIEW[0] lacks "named" and "owner": archiving REVIEW[1] would drop them.
    assert changed == [f"rule:{first.id}"] and any("every word" in e for e in errors)
    assert {m.text for m in live_rules(store)} == {REVIEW[0], REVIEW[1]} and archived(store) == {}


def test_a_new_rule_with_replaces_rewrites_the_first_rule_it_names(tmp_path):
    store = SkillStore(tmp_path)
    first, second = learned(store, REVIEW[1]), learned(store, REVIEW[2])
    changed, errors = apply(store, (
        f'<rule replaces="{first.id} {second.id}" applies_to="all" quote="Review only that diff">'
        f'{REVIEW_MERGED}</rule>'))
    assert changed == [f"rule:{first.id}", f"merged-rule:{second.id}"] and not errors
    assert [(m.id, m.text) for m in live_rules(store)] == [(first.id, REVIEW_MERGED)]


def test_replaces_never_rewrites_a_rule_for_other_models(tmp_path):
    """A rule for every model naming a GPT-only rule first rewrites the
    first rule it names for the same models; the GPT rule stays as it is."""
    store = SkillStore(tmp_path)
    gpt = learned(store, REVIEW[1], applies="gpt")
    every = learned(store, REVIEW[2])
    changed, errors = apply(store, (
        f'<rule replaces="{gpt.id} {every.id}" applies_to="all" quote="Review only that diff">'
        f'{REVIEW_MERGED}</rule>'))
    assert changed == [f"rule:{every.id}"] and any("same models" in e for e in errors)
    rules = {m.id: m for m in live_rules(store)}
    assert (rules[gpt.id].text, behavior.rule_family(rules[gpt.id].key)) == (REVIEW[1], "gpt")
    assert (rules[every.id].text, behavior.rule_family(rules[every.id].key)) == (REVIEW_MERGED, "all")


# ─── the one-time merge ─────────────────────────────────────────────────────

async def test_six_review_variants_end_as_one_rule_and_the_owners_rule_is_untouched(tmp_path):
    store = SkillStore(tmp_path)
    reviews, notifies, part, unrelated, kept = seed(store)
    provider = Reply(lambda prompt: merge_reviews(prompt, extra=kept.id))
    changed = await synth(store, provider).merge_duplicate_rules()

    assert {m.text for m in live_rules(store)} == FINAL and len(live_rules(store)) == len(FINAL)
    assert next(m for m in live_rules(store) if m.id == kept.id).revision == kept.revision
    # One model call, for the rules the deterministic merge left; the owner's rule is not shown.
    (prompt,) = provider.prompts
    assert OWNER_REVIEW not in prompt and NOTIFY_PART not in prompt and REVIEW[0] in prompt
    review, notify = rule_with(store, REVIEW_MERGED), rule_with(store, NOTIFY_MERGED)
    gone = archived(store)
    # Archived, never deleted: all six keep their text and point at the one rule.
    assert {gone[m.id]["superseded_by"] for m in reviews} == {pointer(store, review.id)}
    assert [gone[m.id]["text"] for m in reviews] == REVIEW
    # The narrower copy went into the rule that said it, and that rule with the
    # other variant into the wording that says both.
    assert gone[part.id]["superseded_by"] == pointer(store, notifies[1].id)
    assert {gone[m.id]["superseded_by"] for m in notifies} == {pointer(store, notify.id)}
    assert set(changed) >= {f"merged-rule:{m.id}" for m in [*reviews, *notifies, part]}
    # What was merged is on record, for the owner and for the Learner page's activity.
    record = store.rule_merge()
    assert record["version"] == continual_mod.RULE_MERGE_VERSION
    assert record["merged"] == {notifies[1].id: [part.id],
                                review.id: [m.id for m in reviews],
                                notify.id: [notifies[1].id, notifies[0].id]}
    (row,) = [r for r in rows(store) if r["kind"] == continual_mod.RULE_MERGE_KIND]
    assert row["merged"] == record["merged"] and f"rule:{review.id}" in row["changed"]
    assert row["changed"].count(f"rule:{notify.id}") == 1


async def test_rules_that_each_add_a_detail_stay_when_the_model_merges_nothing(tmp_path):
    store = SkillStore(tmp_path)
    for text in NOTIFY:
        learned(store, text)
    await synth(store, Reply()).merge_duplicate_rules()
    assert sorted(m.text for m in live_rules(store)) == sorted(NOTIFY) and archived(store) == {}


@pytest.mark.parametrize("wording, why", [
    (NOTIFY_MERGED + " Never skip a result.", "adds"),
    ("When a completed task notification arrives: finish any requested outstanding work.", "leaves out"),
    # The situation loses a word ("completed"): an instruction would move.
    (NOTIFY_MERGED.replace("completed ", ""), "leaves out"),
])
async def test_a_merged_wording_that_adds_or_drops_an_instruction_merges_nothing(tmp_path, wording, why):
    store = SkillStore(tmp_path)
    first, second = (learned(store, t) for t in NOTIFY)
    await synth(store, Reply(lambda p: f'<merge-rules keep="{second.id}" replaces="{first.id}">'
                                       f'{wording}</merge-rules>')).merge_duplicate_rules()
    assert sorted(m.text for m in live_rules(store)) == sorted(NOTIFY) and archived(store) == {}
    (row,) = [r for r in rows(store) if r["kind"] == continual_mod.RULE_MERGE_KIND]
    assert why in row["error"]


async def test_a_merge_without_a_wording_archives_only_what_the_kept_rule_says(tmp_path):
    store = SkillStore(tmp_path)
    first, second = (learned(store, t) for t in REVIEW[:2])
    await synth(store, Reply(lambda p: f'<merge-rules keep="{first.id}" replaces="{second.id}"/>')
                ).merge_duplicate_rules()
    assert {m.text for m in live_rules(store)} == set(REVIEW[:2]) and archived(store) == {}
    (row,) = [r for r in rows(store) if r["kind"] == continual_mod.RULE_MERGE_KIND]
    assert "does not say all" in row["error"]


async def test_a_rule_edited_while_the_model_decides_keeps_the_whole_set(tmp_path):
    """The owner reverses one rule of the set while the merge call runs:
    no wording made from the older text is saved, and nothing is archived."""
    store = SkillStore(tmp_path)
    first, second = (learned(store, t) for t in NOTIFY)

    def answer(prompt):
        store.save_memory(NOTIFY[0].replace("finish requested", "never finish"), memory_id=first.id,
                          provenance="user", durable=True, key=first.key, when=OWNER_WHEN)
        return f'<merge-rules keep="{second.id}" replaces="{first.id}">{NOTIFY_MERGED}</merge-rules>'

    await synth(store, Reply(answer)).merge_duplicate_rules()
    assert archived(store) == {} and len(live_rules(store)) == 2
    assert NOTIFY_MERGED not in {m.text for m in live_rules(store)}


def test_a_merge_decided_on_an_older_wording_of_the_kept_rule_archives_nothing(tmp_path):
    store = SkillStore(tmp_path)
    keeper, part = learned(store, NOTIFY[1]), learned(store, NOTIFY_PART)
    # A sync rewords the kept rule after the merge read it.
    store.save_memory(NOTIFY[1] + " Ask before widening it.", memory_id=keeper.id,
                      provenance="user", durable=True, key=keeper.key, when=OWNER_WHEN)
    errors: list[str] = []
    assert synth(store)._merge_into(keeper, [part], None, errors, {}) == []
    assert part.id in {m.id for m in live_rules(store)} and archived(store) == {} and errors


async def test_the_merge_runs_once(tmp_path):
    store = SkillStore(tmp_path)
    seed(store)
    await synth(store, Reply(merge_reviews)).merge_duplicate_rules()
    learned(store, "When a later review round is scoped to a diff: assess only that diff.")
    again = Reply(merge_reviews)
    assert await synth(store, again).merge_duplicate_rules() == [] and again.prompts == []


async def test_an_interrupted_merge_finishes_later_without_redoing_its_work(tmp_path):
    store = SkillStore(tmp_path)
    reviews, notifies, part, _, _ = seed(store)
    failing = Reply(merge_reviews, fail={1})
    await synth(store, failing).merge_duplicate_rules()
    # The deterministic merge landed, and is on record; the failed call
    # leaves the merge to run again later.
    assert part.id in archived(store) and reviews[1].id not in archived(store)
    (row,) = [r for r in rows(store) if r["kind"] == continual_mod.RULE_MERGE_KIND]
    assert f"merged-rule:{part.id}" in row["changed"] and row["error"]
    record = store.rule_merge()
    assert "version" not in record and record["retry_at"] > 0
    retry = Reply(merge_reviews)
    assert await synth(store, retry).merge_duplicate_rules() == [] and retry.prompts == []  # waits
    store.set_rule_merge({**record, "retry_at": 0})
    await synth(store, retry).merge_duplicate_rules()
    assert {m.text for m in live_rules(store)} == FINAL
    # The archived rule is not listed or merged a second time.
    assert NOTIFY_PART not in retry.prompts[0]
    assert store.rule_merge()["merged"][notifies[1].id] == [part.id]


async def test_a_deferred_call_still_reports_the_merges_that_landed(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    _, _, part, _, _ = seed(store)
    learner = synth(store, Reply(merge_reviews))
    monkeypatch.setattr(learner, "_backing_off", lambda key: True)
    assert f"merged-rule:{part.id}" in await learner.merge_duplicate_rules()
    (row,) = [r for r in rows(store) if r["kind"] == continual_mod.RULE_MERGE_KIND]
    assert f"merged-rule:{part.id}" in row["changed"]
    assert "version" not in store.rule_merge() and store.rule_merge()["merged"]


async def test_a_call_past_the_pass_timeout_still_reports_the_merges_that_landed(tmp_path):
    class Stalls(Reply):
        async def stream(self, request):
            self.prompts.append(request.messages[0].content[0].text)
            await asyncio.sleep(30)
            yield StreamChunk("message_start", {})

    store = SkillStore(tmp_path)
    _, _, part, _, _ = seed(store)
    learner = synth(store, Stalls())
    learner._pass_timeout = 0.2
    assert await learner._merge_rules_safe() == []
    (row,) = [r for r in rows(store) if r["kind"] == continual_mod.RULE_MERGE_KIND]
    assert f"merged-rule:{part.id}" in row["changed"] and "TimeoutError" in row["error"]
    record = store.rule_merge()
    assert "version" not in record and record["retry_at"] > 0 and record["merged"]


async def test_rule_groups_too_many_for_one_call_are_all_checked_before_the_merge_is_done(
        tmp_path, monkeypatch):
    monkeypatch.setattr(continual_mod, "RULE_MERGE_PROMPT_CHARS", 300)
    store = SkillStore(tmp_path)
    ids = {learned(store, t, applies=applies).id
           for applies in ("all", "gpt", "claude") for t in REVIEW[:3]}
    failing = Reply(fail={2})
    await synth(store, failing).merge_duplicate_rules()
    assert len(failing.prompts) == 2 and "version" not in store.rule_merge()
    store.set_rule_merge({**store.rule_merge(), "retry_at": 0})
    provider = Reply()
    await synth(store, provider).merge_duplicate_rules()
    # One group per call here, each listed whole although past the cap.
    assert len(provider.prompts) == 3
    assert all(len(listed_ids(p)) == 3 for p in provider.prompts)
    assert {rid for p in provider.prompts for rid in listed_ids(p).values()} == ids
    assert store.rule_merge()["version"] == continual_mod.RULE_MERGE_VERSION


def sync(a, b):
    a._facts.merge(b._facts.export())
    b._facts.merge(a._facts.export())


async def test_two_workers_that_both_merge_their_synced_copies_agree(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    seed(a)
    b._facts.merge(a._facts.export())
    await synth(a, Reply(merge_reviews)).merge_duplicate_rules()
    await synth(b, Reply(merge_reviews)).merge_duplicate_rules()
    sync(a, b)
    # Each saved the same wording: the next pass's word-for-word merge folds
    # the two copies the same way on both workers, with no model call.
    for store in (a, b):
        provider = Reply(merge_reviews)
        await synth(store, provider).merge_duplicate_rules()
        assert provider.prompts == []
    sync(a, b)
    for store in (a, b):
        rules = live_rules(store)
        assert sorted(m.text for m in rules) == sorted(FINAL)
        assert not any(m.conflicted for m in rules)


async def test_two_workers_that_word_one_merge_differently_keep_every_instruction_live(tmp_path):
    """Different valid answers on two workers: both wordings stay live and
    usable (neither disputed nor dropped from prompts), and every rule of
    the set is said by a live rule."""
    review_b = ("When a review is scoped or limited to that, or the owner scopes or limits a later "
                "review round to one diff, change or named findings: check, assess or review only that "
                "diff, change or the named findings and defects it introduces; do not reopen resolved "
                "or declined findings.")
    notify_b = ("When a completed task notification arrives: check whether its outcome is already "
                "reflected, inspect the result and any truncated output, finish requested work that "
                "remains outstanding, and otherwise stop with a brief acknowledgement.")
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    seed(a)
    b._facts.merge(a._facts.export())
    await synth(a, Reply(merge_reviews)).merge_duplicate_rules()
    await synth(b, Reply(lambda p: merge_reviews(p, review=review_b, notify=notify_b))
                ).merge_duplicate_rules()
    for _ in range(2):
        sync(a, b)
    for store in (a, b):
        rules = live_rules(store)
        assert not any(m.conflicted for m in rules)
        assert {m.text for m in rules} == {REVIEW_MERGED, review_b, NOTIFY_MERGED, notify_b,
                                           UNRELATED, OWNER_REVIEW}
        for text in [*REVIEW, *NOTIFY, NOTIFY_PART]:
            assert any(behavior.rule_includes(m.text, text) for m in rules), text


async def test_two_workers_that_kept_each_others_rule_lose_neither(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    # Two wordings that say the same, each folded into the other.
    texts = ["When a review is scoped: assess only the diff.", "When the review is scoped: assess only a diff."]
    first, second = learned(a, texts[0]), learned(a, texts[1])
    b._facts.merge(a._facts.export())
    b_first, b_second = (next(m for m in b.memories() if m.text == t) for t in texts)
    assert synth(a)._merge_into(first, [second], None, [], {})
    assert synth(b)._merge_into(b_second, [b_first], None, [], {})
    a._facts.merge(b._facts.export())
    assert sorted(m.text for m in live_rules(a)) == sorted(texts)


@pytest.mark.parametrize("first_sync", ["a_to_b", "b_to_a"])
async def test_an_owners_keep_on_one_worker_wins_over_a_merge_on_another(tmp_path, first_sync):
    """Worker A merges a learned rule away while the owner keeps that rule
    on worker B: after syncing either way round, both workers hold it live
    and kept, and stay that way."""
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    learned(a, NOTIFY[1])
    part = learned(a, NOTIFY_PART)
    b._facts.merge(a._facts.export())
    await synth(a, Reply()).merge_duplicate_rules()
    assert part.id in archived(a)
    b_part = next(m for m in b.memories() if m.text == NOTIFY_PART)
    b.save_memory(NOTIFY_PART, memory_id=b_part.id, expected_revision=b_part.revision,
                  protected=True, provenance="user", key=b_part.key, when=OWNER_WHEN)
    pair = [(b, a), (a, b)] if first_sync == "a_to_b" else [(a, b), (b, a)]
    for _ in range(2):
        for target, source in pair:
            target._facts.merge(source._facts.export())
    for store in (a, b):
        rules = {m.text: m for m in live_rules(store)}
        assert set(rules) == {NOTIFY[1], NOTIFY_PART}
        assert rules[NOTIFY_PART].protected and not rules[NOTIFY_PART].conflicted


async def test_no_merge_while_the_learner_is_off(tmp_path):
    store = SkillStore(tmp_path)
    seed(store)
    provider = Reply(merge_reviews)
    assert await synth(store, provider, enabled=False).merge_duplicate_rules() == []
    assert provider.prompts == [] and store.rule_merge() == {} and len(live_rules(store)) == 11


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
    assert {m.text for m in live_rules(store)} == FINAL
    assert any(c.startswith("merged-rule:") for c in changed)


async def test_a_rule_merge_answer_cannot_cross_groups_or_reuse_a_rule(tmp_path):
    store = SkillStore(tmp_path)
    first, second, third = (learned(store, t) for t in REVIEW[:3])
    gpt = learned(store, REVIEW[3], applies="gpt")
    gpt_two = learned(store, REVIEW[4], applies="gpt")
    both = ("When the owner scopes a later review round to a diff, or a review is scoped to it: assess "
            "only that diff, the named findings and defects it introduces; do not reopen resolved or "
            "declined findings.")
    answer = (f'<merge-rules keep="{first.id}" replaces="{second.id} {gpt.id}">{both}</merge-rules>'
              f'<merge-rules keep="{third.id}" replaces="{second.id}"/>'
              f'<merge-rules keep="{gpt_two.id}" replaces="m999"/>')
    await synth(store, Reply(lambda p: answer)).merge_duplicate_rules()
    assert {m.id for m in live_rules(store)} == {rule_with(store, both).id, third.id, gpt.id, gpt_two.id}
    assert set(archived(store)) == {first.id, second.id}

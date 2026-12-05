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
# Their situations are worded differently: only the model call merges them.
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
# Two learned variants of one notification rule.
NOTIFY = [
    "When a completed task notification arrives: inspect the result and any truncated output, finish "
    "requested work that remains outstanding, and otherwise stop with a brief acknowledgement.",
    "When a completed task notification arrives: check whether its outcome is already reflected, "
    "finish any requested outstanding work, and otherwise stop with a brief acknowledgement.",
]
# A copy of NOTIFY[1] (letter case and the closing full stop aside), as a
# second save or a second worker can write: folded after every pass with no
# model call.
NOTIFY_COPY = NOTIFY[1].rstrip(".").replace("When a", "when a")
UNRELATED = "When starting a long-running server: confirm the port responds before saying it runs."
OWNER_REVIEW = "When the owner limits a review to one change: review only that change."
# A wording a learner pass writes that combines review variants.
REVIEW_MERGED = (
    "When a review is limited to a diff or named findings: assess only that and the defects it "
    "introduces; do not reopen resolved or declined findings.")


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


def merge_reviews(prompt: str, extra: str = "", keep_review=0) -> str:
    """What a model answers: keep one review variant and archive the other
    five into it, and keep the first notification rule. By text, so every
    worker's answer names its own copies' ids."""
    listed = listed_ids(prompt)
    tags = []
    if REVIEW[keep_review] in listed:
        others = [listed[t] for i, t in enumerate(REVIEW) if i != keep_review and t in listed]
        others += [extra] if extra else []
        tags.append(f'<merge-rules keep="{listed[REVIEW[keep_review]]}" replaces="{" ".join(others)}"/>')
    if NOTIFY[0] in listed and NOTIFY[1] in listed:
        tags.append(f'<merge-rules keep="{listed[NOTIFY[0]]}" replaces="{listed[NOTIFY[1]]}"/>')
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


FINAL = {REVIEW[0], NOTIFY[0], UNRELATED, OWNER_REVIEW}


def seed(store):
    reviews = [learned(store, t) for t in REVIEW]
    notifies = [learned(store, t) for t in NOTIFY]
    copy = learned(store, NOTIFY_COPY)
    return reviews, notifies, copy, learned(store, UNRELATED), owner_rule(store, OWNER_REVIEW)


def synth(store, provider=None, **kw) -> Synthesizer:
    return Synthesizer(provider or Reply(), "gpt-test", store, session_model="gpt-6.2-sol", **kw)


# ─── what counts as the same rule ───────────────────────────────────────────

def test_the_same_rule_is_the_same_text():
    assert behavior.same_rule(NOTIFY[1], NOTIFY_COPY)
    assert behavior.same_rule("When X: do Y.", "when x:  do y")


@pytest.mark.parametrize("a, b", [
    # Text in a script a word pattern would drop.
    ("When replying in Chinese: use 简体中文.", "When replying in Chinese: use 繁體中文."),
    ("When editing C:\\src: run unit tests.", "When editing C:\\docs: run unit tests."),
    ("When X: do Y.", "When X - do Y."),
    # Only one closing full stop is ignored.
    ("When resolving a path with no directory: default to .",
     "When resolving a path with no directory: default to .."),
    ("When X: do Y", "When X: do Y.."),
    ("When staging changes from a subdirectory: run git add -A .",
     "When staging changes from a subdirectory: run git add -A"),
    ("When X: do Y .", "When X: do Y"),
    ("", "."),
    # One word changes what a rule asks.
    ("When posting a summary: include customer names.", "When posting a summary: never include customer names."),
    ("When publishing a report: show totals before caveats.",
     "When publishing a report: show caveats before totals."),
    ("When posting a summary: post it.", "When posting a summary: post it in the project channel."),
    (NOTIFY[0], NOTIFY[1]),
    (REVIEW[0], REVIEW[4]),
    ("", ""),
])
def test_rules_that_differ_by_any_word_are_not_the_same(a, b):
    assert not behavior.same_rule(a, b)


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


def test_a_copy_of_a_learned_rule_relearns_it_as_it_stands(tmp_path):
    store = SkillStore(tmp_path)
    first = learned(store, NOTIFY[1])
    changed, errors = apply(store, rule_tag(NOTIFY_COPY))
    assert changed == [f"rule:{first.id}"] and not errors
    (rule,) = live_rules(store)
    assert (rule.id, rule.text, rule.revision) == (first.id, NOTIFY[1], first.revision)
    # Saved again as a use: its lifetime is renewed, as for any re-learned rule.
    (entry,) = [e for e in store._facts.snapshot()["entries"] if e["id"] == first.id]
    assert entry.get("last_recalled_at")


def test_a_reworded_rule_without_replaces_is_its_own_row_and_learned_rules_stay_as_they_are(tmp_path):
    """Whether a reworded rule repeats a live one is the model's call
    (replaces=); the writer neither folds nor rewords on its own."""
    store = SkillStore(tmp_path)
    first = learned(store, NOTIFY[0])
    changed, errors = apply(store, rule_tag(NOTIFY[1]))
    assert len(changed) == 1 and changed != [f"rule:{first.id}"] and not errors
    assert sorted(m.text for m in live_rules(store)) == sorted(NOTIFY)
    assert next(m for m in live_rules(store) if m.id == first.id).revision == first.revision


def test_a_new_rule_the_owners_own_rule_already_says_is_refused(tmp_path):
    store = SkillStore(tmp_path)
    kept = owner_rule(store, NOTIFY[1])
    changed, errors = apply(store, rule_tag(NOTIFY_COPY))
    assert changed == [] and behavior.ALREADY_SAID in errors[0]
    assert [(m.id, m.text, m.revision) for m in live_rules(store)] == [(kept.id, kept.text, kept.revision)]


def test_the_owners_own_rule_is_never_reworded_to_take_a_new_instruction(tmp_path):
    store = SkillStore(tmp_path)
    kept = owner_rule(store, NOTIFY[0])
    changed, errors = apply(store, rule_tag(NOTIFY[1]))
    assert len(changed) == 1 and not errors
    assert next(m for m in live_rules(store) if m.id == kept.id).revision == kept.revision
    assert sorted(m.text for m in live_rules(store)) == sorted(NOTIFY)


def test_a_rule_for_other_models_or_another_situation_is_still_added(tmp_path):
    store = SkillStore(tmp_path)
    learned(store, NOTIFY[0], applies="gpt")
    learned(store, "When working with the owner: lead with the result.")
    changed, errors = apply(store, (
        rule_tag(NOTIFY[1])
        + '<rule applies_to="all" quote="Review only that diff">When working with the owner on a '
        'report: keep status reports short.</rule>'))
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


def test_a_new_rule_with_replaces_rewrites_the_first_rule_it_names(tmp_path):
    store = SkillStore(tmp_path)
    first, second = learned(store, REVIEW[1]), learned(store, REVIEW[2])
    changed, errors = apply(store, (
        f'<rule replaces="{first.id} {second.id}" applies_to="all" quote="Review only that diff">'
        f'{REVIEW_MERGED}</rule>'))
    assert changed == [f"rule:{first.id}", f"merged-rule:{second.id}"] and not errors
    assert [(m.id, m.text) for m in live_rules(store)] == [(first.id, REVIEW_MERGED)]


def test_replaces_of_another_scope_is_refused_before_the_keeper_is_saved(tmp_path):
    """A project's learner rewriting global m1 to fold in its project-only
    m2 would carry the project's instruction into every project: refused
    whole, so neither rule changes. The listing names each rule's scope."""
    store = SkillStore(tmp_path)
    general = learned(store, "When running tests: use pytest.")
    local = store.save_memory("When running tests: use pytest with the staging fixture.",
                              scope="proj-a", provenance="user", durable=True, when=OWNER_WHEN,
                              key=behavior.rule_key("all", "When running tests: use pytest with the staging fixture."))
    learner = synth(store, project="proj-a")
    lines = learner._rule_lines()
    assert f"[{general.id}] applies_to=all scope=global: When running tests: use pytest." in lines
    assert any(line.startswith(f"[{local.id}] applies_to=all scope=project:") for line in lines)
    errors: list[str] = []
    changed = learner._apply_rules(
        f'<rule id="{general.id}" replaces="{general.id} {local.id}" applies_to="all" '
        f'quote="stop with a short ack">When running tests: use pytest with the staging fixture.</rule>',
        ENTRIES, errors)
    assert changed == [] and any("another scope" in e for e in errors)
    rules = {m.id: (m.text, m.scope) for m in live_rules(store)}
    assert rules == {general.id: ("When running tests: use pytest.", "global"),
                     local.id: ("When running tests: use pytest with the staging fixture.", "proj-a")}


def test_replaces_naming_a_kept_rule_of_another_scope_is_still_refused(tmp_path):
    """The owner's own project rule named in ``replaces`` is skipped by the
    merge, but the rewrite that says it would still carry its wording into
    every project: the scope check covers it too, so nothing is saved."""
    store = SkillStore(tmp_path)
    general = learned(store, "When running tests: use pytest.")
    text = "When running tests: use pytest with the staging fixture."
    local = store.save_memory(text, scope="proj-a", provenance="user", protected=True,
                              key=behavior.rule_key("all", text), when=OWNER_WHEN)
    learner = synth(store, project="proj-a")
    lines = learner._rule_lines()
    assert any(line.startswith(f"[{local.id}]") for line in lines)
    errors: list[str] = []
    changed = learner._apply_rules(
        f'<rule id="{general.id}" replaces="{general.id} {local.id}" applies_to="all" '
        f'quote="stop with a short ack">{text}</rule>', ENTRIES, errors)
    assert changed == [] and any("another scope" in e for e in errors)
    rules = {m.id: (m.text, m.scope) for m in live_rules(store)}
    assert rules == {general.id: ("When running tests: use pytest.", "global"),
                     local.id: (text, "proj-a")}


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
    reviews, notifies, copy, unrelated, kept = seed(store)
    provider = Reply(lambda prompt: merge_reviews(prompt, extra=kept.id))
    changed = await synth(store, provider).merge_duplicate_rules()

    assert {m.text for m in live_rules(store)} == FINAL and len(live_rules(store)) == len(FINAL)
    # Nothing is reworded: the rules left are the ones that were there.
    assert {m.id for m in live_rules(store)} == {reviews[0].id, notifies[0].id, unrelated.id, kept.id}
    assert next(m for m in live_rules(store) if m.id == kept.id).revision == kept.revision
    # One model call, for the rules the copy fold left; the owner's rule is not shown.
    (prompt,) = provider.prompts
    assert OWNER_REVIEW not in prompt and NOTIFY_COPY not in prompt and REVIEW[0] in prompt
    gone = archived(store)
    # Archived, never deleted: the other five keep their text and point at the one rule.
    assert {gone[m.id]["superseded_by"] for m in reviews[1:]} == {pointer(store, reviews[0].id)}
    assert [gone[m.id]["text"] for m in reviews[1:]] == REVIEW[1:]
    # The copy went into the rule it repeats, and that rule into the one kept.
    assert gone[copy.id]["superseded_by"] == pointer(store, notifies[1].id)
    assert gone[notifies[1].id]["superseded_by"] == pointer(store, notifies[0].id)
    assert set(changed) >= {f"merged-rule:{m.id}" for m in [*reviews[1:], notifies[1], copy]}
    # What was merged is on record, for the owner and for the Learner page's activity.
    record = store.rule_merge()
    assert record["version"] == continual_mod.RULE_MERGE_VERSION
    assert record["merged"] == {notifies[1].id: [copy.id],
                                reviews[0].id: [m.id for m in reviews[1:]],
                                notifies[0].id: [notifies[1].id]}
    (row,) = [r for r in rows(store) if r["kind"] == continual_mod.RULE_MERGE_KIND]
    assert row["merged"] == record["merged"] and f"rule:{reviews[0].id}" in row["changed"]


async def test_rules_stay_when_the_model_merges_nothing(tmp_path):
    store = SkillStore(tmp_path)
    for text in NOTIFY:
        learned(store, text)
    await synth(store, Reply()).merge_duplicate_rules()
    assert sorted(m.text for m in live_rules(store)) == sorted(NOTIFY) and archived(store) == {}


async def test_a_merge_answer_never_rewords_a_rule(tmp_path):
    """A merge with a new wording is not an answer the merge takes: nothing
    is written and nothing archived."""
    store = SkillStore(tmp_path)
    first, second = (learned(store, t) for t in NOTIFY)
    wording = "When a completed task notification arrives: stop."
    await synth(store, Reply(lambda p: f'<merge-rules keep="{second.id}" replaces="{first.id}">'
                                       f'{wording}</merge-rules>')).merge_duplicate_rules()
    assert sorted(m.text for m in live_rules(store)) == sorted(NOTIFY) and archived(store) == {}


async def test_a_rule_edited_while_the_model_decides_is_not_archived(tmp_path):
    """The owner reverses one rule of the set while the merge call runs: the
    decision read the older wording, so the edited rule stays live."""
    store = SkillStore(tmp_path)
    first, second = (learned(store, t) for t in NOTIFY)
    edited = NOTIFY[0].replace("finish requested", "never finish")

    def answer(prompt):
        store.save_memory(edited, memory_id=first.id, provenance="user", durable=True,
                          key=first.key, when=OWNER_WHEN)
        return f'<merge-rules keep="{second.id}" replaces="{first.id}"/>'

    await synth(store, Reply(answer)).merge_duplicate_rules()
    assert archived(store) == {} and {m.text for m in live_rules(store)} == {edited, NOTIFY[1]}


def test_a_merge_decided_on_an_older_wording_of_the_kept_rule_archives_nothing(tmp_path):
    store = SkillStore(tmp_path)
    keeper, other = learned(store, NOTIFY[0]), learned(store, NOTIFY[1])
    # A sync rewords the kept rule after the merge read it.
    store.save_memory(NOTIFY[0] + " Ask before widening it.", memory_id=keeper.id,
                      provenance="user", durable=True, key=keeper.key, when=OWNER_WHEN)
    errors: list[str] = []
    assert synth(store)._merge_into(keeper, [other], errors, {}) == []
    assert other.id in {m.id for m in live_rules(store)} and archived(store) == {} and errors


async def test_the_merge_runs_once(tmp_path):
    store = SkillStore(tmp_path)
    seed(store)
    await synth(store, Reply(merge_reviews)).merge_duplicate_rules()
    learned(store, "When a later review round is scoped to a diff: assess only that diff.")
    again = Reply(merge_reviews)
    assert await synth(store, again).merge_duplicate_rules() == [] and again.prompts == []


async def test_copies_saved_later_are_still_folded_with_no_model_call(tmp_path):
    store = SkillStore(tmp_path)
    first = learned(store, NOTIFY[1])
    await synth(store, Reply()).merge_duplicate_rules()
    copy = learned(store, NOTIFY_COPY)
    provider = Reply(merge_reviews)
    assert await synth(store, provider).merge_duplicate_rules() == [
        f"rule:{first.id}", f"merged-rule:{copy.id}"]
    assert provider.prompts == [] and [m.id for m in live_rules(store)] == [first.id]


async def test_an_interrupted_merge_finishes_later_without_redoing_its_work(tmp_path):
    store = SkillStore(tmp_path)
    reviews, notifies, copy, _, _ = seed(store)
    failing = Reply(merge_reviews, fail={1})
    await synth(store, failing).merge_duplicate_rules()
    # The copy fold landed, and is on record; the failed call leaves the
    # merge to run again later.
    assert copy.id in archived(store) and reviews[1].id not in archived(store)
    (row,) = [r for r in rows(store) if r["kind"] == continual_mod.RULE_MERGE_KIND]
    assert f"merged-rule:{copy.id}" in row["changed"] and row["error"]
    record = store.rule_merge()
    assert "version" not in record and record["retry_at"] > 0
    retry = Reply(merge_reviews)
    assert await synth(store, retry).merge_duplicate_rules() == [] and retry.prompts == []  # waits
    store.set_rule_merge({**record, "retry_at": 0})
    await synth(store, retry).merge_duplicate_rules()
    assert {m.text for m in live_rules(store)} == FINAL
    # The archived rule is not listed or merged a second time.
    assert NOTIFY_COPY not in retry.prompts[0]
    assert store.rule_merge()["merged"][notifies[1].id] == [copy.id]


async def test_a_deferred_call_still_reports_the_merges_that_landed(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    _, _, copy, _, _ = seed(store)
    learner = synth(store, Reply(merge_reviews))
    monkeypatch.setattr(learner, "_backing_off", lambda key: True)
    assert f"merged-rule:{copy.id}" in await learner.merge_duplicate_rules()
    (row,) = [r for r in rows(store) if r["kind"] == continual_mod.RULE_MERGE_KIND]
    assert f"merged-rule:{copy.id}" in row["changed"]
    assert "version" not in store.rule_merge() and store.rule_merge()["merged"]


async def test_a_call_past_the_pass_timeout_still_reports_the_merges_that_landed(tmp_path):
    class Stalls(Reply):
        async def stream(self, request):
            self.prompts.append(request.messages[0].content[0].text)
            await asyncio.sleep(30)
            yield StreamChunk("message_start", {})

    store = SkillStore(tmp_path)
    _, _, copy, _, _ = seed(store)
    learner = synth(store, Stalls())
    learner._pass_timeout = 0.2
    assert await learner._merge_rules_safe() == []
    (row,) = [r for r in rows(store) if r["kind"] == continual_mod.RULE_MERGE_KIND]
    assert f"merged-rule:{copy.id}" in row["changed"] and "TimeoutError" in row["error"]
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


def project_rule(store, text, project):
    return store.save_memory(text, scope=project, provenance="user", durable=True,
                             key=behavior.rule_key("all", text), when=OWNER_WHEN)


async def test_a_chat_merges_only_global_rules_and_its_own_projects(tmp_path):
    """Project A's rules never go to the model on a chat of project B; the
    store is done only once A's own chat has checked A's groups."""
    store = SkillStore(tmp_path)
    for t in NOTIFY:
        learned(store, t)
    secret = ["When deploying proj-a: use the private mirror.",
              "When deploying proj-a: always use the private mirror."]
    for t in secret:
        project_rule(store, t, "proj-a")
    for t in REVIEW[:2]:
        project_rule(store, t, "proj-b")
    provider = Reply(merge_reviews)
    await synth(store, provider, project="proj-b").merge_duplicate_rules()
    sent = "\n".join(provider.prompts)
    assert NOTIFY[0] in sent and REVIEW[0] in sent
    assert not any(t in sent for t in secret)
    record = store.rule_merge()
    assert "version" not in record and record["checked"] == {
        "global": continual_mod.RULE_MERGE_VERSION, "proj-b": continual_mod.RULE_MERGE_VERSION}
    # Another proj-b close: global and proj-b were checked, so no call.
    await synth(store, provider, project="proj-b").merge_duplicate_rules()
    assert len(provider.prompts) == 1
    # A chat of proj-a checks only proj-a's group, then the store is done.
    await synth(store, provider, project="proj-a").merge_duplicate_rules()
    assert len(provider.prompts) == 2
    assert any(t in provider.prompts[1] for t in secret)
    assert NOTIFY[1] not in provider.prompts[1] and REVIEW[1] not in provider.prompts[1]
    assert store.rule_merge()["version"] == continual_mod.RULE_MERGE_VERSION


async def test_case_only_copies_two_workers_learn_are_folded_not_disputed(tmp_path):
    """Two workers offline from each other learn one rule in different
    letter case: same key, two IDs. After a sync neither is disputed, the
    session prompt keeps the rule, and the copy fold leaves one."""
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    upper, lower = "When reviewing: read the diff first.", "when reviewing: read the diff first."
    learned(a, upper)
    learned(b, lower)
    sync(a, b)
    rules = live_rules(a)
    assert len(rules) == 2 and not any(facts.open_conflict(m) for m in rules)
    await synth(a, Reply()).merge_duplicate_rules()
    (left,) = live_rules(a)
    assert behavior.same_rule(left.text, upper)
    # Genuinely different wordings holding one slot stay disputed.
    c = SkillStore(tmp_path / "c")
    d = SkillStore(tmp_path / "d")
    key = behavior.rule_key("all", upper)
    c.save_memory(upper, provenance="user", durable=True, key=key, when=OWNER_WHEN)
    d.save_memory("When reviewing: read the tests first.", provenance="user", durable=True,
                  key=key, when=OWNER_WHEN)
    sync(c, d)
    assert all(facts.open_conflict(m) for m in live_rules(c))


def flag_conflicted(store, *ids):
    """Leave the stored ``conflicted`` flag a sync writes on these rules,
    with no live contention behind it (a settled or stale dispute)."""
    with facts.file_transaction(store._facts.lock):
        doc = store._facts._prepare()
        for e in doc["entries"]:
            if e["id"] in ids:
                e["conflicted"] = True
        store._facts._write(doc)


def test_a_rule_still_flagged_disputed_is_not_merged_into_a_paraphrase(tmp_path):
    """A rule whose dispute the owner has not answered keeps its flag: a
    model merge may not retire it into a differently worded rule."""
    store = SkillStore(tmp_path)
    flagged, other = learned(store, REVIEW[0]), learned(store, REVIEW[1])
    flag_conflicted(store, flagged.id)
    flagged = next(m for m in live_rules(store) if m.id == flagged.id)
    assert not store.propose_memory_supersession(
        flagged.id, other.id, old_revision=flagged.revision,
        new_revision=other.revision, merged_rule=True)
    assert {m.id for m in live_rules(store)} == {flagged.id, other.id}


def test_a_sync_dispute_whose_contender_expired_still_blocks_merges(tmp_path):
    """Two workers hold different wordings of one rule; the sync flags both.
    The other wording then expires, so nothing contends any more, but the
    owner never answered: the survivor is merged into neither a paraphrase
    nor a copy of its own wording."""
    c, d = SkillStore(tmp_path / "c"), SkillStore(tmp_path / "d")
    survivor = learned(c, REVIEW[0])
    d.save_memory("When reviewing: read the tests first.", provenance="user", durable=True,
                  key=survivor.key, when=OWNER_WHEN)
    sync(c, d)
    with facts.file_transaction(c._facts.lock):
        doc = c._facts._prepare()
        for e in doc["entries"]:
            if e["id"] != survivor.id and e.get("key") == survivor.key:
                e["expires_at"] = 1.0
        c._facts._write(doc)
    survivor = next(m for m in c.memories() if m.id == survivor.id)
    # Contention is gone (no open conflict) but the stored flag stays.
    stored = next(e for e in c._facts._prepare()["entries"] if e["id"] == survivor.id)
    assert stored.get("conflicted") and not facts.open_conflict(survivor)
    target = learned(c, REVIEW[1])
    survivor = next(m for m in c.memories() if m.id == survivor.id)
    assert not c.propose_memory_supersession(
        survivor.id, target.id, old_revision=survivor.revision,
        new_revision=target.revision, merged_rule=True)
    assert any(m.id == survivor.id for m in live_rules(c))


async def test_flagged_copies_of_one_wording_wait_for_the_owner(tmp_path):
    """Matching text is no proof a stored dispute was a false alarm (a real
    one can settle into copies of one wording): flagged copies are never
    folded; only the owner's answer clears the flag."""
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    upper, lower = "When reviewing: read the diff first.", "when reviewing: read the diff first."
    learned(a, upper)
    learned(b, lower)
    sync(a, b)
    flag_conflicted(a, *(m.id for m in live_rules(a)))
    await synth(a, Reply()).merge_duplicate_rules()
    assert len(live_rules(a)) == 2


async def test_unflagged_copies_still_fold_beside_a_flagged_oldest_copy(tmp_path):
    """The oldest copy carries a dispute flag; two later unflagged copies of
    the same wording still fold into one another, with no model call, and
    the flagged copy waits for the owner."""
    a, b, c = (SkillStore(tmp_path / n) for n in "abc")
    oldest = learned(a, "When reviewing: read the diff first.")
    learned(b, "when reviewing: read the diff first.")
    learned(c, "When reviewing: READ the diff first.")
    sync(a, b)
    sync(a, c)
    assert len(live_rules(a)) == 3
    flag_conflicted(a, oldest.id)
    reply = Reply()
    await synth(a, reply).merge_duplicate_rules()
    left = live_rules(a)
    assert len(left) == 2 and oldest.id in {m.id for m in left}
    assert reply.prompts == []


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
    for store in (a, b):
        rules = live_rules(store)
        assert sorted(m.text for m in rules) == sorted(FINAL)
        assert not any(m.conflicted for m in rules)


async def test_two_workers_that_keep_different_rules_of_a_set_lose_neither(tmp_path):
    """Different answers on two workers: each keeps a different review
    variant. After syncing, a review rule is still live and undisputed on
    both, and no rule's text is lost."""
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    seed(a)
    b._facts.merge(a._facts.export())
    await synth(a, Reply(merge_reviews)).merge_duplicate_rules()
    await synth(b, Reply(lambda p: merge_reviews(p, keep_review=1))).merge_duplicate_rules()
    for _ in range(2):
        sync(a, b)
    for store in (a, b):
        rules = live_rules(store)
        usable = {m.text for m in rules if not m.conflicted}
        assert usable & {REVIEW[0], REVIEW[1]}
        assert {NOTIFY[0], UNRELATED, OWNER_REVIEW} <= usable
        snapshot = store._facts.snapshot()
        kept_text = {e["text"] for e in snapshot["entries"] + snapshot["archived"]}
        assert set(REVIEW) <= kept_text
    assert ({m.text for m in live_rules(a) if not m.conflicted}
            == {m.text for m in live_rules(b) if not m.conflicted})


async def test_two_workers_that_kept_each_others_rule_lose_neither(tmp_path):
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    texts = ["When a review is scoped: assess only the diff.", "When the review is scoped: assess only a diff."]
    first, second = learned(a, texts[0]), learned(a, texts[1])
    b._facts.merge(a._facts.export())
    b_first, b_second = (next(m for m in b.memories() if m.text == t) for t in texts)
    assert synth(a)._merge_into(first, [second], [], {})
    assert synth(b)._merge_into(b_second, [b_first], [], {})
    a._facts.merge(b._facts.export())
    assert sorted(m.text for m in live_rules(a)) == sorted(texts)


@pytest.mark.parametrize("first_sync", ["a_to_b", "b_to_a"])
async def test_an_owners_keep_on_one_worker_wins_over_a_merge_on_another(tmp_path, first_sync):
    """Worker A folds a copy away while the owner keeps that copy on worker
    B: after syncing either way round, both workers hold it live and kept,
    and stay that way."""
    a, b = SkillStore(tmp_path / "a"), SkillStore(tmp_path / "b")
    learned(a, NOTIFY[1])
    copy = learned(a, NOTIFY_COPY)
    b._facts.merge(a._facts.export())
    await synth(a, Reply()).merge_duplicate_rules()
    assert copy.id in archived(a)
    b_copy = next(m for m in b.memories() if m.text == NOTIFY_COPY)
    b.save_memory(NOTIFY_COPY, memory_id=b_copy.id, expected_revision=b_copy.revision,
                  protected=True, provenance="user", key=b_copy.key, when=OWNER_WHEN)
    pair = [(b, a), (a, b)] if first_sync == "a_to_b" else [(a, b), (b, a)]
    for _ in range(2):
        for target, source in pair:
            target._facts.merge(source._facts.export())
    for store in (a, b):
        rules = {m.text: m for m in live_rules(store)}
        assert set(rules) == {NOTIFY[1], NOTIFY_COPY}
        assert rules[NOTIFY_COPY].protected and not rules[NOTIFY_COPY].conflicted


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
    answer = (f'<merge-rules keep="{first.id}" replaces="{second.id} {gpt.id}"/>'
              f'<merge-rules keep="{third.id}" replaces="{second.id}"/>'
              f'<merge-rules keep="{gpt_two.id}" replaces="m999"/>')
    await synth(store, Reply(lambda p: answer)).merge_duplicate_rules()
    assert {m.id for m in live_rules(store)} == {first.id, third.id, gpt.id, gpt_two.id}
    assert set(archived(store)) == {second.id}

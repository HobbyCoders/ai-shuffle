"""Memory health: model-free checks and safe repairs over one fact store.

The host runs :func:`run` on a schedule and after curation. It reads the
store (facts, archive, loss counters, meta.json, the journal and the pass
log), repairs what is safe to repair, and records the outcome in
``memory-health.json`` beside the store. That file is local to this worker
and never replicated.

Repairs only retire unprotected facts into the archive, where Recall still
finds them and a later save brings them back. They never touch a fact the
user asked to keep, and never decide what a fact means: exact duplicates
and unconfirmed harvests nobody used are mechanical; near-duplicates are
only reported.

Every signal is ``healthy`` or ``attention`` with one plain sentence. The
thresholds below are first estimates, not tuned values, so attention alone
is shown in Settings, Memory; only an ``alert`` (memory lost or refused)
raises a notification.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from fluid.codemode import facts, reflection
from fluid.codemode.continual import MIN_NEW_ENTRIES
from fluid.codemode.skills import (
    JOURNAL_HIGH_VALUE_KINDS,
    JOURNAL_LOSS_FILE,
    JOURNAL_LOSS_KINDS,
    SkillStore,
    atomic_write_text,
    read_journal_loss,
)

HEALTH_FILE = "memory-health.json"
DAY = 86400.0

# Learner: activity in this window with no fact written for LEARNER_QUIET.
ACTIVITY_WINDOW = 7 * DAY
ACTIVE_MIN_USER_ENTRIES = 5
LEARNER_QUIET = 14 * DAY
FAILED_PASS_SHARE = 0.5
MIN_PASSES_TO_JUDGE = 4
# Coverage: journal entries the overflow reap dropped unread, as a share of
# what the learner took in over COVERAGE_WINDOW (read, filtered as low value,
# or dropped). journal_loss.json holds a running total only, so each run
# keeps a few (time, total) samples in the health state to measure growth,
# and beside them (time, {kind: total}) samples of its dropped_by_kind split.
COVERAGE_WINDOW = 3 * DAY
DROPPED_SHARE = 0.1
LOSS_SAMPLE_EVERY = 3 * 3600.0
LOSS_SAMPLES_KEPT = 64
# Usage: share of settled facts (older than USAGE_GRACE) never recalled and
# whose text no current snapshot shows. An index line names a fact by its
# when-line without its text, so being listed there is not a use; only an
# ALWAYS memory or an identity line (``full_text_ids``) or a Recall is.
USAGE_GRACE = 7 * DAY
USAGE_MIN_FACTS = 20
UNUSED_SHARE = 0.5
# Harvested (tool-provenance) facts.
CHURN_MIN_REVISIONS = 10
CHURN_PER_WEEK = 3.0
# A fact not rewritten for this long has stopped churning (#1814: two legacy
# shared environment facts kept the signal raised long after their rewrites
# stopped, because lifetime revisions only fall below the rate with age).
CHURN_QUIET = 7 * DAY
# How many unconfirmed facts there are is reported, not counted as needing
# attention (#1814): they are the learner's tool-derived facts and the
# environment harvests, held until a session confirms them or one goes
# unused long enough for the repair below to archive it. Nothing the owner
# can do changes the count.
STALE_UNCONFIRMED_AGE = 30 * DAY
STALE_UNCONFIRMED_QUIET = 14 * DAY
# Near-duplicates: shared content words.
NEAR_DUPLICATE_SIMILARITY = 0.8
NEAR_DUPLICATE_MIN_WORDS = 4
NEAR_DUPLICATE_GROUPS = 5
# Capacity.
FULL_SHARE = 0.9
# Snapshot: bounded by design, Recall finds the rest. Leaving facts out is
# reported, not counted as needing attention (#1814); a snapshot that shows
# nothing although facts are in scope is.
# Curation and protected facts.
CURATION_WINDOW = 14 * DAY
CURATION_FAILED_STREAK = 3
PROTECTED_WINDOW = 14 * DAY
# Saves.
SAVE_WINDOW = 7 * DAY
# State retention.
REPAIR_KEEP = 30 * DAY
RENOTIFY_AFTER = DAY

LABELS = {
    "learner": "Learning",
    "usage": "Facts in use",
    "unconfirmed": "Unconfirmed facts",
    "duplicates": "Duplicates",
    "capacity": "Capacity",
    "snapshot": "Session snapshot",
    "curation": "Curation",
    "protected": "Your saved facts",
    "saves": "Saving",
    "conflicts": "Possible conflicts",
    "when": "Memory when-lines",
    "delivery": "Just-in-time delivery",
    "act_rules": "Rules stated before acting",
}

_WORD = re.compile(r"[a-z0-9]{4,}")


def _signal(sid: str, attention: bool, reason: str, *, alert: bool = False, note: bool = False,
            **detail) -> dict:
    """``alert`` marks an attention the owner is notified about: memory was
    lost or refused (user-saved facts gone, saves failing, the store full,
    conversation dropped unread). Every other attention is shown in
    Settings, Memory only. Raising the bell for each heuristic signal kept
    notifying about things nobody could act on, one signal after another.

    ``note`` marks a healthy signal whose reason the owner should still be
    able to read (past permanent deletions, unknown earlier history), so
    "Healthy" is not read as "nothing was lost". It never notifies."""
    return {"id": sid, "label": LABELS[sid], "state": "attention" if attention else "healthy",
            "alert": bool(attention and alert), "note": bool(note and not attention),
            "reason": reason, "detail": detail}


def alert_signals(state: dict) -> list[dict]:
    """The signals in ``state`` that warrant a notification."""
    return [s for s in state.get("signals", []) if isinstance(s, dict)
            and s.get("state") == "attention" and s.get("alert")]


def _plural(n: int, word: str, plural: str | None = None) -> str:
    return f"{n} {word if n == 1 else (plural or word + 's')}"


def load_state(store) -> dict:
    """The last recorded health state, or {} when none (or unreadable)."""
    try:
        doc = json.loads((Path(store.root) / HEALTH_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _save_state(store, state: dict) -> None:
    atomic_write_text(Path(store.root) / HEALTH_FILE, json.dumps(state, ensure_ascii=False, indent=1))


def _log_rows(store, since: float) -> list[dict]:
    """Learner pass rows newer than ``since`` (the log is already bounded)."""
    rows = []
    try:
        lines = (Path(store.root) / ".synthesis-log.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return rows
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and float(row.get("ts") or 0) >= since:
            rows.append(row)
    return rows


def _oldest_log_ts(store) -> float | None:
    rows = _log_rows(store, 0.0)
    stamps = [float(r.get("ts") or 0) for r in rows if r.get("ts")]
    return min(stamps) if stamps else None


#: Pass-log kinds that are the learner reading chats: session reflection, and
#: the continuous learner's passes in logs written before it.
LEARNER_KINDS = ("synthesis", "reflection")


def _looked(row: dict) -> bool:
    """A reflection that read a chat and found no reason to call a model.
    Not a pass (nothing was paid for), but the learner did its job."""
    return row.get("kind") == "reflection" and row.get("reason") == "no_signal"


def _budget_skipped(row: dict) -> bool:
    return str(row.get("error") or "").startswith("InferenceBudgetExhausted")


def _counts_as_failure(row: dict) -> bool | None:
    """True for a failed pass, False for one that ran, None for neither
    (no model call: a held lock, a spent daily budget, or a slice of
    low-value entries only)."""
    error = str(row.get("error") or "")
    if row.get("ran") is False or error.startswith("skipped:"):
        return None
    if _budget_skipped(row) and not row.get("consumed"):
        return None  # a budget stop after some projects were read did run
    if error and not row.get("consumed"):
        return True
    return False


def _words(text: str) -> frozenset[str]:
    return frozenset(_WORD.findall((text or "").lower()))


def _scopes(entries: list[dict]) -> list[str]:
    scopes = sorted({e.get("scope", "global") for e in entries} - {"global"})
    return scopes or ["global"]


def _snapshot_plans(store, entries) -> dict[str, dict]:
    """Snapshot plan per scope a session can see: each project scope (with
    global facts), or global alone when no fact is project-scoped."""
    models = [store._facts._entry(e) for e in entries]
    return {scope: store.memory_snapshot_plan(scope, entries=models) for scope in _scopes(entries)}


def _exact_duplicate_groups(entries: list[dict]) -> list[list[dict]]:
    """Facts repair may fold into one: the same text, character for
    character, in the same scope, key and worker. Text that differs only in
    case or spacing can name different things (``Config.toml`` and
    ``config.toml``), so it is at most a near duplicate, which is only
    reported. A keyed fact is its own slot (a behaviour rule for another
    model family, or another key that happens to hold the same value), and a
    worker-only copy does not serve the workers a shared copy does, so
    neither is a duplicate of the other."""
    groups: dict[tuple, list[dict]] = {}
    for e in entries:
        if not e.get("conflicted"):
            groups.setdefault((e.get("scope", "global"), e["text"],
                               e.get("key") or None, e.get("worker") or None), []).append(e)
    return [g for g in groups.values() if len(g) > 1]


def _near_duplicate_groups(entries: list[dict]) -> list[list[str]]:
    """Clusters of different facts in one scope that share most content
    words. Reported only: whether they mean the same thing is a judgment."""
    items = [(e["id"], e.get("scope", "global"), _words(e["text"])) for e in entries
             if not e.get("conflicted")]
    items = [i for i in items if len(i[2]) >= NEAR_DUPLICATE_MIN_WORDS]
    parent = {i[0]: i[0] for i in items}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for n, (a, scope_a, words_a) in enumerate(items):
        for b, scope_b, words_b in items[n + 1:]:
            if scope_a != scope_b:
                continue
            union = len(words_a | words_b)
            if union and len(words_a & words_b) / union >= NEAR_DUPLICATE_SIMILARITY:
                parent[find(a)] = find(b)
    clusters: dict[str, list[str]] = {}
    for item_id in parent:
        clusters.setdefault(find(item_id), []).append(item_id)
    return [sorted(c) for c in clusters.values() if len(c) > 1]


def _local(doc: dict, bucket: str = "entries") -> list[dict]:
    """Facts that apply on this worker. Another worker's environment facts
    replicate here but are judged and repaired only on their own worker."""
    return [e for e in doc[bucket] if facts.visible_on(e, doc.get("store_id"))]


def _keeper_order(e: dict):
    # Replicated fields only, so every worker keeps the same copy and the
    # retirements cannot cross (each side retiring the other's keeper).
    return (not e.get("protected"), not e.get("durable"), float(e.get("created_at") or 0), facts.global_id(e))


# ─── repairs ────────────────────────────────────────────────────────────────

def repair(store, *, now: float | None = None) -> list[dict]:
    """Safe, reversible repairs. Returns ``[{"kind", "count", "at", "ids"}]``
    for what changed. Every repair is a retirement into the archive."""
    now = time.time() if now is None else now
    done: list[dict] = []
    doc = store._facts.snapshot()
    merged = []
    for group in _exact_duplicate_groups(_local(doc)):
        _keeper, *rest = sorted(group, key=_keeper_order)
        for e in rest:
            if e.get("protected"):
                continue  # two user-saved copies stay; the user decides
            try:
                if store.retire_memory(e["id"], reason="duplicate", expected_revision=e.get("revision", 1),
                                       automatic=True):
                    merged.append(e["id"])
            except ValueError:
                continue  # changed since it was read; the next run looks again
    if merged:
        done.append({"kind": "duplicates", "count": len(merged), "at": now, "ids": merged})
    doc = store._facts.snapshot()
    live = [e for e in _local(doc) if not e.get("conflicted")]
    # Only a fact whose text a snapshot shows is in use without a Recall; an
    # index-only line (its when-line) is not, so an unconfirmed harvest
    # nobody recalled is archived even while the index lists it.
    shown = set()
    for plan in _snapshot_plans(store, live).values():
        shown.update(plan["full_text_ids"])
    stale = []
    for e in live:
        if (e.get("provenance") == "tool" and not e.get("protected") and not e.get("durable")
                and not int(e.get("uses") or 0) and not float(e.get("last_recalled_at") or 0)
                and now - float(e.get("created_at") or now) >= STALE_UNCONFIRMED_AGE
                and now - float(e.get("updated_at") or now) >= STALE_UNCONFIRMED_QUIET
                and e["id"] not in shown):
            try:
                if store.retire_memory(e["id"], reason="unconfirmed", expected_revision=e.get("revision", 1),
                                       automatic=True):
                    stale.append(e["id"])
            except ValueError:
                continue
    if stale:
        done.append({"kind": "unconfirmed", "count": len(stale), "at": now, "ids": stale})
    return done


def describe_repair(event: dict) -> str:
    n = int(event.get("count") or 0)
    if event.get("kind") == "duplicates":
        return f"Archived {_plural(n, 'exact duplicate')}."
    if event.get("kind") == "unconfirmed":
        return f"Archived {_plural(n, 'unconfirmed fact')} nobody used."
    return f"Repaired {n}."


# ─── signals ────────────────────────────────────────────────────────────────

def check(store, *, now: float | None = None, learning_enabled: bool = True,
          previous: dict | None = None) -> dict:
    """Compute every signal. Read-only; the caller decides what to persist."""
    now = time.time() if now is None else now
    previous = previous or {}
    doc = store._facts.snapshot(read_only=True)
    live = _local(doc)
    plans = _snapshot_plans(store, [e for e in live if not e.get("conflicted")])
    # The journal loss counters mean something else under each learner (the
    # continuous one read every line, reflection reads conversation only):
    # readings taken under the other one are not compared with today's. A
    # state without the basis predates it: every dropped line counted then.
    basis = reflection.learner_mode()
    if previous.get("journal_loss_basis", reflection.CONTINUOUS) != basis:
        previous = {**previous, "journal_loss_samples": [], "journal_loss_kind_samples": []}
    learner = _learner_signal(store, now, learning_enabled, previous)
    samples = learner.pop("samples", previous.get("journal_loss_samples") or [])
    kind_samples = learner.pop("kind_samples", previous.get("journal_loss_kind_samples") or [])
    archive_samples, archive_loss = _archive_loss_samples(doc, now, previous)
    signals = [
        learner,
        _usage_signal(live, plans, now),
        _unconfirmed_signal(live, now),
        _duplicates_signal(live),
        # Capacity is the whole document, every worker's facts included.
        _capacity_signal(store, doc["entries"], doc["archived"], archive_loss, now=now),
        _snapshot_signal(plans),
        _curation_signal(store, now),
    ]
    protected_signal, protected_ids, lost = _protected_signal(doc, previous, now)
    signals.append(protected_signal)
    signals.append(_saves_signal(store, now))
    signals.append(_conflicts_signal(live))
    signals.append(_when_signal(store, live + _local(doc, "archived")))
    signals.append(_delivery_signal(store))
    signals.append(_act_rules_signal(plans))
    attention = [s for s in signals if s["state"] == "attention"]
    return {
        "state": "attention" if attention else "healthy",
        "checked_at": now,
        "signals": signals,
        "protected_ids": protected_ids,
        "lost_protected": lost,
        "journal_loss_samples": samples,
        "journal_loss_kind_samples": kind_samples,
        "journal_loss_basis": basis,
        "archive_loss_samples": archive_samples,
    }


def _loss_samples(store, now, previous) -> tuple[list[list], int, int | None, int | None, bool]:
    """``(samples, dropped_total, dropped_in_window, low_value_in_window, reset)``.

    ``samples`` are the ``[at, dropped_unsynthesized, dropped_low_value,
    generation]`` readings to keep, this run's included (states written by
    earlier builds hold ``[at, total]`` pairs). ``dropped_in_window`` is the
    growth since the newest sample at least COVERAGE_WINDOW old (or the oldest
    one, while the history is shorter), None with no earlier sample to compare
    against. ``low_value_in_window`` is the growth of the low-value count
    against that same baseline, None when the baseline predates it. ``reset``
    says the record was rebuilt since the baseline; :func:`_coverage` then
    distrusts both deltas.
    """
    record = read_journal_loss(Path(store.root) / JOURNAL_LOSS_FILE) or {}
    total = int(record.get("dropped_unsynthesized") or 0)
    # A record without the key has had no drop by a build that counts them,
    # so every drop measured from a sample this build took is counted.
    low = int(record.get("dropped_low_value") or 0)
    generation = record.get("generation") or ""
    kept = []
    for sample in previous.get("journal_loss_samples") or []:
        if (isinstance(sample, list) and 2 <= len(sample) <= 4 and sample[0] <= now
                and all(isinstance(v, (int, float)) for v in sample[:3])):
            gen = sample[3] if len(sample) == 4 and isinstance(sample[3], str) else ""
            kept.append([float(sample[0]), *(int(v) for v in sample[1:3]), *([gen] if len(sample) == 4 else [])])
    kept.sort(key=lambda s: s[0])
    dropped = low_dropped = None
    reset = False
    if kept:
        older = [s for s in kept if s[0] <= now - COVERAGE_WINDOW]
        baseline = older[-1] if older else kept[0]
        # Counters only grow while a record lives: any reading since the
        # baseline above the current counts, or from another generation,
        # means it was rebuilt.
        reset = any(
            total < s[1] or (len(s) >= 3 and low < s[2])
            or (len(s) == 4 and s[3] and generation and s[3] != generation)
            for s in kept if s[0] >= baseline[0])
        dropped = total - baseline[1]
        low_dropped = low - baseline[2] if len(baseline) >= 3 else None
    if not kept or now - kept[-1][0] >= LOSS_SAMPLE_EVERY:
        kept.append([now, total, low, generation])
    # Keep the window, plus the newest sample before it as the baseline.
    start = max((i for i, s in enumerate(kept) if s[0] <= now - COVERAGE_WINDOW), default=0)
    return kept[start:][-LOSS_SAMPLES_KEPT:], total, dropped, low_dropped, reset


def _kind_samples(
    store: SkillStore, now: float, previous: dict,
) -> tuple[list, dict[str, int] | None, dict[str, int], bool]:
    """``(kind_samples, dropped_by_kind_in_window, current_split, reset)``,
    kept like :func:`_loss_samples` keeps totals: ``[at, {kind: dropped}]``
    from ``journal_loss.json``'s ``dropped_by_kind``. The window value is None
    with no earlier sample; a store upgraded from a build without the split
    starts counting from its first one. ``reset`` is a kind count below any
    reading since the baseline."""
    record = read_journal_loss(Path(store.root) / JOURNAL_LOSS_FILE) or {}
    split = record.get("dropped_by_kind") or {}
    current = {k: int(split.get(k) or 0) for k in JOURNAL_LOSS_KINDS}
    kept = []
    for sample in previous.get("journal_loss_kind_samples") or []:
        if (isinstance(sample, list) and len(sample) == 2 and isinstance(sample[0], (int, float))
                and isinstance(sample[1], dict) and sample[0] <= now):
            counts = {k: sample[1].get(k, 0) for k in JOURNAL_LOSS_KINDS}
            kept.append([
                float(sample[0]),
                {k: v for k, v in counts.items() if type(v) is int and v > 0},
            ])
    kept.sort(key=lambda s: s[0])
    window = None
    reset = False
    if kept:
        older = [s for s in kept if s[0] <= now - COVERAGE_WINDOW]
        baseline = older[-1] if older else kept[0]
        reset = any(current[k] < s[1].get(k, 0)
                    for s in kept if s[0] >= baseline[0] for k in JOURNAL_LOSS_KINDS)
        window = {k: current[k] - baseline[1].get(k, 0) for k in JOURNAL_LOSS_KINDS}
        window = {k: v for k, v in window.items() if v}
    if not kept or now - kept[-1][0] >= LOSS_SAMPLE_EVERY:
        kept.append([now, {k: v for k, v in current.items() if v}])
    start = max((i for i, s in enumerate(kept) if s[0] <= now - COVERAGE_WINDOW), default=0)
    return kept[start:][-LOSS_SAMPLES_KEPT:], window, {k: v for k, v in current.items() if v}, reset


def _coverage(store, now, previous) -> dict:
    """What the learner took in over COVERAGE_WINDOW, from the pass log and
    the journal loss record."""
    rows = [r for r in _log_rows(store, now - COVERAGE_WINDOW) if r.get("kind") in LEARNER_KINDS]
    read = sum(int(r.get("consumed") or 0) for r in rows if _counts_as_failure(r) is False)
    # A chat the gate read and left alone was taken in too (its user turns).
    filtered = sum(int(r.get("filtered") or 0) + (int(r.get("turns") or 0) if _looked(r) else 0)
                   for r in rows)
    skipped = [r for r in rows if _budget_skipped(r) and not r.get("consumed")]
    # Days the budget ran out: the store records them (a paced learner stops
    # before it is refused, so it rarely writes a budget-skip row), and older
    # stores only have the rows.
    today = int(now // DAY)
    days = {int(float(r.get("ts") or 0) // DAY) for r in rows if _budget_skipped(r)}
    try:
        days.update(store._facts.inference_budget_spent_days())
    except Exception:  # noqa: BLE001 — an unreadable document is reported elsewhere
        pass
    budget_days = len({d for d in days if 0 <= today - d < round(COVERAGE_WINDOW / DAY)})
    samples, total, dropped, low_value, reset = _loss_samples(store, now, previous)
    kind_samples, by_kind, split, kind_reset = _kind_samples(store, now, previous)
    if reset or kind_reset:
        # The record was rebuilt in the window: what it lost before that is
        # unknown, so nothing is called harmless, and everything the new
        # record holds counts, conversation included.
        dropped, low_value, by_kind = total, None, split
    return {"read_3d": read, "filtered_3d": filtered, "dropped_3d": dropped,
            "dropped_3d_low_value": low_value, "dropped_3d_by_kind": by_kind,
            "dropped_total": total, "budget_skips_3d": len(skipped),
            "budget_spent_days_3d": budget_days, "samples": samples,
            "kind_samples": kind_samples}


def _learner_signal(store, now, learning_enabled, previous=None) -> dict:
    if not learning_enabled:
        return _signal("learner", False, "Background learning is off.")
    coverage = _coverage(store, now, previous or {})
    signal = _learner_outcome(store, now, coverage)
    signal["samples"] = coverage["samples"]
    signal["kind_samples"] = coverage["kind_samples"]
    return signal


def _learner_outcome(store, now, coverage) -> dict:
    try:
        recent_user = sum(
            1 for e in store.journal_entries()
            if e.get("kind") in ("user", "remember") and float(e.get("ts") or 0) >= now - ACTIVITY_WINDOW
        )
        pending = max(0, store.journal_count() - store.synth_cursor())
    except Exception:  # noqa: BLE001 — an unreadable journal is not activity
        recent_user, pending = 0, 0
    week = [r for r in _log_rows(store, now - ACTIVITY_WINDOW) if r.get("kind") in LEARNER_KINDS]
    outcomes = [_counts_as_failure(r) for r in week]
    outcomes = [o for o in outcomes if o is not None]
    passes, failed = len(outcomes), sum(outcomes)
    looked = sum(1 for r in week if _looked(r))
    detail = {"recent_user_entries": recent_user, "pending_entries": pending,
              "passes_7d": passes, "failed_passes_7d": failed, "chats_without_signal_7d": looked,
              **{k: v for k, v in coverage.items() if k not in ("samples", "kind_samples")}}
    budget_days = coverage["budget_spent_days_3d"]
    # Said on every outcome below: a spent budget is why entries wait or drop.
    budget_note = (
        f" The daily learning budget ran out on {_plural(budget_days, 'day')} of the last 3."
        if budget_days else ""
    )
    dropped = coverage["dropped_3d"]
    taken_in = coverage["read_3d"] + coverage["filtered_3d"] + (dropped or 0)
    trimmed_note = ""
    if dropped and dropped >= MIN_NEW_ENTRIES and dropped >= DROPPED_SHARE * taken_in:
        # The reap drops successful code cells and tool calls first and keeps
        # failed work, conversation and friction for last. When the loss
        # record counts every dropped entry as such (``dropped_low_value``,
        # measured against the same baseline), that is the reap working as
        # designed, not a loss: the learner filters most of them as low value
        # when it does read them. It is said, and the other learner checks
        # still run. Anything else dropped is attention; only conversation
        # or friction dropped unread notifies the owner.
        by_kind = coverage["dropped_3d_by_kind"] or {}
        high = sum(by_kind.get(k, 0) for k in JOURNAL_HIGH_VALUE_KINDS)
        low_value = coverage["dropped_3d_low_value"]
        if not high and low_value is not None and low_value >= dropped:
            trimmed_note = (
                f" {dropped} low-value entries (successful code cells and tool calls) were "
                "trimmed unread in the last 3 days; no conversation was lost.")
        else:
            high_note = (
                f" {high} user/assistant/friction"
                f" {'entry' if high == 1 else 'entries'} dropped unread."
                if high else ""
            )
            return _signal(
                "learner", True,
                f"The learner read {coverage['read_3d']} of {taken_in} journal entries in the "
                f"last 3 days; {dropped} were dropped unread." + high_note + budget_note,
                alert=bool(high), **detail)
    signal = _learner_state(store, now, detail, budget_note, pending, recent_user, passes, failed,
                            looked)
    signal["reason"] += trimmed_note
    return signal


def _learner_state(store, now, detail, budget_note, pending, recent_user, passes, failed,
                   looked=0) -> dict:
    """The learner's outcome apart from journal coverage. ``looked`` counts
    the chats reflection read and found nothing to learn from: the learner
    ran on them, so they are neither "has not run" nor silence."""
    try:
        spent_today = int(now // DAY) in store._facts.inference_budget_spent_days()
    except Exception:  # noqa: BLE001 — unreadable: say nothing about the budget
        spent_today = False
    detail["budget_spent_today"] = spent_today
    if spent_today and pending:
        # Idle by design, not broken: the passes resume at 00:00 UTC.
        return _signal(
            "learner", False,
            f"Learning is idle until the daily budget resets at 00:00 UTC; "
            f"{_plural(pending, 'journal entry', 'journal entries')} "
            f"{'is' if pending == 1 else 'are'} waiting." + budget_note, **detail)
    if recent_user < ACTIVE_MIN_USER_ENTRIES and not passes:
        return _signal("learner", False, "Too little recent activity to judge." + budget_note, **detail)
    if not passes and not looked and pending >= MIN_NEW_ENTRIES:
        return _signal("learner", True, "Learning has not run despite recent sessions." + budget_note,
                       **detail)
    if passes >= MIN_PASSES_TO_JUDGE and failed / passes >= FAILED_PASS_SHARE:
        return _signal("learner", True, f"{failed} of {passes} learning passes this week failed.",
                       **detail)
    last_write = float(store.learner_yield().get("last_write_at") or 0)
    detail["last_write_at"] = last_write or None
    oldest = _oldest_log_ts(store)
    running_long_enough = oldest is not None and now - oldest >= LEARNER_QUIET
    # Silence is judged on passes that ran: a week in which every chat was
    # read and held nothing to learn is the learner working, however long
    # ago it last saved a fact.
    if passes and running_long_enough and now - last_write >= LEARNER_QUIET:
        return _signal("learner", True, "The learner saved no fact in 14 days of sessions." + budget_note,
                       **detail)
    if last_write and now - last_write < LEARNER_QUIET:
        return _signal("learner", False, "The learner is saving facts." + budget_note, **detail)
    return _signal("learner", False, "The learner is running." + budget_note, **detail)


def _when_signal(store, entries: list[dict]) -> dict:
    """Facts without a written when-line (listed by a derived one). A count,
    never an attention: triggers are set when a fact is saved."""
    from fluid.codemode.facts import written_when
    no_when = sum(1 for e in entries if not written_when(e))
    reason = (f"{no_when} memories still have no when-line" if no_when
              else "All memories have a when-line.")
    return _signal("when", False, reason, missing=no_when)


def _delivery_signal(store) -> dict:
    """Just-in-time deliveries counted on this worker (jit_delivery): how
    many facts reached a session mid-task, how many only late, and how many
    were the full text of a rule whose summary the session's index already
    listed (detail, not a miss). A count, never an attention: phases 2-3 of
    Memory v3 read it for the lifecycle."""
    from fluid.codemode import jit_delivery
    totals = jit_delivery.counts(store).get("totals") or {}
    on_time = int(totals.get(jit_delivery.ON_TIME, 0) or 0)
    late = int(totals.get(jit_delivery.LATE, 0) or 0)
    detail = int(totals.get(jit_delivery.DETAIL, 0) or 0)
    kinds = {k: int(totals.get(k, 0) or 0) for k in ("command", "path", "tool", "words")}
    total = on_time + late + detail
    reason = (f"{total} just-in-time deliveries ({late} late"
              + (f"; {detail} were the detail of a rule already in the index" if detail else "")
              + ")." if total else "No just-in-time deliveries yet.")
    return _signal("delivery", False, reason, on_time=on_time, late=late, detail=detail, **kinds)


def _act_rules_signal(plans) -> dict:
    """Act-time rules (a command, path or tool trigger) and whether each
    snapshot lists them with their summary. Past ACT_SUMMARY_CHARS a rule
    falls back to its plain when-line, so it reaches the agent only with a
    tool's result; informational, never an attention."""
    from fluid.codemode.skills import ACT_SUMMARY_CHARS
    worst = max(plans.values(), key=lambda p: (p.get("act_unfit", 0), p.get("act_time", 0)), default={})
    total, unfit = int(worst.get("act_time", 0)), int(worst.get("act_unfit", 0))
    detail = {"act_time": total, "unfit": unfit, "cap": ACT_SUMMARY_CHARS}
    if not total:
        return _signal("act_rules", False, "No saved rule names a command, file or tool.", **detail)
    if unfit:
        return _signal("act_rules", False,
                       f"{_plural(unfit, 'act-time rule')} of {total} did not fit the "
                       f"{ACT_SUMMARY_CHARS:,}-character summary room and "
                       f"{'is' if unfit == 1 else 'are'} listed by when-line only; shorten "
                       "summaries or merge rules so each is stated before the action.",
                       note=True, **detail)
    return _signal("act_rules", False,
                   "The act-time rule is listed with its summary." if total == 1 else
                   f"All {total} act-time rules are listed with their summary.", **detail)


def _usage_signal(live, plans, now) -> dict:
    # Recalled, or shown in full (see USAGE_GRACE): an index line is not a use.
    shown = set()
    for plan in plans.values():
        shown.update(plan["full_text_ids"])
    settled = [e for e in live if now - float(e.get("created_at") or now) >= USAGE_GRACE]
    unused = [e for e in settled if not int(e.get("uses") or 0) and e["id"] not in shown]
    detail = {"settled": len(settled), "never_used": len(unused)}
    if len(settled) < USAGE_MIN_FACTS:
        return _signal("usage", False, "Too few settled facts to judge.", **detail)
    if len(unused) / len(settled) >= UNUSED_SHARE:
        return _signal("usage", True,
                       f"{len(unused)} of {len(settled)} facts were never recalled or shown in full.", **detail)
    return _signal("usage", False, f"{len(settled) - len(unused)} of {len(settled)} facts are in use.", **detail)


def _unconfirmed_signal(live, now) -> dict:
    tool = [e for e in live if e.get("provenance") == "tool" and not e.get("protected")]
    churny = []
    for e in tool:
        revisions = int(e.get("revision") or 1)
        weeks = max(1.0, (now - float(e.get("created_at") or now)) / (7 * DAY))
        rewritten_lately = now - float(e.get("updated_at") or now) < CHURN_QUIET
        if (revisions >= CHURN_MIN_REVISIONS and (revisions - 1) / weeks >= CHURN_PER_WEEK
                and rewritten_lately):
            churny.append(e["id"])
    detail = {"unconfirmed": len(tool), "rewritten_often": len(churny),
              "max_revision": max((int(e.get("revision") or 1) for e in tool), default=0)}
    if churny:
        verb = "keeps" if len(churny) == 1 else "keep"
        return _signal("unconfirmed", True,
                       f"{_plural(len(churny), 'harvested fact')} {verb} getting rewritten.", **detail)
    if tool:
        days = round(STALE_UNCONFIRMED_AGE / DAY)
        return _signal("unconfirmed", False,
                       f"{_plural(len(tool), 'unconfirmed fact')}; unused ones are archived "
                       f"after {days} days.", **detail)
    return _signal("unconfirmed", False, "No unconfirmed facts.", **detail)


def _duplicates_signal(live) -> dict:
    exact = _exact_duplicate_groups(live)
    near = _near_duplicate_groups(live)
    detail = {"exact_groups": len(exact), "near_groups": len(near)}
    if len(near) >= NEAR_DUPLICATE_GROUPS:
        return _signal("duplicates", True, f"{len(near)} groups of facts say nearly the same thing.", **detail)
    if exact:
        return _signal("duplicates", False, f"{_plural(len(exact), 'fact')} saved more than once.", **detail)
    return _signal("duplicates", False, "No duplicates to merge.", **detail)


def _archive_loss_samples(doc, now, previous):
    """Bounded local observations of overflow AND expiry deletion events.

    Events are not distinct facts: a replica may replay a previously deleted
    copy. Never present this counter as an upper bound on historical loss.
    """
    losses = doc.get("losses") or {}
    overflow = max(0, int(losses.get("archive_dropped", 0) or 0))
    expired = max(0, int(losses.get("expired_archived", 0) or 0))
    total = overflow + expired
    stamps = [float(losses.get("last_" + name + "_at", 0) or 0)
              for name in ("archive_dropped", "expired_archived")]
    last = max(stamps)
    samples = []
    for sample in previous.get("archive_loss_samples", []):
        if (not isinstance(sample, list) or len(sample) not in (2, 3)
                or not all(isinstance(v, (int, float)) for v in sample)
                or not now - COVERAGE_WINDOW <= sample[0] < now):
            continue
        # Legacy samples counted overflow alone. They remain comparable only
        # when no expiry counter exists; otherwise start an unknown window.
        if len(sample) == 2:
            if expired:
                continue
            sample = [sample[0], sample[1], 0]
        samples.append(sample)
    reset = bool(samples and (overflow < samples[-1][1] or expired < samples[-1][2]))
    if reset:
        samples = []
    growth = max(0, total - sum(samples[0][1:])) if samples else None
    if not samples or now - samples[-1][0] >= LOSS_SAMPLE_EVERY:
        samples.append([now, overflow, expired])
    samples = samples[-LOSS_SAMPLES_KEPT:]
    # Read-side expiry cleanup can stamp a loss just after this check's
    # caller captured `now`; a small clock/processing margin keeps it recent.
    unknown = bool((overflow and (not stamps[0] or stamps[0] > now + 60))
                   or (expired and (not stamps[1] or stamps[1] > now + 60)))
    return samples, {
        "archive_dropped_total": overflow, "archive_expired_total": expired,
        "archive_deleted_total": total, "archive_dropped_in_window": growth,
        "archive_loss_window_days": COVERAGE_WINDOW / DAY,
        "archive_loss_counter_reset": reset, "last_archive_dropped_at": last or None,
        "archive_loss_recent": bool(total and (growth or now - COVERAGE_WINDOW <= last <= now + 60)),
        "archive_loss_time_unknown": unknown,
    }


def _archive_loss_reason(detail):
    """Describe recorded events without claiming distinct or all-time loss."""
    overflow = detail.get("archive_dropped_total", 0)
    expired = detail.get("archive_expired_total", 0)
    total = overflow + expired
    reset = detail.get("archive_loss_counter_reset")
    parts = []
    if reset:
        parts.append("The deletion record restarted, so earlier losses are unknown.")
    if total:
        # The archive has no size limit any more; an older build's overflow
        # count stays in the record and is still reported.
        how = (f"{overflow} at an older version's archive limit; {expired} a year after they expired"
               if overflow else "a year after they expired")
        parts.append(f"Automatic cleanup has recorded {_plural(total, 'permanent deletion')} of older facts "
                     f"({how}). "
                     "Some facts may be counted more than once; this is not the number of distinct facts lost. "
                     "Recall cannot recover a deleted copy.")
        if detail.get("archive_loss_time_unknown"):
            parts.append("Some older deletion times are unknown.")
        if detail.get("archive_loss_recent"):
            parts.append(f"Deletions were recorded within the past {COVERAGE_WINDOW / DAY:g} days.")
        elif not reset and not detail.get("archive_loss_time_unknown"):
            parts.append(f"No further archive deletions were recorded in the past {COVERAGE_WINDOW / DAY:g} days.")
    elif reset:
        parts.append("No automatic archive deletions are recorded since the restart.")
    parts.append("Facts you asked to keep are excluded from this automatic cleanup.")
    parts.append("There is no retention setting yet.")
    return " ".join(parts)


def _capacity_signal(store, live, archived, archive_loss=None, *, now=None) -> dict:
    now = time.time() if now is None else now
    tiers = {name: sum(1 for e in live if facts.tier(e) == name) for name in ("explicit", "agent")}
    archived_explicit = sum(1 for e in archived if e.get("protected"))
    storage = store._facts.storage_status()
    user_saved = tiers["explicit"] + archived_explicit
    detail = {**tiers, "explicit_cap": facts.MAX_EXPLICIT, "agent_cap": facts.MAX_AGENT_LIVE,
              "archived": len(archived), "archived_explicit": archived_explicit,
              "user_saved": user_saved, "bytes": int(storage.get("bytes") or 0),
              "storage": storage.get("state"), "journal_mode": storage.get("journal_mode"),
              **(archive_loss or {})}
    loss_reason = (_archive_loss_reason(detail)
                   if detail.get("archive_deleted_total") or detail.get("archive_dropped_total")
                   or detail.get("archive_expired_total") or detail.get("archive_loss_counter_reset") else "")
    record = store.memory_save_failures()
    failed = [t for t in record.get("storage_times", [])
              if isinstance(t, (int, float)) and 0 <= now - t < SAVE_WINDOW]
    primary = ""
    if failed:
        primary = "Recent memory saves failed; check available storage and the saved-fact limits."
        detail["refusal_event"] = f"storage:{record.get('storage', 0)}:{max(failed)}"
    if storage.get("state") == "migration_failed":
        # The import into SQLite failed: memories.json still serves every
        # read, untouched, and every write is refused until it succeeds.
        primary = (primary + " " if primary else "") + (
            "Memory could not be moved to its new storage, so it is read-only: "
            "saved facts are still used, but new ones are not saved. "
            f"({storage.get('reason')})")
        detail["refusal_event"] = "storage-migration"
    if user_saved >= facts.MAX_EXPLICIT:
        primary += (" " if primary else "") + (
            f"Memory is full: {user_saved} user-saved facts; new ones are refused until one is forgotten or merged.")
        rejected_at = float(record.get("last_rejected_at") or 0)
        if 0 <= now - rejected_at < SAVE_WINDOW:
            detail["refusal_event"] = f"full:{record.get('rejected', 0)}:{rejected_at}"
    elif user_saved >= FULL_SHARE * facts.MAX_EXPLICIT:
        primary += (" " if primary else "") + (
            f"User-saved facts are at {user_saved} of {facts.MAX_EXPLICIT}; at the limit new ones are refused.")
    if primary:
        return _signal("capacity", True, " ".join(p for p in (primary, loss_reason) if p), alert=True, **detail)
    if detail.get("archive_loss_recent"):
        return _signal("capacity", True, loss_reason, alert=True, **detail)
    # Full automatic tiers are normal bounded operation, not a permanent alarm.
    # Historical, unknown and reset observations remain visible without a bell.
    reason = f"{_plural(len(live), 'live fact')}; saves have room."
    if loss_reason:
        reason += " " + loss_reason
    return _signal("capacity", False, reason, note=bool(loss_reason), **detail)


def _snapshot_signal(plans) -> dict:
    scopes = [{"scope": scope, "in_scope": p["in_scope"], "shown": len(p["shown_ids"]),
               "omitted": p["over_budget"]} for scope, p in plans.items()]
    worst = max(scopes, key=lambda s: (s["omitted"], s["in_scope"]), default=None)
    detail = {"scopes": scopes}
    if not worst or not worst["in_scope"]:
        return _signal("snapshot", False, "No facts to show yet.", **detail)
    empty = next((s for s in scopes if s["omitted"] and not s["shown"]), None)
    if empty:
        return _signal("snapshot", True,
                       f"Sessions see none of {empty['in_scope']} facts; none fit the snapshot.", **detail)
    if worst["omitted"]:
        where = "in one project" if worst["scope"] != "global" else "overall"
        return _signal("snapshot", False,
                       f"Sessions see {worst['shown']} of {worst['in_scope']} facts {where}; "
                       "Recall finds the rest.", **detail)
    return _signal("snapshot", False, f"Sessions see {worst['shown']} of {worst['in_scope']} facts.", **detail)


def _curation_signal(store, now) -> dict:
    rows = [r for r in _log_rows(store, now - CURATION_WINDOW) if r.get("kind") == "consolidation"]
    outcomes = [o for o in (_counts_as_failure(r) for r in rows) if o is not None]
    streak = 0
    for failed in reversed(outcomes):
        if not failed:
            break
        streak += 1
    detail = {"passes_14d": len(outcomes), "failed_14d": sum(outcomes), "failed_streak": streak}
    if streak >= CURATION_FAILED_STREAK:
        return _signal("curation", True, f"The last {streak} curation passes failed.", **detail)
    if not outcomes:
        return _signal("curation", False, "No curation pass in the last two weeks.", **detail)
    return _signal("curation", False, "Curation passes are succeeding.", **detail)


def _protected_signal(doc, previous, now) -> tuple[dict, list[str], list[dict]]:
    current = sorted({facts.global_id(e) for e in doc["entries"] + doc["archived"]
                      if e.get("protected") and e.get("origin")})
    before = previous.get("protected_ids")
    vanished = []
    if isinstance(before, list):
        forgotten = doc.get("forgotten", "")
        tombstoned = {facts.global_id(t) for t in doc["tombstones"] if t.get("origin") and t.get("id")}
        vanished = [gid for gid in set(before) - set(current) if gid not in tombstoned
                    and not facts.barrier_contains(forgotten, "id:" + gid)]
    lost = [e for e in previous.get("lost_protected", []) if isinstance(e, dict)
            and now - float(e.get("at") or 0) < PROTECTED_WINDOW]
    if vanished:
        lost.append({"at": now, "count": len(vanished)})
    losses = doc.get("losses") if isinstance(doc.get("losses"), dict) else {}
    dropped_at = float(losses.get("last_explicit_dropped_at") or 0)
    missing = sum(int(e.get("count") or 0) for e in lost)
    detail = {"kept": len(current), "missing_14d": missing,
              "dropped_for_space": int(losses.get("explicit_dropped") or 0)}
    if missing:
        signal = _signal("protected", True,
                         f"{_plural(missing, 'user-saved fact')} disappeared without a Forget.",
                         alert=True, **detail)
    elif dropped_at and now - dropped_at < PROTECTED_WINDOW:
        signal = _signal("protected", True,
                         f"{_plural(detail['dropped_for_space'], 'user-saved fact')} "
                         f"{'was' if detail['dropped_for_space'] == 1 else 'were'} dropped for space.",
                         alert=True, **detail)
    else:
        kept = ("No user-saved facts yet." if not current else "The one user-saved fact is kept."
                if len(current) == 1 else f"All {len(current)} user-saved facts are kept.")
        signal = _signal("protected", False, kept, **detail)
    return signal, current, lost


def _saves_signal(store, now) -> dict:
    record = store.memory_save_failures()
    recent = [t for t in record.get("storage_times", []) if isinstance(t, (int, float)) and now - t < SAVE_WINDOW]
    detail = {"failed_7d": len(recent), "rejected_total": int(record.get("rejected") or 0)}
    if recent:
        detail["refusal_event"] = f"storage:{record.get('storage', 0)}:{max(recent)}"
        return _signal("saves", True, f"{_plural(len(recent), 'save')} failed to write this week.",
                       alert=True, **detail)
    return _signal("saves", False, "Saves are writing normally.", **detail)


def _conflicts_signal(live) -> dict:
    """Pairs of user-kept rules that share a trigger and disagree on a
    negation (triggers.possible_conflicts). Deterministic and informational:
    a hint for the owner, never attention."""
    from fluid.codemode.triggers import possible_conflicts
    pairs = possible_conflicts(live)
    detail = {"conflicts": len(pairs), "pairs": [list(p) for p in pairs[:10]]}
    if not pairs:
        return _signal("conflicts", False, "No saved rules look contradictory.", **detail)
    return _signal("conflicts", False,
                   f"{_plural(len(pairs), 'pair')} of your saved rules may contradict: each pair "
                   "fires in the same situation and only one side says not or never.",
                   note=True, **detail)


# ─── the scheduled run ─────────────────────────────────────────────────────

def run(store, *, now: float | None = None, learning_enabled: bool = True) -> dict:
    """Repair, check and record. Returns the recorded state plus ``notify``:
    True once per stretch of alerts (and at most once a day), so the
    host raises one notification, not one per check. Call
    :func:`mark_notified` after the notification is delivered."""
    now = time.time() if now is None else now
    previous = load_state(store)
    repairs = repair(store, now=now)
    result = check(store, now=now, learning_enabled=learning_enabled, previous=previous)
    kept = [r for r in previous.get("repairs", []) if isinstance(r, dict)
            and now - float(r.get("at") or 0) < REPAIR_KEEP]
    events = kept + [{k: v for k, v in r.items() if k != "ids"} for r in repairs]
    attention_since = previous.get("attention_since") if previous.get("state") == "attention" else None
    if result["state"] == "attention":
        attention_since = attention_since or now
    else:
        attention_since = None
    # Only an alert (see :func:`_signal`) starts a stretch the owner is told
    # about; other attention is shown in Settings, Memory without a bell.
    alerting = alert_signals(result)
    alert_since = previous.get("alert_since") if alerting else None
    if alerting and "alert_since" not in previous and previous.get("state") == "attention":
        # A state from a build before alerts: when every signal alerting now
        # was in attention then for the same reason, this is the stretch it
        # announced (or still has to), so it carries over instead of a second
        # bell. A signal with a new reason is new news and rings.
        before = {(s.get("id"), s.get("reason")) for s in previous.get("signals", [])
                  if isinstance(s, dict) and s.get("state") == "attention"}
        if {(s["id"], s["reason"]) for s in alerting} <= before:
            alert_since = previous.get("attention_since")
    prior_refusals = {s.get("detail", {}).get("refusal_event")
                      for s in alert_signals(previous)}
    new_refusal = any(s.get("detail", {}).get("refusal_event")
                      and s["detail"]["refusal_event"] not in prior_refusals for s in alerting)
    if new_refusal:
        alert_since = now  # a refused save is new news inside an old loss stretch
    elif alerting:
        alert_since = alert_since or now
    state = {
        "schema": 1,
        **result,
        "repairs": events[-50:],
        "attention_since": attention_since,
        "alert_since": alert_since,
        "notified_for": previous.get("notified_for"),
        "notified_at": previous.get("notified_at"),
    }
    _save_state(store, state)
    notified_at = float(state.get("notified_at") or 0)
    state["notify"] = bool(
        alert_since and state.get("notified_for") != alert_since
        and (new_refusal or now - notified_at >= RENOTIFY_AFTER)
    )
    return state


def mark_notified(store, *, now: float | None = None) -> None:
    """Record that the current stretch of alerts was announced."""
    now = time.time() if now is None else now
    state = load_state(store)
    if not state.get("alert_since"):
        return
    state.update(notified_for=state["alert_since"], notified_at=now)
    _save_state(store, state)


def summary(state: dict) -> dict:
    """The owner-facing view: overall state, the signals that need
    attention first, and recent repairs in plain words."""
    signals = [s for s in state.get("signals", []) if isinstance(s, dict)]
    signals.sort(key=lambda s: s.get("state") != "attention")
    repairs = [r for r in state.get("repairs", []) if isinstance(r, dict)]
    return {
        "state": state.get("state", "healthy"),
        "checked_at": state.get("checked_at"),
        "signals": [{**{k: s.get(k) for k in ("id", "label", "state", "reason", "detail")},
                     "note": bool(s.get("note"))} for s in signals],
        "repairs": [{"kind": r.get("kind"), "count": r.get("count"), "at": r.get("at"),
                     "summary": describe_repair(r)} for r in sorted(repairs, key=lambda r: -(r.get("at") or 0))],
    }

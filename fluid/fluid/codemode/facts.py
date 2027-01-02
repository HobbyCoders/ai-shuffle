"""Fact storage rules. The rows live in SQLite (:mod:`fluid.codemode.fact_db`).

Live facts, archive, revisions and tombstones are committed together, in one
transaction under the store's lock file. Skills and inference journals are
separate resources. No model is needed to enforce these rules. The app
supplies authenticated owner and project identities; standalone Fluid uses an
installation-local owner.
"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import fields
import hashlib
import json
import logging
import math
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from fluid.codemode.transactions import file_transaction

_log = logging.getLogger(__name__)

# Two kinds of fact (Memory v3, section 5.4):
#
# * owner-kept (``protected``): the user asked for it or corrected a fact. No
#   TTL, its value (text, always flag) never touched by the learner, never
#   removed by any automatic path. The one automatic write is
#   metadata only: the when-line backfill may add a missing when-line
#   (:meth:`FactStore.annotate`), which leaves the text, the revision and the
#   clock as they are. Past MAX_EXPLICIT live ones the least used is archived,
#   where it never expires and Recall still finds it. Never a refusal.
# * agent-saved (Remember without ``user_requested``, accepted proposals,
#   learner output and tool harvests): one pool. A fact earns its place by
#   use: a delivery, a Recall or a save renews it for AGENT_TTL, and one
#   unused that long retires to the archive, where Recall still finds it.
#   Past MAX_AGENT_LIVE live facts the least used one (deliveries plus
#   Recalls in the last VALUE_WINDOW) is archived too. Never a refusal. The
#   NEW_FACT_ROOM newest are spared for NEW_FACT_GRACE, so a new fact gets
#   the time to be used. Behaviour rules share the lifetime, not the limit
#   (:func:`_in_pool`).
#
# ``durable`` stays on the record because older workers still tier by it.
MAX_EXPLICIT = 512
MAX_AGENT_LIVE = 160
AGENT_TTL = 90 * 86400
VALUE_WINDOW = 60 * 86400
# How many of the newest agent facts the live limit spares, and for how long.
NEW_FACT_ROOM = 40
NEW_FACT_GRACE = 14 * 86400
# Archived facts are kept this long past their expiry, so it can be undone by
# saving the fact again for a year, and Recall finds them until then. What is
# ``lasting`` is kept for good. The archive has no size cap.
ARCHIVE_RETENTION = 365 * 86400
# A Forget's tombstone is kept (and replicated) this long, one of a memory
# that was ``lasting`` for good.
TOMBSTONE_RETENTION = 365 * 86400
# Recalls count as this much recent activity each (capped), so a fact that
# keeps being looked up outranks one that was merely written recently.
USE_CREDIT = 7 * 86400
MAX_USE_CREDIT = 10
# A legacy fact demoted from explicit never expires sooner than this.
MIGRATION_GRACE = 30 * 86400
# A non-explicit fact about one branch or named worktree ("fix/x has its own
# .venv") stops being true when the branch merges. A fifth of one store's
# explicit quota was such receipts. They live this long unless recalled.
VOLATILE_TTL = 14 * 86400
VOLATILE_GRACE = 7 * 86400
_BRANCH_REF = re.compile(
    r"(?<![\w/.-])(?:feat|fix|chore|refactor|perf|hotfix|release)/[a-z0-9][a-z0-9-]*(?![\w/.])"
    r"|\b(?:worktree|checkout)\s+[a-z0-9]+(?:-[a-z0-9]+)+\b"
    r"|\b[a-z0-9]+(?:-[a-z0-9]+)+\s+(?:(?:Linux|Windows)\s+)?(?:worktree|checkout)\b"
    r"|\.fluid/worktrees/[\w.-]+")
# Older workers kept a Bloom barrier of forgotten facts. One imported from
# memories.json, and one an older peer still sends, is read (never grown) so
# a fact forgotten before the tombstone rows existed stays forgotten.
BLOOM_BYTES = 16 * 1024
# A Bloom match is probabilistic: it never deletes a fact this store holds
# and never becomes a tombstone (which would replicate a false positive to
# every worker). It only keeps an arriving copy out, and the store remembers
# that locally (``fenced``, never exported) for this long, at most this many.
FENCE_RETENTION = 365 * 86400
MAX_FENCES = 4096
# The filter built for older peers stops taking values at this share of set
# bits: four hashes then match a never-forgotten fact about once in 10,000.
MAX_BARRIER_FILL = 0.10
# An incoming replica larger than this is refused.
MAX_REPLICA_BYTES = 16 * 1024 * 1024
# Older workers refuse a store replica above 2 MiB (their document cap) and
# keep their newest 256 tombstones. While one is in the network, an export
# lists archived facts only within this much and only that many tombstones
# (see FactStore.export); otherwise it lists everything.
EXPORT_BUDGET_BYTES = 1536 * 1024
MAX_LEGACY_TOMBSTONES = 256


def _stamp(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0
# The # Memory snapshot (see SkillStore.memory_snapshot_plan) is one style of
# memory: every fact has a WHEN line (the situation that should make a future
# agent load it) and its full text. The snapshot lists the when-lines of the
# facts in scope as an index, in this many characters; the model Recalls a
# fact by id for its full text. Sized so a ~200-fact project store shows most
# of its index (a when-line plus its id label is ~120-180 characters). ALWAYS
# memories have their own ALWAYS_CHARS on top of this; the identity lines
# (profile.name and the like) and conflict/withheld notes are charged here.
MAX_PROMPT_CHARS = 10_000
# A memory's when-line: 1 to MAX_WHEN_CHARS characters. A fact saved without
# one (older stores, the learner, harvests) is listed by a line derived from
# its text at render time (:func:`derived_when`), at most DERIVED_WHEN_CHARS;
# the derivation is never stored as if it had been written.
MAX_WHEN_CHARS = 140
DERIVED_WHEN_CHARS = 100
# ALWAYS memories (saved at the owner's request with always=true) render in
# full every time, above the index. Those visible in one project (global plus
# that project's) share this many characters of text. Past it the newest render
# in full and the older ones are listed first in the index.
ALWAYS_CHARS = 3000
# ``when`` and ``always`` are metadata, not the fact's value: each carries
# its own stamp (``when_at``/``always_at``: [hybrid timestamp, store id]) and
# replicas merge each field by the newest stamp, independently of the text's
# revision clock. A metadata edit therefore never bumps the revision, never
# makes a concurrent text edit a conflict, and never loses another worker's
# edit of the other field. A missing stamp (older stores and replicas) is
# the oldest. ``triggers`` (explicit just-in-time triggers, see
# validate_triggers) is a third such field; a worker that predates it keeps
# the keys on the entry untouched and merges them with the text's winner.
# ``summary`` (an act-time rule's one-line imperative, see validate_summary)
# is a fourth, merged and passed on the same way. ``about`` (the one project a
# memory saved for every project is about, see FactStore.place) is a fifth: it
# decides who is told, and nothing else. The memory keeps its scope, so its
# what it replaced and how its copies sync are as if it were not there, and a
# worker that predates it goes on telling every chat. A named fact (one with a
# key) has none: its name holds one value wherever its scope counts.
METADATA_FIELDS = ("when", "always", "triggers", "summary", "about")
#: Those about a memory's words; the others are about the memory itself.
WORDING_FIELDS = tuple(f for f in METADATA_FIELDS if f not in ("always", "about"))
# An act-time rule's index line: ``When <when>: <summary>``, one imperative
# line of at most MAX_SUMMARY_CHARS. A fact saved without one is listed by a
# line derived from its text at render time (:func:`derived_summary`).
MAX_SUMMARY_CHARS = 140
# Explicit triggers: literal command strings (whole words, never a regex),
# path globs and tool names; each list capped so a fact stays small.
TRIGGER_KINDS = ("command", "paths", "tools")
MAX_TRIGGERS_PER_KIND = 8
MAX_TRIGGER_CHARS = 120
_NO_STAMP = (0.0, "")
_PROJECT_KEY = re.compile(r"project:[A-Za-z0-9_.:-]{1,192}")
MAX_INFERENCE_CALLS_PER_DAY = 48
HISTORY_TTL = 30 * 86400
MAX_HISTORY = 2
SCHEMA = 2
# Remember(replaces=[...]) names at most this many superseded facts per save.
MAX_REPLACES = 16
# Write-time overlap hint: a new save lists up to MAX_SIMILAR live in-scope
# facts sharing at least SIMILAR_MIN_SHARED subject terms, which must also be
# SIMILAR_MIN_RATIO of the smaller fact's terms. Tuned on a 261-fact owner
# store: it links the subagent-routing rules to each other while unrelated
# pairs (sampled at random) cross it under 1% of the time.
MAX_SIMILAR = 3
SIMILAR_MIN_SHARED = 5
SIMILAR_MIN_RATIO = 0.25
_ID_REF = re.compile(r"[A-Za-z0-9_.:-]{1,200}")
# Words that join unrelated rules ("never", "one per") without naming a subject.
_HINT_NOISE = frozenset(
    "not never non one per own set all any only also each every always keep stay stays "
    "must still same without".split())


_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9(\"'`])")


def derived_when(text: object) -> str:
    """A when-line for a fact saved without one: its first sentence, or
    that sentence's first clause when the sentence is too long, at most
    DERIVED_WHEN_CHARS. An ellipsis marks text left out. Render-time only,
    never stored."""
    text = " ".join(str(text or "").split())
    first = _SENTENCE_END.split(text, 1)[0]
    if len(first) > DERIVED_WHEN_CHARS:
        first = re.split(r";\s+", first, maxsplit=1)[0].rstrip(" ,:")
    if len(first) <= DERIVED_WHEN_CHARS:
        return first + (" …" if len(first) < len(text) else "")
    cut = first[:DERIVED_WHEN_CHARS - 1]
    cut = cut.rsplit(" ", 1)[0] if " " in cut[DERIVED_WHEN_CHARS // 2:] else cut
    return cut.rstrip(" ,;:-") + "…"


# A summary's sentence break: a CJK terminator, or . ! ? and a space before
# a capital (any script), digit, bracket or quote, but not after an
# abbreviation that is mid-sentence.
_SUMMARY_BREAK = re.compile(r"[。！？]|[.!?]\s+")
_ABBREVIATION = re.compile(r"(?<![^\W_])(?:e\.g|i\.e|etc|vs)\.$", re.IGNORECASE)


def _first_sentence(text: str) -> str:
    for match in _SUMMARY_BREAK.finditer(text):
        if match.group() in "。！？":
            return text[:match.end()]
        head, after = text[:match.start() + 1], text[match.end():match.end() + 1]
        if (after and (after.isupper() or after.isdigit() or after in "(\"'`")
                and not _ABBREVIATION.search(head)):
            return head
    return text


def derived_summary(text: object) -> str:
    """An act-time rule's index line for a fact saved without a summary: its
    first sentence, cut at a word boundary to MAX_SUMMARY_CHARS (an ellipsis
    marks a cut). Deterministic, no model call; render-time only, never
    stored."""
    text = re.sub(r"^[-*]\s+", "", " ".join(str(text or "").split()))
    first = _first_sentence(text)
    if len(first) <= MAX_SUMMARY_CHARS:
        return first
    cut = first[:MAX_SUMMARY_CHARS - 1]
    cut = cut.rsplit(" ", 1)[0] if " " in cut[MAX_SUMMARY_CHARS // 2:] else cut
    return cut.rstrip(" ,;:-") + "…"


def summary_line(entry: "dict | Any", *, bare: bool = False) -> str:
    """The fact's written summary, or one derived from its text. A derived
    one keeps a leading ``* `` or ``- `` (it can be a pattern, not a bullet),
    and an ellipsis marks text left out (the next sentence may be the
    exception); ``bare`` has neither."""
    get = entry.get if isinstance(entry, dict) else (lambda k: getattr(entry, k, None))
    if get("summary"):
        return get("summary")
    summary = derived_summary(get("text"))
    if bare:
        return summary
    text = " ".join(str(get("text") or "").split())
    if marker := re.match(r"[-*]\s+", text):
        summary = marker.group() + summary
    return summary if summary == text or summary.endswith("…") else f"{summary} …"


def act_line(entry: "dict | Any", *, bare: bool = False) -> str:
    """An act-time rule's index line after its label: ``<when-line>:
    <summary>``. Without a written when-line or summary both would be the
    first sentence, so it is listed once. A written when-line is printed as
    stored: its closing punctuation can be part of it (``git add .``).

    ``bare`` leaves out that punctuation, a leading ``* `` or ``- `` of the
    text and the mark for text left out. It is the form that is charged, and
    screened too: a full stop between the two halves of a directive hides it
    from the screen."""
    if isinstance(entry, dict):
        written, summary = written_when(entry), entry.get("summary")
    else:
        written, summary = getattr(entry, "when", None), getattr(entry, "summary", None)
    if not written and not summary:
        return summary_line(entry, bare=bare)
    when = written if written and not bare else when_line(entry).rstrip(" .:;")
    return f"{when}: {summary_line(entry, bare=bare)}"


def validate_summary(summary: object) -> str:
    """A written summary, whitespace-normalized ("" clears it); screened
    like the text and when-line. Raises ValueError."""
    from fluid.context.screening import looks_like_secret, screen_findings
    if not isinstance(summary, str):
        raise ValueError("summary must be a string")
    if "\n" in summary.strip() or "\r" in summary.strip():
        raise ValueError("summary must be one line")
    summary = " ".join(summary.split())
    if len(summary) > MAX_SUMMARY_CHARS:
        raise ValueError(f"summary must be at most {MAX_SUMMARY_CHARS} characters: one "
                         "imperative line, such as 'Not while CI is still running; wait for green first.'")
    if summary and looks_like_secret(summary):
        raise ValueError("summary contains a credential")
    if summary and screen_findings(summary):
        raise ValueError("summary matches an injection pattern")
    return summary


def when_basis(text: str | None) -> str:
    """Which text a backfill when-line was written for (see annotate)."""
    return fingerprint(text or "")[:16]


def written_when(entry: dict) -> str | None:
    """``entry``'s written when-line, or None when it has none or the line
    is a backfill line written for text the fact no longer has (a correction
    replaced it, here or on a replica). Such a fact is listed by a derived
    line and the backfill writes it a new one."""
    when = entry.get("when")
    basis = entry.get("when_basis")
    if when and basis is not None and basis != when_basis(entry.get("text")):
        return None
    return when or None


def when_line(entry: "dict | Any") -> str:
    """The fact's written when-line, or one derived from its text."""
    if isinstance(entry, dict):
        return written_when(entry) or derived_when(entry.get("text"))
    return getattr(entry, "when", None) or derived_when(getattr(entry, "text", None))


def validate_triggers(value: object) -> dict[str, list[str]]:
    """Explicit triggers in canonical form: ``{"command": [...], "paths":
    [...], "tools": [...]}`` with only non-empty kinds, each a de-duplicated
    list of single-line strings. An empty result means "no explicit
    triggers". Raises ValueError on anything else."""
    from fluid.context.screening import looks_like_secret
    if value is None:
        return {}
    if not isinstance(value, dict) or set(value) - set(TRIGGER_KINDS):
        raise ValueError("triggers must be an object with command, paths and/or tools lists")
    out: dict[str, list[str]] = {}
    for kind in TRIGGER_KINDS:
        raw = value.get(kind)
        if raw is None:
            continue
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, list) or len(raw) > MAX_TRIGGERS_PER_KIND:
            raise ValueError(f"triggers.{kind} must be a list of at most {MAX_TRIGGERS_PER_KIND} strings")
        items = []
        for item in raw:
            if not isinstance(item, str):
                raise ValueError(f"triggers.{kind} must contain strings")
            item = " ".join(item.split())
            if not item or len(item) > MAX_TRIGGER_CHARS:
                raise ValueError(f"each trigger is 1-{MAX_TRIGGER_CHARS} characters on one line")
            if kind == "command" and len(item) < 2:
                raise ValueError("a command trigger needs at least two characters")
            if kind == "tools" and not re.fullmatch(r"[A-Za-z0-9_.-]{1,96}", item):
                raise ValueError("a tool trigger is a tool name such as Bash or Edit")
            # Saves and replica imports both pass here: a token pasted into a
            # command is refused, and never stored or passed on.
            if looks_like_secret(item):
                raise ValueError(f"triggers.{kind} contains a credential; name the command, not its token")
            items.append(item)
        items = list(dict.fromkeys(items))
        if items:
            out[kind] = items
    return out


def metadata_stamp(entry: dict, field: str) -> tuple[float, str]:
    """``entry``'s stamp for metadata ``field`` (see METADATA_FIELDS), or the
    oldest stamp when it has none or an unusable one."""
    raw = entry.get(field + "_at")
    if (isinstance(raw, (list, tuple)) and len(raw) == 2
            and type(raw[0]) in (int, float) and math.isfinite(raw[0]) and raw[0] >= 0
            and isinstance(raw[1], str) and re.fullmatch(r"[A-Za-z0-9_.-]{0,128}", raw[1])):
        return (float(raw[0]), raw[1])
    return _NO_STAMP


def is_named(key) -> bool:
    """Whether ``key`` names a fact's slot, as against a behaviour rule's key."""
    return bool(key) and not _is_rule_key(key)


def counts_in(entry: dict) -> str:
    """Where ``entry`` counts, so whose chats are told it: its scope, or the
    one project a memory for every project is ``about``."""
    scope = entry.get("scope") or "global"
    return entry.get("about") or scope if scope == "global" and not is_named(entry.get("key")) else scope


def _stand_in(new: dict, old: dict, store_id: str) -> None:
    """``new`` is about to replace ``old``: one placed in a project (``about``)
    counts everywhere again if ``old`` was told to other chats too, or they
    would be left with neither."""
    if new.get("about") and counts_in(old) != counts_in(new):
        _set_metadata(new, "about", "", store_id)


def _set_metadata(entry: dict, field: str, value: object, store_id: str, *, at: float | None = None) -> None:
    """Write one metadata field locally with a stamp newer than its current
    one (a hybrid clock: wall time, or just past a skewed replica's stamp)."""
    now = time.time() if at is None else at
    prior = metadata_stamp(entry, field)[0]
    entry[field + "_at"] = [now if now > prior else math.nextafter(prior, math.inf), store_id]
    if field == "when":
        # An explicit (owner or Remember) line; annotate() marks its own.
        entry.pop("when_basis", None)
    if value:
        entry[field] = value
    else:
        entry.pop(field, None)


def validate_when(when: object) -> str:
    """A written when-line, whitespace-normalized; raises ValueError."""
    from fluid.context.screening import looks_like_secret, screen_findings
    if not isinstance(when, str):
        raise ValueError("when must be a string")
    when = " ".join(when.split())
    if not when or len(when) > MAX_WHEN_CHARS:
        raise ValueError(f"when must contain 1–{MAX_WHEN_CHARS} characters: the situation "
                         "in which a future agent should load this memory")
    if looks_like_secret(when):
        raise ValueError("when contains a credential")
    if screen_findings(when):
        raise ValueError("when matches an injection pattern")
    return when


def is_superseded(entry: "dict | Any") -> bool:
    """An unsupported owner proposal is not authority to suppress a rule.

    Retired protected predecessors are durable evidence of an owner correction,
    including legacy records whose direct confirmation was downgraded.
    """
    get = entry.get if isinstance(entry, dict) else (lambda k: getattr(entry, k, None))
    return bool(get("superseded_by") and (not get("protected")
                or get("supersession_confirmed") or get("retired_reason") == "superseded"))


def _contending(doc: dict, now: float) -> list[dict]:
    """The memories that hold their key: the current ones, and one capacity
    trimming archived. An expired copy is on its way back to the archive (see
    FactStore._maintain), so it does not contend for its old slot."""
    return [e for e in doc["entries"] + [a for a in doc["archived"] if not a.get("retired_at")]
            if not is_superseded(e) and not expired(e, now)]


def _slot(e: dict) -> tuple:
    """Where one value of a key stands. Two copies of a rule told in different
    places are no dispute."""
    return e.get("scope", "global"), counts_in(e), e["key"], e.get("worker") or ""


def _keep_names(before: dict, doc: dict, saved: str, named: set, asked: bool, automatic: bool) -> None:
    """Refuse the save of the memory ``saved``, done in ``doc`` but not
    written, for what it did to the keys, its own or those of a memory it
    brought back. None of the owner's words lose theirs (settlement archives
    what does) unless the save named that memory by ID (``named``). And a key
    whose value was replaced is free only for a save the owner asked for
    (``asked``): the learner has nothing to put there, nor has an agent where the owner's words
    did the replacing."""
    now = time.time()
    was = [e for e in _contending(before, now) if e.get("key")]
    stand = {e["id"]: e for e in _contending(doc, now) if e.get("key")}
    rows = {e["id"]: e for e in doc["entries"] + doc["archived"]}
    after = {global_id(e): e for e in rows.values()}
    entry = rows.get(saved) or {}
    slot = _slot(entry) if entry.get("key") else None

    def replaced_elsewhere(e):
        """Words that say they replace a value held elsewhere link it, as ever."""
        by = after.get(rows.get(e["id"], e).get("superseded_by"))
        return by is not None and not (by.get("key") and _slot(by) == _slot(e))

    lost = next((e for e in was if e.get("protected") and e["id"] not in {saved, *named, *stand}
                 and not replaced_elsewhere(e)), None)
    if lost is None and slot and saved not in stand:
        lost = next((e for e in stand.values() if _slot(e) == slot), None)
    if lost is not None:
        ref = f"{lost['key']} exists as [{lost['id']} r{lost.get('revision', 1)}]"
        if _slot(lost) != slot:
            older = next((f"[{e['id']}]" for e in stand.values() if _slot(e) == _slot(lost)), "an older value")
            raise ValueError(f"{ref}; this save would bring {older} back in its place. Forget {older} first")
        raise ValueError(f"{ref}; pass memory_id={lost['id']} expected_revision={lost.get('revision', 1)} "
                         "to update it, folding in what still holds")
    if asked:
        return
    gained = {_slot(e) for e in stand.values()} - {_slot(e) for e in was}
    known = before["entries"] + before["archived"]
    by_id = {global_id(e): e for e in known}
    for e in known:
        node, seen = e, set()
        if not e.get("superseded_by") or not e.get("key") or _slot(e) not in gained:
            continue
        while node is not None and id(node) not in seen:
            seen.add(id(node))
            node = by_id.get(node.get("superseded_by"))
            if automatic or (node or {}).get("protected"):
                raise ValueError(f"[{e['id']}] was itself replaced by [{e['superseded_by']}]; "
                                 "correct that fact instead")


def always_applies(entry: "dict | Any") -> bool:
    """An ALWAYS memory: owner-saved, flagged always, live and current."""
    get = entry.get if isinstance(entry, dict) else (lambda k: getattr(entry, k, None))
    return bool(get("always") and get("protected") and not get("retired_reason") and not is_superseded(entry))


def fingerprint(text):
    return hashlib.sha256(" ".join(text.casefold().split()).encode()).hexdigest()


def _is_rule_key(key):
    """A behaviour rule's key (fluid.codemode.behavior.KEY_PREFIX)."""
    from fluid.codemode.behavior import is_rule_key

    return is_rule_key(key)


def _fence_fingerprint(text, key=None):
    """The text fingerprint a deletion barrier records and checks. A behaviour
    rule's is per model family: deleting the GPT copy of a rule leaves the
    same text for Claude (or moved to Gemini) savable."""
    if _is_rule_key(key):
        from fluid.codemode.behavior import rule_family

        return fingerprint(f"{rule_family(key)}\x00{text}")
    return fingerprint(text)


# Wordings a rule remembers for its deletion fence (67 bytes each in the
# synced document, which has a 2 MiB budget).
MAX_RULE_FENCES = 12
_FENCE = re.compile(r"[0-9a-f]{64}")


def _bounded_fences(held, keep):
    """At most MAX_RULE_FENCES fingerprints: every one in ``keep`` (the
    current wordings, in order, at the end) and then the latest of ``held``."""
    keep = list(dict.fromkeys(keep))[-MAX_RULE_FENCES:]
    rest = [f for f in dict.fromkeys(held) if f not in keep]
    room = MAX_RULE_FENCES - len(keep)
    return (rest[-room:] if room > 0 else []) + keep


def _rule_fences(entry, key, text, history, reserve=()):
    """``{"fences": [...]}`` for a behaviour rule: the per-family fingerprint
    of every wording it has held, kept apart from the bounded undo history so
    a deletion still fences a wording that history has dropped. ``reserve``
    names competing wordings that must survive the bound. ``{}`` for an
    ordinary fact."""
    if not _is_rule_key(key):
        return {}
    held = list(entry.get("fences") or [])
    held += [_fence_fingerprint(h["text"], h.get("key") or key) for h in history if h.get("text")]
    return {"fences": _bounded_fences(held, [*reserve, _fence_fingerprint(text, key)])}


def _wording_fences(entry):
    """Per-family fingerprints of every wording a rule copy has held: its
    fences, its undo history and its current text."""
    key = entry.get("key")
    held = [f for f in entry.get("fences") or [] if isinstance(f, str) and _FENCE.fullmatch(f)]
    held += [_fence_fingerprint(h["text"], h.get("key") or key)
             for h in entry.get("history") or [] if isinstance(h, dict) and h.get("text")]
    if entry.get("text"):
        held.append(_fence_fingerprint(entry["text"], key))
    return held


def _contested(entry):
    """Per-family fingerprints of the competing current wordings of an
    unresolved sync conflict (``contested``), as each copy's own family
    recorded them."""
    return [f for f in entry.get("contested") or [] if isinstance(f, str) and _FENCE.fullmatch(f)]


def _union_rule_fences(target, other):
    """Keep the wordings of a rule copy a merge discards, so deleting the
    surviving copy also stops the learner saving the discarded wording again.
    Every competing current wording of the conflict, from however many
    workers, is carried in ``contested`` under the family that held it and
    always kept in the fences. The same lists whichever replica merges, and
    bounded."""
    if not (_is_rule_key(target.get("key")) and _is_rule_key(other.get("key"))):
        return
    current = {_fence_fingerprint(target["text"], target.get("key")),
               _fence_fingerprint(other["text"], other.get("key"))}
    contested = set(_contested(target)) | set(_contested(other))
    if len(current) > 1:
        contested |= current
    keep = sorted(contested | current)[:MAX_RULE_FENCES]
    held = sorted(set(_wording_fences(target) + _wording_fences(other)) - set(keep))
    target["fences"] = _bounded_fences(held[:MAX_RULE_FENCES - len(keep)], keep)
    if contested:
        target["contested"] = sorted(contested)[:MAX_RULE_FENCES]


def _carry_contested(winner, loser):
    """A newer copy replacing one that recorded competing wordings keeps them
    fenced, even if the newer copy's writer never saw them. Its text and clock
    still win."""
    if not _is_rule_key(winner.get("key")):
        return
    disputed, recorded = set(_contested(loser)), set(_contested(winner))
    # A resolution already fenced every disputed wording, then cleared
    # `contested`: replaying the dispute changes nothing, so every replica
    # keeps the resolved copy exactly as written.
    unfenced = disputed - set(winner.get("fences") or [])
    if unfenced:
        # Every wording of the dispute, not just the missing ones: fencing
        # one must not evict another the same dispute already fenced.
        keep = sorted(recorded | disputed | {_fence_fingerprint(winner["text"], winner.get("key"))})
        held = [f for f in winner.get("fences") or [] if isinstance(f, str) and f not in keep]
        winner["fences"] = _bounded_fences(held, keep[-MAX_RULE_FENCES:])


def standing_order(entry):
    """Which of two versions of a fact stands: what the owner said before what
    an agent saved, a live one before an archived one, a fact before tool
    output, then the newest. The same order on every worker, so they agree
    without asking anyone."""
    try:
        at = float(entry.get("updated_at") or 0)
    except (TypeError, ValueError):
        at = 0.0
    return (bool(entry.get("protected")), not entry.get("retired_at"),
            entry.get("provenance") != "tool", at, str(entry.get("text") or ""), global_id(entry))


#: ``retired_reason`` of a version that did not stand.
NOT_STANDING = "newer version"


def _clock(entry):
    return entry.get("clock") or {entry["origin"]: entry.get("revision", 1)}


def _join_clocks(target, a, b):
    """Give ``target`` the joined clock of two copies, and the revision every
    worker derives from it: an edit begun from either copy must not land on
    the joined one unseen."""
    one, other = _clock(a), _clock(b)
    clock = {k: max(one.get(k, 0), other.get(k, 0)) for k in set(one) | set(other)}
    revision = max(sum(clock.values()), a.get("revision", 1), b.get("revision", 1))
    if revision != target.get("revision", 1):
        _set_tips(target, _edits(target), _tips(target))  # the edit keeps the revision it was made as
    target.update(clock=clock, revision=revision)


#: Edits a memory remembers it came from (about 25 bytes each).
MAX_EDITS = 32
_EDIT = re.compile(r"[0-9a-f]{12}\.[0-9]{1,9}(?:\.~?[A-Za-z0-9_-]{1,8})?")
#: Other memories a version names as the same one (``family``).
MAX_FAMILY = 16
_GLOBAL_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}:[A-Za-z0-9_.-]{1,160}")


def _edit_id(entry, text, protected, revision, writer=""):
    """One edit of ``entry``: what was written, on whose word, as which
    revision and by which worker. The same words written again, or written
    elsewhere, are another edit. An older worker does not say which worker
    wrote it: see :func:`_last_edit`."""
    told = hashlib.sha256(f"{global_id(entry)}:{bool(protected)}:{text}".encode()).hexdigest()[:12]
    revision = revision if type(revision) is int and 0 <= revision < 10**9 else 1
    return f"{told}.{revision}" + (f".{re.sub('[^A-Za-z0-9_-]', '', writer)[:8]}" if writer else "")


def _wrote(entry, edit, text):
    """Whether ``edit`` of ``entry`` wrote ``text``, on anyone's word."""
    return edit.split(".")[0] in {_edit_id(entry, text, own, 0).split(".")[0] for own in (True, False)}


def _edit_at(edit):
    """Sorts edits by revision, the same way on every worker."""
    return int(edit.split(".")[1]), edit


def _edit_key(edit):
    """What makes two edits one. Merges raise the revision of a copy an older
    worker wrote, but not the time it was written at."""
    told, _, writer = edit.partition(".")
    return f"{told}.{writer.partition('.')[2]}" if ".~" in edit else edit


def _last_edit(entry):
    """The edit that wrote ``entry``'s text, for a copy that does not name it:
    told apart by when it was written."""
    at = hashlib.sha256(repr(float(entry.get("updated_at") or 0)).encode()).hexdigest()[:7]
    return f"{_edit_id(entry, entry['text'], entry.get('protected'), entry.get('revision', 1))}.~{at}"


def _edits(entry, *, guess=False):
    """The edits behind ``entry``'s text, oldest first, the one that wrote it
    last (``edits``). Kept apart from ``history``, which is bounded for undo:
    a copy must still be known as an earlier state after many corrections.
    ``guess`` adds, for a copy an older worker wrote, what
    its history shows, as an agent's edits: history says neither who wrote
    the words nor whether this is the same edit another copy holds."""
    held = list(entry.get("edits") or [])
    tip = _last_edit(entry)
    known = max((_edit_at(e)[0] for e in held), default=-1)
    past = [h for h in entry.get("history") or []
            if h.get("text") and type(h.get("revision", 1)) is int and h.get("revision", 1) > known]
    if held and held[-1].split(".")[0] == tip.split(".")[0] and all(h["text"] == entry["text"] for h in past):
        return held
    if guess:
        held += [_edit_id(entry, h["text"], False, h.get("revision", 1)) for h in past]
    return list(dict.fromkeys(held + [tip]))[-MAX_EDITS:]


def _tips(entry):
    """The edits that wrote ``entry``'s text, the one it goes by last. More
    than one (``twins``) when workers wrote the same words apart: each is
    forgotten, or built on, for itself."""
    held, tip = entry.get("edits") or [""], _edits(entry)[-1]
    if _edit_key(held[-1]) != _edit_key(tip):
        return [tip]  # an older worker wrote since, and passed the rest on
    return [t for t in entry.get("twins") or []
            if t.split(".")[0] == tip.split(".")[0] and _edit_key(t) != _edit_key(tip)] + [tip]


def _set_tips(entry, edits, tips):
    """Record ``edits``, of which ``tips`` wrote the text, alike on every worker."""
    def one_each(some):
        return sorted({_edit_key(e): e for e in sorted(some, key=_edit_at)}.values(), key=_edit_at)
    tips = one_each(tips)
    wrote = {_edit_key(t) for t in tips}
    entry["edits"] = [*(e for e in one_each(edits) if _edit_key(e) not in wrote), *tips][-MAX_EDITS:]
    entry.pop("twins", None)
    if len(tips) > 1:
        entry["twins"] = tips[:-1][-MAX_FAMILY:]


def _names(edits, edit):
    """Whether ``edits`` may have ``edit``. Read off an older worker's history
    it is only words and a revision."""
    told = edit.split(".")
    def writer(parts):
        return parts[2] if len(parts) == 3 and not parts[2].startswith("~") else ""
    return any(_edit_key(e) == _edit_key(edit) or (
        e.split(".")[:2] == told[:2] and not (writer(told) and writer(e.split(".")))) for e in edits)


def _has_edit(new, old, edit, *, guess=False):
    """Whether ``new``'s text was made from ``edit``, which wrote ``old``'s.
    An agent's never is from one of the owner's: it cannot rewrite them."""
    if old.get("protected") and not new.get("protected"):
        return False
    edits = _edits(new, guess=guess)
    return _names(edits, edit) if guess else _edit_key(edit) in map(_edit_key, edits)


def _edited_from(new, old, *, guess=False):
    """Whether ``new``'s text is a later edit of an edit ``old`` holds."""
    return any(_has_edit(new, old, t, guess=guess) for t in _tips(old))


def _builds_on(new, old):
    """Whether what was written for ``old``'s text (its when-line, its
    summary) is still about ``new``'s: the same text, or an edit of it. Words
    brought back were not made from the ones they replaced (``brought_as`` is
    the edit that did it), even ones that read the same."""
    since = _edit_at(new["brought_as"]) if new.get("brought_as") else None
    return any((since is None or _edit_at(t) >= since) if _has_edit(new, old, t) else new["text"] == old["text"]
               for t in _tips(old))


def _join_edits(target, other):
    """Two copies with one text: it came from the edits behind either. Written
    apart on the same authority, both edits stay: neither was made from the
    other."""
    tips, before = [], set()
    for copy in (target, other):
        ends = _tips(copy)
        before |= set(map(_edit_key, _edits(copy))) - set(map(_edit_key, ends))
        if bool(copy.get("protected")) == bool(target.get("protected")):
            tips += ends
    _set_tips(target, _edits(target) + _edits(other),
              [t for t in tips if _edit_key(t) not in before] or _tips(target))
    back = max((c for c in (target, other) if c.get("brought_as")), key=lambda c: _edit_at(c["brought_as"]), default=None)
    if back is not None:
        target.update({k: back[k] for k in ("brought_as", "brought_from") if k in back})


def _without(entry, forgotten):
    """``entry`` without the edits ``forgotten`` names, or None when they are
    all that wrote it."""
    tips = _tips(entry)
    left = [t for t in tips if _version_id(entry, t) not in forgotten]
    if len(left) == len(tips):
        return entry
    if not left:
        return None
    entry = dict(entry)
    _set_tips(entry, _edits(entry), left)
    return entry


def _family_list(value):
    return (isinstance(value, list) and 0 < len(value) <= MAX_FAMILY
            and all(isinstance(v, str) and _GLOBAL_ID.fullmatch(v) for v in value))


def _families(records):
    """``name(global_id)``: one name for all versions of one memory, however
    they met (``family``: edited apart, or saved apart for one slot).
    ``records`` includes tombstones, so a forgotten version still joins the
    ones around it."""
    root = {}

    def find(gid):
        while root.setdefault(gid, gid) != gid:
            gid = root[gid]
        return gid

    for e in records:
        for other in e.get("family") or []:
            one, two = sorted((find(global_id(e)), find(other)))
            root[two] = one
    return find


def _version_id(entry, edit=None):
    """The ID the version of ``entry`` that ``edit`` wrote (its own) gets when
    it does not stand: the same on every worker, one per edit, and no longer
    after many of them."""
    edit = f"{global_id(entry)}:{_edit_key(edit or _edits(entry)[-1])}"
    return f"{_base_id(entry['id'])}.{hashlib.sha256(edit.encode()).hexdigest()[:10]}"


def _version_names(entry, edits=None):
    """The global IDs of the versions that wrote ``entry``'s text, or that
    ``edits`` wrote: the same whether it stands, or is archived under its
    memory's ID or its own."""
    if _PAST_ID.search(entry["id"]):
        return [global_id(entry)]
    return [global_id(dict(entry, id=_version_id(entry, t))) for t in edits or _tips(entry)]


def _base_id(name):
    return re.sub(r"(?:\.[0-9a-f]{10})+$", "", name)


def listed_archive(doc):
    """The archive as Recall and the Memory page show it: no past version the
    owner brought back (what it became is listed), or that says nothing its
    memory, or another past version of it, does not."""
    named = _families(doc["entries"] + doc["archived"] + doc["tombstones"])
    shown = {(named(global_id(e)), e["text"], when) for e in doc["entries"] for when in (written_when(e), None)}
    listed = []
    # Of records that say the same, every worker shows the same one.
    for e in sorted(doc["archived"], key=lambda e: (written_when(e) is None, not e.get("protected"), global_id(e))):
        if e.get("retired_reason") == NOT_STANDING:
            if e.get("brought_back") and _edit_key(e["brought_back"]) == _edit_key(_edits(e)[-1]):
                continue  # unless an older worker wrote something else there since
            says = (named(global_id(e)), e["text"])
            if (*says, written_when(e)) in shown:
                continue
            shown |= {(*says, written_when(e)), (*says, None)}
        listed.append(e)
    ids = {e["id"] for e in listed}
    return [e for e in doc["archived"] if e["id"] in ids]


_PAST_ID = re.compile(r"\.[0-9a-f]{10}$")


def _past_version(entry):
    """Whether ``entry`` is the archived record of a version that did not stand."""
    return entry.get("retired_reason") == NOT_STANDING and bool(entry.get("retired_at"))


#: Version IDs one deletion record names (13 bytes each).
MAX_VERSIONS = 256


def _gone_versions(record, field="versions"):
    """The endings of the version IDs a deletion record (or, when its memory
    is forgotten, a past version) takes with it."""
    held = record.get(field)
    return [v for v in held if isinstance(v, str) and re.fullmatch(r"[0-9a-f]{10}", v)] if isinstance(held, list) else []


def _outdated(tombstones, records):
    """The version IDs of edits that are old news under their memory's own
    ID: archived as a past version, or corrected into one that is, or into
    one that was forgotten."""
    out = {f"{_base_id(t['id'])}.{v}" for t in tombstones for v in _gone_versions(t, "before")}
    for e in records:
        if _PAST_ID.search(str(e.get("id"))):
            out |= {e["id"], *(f"{_base_id(e['id'])}.{v}" for v in _gone_versions(e))}
    return out


def _note_learned(entry, at, replaced):
    """Background learning wrote ``entry``'s newest edit: note which, and
    whether it took the place of a version in use (kept in ``history`` with
    the same time). Every other write drops the note."""
    entry["learned"] = {"edit": entry["edits"][-1], "at": at, "replaced": replaced}


def learned_change(entry):
    """What background learning last did to ``entry``, while that edit is what
    it says: ``{"at": …, "before": …}``, the version an undo brings back, or
    None for one it added or brought back from the archive (an undo deletes
    it). None when someone else wrote it last. Bound to the edit, not the
    revision, which a sync moves without anything being learned. None too for
    words two workers wrote apart: each replaced something else, and both must
    offer the same."""
    note = entry.get("learned")
    if not note or entry.get("protected"):
        return None
    tips = _tips(entry)
    if len(tips) > 1 or _edit_key(note["edit"]) != _edit_key(tips[0]):
        return None
    if not note["replaced"]:
        return {"at": note["at"], "before": None}
    # Newest first: a save can also keep an older worker's open wordings then.
    before = next((h for h in reversed(entry.get("history") or []) if h.get("at") == note["at"] and h.get("text")), None)
    return before and {"at": note["at"], "before": before}


def _valid_note(note):
    return (isinstance(note, dict) and isinstance(note.get("edit"), str) and _EDIT.fullmatch(note["edit"])
            and type(note.get("at")) in (int, float) and math.isfinite(note["at"]) and type(note.get("replaced")) is bool)


def _not_standing(entry, edit):
    """``edit``, which wrote ``entry``'s text and lost to another of the same
    memory, as a record of its own in the archive: Recall and the Memory page
    find it, and nothing brings it back but a save."""
    past = {k: v for k, v in entry.items() if k not in (
        "contested", "alternatives", "conflicted", "conflict_settled", "superseded_by",
        "supersession_confirmed", "always", "always_at", "edits", "twins", "brought_back",
        "brought_as")}
    at = float(entry.get("updated_at") or _created(entry) or 0) or 1.0
    past.update(id=_version_id(entry, edit), family=[global_id(entry)], clock={entry["origin"]: 1}, revision=1,
                # Its own edits start here: what came before is only for undo.
                history=[dict(h, revision=0) for h in entry.get("history") or []],
                retired_at=at, retired_reason=NOT_STANDING)
    past["edits"] = [_edit_id(past, past["text"], past.get("protected"), 1)]
    past["lost_as"] = past["edits"][-1]
    # Forgetting the memory takes what this one came from as well.
    past["versions"] = sorted({_version_id(entry, e)[-10:] for e in _edits(entry)})
    # Forgetting this one takes its words, each time they led up to it.
    past["wrote"] = sorted({_version_id(entry, e)[-10:] for e in _edits(entry) if _wrote(entry, e, entry["text"])})
    return past


def _open_conflict(entry):
    """A disagreement an older worker found and left for an answer: its clock
    covers both versions, so it says nothing about which one is newer. The
    flag stays, unseen by prompts, until the versions meet."""
    return bool(entry.get("conflicted")) and not entry.get("conflict_settled")


def _disputes(asked, other):
    """Whether ``other`` is a side of the conflict ``asked`` left open: an
    edit ``asked`` was not made from, in its words or on the owner's word."""
    return _open_conflict(asked) and not _edited_from(asked, other, guess=True) and (
        (asked["text"] != other["text"] and other["text"] in (asked.get("alternatives") or []))
        or bool(other.get("protected") and not asked.get("protected")))


def _still_out(one, other):
    """The wordings an older worker's open conflict names that neither copy
    holds. An earlier state with the same words is not the edit it means."""
    out = set()
    for asked, met in ((one, other), (other, one)):
        if _open_conflict(asked):
            out |= {t for t in asked.get("alternatives") or [] if t != asked["text"]
                    and not (t == met["text"] and not _edited_from(asked, met, guess=True))}
    return out


def _version_kept(entry, now):
    """``entry`` as its history remembers it: its words, and what an undo
    brings back with them (where it counted, who saved it on what evidence).
    Every rule version names its family, so undo brings the family back and a
    deletion fences each text for the family it was held under."""
    past = {"text": entry["text"], "at": now, "revision": entry.get("revision", 1)}
    for field in ("when", "scope", "about", "provenance", "saved_by"):
        if entry.get(field):
            past[field] = entry[field]
    if _is_rule_key(entry.get("key")):
        past["key"] = entry["key"]
    return past


def _keep_version(winner, loser, now):
    """Put a wording an older worker recorded beside ``winner`` in its history."""
    if loser.get("text") == winner.get("text"):
        return
    held = [h for h in winner.get("history") or [] if h.get("text") != loser["text"]]
    winner["history"] = (held + [_version_kept(loser, now)])[-MAX_HISTORY:]


def canonical_key(text):
    # Deliberately narrow. Do not equate nicknames, legal names, or someone
    # else's name. Callers can supply a slot for other explicit corrections.
    if re.match(r"^(?:the )?user(?:'s|’s) (?:preferred )?name is\b", text, re.I):
        return "profile.name"
    return None


def usefulness(entry):
    """Eviction and display rank: last activity plus credit for recalls."""
    activity = max(float(entry.get("updated_at") or 0), float(entry.get("last_recalled_at") or 0))
    return activity + min(int(entry.get("uses") or 0), MAX_USE_CREDIT) * USE_CREDIT


def lasting(entry):
    """Whether ``entry`` neither expires nor leaves the archive by age: what
    the owner saved, and a learned rule. Every chat a rule applies to reads it
    in full, which nothing counts as a use, so by its dates alone it would end
    90 days after it was taught. Its archived copy is the only record that it
    was withdrawn or replaced: without it, a worker that was away would bring
    the lesson back. A rule naming a branch goes stale with it, and ends."""
    return bool(entry.get("protected")) or (
        _is_rule_key(entry.get("key")) and not volatile(entry.get("text")))


def expired(entry, now, kept_for=0):
    return not lasting(entry) and entry.get("expires_at", now + 1) + kept_for <= now


def _in_pool(entry):
    """Whether ``entry`` competes for a place among the MAX_AGENT_LIVE agent
    facts. A learned behaviour rule does not: every chat it applies to reads
    it in full, which no delivery or Recall counts, so ranked by use it would
    always go first. Rules have their own limit (behavior.MAX_LEARNED_RULES)."""
    return not entry.get("protected") and not _is_rule_key(entry.get("key"))


def _learned_rules(doc, scope):
    """How many of the rules live in ``scope`` were learned, not the owner's own."""
    return sum(1 for e in doc["entries"] if _is_rule_key(e.get("key")) and not e.get("protected")
               and e.get("scope", "global") == scope)


def _created(entry):
    try:
        return float(entry.get("created_at") or entry.get("updated_at") or 0)
    except (TypeError, ValueError):
        return 0.0


def tier(entry):
    """``explicit`` (owner-kept) or ``agent`` (the single agent-saved pool)."""
    return "explicit" if entry.get("protected") else "agent"


def volatile(text):
    """Whether a fact names one branch or worktree and so goes stale fast."""
    return bool(_BRANCH_REF.search(text or ""))


def lifetime(entry):
    """Seconds a non-explicit fact lives past its last save, delivery or recall."""
    return VOLATILE_TTL if volatile(entry.get("text")) else AGENT_TTL


# Legacy classification. Before tiers existed every Remember call was
# explicit, so an old explicit fact is kept explicit only when it reads as
# the user's own statement, preference or decision; the rest were facts an
# agent chose to save and become durable. Deterministic, so every worker
# classifies a replicated fact the same way without a clock bump.
_USER_KEY = re.compile(r"^(?:profile|preferences?|career|business|user|owner)[.:_-]", re.IGNORECASE)
_USER_SUBJECT = re.compile(r"^(?:the\s+)?(?:user|owner)(?:['’]s)?\b", re.IGNORECASE)
_USER_INTENT = re.compile(
    r"\b(?:user|owner)\s+(?:has\s+|had\s+)?(?:explicitly\s+|now\s+|later\s+)?"
    r"(?:wants?|wanted|requires?|required|expects?|chose|approved|prefers?|preferred|"
    r"corrected|confirmed|deferred|asked|requested|decided|clarified|reports?|reported|"
    r"owns|said|says|means|likes?|dislikes?|insists?|instructed)\b", re.IGNORECASE)


def legacy_saved_by(entry):
    if entry.get("provenance") == "user" or _USER_KEY.match(entry.get("key") or ""):
        return "user"
    text = entry.get("text") or ""
    return "user" if _USER_SUBJECT.match(text) or _USER_INTENT.search(text) else "agent"


def validate_text(text):
    from fluid.codemode.skills import MAX_MEMORY_CHARS
    from fluid.context.screening import looks_like_secret
    text = " ".join(str(text or "").split())
    if not text or len(text) > MAX_MEMORY_CHARS:
        raise ValueError(f"Memory must contain 1–{MAX_MEMORY_CHARS} characters")
    if looks_like_secret(text):
        raise ValueError("Memory contains a credential; save its location, not its value")
    return text


def barrier_contains(barrier, value):
    """Whether a legacy Bloom barrier (see BLOOM_BYTES) may hold ``value``."""
    bits = bytes.fromhex(barrier) if barrier else bytes(BLOOM_BYTES)
    if len(bits) != BLOOM_BYTES:
        raise ValueError("Invalid deletion barrier")
    digest = hashlib.sha256(value.encode()).digest()
    return all(bits[(bit := int.from_bytes(digest[i:i + 4], "big") % (BLOOM_BYTES * 8)) // 8] & (1 << (bit % 8)) for i in range(0, 16, 4))


class MemoryStorageError(ValueError):
    """The store cannot be written: its SQLite import failed (see fact_db).

    A ValueError, so every caller that reports a refused save reports this
    too; the save-failure counter files it under storage, not rules."""


def _wire_barrier(legacy, tombstones, *, max_fill=None):
    """The Bloom barrier older peers expect: ``legacy`` plus ``tombstones``.

    Built per export, never stored. With ``max_fill`` it stops adding
    tombstones (in the order given) once that share of the bits is set, so a
    long deletion history cannot saturate it into matching everything.
    """
    if not legacy and not tombstones:
        return ""
    bits = bytearray.fromhex(legacy) if legacy else bytearray(BLOOM_BYTES)
    if len(bits) != BLOOM_BYTES:
        raise ValueError("Invalid deletion barrier")
    limit = None if max_fill is None else int(max_fill * BLOOM_BYTES * 8)
    filled = int.from_bytes(bits, "big").bit_count() if limit is not None else 0
    for t in tombstones:
        if limit is not None and filled >= limit:
            break
        values = ["id:" + global_id(t)]
        values += ["text:" + fp for fp in t.get("fingerprints") or [] if isinstance(fp, str)]
        if t.get("key"):
            values.append("key:" + str(t.get("scope") or "global") + ":" + str(t["key"]))
        for value in values:
            digest = hashlib.sha256(value.encode()).digest()
            for i in range(0, 16, 4):
                bit = int.from_bytes(digest[i:i + 4], "big") % (BLOOM_BYTES * 8)
                if not bits[bit // 8] & (1 << (bit % 8)):
                    bits[bit // 8] |= 1 << (bit % 8)
                    filled += 1
    return bits.hex()


def newest_tombstones(tombstones):
    """Tombstones, the most recently deleted first."""
    return sorted(tombstones, key=lambda t: -_stamp(t.get("deleted_at")))


def legacy_barrier(frozen, tombstones):
    """The filter for a build that predates the tombstone rows (an older peer,
    a downgraded store). It keeps only its newest MAX_LEGACY_TOMBSTONES
    tombstones as rows, so the filter covers the older ones, newest first,
    up to MAX_BARRIER_FILL, on top of the frozen imported barrier."""
    older = newest_tombstones(tombstones)[MAX_LEGACY_TOMBSTONES:]
    return _wire_barrier(frozen, older, max_fill=MAX_BARRIER_FILL)


def _live_fences(raw, now):
    """The store's local Bloom fences (global ID -> when) still in force."""
    if not isinstance(raw, dict):
        return {}
    return {gid: float(at) for gid, at in raw.items()
            if isinstance(gid, str) and isinstance(at, (int, float)) and now - at < FENCE_RETENTION}


def store_exists(root) -> bool:
    """Whether a memory store exists at ``root`` (without creating it)."""
    from fluid.codemode.fact_db import FactDB
    return FactDB(root).exists()


def stored_owner(root) -> str | None:
    """The owner recorded in the store at ``root``, or None. Read-only."""
    from fluid.codemode.fact_db import FactDB
    db = FactDB(root)
    owner = None
    if db.path.exists():
        try:
            owner = db.meta_field("owner")
        except Exception:  # noqa: BLE001 — an unreadable store has no owner to report
            owner = None
    if owner is None:
        try:
            owner = json.loads(db.legacy.read_text(encoding="utf-8")).get("owner")
        except (OSError, ValueError, AttributeError):
            owner = None
    return owner if isinstance(owner, str) and owner else None


def owner_store_dirs(root):
    """``(directory, owner)`` of each per-owner store under ``root/.users``
    that exists (SQLite or not yet imported JSON). Never creates one."""
    users = Path(root) / ".users"
    try:
        dirs = sorted(p for p in users.iterdir() if p.is_dir())
    except OSError:
        return
    for path in dirs:
        if store_exists(path) and (owner := stored_owner(path)):
            yield path, owner


def global_id(entry):
    return f"{entry['origin']}:{str(entry['id']).split(':')[-1]}"


def visible_on(entry, store_id):
    """Whether a fact applies on the worker whose store is ``store_id``.

    Environment facts harvested from tool output (interpreter and checkout
    paths, where the browser runs) carry the ``worker`` (store ID) they
    describe. They replicate like any fact but are shown, recalled and
    curated only on that worker, so two workers no longer overwrite one
    shared copy with their own paths. Every other fact has no ``worker``
    and is shared.
    """
    return not entry.get("worker") or entry.get("worker") == store_id


class FactStore:
    def __init__(self, root: Path, owner="local"):
        from fluid.codemode.fact_db import FactDB
        self.root, self.owner = Path(root), owner
        self._db = FactDB(self.root, owner=owner)
        # The legacy document: the migration's source and backup, and the
        # name change notifications carry (replication keys stores by it).
        self.path = self.root / "memories.json"
        self.db_path = self._db.path
        self.lock = self.root / ".memory.lock"
        # True after a load fell back to memories.json (the import failed).
        self.fallback = False

    def _storage_error(self):
        return MemoryStorageError(f"Memory storage could not be upgraded ({self._db.failure}); "
                                  "memories.json is unchanged and no changes were saved")

    def storage_status(self) -> dict:
        """The SQLite layer's state (``fact_db.FactDB.status``), for health."""
        return self._db.status()

    def stamp(self) -> tuple:
        """Changes whenever the facts change (a write or a Recall), not on a
        delivery; caches key on it. Never creates the store."""
        from fluid.codemode.fact_db import MigrationError
        try:
            stamp = self._db.stamp()  # ("", 0): no imported database
            if stamp != ("", 0) or not self.path.exists():
                return stamp
        except MigrationError:
            pass
        # A failed import, or one not run yet: the backup's own state.
        try:
            st = self.path.stat()
            return ("legacy", st.st_mtime_ns, st.st_size)
        except OSError:
            return ("legacy", 0, 0)

    def record_deliveries(self, rows) -> None:
        """Store just-in-time delivery rows (local usage, never replicated).
        Raises on a busy or failed store; ``jit_delivery`` drops the rows."""
        self._db.record_deliveries(list(rows))

    def deliveries(self, *, session=None) -> list:
        """Just-in-time delivery and re-arm rows, oldest first. Before the
        import (or after it failed) these are the old log's rows."""
        from fluid.codemode.fact_db import MigrationError
        try:
            if self.db_path.exists():
                return self._db.deliveries(session=session)
            rows = self._db.legacy_delivery_rows()
            return [r for r in rows if session is None or r.get("session") == session]
        except MigrationError:
            rows = self._db.legacy_delivery_rows()
            return [r for r in rows if session is None or r.get("session") == session]

    def _load(self, *, read_only=False):
        from fluid.codemode.fact_db import MigrationError
        delivered = {}
        self.fallback = False
        try:
            # Only a write creates an empty store (as the file used to be
            # created by the first save); one with a memories.json imports it.
            got = self._db.read(create=not read_only and self._db.exists())
        except MigrationError:
            # Fail safe: keep serving what the backup holds (reads, Recall,
            # the snapshot); every write refuses until the import succeeds.
            # A backup that does not parse is never served as an empty
            # store: the read fails (the API answers 503) and the file is
            # left as it is for the owner.
            self.fallback = True
            try:
                got = (json.loads(self.path.read_text(encoding="utf-8")), {})
            except FileNotFoundError:
                got = None
            except ValueError as exc:
                raise self._storage_error() from exc
            if got is not None and not isinstance(got[0], dict):
                raise self._storage_error()
        if got is None and read_only:
            # Observing a store not yet imported reads the document as it
            # is: no import, and a corrupt file raises (never served empty).
            try:
                got = (json.loads(self.path.read_text(encoding="utf-8")), {})
            except FileNotFoundError:
                got = None
            if got is not None and not isinstance(got[0], dict):
                raise ValueError("Invalid memory document")
        if got is None:
            doc = {"next_id": 1, "entries": []}
        else:
            doc, delivered = got
        if not isinstance(doc, dict):
            raise ValueError("Invalid memory document")
        if doc.get("schema", 1) > SCHEMA:
            raise ValueError("Memory was written by a newer application; refusing to overwrite it")
        if doc.get("owner", self.owner) != self.owner:
            raise ValueError("Memory owner mismatch")
        doc.setdefault("next_id", 1)
        doc.setdefault("store_id", uuid.uuid4().hex)
        for key in ("entries", "archived", "tombstones"):
            if not isinstance(doc.get(key), list):
                doc[key] = []
        # A Recall or a delivery renews an agent fact without rewriting it:
        # its stored expiry is a floor, extended by its latest local use.
        for e in doc["entries"] + doc["archived"]:
            if isinstance(e, dict) and not e.get("protected") and e.get("expires_at"):
                used = max(float(e.get("last_recalled_at") or 0), float(delivered.get(e.get("id")) or 0))
                if used:
                    e["expires_at"] = max(float(e["expires_at"]), used + lifetime(e))
        return doc

    def _write(self, doc, *, notify=True):
        from fluid.codemode.fact_db import MigrationError
        doc.update(schema=SCHEMA, owner=self.owner)
        try:
            changed = self._db.write(doc)
        except MigrationError:
            raise self._storage_error() from None
        except sqlite3.Error as exc:
            # Busy past the timeout, disk full, read-only file: the save was
            # lost, so it counts as a storage failure, not a rule refusal.
            raise MemoryStorageError(f"Memory could not be saved ({type(exc).__name__}: {exc})") from exc
        if notify and changed:
            # Nothing differed (a replayed replica, say): nothing to publish.
            from fluid.codemode.transactions import committed_change
            committed_change(self.path)

    def _prepare(self, *, read_only=False, derive=True):
        doc = self._load(read_only=read_only)
        changed = False
        legacy = self.root / ".archive" / "memories-archive.jsonl"
        if doc.get("schema", 1) < SCHEMA:
            seen = {e.get("id") for e in doc["entries"] if isinstance(e, dict)}
            if legacy.exists():
                for line in legacy.read_text(encoding="utf-8").splitlines():
                    try:
                        e = json.loads(line)
                        if isinstance(e, dict) and e.get("id") and e.get("id") not in seen:
                            doc["archived"].append(e)
                            seen.add(e["id"])
                    except ValueError:
                        continue
            for e in doc["entries"] + doc["archived"]:
                if isinstance(e, dict):
                    e.setdefault("revision", 1)
                    e.setdefault("protected", False)
                    e.setdefault("provenance", "session")
                    e.setdefault("expires_at", time.time() + AGENT_TTL)
                    e.setdefault("origin", e["id"].rsplit(":", 1)[0] if ":" in e["id"] else doc["store_id"])
                    e.setdefault("clock", {e["origin"]: e["revision"]})
            changed = bool(doc["entries"] or doc["archived"])
        if read_only or self.fallback:
            # Normalize legacy tiers in this copy, without curation, revision
            # bumps, archive pruning, migrations or filesystem changes. A
            # store serving its backup after a failed import is read-only.
            now = time.time()
            for entry in doc["entries"] + doc["archived"]:
                self._classify(entry, now)
            # Show expiry as the next write will store it (Recall, the index
            # and replication read without the lock; see _maintain).
            over = [e for e in doc["entries"] if isinstance(e, dict) and expired(e, now)]
            if over:
                gone = {id(e) for e in over}
                doc["entries"] = [e for e in doc["entries"] if id(e) not in gone]
                doc["archived"] += over
            doc["archived"] = [e for e in doc["archived"]
                               if not isinstance(e, dict) or not expired(e, now, ARCHIVE_RETENTION)]
            if derive:
                # What the next maintenance pass derives (repaired links,
                # settled contention), shown now. Never for a replica: a repair
                # can bump a revision this store has not stored yet.
                self._repair_supersession_links(doc)
                self._settle_conflicts(doc)
            return doc
        changed = self._maintain(doc) or changed
        if changed:
            self._write(doc)
        # Removal follows a committed migration, never precedes it. A restart
        # after the write can repeat this cleanup without importing twice.
        if doc.get("schema") == SCHEMA and legacy.exists():
            legacy.unlink()
        return doc

    @staticmethod
    def _classify(e, now):
        """Normalize tier fields; demote legacy agent saves to durable.

        The clock is deliberately left alone: every worker reaches the same
        result for the same record, and an equal clock keeps each side's
        local copy, so classification never replicates as an edit.
        """
        if e.get("protected"):
            e.pop("durable", None)
            if e.get("saved_by") == "user":
                return
            if legacy_saved_by(e) == "user":
                e["saved_by"] = "user"
                return
            activity = max(float(e.get("updated_at") or 0), float(e.get("last_recalled_at") or 0))
            e.update(protected=False, durable=True, saved_by="agent")
            e.pop("always", None)  # only an owner-saved fact applies always
            grace = VOLATILE_GRACE if volatile(e.get("text")) else MIGRATION_GRACE
            e["expires_at"] = max(activity + lifetime(e), now + grace)
        elif "durable" in e and not isinstance(e["durable"], bool):
            e["durable"] = bool(e["durable"])

    def _repair_supersession_links(self, doc):
        """Repair invalid links without resurrecting expired replacement values.

        Keep direct edges: flattening loses learner-proposed intermediate
        replacements, which cannot be recovered from wording after withdrawal.
        Forget/curation restores only the nearest eligible predecessor.
        Expiry, overflow and archive pruning are not evidence of retraction:
        their predecessors keep links and age out on their own. Read paths
        repair legacy links too. Text and lifetime are never renewed here.
        """
        from fluid.codemode.behavior import MAX_LEARNED_RULES
        from fluid.codemode.supersession import replacement_evidence
        from fluid.context.screening import screen_findings
        records = doc["entries"] + doc["archived"]
        by_id = {global_id(e): e for e in records}
        forgotten_links = {global_id(e): e.get("superseded_by") for e in doc["tombstones"]}

        def is_forgotten(pointer):
            return pointer in forgotten_links

        def deletion_successor(pointer, origin):
            # Deletion bodies form their own graph, including concurrent
            # cross-worker cycles. Resolve it before planning a metadata bump.
            seen = {origin}
            while pointer:
                if pointer in seen:
                    return None
                seen.add(pointer)
                if not is_forgotten(pointer):
                    return pointer
                pointer = forgotten_links[pointer]
            return None

        now = time.time()
        for _ in range(len(records) + 1):
            plans = []
            restored = []
            for old in records:
                if not old.get("superseded_by"):
                    continue
                # Only an explicit replacement/automatic evidenced correction
                # retires a protected fact. Learner proposals keep it live.
                # Old chain walks persisted a downgraded direct confirmation;
                # recover that durable evidence before considering withdrawal.
                if (old.get("protected") and old.get("retired_reason") == "superseded"
                        and not old.get("supersession_confirmed")):
                    plans.append((old, old["superseded_by"], True))
                    continue
                node, seen = old, {global_id(old)}
                confirmed = bool(old.get("supersession_confirmed"))
                while pointer := node.get("superseded_by"):
                    if pointer in seen:
                        plans.append((old, None, False))  # void every cycle edge
                        break
                    seen.add(pointer)
                    target = by_id.get(pointer)
                    forgotten = is_forgotten(pointer)
                    retired = (target is not None and target.get("retired_at")
                               and target.get("retired_reason") != "superseded"
                               and not target.get("superseded_by"))
                    if forgotten or retired:
                        if node is old:
                            # A forgotten intermediate may still bridge to a
                            # newer value, including a concurrent replica link.
                            onward = deletion_successor(pointer, global_id(old)) if forgotten else None
                            if onward != old.get("superseded_by"):
                                plans.append((old, onward, confirmed if onward else False))
                        break  # an intermediate retracted leaf is repaired first
                    if target is None:
                        break  # archive pruning is not a retraction
                    # Legacy protected proposals used word overlap alone. On
                    # every read/merge, withdraw unsupported metadata edges,
                    # never either fact. Confirmed owner links remain binding.
                    if (node.get("protected") and not node.get("supersession_confirmed")
                            and node.get("retired_reason") != "superseded"
                            and not replacement_evidence(dict(node, superseded_by=None), target,
                                                         proposed=True)):
                        plans.append((node, None, False))
                        break
                    old_scope, target_scope = old.get("scope", "global"), target.get("scope", "global")
                    compatible_scope = old_scope == target_scope or (target_scope == "global" and old_scope.startswith("project:"))
                    if (not compatible_scope or old.get("worker") != target.get("worker")
                            or target.get("provenance") == "tool"
                            or (old.get("protected") and not target.get("protected"))
                            or screen_findings(target["text"])):
                        plans.append((old, None, False))
                        break
                    if not target.get("superseded_by"):
                        if (old.get("protected") and target.get("protected")
                                and replacement_evidence(dict(old, superseded_by=None), target)):
                            confirmed = True
                        if confirmed != bool(old.get("supersession_confirmed")):
                            plans.append((old, old["superseded_by"], confirmed))
                        break
                    # Confirmation describes this direct edge, never every
                    # descendant. A learner proposal on B cannot revoke A→B.
                    node = target
            if not plans:
                break
            for old, pointer, confirmed in plans:
                if pointer:
                    old.update(superseded_by=pointer, supersession_confirmed=confirmed)
                else:
                    old.pop("superseded_by", None)
                    old.pop("supersession_confirmed", None)
                    room = old.get("protected") or (
                        _learned_rules(doc, old.get("scope", "global")) < MAX_LEARNED_RULES if _is_rule_key(old.get("key"))
                        else sum(_in_pool(e) for e in doc["entries"]) < MAX_AGENT_LIVE)
                    if (old.get("retired_reason") == "superseded" and room
                            and not expired(old, now)):
                        doc["archived"] = [e for e in doc["archived"] if e is not old]
                        if not any(e is old for e in doc["entries"]):
                            doc["entries"].append(old)
                        old.pop("retired_at", None)
                        old.pop("retired_reason", None)
                    if any(e is old for e in doc["entries"]):
                        restored.append(old)
                self._bump_metadata(doc, old)
            if restored:
                self._apply_supersessions(doc, restored)

    def _maintain(self, doc, keep=None, arrived=frozenset()):
        """Expire, classify and bound the store. Never refuses for room.

        ``keep`` is a fact saved in this transaction: it is never the one
        archived to make room for itself. ``arrived`` names IDs a merge just
        added; dropping one of those is not a local loss (see _note_loss).
        """
        before = json.dumps(doc, sort_keys=True)
        now = time.time()
        for bucket in ("entries", "archived"):
            doc[bucket] = [e for e in doc[bucket] if isinstance(e, dict) and e.get("id") and e.get("text")]
            for e in doc[bucket]:
                e["history"] = [h for h in e.get("history", []) if h.get("at", 0) > now - HISTORY_TTL][-MAX_HISTORY:]
                self._classify(e, now)
        # Expiry does not become a forget tombstone. It travels with the fact
        # so replaying an old snapshot cannot renew its lifetime. An expired
        # live fact moves to the archive, where Recall still finds it and a
        # save brings it back; ARCHIVE_RETENTION after its expiry it is
        # removed for good. What is ``lasting`` never is.
        # Lineage does not exempt inferred facts from TTL or storage caps.
        self._repair_supersession_links(doc)
        over = [e for e in doc["entries"] if expired(e, now)]
        if over:
            gone = {id(e) for e in over}
            doc["entries"] = [e for e in doc["entries"] if id(e) not in gone]
            doc["archived"] += over
        ended = [e for e in doc["archived"] if expired(e, now, ARCHIVE_RETENTION)]
        if ended:
            gone = {id(e) for e in ended}
            doc["archived"] = [e for e in doc["archived"] if id(e) not in gone]
            self._note_loss(doc, "expired_archived", [e for e in ended if e["id"] not in arrived], now)
        self._repair_supersession_links(doc)
        self._settle_conflicts(doc)
        # Past MAX_AGENT_LIVE agent facts, or MAX_EXPLICIT user-saved ones, the
        # least used (deliveries plus Recalls in the last VALUE_WINDOW, then
        # recency) move to the archive. Nothing is dropped for room. Learned
        # behaviour rules are bounded elsewhere (_in_pool). The NEW_FACT_ROOM
        # newest agent facts still inside NEW_FACT_GRACE go last: in a full store
        # every new fact has no uses yet, so ranking by use alone archived each
        # one at the next save, before a chat could use it. The room is a fixed
        # share, so a burst of new facts never pushes out the ones in use.
        value = None
        for limit, room, belongs in ((MAX_AGENT_LIVE, NEW_FACT_ROOM, _in_pool),
                                     (MAX_EXPLICIT, 0, lambda e: bool(e.get("protected")))):
            pool = [e for e in doc["entries"] if belongs(e)]
            if len(pool) <= limit:
                continue
            value = self._db.recent_uses(now - VALUE_WINDOW) if value is None else value
            fresh = sorted((e for e in pool if _created(e) > now - NEW_FACT_GRACE),
                           key=lambda e: (_created(e), str(e.get("id"))), reverse=True)
            new = {id(e) for e in fresh[:min(room, limit // 4)]}
            ranked = sorted(pool, key=lambda e: (e.get("id") == keep, always_applies(e), id(e) in new,
                                                 value.get(e.get("id"), 0),
                                                 usefulness(e), str(e.get("id"))))
            gone = {id(e) for e in ranked[:len(pool) - limit]}
            doc["archived"] += [e for e in doc["entries"] if id(e) in gone]
            doc["entries"] = [e for e in doc["entries"] if id(e) not in gone]
            self._repair_supersession_links(doc)
        # Tombstones are rows kept for a year, then removed. One of a memory
        # that was ``lasting`` stays: so may a copy on a worker that is away.
        doc["tombstones"] = [t for t in doc["tombstones"] if isinstance(t, dict) and (
            t.get("lasting") or float(t.get("deleted_at") or now) > now - TOMBSTONE_RETENTION)]
        return before != json.dumps(doc, sort_keys=True)

    @staticmethod
    def _bound_learned_rules(doc):
        """Hold the learned rules a merge brought together at their own limit
        in each scope (behavior.MAX_LEARNED_RULES), newest first: an older worker's archive
        can carry many it only moved for room, and those come back live here.
        The owner's own rules always stay, and the order is the one
        every worker picks."""
        from fluid.codemode.behavior import MAX_LEARNED_RULES

        learned = sorted((e for e in doc["entries"]
                          if _is_rule_key(e.get("key")) and not e.get("protected")),
                         key=lambda e: (float(e.get("updated_at") or _created(e)), _created(e), global_id(e)),
                         reverse=True)
        scopes: dict[str, list] = {}
        for e in learned:
            scopes.setdefault(e.get("scope", "global"), []).append(e)
        gone = {id(e) for rules in scopes.values() for e in rules[MAX_LEARNED_RULES:]}
        if gone:
            doc["archived"] += [e for e in doc["entries"] if id(e) in gone]
            doc["entries"] = [e for e in doc["entries"] if id(e) not in gone]

    def _settle_conflicts(self, doc):
        """Settle every disagreement a sync left, without the owner. One
        version of a memory stands, and one live fact holds a key in its scope
        (each worker's copy of an environment fact is its own slot): of those
        that differ, the first in :func:`standing_order`. The others are
        archived, where Recall still finds them, as versions of it (``family``).
        They carry no link that revives them: deleting the one that stands
        must not bring an older one back.

        A copy capacity trimming moved to the archive still contends (every
        merge brings it back to compete for room); a retired one does not."""
        now = time.time()
        named = _families(doc["entries"] + doc["archived"] + doc["tombstones"])
        live = _contending(doc, now)

        def places(e):
            family = [("family", named(global_id(e)))]
            return family + ([("key", *_slot(e))] if e.get("key") else [])

        def wording(e):
            # Two copies of one behaviour rule that differ only in spacing,
            # letter case or a closing full stop (behavior.same_rule, what
            # the rule key already treats as one rule) are the same rule,
            # not a dispute: the learner's copy fold archives one of them.
            if _is_rule_key(e.get("key")):
                from fluid.codemode.behavior import rule_identity
                return rule_identity(e["text"]) or e["text"]
            return e["text"]

        held = {}
        for e in live:
            for place in places(e):
                held.setdefault(place, []).append(e)
        disputed = {place for place, group in held.items()
                    if len(group) > 1 and (place[0] == "family" or len({wording(e) for e in group}) > 1)}
        if not disputed:
            return
        stands = {}
        for e in sorted(live, key=standing_order, reverse=True):
            mine = [place for place in places(e) if place in disputed]
            first = next((stands[place] for place in mine if place in stands), None)
            if first is None:
                stands.update(dict.fromkeys(mine, e))
                continue
            _union_rule_fences(first, e)
            if named(global_id(first)) != named(global_id(e)):
                e["family"] = sorted({*(e.get("family") or []), global_id(first)})[-MAX_FAMILY:]
            self._retire_entry(doc, e, NOT_STANDING)

    @staticmethod
    def _note_loss(doc, kind, gone, now):
        """Count facts that left the store without a Forget (local, not
        replicated): totals plus the time of the latest one per kind.

        Only facts this store already held count: callers leave out copies
        a merge added in the same transaction. A replica replaying a copy
        this store deleted earlier (or one it never kept) brings it back
        only for the same trim to drop it again; that is not a new local
        loss, so it neither adds to the total nor refreshes the time
        (#956). The peer that held the copy counts its own loss. A copy
        that a replay brings back into free room is held again, so losing
        it later counts again. Nothing is remembered between transactions,
        so the rule holds after any number of deletions and a restart."""
        if not gone:
            return
        losses = doc.get("losses") if isinstance(doc.get("losses"), dict) else {}
        losses[kind] = int(losses.get(kind, 0) or 0) + len(gone)
        losses[f"last_{kind}_at"] = now
        doc["losses"] = losses

    def reap(self):
        with file_transaction(self.lock):
            doc = self._load()
            before = len(doc["entries"]) + len(doc["archived"])
            after = self._prepare()
            return max(0, before - len(after["entries"]) - len(after["archived"]))

    def claim_inference_call(self, reserve=0, limit: int | None = None):
        """Claim one of the day's inference calls, leaving ``reserve`` unclaimed.

        ``limit`` is the day's cap (the learner's configured budget); None
        is MAX_INFERENCE_CALLS_PER_DAY."""
        with file_transaction(self.lock):
            doc = self._prepare()
            day = int(time.time() // 86400)
            budget = doc.get("inference_budget", {})
            calls = budget.get("calls", 0) if budget.get("day") == day else 0
            cap = MAX_INFERENCE_CALLS_PER_DAY if limit is None else int(limit)
            share = cap - max(0, reserve)
            if calls >= share:
                if self._note_budget_spent(doc, day):
                    self._write(doc, notify=False)
                return False
            doc["inference_budget"] = {"day": day, "calls": calls + 1, "last_at": time.time()}
            if calls + 1 >= share:
                self._note_budget_spent(doc, day)
            self._write(doc, notify=False)
            return True

    @staticmethod
    def _note_budget_spent(doc, day):
        """Record ``day`` as one whose budget (or synthesis share) ran out;
        False when it was already recorded. The last 8 days are kept."""
        days = [d for d in doc.get("inference_budget_spent_days") or [] if isinstance(d, int)]
        if day in days:
            return False
        doc["inference_budget_spent_days"] = sorted(days + [day])[-8:]
        return True

    def inference_budget(self):
        """``{"day", "calls", "last_at"}`` of the day's claims so far, read
        without the lock (the document is replaced atomically); {} when none."""
        budget = self._load(read_only=True).get("inference_budget")
        return dict(budget) if isinstance(budget, dict) else {}

    def inference_budget_spent_days(self):
        """UTC days (``time // 86400``) on which the call budget ran out."""
        days = self._load(read_only=True).get("inference_budget_spent_days")
        return [d for d in days if isinstance(d, int)] if isinstance(days, list) else []

    def snapshot(self, *, read_only=False):
        if read_only:
            # Writers replace the document atomically. No lock file is needed
            # for a read, including observation of a missing store.
            return self._prepare(read_only=True)
        with file_transaction(self.lock):
            return self._prepare()

    def entries(self, archived=False):
        """Facts that apply on this worker (see :func:`visible_on`). A read:
        no lock file, no maintenance write (expiry is projected)."""
        doc = self.snapshot(read_only=True)
        return [self._entry(e) for e in (listed_archive(doc) if archived else doc["entries"])
                if visible_on(e, doc["store_id"])]

    @staticmethod
    def _stands_for(doc, past):
        """The live version of the memory ``past`` is an archived version of,
        and whether it has none at all. One of another kind (a behaviour rule,
        an answer about two memories) is not it: saving an ordinary memory
        never writes one of those."""
        def kind(e):
            return (_is_rule_key(e.get("key")), str(e.get("key") or "").startswith("memory.coexist."))
        named = _families(doc["entries"] + doc["archived"] + doc["tombstones"])
        live = [e for e in doc["entries"] if named(global_id(e)) == named(global_id(past))]
        return next((e for e in live if kind(e) == kind(past) and visible_on(e, doc["store_id"])), None), not live

    def save(self, text, memory_id=None, scope=None, provenance=None, *, protected=False,
             durable=None, key=None, expected_revision=None, source_session=None, restore=False,
             per_worker=False, correction_project=None, scope_default=False, replaces=None, receipt=None,
             when=None, always=None, require_when=False, automatic=False, triggers=None,
             summary=None, check=None, undo=None, _document=None):
        """Save one fact in a tier.

        ``undo`` is the earlier version the owner puts back (learned_change):
        it is its own saver's again, and nothing newly learned.

        ``automatic`` marks background learning (the learner, consolidation).
        Checked under the store lock, it may rewrite a fact only by
        ``memory_id`` at ``expected_revision``; a save without an ID may
        repeat a value already held but never replaces one.

        ``protected`` is the explicit tier (the user asked). ``durable=True``
        is an agent's own save. Neither (the learner, harvests) keeps a
        rewritten fact's existing tier and never downgrades one.

        ``per_worker`` marks an environment fact about this worker: it is
        matched by key or text only against this worker's own copy, and
        replaces the shared copy older versions kept under the same key. A
        user-requested save of such a fact makes it shared again.

        ``scope_default`` says nobody chose ``scope``: a memory about
        ``correction_project`` stays about it.

        ``replaces`` names facts this save supersedes (see :meth:`_supersede`).
        A refused target refuses the whole save, so nothing half-applies.
        ``receipt``, when a dict, is filled with ``replaced`` and ``skipped``
        (IDs and notes) and, for a new protected/durable fact, ``similar``:
        live facts that look like the same subject (:meth:`_similar`).

        ``when`` is the fact's when-line (:func:`validate_when`); a correction
        keeps the existing one unless a new one is given, and
        ``require_when`` (the Remember tool) refuses a new fact without one.
        ``always`` (None keeps the current flag) marks an ALWAYS memory; only
        a protected save may set it.
        ``triggers`` (None keeps the current ones; ``{}`` clears them) are
        explicit just-in-time triggers (:func:`validate_triggers`).
        ``summary`` (None keeps the current one; ``""`` clears it) is an
        act-time rule's index line (:func:`validate_summary`).
        ``check(text, when)`` sees the effective text and when-line of the
        resolved target before anything is written; ValueError refuses.
        """
        if isinstance(key, str) and key.startswith("memory.coexist.job."):
            # Keys of the retired word-matching questions name no rule pair.
            raise ValueError("This answer key belongs to a retired memory question and no longer "
                             "names any saved rules; Recall the rules for the current question; "
                             "nothing was saved")
        text = validate_text(text)
        if when is not None:
            when = validate_when(when)
        if always is not None and type(always) is not bool:
            raise ValueError("always must be true or false")
        if triggers is not None:
            triggers = validate_triggers(triggers)
        if summary is not None:
            summary = validate_summary(summary)
        if always and not protected:
            raise ValueError("always is only for a memory the user asked to apply in every "
                             "chat (user_requested=true); nothing was saved")
        if key is not None and (not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,96}", key)):
            raise ValueError("Invalid memory key")
        replaces = list(dict.fromkeys(replaces or ()))
        if replaces:
            if not (protected or durable):
                raise ValueError("Only a Remember save can replace other facts")
            if len(replaces) > MAX_REPLACES:
                raise ValueError(f"replaces names at most {MAX_REPLACES} facts")
            if not all(isinstance(r, str) and _ID_REF.fullmatch(r) for r in replaces):
                raise ValueError("replaces must list memory IDs from Recall")
        receipt = receipt if isinstance(receipt, dict) else {}
        receipt.update(replaced=[], skipped=[], similar=[])
        place = scope  # as asked: below, a save without one takes the memory's
        fp = fingerprint(text)
        with file_transaction(self.lock) if _document is None else nullcontext():
            doc = self._prepare() if _document is None else _document
            all_entries = doc["entries"] + doc["archived"]
            before = {k: [dict(e) for e in doc[k]] for k in ("entries", "archived")} if _document is None else None
            local = doc["store_id"]
            old = next((e for e in all_entries if e["id"] == memory_id), None) if memory_id else None
            if memory_id and (old is None or not visible_on(old, local)):
                raise ValueError("Unknown memory ID; a rewrite cannot insert a new fact")

            def commit(saved):
                if _document is None:
                    # A value one pass brings back may take a key in the next,
                    # which would otherwise be the next opening of the store.
                    for _ in range(len(all_entries) + 2):
                        if not self._maintain(doc, keep=saved):
                            break
                    else:
                        raise ValueError("Saved memories did not settle; nothing was saved")
                    # Putting an earlier version back is a choice of its own (see ``past``).
                    if past is None and not undo:
                        _keep_names(before, doc, saved, {e["id"] for e in targets}, protected, automatic)
                    self._write(doc)

            targets = []
            if automatic and memory_id and expected_revision is None:
                raise ValueError("Background learning rewrites a fact only at the revision "
                                 "it was shown; nothing was saved")
            replaced_versions, past, family = [], None, None
            if old is not None and _past_version(old):
                if old.get("protected") and not protected:
                    raise ValueError("This older version was saved at the user's request; an agent cannot "
                                     "rewrite it or bring it back unless the user asked for that")
                # A past version is a record of one edit and stays one. Bringing
                # it back is a new edit, with its words, scope and slot and what
                # was written for them, of the memory that stands (which is
                # archived in its turn), or a new memory.
                stands, alone = self._stands_for(doc, old)
                if expected_revision is None and (old.get("protected") or protected):
                    raise ValueError("Recall the existing fact and supply its revision before "
                                     f"correcting it ([{old['id']} r{old.get('revision', 1)}])")
                if expected_revision is not None and old.get("revision", 1) != expected_revision:
                    raise ValueError("Memory changed since it was read; recall it before retrying")
                past, family, as_listed = old, [global_id(old)] if alone else None, when is None
                when = when if when is not None else written_when(old) or ""
                summary = summary if summary is not None else old.get("summary") or ""
                triggers = triggers if triggers is not None else old.get("triggers") or {}
                scope = scope if scope is not None else old.get("scope", "global")
                key = key or old.get("key")
                old, memory_id, expected_revision = stands, None, None
                if stands is not None:
                    replaced_versions = [_not_standing(stands, t) for t in _tips(stands)]
                    memory_id, expected_revision = stands["id"], stands.get("revision", 1)
            addressed = bool(memory_id)
            if not memory_id and key and expected_revision is not None:
                # Restrict corrections to the authenticated project's/global
                # slots. A revision of 1 is also sent on genuinely new saves;
                # preserve that contract only if no slot or deletion evidence
                # exists, rather than guessing a correction's target scope.
                scopes = {scope} if scope is not None else {"global", correction_project}
                scopes.discard(None)
                # A past version is corrected only by its ID, above.
                candidates = [e for e in all_entries if e.get("key") == key and not _past_version(e)
                              and e.get("scope", "global") in scopes and visible_on(e, local)]
                # A slot's confirmed predecessors keep their key in the
                # archive; the current value is the one to correct.
                current = [e for e in candidates
                           if not (e.get("superseded_by") and e.get("supersession_confirmed"))]
                candidates = current or candidates
                fresh = (expected_revision == 1
                         and not any(e.get("key") == key
                                     and (correction_project is None or e.get("scope", "global") in scopes)
                                     for e in all_entries)
                         and not any(t.get("key") == key and t.get("scope") in scopes
                                     for t in doc["tombstones"])
                         and not any(barrier_contains(doc.get("forgotten", ""), "key:" + s + ":" + key)
                                     for s in scopes))
                if len(candidates) > 1 or (not candidates and not fresh):
                    raise ValueError("Key correction is ambiguous or unknown in this scope; Recall and supply memory_id or explicit scope")
                if candidates:
                    old = candidates[0]
                    memory_id = old["id"]
            if old is not None and scope is None:
                scope = old.get("scope", "global")
            # Scope-sensitive canonical keys and tombstones must use the
            # resolved correction scope, not the new-fact global default.

            def about_after(e):
                """The project ``e`` is about from now on. Saved for another
                place it is not about that one alone; an undo brings back the
                one it had."""
                about = (e or {}).get("about") or ""
                if undo:
                    return undo.get("about") or about
                if place not in (None, about) and not (scope_default and about == correction_project):
                    return ""
                return about

            key = key or (canonical_key(text) if scope in (None, "global") and not about_after(old) else None)

            # Pair answers are separate decisions even when their prose is
            # identical. Tombstone text fences must not poison a different
            # pair; id/key fences still prevent restoring this one.
            old_answer = bool(old and str(old.get("key") or "").startswith("memory.coexist."))
            if old is not None and str(key or "").startswith("memory.coexist.") and not old_answer:
                raise ValueError("An ordinary fact cannot be moved into the answer namespace; "
                                 "save a separate owner answer; nothing was saved")
            # Only an answer that stays in its control namespace may ignore a
            # text fence. Rekeying it to an ordinary rule restores that fence.
            pair_answer = str(key or (old or {}).get("key") or "").startswith("memory.coexist.")
            fence = _fence_fingerprint(text, key or (old or {}).get("key"))
            # The frozen pre-SQLite barrier still fences what was forgotten
            # before tombstone rows were kept for a year.
            suppressed = not pair_answer and barrier_contains(doc.get("forgotten", ""), "text:" + fence)
            # A behaviour rule keeps the key its first wording gave it through
            # every edit and family move, so a deleted rule's key names text
            # that family may never have held. Its per-family text fences
            # cover each wording it did hold; the key fence would block an
            # unrelated rule.
            slot_fenced = bool(key) and not _is_rule_key(key)
            # Correcting a memory that is here claims nothing that was
            # forgotten: a worker that had not seen it forgot another one of
            # its slot, or its own words in another spelling. An archived one
            # only the owner brings back past that.
            here = [e for e in (past, old) if e is not None and (protected or not e.get("retired_at"))
                    and (scope or "global") == e.get("scope", "global")]
            same_words = any(_fence_fingerprint(e["text"], e.get("key")) == fence for e in here)
            if same_words:
                suppressed = False
            if any(key == e.get("key") for e in here):
                slot_fenced = False
            if slot_fenced:
                suppressed = suppressed or barrier_contains(doc.get("forgotten", ""),
                                                            "key:" + (scope or "global") + ":" + key)
            if suppressed and not (protected and restore):
                raise ValueError("This fact matches a deletion barrier; an explicit restore request is required")
            for t in doc["tombstones"]:
                text_match = (not pair_answer and not same_words and not str(t.get("key") or "").startswith("memory.coexist.")
                              and fence in t.get("fingerprints", []))
                if text_match or (slot_fenced and t.get("key") == key and t.get("scope") == (scope or "global")):
                    if not (protected and restore):
                        raise ValueError("This fact was forgotten; an explicit restore request is required")
            if past is not None and key:
                # The slot it comes back to may be another memory's by now:
                # the newer value takes it, but never a rule's or, for an
                # agent, the owner's.
                holder = next((e for e in doc["entries"] if e is not old and e.get("key") == key
                               and e.get("scope", "global") == (scope or "global") and visible_on(e, local)), None)
                if holder is not None and _is_rule_key(key):
                    raise ValueError(f"another rule already holds {key}; edit or delete that one instead")
                if holder is not None and automatic:
                    raise ValueError(f"[{holder['id']}] already holds another value; background learning "
                                     "replaces it only by its listed ID; nothing was saved")
                if holder is not None and holder.get("protected") and not protected:
                    raise ValueError(f"{key} is held by [{holder['id']}], saved at the user's request; an agent "
                                     "cannot replace it unless the user asked for the change")
            if old is None and past is None:
                # Another worker's environment fact is never this save's
                # target. A per-worker save matches this worker's copy, or a
                # fact the user saved under that key, which it may not rewrite.
                matches = [e for e in all_entries if e.get("scope", "global") == (scope or "global")
                            and ((e.get("worker") == local or (e.get("protected") and not e.get("worker")))
                                 if per_worker else visible_on(e, local))
                            and ((key and e.get("key") == key and e.get("retired_reason") != NOT_STANDING) or (
                                not str(key or "").startswith("memory.coexist.")
                                and not str(e.get("key") or "").startswith("memory.coexist.")
                                # A behaviour rule matches only by its key: the
                                # same text for another family is a separate
                                # rule, and an ordinary fact with that text is
                                # never turned into a rule (or back).
                                and not (_is_rule_key(key) or _is_rule_key(e.get("key")))
                                and fingerprint(e["text"]) == fp))]

                live = {id(e) for e in _contending(doc, time.time())}
                # Written over a replaced value, other words would stay as
                # hidden as it is. And an archived memory in the same words
                # would come back under the name it had, not the one asked for.
                matches = [e for e in matches if (fingerprint(e["text"]) == fp or not e.get("superseded_by")) and not (
                    key and id(e) not in live and not e.get("superseded_by") and e.get("retired_reason") != NOT_STANDING
                    and e.get("key") not in (None, key))]
                # A name is its current value's, before any memory in the same words.
                matches.sort(key=lambda e: not (id(e) in live and key and e.get("key") == key))
                old = next((e for e in matches if e.get("retired_reason") != NOT_STANDING), None)
                if old is None and matches:
                    # Its words are an older version of a memory: only a save
                    # that names it puts it in the place of the one that stands.
                    stands, _ = self._stands_for(doc, matches[0])
                    if stands is not None:
                        raise ValueError(
                            f"[{matches[0]['id']} r{matches[0].get('revision', 1)}] says this, an older version of "
                            f"[{stands['id']} r{stands.get('revision', 1)}]; pass its memory_id and expected_revision "
                            "to bring it back")
                    entry = self.save(
                        text, matches[0]["id"], scope, provenance, protected=protected, durable=durable, key=key,
                        expected_revision=matches[0].get("revision", 1), source_session=source_session,
                        restore=restore, per_worker=per_worker, correction_project=correction_project,
                        replaces=replaces, receipt=receipt, when=when, always=always, require_when=require_when,
                        automatic=automatic, triggers=triggers, summary=summary, check=check, _document=doc)
                    targets = [{"id": r} for r in receipt["replaced"]]  # what it named there, it named here
                    commit(entry.id)
                    return entry
            if check is not None:
                # The fact as it will be saved, once the target is resolved and
                # before any write: a correction keeps its when-line unless it
                # sends one. ``check`` raises ValueError to refuse.
                check(text, when if when is not None else (old or {}).get("when"))
            rule_summary = summary if summary is not None else (old or {}).get("summary")
            if rule_summary:
                # The when-line and summary render as one index line; each
                # may pass the screen alone and still read as one directive.
                from fluid.context.screening import screen_findings
                rule = {"text": text, "summary": rule_summary,
                        "when": when if when is not None else written_when(old or {})}
                if screen_findings(act_line(rule)) or screen_findings(act_line(rule, bare=True)):
                    raise ValueError("summary matches an injection pattern")
            about = about_after(old)
            # An agent repeating what was replaced since changes nothing about it.
            stale = bool(old and past is None and old.get("superseded_by") and not protected and not undo
                         and fingerprint(old["text"]) == fp)
            if about and is_named(key) and past is None and not undo and (scope or "global") == "global":
                raise ValueError(f"[{old['id']}] is about one project, and a key holds one value for every project; "
                                 "save it without the key, or with scope=global if it holds everywhere")
            if (old and past is None and not protected and not undo and old.get("superseded_by")
                    and (is_superseded(old) or any(e is old for e in doc["archived"])) and fingerprint(old["text"]) != fp):
                raise ValueError(f"[{old['id']}] was itself replaced by [{old['superseded_by']}]; "
                                 "correct that fact instead")
            replaced_place = bool(old) and not stale and about != (old.get("about") or "")
            # What was learned carries an Undo, so there it is a version of its own.
            relocated = replaced_place and automatic
            now = time.time()
            # A behaviour rule moved to another model family keeps its text but
            # changes its key: that is a revision, not a repeat of the same save.
            # So is one moved by its ID to another scope. Any other memory keeps
            # its scope in a save that changes nothing else: in the new scope
            # its words could read as replacing a memory there.
            rekey = bool(old) and _is_rule_key(key) and (old.get("key") != key or bool(
                addressed and scope and old.get("scope", "global") != scope))
            slot = key or (old or {}).get("key")
            if rekey or (replaced_place and _is_rule_key(slot)):
                # Two rows on one rule key replicate as a conflict and drop out
                # of prompts: a move onto a slot another rule holds is refused,
                # whoever makes it (the learner, the owner, an undo).
                target_scope = scope or old.get("scope", "global")
                if any(e["id"] != old["id"] and e.get("key") == slot
                       and e.get("scope", "global") == target_scope and visible_on(e, local)
                       for e in doc["entries"]):
                    raise ValueError(f"another rule already holds {slot}; edit or delete that one instead")
            archived_old = bool(old) and any(e is old for e in doc["archived"])
            if replaces:
                new_scope = scope or (old.get("scope", "global") if old else "global")
                new_worker = (None if protected else local if per_worker
                              else old.get("worker") if old else None)
                targets = self._replacement_targets(
                    doc, replaces, text=text, protected=protected, scope=new_scope,
                    worker=new_worker, self_id=old["id"] if old else None, receipt=receipt)
            if stale and (archived_old or is_superseded(old)) and not rekey:
                # Before anything about it, or what it would replace, is written.
                if expected_revision is not None and old.get("revision", 1) != expected_revision:
                    raise ValueError("Memory changed since it was read; recall it before retrying")
                if targets:
                    raise ValueError(f"[{old['id']}] was itself replaced by "
                                     f"[{old['superseded_by']}]; correct that fact instead")
                return self._entry(old)
            if old and old.get("protected") and not protected:
                if (durable and old["text"] == text
                        and not self._metadata_differs(old, when, always, triggers, summary)):
                    if replaced_place:
                        _set_metadata(old, "about", about, doc["store_id"])
                    if targets or replaced_place:
                        self._supersede(doc, old, targets)
                        self._maintain(doc, keep=old["id"])
                        receipt["replaced"] = self._replaced(old, targets)
                        commit(old["id"])
                    return self._entry(old)  # already saved at the user's request
                if durable:
                    raise ValueError("This fact was saved at the user's request; an agent cannot "
                                     "rewrite it unless the user asked for the change")
                raise ValueError("Background learning cannot rewrite an explicitly saved fact")
            reusable_archive = archived_old and not old.get("superseded_by")
            if (automatic and old is not None and not addressed and not reusable_archive
                    and (old["text"] != text or rekey)):
                # A save without an ID found the live slot or text it
                # matches: it may repeat that value, but replacing it needs
                # the ID and revision this pass was shown, or a newer value
                # is lost. An archived value is not listed to the learner and
                # is no longer current, so a new observation may replace it;
                # a superseded one is not: rewriting it would keep its link to
                # the fact that replaced it, so forgetting that fact would
                # bring back the learner's text as if the owner had said it.
                raise ValueError(f"[{old['id']}] already holds another value; background learning "
                                 "replaces it only by its listed ID; nothing was saved")
            # A revision guards a rewrite. A key-addressed correction must have
            # resolved above; an unkeyed new save has no slot to compare.
            if expected_revision is not None and old and old.get("revision", 1) != expected_revision:
                raise ValueError("Memory changed since it was read; recall it before retrying")
            if automatic and not addressed and key:
                # Nor does repeating one value take the slot of another.
                holder = next((e for e in doc["entries"] if e is not old and e.get("key") == key and e["text"] != text
                               and e.get("scope", "global") == (scope or "global") and visible_on(e, local)), None)
                if holder is not None:
                    raise ValueError(f"[{holder['id']}] already holds another value; background learning "
                                     "replaces it only by its listed ID; nothing was saved")
            # An owner correction of either endpoint resolves the displayed pair.
            resolves = bool(old and memory_id and protected and expected_revision is not None
                            and (old.get("superseded_by") or any(
                                e.get("superseded_by") == global_id(old)
                                and not e.get("supersession_confirmed") for e in all_entries)))
            if old is None and require_when and when is None:
                raise ValueError("when is required for a new memory: the situation in which a "
                                 "future agent should load it (for example 'When choosing a "
                                 "model for a subagent'), not a summary; nothing was saved")
            # The learner and harvests never downgrade an agent's durable fact.
            is_durable = not protected and bool(durable or (old and old.get("durable")))
            # An explicit correction also claims user provenance and shares a
            # worker-tagged fact, even when its text/metadata did not change.
            same_authority = not old or not protected or (
                not old.get("worker") and (not provenance or old.get("provenance") == provenance))
            if (old and past is None and not rekey and not relocated and not archived_old and not resolves and old["text"] == text
                    and not targets and self._metadata_differs(old, when, always, triggers, summary)
                    and same_authority and old.get("protected", False) == protected
                    and (protected or bool(old.get("durable")) == is_durable)):
                # Same live value, new when-line or always flag: a metadata edit.
                # Archived saves must take the reactivation path below.
                # Stamped per field (METADATA_FIELDS), not a new revision, so
                # the revision, clock, updated_at and history stay as they are.
                self._edit_metadata(doc, old, when, always, protected=protected, triggers=triggers, summary=summary,
                                    expected_revision=expected_revision, exclude=())
                if replaced_place:
                    _set_metadata(old, "about", about, doc["store_id"])
                self._maintain(doc, keep=old["id"])
                commit(old["id"])
                return self._entry(old)
            if (old and past is None and not rekey and not relocated and not resolves and old["text"] == text
                    and same_authority and old.get("protected", False) == protected and bool(old.get("durable")) == is_durable):
                if not (protected or durable):
                    if archived_old and not old.get("retired_at") and old.get("expires_at", now + 1) <= now:
                        # Observed again after it expired into the archive:
                        # it is current again, with a fresh lifetime.
                        old["expires_at"] = now + lifetime(old)
                        doc["archived"] = [e for e in doc["archived"] if e is not old]
                        doc["entries"].append(old)
                        self._maintain(doc, keep=old["id"])
                        commit(old["id"])
                    return self._entry(old)
                if old.get("superseded_by"):
                    if targets:
                        raise ValueError(f"[{old['id']}] was itself replaced by "
                                         f"[{old['superseded_by']}]; correct that fact instead")
                    return self._entry(old)  # an observation cannot revive a known stale value
                if self._metadata_differs(old, when, always, triggers, summary):
                    # Same text with replaces= and a new when-line or always
                    # flag: the metadata edit applies too (guarded as above).
                    self._edit_metadata(doc, old, when, always, protected=protected, triggers=triggers, summary=summary,
                                        expected_revision=expected_revision,
                                        exclude={e["id"] for e in targets})
                if replaced_place:
                    _set_metadata(old, "about", about, doc["store_id"])
                # Saving the same fact again is a use: renew a durable fact's
                # lifetime and bring an archived one back. No new revision.
                if durable:
                    old["expires_at"] = max(old.get("expires_at", 0), now + lifetime(old))
                old["last_recalled_at"] = now
                if archived_old:
                    doc["archived"] = [e for e in doc["archived"] if e is not old]
                    doc["entries"].append(old)
                # A rule learned again is a new correction, and so is a version
                # brought back: without a fresh time either would be ranked by
                # its old one and put straight back (_bound_learned_rules,
                # _settle_conflicts).
                relearned = archived_old and not old.get("protected") and (automatic or _is_rule_key(old.get("key")))
                if old.pop("retired_at", None) or relearned:
                    old["updated_at"] = self._write_time(doc, now)
                    # Undoing a retirement is an edit replicas must see, or
                    # their retired copy would win the next merge.
                    old.pop("retired_reason", None)
                    old.pop("twins", None)
                    old["edits"] = [*_edits(old), _edit_id(old, text, protected, old.get("revision", 1) + 1, doc["store_id"])][-MAX_EDITS:]
                    clock = dict(old.get("clock") or {old["origin"]: old.get("revision", 1)})
                    clock[doc["store_id"]] = clock.get(doc["store_id"], 0) + 1
                    old.update(clock=clock, revision=old.get("revision", 1) + 1)
                    old.pop("learned", None)
                    if automatic and archived_old:
                        _note_learned(old, now, False)
                        if is_durable:
                            old["saved_by"] = "learner"
                if targets:
                    self._supersede(doc, old, targets)
                self._maintain(doc, keep=old["id"])
                receipt["replaced"] = self._replaced(old, targets)
                commit(old["id"])
                return self._entry(old)
            # A bare revision names no memory.
            if old and old.get("protected") and (expected_revision is None or not memory_id):
                ref = f"[{old['id']} r{old.get('revision', 1)}]"
                fix = f"pass memory_id={old['id']} expected_revision={old.get('revision', 1)}"
                if key and old.get("key") == key:
                    # One current value per slot: name it so one retry updates it.
                    raise ValueError(f"{key} exists as {ref}; {fix} to update it, "
                                     "folding in what still holds")
                raise ValueError("Recall the existing fact and supply its revision before "
                                 f"correcting it ({ref}; {fix})")
            entry = dict(old) if old else {
                "id": f"m{doc['next_id']}", "origin": doc["store_id"],
                "created_at": now, "revision": 0, "uses": 0,
            }
            if not old:
                doc["next_id"] += 1
                if family:
                    entry["family"] = family
            for other in entry.pop("alternatives", None) or []:
                # This save answers what an older worker left open.
                if isinstance(other, str) and other:
                    _keep_version(entry, {"text": other, "key": entry.get("key")}, now)
            entry.pop("conflicted", None)
            entry.pop("conflict_settled", None)
            entry.pop("twins", None)
            used = _outdated(doc["tombstones"], doc["archived"]) | {t["id"] for t in doc["tombstones"]} | {
                f"{_base_id(t['id'])}.{v}" for t in doc["tombstones"] for v in _gone_versions(t)}
            while _version_id(entry, _edit_id(entry, text, protected, entry["revision"] + 1, doc["store_id"])) in used:
                entry["revision"] += 1  # the same words, said here before: another edit
            edits = [*(_edits(old) if old else ()), _edit_id(entry, text, protected, entry["revision"] + 1, doc["store_id"])]
            if past is not None:
                entry.update(brought_as=edits[-1], brought_from=_version_names(past)[-1])
            # A past version that had no slot takes none from the one it replaces.
            key = key if past is not None else key or entry.get("key")
            history = list(entry.get("history", []))
            replaced = bool(old and (old["text"] != text or rekey or relocated))
            if replaced:
                history.append(_version_kept(old, now))
            clock = dict(entry.get("clock") or {entry["origin"]: entry["revision"]})
            # Wordings that lost to this one in a sync stay fenced ahead of
            # older history, so deleting it later stops them coming back. Each
            # keeps the family that held it (recorded at merge).
            reserve = _contested(old) if old and _is_rule_key(old.get("key")) else []
            clock[doc["store_id"]] = clock.get(doc["store_id"], 0) + 1
            if len(clock) > 64:
                raise ValueError("Memory has too many concurrent writers; no correction was saved")
            entry.update(clock=clock, text=text, edits=edits[-MAX_EDITS:],
                         updated_at=self._write_time(doc, now), revision=entry["revision"] + 1,
                         scope=scope or entry.get("scope", "global"),
                         provenance=provenance or entry.get("provenance", "session"),
                         protected=protected, key=key,
                         history=history[-MAX_HISTORY:], source_session=source_session or entry.get("source_session"),
                         **_rule_fences(entry, key, text, history, reserve),
                         # A save is a use: the value lives a full lifetime again.
                         expires_at=0 if protected else now + AGENT_TTL)
            settled = is_named(key) or entry["scope"] != "global"  # its key or scope says where it counts
            if replaced_place or (entry.get("about") and settled):
                _set_metadata(entry, "about", "" if settled else about, local, at=now)
            entry.pop("contested", None)  # fenced above
            entry.pop("learned", None)
            if automatic and not undo:
                _note_learned(entry, now, replaced and not archived_old)
            # A rewrite is a new value: it lives again even if curation had
            # retired the old one.
            entry.pop("retired_at", None)
            entry.pop("retired_reason", None)
            if resolves:
                entry.pop("superseded_by", None)
                entry.pop("supersession_confirmed", None)
            if per_worker and not protected:
                entry["worker"] = local
            elif protected:
                entry.pop("worker", None)  # what the user states is shared
            if past is not None and key:
                # Another memory says the same in this very slot: one of them
                # stands, as with any two values of a slot.
                same = [global_id(e) for e in doc["entries"] if e["id"] != entry["id"] and e.get("key") == key
                        and e["text"] == text and e.get("scope", "global") == entry["scope"]
                        and e.get("worker") == entry.get("worker")]
                if same:
                    entry["family"] = sorted({*(entry.get("family") or []), *same})[-MAX_FAMILY:]
            if is_durable:
                # Only the Memory page reads it: what was learned carries an Undo.
                entry.update(durable=True, saved_by="learner" if automatic else "agent")
            if not protected:
                entry["expires_at"] = min(entry["expires_at"], now + lifetime(entry))
            if not is_durable:
                entry.pop("durable", None)
                if protected:
                    entry["saved_by"] = "user"
                else:
                    entry.pop("saved_by", None)
            if is_durable and undo and undo.get("saved_by"):
                entry["saved_by"] = undo["saved_by"]
            if past is not None:
                # It comes back as it is listed, stamps and all, plus what this
                # save changes: not as the one it replaces had it.
                for k in (k for f in WORDING_FIELDS for k in (f, f + "_at", f + "_basis")):
                    entry.pop(k, None)
                    if past.get(k) is not None:
                        entry[k] = past[k]
                if as_listed:
                    when = None  # checked above with the line it is listed by, which this save does not change
            if when is not None and (when != entry.get("when") or entry.get("when_basis")):
                # Supplying a line makes it explicit, even one worded like the
                # backfill's (see written_when).
                _set_metadata(entry, "when", when, local)
            if always is not None and always != bool(entry.get("always")):
                _set_metadata(entry, "always", always, local)
            if triggers is not None and triggers != (entry.get("triggers") or {}):
                _set_metadata(entry, "triggers", triggers, local)
            if summary is not None and summary != (entry.get("summary") or ""):
                _set_metadata(entry, "summary", summary, local)
            if not protected or not entry.get("always"):
                entry.pop("always", None)  # only an owner-saved fact applies always
            present = any(e["id"] == entry["id"] for e in doc["entries"])
            doc["entries"] = [entry if e["id"] == entry["id"] else e for e in doc["entries"]]
            if not present:
                doc["entries"].append(entry)
            if past is not None:
                past["brought_back"] = _edits(past)[-1]  # no longer listed: see listed_archive
            kept = {e["id"] for e in replaced_versions}
            doc["archived"] = [e for e in doc["archived"]
                               if e["id"] != entry["id"] and e["id"] not in kept] + replaced_versions
            if per_worker and entry.get("key"):
                # The copy older versions shared between workers under this
                # key goes to the archive, so it stops being shown everywhere.
                for shared in [e for e in doc["entries"] if not e.get("worker") and e is not entry
                               and e.get("key") == entry["key"]
                               and e.get("scope", "global") == entry["scope"]
                               and e.get("provenance") == "tool"
                               and not e.get("protected") and not e.get("durable")]:
                    self._retire_entry(doc, shared, "per-worker")
            if resolves:
                for previous in doc["entries"] + doc["archived"]:
                    if previous.get("superseded_by") == global_id(entry):
                        previous["supersession_confirmed"] = True
                        self._bump_metadata(doc, previous)
            if targets:
                self._supersede(doc, entry, targets)
            self._apply_supersessions(doc, [entry])
            self._maintain(doc, keep=entry["id"])
            receipt["replaced"] = self._replaced(entry, targets)
            if old is None and (protected or is_durable):
                try:
                    receipt["similar"] = self._similar(doc, entry, {e["id"] for e in targets},
                                                       correction_project)
                except Exception:  # noqa: BLE001 — a hint never fails the save
                    _log.debug("similar-facts hint failed", exc_info=True)
            commit(entry["id"])
            return self._entry(entry)

    @staticmethod
    def _entry(entry):
        from fluid.codemode.skills import MemoryEntry
        allowed = {f.name for f in fields(MemoryEntry)}
        data = {k: v for k, v in entry.items() if k in allowed}
        data["when"] = written_when(entry)
        return MemoryEntry(**data)

    @staticmethod
    def _write_time(doc: dict, now: float) -> float:
        """``now``, or the next instant after the newest write this store holds.

        Supersession treats only a strictly later fact as a replacement. The
        Windows clock moves in ~16 ms steps, so two saves in one step would
        tie and the newer one would never replace the older.
        """
        newest = max((float(e.get("updated_at") or 0) for e in doc["entries"] + doc["archived"]),
                     default=0.0)
        return now if now > newest else math.nextafter(newest, math.inf)

    @staticmethod
    def _bump_metadata(doc, entry):
        clock = dict(entry.get("clock") or {entry["origin"]: entry.get("revision", 1)})
        clock[doc["store_id"]] = clock.get(doc["store_id"], 0) + 1
        if len(clock) > 64:
            raise ValueError("Memory has too many concurrent writers; no supersession was saved")
        _set_tips(entry, _edits(entry), _tips(entry))
        entry.update(clock=clock, revision=entry.get("revision", 1) + 1)

    def _apply_supersessions(self, doc, candidates=None):
        """Link clear replacements without changing/deleting predecessor text."""
        from fluid.codemode.behavior import same_rule
        from fluid.codemode.supersession import replacement_evidence, has_replacement_signal
        from fluid.context.screening import screen_findings
        changed = []
        # Older linked records are bridges for partially repaired legacy
        # chains; direct edges keep proposal history recoverable on withdrawal.
        current = sorted(candidates if candidates is not None else doc["entries"] + [
            e for e in doc["archived"] if e.get("superseded_by")],
                         key=lambda e: (e.get("updated_at", 0), e["id"]))
        for new in current:
            if (not has_replacement_signal(new["text"])
                    or (candidates is not None and new.get("superseded_by")) or screen_findings(new["text"])):
                continue
            for old in list(doc["entries"]):
                if ((old.get("protected") and not new.get("protected"))
                        or not replacement_evidence(old, new)
                        # "Use pnpm, it replaces npm" does not replace itself:
                        # the learner folds copies, and leaves the same words
                        # for other models or another place alone.
                        or (_is_rule_key(old.get("key")) and same_rule(old["text"], new["text"]))
                        # One about a project speaks for no other chat.
                        or (new.get("about") and counts_in(new) not in (new.get("scope", "global"), counts_in(old)))):
                    continue
                old["superseded_by"] = global_id(new)
                old.pop("copy_of", None)
                # Both are owner-saved and the successor explicitly replaces
                # the old value: no need to ask the owner the same question.
                old["supersession_confirmed"] = bool(new.get("protected"))
                if old.get("protected"):
                    self._bump_metadata(doc, old)
                else:
                    self._retire_entry(doc, old, "superseded")
                changed.append(old["id"])
        return changed

    @staticmethod
    def _replacement_targets(doc, replaces, *, text, protected, scope, worker, self_id, receipt):
        """Resolve Remember(replaces=[...]) before anything is written.

        The rules mirror what :meth:`_repair_supersession_links` keeps, so a
        link made here is not voided on the next maintenance pass: a
        compatible scope (same scope, or a global save over a project fact),
        the same worker, and an owner-saved target only for an owner-saved
        replacement. Any refusal raises, so the whole save is refused.
        """
        from fluid.context.screening import screen_findings
        if screen_findings(text):
            raise ValueError("This text matches an injection pattern, so it cannot replace "
                             "saved facts")
        local = doc["store_id"]
        records = doc["entries"] + doc["archived"]
        targets = []
        for ref in replaces:
            old = next((e for e in records if e["id"] == ref or global_id(e) == ref), None)
            if old is None or not visible_on(old, local):
                raise ValueError(f"replaces names an unknown memory ID [{ref}]; "
                                 "Recall it and retry")
            if old["id"] == self_id:
                raise ValueError("replaces cannot name the fact being saved")
            if _past_version(old):
                receipt["skipped"].append(f"[{old['id']}] is an older version and already archived")
                continue
            if old.get("protected") and not protected:
                raise ValueError(
                    f"[{old['id']}] was saved at the user's request; replace it only when the "
                    "user asked for the change (user_requested=true). Nothing was saved")
            old_scope = old.get("scope", "global")
            if old_scope != scope and counts_in(old) == scope:
                raise ValueError(f"[{old['id']}] was saved for every project before it was sorted; correct it "
                                 "with memory_id instead. Nothing was saved")
            if old_scope != scope and not (scope == "global" and old_scope.startswith("project:")):
                raise ValueError(f"[{old['id']}] is scoped to {old_scope}; a fact scoped to "
                                 f"{scope} cannot replace it. Nothing was saved")
            if old.get("worker") != worker:
                raise ValueError(f"[{old['id']}] describes one worker's environment; correct it "
                                 "with memory_id instead. Nothing was saved")
            if old.get("superseded_by") and (old.get("supersession_confirmed")
                                             or not old.get("protected")):
                receipt["skipped"].append(f"[{old['id']}] was already replaced")
                continue
            targets.append(old)
        return targets

    def _supersede(self, doc, new, targets):
        """Archive ``targets`` as confirmed predecessors of ``new``.

        Not a delete: no tombstone or deletion barrier, text and history
        stay, Recall finds them labelled superseded, and Forget of ``new``
        brings them back (:meth:`_repair_supersession_links`). The retirement
        bumps each clock, so replicas take the archived copy over their live one.
        """
        gid = global_id(new)
        if new.get("superseded_by") in {global_id(t) for t in targets}:
            new.pop("superseded_by", None)  # the new save is current; no cycle
            new.pop("supersession_confirmed", None)
        for old in targets:
            _stand_in(new, old, doc["store_id"])
            old.update(superseded_by=gid, supersession_confirmed=True)
            old.pop("copy_of", None)  # of what it was, if it was one
            self._retire_entry(doc, old, "superseded")

    @staticmethod
    def _replaced(new, targets):
        """IDs whose link to ``new`` survived maintenance (what the receipt claims)."""
        gid = global_id(new)
        return [t["id"] for t in targets if t.get("superseded_by") == gid]

    @staticmethod
    def _metadata_differs(old, when, always, triggers=None, summary=None):
        # Against the line the fact is listed by: re-sending the line an agent
        # was shown is no change, and a stale backfill line counts as none.
        return ((when is not None and when != written_when(old))
                or (always is not None and always != bool(old.get("always")))
                or (triggers is not None and triggers != (old.get("triggers") or {}))
                or (summary is not None and summary != (old.get("summary") or "")))

    def _edit_metadata(self, doc, old, when, always, *, protected, expected_revision, exclude,
                       triggers=None, summary=None):
        """Apply a Remember save's new when-line/always flag to ``old`` in
        place. An owner fact needs the revision Recall returned. Stamps,
        never bumps."""
        if protected and expected_revision is None:
            raise ValueError("Recall the existing fact and supply its revision before "
                             f"changing it ([{old['id']} r{old.get('revision', 1)}])")
        if expected_revision is not None and old.get("revision", 1) != expected_revision:
            raise ValueError("Memory changed since it was read; recall it before retrying")
        if when is not None and (when != old.get("when") or old.get("when_basis")):
            _set_metadata(old, "when", when, doc["store_id"])
        if always is not None and always != bool(old.get("always")):
            _set_metadata(old, "always", always, doc["store_id"])
        if triggers is not None and triggers != (old.get("triggers") or {}):
            _set_metadata(old, "triggers", triggers, doc["store_id"])
        if summary is not None and summary != (old.get("summary") or ""):
            _set_metadata(old, "summary", summary, doc["store_id"])

    def _merge_written_for(self, target, local, incoming, prefer, *, builds_on):
        """Settle two copies' metadata where one text won. A when-line, a
        summary or triggers move only to a text that builds on theirs; whether
        the memory applies always is the owner's choice about the memory, and
        the project it is about is the memory's too."""
        if builds_on:
            self._merge_metadata(target, local, incoming, prefer)
        else:
            self._merge_metadata(target, local, incoming, prefer,
                                 fields=("always", "about") if target.get("protected") else ("about",))

    def _merge_past_metadata(self, entries, copies):
        """What was written for some words that are archived (their when-line,
        say), by a worker that had not heard of it, belongs with them: with
        that record and with any later version of it that says the same."""
        alike = {}
        for e in entries.values():
            alike.setdefault(e["text"], []).append(e)
        given = {}
        for c in copies:
            if c["text"] in alike:
                given.setdefault(c["text"], []).append(c)
        for text, same in alike.items():
            if not any(_PAST_ID.search(e["id"]) or e.get("brought_from") for e in same):
                continue
            sources = [(set(_version_names(e)), e) for e in [*given.get(text, ()), *same]]
            says = []
            for e in same:
                since = _edit_at(e["brought_as"]) if e.get("brought_as") else None
                edits = [t for t in _edits(e) if since is None or _edit_at(t) >= since] or _tips(e)
                wrote = () if e.get("brought_from") else _gone_versions(e, "wrote")
                says.append((e, {*_version_names(e, edits), e.get("brought_from"),
                                 *(f"{_base_id(global_id(e))}.{v}" for v in wrote)}))
            changed = True
            while changed:  # a version brought back from one brought back: newest stamps only move on
                before = [[e.get(f + end) for f in WORDING_FIELDS for end in ("", "_at")] for e in same]
                for e, versions in says:
                    for names, source in sources:
                        if source is not e and names & versions:
                            self._merge_metadata(e, e, source, prefer=None, fields=WORDING_FIELDS)
                changed = before != [[e.get(f + end) for f in WORDING_FIELDS for end in ("", "_at")] for e in same]

    @staticmethod
    def _merge_metadata(target, local, incoming, prefer, fields=None):
        """Settle each METADATA_FIELDS field of one fact's two copies on the
        copy with the newer stamp, whichever side won the text clock.

        An explicit when-line (an owner or Remember edit) outranks a
        backfill one whatever their stamps: a replica that had not seen a
        correction yet may backfill the old text after the owner wrote the
        new line. Equal ranks and stamps (both missing: older stores and
        replicas) keep ``prefer``'s value, the side whose clock dominates;
        with no such side the larger value wins, so every replica settles
        the same way. An owner's copy takes nothing from an agent's, not
        even where it says nothing: it would pass it on as the owner's. But
        ``about`` says nothing in his name: its newest stamp counts."""
        def rank(entry, field):
            stamp = metadata_stamp(entry, field)
            explicit = field == "when" and stamp != _NO_STAMP and entry.get("when_basis") is None
            return (1 if explicit else 0, stamp)

        for field in fields or METADATA_FIELDS:
            a, b = rank(local, field), rank(incoming, field)
            owners = [e for e in (local, incoming) if e.get("protected")]
            if target.get("protected") and len(owners) == 1 and field != "about":
                source = owners[0]
            elif a != b:
                source = local if a > b else incoming
            elif prefer is not None:
                source = prefer
            else:
                source = max((local, incoming), key=lambda e: (
                    json.dumps(e.get(field) or {}, sort_keys=True) if field == "triggers"
                    else str(e.get(field) or "")))
            if source is target:
                continue
            for k in (field, field + "_at") + (("when_basis",) if field == "when" else ()):
                if source.get(k) is not None and source.get(k) is not False:
                    target[k] = source[k]
                else:
                    target.pop(k, None)

    @staticmethod
    def _similar(doc, new, exclude, project):
        """Up to MAX_SIMILAR live facts that look like the same subject as ``new``.

        Only facts ``new`` could replace (same scope, or the session's project
        under a global save) on this worker. A hint for the receipt; nothing
        is changed.
        """
        from fluid.codemode.supersession import subject_terms

        def terms(text):
            return {w for w in subject_terms(text) if not w.isdigit() and w not in _HINT_NOISE}
        mine = terms(new["text"])
        scope = new.get("scope", "global")
        local = doc["store_id"]
        hits = []
        for e in doc["entries"]:
            if (e is new or e["id"] in exclude or e.get("superseded_by")
                    or not visible_on(e, local)
                    or not (e.get("scope", "global") == scope
                            or (scope == "global" and project and e.get("scope") == project))
                    or counts_in(e) not in (counts_in(new), project)):
                continue
            theirs = terms(e["text"])
            shared = len(mine & theirs)
            ratio = shared / max(1, min(len(mine), len(theirs)))
            if shared >= SIMILAR_MIN_SHARED and ratio >= SIMILAR_MIN_RATIO:
                hits.append((-shared, -ratio, e["id"], e))
        return [{"id": e["id"], "revision": e.get("revision", 1), "text": e["text"],
                 "when": when_line(e)}
                for *_, e in sorted(hits, key=lambda h: h[:3])[:MAX_SIMILAR]]

    def annotate(self, memory_id: str, *, when: str, expected_revision: int,
                 expected_when_at: list | None = None) -> Any:
        """Write the when-line of one fact, any tier, without touching its
        text, tier, always flag, lifetime, revision or clock (the backfill
        path). Returns the entry (a MemoryEntry).

        Two compare-and-set guards: ``expected_revision`` is the text the
        line was written for (a concurrent correction refuses it), and
        ``expected_when_at`` the when-line stamp that was read (None: the
        fact had no when-line), so a when-line written meanwhile, here or
        merged from a replica, is never overwritten. The new stamp carries
        the line to replicas (see METADATA_FIELDS). Live or archived facts
        on this worker."""
        if isinstance(when, str) and ("\n" in when or "\r" in when):
            raise ValueError("when must be one line")
        when = validate_when(when)
        expected = metadata_stamp({"when_at": expected_when_at}, "when")
        with file_transaction(self.lock):
            doc = self._prepare()
            old = next((e for e in doc["entries"] + doc["archived"] if e["id"] == memory_id), None)
            if old is None or not visible_on(old, doc["store_id"]):
                raise ValueError("Unknown memory ID")
            if old.get("revision", 1) != expected_revision:
                raise ValueError("Memory changed since it was read; recall it before retrying")
            if (metadata_stamp(old, "when") != expected
                    or (expected_when_at is None and written_when(old))):
                raise ValueError("The when-line changed since it was read; recall it before retrying")
            basis = when_basis(old["text"])
            if old.get("when") != when or old.get("when_basis") != basis:
                _set_metadata(old, "when", when, doc["store_id"])
                # Marks the line as the backfill's, written for this text: an
                # explicit line outranks it and a later correction retires it.
                old["when_basis"] = basis
                self._write(doc)
            return self._entry(old)

    def place(self, memory_id, project, *, expected_revision):
        """Have a live memory that counts in every project count in
        ``project`` (its key) alone, or in every one again (``""``). Only who
        is told changes: not its words, tier, revision, clock or scope (see
        METADATA_FIELDS). False when it is not there, nothing changes, or it
        is a rule the project has its own version of; putting it back beside
        another that took its slot since is refused."""
        if project and not _PROJECT_KEY.fullmatch(project):
            raise ValueError("Invalid memory project")
        with file_transaction(self.lock):
            doc = self._prepare()
            old = next((e for e in doc["entries"] if e["id"] == memory_id), None)
            if (old is None or old.get("scope", "global") != "global" or (old.get("about") or "") == project
                    or (project and is_named(old.get("key")))):
                return False
            if old.get("revision", 1) != expected_revision:
                raise ValueError("Memory changed since it was read; recall it before retrying")
            if old.get("key") and any(e is not old and e.get("key") == old["key"]
                                      and counts_in(e) == (project or "global") for e in doc["entries"]):
                if project:
                    return False
                raise ValueError(f"another rule already holds {old['key']}; edit or delete that one instead")
            _set_metadata(old, "about", project, doc["store_id"])
            self._write(doc)
            return True

    def propose_supersession(self, old_id, new_id, *, old_revision, new_revision,
                             protected_conflict=False, merged_rule=False):
        """Apply a learner/curator proposal only against its exact fact snapshot.

        A user-kept (protected) old fact is refused unless
        ``protected_conflict`` is set and the new fact is user-kept too: the
        pair is then linked unconfirmed and both texts stay usable as they
        are until the owner confirms the replacement.

        ``merged_rule`` archives a learned behaviour rule the learner folded
        into another one (a near-duplicate: same family, scope and worker)
        instead of asking the wording for replacement evidence. Neither rule
        may be user-kept; the archived rule points at the one it was merged
        into."""
        from fluid.codemode.behavior import rule_family, same_rule
        from fluid.codemode.supersession import replacement_evidence
        from fluid.context.screening import screen_findings
        with file_transaction(self.lock):
            doc = self._prepare()
            entries = {e["id"]: e for e in doc["entries"]}
            old, new = entries.get(old_id), entries.get(new_id)
            if old is None or new is None:
                return False
            if old.get("revision", 1) != old_revision or new.get("revision", 1) != new_revision:
                raise ValueError("Memory changed since the supersession proposal was read")
            if old.get("protected") and not (protected_conflict and new.get("protected")):
                return False
            if merged_rule:
                family = rule_family(old.get("key"))
                evidence = (family is not None and family == rule_family(new.get("key"))
                            and not old.get("protected") and not new.get("protected")
                            and old_id != new_id
                            and old.get("scope", "global") == new.get("scope", "global")
                            and old.get("worker") == new.get("worker"))
            else:
                evidence = replacement_evidence(old, new, proposed=True)
            if (new.get("superseded_by")
                    or screen_findings(new["text"]) or not evidence):
                return False
            _stand_in(new, old, doc["store_id"])
            old["superseded_by"] = global_id(new)
            old["supersession_confirmed"] = False
            old.pop("copy_of", None)
            if merged_rule and same_rule(old["text"], new["text"]):
                old["copy_of"] = global_id(new)  # the same lesson twice: forget() takes both
            if old.get("protected"):
                self._bump_metadata(doc, old)
            else:
                self._retire_entry(doc, old, "superseded")
            self._maintain(doc)
            self._write(doc)
            return True

    def reconcile_supersessions(self):
        """Deterministic curation over existing facts; no inference call."""
        with file_transaction(self.lock):
            doc = self._prepare()
            changed = self._apply_supersessions(doc)
            if changed:
                self._maintain(doc)
                self._write(doc)
            return changed

    @staticmethod
    def _tombstone(e, at, spared=None):
        """The deletion record of ``e``: no text, only its fingerprints. With
        ``spared`` (the fences of what still stands) ``e`` is one version
        forgotten for itself: its own words are fenced and no others, since
        what they replaced may be a version that was kept."""
        fences = [_fence_fingerprint(e["text"], e.get("key"))]
        if spared is None:
            fences = [
                # A rule's fences outlive its undo history.
                *(f for f in e.get("fences") or [] if isinstance(f, str)),
                *(_fence_fingerprint(h["text"], h.get("key") or e.get("key")) for h in e.get("history", [])),
                *(_fence_fingerprint(t, e.get("key")) for t in e.get("alternatives") or [] if isinstance(t, str)),
                *fences]
        if str(e.get("key") or "").startswith("memory.coexist."):
            fences = []
        tombstone = {"id": e["id"], "origin": e["origin"], "revision": e.get("revision", 1) + 1,
                     # One that did not stand held no slot to close.
                     "key": None if e.get("retired_reason") == NOT_STANDING else e.get("key"),
                     "scope": e.get("scope", "global"), "deleted_at": at,
                     "fingerprints": [f for f in dict.fromkeys(fences) if f not in (spared or ())],
                     "source_session": e.get("source_session")}
        if lasting(e):
            tombstone["lasting"] = True  # so does every copy of it elsewhere
        if e.get("family"):
            tombstone["family"] = e["family"]
        if e.get("superseded_by"):
            # ID-only bridge: no forgotten text is retained here.
            tombstone["superseded_by"] = e["superseded_by"]
        return tombstone

    def forget(self, memory_id, *, explicit=False, expected_revision=None, purge=True):
        with file_transaction(self.lock):
            doc = self._prepare()
            old = next((e for e in doc["entries"] + doc["archived"] if e["id"] == memory_id), None)
            if old is None:
                return False
            if old.get("protected") and not explicit:
                return False
            if expected_revision is not None and old.get("revision", 1) != expected_revision:
                raise ValueError("Memory changed since it was read; recall it before forgetting")
            # Forgetting the version that stands forgets the memory: the ones
            # that did not stand go with it. Only those this worker holds: one
            # it never saw was not what the owner forgot, and stays archived.
            records = doc["entries"] + doc["archived"]
            named = _families(records + doc["tombstones"])
            versions = [e for e in records if named(global_id(e)) == named(global_id(old))]
            stands = next((e for e in versions if not e.get("retired_at")), None)
            standing = stands is old or (stands is None and old.get("retired_reason") != NOT_STANDING)
            # Forgetting one that did not takes its words, each time they were
            # written and did not stand.
            gone = [old] + [e for e in versions if e is not old and (explicit or not e.get("protected")) and (
                standing or (e.get("retired_reason") == NOT_STANDING and e["text"] == old["text"]))]
            if explicit:
                # Two workers can learn one lesson in the same words, and the
                # learner archives one copy into the other (``copy_of``). Left
                # behind, it would come back in its place, as a lesson in other
                # words, or for another place or other models, should. So would
                # one merged in other words, if this one was given its words.
                from fluid.codemode.behavior import rule_family, same_rule

                def copy(e):
                    return e.get("copy_of") == e["superseded_by"] or (
                        rule_family(e.get("key")) is not None and rule_family(e["key"]) == rule_family(old.get("key"))
                        and e.get("scope", "global") == old.get("scope", "global") and counts_in(e) == counts_in(old)
                        and same_rule(e["text"], old["text"]))
                taken = {global_id(old)}
                while more := [e for e in records if e not in gone and e.get("retired_reason") == "superseded"
                               and e.get("superseded_by") in taken and copy(e)]:
                    gone += more
                    taken |= {global_id(e) for e in more}
            # The wording that still stands is not what was forgotten.
            spared = {_fence_fingerprint(stands["text"], stands.get("key"))} if stands else set()
            kept = {e["id"] for e in records if e not in gone}
            now = time.time()
            for e in gone:
                # The tombstone row is the deletion record: kept and replicated
                # for TOMBSTONE_RETENTION (a ``lasting`` memory's for good),
                # with no count cap.
                record = self._tombstone(e, now, None if standing else spared)
                if e.get("retired_reason") == NOT_STANDING and not _PAST_ID.search(e["id"]):
                    # A value that lost its slot keeps its own ID. What was
                    # forgotten is the edits that wrote it: a later one, made
                    # on a worker this one has not heard from, is not. Its
                    # memory stays known as one of the family.
                    record.update(id=_version_id(e), family=[global_id(e), *(e.get("family") or [])][:MAX_FAMILY])
                if standing:
                    # The memory itself: another worker may have archived the
                    # edits it came from.
                    record["versions"] = sorted({*_gone_versions(e), *(_version_id(e, t)[-10:] for t in _edits(e))})[
                        :MAX_VERSIONS]
                else:
                    # Each time these words were written, replaced since or
                    # not: another worker may still hold that edit, or have
                    # archived it. Never one that is kept.
                    base = _base_id(e["id"])
                    wrote = {f"{base}.{t}" for t in _gone_versions(e, "wrote")} | {
                        _version_id(v, t) for v in versions if v["id"] == base for t in _edits(v)
                        if _wrote(v, t, e["text"]) and (v in gone or t not in _tips(v))}
                    record["versions"] = sorted(t[-10:] for t in wrote - kept)[:MAX_VERSIONS]
                    # What these words were corrected from is not forgotten,
                    # but an early copy must not stand for want of this record.
                    record["before"] = (_gone_versions(e) if e["id"] != base else
                                        sorted({_version_id(e, t)[-10:] for t in _edits(e)}))[:MAX_VERSIONS]
                doc["tombstones"] = [t for t in doc["tombstones"] if t.get("id") != record["id"]] + [record]
            dropped = {e["id"] for e in gone}
            for bucket in ("entries", "archived"):
                doc[bucket] = [e for e in doc[bucket] if e["id"] not in dropped]
            if explicit and purge:
                # Journal evidence older than this is purged and never shown
                # to the learner again. Only a user Forget earns that; a
                # learner delete setting it would let the next maintenance
                # sweep wipe the journal anyway. Deleting a behaviour rule
                # passes purge=False: the barrier stops it being learned
                # again, and unread evidence of other lessons stays.
                doc["forgotten_before"] = time.time()
            self._maintain(doc)
            self._write(doc)
            return True

    def retire(self, memory_id, *, reason, expected_revision=None, automatic=False):
        """Move one unprotected fact into the archive, where Recall still finds it.

        Automatic curation (the learner, consolidation, health repairs) uses
        this instead of :meth:`forget`: no deletion barrier, nothing purged,
        and a later save of the same fact can bring it back. The clock bump
        makes the retirement win over a replica's older live copy, and
        ``retired_at`` keeps a merge from moving it back into the live list.
        A fact the user asked to keep is never retired.
        """
        with file_transaction(self.lock):
            doc = self._prepare()
            old = next((e for e in doc["entries"] + doc["archived"] if e["id"] == memory_id), None)
            if old is None or old.get("protected") or old.get("retired_at"):
                return False
            if expected_revision is not None and old.get("revision", 1) != expected_revision:
                raise ValueError("Memory changed since it was read; recall it before retiring it")
            self._retire_entry(doc, old, reason)
            self._maintain(doc)
            self._write(doc)
            return True

    def _retire_entry(self, doc, old, reason):
        clock = dict(old.get("clock") or {old.get("origin", doc["store_id"]): old.get("revision", 1)})
        clock[doc["store_id"]] = clock.get(doc["store_id"], 0) + 1
        if len(clock) > 64:
            raise ValueError("Memory has too many concurrent writers; nothing was retired")
        if reason == NOT_STANDING:
            # An older worker that brings it back keeps this and names no
            # edit, which tells it from a copy that never heard it lost.
            old["lost_as"] = _edits(old)[-1]
        _set_tips(old, _edits(old), _tips(old))
        old.update(clock=clock, revision=old.get("revision", 1) + 1,
                   retired_at=time.time(), retired_reason=str(reason)[:40])
        doc["entries"] = [e for e in doc["entries"] if e is not old]
        if not any(e is old for e in doc["archived"]):
            doc["archived"].append(old)
        self._repair_supersession_links(doc)

    def note_recalled(self, ids):
        """Count a Recall of live facts: one row update each, no lock file.

        A fact that is still being looked up is not stale: its expiry is
        extended from ``last_recalled_at`` when the store is read (see
        :meth:`_load`). Local bookkeeping, so nothing is published.
        """
        if not ids:
            return
        from fluid.codemode.fact_db import MigrationError
        try:
            self._db.note_recalled(ids, time.time())
        except MigrationError:
            # Read-only while the import is failing: the Recall still answers.
            _log.debug("Recall not counted: %s", self._db.failure)
        except sqlite3.Error:
            # Busy past USAGE_TIMEOUT_MS: a count is not worth failing a Recall.
            _log.debug("Recall not counted", exc_info=True)

    def store_id(self, *, create=False):
        """This worker's own id for the store ("" before the first save, unless
        ``create``)."""
        found = self._db.meta_field("store_id")
        if not found and create:
            with file_transaction(self.lock):
                doc = self._prepare()
                self._write(doc)
            found = doc["store_id"]
        return str(found or "")

    def grants(self):
        """The owner's standing permissions by id (fluid.codemode.standing),
        ended ones included. They are not facts: nothing that dedupes, trims,
        supersedes or edits facts reaches them."""
        return dict(self._db.meta_field("grants") or {})

    def merge_grants(self, records):
        """Join permission records into the store; the ids that changed."""
        from fluid.codemode import standing

        with file_transaction(self.lock):
            doc = self._prepare()
            held = doc.get("grants") or {}
            joined = standing.aged(standing.join(held, records))
            changed = [key for key in joined if joined[key] != held.get(key)]
            if changed:
                doc["grants"] = joined
                self._write(doc)
        return changed

    def export(self, *, legacy=False):
        """The replica other workers merge, in the shape older builds read.

        Everything is exported (live, archive, tombstones), unless ``legacy``:
        an older build still reads it, and it refuses a merge above 2 MiB and
        keeps only its newest MAX_LEGACY_TOMBSTONES tombstones. Then the
        newest tombstones are listed and archived facts fill
        EXPORT_BUDGET_BYTES, owner-kept ones first, then the most recently
        changed or retired; one left out is only "not exported here", never
        a deletion.

        ``forgotten`` is the Bloom barrier older builds expect. Only a legacy
        export builds one, over the tombstones left off the list (see
        ``legacy_barrier``); a store whose readers all hold every tombstone
        as a row sends only the frozen barrier it imported, if any.
        """
        doc = self._prepare(read_only=True, derive=False)  # the stored state, lock-free
        tombstones, archived = doc["tombstones"], doc["archived"]
        forgotten = doc.get("forgotten", "")
        if legacy:
            forgotten = legacy_barrier(forgotten, tombstones)
            tombstones = newest_tombstones(tombstones)[:MAX_LEGACY_TOMBSTONES]
            ranked = sorted(archived, key=lambda e: (not e.get("protected"), -max(
                _stamp(e.get("updated_at")), _stamp(e.get("retired_at")))))
            room = EXPORT_BUDGET_BYTES - len(json.dumps(
                {"entries": doc["entries"], "tombstones": tombstones}).encode()) - 2 * BLOOM_BYTES
            archived = []
            for e in ranked:
                room -= len(json.dumps(e).encode()) + 2
                if room < 0:
                    break
                archived.append(e)
        return {"schema": SCHEMA, "owner": self.owner, "store_id": doc["store_id"],
                "entries": doc["entries"] + archived, "tombstones": tombstones,
                "forgotten": forgotten, **({"grants": doc["grants"]} if doc.get("grants") else {})}

    def merge(self, snapshot):
        if snapshot.get("schema") != SCHEMA or snapshot.get("owner") != self.owner:
            raise ValueError("Invalid memory replica owner or schema")
        if len(json.dumps(snapshot).encode()) > MAX_REPLICA_BYTES:
            raise ValueError("Memory replica exceeds its byte budget")
        with file_transaction(self.lock):
            doc = self._prepare()
            held = {e["id"] for e in doc["entries"] + doc["archived"]}
            # A namespace is stable across republishing. Imported records keep
            # their origin rather than acquiring every intermediate worker ID.
            def ident(e):
                origin = e.get("origin") or snapshot["store_id"]
                raw_id = e.get("id")
                if not isinstance(origin, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", origin):
                    raise ValueError("Invalid memory origin")
                if not isinstance(raw_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", raw_id):
                    raise ValueError("Invalid memory ID")
                local = raw_id.split(":")[-1]
                return local if origin == doc["store_id"] else f"{origin}:{local}"
            # An older peer's barrier fences this merge only; it is not kept.
            barrier_contains(snapshot.get("forgotten", ""), "validate")
            a = bytes.fromhex(doc.get("forgotten", "")) or bytes(BLOOM_BYTES)
            b = bytes.fromhex(snapshot.get("forgotten", "")) or bytes(BLOOM_BYTES)
            barrier = bytes(x | y for x, y in zip(a, b)).hex() if any(b) else doc.get("forgotten", "")
            tombstones = {t["id"]: t for t in doc["tombstones"]}
            for raw in snapshot.get("tombstones", []):
                t = dict(raw, id=ident(raw))
                if t.get("superseded_by") is not None and not (
                        isinstance(t["superseded_by"], str)
                        and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}:[A-Za-z0-9_.-]{1,160}", t["superseded_by"])):
                    raise ValueError("Invalid forgotten memory supersession link")
                old = tombstones.get(t["id"])
                if not old or t.get("revision", 0) > old.get("revision", 0):
                    # Never retain supplied plaintext in deletion metadata.
                    tombstones[t["id"]] = {k: t.get(k) for k in ("id", "origin", "revision", "key", "scope", "deleted_at", "fingerprints", "source_session", "superseded_by")}
                # An older worker passes a deletion on without its versions:
                # what any copy says of them holds.
                copies = [c for c in (old, t) if c]
                if any(c.get("lasting") is True for c in copies):
                    tombstones[t["id"]]["lasting"] = True
                family = {v for c in copies if _family_list(c.get("family")) for v in c["family"]}
                if family:
                    tombstones[t["id"]]["family"] = sorted(family)[:MAX_FAMILY]
                for field in ("versions", "before"):
                    named = {v for c in copies for v in _gone_versions(c, field)}
                    if named:
                        tombstones[t["id"]][field] = sorted(named)[:MAX_VERSIONS]
            entries = {e["id"]: e for e in doc["entries"] + doc["archived"]}
            # A past version the owner forgot is that very edit: it does not
            # compete either where it still stands under the memory's own ID.
            past_gone = {t for t in tombstones if _PAST_ID.search(t)} | {
                f"{_base_id(i)}.{v}" for i, t in tombstones.items() for v in _gone_versions(t)}
            old_news = past_gone | _outdated(tombstones.values(), [
                *entries.values(), *(dict(e, id=ident(e)) for e in snapshot.get("entries", []))])
            made = set()  # past versions found here, which no worker had archived
            copies = [dict(e) for e in entries.values() if not _PAST_ID.search(e["id"])]
            for raw in snapshot.get("entries", []):
                entry = dict(raw, id=ident(raw))
                entry["text"] = validate_text(entry.get("text"))
                if not isinstance(entry.get("scope", "global"), str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,200}", entry.get("scope", "global")):
                    raise ValueError("Invalid memory scope")
                if entry.get("key") is not None and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,96}", str(entry["key"])):
                    raise ValueError("Invalid memory key")
                if entry.get("provenance") not in ("user", "session", "manual", "tool"):
                    raise ValueError("Invalid memory provenance")
                if entry.get("superseded_by") is not None and not (
                        isinstance(entry["superseded_by"], str)
                        and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}:[A-Za-z0-9_.-]{1,160}", entry["superseded_by"])):
                    raise ValueError("Invalid memory supersession link")
                # Unreadable lineage is dropped, not a refusal: the history and
                # the clock still say most of it.
                if "family" in entry and not _family_list(entry["family"]):
                    entry.pop("family")
                edits = entry.get("edits")
                if edits is not None and not (isinstance(edits, list) and len(edits) <= MAX_EDITS and all(
                        isinstance(v, str) and _EDIT.fullmatch(v) for v in edits)):
                    entry.pop("edits")
                twins = entry.get("twins")
                if twins is not None and not (isinstance(twins, list) and len(twins) <= MAX_FAMILY and all(
                        isinstance(v, str) and _EDIT.fullmatch(v) for v in twins)):
                    entry.pop("twins")
                if entry.get("brought_from") is not None and not (
                        isinstance(entry["brought_from"], str) and _GLOBAL_ID.fullmatch(entry["brought_from"])):
                    entry.pop("brought_from")
                for field in ("lost_as", "brought_back", "brought_as"):
                    if entry.get(field) is not None and not (
                            isinstance(entry[field], str) and _EDIT.fullmatch(entry[field])):
                        entry.pop(field)
                if not _valid_note(entry.get("learned")):
                    entry.pop("learned", None)
                others = entry.get("alternatives")
                if others is not None and not (isinstance(others, list) and len(others) <= MAX_FAMILY and all(
                        isinstance(v, str) for v in others)):
                    entry.pop("alternatives")
                if entry.pop("conflict_settled", None):
                    entry.pop("conflicted", None)
                if not entry.get("conflicted"):
                    entry.pop("alternatives", None)
                if type(entry.get("supersession_confirmed", False)) is not bool:
                    raise ValueError("Invalid memory supersession confirmation")
                if entry.get("worker") is not None and not (
                        isinstance(entry["worker"], str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", entry["worker"])):
                    raise ValueError("Invalid memory worker")
                if entry.get("when") is not None:
                    try:
                        entry["when"] = validate_when(entry["when"])
                    except ValueError:
                        # An unusable when-line is not worth refusing the
                        # replica for: the fact is listed by its text instead.
                        entry.pop("when", None)
                fences = entry.get("fences")
                if fences is not None and not (
                        isinstance(fences, list) and len(fences) <= MAX_RULE_FENCES
                        and all(isinstance(f, str) and _FENCE.fullmatch(f) for f in fences)):
                    # Unreadable fences: the rule's history still fences it.
                    entry.pop("fences")
                contested = entry.get("contested")
                if contested is not None and not (
                        isinstance(contested, list) and len(contested) <= MAX_RULE_FENCES
                        and all(isinstance(f, str) and _FENCE.fullmatch(f) for f in contested)):
                    entry.pop("contested")
                if entry.get("triggers") is not None:
                    try:
                        entry["triggers"] = validate_triggers(entry["triggers"])
                    except ValueError:
                        # Unreadable triggers: the derived ones still apply.
                        entry["triggers"] = {}
                    if not entry["triggers"]:
                        entry.pop("triggers")
                if entry.get("summary") is not None:
                    try:
                        entry["summary"] = validate_summary(entry["summary"])
                    except ValueError:
                        # A summary that fails the screen is dropped, never
                        # stored or passed on; the derived line applies. Its
                        # stamp goes too, so it cannot win the merge and
                        # clear a valid local summary. (A deliberate clear
                        # arrives as "" and still replicates.)
                        entry["summary"] = ""
                        entry.pop("summary_at", None)
                    if not entry["summary"]:
                        entry.pop("summary")
                if type(entry.get("always", False)) is not bool:
                    raise ValueError("Invalid memory always flag")
                if not entry.get("always"):
                    entry.pop("always", None)
                basis = entry.get("when_basis")
                if basis is not None and not (isinstance(basis, str)
                                              and re.fullmatch(r"[0-9a-f]{16}", basis)):
                    # An unreadable backfill mark: drop the line, not the
                    # replica, so it can never pass as an explicit one.
                    for k in ("when", "when_at", "when_basis"):
                        entry.pop(k, None)
                if entry.get("about") is not None and not (
                        isinstance(entry["about"], str) and _PROJECT_KEY.fullmatch(entry["about"])):
                    entry.pop("about")
                    entry.pop("about_at", None)
                for field in METADATA_FIELDS:
                    # An unusable stamp is the oldest one, not a refusal.
                    if field + "_at" in entry and metadata_stamp(entry, field) == _NO_STAMP:
                        entry.pop(field + "_at")
                made.discard(entry["id"])
                if not _PAST_ID.search(entry["id"]):
                    copies.append(dict(entry))
                old = entries.get(entry["id"])
                incoming_clock = entry.get("clock") or {entry["origin"]: entry.get("revision", 1)}
                if not isinstance(incoming_clock, dict) or len(incoming_clock) > 64 or any(type(v) is not int or v < 0 for v in incoming_clock.values()):
                    raise ValueError("Invalid or oversized memory revision clock")
                entry["clock"] = incoming_clock
                if not old:
                    entries[entry["id"]] = entry
                    continue
                local_clock = old.get("clock") or {old["origin"]: old.get("revision", 1)}
                actors = set(local_clock) | set(incoming_clock)
                newer = all(incoming_clock.get(k, 0) >= local_clock.get(k, 0) for k in actors)
                older = all(local_clock.get(k, 0) >= incoming_clock.get(k, 0) for k in actors)
                apart = (newer and _disputes(entry, old)) or (older and _disputes(old, entry))

                if not _PAST_ID.search(entry["id"]):
                    left = [_without(e, old_news) for e in (old, entry)]
                    if (left[0] is None) != (left[1] is None):
                        # One says only what was corrected or forgotten since,
                        # whatever its clock says: the other stands, and is
                        # as new as both.
                        current, other = (left[0], entry) if left[0] else (left[1], old)
                        self._merge_written_for(current, old, entry, prefer=current, builds_on=_builds_on(current, other)
                                                and _without(other, past_gone) is not None)
                        _join_clocks(current, old, entry)
                        entries[entry["id"]] = current
                        continue

                def met(winner, old=old, entry=entry):
                    """The versions of an older worker's open conflict were
                    compared: say so once, unless another is still out."""
                    if not (_open_conflict(old) or _open_conflict(entry)):
                        return
                    out = _still_out(old, entry)
                    if out:
                        winner.update(conflicted=True, alternatives=sorted(out | {winner["text"]})[:MAX_FAMILY])
                        return
                    winner.pop("conflicted", None)
                    winner.pop("alternatives", None)
                    self._bump_metadata(doc, winner)

                def archive(winner, loser):
                    """Keep what ``winner`` was not made from."""
                    for edit in _tips(loser) if winner["text"] != loser["text"] else ():
                        if not _has_edit(winner, loser, edit):
                            past = _not_standing(loser, edit)
                            if past["id"] not in entries:
                                entries[past["id"]] = past
                                made.add(past["id"])

                if newer and not older and not apart:
                    entries[entry["id"]] = entry
                    _carry_contested(entry, old)
                    # The newer value keeps a metadata edit only the local
                    # copy has (a backfill when-line, say).
                    self._merge_written_for(entry, old, entry, prefer=entry, builds_on=_builds_on(entry, old))
                elif (not newer and not older) or apart or (newer and older and entry["text"] != old["text"]):
                    # Independent deterministic reconciliation is the same
                    # claim, not a concurrent edit to the fact's value.
                    claim = ("text", "scope", "key", "worker", "provenance", "protected", "durable", "superseded_by", "retired_reason")
                    same_claim = (all(old.get(k) == entry.get(k) for k in claim)
                                  and bool(old.get("retired_at")) == bool(entry.get("retired_at")))
                    if same_claim:
                        self._merge_metadata(old, old, entry, prefer=None)
                        _union_rule_fences(old, entry)
                        _join_clocks(old, old, entry)
                        # What decides between versions must be equal everywhere.
                        _join_edits(old, entry)
                        old["updated_at"] = max(float(e.get("updated_at") or 0) for e in (old, entry))
                        met(old)
                        old["supersession_confirmed"] = bool(old.get("supersession_confirmed") or entry.get("supersession_confirmed"))
                        continue
                    # A repair withdrawing unsupported metadata cannot defeat
                    # a concurrent explicit owner confirmation of the same fact.
                    # A genuinely different text/scope/owner is settled below.
                    value_claim = claim[:-2]
                    confirmed_copies = [e for e in (old, entry)
                                        if e.get("supersession_confirmed") and e.get("superseded_by")]
                    if (old.get("protected") and len(confirmed_copies) == 1
                            and all(old.get(k) == entry.get(k) for k in value_claim)):
                        winner = dict(confirmed_copies[0])
                        _union_rule_fences(winner, old)
                        _union_rule_fences(winner, entry)
                        self._merge_metadata(winner, old, entry, prefer=winner)
                        _join_clocks(winner, old, entry)
                        met(winner)
                        entries[entry["id"]] = winner
                        continue
                    # The owner's Keep or edit on one worker wins over an
                    # automatic archive of the same fact on another (a learned
                    # rule merged into a near-duplicate, say): every worker
                    # picks the kept copy, so the two converge.
                    kept_copies = [e for e in (old, entry)
                                   if e.get("protected") and not e.get("retired_at")]
                    archived_copies = [e for e in (old, entry)
                                       if not e.get("protected") and e.get("retired_at")
                                       and e.get("retired_reason") == "superseded"]
                    if len(kept_copies) == 1 and len(archived_copies) == 1:
                        winner = dict(kept_copies[0])
                        _union_rule_fences(winner, old)
                        _union_rule_fences(winner, entry)
                        self._merge_written_for(winner, old, entry, prefer=winner,
                                                builds_on=_builds_on(winner, archived_copies[0]))
                        _join_clocks(winner, old, entry)
                        met(winner)
                        for k in ("superseded_by", "supersession_confirmed"):
                            winner.pop(k, None)
                        archive(winner, archived_copies[0])
                        entries[entry["id"]] = winner
                        continue
                    # Two edits of one fact that did not know of each other.
                    # Of two archived copies every worker takes the same: one that
                    # lost to a newer version, which nothing brings back, then by
                    # what replaced it.
                    first, second = sorted((old, entry), reverse=True, key=lambda e: (
                        standing_order(e), e.get("retired_reason") == NOT_STANDING, str(e.get("superseded_by") or "")))
                    if (second.get("retired_reason") == NOT_STANDING and not first.get("retired_at")
                            and {_edit_key(t) for t in _tips(first)} <= {_edit_key(t) for t in _tips(second)}
                            - {_edit_key(first.get("lost_as") or "")}):
                        # One edit, which lost elsewhere since: only bringing it
                        # back, an edit of its own, makes it stand again.
                        first, second = second, first
                    elif all(_has_edit(second, first, t) for t in _tips(first)) and not _edited_from(first, second):
                        # Made from the other, every time that was written,
                        # which changed in something else since: no clock
                        # decides that.
                        first, second = second, first
                    winner = dict(first)
                    _union_rule_fences(winner, second)
                    if first["text"] == second["text"]:
                        _join_edits(winner, second)
                    kin = _builds_on(first, second)
                    self._merge_written_for(winner, old, entry, prefer=winner, builds_on=kin)
                    archive(first, second)
                    _join_clocks(winner, old, entry)
                    met(winner)
                    entries[entry["id"]] = winner
                else:
                    # The local copy's clock dominates or equals the replica's
                    # (a metadata-only edit leaves the clock as it is), so the
                    # value stays; a newer when-line/always stamp still lands.
                    self._merge_written_for(old, old, entry, prefer=None if newer else old,
                                            builds_on=_builds_on(old, entry))
                    _carry_contested(old, entry)
                    if newer:  # joined apart: the same copy but for what a join derives
                        _join_clocks(old, old, entry)
                        old["updated_at"] = max(float(e.get("updated_at") or 0) for e in (old, entry))
                        if entry.get("brought_back"):
                            old["brought_back"] = entry["brought_back"]
                        for field in ("versions", "wrote"):
                            known = {*_gone_versions(old, field), *_gone_versions(entry, field)}
                            if known:
                                old[field] = sorted(known)[:MAX_VERSIONS]
                        if old["text"] == entry["text"] and any(
                                old.get(k) != entry.get(k) for k in ("edits", "twins")):
                            _join_edits(old, entry)
            # An early copy says nothing new: what it says was corrected into a
            # version that is archived, or was forgotten, or is archived itself.
            # It does not stand, nor is it archived for the first time.
            entries = {i: e for i, e in entries.items() if i not in made or i not in old_news}
            old_news = past_gone | _outdated(tombstones.values(), entries.values())
            entries = {i: left for i, e in entries.items()
                       if (left := e if _PAST_ID.search(i) else _without(e, old_news))}
            for key in (*tombstones, *past_gone):
                # Delete wins over every replay. Restoring creates a new ID;
                # a stale worker cannot resurrect the forgotten record.
                entries.pop(key, None)
            self._merge_past_metadata(entries, [c for c in copies if _without(c, past_gone)])
            kept = []
            now = time.time()
            fenced = _live_fences(doc.get("fenced"), now)
            for e in entries.values():
                if e["id"] not in held:
                    gid = global_id(e)
                    if gid in fenced or (barrier and barrier_contains(barrier, "id:" + gid)):
                        # An arriving copy an older peer's barrier (or the
                        # frozen imported one) may name: kept out of this
                        # store, and remembered here so a later copy from
                        # another peer stays out too. A Bloom match can be a
                        # false positive, so it never deletes a fact held
                        # here and never becomes a tombstone that would
                        # delete the fact on every worker.
                        fenced.setdefault(gid, now)
                        continue
                kept.append(e)
            if fenced:
                newest = sorted(fenced.items(), key=lambda kv: -kv[1])[:MAX_FENCES]
                doc["fenced"] = dict(sorted(newest))
            else:
                doc.pop("fenced", None)
            doc["tombstones"] = list(tombstones.values())
            # A retired fact stays archived on every replica; other archived
            # facts compete for live room again and _maintain re-bounds them.
            doc["entries"] = [e for e in kept if not e.get("retired_at")]
            doc["archived"] = [e for e in kept if e.get("retired_at")]
            self._repair_supersession_links(doc)
            # A copy that capacity trimming would archive still contends:
            # which value holds a slot is a conflict, not a question of room.
            # _maintain settles it.
            self._maintain(doc, arrived={e["id"] for e in kept} - held)
            # Last: expiry and a restored predecessor change which rules are live.
            self._bound_learned_rules(doc)
            if snapshot.get("grants"):
                from fluid.codemode import standing
                doc["grants"] = standing.aged(standing.join(doc.get("grants") or {}, snapshot["grants"]))
            self._write(doc)

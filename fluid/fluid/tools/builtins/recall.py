"""Recall — scored retrieval over the continual store (memories + skills).

The # Memory snapshot in the prompt is bounded (and project-scoped): entries
past the cap age into an archive, and other projects' facts are not rendered
at all. Recall is the explicit retrieval path over everything the learner
has ever kept — live memories in every scope, archived memories, and the
saved-skill index — so a bounded prompt never means lost knowledge. Each
live-memory hit bumps that entry's recall counter, which is what protects
useful entries from eviction (least-frequently-recalled goes first): using
memory is also what keeps it alive.

Wired through ``ctx.extra["recall_store"]`` (the SkillStore, injected by the
engine loader when the continual store exists); absent that injection the
engine drops the tool from the schema surface entirely.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from fluid.codemode.standing import LEGEND, MARK, defuse, spoken
from fluid.tools.registry import ToolCtx, ToolOutcome, ToolSpec

_DEFAULT_LIMIT = 3
_MAX_LIMIT = 10
_MAX_IDS = 10


def describe(tools: frozenset[str] | None = None) -> str:
    """Recall's description, specialized to the session's surface."""
    has = (lambda name: tools is None or name in tools)
    session_route = (
        " For past conversations use SessionSearch; Recall returns facts and "
        "skills, not transcripts."
        if has("SessionSearch")
        else ""
    )
    return (
        "Search saved facts (archived too) and the saved-skill index; top "
        "matches per category with sources. Use ids=[...] for a # Memory "
        "line's full text before relying on it; query for preferences, "
        "conventions, ports or corrections." + session_route
    )


SPEC = ToolSpec(
    name="Recall",
    description=describe(),
    input_schema={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Keywords (case-insensitive).",
            },
            "limit": {
                "type": "integer",
                "description": "Maximum matches per category (default 3, max 10).",
            },
            "ids": {
                "type": "array", "items": {"type": "string"},
                "description": "Up to 10 memory IDs to return in full (trimmed; blanks and duplicates ignored).",
            },
        },
    },
    risk="safe",
    # Loader-wired store handle; absent (no continual store) the engine drops
    # the tool from the request schemas.
    requires_extra=("recall_store",),
)


async def handler(input: dict[str, Any], ctx: ToolCtx) -> ToolOutcome:
    query = str(input.get("query") or "").strip()
    ids = input.get("ids")
    if ids is not None and (not isinstance(ids, list) or not all(isinstance(i, str) for i in ids)):
        return ToolOutcome(text="ids must be a list of memory ids", is_error=True)
    ids = list(dict.fromkeys(i.strip() for i in ids or () if i.strip()))
    if len(ids) > _MAX_IDS:
        return ToolOutcome(text=f"ids takes at most {_MAX_IDS} memory ids", is_error=True)
    if not query and not ids:
        return ToolOutcome(text="query or ids is required", is_error=True)
    try:
        limit = min(_MAX_LIMIT, max(1, int(input.get("limit") or _DEFAULT_LIMIT)))
    except (TypeError, ValueError):
        limit = _DEFAULT_LIMIT
    store = ctx.extra.get("recall_store")
    if store is None:
        return ToolOutcome(
            text="unavailable: no continual store wired in this session",
            is_error=True,
        )

    # One scope rule for ids and keywords: global facts plus this session's
    # project (the loader always sets memory_project; None is unscoped).
    project = ctx.extra.get("memory_project")
    if ids:
        fetched = await asyncio.to_thread(_fetch, ids, store, project)
        if not query:
            return fetched
        found = await asyncio.to_thread(_lookup, query, limit, store, project)
        return ToolOutcome(text=fetched.text + "\n\n" + found.text,
                           is_error=fetched.is_error and found.is_error)
    return await asyncio.to_thread(_lookup, query, limit, store, project)


def _fetch(ids: list[str], store: Any, project: str | None = None) -> ToolOutcome:
    """Exact fetch by id: full text and every label, one block per memory.
    Another project's fact is reported like a missing id, so its text and
    existence stay out of this session."""
    from fluid.context.screening import screen_findings
    try:
        hits = store.memories_by_id(ids, project=project)
    except Exception as exc:  # noqa: BLE001
        return ToolOutcome(text=f"recall failed: {exc}", is_error=True)
    successor = _local_ids(store) if any(e.superseded_by for e, _ in hits) else {}
    lines: list[str] = []
    seen: set[str] = set()
    for entry, archived in hits:
        seen.update({entry.id, f"{entry.origin}:{entry.id.split(':')[-1]}"})
        findings = screen_findings(entry.text) + screen_findings(entry.when or "")
        if findings:
            lines.append(f"- [{entry.id}] [withheld — suspected injection pattern(s): "
                         f"{', '.join(dict.fromkeys(findings))}]")
            continue
        tags = _tags(entry, archived, successor)
        if entry.when and not _is_answer(entry):
            tags.insert(1, f"when: {defuse(entry.when)}")
        if entry.always and not _is_answer(entry):
            tags.append("always applies")
        lines.append(f"- [{_memory_label(entry)}] {defuse(entry.text)}  ({', '.join(tags)}){_said(entry, archived)}")
        if entry.conflicted and not _is_answer(entry):
            lines.append(f"  Unresolved conflict; ask the user for the current fact, then correct "
                         f"[{entry.id}] revision {entry.revision} with Remember.")
    missing = [i for i in ids if i not in seen]
    if missing:
        where = " in this project" if project is not None else ""
        lines.append("No memory with id " + ", ".join(f"[{i}]" for i in missing) + where
                     + " (it may have been forgotten); search by keyword instead.")
    return ToolOutcome(text=_legend("\n".join(lines)), is_error=not hits)


def _legend(text: str) -> str:
    return f"{text}\n{LEGEND}" if MARK in text else text


def _said(entry: Any, archived: bool) -> str:
    """The owner's standing word beside a current fact (standing.spoken)."""
    if archived or entry.conflicted or _is_answer(entry):
        return ""
    return spoken(entry)


def _is_answer(entry: Any) -> bool:
    """A "both stand" answer to the retired model conflict review (memory v3
    phase 3a): kept and findable, but history, never an owner rule."""
    return str(entry.key or "").startswith("memory.coexist.")


def _memory_label(entry: Any) -> str:
    # The status goes BEFORE the historical answer, so clipping keeps it.
    return f"{entry.id}; historical conflict-review answer, not an owner rule" if _is_answer(entry) else entry.id


def _tags(entry: Any, archived: bool, successor: dict[str, str]) -> list[str]:
    tags = [f"revision: {entry.revision}", f"source: {entry.provenance}"]
    if entry.key:
        tags.append(f"key: {entry.key}")
    if entry.protected:
        tags.append("explicit save")
    elif entry.durable:
        tags.append("agent-saved")
    if entry.updated_at:
        # A date lets the caller notice a fact a newer one superseded.
        tags.append("updated: " + time.strftime("%Y-%m-%d", time.gmtime(entry.updated_at)))
    if entry.provenance == "tool":
        tags.append("harvested from tool output, unconfirmed — confirm with Remember if still true")
    if entry.superseded_by:
        shown = successor.get(entry.superseded_by, entry.superseded_by)
        if entry.protected and not entry.supersession_confirmed:
            if entry.superseded_by in successor:
                tags.append(f"unconfirmed replacement proposal [{shown}]; both facts remain usable "
                            "as context and model-routing authority")
            else:
                tags.append("proposed successor unavailable; the original rule remains usable")
        else:
            tags.append(f"superseded by [{shown}]; not current")
    if archived:
        tags.append("archived")
    if entry.scope != "global":
        tags.append(f"scope: {entry.scope}")
    return tags


def _local_ids(store: Any) -> dict[str, str]:
    """Replica-stable global IDs to the IDs Recall and Remember use here."""
    try:
        from fluid.codemode.facts import global_id
        return {global_id(vars(e)): e.id for e in (*store.memories(), *store.archived_memories())
                if e.origin}
    except Exception:  # noqa: BLE001 — a label falls back to the global ID
        return {}


def _lookup(query: str, limit: int, store: Any, project: str | None) -> ToolOutcome:
    from fluid.context.screening import screen_findings
    from fluid.codemode.relevance import recall_terms, recall_scorer

    score = recall_scorer(recall_terms(query))
    lines: list[str] = []
    try:
        memory_hits = store.search_memories(query, limit=limit, project=project)
    except Exception as exc:
        return ToolOutcome(text=f"recall failed: {exc}", is_error=True)
    conflicts = [e for e in store.memories() if e.conflicted and e.provenance != "tool"
                 and (project is None or e.scope in ("global", project))
                 and score(e.text + " " + (e.key or ""))]
    # Two workers' wordings of one old "both stand" answer stay findable,
    # without the instruction to re-ask the owner.
    memory_hits.extend((e, False) for e in conflicts[:limit] if _is_answer(e)
                       and all(found.id != e.id for found, _ in memory_hits))
    for entry in conflicts[:limit]:
        if _is_answer(entry):
            continue
        if entry.superseded_by:
            lines.append(f"- [{entry.id}] Unconfirmed replacement proposal [{entry.superseded_by}]; "
                         "both facts remain usable; neither overrides the other. "
                         "Resolve this user-kept pair with the owner.")
        lines.append(f"- [{entry.id}] Unresolved conflict; revision: {entry.revision}; key: {entry.key or 'unspecified'}. "
                     "Ask the user for the current fact, then correct this ID and revision with Remember. Do not guess a value.")
    if memory_hits:
        successor = _local_ids(store) if any(e.superseded_by for e, _ in memory_hits) else {}
        lines.append("Memories:")
        for entry, archived in memory_hits:
            findings = screen_findings(entry.text)
            if findings:
                lines.append(
                    f"- [{entry.id}] [withheld — suspected injection "
                    f"pattern(s): {', '.join(findings)}]"
                )
                continue
            findings = screen_findings(entry.when or "")
            tags = _tags(entry, archived, successor)
            if entry.when and not findings and not _is_answer(entry):
                tags.insert(1, f"when: {defuse(entry.when)}")
            if entry.always and not _is_answer(entry):
                tags.append("always applies")
            suffix = f"  ({', '.join(tags)})" if tags else ""
            lines.append(f"- [{_memory_label(entry)}] {defuse(entry.text)}{suffix}{_said(entry, archived)}")

    skill_hits: list[tuple[int, Any, bool]] = []
    try:
        # Live skills first, then the ones curation archived — archiving is
        # bounded storage, not deletion, so an archived skill stays findable.
        for s, archived in (
            *((s, False) for s in store.list()),
            *((s, True) for s in store.archived_skills()),
        ):
            weight = score(f"{s.name} {s.description}")
            if weight:
                skill_hits.append((weight, s, archived))
    except Exception:
        skill_hits = []
    if skill_hits:
        lines.append("Saved skills (usable in code mode via `from skills import <name>`):")
        for _, s, archived in sorted(skill_hits, key=lambda hit: (-hit[0], hit[2], hit[1].name))[:limit]:
            tag = "  (archived — restore by moving the file back)" if archived else ""
            lines.append(f"- {s.name}: {s.description} [used {s.uses}x]{tag}")

    if not lines:
        return ToolOutcome(
            text=(
                f"No stored memory or skill matches {query!r}. Matching is "
                "keyword-in-text, so try one or two broader words (the "
                "tool or file name, not the whole question) before "
                "concluding nothing is known. This is recall over learned "
                "facts only — absence here does not mean the answer does not "
                "exist elsewhere. Once you establish the fact this session, "
                "Remember it so the next session finds it here."
            )
        )
    lines.append(
        "(Recalled content is what was learned at the time — verify against "
        "current state before acting on it.)"
    )
    return ToolOutcome(text=_legend("\n".join(lines)))

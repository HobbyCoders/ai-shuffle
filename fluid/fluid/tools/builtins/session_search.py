"""SessionSearch — recall across ALL stored sessions: search or list them.

HistorySearch covers the current session's path; this tool sweeps the whole
session store, so "the thing we did last week" is answered from the record
instead of asked again. With a query it is keyword search; without one it
lists recent sessions — the entry point for "what were we last working on?".
The lookups belong to the backend: the host injects ``search(terms, *, limit,
exclude_session_id)`` and ``recent_sessions(*, limit, exclude_session_id)``
callables through the tool context, and this module only ranks and formats
what comes back. The stock implementations live on ``JsonlStore`` — bounded,
line-oriented sweeps of the store's directory, no index and no dependencies —
but a store backed by SQL or a vector index serves the same tool by offering
the same callables.

The store is one flat global directory, so "every stored session" spans every
project the user has ever worked in — which is how a question about one repo
came back answered with another repo's internals. Scoping happens here rather
than in the backend: rows carry the project root their session recorded, and
this module keeps the current project's, ranks project-less (legacy) sessions
after them, and drops other projects' unless ``scope="all"``.
"""

from __future__ import annotations

import asyncio
import inspect
import re
from collections.abc import Callable
from fluid.context.time_awareness import absolute_time
from fluid.tools.time_context import history_zone
from typing import Any

from fluid.store.base import SessionSearchHits, project_root_for, same_project, searchable
from fluid.tools.builtins._util import repeat_search_pointer, result_digest
from fluid.tools.registry import ToolCtx, ToolOutcome, ToolSpec
from fluid.tools.spill import cut

_SNIPPET_RADIUS = 160
_MAX_MATCHES_PER_SESSION = 3
_OUTPUT_CAP = 8_000
# A ranked listing's best hits come first, so the head gets most of the cap.
_LISTING_HEAD_SHARE = 0.75
_DEFAULT_RECENT = 10

# Rows the recent-listing asks the backend for when scoping to this project:
# it can only filter what it was handed, and the newest N sessions overall may
# be mostly other projects'. Bounded, because each row costs the backend a
# session load.
_SCOPED_FETCH_FACTOR = 4
_SCOPED_FETCH_CAP = 40


def describe(tools: frozenset[str] | None = None) -> str:
    """SessionSearch's description, specialized to the session's surface."""
    has = (lambda name: tools is None or name in tools)
    open_route = (
        " Open a match with SessionView to see what was actually done there."
        if has("SessionView")
        else ""
    )
    recall_route = (
        " This covers OTHER sessions; for content trimmed from THIS "
        "session use HistorySearch/HistoryExpand."
        if has("HistorySearch") and has("HistoryExpand")
        else " This covers OTHER sessions, not the current one."
    )
    return (
        "Search past sessions across the owner's workers (remote ones marked [on <worker>]). "
        "With a query: keyword snippets with session IDs and titles, best match (most query terms in one passage) first. Without: "
        "recent sessions, newest first, with titles and last-reply previews; start there for "
        "'what were we working on?'. Search before asking the user to repeat earlier work. "
        "The header gives matched/shown counts: a large count is no reason to change keywords; "
        "raise limit to continue the ranking. Scoped to this project by default; other projects "
        "are hidden unless scope='all'. This is recall, not live state: verify current files "
        "before acting."
        + open_route + recall_route
    )


SPEC = ToolSpec(
    name="SessionSearch",
    description=describe(),
    input_schema={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": (
                    "Case-insensitive keywords; sessions with more of them in "
                    "one passage rank first. Omit to list recent sessions."
                ),
            },
            "limit": {
                "type": "integer",
                "description": "Maximum sessions to report (default 5; 10 when listing).",
            },
            "scope": {
                "type": "string",
                "enum": ["project", "all"],
                "description": (
                    "'project' (default): this project's sessions, then older "
                    "ones with no project recorded. 'all': other projects' too."
                ),
            },
        },
        "required": [],
    },
    risk="safe",
    # Host- or loader-wired search callable; absent (in-memory store, no host
    # injection) the engine drops the tool from the request schemas.
    requires_extra=("session_search",),
)


def _stamp(ts: float, zone: str | None = "UTC") -> str:
    return absolute_time(ts, zone) if ts else "unknown date"


def _label(session_id: str, title: str | None, worker: str | None = None) -> str:
    label = f"session {session_id} {title!r}" if title else f"session {session_id}"
    return f"{label} [on {worker}]" if worker else label


def _snippet(text: str, term: str, lower: Callable[[str], str] = str.lower) -> str:
    at = lower(text).find(term)
    start = max(0, at - _SNIPPET_RADIUS)
    end = min(len(text), at + len(term) + _SNIPPET_RADIUS)
    flat = " ".join(text[start:end].split())
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(text) else ""
    return f"{prefix}{flat}{suffix}"


def _snippet_lines(texts: list[tuple[str, str]], terms: list[str], times=(), zone="UTC",
                   lower: Callable[[str], str] = str.lower) -> list[str]:
    """Up to ``_MAX_MATCHES_PER_SESSION`` *distinct* snippets for one session.

    A session that says the same thing in every matching message — a repeated
    instruction block, a re-pasted error — otherwise spends the whole per-
    session budget printing one string three times, so the cap costs context
    without adding evidence. Deduping on the rendered snippet lets the budget
    reach further down the session's hits.
    """
    lines: list[str] = []
    seen: set[str] = set()
    for index, (role, text) in enumerate(texts):
        term = next((t for t in terms if t in lower(text)), "")
        snippet = _snippet(text, term, lower)
        if snippet in seen:
            continue
        seen.add(snippet)
        stamp = (absolute_time(times[index], zone, compact=True)
                 if index < len(times) and times[index] else "unknown time")
        lines.append(f"  [{role}] [sent {stamp}] {snippet}")
        if len(lines) >= _MAX_MATCHES_PER_SESSION:
            break
    return lines


def _scope_of(input: dict[str, Any]) -> str:
    """``"all"`` only when explicitly asked for; anything else scopes to project."""
    return "all" if str(input.get("scope") or "").strip().lower() == "all" else "project"


def _rank(row: Any, here: str | None) -> int:
    """0 = this project, 1 = no project recorded, 2 = a different project.

    Rank 1 is the legacy bucket: sessions stored before project roots existed.
    They could be from anywhere, so they rank below confirmed local hits — but
    dropping them would silently retire every memory older than this field,
    which is worse than showing a few strays.
    """
    root = getattr(row, "project_root", None)
    if not root or not here:
        return 1
    return 0 if same_project(root, here) else 2


def _scoped(rows: list[Any], here: str | None, scope: str) -> tuple[list[Any], int]:
    """Rows in scope, ranked local-first, plus how many were dropped."""
    ranked = [(_rank(row, here), row) for row in rows]
    if scope == "all":
        return [row for _, row in ranked], 0
    kept = [(rank, row) for rank, row in ranked if rank < 2]
    kept.sort(key=lambda pair: pair[0])  # stable: preserves the caller's order
    return [row for _, row in kept], len(ranked) - len(kept)


def _elsewhere_note(hidden: int, may_match: bool = False, newest_only: bool = False) -> str:
    if not hidden and may_match:
        return ' [sessions in other projects may match too — pass scope="all" to include them]'
    if not hidden:
        return (" [other projects' older sessions were not searched — "
                'pass scope="all" to include them]') if newest_only else ""
    plural = "" if hidden == 1 else "s"
    return (
        f" [{hidden} session{plural} in other projects hidden — "
        'pass scope="all" to include them]'
    )


# Says what a cut-off search cannot: that a missing chat is not a missing record.
_PARTIAL_NOTE = (
    " [partial: the search ran out of time, so better matches, mostly in older "
    "sessions, may be missing. Search again with fewer or rarer words to cover them.]"
)
# A query of common or very short words cannot be looked up in the whole history.
_NEWEST_ONLY_NOTE = (
    " [only recent history was searched: every word of this query is too common or too "
    "short to look up. Add a rarer word, such as a file name or an error text, to search "
    "older sessions.]"
)


def _capped(text: str, ctx: ToolCtx) -> str:
    """A listing over the cap: its best-ranked head and its tail inline, the
    whole listing in a spill file the marker names (plain cut without one)."""
    return cut(text, _OUTPUT_CAP, ctx=ctx, tool="SessionSearch", head_share=_LISTING_HEAD_SHARE)


def _is_repeat(
    terms: list[str], limit: int, scope: str, text: str, ctx: ToolCtx
) -> bool:
    """Whether this exact query already returned this exact ``text`` (and record it).

    ``scope`` is part of the key: widening a scoped search to ``"all"`` is a
    genuinely different question, not a repeat. The key maps to a hash of the
    last result, because the store keeps growing while the session runs: the
    same query answered differently is new information, not a repeat. State
    lives in ``ctx.extra`` — the same per-session dict the backend callables
    arrive through.
    """
    seen = ctx.extra.get("session_search_seen")
    if not isinstance(seen, dict):
        seen = ctx.extra["session_search_seen"] = {}
    key = (tuple(terms), limit, scope)
    digest = result_digest(text)
    repeat = seen.get(key) == digest
    seen[key] = digest
    return repeat


async def _list_recent(input: dict[str, Any], ctx: ToolCtx) -> ToolOutcome:
    recent = (ctx.extra or {}).get("session_recent")
    if recent is None:
        return ToolOutcome(
            text=(
                "this backend cannot list sessions — provide a query to "
                "search instead."
            ),
            is_error=True,
        )
    limit = max(1, int(input.get("limit") or _DEFAULT_RECENT))
    scope = _scope_of(input)
    # Scoping filters what the backend returns, so ask for more than will be
    # shown — otherwise a run of other-projects' sessions at the top of the
    # global listing empties the result.
    fetch = (
        limit if scope == "all"
        else min(limit * _SCOPED_FETCH_FACTOR, _SCOPED_FETCH_CAP)
    )
    rows = await asyncio.to_thread(recent, limit=fetch, exclude_session_id=ctx.session_id)
    if inspect.isawaitable(rows):
        rows = await rows
    if not rows:
        return ToolOutcome(text="no stored sessions yet.")
    rows, hidden = _scoped(list(rows), project_root_for(ctx.cwd), scope)
    if not rows:
        return ToolOutcome(
            text="no sessions stored for this project yet." + _elsewhere_note(hidden)
        )
    lines = [
        f"{len(rows[:limit])} recent session(s), newest first:"
        + _elsewhere_note(hidden)
    ]
    zone = await asyncio.to_thread(history_zone, ctx.extra)
    for row in rows[:limit]:
        count = f", {row.message_count} messages" if row.message_count else ""
        label = _label(row.session_id, row.title, getattr(row, "worker", None))
        lines.append(f"{label} ({_stamp(row.last_ts, zone)}{count})")
        if row.preview:
            lines.append(f"  last: {row.preview}")
    text = "\n".join(lines)
    text = _capped(text, ctx)
    return ToolOutcome(text=text)


async def handler(input: dict[str, Any], ctx: ToolCtx) -> ToolOutcome:
    search = (ctx.extra or {}).get("session_search")
    if search is None:
        return ToolOutcome(
            text="SessionSearch unavailable: no session search backend injected.",
            is_error=True,
        )
    query = str(input.get("query", "") or "").strip()
    typed = [t for t in re.split(r"\s+", query) if t]
    terms = [t.lower() for t in typed]
    if not terms:
        return await _list_recent(input, ctx)
    limit = max(1, int(input.get("limit") or 5))
    scope = _scope_of(input)

    here = project_root_for(ctx.cwd)
    options: dict[str, Any] = {"limit": limit, "exclude_session_id": ctx.session_id}
    takes, lower = inspect.signature(search).parameters, str.lower
    if scope != "all" and "project" in takes:
        options["project"] = here
    if "typed" in takes:
        options["typed"], lower = typed, searchable
    hits = await asyncio.to_thread(search, terms, **options)
    if inspect.isawaitable(hits):
        hits = await hits

    answer = hits if isinstance(hits, SessionSearchHits) else None
    limits = ""
    if answer is not None:
        limits = (_NEWEST_ONLY_NOTE if answer.newest_only else "") + (_PARTIAL_NOTE if answer.partial else "")
    hits = [h for h in hits if h.score > 0]
    if answer is None:
        # The backend is asked to rank; re-sorting here keeps the contract cheap
        # for hosts that only filter.
        hits = sorted(
            hits, key=lambda h: (-getattr(h, "best", 0), getattr(h, "spread", 0), -h.score, -h.last_ts)
        )
    # Project scope is applied on top and is a stable sort, so the order
    # survives inside each bucket.
    hits, hidden = _scoped(hits, here, scope)
    elsewhere = _elsewhere_note(hidden)
    if answer is not None and scope != "all":
        elsewhere = _elsewhere_note(hidden, answer.elsewhere, answer.elsewhere_newest_only)
    terms = [lower(t) for t in typed]
    if not hits:
        # A one-line "nothing matched" is already shorter than any pointer at
        # it, so the repeat case just says so and returns the same line.
        text = (
            f"no recent session matched {query!r}." if answer is not None and answer.newest_only
            else f"no stored session matched {query!r} — try fewer or different terms."
        ) + elsewhere + limits
        if _is_repeat(terms, limit, scope, text, ctx):
            text += "\n[note: identical search already run this session]"
        return ToolOutcome(text=text)
    shown = hits[:limit]
    # ``limit`` is a hint to the backend, which returns the whole ranked list —
    # so the count must say how many of the matches are actually on screen.
    # Reporting the total as if it were the listing read as "25 sessions are
    # relevant" and drove the same query again with different words.
    header = (
        f"{len(hits)} session(s) matched; showing the best {len(shown)} "
        "(raise limit to see more):"
        if len(hits) > len(shown)
        else f"{len(hits)} session(s) matched; best first:"
    )
    lines: list[str] = [header + elsewhere + limits]
    zone = await asyncio.to_thread(history_zone, ctx.extra)
    for hit in shown:
        lines.append(
            f"{_label(hit.session_id, hit.title, getattr(hit, 'worker', None))} "
            f"({_stamp(hit.last_ts, zone)}, score {hit.score}):"
        )
        lines.extend(_snippet_lines(hit.texts, terms, getattr(hit, "text_times", ()), zone, lower))
    text = "\n".join(lines)
    text = _capped(text, ctx)
    if _is_repeat(terms, limit, scope, text, ctx):
        # Identical query, identical listing: point at the copy already in the
        # conversation rather than paying for a second one.
        return ToolOutcome(text=repeat_search_pointer(text))
    return ToolOutcome(text=text)

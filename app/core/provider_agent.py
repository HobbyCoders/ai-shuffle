"""Worker sessions for Task dispatch (any provider).

Framework-free (no fastapi), so it is unit-testable on its own and shared with
the API layer:

* :func:`validate_provider_model` — provider/model legality checks returning a
  :class:`ModelValidation` with a stable ``code``; never raises
  ``HTTPException``.
* :func:`dispatch_worker` — mint a session bound to the target provider, submit
  the turn, wait for idle (see :func:`_await_worker_idle` for the deadlines),
  and read the outcome from the V2 event log.

Related: :mod:`app.core.provider_agent_feed` (progress on the parent card),
:mod:`app.core.provider_agent_approvals` (approvals routed to the parent),
:mod:`app.core.provider_agent_supervisor` (teardown and attribution) and
:mod:`app.core.rate_limit_breaker`.

The worker session is the full report: the tool result carries a bounded
summary plus the worker's ``session_id``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import (
    TYPE_CHECKING, Any, Callable, Container, Dict, List, Mapping, Optional, Sequence, Set, Tuple,
)

from app.core import rate_limit_breaker
from app.core.api_user_scope import OWNER_ASKED_KEY
from app.core.db_polling import DB_POLL_ERRORS, DBPollWarnings
from app.core.model_effort import EFFORT_LEVELS
from app.db.event_blocks import DamagedBlockError
from app.db.session_questions import surviving_events

if TYPE_CHECKING:  # pragma: no cover — annotation-only; the DB imports in this
    # module are all lazy (inside functions), and ``from __future__ import
    # annotations`` above makes the row types free to name here.
    from app.db.sessions import SessionRow

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: ``turns.source`` stamped on a worker's turn. Server-originated (like
#: ``automation``): a dead-lease reap aborts it rather than re-queueing it
#: (``turns.reap_expired``) — a stranded worker must fail, not silently
#: restart.
WORKER_TURN_SOURCE = "provider_agent"

#: ``sessions.status`` stamped on a WORKER session whose dispatch ended in the
#: registry status ``"error"`` — the worker ran (or tried to) and did not
#: deliver. Deliberately NOT ``"completed"``: ``worktree_manager`` compares a
#: session's status against the ``WorktreeStatus`` enum strings, where
#: ``COMPLETED`` is a WORKTREE state, so re-using it here would alias two
#: unrelated vocabularies. Workers only — an ordinary chat session never gets
#: this status, and a new turn on the session flips it back to ``"active"``
#: (``app/core/session_runtime.py``, the turn-start revive).
#:
#: The status is EXCLUDED from session SEARCH (``app/db/sessions.py``). Worker
#: sessions are also born list-hidden; their transcript remains fetchable by id
#: for Task output and diagnostics. The status drops them out of the worktree
#: active-session election and idle-edge wakeup candidates too — both test for
#: ``"active"``.
WORKER_FAILED_STATUS = "failed"

#: Cap on the report handed back to the PARENT's context. Match the native
#: task-notification result budget: detailed worker reports should normally arrive
#: intact, while pathological output remains bounded so it cannot dominate the
#: parent's context window.
MAX_REPORT_CHARS = 60_000

#: How often :func:`dispatch_worker` re-checks the provider's circuit breaker
#: while waiting for a worker to go idle. Short enough that a rate-limited
#: worker dies in seconds rather than blocking indefinitely (there is no
#: wall-clock worker timeout), long enough that the check itself — one
#: lock-guarded dict lookup — is free.
WAIT_SLICE_SECONDS = 2.0

# Validation result codes — stable identifiers the API layer maps onto its own
# error messages. Never render these to a user directly.
PROVIDER_MISSING = "provider_missing"
PROVIDER_DISABLED = "provider_disabled"
PROVIDER_NOT_SERVABLE = "provider_not_servable"
MODEL_NOT_CURATED = "model_not_curated"

_UNSET = object()


# ---------------------------------------------------------------------------
# Worker-session detection
# ---------------------------------------------------------------------------

#: Session ids minted by :func:`dispatch_worker`, newest last. Read by
#: ``task_dispatch``'s depth/cycle walk and by ``query_options``, which
#: withholds ``AskUserQuestion`` from workers.
#:
#: In-process and bounded on purpose: a restart kills every live worker anyway,
#: so a forgotten id can only matter for a session a human later resumes by
#: hand. Its two holes (post-restart resume, and a worker whose turn is claimed
#: by ANOTHER runner under V2 placement) are covered by :func:`is_worker_turn`.
_WORKER_SESSION_IDS: "OrderedDict[str, None]" = OrderedDict()
_WORKER_SESSION_LIMIT = 10_000


def register_worker_session(session_id: str) -> None:
    """Record ``session_id`` as a worker session (idempotent)."""
    if not session_id:
        return
    _WORKER_SESSION_IDS.pop(session_id, None)
    _WORKER_SESSION_IDS[session_id] = None
    while len(_WORKER_SESSION_IDS) > _WORKER_SESSION_LIMIT:
        _WORKER_SESSION_IDS.popitem(last=False)


def is_worker_session(session_id: Optional[str]) -> bool:
    """True iff ``session_id`` was minted as a worker session."""
    return bool(session_id) and session_id in _WORKER_SESSION_IDS


def is_subagent_row(row: Optional[Mapping[str, Any]]) -> bool:
    """Whether a session row is a Task/Swarm child (a subagent's own chat).

    Reads the persisted ``sessions.is_worker`` flag, which
    :func:`worker_session_fields` stamps on every worker row (local and those
    run for another worker) and the worker network replicates, so it holds
    across restarts, runners and devices. A StartSession peer is a top-level
    chat and never carries it. A subagent's chat is for reading the transcript
    and messaging it: owner-driven Git operations are refused for it
    (``app.api.git_owner``) and its Vault requests surface in its main
    chat (``app.core.vault_access``).
    """
    return bool(row) and bool(row.get("is_worker"))


def reset_worker_sessions() -> None:
    """Drop every recorded worker id (tests only)."""
    _WORKER_SESSION_IDS.clear()


def is_worker_turn(session_id: Optional[str]) -> bool:
    """True iff ``session_id``'s CURRENT turn is a worker turn.

    The cluster-safe half of worker detection. :func:`is_worker_session` above
    is a process-local set, so under V2 placement a worker whose turn is
    claimed by a DIFFERENT runner is simply absent from that runner's set. It
    also empties on restart.

    The signal used instead is already persisted: ``dispatch_worker`` submits
    the worker's turn with ``source=WORKER_TURN_SOURCE``, and
    ``turns.enqueue_turn`` writes ``source`` to the row. In-place automatic
    wakes retain it as ``birth_source``. A live turn with that logical source
    IS a worker turn, on any runner, across restarts.

    Deliberately reads the LIVE turn only (``running``/``interrupting``/
    ``draining``) rather than the session's history: a worker session a human
    later resumes and types into is running a ``user`` turn at that point and is
    not acting as a worker, so it correctly gets its tools back.

    Fails CLOSED-ish by design: an unreadable turns table returns ``False``
    here, and the caller ORs this with :func:`is_worker_session`, so the
    in-process set still covers the same-runner case that a DB outage would
    otherwise open up.
    """
    if not session_id:
        return False
    try:
        from app.db import turns as turns_db

        turn = turns_db.get_live_turn(session_id)
    except Exception:  # noqa: BLE001 — the in-process set is the fallback
        logger.debug("ProviderAgent: live-turn read failed for %s", session_id, exc_info=True)
        return False
    return turns_db.logical_source(turn) == WORKER_TURN_SOURCE


def is_provider_agent_worker(session_id: Optional[str]) -> bool:
    """The worker check callers should use.

    ORs the persistent, cluster-safe :func:`is_worker_turn` with the
    process-local :func:`is_worker_session` set. Either alone has a hole; the
    union has neither: the persisted turn source covers other runners and
    restarts, and the in-process set covers the window before the worker's turn
    row goes live. A worker an API key started is one in every turn, by what its
    row keeps of its launch.
    """
    if is_worker_session(session_id) or is_worker_turn(session_id):
        return True
    from app.core import api_user_scope
    from app.db import database

    return bool(session_id) and api_user_scope.worker_launch(database.get_session(session_id)) is not None


# ---------------------------------------------------------------------------
# Provider/model validation (framework-free)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ModelValidation:
    """Outcome of :func:`validate_provider_model`.

    ``code`` is one of the module's ``PROVIDER_*``/``MODEL_*`` constants on
    failure and ``None`` on success. ``reason`` is a ready-to-render message;
    callers that owe a different vocabulary (the subagents API) switch on
    ``code`` and format their own.
    """

    ok: bool
    code: Optional[str] = None
    reason: Optional[str] = None
    provider: Optional[Dict[str, Any]] = None
    provider_label: str = ""
    curated_ids: Tuple[str, ...] = ()


def curated_model_ids(provider: Optional[Mapping[str, Any]]) -> Tuple[str, ...]:
    """The provider's curated model ids, parsed defensively.

    ``models_json`` may already be a parsed list of ``{id, label}`` dicts, a raw
    JSON string, or absent — mirrors
    ``app.core.environment._first_curated_model_id`` but collects ALL ids. An
    absent/empty/unparseable list yields ``()``.
    """
    if not provider:
        return ()
    models = provider.get("models_json")
    if isinstance(models, str):
        try:
            models = json.loads(models)
        except Exception:  # noqa: BLE001 — an unparseable list means "no ids"
            models = None
    ids: List[str] = []
    if isinstance(models, list):
        for entry in models:
            if isinstance(entry, dict):
                entry_id = entry.get("id")
                if isinstance(entry_id, str) and entry_id and entry_id not in ids:
                    ids.append(entry_id)
    return tuple(ids)


def keeps_bare_pick(provider: Optional[Mapping[str, Any]], model: Optional[str]) -> bool:
    """Whether a bare (non-``prov:``) model pick stays on ``provider``, the
    chat's bound row: the one rebind rule persistence, turn resolution and
    StartSession share.

    True when the row curates the id. Never for the Claude API provider: it
    is chosen only by an explicit ``prov:claude-api:<model>`` binding, and a
    bare Claude name, even one both catalogs list, is the subscription.
    """
    from app.core.claude_api_provider import is_claude_api_id

    if not provider or is_claude_api_id(provider.get("id")):
        return False
    return model in curated_model_ids(provider)


def default_model_for_provider(provider: Optional[Mapping[str, Any]]) -> Optional[str]:
    """The model to use when a caller omits ``model``.

    The provider's ``default_model`` when it is curated, else ``None`` — an
    unconfigured (or uncurated) default has no answer here. Falling through to
    the first curated id would be a cost trap: curation order is arbitrary, so
    callers would land on whatever model sits at index 0 rather than on
    anything anyone chose.
    """
    ids = curated_model_ids(provider)
    if not ids:
        return None
    default = (provider or {}).get("default_model")
    if isinstance(default, str) and default in ids:
        return default
    return None


def validate_provider_model(
    provider_id: str,
    model_id: str,
    *,
    provider_row: Any = _UNSET,
    require_servable: bool = True,
) -> ModelValidation:
    """Whether ``model_id`` is legally servable by ``provider_id``.

    Checks, in order: the provider row exists, it is ``enabled``, it is
    :func:`~app.core.environment.is_provider_servable`, and ``model_id`` is in
    its curated ``models_json`` ids. This is the ONE implementation of these
    rules.

    ``provider_row`` may be passed by a caller that already fetched the row
    (including an explicit ``None`` meaning "I looked and it does not exist");
    omit it and this function does the lookup itself.

    ``require_servable=False`` skips ONLY the
    :func:`~app.core.environment.is_provider_servable` gate. That predicate is
    the admission rule for *cross-provider WORKER* models, and it still excludes
    ``custom`` rows (whose leg depends on a user-supplied ``base_url``) — but a
    MAIN session may bind to any enabled provider (the profile editor has always
    allowed it). The composer's model override validates
    existence + enabled + curated-membership only, so it can offer exactly the
    grouped library the profile editor offers instead of a strict subset.

    NEVER raises for a validation failure and never imports fastapi.
    """
    pid = (provider_id or "").strip()
    mid = (model_id or "").strip()

    row = provider_row
    if row is _UNSET:
        try:
            from app.db import database

            row = database.resolve_model_provider(pid, include_token=False)
        except Exception:  # noqa: BLE001 — a lookup failure reads as "missing"
            logger.exception("ProviderAgent: provider lookup failed for %s", pid)
            row = None

    if row and not row.get("enabled") and provider_row is not _UNSET:
        from app.db import database
        row = database.resolve_model_provider(pid, include_token=False) or row

    if not row:
        return ModelValidation(
            ok=False,
            code=PROVIDER_MISSING,
            # No raw id: the owner cannot act on one. Callers add what to do.
            reason="The AI provider for this model has been removed.",
            provider_label=pid,
        )

    label = row.get("name") or pid

    if not row.get("enabled"):
        return ModelValidation(
            ok=False,
            code=PROVIDER_DISABLED,
            reason=(
                f"The provider '{label}' is disabled; enable it "
                f"or pick a different provider."
            ),
            provider=dict(row),
            provider_label=label,
        )

    from app.core.environment import is_provider_servable

    if require_servable and not is_provider_servable(row):
        return ModelValidation(
            ok=False,
            code=PROVIDER_NOT_SERVABLE,
            reason=(
                f"The provider '{label}' is not servable: a cross-provider "
                f"model requires an OpenAI-, ChatGPT-, OpenRouter-, or "
                f"Anthropic-API-type provider."
            ),
            provider=dict(row),
            provider_label=label,
        )

    ids = curated_model_ids(row)
    from app.core import claude_api_provider

    if mid not in ids and claude_api_provider.is_claude_api_id(pid):
        # After a switch of key the row lists the built-in models until the new
        # key's catalog is read: read it once before refusing a bound model.
        if claude_api_provider.refresh_models_once():
            row = claude_api_provider.virtual_row() or row
            ids = curated_model_ids(row)
    if mid not in ids:
        return ModelValidation(
            ok=False,
            code=MODEL_NOT_CURATED,
            reason=(
                f"Model '{mid}' is not in provider "
                f"'{label}''s curated model list."
            ),
            provider=dict(row),
            provider_label=label,
            curated_ids=ids,
        )

    return ModelValidation(
        ok=True,
        provider=dict(row),
        provider_label=label,
        curated_ids=ids,
    )


# ---------------------------------------------------------------------------
# Worker lifecycle
# ---------------------------------------------------------------------------

@dataclass
class WorkerOutcome:
    """What a dispatched worker produced.

    ``session_id`` is ALWAYS the worker's session id — including on failure, so
    a caller can still point at the (possibly partial) transcript.
    """

    ok: bool
    session_id: str
    report: str = ""
    error: Optional[str] = None
    truncated: bool = False
    usage: Dict[str, Any] = field(default_factory=dict)
    #: Progress frames the worker streamed before it settled. ``0`` means the
    #: parent saw no worker progress; it does not prove that an admitted
    #: provider request never began. :mod:`app.core.task_dispatch` combines this
    #: with the failure reason before deciding whether a retry is safe.
    frames_forwarded: int = 0
    #: True when the worker was TORN DOWN (stop-all, parent turn end, tripped
    #: circuit breaker) rather than failing on its own. Never retried: the
    #: teardown is the answer, not a transport hiccup.
    killed: bool = False
    #: The typed refusal the worker's terminal turn carried
    #: (:func:`terminal_limit_signal`): the provider's HTTP status, and when its
    #: Retry-After was longer than the client waits, the seconds it asked for
    #: and the epoch time that wait ends (counted from when the refusal
    #: arrived). :mod:`app.core.task_dispatch` reads these before any text.
    api_error_status: Optional[int] = None
    retry_after_seconds: Optional[float] = None
    retry_at: Optional[float] = None
    #: For a 429: True when it is a spent usage allowance, False when it is a
    #: transient rate limit (the terminal's typed ``usage_limit``).
    usage_limit: Optional[bool] = None


#: Shapes a tool call takes when a model emits it as PROSE instead of a
#: structured call — the provider stack failed to parse its calling syntax
#: (or the request carried no tool schemas at all), so the "call" lands in
#: the content stream. Seen in the wild as OpenAI-harmony recipient headers
#: (`` to=run_python  code:``); the XML-ish wrappers cover the other serving
#: stacks known to leak. Matched only on a single-response worker (see
#: ``leaked_tool_call_marker``), where the surrounding text is the model's
#: OWN final answer, never quoted tool output.
_LEAKED_TOOL_CALL_PATTERNS: Tuple[re.Pattern, ...] = (
    re.compile(r"(?:^|\s)(?:commentary\s+)?to=(?:functions\.)?\w+", re.MULTILINE),
    re.compile(r"<\|?tool_call\|?>", re.IGNORECASE),
    re.compile(r"<function(?:_call)?[=\s>]", re.IGNORECASE),
    re.compile(r"<\|python_tag\|>"),
    re.compile(r"<invoke name="),
)


def leaked_tool_call_marker(text: Optional[str]) -> Optional[str]:
    """The fragment of ``text`` that reads as a tool call emitted as prose.

    A worker whose model's tool calls never reach the tool layer "completes"
    in one turn with its opening narration as the whole report — the call
    itself leaks into the text (``to=run_python  code: ...``). Returning that
    narration as a successful report is worse than failing: the parent trusts
    it, retries against the same broken wiring, or silently drops the task.
    The caller gates this check on ``num_turns <= 1`` so a real multi-turn
    report that merely QUOTES such syntax is never flagged.
    """
    body = text or ""
    for pattern in _LEAKED_TOOL_CALL_PATTERNS:
        match = pattern.search(body)
        if match:
            return match.group(0).strip()
    return None


def bound_report(text: Optional[str]) -> Tuple[str, bool]:
    """Bound a worker report without discarding either half of its answer.

    Normal detailed reports fit under :data:`MAX_REPORT_CHARS` and pass through
    intact. For pathological output, keep both the findings at the beginning and
    the conclusion at the end with an explicit omission marker. A tail-only cap
    would return reports beginning mid-sentence and discard the load-bearing
    file/symbol findings.

    Returns ``(text, truncated)``.
    """
    body = (text or "").strip()
    if len(body) <= MAX_REPORT_CHARS:
        return body, False

    marker = "\n\n[... worker report truncated ...]\n\n"
    remaining = MAX_REPORT_CHARS - len(marker)
    head_chars = remaining // 2
    tail_chars = remaining - head_chars
    bounded = (
        body[:head_chars].rstrip()
        + marker
        + body[-tail_chars:].lstrip()
    )
    return bounded, True


#: Every event type :func:`closing_text` and the readers of a turn's report use.
#: Thinking, tool input and progress are most of a long log and are not read.
_REPORT_EVENT_TYPES = (
    "turn.started", "turn.parked", "turn.completed", "turn.aborted",
    "message.user", "message.assistant", "assistant.text_delta", "tool.result", "system.note",
)


def _load_session_events(
    session_id: str, turn_id: Optional[str] = None, *,
    reported: Container[str] = (), since_turn: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """The events that ``turn_id``'s report (default: the last completed
    turn's) is made of, in seq order. Blocking: call it off the event loop.

    That is every turn boundary, and from the start of the request the turn
    belongs to also the messages, text, tool results and notes. A worker woken
    several times wrote its report over several turns, so the request can start
    well before the turn (:func:`_request_turns`); ``since_turn`` reaches back
    to an earlier turn still. :func:`closing_text` answers the same from this
    as from the whole log. A log that does not say where to start is read whole.

    A reader error yields ``[]`` (no derivable outcome). A log with a damaged
    block raises ``DamagedBlockError``: it is not an empty one.
    """
    from app.db import session_events as session_events_db

    try:
        bounds = session_events_db.read_events(
            session_id, event_types=session_events_db.TURN_LIFECYCLE_TYPES)
        started: Dict[Any, int] = {}
        for ev in bounds:
            if ev["event_type"] == "turn.started":
                started.setdefault(ev["turn_id"], ev["seq"])
        target = turn_id if turn_id is not None else _last_completed_turn(bounds)
        needed = {target, *_request_turns(bounds, target, reported)}
        if since_turn is not None:
            needed.add(since_turn)
        first = min(started[turn] for turn in needed) if needed <= started.keys() else 0
        return [ev for ev in bounds if ev["seq"] < first] + session_events_db.read_events(
            session_id, max(first - 1, 0), _REPORT_EVENT_TYPES)
    except DamagedBlockError:
        raise
    except Exception:  # noqa: BLE001
        logger.debug("ProviderAgent: event log read failed for %s", session_id, exc_info=True)
        return []


def unreadable_report(exc: DamagedBlockError) -> str:
    """What a worker's report says when its chat's log cannot be read."""
    return f"The work ended, but its report cannot be read: {exc}"


def _last_completed_turn(events: Sequence[Mapping[str, Any]]) -> Optional[str]:
    return next((ev.get("turn_id") for ev in reversed(events)
                 if ev.get("event_type") == "turn.completed"), None)


def final_turn_outcome(session_id: str) -> Dict[str, Any]:
    """Derive a worker's outcome from its LAST terminal turn event.

    Mirrors ``AutomationManager._final_turn_outcome``: ``turn.completed`` →
    usage; ``turn.aborted`` with ``reason == 'interrupt'`` → interrupted; any
    other abort → error; ``turn.parked`` / no terminal event → clean and empty.

    ``terminal_found`` says whether a terminal event existed AT ALL. It is the
    difference between "the worker finished cleanly with no usage" and "we know
    nothing about this worker" — two states the rest of the dict renders
    identically, so without it a worker whose log was never written would
    resolve as a SUCCESS. Callers that only care about the derived outcome may
    keep ignoring it; :func:`dispatch_worker` fails closed on it.
    """
    from app.db import session_events as session_events_db

    try:
        terminal = session_events_db.get_last_lifecycle_event(
            session_id, ("turn.completed", "turn.aborted", "turn.parked"))
    except DamagedBlockError:
        raise
    except Exception:  # noqa: BLE001 — unreadable is "no derivable outcome"
        logger.debug("ProviderAgent: event log read failed for %s", session_id, exc_info=True)
        terminal = None
    result: Dict[str, Any] = {
        "usage": {},
        "error": None,
        "interrupted": False,
        "terminal_found": terminal is not None,
        "limit": {},
    }
    if terminal is None:
        return result
    etype = terminal.get("event_type")
    payload = terminal.get("payload") or {}
    # The typed refusal (status, unretried wait) a failed turn carries on
    # either terminal kind: the Task re-dispatch reads it, not the text.
    result["limit"] = terminal_limit_signal(payload)
    if etype == "turn.completed":
        usage = payload.get("usage")
        result["usage"] = usage if isinstance(usage, dict) else {}
    elif etype == "turn.aborted":
        reason = payload.get("reason")
        if reason == "interrupt":
            result["interrupted"] = True
        else:
            result["error"] = (
                payload.get("message")
                or (f"Turn aborted: {reason}" if reason else "Turn aborted")
            )
    return result


def final_assistant_text(session_id: str) -> str:
    """The worker's REPORT: the text it wrote after its last tool result.

    The report is the answer the worker addressed to whoever dispatched it, and
    an agentic worker writes it in one place — at the end, once the tools have
    stopped. Everything before that is working narration addressed to nobody:
    "I'll start by mapping the call sites", "Next I'll read the adapter".
    Concatenating EVERY ``assistant.text_delta`` of the last turn would hand
    the parent the whole monologue, and :func:`_completion_summary` — which
    takes the first non-empty line — would put the worker's OPENING sentence on
    the registry row as the headline of what came back.

    So: the closing text of the last turn (:func:`closing_text`). All of its
    text is the fallback for a final turn that ends on a tool result with
    nothing after it.

    The turn is the LAST completed turn, falling back to the
    turn of the last assistant text event when nothing completed. Never raises
    (returns "").
    """
    return "\n\n".join(final_report_blocks(session_id))


def final_report_blocks(session_id: str) -> List[str]:
    """:func:`final_assistant_text` as the blocks it is joined from."""
    events = _load_session_events(session_id)

    target_turn_id = _last_completed_turn(events)
    if target_turn_id is None:
        for ev in reversed(events):
            if ev.get("event_type") in ("assistant.text_delta", "message.assistant"):
                target_turn_id = ev.get("turn_id")
                break
    if target_turn_id is None:
        return []
    blocks, everything = closing_text(events, target_turn_id)
    return blocks or ([everything] if everything else [])


def _read_worker_result(session_id: str) -> Tuple[Dict[str, Any], List[str]]:
    """:func:`final_turn_outcome` and :func:`final_report_blocks`. Blocking."""
    return final_turn_outcome(session_id), final_report_blocks(session_id)


#: What the event log records as the source of a turn, or of an input resuming
#: a parked one, that the session's own background work woke
#: (``harness_adapter.fluid_turn_source``; a retried wake keeps it).
_WAKE_EVENT_SOURCE = "unpark"


def _request_turns(
    events: Sequence[Mapping[str, Any]], turn_id: Optional[str], reported: Container[str],
) -> Set[Any]:
    """``turn_id`` and the turns before it that worked on the same request."""
    opened: Dict[Any, Any] = {}
    completed = set()
    for ev in events:
        payload = ev.get("payload") or {}
        if ev.get("event_type") == "turn.started":
            opened.setdefault(ev.get("turn_id"), payload.get("source"))
        elif ev.get("event_type") == "turn.completed" and not payload.get("is_error"):
            completed.add(ev.get("turn_id"))
    order = list(opened)
    turn_ids = {turn_id}
    index = order.index(turn_id) if turn_id in opened else 0
    while index > 0 and opened[order[index]] == _WAKE_EVENT_SOURCE:
        index -= 1
        if order[index] in completed and order[index] in reported:
            break
        turn_ids.add(order[index])
    return turn_ids


def closing_text(
    events: Sequence[Mapping[str, Any]], turn_id: str, *, reported: Container[str] = (),
) -> Tuple[List[str], str]:
    """``(blocks, everything)``: what the work ending in ``turn_id`` reported.

    ``blocks`` are the closing texts, each the text after the last tool result.
    A new request (a prompt, a SendMessage) starts over: the answer to that
    request is the report. A wake from the session's own background work asks
    for nothing, so what was written before it stays and what was written after
    it is the next block. A worker often reports while a Monitor is still
    shutting down and answers the wake with one line; that line may also
    correct the report. A wake can resume the parked turn or run as a turn of
    its own, and both count. A message the worker wrote nothing after leaves
    the report before it standing.

    ``reported`` is for a caller that may report more than once for one
    request: the turns whose report was sent. Earlier turns count only back to
    the last of those. A completed turn is no proof that it was sent: with a
    wake already queued behind it, nothing is. A turn that failed sent only its
    error, so the text before it still counts.

    ``everything`` is all text since the same request, tool narration included.
    Neither holds what a dropped attempt wrote, or a run whose app process died
    before it ran again (:func:`surviving_events`).
    """
    turn_ids = _request_turns(events, turn_id, reported)

    #: One ``(tail, parts)`` per input since the last request: the text after
    #: the last ``tool.result``, and all text.
    inputs: List[Tuple[List[Any], List[Any]]] = [([], [])]
    answered = inputs
    for ev in surviving_events(events):
        if ev.get("turn_id") not in turn_ids:
            continue
        etype = ev.get("event_type")
        if etype in ("turn.started", "message.user"):
            if (ev.get("payload") or {}).get("source") == _WAKE_EVENT_SOURCE:
                inputs.append(([], []))
            elif etype == "message.user":
                if any(parts for _, parts in inputs):
                    answered = inputs
                inputs = [([], [])]
        elif etype == "tool.result":
            inputs[-1][0].clear()
        else:
            piece = assistant_text_piece(ev)
            if piece is not None:
                for texts in inputs[-1]:
                    texts.append(piece)
    if not any(parts for _, parts in inputs):
        inputs = answered

    blocks: List[str] = []
    for tail, _ in inputs:
        text = join_assistant_text(tail).strip()
        if text and blocks[-1:] != [text]:
            blocks.append(text)
    everything = "\n\n".join(filter(None, (join_assistant_text(parts).strip() for _, parts in inputs)))
    return blocks, everything


def assistant_text_piece(event: Mapping[str, Any]) -> Optional[Tuple[bool, str]]:
    """``(is_delta, text)`` for an assistant text event, else None."""
    etype = event.get("event_type")
    payload = event.get("payload") or {}
    if etype == "assistant.text_delta":
        text = payload.get("text") or payload.get("delta")
        delta = True
    elif etype == "message.assistant" and payload.get("kind") in (None, "text"):
        text = payload.get("content")
        delta = False
    else:
        return None
    return (delta, text) if isinstance(text, str) and text else None


def join_assistant_text(pieces: Sequence[Tuple[bool, str]]) -> str:
    """Join assistant text events into one report.

    Streamed deltas join as they arrived. A ``message.assistant`` row is a
    whole text block and is separated by a blank line. A live turn records
    only deltas, and they carry no block boundary (compaction merges them),
    so two blocks streamed back to back still join without one.
    """
    out = ""
    previous_delta = False
    for delta, text in pieces:
        if out and not (delta and previous_delta):
            out = f"{out.rstrip()}\n\n{text.lstrip()}"
        else:
            out += text
        previous_delta = delta
    return out


def _parent_cwd(parent_row: Optional[Mapping[str, Any]]) -> Optional[str]:
    """The parent session's ALREADY-materialized cwd, or ``None``.

    Pure read (``resolve_existing_cwd``) so inheriting a cwd can never clone or
    ``git worktree add`` behind the user's back. When it is ``None`` the worker
    still resolves its own cwd normally from the inherited project/worktree.
    A worker of the owner's no-project chat runs in that chat's folder, as a
    non-Git project's workers share its main folder (#641). Blocking.
    """
    if not parent_row:
        return None
    try:
        from app.core import project_resolver
        from app.core.session_modes import owner_chat_cwd, owner_workspace_chat

        if owner_workspace_chat(parent_row):
            return str(owner_chat_cwd())
        return project_resolver.resolve_existing_cwd(dict(parent_row))
    except Exception:  # noqa: BLE001 — best-effort inheritance
        logger.debug("ProviderAgent: parent cwd resolution failed", exc_info=True)
        return None


_EFFORT_UNSET = object()


def _caller_overrides(
    row: Mapping[str, Any], for_owner: Optional[bool], *, live_only: bool = False,
) -> Mapping[str, Any]:
    """The settings of the caller's running turn, else of its latest configured
    one. In an API key's chat only a turn of whoever asked for the worker counts
    (``for_owner``; None is whoever the chat works for now)."""
    from app.db import turns

    turn = turns.get_live_turn(str(row["id"]))
    if turn is None:
        turn = {} if live_only else (turns.get_latest_turn(str(row["id"])) or {})
        # A queued user message has not configured an engine yet.
        if turn.get("state") == "queued":
            turn = {}
    if turn and row.get("api_user_id") and not live_only:
        from app.core import api_user_scope
        from app.core.turn_scheduler import requester_context

        if for_owner is None:
            for_owner = api_user_scope.owner_asks(str(row["id"]), row)
        turn, _ = requester_context(str(row["id"]), for_owner, turn)
    return turn.get("overrides") or {}


def _caller_effort(caller_row: Optional[Mapping[str, Any]], *, for_owner: Optional[bool] = None) -> Optional[str]:
    """Snapshot the direct caller's selected effort, before a worker queues.

    The running turn overrides the session binding; voice uses its live binding.
    Legacy caller profiles are only a fallback. Target-model validation stays
    in the adapter, since a worker may run on a different model or provider.
    """
    from app.db import database

    row = caller_row or {}
    if row.get("id") and row.get("mode") != "voice":
        try:
            value = _caller_overrides(row, for_owner).get("effort")
            if isinstance(value, str) and value in EFFORT_LEVELS:
                return value
        except Exception:  # noqa: BLE001 — legacy/session fallback
            logger.debug("ProviderAgent: caller effort turn read failed", exc_info=True)
    value = row.get("effort")
    if isinstance(value, str) and value in EFFORT_LEVELS:
        return value
    if row.get("profile_id") and not row.get("is_worker"):
        try:
            profile = database.get_profile(row["profile_id"]) or {}
            value = (profile.get("config") or {}).get("effort")
            if isinstance(value, str) and value in EFFORT_LEVELS:
                return value
        except Exception:  # noqa: BLE001 — no legacy binding
            logger.debug("ProviderAgent: caller effort profile read failed", exc_info=True)
    return None


def _positive_window(value: Any) -> Optional[int]:
    """``value`` as a positive token count, or ``None``."""
    if value is None or isinstance(value, bool):
        return None
    try:
        window = int(value)
    except (TypeError, ValueError):
        return None
    return window if window > 0 else None


def _caller_context_window(caller_row: Optional[Mapping[str, Any]], *, for_owner: Optional[bool] = None) -> Optional[int]:
    """The direct caller's selected input window, for worker inheritance.

    Resolved like :func:`_caller_effort`: the running turn's override, else the
    latest configured turn's, else the session binding (voice reads only its
    live binding). ``None`` means the caller never chose one, so the worker
    keeps its model's default window.
    """
    row = caller_row or {}
    if row.get("id") and row.get("mode") != "voice":
        try:
            window = _positive_window(_caller_overrides(row, for_owner).get("context_window"))
            if window is not None:
                return window
        except Exception:  # noqa: BLE001 — session binding fallback
            logger.debug("ProviderAgent: caller window turn read failed", exc_info=True)
    return _positive_window(row.get("context_window"))


def _caller_speed(caller_row: Optional[Mapping[str, Any]], *, for_owner: Optional[bool] = None,
                  live_only: bool = False) -> Optional[str]:
    """The direct caller's speed tier, for worker inheritance.

    Resolved like :func:`_caller_effort`: the running turn's override (a live
    toggle writes it there), else the latest configured turn's, else the
    session binding (voice reads only its live binding). A turn that names
    only ``fast`` keeps the row's tier when on, as the turn itself runs it
    (``query_options``). ``None`` means the caller never picked one.
    ``live_only`` skips the latest finished turn: a live switch between turns
    writes only the binding, so a parent's switch is read from there.
    """
    from app.core.model_speed import normalize_speed, resolve_speed

    row = caller_row or {}
    if row.get("id") and row.get("mode") != "voice":
        try:
            overrides = _caller_overrides(row, for_owner, live_only=live_only)
            tier = normalize_speed(overrides.get("speed"))
            if tier is not None:
                return tier
            value = overrides.get("fast")
            if value is not None:
                return resolve_speed(value, row.get("speed"))
        except Exception:  # noqa: BLE001 — session binding fallback
            logger.debug("ProviderAgent: caller speed turn read failed", exc_info=True)
    value = row.get("fast")
    return None if value is None else resolve_speed(value, row.get("speed"))


def speed_is_fast(speed: Optional[str]) -> Optional[bool]:
    """The ``fast`` flag a tier implies; ``None`` stays ``None``."""
    from app.core.model_speed import STANDARD

    return None if speed is None else speed != STANDARD


def worker_speed(
    speed: Optional[str], provider_id: Optional[str], model_id: Optional[str],
    profile_id: Optional[str] = None,
) -> Optional[str]:
    """The caller's speed tier as the worker should carry it, never above it.

    Standard passes through. Fast and Ultrafast need the worker's model to
    have Fast (:func:`worker_fast`), else ``None`` (standard speed). Ultrafast
    stays Ultrafast only where the worker's own row offers it
    (:func:`app.core.model_override.ultrafast_supported`); anywhere else —
    another account or provider, the delegated CLI — it runs on Fast.
    """
    from app.core.model_speed import FAST, STANDARD, ULTRAFAST, normalize_speed

    tier = normalize_speed(speed)
    if tier is None or tier == STANDARD:
        return tier
    if not worker_fast(True, provider_id, model_id, profile_id):
        return None
    if tier != ULTRAFAST:
        return FAST
    from app.core.model_override import ultrafast_supported

    model = model_id or _profile_model(profile_id)
    try:
        return ULTRAFAST if ultrafast_supported(model, provider_id) else FAST
    except Exception:  # noqa: BLE001 — inheritance is best-effort
        logger.debug("ProviderAgent: Ultrafast support check failed", exc_info=True)
        return FAST


def _profile_model(profile_id: Optional[str]) -> Optional[str]:
    """An agent's saved model, for a worker with no model of its own."""
    if not profile_id:
        return None
    try:
        from app.db import database

        return ((database.get_profile(profile_id) or {}).get("config") or {}).get("model")
    except Exception:  # noqa: BLE001 — unknown model
        logger.debug("ProviderAgent: worker profile read failed", exc_info=True)
        return None


def worker_fast(
    fast: Optional[bool], provider_id: Optional[str], model_id: Optional[str],
    profile_id: Optional[str] = None,
) -> Optional[bool]:
    """The caller's fast mode as the worker should carry it.

    Off passes through. On passes through only when the worker's model
    supports it (:func:`app.core.model_override.fast_mode_supported`); a
    worker on any other model gets ``None`` and runs at its standard speed.
    A worker with no model of its own runs on its agent's saved model.
    """
    if fast is None or not fast:
        return fast
    from app.core.model_override import fast_mode_supported

    model = model_id
    if not model and profile_id:
        try:
            from app.db import database

            model = ((database.get_profile(profile_id) or {}).get("config") or {}).get("model")
        except Exception:  # noqa: BLE001 — unknown model: no fast mode
            logger.debug("ProviderAgent: worker profile read failed", exc_info=True)
            model = None
    try:
        return True if fast_mode_supported(model, provider_id) else None
    except Exception:  # noqa: BLE001 — inheritance is best-effort
        logger.debug("ProviderAgent: fast-mode support check failed", exc_info=True)
        return None


# Each model family's untouched Standard window (Claude; GPT; GPT-6).
_FAMILY_STANDARD_WINDOWS = frozenset({200_000, 256_000, 272_000})


def worker_context_window(
    window: Optional[int], provider_id: Optional[str], model_id: Optional[str],
) -> Optional[int]:
    """Fit the caller's window choice onto the worker's own model.

    The picker's choice is Standard (a cap from the model family's default up
    to its full window) or Extended (the full window); the stored value is that
    choice's token count for the caller's model. A worker on another model
    keeps the same choice: an exact preset passes through; a family default
    (200K Claude, 256K/272K GPT) becomes the worker model's own default, so an
    untouched Standard stays Standard; a raised cap the worker's range holds
    passes through; a 1M-or-larger window becomes the worker's Extended one;
    anything else is clamped into the worker's range. When the worker's
    choices cannot be resolved here (an inherited model, an unknown row) the
    value passes through unchanged and ``query_options`` drops it if the model
    cannot run it — the same fallback a session turn gets.
    """
    window = _positive_window(window)
    if window is None:
        return None
    from app.core.model_registry import EXTENDED_CONTEXT_WINDOW, context_window_choices

    row = None
    if provider_id:
        try:
            from app.db import database

            row = database.resolve_model_provider(provider_id, include_token=False)
        except Exception:  # noqa: BLE001 — query_options validates instead
            logger.debug("ProviderAgent: worker provider row read failed", exc_info=True)
            return window
        if not row:
            return window
    try:
        choices = context_window_choices(model_id, row) if model_id else []
    except Exception:  # noqa: BLE001 — query_options validates instead
        logger.debug("ProviderAgent: worker window choices failed", exc_info=True)
        return window
    if not choices or window in choices:
        return window
    standard, extended = min(choices), max(choices)
    if window >= EXTENDED_CONTEXT_WINDOW:
        return extended if extended >= EXTENDED_CONTEXT_WINDOW else None
    if window in _FAMILY_STANDARD_WINDOWS:
        return standard
    return min(max(window, standard), extended)


def _caller_permission_mode(
    caller_row: Optional[Mapping[str, Any]], *, for_owner: bool = False,
) -> Optional[str]:
    """The caller's EFFECTIVE permission mode, for worker inheritance.

    Workers inherit the parent's permission level rather than their own agent's
    configured mode, so a call started with bypassPermissions does not produce
    approval prompts from its workers. The result becomes the worker's own
    binding and its durable ceiling.

    Resolution is what governs the caller now, never a copied turn override
    (a settled turn's ``permission_mode`` is history: after the owner tightens
    the chat it would hand the worker the old, looser mode):

    0. the connected caller's live policy, including mid-turn picker changes
       (not for voice, which never runs turns);
    1. else the caller SESSION's current binding;
    2. else, for a NULL binding, the caller AGENT's ``config.permission_mode``
       — the same rule ``session_modes.turn_permission_mode`` applies.

    A no-project (chat) caller passes its mode on the same way: a chat in
    Bypass starts its workers in Bypass, one in Auto in Auto (owner decision,
    #486, replacing the #415/#416 rule that started them on Ask). Paid
    generation, spending limits and new Vault grants still ask.

    A caller that is itself a worker is capped by its own ceiling. Retired
    ``plan`` settings are ignored. Returns ``None`` (no override — the worker
    runs at Ask) when nothing resolves.

    In an API key's chat the mode is that of whoever asked (``for_owner``); the
    engine's counts only while it is at work for them.
    """
    if not caller_row:
        return None
    from app.db.sessions import settings_for

    keyed = bool(caller_row.get("api_user_id"))
    caller_row = settings_for(caller_row, owner=for_owner)

    from app.core.session_modes import (
        permission_ceiling,
        permission_mode_for_session_mode,
        strictest_permission_mode,
    )

    mode: Optional[str] = None
    session_id = caller_row.get("id")
    if session_id and caller_row.get("mode") != "voice":
        from app.core.session_pool import get_session_pool

        live = get_session_pool().peek(str(session_id))
        if live is not None and live.is_connected and (
                not keyed or bool(live.callback_refs.get("for_owner")) == for_owner):
            candidate = live.callback_refs.get("permission_mode")
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip() if candidate != "plan" else None

    candidate = caller_row.get("permission_mode")
    if isinstance(candidate, str) and candidate.strip():
        mode = candidate.strip()

    if not mode:
        profile_id = caller_row.get("profile_id")
        if profile_id:
            try:
                from app.db import database

                profile = database.get_profile(profile_id)
                candidate = ((profile or {}).get("config") or {}).get("permission_mode")
                if isinstance(candidate, str) and candidate.strip():
                    mode = candidate.strip()
            except Exception:  # noqa: BLE001 — inheritance is best-effort
                logger.debug(
                    "ProviderAgent: caller profile read failed", exc_info=True,
                )

    if not mode or mode == "plan":
        return None
    mode = permission_mode_for_session_mode(mode, caller_row.get("mode"))
    if caller_row.get("is_worker") or caller_row.get("permission_ceiling"):
        latest_overrides: Dict[str, Any] = {}
        try:
            from app.db import turns as turns_db

            latest = turns_db.get_latest_turn(str(session_id)) if session_id else None
            latest_overrides = (latest or {}).get("overrides") or {}
        except Exception:  # noqa: BLE001 — the row's own ceiling still applies
            logger.debug("ProviderAgent: caller turn read failed", exc_info=True)
        ceiling = permission_ceiling(latest_overrides, caller_row)
        if ceiling:
            mode = strictest_permission_mode(mode, ceiling)
    return mode


def worker_session_fields(
    *,
    worker_session_id: str,
    profile_id: str,
    title: str,
    parent_session_id: Optional[str],
    provider_id: Optional[str],
    model_id: Optional[str],
    effort: Optional[str],
    api_user_id: Optional[str] = None,
    project_id: Optional[str] = None,
    project_v2_id: Optional[str] = None,
    target_instance_id: Optional[str] = None,
    worktree_id: Optional[str] = None,
    worktree_branch: Optional[str] = None,
    worktree_path: Optional[str] = None,
    permission_mode: Optional[str] = None,
    context_window: Optional[int] = None,
    permission_ceiling: Optional[str] = None,
    owner_worker: bool = False,
    worker_launch: Optional[Mapping[str, Any]] = None,
    fast: Optional[bool] = None,
    speed: Optional[str] = None,
) -> Dict[str, Any]:
    """``database.create_session`` keywords for a Task worker's own row.

    One shape for a worker this process dispatches and one another worker
    asks it to run (:mod:`app.core.remote_task`): hidden, flagged as a worker,
    and bound to an explicit provider (``None`` is native Claude, never the
    profile's provider). ``permission_mode`` is stamped only when given;
    ``permission_ceiling`` (the dispatch mode, which no later turn of the
    worker may exceed) likewise.
    ``context_window`` (the caller's window choice, fitted to this worker by
    :func:`worker_context_window`) is stamped on the row, so every later turn
    of the worker — a message, a restart, a limit-reset resume — runs with
    the same window as its first. ``fast``/``speed`` (the caller's tier,
    fitted by :func:`worker_speed`) are stamped the same way when set, as the
    pair :func:`app.core.model_speed.stored_pair` makes.
    """
    from app.core.claude_api_provider import is_claude_api_id

    fields: Dict[str, Any] = dict(
        session_id=worker_session_id,
        profile_id=profile_id,
        api_user_id=api_user_id,
        project_id=project_id,
        project_v2_id=project_v2_id,
        target_instance_id=target_instance_id,
        title=title,
        parent_session_id=parent_session_id,
        worktree_id=worktree_id,
        worktree_branch=worktree_branch,
        worktree_path=worktree_path,
        provider_id=provider_id,
        derive_provider_from_profile=False,
        # A Claude API worker stores the explicit composite: its bare id is
        # also a subscription id, which never stays on the key
        # (:func:`keeps_bare_pick`), so a later turn keeps the key only this way.
        model=(f"prov:{provider_id}:{model_id}"
               if model_id and not model_id.startswith("prov:") and is_claude_api_id(provider_id)
               else model_id),
        effort=effort,
        hidden=True,
        # Materialized flag backing the sidebar's worker filter. `hidden`
        # alone still hides this row, but stamping it here keeps the column
        # self-maintaining instead of relying on the one-shot backfill.
        is_worker=True,
    )
    if permission_mode:
        fields["permission_mode"] = permission_mode
    if permission_ceiling:
        fields["permission_ceiling"] = permission_ceiling
    if owner_worker:
        fields["owner_worker"] = True
    if worker_launch:
        fields["worker_launch"] = worker_launch
    if context_window:
        fields["context_window"] = context_window
    fields.update(_speed_pair(fast, speed))
    return fields


def _speed_pair(fast: Optional[bool], speed: Optional[str]) -> Dict[str, Any]:
    """The stored ``fast``/``speed`` pair for a worker, or nothing when unset."""
    from app.core.model_speed import stored_pair

    pair = stored_pair(None if fast is None else bool(fast), speed)
    return pair if pair["fast"] is not None else {}


def worker_turn_overrides(
    *,
    provider_id: Optional[str],
    model_id: Optional[str],
    effort: Optional[str],
    cwd: Optional[str],
    permission_mode: Optional[str],
    system_prompt_append: Optional[str] = None,
    checkout: Any = None,
    tool_allowlist: Optional[List[str]] = None,
    tool_denylist: Optional[List[str]] = None,
    context_window: Optional[int] = None,
    fast: Optional[bool] = None,
    speed: Optional[str] = None,
) -> Dict[str, Any]:
    """The overrides a Task worker's turn is submitted with, local or remote.

    ``checkout`` is a :class:`app.core.worker_checkout.WorkerCheckout`; its
    instructions follow ``system_prompt_append``. ``context_window`` is the
    caller's window choice fitted to the worker (see
    :func:`worker_context_window`). ``fast``/``speed`` are the caller's tier
    fitted to the worker (see :func:`worker_speed`).
    """
    overrides: Dict[str, Any] = {}
    if provider_id:
        overrides["provider"] = provider_id
    if model_id:
        overrides["model"] = model_id
    if effort is not None:
        overrides["effort"] = effort
    if cwd:
        overrides["cwd"] = cwd
    if permission_mode:
        overrides["permission_mode"] = permission_mode
    overrides["_permission_ceiling"] = permission_mode or "default"
    if context_window:
        overrides["context_window"] = context_window
    overrides.update(_speed_pair(fast, speed))
    # A role definition the worker's profile does not carry — today: an agent
    # defined in a ``.fluid/agents`` markdown file or a plugin, dispatched on
    # the caller's profile because it has no ``agents`` row of its own (ruling
    # CE6, see app/core/task_dispatch). Rides the same append seam the
    # connectors use, so it lands after the profile's own instructions.
    append_parts = [system_prompt_append] if system_prompt_append else []
    if checkout:
        append_parts.append(checkout.instructions())
    if append_parts:
        overrides["system_prompt_append"] = "\n\n".join(append_parts)
    # Tool-surface restriction for this worker (ruling CE12). Today's only
    # source is a file/plugin agent definition's ``tools:`` frontmatter, which
    # the caller's profile knows nothing about — so it rides the turn rather
    # than the profile row. Non-empty = the worker's ENTIRE tool surface; absent
    # = inherit the profile's. See app/core/query_options (stamping) and
    # app/core/provider/harness_adapter (per-leg enforcement).
    if tool_allowlist:
        overrides["tool_allowlist"] = list(tool_allowlist)
    # A file/plugin agent's ``disallowedTools``: never callable by this
    # worker, whatever it inherits (added to ``disallowed_tools`` in
    # app/core/query_options, which both legs enforce).
    if tool_denylist:
        overrides["tool_denylist"] = list(tool_denylist)
    return overrides


async def _observe_worker_queue(worker_session_id: str, feed: Any) -> bool:
    """Best-effort queue snapshot/notice, never awaited inline by a watchdog."""
    from app.db import turns

    queued = await asyncio.to_thread(turns.session_waiting_to_start, worker_session_id)
    announce = getattr(feed, "queued", None)
    if callable(announce):
        await announce(queued)
    return queued


async def _await_worker_idle(
    worker_session_id: str,
    provider_id: Optional[str],
    *,
    feed: Any = None,
    first_frame_deadline: Optional[float] = None,
    first_frame_budget: Optional[float] = None,
    wall_cap: Optional["_WallCap"] = None,
) -> Optional[str]:
    """Wait for a worker to go idle, bailing out early on a liveness verdict.

    Returns ``None`` when the worker went idle on its own, or one of
    :data:`WAIT_RATE_LIMITED` / :data:`WAIT_NO_FIRST_FRAME` /
    :data:`WAIT_DEADLINE` — in every non-``None`` case the caller must fail the
    worker rather than read an outcome that does not exist.

    A WORKING subagent may legitimately run for hours, so there is no ceiling
    on one: it blocks until it goes idle, the breaker trips, or the supervisor
    tears it down. Two deadlines bound only the states where "running for
    hours" describes nothing:

    * ``first_frame_deadline`` — an absolute ``loop.time()`` by which the
      worker must have shown progress: a forwarded frame, or a worker row that
      proves its provider is answering (reasoning or tool-argument deltas, a
      finished call's usage, or ``turn.provider_alive``, which proves only that
      the provider accepted the request and was streaming). A reasoning model
      can stream only invisible reasoning for minutes, and those rows count as
      liveness even though the parent card never shows them. What is left for
      the deadline is a request that never started. Once progress has been
      seen the deadline stops applying, permanently. Time in the scheduler's
      queue does not count: the deadline is then set ``first_frame_budget``
      seconds ahead again (by default what was left of it at the start).
    * ``wall_cap`` — a hard wall-clock ceiling (:class:`_WallCap`) for a
      dispatch whose caller cannot survive an unbounded wait (the SYNCHRONOUS
      lane: it blocks the parent's turn, so "no timeout" would mean "no steer,
      no park, no progress signal" for as long as the worker runs), or for a
      worker the subscription loop guard covers. The loop guard's limit is
      re-read while waiting, so a changed setting reaches this worker.

    The wait is observed in :data:`WAIT_SLICE_SECONDS` slices so the provider's
    circuit breaker can be re-read between them — a worker whose provider is
    already refusing every request fails fast instead of retrying forever. Both
    deadlines are checked on the same cadence, so their resolution is one slice.

    The breaker is in-process state: a worker turn claimed by ANOTHER runner
    trips THAT runner's breaker, which is invisible here, so such a worker only
    settles when it goes idle.
    """
    from app.core import turn_manager

    loop = asyncio.get_event_loop()
    if first_frame_deadline is None:
        first_frame_budget = None
    elif first_frame_budget is None:
        first_frame_budget = max(0.0, first_frame_deadline - loop.time())
    waiter = asyncio.ensure_future(
        turn_manager.wait_session_idle(worker_session_id, timeout=float("inf"))
    )
    observation: Optional[asyncio.Task] = None
    observation_expired = False
    move = (
        asyncio.ensure_future(wall_cap.move_requested.wait())
        if wall_cap is not None and wall_cap.move_requested is not None else None
    )
    ends = {waiter} if move is None else {waiter, move}
    try:
        while True:
            now = loop.time()
            if wall_cap is not None:
                await wall_cap.refresh(now)
            hard_deadline = wall_cap.deadline() if wall_cap is not None else None
            now = loop.time()
            if hard_deadline is not None and now >= hard_deadline:
                return WAIT_DEADLINE
            if waiter.done():
                waiter.result()
                return None
            if move is not None and move.done():
                if wall_cap is not None:
                    wall_cap.first_frame_deadline = first_frame_deadline
                return WAIT_MOVE
            if provider_id and rate_limit_breaker.is_tripped(provider_id):
                return WAIT_RATE_LIMITED
            # Keep at most ONE observation in flight. A slow read/notice cannot
            # stall liveness checks, create a backlog, or grant a stale exemption.
            if observation is not None and observation_expired and observation.done():
                with contextlib.suppress(Exception):
                    observation.result()
                observation = None
            if observation is None and (first_frame_budget is not None or feed is not None):
                observation = asyncio.create_task(_observe_worker_queue(worker_session_id, feed))
                observation_expired = False
            wait_seconds = WAIT_SLICE_SECONDS
            if hard_deadline is not None:
                wait_seconds = min(wait_seconds, hard_deadline - now)
            slice_end = now + wait_seconds
            queued = False
            watched = set(ends)
            if observation is not None and not observation_expired:
                watched.add(observation)
            done, _pending = await asyncio.wait(
                watched, timeout=wait_seconds, return_when=asyncio.FIRST_COMPLETED,
            )
            if observation is not None and not observation_expired:
                if observation in done:
                    try:
                        observed = observation.result()
                        queued = observed and loop.time() <= slice_end
                    except Exception:  # noqa: BLE001 — unknown is NOT an exemption
                        pass
                    observation = None
                else:
                    observation_expired = True
            if queued and first_frame_budget is not None:
                first_frame_deadline = loop.time() + first_frame_budget
            # A quick observation must not spin; retain the original idle/breaker
            # cadence and race idle completion against the remaining slice.
            if not ends & done:
                await asyncio.wait(ends, timeout=max(0.0, slice_end - loop.time()),
                                   return_when=asyncio.FIRST_COMPLETED)
            if hard_deadline is not None and loop.time() >= hard_deadline:
                return WAIT_DEADLINE
            if waiter.done():
                # Surface any exception the wait raised — notably the
                # CancelledError when the parent turn is cancelled, which MUST
                # propagate so the worker is stopped rather than stranded. The
                # idle bool itself carries no verdict (no timeout).
                waiter.result()
                return None
            # No provider binding (delegated Claude-leg worker) -> no breaker
            # to consult; the CLI's own backoff handles subscription limits.
            if provider_id and rate_limit_breaker.is_tripped(provider_id):
                return WAIT_RATE_LIMITED
            now = loop.time()
            if (
                first_frame_deadline is not None
                and not queued
                and now >= first_frame_deadline
                and not await _worker_showed_progress(feed)
            ):
                return WAIT_NO_FIRST_FRAME
            if hard_deadline is not None and now >= hard_deadline:
                return WAIT_DEADLINE
    finally:
        if move is not None:
            move.cancel()
        if observation is not None:
            observation.cancel()
            with contextlib.suppress(BaseException):
                await observation
        if not waiter.done():
            waiter.cancel()
            with contextlib.suppress(BaseException):
                await waiter


def _feed_shows_progress(feed: Any) -> bool:
    return bool(
        int(getattr(feed, "frames_forwarded", 0) or 0)
        or int(getattr(feed, "provider_progress", 0) or 0)
    )


async def _worker_showed_progress(feed: Any) -> bool:
    """Whether the worker has done anything the first-frame watchdog must honour.

    The feed polls on its own cadence, so a verdict taken from its counters
    alone can miss rows written since its last tick. Before answering "no",
    drain it once: rows already in the worker's log count, and any text or tool
    rows among them are forwarded as they would be on the next tick.
    """
    if _feed_shows_progress(feed):
        return True
    drain = getattr(feed, "drain", None)
    if drain is None:
        return False
    try:
        await drain()
    except Exception:  # noqa: BLE001 — a failed catch-up read keeps the verdict
        logger.debug("ProviderAgent: watchdog catch-up drain failed", exc_info=True)
    return _feed_shows_progress(feed)


#: How long to wait between re-reads while a worker sits PARKED on background
#: work of its own. Long enough that a worker parked on a half-hour CI run costs
#: two cheap indexed reads a minute, short enough that its wake is noticed.
PARK_RECHECK_SECONDS = 5.0


async def _drained_work_left_a_wake(worker_session_id: str) -> bool:
    """True when a queued or running turn exists after a drain emptied.

    The drain's idle read can land just before the finishing work queues its
    wake; that wake, not the turn read earlier, is the worker's report. An
    unreadable state answers False (settle as before). Never raises.
    """
    try:
        from app.db import turns as turns_db

        return bool(await asyncio.to_thread(turns_db.session_has_unsettled_turns, worker_session_id))
    except Exception:  # noqa: BLE001
        logger.debug("ProviderAgent: post-drain wake check failed for %s",
                     worker_session_id, exc_info=True)
        return False


def _worker_still_working(worker_session_id: str) -> bool:
    """True when a worker that LOOKS idle has not actually finished.

    A parked turn releases its run lease and its live-turn slot, so a worker that
    ended its turn to wait on its OWN background work (say, a CI run) reads as
    an idle session. ``_await_worker_idle`` returns on it, and the outcome
    reader treats ``turn.parked`` as a clean, empty end, so without this check
    the dispatch would book the worker ``completed`` with a half-written report.

    A park is not an ending. It is an ending only once the work being waited on
    is gone: either the worker unparks and finishes for real, or its background
    tasks drain and the park is stranded, in which case there is nothing left to
    wait for and the caller settles on what it has.

    A parked turn with live work OR a Monitor's unpublished completion is
    still working. So is a wake queued/running since ``_await_worker_idle``
    returned. Unknown or genuinely stranded parks still answer "finished";
    a wait that never ends is worse than the settle it replaces.

    "Latest" skips the rows of messages steered into the worker's turn: each
    settles its own queue row ``completed`` the moment it is delivered, so it is
    newer than the turn that read it and later parked, and is not that turn.

    Blocking (two indexed reads) — call it off the loop. Transient DB failures
    propagate to the dispatch poll for retry; other unreadable states retain
    the legacy "not working" fallback.
    """
    try:
        from app.db import turns as turns_db

        row = turns_db.get_latest_run_turn(worker_session_id)
    except DB_POLL_ERRORS:
        raise  # Unknown is not finished; the dispatch loop will retry.
    except Exception:  # noqa: BLE001 — an unreadable row settles the dispatch
        logger.debug(
            "ProviderAgent: park probe failed for worker %s",
            worker_session_id, exc_info=True,
        )
        return False
    if (row or {}).get("state") in ("queued", "running", "interrupting", "draining"):
        # The wake may have been published since _await_worker_idle returned.
        return True
    if (row or {}).get("state") != "parked":
        return False
    if _active_worker_background_work(worker_session_id):
        return True
    # A Monitor watcher records its terminal status BEFORE it awaits the
    # scheduler's durable wake write. In that gap the turn is idle and the
    # registry has no running work, but its parking remark is not a report.
    # Once the wake is published, wait for that queued/running turn as well.
    # The gap is bounded (PENDING_WAKE_LIMIT_SECONDS): a wake write that
    # failed never arrives, and _lost_monitor_wakes then reports it.
    try:
        if turns_db.session_has_unsettled_turns(worker_session_id):
            return True
        pending = _unpublished_monitor_wakes(worker_session_id, row)
        if pending:
            # Do not hide lost wakes by converting their park to completed:
            # _lost_monitor_wakes must still diagnose them after the grace.
            return any(age < PENDING_WAKE_LIMIT_SECONDS for age in pending.values())
        if row.get("id") and (row.get("payload") or {}).get("task_ids"):
            # A delivered mid-turn completion may leave an old parked row
            # behind. With no live work or unpublished wake, there is nothing
            # left to await. Repair the row before the ordinary dispatch tail
            # reads its report, completes the task and notifies the parent.
            # A continuation reuses the turn id and may already have parked
            # AGAIN before recovery acquires admission. Compare the observed
            # run/park timestamp atomically, and recheck work under that lock.
            repaired = turns_db.settle_parked_turns(
                worker_session_id, turn_ids=[row["id"]], only_if_idle=True,
                observed_park=row,
                can_settle=lambda: not _active_worker_background_work(worker_session_id),
            )
            if not repaired:
                return True  # Changed while probing: retry, never drain/kill it.
            return bool(_active_worker_background_work(worker_session_id)
                        or turns_db.session_has_unsettled_turns(worker_session_id))
        return False
    except DB_POLL_ERRORS:
        raise
    except Exception:
        logger.debug("ProviderAgent: pending Monitor wake probe failed for %s", worker_session_id, exc_info=True)
        return False


#: How long a finished Monitor's wake may stay unpublished before a parked
#: worker is no longer treated as working. The write normally takes
#: milliseconds; past this it failed, and nothing will wake the worker.
PENDING_WAKE_LIMIT_SECONDS = 120.0


def _unpublished_monitor_wakes(
    worker_session_id: str, row: Optional[Mapping[str, Any]]
) -> Dict[str, float]:
    """``{task_id: seconds since its end}`` for the parked turn's finished
    Monitors whose wake is not written yet. Empty for a user-stopped worker
    (its wakes are suppressed on purpose). Raises on a registry error."""
    from app.core.task_registry import task_registry

    if task_registry.is_user_stopped(worker_session_id):
        return {}
    return task_registry.unpublished_monitor_wakes(
        worker_session_id, list(((row or {}).get("payload") or {}).get("task_ids") or []),
    )


def _lost_monitor_wakes(worker_session_id: str) -> List[str]:
    """Monitors of a still-parked worker whose wake did not arrive in time.

    Non-empty only when the latest turn is parked, nothing is queued or
    running, no background work is live, and a finished Monitor's wake has
    been unpublished for :data:`PENDING_WAKE_LIMIT_SECONDS`. The worker's
    last text is then a parking remark the worker never followed up, so the
    dispatch must fail rather than book it as the report. Blocking; never
    raises (an unreadable state answers "none lost").
    """
    try:
        from app.db import turns as turns_db

        row = turns_db.get_latest_run_turn(worker_session_id)
        if (row or {}).get("state") != "parked":
            return []
        if _active_worker_background_work(worker_session_id):
            return []
        if turns_db.session_has_unsettled_turns(worker_session_id):
            return []
        pending = _unpublished_monitor_wakes(worker_session_id, row)
        return sorted(tid for tid, age in pending.items() if age >= PENDING_WAKE_LIMIT_SECONDS)
    except Exception:  # noqa: BLE001
        logger.debug("ProviderAgent: lost Monitor wake probe failed for %s", worker_session_id, exc_info=True)
        return []


def lost_wake_error(worker_session_id: str, task_ids: List[str]) -> str:
    """The failure text for a worker whose Monitor's completion never reached it.

    Names the worker session: a Monitor id resolves only inside it. Lists at
    most four Monitors and counts the rest."""
    tasks = ", ".join(f"Monitor {tid}" for tid in task_ids[:4])
    if len(task_ids) > 4:
        tasks += f" and {len(task_ids) - 4} more"
    noun = "command" if len(task_ids) == 1 else "commands"
    return (
        f"The background {noun} of worker session {worker_session_id} ({tasks}) "
        "finished, but the completion could not be delivered to the worker, so "
        "the worker never read the result. Its last message is a note it wrote "
        "while waiting, not a report. A late completion will not wake it, so it "
        "will not continue on its own. Re-dispatch it, or read the result in the "
        f"transcript of session {worker_session_id} (the Monitor ids work only "
        "inside that session)."
    )


def suppress_lost_wakes(worker_session_id: str, task_ids: List[str]) -> None:
    """Make sure a lost Monitor wake can no longer run a turn.

    The parent is told the worker failed, so a wake that arrives late must not
    run a turn nobody reads (and that may duplicate a re-dispatch). Each wake
    is suppressed: a terminal frame still to come is dropped at the scheduler's
    entry, a write already in flight is removed by its post-write fence, and a
    wake queued in the instant before the latch is discarded here, as a
    per-task Stop does. Sync, on the caller's thread: held peer messages a
    discarded wake carried re-arm their timer only on the loop (off it they
    wait for the boot rehydrate). Never raises.
    """
    try:
        from app.core import turn_scheduler
        from app.core.task_registry import task_registry

        for task_id in task_ids:
            task_registry.suppress_wake(worker_session_id, task_id)
        turn_scheduler.discard_queued_task_wakes(worker_session_id, list(task_ids))
    except Exception:  # noqa: BLE001 — the failure verdict stands either way
        logger.warning(
            "ProviderAgent: could not suppress lost wakes %s of worker %s",
            task_ids, worker_session_id, exc_info=True,
        )


async def _retire_lost_wakes(worker_session_id: str, task_ids: List[str]) -> None:
    """Suppress a given-up worker's lost wakes and settle its park.

    Without the settle the worker would stay parked until the park watchdog
    (about an hour), or until a restart with the watchdog off. The settle is
    the one a per-task Stop uses; with every lost wake suppressed nothing is
    pending any more. Never raises.
    """
    suppress_lost_wakes(worker_session_id, task_ids)
    from app.core.turn_finalize import settle_stopped_monitor_parks

    await settle_stopped_monitor_parks(worker_session_id)


def _worker_deadlines(
    background: bool,
    first_frame_seconds: Optional[float],
    max_wall_seconds: Optional[float],
    provider_id: Optional[str] = None,
    origin: Optional[str] = None,
) -> Tuple[float, float, bool]:
    """``(first_frame_seconds, max_wall_seconds, loop_guarded)`` for one
    dispatch; 0 = off.

    ``None`` means "take the configured default", which differs by lane: BOTH
    lanes get the first-frame watchdog (a worker that never connects is dead in
    either), but only the SYNCHRONOUS lane gets a hard wall-clock cap, because
    only it is holding a parent turn hostage while it waits. A background
    parent has parked and can be woken; a sync parent can do nothing at all.

    Exception: when the lane default would leave it uncapped, a worker the
    subscription loop guard covers (``loop_guard.covers_worker``: on the Claude
    CLI, and ``origin`` — what started its chain of work — is unattended) gets
    the guard's per-worker limit (60 minutes unless changed in Settings), so one
    looping automation worker cannot spend a plan all night. ``loop_guarded``
    is then True, and the limit is re-read while the worker runs
    (:class:`_WallCap`). A worker a person's turn started is never capped here.
    """
    from app.core.config import settings

    if first_frame_seconds is None:
        first_frame_seconds = float(
            getattr(settings, "task_worker_first_frame_seconds", 90.0) or 0.0
        )
    if max_wall_seconds is None:
        max_wall_seconds = (
            0.0
            if background
            else float(getattr(settings, "task_worker_sync_max_seconds", 0.0) or 0.0)
        )
    max_wall_seconds = max(0.0, float(max_wall_seconds))
    loop_guarded = False
    if max_wall_seconds == 0.0:
        try:
            from app.core import loop_guard

            loop_guarded = loop_guard.covers_worker(provider_id, origin)
            if loop_guarded:
                max_wall_seconds = loop_guard.worker_max_seconds(provider_id, origin)
        except Exception:  # noqa: BLE001 — a settings hiccup keeps the lane default
            logger.warning("Loop guard worker cap unavailable", exc_info=True)
    return max(0.0, float(first_frame_seconds)), max_wall_seconds, loop_guarded


#: How often a worker the loop guard covers re-reads its time limit, so a limit
#: changed in Settings reaches workers already running.
LOOP_GUARD_RECHECK_SECONDS = 30.0


class _WallCap:
    """One dispatch's hard wall-clock ceiling, measured from ``started``.

    The lane's cap (the synchronous one, or an explicit ``max_wall_seconds``)
    is fixed at dispatch. A worker the loop guard covers (``loop_guarded``)
    re-reads the guard's per-worker limit every
    :data:`LOOP_GUARD_RECHECK_SECONDS`: lowering it stops a worker already past
    the new value, and raising or switching it off spares one.
    """

    def __init__(
        self,
        started: float,
        seconds: float,
        *,
        provider_id: Optional[str] = None,
        origin: Optional[str] = None,
        loop_guarded: bool = False,
    ) -> None:
        self.started = started
        self.seconds = seconds
        self.provider_id = provider_id
        self.origin = origin
        self.loop_guarded = loop_guarded
        #: Set when the user asks for this wait to move to the background
        #: (``SyncHandoff``); None on a wait that cannot move.
        self.move_requested: Optional[asyncio.Event] = None
        #: Where the first-frame deadline stood when that wait ended to move.
        self.first_frame_deadline: Optional[float] = None
        self._checked = started

    def deadline(self) -> Optional[float]:
        return self.started + self.seconds if self.seconds > 0 else None

    async def refresh(self, now: float) -> None:
        if not self.loop_guarded or now - self._checked < LOOP_GUARD_RECHECK_SECONDS:
            return
        self._checked = now
        try:
            from app.core import loop_guard

            self.seconds = await asyncio.to_thread(
                loop_guard.worker_max_seconds, self.provider_id, self.origin
            )
        except Exception:  # noqa: BLE001 — keep the last value on a settings hiccup
            logger.warning("Loop guard worker cap re-read failed", exc_info=True)

    def error(self, worker_session_id: str) -> str:
        if self.loop_guarded:
            from app.core import loop_guard

            return loop_guard.worker_cap_error(worker_session_id, self.seconds, self.origin)
        return _hard_deadline_error(worker_session_id, self.seconds)


class SyncHandoff:
    """Moves a live synchronous Task dispatch to the background at its cap.

    ``task_dispatch`` runs a sync Task's dispatch as its own asyncio task and
    hands :func:`dispatch_worker` one of these. When the sync wall cap expires
    and the worker has shown progress (a forwarded frame or provider progress),
    the dispatch is not stopped. It carries on as a background dispatch of the
    same worker session and task id: the launch key is armed on the owner's
    notification lanes, the supervisor record is marked background (so the
    parent's turn end spares it), and its terminal reaches the parent once,
    as a normal background task notification.

    The move happens inside the dispatch's own coroutine, between two waits, so
    a worker that finishes at the same moment either completes in the
    foreground (no move, report inline) or completes after the move (one
    background notification), never both. ``on_move`` runs first, then
    :meth:`future` resolves with the worker session id: the caller must check
    :attr:`moved` before it reads the dispatch's own result.

    A worker with no progress at the cap is dead or stuck: it keeps today's
    stop-and-fail result and nothing is moved. "Progress" is any progress
    ever seen, so a worker that streamed once and then hung does move; from
    there it is bounded like any background worker (fluid's stream and turn
    watchdogs, the park watchdog's settle), not by the sync cap. Nor does it
    move when the background lane's own limit (the loop guard's) is already
    spent: it is stopped with that limit's result instead.

    :meth:`request` asks for the same move before the cap: "Send now" cuts the
    step that waits on this worker, and moving keeps its work. It needs no
    progress, and any limit on a worker that has shown none still applies.
    """

    def __init__(self, on_move: Optional[Callable[[str], None]] = None) -> None:
        self.on_move = on_move
        #: The moved worker's session id; None until the move.
        self.worker_session_id: Optional[str] = None
        #: The attempt's remaining sync budget when it moved (logging only;
        #: the parent is told the configured cap).
        self.seconds: float = 0.0
        #: Set by :meth:`request`.
        self.requested = asyncio.Event()
        self._future: Optional[asyncio.Future] = None

    def request(self) -> None:
        self.requested.set()

    @property
    def moved(self) -> bool:
        return self.worker_session_id is not None

    def future(self) -> asyncio.Future:
        if self._future is None:
            self._future = asyncio.get_event_loop().create_future()
        return self._future

    def move(self, worker_session_id: str, seconds: float) -> None:
        self.worker_session_id = worker_session_id
        self.seconds = seconds
        if self.on_move is not None:
            try:
                self.on_move(worker_session_id)
            except Exception:  # noqa: BLE001 — the move itself already happened
                logger.exception(
                    "ProviderAgent: sync hand-off bookkeeping failed for %s",
                    worker_session_id,
                )
        future = self.future()
        if not future.done():
            future.set_result(worker_session_id)


def _no_first_frame_error(worker_session_id: str, seconds: float) -> str:
    """The failure text for a worker that produced no parent-visible frame.

    Worded so :func:`_failure_summary` — which prefixes ``"worker failed to
    start"`` on ordinary zero-progress failures — reads as one sentence on the
    registry row. The request's provider-side state is deliberately left
    unknown; this error is what makes the watchdog non-retryable.
    """
    return (
        f"The worker forwarded no output within {seconds:.0f}s; its provider "
        "request state is unknown after the watchdog interrupt. Its session is "
        f"{worker_session_id}."
    )


def _hard_deadline_error(worker_session_id: str, seconds: float) -> str:
    """The failure text for a synchronous worker stopped at its wall-clock cap.

    Only a worker that showed no progress by then reaches this on the Task
    path (a live one moves to the background, see :class:`SyncHandoff`). It
    has been stopped, so the text never suggests that it is still running.
    """
    return (
        f"The worker did not finish within the {seconds:.0f}s cap for a "
        "synchronous Task and showed no progress, so it was stopped. Its "
        f"partial transcript is in session {worker_session_id}."
    )


async def _stop_wedged_worker(worker_session_id: str) -> None:
    """Interrupt a worker the watchdog just gave up on.

    Deliberately NOT the supervisor's teardown: teardown latches ``torn_down``,
    which makes ``dispatch_worker``'s ``finally`` skip the registry completion
    and the caller wake — and a watchdog verdict is precisely the case where
    the parent MUST be told with a clear no-output summary. So this only stops
    the turn and lets the normal failure path do the reporting. Never raises.
    """
    from app.core import turn_manager

    try:
        await turn_manager.interrupt_async(worker_session_id, "stop")
    except Exception:  # noqa: BLE001 — the failure verdict stands either way
        logger.debug(
            "ProviderAgent: could not interrupt wedged worker %s",
            worker_session_id, exc_info=True,
        )


def _active_worker_background_work(worker_session_id: str) -> List[Dict[str, Any]]:
    """The worker's own still-running background tasks (Monitors, children).

    In-memory registry read; never raises (an unreadable registry answers
    "nothing outstanding", which is the pre-existing behaviour).
    """
    try:
        from app.core.task_registry import task_registry

        active = [record for record in task_registry.get_active(worker_session_id) or []
                  if not task_registry.is_serving_monitor(worker_session_id, _work_task_id(record))]
    except Exception:  # noqa: BLE001
        logger.debug(
            "ProviderAgent: background-work probe failed for worker %s",
            worker_session_id, exc_info=True,
        )
        active = []
    # Read from worker threads too (the park probe): copy in one C-level step.
    pending = list(_PENDING_RETRIES.get(worker_session_id, {}).values())
    return active + [dict(record) for record in pending]


#: ``{owner session: {failed attempt id: record}}`` for child Task dispatches
#: waiting out a re-dispatch (start failure or short rate limit). In that gap
#: the failed attempt's row is terminal and the retry's row does not exist
#: yet, so without this a dispatching WORKER that parked on the child reads as
#: stranded and is booked ``completed`` on its parking remark, and the retry
#: then finds its checkout gone. In-memory like the registry rows it stands in
#: for: a restart ends the retry loop too.
_PENDING_RETRIES: Dict[str, Dict[str, Dict[str, Any]]] = {}


def hold_pending_retry(owner_session_id: str, worker_session_id: str, label: Optional[str]) -> None:
    """Count a child's pending re-dispatch as the owner's live background work."""
    if not owner_session_id or not worker_session_id:
        return
    _PENDING_RETRIES.setdefault(owner_session_id, {})[worker_session_id] = {
        "id": worker_session_id,
        "kind": "agent",
        "status": "running",
        "subject": f"{label or 'Task worker'} (re-dispatch pending)",
        "pending_retry": True,
    }


def release_pending_retry(owner_session_id: str, worker_session_id: str) -> None:
    """Drop :func:`hold_pending_retry`'s record. Never raises."""
    held = _PENDING_RETRIES.get(owner_session_id)
    if held is None:
        return
    held.pop(worker_session_id, None)
    if not held:
        _PENDING_RETRIES.pop(owner_session_id, None)


def _work_task_id(record: Mapping[str, Any]) -> Optional[str]:
    """The task id off a registry record in EITHER shape.

    ``get_active`` hands back the camelCase WIRE dict (``id``/``subject``), not
    the internal record — reading ``task_id`` there is how the first cut of
    this reported "Monitor ?".
    """
    value = record.get("id") or record.get("task_id")
    return str(value) if value else None


def _describe_background_work(records: List[Dict[str, Any]]) -> str:
    """A short "Monitor abc123 (npm test)" list for a failure message."""
    parts = []
    for record in records[:4]:
        kind = "Monitor" if record.get("kind") == "shell" else "worker"
        title = " ".join(
            str(record.get("subject") or record.get("title") or "").split()
        )[:60]
        tid = _work_task_id(record) or "?"
        parts.append(f"{kind} {tid}" + (f" ({title})" if title else ""))
    if len(records) > 4:
        parts.append(f"and {len(records) - 4} more")
    return ", ".join(parts)


def _background_settle_seconds() -> float:
    """Configured drain grace for a finished worker's own background work."""
    try:
        from app.core.config import settings

        return max(
            0.0,
            float(
                getattr(settings, "task_worker_background_settle_seconds", 0.0) or 0.0
            ),
        )
    except Exception:  # noqa: BLE001 — a missing setting must not fail a worker
        return 0.0


async def _force_settle_background_work(
    worker_session_id: str, records: List[Dict[str, Any]]
) -> None:
    """Retire a dead worker's abandoned Monitor rows.

    Nothing else ever will: a Monitor record is scoped to the session that made
    it (``TaskGet`` resolves against the CALLER's session), so once its worker
    is gone the row can only sit "running" forever, keeping the session's
    background-work predicates true. Child WORKER rows are left alone — their
    own dispatch owns them and completes them properly. Never raises.
    """
    try:
        from app.core.task_registry import task_registry

        for record in records:
            task_id = _work_task_id(record)
            if (record.get("kind") != "shell" or not task_id
                    or task_registry.is_serving_monitor(worker_session_id, task_id)):
                continue
            # The stop primitive kills and reaps the owned process tree before
            # recording its outcome. A registry-only transition strands it.
            from app.mcp.builtin_tools import _background_tasks, stop_background_shell_task

            tracked = _background_tasks.get(task_id)
            if tracked is not None and tracked.session_id != worker_session_id:
                logger.warning("Refusing to stop shell %s owned by another session", task_id)
                continue
            try:
                result = await stop_background_shell_task(
                    task_id, session_id=worker_session_id,
                    reason="worker_abandoned",
                    summary=(
                        "Abandoned: the worker that started it ended first, so "
                        "nothing can read its result."
                    ),
                )
            except Exception:
                logger.warning("Could not stop abandoned shell %s", task_id, exc_info=True)
                continue
            if result is None or result.get("running"):
                logger.warning("Worker %s could not stop abandoned shell %s: %s",
                               worker_session_id, task_id, result)
    except Exception:  # noqa: BLE001 — bookkeeping, never fatal
        logger.debug(
            "ProviderAgent: force-settle of worker %s background work failed",
            worker_session_id, exc_info=True,
        )


def _outstanding_work_error(
    worker_session_id: str, records: List[Dict[str, Any]]
) -> str:
    """The failure text for a worker that ended with its own work still live."""
    return (
        "worker ended with background work outstanding: "
        f"{_describe_background_work(records)}. Its final message is an interim "
        "note, not a result, and nothing can reach that work now — a worker has "
        "no wake seam. Re-dispatch with the work done inside the turn. Its "
        f"transcript is in session {worker_session_id}."
    )


def _settle_owner_row(
    owner_session_id: str,
    worker_session_id: str,
    launch_key: str,
    status: str,
    summary: Optional[str],
    *,
    report_path: Optional[str] = None,
    report_chars: Optional[int] = None,
    notify: bool = True,
    wake_owner: bool = True,
) -> None:
    """Terminate the OWNER's copy of a nested worker's registry row.

    The owner's row is what arms its park gate and its wake. Leaving it
    "running" would park the dispatching worker forever on a child that is
    already gone. Never raises: this is bookkeeping beside an outcome that is
    already decided.

    The owner's launch id is what lets the failure WAKE the owner: both
    terminal lanes (the registry chip and ``turn_scheduler.on_task_terminal``)
    admit a task only through ``is_own_background_task``, and the scheduler
    lane runs later, off this call. So a failed worker keeps its launch id
    whenever its owner row exists, exactly like a completed one: that row is
    now terminal and carries the same key, which already resolves the launch
    for the park gate. Discarding it here (as this used to on every failure)
    turned each failed nested worker's wake into "not the parent's background
    work" and left its owner parked with no news.

    The id is still dropped when no owner row exists (registry cleared
    mid-flight: nothing would ever resolve it) and when ``wake_owner`` is
    False, the deliberate teardowns (stop-all, parent turn end) whose wakes
    stay suppressed.
    """
    from app.core.task_registry import task_registry

    try:
        task_registry.complete_task(
            owner_session_id,
            worker_session_id,
            status,
            summary=summary,
            report_path=report_path,
            report_chars=report_chars,
            notify=notify,
        )
    except Exception:  # noqa: BLE001
        logger.exception(
            "ProviderAgent: owner registry completion failed for worker %s",
            worker_session_id,
        )
    if status not in _REGISTRY_FAILURE_STATUSES:
        return
    if wake_owner and task_registry.get_task_tool_use_id(
        owner_session_id, worker_session_id
    ) == launch_key:
        return  # terminal row resolves the launch; the wake still needs it
    try:
        task_registry.discard_background_launch(owner_session_id, launch_key)
    except Exception:  # noqa: BLE001
        logger.debug(
            "ProviderAgent: owner park-gate purge failed for worker %s",
            worker_session_id, exc_info=True,
        )


def _torn_down_error(reason: Optional[str], worker_session_id: str) -> str:
    """The failure message for a worker the supervisor killed underneath us."""
    from app.core import provider_agent_supervisor as sup

    if reason == sup.STOP_ALL_REASON:
        head = "The worker was stopped (stop-all) before it finished."
    elif reason == sup.TURN_END_REASON:
        head = "The worker was torn down at parent turn end before it finished."
    elif reason == sup.RATE_LIMITED_REASON:
        head = (
            "The worker was stopped because its provider is rate limited "
            "(circuit breaker open)."
        )
    else:
        head = "The worker was stopped before it finished."
    return f"{head} Its partial transcript is in session {worker_session_id}."


def _stopped_before_start(worker_session_id: str, turn_id: Optional[str]) -> bool:
    """Whether a Stop or a removed queue chip cancelled this worker's start.

    Blocking (a turns read): run off the loop. An unreadable row is not a stop,
    so the fail-closed no-terminal-event verdict still applies.
    """
    from app.core.task_registry import task_registry

    if task_registry.is_user_stopped(worker_session_id):
        return True
    if not turn_id:
        return False
    try:
        from app.db import turns as turns_db

        row = turns_db.get_turn(turn_id)
    except Exception:  # noqa: BLE001 — unknown is not a stop
        logger.debug("ProviderAgent: turns read failed for %s", worker_session_id, exc_info=True)
        return False
    return bool(row) and row.get("state") == "aborted" and (
        row.get("stop_reason") == "removed_from_queue"
    )


def _no_terminal_event_error(worker_session_id: str, turn_id: Optional[str]) -> str:
    """The failure message for a worker that left NO terminal turn event.

    Fail-closed (this is the point): an empty event log must not derive a clean
    empty success, or a worker whose turn never ran — never claimed, killed
    before recording, or writing to a log this process cannot read — would
    report back to the parent as if it had done the job. The durable ``turns``
    row is the second opinion; when even that is unreadable the outcome is
    still a failure, just a less specific one.

    A turn aborted because its events could not be written says so: the parent
    should resume that worker, not treat the task itself as having failed.
    """
    detail = ""
    stop_reason = None
    if turn_id:
        try:
            from app.db import turns as turns_db

            row = turns_db.get_turn(turn_id)
            if row is not None:
                stop_reason = row.get("stop_reason")
                parts = [f"turn state={row.get('state')}"]
                if row.get("stop_reason"):
                    parts.append(f"stop_reason={row.get('stop_reason')}")
                if row.get("error"):
                    parts.append(f"error={row.get('error')}")
                detail = f" ({', '.join(parts)})"
        except Exception:  # noqa: BLE001 — the failure verdict stands regardless
            logger.debug(
                "ProviderAgent: turns row read failed for worker %s",
                worker_session_id, exc_info=True,
            )
    if stop_reason == "recording_failed":
        return (
            "A database write failure aborted the worker's turn: its events could "
            f"not be saved, so it produced no terminal turn event{detail} and its "
            "result cannot be trusted. The failure is in the app's database, not "
            "the worker's task. Its transcript and uncommitted edits are kept, "
            "though its last step may be missing from the transcript, so it can be "
            f"resumed with SendMessage. Its session is {worker_session_id}."
        )
    return (
        f"The worker produced no terminal turn event{detail}, so its result "
        f"cannot be trusted. Its session is {worker_session_id}."
    )


# ---------------------------------------------------------------------------
# Provider rate-limit refusals at worker connect
# ---------------------------------------------------------------------------

#: The provider's own "come back in N" hint, in the two shapes that reach us:
#: the sentence OpenAI puts in a 429 body ("Please try again in 1.049s",
#: "...in 980ms") and the ``retry-after`` header a provider SDK stringifies
#: into the same error repr. Seconds is the unit both are normalized to.
_RETRY_AFTER_SENTENCE_RE = re.compile(
    r"try\s+again\s+in\s+([0-9]+(?:\.[0-9]+)?)\s*(ms|s|sec|secs|seconds?)\b",
    re.IGNORECASE,
)
_RETRY_AFTER_HEADER_RE = re.compile(
    r"['\"]?retry[-_]after['\"]?\s*[:=]\s*['\"]?([0-9]+(?:\.[0-9]+)?)",
    re.IGNORECASE,
)

#: Substrings that identify a capacity refusal rather than a broken request.
#: Deliberately narrow — a mis-classification here would retry a worker whose
#: brief is the problem, which is how a bad dispatch becomes four bad
#: dispatches.
_RATE_LIMIT_MARKERS = (
    "rate limit",
    "rate_limit",
    "ratelimit",
    "too many requests",
    "tokens per min",
    " tpm",
    "(tpm)",
    "quota exceeded",
    "over capacity",
    "overloaded",
)

#: The HTTP status, as its own token. A bare ``"429"`` substring is NOT safe
#: here: every failure message carries the worker's session id, and a UUID
#: containing ``-429c-`` made a first-frame timeout read as a rate limit.
_HTTP_429_RE = re.compile(r"(?<![0-9A-Za-z])429(?![0-9A-Za-z])")


def looks_rate_limited(text: Optional[str]) -> bool:
    """True when ``text`` reads as a provider CAPACITY refusal.

    A capacity refusal is the one failure a re-dispatch reliably fixes: the
    brief is fine, the org's token window was simply full. Everything else —
    a bad model id, a missing credential, a rejected prompt — comes back
    identical however many times it is retried.
    """
    if not text:
        return False
    lowered = text.lower()
    if any(marker in lowered for marker in _RATE_LIMIT_MARKERS):
        return True
    return bool(_HTTP_429_RE.search(lowered))


def looks_usage_limited(text: Optional[str]) -> bool:
    """True when ``text`` says a provider USAGE limit stopped the worker.

    A spent session, 5-hour, weekly or plan allowance ("You've hit your
    session limit · resets 11:10pm", "Usage limit reached: ...") is not a
    capacity refusal: no re-dispatch clears it before the reset, so it is
    never retried. Checked before :func:`looks_rate_limited`, which also
    matches it (it carries a 429).
    """
    if not text:
        return False
    from fluid.providers._retry import is_usage_limit_text

    return is_usage_limit_text(text)


def rate_limit_retry_after(text: Optional[str]) -> Optional[float]:
    """Seconds the provider asked us to wait, or ``None``.

    ``None`` means "this is not a reschedulable capacity refusal" — either the
    text is not a rate limit at all, or it carries no usable hint, in which
    case guessing an interval is worse than reporting the failure. A parsed
    value is clamped to a sane band: providers have asked for ``980ms`` (too
    short to be worth a round trip on its own — the CALLER's backoff widens it)
    and, rarely, for hours (which is not a retry, it is an outage).
    """
    if not looks_rate_limited(text):
        return None
    assert text is not None
    match = _RETRY_AFTER_SENTENCE_RE.search(text)
    if match:
        value = float(match.group(1))
        if match.group(2).lower() == "ms":
            value /= 1000.0
    else:
        header = _RETRY_AFTER_HEADER_RE.search(text)
        if not header:
            return None
        value = float(header.group(1))
    if value <= 0 or value > 600.0:
        return None
    return value


def terminal_limit_signal(payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The typed refusal fields a terminal turn payload carries.

    ``api_error_status`` (the HTTP status the provider refused with) plus
    ``retry_after_seconds``/``retry_at`` when its Retry-After was longer than
    the client waits (``app.core.provider.events.RETRY_FIELDS``), and for a 429
    ``usage_limit``, whether it is a spent allowance. These, never the error
    text, decide whether a refused worker may be re-dispatched and when: a
    provider body that merely mentions a wait or a limit changes nothing.
    """
    from app.core.provider.events import retry_fields

    payload = payload if isinstance(payload, dict) else {}
    out: Dict[str, Any] = dict(retry_fields(payload))
    status = payload.get("api_error_status")
    if isinstance(status, int) and not isinstance(status, bool):
        out["api_error_status"] = status
    elif isinstance(status, str) and status.strip().isdigit():
        out["api_error_status"] = int(status.strip())
    return out


def typed_limit_kind(
    limit: Optional[Dict[str, Any]], text: Optional[str] = None,
) -> Optional[str]:
    """How a typed refusal (:func:`terminal_limit_signal`) classifies itself:
    ``"usage"`` (a 429 that is a spent allowance), ``"rate"`` (any other 429)
    or ``"other"`` (another status); None when it carries no status, the only
    case in which a caller may fall back to reading the provider's text.

    The typed ``usage_limit`` alone splits a 429. ``text`` is read only for a
    429 recorded before that field existed (no bool): it keeps the old
    reading, a usage limit when its words say so and a rate limit otherwise.
    """
    status = (limit or {}).get("api_error_status")
    if not isinstance(status, int) or isinstance(status, bool):
        return None
    if status != 429:
        return "other"
    flag = (limit or {}).get("usage_limit")
    if isinstance(flag, bool):
        return "usage" if flag else "rate"
    return "usage" if looks_usage_limited(text) else "rate"


def retry_time_utc(retry_at: float) -> str:
    """``retry_at`` (epoch seconds) as the ``HH:MM:SS UTC`` a summary names."""
    return time.strftime("%H:%M:%S UTC", time.gmtime(retry_at))


# ---------------------------------------------------------------------------
# Liveness watchdog verdicts
# ---------------------------------------------------------------------------

#: The worker's provider connection tripped its install-wide circuit breaker.
WAIT_RATE_LIMITED = "rate_limited"
#: The worker forwarded ZERO frames inside the first-frame deadline — it never
#: started. See :data:`app.core.config.Settings.task_worker_first_frame_seconds`.
WAIT_NO_FIRST_FRAME = "no_first_frame"
#: The worker blew a hard wall-clock cap (synchronous dispatch only).
WAIT_DEADLINE = "deadline"
#: The user pressed "Send now" in the chat a synchronous Task holds: the worker
#: moves to the background (``SyncHandoff.request``).
WAIT_MOVE = "move_requested"


#: Registry statuses that mean the worker did not deliver (task_registry's
#: ``_FAILURE_STATUSES``). Only these carry the failure text on the row.
_REGISTRY_FAILURE_STATUSES = ("error", "killed")

#: How much of a failure message rides the registry row's one-line summary.
_FAILURE_SUMMARY_CHARS = 240

#: The ``"message": "..."`` / ``'message': '...'`` pair inside a provider error
#: repr. Provider SDKs stringify the whole HTTP failure — status line, the
#: response-header dict, THEN the body — so the one sentence a human needs sits
#: last and gets clipped away by the cap (``x-ratelimit-*`` headers alone can
#: fill the 240-char budget).
_ERROR_MESSAGE_RE = re.compile(r"['\"]message['\"]\s*:\s*['\"](.+?)['\"]", re.DOTALL)


def _message_first(text: str) -> str:
    """Re-order a provider error so its human message LEADS, headers after.

    Returns ``text`` untouched when no ``message`` field can be found — this may
    only ever improve the ordering, never invent or drop information (the
    remainder is kept verbatim behind the message, so the cap trims the header
    dump instead of the sentence).
    """
    match = _ERROR_MESSAGE_RE.search(text)
    if not match:
        return text
    message = " ".join(match.group(1).split())
    if not message:
        return text
    rest = " ".join((text[: match.start()] + " " + text[match.end():]).split())
    rest = rest.strip(" ,{}")
    return f"{message} — {rest}" if rest else message


#: How much of a completed worker's report becomes its registry ``summary``.
_COMPLETION_SUMMARY_CHARS = 160


def _completion_summary(report: Optional[str]) -> Optional[str]:
    """A one-line headline for a cleanly finished worker, or None.

    The counterpart to :func:`_failure_summary`. It replaces the
    "<provider> · <model>" summary the row started with, so a parent reading
    TaskList/TaskGet after a wake learns what came back, not just which model
    ran. The report's first non-empty line is what the worker itself chose to
    lead with, so it is the cheapest honest answer to "what came back".
    """
    for line in (report or "").splitlines():
        text = " ".join(line.split()).lstrip("# ").strip()
        if not text:
            continue
        if len(text) > _COMPLETION_SUMMARY_CHARS:
            text = text[: _COMPLETION_SUMMARY_CHARS - 1].rstrip() + "…"
        return text
    return None


def report_headline(blocks: Sequence[str]) -> Optional[str]:
    """:func:`_completion_summary` of a report made of ``closing_text`` blocks.

    The longest block (the latest on a tie) leads, so a waiting remark before
    the report or an acknowledgement after it does not. Whatever closed the
    work is named too: it may be a correction.
    """
    if not blocks:
        return None
    main = max(range(len(blocks)), key=lambda index: (len(blocks[index]), index))
    headline = _completion_summary(blocks[main])
    if main != len(blocks) - 1:
        headline = f"{headline} (then: {_completion_summary(blocks[-1])})"
    return headline


def _persist_worker_report(
    parent_row: Optional[Mapping[str, Any]],
    worker_session_id: str,
    report: str,
) -> Tuple[Optional[str], Optional[int]]:
    """Write a background worker's report to the parent's report dir.

    Shares ONE writer with the sync path
    (:func:`app.core.task_dispatch.write_task_report`) so both modes land in
    the canonical global project root's ``task-reports/<task_id>.md``.
    The absolute receipt is readable through the parent's normal Read tool;
    no arbitrary filesystem permission grant is added.

    Strictly best-effort: a failure returns ``(None, len(report))`` and the
    completion proceeds untouched. Import is lazy because ``task_dispatch``
    imports this module.
    """
    try:
        from app.core import task_dispatch

        path = task_dispatch.write_task_report(parent_row, worker_session_id, report)
    except Exception:  # noqa: BLE001 — a completed worker is never failed on I/O
        logger.warning(
            "ProviderAgent: could not persist the report for worker %s",
            worker_session_id,
            exc_info=True,
        )
        path = None
    return path, len(report or "")


def _failure_summary(
    status: str,
    preview: Optional[str],
    frames_forwarded: int,
    *,
    retry_at: Optional[float] = None,
    limit: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """The registry ``summary`` for a terminal worker, or None to keep it as-is.

    A BACKGROUND dispatch answers the caller the moment the worker registers, so
    the registry row is the only place a later failure can still be told. A
    failure status therefore replaces the "<provider> · <model>" summary the
    row started with, so TaskList/TaskOutput never show a dead worker with no
    reason.

    ``frames_forwarded == 0`` means the parent saw no worker progress. It can
    describe a preflight failure, a transport failure, or a watchdog interrupt
    that caught an admitted request before its first frame.

    The text is re-ordered MESSAGE-FIRST (:func:`_message_first`) before the cap
    so the sentence that explains the failure survives it.

    ``retry_at`` is the typed deadline of a refusal whose Retry-After the client
    did not wait out (:func:`terminal_limit_signal`). It leads the summary
    ("retry after HH:MM:SS UTC"), ahead of the capped text, so the clip never
    cuts the one fact a parent needs to re-dispatch at the right time. It is
    the time the wait ends counted from when the refusal arrived, not from
    when this summary is written.

    ``limit`` is the whole typed refusal: its classification (usage limit or
    rate limit) words the summary. Only a refusal with no typed status falls
    back to reading the provider's text.
    """
    if status not in _REGISTRY_FAILURE_STATUSES:
        return None
    text = _message_first(" ".join((preview or "").split())) \
        or "no error detail was recorded"
    kind = typed_limit_kind(limit, text)
    asked_to_wait = retry_at is not None
    if len(text) > _FAILURE_SUMMARY_CHARS:
        text = text[: _FAILURE_SUMMARY_CHARS - 1].rstrip() + "…"
    if not frames_forwarded:
        # Say WHICH kind of no-progress failure this is. A capacity refusal is a
        # queueing problem the harness has already retried; a parent that reads
        # only the raw provider string ("Rate limit reached for gpt-5.6-luna in
        # organization org-…") learns to work around the harness instead, for
        # example by capping its own workers' tool calls.
        usage = kind == "usage" or (kind is None and looks_usage_limited(text))
        if "forwarded no output within" in text:
            prefix = "worker stopped before first output"
        elif asked_to_wait and usage:
            prefix = (
                f"retry after {retry_time_utc(retry_at)}: worker stopped by a "
                "usage limit (not retried)"
            )
        elif asked_to_wait:
            # The provider asked for a wait the client did not sit out, so
            # "already retried" would be untrue. The time goes first.
            prefix = (
                f"retry after {retry_time_utc(retry_at)}: worker failed to start "
                "(provider rate limit, not retried)"
            )
        elif usage:
            prefix = "worker stopped by a usage limit (not retried)"
        elif kind == "rate" or (kind is None and looks_rate_limited(text)):
            prefix = "worker failed to start (provider at capacity, already retried)"
        else:
            prefix = "worker failed to start"
    elif asked_to_wait:
        reason = "usage limit" if kind == "usage" else "provider rate limit"
        prefix = (
            f"retry after {retry_time_utc(retry_at)}: worker failed "
            f"({reason}, not retried)"
        )
    else:
        prefix = "worker failed"
    return f"{prefix}: {text}"


class _WorkerRefused(Exception):
    """An admission refusal from the dispatch prologue (not a DB failure)."""


def _provider_display_name(provider_id: Optional[str]) -> str:
    """A provider row's display NAME for user-facing summaries.

    ``None`` (the delegated Claude-subscription leg) reads as "agent". Any
    lookup failure falls back to
    the id — a summary must never be the thing that breaks a dispatch.
    """
    if not provider_id:
        return "agent"
    try:
        from app.db import database

        row = database.resolve_model_provider(provider_id, include_token=False)
    except Exception:  # noqa: BLE001 — cosmetic lookup, fail to the id
        logger.debug(
            "ProviderAgent: provider name lookup failed for %s",
            provider_id, exc_info=True,
        )
        return str(provider_id)
    return str((row or {}).get("name") or provider_id)


def _log_status_write_failure(task: "asyncio.Future[Any]") -> None:
    """Retrieve (and log) the outcome of a status write that outlived our own
    cancellation, so a failure is neither hidden nor left as an unretrieved
    exception on the loop."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.exception(
            "ProviderAgent: failed-status write failed", exc_info=exc
        )


async def _notify_caller_terminal(
    parent_session_id: str,
    worker_session_id: str,
    launch_key: str,
    status: str,
    summary: Optional[str],
    *,
    report_path: Optional[str] = None,
    report_chars: Optional[int] = None,
) -> None:
    """Proactively wake the CALLER now that this worker reached a terminal state.

    Task workers are dispatched from an app tool handler, so there is no CLI
    task and no ``TaskNotificationMessage`` for them. Without this call a
    parent that parked on a background worker is woken by nobody: the worker's
    result lands in the registry row and the subagent card, and the parent sits
    parked until a human types something.

    So ``dispatch_worker``'s ``finally`` calls the scheduler's unpark seam
    (``turn_scheduler.on_task_terminal``) with a terminal frame. Every guard on the far side is left
    alone and still applies: the ownership gate (``is_own_background_task`` —
    which passes because dispatch registers the launch key, see
    ``mark_background_launch`` at the dispatch site), the one-wake-per-task
    ``mark_woken`` latch, the late-frame guard, and the batching/merge
    branches. Fired for EVERY terminal status (completed / error / killed) of a
    BACKGROUND dispatch, and only on the non-teardown path — a synchronous
    dispatch has no detached caller to wake (its report is the tool result of a
    turn that is still running), and supervisor teardown coalesces its kills
    into one system note and must not also spawn N wakes. The one teardown
    exception is a circuit-breaker kill of a NESTED worker: the coalesced note
    goes to the root, so the dispatching worker is woken here with the failure.

    ``task_id`` is MANDATORY on the frame (the contentless-frame choke drops a
    frame carrying nothing renderable) and is the worker's session id — the same
    value ``start_task`` registered, so the registry lookup behind the ownership
    gate resolves. ``summary`` is one line, so the frame also says where the
    saved report is and how long.

    Never raises — a wake failure must not change how the worker's dispatch
    reports.
    """
    from app.core.swarm import owns_terminal
    if owns_terminal(parent_session_id):
        return  # The retry-wrapper settles Swarm; only its aggregate wakes.
    try:
        from app.db import database

        try:
            parent = await asyncio.to_thread(database.get_session, parent_session_id)
        except Exception:  # fail open: a transient lookup must not lose a real wake
            parent = True
        if parent is None:
            logger.info(
                "ProviderAgent: suppressing completion wake for deleted parent %s "
                "(worker %s)",
                parent_session_id,
                worker_session_id,
            )
            return

        from app.core import turn_scheduler

        await turn_scheduler.on_task_terminal(parent_session_id, {
            "task_id": worker_session_id,
            "status": status,
            "tool_use_id": launch_key,
            "summary": summary or "",
            **({"report_path": report_path, "report_chars": report_chars} if report_path else {}),
        })
    except Exception:  # noqa: BLE001 — the worker's own outcome stands regardless
        logger.exception(
            "ProviderAgent: caller wake failed for worker %s", worker_session_id
        )


async def _pause_for_usage_limit(
    worker_session_id: str, worker_turn_id: str, owner_session_id: str,
) -> Optional[str]:
    """Pause a background worker a usage limit stopped, if its provider says so.

    Reads the worker turn's terminal payload; on a usage-limit stop it asks
    :func:`app.core.limit_resume.on_limit_stop` to schedule the resume (the
    provider's "Resume when the limit resets" setting, a known reset time, a
    parent that was not stopped). Returns the paused report text when a resume
    was scheduled, else None and the worker settles as it always has. Never
    raises.
    """
    try:
        from app.core import account_failover, limit_resume, turn_scheduler
        from app.db import turns as turns_db

        terminal = await asyncio.to_thread(
            turn_scheduler._turn_terminal_payload, worker_session_id, worker_turn_id,
        )
        if not account_failover.is_usage_limit_error(terminal):
            return None
        turn = await asyncio.to_thread(turns_db.get_turn, worker_turn_id) or {}
        scheduled = await limit_resume.on_limit_stop(
            worker_session_id, turn, terminal, worker_owner=owner_session_id,
        )
        return limit_resume.PAUSED_SUMMARY if scheduled is not None else None
    except Exception:  # noqa: BLE001 — the worker settles as before
        logger.warning(
            "ProviderAgent: usage-limit pause check failed for worker %s",
            worker_session_id, exc_info=True,
        )
        return None


def retire_superseded_attempt(owner_session_id: str, worker_session_id: str) -> None:
    """Drop a failed nested attempt's launch id once its retry is admitted.

    :func:`_settle_owner_row` keeps a failed child's launch id so the owner's
    wake passes its ownership gate. An attempt that is being retried sends no
    wake, and once the retry is admitted its own launch is what the owner
    waits on; the old id would otherwise count as finished work still owing a
    report. Never raises.
    """
    from app.core.task_registry import task_registry

    try:
        key = task_registry.get_task_tool_use_id(owner_session_id, worker_session_id)
        if key:
            task_registry.discard_background_launch(owner_session_id, key)
    except Exception:  # noqa: BLE001
        logger.debug(
            "ProviderAgent: superseded attempt purge failed for %s",
            worker_session_id, exc_info=True,
        )


async def announce_abandoned_retry(
    owner_session_id: str, worker_session_id: str, summary: str
) -> None:
    """Tell the caller about a failure whose wake a planned retry suppressed.

    ``dispatch_worker``'s ``suppress_caller_wake`` predicate takes the chip and
    the wake off an attempt the caller said it was going to re-dispatch. If that
    re-dispatch then never happens — it could not be admitted — nobody has told
    the parent anything, and a parent parked on the receipt would sit there
    forever. This is the one caller-side escape hatch for that window.

    Never raises: it runs beside an outcome that is already decided.
    """
    from app.core.task_registry import task_registry

    try:
        task_registry.complete_task(
            owner_session_id, worker_session_id, "error", summary=summary,
        )
    except Exception:  # noqa: BLE001
        logger.debug(
            "ProviderAgent: abandoned-retry row update failed for %s",
            worker_session_id, exc_info=True,
        )
    await _notify_caller_terminal(
        owner_session_id, worker_session_id, worker_session_id, "error", summary,
    )


async def dispatch_worker(**kwargs: Any) -> WorkerOutcome:
    """Admit a Task worker start, then run :func:`_dispatch_worker`.

    The admission covers the asynchronous setup (checkout, session, turn
    overrides) until the worker's registry rows exist, so an idle update
    restart cannot slip in between (#1121). While one is being prepared the
    dispatch fails with a retryable message and nothing is created.
    """
    from app.core import restart_fence

    try:
        admission = restart_fence.admit("Task worker")
    except restart_fence.AdmissionClosed as exc:
        return WorkerOutcome(ok=False, session_id=kwargs.get("worker_session_id") or "", error=str(exc))
    try:
        return await _dispatch_worker(_admission=admission, **kwargs)
    finally:
        admission.release()


async def _dispatch_worker(
    *,
    _admission: Any = None,
    parent_session_id: str,
    profile_id: str,
    provider_id: Optional[str] = None,
    model_id: Optional[str] = None,
    effort: Optional[str] = None,
    inherited_effort: Any = _EFFORT_UNSET,
    prompt: str,
    label: Optional[str] = None,
    tool_use_id: Optional[str] = None,
    background: bool = False,
    context_session_id: Optional[str] = None,
    launch_tool_use_id: Optional[str] = None,
    system_prompt_append: Optional[str] = None,
    tool_allowlist: Optional[List[str]] = None,
    tool_denylist: Optional[List[str]] = None,
    agent_name: Optional[str] = None,
    roster_name: Optional[str] = None,
    worker_session_id: Optional[str] = None,
    first_frame_seconds: Optional[float] = None,
    max_wall_seconds: Optional[float] = None,
    suppress_caller_wake: Optional[Callable[..., bool]] = None,
    model_note: Optional[str] = None,
    base_commit: Optional[str] = None,
    project_override: Optional[str] = None,
    sync_handoff: Optional[SyncHandoff] = None,
    for_owner: bool = False,
) -> WorkerOutcome:
    """Run ``prompt`` in a fresh session bound to ``provider_id``/``model_id``.

    Binding: workers inherit the direct caller's project, not its transcript.
    Coding workers receive a host-provisioned worktree from the caller's exact
    committed HEAD (or an explicit local review base_commit); research/non-Git
    workers retain normal cwd inheritance when no review commit is requested.
    Each coding session is bound to its own branch/path before its first turn.
    All workers carry ``parent_session_id`` plus an explicit ``provider_id``. The turn is
    submitted with ``overrides={"provider": ..., "model": ...}`` so both the row
    binding and the per-turn override agree.

    The worker is registered in the parent's task registry with ``kind="agent"``
    for the duration. That is load-bearing, not cosmetic: tool handlers run as
    cancellable children of the parent's pooled adapter, and pool eviction is
    gated on ``has_active_background_work``, which counts ``kind=="agent"``
    rows — without it the parent's adapter can be evicted mid-flight and the
    worker is stranded.

    A WORKING worker has no wall-clock ceiling: the wait blocks until it goes
    idle, its provider's circuit breaker trips, or the supervisor tears it
    down. Two bounded exceptions cover states that are not "working" at all
    (see :func:`_await_worker_idle`; ``None`` takes the configured default from
    :func:`_worker_deadlines`):

    * ``first_frame_seconds`` — a worker that has streamed NOTHING by then is
      failed. No progress frame does not prove the provider request never began;
    * ``max_wall_seconds`` — a hard cap the SYNCHRONOUS lane passes, because a
      sync dispatch blocks the parent's turn for as long as it waits. A worker
      whose work an unattended source started (automation, wake-up, connector)
      on the Claude subscription gets the loop guard's per-worker limit instead
      when the lane sets none; a worker a person's turn started never does.

    ``sync_handoff`` (synchronous Task only): at the sync cap, a worker that
    has shown progress is moved to the background instead of being stopped
    (:class:`SyncHandoff`). From then on this call behaves exactly like a
    ``background=True`` dispatch, including the loop guard's per-worker limit
    measured from the original start.

    Every failure path returns a :class:`WorkerOutcome` with ``ok=False``,
    ``frames_forwarded`` (0 = no parent progress) and ``killed`` (a teardown,
    never retried). :mod:`app.core.task_dispatch` decides retry safety.

    ``suppress_caller_wake`` lets a RETRYING caller keep a doomed attempt off
    the parent's wake lane: it is handed ``(status, preview, frames_forwarded,
    limit=<typed refusal>)`` (:func:`terminal_limit_signal`) in the ``finally``
    and returns True to skip the caller wake and terminal
    chip. The card, registry row and report are unaffected. See
    :func:`app.core.task_dispatch._dispatch_worker_with_retries`.

    Progress is forwarded best-effort to the PARENT's event feed by
    :class:`app.core.provider_agent_feed.WorkerFeed`. ``agent_name`` is the
    agent's DISPLAY NAME for the card and registry row, never a join key.

    OWNERSHIP vs ROUTING. ``parent_session_id`` is the ROUTING parent (the root
    for nested dispatch): card, approvals and worker budget. Notification
    bookkeeping (terminal chip, scheduler wake, task-notification steer) is
    armed on the OWNER, ``context_session_id``, the session that actually
    called Task. ``_live_worker_count_for_root`` counts nested workers wherever
    they registered.
    """
    # Fail closed on the registry-index-0 cost trap: a provider turn with no
    # model resolves downstream to an arbitrary curated entry, so an implicit
    # provider default is never an acceptable binding for a worker.
    if provider_id and not model_id:
        return WorkerOutcome(
            ok=False,
            session_id="",
            error=(
                "Provider-bound worker dispatch requires an explicit model; "
                "refusing to launch on an implicit provider default."
            ),
        )

    from app.core import api_user_scope, provider_agent_supervisor, turn_manager
    from app.core.provider_agent_feed import WorkerFeed, emit_shielded
    from app.core.task_registry import task_registry
    from app.db import database
    from app.db.async_database import run_sync

    # Task supplies the caller's provider and the target's configured model on
    # that provider. ``provider_id=None`` is an explicit native-Claude binding,
    # not permission to fall back to the target profile's top-level provider.
    # (Pure computation — hoisted above the offloaded prologue below so the
    # worker's identity is known to both the closure and this coroutine.)
    worker_session_id = worker_session_id or str(uuid.uuid4())
    title = (label or "").strip() or f"Task worker · {model_id or profile_id}"
    model_tag = model_id or "inherit"
    if model_note:
        # A model the user asked for on this dispatch (#1830), named as such.
        model_tag = f"{model_tag} ({model_note})"
    # The session that actually dispatched this worker — the one whose turn is
    # waiting on it and whose notification lanes must be armed. Equals
    # ``parent_session_id`` at depth 1; differs for a nested dispatch, where
    # ``parent_session_id`` is the ROOT (card routing only).
    owner_session_id = context_session_id or parent_session_id
    if owner_session_id:
        from app.db import turns as turns_db
        def proactive_caller():
            turn = turns_db.get_live_turn(owner_session_id) or turns_db.get_latest_turn(owner_session_id) or {}
            return ((turn.get("payload") or {}).get("_assistant_proactive") is not None
                    or (turn.get("overrides") or {}).get("_assistant_proactive") is not None)
        if await run_sync(proactive_caller):
            return WorkerOutcome(ok=False, session_id="", error="Background observation cannot delegate execution.")
    nested = bool(owner_session_id) and owner_session_id != parent_session_id
    from app.core import loop_guard

    def _limits() -> Tuple[Optional[str], Tuple[float, float, bool]]:
        # What started this chain of work, read from the caller's own turn (the
        # one calling Task). Stamped on the worker's turn so the loop guard's
        # budget, and any worker it dispatches, see the same origin.
        origin = loop_guard.session_origin(owner_session_id)
        return origin, _worker_deadlines(
            background, first_frame_seconds, max_wall_seconds, provider_id, origin
        )

    origin, (first_frame_seconds, max_wall_seconds, loop_guarded) = (
        await asyncio.to_thread(_limits)
    )

    from app.core.worker_checkout import prepare_worker_checkout
    worker_checkout = None
    # The caller's context-window choice, fitted to this worker's model. Set by
    # the prologue below; pinned on the worker row and its first turn.
    worker_window: Optional[int] = None
    #: The caller's effective mode, inherited as the worker's binding AND its
    #: durable ceiling (``None``: the caller resolved to nothing — Ask).
    dispatch_mode: Optional[str] = None
    #: The caller's speed tier fitted to this worker (see ``worker_speed``),
    #: and the ``fast`` flag it implies.
    selected_speed: Optional[str] = None
    selected_fast: Optional[bool] = None

    def _prepare_worker_blocking() -> Tuple[
        Optional[SessionRow], Optional[str], Optional[str], Optional[str],
        Optional[str], str, Optional[BaseException], Optional[str],
        Optional[str],
    ]:
        """Prepare checkout and durable session binding in one thread hop.

        Read the direct caller, provision Git isolation when required, then
        insert the worker session. Checkout/INSERT failures are returned so the
        caller can refuse launch before registration or provider submission.
        Nothing here needs a running loop.
        """
        nonlocal worker_checkout, worker_window, dispatch_mode, selected_fast, selected_speed
        # Inheritance (project/worktree/cwd) reads the DIRECT caller's session;
        # ``parent_session_id`` is the ROUTING parent — for nested Task-tool
        # dispatch it is the ROOT session, whose UI renders the card and answers
        # approvals. They coincide for depth-1.
        parent_row: Optional[SessionRow] = None
        try:
            parent_row = database.get_session(context_session_id or parent_session_id)
        except Exception:  # noqa: BLE001 — inheritance is best-effort
            logger.debug("ProviderAgent: parent session read failed", exc_info=True)
            parent_row = None
        if parent_row:
            # A caller that switched or renamed its own worktree's branch this
            # turn hands its workers that branch, as its browser follows it
            # (#2369). Before any inheritance below reads the row.
            try:
                from app.core import project_resolver

                parent_row = dict(parent_row)
                project_resolver.follow_own_branch_switch(parent_row)
            except Exception:  # noqa: BLE001 — the checks below still refuse honestly
                logger.debug("ProviderAgent: caller branch follow failed", exc_info=True)

        from app.core.session_modes import runtime_session_mode
        if project_override is not None:
            from app.core.session_orchestration import is_owner_session, _resolve_project, _checked_out_here
            if not is_owner_session(parent_row):
                raise ValueError("Only an owner top-level session may choose a subagent project.")
            project = _resolve_project(project_override)
            if not _checked_out_here(project["id"]):
                raise ValueError("The named project is not checked out on this worker.")
            parent_row = {**parent_row, "project_id": None, "project_v2_id": project["id"],
                          "branch": None, "worktree_id": None, "worktree_branch": None, "worktree_path": None}
        elif parent_row and runtime_session_mode(parent_row) == "chat" and not (parent_row.get("project_id") or parent_row.get("project_v2_id")):
            from app.core.worker_checkout import _is_shared_surface, _tool_surface
            if not _is_shared_surface(_tool_surface(profile_id, tool_allowlist)):
                raise ValueError("Code-capable subagents must name a registered project; start a session in that project instead.")
        project_id = (parent_row or {}).get("project_id")
        # The worker runs as whoever owns its caller: an API key's worker is
        # that key's session (its tool surface, credentials and memory), held
        # to the key's assigned agents — never an owner turn.
        api_user_id = api_user_scope.session_api_user_id(parent_row)
        # Task snapshots this before admission, including a deliberate None.
        # Direct callers retain the same inheritance without consulting globals.
        from app.core.model_effort import resolve_child_effort
        # Task has already resolved and snapshotted its child's model preference.
        # Other dispatch producers (voice, jobs, direct calls) resolve it here.
        if inherited_effort is _EFFORT_UNSET:
            selected_effort = resolve_child_effort(
                model_id, provider_id, explicit=effort, parent=_caller_effort(parent_row, for_owner=for_owner),
                caller=parent_row)
        elif isinstance(effort, str) and effort in EFFORT_LEVELS:
            selected_effort = resolve_child_effort(model_id, provider_id, explicit=effort)
        else:
            selected_effort = inherited_effort
        worker_window = worker_context_window(
            _caller_context_window(parent_row, for_owner=for_owner), provider_id, model_id,
        )
        dispatch_mode = _caller_permission_mode(parent_row, for_owner=for_owner)
        # The owner's last speed pick for this worker's model, else the
        # caller's tier as it stands now (a worker started after the owner
        # turned on Ultrafast runs it too), fitted to what the worker can run.
        from app.core.model_effort import resolve_child_speed
        selected_speed = resolve_child_speed(
            model_id, provider_id, parent=_caller_speed(parent_row, for_owner=for_owner), caller=parent_row,
            profile_id=profile_id)
        selected_fast = speed_is_fast(selected_speed)
        project_v2_id = (parent_row or {}).get("project_v2_id")
        branch = (parent_row or {}).get("branch")
        target_instance_id = (parent_row or {}).get("instance_id")
        worktree_id = (parent_row or {}).get("worktree_id")
        worktree_branch = (parent_row or {}).get("worktree_branch")
        worktree_path = (parent_row or {}).get("worktree_path")

        # The provider's NAME, not its row id: the registry summary and the
        # card's settle frame are user-facing, and a raw `model_providers` UUID
        # tells nobody anything.
        provider_tag = _provider_display_name(provider_id)

        create_error: Optional[BaseException] = None
        refusal = api_user_scope.worker_refusal(api_user_id, profile_id, for_owner=for_owner)
        if not refusal:
            # The owner's daily spending limit for the assistant and its jobs.
            from app.core import spending_limits
            refusal = spending_limits.start_refusal(context_session_id or parent_session_id)
        if refusal:
            return (
                parent_row, project_id, worktree_id, worktree_branch,
                worktree_path, provider_tag, _WorkerRefused(refusal),
                selected_effort, api_user_id,
            )
        try:
            worker_checkout = prepare_worker_checkout(
                parent_row, worker_session_id, profile_id, tool_allowlist,
                **({"base_commit": base_commit} if base_commit is not None else {}),
            )
            if worker_checkout:
                project_v2_id = worker_checkout.project_v2_id
                branch = worker_checkout.branch
                worktree_id = None  # v2 checkout, not the caller's legacy row
                worktree_branch = branch
                worktree_path = worker_checkout.path
            database.create_session(**worker_session_fields(
                worker_session_id=worker_session_id,
                profile_id=profile_id,
                api_user_id=api_user_id,
                project_id=project_id,
                project_v2_id=project_v2_id,
                target_instance_id=target_instance_id,
                title=title,
                parent_session_id=parent_session_id,
                worktree_id=worktree_id,
                worktree_branch=worktree_branch,
                worktree_path=worktree_path,
                provider_id=provider_id,
                model_id=model_id,
                effort=selected_effort,
                context_window=worker_window,
                # The authorised mode is the worker's own binding and its
                # ceiling from birth, as on a remote child, so every later
                # turn (wake, resume, message) resolves from the row.
                permission_mode=dispatch_mode or "default",
                owner_worker=bool(api_user_id and for_owner),
                worker_launch=api_user_scope.launch_record(profile_id, {
                    "system_prompt_append": system_prompt_append, "tool_allowlist": tool_allowlist,
                    "tool_denylist": tool_denylist,
                }, worker_checkout) if api_user_id and not for_owner else None,
                permission_ceiling=dispatch_mode or "default",
                fast=selected_fast,
                speed=selected_speed,
            ), mode="chat" if parent_row and runtime_session_mode(parent_row) == "chat" and not (project_id or project_v2_id) else None)
            # The parent's creator reads its worker as it reads the parent,
            # and other account members do not (#1877). Label only: no record.
            from app.db import mobile_tool_identity
            mobile_tool_identity.inherit_label(worker_session_id, parent_session_id)
            if branch:
                database.set_session_branch(
                    worker_session_id, branch, project_v2_id
                )
        except Exception as exc:  # noqa: BLE001
            from app.core.worker_checkout import WorkerCheckoutError
            if isinstance(exc, WorkerCheckoutError):
                # An expected refusal (e.g. an unknown base commit), not a crash.
                logger.warning("ProviderAgent: worker checkout refused: %s", exc)
            else:
                logger.exception("ProviderAgent: worker session creation failed")
            create_error = exc
            if worker_checkout:
                # Provisioned, but no session will ever run in it.
                from app.core.worker_checkout import discard_unused_worker_checkout
                discard_unused_worker_checkout(worker_checkout)
        return (
            parent_row, project_id, worktree_id, worktree_branch,
            worktree_path, provider_tag, create_error, selected_effort,
            api_user_id,
        )

    try:
        (
            parent_row,
            project_id,
            worktree_id,
            worktree_branch,
            worktree_path,
            provider_tag,
            create_error,
            selected_effort,
            api_user_id,
        ) = await run_sync(_prepare_worker_blocking)
    except (ValueError, PermissionError) as exc:
        return WorkerOutcome(ok=False, session_id="", error=str(exc))
    if isinstance(create_error, _WorkerRefused):
        return WorkerOutcome(ok=False, session_id="", error=str(create_error))
    if create_error is not None:
        return WorkerOutcome(
            ok=False,
            session_id=worker_session_id,
            error=f"Could not create the worker session: {create_error}",
        )

    # Mark BEFORE the turn starts, so the worker's first turn is already
    # recognized as a worker's (depth walk, AskUserQuestion withheld).
    register_worker_session(worker_session_id)
    # Private grants follow the actual local caller, not the root used for UI
    # routing on nested Tasks. Register before the child's first turn can run.
    from app.core.vault_access import broker as access_broker
    access_broker.register_delegation(worker_session_id, owner_session_id, routing_parent=parent_session_id)

    # --- approval routing (ONE contiguous region) --------------------------
    # The worker's tool-approval prompts surface on the PARENT's UI, tagged with
    # this worker's label. Registered HERE, before submit, because
    # the worker's very first tool call can race the submit call's return. The
    # registry is bounded and self-trimming, so there is no unregister to pair
    # with this — see app/core/provider_agent_approvals.
    from app.core import provider_agent_approvals

    provider_agent_approvals.register_route(
        worker_session_id=worker_session_id,
        parent_session_id=parent_session_id,
        label=title,
        provider_id=provider_id,
        model_id=model_id,
        caller_session_id=owner_session_id,
    )
    # --- end approval routing ----------------------------------------------

    # Permission inheritance: the worker runs at the CALLER's effective
    # permission level, so a bypassPermissions parent (e.g. a voice call on a
    # bypass profile) never has its workers stall on approval prompts.
    worker_cwd = (worker_checkout.path if worker_checkout
                  else await asyncio.to_thread(_parent_cwd, parent_row))
    overrides = worker_turn_overrides(
        provider_id=provider_id,
        model_id=model_id,
        effort=selected_effort,
        cwd=worker_cwd,
        permission_mode=dispatch_mode,
        system_prompt_append=system_prompt_append,
        checkout=worker_checkout,
        tool_allowlist=tool_allowlist,
        tool_denylist=tool_denylist,
        context_window=worker_window,
        fast=selected_fast,
        speed=selected_speed,
    )

    # ONE join key for the whole surface: the worker's session id is the
    # registry task id, the registry's ``tool_use_id`` AND the ``task_id`` on
    # every forwarded subagent.* event. The frontend joins the ``/live`` spinner
    # overlay and the terminal task-settle to the card through ``tool_use_id``
    # (``SubagentMessage.svelte`` and the v2 ``reducer.ts``), so a registry
    # entry with no tool_use_id could never settle its card.
    launch_key = tool_use_id or worker_session_id
    task_registry.start_task(
        parent_session_id,
        worker_session_id,
        "agent",
        title,
        # ``summary`` answers "what is this task", not "which model is it on":
        # a parent listing its own workers learns nothing from a provider/model
        # label on every row. The label keeps its own field.
        summary=title,
        model=f"{provider_tag} · {model_tag}",
        tool_use_id=launch_key,
        agent=agent_name,
        name=roster_name,
        owner_asked=for_owner,
    )
    if nested:
        # A SECOND row, on the session that dispatched it. The root's row above
        # is what the human's UI renders; this one is what makes the owner's
        # own TaskList honest, what keeps the owner's dispatch from settling
        # while its child runs (the bounded background-settle loop in
        # ``dispatch_worker``), and what ``is_own_background_task`` reads when
        # the terminal lands.
        task_registry.start_task(
            owner_session_id,
            worker_session_id,
            "agent",
            title,
            summary=title,
            model=f"{provider_tag} · {model_tag}",
            tool_use_id=launch_key,
            agent=agent_name,
            name=roster_name,
            owner_asked=for_owner,
        )
    if _admission is not None:
        _admission.release()  # registered: active_session_ids() counts it now

    # Ownership of this worker's terminal, for the parent's notification lanes.
    # ``is_own_background_task`` — the gate on BOTH the terminal chip
    # (``complete_task``) and the scheduler wake (``on_task_terminal``) — admits a
    # task only when it is an SDK-backgrounded shell or its registry record's
    # ``tool_use_id`` was recorded as a background launch. A Task-dispatched
    # worker is neither by default, so without this both lanes would drop it
    # and the caller would never be told its worker finished. Registering the
    # SAME key the registry row carries (``launch_key``) makes the gate pass.
    #
    # BACKGROUND DISPATCHES ONLY. A SYNCHRONOUS dispatch
    # hands its report back inline as the tool result, in the caller's own
    # turn — the caller is neither parked nor uninformed, so a terminal chip and
    # a wake would both be noise (and the wake would target a turn that is still
    # running). Only the background mode detaches the outcome from the call, and
    # only it needs the notification lanes. The ``finally`` below fires the wake
    # under the same condition, so the two halves cannot disagree. A sync
    # dispatch moved to the background at its cap (``sync_handoff``) arms the
    # launch at the move, before ``background`` flips for the ``finally``.
    #
    # Park-gate safety: ``_background_launches`` is
    # CUMULATIVE and is NOT pruned in ``complete_task``, but the ``_finalize``
    # gate counts only UNRESOLVED launches — a launch whose registry record has
    # reached a terminal status no longer arms it. This worker's ``finally``
    # ALWAYS completes the row, so the launch resolves and cannot re-park the
    # session forever. The teardown path additionally purges the id outright
    # (``provider_agent_supervisor._purge_park_gate_residue`` discards
    # ``{tool_use_id, task_id, worker_session_id}`` — a superset of this key).
    #
    # ARMED ON THE OWNER, not the routing parent. For a depth-1 dispatch these
    # are the same session. For a NESTED one, arming the root would make the
    # root's scheduler wake, task-notification steer and terminal chip fire for
    # a worker it never dispatched and cannot act on. The root fails
    # ``is_own_background_task`` for these, which is exactly the condition
    # ``turn_scheduler.on_task_terminal`` suppresses on, and the OWNER gets the
    # wake it is waiting for.
    if background:
        task_registry.mark_background_launch(owner_session_id, launch_key)

    feed = WorkerFeed(
        parent_session_id=parent_session_id,
        worker_session_id=worker_session_id,
        task_id=worker_session_id,
        label=label,
        provider_id=provider_id,
        model_id=model_id,
        agent_name=agent_name,
        prompt=prompt,
        # The model's Task tool_use_id (fluid native leg) — display-only: lets
        # the card absorb the launch tool_use block. Join keys stay task_id.
        launch_tool_use_id=launch_tool_use_id,
    )

    # Turn-lifetime safety. The supervisor is the ONLY thing that knows
    # this worker exists as a worker, and it is what ``SessionRuntime._finalize``
    # consults to guarantee no worker outlives its parent turn. It also carries
    # the per-provider attribution and backs the stop-all control. Registered
    # BEFORE the turn is submitted so a teardown racing the submit still finds
    # (and kills) it.
    supervised = provider_agent_supervisor.register_worker(
        provider_agent_supervisor.WorkerRecord(
            parent_session_id=parent_session_id,
            worker_session_id=worker_session_id,
            task_id=worker_session_id,
            tool_use_id=launch_key,
            provider_id=provider_id or "",
            model_id=model_id or "",
            label=label,
            feed=feed,
            background=background,
        )
    )

    status = "error"
    preview: Optional[str] = None
    cancelled = False
    #: The worker's turn id, once submitted — the second opinion consulted when
    #: the event log carries no terminal event.
    worker_turn_id: Optional[str] = None
    #: Authoritative usage for attribution, filled from the worker's terminal
    #: turn on every path that has one (the feed's live capture is a bonus, not
    #: the source of truth).
    usage_seen: Dict[str, Any] = {}
    #: Retrieval handle for a completed BACKGROUND worker's report, stamped on
    #: the registry row in ``finally`` so ``TaskGet`` can serve it to the woken
    #: parent. See ``_persist_worker_report``.
    report_path: Optional[str] = None
    report_chars: Optional[int] = None
    #: The registry ``summary`` for a CLEAN completion — the report's first
    #: line, so a listing says what came back rather than which model ran.
    completion_summary: Optional[str] = None
    stop_summary: Optional[str] = None  # a start cancelled while Queued (#583)
    #: The typed refusal of a failed worker turn (:func:`terminal_limit_signal`):
    #: the registry summary and the re-dispatch predicate read it.
    limit_signal: Dict[str, Any] = {}
    #: Background work the worker left running; a checkout still in use by it
    #: is never reclaimed from under it.
    outstanding: List[Dict[str, Any]] = []
    worker_payload: Dict[str, Any] = {}
    if api_user_id:
        worker_payload["api_user_id"] = api_user_id
        if for_owner:
            # It runs as the key, for the owner: so do the workers it starts.
            worker_payload[OWNER_ASKED_KEY] = True
    if origin:
        worker_payload[loop_guard.ORIGIN_KEY] = origin
    try:
        # Emit the card BEFORE the turn is submitted so a submit failure still
        # renders as a failed worker rather than as silence.
        await feed.started()
        worker_turn_id = await turn_manager.submit_async(
            worker_session_id,
            WORKER_TURN_SOURCE,
            prompt=prompt,
            profile_id=profile_id,
            project_id=project_id,
            worktree_id=worktree_id,
            overrides=overrides,
            explicit_permission=True,
            # SessionRuntime runs the turn as the payload's principal; with
            # none it runs as the key that owns the worker session (walking
            # worker parents, ``api_user_scope.turn_api_user_id``), and only as
            # the owner when no key owns it. Stamped explicitly anyway, so the
            # worker never depends on that fallback.
            payload=worker_payload or None,
        )

        # Setup may finish immediately. Its wake must inherit this durable
        # initial turn's full overrides, never launch a profile-only worker.
        # A failed/cancelled submission never reaches this launch point.
        from app.core.worker_runtime import start_worker_runtime
        await start_worker_runtime(worker_checkout, worker_session_id, profile_id,
                                   tool_allowlist, tool_denylist)

        # Tail the worker's durable log from here on — its rows only start
        # existing once the turn is submitted.
        feed.start_following()

        # Deadlines measured from one start, so a park loop cannot reset them.
        # The first-frame one catches a worker that never starts; the hard one
        # is the synchronous lane's ceiling, or the loop guard's per-worker
        # limit (re-read as it runs). 0 = disabled.
        _clock = asyncio.get_event_loop().time()
        first_frame_deadline = (
            _clock + first_frame_seconds if first_frame_seconds > 0 else None
        )
        wall_cap = _WallCap(
            _clock, max_wall_seconds, provider_id=provider_id, origin=origin,
            loop_guarded=loop_guarded,
        )
        if not background and sync_handoff is not None:
            wall_cap.move_requested = sync_handoff.requested

        wait_verdict = await _await_worker_idle(
            worker_session_id,
            provider_id,
            feed=feed,
            first_frame_deadline=first_frame_deadline,
            wall_cap=wall_cap,
        )

        # An idle worker is not necessarily a finished one. Two shapes:
        #
        # 1. it PARKED on its own background work (``_worker_still_working``) —
        #    a park is not an ending, so wait, unbounded (a finished Monitor's
        #    unpublished wake only up to PENDING_WAKE_LIMIT_SECONDS);
        # 2. its turn ENDED with background work still live. A worker has no
        #    wake seam it can rely on, so "tests are running, I'll report when
        #    they finish" is not describing a future and must not be booked as
        #    its report. Give the work a
        #    BOUNDED drain (``task_worker_background_settle_seconds``): if it
        #    settles, whatever turn the worker ends on is its real report; if it
        #    does not, the dispatch fails rather than reporting an interim note.
        #
        # Either way the loop re-enters ``_await_worker_idle``, so a wake turn
        # the settling work triggers is waited out and read as the final turn.
        announced_park = False
        announced_drain = False
        settle_deadline: Optional[float] = None
        settle_budget = _background_settle_seconds()
        outstanding: List[Dict[str, Any]] = []
        park_warnings = DBPollWarnings()
        while not supervised.torn_down:
            if wait_verdict:
                # A synchronous Task's cap with a live worker: move it to the
                # background rather than stop it (SyncHandoff). Every other
                # verdict, and a worker with no progress, ends the wait. A move
                # the user asked for needs neither.
                asked = wait_verdict == WAIT_MOVE
                if not (
                    (asked or wait_verdict == WAIT_DEADLINE)
                    and not background
                    and sync_handoff is not None
                    and (asked or (not wall_cap.loop_guarded
                                   and await _worker_showed_progress(feed)))
                    and not supervised.torn_down
                ):
                    break
                # The background lane's own limit (the loop guard's, if it
                # covers this worker), measured from the original start. Read
                # BEFORE the flip: from the flip to ``move`` there is no
                # await, so a parent cancelled in between still finds a
                # foreground dispatch and nothing half-moved.
                _ff, bg_wall_seconds, bg_guarded = await asyncio.to_thread(
                    _worker_deadlines, True, first_frame_seconds, None,
                    provider_id, origin,
                )
                if supervised.torn_down:
                    break
                background_cap = _WallCap(
                    _clock, bg_wall_seconds, provider_id=provider_id,
                    origin=origin, loop_guarded=bg_guarded,
                )
                background_deadline = background_cap.deadline()
                if (
                    background_deadline is not None
                    and asyncio.get_event_loop().time() >= background_deadline
                ):
                    # The background lane's own limit (the loop guard's, set
                    # below the sync cap) has already run out: moving would
                    # only say "still running" and then stop it. Stop it here
                    # with that limit's own result, still in the foreground.
                    wait_verdict = WAIT_DEADLINE
                    wall_cap = background_cap
                    break
                foreground_seconds = wall_cap.seconds
                # At the cap the worker has shown progress; one moved on
                # request may not have yet, and may still be queued.
                first_frame_deadline = wall_cap.first_frame_deadline if asked else None
                background = True
                supervised.background = True
                task_registry.mark_background_launch(owner_session_id, launch_key)
                wall_cap = background_cap
                logger.info(
                    "ProviderAgent: worker %s still running at %s — moved to "
                    "the background", worker_session_id,
                    "the user's Send now" if asked else f"the {foreground_seconds:.0f}s sync cap",
                )
                sync_handoff.move(worker_session_id, foreground_seconds)
                wait_verdict = await _await_worker_idle(
                    worker_session_id, provider_id, feed=feed,
                    first_frame_deadline=first_frame_deadline,
                    first_frame_budget=first_frame_seconds,
                    wall_cap=wall_cap,
                )
                continue
            if wall_cap.move_requested is not None and wall_cap.move_requested.is_set():
                wait_verdict = WAIT_MOVE  # asked while it was parked
                continue
            await wall_cap.refresh(asyncio.get_event_loop().time())
            hard_deadline = wall_cap.deadline()
            if hard_deadline is not None and asyncio.get_event_loop().time() >= hard_deadline:
                wait_verdict = WAIT_DEADLINE
                continue  # the verdict block above decides: hand off or stop
            try:
                still_working = await asyncio.to_thread(_worker_still_working, worker_session_id)
            except DB_POLL_ERRORS:
                park_warnings.warn(logger, "Worker park", worker_session_id)
                # Retain any already-running drain deadline, as well as the
                # wall cap checked above. Never settle merely on a failed read.
                if settle_deadline is not None and asyncio.get_event_loop().time() >= settle_deadline:
                    break
                still_working = True
            if still_working:
                if not announced_park:
                    announced_park = True
                    logger.info(
                        "ProviderAgent: worker %s is parked on its own "
                        "background work — waiting for it to finish rather "
                        "than settling the task", worker_session_id,
                    )
            else:
                outstanding = _active_worker_background_work(worker_session_id)
                if not outstanding:
                    if announced_drain and await _drained_work_left_a_wake(worker_session_id):
                        # The drained work's wake was queued after the idle
                        # read above: wait that turn out and read it instead.
                        wait_verdict = await _await_worker_idle(
                            worker_session_id, provider_id, feed=feed,
                            first_frame_deadline=None, wall_cap=wall_cap,
                        )
                        continue
                    break
                now = asyncio.get_event_loop().time()
                if all(record.get("pending_retry") for record in outstanding):
                    # Only a child between re-dispatch attempts: its retry loop
                    # bounds the wait (rate-limit backoffs can outlast the
                    # drain budget), and the wall cap still applies.
                    settle_deadline = None
                elif settle_deadline is None:
                    settle_deadline = now + settle_budget
                if not announced_drain:
                    announced_drain = True
                    logger.info(
                        "ProviderAgent: worker %s ended its turn with %d "
                        "background task(s) still running — draining for up to "
                        "%.0fs before writing its report",
                        worker_session_id, len(outstanding), settle_budget,
                    )
                if settle_deadline is not None and now >= settle_deadline:
                    break
            pause = PARK_RECHECK_SECONDS
            if hard_deadline is not None:
                pause = min(pause, max(0, hard_deadline - asyncio.get_event_loop().time()))
            if wall_cap.move_requested is None:
                await asyncio.sleep(pause)
            else:  # a "Send now" waits on this move: do not sleep through it
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(wall_cap.move_requested.wait(), pause)
            wait_verdict = await _await_worker_idle(
                worker_session_id,
                provider_id,
                feed=feed,
                # A worker that reached this loop has streamed frames, so the
                # first-frame watchdog is spent; the hard cap is not.
                first_frame_deadline=None,
                wall_cap=wall_cap,
            )

        # torn_down FIRST, on every branch: the supervisor may have killed this
        # worker while we waited (turn end, stop-all), and a killed worker's
        # event log has no terminal event — which the outcome reader would
        # otherwise render as a clean success and report to the parent as a
        # finished job. The latch is the authoritative answer to "did this
        # worker actually get to run".
        if supervised.torn_down:
            error = _torn_down_error(supervised.torn_down_reason, worker_session_id)
            preview = error
            status = "killed"
            return WorkerOutcome(
                ok=False, session_id=worker_session_id, error=error,
                frames_forwarded=feed.frames_forwarded, killed=True,
            )

        if wait_verdict in (WAIT_NO_FIRST_FRAME, WAIT_DEADLINE):
            # The watchdog, not the provider, is ending this. Stop the turn (the
            # worker may be wedged on a connection that will never open) and let
            # the ordinary failure path do the reporting — the parent needs the
            # no-output summary now.
            error = (
                _no_first_frame_error(worker_session_id, first_frame_seconds)
                if wait_verdict == WAIT_NO_FIRST_FRAME
                else wall_cap.error(worker_session_id)
            )
            preview = error
            status = "error"
            logger.warning(
                "ProviderAgent: worker %s abandoned by the %s watchdog "
                "(%d frame(s) forwarded, %d provider progress row(s))",
                worker_session_id, wait_verdict, feed.frames_forwarded,
                feed.provider_progress,
            )
            await _stop_wedged_worker(worker_session_id)
            return WorkerOutcome(
                ok=False,
                session_id=worker_session_id,
                error=error,
                frames_forwarded=feed.frames_forwarded,
            )

        if wait_verdict == WAIT_RATE_LIMITED:
            # Fail fast rather than block indefinitely: the provider is refusing
            # everything install-wide, so the worker cannot make progress. Kill
            # it through the supervisor's own per-worker teardown so the card,
            # the registry row and the park-gate residue settle exactly as they
            # do for a turn-end or stop-all kill.
            error = (
                f"Provider '{provider_id}' is rate limited (circuit breaker "
                f"open); worker stopped. Its partial transcript is in session "
                f"{worker_session_id}."
            )
            preview = error
            status = "killed"
            try:
                await provider_agent_supervisor.teardown_worker(
                    supervised,
                    reason=provider_agent_supervisor.RATE_LIMITED_REASON,
                    summary=provider_agent_supervisor.RATE_LIMITED_SUMMARY,
                    preview=error,
                )
            except Exception:  # noqa: BLE001 — the failure verdict stands
                logger.exception(
                    "ProviderAgent: rate-limit teardown failed for worker %s",
                    worker_session_id,
                )
            return WorkerOutcome(
                ok=False, session_id=worker_session_id, error=error,
                frames_forwarded=feed.frames_forwarded, killed=True,
            )

        # One read serves the outcome, the report and its headline.
        outcome, report_blocks = await asyncio.to_thread(_read_worker_result, worker_session_id)
        usage_seen = outcome["usage"] if isinstance(outcome["usage"], dict) else {}
        if background and not nested and worker_turn_id:
            # A usage limit stopped the worker and its provider resumes by
            # itself after the reset (#1831): the worker stays on the parent's
            # running tasks as paused and the parent is not woken now. Its
            # resume reports through the worker-continuation path instead.
            paused = await _pause_for_usage_limit(
                worker_session_id, worker_turn_id, owner_session_id,
            )
            if paused is not None:
                status = "paused"
                preview = paused
                return WorkerOutcome(
                    ok=True,
                    session_id=worker_session_id,
                    report=paused,
                    usage=outcome["usage"],
                    frames_forwarded=feed.frames_forwarded,
                )
        if outcome["error"]:
            preview = str(outcome["error"])
            limit_signal = dict(outcome.get("limit") or {})
            return WorkerOutcome(
                ok=False,
                session_id=worker_session_id,
                error=str(outcome["error"]),
                usage=outcome["usage"],
                frames_forwarded=feed.frames_forwarded,
                **limit_signal,
            )
        if outcome["interrupted"]:
            preview = "The worker session was interrupted before it finished."
            return WorkerOutcome(
                ok=False,
                session_id=worker_session_id,
                error="The worker session was interrupted before it finished.",
                usage=outcome["usage"],
                frames_forwarded=feed.frames_forwarded,
            )
        if not outcome.get("terminal_found") and await asyncio.to_thread(
            _stopped_before_start, worker_session_id, worker_turn_id
        ):
            # Stop or a removed queue chip cancelled a start still Queued (#583):
            # a deliberate stop, never a start failure to re-dispatch.
            error = (
                "The worker was stopped before it started. Its session is "
                f"{worker_session_id}."
            )
            preview = error
            status = "killed"
            from app.core.task_registry import USER_STOP_SUMMARY

            stop_summary = USER_STOP_SUMMARY
            return WorkerOutcome(
                ok=False, session_id=worker_session_id, error=error,
                usage=outcome["usage"], frames_forwarded=feed.frames_forwarded,
                killed=True,
            )
        if not outcome.get("terminal_found"):
            # No terminal turn event at all — see _no_terminal_event_error. The
            # session went idle without ever recording an outcome, which is a
            # failure we cannot describe, never a success.
            error = _no_terminal_event_error(worker_session_id, worker_turn_id)
            preview = error
            return WorkerOutcome(
                ok=False,
                session_id=worker_session_id,
                error=error,
                usage=outcome["usage"],
                frames_forwarded=feed.frames_forwarded,
            )

        final_text = "\n\n".join(report_blocks)
        num_turns = usage_seen.get("num_turns")
        marker = (
            leaked_tool_call_marker(final_text)
            if isinstance(num_turns, int) and num_turns <= 1
            else None
        )
        if marker:
            # One response, zero tool executions, and the text carries the
            # call the model TRIED to make. That is a tool-wiring failure
            # dressed up as a report — fail it so the parent knows to retry
            # differently instead of trusting narration.
            error = (
                "The worker ended after a single response without executing "
                f"any tool call, and its reply contains what looks like a "
                f"tool call emitted as plain text ({marker!r}). Its model's "
                "tool calls are not reaching the tool layer, so this is "
                "narration, not a report. Retry on a different model or "
                "provider; the partial transcript is in session "
                f"{worker_session_id}."
            )
            preview = error
            return WorkerOutcome(
                ok=False,
                session_id=worker_session_id,
                error=error,
                usage=outcome["usage"],
                frames_forwarded=feed.frames_forwarded,
            )

        report, truncated = bound_report(final_text)

        # Still parked, and a finished Monitor's wake never arrived (its write
        # failed): the worker never read the result, so its text is a parking
        # remark. Fail honestly instead of booking it as the report.
        lost_wakes = await asyncio.to_thread(_lost_monitor_wakes, worker_session_id)
        if lost_wakes:
            # The parent is about to be told this worker failed: a late wake
            # must not run a turn afterwards, and the park must not linger.
            await _retire_lost_wakes(worker_session_id, lost_wakes)
            error = lost_wake_error(worker_session_id, lost_wakes)
            preview = error
            status = "error"
            logger.warning(
                "ProviderAgent: worker %s stayed parked; wake for %s never arrived "
                "within %.0fs", worker_session_id, lost_wakes, PENDING_WAKE_LIMIT_SECONDS,
            )
            if background:
                report_path, report_chars = _persist_worker_report(
                    parent_row, worker_session_id, report
                )
            return WorkerOutcome(
                ok=False,
                session_id=worker_session_id,
                report=report,
                truncated=truncated,
                error=error,
                usage=outcome["usage"],
                frames_forwarded=feed.frames_forwarded,
            )

        # The drain above ran its course and this worker's own background work
        # is STILL live. Its final message is an interim note (and any Monitor
        # id it hands back resolves only in its own session), so the dispatch
        # fails; the abandoned Monitor rows are retired on the way out because
        # nothing else can reach them once this session is gone.
        outstanding = _active_worker_background_work(worker_session_id)
        if outstanding:
            await _force_settle_background_work(worker_session_id, outstanding)
            error = _outstanding_work_error(worker_session_id, outstanding)
            preview = error
            status = "error"
            if background:
                # The interim text is still the best thing the worker produced;
                # persist it so a parent that wants to see how far it got can,
                # even though the outcome is a failure.
                report_path, report_chars = _persist_worker_report(
                    parent_row, worker_session_id, report
                )
            return WorkerOutcome(
                ok=False,
                session_id=worker_session_id,
                report=report,
                truncated=truncated,
                error=error,
                usage=outcome["usage"],
                frames_forwarded=feed.frames_forwarded,
            )

        status = "completed"
        # The card has its own 64-KiB paragraph-aware bound. Do not feed it the
        # Task report's independent 60,000-character head/tail truncation.
        preview = final_text.strip()
        completion_summary = (report_headline(report_blocks)
                              or _completion_summary(report))
        if background:
            # A SYNC dispatch still returns its report inline to a live caller
            # frame, and ``task_dispatch`` writes the file from there. A
            # background dispatch has no caller frame left — this is the only
            # place its report can be persisted, and without it the woken
            # parent has no way to read what its child produced.
            report_path, report_chars = _persist_worker_report(
                parent_row, worker_session_id, report
            )
        return WorkerOutcome(
            ok=True,
            session_id=worker_session_id,
            report=report,
            truncated=truncated,
            usage=outcome["usage"],
            frames_forwarded=feed.frames_forwarded,
        )
    except asyncio.CancelledError:
        # The parent's pooled adapter is going away (eviction / interrupt). Stop
        # the worker rather than leaving it running against a parent that is gone.
        status = "killed"
        cancelled = True
        preview = "The parent turn ended before the worker finished."
        try:
            await turn_manager.interrupt_async(worker_session_id, "stop")
        except Exception:  # noqa: BLE001
            logger.debug("ProviderAgent: interrupt on cancel failed", exc_info=True)
        raise
    except Exception as exc:  # noqa: BLE001 — a tool call must never propagate
        logger.exception("ProviderAgent: worker dispatch failed")
        preview = f"Worker dispatch failed: {exc}"
        return WorkerOutcome(
            ok=False,
            session_id=worker_session_id,
            error=f"Worker dispatch failed: {exc}",
            # Same count the ``finally``'s retry predicate reads, so the caller
            # and the wake-suppression decision cannot disagree about whether
            # this worker ever started.
            frames_forwarded=feed.frames_forwarded,
        )
    finally:
        # Turn-end teardown may have already settled this worker (card, registry
        # row, park-gate purge and process kill). Repeating any of that would
        # re-emit a terminal frame and re-complete a row that is already
        # terminal, so the latch wins and this block only unregisters.
        if supervised.torn_down:
            if nested:
                # The supervisor settles the ROOT's row and purges the root's
                # park-gate residue; it knows nothing about the owner's copy.
                # Settle it here or the dispatching worker keeps an unresolved
                # launch and a "running" row for a worker that is already dead.
                # A provider circuit breaker is a failure the owner must hear
                # about; stop-all and turn-end teardowns stay quiet.
                breaker = (
                    supervised.torn_down_reason
                    == provider_agent_supervisor.RATE_LIMITED_REASON
                )
                torn_down_summary = _torn_down_error(
                    supervised.torn_down_reason, worker_session_id
                )
                _settle_owner_row(
                    owner_session_id, worker_session_id, launch_key, "killed",
                    torn_down_summary, wake_owner=breaker,
                )
                if breaker and background:
                    # The direct wake a normal terminal sends, rather than
                    # waiting on the chip callback's transcript write.
                    await emit_shielded(_notify_caller_terminal(
                        owner_session_id, worker_session_id, launch_key,
                        "killed", torn_down_summary,
                    ))
            if provider_agent_supervisor.get_worker(parent_session_id, worker_session_id) is supervised:
                provider_agent_supervisor.unregister_worker(
                    parent_session_id, worker_session_id
                )
        elif status == "paused":
            # Paused by a usage limit with a resume scheduled (#1831). Nothing
            # terminal happens: the card and the registry row stay running,
            # marked paused, the worker row keeps its status and checkout, and
            # the parent is not woken. The resume continues this worker and
            # its report settles all of it.
            try:
                await feed.stop_following(final_drain=True)
            except BaseException:  # noqa: BLE001 — teardown must not mask the outcome
                logger.debug("ProviderAgent: feed teardown failed", exc_info=True)
            try:
                from app.core.limit_resume import PAUSED_SUMMARY

                task_registry.update_task(
                    parent_session_id, worker_session_id, summary=PAUSED_SUMMARY,
                )
            except Exception:  # noqa: BLE001
                logger.debug("ProviderAgent: paused summary write failed", exc_info=True)
            provider_agent_supervisor.record_usage(
                parent_session_id, worker_session_id, usage_seen
            )
            if provider_agent_supervisor.get_worker(parent_session_id, worker_session_id) is supervised:
                provider_agent_supervisor.unregister_worker(
                    parent_session_id, worker_session_id
                )
        else:
            # Terminal frames FIRST. The terminal ``task.updated`` this emits is
            # what clears the v2 spinner overlay / background-tasks chip (it
            # settles the running frame ``feed.started()`` emitted); the registry
            # drop below only feeds the legacy ``/live`` poll. Either way the
            # card must already be settled by the time the row goes, so the
            # ordering here stays as it is. On the cancellation path the final
            # drain is skipped (the loop
            # is tearing down) and the completed frame is SHIELDED — the reducer
            # settles stale cards only on turn.completed, never on turn.aborted,
            # so a lost terminal frame would leave a permanently spinning card.
            try:
                await feed.stop_following(final_drain=not cancelled)
            except BaseException:  # noqa: BLE001 — teardown must not mask the outcome
                logger.debug("ProviderAgent: feed teardown failed", exc_info=True)
            # A worker killed on THIS path (parent cancellation) never went
            # through the supervisor's teardown, so nothing has settled the
            # worker's own rows: its partial usage would be lost and its
            # turns/sessions rows would stay live-looking forever. Same flush
            # the supervisor runs, claimed by the same guarded turn settle, so
            # a worker that did finish its own turn end is untouched. Shielded
            # for the same reason the terminal frames are — this ``finally``
            # can run while the handler is already cancelling.
            if status == "killed":
                await emit_shielded(
                    provider_agent_supervisor.settle_killed_worker(
                        worker_session_id, "parent_cancelled"
                    )
                )
            if status != "completed":
                # A worker stopped or failed here (Stop in its own transcript,
                # a watchdog, parent cancellation) never went through the
                # supervisor's teardown either: close the approval cards it
                # left on the parent, which would otherwise still offer Approve.
                await emit_shielded(provider_agent_approvals.dismiss_worker_prompts(
                    worker_session_id, parent_session_id,
                ))
            # ``status`` is the registry vocabulary (completed/error/killed), which
            # is also the reducer's terminal set for the settle frame.
            await emit_shielded(feed.completed(
                status,
                result_preview=preview,
                summary=stop_summary or f"{provider_tag} · {model_tag}",
                usage=usage_seen,
            ))
            terminal_summary = stop_summary or _failure_summary(
                status, preview, feed.frames_forwarded,
                retry_at=limit_signal.get("retry_at"), limit=limit_signal,
            ) or completion_summary
            # A caller that is about to RE-DISPATCH this brief takes the chip
            # and the wake off this attempt: the parent should hear once, about
            # the attempt that settles it, not once per transport hiccup the
            # harness is already recovering from. The row itself is written
            # either way, so the attempt stays visible in the task list.
            retry_pending = False
            if suppress_caller_wake is not None:
                try:
                    retry_pending = bool(
                        suppress_caller_wake(
                            status, preview, feed.frames_forwarded,
                            limit=limit_signal,
                        )
                    )
                except Exception:  # noqa: BLE001 — a predicate must not lose a wake
                    logger.debug(
                        "ProviderAgent: retry predicate raised for worker %s",
                        worker_session_id, exc_info=True,
                    )
                    retry_pending = False
            try:
                task_registry.complete_task(
                    parent_session_id,
                    worker_session_id,
                    status,
                    summary=terminal_summary,
                    report_path=report_path,
                    report_chars=report_chars,
                    notify=not retry_pending,
                )
            except Exception:  # noqa: BLE001
                logger.exception("ProviderAgent: registry completion failed")
            if nested:
                _settle_owner_row(
                    owner_session_id, worker_session_id, launch_key, status,
                    terminal_summary,
                    report_path=report_path,
                    report_chars=report_chars,
                    notify=not retry_pending,
                )
            # The worker session's OWN row records the verdict. Only the
            # ``"error"`` status — the worker ran and did not deliver — is
            # stamped: ``"killed"`` is a teardown (the supervisor's own path,
            # which never reaches this branch) and ``"completed"`` leaves the
            # row exactly as it was. See WORKER_FAILED_STATUS for why the value
            # is "failed" and not "completed". Best-effort: a status write must
            # never change what the dispatch reports to the caller.
            if status == "error":
                # SHIELDED, like the terminal frames above: this ``finally`` can
                # run while the handler is already cancelling. A bare ``await``
                # would be cancelled at its first suspension and silently lose
                # the verdict; the shield promotes it to an independent task
                # that finishes either way. Same swallow-our-own-cancellation
                # rule as ``emit_shielded`` — the caller owns cancellation.
                _status_write = asyncio.ensure_future(
                    run_sync(
                        database.update_session,
                        worker_session_id,
                        status=WORKER_FAILED_STATUS,
                    )
                )
                try:
                    await asyncio.shield(_status_write)
                except asyncio.CancelledError:
                    _status_write.add_done_callback(_log_status_write_failure)
                except Exception:  # noqa: BLE001
                    logger.exception(
                        "ProviderAgent: failed-status write failed for worker %s",
                        worker_session_id,
                    )
            # Wake the CALLER — BACKGROUND dispatches only, the same condition
            # that registered the launch key above. A synchronous dispatch
            # returns its report inline as the tool result of a turn that is
            # still running, so there is nothing to wake; only a background
            # dispatch detaches the outcome from the call and can leave the
            # caller parked with nobody to unpark it.
            #
            # Shielded for the same reason the terminal frames above are: this
            # ``finally`` can run while the handler is already cancelling
            # (parent client eviction / interrupt), and a wake lost to that
            # cancellation leaves a parked parent stranded. See
            # _notify_caller_terminal for the guard inventory.
            #
            # The wake goes to the OWNER — the session that dispatched this
            # worker and is waiting on it — not to the routing parent. They are
            # the same session for a depth-1 dispatch; for a nested one the
            # routing parent is the ROOT, which never launched this worker and
            # whose ``is_own_background_task`` gate (correctly) suppresses
            # the frame anyway.
            if background and not retry_pending:
                await emit_shielded(_notify_caller_terminal(
                    owner_session_id,
                    worker_session_id,
                    launch_key,
                    status,
                    terminal_summary or preview,
                    report_path=report_path,
                    report_chars=report_chars,
                ))
            # Attribution: the authoritative per-provider numbers, recorded
            # while the record is still live so the parent's turn can read them.
            provider_agent_supervisor.record_usage(
                parent_session_id, worker_session_id, usage_seen
            )
            if provider_agent_supervisor.get_worker(parent_session_id, worker_session_id) is supervised:
                provider_agent_supervisor.unregister_worker(
                    parent_session_id, worker_session_id
                )
        # A dedicated checkout the worker finished without touching holds
        # nothing to review: reclaim it rather than leak a worktree per
        # research-only worker. Anything committed or changed is retained.
        # A resumed worker re-materializes it from the recorded tip.
        if worker_checkout is not None and not outstanding and status != "paused":
            from app.core.worker_checkout import reclaim_finished_worker_checkout
            await emit_shielded(reclaim_finished_worker_checkout(worker_session_id, worker_checkout))

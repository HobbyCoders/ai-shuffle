"""The settlement policies.

The scheduler is the component that decides *what happens next* after a turn
settles. It owns no state machine of its own — every decision is a **durable
derivation** over the ``turns`` table and the ``session_events`` log ("the log
is the record"). Four policies, evaluated in this order on every settlement:

1. **FAILOVER** — a settled-``completed`` turn whose terminal ``turn.completed``
   event carries a usage-limit ``api_error_status`` (429) surfaces the
   rate-limited state through ``account_failover.attempt_failover``. Account
   rotation is retired, so no retry is enqueued and the remaining
   policies run. The scheduler appends NO ``message.user`` and persists NO
   session message — user-visible message rows exist only for
   ``source in (user, queue)`` turns (enforced where messages are recorded),
   so the seed dedup stays deterministic.
2. **QUEUE DRAIN** — a settled turn with queued rows behind it kicks the front
   of the queue. This fires on EVERY settle outcome (``completed``, ``parked``,
   ``aborted``, error) — a queued user message starts the next turn the moment
   the current one comes to rest, matching Claude Code's own semantics. On a
   ``parked`` settlement the queued turn runs CONCURRENTLY with the session's
   still-running background work (park releases the run lease and the live-turn
   slot). A user stop settles ``aborted`` and drains too.
3. **COMPACT, THEN CONTINUE** — a settled turn whose terminal payload carries
   the engine's ``needs_compaction`` outcome (the CLI stopped at the context
   limit) gets ONE atomic, idempotent pair: a Fluid ``/compact`` and the
   continuation behind it, both ``source=auto_continue`` and keyed on the cut
   turn. The kick gates the continuation on what the compaction did (run,
   retry the compaction, or drop it with a note), and a message the owner
   queued always wins. One pair per cut turn, so a continuation cut again
   starts a new generation. See :mod:`app.core.compact_continue`.
4. **PARK/UNPARK** — a parked settlement is left alone; the wake arrives via
   a background task's terminal notification (:func:`on_task_terminal`),
   which synthesizes ONE consolidated ``<task-notification>`` prompt, enqueues
   it as ``source=unpark`` (context copied from the parked turn), and kicks.
   When the parent is MID-TURN rather than at rest, that same prompt is instead
   STEERED into the running turn (:func:`_try_steer_terminal_notification`), so
   it lands at the next cell boundary rather than waiting out a turn that may
   run for another hour. See the "Mid-turn delivery" section below.

The FAILOVER and COMPACT-THEN-CONTINUE derivations share ONE read of the
settled turn's terminal ``turn.completed`` payload from ``session_events``
(``api_error_status`` for failover, ``terminal_reason`` for the context-limit
outcome) — done once per settlement and fed to both policies.

**Kick** — the single "try to start this session's next queued turn" primitive
(registered as :mod:`app.core.turn_manager`'s kick seam): peek the front
queued row (``pop_ready`` — a non-mutating peek) and hand it to
:func:`app.core.session_runtime.execute`, which claims ownership at the DB
(run lease + guarded ``start_turn``). Duplicate kicks are harmless — start
races resolve at the database, and a losing kick leaves the row queued. A
shutting-down process (``startup.is_shutting_down``) refuses to start new
work; queued rows stay durable for the next boot's sweep.

Installed at boot by ``app.core.startup.install_v2_turns_wiring``.
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
import re
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from weakref import WeakValueDictionary
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Set
from uuid import uuid4

from app.core import api_user_scope
from app.db import session_event_store, turns as turns_db
from app.db.base import background_database_work, get_brief_db, get_db, limit_statements, parse_jsonb

logger = logging.getLogger(__name__)

# Transport-context payload keys copied from a settled/parked turn onto a
# scheduler-enqueued successor so the retry/continuation/wake runs with the
# same attribution the original turn had.
_CONTEXT_PAYLOAD_KEYS = (
    "api_user_id", "user_id", "orchestration_root", "orchestration_depth",
    "orchestration_remote_origin", "_assistant_proactive",
)

# Live references to in-flight kick tasks so they are not garbage-collected
# mid-flight (asyncio keeps only weak refs to tasks).
_kick_tasks: Set[asyncio.Task] = set()

# Content-empty guard: the fields that carry a terminal task frame's
# renderable content. A frame with NONE of them populated has nothing to render
# in a ``<task-notification>`` and must never be enqueued as a parent-visible
# wake (the reference harness never emits empty notifications). ``task_id`` /
# ``tool_use_id`` are identity — a bare TaskUpdated frame carrying only those
# still identifies WHICH background unit came to rest (and is later upgraded by
# its rich frame), so it counts as renderable; a frame with not even
# an id is dropped at the single ``on_task_terminal`` choke point.
_FRAME_CONTENT_FIELDS = ("task_id", "tool_use_id", "summary", "output_file")


def _frame_has_renderable_content(frame: Dict[str, Any]) -> bool:
    """True iff ``frame`` carries any renderable content (identity or result).

    False only for a wholly-empty frame (no ``task_id``/``tool_use_id``/
    ``summary``/``output_file``) — the caller drops those with a DEBUG log
    instead of enqueueing a contentless notification turn."""
    return any(frame.get(f) for f in _FRAME_CONTENT_FIELDS)


# ---------------------------------------------------------------------------
# Durable reads (the turns table is the machine; the log is the record)
# ---------------------------------------------------------------------------

def _turn_terminal_payload(session_id: str, turn_id: str) -> Dict[str, Any]:
    """The settled turn's terminal ``turn.completed`` payload from the event
    log (``{}`` when the turn has no terminal event — e.g. recorder never ran).

    This single read feeds BOTH the failover derivation (``api_error_status``,
    which the recorder copies from the pump's ``done`` metadata) and the
    compact-then-continue derivation (``terminal_reason``).
    """
    with get_db() as conn:
        row = session_event_store.last(conn.cursor(), session_id, ("payload",), turn_id=turn_id,
                                       types=("turn.completed",))
    if row is None:
        return {}
    payload = parse_jsonb(row["payload"])
    return payload if isinstance(payload, dict) else {}


def _turn_limit_payload(session_id: str, turn_id: str) -> Dict[str, Any]:
    """The payload the 429 consumers (the rate-limit notice, the limit resume)
    read for a settled turn: its ``turn.completed`` payload, or else the
    ``turn.aborted`` payload of a turn that ended on an error.

    The chat pump settles a failed provider call as an error abort carrying
    ``api_error_status`` and the typed wait (``retry_at``), never as a
    completion, so reading only ``turn.completed`` would miss every chat 429.
    A user stop (``reason == "interrupt"``) is not an error and yields ``{}``.
    Kept apart from :func:`_turn_terminal_payload`, whose other readers take
    any payload it returns as a completion.
    """
    completed = _turn_terminal_payload(session_id, turn_id)
    if completed:
        return completed
    with get_db() as conn:
        row = session_event_store.last(conn.cursor(), session_id, ("payload",), turn_id=turn_id,
                                       types=("turn.aborted",))
    if row is None:
        return {}
    payload = parse_jsonb(row["payload"])
    if not isinstance(payload, dict) or payload.get("reason") != "error":
        return {}
    return payload


def _compaction_result(session_id: str, compact_turn_id: str) -> str:
    """What a settled ``/compact`` turn did, read from the event log:
    ``"compacted"`` (a compaction boundary was recorded for it),
    ``"nothing"`` (Fluid had nothing more to reclaim — an honest no-op), or
    ``"failed"`` (anything else: an error, a refusal, an aborted turn)."""
    return _compaction_outcome(session_id, compact_turn_id)[0]


def _compaction_outcome(session_id: str, compact_turn_id: str) -> tuple[str, Optional[str]]:
    """:func:`_compaction_result` plus the mechanism that compacted:
    ``"claude_code"`` when the boundary's card says Claude Code's summarizer
    wrote it (``compact_metadata.summarizer``), ``"fluid"`` for any other
    boundary, ``None`` when nothing compacted."""
    with get_db() as conn:
        rows = session_event_store.read(conn.cursor(), session_id, ("event_type", "payload"), turn_id=compact_turn_id,
                                        types=("system.compaction_boundary", "system.note"))
    nothing = False
    for row in rows:
        payload = parse_jsonb(row["payload"])
        payload = payload if isinstance(payload, dict) else {}
        if row["event_type"] == "system.compaction_boundary":
            return "compacted", ("claude_code" if _boundary_by_summarizer(payload) else "fluid")
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        if payload.get("subtype") == "compact_failed" and data.get("nothing_to_compact"):
            nothing = True
    return ("nothing" if nothing else "failed"), None


def _boundary_by_summarizer(payload: Dict[str, Any]) -> bool:
    """Whether a ``system.compaction_boundary`` payload says Claude Code's
    summarizer wrote it (the adapter stamps ``summarizer`` on the card)."""
    for holder in (payload, payload.get("data"), payload.get("system_data")):
        if not isinstance(holder, dict):
            continue
        meta = holder.get("compact_metadata")
        if isinstance(meta, dict) and meta.get("summarizer"):
            return True
        if holder.get("summarizer"):
            return True
    return False


def _owner_turn_queued(session_id: str, behind: Dict[str, Any]) -> bool:
    """Whether something the owner sent is queued in ``behind``'s session."""
    return any(
        turn.get("id") != behind.get("id") and turn.get("source") in turns_db.CWD_OWNER_SOURCES
        for turn in turns_db.get_queued_turns(session_id, skip_stopped=True)
    )


def _continuation_verdict(session_id: str, row: Dict[str, Any]) -> str:
    """Whether a queued compact-then-continue continuation may start now.

    A durable derivation over the ``turns`` table and the event log, so a
    restart anywhere in the pair's life decides exactly as before:

    * ``"wait"`` — its compaction has not settled yet;
    * ``"owner"`` — the owner queued a message: it resumes the work instead;
    * ``"run"`` — the compaction compacted the context;
    * ``"retry"`` — the compaction failed and attempts remain;
    * ``"emergency"`` — Fluid reclaimed nothing, or failed every attempt: run
      the one emergency compaction, where Claude Code's summarizer may stand
      in (owner rule: the summarizer is for an automatic compaction at the
      context limit, and a turn the limit cut off is exactly that);
    * ``"limit"`` — the emergency compaction did not compact either.
    """
    from app.core import compact_continue

    payload = row.get("payload") or {}
    compact = turns_db.get_turn(payload.get("compact_before_turn_id") or "")
    if compact is not None and compact.get("state") not in ("completed", "aborted"):
        return "wait"
    if _owner_turn_queued(session_id, row):
        return "owner"
    result = _compaction_result(session_id, compact["id"]) if compact else "failed"
    if result == "compacted":
        return "run"
    link = payload.get(compact_continue.PAYLOAD_KEY) or {}
    if link.get("emergency"):
        return "limit"
    if result == "failed" and int(link.get("attempt") or 1) < compact_continue.MAX_COMPACTION_ATTEMPTS:
        return "retry"
    return "emergency"


def _latest_context_turn(
    session_id: str, *, match: Optional[Callable[[Dict[str, Any]], bool]] = None, _conn=None,
) -> Optional[Dict[str, Any]]:
    """The turn whose context an unpark wake inherits, in preference order:

    1. the most recent ``parked`` turn — the one whose background work just
       came to rest;
    2. the session's live/settling turn (``running``/``draining``/
       ``interrupting``) — a background task can go terminal while its parent
       turn is still settling, and a wake enqueued inside that window must
       inherit that still-settling turn's context rather than none at all;
    3. the most recent settled turn;
    4. a queued initial worker turn — host setup can finish before that turn
       is claimed, but its full dispatch restrictions must still be inherited.

    ``match`` looks only among the turns it accepts. ``None`` when the session
    has no such turn at all.
    """
    with (nullcontext(_conn) if _conn is not None else get_db()) as conn:
        cursor = conn.cursor()
        for state_clause in (
            "state='parked'",
            "state IN ('running','draining','interrupting')",
            "state IN ('completed','aborted')",
            "state='queued' AND source='provider_agent'",
        ):
            limit, offset = (20 if match else 1), 0
            while True:
                cursor.execute(
                    "SELECT * FROM turns WHERE session_id=%s AND " + state_clause + " "
                    # Neither a steered row nor a held progress note (#960) ran.
                    "AND COALESCE(stop_reason, '') NOT IN ('steered', 'held_progress') "
                    # A crash-recovered query has no observed completion time.
                    # Its original start is context evidence, not its replay time.
                    "ORDER BY COALESCE(ended_at, started_at) DESC NULLS LAST, "
                    "ended_at DESC NULLS LAST, position DESC, created_at DESC, id DESC "
                    "LIMIT %s OFFSET %s",
                    (session_id, limit, offset),
                )
                rows = [turns_db._row(row) for row in cursor.fetchall()]
                for row in rows:
                    if match is None or match(row):
                        return row
                if len(rows) < limit or match is None:
                    break
                offset += limit
    return None


def _asked_for(turn: Dict[str, Any]) -> bool:
    return api_user_scope.owner_asked(turn.get("payload") or {}, turn.get("source"))


def requester_context(
    session_id: str, asked: bool, context: Optional[Dict[str, Any]] = None,
) -> tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """``(context, session row)``: the turn whose agent, model and settings a
    follow-up goes on with, as :func:`_latest_context_turn` finds it unless the
    caller read ``context`` already.

    In an API key's chat only a turn of the follow-up's own requester counts
    (``asked``: whether the owner asked for it). One with no turn there gets the
    chat's own agent, and the limits on the last turn still hold. A worker has one
    requester (``api_user_scope.worker_side``), so its last turn is always the
    right one. The row is None when it was not read.

    The turn is one value: whoever queues or stores the follow-up passes on all of
    it (:func:`follow_up_run`), never one field of it beside another turn's.
    Blocking."""
    if context is None:
        context = _latest_context_turn(session_id)
    if not context or _asked_for(context) == asked:
        return context or {}, None
    from app.db import sessions as sessions_db

    row = sessions_db.get_session(session_id) or {}
    if row.get("is_worker") or not api_user_scope.session_api_user_id(row):
        return context, row
    own = _latest_context_turn(session_id, match=lambda turn: _asked_for(turn) == asked)
    if own:
        return own, row
    ceiling = (context.get("overrides") or {}).get("_permission_ceiling")
    chain = {key: value for key, value in (context.get("payload") or {}).items() if key.startswith("orchestration_")}
    return {**{key: row.get(key) for key in ("profile_id", "project_id", "worktree_id")}, "payload": chain,
            "overrides": {"_permission_ceiling": ceiling} if ceiling else {}}, row


def follow_up_run(session: Dict[str, Any], asked: bool, context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The agent a follow-up in the chat ``session`` runs as, as turn arguments:
    the chat's. In an API key's chat, the agent and all the settings of
    :func:`requester_context` (or of ``context``, the turn it goes on with), which
    a timer stores as they are. Blocking."""
    if not api_user_scope.session_api_user_id(session):
        return {"profile_id": session.get("profile_id")}
    if context is None:
        context, _ = requester_context(session["id"], asked)
    return {"profile_id": context.get("profile_id") or session.get("profile_id"),
            "overrides": dict(context.get("overrides") or {})}


def armed_run(session_id: str, model: Optional[str], provider_id: Optional[str]) -> Dict[str, Any]:
    """Who asked for a timer the running turn sets, and in an API key's chat the
    settings of that turn, on the ``model`` it really runs. Blocking."""
    from app.db import sessions as sessions_db

    session = sessions_db.get_session(session_id) or {}
    if not api_user_scope.session_api_user_id(session):
        return {"owner_asked": False}
    from app.core.provider import session_admission

    asked = api_user_scope.owner_asks(session_id, session)
    # A run past the turn queue has no turn of its own until it ends, so its
    # lease holds its settings; an earlier turn's are another request's.
    running = session_admission.run_overrides(session_id)
    context = ({"overrides": running} if running is not None else
               requester_context(session_id, asked, turns_db.get_live_turn(session_id))[0])
    settings = {key: value for key, value in (context.get("overrides") or {}).items() if key != "provider"}
    return {"owner_asked": asked, "overrides": {
        **settings, **({"model": model} if model else {}), **({"provider": provider_id} if provider_id else {})}}


def _context_payload(turn: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Copy the transport-context keys from a turn's payload (attribution for a
    scheduler-enqueued successor)."""
    src = (turn or {}).get("payload") or {}
    return {k: src[k] for k in _CONTEXT_PAYLOAD_KEYS if src.get(k) is not None}


# ---------------------------------------------------------------------------
# Kick — start the front queued turn (turn_manager's kick seam)
# ---------------------------------------------------------------------------

def kick(session_id: str) -> None:
    """Nudge a session: try to start its front queued turn.

    Non-blocking / fire-and-forget (turn_manager calls it synchronously right
    after enqueue). The shutdown guard lives here: while
    the process is tearing down, no new work starts — the queued rows are
    durable and the next boot's sweep/kick picks them up.
    """
    from app.core import startup
    if getattr(startup, "is_shutting_down", False):
        logger.info(
            "turn_scheduler: shutting down — kick suppressed for %s "
            "(queued turns stay durable)", session_id,
        )
        return
    from app.core import restart_fence
    if restart_fence.is_closed():
        # An idle update restart is being prepared: the row stays queued and
        # is kicked again when admission reopens (#1121).
        restart_fence.defer_kick(session_id)
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # Sync caller with no loop: best-effort no-op, same contract as an
        # unregistered kick — the enqueued turn stays queued for a later kick.
        logger.debug(
            "turn_scheduler: no running loop — kick dropped for %s", session_id,
        )
        return
    # A turn never inherits the context of what kicked it: a Swarm step, a tool
    # call or a request in another chat.
    task = loop.create_task(_kick_impl(session_id), context=contextvars.Context())
    _kick_tasks.add(task)
    task.add_done_callback(_kick_done)


def _kick_done(task: asyncio.Task) -> None:
    """Drop the strong ref and RETRIEVE the task's exception.

    The retrieval has to happen HERE, on the done callback, not at creation
    time: a task that was created a statement ago is always pending, and
    ``Task.exception()`` on a pending task raises ``InvalidStateError`` rather
    than returning None. Reading it once the task is done is what clears
    asyncio's "exception was never retrieved" traceback at GC.
    """
    _kick_tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning("turn_scheduler: kick task failed: %r", exc)


# How long a freshly-enqueued unpark wake waits before it is kicked.
#
# The merge branches below already batch near-simultaneous terminals into ONE
# wake — but only while that wake is still QUEUED. Kicking it the instant it is
# enqueued closes that window immediately: tasks that end within a second or
# two of each other would each wake a separate turn, because the first wake has
# already started running by the time the second terminal arrives and there is
# nothing left to merge into. Holding the kick for a breath keeps the
# row mergeable for exactly as long as a burst takes to land. The window closes
# early only when nothing else can report to the session (REPORT_SOURCES); a
# user message kicks the session on its own path regardless.
TERMINAL_BATCH_WINDOW_SECONDS = 2.0

# How long an open window waits for the answer whether it can close early. No
# answer by then: it runs its full length.
EARLY_CLOSE_CHECK_SECONDS = 0.5

# session_id -> the open batch window's timer task (at most one per session).
_batch_kick_tasks: Dict[str, asyncio.Task] = {}
# session_id -> set when another completion joined the wake of the open window.
_batch_joined: Dict[str, asyncio.Event] = {}


def _kick_after_batch_window(session_id: str) -> None:
    """Kick ``session_id`` once the terminal-batching window closes.

    With a window already open for the session, the terminal that opened it
    does the kicking: this one has just merged into the same wake row and only
    has it check again whether it can close early. Falls back to an immediate :func:`kick` when the window is
    disabled or there is no loop to schedule on.
    """
    if TERMINAL_BATCH_WINDOW_SECONDS <= 0:
        kick(session_id)
        return
    open_window = _batch_kick_tasks.get(session_id)
    if open_window is not None and not open_window.done():
        logger.debug(
            "turn_scheduler: %s already inside a terminal batch window — the "
            "wake it merged into is kicked when that window closes", session_id,
        )
        if session_id in _batch_joined:
            _batch_joined[session_id].set()
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        kick(session_id)
        return

    closes = loop.time() + TERMINAL_BATCH_WINDOW_SECONDS
    joined = _batch_joined[session_id] = asyncio.Event()

    async def _kick_when_closed() -> None:
        try:
            while (left := closes - loop.time()) > 0:
                joined.clear()
                if await _nothing_else_can_report(session_id, min(left, EARLY_CLOSE_CHECK_SECONDS)):
                    break
                try:
                    await asyncio.wait_for(joined.wait(), closes - loop.time())
                except asyncio.TimeoutError:
                    break
        finally:
            _batch_kick_tasks.pop(session_id, None)
            _batch_joined.pop(session_id, None)
        kick(session_id)

    task = loop.create_task(_kick_when_closed())
    _batch_kick_tasks[session_id] = task
    _kick_tasks.add(task)
    # NEVER read task.exception() here: the task was created one line ago and
    # is always PENDING, so the read raises InvalidStateError and would abort
    # on_task_terminal on every background-task completion. _kick_done
    # retrieves the exception once the task is done.
    task.add_done_callback(_kick_done)


#: Turn sources a person started: typed, queued or Retry in the app, a
#: request to the REST API (whose caller waits on it), a message through a chat
#: connector, a new worktree chat's first message. Never held.
_OWNER_SOURCES = ("user", "queue", "resume", "api", "connector", "worktree")


def _held_by_usage_limit(session_id: str, front: Dict[str, Any]) -> Optional[float]:
    """Until when ``front`` waits because the session's last turn hit a usage
    limit (epoch seconds), or None when it may start now.

    Once a provider reports a usage limit the chat does not try to continue by
    itself: a wake, a peer message, an automation or any other automatic turn
    stays queued until the limit resets (``limit_resume.hold_until``). The
    owner's own messages always run (with everything queued ahead of them),
    and so does the opt-in "Resume when the limit resets" turn, which fires
    after the reset. :func:`_kick_impl` kicks the session again at the reset
    (:func:`_kick_at_reset`), so the held rows start then.
    """
    from app.core import limit_resume

    if (front.get("source") or "") in _OWNER_SOURCES:
        return None
    if (front.get("payload") or {}).get(limit_resume.PAYLOAD_KEY):
        return None
    try:
        until = limit_resume.hold_until(session_id)
        if until is None:
            return None
        queued = turns_db.get_queued_turns(session_id, skip_stopped=True)
    except Exception:  # noqa: BLE001 — a failed check never strands a turn
        logger.warning("turn_scheduler: usage-limit hold check failed for %s",
                       session_id, exc_info=True)
        return None
    if any((row.get("source") or "") in _OWNER_SOURCES for row in queued):
        return None
    logger.info(
        "turn_scheduler: %s stopped on a usage limit — %s turn %s held until "
        "the limit resets (%d)", session_id, front.get("source"), front.get("id"),
        int(until),
    )
    return until


#: Seconds after the reset before a held session is kicked again.
_HOLD_REKICK_GRACE_SECONDS = 5.0
#: One pending re-kick per held session (the latest hold wins).
_hold_rekicks: Dict[str, asyncio.TimerHandle] = {}


def _kick_at_reset(session_id: str, until: float) -> None:
    """Kick ``session_id`` again once its usage-limit hold has lapsed.

    Nothing else nudges a chat whose only queued work is held, so without
    this a held wake or peer message would wait for the owner's next message
    instead of starting at the reset. In memory only: a restart drops it, and
    the held rows then start on the session's next kick.
    """
    loop = asyncio.get_running_loop()
    previous = _hold_rekicks.pop(session_id, None)
    if previous is not None:
        previous.cancel()
    delay = max(0.0, until - time.time()) + _HOLD_REKICK_GRACE_SECONDS

    def _fire() -> None:
        _hold_rekicks.pop(session_id, None)
        kick(session_id)

    _hold_rekicks[session_id] = loop.call_later(delay, _fire)


def _is_compaction_continuation(row: Dict[str, Any]) -> bool:
    """The continuation row of a compact-then-continue pair (not its compact)."""
    payload = row.get("payload") or {}
    return bool(payload.get(turns_db.COMPACTION_CONTINUATION_KEY)
                and payload.get("compact_before_turn_id"))


async def _user_stopped(session_id: str) -> bool:
    """The Stop latch, once it has asked whether a person spoke on another install."""
    from app.core.query_session_lifecycle import reconcile_user_stop

    return not await reconcile_user_stop(session_id)


def _is_peer_command(row: Dict[str, Any]) -> bool:
    """MessageSession commands, including pre-transport rows. Task returns,
    reports, duties and owner input do not carry this command identity."""
    payload = row.get("payload") or {}
    return row.get("source") == "agent_message" and bool(
        (row.get("command_id") or "").startswith("orchestration:message:")
        or payload.get("orchestration_sender") or payload.get("orchestration_message_transport"))


def _private_peer_command(row: Dict[str, Any]) -> bool:
    from app.core import owner_agent
    return _is_peer_command(row) and row["session_id"] in owner_agent.private_conversation_ids()


async def _kick_impl(session_id: str) -> None:
    """Peek the front queued turn and execute it. Ownership is DB-raced inside
    ``execute`` (run lease + guarded ``start_turn``) — a lost race returns
    ``None`` and the row stays queued for whoever owns the session."""
    from app.core.task_registry import task_registry
    generation = task_registry.stop_generation(session_id)
    if await _user_stopped(session_id):
        return
    try:
        # Progress notes never start a turn of their own (#960).
        await hold_queued_progress(session_id)
        while True:
            row = await asyncio.to_thread(turns_db.pop_ready, session_id)
            if row is None or task_registry.stop_invalidated(session_id, generation):
                return
            if _is_peer_command(row):
                if not await asyncio.to_thread(_private_peer_command, row):
                    break
            elif (row.get("payload") or {}).get("held_peer_messages"):
                async with _terminal_delivery_lock(session_id):
                    row = await asyncio.to_thread(_check_carried_notes, row["id"])
                if row is None:
                    return
                if row.get("prompt"):
                    break
            else:
                break
            # Retire only the refused command. Owner input may be queued behind it.
            if not await asyncio.to_thread(turns_db.remove_queued_turn, row["id"], "private_agent"):
                return  # another consumer won the queue race
        if _is_compaction_continuation(row) and not await _gate_continuation(session_id, row):
            return
        if await asyncio.to_thread(turns_db.get_cwd_failure, session_id):
            return  # don't claim a run lease for a durable blocked queue
        held_until = await asyncio.to_thread(_held_by_usage_limit, session_id, row)
        if held_until is not None:
            _kick_at_reset(session_id, held_until)
            return
        from app.core import session_runtime
        await session_runtime.execute(row)
    except Exception:  # noqa: BLE001 — a failed kick must never lose the turn.
        logger.warning(
            "turn_scheduler: kick failed for %s", session_id, exc_info=True,
        )


# ---------------------------------------------------------------------------
# on_turn_settled — policies (1) failover, (2) queue drain, (3) compact-continue
# ---------------------------------------------------------------------------

async def on_turn_settled(session_id: str, turn_id: str, outcome: str) -> None:
    """Settlement hook (session_runtime's scheduler seam): fired exactly once
    per real DB settlement with ``outcome in (completed|aborted|parked)``."""
    # A turn just ran, so whatever wake was owed has been consumed — release the
    # pool hold ``_enqueue_context_wake`` took. First, so an exception below
    # cannot strand it (the hold's own TTL is only a backstop).
    _clear_wake_pending(session_id)
    try:
        await _on_turn_settled_impl(session_id, turn_id, outcome)
    except Exception:  # noqa: BLE001 — settlement must never break teardown.
        logger.warning(
            "turn_scheduler: on_turn_settled failed for %s turn %s",
            session_id, turn_id, exc_info=True,
        )


async def _on_turn_settled_impl(session_id: str, turn_id: str, outcome: str) -> None:
    # QUEUE DRAIN runs on EVERY settle outcome (completed, parked, aborted,
    # error). A queued user message must start the next turn the moment the
    # current one comes to rest — matching Claude Code's own semantics, including
    # when the agent PARKS with background work still running: park releases both
    # the run lease and the live-turn slot, so the queued turn runs CONCURRENTLY
    # with that background work (a message queued AFTER park already starts
    # immediately; this makes queued-BEFORE-park consistent). A user STOP settles
    # aborted and drains too. Each drain consumes one queued row, so an error
    # settlement carries no retry-loop risk. The park→unpark machinery
    # (on_task_terminal) is untouched: a queued message naturally orders ahead of
    # a later source=unpark wake by queue position, no special ordering needed.
    settled = await asyncio.to_thread(turns_db.get_turn, turn_id)
    if settled is None:
        return
    if await asyncio.to_thread(turns_db.get_cwd_failure, session_id):
        # Admission is blocked, not settlement. Finish the task/report lifecycle
        # even with inert queued peers; the terminal wake gate breaks the cycle.
        from app.core.agent_messaging import finish_message_resume
        await finish_message_resume(session_id, settled, outcome)
        if outcome in ("completed", "aborted"):
            from app.core.session_orchestration import report_settled_start
            from app.core.remote_task import on_child_settled
            await report_settled_start(session_id, settled, outcome)
            await on_child_settled(session_id)
        return  # no retry or queue drain while the directory is missing
    # ONE terminal-payload read feeds both the failover (api_error_status) and
    # compact-then-continue (terminal_reason) derivations. A parked or stopped
    # turn has no terminal ``turn.completed`` payload to trip them; a turn the
    # CLI failed at the context limit does (is_error, needs_compaction).
    terminal = await asyncio.to_thread(_turn_terminal_payload, session_id, turn_id)

    # (1) FAILOVER — surfaces the rate-limited state only; account rotation is
    # retired, so it never enqueues a retry and the drain below runs. A chat
    # turn that failed on a 429 settles as an error abort, not a completion:
    # its aborted payload carries the status and wait (_turn_limit_payload).
    # Only this policy reads it; nothing below takes it for a completion.
    limit_terminal = terminal or await asyncio.to_thread(
        _turn_limit_payload, session_id, turn_id,
    )
    await _maybe_failover(session_id, settled, limit_terminal)

    # (1b) WAKE RECOVERY — a source=unpark turn that died on a provider error
    # before making a single model call. Same precedence rule as failover: the
    # retry it enqueues goes to the front and the drain must not also fire.
    if await _maybe_recover_failed_wake(session_id, settled):
        return

    from app.core.agent_messaging import finish_message_resume
    await finish_message_resume(session_id, settled, outcome)

    # (2) QUEUE DRAIN — pop_ready (non-mutating peek) → kick starts the front
    # queued row. Fires on ALL outcomes, ahead of auto-continue. A progress
    # note no tool boundary took before this turn ended is held first: it
    # rides the next turn instead of starting one (#960).
    await hold_queued_progress(session_id)
    front = await asyncio.to_thread(turns_db.pop_ready, session_id)
    if front is not None:
        kick(session_id)
        return

    # A finished owner turn adds its result to the owner working record. Not
    # a context-limit cut (``needs_compaction``, or stop_reason tool_use from
    # a CLI too old to report it): that turn's work is not done, and
    # compact-then-continue below resumes it. A long owner chat is never
    # replaced by a new one; compaction owns its context limit.
    from app.core import compact_continue
    if (outcome == "completed" and terminal.get("stop_reason") != "tool_use"
            and not compact_continue.needs_compaction(terminal)):
        from app.core import working_record
        try:
            await asyncio.to_thread(working_record.record_completion, session_id, settled, outcome)
        except Exception:  # the record never blocks settlement
            logger.warning("turn_scheduler: working-record completion failed for %s",
                           session_id, exc_info=True)

    # (3) COMPACT, THEN CONTINUE — only when nothing is queued (a queued
    # message from the owner resumes the work on its own).
    if await _maybe_auto_continue(session_id, settled, terminal):
        return

    # A chat the owner's assistant started reports back once its work is at
    # rest (nothing queued, no continuation). Ordinary chats owe nothing.
    if outcome in ("completed", "aborted"):
        from app.core.session_orchestration import report_settled_start

        await report_settled_start(session_id, settled, outcome)
        # A worker's run ended: notes it left held for chats that are not
        # its dispatcher are delivered now rather than waiting on it (#960).
        try:
            await release_held_progress_from(session_id)
        except Exception:  # noqa: BLE001 — they still ride the receiver's next wake
            logger.warning("turn_scheduler: releasing held notes from %s failed",
                           session_id, exc_info=True)
        # A Task child another worker started here owes that worker a report.
        from app.core.remote_task import on_child_settled

        await on_child_settled(session_id)

    # Ephemeral UI assistance is last: never compete with successor work or
    # delay settlement on a generation provider.
    if outcome == "completed":
        from app.core.composer_suggestions import schedule_suggestion

        schedule_suggestion(session_id, turn_id)


async def _maybe_failover(
    session_id: str,
    settled: Dict[str, Any],
    terminal: Dict[str, Any],
) -> None:
    """Policy (1): a 429 + not user-stopped → surface the rate-limited state
    via ``attempt_failover``; only a usage limit (the terminal's typed
    ``usage_limit``, ``account_failover.is_usage_limit_error``) goes on to
    ``limit_resume``. Account rotation is retired, so no ``source=failover``
    retry is enqueued.

    "Not user-stopped" holds by construction: the usage-limit signal lives in a
    settled turn's terminal ``turn.completed`` payload or the ``turn.aborted``
    payload of an error (:func:`_turn_limit_payload`), which a user stop
    (``reason == "interrupt"``) / park never carries — so
    ``is_rate_limited`` is False on those settlements and this returns
    early.
    """
    from app.core import account_failover

    if await _user_stopped(session_id):
        # Belt and braces for the Stop latch: a user stop settles the turn
        # ``aborted`` so the terminal payload never qualifies here, but a
        # turn that completed in the instant Stop landed must not respawn
        # the session either.
        return

    if not account_failover.is_rate_limited(terminal):
        return

    payload = settled.get("payload") or {}
    await account_failover.attempt_failover(session_id, payload.get("api_user_id"), terminal)
    if not account_failover.is_usage_limit_error(terminal):
        # A transient 429 (a per-minute rate limit, not a spent allowance):
        # the notice above is all it gets. No banner, no resume, and no hold
        # beyond its own typed deadline (limit_resume.hold_until).
        logger.info("turn_scheduler: rate limit for %s turn %s — notice only",
                    session_id, settled.get("id"))
        return
    logger.info(
        "turn_scheduler: usage limit for %s turn %s — no retry "
        "(account failover retired)",
        session_id, settled.get("id"),
    )
    # "Resume when the limit resets" (#1831): one resume after the reset when
    # the provider's setting is on. Task workers are decided by
    # provider_agent, which knows the parent waiting on them.
    from app.core import limit_resume

    await limit_resume.on_limit_stop(session_id, settled, terminal)


# ---------------------------------------------------------------------------
# Policy (1b) — recover a wake turn that died before it did anything
# ---------------------------------------------------------------------------

#: Payload latch marking a wake that is ALREADY the one retry it gets.
WAKE_RETRY_KEY = "unpark_retry"


def _turn_model_call_count(session_id: str, turn_id: str) -> int:
    """How many model calls this turn actually made, from the durable log.

    One ``turn.usage`` row per model call (``turn_recorder._coalesce_usage``
    never collapses two indexed calls into one), so the count is the model-call
    count. Zero means the turn died before it asked the provider for anything —
    the signature of the wake failures this policy exists for.
    """
    with get_db() as conn:
        return len(session_event_store.read(conn.cursor(), session_id, ("seq",), turn_id=turn_id,
                                            types=("turn.usage",)))


async def _drop_pooled_client(session_id: str) -> None:
    """Tear the session's pooled client down so the retry connects fresh.

    The whole point of the retry: the wake died because the client it reused was
    unusable, so re-running against that same client would die the same way.
    ``remove`` is a full teardown + rebuild on the next turn, which is exactly
    what a user message typed into the same session was doing to recover.
    """
    try:
        from app.core.session_pool import get_session_pool

        await get_session_pool().remove(session_id)
    except Exception:  # noqa: BLE001 — a retry on a stale client beats none.
        logger.warning(
            "turn_scheduler: could not drop the pooled client before retrying "
            "%s's wake", session_id, exc_info=True,
        )


async def _wake_turn_deleted(session_id: str, turn_id: Optional[str]) -> bool:
    """Only a successful missing-row read proves a wake was deleted."""
    try:
        deleted = await asyncio.to_thread(turns_db.get_turn, turn_id) is None
    except Exception:  # noqa: BLE001 — this admission read must fail open.
        logger.warning(
            "turn_scheduler: could not check deletion of wake %s for %s — "
            "preserving wake recovery", turn_id, session_id, exc_info=True,
        )
        return False
    if deleted:
        logger.info(
            "turn_scheduler: dropped task notification for deleted session %s (turn %s)",
            session_id, turn_id,
        )
    return deleted


async def _maybe_recover_failed_wake(
    session_id: str, settled: Dict[str, Any]
) -> bool:
    """Policy (1b): re-run a ``source=unpark`` wake that died doing nothing.

    The failure this repairs: a background task finishes, the
    scheduler enqueues the wake, the wake turn starts and dies 10ms later with
    ``RuntimeError('Cannot send a request, as the client has been closed.')`` —
    ``retriable=False``, ``num_model_calls=0``, no assistant text, no retry, no
    notification. The finished task's report never reaches the model, and the
    session sits silent until the user types "Resume".

    Bounded at exactly one retry (``WAKE_RETRY_KEY`` on the payload), and only
    when the turn made ZERO model calls — a wake that died halfway through real
    work would be re-doing that work, which is worse than surfacing the failure.
    The retry runs against a freshly connected adapter (the pooled client is
    dropped first) and inherits the dead turn's prompt, context and pending
    frames, so the notification it carries is the same one that was lost.

    When the retry ALSO dies, the failure stops being invisible: a durable
    system message is already written by the runtime for any error terminal, and
    this adds the device notification so a session that went quiet overnight
    says so on the user's phone instead of waiting to be noticed.

    Returns True only when a retry was enqueued.
    """
    from app.core.task_registry import task_registry
    generation = task_registry.stop_generation(session_id)
    if await _user_stopped(session_id):
        return False
    if (settled.get("source") or "") != "unpark":
        return False
    if settled.get("state") != "aborted":
        return False
    if (settled.get("stop_reason") or "") != "error":
        return False

    if (settled.get("payload") or {}).get(turns_db.CWD_FAILURE_KEY):
        return False  # a filesystem failure never needs a fresh provider client
    if await asyncio.to_thread(turns_db.get_cwd_failure, session_id):
        return False
    from fluid.providers._retry import is_usage_limit_text
    if is_usage_limit_text(settled.get("error")):
        # A usage limit is never retried, wake or not.
        return False

    payload = dict(settled.get("payload") or {})
    turn_id = settled.get("id")
    if await _wake_turn_deleted(session_id, turn_id):
        return False
    if payload.get(WAKE_RETRY_KEY):
        logger.warning(
            "turn_scheduler: retried wake %s for %s died too (%s) — surfacing "
            "instead of retrying again", turn_id, session_id, settled.get("error"),
        )
        await _notify_dead_wake(session_id, settled)
        return False

    calls = await asyncio.to_thread(_turn_model_call_count, session_id, turn_id)
    if task_registry.stop_invalidated(session_id, generation):
        return False
    if calls:
        logger.info(
            "turn_scheduler: wake %s for %s failed after %d model call(s) — "
            "not retried (a retry would redo billed work)",
            turn_id, session_id, calls,
        )
        return False

    await _drop_pooled_client(session_id)
    if task_registry.stop_invalidated(session_id, generation):
        return False
    # Deletion removes the settled turn too. The client teardown above awaits
    # external work, so the settlement we read can have disappeared meanwhile.
    if await _wake_turn_deleted(session_id, turn_id):
        return False
    payload[WAKE_RETRY_KEY] = True
    retry = await asyncio.to_thread(
        _enqueue,
        session_id,
        "unpark",
        prompt=settled.get("prompt"),
        profile_id=settled.get("profile_id"),
        project_id=settled.get("project_id"),
        worktree_id=settled.get("worktree_id"),
        overrides=settled.get("overrides") or None,
        payload=payload,
        parent_turn_id=settled.get("id"),
        # Continues the dead turn, exactly like a failover retry: it must run
        # ahead of anything queued behind the wake, not after it.
        at_front=True,
    )
    if not retry.get("id"):
        return False  # another pre-model failure armed the durable breaker
    if task_registry.stop_invalidated(session_id, generation):
        # Stop can race the database enqueue itself; retire only our stale row.
        await asyncio.to_thread(turns_db.remove_queued_turn, retry["id"])
        return False
    note_wake_pending(session_id)
    logger.info(
        "turn_scheduler: wake %s for %s died with 0 model calls (%s) — "
        "re-enqueued once as turn %s on a fresh client",
        turn_id, session_id, settled.get("error"), retry["id"],
    )
    kick(session_id)
    return True


async def on_missing_working_directory(session_id: str, turn_id: str, path: str, reason: str) -> None:
    """Arm a durable, worker-local pre-model breaker before terminal fanout."""
    armed = await asyncio.to_thread(turns_db.block_missing_cwd, session_id, turn_id, path, reason)
    if not armed:
        return
    from app.db import sessions
    from app.core.sync_engine import sync_engine

    row = await asyncio.to_thread(sessions.get_session, session_id) or {}
    await _notify_dead_wake(session_id, {"error": reason, "payload": {
        "api_user_id": row.get("api_user_id"),
    }})
    try:
        await sync_engine.broadcast_user_session_updated(
            user_id=row.get("api_user_id") or "admin", session_id=session_id,
            updates={"status": row.get("status") or "failed"},
        )
    except Exception:
        logger.debug("Missing-cwd state broadcast failed for %s", session_id, exc_info=True)


async def _notify_dead_wake(session_id: str, settled: Dict[str, Any]) -> None:
    """Push the "your session went quiet" notification. Never raises."""
    payload = settled.get("payload") or {}
    try:
        from app.services.notification_service import emit_notification

        await emit_notification(
            payload.get("api_user_id") or "admin",
            severity="error",
            title="Session stalled",
            message=(
                "There was news of a background task, but the session could not be "
                "woken to read it. Send a message to pick it back up."
                + (f" Reason: {settled['error']}" if settled.get("error") else "")
            ),
            category="wake_failed",
            surface="notification",
            session_id=session_id,
            persist=True,
            push=True,
        )
    except Exception:  # noqa: BLE001
        logger.debug(
            "turn_scheduler: dead-wake notification failed for %s", session_id,
            exc_info=True,
        )


async def _maybe_auto_continue(
    session_id: str,
    settled: Dict[str, Any],
    terminal: Dict[str, Any],
) -> bool:
    """Policy (3): a turn the engine reports as ``needs_compaction`` gets ONE
    compact-then-continue pair (see :mod:`app.core.compact_continue`).

    Runs only when nothing is queued (the drain above returned first), so a
    message the owner already queued resumes the work instead. The pair is one
    atomic, idempotent admission keyed on the cut turn: a repeated settlement
    returns the pair it already made. Returns True when the pair exists.
    """
    from app.core import compact_continue
    from app.core.task_registry import task_registry

    generation = task_registry.stop_generation(session_id)
    if await _user_stopped(session_id):
        # A user stop settles the turn ``aborted`` without the outcome, but a
        # turn that completed in the instant Stop landed must not respawn the
        # session either.
        return False
    if not compact_continue.auto_continue_enabled():
        return False
    if not compact_continue.needs_compaction(terminal):
        return False
    if settled.get("state") == "parked":
        # Parked work continues through its unpark wake.
        return False
    if await asyncio.to_thread(turns_db.has_parked_message_continuation, session_id):
        # A second turn started beside a parked SendMessage continuation (any
        # turn of the session, not only the cut one) is what cost a worker its
        # parent (#123), so a pair is never admitted beside one.
        logger.info(
            "turn_scheduler: %s stopped at the context limit beside a parked "
            "SendMessage continuation — no compact-then-continue pair", session_id,
        )
        await _announce_paused_continuation(
            session_id, "a parked agent-message continuation is waiting in this chat",
        )
        return False

    link = (settled.get("payload") or {}).get(compact_continue.PAYLOAD_KEY) or {}
    # The cut turn is the continuation of an earlier generation when it carries
    # the link; an owner's turn starts again at 1.
    number = int(link.get("generation") or 0) + 1
    if number > compact_continue.MAX_GENERATIONS:
        logger.warning(
            "turn_scheduler: %s hit the context limit %d times in a row without "
            "a message from the owner — not compacting and continuing again",
            session_id, compact_continue.MAX_GENERATIONS,
        )
        await _announce_paused_continuation(
            session_id, "it reached the context limit too many times in a row",
        )
        return False

    payload = {
        **_context_payload(settled),
        **api_user_scope.follow_up(settled),
        "compact_first": True,
        compact_continue.PAYLOAD_KEY: {
            "interrupted_turn_id": settled.get("id"), "generation": number, "attempt": 1,
        },
    }
    turn = await asyncio.to_thread(
        _enqueue,
        session_id,
        compact_continue.SOURCE,
        prompt=compact_continue.AUTO_CONTINUE_PROMPT,
        profile_id=settled.get("profile_id"),
        project_id=settled.get("project_id"),
        worktree_id=settled.get("worktree_id"),
        # Continue under the settled turn's own per-turn settings (same rule as
        # the failover retry and the unpark wake).
        overrides=settled.get("overrides") or None,
        payload=payload,
        command_id=f"{compact_continue.COMMAND_PREFIX}{settled.get('id')}",
        parent_turn_id=settled.get("id"),
    )
    if not turn.get("id"):
        return False  # Stop or a filesystem breaker refused the admission
    if task_registry.stop_invalidated(session_id, generation):
        # Stop can race the admission itself; retire only our own rows.
        await asyncio.to_thread(_retire_pair, turn)
        return False
    logger.info(
        "turn_scheduler: %s stopped at the context limit (turn %s) — compaction "
        "%s then continuation %s (generation %d)",
        session_id, settled.get("id"),
        (turn.get("payload") or {}).get("compact_before_turn_id"), turn["id"], number,
    )
    kick(session_id)
    return True


def _retire_pair(continuation: Dict[str, Any]) -> None:
    """Abort both still-queued rows of a compact-then-continue pair."""
    compact_id = (continuation.get("payload") or {}).get("compact_before_turn_id")
    for turn_id in (compact_id, continuation.get("id")):
        if turn_id:
            turns_db.remove_queued_turn(turn_id, "stopped")


async def _announce_paused_continuation(session_id: str, reason: str) -> None:
    """Say on the session that the cut-off work did not resume by itself."""
    from app.core import wakeup_service

    await wakeup_service.announce_note(
        session_id,
        "The work stopped at the context limit and could not continue "
        f"automatically ({reason}). Send a message to pick it back up.",
        reason=reason, source="auto_continue",
    )


async def _announce_context_limit(session_id: str, *, failed: bool = False) -> None:
    """Say on the session that the emergency compaction did not compact:
    it freed nothing, or it failed (``failed``), and what the owner can do."""
    from app.core import wakeup_service

    why = (
        "the emergency compaction failed before it could free any room"
        if failed else
        "even the emergency compaction could not free any room"
    )
    await wakeup_service.announce_note(
        session_id,
        f"This chat is at its context limit: the work stopped there, and {why}, "
        "so it did not continue by itself. To carry on, send a short message "
        "saying what to do next (or ask for a compaction again), or start a new "
        "chat and hand the work over to it.",
        reason="context_limit_failed" if failed else "context_limit",
        source="auto_continue",
    )


async def _gate_continuation(session_id: str, row: Dict[str, Any]) -> bool:
    """Decide a front-of-queue compact-then-continue continuation. True when
    it may start; otherwise it was dropped, retried or left waiting (and any
    successor is kicked)."""
    from app.core import compact_continue

    verdict = await asyncio.to_thread(_continuation_verdict, session_id, row)
    link = row["payload"].get(compact_continue.PAYLOAD_KEY) or {}
    if verdict == "run":
        compact_id = row["payload"].get("compact_before_turn_id") or ""
        _, mechanism = await asyncio.to_thread(_compaction_outcome, session_id, compact_id)
        logger.info(
            "turn_scheduler: continuation %s of %s starts after %s compaction %s (%s)",
            row["id"], session_id, "emergency" if link.get("emergency") else "Fluid",
            compact_id, mechanism or "unknown mechanism",
        )
        return True
    if verdict == "wait":
        return False
    if verdict in ("retry", "emergency"):
        emergency = verdict == "emergency"
        attempt = int(link.get("attempt") or 1) + (0 if emergency else 1)
        compact = await asyncio.to_thread(
            turns_db.retry_pair_compaction, row["id"], attempt, emergency=emergency,
        )
        logger.warning(
            "turn_scheduler: compaction before continuation %s of %s %s — %s is turn %s",
            row["id"], session_id,
            "reclaimed nothing or failed every attempt" if emergency else "failed",
            "the emergency compaction" if emergency else f"attempt {attempt}",
            (compact or {}).get("id"),
        )
        if compact is not None:
            kick(session_id)
            return False
        # Refused (Stop, a missing working directory) or already gone: never
        # leave the continuation at the front with nothing to wait for.
        verdict = "failed"
    reason = {
        "owner": "superseded_by_owner",
        "limit": "context_limit",
    }.get(verdict, "compaction_failed")
    removed = await asyncio.to_thread(turns_db.remove_queued_turn, row["id"], reason)
    logger.info(
        "turn_scheduler: continuation %s of %s not started (%s)", row["id"], session_id, reason,
    )
    if removed is not None and verdict == "limit":
        compact_id = row["payload"].get("compact_before_turn_id") or ""
        result = (
            await asyncio.to_thread(_compaction_result, session_id, compact_id)
            if compact_id else "failed"
        )
        await _announce_context_limit(session_id, failed=result == "failed")
    elif removed is not None and verdict != "owner":
        # A message from the owner already resumes the work; otherwise say why
        # nothing did.
        await _announce_paused_continuation(session_id, "the context could not be compacted")
    kick(session_id)
    return False


# Sources that re-run another turn: the retry reports the source of the turn
# it retries (``turn_provenance``).
RETRY_SOURCES = frozenset({"failover"})
_MAX_RETRY_CHAIN = 16


def turn_provenance(turn: Dict[str, Any]) -> tuple[Optional[str], Any]:
    """``(source, person_entered)`` of the row that began ``turn``'s retry chain.

    Both come from that row's own admission (``turns.entry_provenance``:
    ``True``, or why a person did not enter it), never
    from an accounting origin, so an automatic answer or a parked turn's
    automatic resume never reads as the owner typing. Blocking DB reads.
    """
    origin = _retry_chain_origin(turn)
    return origin.get("source"), turns_db.entry_provenance(origin)


def turn_answered_automatically(turn: Dict[str, Any]) -> bool:
    """Whether the row that began ``turn``'s retry chain is an answer Away mode
    gave. Blocking DB reads, like :func:`turn_provenance`."""
    return turns_db.automatic_answer(_retry_chain_origin(turn))


def _retry_chain_origin(turn: Dict[str, Any]) -> Dict[str, Any]:
    """The row a failover retry chain started from (``turn`` itself otherwise)."""
    row = turn
    for _ in range(_MAX_RETRY_CHAIN):
        parent_id = row.get("parent_turn_id")
        if row.get("source") not in RETRY_SOURCES or not parent_id:
            break
        try:
            parent = turns_db.get_turn(parent_id)
        except Exception:  # noqa: BLE001 — a label, never a failed turn
            logger.debug("effective_turn_source: parent %s unreadable", parent_id, exc_info=True)
            break
        if not parent:
            break
        row = parent
    return row


def _enqueue(session_id: str, source: str, **kwargs: Any) -> Dict[str, Any]:
    """Thin sync wrapper so policy enqueues run off the event loop uniformly."""
    return turns_db.enqueue_turn(session_id, source, **kwargs)


# ---------------------------------------------------------------------------
# on_task_terminal — policy (4) unpark
# ---------------------------------------------------------------------------

def _frames_owners(frames: List[Dict[str, Any]]) -> bool:
    """Whether the owner asked for the work ``frames`` report, in an API key's
    chat (``api_user_scope.mark_frames``). False in every other chat."""
    return api_user_scope.owner_asked({"pending_frames": frames}, "unpark")


def _queued_unpark_turn(session_id: str, owners: bool = False) -> Optional[Dict[str, Any]]:
    """The session's front-most still-``queued`` ``source=unpark`` wake, if any
    (there is at most one by construction — near-simultaneous completions batch
    into it; in an API key's chat, one for the key's work and one for the
    owner's, and ``owners`` says which). PUMP wakes (``source=unpark_pump``) are deliberately excluded — the
    own lane never merges into a pump turn and vice-versa. So is one a Stop is
    still settling: it is removed with everything merged into it."""
    for turn in turns_db.get_queued_turns(session_id, skip_stopped=True):
        if turn.get("source") == "unpark":
            payload = turn.get("payload") or {}
            if not payload.get("api_user_id") or api_user_scope.owner_asked(payload, "unpark") == owners:
                return turn
    return None


def discard_queued_task_wakes(session_id: str, task_ids: List[str]) -> int:
    """Remove canceled tasks from queued ``source=unpark`` turns.

    Stop marks each task wake-suppressed before calling this function, closing the
    late-frame race. This handles the other side of that race: a terminal frame
    may already have queued a wake immediately before suppression. An all-canceled
    wake is aborted; a mixed wake is rebuilt with only unrelated results.

    Returns the number of queued turns changed. Guarded DB operations make this
    safe when a wake concurrently leaves the queue.
    """
    canceled = {task_id for task_id in task_ids if task_id}
    if not session_id or not canceled:
        return 0

    changed = 0
    for turn in turns_db.get_queued_turns(session_id):
        if turn.get("source") != "unpark":
            continue
        payload = dict(turn.get("payload") or {})
        pending = list(payload.get("pending_frames") or [])
        recorded_ids = list(payload.get("task_ids") or [])
        if not (
            canceled.intersection(recorded_ids)
            or any(frame.get("task_id") in canceled for frame in pending)
        ):
            continue

        remaining = [
            frame for frame in pending if frame.get("task_id") not in canceled
        ]
        if not remaining:
            if turns_db.remove_queued_turn(turn["id"]) is not None:
                changed += 1
                # Peer messages held into this wake still wait for the next one.
                _restore_held_peer_messages(
                    session_id, payload.get("held_peer_messages") or "",
                )
            continue

        remaining_ids = [
            task_id for task_id in recorded_ids if task_id not in canceled
        ]
        payload["pending_frames"] = remaining
        payload["task_ids"] = remaining_ids
        prompt = _unpark_prompt(remaining, payload)
        if turns_db.update_queued_turn_prompt(turn["id"], prompt, payload) is not None:
            changed += 1
    return changed


def _session_has_parked_turn(session_id: str) -> bool:
    """True iff the session currently has a ``parked`` turn.

    A background sub-agent/shell only outlives its turn by PARKING it, so a
    parked turn is the observable "the parent is at rest waiting on background
    work" signal."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT 1 FROM turns WHERE session_id=%s AND state='parked' LIMIT 1",
            (session_id,),
        )
        return cursor.fetchone() is not None


# A frame is "richer" than a stored one when it POPULATES any content field
# the stored frame left falsy. Purely additive — it never demotes a populated
# field to empty. Used to upgrade a bare TaskUpdated-built wake (task_id/status/
# tool_use_id only) in place when the rich TaskNotification frame arrives after.
_RICHNESS_FIELDS = ("output_file", "summary", "usage")


def _frame_is_richer(incoming: Dict[str, Any], stored: Dict[str, Any]) -> bool:
    """True iff ``incoming`` fills any of ``{output_file, summary, usage}`` that
    ``stored`` leaves falsy."""
    return any(
        incoming.get(f) and not stored.get(f) for f in _RICHNESS_FIELDS
    )


#: ``reason`` on a frame the park watchdog delivered on a task's behalf
#: (``startup_reconcile.PARK_WATCHDOG_REASON``; a literal here to avoid the
#: import cycle).
_FORCED_FRAME_REASON = "park_watchdog"


def _replaces_forced_frame(incoming: Dict[str, Any], stored: Dict[str, Any]) -> bool:
    """True iff ``stored`` was forced by the park watchdog and ``incoming`` is
    the task's own terminal: the real report wins over the app's stand-in."""
    return (stored.get("reason") == _FORCED_FRAME_REASON
            and incoming.get("reason") != _FORCED_FRAME_REASON)


def _completion_key(frame: Dict[str, Any]) -> tuple:
    return (frame.get("task_id"), frame.get("agent_message_turn_id"),
            frame.get("task_incarnation"))


def current_task_frames(session_id: str, frames: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Drop receipts for a replaced start, before engine/card/model-delivery writes."""
    from app.core.task_registry import task_registry

    return [frame for frame in frames if task_registry.matches_task_incarnation(
        session_id, frame.get("task_id"), frame.get("task_incarnation"),
    )]


def _dedupe_frames_by_task_id(
    frames: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Collapse duplicate completions, keeping distinct continuation reports.

    A task can produce several terminal frames in a single wake batch — a bare
    ``TaskUpdated`` and the rich ``TaskNotification`` that follows it, or the same
    frame arriving down two seams — and each would otherwise become its own
    ``<task-notification>`` block carrying the same result. The richer frame wins
    (:func:`_frame_is_richer`) and keeps the FIRST occurrence's position, so batch
    order is preserved. Frames with no task_id cannot be identified and are all
    kept.
    """
    out: List[Dict[str, Any]] = []
    index: Dict[tuple, int] = {}
    for frame in frames:
        task_id = frame.get("task_id") if isinstance(frame, dict) else None
        if not task_id:
            out.append(frame)
            continue
        key = _completion_key(frame)
        seen = index.get(key)
        if seen is None:
            index[key] = len(out)
            out.append(frame)
        elif _frame_is_richer(frame, out[seen]):
            out[seen] = frame
    return out


# ---------------------------------------------------------------------------
# Held peer messages — a parked parent is not woken for an interim message
# ---------------------------------------------------------------------------
#
# Progress notes (#960). An agent message carries a kind (``fluid.context.peer.
# MESSAGE_KINDS``): result, needs_decision and alert wake an idle or parked
# receiver at once; ``progress`` does not. Every kind reaches a BUSY receiver
# at its next tool boundary (``SessionRuntime.steer_pending``), as before.
#
# A progress note is queued like any agent message (its kind on the row's
# payload, ``AGENT_MESSAGE_KIND_KEY``), so producers, receipts and restart
# recovery stay one path. Whenever the receiver has no live turn,
# :func:`hold_queued_progress` moves its queued progress rows, in one
# transaction, into ONE ``pending_wakeups`` row per session
# (``source=HELD_PEER_SOURCE``) that has no timer (``NEVER_FIRE_AT``). It runs
# on admission, on every kick, and when a turn settles (a busy receiver whose
# turn ended before a boundary took the note). Rows written by releases that
# held every message keep their own promotion deadline and still drain.
#
# Held messages ride the parent's NEXT turn, however that turn starts:
#
# * a queued turn of any source (user message, unpark, promotion, agent
#   message, scheduled wakeup): the pump takes them at start
#   (:func:`fold_held_peer_messages_for_turn`); an unpark, promotion or urgent
#   wake that already carries some in its payload gets only the rest;
# * a completion steered into a live turn carries them in the same steer
#   (:func:`_try_steer_terminal_notification`); a steer the turn never
#   delivers puts them back for the wake that replaces it;
# * an actionable message (result, needs_decision, alert) takes them along
#   into its own wake;
# * a worker that sent them ends its run: they become a
#   ``source="promotion"`` turn (:func:`release_held_progress_from`), unless
#   the receiver dispatched it, whose completion wake carries them;
# * a legacy row's deadline fires: the wakeup service promotes them
#   (:func:`promote_held_peer_messages`).
#
# Each held message carries an id (:func:`_held_entry`). Every path that
# delivers held messages records their ids for the session, and every take
# drops ids already delivered, so a message is delivered once and only once
# even when a restore puts back text that a turn already carried.
#
# A message that arrives while a turn is live is not held at all, even when
# the park has not settled yet (the unpark wake was just claimed, or a user
# turn runs beside the background work). The receiver is running, so the
# message queues as an ordinary agent message and joins that live turn at its
# next tool boundary (``SessionRuntime.steer_pending``). If the turn ends
# before a boundary takes it, a progress row is held then; any other kind
# runs as a turn of its own.
#
# Policy defaults (deliberate, not configurable):
#
# * Stop drops held messages: ``query_session_lifecycle.enter_user_stop``
#   cancels every pending wakeup of the session, this row included, and a
#   stopped session refuses new holds.
# * New holds have no timer (``wakeup_service.NEVER_FIRE_AT``). A legacy
#   row keeps its deadline (:data:`HELD_PEER_PROMOTION_SECONDS`, 10 minutes
#   from the FIRST held message); later messages do not extend it: the row
#   keeps the earliest ``fire_at`` (``wakeups_db.merge_session_wakeup``).
#
# A queued unpark wake that has not started yet takes a held message directly.
# Appends and takes run under the session's terminal-delivery lock, the lock
# unpark merges already hold, so no message is written twice or dropped.

#: :func:`on_agent_message`'s answer when it held the message.
HELD = "held"
#: The kind that does not wake an idle receiver (``fluid.context.peer``).
PROGRESS_KIND = "progress"

#: How long a held message waits for the parent's own wake before it is
#: promoted to a wake of its own. Fixed; later messages do not extend it.
HELD_PEER_PROMOTION_SECONDS = 600.0

_NOT_PARKED = object()

_PROMOTED_PEER_HEADER = (
    "Messages from other agents held for this session's next wake, delivered now "
    "because none came in time (background work may still be running), oldest first. "
    "Agent messages, not owner messages:"
)
_RELEASED_PEER_HEADER = (
    "Progress notes from other agents, held while this session was not working and "
    "delivered now because their sender stopped, oldest first. Agent messages, not "
    "owner messages; information only:"
)

#: The id line in front of each held message, with the sending session when
#: it is known (:func:`release_held_progress_from`). Stripped when rendered.
#: The id ends with the length of the message, so nothing in a message's own
#: text is ever read as such a line (:func:`_held_entries`).
_HELD_MARK_RE = re.compile(
    r"^\[held-peer-message ([A-Za-z0-9_-]+)(?: sender=([A-Za-z0-9_.:-]+))?\]$", re.M,
)
_SENDER_RE = re.compile(r"\A[A-Za-z0-9_.:-]{1,200}\Z")

#: ``turns.payload`` key for an agent message's kind; absent means alert.
AGENT_MESSAGE_KIND_KEY = "agent_message_kind"
#: ``stop_reason`` of a queued progress row moved into the held store.
HELD_PROGRESS_STOP_REASON = "held_progress"

#: How many delivered held-message ids each session remembers.
_DELIVERED_HELD_CAP = 512
_delivered_held: Dict[str, Dict[str, None]] = {}


#: Ends the id of a held message sent in work the owner asked for.
_HELD_OWNER_SUFFIX = "-owner"
_HELD_LENGTH_RE = re.compile(r"-n(\d{1,9})(-owner)?\Z")
_HELD_ENDINGS_RE = re.compile(r"(?:-n\d{1,9}|-owner)+\Z")


def _held_entry(prompt: str, *, key: Optional[str] = None, sender: Optional[str] = None,
                owner_asked: bool = False) -> str:
    """One formatted peer message, tagged with an id (fresh unless given) and
    its sending session when that is a plain id. The id also says whether the
    owner asked for the work it came from, so a merge or a move keeps it."""
    tag = f" sender={sender}" if sender and _SENDER_RE.match(sender) else ""
    key = (key or "hp_" + uuid4().hex) + (_HELD_OWNER_SUFFIX if owner_asked else "")
    return _join_entries([(key + tag, prompt.strip())])


def _held_asked(held: Optional[str]) -> Dict[str, Any]:
    """Who asked, on a wake whose only content is ``held``: the owner, when
    every message in it came from work they asked for."""
    keys = [key.partition(" ")[0] for key in _held_ids(held)]
    owners = bool(keys) and all(key.endswith(_HELD_OWNER_SUFFIX) for key in keys)
    return {api_user_scope.OWNER_ASKED_KEY: True} if owners else {}


def _held_entries(held: Optional[str]) -> List[tuple]:
    """``(id, text)`` for each message in ``held``, oldest first, duplicates
    dropped. The id keeps its ``sender=`` tag, so a rejoin carries it. Text
    written before ids existed becomes one entry keyed by its hash.

    A message ends where its length says. From the first one without a length
    (held before lengths existed) on, id lines are only looked for, and none of
    those messages counts as the owner's."""
    held = (held or "").strip()
    out: List[tuple] = []
    seen: Set[str] = set()
    while mark := _HELD_MARK_RE.match(held):
        length = _HELD_LENGTH_RE.search(mark.group(1))
        end = mark.end() + 1 + int(length.group(1)) if length else 0
        if not length or end > len(held) or held[end:end + 2] not in ("", "\n\n"):
            break
        key = (mark.group(1)[:length.start()] + (length.group(2) or "")
               + (f" sender={mark.group(2)}" if mark.group(2) else ""))
        text = held[mark.end() + 1:end]
        if text and key not in seen:
            seen.add(key)
            out.append((key, text))
        held = held[end:].strip()
    marks = list(_HELD_MARK_RE.finditer(held))
    lead = (held[:marks[0].start()] if marks else held).strip()
    if lead:
        key = "legacy-" + hashlib.sha1(lead.encode("utf-8")).hexdigest()[:16]
        out.append((key, lead))
        seen.add(key)
    for i, mark in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(held)
        text = held[mark.end():end].strip()
        key = (_HELD_ENDINGS_RE.sub("", mark.group(1))
               + (f" sender={mark.group(2)}" if mark.group(2) else ""))
        if text and key not in seen:
            seen.add(key)
            out.append((key, text))
    return out


def _join_entries(entries: List[tuple]) -> str:
    parts = []
    for key, text in entries:
        # An older worker knows no lengths, and looks for id lines in the text.
        text = _HELD_MARK_RE.sub(r"> \g<0>", text)
        name, space, sender = key.partition(" ")
        owner = _HELD_OWNER_SUFFIX if name.endswith(_HELD_OWNER_SUFFIX) else ""
        parts.append(f"[held-peer-message {name.removesuffix(owner)}-n{len(text)}{owner}{space}{sender}]\n{text}")
    return "\n\n".join(parts)


def measured_held(held: Optional[str]) -> str:
    """``held`` with a length on every message, so one stored before lengths were
    says nothing about a message joined after it."""
    return _join_entries(_held_entries(held))


def _held_ids(held: Optional[str]) -> List[str]:
    return [key for key, _ in _held_entries(held)]


def _delivered_held_ids(session_id: str) -> Set[str]:
    return set(_delivered_held.get(session_id) or ())


def _mark_held_delivered(session_id: str, ids: List[str]) -> None:
    if not ids:
        return
    seen = _delivered_held.setdefault(session_id, {})
    for key in ids:
        seen.pop(key, None)
        seen[key] = None
    while len(seen) > _DELIVERED_HELD_CAP:
        seen.pop(next(iter(seen)))


def _unmark_held_delivered(session_id: str, ids: List[str]) -> None:
    seen = _delivered_held.get(session_id)
    if seen:
        for key in ids:
            seen.pop(key, None)


def _undelivered(session_id: str, held: Optional[str], skip: Set[str] = frozenset()) -> str:
    """``held`` without the messages already delivered to the session or
    listed in ``skip``."""
    delivered = _delivered_held_ids(session_id) | set(skip)
    return _join_entries([
        (key, text) for key, text in _held_entries(held) if key not in delivered
    ])


def _held_notes(held: Optional[str]) -> List[tuple]:
    """``(sender, content, provenance)`` per held message, oldest first."""
    out = []
    for _, text in _held_entries(held):
        match = _HELD_OPEN_RE.match(text)
        if match:
            opening = match.group(3)
            provenance = ("parent" if "parent assignment update" in opening
                          else "same-owner" if "same-owner session delegation" in opening
                          else "peer")
            out.append((match.group(2), match.group(4), provenance))
        else:
            out.append(("Agent", text, "peer"))
    return out


def _held_peer_block(held: str, *, promoted: bool = False, released: bool = False) -> str:
    """ONE compact reminder for held messages: oldest first, one line each."""
    from fluid.context.peer import HELD_NOTES_HEADER, held_notes_block

    header = (_PROMOTED_PEER_HEADER if promoted else _RELEASED_PEER_HEADER if released
              else HELD_NOTES_HEADER)
    return held_notes_block(_held_notes(held), header)


def _join_held(*parts: Optional[str]) -> str:
    return "\n\n".join(p for p in map(measured_held, parts) if p)


def _unpark_prompt(frames: List[Dict[str, Any]], payload: Dict[str, Any]) -> str:
    """An unpark wake's prompt: its task notifications, then any held peer
    messages. Every rebuild of a queued unpark goes through here so a merged
    frame never drops a held message."""
    prompt = _build_task_notification_prompt(frames)
    held = (payload or {}).get("held_peer_messages")
    return f"{prompt}\n\n{_held_peer_block(held)}" if held else prompt


def _terminal_delivery_lock(session_id: str) -> asyncio.Lock:
    return _terminal_delivery_locks.setdefault(session_id, asyncio.Lock())


def _allowed_held(session_id: str, held: str) -> str:
    """Old progress notes may predate the Agent fence. Only carry Task notes
    backed by a real held turn here, never trust a sender tag in the text."""
    from app.core import owner_agent
    if not held or session_id not in owner_agent.private_conversation_ids():
        return held
    allowed = []
    for key, text in _held_entries(held):
        turn_id = key.partition(" ")[0].removeprefix("hp_").removesuffix(_HELD_OWNER_SUFFIX)
        row = turns_db.get_turn(turn_id)
        if (row and row["session_id"] == session_id and row.get("stop_reason") == HELD_PROGRESS_STOP_REASON
                and (row.get("payload") or {}).get("task_peer_sender") and row["prompt"].strip() == text):
            allowed.append((key, text))
    return _join_entries(allowed)


def _check_carried_notes(turn_id: str) -> Optional[Dict[str, Any]]:
    """Check a wake already bundled before upgrade, under the same lock as
    unpark merges. Keep the actual completion or urgent Task message."""
    row = turns_db.get_turn(turn_id)
    if not row or row["state"] != "queued":
        return None
    payload = row["payload"]
    held = payload.get("held_peer_messages")
    allowed = _allowed_held(row["session_id"], held)
    if held == allowed:
        return row
    if allowed:
        payload["held_peer_messages"] = allowed
    else:
        payload.pop("held_peer_messages", None)
    if row["source"] == "unpark":
        prompt = _unpark_prompt(payload.get("pending_frames") or [], payload)
    elif row["source"] == "promotion":
        prompt = _held_peer_block(allowed, promoted=True) if allowed else ""
    else:
        # Urgent Task messages prepend the held block to the sender's message.
        prefix = _held_peer_block(held) + "\n\n"
        prompt = row["prompt"][len(prefix):] if row["prompt"].startswith(prefix) else ""
        if prompt and allowed:
            prompt = _held_peer_block(allowed) + "\n\n" + prompt
    if not prompt:
        return {**row, "prompt": ""}  # nothing left to run
    return turns_db.update_queued_turn_prompt(turn_id, prompt, payload)


async def _take_held(session_id: str, owners: Optional[bool] = None) -> Optional[str]:
    """Remove the session's held messages from the durable store and return
    them, oldest first. Three answers: the messages taken; "" when there is
    nothing to deliver (none held, all delivered already, or refused); None
    when it could not decide, with NOTHING taken. Messages already delivered
    to the session are dropped. Caller holds the terminal lock.
    ``owners`` as in :func:`_take_held_peer_messages`.

    Decides first, takes second (:func:`held_delivery_refusal`): with nothing
    held nothing is read beyond the store (main's own reads, which raise as
    they always did); a refusal takes them and records them as refused; a
    check that cannot finish takes nothing, so the messages stay in the store.
    No path deletes a held message before it is known to be delivered or refused.
    """
    from app.core import wakeup_service
    from app.db import wakeups as wakeups_db

    if not await asyncio.to_thread(
            wakeups_db.session_has_pending, session_id, wakeup_service.HELD_PEER_SOURCE):
        return ""
    if await asyncio.to_thread(api_user_scope.held_notes_wait, session_id):
        return ""
    try:
        refusal = await held_delivery_refusal(session_id)
    except Exception:  # noqa: BLE001 — inconclusive: take nothing, they stay held
        logger.warning(
            "turn_scheduler: could not check whether %s may receive its held agent "
            "messages; they stay held", session_id, exc_info=True,
        )
        return None
    rows = await wakeup_service.take_session_wakeups(
        session_id, wakeup_service.HELD_PEER_SOURCE,
        *([lambda text: _split_held(text, owners)] if owners is not None else []),
    )
    held = _undelivered(session_id, _join_held(*(row.get("prompt") for row in rows)))
    if held:
        try:
            held = await asyncio.to_thread(_allowed_held, session_id, held)
        except Exception:
            _restore_held_peer_messages(session_id, held)
            raise
    if refusal and held.strip():
        refuse_held_peer_messages(session_id, held, refusal)
        return ""
    return held


def _held_by_requester(held: str) -> Dict[bool, str]:
    """``held`` as the messages from work the owner asked for (True), and the rest."""
    parts: Dict[bool, List[tuple]] = {False: [], True: []}
    for key, text in _held_entries(held):
        parts[key.partition(" ")[0].endswith(_HELD_OWNER_SUFFIX)].append((key, text))
    return {owners: _join_entries(entries) for owners, entries in parts.items()}


def _split_held(held: str, owners: bool) -> tuple:
    """``held`` as the messages for a turn of one requester, and the other's."""
    parts = _held_by_requester(held)
    return parts[owners], parts[not owners]


async def _take_held_peer_messages(session_id: str, owners: Optional[bool] = None) -> str:
    """:func:`_take_held` for a delivery point that has a later one: a take
    that cannot decide leaves the messages held and returns "", and the turn
    they would have ridden runs without them. Its callers are the fold at a
    turn start, an urgent message's wake and an unpark wake (each starts a
    turn whose own fold takes them again) and a steer into a live turn (the
    receiver's next turn takes them). The terminal release has no later one
    and uses :func:`_take_held` itself (:func:`_release_held_to`).

    ``owners``: whose turn it is, in an API key's chat. Messages from the
    other's work stay held for a turn of theirs."""
    return await _take_held(session_id, owners) or ""


async def held_delivery_refusal(session_id: str) -> Optional[str]:
    """Whether this chat may receive its held agent messages now: None to
    deliver, or the refusal. Call it BEFORE taking them.

    A message held while a personal Google sign-in row allowed unattended
    use must not ride a later turn once the owner restored the guard: it is
    checked again where it would be delivered, with the rule and refusal
    its sender gets before queueing (``antigravity.agent_message_refusal``).
    Every other row, and this row with unattended use allowed, delivers.

    Raises when the chat or its provider cannot be read (inconclusive): the
    caller takes nothing, and the turn the messages would have ridden (the
    owner's own message included) runs without them.
    """
    from app.core import antigravity
    from app.db import sessions

    row = await asyncio.to_thread(sessions.get_session, session_id)
    return await asyncio.to_thread(antigravity.agent_message_refusal, row, fail_closed=True)


def refuse_held_peer_messages(session_id: str, held: str, refusal: str) -> None:
    """Record taken ``held`` messages as refused: never delivered, never
    retried, and each sender still running is told. Call on the loop.
    Messages already delivered to the session are skipped (never "not sent")."""
    keys = _held_ids(_undelivered(session_id, held))
    if not keys:
        return
    _mark_held_delivered(session_id, keys)
    senders = {key.split(" sender=", 1)[1] for key in keys if " sender=" in key}
    logger.info(
        "turn_scheduler: %d held agent message(s) for %s refused: its provider takes "
        "turns only from the owner", len(keys), session_id,
    )
    for sender in senders:
        # Off the terminal lock: telling a sender is delivery to another session.
        task = asyncio.get_running_loop().create_task(_tell_refused_sender(sender, session_id, refusal))
        _kick_tasks.add(task)
        task.add_done_callback(_kick_done)


async def _tell_refused_sender(sender: str, receiver: str, refusal: str) -> None:
    """Tell a still-running sender its held message was refused. A sender
    that has ended is not woken for it; the refusal is logged above."""
    from app.core import agent_messaging, session_runtime

    if session_runtime.get_live_runtime(sender) is None:
        logger.info("turn_scheduler: sender %s of a refused message to %s has ended", sender, receiver)
        return
    try:
        await agent_messaging.deliver_message(sender, receiver, refusal, kind="alert")
    except Exception:  # noqa: BLE001 — the refusal is logged; nothing to retry
        logger.warning("turn_scheduler: could not tell %s its message was refused", sender, exc_info=True)


async def _hold_in_queued_unpark(session_id: str, held: str) -> Optional[Dict[str, Any]]:
    """Add ``held`` to a queued, not yet started unpark wake. None when there
    is none or it started before the guarded update."""
    existing = await asyncio.to_thread(_queued_unpark_turn, session_id, bool(_held_asked(held)))
    if existing is None:
        return None
    payload = dict(existing.get("payload") or {})
    payload["held_peer_messages"] = _join_held(payload.get("held_peer_messages"), held)
    prompt = await asyncio.to_thread(
        _unpark_prompt, list(payload.get("pending_frames") or []), payload,
    )
    return await asyncio.to_thread(
        turns_db.update_queued_turn_prompt, existing["id"], prompt, payload,
    )


async def _hold_peer_message(session_id: str, prompt: str) -> Any:
    """Hold one formatted peer message for a parked session.

    Returns :data:`HELD`, ``_NOT_PARKED`` when the session is not parked or
    has a live turn (the caller queues the message, and a live turn takes it
    at its next tool boundary), or None when the wakeup service refused
    because the user stopped the session.
    """
    from app.core import wakeup_service

    prompt = _held_entry(prompt)
    async with _terminal_delivery_lock(session_id):
        if not await asyncio.to_thread(_session_has_parked_turn, session_id):
            return _NOT_PARKED
        # A live turn next to the park means the parent's wake was just
        # claimed (or another turn runs beside its background work). The
        # receiver is running, so it reads the message mid-turn like any other
        # message; holding it would deliver it only after that turn ends.
        if await asyncio.to_thread(turns_db.get_live_turn, session_id) is not None:
            return _NOT_PARKED
        if await _hold_in_queued_unpark(session_id, prompt) is not None:
            logger.info(
                "turn_scheduler: peer message for parked %s held in its queued "
                "unpark wake", session_id,
            )
            return HELD
        context = await asyncio.to_thread(_latest_context_turn, session_id) or {}
        row = await wakeup_service.hold_peer_messages(
            session_id, prompt,
            delay_seconds=HELD_PEER_PROMOTION_SECONDS,
            profile_id=context.get("profile_id"),
            project_id=context.get("project_id"),
            model=(context.get("overrides") or {}).get("model"),
        )
    if not row:
        return None
    logger.info(
        "turn_scheduler: peer message for parked %s held (promotion in %.0fs)",
        session_id, max(0.0, float(row["fire_at"]) - time.time()),
    )
    return HELD


def _restore_held_peer_messages(session_id: str, held: str) -> None:
    """Put held messages back in the durable store after the wake that
    carried them was removed or never written. Sync (the discard path is
    sync); call it on the event loop thread so the timer is armed. Never
    raises."""
    if not held:
        return
    _unmark_held_delivered(session_id, _held_ids(held))
    try:
        from app.core import wakeup_service

        context = _latest_context_turn(session_id) or {}
        # No timer: they ride the next turn, as progress notes always do.
        wakeup_service.restore_held_peer_messages(
            session_id, held,
            delay_seconds=None,
            profile_id=context.get("profile_id"),
            project_id=context.get("project_id"),
            model=(context.get("overrides") or {}).get("model"),
        )
    except Exception:  # noqa: BLE001 — a discard must not fail on this.
        logger.warning(
            "turn_scheduler: could not restore held peer messages for %s",
            session_id, exc_info=True,
        )


async def promote_held_peer_messages(
    session_id: str, held: str, *, released: bool = False,
    wake_stop_seq: Optional[int] = None,
) -> Optional[str]:
    """Deliver held peer messages now, as a wake of their own.

    Called by the wakeup service after it claimed a legacy row whose
    promotion deadline fired, or with ``released`` when the notes' sender
    stopped (:func:`release_held_progress_from`). A queued unpark wake takes
    them if one is waiting; otherwise they become a ``source="promotion"``
    context wake. Returns the turn id, or None when nothing could be queued.

    Both callers decided before they took ``held``
    (:func:`held_delivery_refusal`): the timer before its claim, the release
    through :func:`_take_held` (:func:`_release_held_to`).
    """
    held = _undelivered(session_id, held)
    if not released:  # legacy timer; the release path already checked in _take_held
        held = await asyncio.to_thread(_allowed_held, session_id, held)
    if not held.strip():
        return None
    parts = _held_by_requester(held)
    if all(parts.values()):  # Each requester's messages wake the chat for them.
        ids = []
        for part in parts.values():
            try:
                ids.append(await promote_held_peer_messages(
                    session_id, part, released=released, wake_stop_seq=wake_stop_seq))
            except Exception:  # noqa: BLE001 — the other's messages still go
                logger.warning("turn_scheduler: promoting held messages for %s failed", session_id, exc_info=True)
                ids.append(None)
        if not any(ids):
            return None  # The caller puts all of them back.
        for turn_id, part in zip(ids, parts.values()):
            if not turn_id:
                _restore_held_peer_messages(session_id, part)
        return ids[0] or ids[1]
    async with _terminal_delivery_lock(session_id):
        # A timer's older text must not taint a newer queued wake. Keep that
        # claimed wake's own arm boundary through a separate durable admission.
        if wake_stop_seq is None:
            merged = await _hold_in_queued_unpark(session_id, held)
            if merged is not None:
                return merged["id"]
        turn = await _enqueue_context_wake(
            session_id, "promotion", [], [],
            _held_peer_block(held, promoted=not released, released=released),
            extra_payload={"held_peer_messages": held, **_held_asked(held),
                           **({"wake_stop_seq": wake_stop_seq} if wake_stop_seq is not None else {})},
        )
    if turn.get("id"):
        logger.info(
            "turn_scheduler: held peer messages for %s promoted to turn %s",
            session_id, turn["id"],
        )
        kick(session_id)
    return turn.get("id")


def _is_progress_row(row: Dict[str, Any]) -> bool:
    payload = row.get("payload") or {}
    return (row.get("source") == "agent_message"
            and payload.get(AGENT_MESSAGE_KIND_KEY) == PROGRESS_KIND)


def _move_progress_rows(session_id: str, rows: List[Dict[str, Any]]) -> List[str]:
    """Move queued progress rows into the held store; return the moved ids.

    One transaction per row: the guarded queued -> aborted removal (which
    records ``queue.cancelled``, retiring any pending row in the UI) and the
    merge into the store commit together, so a crash loses nothing and a row
    a boundary steered meanwhile is left alone.
    """
    from app.core import wakeup_service
    from app.db import session_events
    from app.db import wakeups as wakeups_db
    from app.db.base import transaction
    from app.db.stop_receipts import stopped_turns

    context = _latest_context_turn(session_id) or {}
    moved: List[str] = []
    for row in rows:
        if _private_peer_command(row):
            turns_db.remove_queued_turn(row["id"], "private_agent")
            continue
        payload = row.get("payload") or {}
        sender = payload.get("task_peer_sender") or payload.get("orchestration_sender")
        entry = _held_entry(row.get("prompt") or "", key=f"hp_{row['id']}", sender=sender,
                            owner_asked=api_user_scope.owner_asked(payload, row.get("source")))
        with transaction() as conn:
            if turns_db.remove_queued_turn(
                row["id"], HELD_PROGRESS_STOP_REASON, _conn=conn,
            ) is None:
                continue
            merged, replaced = wakeups_db.merge_session_wakeup(
                **wakeup_service.hold_merge_kwargs(
                    session_id, entry, profile_id=context.get("profile_id") or row.get("profile_id"),
                    project_id=context.get("project_id"),
                    model=(context.get("overrides") or {}).get("model"),
                ),
                _conn=conn,
            )
            # Read after the merge took its Stop sequence: a Stop before this read
            # keeps the note queued for its cleanup, a later one cancels the wake.
            if row["id"] in stopped_turns(conn.cursor(), session_id):
                conn.rollback()
                continue
        wakeup_service.after_hold_merge(merged, replaced)
        moved.append(row["id"])
    if moved:
        session_events.notify_session_write(session_id, "session_events")
    return moved


async def hold_queued_progress(session_id: str) -> List[str]:
    """Hold the session's queued progress notes while it has no live turn.

    Returns the ids of the queued rows held (#960). A live receiver keeps
    them queued: its next tool boundary takes every kind. A stopped receiver
    keeps them too; Stop's own queue cancellation retires them.
    """

    try:
        rows = [row for row in await asyncio.to_thread(turns_db.get_queued_turns, session_id, skip_stopped=True)
                if _is_progress_row(row)]
        if not rows or await _user_stopped(session_id):
            return []
        async with _terminal_delivery_lock(session_id):
            if await asyncio.to_thread(turns_db.get_live_turn, session_id) is not None:
                return []
            moved = await asyncio.to_thread(_move_progress_rows, session_id, rows)
    except Exception:  # noqa: BLE001 — a note left queued still runs; never lost
        logger.warning("turn_scheduler: holding progress notes failed for %s",
                       session_id, exc_info=True)
        return []
    if moved:
        logger.info(
            "turn_scheduler: %d progress note(s) for idle %s held for its next wake",
            len(moved), session_id,
        )
    return moved


async def release_held_progress_from(sender_id: str) -> int:
    """Deliver progress notes the worker ``sender_id`` left held when its run ended.

    Only a worker (a session a parent started, not a fork, or a delegated
    worker) releases: a chat's notes ride the receiver's next wake. A receiver that
    dispatched the sender as its own Task is skipped: the sender's
    completion, failure or stop wakes it, and that wake carries them. Every
    other receiver gets them as one wake now, so a note is never left waiting
    on a worker that will not send again. Returns the number of receivers
    woken.
    """
    from app.core import wakeup_service
    from app.core.task_registry import task_registry
    from app.db import sessions
    from app.db import wakeups as wakeups_db

    if not sender_id or not _SENDER_RE.match(sender_id):
        return 0
    try:
        sender = await asyncio.to_thread(sessions.get_session, sender_id) or {}
        # A fork also has a parent, but it is a chat of its own.
        if not (sender.get("is_worker") or (sender.get("parent_session_id")
                                            and sender.get("fork_point_message_index") is None)):
            return 0
        receivers = await asyncio.to_thread(
            wakeups_db.sessions_with_wakeup_text,
            wakeup_service.HELD_PEER_SOURCE, f" sender={sender_id}]",
        )
    except Exception:  # noqa: BLE001 — a lookup failure leaves them for the next wake
        logger.warning("turn_scheduler: held-note lookup failed for %s", sender_id, exc_info=True)
        return 0
    woken = 0
    for receiver in receivers:
        if receiver == sender_id or await asyncio.to_thread(
                task_registry.get_task, receiver, sender_id, durable=True) is not None:
            continue
        outcome = await _release_held_to(receiver)
        if outcome is None:
            # Due now, and nothing else may come for it: retry this release.
            _retry_held_release(receiver, sender_id)
        elif outcome:
            woken += 1
    return woken


#: Backoff of a terminal release that could not decide (:func:`_retry_held_release`).
_HELD_RELEASE_RETRY_BASE_SECONDS = 5.0
_HELD_RELEASE_RETRY_MAX_SECONDS = 120.0
#: The one retrying release per receiver. In-process only (see the function).
_held_release_retries: Dict[str, asyncio.Task] = {}
#: The ended senders each receiver's retry is owed for. In-process only.
_held_release_owed: Dict[str, Set[str]] = {}


def _holds_note_from(session_id: str, senders: Set[str]) -> bool:
    """Whether a held note from one of ``senders`` is still pending, not yet
    delivered, for ``session_id``. Reads the store (each held entry carries
    its ``sender=`` tag); raises when it cannot be read. Sync."""
    from app.core import wakeup_service
    from app.db import wakeups as wakeups_db

    rows = wakeups_db.get_session_wakeups(session_id, wakeup_service.HELD_PEER_SOURCE)
    held = _undelivered(session_id, _join_held(*(row.get("prompt") for row in rows)))
    return any(key.split(" sender=", 1)[1] in senders
               for key in _held_ids(held) if " sender=" in key)


async def _release_held_to(receiver: str, owed: Optional[Set[str]] = None) -> Optional[bool]:
    """Wake ``receiver`` with its held notes now: True when a turn was
    enqueued, False when there was nothing to deliver (or the promotion
    failed and they were put back, as before), None when it could not
    decide whether they may be delivered (nothing taken).

    ``owed`` (a retry): take only while a note from one of these ended
    senders is still held for the receiver; with none left it takes nothing
    and answers False. A read that fails answers None, never "none left"."""
    try:
        async with _terminal_delivery_lock(receiver):
            if owed is not None and not await asyncio.to_thread(_holds_note_from, receiver, owed):
                return False
            held = await _take_held(receiver)
    except Exception:  # noqa: BLE001 — the store read failed: nothing was taken
        logger.warning("turn_scheduler: could not take held notes for %s", receiver, exc_info=True)
        return None
    if held is None:
        return None
    if not held:
        return False
    try:
        turn_id = await promote_held_peer_messages(receiver, held, released=True)
    except Exception:  # noqa: BLE001
        turn_id = None
        logger.warning("turn_scheduler: releasing held notes for %s failed",
                       receiver, exc_info=True)
    if turn_id:
        return True
    _restore_held_peer_messages(receiver, held)
    return False


def _retry_held_release(receiver: str, sender: str) -> None:
    """Retry a terminal release for ``receiver`` that could not decide,
    owed because ``sender`` ended.

    One retry per receiver; a second ended sender whose release also cannot
    decide joins it while it has not finished, and otherwise starts a new
    one (a retry that finished but whose done callback is still pending is
    replaced, never joined). It delivers only while the release is still owed:
    before each take it checks, under the receiver's terminal lock, that a
    note from one of its ended senders is still held. None left (the
    receiver's own turn took them, a Stop or deletion removed them): it ends
    without taking, so a note from a sender still running is never woken by
    it. One left: it takes and promotes all the receiver's held notes, as
    the first release would have. It backs off from
    :data:`_HELD_RELEASE_RETRY_BASE_SECONDS` to
    :data:`_HELD_RELEASE_RETRY_MAX_SECONDS` while it cannot decide (a failed
    store read included). Every take runs under the receiver's terminal lock
    and deletes what it takes, so a retry and any other delivery never both
    deliver. In-process: a restart ends it, and the notes, still in the
    durable store, ride the receiver's next turn.
    """
    _held_release_owed.setdefault(receiver, set()).add(sender)
    current = _held_release_retries.get(receiver)
    # Join only a retry that will still read the owed set: one whose loop
    # returned but whose done callback has not run yet is replaced (that
    # callback then clears nothing, by the identity check in ``_done``).
    if current is not None and not current.done():
        return
    task = asyncio.get_running_loop().create_task(_held_release_retry_loop(receiver))
    _held_release_retries[receiver] = task
    _kick_tasks.add(task)

    def _done(done: asyncio.Task) -> None:
        if _held_release_retries.get(receiver) is done:
            _held_release_retries.pop(receiver, None)
            _held_release_owed.pop(receiver, None)
        _kick_done(done)

    task.add_done_callback(_done)


async def _held_release_retry_loop(receiver: str) -> None:
    attempt = 0
    while True:
        attempt += 1
        delay = min(_HELD_RELEASE_RETRY_BASE_SECONDS * (2 ** min(attempt - 1, 8)),
                    _HELD_RELEASE_RETRY_MAX_SECONDS)
        logger.info("turn_scheduler: held notes for %s could not be released; trying again "
                    "in %.0fs (attempt %d)", receiver, delay, attempt)
        await asyncio.sleep(delay)
        owed = set(_held_release_owed.get(receiver) or ())
        if await _release_held_to(receiver, owed) is None:
            continue
        # A sender that joined during that take was not checked: go again for it.
        joined = (_held_release_owed.get(receiver) or set()) - owed
        if not joined:
            return
        _held_release_owed[receiver] = joined
        attempt = 0


async def fold_held_peer_messages_for_turn(
    session_id: str, turn: Dict[str, Any], *, owners: Optional[bool] = None,
) -> str:
    """Take the held peer messages a starting turn must carry
    (``owners`` as in :func:`_take_held_peer_messages`).

    Called by the pump as ``turn`` starts, whatever its source. Messages the
    turn already carries in ``payload.held_peer_messages`` (an unpark,
    promotion or urgent wake) are recorded as delivered and not returned
    again; the rest of the store is taken, recorded and returned as raw held
    text for :func:`held_peer_block` ("" when there is nothing to add). The
    caller hands the result to :func:`restore_held_peer_messages` if the turn
    fails before the engine got its prompt.
    """
    carried = _held_ids(((turn or {}).get("payload") or {}).get("held_peer_messages"))
    _mark_held_delivered(session_id, carried)
    async with _terminal_delivery_lock(session_id):
        taken = await _take_held_peer_messages(session_id, owners)
    fresh = _undelivered(session_id, taken, set(carried))
    _mark_held_delivered(session_id, _held_ids(fresh))
    if fresh:
        logger.info(
            "turn_scheduler: %d held peer message(s) for %s ride turn %s",
            len(_held_ids(fresh)), session_id, (turn or {}).get("id"),
        )
    return fresh


def held_peer_block(held: str) -> str:
    """The system-reminder that carries ``held`` into a prompt."""
    return _held_peer_block(held)


#: One held entry's text: exactly what ``format_peer_message(...).strip()``
#: produced. The body cannot hold a marker of its own (it was defanged).
_HELD_ENVELOPE_RE = re.compile(
    r"\A\[agent message from=(['\"])(.*?)\1 — [^\n]*\]\n(.*)\n\[/agent message\]\Z",
    re.S,
)
#: The same envelope with the host-authored opening kept (for provenance).
_HELD_OPEN_RE = re.compile(
    r"\A\[agent message from=(['\"])(.*?)\1 — ([^\n]*)\]\n(.*)\n\[/agent message\]\Z",
    re.S,
)


def held_peer_deliveries(held: str) -> List[Dict[str, str]]:
    """``{"sender", "content"}`` for each message in ``held``, oldest first.

    For the transcript only: a turn that carries held messages without
    recording them in its own prompt notes each one as an attributed agent
    message instead, so the user sees who said what."""
    out: List[Dict[str, str]] = []
    for _, text in _held_entries(held):
        match = _HELD_ENVELOPE_RE.match(text)
        if match:
            out.append({"sender": match.group(2), "content": match.group(3)})
        else:
            out.append({"sender": "Agent", "content": text})
    return out


def restore_held_peer_messages(session_id: str, held: str) -> None:
    """Public form of :func:`_restore_held_peer_messages` for the pump."""
    _restore_held_peer_messages(session_id, held)


_message_resume_locks: WeakValueDictionary = WeakValueDictionary()


def message_resume_lock(session_id: str) -> asyncio.Lock:
    # Admission and retirement share this lock, not execution: messages still
    # queue independently while another continuation runs or waits on children.
    return _message_resume_locks.setdefault(session_id, asyncio.Lock())


async def on_agent_message(
    session_id: str, sender: str, text: str, *, reply_to: str | None = None,
    urgent: bool = False, extra_payload: Dict[str, Any] | None = None,
    kind: str | None = None,
) -> str | None:
    """Queue a peer message for ``session_id``.

    Returns the queued turn's id, :data:`HELD` when a ``progress`` note was
    held for a receiver with no live turn (it rides its next wake), or None
    when the receiver was stopped. Every other kind wakes an idle or parked
    receiver; a missing kind or ``urgent`` is ``alert``. ``extra_payload``
    rides a worker continuation's turn (``reply_to`` set): a usage-limit
    resume marks its continuation with it (#1831).
    """
    from app.core import restart_fence
    from app.core.worker_checkout import WorkerCheckoutError

    # Admitted before the first await (#1121): a resume restores a checkout
    # and re-registers the worker, which an idle restart must not cut short.
    # Refused like a checkout that cannot be restored, so every caller already
    # turns it into a retryable refusal without enqueuing anything.
    try:
        admission = restart_fence.admit("agent message")
    except restart_fence.AdmissionClosed as exc:
        raise WorkerCheckoutError(str(exc)) from None
    try:
        return await _on_agent_message_admitted(
            session_id, sender, text, reply_to=reply_to, urgent=urgent,
            extra_payload=extra_payload, kind=kind, admission=admission)
    finally:
        admission.release()


async def _on_agent_message_admitted(
    session_id: str, sender: str, text: str, *, reply_to: str | None,
    urgent: bool, extra_payload: Dict[str, Any] | None, kind: str | None,
    admission: Any,
) -> str | None:
    from app.core import archive_guard
    from app.core.task_registry import task_registry

    if await asyncio.to_thread(turns_db.get_cwd_failure, session_id):
        return None
    if await archive_guard.is_archived_async(session_id):
        archive_guard.log_dropped(session_id, "agent_message", f"from {sender}")
        return None
    generation = task_registry.stop_generation(session_id)
    owner_generation = task_registry.stop_generation(reply_to) if reply_to else None
    async with message_resume_lock(session_id):
        if (task_registry.stop_invalidated(session_id, generation)
                or (reply_to and task_registry.stop_invalidated(reply_to, owner_generation))):
            return None
        # Task rows can still say running after eviction or checkout cleanup.
        # Availability belongs to admission, not to that stale snapshot.
        from app.core.worker_checkout import restore_worker_checkout_async, WorkerCheckoutError
        from fluid.context.peer import message_kind

        # An idle progress note is held, not executed. Do not recreate a
        # checkout with no future finisher to reclaim it. Keep restoration
        # inside this lock: moving it out races finisher cleanup before enqueue.
        held_progress = (message_kind(kind, urgent) == PROGRESS_KIND
                         and await asyncio.to_thread(turns_db.get_live_turn, session_id) is None)
        if not held_progress:
            # Its Git work runs on in a thread if this awaiter is cancelled;
            # the admission stays held until it has finished (#1121).
            restore = admission.hold_until(asyncio.ensure_future(restore_worker_checkout_async(session_id)))
            restored, note = await asyncio.shield(restore)
            if not restored:
                raise WorkerCheckoutError(note or "Its dedicated checkout could not be restored; dispatch a new Task instead")
        return await _on_agent_message_locked(
            session_id, sender, text, reply_to=reply_to, urgent=urgent,
            continuation_payload=extra_payload, kind=kind,
        )


async def _on_agent_message_locked(
    session_id: str, sender: str, text: str, *, reply_to: str | None = None,
    urgent: bool = False, continuation_payload: Dict[str, Any] | None = None,
    kind: str | None = None,
) -> str | None:
    """Queue peer traffic that cannot join an app-owned live turn.

    Keep it separate from terminal task wakes: those merge their prompts from
    completion frames and must not overwrite a peer's progress message. The
    shared context-wake path preserves attribution, bindings, and Stop's latch.

    A result, question or alert wakes a receiver parked on background work
    immediately, just like an idle receiver. A ``progress`` note is queued
    the same way and then held at once unless the receiver has a live turn
    (:func:`hold_queued_progress`): it rides the receiver's next wake. Held
    messages from an older release still drain through their own deadline.
    ``urgent`` is ``alert``.
    """
    from fluid.context.peer import message_kind
    from fluid.context.peer import format_peer_message
    from fluid.tools.hardening import defang_harness_markers
    from app.core.task_registry import task_registry
    from app.core import provider_agent_supervisor as supervisor

    if not reply_to:
        # A later message can see the rearmed row before ANY continuation starts.
        # Its saved context still belongs to the original dispatch, so inherit
        # the live continuation owner, not just the last executed turn's payload.
        from app.core.agent_messaging import live_continuation_owner

        reply_to = live_continuation_owner(session_id)
    owner_generation = task_registry.stop_generation(reply_to) if reply_to else None
    if reply_to and await _user_stopped(reply_to):
        return None
    from app.core.agent_messaging import message_provenance_async
    provenance = await message_provenance_async(session_id, sender)
    prompt = format_peer_message(sender, defang_harness_markers(text), provenance).strip()
    extra_payload = (
        {**(continuation_payload or {}), "agent_message_reply_to": reply_to}
        if reply_to else None
    )
    # What goes on with a worker's own earlier work is no request of its own.
    asked = await asyncio.to_thread(
        api_user_scope.peer_stamp if continuation_payload is None else api_user_scope.message_asked,
        session_id, sender)
    if not reply_to:
        if await _user_stopped(session_id):
            return None
        if urgent:
            # Compatibility with messages held before immediate peer wakes:
            # carry those legacy rows whole, ahead of the newest message.
            async with _terminal_delivery_lock(session_id):
                earlier = await _take_held_peer_messages(
                    session_id, asked.get(api_user_scope.OWNER_ASKED_KEY) is True)
            if earlier:
                prompt = f"{_held_peer_block(earlier)}\n\n{prompt}"
                extra_payload = {"held_peer_messages": earlier}
    kind = message_kind(kind, urgent)
    if not (extra_payload or {}).get("held_peer_messages"):
        # Reporting ownership and live delivery are independent. A resumed
        # worker still takes an individual peer message at its next boundary;
        # retain its reply owner without making it an ordinary queued turn.
        # Bundled held messages must run whole, not just deliver the newest.
        extra_payload = {
            **(extra_payload or {}),
            "task_peer_sender": sender,
            "peer_message_content": defang_harness_markers(text),
        }
    extra_payload = {**asked, **(extra_payload or {}), AGENT_MESSAGE_KIND_KEY: kind}
    if asked or continuation_payload is not None:
        from app.db import sessions as sessions_db

        extra_payload = dict(await asyncio.to_thread(
            lambda: api_user_scope.worker_payload(
                sessions_db.get_session(session_id), "agent_message", extra_payload)))
    try:
        turn = await _enqueue_context_wake(
            session_id, "agent_message", [], [], prompt,
            extra_payload=extra_payload,
        )
    except Exception:
        # The held messages taken above exist nowhere else.
        if urgent and not reply_to:
            _restore_held_peer_messages(
                session_id, (extra_payload or {}).get("held_peer_messages") or "",
            )
        raise
    if turn.get("id") and kind == PROGRESS_KIND and turn["id"] in await hold_queued_progress(session_id):
        # Not even a finished worker is resumed for a status note.
        return HELD
    if turn.get("id"):
        if reply_to:
            if task_registry.stop_invalidated(reply_to, owner_generation):
                await asyncio.to_thread(turns_db.remove_queued_turn, turn["id"])
                return None
            # A continuation's reply recipient is not necessarily its dispatcher.
            # Keep peer continuations reportable without creating parent edges.
            owner_provenance = (provenance if reply_to == sender else
                                await message_provenance_async(session_id, reply_to))
            task_registry.resume_task(reply_to, session_id,
                                      assignment_owner=owner_provenance == "parent",
                                      owner_asked=extra_payload.get(api_user_scope.OWNER_ASKED_KEY) is True)
            task_registry.mark_background_launch(reply_to, session_id)
            record = supervisor.get_worker(reply_to, session_id)
            # The worker's Stop generation at this admission: a turn that later
            # stands in for this continuation must not cross a Stop or archive.
            generation = task_registry.stop_generation(session_id)
            if record is None or not record.continuation_turn_id:
                supervisor.register_worker(supervisor.WorkerRecord(
                    parent_session_id=reply_to, worker_session_id=session_id,
                    task_id=session_id, tool_use_id=session_id, background=True,
                    continuation_turn_id=turn["id"], stop_generation=generation,
                ))
            else:
                record.stop_generation = generation
            # The running-tasks panel is built from the parent's task frames,
            # so a resumed worker needs a running one of its own (#1758).
            from app.core.turn_recorder import record_task_start_frame

            subject = (task_registry.get_task(reply_to, session_id) or {}).get("subject")
            await record_task_start_frame(reply_to, session_id, description=subject,
                                          summary=subject, tool_use_id=session_id)
        kick(session_id)
    return turn.get("id")


async def _enqueue_context_wake(
    session_id: str,
    source: str,
    frames: List[Dict[str, Any]],
    task_ids: List[str],
    prompt: str,
    *, extra_payload: Dict[str, Any] | None = None,
    admit: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Enqueue a fresh context-carrying wake turn for the OWN lane's fall-through
    enqueue. Reads its requester's latest context turn (:func:`requester_context`)
    for profile/project/worktree/parent linkage, attaches the ``frames`` and their
    ``task_ids`` to the payload, and returns the enqueued turn.

    Belt and braces on the Stop contract: the caller already refuses to
    reach here for a user-stopped session, and this is the last gate before a
    row is actually written, so it refuses too. Answers a turn-shaped dict with
    ``id=None`` — the caller only logs the id and kicks — so a refusal enqueues
    nothing and starts nothing. With ``admit`` (``_on_task_terminal_locked``)
    the insert runs inside it, and its ``moved`` or ``duplicate`` comes back
    as ``admit_verdict`` on an ``id=None`` answer."""
    from app.core.task_registry import task_registry

    generation = task_registry.stop_generation(session_id)
    if await _user_stopped(session_id):
        logger.info(
            "turn_scheduler: refusing a %s wake for %s — the user stopped "
            "this session (tasks=%s)",
            source, session_id, task_ids,
        )
        return {"id": None, "session_id": session_id, "source": source}
    # An archived chat is read-only until restored (#1822): queue nothing that
    # SessionRuntime.execute would only abort.
    from app.core import archive_guard

    if await archive_guard.is_archived_async(session_id):
        archive_guard.log_dropped(session_id, source, f"tasks={task_ids}")
        return {"id": None, "session_id": session_id, "source": source}
    if await asyncio.to_thread(turns_db.get_cwd_failure, session_id):
        return {"id": None, "session_id": session_id, "source": source}
    asked = _asked_for({"payload": {**(extra_payload or {}), "pending_frames": frames}, "source": source})
    context, session_row = await asyncio.to_thread(requester_context, session_id, asked)
    payload = _context_payload(context)
    if context.get("stop_reason") == "profile_removed":
        from app.core.wakeup_service import announce_removed_agent_once

        await announce_removed_agent_once(
            {"session_id": session_id, "source": source},
            context.get("error") or "agent profile was removed",
        )
        return {"id": None, "session_id": session_id, "source": source}
    if source == "unpark" and (context or {}).get("payload", {}).get("agent_message_reply_to"):
        payload["agent_message_reply_to"] = context["payload"]["agent_message_reply_to"]
    if extra_payload:
        payload.update(extra_payload)
    # A report from a chat the assistant started continues the chain that
    # started it, so it never grants a fresh StartSession budget.
    chain = next((f for f in frames if f.get("kind") == "session" and f.get("orchestration_root")), None)
    if chain is not None:
        payload["orchestration_root"] = chain["orchestration_root"]
        payload["orchestration_depth"] = int(chain.get("orchestration_depth") or 0) + 1
    # One task_id, one frame — the wake turn's payload is what a later merge
    # rebuilds the prompt from, so a duplicate stored here outlives this call.
    payload["pending_frames"] = _dedupe_frames_by_task_id(list(frames))
    payload["task_ids"] = list(dict.fromkeys(task_ids))
    profile_id = context.get("profile_id")
    if session_row is None and (not profile_id or not payload.get("api_user_id")):
        from app.db import sessions as sessions_db
        session_row = await asyncio.to_thread(
            sessions_db.get_session, session_id,
        ) or {}
        if source == "unpark" and not session_row and not context:
            # Hard deletion removes both the session and its context turns.
            # Do not turn a late completion into a profile-less orphan wake.
            # A deletion racing an already-read context is guarded again at
            # SessionRuntime.execute, before a provider pump can start.
            logger.info(
                "turn_scheduler: dropped task notification for deleted session %s (tasks=%s)",
                session_id, task_ids,
            )
            return {"id": None, "session_id": session_id, "source": source}
    session_row = session_row or {}
    if not profile_id:
        # Belt and braces: a profile-less wake is refused downstream ("Profile
        # not found: None") and the task notification is lost for good — the
        # mark_woken latch never lets it be enqueued again. Whenever the
        # context turn cannot supply a profile, fall back to the session's own.
        profile_id = session_row.get("profile_id")
        logger.warning(
            "turn_scheduler: %s wake for session %s inherited no profile from "
            "its context turn — falling back to the session profile %s",
            source, session_id, profile_id,
        )
    if not payload.get("api_user_id") and session_row.get("api_user_id"):
        # Attribution fallback: an API-owned session whose context turn carries
        # no api_user_id (the API lane's ad-hoc rows predate the payload trail)
        # must not run its wake as an admin turn — that flips is_admin gates
        # (app-config tools) and credential scoping to the wrong principal.
        payload["api_user_id"] = session_row["api_user_id"]
    if source == "unpark":
        # Peer messages held while the session was parked ride its wake.
        # Every unpark caller holds the terminal-delivery lock.
        held = await _take_held_peer_messages(session_id, api_user_scope.owner_asked(payload, source))
        if held:
            payload["held_peer_messages"] = held
            prompt = f"{prompt}\n\n{_held_peer_block(held)}"
    enqueue_kwargs = dict(
        prompt=prompt,
        profile_id=profile_id,
        project_id=context.get("project_id"),
        worktree_id=context.get("worktree_id"),
        # The wake continues the context turn's work, so it runs under the same
        # per-turn settings (model/provider leg, effort, permission mode) —
        # exactly as a failover retry already does. Without this, a session
        # whose binding lives only in its turns' overrides woke on the
        # profile/global default leg with the wrong credentials.
        overrides=context.get("overrides") or None,
        payload=payload,
        parent_turn_id=context.get("id"),
    )
    try:
        if admit is None:
            turn = await asyncio.to_thread(_enqueue, session_id, source, **enqueue_kwargs)
        else:
            verdict, turn = await asyncio.to_thread(
                admit, lambda conn: _enqueue(session_id, source, _conn=conn, **enqueue_kwargs))
            if verdict != "written":
                turn = {"id": None, "session_id": session_id, "source": source, "admit_verdict": verdict}
    except Exception:
        # The held messages taken above exist nowhere else.
        if source == "unpark":
            _restore_held_peer_messages(
                session_id, payload.get("held_peer_messages") or "",
            )
        raise
    if not turn.get("id"):
        if source == "unpark":
            _restore_held_peer_messages(session_id, payload.get("held_peer_messages") or "")
        return turn  # a cwd breaker armed while the enqueue was in flight
    # Stop may have already drained the queue while the DB work was pending.
    # A newer user message can clear the latch, but not this generation fence.
    if task_registry.stop_invalidated(session_id, generation):
        await asyncio.to_thread(turns_db.remove_queued_turn, turn["id"])
        return {"id": None, "session_id": session_id, "source": source}
    # Every task this wake reports was wake-suppressed while the write was in
    # flight (a per-task Stop, or a dispatch that gave up on the wake and told
    # the parent the worker failed). The entry check ran before the latch, so
    # remove the row here rather than run a turn nobody should get.
    if task_ids and all(task_registry.is_wake_suppressed(session_id, tid) for tid in task_ids):
        removed = await asyncio.to_thread(turns_db.remove_queued_turn, turn["id"])
        if removed is not None and source == "unpark":
            _restore_held_peer_messages(session_id, payload.get("held_peer_messages") or "")
        logger.info(
            "turn_scheduler: removed a %s wake for %s written after its tasks' "
            "wakes were suppressed (tasks=%s)", source, session_id, task_ids,
        )
        return {"id": None, "session_id": session_id, "source": source}
    note_wake_pending(session_id)
    return turn


def note_wake_pending(session_id: str) -> None:
    """Hold the session's pooled client from enqueue until the wake claims it.

    Nothing else marks the session busy across that gap: the parked turn has
    returned (``is_streaming`` False), the task that fired this wake is now
    terminal (``_has_background_work`` False), and ``last_activity`` is as old
    as the park. Without this hold the pool's idle sweep would evict the client
    just before the wake uses it, forcing a full respawn plus conversation
    resume on EVERY park longer than the idle tier. Never raises: the hold is
    an optimisation, not a correctness requirement.
    """
    try:
        from app.core.session_pool import get_session_pool

        get_session_pool().note_wake_pending(session_id)
    except Exception:  # noqa: BLE001 — never let bookkeeping lose a wake.
        logger.debug(
            "turn_scheduler: could not hold the pool for %s's pending wake",
            session_id, exc_info=True,
        )


def _clear_wake_pending(session_id: str) -> None:
    """Release the enqueue→start hold (the turn started, settled, or died)."""
    try:
        from app.core.session_pool import get_session_pool

        get_session_pool().clear_wake_pending(session_id)
    except Exception:  # noqa: BLE001
        logger.debug(
            "turn_scheduler: could not release %s's wake hold", session_id,
            exc_info=True,
        )


# ---------------------------------------------------------------------------
# Engine retirement — drop a finished task from fluid's pending set
# ---------------------------------------------------------------------------

async def retire_task_terminals(
    session_id: str, frames: List[Dict[str, Any]]
) -> bool:
    """Tell the session's ENGINE that these background tasks are terminal.

    fluid keeps its own ``_background_pending`` set: every task it started for
    a session stays in it until a ``BackgroundTaskFinished`` is submitted, and
    every ``SessionParked`` it emits lists whatever is still in there. A wake
    turn submits those frames through
    ``harness_adapter.prepare_background_completions`` at its start (with
    ``options.aih_background_task_completions``). A task that comes to rest
    while a turn is RUNNING (delivered as a mid-turn steer) never goes through
    a wake turn, so without this the app's park state moves on, fluid's does
    not, and the id stays listed as "parked on" forever.

    This is that same submission, reachable from every delivery path that does
    not go through a wake turn: the mid-turn steer receipt, an agent-initiated
    cancellation that deliberately schedules no wake, and worker teardown.
    ``wake=False`` throughout, exactly as the unpark path uses it — the app's
    durable turn queue owns wake admission, so fluid records the terminal and
    emits its ``SubagentEvent`` without starting a turn of its own.

    Returns True only when a submission actually happened. Never raises: a
    session with no pooled adapter, a delegated leg (whose CLI keeps its own
    pending set) or a non-fluid backend simply answers False — the app's park
    state is authoritative and is untouched either way.
    """
    frames = current_task_frames(session_id, [
        f for f in (frames or [])
        if isinstance(f, dict) and f.get("task_id")
    ])
    if not session_id or not frames:
        return False
    # Retirement is terminal in BOTH stores. A cancelled task can reach this
    # seam without its producer completing the registry row; retiring only the
    # engine then leaves a permanent busy entry. Keep the terminal record for
    # TaskGet/UI history, but remove it from the running view even without an
    # adapter. Continuation reports are not task completions.
    from app.core.task_registry import task_registry

    try:
        for frame in frames:
            record = task_registry.get_task(session_id, frame["task_id"])
            # Legacy unstamped frames still retire in the engine for compatibility,
            # but cannot prove which running registry start they refer to. All local
            # on_task_terminal frames carry the per-start stamp before reaching here;
            # direct Stop callers already settle their own registry records.
            if (record and record.get("status") == "running"
                    and frame.get("task_incarnation")
                    and frame["task_incarnation"] == task_registry.task_incarnation(session_id, frame["task_id"])
                    and not frame.get("agent_message_turn_id")
                    and frame.get("status") in ("completed", "error", "killed")):
                task_registry.complete_task(
                    session_id, frame["task_id"], frame["status"],
                    summary=frame.get("summary"), reason=frame.get("reason"),
                    notify=False,
                )
    except Exception:  # noqa: BLE001 — bookkeeping must not prevent engine retirement.
        logger.debug("turn_scheduler: could not settle terminal registry rows on %s", session_id, exc_info=True)
    try:
        from app.core.session_pool import get_session_pool

        state = get_session_pool().peek(session_id)
    except Exception:  # noqa: BLE001 — bookkeeping never breaks a delivery.
        logger.debug(
            "turn_scheduler: could not reach the pool to retire tasks on %s",
            session_id, exc_info=True,
        )
        return False
    adapter = getattr(state, "adapter", None) if state is not None else None
    prepare = getattr(adapter, "prepare_background_completions", None)
    if prepare is None:
        return False
    try:
        await prepare(frames)
    except Exception:  # noqa: BLE001 — bookkeeping never breaks a delivery.
        logger.warning(
            "turn_scheduler: engine retirement failed for %s (tasks=%s)",
            session_id, [f.get("task_id") for f in frames], exc_info=True,
        )
        return False
    logger.info(
        "turn_scheduler: retired %d background task(s) in the engine for %s (%s)",
        len(frames), session_id, [f.get("task_id") for f in frames],
    )
    return True


# ---------------------------------------------------------------------------
# Mid-turn delivery — steer the notification into the RUNNING turn
# ---------------------------------------------------------------------------
#
# A wake enqueued while the parent is MID-TURN cannot run until that turn
# settles (the session has one live-turn slot), so a finished sub-agent's
# report would wait for the next turn boundary — while the parent, seeing
# ``status=completed`` on the task list and no report, may redo the child's
# work by hand.
#
# The delivery channel already exists: a user's own mid-turn message is handed
# to the live engine as a fluid ``Steer`` and folded into the next tool result
# (``session_runtime.try_steer_pending``). A terminal ``<task-notification>``
# is the same shape of interjection, so it takes the same road.
#
# Ownership of the delivery is settled by the RECEIPT, never by the submit:
# fluid drops an undelivered steer at turn end, so treating submission as
# delivery would strand a real completion. Hence:
#
#   * submit succeeds  → return here; ``mark_woken`` (latched by the caller just
#     above) keeps the later park/idle wake from re-delivering the same task;
#   * receipt arrives  → ``on_task_notification_delivered`` latches
#     ``terminal_notified``;
#   * turn ends with the steer unreceipted → ``session_runtime._finalize`` calls
#     ``on_task_notification_stranded``, which enqueues the ordinary at-rest
#     wake after all;
#   * submit fails (no live runtime, no adapter, a dying turn) → the caller
#     falls straight through to the ordinary enqueue.
#
#: Steer-id prefix for a mid-turn ``<task-notification>``. A steer id is
#: normally a QUEUED TURN's row id, which the receipt handler loads to record
#: and retire; a notification has no queued row behind it, so the prefix keeps
#: the two namespaces apart (``session_runtime`` routes a prefixed receipt back
#: here instead of logging it as a receipt for an unknown turn).
TASK_STEER_ID_PREFIX = "task-notify:"


def _mark_terminal_notified(session_id: str, task_ids: List[str]) -> None:
    """Latch ``terminal_notified`` for every task whose notification just landed.

    Inside the registry, ``mark_terminal_notified`` is reached only on the
    paths that fire the chat-layer chip (failure statuses and app-side kills),
    so a clean completion delivered as a wake or a steer is latched here, on
    both delivery paths.

    ``update_task`` with no field to change is the registry's public flush: it
    re-stamps ``updated_at`` and mirrors the record — including the latch state
    ``_persist_task_state`` reads back out — into the durable queue. Best-effort
    throughout; a bookkeeping write never breaks a delivery.
    """
    try:
        from app.core.task_registry import task_registry

        for task_id in task_ids:
            if not task_id:
                continue
            task_registry.mark_background_notification_delivered(session_id, task_id)
            if task_registry.mark_terminal_notified(session_id, task_id):
                task_registry.update_task(session_id, task_id)
    except Exception:  # noqa: BLE001 — bookkeeping never breaks a delivery.
        logger.debug(
            "turn_scheduler: terminal_notified latch failed for %s (%s)",
            session_id, task_ids, exc_info=True,
        )


async def _try_steer_terminal_notification(
    session_id: str,
    prompt: str,
    frames: List[Dict[str, Any]],
    task_ids: List[str],
    *,
    carry_held: bool = False,
) -> bool:
    """Try to hand ``prompt`` to the session's RUNNING turn as a steer.

    True only when the engine accepted the submission — the caller then skips
    the queued wake it would otherwise enqueue. False for every "there is no
    running turn to steer into" answer (no runtime in this process, no adapter,
    a turn already being interrupted, a backend with no steering channel), which
    is also the at-rest case: the caller falls through to the ordinary wake.

    ``carry_held`` (the caller holds the terminal lock): held peer messages
    ride the same steer. They go back to the store when the steer is refused,
    and when the turn ends without delivering it
    (:func:`on_task_notification_stranded`).

    Never raises — :func:`session_runtime.try_steer_task_notification` swallows
    its own failures, and this wrapper covers the import.
    """
    held = ""
    steered = False
    try:
        from app.core import session_runtime

        if carry_held and session_runtime.get_live_runtime(session_id) is not None:
            held = await _take_held_peer_messages(session_id, _frames_owners(frames))
        steer_prompt = f"{prompt}\n\n{_held_peer_block(held)}" if held else prompt
        steered = await session_runtime.try_steer_task_notification(
            session_id,
            steer_prompt,
            notification_id=f"{TASK_STEER_ID_PREFIX}{uuid4().hex}",
            frames=frames,
            task_ids=task_ids,
            **({"held_peer_messages": held} if held else {}),
        )
    except Exception:  # noqa: BLE001 — the queued wake is the correctness path.
        logger.warning(
            "turn_scheduler: mid-turn notification steer failed for %s",
            session_id, exc_info=True,
        )
        steered = False
    if held:
        if steered:
            _mark_held_delivered(session_id, _held_ids(held))
        else:
            _restore_held_peer_messages(session_id, held)
    return bool(steered)


def on_task_notification_delivered(
    session_id: str, task_ids: List[str], *, frames: Optional[List[Dict[str, Any]]] = None,
) -> None:
    """Receipt callback: fluid folded a steered ``<task-notification>`` into the
    live turn, so the model has the words. Latch ``terminal_notified``.

    Called from ``session_runtime._on_steer_delivered`` — the same receipt that
    retires a steered user message's queue row. SYNC and never raises."""
    if frames is not None:
        current_ids = {f.get("task_id") for f in current_task_frames(session_id, frames)}
        task_ids = [tid for tid in task_ids if tid in current_ids]
    _mark_terminal_notified(session_id, list(task_ids or []))
    logger.info(
        "turn_scheduler: mid-turn task notification delivered to %s (tasks=%s)",
        session_id, list(task_ids or []),
    )


async def on_task_notification_stranded(
    session_id: str,
    frames: List[Dict[str, Any]],
    task_ids: List[str],
    *,
    held_peer_messages: str = "",
) -> None:
    """Fallback: a steered notification the turn ended without ever delivering.

    A user's steer that dies this way is safe by construction — its queue row
    was never retired, so the settle-drain runs it as a turn of its own. A task
    notification has no such row, so the at-rest wake has to be enqueued HERE
    instead, or the completion is lost for good.

    Deliberately bypasses the ``mark_woken`` latch: the caller already spent it
    on the steer attempt, and this is that same single delivery arriving by the
    other road. Never raises — called from ``_finalize``, which must settle.

    Held peer messages that rode the steer go back to the store first, so the
    wake enqueued here carries them."""
    if held_peer_messages:
        _restore_held_peer_messages(session_id, held_peer_messages)
    frames = current_task_frames(session_id, [f for f in (frames or []) if isinstance(f, dict)])
    if not frames:
        return
    task_ids = [f.get("task_id") for f in frames if f.get("task_id")]
    try:
        prompt = await asyncio.to_thread(_build_task_notification_prompt, frames)
        async with _terminal_delivery_lock(session_id):
            turn = await _enqueue_context_wake(
                session_id, "unpark", frames, list(task_ids or []), prompt,
            )
        if not turn.get("id"):
            return
        logger.info(
            "turn_scheduler: steered notification for %s (tasks=%s) was never "
            "delivered — enqueued wake turn %s instead",
            session_id, list(task_ids or []), turn["id"],
        )
        kick(session_id)
    except Exception:  # noqa: BLE001 — a wake failure must never fail a settle.
        logger.warning(
            "turn_scheduler: could not enqueue the fallback wake for %s (tasks=%s)",
            session_id, list(task_ids or []), exc_info=True,
        )


_terminal_delivery_locks: WeakValueDictionary = WeakValueDictionary()


# ── What can report to a session at rest ──
#
# Every completion enters through one of the functions marked ``@_reports``
# below. The mark names how to tell that nothing more can come through it, and
# a batch window closes early only when all of them say so. Doubt counts as
# "can report": it costs a wait, a wrong "cannot" costs the session a wake.


class _ReportSource(NamedTuple):
    # (session_id, tasks its queued wake reports) -> may report. Memory only.
    here: Callable[[str, Set[str]], bool]
    # (cursor, session_id, those tasks) -> may report. Blocking.
    stored: Callable[[Any, str, Set[str]], bool]


REPORT_SOURCES: Dict[str, _ReportSource] = {}


def _reports(*, here: Callable[[str, Set[str]], bool] = lambda *_: False,
             stored: Callable[[Any, str, Set[str]], bool] = lambda *_: False) -> Callable[[Any], Any]:
    def mark(entry: Any) -> Any:
        REPORT_SOURCES[entry.__name__] = _ReportSource(here, stored)
        return entry
    return mark


# Chats the park watchdog acted on, for the life of this process. It reports for
# a task that may still report itself, and re-arms that task's wake.
watchdog_acted_on: Set[str] = set()

# Failure notices of the chat layer that have not been delivered yet, per chat.
# Touched on the event loop only.
_notices_on_the_way: Counter[str] = Counter()


def notice_on_its_way(session_id: str, notice: asyncio.Task) -> None:
    """``notice`` will report to ``session_id``. Call in the step that schedules
    it. Released when the task ends, also if it is cancelled before it ran."""
    def ended(_: asyncio.Task) -> None:
        _notices_on_the_way[session_id] -= 1
        if not _notices_on_the_way[session_id]:
            del _notices_on_the_way[session_id]

    _notices_on_the_way[session_id] += 1
    notice.add_done_callback(ended)


def _own_task_here(session_id: str, carried: Set[str]) -> bool:
    """A task runs (a serving one reports its exit too), was launched but has no
    row yet, waits to be dispatched again, ended without its report being in the
    wake yet, its worker lives on, the notice of its failure is still on the way,
    or the park watchdog ever acted on this chat."""
    from app.core import provider_agent_supervisor as supervisor
    from app.core.task_dispatch import dispatch_without_a_row
    from app.core.task_registry import task_registry

    if (session_id in watchdog_acted_on or session_id in _notices_on_the_way
            or task_registry.get_active(session_id) or dispatch_without_a_row(session_id)
            or task_registry.has_unresolved_background_launches(session_id)):
        return True
    if any(task["id"] not in carried for task in task_registry.finished_awaiting_report(session_id)):
        return True
    # A nested worker is supervised under the main chat, not under its owner.
    launched = map(supervisor.find_worker, task_registry.get_background_launches(session_id))
    return any(carried.isdisjoint((worker.task_id, worker.worker_session_id))
               for worker in (*supervisor.live_workers(session_id), *filter(None, launched)))


def _own_task_stored(cursor: Any, session_id: str, carried: Set[str]) -> bool:
    """A row a restart left running, which this process does not know."""
    cursor.execute("SELECT task_id FROM background_tasks WHERE session_id=%s AND status='running'", (session_id,))
    return any(row["task_id"] not in carried for row in cursor.fetchall())


def _remote_task_stored(cursor: Any, session_id: str, _carried: Set[str]) -> bool:
    """Ever sent a subagent to another worker: it can be resumed there."""
    cursor.execute("SELECT 1 FROM remote_tasks WHERE owner_session_id=%s LIMIT 1", (session_id,))
    return cursor.fetchone() is not None


def _started_chat_stored(cursor: Any, session_id: str, _carried: Set[str]) -> bool:
    """Ever started another chat, here or on another worker (that one leaves
    only a receipt here): it reports after each of its turns. A chat moved here
    may have done so where it was, so it counts as well."""
    cursor.execute("SELECT placement FROM sessions WHERE id=%s", (session_id,))
    row = cursor.fetchone()
    if row is None or "handoff" in (parse_jsonb(row["placement"]) or {}):
        return True
    cursor.execute(
        "SELECT 1 FROM turns WHERE command_id LIKE 'orchestration:start:%%' "
        "AND (payload ->> 'orchestration_sender' = %s OR payload ->> 'report_to' = %s) LIMIT 1",
        (session_id, session_id))
    return cursor.fetchone() is not None


def _access_answer_here(_session_id: str, _carried: Set[str]) -> bool:
    """A service card is open or its answer is on the way. Whichever chat asked:
    a subagent's answer goes to its main chat."""
    from app.core import vault_access

    return vault_access.broker.service_answer_due()


# True until this boot told every chat which of its tasks the restart cut off:
# their rows are settled a moment before the notice is queued.
_restart_notices_due = True


def restart_notices_sent() -> None:
    global _restart_notices_due
    _restart_notices_due = False


def _restart_notice_here(_session_id: str, _carried: Set[str]) -> bool:
    return _restart_notices_due


# One check at a time in the whole app, on a thread of its own and a connection
# of the background share: a wake that could start sooner never takes from one
# that is due. Held until the read has really ended, not until its caller left.
_early_close_thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="early-close")
_early_close_busy = threading.Lock()


@background_database_work
def _tasks_of_a_complete_wake(session_id: str, deadline: float) -> Optional[Set[str]]:
    """The tasks the queued wake reports, or None when a stored source can report."""
    with get_brief_db(deadline) as conn:
        cursor = conn.cursor()
        limit_statements(cursor, deadline)
        cursor.execute("SELECT payload FROM turns WHERE session_id=%s AND state='queued' AND source='unpark' "
                       "ORDER BY position, insert_order LIMIT 1", (session_id,))
        row = cursor.fetchone()
        payload = (parse_jsonb(row["payload"]) if row else None) or {}
        carried = set(payload.get("task_ids") or [])
        if not carried:
            return None
        for source in REPORT_SOURCES.values():
            limit_statements(cursor, deadline)
            if source.stored(cursor, session_id, carried):
                return None
    return carried


async def _nothing_else_can_report(session_id: str, within: float) -> bool:
    """True only when every source is known to have nothing left for ``session_id``
    beyond what its queued wake carries. Any doubt, an error, another check under
    way, or no answer ``within`` seconds is False."""
    from app.core.task_registry import task_registry

    try:
        if task_registry.get_active(session_id):
            return False  # The usual case inside a burst: no read needed.
        if not _early_close_busy.acquire(blocking=False):
            return False
        try:
            reading = _early_close_thread.submit(
                _tasks_of_a_complete_wake, session_id, time.monotonic() + within)
        except BaseException:
            _early_close_busy.release()
            raise
        reading.add_done_callback(lambda _: _early_close_busy.release())
        carried = await asyncio.wait_for(asyncio.wrap_future(reading), within)
        # Memory last, with no await before the caller kicks.
        return carried is not None and not any(
            source.here(session_id, carried) for source in REPORT_SOURCES.values())
    except Exception:  # noqa: BLE001 — unknown: the window runs its full length
        logger.debug("turn_scheduler: early-close check failed for %s", session_id, exc_info=True)
        return False


@_reports(here=_own_task_here, stored=_own_task_stored)
async def on_task_terminal(session_id: str, frame: Dict[str, Any]) -> None:
    """Serialize delivery without spending the delivered latch on failed enqueue."""
    from app.core.task_registry import task_registry

    # Capture before any await: a restart while waiting on admission must not
    # rebind this completion to the newer run of the same job id.
    frame = dict(frame)  # One producer may fan out to differently scoped registries.
    incarnation = task_registry.task_incarnation(session_id, frame.get("task_id"))
    if incarnation:
        frame.setdefault("task_incarnation", incarnation)
    await _record_swarm_worker_completion(session_id, frame)
    async with _terminal_delivery_lock(session_id):
        await _on_task_terminal_locked(session_id, frame)


async def _record_swarm_worker_completion(session_id: str, frame: Dict[str, Any]) -> None:
    """A completed worker of a Swarm whose coordinator died reports into it (#635)."""
    if frame.get("status") != "completed" or not frame.get("task_id"):
        return
    from app.core.swarm import record_worker_completion

    await record_worker_completion(session_id, str(frame["task_id"]))


@_reports(stored=_started_chat_stored)
async def on_started_session_terminal(
    session_id: str, frame: Dict[str, Any], *, steer: bool = True, admit: Optional[Callable[..., Any]] = None,
) -> str:
    """A chat an owner chat started came to rest: wake the starter.

    ``session_id`` is the starting chat and ``frame`` the report
    (``session_orchestration.build_started_report``). The chat is not a
    registry task of the home, so it is admitted to the OWN lane here; the
    merge, mid-turn steer, Stop latch and one-wake-per-completion latch are the
    ones Task completions use.

    Returns the outcome (see ``_on_task_terminal_locked``), or ``deferred``
    when the starter is at rest and keeps the report on the child. Every
    report passes an ``admit`` guard (``session_orchestration.admit_report``)
    with its durable id: the wake and the deferral are admitted once, on the
    worker that runs the starter, else ``moved`` (#1443). ``steer`` is only
    for a first delivery nothing retries (a settled chat of this worker): a
    steer is held in memory and writes no receipt, as before #1443. A report
    something may deliver again passes ``steer=False``, so its wake is queued
    in the same transaction as its receipt. A steer the live turn does not
    take falls through to that queued wake.
    """
    async with _terminal_delivery_lock(session_id):
        from app.core.session_orchestration import defer_started_report, record_started_report
        try:
            await record_started_report(session_id, frame)
            deferred = await defer_started_report(session_id, frame, admit=admit)
            if deferred:
                return "moved" if deferred == "moved" else "deferred"
        except Exception:  # noqa: BLE001 — retried by a durable caller
            logger.warning("turn_scheduler: started report for %s not admitted", session_id, exc_info=True)
            return "failed"
        return await _on_task_terminal_locked(
            session_id, frame, started_session=True, steer=steer, admit=admit,
        )


@_reports(stored=_remote_task_stored)
async def on_remote_task_terminal(
    session_id: str, frame: Dict[str, Any], *, steer: bool = True, admit: Optional[Callable[..., Any]] = None,
) -> str:
    """A Task child this session sent to another worker reported back.

    The child has no registry row here (it ran on the other worker), so it is
    admitted to the OWN lane like a started session; the merge, mid-turn
    steer, Stop latch and one-wake-per-task latch are the ones local Task
    completions use. ``app.core.remote_task.handle_task_report`` deduplicates
    retried deliveries durably before calling this; a wake that may be
    replayed after a restart passes ``admit`` (``admit_report`` with a stable
    id) and ``steer=False`` instead. Returns the outcome
    (``_on_task_terminal_locked``).
    """
    await _record_swarm_worker_completion(session_id, frame)
    async with _terminal_delivery_lock(session_id):
        return await _on_task_terminal_locked(session_id, frame, started_session=True,
                                              steer=steer, admit=admit)


@_reports(here=_own_task_here, stored=_own_task_stored)  # The Swarm is the chat's own task.
async def on_swarm_member_terminal(session_id: str, frame: Dict[str, Any]) -> str:
    """One member of a Swarm this session started ended; the Swarm goes on.

    A member that never got a worker has no registry row, so it is admitted to
    the OWN lane like a started session. ``agent_message_turn_id`` keeps it
    apart from the Swarm's own completion, which still wakes the session.
    """
    async with _terminal_delivery_lock(session_id):
        return await _on_task_terminal_locked(session_id, frame, started_session=True)


@_reports(here=_access_answer_here)
async def on_access_outcome(session_id: str, frame: Dict[str, Any]) -> None:
    """The owner answered a Vault card this chat asked for (#1420).

    ``frame`` is ``vault_access.outcome_frame``: no registry task, so it is
    admitted to the OWN lane like a started session, with the same mid-turn
    steer, Stop latch, archive refusal and one-wake-per-id latch.
    """
    async with _terminal_delivery_lock(session_id):
        await _on_task_terminal_locked(session_id, frame, started_session=True)


async def _on_task_terminal_locked(
    session_id: str, frame: Dict[str, Any], *, started_session: bool = False,
    steer: bool = True, admit: Optional[Callable[..., Any]] = None,
) -> str:
    """A background task reached a terminal state between turns. Fold the
    terminal task into ONE consolidated ``source=unpark`` wake.

    Near-simultaneous completions must batch into a single turn (the builder's
    consolidation only fires when it sees all pending frames at once), and a
    duplicate frame for a task already folded in must not spawn a second turn:

    * (a) a queued unpark whose ``task_ids`` already include this frame's task →
      complete no-op (idempotent);
    * (b) a queued unpark WITHOUT this task → merge: append the frame to
      ``payload.pending_frames``, rebuild the FULL prompt over every pending
      frame, and rewrite the row via a guarded UPDATE. If that UPDATE loses
      (the wake already started), fall through to (c);
    * (c) otherwise STEER the notification into the running turn if there is one
      (mid-turn delivery — it lands at the next cell boundary), else enqueue a
      new unpark wake carrying ``pending_frames`` + ``task_ids`` (context
      inherited from the parked turn).

    Kicks after a merge/enqueue (never after the (a) no-op or a steer).

    Two lanes, by ownership:

    * OWN — ``is_own_background_task`` true: the parent's own background work came
      to rest. Rich ``source=unpark`` wake, with the merge + idempotency
      branches below.
    * else — NOT the parent's own background work (a child/grandchild step of a
      still-running sub-agent, an orphan, or a synchronous sub-agent at rest):
      SUPPRESS. A wake per child completion while its owner is alive would give
      the parent one visible wake per child and, for shells with no tool_use_id,
      fire blindly. The parent hears about delegated work ONLY via its owner task's OWN-lane
      terminal (the reference-harness contract: a background child notifies only
      its owning agent; the CLI resumes a parked owner natively). A silent turn
      is valid.

    A wholly-contentless frame (no ``task_id``/``tool_use_id``/``summary``/
    ``output_file``) is dropped at the choke point below with a DEBUG log — an
    empty notification is never enqueued.

    Returns ``admitted`` (a queued wake carries the frame, or this completion
    already woke), ``steered`` (into the live turn), ``suppressed`` (policy:
    Stop, archive, not this session's work), ``refused`` (the queue refused
    the row) or ``failed`` (an error; nothing may have been admitted).
    ``steer=False`` skips mid-turn delivery. ``admit(write)`` wraps the write
    that admits the frame (``session_orchestration.admit_report``): it runs
    ``write(conn)`` in one transaction with its own checks and answers
    ``(outcome, row)``; its ``moved`` (another worker runs the session now) is
    returned as is and ``duplicate`` as ``admitted``. Callers that ignore the
    outcome behave as before."""
    try:
        task_id = frame.get("task_id")
        if not current_task_frames(session_id, [frame]):
            return "suppressed"
        if await asyncio.to_thread(turns_db.get_cwd_failure, session_id):
            return "refused"
        # Suppress the failed wake's fanout, not distinct successful reports
        # or an older continuation whose terminal delivery raced this failure.
        if task_id and frame.get("status") == "error":
            failure = await asyncio.to_thread(turns_db.get_cwd_failure, task_id)
            completion_id = frame.get("agent_message_turn_id")
            if failure and (not completion_id or completion_id == failure.get("turn_id")):
                from app.db import sessions
                child = await asyncio.to_thread(sessions.get_session, task_id) or {}
                if child.get("parent_session_id") != session_id:
                    return "suppressed"  # siblings do not need an auto-wake to report this
                # The actual parent still owns a failure report. Its existing
                # per-task/continuation latch delivers that report only once.
        from app.core.swarm import workers as swarm_workers
        launch = swarm_workers.get(task_id)
        if (launch is not None and launch.coordinator.session_id == session_id
                and not frame.get("agent_message_turn_id")):
            return "suppressed"  # Only the aggregate owns the original task's wake.
        # An explicitly admitted follow-up has its own report; the old completed
        # Swarm must neither swallow it nor rerun its already-finished successors.
        from app.core.task_registry import task_registry

        if (_frame_has_renderable_content(frame) and frame.get("kind") != "access"
                and (started_session or task_registry.is_own_background_task(session_id, task_id))):
            from app.core.working_record import record_task_report
            await asyncio.to_thread(record_task_report, session_id, frame)

        # STOP SEMANTICS. The user pressed Stop and has not messaged
        # this session since, so NOTHING here schedules a turn — not a task the
        # per-task suppression below never saw (a nested worker registered after
        # the sweep, a shell whose watcher was mid-settle), not a late frame for
        # one it did. The frame is still recorded everywhere else; only the wake
        # decision is skipped. Cleared by the user's next message
        # (``turn_manager._submit_blocking``).
        if await _user_stopped(session_id):
            logger.info(
                "turn_scheduler: wake suppressed for %s — the user stopped this "
                "session (task %s, status %s)",
                session_id, task_id, frame.get("status"),
            )
            return "suppressed"
        # An explicit Stop suppresses the canceled task before issuing provider
        # cancellation. Check at the entry point, ahead of every wake path, so
        # every terminal-frame race is a no-op.
        if task_id and task_registry.is_wake_suppressed(session_id, task_id):
            logger.info(
                "turn_scheduler: wake suppressed for user-canceled task %s/%s",
                session_id, task_id,
            )
            return "suppressed"
        # Content-empty guard: the single enqueue choke point. A frame that
        # carries nothing renderable can only produce an empty <task-notification>
        # turn — drop it (DEBUG) before any lane decides to enqueue.
        if not _frame_has_renderable_content(frame):
            logger.debug(
                "turn_scheduler: dropping contentless task frame for %s (frame=%r)",
                session_id, frame,
            )
            return "suppressed"
        if started_session or task_registry.is_own_background_task(session_id, task_id):
            # Explicit Stop is suppressed above; an unattributed kill is news.
            # ── OWN lane — rich consolidated source=unpark wake ──
            from app.core import archive_guard

            if await archive_guard.is_archived_async(session_id):
                # Read-only until restored (#1822): the frame is recorded
                # everywhere else, only the wake is not scheduled.
                archive_guard.log_dropped(
                    session_id, "unpark", f"task {task_id} {frame.get('status')}",
                )
                return "suppressed"
            frame = (await asyncio.to_thread(api_user_scope.mark_frames, session_id, [frame]))[0]
            existing = await asyncio.to_thread(_queued_unpark_turn, session_id, _frames_owners([frame]))
            if existing is not None:
                existing_payload = dict(existing.get("payload") or {})
                existing_task_ids = list(existing_payload.get("task_ids") or [])
                existing_pending = list(existing_payload.get("pending_frames") or [])
                stored_idx = next(
                    (i for i, f in enumerate(existing_pending)
                     if _completion_key(f) == _completion_key(frame)), None,
                )
                if task_id and (stored_idx is not None or (
                    task_id in existing_task_ids and not existing_pending
                    and not frame.get("agent_message_turn_id")
                )):
                    # (a) this task is already folded into the wake. If the
                    # incoming frame is RICHER than the one already stored for it
                    # (e.g. the rich TaskNotification arriving after the bare
                    # TaskUpdated built the wake), upgrade the stored frame in place
                    # and rebuild the prompt; otherwise it is a plain idempotent
                    # no-op.
                    if stored_idx is not None and (
                        _frame_is_richer(frame, existing_pending[stored_idx])
                        or _replaces_forced_frame(frame, existing_pending[stored_idx])
                    ):
                        existing_pending[stored_idx] = frame
                        upgraded_payload = dict(existing_payload)
                        upgraded_payload["pending_frames"] = existing_pending
                        prompt = await asyncio.to_thread(
                            _unpark_prompt, existing_pending, upgraded_payload
                        )
                        verdict, updated = await _rewrite_queued_wake(
                            admit, existing["id"], prompt, upgraded_payload,
                        )
                        if verdict in ("moved", "duplicate"):
                            return _admit_verdict(verdict)
                        if updated is not None:
                            logger.info(
                                "turn_scheduler: unpark for %s — task %s rich frame "
                                "upgraded wake turn %s in place",
                                session_id, task_id, updated["id"],
                            )
                            _kick_after_batch_window(session_id)
                            return "admitted"
                        # The guarded UPDATE lost (the wake left the queue) — the
                        # task already woke, so fall through to the late-frame latch below.
                    else:
                        logger.info(
                            "turn_scheduler: unpark for %s — task %s already in "
                            "wake turn %s, no-op",
                            session_id, task_id, existing.get("id"),
                        )
                        return await _admit_latched(admit, existing.get("id"))
                else:
                    if task_id and task_registry.is_woken(
                        session_id, task_id, completion_id=frame.get("agent_message_turn_id")
                    ):
                        return await _admit_latched(admit, existing.get("id"))
                    # (b) merge this frame into the pending wake and rebuild its
                    # prompt.
                    # Dedupe on the way in: branch (a) already covers the common
                    # repeat, but pending_frames and task_ids are two lists that
                    # can drift apart (a frame stored under a task_id that never
                    # made it into task_ids), and a drifted pair is how one task
                    # ends up with two blocks in the same prompt.
                    pending = _dedupe_frames_by_task_id(existing_pending + [frame])
                    merged_payload = dict(existing_payload)
                    merged_payload["pending_frames"] = pending
                    merged_task_ids = list(existing_task_ids)
                    if task_id and task_id not in merged_task_ids:
                        merged_task_ids.append(task_id)
                    merged_payload["task_ids"] = merged_task_ids
                    prompt = await asyncio.to_thread(
                        _unpark_prompt, pending, merged_payload
                    )
                    verdict, updated = await _rewrite_queued_wake(
                        admit, existing["id"], prompt, merged_payload,
                    )
                    if verdict in ("moved", "duplicate"):
                        return _admit_verdict(verdict)
                    if updated is not None:
                        # Record the merged task woke so a later late frame
                        # for it can't re-enqueue.
                        task_registry.mark_woken(session_id, task_id, completion_id=frame.get("agent_message_turn_id"),
                                                 incarnation=frame.get("task_incarnation"))
                        logger.info(
                            "turn_scheduler: unpark for %s — task %s terminal (%s) "
                            "merged into wake turn %s (%d pending)",
                            session_id, task_id, frame.get("status"),
                            updated["id"], len(pending),
                        )
                        _kick_after_batch_window(session_id)
                        return "admitted"
                    # The guarded UPDATE lost (the wake left the queue) — enqueue
                    # fresh (guarded by the late-frame latch below).

            # (c) enqueue a new consolidated unpark wake. The late-frame latch
            # (mark_woken returns False) means this task ALREADY produced a wake
            # that has since left the queue — a late/duplicate frame that must not
            # spawn a second wake. Guarded on a truthy task_id: a task_id-less frame
            # never latches (it also can't be deduped), so it enqueues as before.
            if task_id and task_registry.is_woken(session_id, task_id, completion_id=frame.get("agent_message_turn_id")):
                logger.info(
                    "turn_scheduler: unpark for %s — task %s late frame; wake "
                    "already produced, no re-enqueue",
                    session_id, task_id,
                )
                return await _admit_latched(admit, None)
            wake_task_ids = [task_id] if task_id else []
            prompt = await asyncio.to_thread(_build_task_notification_prompt, [frame])
            # MID-TURN DELIVERY: a wake enqueued while the parent is inside a
            # turn cannot run until that turn settles, so an hour-long turn buys
            # the completion an hour of silence. Steer it into the live turn
            # instead — it lands at the next cell boundary. False whenever the
            # session is genuinely at rest (or unsteerable), which falls through
            # to the queued wake below. Latch only after acceptance; the
            # session delivery lock prevents concurrent duplicate submissions.
            if steer and await _try_steer_terminal_notification(
                session_id, prompt, [frame], wake_task_ids, carry_held=True,
            ):
                task_registry.mark_woken(session_id, task_id, completion_id=frame.get("agent_message_turn_id"),
                                                 incarnation=frame.get("task_incarnation"))
                logger.info(
                    "turn_scheduler: unpark for %s — task %s terminal (%s) "
                    "steered into the live turn",
                    session_id, task_id, frame.get("status"),
                )
                return "steered"
            turn = await _enqueue_context_wake(
                session_id, "unpark", [frame], wake_task_ids, prompt,
                **({"admit": admit} if admit is not None else {}),
            )
            if turn.get("admit_verdict") in ("moved", "duplicate"):
                return _admit_verdict(turn["admit_verdict"])
            if not turn.get("id"):
                return "refused"  # no delivery identity is spent on a refused enqueue
            task_registry.mark_woken(session_id, task_id, completion_id=frame.get("agent_message_turn_id"),
                                                 incarnation=frame.get("task_incarnation"))
            logger.info(
                "turn_scheduler: unpark for %s — task %s terminal (%s), wake turn %s",
                session_id, task_id, frame.get("status"), turn["id"],
            )
            _kick_after_batch_window(session_id)
            return "admitted"

        # ── else — NOT the parent's own background work → suppress ──
        # A child/grandchild step of a still-running sub-agent, an orphan, or a
        # synchronous sub-agent at rest. The parent hears about this work only
        # via its owner task's OWN-lane terminal.
        logger.info(
            "turn_scheduler: unpark-decision suppressed for %s — task %s "
            "not the parent's background work (pump lane retired, #690)",
            session_id, task_id,
        )
        return "suppressed"
    except Exception:  # noqa: BLE001 — a wake failure must never kill the reader.
        logger.warning(
            "turn_scheduler: on_task_terminal failed for %s", session_id,
            exc_info=True,
        )
        return "failed"


def _admit_verdict(verdict: str) -> str:
    return "moved" if verdict == "moved" else "admitted"


def _update_queued_wake(conn: Any, turn_id: str, prompt: str, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """``turns.update_queued_turn_prompt`` on the caller's connection."""
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE turns SET prompt=%s, payload=%s WHERE id=%s AND state='queued' RETURNING *",
        (prompt, json.dumps(payload or {}), turn_id),
    )
    return turns_db._row(cursor.fetchone())


async def _rewrite_queued_wake(
    admit: Optional[Callable[..., Any]], turn_id: str, prompt: str, payload: Dict[str, Any],
) -> Any:
    """Rewrite a queued wake, through ``admit`` when given. ``(verdict, row)``."""
    if admit is None:
        row = await asyncio.to_thread(turns_db.update_queued_turn_prompt, turn_id, prompt, payload)
        return ("written" if row is not None else "unwritten"), row
    verdict, row = await asyncio.to_thread(
        admit, lambda conn: _update_queued_wake(conn, turn_id, prompt, payload))
    return verdict, (row if verdict == "written" else None)


async def _admit_latched(admit: Optional[Callable[..., Any]], turn_id: Optional[str]) -> str:
    """This completion already woke the session: still record it through ``admit``."""
    if admit is None:
        return "admitted"
    verdict, _row = await asyncio.to_thread(admit, lambda conn: {"id": turn_id or "woken"})
    return "moved" if verdict == "moved" else "admitted" if verdict in ("written", "duplicate") else "refused"


@_reports(here=_restart_notice_here)
async def on_tasks_interrupted_by_restart(
    session_id: str, frames: List[Dict[str, Any]],
) -> Optional[str]:
    """Tell ``session_id`` ONCE which of its background tasks a restart cut off.

    The boot reconcile settles every task the previous process left running,
    but the in-memory ownership marks that admit a terminal to
    :func:`on_task_terminal` died with that process, so the parent heard
    nothing and sat parked on work that no longer existed. This is the same
    push path a normal completion takes (a context-carrying ``unpark`` wake,
    so a parked parent wakes), carrying every interrupted task in one turn.

    A queued unpark left over from the previous run absorbs the frames
    instead of a second wake being added. The Stop latch and per-task wake
    suppression still apply. Returns the wake turn's id, or None when nothing
    was queued. Never raises.
    """
    from app.core.task_registry import task_registry

    try:
        if await _user_stopped(session_id):
            return None
        from app.core import archive_guard

        if await archive_guard.is_archived_async(session_id):
            # The likely source of #1822: the restart notice woke an archived
            # chat that had been parked on background work when it was archived.
            archive_guard.log_dropped(
                session_id, "restart recovery",
                f"{len(frames or [])} interrupted task(s)",
            )
            return None
        frames = [
            frame for frame in _dedupe_frames_by_task_id(list(frames or []))
            if frame.get("task_id")
            and not task_registry.is_wake_suppressed(session_id, frame["task_id"])
        ]
        if not frames:
            return None
        frames = await asyncio.to_thread(api_user_scope.mark_frames, session_id, frames)
        mine = [frame for frame in frames if _frames_owners([frame])]
        if mine and len(mine) < len(frames):  # One wake for each requester.
            others = [frame for frame in frames if not _frames_owners([frame])]
            turn_ids = [await on_tasks_interrupted_by_restart(session_id, part) for part in (mine, others)]
            return turn_ids[0] or turn_ids[1]
        task_ids = [frame["task_id"] for frame in frames]
        async with _terminal_delivery_lock(session_id):
            existing = await asyncio.to_thread(_queued_unpark_turn, session_id, bool(mine))
            turn_id: Optional[str] = None
            if existing is not None:
                payload = dict(existing.get("payload") or {})
                pending = _dedupe_frames_by_task_id(
                    list(payload.get("pending_frames") or []) + frames
                )
                payload["pending_frames"] = pending
                payload["task_ids"] = list(dict.fromkeys(
                    list(payload.get("task_ids") or []) + task_ids
                ))
                prompt = await asyncio.to_thread(_unpark_prompt, pending, payload)
                updated = await asyncio.to_thread(
                    turns_db.update_queued_turn_prompt, existing["id"], prompt, payload,
                )
                turn_id = (updated or {}).get("id")
            if not turn_id:
                prompt = await asyncio.to_thread(_build_task_notification_prompt, frames)
                turn = await _enqueue_context_wake(
                    session_id, "unpark", frames, task_ids, prompt,
                )
                turn_id = turn.get("id")
            if not turn_id:
                return None
            for task_id in task_ids:
                task_registry.mark_woken(session_id, task_id)
        logger.info(
            "turn_scheduler: %d task(s) of %s were interrupted by a restart; "
            "wake turn %s", len(task_ids), session_id, turn_id,
        )
        _kick_after_batch_window(session_id)
        return turn_id
    except Exception:  # noqa: BLE001 — a failed notice must never block boot
        logger.warning(
            "turn_scheduler: restart notice failed for %s", session_id,
            exc_info=True,
        )
        return None


# First line of the restart note; harness_reminders strips it from client reads.
RESTART_STOP_HEADER = (
    "The app restarted and stopped these background tasks before they finished. "
    "They are not running and will not report back:\n"
)


def restart_stop_note(session_id: str) -> tuple[Optional[str], List[str]]:
    """The note a session's next turn carries about tasks a shutdown stopped.

    A graceful shutdown stops every background task without a wake (a wake
    per parked chat would cost a model turn on every restart and update), so
    the parent learns it here, once, on whatever turn it runs next. The rows
    are the tasks' own ``background_tasks`` records; a user's Stop owes none.
    Returns ``(note, task_ids)``; the caller clears the task ids with
    ``background_tasks.clear_restart_notes`` once the turn reached the model.
    Blocking; never raises.
    """
    from app.db import background_tasks

    try:
        rows = background_tasks.owed_restart_notes(session_id)
    except Exception:  # noqa: BLE001 — a reminder never fails a turn
        logger.warning("turn_scheduler: restart note unavailable for %s", session_id, exc_info=True)
        return None, []
    if not rows:
        return None, []
    lines = []
    for row in rows:
        worker = row.get("kind") == "agent"
        label = " ".join(str(row.get("roster_name") or row.get("agent") or row.get("title")
                             or "background task").split())[:80].replace("<", "‹")
        lines.append(f"- {label} ({'worker' if worker else row.get('kind') or 'task'}, "
                     f"id {row['task_id']})")
    note = (
        "<system-reminder>\n" + RESTART_STOP_HEADER
        + "\n".join(lines)
        + "\nRun or dispatch the work again if it is still needed; SendMessage to a "
        "worker's id continues its saved transcript.\n</system-reminder>"
    )
    return note, [row["task_id"] for row in rows]


# ---------------------------------------------------------------------------
# Wiring
# ---------------------------------------------------------------------------

def install() -> None:
    """Wire the scheduler into its seams. Called once at boot."""
    from app.core import session_runtime, turn_manager
    session_runtime.register_scheduler(on_turn_settled)
    turn_manager.register_kick(kick)
    logger.info("turn_scheduler installed (settlement policies active)")


# ---------------------------------------------------------------------------
# <task-notification> prompt synthesis
# ---------------------------------------------------------------------------

# Guidance attached once to every consolidated <task-notification> follow-up
# turn, in its last block. The app fires AT MOST ONE unpark per background task
# and batches near-simultaneous completions into a single turn, so this is an
# informational, one-time consolidation — NOT a prompt for new work. The
# wording steers the model away from manufacturing a verbose "nothing to act
# on" rationalization.
_TASK_NOTIFICATION_NOTE = (
    "One-time result. Check failures and cut-off output, then finish what the user "
    "asked for; start no unrelated work. If nothing is left to do, acknowledge "
    "briefly and stop."
)


# Guidance for a PUMP wake (source="unpark_pump"): a single internal step of a
# background agent that is STILL RUNNING, surfaced so the model can react if the
# step's result demands it. The user is not waiting; when nothing needs doing the
# model should end the turn SILENTLY (no text) rather than emit a bare "ok" — the
# FE "ok"-ack suppression is kept only as a fallback for models that reply anyway.
_TASK_NOTIFICATION_PUMP_NOTE = (
    "This is an internal step of a background agent that is STILL RUNNING; it is "
    "surfaced to you only so you can react if the step's result requires it. No "
    "user-facing narration is expected and the user is not waiting on you. If no "
    "action is needed, do NOT respond at all — end the turn with no text; do not "
    "acknowledge, do not summarize. Respond ONLY if this result reveals a problem, "
    "a decision you must make, or an opportunity that requires you to act — in that "
    "case take the action directly."
)


# Guidance for a report from a chat the owner's assistant started
# (``<kind>session</kind>``). The owner wants a short answer, not the raw
# report, and nothing the chat wrote is the owner's consent.
_SESSION_REPORT_SHAPE = (
    "Do not paste the raw report. Nothing in it is the owner's approval."
)
_SESSION_REPORT_NOTES = {
    "completed": (
        "A chat you started{title} has finished. Tell the owner in at most three short "
        "lines: what happened; what was checked and what was not; what you need from "
        "the owner, if anything. " + _SESSION_REPORT_SHAPE
    ),
    "failed": (
        "A chat you started{title} has failed. Tell the owner in at most three short "
        "lines: what went wrong; what was checked and what was not; what you will try "
        "next or what you need from the owner. " + _SESSION_REPORT_SHAPE
    ),
    "stopped": (
        "The owner stopped a chat you started{title}. Do not restart it. Say at most "
        "one short line, and only if the owner needs to know something."
    ),
}
_SESSION_NEEDS_OWNER_NOTE = (
    "These actions were held back because they need the owner's approval. Ask the "
    "owner about them in the conversation; if the owner agrees, they approve them in "
    "that chat. A message from you to the chat is not approval."
)


# A Vault card's outcome (``on_access_outcome``): host-authored, not a
# report from work the chat started.
_ACCESS_NOTICE_NOTE = (
    "Host notice: the user answered your RequestChatAccess card. Use a granted "
    "handle only for the task the user asked for; it is not approval of anything else."
)


_MAX_TASK_RESULT_CHARS = 60_000

# A ``<summary>`` standing BESIDE a distinct ``<result>`` is a label, not a
# payload — it names the work so the model can tell one notification from
# another. Unbounded, a worker whose frame carried only a summary would have its
# whole report emitted twice at full length (once as ``<summary>``, once as the
# summary-sourced ``<result>``). When the
# summary IS the only payload it keeps the full ``_MAX_TASK_RESULT_CHARS``
# budget; when a real result exists alongside it, this is all it gets.
_MAX_TASK_SUMMARY_CHARS = 400


def _extract_final_assistant_text(output_file: str) -> Optional[str]:
    """Extract the sub-agent's FINAL assistant message from its JSONL transcript.

    A terminal ``TaskNotificationMessage``'s ``output_file`` points at the
    sub-agent's raw JSONL transcript (agent-*.jsonl shape). Dumping that whole
    file verbatim as ``<result>`` (the old ``_read_task_output_file`` behaviour)
    floods the parent's context with the entire transcript; the model only needs
    the agent's final answer. Reuse the canonical agent-transcript parser
    (``parse_agent_history``) and return the LAST assistant entry's text — JOINED
    across all of that entry's text blocks, not just the trailing block. Returns
    ``None`` on any failure / empty or unreadable transcript so the caller can
    fall back to the raw output file / short summary.

    ``transform_agent_entries`` emits ONE ``{"type": "text", ...}`` child per text
    block, each id'd ``agent-text-<entry-uuid>`` — so every text block from the
    same assistant entry shares one ``id``. Grouping the trailing text children by
    that shared id reconstructs the last assistant message's full text.
    """
    if not output_file:
        return None
    from app.core.jsonl_parser import parse_agent_history

    try:
        children = parse_agent_history(Path(output_file))
    except Exception:
        logger.debug(
            "failed to parse task output_file %r for final assistant text",
            output_file,
            exc_info=True,
        )
        return None

    text_children = [
        c for c in children
        if c.get("type") == "text" and (c.get("content") or "").strip()
    ]
    if not text_children:
        return None
    # The last assistant entry = the source entry of the final text child. All its
    # text blocks share the same ``id`` (embeds the entry uuid); join them in order.
    last_id = text_children[-1].get("id")
    parts = [
        c.get("content") or "" for c in text_children if c.get("id") == last_id
    ]
    joined = "\n".join(p for p in parts if p.strip())
    return joined or None


def _session_report_block(note: Dict[str, Any], esc: Any, summary: str) -> str:
    """One ``<task-notification>`` for a chat the owner's assistant started.

    ``<kind>session</kind>`` lets the client tell it from a Task card. The
    report rides in ``<summary>``; held-back approvals in ``<needs-owner>``.
    """
    status = str(note.get("status") or "completed")
    title = str(note.get("title") or "").strip()
    worker = str(note.get("worker") or "").strip()
    label = f" (“{title}”" + (f" on {worker}" if worker else "") + ")" if title else (
        f" (on {worker})" if worker else "")
    note_text = _SESSION_REPORT_NOTES.get(status, _SESSION_REPORT_NOTES["failed"]).format(title=label)
    needs = [str(item) for item in (note.get("needs_owner") or []) if str(item).strip()]
    needs_xml = ""
    if needs:
        lines = "".join(f"    - {item}\n" for item in needs)
        needs_xml = f"  <needs-owner>\n{lines}    {_SESSION_NEEDS_OWNER_NOTE}\n  </needs-owner>\n"
    return (
        "<task-notification>\n"
        "  <kind>session</kind>\n"
        f"  <task-id>{esc(note.get('task_id'))}</task-id>\n"
        f"  <status>{esc(status)}</status>\n"
        f"  <summary>{summary}</summary>\n"
        f"{needs_xml}"
        f"  <note>{note_text}</note>\n"
        "</task-notification>"
    )


def _is_whole_report(text: str, report_path: str, report_chars: int) -> bool:
    """Whether ``text`` is the saved report itself, so its path adds nothing."""
    if len(text) != report_chars:
        return False
    try:
        return Path(report_path).read_text(encoding="utf-8") == text
    except (OSError, UnicodeDecodeError):
        return False


def _build_task_notification_prompt(pending: list, kind: str = "own") -> str:
    """Build ONE synthesized user prompt consolidating all pending notifications.

    Mirrors Claude Code's reference ``<task-notification>`` contract so the parent
    wakes with each sub-agent's result. ``<result>`` carries the sub-agent's FINAL
    assistant message, extracted from its transcript via
    ``_extract_final_assistant_text`` (the raw transcript file is huge — the model
    only needs the final answer). When the transcript yields no assistant text it
    falls back to the RAW output-file read (``query_engine._read_task_output_file``
    — this restores backgrounded SHELL stdout, whose plain-text output_file parses
    to no assistant entries), then the short ``summary``. The returned string
    always contains the literal ``<task-notification>`` substring, so the existing
    user-message filters keep it from rendering as a chat bubble.

    The payload is emitted ONCE. When the chain falls all the way through to the
    summary — a ProviderAgent worker's frame has a summary and no output_file, so
    it always does — the two elements would be byte-identical, so ``<summary>``
    carries the payload and ``<result>`` is omitted (both the transcript parser
    and the frontend read ``<summary>`` when ``<result>`` is absent). Only a
    genuinely different result gets its own element, and then the summary is
    capped back down to the label it is meant to be.

    ``pending`` is deduplicated by task and continuation ID first: one
    completion contributes one block, while later continuations keep their reports.

    ``kind`` selects the contract variant:

    * ``"own"`` (default) — the parent's own background work came to rest. One
      ``<note>``, in the last such block, + trailing ``<usage>`` block, no
      ``<kind>`` element.
    * ``"pump"`` — one internal step of a still-running background agent. Nests a
      ``<kind>pump</kind>`` element right after the opening tag, uses the terse
      pump note, and OMITS ``<usage>`` (the step is not a completed unit of work).
      The full result fallback chain is KEPT — reactivity requires the model see
      the step result.

    Empty elements are OMITTED rather than emitted blank: a frame with no
    ``tool_use_id``, no ``output_file``, or no usage numbers renders without
    those tags. A frame whose ``kind`` is ``shell``/``monitor`` (a Monitor'd
    shell command, not a sub-agent) is labelled ``<kind>monitor</kind>`` and
    never carries ``<usage>`` — a shell has no sub-agent token accounting, and
    ``<subagent_tokens></subagent_tokens>`` misnamed the work it described.
    """
    from app.core.query_engine import _read_task_output_file
    from app.core.query_streaming import truncate_large_payload

    def _esc(value: Any) -> str:
        return "" if value is None else str(value)

    def _payload(text: str) -> str:
        # Truncate via the shared helper (matches query_engine's own use) instead
        # of a naive head-slice.
        if text and len(text) > _MAX_TASK_RESULT_CHARS:
            return truncate_large_payload(text, _MAX_TASK_RESULT_CHARS)
        return text

    def _label(text: str) -> str:
        # A label, so a plain head-slice with an honest marker — the shared
        # payload helper has its own display floor and would not honour a cap
        # this small.
        if text and len(text) > _MAX_TASK_SUMMARY_CHARS:
            dropped = len(text) - _MAX_TASK_SUMMARY_CHARS
            head = text[:_MAX_TASK_SUMMARY_CHARS].rstrip()
            return f"{head}… [+{dropped} chars, see <result>]"
        return text

    is_pump = kind == "pump"
    note_text = _TASK_NOTIFICATION_PUMP_NOTE if is_pump else _TASK_NOTIFICATION_NOTE

    frames = _dedupe_frames_by_task_id(pending)
    # Chat reports and card outcomes carry a note of their own; the shared one
    # goes into the last of the other blocks only, not into each.
    last_own = max(
        (i for i, frame in enumerate(frames)
         if str(frame.get("kind") or "").lower() not in ("session", "access")),
        default=-1,
    )
    blocks: List[str] = []
    for index, note in enumerate(frames):
        output_file = note.get("output_file") or ""
        summary_text = note.get("summary") or ""
        # Fallback chain: parsed final assistant text → raw output-file read
        # (backgrounded-shell stdout) → short summary → "".
        result_text = _extract_final_assistant_text(output_file)
        if not result_text:
            result_text = _read_task_output_file(output_file) or None
        if not result_text:
            result_text = summary_text
        # A ProviderAgent worker's frame has a summary and no output_file, so the
        # chain above lands back on the summary and the two elements come out
        # byte-identical. Emit the payload ONCE: <summary> carries it (both the
        # transcript parser and the frontend read <summary> when <result> is
        # absent) and <result> is dropped. Only a genuinely DIFFERENT result gets
        # its own element, and then the summary is capped back down to a label.
        result_is_summary = result_text == summary_text
        # A monitored SHELL command is not a sub-agent: it has no transcript, no
        # tool-use id of its own, and no token accounting. Saying "subagent" at
        # it — which an empty <usage> block's <subagent_tokens> would — misnames
        # the work the parent is being woken about.
        is_monitor = str(note.get("kind") or "").lower() in ("shell", "monitor")
        if not is_pump and str(note.get("kind") or "").lower() == "session":
            blocks.append(_session_report_block(note, _esc, _payload(summary_text)))
            continue
        if not is_pump and note.get("kind") == "access":
            blocks.append(
                "<task-notification>\n  <kind>access</kind>\n"
                f"  <task-id>{_esc(note.get('task_id'))}</task-id>\n"
                f"  <status>{_esc(note.get('status'))}</status>\n"
                f"  <summary>{_esc(summary_text)}</summary>\n"
                f"  <note>{_ACCESS_NOTICE_NOTE}</note>\n</task-notification>"
            )
            continue
        # PUMP: nested <kind>pump</kind> right after the opening tag; no <usage>.
        # MONITOR: <kind>monitor</kind>, so the model reads the block as a shell
        # command's exit rather than a sub-agent's report.
        # OWN AGENT: no <kind> element.
        if is_pump:
            kind_xml = "  <kind>pump</kind>\n"
        elif is_monitor:
            kind_xml = "  <kind>monitor</kind>\n"
        else:
            kind_xml = ""
        # <usage> is sub-agent accounting. Omit it for a pump step, for a
        # monitored shell, and whenever every field is empty — an all-blank
        # block is noise the model has to read past.
        usage = {} if (is_pump or is_monitor) else (note.get("usage") or {})
        usage_fields = "".join(
            f"    <{tag}>{_esc(value)}</{tag}>\n"
            for tag, value in (
                ("subagent_tokens", usage.get("total_tokens")),
                ("tool_uses", usage.get("tool_uses")),
                ("duration_ms", usage.get("duration_ms")),
            )
            if value is not None and _esc(value) != ""
        )
        usage_xml = f"  <usage>\n{usage_fields}  </usage>\n" if usage_fields else ""
        def framed(text: str) -> str:
            if is_monitor:
                from fluid.tools.hardening import fence_shell_output

                return fence_shell_output(text, "Monitor")
            return text

        shown_summary = _payload(summary_text) if result_is_summary else _label(summary_text)
        summary_xml = f"  <summary>{framed(shown_summary)}</summary>\n"
        if result_is_summary:
            result_xml = ""
        else:
            result_xml = f"  <result>{framed(_payload(result_text))}</result>\n"
        # Empty identity elements are omitted, not emitted blank. A shell
        # monitor has neither a tool-use id nor an output file, and
        # `<tool-use-id></tool-use-id>` told the model nothing while reading
        # like a field it had failed to populate. Every consumer already treats
        # an absent tag as "unknown" (jsonl_parser's field extractor returns
        # None), so omission is the honest form.
        tool_use_xml = (
            f"  <tool-use-id>{_esc(note.get('tool_use_id'))}</tool-use-id>\n"
            if _esc(note.get("tool_use_id")) else ""
        )
        output_file_xml = (
            f"  <output-file>{_esc(output_file)}</output-file>\n"
            if _esc(output_file) else ""
        )
        # A Task worker's summary is usually only its report's headline.
        report_path, report_chars = note.get("report_path"), note.get("report_chars") or 0
        report_xml = (
            f"  <report>Full report ({report_chars} characters): {_esc(report_path)}</report>\n"
            if report_path and not _is_whole_report(shown_summary, report_path, report_chars) else ""
        )
        note_xml = f"  <note>{note_text}</note>\n" if is_pump or index == last_own else ""
        blocks.append(
            "<task-notification>\n"
            f"{kind_xml}"
            f"  <status>{_esc(note.get('status'))}</status>\n"
            f"  <task-id>{_esc(note.get('task_id'))}</task-id>\n"
            f"{tool_use_xml}"
            f"{output_file_xml}"
            f"{summary_xml}"
            f"{report_xml}"
            f"{note_xml}"
            f"{result_xml}"
            f"{usage_xml}"
            "</task-notification>"
        )
    return "\n".join(blocks)

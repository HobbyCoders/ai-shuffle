"""The ``turns`` table — durable per-session turn queue + live-turn state
machine (v2 core).

A *turn* is one unit of work for a session: a user prompt, a queued follow-up,
an unpark wake, a failover retry, an automation intake, and so on. Turns move
through::

    queued -> running -> interrupting -> draining -> completed | aborted
              running --------------------------> parked
              parked ---------------------------> running (compatible send/wake)
              parked ---------------------------> completed
                  (settle_parked_turns — stale-park settlement / CLI-wake at rest)
              running ---------------------------> requeued (back to queued)
                  (dead-lease crash recovery; interrupting/draining dead-lease
                   turns are aborted instead — see ``reap_expired``)
    queued ------------------------------------> completed (stop_reason='steered')
                  (absorb_queued_turn — the queued prompt was handed to the LIVE
                   turn mid-stream as a fluid steer, so it never runs as a turn
                   of its own; its user message is recorded at delivery instead)

At most one turn per session may occupy a *live* state
(``running``/``interrupting``/``draining``) at a time — enforced by the partial
unique index ``idx_turns_one_live_per_session``, exactly the DB-raced ownership
discipline used by ``app.db.runs``. Every transition is a single guarded
UPDATE/INSERT so concurrency is resolved by the database, never by
read-modify-write races in Python: two racers that both try to make a turn live
for the same session will trip the unique index, and the loser returns cleanly.

Event mirroring normally lives in the runtime/command layer. The exception is
settling abandoned parks: every caller (Stop, boot repair, a successor) needs
the same completion record now that parking no longer emits one prematurely.
"""

from __future__ import annotations

from contextlib import nullcontext, suppress
import json
import logging
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Collection, Dict, List, Optional

import psycopg2

from app.core import api_user_scope
from app.core.config import settings
from app.db import generation_jobs, session_event_store
from app.db.base import after_commit, get_db, get_lease_db, parse_jsonb as _parse_json
from app.db.sessions import settings_for
from app.db.compat import phs
from app.db.query_recovery import RECOVERY_ERROR
from app.db.session_questions import discards_attempt
from app.db.stop_receipts import stopped_turns

# Replays are derived history, never boundaries for another replay. This marker
# predates unknown ended_at, so it also identifies older timestamped replays.
_NON_RECOVERED_HISTORY = ("AND NOT (state='aborted' "
                          "AND COALESCE(stop_reason,'')='server_shutdown' "
                          "AND COALESCE(error,'')=%s) ")

logger = logging.getLogger(__name__)

# A second live turn for the same session trips the partial unique index
# (idx_turns_one_live_per_session). psycopg2 raises UniqueViolation
# (IntegrityError) in production; the SQLite test shim raises its own
# IntegrityError. Catch both so the loser of a start/transition race returns
# cleanly (None) either way.
_INTEGRITY_ERRORS = (psycopg2.IntegrityError, sqlite3.IntegrityError)

# Terminal states — settle/park are idempotent no-ops once a turn is here.
TERMINAL_STATES = ("completed", "aborted", "parked")

# Birth identity read from the original turn by remote_task, loop_guard,
# session_orchestration, model_override and spending_limits. A compatible
# wake replaces attempt input, not who launched the work or what it owes.
# Keep this explicit: merging the entire old payload would replay attachments,
# question answers, task_ids and other per-attempt state. Original values win
# even if a wake supplies conflicting identity keys.
_PARKED_IDENTITY_PAYLOAD_KEYS = (
    "task_report_device", "task_report", "task_start_fingerprint", "task_checkout_mode",
    "loop_guard_origin", "orchestration_sender", "orchestration_fingerprint",
    "orchestration_report_device", "model_override",
)
# Unlike launch identity, these belong to the current automated budget. Owner
# input starts a fresh root even when it resumes the same parked row (as do
# human question answers in interactions.answer_question_and_enqueue).
_PARKED_CHAIN_PAYLOAD_KEYS = (
    "orchestration_root", "orchestration_depth", "orchestration_remote_origin",
)
HUMAN_INPUT_SOURCES = frozenset({"user", "queue", "api"})


def _is_human_input(source: Optional[str], payload: Dict[str, Any]) -> bool:
    # Away answers share the user lane, but only an actual owner answer grants
    # a fresh budget. The question producer persists this distinction.
    return source in HUMAN_INPUT_SOURCES and payload.get("question_answer_human_input") is not False


def automatic_answer(turn: Optional[Dict[str, Any]]) -> bool:
    """Whether the row is an answer Away mode gave in the owner's place. It has
    source ``user``, like the owner's own answer; only this flag differs."""
    payload = _parse_json((turn or {}).get("payload")) or {}
    return payload.get("question_answer_human_input") is False


#: Sources whose text a person enters in the app's own chat: typed or spoken
#: (``user``), queued from the composer (``queue``), or the opening prompt of a
#: new worktree or branch chat (``worktree``). A source alone never says a
#: person entered the row (automatic writers use these sources too); the
#: positive :data:`PERSON_ENTERED_KEY` does.
OWNER_ENTRY_SOURCES = frozenset({"user", "queue", "worktree"})
#: Sources whose admission states whether the owner asked for them: the owner
#: entry sources, and a Retry (``resume``), whose own row says whether the
#: owner pressed it (the guard reads that beside the row it re-runs).
ENTRY_STATING_SOURCES = OWNER_ENTRY_SOURCES | frozenset({"resume"})

#: Set on a row's payload only by :func:`enqueue_turn`'s ``person_entered``
#: argument, which only the host's admission points pass, each with the value
#: ``session_modes.person_entry`` decided from the principal the host
#: authenticated (the owner, not an API key, a preview link or nobody): the
#: chat socket's composer send (sent, queued or steering), the owner's own
#: question-card answer, and a worktree or branch chat's opening prompt. Any
#: payload a caller hands in loses it. Retry, hand-off, re-queue and compaction
#: pass the value of the row they copy, and never add it.
PERSON_ENTERED_KEY = "person_entered"
#: Set on a turn another worker forwarded without stating whether a person
#: entered it: a worker from before :data:`PERSON_ENTERED_KEY` existed.
UNSTATED_ENTRY_KEY = "person_entry_unstated"
#: Set instead of :data:`PERSON_ENTERED_KEY` when an admission point's sender
#: was the agent browser's preview link (``session_modes.CALLER_PREVIEW``). It
#: only names the refusal; it never lets a row through.
PREVIEW_ENTRY_KEY = "person_entry_preview"


#: Command IDs of the wakes that bring a finished generation to its chat
#: (``app.core.generation_jobs``).
GENERATION_WAKE = generation_jobs.WAKE


def person_entered(turn: Optional[Dict[str, Any]]) -> bool:
    """Whether a person entered this row's text in the app's own chat.

    Read from the row's OWN admission, never its accounting origin
    (``logical_source`` / ``birth_source``): only an owner source whose payload
    carries the positive :data:`PERSON_ENTERED_KEY` counts. A missing key is
    not a person, whoever wrote the row (Away's answer to a question, a request
    the voice assistant wrote, a parked turn's automatic resume, a row from
    before the key existed).
    """
    if not turn or turn.get("source") not in OWNER_ENTRY_SOURCES:
        return False
    payload = _parse_json(turn.get("payload")) or {}
    return payload.get(PERSON_ENTERED_KEY) is True


#: Why an owner-source row is not person-entered, where the row says so
#: (:func:`entry_provenance`). Never a pass: only ``True`` is.
ENTRY_VOICE = "voice"          # a request the voice assistant wrote
ENTRY_UNSTATED = "unstated"    # forwarded by a worker too old to say
ENTRY_PREVIEW = "preview"      # sent through an agent's preview link
_ENTRY_REASONS = (ENTRY_VOICE, ENTRY_UNSTATED, ENTRY_PREVIEW)


def entry_provenance(turn: Optional[Dict[str, Any]]) -> Any:
    """``True`` when a person entered the row; otherwise why not, if known.

    ``ENTRY_VOICE``, ``ENTRY_UNSTATED`` or ``ENTRY_PREVIEW`` name the reason;
    ``False`` is any other row. Only the Antigravity guard reads the reason.
    """
    if person_entered(turn):
        return True
    payload = (_parse_json((turn or {}).get("payload")) or {}) if turn else {}
    if payload.get(PREVIEW_ENTRY_KEY):
        return ENTRY_PREVIEW
    if payload.get("voice_delegation"):
        return ENTRY_VOICE
    if payload.get(UNSTATED_ENTRY_KEY):
        return ENTRY_UNSTATED
    return False


def entry_state(value: Any) -> Any:
    """A carried :func:`entry_provenance` value, anything else read as ``False``."""
    return value if value is True or value in _ENTRY_REASONS else False


#: What the person who entered a row typed, when its prompt is a message the
#: app wrote around it (a marked page element, a diff comment, a card).
OWNER_WORDS_KEY = "owner_words"


def owner_words_payload(words: Any) -> Dict[str, str]:
    """The payload part for a send whose client named the typed words in it
    ("" for none); nothing when it named none, so the whole prompt is theirs."""
    return {OWNER_WORDS_KEY: words[:65_536]} if isinstance(words, str) else {}


def entry_payload(payload: Optional[Dict[str, Any]], person_entered: Any) -> Dict[str, Any]:
    """``payload`` with the admission's own entry fact and no caller's.

    ``person_entered`` is an admission point's ``session_modes.person_entry``
    value, or the value a copy carries: only ``True`` writes
    :data:`PERSON_ENTERED_KEY`; ``ENTRY_PREVIEW`` writes :data:`PREVIEW_ENTRY_KEY` and
    ``ENTRY_UNSTATED`` :data:`UNSTATED_ENTRY_KEY` (reasons, never a pass).
    Either key arriving in ``payload`` is dropped first.
    """
    out = {k: v for k, v in (payload or {}).items()
           if k not in (PERSON_ENTERED_KEY, PREVIEW_ENTRY_KEY)}
    if person_entered is True:
        out[PERSON_ENTERED_KEY] = True
    elif person_entered == ENTRY_PREVIEW:
        out[PREVIEW_ENTRY_KEY] = True
    elif person_entered == ENTRY_UNSTATED:
        out[UNSTATED_ENTRY_KEY] = True
    return out


def _carried_entry(payload: Dict[str, Any]) -> Any:
    """The ``person_entered`` value a copy of a row with ``payload`` passes on."""
    if payload.get(PERSON_ENTERED_KEY) is True:
        return True
    return ENTRY_PREVIEW if payload.get(PREVIEW_ENTRY_KEY) else False


def logical_source(turn: Optional[Dict[str, Any]]) -> Optional[str]:
    """The source that began the current work, not an in-place wake's source.

    Automatic continuations retain that source durably across parks/restarts.
    Human input supersedes it, and the next automatic wake follows the human
    job, not the older worker/peer job that originally occupied this row.
    """
    if not turn:
        return None
    source = turn.get("source")
    payload = _parse_json(turn.get("payload")) or {}
    if not _is_human_input(source, payload) and payload.get("continued_turn"):
        birth_source = payload.get("birth_source")
        if isinstance(birth_source, str) and birth_source:
            return birth_source
    return source


def _row(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Normalize a fetched turn row: decode JSONB columns to Python objects."""
    if row is None:
        return None
    d = dict(row)
    d["overrides"] = _parse_json(d.get("overrides")) or {}
    d["payload"] = _parse_json(d.get("payload")) or {}
    return d


def _rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [d for r in rows if (d := _row(r)) is not None]


# Sources whose folder list the owner named on this send. ``turn_manager``
# saves that list to the session row before enqueueing (``_BINDING_SOURCES``
# there), so the turn keeps exactly what it was sent with. Every other row
# (peer message, wake, failover, auto-continue, retry) copied its list from an
# earlier turn and runs with the chat's stored folders instead (#1852).
OWNER_NAMED_FOLDER_SOURCES = frozenset({"user", "queue", "api", "worktree", "connector"})


#: The session columns :func:`_session_bound_overrides` reads.
_BOUND_COLUMNS = "context_window, workspace_project_ids, is_worker, fast, speed"


def _inherits_speed(source: Optional[str], payload: Dict[str, Any]) -> bool:
    """Is this turn's speed pair one the person did not pick on this send?"""
    from app.core.turn_manager import _BINDING_SOURCES, VOICE_DELEGATION, WORKER_BOUND

    return (source not in _BINDING_SOURCES
            or bool(payload.get(WORKER_BOUND) or payload.get(VOICE_DELEGATION)))


def _session_bound_overrides(
    overrides: Dict[str, Any], source: Optional[str], binding: Optional[Dict[str, Any]],
    payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """``overrides`` with the session row's run binding applied, where the row
    is authoritative over a value copied from an earlier turn.

    ``context_window``: the acknowledged pin always wins (#1866).
    ``workspace_project_ids``: a row not from :data:`OWNER_NAMED_FOLDER_SOURCES`
    that names a list gets the chat's stored list, so a folder the owner
    removed after the copied turn started never comes back. A row naming no
    list is left alone (``query_options`` reads the stored list itself).
    ``fast``/``speed`` on a delegated worker's turn the person did not pick
    (its dispatch, a wake, a peer message, a message bound to its own turn, a
    voice hand-off): the worker's saved pair, which its parent's later switch
    may have changed (``sessions_permissions.propagate_fast``). A pinned
    worker's saved pair is its own pick.
    """
    if not binding:
        return overrides
    result = overrides
    if binding.get("context_window"):
        result = {**result, "context_window": binding["context_window"]}
    if (binding.get("is_worker") and binding.get("fast") is not None
            and (result.get("fast") is not None or result.get("speed"))
            and _inherits_speed(source, payload or {})):
        from app.core.model_speed import stored_pair

        result = {**result, **stored_pair(prior=binding)}
    if "workspace_project_ids" in result and source not in OWNER_NAMED_FOLDER_SOURCES:
        from app.core.workspace_folders import normalize_workspace_project_ids

        result = dict(result)
        try:
            result["workspace_project_ids"] = normalize_workspace_project_ids(
                binding.get("workspace_project_ids"))
        except ValueError:
            # Unreadable stored list: name none, so the run path reports it.
            result.pop("workspace_project_ids")
    return result


# ---------------------------------------------------------------------------
# Session working time (sessions.work_ms / sessions.work_started_at)
# ---------------------------------------------------------------------------
#
# The sidebar shows how long a session has actually worked: the sum of its
# turns' live intervals (start -> settle/park), never the idle gaps between
# them. The total lives on the SESSION row rather than being summed from this
# table on read because session rows travel to peer workers and turns do not
# (app/network/policy.py), so a mirrored session could never show it otherwise.
#
# Each transition that ends a live interval banks it exactly once: the guarded
# UPDATE only returns a row on the transition that actually happened. The
# session write runs in its OWN transaction after the turn transition commits,
# so a failure there can never roll back or deadlock the transition; a crash
# between the two loses one interval, nothing more. A requeued crash turn banks
# nothing (its partial run is discarded along with its started_at).
#
# Time a live turn spends blocked on the USER (a permission prompt or an
# AskUser question) is not working time either (owner decision, 2026-10-01).
# ``work_started_at`` is therefore the start of the turn's current COUNTED
# segment, not of the turn: ``pause_session_work`` banks the segment and
# clears it when the runner starts waiting on an answer, and
# ``resume_session_work`` opens a new one when the answer arrives. A turn
# that ends banks from that segment start (clamped to its own start), so the
# pre-prompt part, banked at pause time, is never counted twice.
#
# Time a session spends PARKED does count (owner decision, 2026-10-29): a
# session only parks while its own background work (a Monitor shell, a
# sub-agent) is still running, so the card keeps counting through the park.
# ``park_turn`` banks the foreground segment and leaves ``work_started_at``
# open at the park time. With no turn in the live slot, a non-NULL
# ``work_started_at`` is that open park segment. It is closed exactly where
# the park ends: the next turn taking the live slot banks it up to its own
# start (``_record_session_work``), and ``close_park_segment`` banks it when
# the parked rows settle or the parked marker clears with no turn following.
#
# The chat's own timer counts working time since the owner's last message.
# ``work_baseline_ms`` is the total at the moment that message's turn started:
# the timer shows the total minus it. Only ``start_turn`` moves it, and only
# for a message that opens a turn (``_message_opens_work``), so a wake or a
# message folded into a running turn leaves the timer going. NULL = unknown
# (no message since the column existed, or an older worker wrote the row).

def _to_utc(value: Any) -> Optional[datetime]:
    """A DB timestamp (aware/naive datetime or text) as an aware UTC datetime."""
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def interval_ms(started_at: Any, ended_at: Any) -> int:
    """Milliseconds between two DB timestamps; 0 when either is missing."""
    start, end = _to_utc(started_at), _to_utc(ended_at)
    if start is None or end is None or end <= start:
        return 0
    return int((end - start).total_seconds() * 1000)


_LIVE_TURN_START_SQL = (
    "(SELECT MAX(t.started_at) FROM turns t "
    " WHERE t.session_id = %s AND t.state IN ('running','interrupting','draining'))"
)


# Whether the session is still parked: its marker, or a ``parked`` turn row.
# Used in a ``FROM sessions`` query.
_STILL_PARKED_SQL = (
    "(sessions.parked_task_kind IS NOT NULL OR EXISTS (SELECT 1 FROM turns p "
    " WHERE p.session_id = sessions.id AND p.state = 'parked'))"
)


def _record_session_work(
    session_id: Optional[str], banked_ms: int = 0, *, keep_park: bool = False,
    set_baseline: bool = False, resumed_park: bool = False,
) -> None:
    """Bank ``banked_ms`` onto the session and re-derive its live-turn start.

    ``work_started_at`` is re-read from the turn holding the session's live
    slot, so a missed write self-corrects on the next start. An open park
    segment (see the section comment) is banked up to that live start first,
    but only while the session is still parked (its marker or a ``parked``
    row), so a start left behind by a failed write never counts idle time.
    ``keep_park`` (a turn recorded beside the park, never in the live slot)
    leaves an open park segment open when no turn holds the live slot.
    ``set_baseline`` (the owner's message just opened the live turn) records
    the new total as the point the chat's timer counts from.
    ``resumed_park`` (the parked row itself just went live) says the session
    was parked when neither a marker nor a ``parked`` row is left to.
    Never raises: the working-time display must never break a turn transition.
    """
    if not session_id:
        return
    try:
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT work_started_at, "
                f"{_LIVE_TURN_START_SQL} AS live_started, "
                f"{_STILL_PARKED_SQL} AS still_parked "
                "FROM sessions WHERE id = %s FOR UPDATE",
                (session_id, session_id),
            )
            row = cursor.fetchone()
            if row is None:
                return
            park_ms = 0
            kept = None
            if row["still_parked"] or resumed_park:
                if row["live_started"] is not None:
                    park_ms = interval_ms(row["work_started_at"], row["live_started"])
                elif keep_park:
                    kept = _to_utc(row["work_started_at"])
            added_ms = max(0, int(banked_ms)) + park_ms
            cursor.execute(
                "UPDATE sessions SET work_ms = COALESCE(work_ms, 0) + %s, "
                "work_baseline_ms = CASE WHEN %s THEN COALESCE(work_ms, 0) + %s "
                "ELSE work_baseline_ms END, "
                f"work_started_at = COALESCE({_LIVE_TURN_START_SQL}, %s) "
                "WHERE id = %s",
                (added_ms, set_baseline, added_ms, session_id, kept, session_id),
            )
    except Exception:  # noqa: BLE001 — display bookkeeping only
        logger.warning("Session work-time update failed for %s", session_id, exc_info=True)


def _bank_live_segment(
    session_id: Optional[str], turn_started_at: Any, end: Any, *, open_park: bool = False,
) -> None:
    """Bank the counted segment of a turn that just left the live slot.

    The segment runs from the session's ``work_started_at`` (the turn's start,
    or the answer that last resumed it, clamped to the turn's own start) to
    ``end``. A NULL segment start means the turn ended while blocked on the
    user: everything before the prompt was banked at pause time, so nothing
    more is added. ``open_park`` (a park) then opens the park segment at
    ``end`` when no other turn holds the live slot. Never raises.
    """
    if not session_id:
        return
    try:
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT work_started_at FROM sessions WHERE id = %s FOR UPDATE",
                (session_id,),
            )
            row = cursor.fetchone()
            if row is None:
                return
            segment_start = _to_utc(row["work_started_at"])
            banked = 0
            if segment_start is not None:
                turn_start = _to_utc(turn_started_at)
                if turn_start is not None and turn_start > segment_start:
                    segment_start = turn_start
                banked = interval_ms(segment_start, end)
            park_start = _to_utc(end) if open_park else None
            cursor.execute(
                "UPDATE sessions SET work_ms = COALESCE(work_ms, 0) + %s, "
                f"work_started_at = COALESCE({_LIVE_TURN_START_SQL}, %s) "
                "WHERE id = %s",
                (banked, session_id, park_start, session_id),
            )
    except Exception:  # noqa: BLE001 — display bookkeeping only
        logger.warning("Session work-time update failed for %s", session_id, exc_info=True)


def pause_session_work(session_id: Optional[str]) -> bool:
    """Stop counting while a live turn, or a park's background work, blocks
    on the user.

    Banks the open segment up to now and clears ``work_started_at``. Returns
    True when the row changed (a segment was open). Never raises.
    """
    if not session_id:
        return False
    try:
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT work_started_at, NOW() AS db_now, "
                f"{_LIVE_TURN_START_SQL} AS live_started, "
                f"{_STILL_PARKED_SQL} AS still_parked "
                "FROM sessions WHERE id = %s FOR UPDATE",
                (session_id, session_id),
            )
            row = cursor.fetchone()
            if row is None or row["work_started_at"] is None:
                return False
            segment_start = _to_utc(row["work_started_at"])
            live_start = _to_utc(row["live_started"])
            banked = 0
            if segment_start is not None and live_start is not None:
                banked = interval_ms(max(segment_start, live_start), row["db_now"])
            elif segment_start is not None and row["still_parked"]:
                # An open park segment: bank it; the answer reopens it.
                banked = interval_ms(segment_start, row["db_now"])
            # Otherwise no live turn and no park means a stale start: clear it
            # and bank nothing.
            cursor.execute(
                "UPDATE sessions SET work_ms = COALESCE(work_ms, 0) + %s, "
                "work_started_at = NULL WHERE id = %s",
                (banked, session_id),
            )
            return True
    except Exception:  # noqa: BLE001 — display bookkeeping only
        logger.warning("Session work-time pause failed for %s", session_id, exc_info=True)
        return False


def resume_session_work(session_id: Optional[str]) -> bool:
    """Start counting again once the user has answered.

    Opens a new segment at now, but only while a turn still holds the live
    slot or the session is still parked on its background work, and no
    segment is open. Returns True when the row changed. Never raises.
    """
    if not session_id:
        return False
    try:
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE sessions SET work_started_at = NOW() "
                "WHERE id = %s AND work_started_at IS NULL "
                "AND (EXISTS (SELECT 1 FROM turns t WHERE t.session_id = %s "
                "  AND t.state IN ('running','interrupting','draining')) "
                f"  OR {_STILL_PARKED_SQL})",
                (session_id, session_id),
            )
            return cursor.rowcount > 0
    except Exception:  # noqa: BLE001 — display bookkeeping only
        logger.warning("Session work-time resume failed for %s", session_id, exc_info=True)
        return False


def _close_park_segment_on(cursor: Any, session_id: str, bank: bool) -> bool:
    cursor.execute(
        "SELECT work_started_at, NOW() AS db_now, "
        f"{_LIVE_TURN_START_SQL} AS live_started "
        "FROM sessions WHERE id = %s FOR UPDATE",
        (session_id, session_id),
    )
    row = cursor.fetchone()
    # A turn in the live slot owns the segment; nothing is parked to close.
    if row is None or row["work_started_at"] is None or row["live_started"] is not None:
        return False
    banked = interval_ms(row["work_started_at"], row["db_now"]) if bank else 0
    cursor.execute(
        "UPDATE sessions SET work_ms = COALESCE(work_ms, 0) + %s, "
        "work_started_at = NULL WHERE id = %s",
        (banked, session_id),
    )
    return True


def close_park_segment(session_id: Optional[str], *, bank: bool = True, _conn: Any = None) -> bool:
    """End a park's counted segment when the park ends with no turn following.

    Banks the open park segment up to now (``bank=False`` drops it, for a
    park whose end time is unknown, such as one a server restart cut off) and
    clears ``work_started_at``. A no-op while a turn holds the live slot.
    Returns True when the row changed. With ``_conn`` it runs inside the
    caller's transaction; otherwise in its own and never raises.
    """
    if not session_id:
        return False
    if _conn is not None:
        return _close_park_segment_on(_conn.cursor(), session_id, bank)
    try:
        with get_db() as conn:
            return _close_park_segment_on(conn.cursor(), session_id, bank)
    except Exception:  # noqa: BLE001 — display bookkeeping only
        logger.warning("Session park-time close failed for %s", session_id, exc_info=True)
        return False


def _dead_runner_end(row: Dict[str, Any]) -> Optional[datetime]:
    """End of a turn whose runner died: its run's lease expiry, if earlier.

    The reap and the orphan Stop stamp ``ended_at=NOW()``, which can be long
    after the runner stopped (a worker that was down for an hour reaps at
    boot). The run's ``lease_expires_at`` bounds when it last worked. Runs
    after the transition commits, like the session write; never raises.
    """
    end = _to_utc(row.get("ended_at"))
    run_id = row.get("run_id")
    if run_id:
        try:
            with get_db() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT lease_expires_at FROM runs WHERE id=%s", (run_id,))
                run = cursor.fetchone()
            lease_end = _to_utc(run["lease_expires_at"]) if run else None
            if lease_end is not None and (end is None or lease_end < end):
                end = lease_end
        except Exception:  # noqa: BLE001 — display bookkeeping only
            logger.debug("Run lease lookup failed for %s", run_id, exc_info=True)
    return end


# The one local poster arms this before checking for live (including queued) turns.
poster_waiter: tuple[str, Callable[[], Any]] | None = None


def _wake_poster(session_id: str) -> None:
    waiter = poster_waiter  # Check after commit: delivery could race the write.
    if waiter and waiter[0] == session_id:
        with suppress(RuntimeError):  # The watch loop may already have shut down.
            waiter[1]()


def _bank_ended(row: Optional[Dict[str, Any]], *, open_park: bool = False) -> None:
    """Bank a turn row that just left the live slot (settled, parked, aborted).

    A row that never started (a queued turn removed or aborted) never held
    the slot, so the segment of the turn that does hold it is left alone.
    """
    if row and row["state"] in TERMINAL_STATES:
        _wake_poster(row["session_id"])
    if row is None or row.get("started_at") is None:
        return
    _bank_live_segment(
        row.get("session_id"), row.get("started_at"), row.get("ended_at"), open_park=open_park,
    )


# ---------------------------------------------------------------------------
# Enqueue
# ---------------------------------------------------------------------------

# The breaker is stored on the failing turn, not in a process-local latch. It
# survives restarts without a new session-state schema or trusting error text.
CWD_FAILURE_KEY = "working_directory_failure"
# Connector intake is unattended (unlike a fresh authenticated conversation
# request); it must not turn a platform message into permission to retry.
CWD_OWNER_SOURCES = frozenset({"user", "queue", "resume", "api", "worktree"})

# Compact-first pairs the app admits on its own: compact-then-continue after a
# context-limit stop (``auto_continue``) and the usage-reset resume (``wakeup``).
AUTOMATIC_PAIR_SOURCES = frozenset({"auto_continue", "wakeup"})

# Payload key linking both rows of a compact-then-continue pair to the turn
# the context limit cut off (``app.core.compact_continue.PAYLOAD_KEY``).
COMPACTION_CONTINUATION_KEY = "compaction_continuation"

# Marks a pair's emergency ``/compact`` (``retry_pair_compaction(...,
# emergency=True)``): the delegated leg may let Claude Code's summarizer stand
# in when Fluid has nothing more. Only the scheduler writes it, never a person.
EMERGENCY_COMPACTION_KEY = "emergency_compaction"

# The usage-reset resume's marker (``app.core.limit_resume.PAYLOAD_KEY``): kept
# on its compact row too, so the hold on automatic turns lets both rows run.
LIMIT_RESUME_KEY = "limit_resumed"

# A scoped terminal-task Stop lives on its targeted turn. The session-row lock
# serializes it with admission/claim, including an owner's newer message.
TASK_STOP_KEY = "terminal_task_stop"


def _task_stop(cursor, session_id: str, *, owner: bool = False) -> bool:
    cursor.execute(
        "SELECT * FROM turns WHERE session_id=%s "
        "AND payload ->> 'terminal_task_stop' IS NOT NULL "
        "ORDER BY position DESC, insert_order DESC, created_at DESC, id DESC LIMIT 1",
        (session_id,),
    )
    row = _row(cursor.fetchone())
    if not row or not row["payload"].get(TASK_STOP_KEY):
        return False
    if owner:
        payload = {**row["payload"], TASK_STOP_KEY: False}
        cursor.execute("UPDATE turns SET payload=%s WHERE id=%s", (json.dumps(payload), row["id"]))
        from app.core.task_registry import task_registry
        task_registry.clear_user_stop(session_id)
        return False
    return True


def _cwd_failure(cursor, session_id: str):
    cursor.execute(
        "SELECT * FROM turns WHERE session_id=%s "
        "AND payload ->> 'working_directory_failure' IS NOT NULL "
        "ORDER BY ended_at DESC NULLS FIRST, position DESC, insert_order DESC, "
        "created_at DESC, id DESC LIMIT 1",
        (session_id,),
    )
    row = _row(cursor.fetchone())
    failure = (row or {}).get("payload", {}).get(CWD_FAILURE_KEY) or {}
    if failure.get("instance_id") != settings.effective_instance_id:
        return None, None  # another worker's filesystem is not ours to judge
    return row, failure


def _clear_cwd_failure(cursor, row, failure):
    payload = dict(row["payload"])
    payload[CWD_FAILURE_KEY] = {**failure, "blocked": False}
    cursor.execute("UPDATE turns SET payload=%s WHERE id=%s", (json.dumps(payload), row["id"]))
    cursor.execute("UPDATE sessions SET status='active' WHERE id=%s AND status='failed'",
                   (row["session_id"],))
    # Recovery closes this incident, so a later unrelated stall gets a new row.
    cursor.execute("UPDATE notifications SET dismissed=TRUE WHERE session_id=%s "
                   "AND category='wake_failed' AND source='server' AND dismissed=FALSE "
                   "AND user_id = (SELECT COALESCE(api_user_id, 'admin') FROM sessions WHERE id=%s)",
                   (row["session_id"], row["session_id"]))


def _cwd_blocked(cursor, session_id: str, *, owner: bool = False):
    from pathlib import Path

    row, failure = _cwd_failure(cursor, session_id)
    if not failure or not failure.get("blocked"):
        return None
    if owner or Path(failure["path"]).is_dir():
        _clear_cwd_failure(cursor, row, failure)
        return None
    return failure


def get_cwd_failure(session_id: str) -> Optional[Dict[str, Any]]:
    """Only the exact restored path or an owner turn releases automatic wakes."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM sessions WHERE id=%s FOR UPDATE", (session_id,))
        return _cwd_blocked(cursor, session_id)


def block_missing_cwd(session_id: str, turn_id: str, path: str, reason: str) -> bool:
    """Arm before emitting the terminal error; stale runtimes cannot arm it."""
    from pathlib import Path

    if not path:
        return False
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM sessions WHERE id=%s FOR UPDATE", (session_id,))
        cursor.execute("SELECT * FROM turns WHERE id=%s AND session_id=%s "
                       "AND state IN ('running','interrupting','draining')", (turn_id, session_id))
        row = _row(cursor.fetchone())
        if row is None:
            return False
        # A new explicit owner send may already be queued behind this failing
        # turn. That send is authority to retry; an old queued peer is not.
        cursor.execute(
            "SELECT source FROM turns WHERE session_id=%s AND state='queued' AND position>%s",
            (session_id, row["position"]),
        )
        resumed = any(r["source"] in CWD_OWNER_SOURCES for r in cursor.fetchall())
        blocked = not resumed and not Path(path).is_dir()
        payload = dict(row["payload"])
        payload[CWD_FAILURE_KEY] = {"path": str(path), "reason": reason, "blocked": blocked,
                                    "turn_id": turn_id, "instance_id": settings.effective_instance_id}
        cursor.execute("UPDATE turns SET payload=%s WHERE id=%s", (json.dumps(payload), turn_id))
        if blocked:
            cursor.execute("UPDATE sessions SET status='failed' WHERE id=%s AND status='active'", (session_id,))
        return blocked


# What a Stop applies to, recorded in the transaction that admits it. Everything
# it may end is named here, so nothing admitted later can be reached by it, on
# this install or another. ``input_cutoff`` is the session's newest
# ``insert_order`` then: only a person's message above it outlives this Stop.
# ``stop_seq`` is its place in the session's Stops (``session_stops``), which is
# what any install holds a wake against, however that wake's delete went.
STOP_RECEIPT_KEY = "stop_receipt"
# The arm boundary travels with a claimed wake, including compact-first pairs.
# Claiming deletes the wake row; Stop can still arrive before durable admission.
WAKE_STOP_SEQ_KEY = "wake_stop_seq"


def _wake_cancelled_by_stop(cursor: Any, turn: Dict[str, Any]) -> bool:
    seq = (turn.get("payload") or {}).get(WAKE_STOP_SEQ_KEY)
    if seq is None:
        return False
    cursor.execute("SELECT stop_seq FROM session_stops WHERE session_id=%s", (turn["session_id"],))
    latest = cursor.fetchone()
    return latest is not None and int(seq) < int(latest["stop_seq"])


def wake_cancelled_by_stop(turn: Dict[str, Any]) -> bool:
    if (turn.get("payload") or {}).get(WAKE_STOP_SEQ_KEY) is None:
        return False
    with get_db() as conn:
        return _wake_cancelled_by_stop(conn.cursor(), turn)


def _generation_wake_ended(conn: Any, turn: Optional[Dict[str, Any]]) -> None:
    """In the transaction that ended ``turn``: if the person's Stop cancelled a generation's wake, the chat still
    has to hear of the job. Not for another end, such as an automation's time limit: that would wake it again."""
    if (turn and str(turn.get("command_id")).startswith(GENERATION_WAKE)
            and _wake_cancelled_by_stop(conn.cursor(), turn)):
        generation_jobs.wake_stopped(conn, turn["command_id"], started=turn.get("started_at") is not None)


def generation_unshown(job_id: str) -> None:
    """A result counted as shown and was not: if its wake's turn ended meanwhile, that turn did not see it."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM turns WHERE command_id LIKE %s ORDER BY insert_order DESC LIMIT 1",
                       (f"{GENERATION_WAKE}{job_id}:%",))
        turn = _row(cursor.fetchone())
        if turn and turn["state"] in TERMINAL_STATES:
            _generation_wake_ended(conn, turn)


def _abort_cancelled_wake(conn: Any, turn: Dict[str, Any]) -> Dict[str, Any]:
    cursor = conn.cursor()
    cursor.execute("UPDATE turns SET state='aborted', stop_reason='interrupted', ended_at=NOW() "
                   "WHERE id=%s AND state='queued' RETURNING *", (turn["id"],))
    aborted = _row(cursor.fetchone())
    _generation_wake_ended(conn, aborted)
    return aborted or turn

# Stamped by ``turn_manager`` on what a person just sent, and never copied to a
# row re-queued from it: only that lifts a Stop on the install that holds it.
PERSON_INPUT_KEY = "person_input"
PERSON_INPUT_SOURCES = ("user", "queue", "resume")
USER_STOP_SOURCES = ("user_stop", "user_stopped")


def _park_identity(row: Dict[str, Any]) -> Dict[str, Any]:
    ended_at = row.get("ended_at")
    return {"id": row["id"], "run_id": row.get("run_id"),
            "ended_at": ended_at.isoformat() if hasattr(ended_at, "isoformat") else ended_at}


def _stop_owner(cursor: Any, session_id: str) -> tuple[dict, Optional[dict]]:
    """Identity of the latest ownership/start, including released run history."""
    cursor.execute("SELECT * FROM turns WHERE session_id=%s AND started_at IS NOT NULL "
                   "ORDER BY started_at DESC, insert_order DESC, created_at DESC, position DESC, id DESC LIMIT 1",
                   (session_id,))
    latest = _row(cursor.fetchone())
    cursor.execute("SELECT id FROM runs WHERE session_id=%s ORDER BY fence_token DESC LIMIT 1", (session_id,))
    run = cursor.fetchone()
    owner = {"run_id": run["id"] if run else None, "turn": None}
    if latest:
        owner["turn"] = {"id": latest["id"], "run_id": latest.get("run_id"),
                         "started_at": str(latest["started_at"]),
                         "input_order": latest["payload"].get("accepted_input_order", latest["insert_order"])}
    return owner, latest


def _lock_stop_admission(cursor: Any, session_id: str) -> bool:
    # S only: start/enqueue and terminal delivery share it. No run/counter
    # writes here, and a writer waiting on C may already hold R. Owner reads
    # are MVCC snapshots; an ownership claim cannot start a turn through S.
    cursor.execute("SELECT id FROM sessions WHERE id=%s FOR UPDATE", (session_id,))
    return cursor.fetchone() is not None


def capture_stop_receipt(
    session_id: str, turn_id: Optional[str], flipped: Optional[dict],
) -> Optional[dict]:
    """Admit cleanup AND capture its input/ownership boundary, or refuse it.

    Reuse the flip's receipt (including an empty one), never a fresh boundary
    after that flip. Parked/failure-owned and idle Stops capture under the same
    admission lock that enqueue/start take. No marker or terminal intent moves.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        if not _lock_stop_admission(cursor, session_id):
            return None
        owner, latest = _stop_owner(cursor, session_id)
        target = flipped["id"] if flipped is not None else turn_id
        if target is not None:
            if not latest or latest["id"] != target:
                return None
            if owner["run_id"] is not None and owner["run_id"] != latest.get("run_id"):
                return None
            if flipped is None and not (latest["state"] == "parked" or (
                    latest["state"] == "draining" and latest.get("stop_reason") == "recording_failed")):
                return None
        captured = ((flipped or {}).get("payload") or {}).get(STOP_RECEIPT_KEY)
        if captured is not None:
            return {"cleanup_guard": owner, **captured}
        return _stop_receipt(cursor, session_id)


def apply_stop_receipt(session_id: str, receipt: dict, apply: Callable[[bool], Any]) -> Any:
    """Keep captured input authority, latching only while no newer input exists.

    The callback is synchronous and runs under S, so start/enqueue cannot slip
    between revalidation and latching. No lock survives this call or any await.
    Legacy receipts have only a cutoff: never let those latch a later start.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        if not _lock_stop_admission(cursor, session_id):
            return None
        owner, latest = _stop_owner(cursor, session_id)
        if "cleanup_guard" in receipt and owner != receipt["cleanup_guard"]:
            return None
        if latest and owner["run_id"] is not None and owner["run_id"] != latest.get("run_id"):
            return None
        cutoff = receipt.get("input_cutoff")
        if cutoff is None:
            return None
        if latest and latest["payload"].get("accepted_input_order", latest["insert_order"]) > cutoff:
            return None
        cursor.execute("SELECT 1 FROM turns WHERE session_id=%s AND insert_order>%s "
                       "AND source IN ('user','queue','resume') LIMIT 1", (session_id, cutoff))
        # Newer queued input lifts the latch, not this Stop's authority over
        # older captured words. Only an ownership change discards the receipt.
        return apply(cursor.fetchone() is None)


def _stop_receipt(cursor: Any, session_id: str, *, idle: bool = True) -> Dict[str, Any]:
    """Records this Stop, then reads what it applies to.

    The record is its own row, so a held turn or wake cannot block it, and a wake
    armed at any time before this commits carries an older sequence: that holds
    for one armed while this transaction waited for its turn row. The rest are
    plain reads, which no row lock can hold up. ``insert_order`` is assigned under
    the admission lock, so it follows commit order: each row at or below the
    cutoff has committed, and each above it was admitted after this read. That
    gives the receipt a clean cut without waiting on the lock itself.

    Until its published rows are consumed, :func:`start_turn` refuses what
    ``queued`` names. ``idle=False`` publishes none for a chat nothing owns."""
    cursor.execute("INSERT INTO session_stops (session_id, stop_seq, stopped_at) VALUES (%s, 1, NOW()) "
                   "ON CONFLICT (session_id) DO UPDATE SET stop_seq = session_stops.stop_seq + 1, "
                   "stopped_at = NOW()", (session_id,))
    cursor.execute("SELECT stop_seq FROM session_stops WHERE session_id=%s", (session_id,))
    stop_seq = cursor.fetchone()["stop_seq"]
    cursor.execute("SELECT COALESCE(MAX(insert_order), 0) AS cutoff FROM turns WHERE session_id=%s",
                   (session_id,))
    cutoff = cursor.fetchone()["cutoff"]
    cursor.execute("SELECT id FROM turns WHERE session_id=%s AND state='queued' AND insert_order<=%s "
                   "ORDER BY position ASC, insert_order ASC, created_at ASC, id ASC",
                   (session_id, cutoff))
    queued = [row["id"] for row in cursor.fetchall()]
    cursor.execute("SELECT id, run_id, ended_at FROM turns WHERE session_id=%s AND state='parked' "
                   "AND insert_order<=%s", (session_id, cutoff))
    parks = [_park_identity(row) for row in cursor.fetchall()]
    cursor.execute("SELECT id FROM pending_wakeups WHERE session_id=%s", (session_id,))
    wakes = [row["id"] for row in cursor.fetchall()]
    cursor.execute("SELECT token FROM handoff_wakes WHERE session_id=%s AND finalized=FALSE",
                   (session_id,))
    handoffs = [row["token"] for row in cursor.fetchall()]
    receipt = {"input_cutoff": cutoff, "stop_seq": stop_seq, "queued": queued, "parks": parks,
               "wakes": wakes, "handoffs": handoffs, "cleanup_guard": _stop_owner(cursor, session_id)[0]}
    from app.db import stop_receipts
    receipt["cleanup_receipts"] = stop_receipts.publish(
        cursor, session_id, receipt, idle_owner=settings.effective_instance_id if idle else None)
    return receipt


def read_stop_receipt(session_id: str) -> Dict[str, Any]:
    """Record a Stop with no live turn to record it on, and read its receipt.

    All or nothing, and a failure raises: the Stop did not reach other installs,
    and its caller retries, then reports it (``_UserStop.bind``). A message can
    overtake this read and be named by it; the caller then drops the receipt, so
    an idle chat gets no row that would outlive that.
    """
    with get_db() as conn:
        return _stop_receipt(conn.cursor(), session_id, idle=False)


def person_input_after(session_id: str, input_cutoff: Optional[int]) -> bool:
    """Whether a person has sent anything since the Stop with this cutoff."""
    if input_cutoff is None:
        return False
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT 1 AS newer FROM turns WHERE session_id=%s AND insert_order>%s "
            "AND payload ->> 'person_input' IS NOT NULL LIMIT 1",
            (session_id, input_cutoff),
        )
        return cursor.fetchone() is not None


def person_input_queued(session_id: str) -> bool:
    """A person's message still waiting, for a Stop that never learned its cutoff."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT 1 AS waiting FROM turns WHERE session_id=%s AND state='queued' "
            "AND payload ->> 'person_input' IS NOT NULL LIMIT 1",
            (session_id,),
        )
        return cursor.fetchone() is not None


def sessions_with_person_input_after(cutoffs: Dict[str, int]) -> List[str]:
    """Of these sessions, those where a person has sent anything above the cutoff."""
    if not cutoffs:
        return []
    terms = " OR ".join(["(session_id=%s AND insert_order>%s)"] * len(cutoffs))
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"SELECT DISTINCT session_id FROM turns WHERE ({terms}) "
            "AND payload ->> 'person_input' IS NOT NULL",
            tuple(value for pair in cutoffs.items() for value in pair),
        )
        return [row["session_id"] for row in cursor.fetchall()]


def outlives_stop(turn: Optional[Dict[str, Any]], input_cutoff: Optional[int]) -> bool:
    """Whether ``turn`` is a person's message sent after the Stop with this cutoff."""
    return bool(
        turn and input_cutoff is not None
        and (turn.get("payload") or {}).get(PERSON_INPUT_KEY)
        and int((turn.get("payload") or {}).get("accepted_input_order") or
                turn.get("insert_order") or 0) > input_cutoff
    )


def _initialize_insert_order(cursor: Any, session_id: str) -> None:
    """Assign an all-legacy session lazily; caller holds its admission lock.

    Startup's metadata-only column leaves old rows at zero. Reads order that
    legacy group by timestamp/position/id, below any assigned history. On the
    first write, rank ONLY this session in the same stable order before appending.
    No table-wide DDL lock or correlated history-wide MAX is involved.

    If assigned history already exists, preserve its immutable ordinals. Any
    zero rows imported later from frozen legacy queues remain in the older
    legacy group; renumbering them above assigned history would change its order.
    """
    cursor.execute(
        "SELECT MAX(insert_order) AS maximum FROM turns WHERE session_id=%s", (session_id,),
    )
    row = cursor.fetchone()
    if row is None or row["maximum"] != 0:
        return  # no history, or an already initialized session
    cursor.execute("""
        WITH ranked AS (
            SELECT id, ROW_NUMBER() OVER (ORDER BY created_at, position, id) AS ordinal
            FROM turns WHERE session_id=%s AND insert_order=0
        )
        UPDATE turns SET insert_order=ranked.ordinal
        FROM ranked WHERE turns.id=ranked.id
    """, (session_id,))


def enqueue_turn(
    session_id: str,
    source: str,
    *,
    prompt: Optional[str] = None,
    profile_id: Optional[str] = None,
    project_id: Optional[str] = None,
    worktree_id: Optional[str] = None,
    overrides: Optional[Dict[str, Any]] = None,
    payload: Optional[Dict[str, Any]] = None,
    command_id: Optional[str] = None,
    parent_turn_id: Optional[str] = None,
    instance_id: Optional[str] = None,
    at_front: bool = False,
    explicit_permission: bool = False,
    person_entered: Any = False,
    received_at: Optional[float] = None,
    names_agent: Optional[str] = None,
    _owner_receipt: Optional[Dict[str, Any]] = None,
    _conn: Any = None,
) -> Dict[str, Any]:
    """Append a new ``queued`` turn to a session's queue.

    ``position`` is assigned strictly after every existing turn for the session
    (``MAX(position) + 1``) so a new item always sorts to the back. A crashed
    live turn re-queued by ``requeue_turn`` keeps its original (lower) position
    and therefore jumps ahead of anything queued after it — front-of-queue by
    construction, no position rewrite needed.

    The session-row admission lock serializes inserts, including ad-hoc
    history. ``insert_order`` increases independently of position and never
    changes on requeue/resume. Latest-history reads and equal-position queue
    ties use it instead of timestamps (which can tie) or random UUIDs.

    When ``at_front`` is True the turn is instead placed strictly BEFORE every
    currently-queued row for the session (``MIN(position) - 1`` over the queued
    rows; empty queue → ``0``). This is the failover-retry case: the retry is a
    continuation of the settled turn and must run ahead of anything a user
    queued during the failed turn. ``position`` is ``DOUBLE PRECISION`` (both
    the Postgres schema and the pg_shim SQLite path), so the resulting zero /
    negative values sort correctly.

    Returns the created turn row. Only a producer's explicit_permission choice
    may stamp a grant; copying overrides must never copy that authority. In the
    same way only ``person_entered`` writes :data:`PERSON_ENTERED_KEY` (on an
    owner source); a payload that carries the key loses it.

    ``received_at`` is when this host got the message, in epoch seconds: an
    upload or a wait for this lock must not make it look newer.

    ``names_agent`` is the agent the request itself names, for a worker that has
    none (:func:`api_user_scope.settle_worker_agent`).
    """
    overrides = dict(overrides or {})
    overrides.pop("_permission_explicit", None)
    if explicit_permission and overrides.get("permission_mode"):
        overrides["_permission_explicit"] = True
    turn_id = f"turn-{uuid.uuid4().hex}"
    with (nullcontext(_conn) if _conn is not None else get_db()) as conn:
        cursor = conn.cursor()
        # Serialize admission with the pre-model filesystem breaker. Queued
        # automatic turns remain durable but cannot claim a live slot while held.
        cursor.execute("SELECT id, api_user_id, parent_session_id, is_worker, owner_worker, worker_launch, profile_id, "
                       "worktree_path, worktree_branch FROM sessions WHERE id=%s FOR UPDATE", (session_id,))
        chat = cursor.fetchone()
        if chat and chat["is_worker"]:
            chat = {**chat, "api_user_id": api_user_scope.session_api_user_id(chat, cursor)}
        if chat and chat["api_user_id"]:
            # Every insert, also those that bypass turn_manager: a worker's turns
            # are all its one requester's.
            payload = api_user_scope.worker_payload(chat, source, payload)
            profile_id, overrides = api_user_scope.worker_run(chat, payload or {}, profile_id, overrides)
        _initialize_insert_order(cursor, session_id)
        # Retryable watch/compact/handoff commands are resolved under the
        # session admission lock, before inserting or clearing Stop. A receipt
        # committed before an overlapping watch retry cannot admit two turns.
        if command_id and (
            source == "watch"
            or (payload or {}).get("compact_first")
            or (source == "wakeup" and str(command_id).startswith("prwatch-"))
            or (source == "wakeup" and str(command_id).startswith(("handoff-resume-", "handoff-failed-", GENERATION_WAKE)))
        ):
            existing = get_turn_by_command(session_id, command_id, _conn=conn)
            if existing is not None:
                return existing
        if (_task_stop(cursor, session_id, owner=source in CWD_OWNER_SOURCES)
                or _cwd_blocked(cursor, session_id, owner=source in CWD_OWNER_SOURCES)):
            return {"id": None, "session_id": session_id, "source": source}
        if chat and chat["api_user_id"] and api_user_scope.settle_worker_agent(cursor, chat, names_agent):
            profile_id = names_agent
        # Compact first is one admission: no claimant (or concurrent send) can
        # observe a compact without its follow-up. Both rows survive failure of
        # the compact; ordinary settlement drains the follow-up on any outcome.
        # The automatic pairs (compact-then-continue, usage-reset resume) use
        # the same admission; their follow-up is the app's, not a message the
        # owner typed, so it is never written as one.
        payload = entry_payload(payload, person_entered if source in ENTRY_STATING_SOURCES else False)
        # Never trust client/payload timestamps. Only a host requeue may carry
        # the original receipt; normal recovery keeps the same durable row.
        payload.pop("owner_message_at", None)
        payload.pop("owner_input_id", None)
        if _is_human_input(source, payload):
            now = time.time()
            payload.update(_owner_receipt or {
                "owner_message_at": min(received_at or now, now), "owner_input_id": turn_id})
        # A copied retry payload is a new admission, not recovery of the old
        # logical row. Only start/reap of that SAME row retain this identity.
        payload.pop("accepted_input_order", None)
        if payload.pop("compact_first", False):
            compact = enqueue_turn(
                session_id, source, prompt="/compact", profile_id=profile_id,
                project_id=project_id, worktree_id=worktree_id, overrides=overrides,
                explicit_permission=explicit_permission,
                payload={k: v for k, v in payload.items()
                         if k in ("api_user_id", "user_id", api_user_scope.OWNER_ASKED_KEY,
                                  api_user_scope.OWNER_SENT_KEY, "forwarded_by_device", PERSON_INPUT_KEY,
                                  COMPACTION_CONTINUATION_KEY, LIMIT_RESUME_KEY, WAKE_STOP_SEQ_KEY,
                                  UNSTATED_ENTRY_KEY, "question_answer_human_input")},
                # Who entered it travels with its source, never more.
                person_entered=_carried_entry(payload),
                instance_id=instance_id, _conn=conn,
            )
            payload["compact_before_turn_id"] = compact["id"]
            if source not in AUTOMATIC_PAIR_SOURCES:
                payload["deferred_user_record"] = True
        # All producers reach this boundary, including scheduler retries/unpark
        # and atomic AskUser answers that bypass turn_manager. Snapshot the
        # acknowledged pin and the stored folders, not an older turn's copy.
        # Human sends persist explicit choices before enqueueing, so their new
        # binding still wins.
        cursor.execute(
            f"SELECT {_BOUND_COLUMNS} FROM sessions WHERE id = %s",
            (session_id,),
        )
        overrides = _session_bound_overrides(overrides, source, cursor.fetchone(), payload)
        if at_front:
            cursor.execute(
                "SELECT COALESCE(MIN(CASE WHEN state='queued' THEN position END), 1) - 1 AS pos, "
                "COALESCE(MAX(insert_order), 0) + 1 AS insert_order FROM turns "
                "WHERE session_id = %s",
                (session_id,),
            )
        else:
            cursor.execute(
                "SELECT COALESCE(MAX(position), 0) + 1 AS pos, "
                "COALESCE(MAX(insert_order), 0) + 1 AS insert_order FROM turns "
                "WHERE session_id = %s",
                (session_id,),
            )
        pos_row = cursor.fetchone()
        position = pos_row["pos"] if pos_row and pos_row.get("pos") is not None else (0 if at_front else 1)
        cursor.execute(
            "INSERT INTO turns "
            "(id, session_id, state, source, prompt, profile_id, project_id, "
            "worktree_id, overrides, payload, command_id, parent_turn_id, "
            "instance_id, position, insert_order) "
            "VALUES (%s, %s, 'queued', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "RETURNING *",
            (
                turn_id,
                session_id,
                source,
                prompt,
                profile_id,
                project_id,
                worktree_id,
                json.dumps(overrides or {}),
                json.dumps(payload or {}),
                command_id,
                parent_turn_id,
                instance_id,
                position,
                pos_row["insert_order"],
            ),
        )
        row = _row(cursor.fetchone())
        if row is None:  # INSERT ... RETURNING always yields the new row
            raise RuntimeError(f"enqueue_turn: INSERT returned no row for {turn_id}")
        if _wake_cancelled_by_stop(cursor, row):
            return _abort_cancelled_wake(conn, row)
        return row


def update_queued_turn_prompt(
    turn_id: str, prompt: str, payload: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """Rewrite a still-``queued`` turn's ``prompt`` + ``payload`` in place.

    Guarded (``WHERE id=%s AND state='queued'``) so a merge into an unpark wake
    that has since started (or otherwise left the queue) loses cleanly: the
    UPDATE matches no row and ``None`` is returned, and the caller falls back to
    enqueueing a fresh turn. Returns the updated turn row on success.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE turns SET prompt=%s, payload=%s "
            "WHERE id=%s AND state='queued' "
            "RETURNING *",
            (prompt, json.dumps(payload or {}), turn_id),
        )
        row = cursor.fetchone()
    return _row(row)


def set_live_turn_overrides(turn_id: str, overrides: Dict[str, Any]) -> bool:
    """Store the run binding a LIVE turn switched to mid-turn (effort, Fast
    mode, permission mode changed while it runs).

    The runtime already runs under the new values; without this the row keeps
    the ones it was claimed with. Work that inherits this turn's context (an
    answer to its question, a peer message, a wake) copies the row's binding,
    so it would differ from the live turn and never be steered into it.
    Guarded to live states so a settled turn's history is never rewritten.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE turns SET overrides=%s "
            "WHERE id=%s AND state IN ('running','draining','interrupting')",
            (json.dumps(overrides or {}), turn_id),
        )
        return cursor.rowcount > 0


def record_adhoc_turn(
    session_id: str,
    source: str,
    *,
    outcome: str = "completed",
    prompt: Optional[str] = None,
    profile_id: Optional[str] = None,
    project_id: Optional[str] = None,
    stop_reason: Optional[str] = None,
    error: Optional[str] = None,
    started_at=None,
    payload: Optional[Dict[str, Any]] = None,
    overrides: Optional[Dict[str, Any]] = None,
    turn_id: Optional[str] = None,
    recovered: bool = False,
) -> Dict[str, Any]:
    """Write a TERMINAL history row for a turn that already ran outside the
    scheduler (ad-hoc REST calls, automation steps, headless background runs).

    These paths spend provider tokens but never take a run lease, so they must
    NOT be represented by a live or queued row. A ``running`` row with no lease
    is aborted mid-flight by the 15s reap sweep
    (``streaming_status._reap_and_kick_turns`` -> ``reap_expired``), and a
    ``queued`` row can be picked up and executed a second time by the
    cross-runner claim loop. Writing the row already terminal — after the turn
    actually ran — makes it inert to both: the scheduler reads only ``queued``,
    the reaper touches only live states, the partial unique index
    ``idx_turns_one_live_per_session`` covers only live states (so this insert
    succeeds even while a real turn is live for the same session), and
    lifecycle computation ignores it. ``run_id``/``instance_id`` stay NULL
    because there was never a lease to point at.

    ``started_at`` is the caller's recorded turn start (defaults to now).
    Normal completion stamps ``ended_at`` at insert. Recovery knows no end:
    it keeps that NULL (zero banked work), dates creation at the original start,
    and inserts below later history without renumbering existing ordinals.
    Returns the created turn row.
    """
    if outcome not in ("completed", "aborted"):
        raise ValueError(
            f"record_adhoc_turn outcome must be completed|aborted, got {outcome!r}"
        )
    recovering = turn_id is not None
    turn_id = turn_id or f"turn-{uuid.uuid4().hex}"
    with get_db() as conn:
        cursor = conn.cursor()
        # Share enqueue's lock: ad-hoc records participate in the same history
        # even though they never claim a live slot or a run lease.
        cursor.execute("SELECT id FROM sessions WHERE id=%s FOR UPDATE", (session_id,))
        if recovering:
            cursor.execute("SELECT * FROM turns WHERE id=%s", (turn_id,))
            existing = _row(cursor.fetchone())
            if existing is not None:
                if existing["session_id"] != session_id:
                    raise ValueError("Query terminal identity belongs to another session")
                cursor.execute("DELETE FROM query_recovery WHERE id=%s", (turn_id,))
                return existing
        _initialize_insert_order(cursor, session_id)
        history_filter = _NON_RECOVERED_HISTORY if recovered else ""
        history_params = (session_id, RECOVERY_ERROR) if recovered else (session_id,)
        cursor.execute(
            "SELECT COALESCE(MAX(position), 0) + 1 AS pos, "
            "COALESCE(MAX(insert_order), 0) + 1 AS insert_order FROM turns WHERE session_id = %s "
            + history_filter, history_params,
        )
        pos_row = cursor.fetchone()
        position = pos_row["pos"] if pos_row and pos_row.get("pos") is not None else 1
        insert_order = pos_row["insert_order"]
        if recovered:
            # Receipt creation preceded execution, not this replay. Preserve
            # later permission/caller history as well as execution context.
            # Missing legacy timing stays behind every known history row.
            if (started_at := _to_utc(started_at)) is None:
                cursor.execute("SELECT created_at FROM sessions WHERE id=%s", (session_id,))
                session_created = _to_utc(cursor.fetchone()["created_at"])
                cursor.execute("SELECT MIN(COALESCE(started_at, created_at)) AS first_at "
                               "FROM turns WHERE session_id=%s " + history_filter, history_params)
                first = _to_utc(cursor.fetchone()["first_at"])
                started_at = min(stamp for stamp in (session_created, first) if stamp is not None)
            # All receipts in a gap share a slot against immutable history;
            # created_at orders them without feeding earlier replays back into
            # this calculation. The tail/empty fallback and legacy start anchor
            # above must exclude replays too. Existing ordinals never change.
            cursor.execute(
                "SELECT insert_order, position FROM turns WHERE session_id=%s "
                "AND created_at >= %s " + history_filter
                + "ORDER BY insert_order ASC, created_at ASC, position ASC, id ASC LIMIT 1",
                (session_id, started_at, RECOVERY_ERROR),
            )
            later = cursor.fetchone()
            if later:
                # History ordinals need not be unique. Share the preceding
                # bucket; original created_at orders it after that older row.
                # This inert row grants no new admission/Stop cutoff.
                insert_order = max(0, later["insert_order"] - 1)
                position = later["position"]
        cursor.execute(
            "INSERT INTO turns "
            "(id, session_id, state, source, prompt, profile_id, project_id, "
            "overrides, payload, position, insert_order, stop_reason, error, "
            "started_at, ended_at, created_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
            "COALESCE(%s, NOW()), CASE WHEN %s THEN NULL ELSE NOW() END, COALESCE(%s, NOW())) "
            "RETURNING *",
            (
                turn_id,
                session_id,
                outcome,
                source,
                prompt,
                profile_id,
                project_id,
                json.dumps(overrides or {}),
                json.dumps(entry_payload(payload, False)),  # never person-entered
                position,
                insert_order,
                stop_reason,
                error,
                started_at,
                recovered,
                started_at if recovered else None,
            ),
        )
        row = _row(cursor.fetchone())
        if row is None:  # INSERT ... RETURNING always yields the new row
            raise RuntimeError(f"record_adhoc_turn: INSERT returned no row for {turn_id}")
        if recovering:
            # Same transaction as the terminal: a kill cannot erase both copies.
            cursor.execute("DELETE FROM query_recovery WHERE id=%s", (turn_id,))
    # The ad-hoc paths refuse to run while a turn is live (busy-write guard),
    # so their interval never overlaps one the scheduler already banked. One
    # recorded while the session is parked leaves the park's open segment be.
    if not recovered:
        _record_session_work(
            row.get("session_id"), interval_ms(row.get("started_at"), row.get("ended_at")),
            keep_park=True,
        )
    return row


# ---------------------------------------------------------------------------
# Live-state transitions (all DB-raced via the partial unique index)
# ---------------------------------------------------------------------------

def _execution_defaults(cursor: Any, turn: Dict[str, Any]) -> Dict[str, Any]:
    """Snapshot non-secret mutable binding defaults at claim, under its lock.

    Compare defaults conservatively even if an override masks one: a changed
    default may create a separate turn, but must never silently change a park's
    execution identity. Do not snapshot credentials or arbitrary profile data.
    """
    cursor.execute("SELECT * FROM sessions WHERE id=%s", (turn["session_id"],))
    session = cursor.fetchone()
    cursor.execute("SELECT config FROM agents WHERE id=%s", (
        turn.get("profile_id") or (session or {}).get("profile_id"),
    ))
    profile = cursor.fetchone()
    config = _parse_json((profile or {}).get("config")) or {}
    # The mode of whoever asked, so that a change of the other's splits no work.
    row = settings_for(session, owner=api_user_scope.owner_asked(turn["payload"], turn["source"])) or {}
    return {
        "provider": row.get("provider_id") if session is not None else config.get("provider"),
        "model": row.get("model") or row.get("launched_model") or config.get("model"),
        "effort": row.get("effort") or config.get("effort"),
        "permission_mode": row.get("permission_mode") or config.get("permission_mode") or "default",
        "workspace_project_ids": row.get("workspace_project_ids"),
        "session_mode": row.get("session_mode"),
    }


def _message_opens_work(cursor: Any, turn: Dict[str, Any]) -> bool:
    """Whether starting this queued row starts work on a new owner message.

    Read before the claim stamps ``accepted_input_order``: a row that already
    carries it ran before and is being retried after a crash, not sent again.
    A compact-and-send message was already opened by its own compaction.
    """
    payload = turn["payload"]
    if not (_is_human_input(turn["source"], payload) or turn["source"] in ("worktree", "connector")):
        return False
    if "accepted_input_order" in payload:
        return False
    if payload.get("compact_before_turn_id"):
        cursor.execute("SELECT started_at FROM turns WHERE id=%s", (payload["compact_before_turn_id"],))
        compact = cursor.fetchone()
        return compact is None or compact["started_at"] is None
    return True


def _record_attempt(cursor: Any, turn_id: str, session_id: str, run_id: str | None, source: Any,
                    origin: dict[str, Any] | None) -> None:
    """Record who started attempt ``run_id`` of ``turn_id``, once, in the
    claim's own transaction (``turn_attempt_sources``, one row per attempt).

    Written when the attempt starts, so it outlives every later loss of the
    binding: a restart clearing the row's run, any number of retries, or an
    owner message resuming the parked row in place with its own source and
    payload. The owner's spending limits read it to count each attempt's
    spend as background work or not (``spending_limits._attempt_person``).
    The first record of an attempt stands."""
    if not run_id:
        return
    cursor.execute(
        "INSERT INTO turn_attempt_sources (turn_id, run_id, session_id, source, human_input)"
        " VALUES (%s,%s,%s,%s,%s) ON CONFLICT (turn_id, run_id) DO NOTHING",
        (turn_id, run_id, session_id, source, (origin or {}).get("question_answer_human_input")),
    )


def start_turn(
    turn_id: str,
    run_id: Optional[str] = None,
    instance_id: Optional[str] = None,
    *,
    can_resume: Optional[Callable[[Dict[str, Any], Dict[str, Any]], bool]] = None,
) -> Optional[Dict[str, Any]]:
    """Transition a ``queued`` turn to ``running`` (claim the session's live
    slot).

    Returns the now-running turn row, or ``None`` if the caller lost the race:
    either another racer already took this turn out of ``queued`` (rowcount 0),
    or another turn is already live for the session (partial-unique-index
    conflict). Both losers return ``None`` without raising — the caller retries
    or aborts.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT session_id, source FROM turns WHERE id=%s", (turn_id,))
            candidate = cursor.fetchone()
            if candidate is None:
                return None
            cursor.execute("SELECT id FROM sessions WHERE id=%s FOR UPDATE", (candidate["session_id"],))
            # An old queued owner row is not a NEW explicit resume. Only enqueue
            # can lift the breaker on the owner's authority.
            if (_task_stop(cursor, candidate["session_id"])
                    or _cwd_blocked(cursor, candidate["session_id"])):
                return None
            resumed = None
            cursor.execute("SELECT * FROM turns WHERE id=%s AND state='queued' FOR UPDATE", (turn_id,))
            queued = _row(cursor.fetchone())
            if queued is None:
                return None
            if _wake_cancelled_by_stop(cursor, queued):
                _abort_cancelled_wake(conn, queued)
                after_commit(conn, lambda: _wake_poster(queued["session_id"]))
                return None
            if turn_id in stopped_turns(cursor, candidate["session_id"]):
                return None  # its Stop is still settling it, and takes it off the queue
            opens_work = _message_opens_work(cursor, queued)
            # A reaped logical turn can already contain a later absorbed input.
            # Its immutable row order is NOT that input's Stop boundary.
            queued["payload"].setdefault("accepted_input_order", queued["insert_order"])
            queued["payload"]["execution_defaults"] = _execution_defaults(cursor, queued)
            if can_resume is not None:
                never_ran = _withdrawn_unstarted(cursor, candidate["session_id"])
                cursor.execute(
                    "SELECT * FROM turns WHERE session_id=%s AND state <> 'queued' "
                    "AND COALESCE(stop_reason, '') <> 'steered' "
                    # A progress note moved to the held store (#960) never ran;
                    # it must not stand between a parked turn and its wake.
                    "AND NOT (state='aborted' AND COALESCE(stop_reason, '')='held_progress') "
                    + (f"AND id NOT IN ({', '.join(['%s'] * len(never_ran))}) " if never_ran else "")
                    + "ORDER BY position DESC, insert_order DESC, created_at DESC, id DESC "
                    "LIMIT 1 FOR UPDATE",
                    (candidate["session_id"], *never_ran),
                )
                previous = _row(cursor.fetchone())
                if (queued and previous and previous["state"] == "parked"
                        and can_resume(previous, queued)):
                    # Keep the original command identity for idempotent intake;
                    # the continuation's command is retained in its queue row.
                    # Persist the new prompt before retiring that row so a crash
                    # can requeue the SAME turn without losing the user's send.
                    payload = dict(queued.get("payload") or {})
                    original_payload = previous.get("payload") or {}
                    for key in _PARKED_IDENTITY_PAYLOAD_KEYS:
                        if key in original_payload:
                            payload[key] = original_payload[key]
                    # Credit accounting belongs to the original delivery, not
                    # the wake. Keep its spent receipt even when reply text is
                    # dropped. Legacy continuations with erased reply ancestry
                    # cannot prove eligibility and therefore earn no new credit.
                    payload["orchestration_reply_eligible"] = original_payload.get(
                        "orchestration_reply_eligible",
                        not original_payload.get("continued_turn") and not original_payload.get("orchestration_reply_to"),
                    )
                    # Bind eligibility to this actual delivery. Copies into a
                    # new question/retry row must keep the old id, not rebind.
                    payload["orchestration_reply_credit"] = original_payload.get(
                        "orchestration_reply_credit",
                        previous["id"] if previous["source"] == "agent_message"
                        and not original_payload.get("continued_turn") else None,
                    )
                    credit_receipt = (original_payload.get("orchestration_reply_receipt")
                                      or original_payload.get("orchestration_reply_to"))
                    if credit_receipt:
                        payload["orchestration_reply_receipt"] = credit_receipt
                    else:
                        payload.pop("orchestration_reply_receipt", None)
                    if _is_human_input(queued["source"], payload):
                        payload["orchestration_root"] = queued["id"]
                        payload.pop("orchestration_depth", None)
                        payload.pop("orchestration_remote_origin", None)
                        payload["birth_source"] = queued["source"]
                    else:
                        for key in _PARKED_CHAIN_PAYLOAD_KEYS:
                            if key in original_payload:
                                payload[key] = original_payload[key]
                        payload["birth_source"] = logical_source(previous)
                    # These describe the old delivery, not this wake's prompt.
                    for key in ("peer_message_content", "peer_sender_label",
                                "forwarded_by_device", "orchestration_reply_to"):
                        payload.pop(key, None)
                    reply_to = original_payload.get("agent_message_reply_to")
                    if reply_to:
                        payload.setdefault("agent_message_reply_to", reply_to)
                    payload["continued_turn"] = True
                    payload["continuation_command_id"] = queued.get("command_id")
                    # The row's source and payload become this attempt's: the
                    # parked attempt keeps its own (``_record_attempt``; a no-op
                    # when it recorded itself as it started).
                    _record_attempt(cursor, previous["id"], previous["session_id"],
                                    previous.get("run_id"), previous["source"], original_payload)
                    # This id is shared with the parked prompt, so an event under
                    # it does not prove this input was recorded. The recording
                    # carries this receipt (see _already_in_transcript).
                    payload["accepted_input_id"] = payload.get("accepted_input_id", queued["id"])
                    payload["accepted_input_order"] = queued["payload"]["accepted_input_order"]
                    payload["parked_usage"] = (previous.get("payload") or {}).get("parked_usage", {})
                    cursor.execute(
                        "UPDATE turns SET state='running', run_id=%s, instance_id=%s, "
                        "started_at=NOW(), ended_at=NULL, source=%s, prompt=%s, "
                        "payload=%s, overrides=%s, stop_reason=NULL, error=NULL, "
                        "interrupt_mode=NULL, stop_background=FALSE WHERE id=%s AND state='parked' "
                        "RETURNING *",
                        (run_id, instance_id, queued["source"], queued.get("prompt"),
                         json.dumps(payload), json.dumps(queued.get("overrides") or {}), previous["id"]),
                    )
                    resumed = _row(cursor.fetchone())
                    if resumed is not None:
                        _record_attempt(cursor, previous["id"], previous["session_id"], run_id,
                                        queued["source"], queued.get("payload"))
                        cursor.execute(
                            "UPDATE turns SET state='completed', stop_reason='steered', "
                            "parent_turn_id=%s, ended_at=NOW() WHERE id=%s AND state='queued'",
                            (previous["id"], turn_id),
                        )
                        # started_at is the current active interval, not the
                        # logical turn's start (which stays in session_events).
                        turn_id = previous["id"]
            cursor.execute(
                "UPDATE turns SET state='running', run_id=%s, instance_id=%s, "
                "started_at=NOW(), payload=%s "
                "WHERE id=%s AND state='queued' "
                "RETURNING *",
                (run_id, instance_id, json.dumps(queued["payload"]), turn_id),
            )
            row = _row(cursor.fetchone())
            if row is not None:
                _record_attempt(cursor, row["id"], row["session_id"], run_id, row["source"], row["payload"])
            row = row or resumed
            if row is not None:
                # A pick may be acknowledged, or a folder removed, after this
                # turn was queued (or before a crash recovery retries it).
                # Refresh at the claim, in the same transaction, so the turn
                # and its children run with what the session row holds now.
                cursor.execute(
                    f"SELECT {_BOUND_COLUMNS} FROM sessions WHERE id=%s",
                    (row["session_id"],),
                )
                refreshed = _session_bound_overrides(
                    row["overrides"], row.get("source"), cursor.fetchone(), row.get("payload"))
                if refreshed != row["overrides"]:
                    row["overrides"] = refreshed
                    cursor.execute("UPDATE turns SET overrides=%s WHERE id=%s",
                                   (json.dumps(row["overrides"]), turn_id))
        except _INTEGRITY_ERRORS:
            conn.rollback()
            return None
    result = _row(row)
    if result is not None:
        _record_session_work(
            result.get("session_id"), set_baseline=opens_work, resumed_park=resumed is not None)
    return result


def stop_orphaned_turns(
    session_id: str, turn_id: Optional[str] = None, *, _conn: Any = None,
    stop_background: bool = True, capture_input: bool = False,
) -> List[Dict[str, Any]]:
    """Stop stranded live turns, never a session with a valid execution lease.

    The lease guard is part of the UPDATE, not an earlier read. A late Stop
    remains bound to its original turn and cannot stop a successor. A durable
    recording-failure intent already owns its close: leave its marker intact.
    """
    with (nullcontext(_conn) if _conn is not None else get_db()) as conn:
        cursor = conn.cursor()
        # Fence before aborting, in this transaction. Serialize with renewal:
        # if it wins, the live-lease guard below leaves the turn alone; if Stop
        # wins, that owner can never revive after the UI reports it stopped.
        fence_sql = (
            "UPDATE runs SET state='expired', updated_at=NOW() "
            "WHERE session_id=%s AND state='active' AND lease_expires_at < NOW()"
        )
        fence_params = [session_id]
        if turn_id is not None:
            fence_sql += (
                " AND EXISTS (SELECT 1 FROM turns t WHERE t.id=%s "
                "AND t.run_id=runs.id AND t.state IN ('running','interrupting','draining'))"
            )
            fence_params.append(turn_id)
        cursor.execute(fence_sql, tuple(fence_params))
        if capture_input:
            # Capture the orphan flip's boundary before releasing its slot,
            # not after the standalone closing append's potentially long wait.
            cursor.execute("SELECT id FROM sessions WHERE id=%s FOR UPDATE", (session_id,))
            cursor.fetchone()
        sql = (
            "UPDATE turns SET state='aborted', stop_reason='interrupted', "
            "interrupt_mode='stop', stop_background=%s, ended_at=NOW() "
            "WHERE session_id=%s AND state IN ('running','interrupting','draining') "
            "AND (stop_reason IS NULL OR stop_reason <> 'recording_failed') "
            "AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.session_id=turns.session_id "
            "AND r.state='active' AND r.lease_expires_at >= NOW())"
        )
        params = [bool(stop_background), session_id]
        if turn_id is not None:
            sql += " AND id=%s"
            params.append(turn_id)
        cursor.execute(sql + " RETURNING *", tuple(params))
        stopped = _rows(cursor.fetchall())
        if stopped and capture_input:
            receipt = _stop_receipt(cursor, session_id)
            for row in stopped:
                row["payload"][STOP_RECEIPT_KEY] = receipt
                cursor.execute("UPDATE turns SET payload=%s WHERE id=%s",
                               (json.dumps(row["payload"]), row["id"]))
        for row in stopped:
            _generation_wake_ended(conn, row)
    def bank():
        for row in stopped:
            _wake_poster(session_id)
            _bank_live_segment(row.get("session_id"), row.get("started_at"), _dead_runner_end(row))
    if _conn is not None:
        after_commit(_conn, bank)
    else:
        bank()
    return stopped


def interrupt_turn(
    session_id: str,
    mode: str,
    stop_background: bool = False,
    turn_id: Optional[str] = None,
    *, source: Optional[str] = None, _conn: Any = None, stop_receipt: Optional[dict] = None,
) -> Optional[Dict[str, Any]]:
    """Transition a session's ``running`` turn to ``interrupting``.

    ``mode`` is ``'stop'`` or ``'send_now'``; ``stop_background`` records
    whether background children should be torn down. Returns the interrupting
    turn row, or ``None`` if there is no running turn to interrupt.

    When ``turn_id`` is provided the UPDATE also requires ``id=turn_id`` so a
    stop whose target turn is no longer the running one (it settled and a
    successor took the live slot) matches zero rows and returns ``None`` — a
    no-op, never touching the successor. When ``turn_id`` is absent this is
    the legacy session-scoped stop.
    """
    with (nullcontext(_conn) if _conn is not None else get_db()) as conn:
        cursor = conn.cursor()
        if stop_receipt is not None:
            cursor.execute(
                "UPDATE turns SET state='interrupting', interrupt_mode=%s, stop_background=%s "
                "WHERE session_id=%s AND state='running' AND id=%s "
                "AND COALESCE(CAST(payload ->> 'accepted_input_order' AS BIGINT),insert_order)<=%s RETURNING *",
                (mode, bool(stop_background), session_id, turn_id, stop_receipt["input_cutoff"]))
        elif turn_id is not None:
            cursor.execute(
                "UPDATE turns SET state='interrupting', interrupt_mode=%s, "
                "stop_background=%s "
                "WHERE session_id=%s AND state='running' AND id=%s "
                "RETURNING *",
                (mode, bool(stop_background), session_id, turn_id),
            )
        else:
            cursor.execute(
                "UPDATE turns SET state='interrupting', interrupt_mode=%s, "
                "stop_background=%s "
                "WHERE session_id=%s AND state='running' "
                "RETURNING *",
                (mode, bool(stop_background), session_id),
            )
        row = cursor.fetchone()
        # Only a person's Stop reads it: other sources end work, not input.
        receipt = mode == "stop" and stop_background and source in (None, *USER_STOP_SOURCES)
        if row is not None and (source or receipt):
            # The UPDATE above owns the row lock. Publish provenance and what a
            # Stop applies to in this same transaction, before another runner
            # can observe the interrupt.
            result = _row(row)
            if source:
                result["payload"]["interrupt_source"] = source
            if receipt:
                result["payload"][STOP_RECEIPT_KEY] = (stop_receipt if stop_receipt is not None
                                                       else _stop_receipt(cursor, session_id))
            cursor.execute("UPDATE turns SET payload=%s WHERE id=%s",
                           (json.dumps(result["payload"]), result["id"]))
            return result
    return _row(row)


def escalate_to_draining(turn_id: str) -> Optional[Dict[str, Any]]:
    """Transition an ``interrupting`` turn to ``draining`` (a wedged runner that
    did not settle promptly keeps the session busy while its reader drains).

    Returns the draining turn row, or ``None`` if the turn was not
    interrupting.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE turns SET state='draining' "
            "WHERE id=%s AND state='interrupting' "
            "RETURNING *",
            (turn_id,),
        )
        row = cursor.fetchone()
    return _row(row)


# Rows that closed without ever answering anything: a message withdrawn from the
# queue, retired into a live turn, or moved aside. They say nothing about how the
# chat's work went, so the turn before them still speaks for it.
_NEVER_ANSWERED_STOP_REASONS = (
    "removed_from_queue", "stopped", "archived", "profile_removed",
    "steered", "held_progress", "drain_stale_result",
)


_FAILED_READ_CHUNK = 500


def abort_was_failure(stop_reason: Optional[str]) -> bool:
    """Whether an aborted turn went wrong, as opposed to the user ending it."""
    reason = stop_reason or ""
    return not (reason.startswith("interrupt")
                or reason == "user_stopped"
                or reason in _NEVER_ANSWERED_STOP_REASONS)


def provider_result_error(result: Optional[Dict[str, Any]]) -> Optional[str]:
    """What went wrong, when a turn's final provider result reports a failure.

    A delegated CLI ends such a turn normally: a result frame with ``is_error``,
    not an error frame. The details stay out of this text on purpose, because it
    reaches webhooks.
    """
    result = result or {}
    if result.get("api_error_status"):
        return f"Provider returned status {result['api_error_status']}"
    if result.get("is_error") or result.get("errors"):
        return "Provider execution failed"
    return None


def turn_failed(turn: Optional[Dict[str, Any]]) -> bool:
    """Whether this turn ended in a failure the user has to know about.

    A completed or parked row carries ``error`` only for a failure: see
    :func:`provider_result_error` and the runtime's parked arm.
    """
    state = (turn or {}).get("state")
    if state == "aborted":
        return abort_was_failure(turn.get("stop_reason"))
    return state in ("completed", "parked") and bool(turn.get("error"))


def turn_stopped(turn: Optional[Dict[str, Any]]) -> bool:
    """Whether a person's Stop ended this turn, not a failure or a finish (#1340).

    A turn parked on background work that Stop settles completes (its reply
    stands) with ``interrupt_mode='stop'``: see :func:`settle_parked_turns`.
    """
    turn = turn or {}
    if turn.get("state") == "completed":
        return turn.get("stop_reason") == "parked_settled" and turn.get("interrupt_mode") == "stop"
    return turn.get("state") == "aborted" and not abort_was_failure(turn.get("stop_reason"))


def sessions_with_failed_latest_turn(session_ids: List[str]) -> set:
    """Of ``session_ids``, those whose latest turn that ran ended in a failure."""
    if len(session_ids) > _FAILED_READ_CHUNK:
        # A whole-catalog read (the runtime summary scan) asks for every idle
        # chat. Rank only the turns of the few that can say "failed": an aborted
        # turn, one with an error, or a failed baseline (see ``turn_failed``).
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT session_id FROM turns WHERE state = 'aborted' OR error IS NOT NULL "
                           "UNION SELECT id FROM sessions WHERE outcome_baseline_failed = TRUE")
            candidates = {row["session_id"] for row in cursor.fetchall()}
        session_ids = [sid for sid in session_ids if sid in candidates]
    return {sid for sid, outcome in latest_turn_outcomes(session_ids).items() if outcome == "failed"}


def latest_turn_outcomes(session_ids: List[str]) -> Dict[str, str]:
    """Of ``session_ids``, those whose latest turn that ran ended in a failure
    (``"failed"``) or was stopped (``"stopped"``). A finish leaves the session out.

    Read from ``turns`` because every way a turn ends writes there, including the
    ones no client watches: the reap sweep, a dead worker, a chat nobody has open.
    Ordered like :func:`get_latest_run_turn`. Only turns past the session's outcome
    baseline speak; with none, the baseline's own outcome stands. See
    :func:`set_outcome_baseline`.
    """
    outcomes: Dict[str, str] = {}
    skip = ", ".join(["%s"] * len(_NEVER_ANSWERED_STOP_REASONS))
    with get_db() as conn:
        cursor = conn.cursor()
        for start in range(0, len(session_ids), _FAILED_READ_CHUNK):
            chunk = list(session_ids[start:start + _FAILED_READ_CHUNK])
            ids = ", ".join(["%s"] * len(chunk))
            cursor.execute(
                "SELECT s.id AS session_id, s.outcome_baseline_failed, "
                "ranked.state, ranked.stop_reason, ranked.error, ranked.interrupt_mode "
                "FROM sessions s LEFT JOIN ("
                "  SELECT t.session_id, t.state, t.stop_reason, t.error, t.interrupt_mode, "
                "  ROW_NUMBER() OVER ("
                "    PARTITION BY t.session_id "
                "    ORDER BY t.insert_order DESC, t.created_at DESC, t.position DESC, t.id DESC"
                "  ) AS newest FROM turns t JOIN sessions b ON b.id = t.session_id "
                f"  WHERE t.session_id IN ({ids}) "
                "  AND t.insert_order > COALESCE(b.outcome_baseline_order, -1) "
                f"  AND NOT (t.state IN ('aborted', 'completed') AND COALESCE(t.stop_reason, '') IN ({skip}))"
                ") ranked ON ranked.session_id = s.id AND ranked.newest = 1 "
                f"WHERE s.id IN ({ids})",
                (*chunk, *_NEVER_ANSWERED_STOP_REASONS, *chunk),
            )
            for row in cursor.fetchall():
                # With no turn past the baseline, the baseline's outcome stands;
                # it records failures only, so it never reads as stopped.
                if row["state"] is None:
                    if row["outcome_baseline_failed"]:
                        outcomes[row["session_id"]] = "failed"
                elif turn_failed(row):
                    outcomes[row["session_id"]] = "failed"
                elif turn_stopped(row):
                    outcomes[row["session_id"]] = "stopped"
    return outcomes


def set_outcome_baseline(cursor: Any, session_id: str, failed: bool) -> None:
    """From here on, the turns that have closed no longer speak for this chat.

    ``failed`` is what the chat's outcome reads as until a newer turn ends. The turn
    rows keep what really happened: they are history, and a connector delivery still
    queued reads them. Local to this database, as turn order is, so it never replicates.

    A live or queued row stays above the baseline, because it has yet to end.
    A baseline never moves back.
    """
    cursor.execute("SELECT id FROM sessions WHERE id=%s FOR UPDATE", (session_id,))
    # Numbering the legacy group later would lift its rows back over the baseline.
    _initialize_insert_order(cursor, session_id)
    cursor.execute(
        "UPDATE sessions SET outcome_baseline_failed=%s, outcome_baseline_order=GREATEST("
        "  COALESCE(outcome_baseline_order, -1), COALESCE(("
        "    SELECT MAX(insert_order) FROM turns WHERE session_id=%s "
        "    AND state IN ('completed', 'aborted', 'parked')"
        "  ), -1)"
        ") WHERE id=%s",
        (failed, session_id, session_id),
    )


def mark_conversation_reset(session_id: str, *, cursor: Any = None) -> None:
    """The transcript that showed a failure is gone (cleared, rewound): stop saying so."""
    if cursor is not None:
        set_outcome_baseline(cursor, session_id, False)
        return
    with get_db() as conn:
        set_outcome_baseline(conn.cursor(), session_id, False)


def settle_turn(
    turn_id: str,
    outcome: str,
    stop_reason: Optional[str] = None,
    error: Optional[str] = None,
    run_id: Optional[str] = None,
    *,
    keep_unsent_words: bool = False,
) -> Optional[Dict[str, Any]]:
    """Settle a turn to a terminal ``outcome`` (``'completed'`` or
    ``'aborted'``). Idempotent: a turn already in a terminal state
    (completed/aborted/parked) is left untouched and ``None`` is returned.

    ``run_id`` narrows the settle to a turn still bound to that run: a runner
    that lost its lease must not settle a row the reap sweep requeued or a new
    owner started.

    ``keep_unsent_words`` is for Stop catching a turn that has started but not
    recorded its message: the queue sweep can no longer see it, so its words
    become a "Not sent" row here, as in ``remove_queued_turn``.

    A ``recording_failed`` abort first commits the guarded row-only transition
    to ``draining`` and a stable terminal intent in the existing notice outbox.
    The live slot stays occupied until the close commits, so a late terminal
    cannot close a successor's stream. This needs no transcript counter, so
    even exhausted receipt retries cannot requeue work already performed.
    The notice observer finishes
    the terminal after contention clears, including across process restarts.

    Returns the settled turn row on the transition that actually settles it.
    """
    from app.db.session_events import LOCK_RETRY_DELAYS_SECONDS

    # Persist non-replayable intent BEFORE any wait on the transcript counter.
    # An uncertain intent commit is not replayed; its committed outbox, if any,
    # is sufficient for the observer to recover it without re-executing work.
    result = _settle_turn_once(turn_id, outcome, stop_reason, error, run_id,
                               keep_unsent_words=keep_unsent_words)
    if result and outcome == "aborted" and stop_reason == "recording_failed":
        from app.db import stop_notices
        for delay in (*LOCK_RETRY_DELAYS_SECONDS, None):
            try:
                # Each owned delivery atomically closes the saved intent,
                # appends + acknowledges; it never replays the recorder.
                stop_notices.deliver("recording-failed:" + turn_id)
                result["state"] = "aborted"
                break
            except psycopg2.errors.LockNotAvailable:
                if delay is None:
                    logger.warning("recording-failure receipt deferred for %s; durable intent retained", turn_id)
                    break
                time.sleep(delay)
    return result


def _settle_turn_once(
    turn_id: str, outcome: str, stop_reason: Optional[str], error: Optional[str],
    run_id: Optional[str], *, keep_unsent_words: bool,
) -> Optional[Dict[str, Any]]:
    if outcome not in ("completed", "aborted"):
        raise ValueError(f"settle_turn outcome must be completed|aborted, got {outcome!r}")
    sql = (
        "UPDATE turns SET state=%s, stop_reason=%s, error=%s, ended_at=NOW() "
        "WHERE id=%s AND state NOT IN ('completed','aborted','parked') "
        "AND (stop_reason IS NULL OR stop_reason <> 'recording_failed') "
    )
    recording_failed = outcome == "aborted" and stop_reason == "recording_failed"
    params: tuple = ("draining" if recording_failed else outcome, stop_reason, error, turn_id)
    if run_id is not None:
        sql += "AND run_id=%s "
        params += (run_id,)
    cancelled_peer = False
    kept_words = False
    with get_db() as conn:
        cursor = conn.cursor()
        queued_peer = False
        if keep_unsent_words and not recording_failed:
            cursor.execute("SELECT session_id FROM turns WHERE id=%s", (turn_id,))
            target = cursor.fetchone()
            if target:
                _lock_for_event_write(cursor, target["session_id"])
        if recording_failed:
            # A stale runtime must not abort a row already requeued for a new
            # owner. The guarded UPDATE rechecks run_id after any row wait.
            sql += "AND state IN ('running','interrupting','draining') "
        if outcome == "aborted" and run_id is None and not recording_failed:
            cursor.execute("SELECT source, state FROM turns WHERE id=%s", (turn_id,))
            target = cursor.fetchone()
            if target and target["source"] == "agent_message":
                queued_peer = target["state"] == "queued"
                # If recovery requeues a live peer, only guarded queue removal
                # may abort it: otherwise its cancellation would have no event.
                sql += "AND state <> 'queued' "
        if queued_peer:
            row = remove_queued_turn(turn_id, stop_reason, _conn=conn)
            cancelled_peer = row is not None
            if row:
                cursor.execute("UPDATE turns SET error=%s WHERE id=%s", (error, turn_id))
                row["error"] = error
        else:
            cursor.execute(sql + "RETURNING *", params)
            row = cursor.fetchone()
            if row and recording_failed:
                from app.db import stop_notices
                stop_notices.save("recording-failed:" + turn_id, row["session_id"], {
                    "run_id": row["run_id"], "keep_unsent_words": keep_unsent_words,
                }, _conn=conn)
            elif row and keep_unsent_words:
                kept_words = _keep_unsent_words(cursor, conn, _row(row))
            if not recording_failed:
                _generation_wake_ended(conn, _row(row))
    result = _row(row)
    if cancelled_peer or kept_words:
        from app.db import session_events
        session_events.notify_session_write(result["session_id"], "session_events")
    # A queued row settled without ever starting has no interval to bank.
    _bank_ended(result)
    return result


def _deliver_recording_failure(conn: Any, session_id: str, notice_id: str, data: dict) -> None:
    """Finish one saved abort, never replay a prompt or stop a successor.

    The caller owns transition + append + outbox acknowledgement. Match the
    shared lock order, then guard the captured run and pending intent state.
    Deleted or replaced targets consume stale intent without creating an event.
    """
    from app.db import session_events

    cursor = conn.cursor()
    _lock_for_event_write(cursor, session_id)
    turn_id = notice_id.removeprefix("recording-failed:")
    guard = "run_id=%s" if data.get("run_id") is not None else "run_id IS NULL"
    params = (turn_id, session_id) + ((data["run_id"],) if data.get("run_id") is not None else ())
    cursor.execute(
        "UPDATE turns SET state='aborted' WHERE id=%s AND session_id=%s AND state='draining' "
        "AND stop_reason='recording_failed' AND " + guard + " RETURNING *", params,
    )
    row = _row(cursor.fetchone())
    if row is None:
        return
    after_commit(conn, lambda: _wake_poster(session_id))
    _generation_wake_ended(conn, row)
    if data.get("keep_unsent_words"):
        _keep_unsent_words(cursor, conn, row)
    session_events.append_events(session_id, [{
        "id": notice_id, "type": "turn.aborted", "turn_id": turn_id,
        "payload": {
            "reason": "error", "stop_reason": "recording_failed",
            "message": "The reply stopped because a database write failed. "
                       "You can send another message to continue.",
        },
    }], _conn=conn)


# What the caller said in a request a voice call handed to the chat: the turn's
# prompt also holds the call's context, or a voice model's wording.
VOICE_WORDS_KEY = "voice_words"


def _unsent_words(row: Optional[Dict[str, Any]], *, whole_request: bool = False) -> Optional[str]:
    """The words an aborted queued row leaves in the chat as "Not sent".

    ``whole_request`` (the row's API key may no longer ask): any request counts,
    also one the call or the API caller recorded in another form or not at all.
    """
    row = row or {}
    payload = row.get("payload") or {}
    if whole_request:
        if payload.get(VOICE_WORDS_KEY):
            return payload[VOICE_WORDS_KEY]
        prompt = (row.get("prompt") or "").strip()
        if prompt and prompt != "/compact" and not payload.get("user_message_already_recorded"):
            return row["prompt"]
    return (row.get("prompt") or "") if _holds_unsent_owner_words(row) else None


def _holds_unsent_owner_words(row: Optional[Dict[str, Any]]) -> bool:
    """Whether Stop aborting this queued row would lose words the owner wrote.

    True for the rows the composer's queue shows and for compact-first
    follow-ups. Never for the app's own continuation or resume prompt, for a
    bare ``/compact`` (the instruction half of a pair, no words to give back),
    or for a re-queued steer or voice caption already in the transcript.
    """
    row = row or {}
    payload = row.get("payload") or {}
    source = row.get("source")
    if payload.get("user_message_already_recorded"):
        return False
    if payload.get("compact_before_turn_id"):
        return source not in AUTOMATIC_PAIR_SOURCES
    if (row.get("prompt") or "").strip() == "/compact":
        return False
    return source in ("user", "queue")


def _withdrawn_unstarted(cursor: Any, session_id: str) -> List[str]:
    """The withdrawn turns that never executed. Crash recovery clears
    ``started_at``, but a durable start receipt must still prevent resuming
    across a turn that actually ran."""
    cursor.execute("SELECT id FROM turns WHERE session_id=%s AND state='aborted' AND started_at IS NULL "
                   "AND COALESCE(stop_reason, '')='removed_from_queue'", (session_id,))
    ids = [row["id"] for row in cursor.fetchall()]
    if not ids:
        return []
    started = {row["turn_id"] for row in session_event_store.read(
        cursor, session_id, ("turn_id",), types=("turn.started",))}
    return [turn_id for turn_id in ids if turn_id not in started]


def _already_in_transcript(cursor: Any, row: Dict[str, Any], *, own: bool = False) -> bool:
    """Whether a run of this row already recorded its message (crash recovery
    puts a started turn back in the queue with no other mark of that).

    A parked turn resumed by new input keeps its id, so the older prompt's event
    sits under the same turn: only the input's own receipt counts there.
    ``own`` leaves out rows recorded under this turn for another message: one
    steered into it, or one Stop kept as "Not sent".
    """
    sql, params = ["1 = 1"], []
    accepted = (row.get("payload") or {}).get("accepted_input_id")
    if accepted:
        sql.append("payload->>'accepted_input_id'=%s")
        params.append(accepted)
    if own:
        sql.append("payload->>'queued_turn_id' IS NULL "
                   "AND COALESCE(CAST(payload->>'checkpoint_backed' AS TEXT), '') NOT IN ('false','0')")

    def matches(event: session_event_store.PackedRow) -> bool:
        return ((not accepted or event.at(("accepted_input_id",)) == accepted)
                and (not own or (event.at(("queued_turn_id",)) is None
                                 and event.at(("checkpoint_backed",)) not in ("false", "0"))))

    return session_event_store.has(cursor, row["session_id"], types=("message.user",), turn_id=row["id"],
                                   match=session_event_store.Match(" AND ".join(sql), tuple(params), matches))


def earlier_run(row: Dict[str, Any]) -> tuple[bool, Optional[List[str]]]:
    """What the log holds of an earlier run of a turn that is about to start:
    ``(message recorded, tool calls it left open)``.

    The second is None unless that run was cut short: its ``turn.started`` has no
    end after it, so its process died. That is read apart from who recorded the
    message, which may not have been the turn itself (a voice handoff, a steer
    put back in the queue). A worker started before the crash is not an open
    call: its own card follows it. Nor is a call of an attempt the log took back:
    it never ran, and the page dropped its card. Nor was anything cut short when a
    parked turn resumes with an input not in the log: the ``turn.parked`` before it
    is best effort, so it can be missing. A message recorded before its own run (a
    voice handoff, a steer put back) never shows there, so a crash of such a
    resumed turn goes unseen: joined texts, rather than a finished answer lost.
    """
    session_id, turn_id = row["session_id"], row["id"]
    payload = row.get("payload") or {}
    with get_db() as conn:
        cursor = conn.cursor()
        recorded = _already_in_transcript(cursor, row, own=True)
        if payload.get("accepted_input_id") and not recorded:
            return False, None
        last = session_event_store.last(
            cursor, session_id, ("seq", "event_type"), turn_id=turn_id,
            types=("turn.started", "turn.parked", "turn.completed", "turn.aborted"))
        if last is None or last["event_type"] != "turn.started":
            return recorded, None
        calls: Dict[str, None] = {}
        closed = set()
        for event in session_event_store.read(
                cursor, session_id, ("event_type", "payload"), after=last["seq"], turn_id=turn_id,
                types=("tool.use", "tool.result", "subagent.started", "system.note"), payload_of=("system.note",),
                text={"tool_id": ("tool_use_id",), "task_id": ("task_id",)}):
            if event["event_type"] == "tool.use":
                calls[event["tool_id"]] = None
            elif event["event_type"] == "system.note":
                if discards_attempt("system.note", _parse_json(event["payload"])):
                    # Only this attempt's calls can be open: an earlier one's all returned.
                    calls.clear()
            else:
                closed.add(event["task_id"] or event["tool_id"])
        return recorded, [call for call in calls if call and call not in closed]


# The queue chips an owner sends (the queue view's sources).
_OWNER_SEND_SOURCES = ("user", "queue")


def _lock_for_event_write(cursor: Any, session_id: str) -> None:
    """Cancellation shares deletion/settlement's run -> counter -> session order."""
    from app.db.session_locks import lock_session_runtime
    lock_session_runtime(cursor, session_id)


def _keep_unsent_words(cursor: Any, conn: Any, row: Dict[str, Any], *, whole_request: bool = False) -> bool:
    """Write the row Stop just aborted as a restorable "Not sent" message, in the
    abort's transaction, when it holds words no transcript has. True if written;
    the caller owns the post-commit notification."""
    content = _unsent_words(row, whole_request=whole_request)
    if content is None or _already_in_transcript(cursor, row):
        return False
    from app.db import sessions, session_events
    payload = row["payload"]
    metadata = {"not_sent": True, "queued_turn_id": row["id"],
                "upload_paths": payload.get("upload_paths") or [],
                "upload_blob_ids": payload.get("upload_blob_ids") or []}
    sessions.add_session_message(row["session_id"], "user", content,
                                 profile_id=row.get("profile_id"), metadata=metadata, _conn=conn)
    session_events.append_events(row["session_id"], [{
        "type": "message.user", "turn_id": row["id"], "command_id": row.get("command_id"),
        "payload": {"content": content, "profile_id": row.get("profile_id"), **metadata},
    }], _conn=conn)
    return True


def remove_queued_turn(
    turn_id: str, stop_reason: str = "removed_from_queue", *, keep_unsent_words: bool = False,
    whole_request: bool = False, _conn: Any = None,
) -> Optional[Dict[str, Any]]:
    """Atomically abort a still-``queued`` turn (queue-chip removal).

    The ``state='queued'`` guard lives in the UPDATE itself so a turn that
    races to ``running`` between the caller's intent and this statement is
    left alone (``None`` returned) instead of being aborted mid-flight.

    ``keep_unsent_words`` is Stop's: the owner's words stay in the transcript as
    a restorable "Not sent" row, written in the abort's own transaction so the
    queue chip can never vanish without it. A dropped chip passes False.
    ``whole_request`` keeps an API key's requests too (:func:`_unsent_words`).

    An owner's send that leaves the queue here never runs, whoever removed it
    (×, clear, Stop, the scheduler): a content-free ``queued_message.withdrawn``
    receipt carrying its command id commits with the abort, so every page
    watching the chat, and one that reconnects later, learns it will not run.
    """
    notify_events = False
    # A caller-owned transaction also owns the post-commit session notification.
    with (nullcontext(_conn) if _conn is not None else get_db()) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT session_id, source, command_id FROM turns WHERE id=%s", (turn_id,))
        target = cursor.fetchone()
        owner_send = bool(target and target["source"] in _OWNER_SEND_SOURCES and target["command_id"])
        if target and (keep_unsent_words or owner_send or target["source"] == "agent_message"):
            _lock_for_event_write(cursor, target["session_id"])
        if owner_send:
            # Chat delete takes the same lock: a row whose chat is gone has no
            # log and no page to tell, so it is withdrawn without a receipt.
            cursor.execute("SELECT 1 FROM sessions WHERE id=%s", (target["session_id"],))
            owner_send = cursor.fetchone() is not None
        cursor.execute(
            "UPDATE turns SET state='aborted', stop_reason=%s, "
            "ended_at=NOW() "
            "WHERE id=%s AND state='queued' "
            "RETURNING *",
            (stop_reason, turn_id),
        )
        row = _row(cursor.fetchone())
        if row:
            after_commit(conn, lambda: _wake_poster(row["session_id"]))
            _generation_wake_ended(conn, row)
        if row and row.get("source") == "agent_message":
            from app.db import session_events

            # Only the guarded queued -> aborted transition cancels a peer.
            # Delivery/steering use separate transitions and never emit this.
            session_events.append_events(row["session_id"], [{
                "type": "queue.cancelled", "turn_id": row["id"],
                "payload": {"cancelled_turn_ids": [row["id"]]},
            }], _conn=conn)
            notify_events = True
        if row and owner_send:
            from app.db import session_events

            session_events.append_events(row["session_id"], [{
                "id": "queue-withdrawal:" + row["id"],
                "type": "queued_message.withdrawn",
                "turn_id": row["id"], "command_id": row["command_id"],
                "payload": {"message_id": row["id"]},
            }], _conn=conn)
            notify_events = True
        if row and keep_unsent_words and _keep_unsent_words(cursor, conn, row, whole_request=whole_request):
            notify_events = True
    if notify_events and _conn is None:
        from app.db import session_events
        session_events.notify_session_write(row["session_id"], "session_events")
    return row


def stop_queued_turns(session_id: str, turn_ids: List[str]) -> List[Dict[str, Any]]:
    """Abort Stop's whole queue in one transaction, keeping each one's words.

    The chat shows the rows one commit at a time. Written separately, each new
    "Not sent" row would push the bubbles still waiting below it, so a reader
    would see the transcript step down once per queued message.
    """
    removed: List[Dict[str, Any]] = []
    with get_db() as conn:
        for turn_id in turn_ids:
            row = remove_queued_turn(turn_id, keep_unsent_words=True, _conn=conn)
            if row is not None:
                removed.append(row)
    if removed:
        from app.db import session_events
        session_events.notify_session_write(session_id, "session_events")
    return removed


def retry_pair_compaction(
    continuation_id: str, attempt: int, *, emergency: bool = False,
) -> Optional[Dict[str, Any]]:
    """Queue compaction attempt ``attempt`` in front of a queued continuation.

    One transaction under the session admission lock: the new ``/compact`` is
    placed before every queued row and the continuation is re-pointed at it,
    so no claimant sees the continuation without the compaction it waits for.
    Idempotent per attempt (``command_id`` ``<continuation command>-compact-<n>``):
    a repeated call returns the row the first one made. ``None`` when the
    continuation has left the queue.

    ``emergency`` queues the one emergency compaction instead (``command_id``
    ``<continuation command>-compact-emergency``): its row carries
    :data:`EMERGENCY_COMPACTION_KEY`, so Claude Code's summarizer may stand in
    when Fluid has nothing more, and the continuation's link records
    ``emergency`` so it is never queued twice.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM turns WHERE id=%s", (continuation_id,))
        row = _row(cursor.fetchone())
        if row is None:
            return None
        session_id = row["session_id"]
        cursor.execute("SELECT id FROM sessions WHERE id=%s FOR UPDATE", (session_id,))
        cursor.execute("SELECT * FROM turns WHERE id=%s AND state='queued'", (continuation_id,))
        row = _row(cursor.fetchone())
        if row is None:
            return None
        suffix = "emergency" if emergency else str(int(attempt))
        command_id = f"{row.get('command_id') or continuation_id}-compact-{suffix}"
        existing = get_turn_by_command(session_id, command_id, _conn=conn)
        if existing is not None:
            return existing
        payload = dict(row["payload"])
        link = {**(payload.get(COMPACTION_CONTINUATION_KEY) or {}), "attempt": int(attempt)}
        if emergency:
            link["emergency"] = True
        compact_payload: Dict[str, Any] = {
            **{k: v for k, v in payload.items()
               if k in ("api_user_id", "user_id", api_user_scope.OWNER_ASKED_KEY,
                        api_user_scope.OWNER_SENT_KEY, "forwarded_by_device", LIMIT_RESUME_KEY,
                        UNSTATED_ENTRY_KEY, "question_answer_human_input")},
            COMPACTION_CONTINUATION_KEY: link,
        }
        if emergency:
            compact_payload[EMERGENCY_COMPACTION_KEY] = True
        compact = enqueue_turn(
            session_id, row["source"], prompt="/compact", profile_id=row.get("profile_id"),
            project_id=row.get("project_id"), worktree_id=row.get("worktree_id"),
            overrides=row.get("overrides") or None,
            payload=compact_payload,
            # Who entered it travels with its source, never more.
            person_entered=_carried_entry(payload),
            command_id=command_id, parent_turn_id=row.get("parent_turn_id"),
            instance_id=row.get("instance_id"), at_front=True, _conn=conn,
        )
        if not compact.get("id"):
            return None  # Stop or a filesystem breaker refused the admission
        payload["compact_before_turn_id"] = compact["id"]
        payload[COMPACTION_CONTINUATION_KEY] = link
        cursor.execute(
            "UPDATE turns SET payload=%s WHERE id=%s AND state='queued'",
            (json.dumps(payload), continuation_id),
        )
        return compact


def absorb_queued_turn(turn_id: str) -> bool:
    """Retire a still-``queued`` turn whose prompt was delivered mid-stream.

    A queued user message can reach the model without ever running as a turn:
    the live turn's engine accepts it as a fluid ``Steer`` and folds the text
    into the next tool result. Once fluid receipts that delivery the queued row
    must never run again, so it settles ``completed`` with
    ``stop_reason='steered'`` — the same terminal bookkeeping ``settle_turn``
    writes (``ended_at=NOW()``), which keeps the row out of ``pop_ready`` and
    out of the queue view while preserving it as history.

    The ``state='queued'`` guard lives in the UPDATE, so a row that raced to
    live (the drain started it before the receipt landed) is left alone and
    ``False`` is returned. Idempotent by the same guard: a second call after a
    successful absorb matches nothing. Returns True only on the transition that
    actually absorbed the turn.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE turns SET state='completed', stop_reason='steered', "
            "ended_at=NOW() "
            "WHERE id=%s AND state='queued' "
            "RETURNING id",
            (turn_id,),
        )
        return cursor.fetchone() is not None


def park_turn(
    turn_id: str, task_ids: Optional[List[str]] = None, *,
    usage: Optional[Dict[str, Any]] = None, run_id: Optional[str] = None,
    error: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Park a live turn (it finished the foreground stream but left background
    work running). Records the surviving ``task_ids`` in ``payload.task_ids``.
    Idempotent-ish: only a live turn parks; an already-terminal turn returns
    ``None``. ``run_id`` optionally narrows the write to that run, so an old
    runtime cannot park a turn that was requeued and started by a new owner.
    ``error`` is what went wrong when the foreground stream ended in a failure:
    the row stays parked on its background work, and still failed once that ends.
    A recording-failure intent already owns its terminal; it must not be parked.
    """
    task_ids = list(task_ids or [])
    with get_db() as conn:
        cursor = conn.cursor()
        # Merge task_ids into the existing payload rather than clobbering it.
        cursor.execute("SELECT payload FROM turns WHERE id=%s", (turn_id,))
        cur = cursor.fetchone()
        payload = _parse_json(cur.get("payload")) if cur else None
        payload = dict(payload or {})
        payload["task_ids"] = task_ids
        if usage is not None:
            payload["parked_usage"] = usage
        sql = (
            "UPDATE turns SET state='parked', payload=%s, error=%s, ended_at=NOW() "
            "WHERE id=%s AND state IN ('running','interrupting','draining') "
            "AND (stop_reason IS NULL OR stop_reason <> 'recording_failed') "
        )
        params: tuple = (json.dumps(payload), error, turn_id)
        if run_id is not None:
            sql += "AND run_id=%s "
            params += (run_id,)
        cursor.execute(sql + "RETURNING *", params)
        row = cursor.fetchone()
    # Parking ends the foreground interval, but the session is still working
    # on its background work: the park segment opens at the park time and
    # keeps counting until the wake turn starts or the park settles.
    result = _row(row)
    _bank_ended(result, open_park=True)
    return result


def list_stalled_parked_turns(min_parked_seconds: int) -> List[Dict[str, Any]]:
    """This install's parked turns with NO turn of any kind since the park.

    Feed for the park watchdog (``startup_reconcile.sweep_stalled_parks``). A
    park is supposed to be brief: background work settles, a wake turn is
    enqueued, the session moves. A park with nothing after it is either a
    healthy long wait or a lost wake — indistinguishable from outside, so a
    lost wake can sit unnoticed. The "no turn since" predicate is what makes it a
    STALL and not merely an old row: any wake, user message or queued turn
    after the park excludes the session. A held progress note does not: it
    never ran and wakes nobody.

    Returns dicts with ``session_id``, ``turn_id`` and ``parked_seconds``,
    oldest park first.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT t.session_id AS session_id, t.id AS turn_id, "
            "       EXTRACT(EPOCH FROM (NOW() - t.ended_at)) AS parked_seconds "
            "  FROM turns t "
            " WHERE t.state='parked' "
            "   AND t.instance_id=%s "
            "   AND t.ended_at IS NOT NULL "
            "   AND t.ended_at < NOW() - make_interval(secs => %s) "
            "   AND NOT EXISTS ("
            "         SELECT 1 FROM turns t2 "
            "          WHERE t2.session_id = t.session_id "
            "            AND t2.created_at > t.ended_at "
            "            AND NOT (t2.state='aborted' "
            "                     AND COALESCE(t2.stop_reason, '')='held_progress')) "
            " ORDER BY t.ended_at ASC",
            (settings.effective_instance_id, min_parked_seconds),
        )
        return _rows(cursor.fetchall() or [])


def has_parked_message_continuation(session_id: str) -> bool:
    """Whether the session holds a parked SendMessage continuation: a
    ``parked`` turn carrying ``agent_message_reply_to``. A turn started beside
    one is what cost a continued worker its parent (#123)."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT 1 FROM turns WHERE session_id=%s AND state='parked' "
            "AND payload ->> 'agent_message_reply_to' IS NOT NULL LIMIT 1",
            (session_id,),
        )
        return cursor.fetchone() is not None


def latest_reply_to_turn(
    session_id: str, owner: str, *, before_position: float,
) -> Optional[Dict[str, Any]]:
    """The newest turn before ``before_position`` that reports to ``owner``.

    That is the SendMessage continuation's own turn (``agent_message_reply_to``).
    A queued row a parked turn absorbed (``stop_reason='steered'``) is skipped:
    the turn it joined carries the reply_to and the report.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM turns WHERE session_id=%s "
            "AND payload ->> 'agent_message_reply_to' = %s "
            "AND position < %s AND COALESCE(stop_reason, '') <> 'steered' "
            "AND NOT (state='aborted' AND COALESCE(stop_reason, '')='held_progress') "
            "ORDER BY position DESC, insert_order DESC, created_at DESC, id DESC LIMIT 1",
            (session_id, owner, before_position),
        )
        return _row(cursor.fetchone())


def _inherit_reply_to(cursor: Any, turn_id: str, settled_rows: List[Any]) -> None:
    """Hand a settled continuation's parent link to the turn that goes on.

    Settling a parked row here never fires its completion hook, so the parent a
    SendMessage continuation owes its report (``agent_message_reply_to``) must
    move to the turn that carries the work forward (``exclude_turn_id``) — the
    one whose settlement does fire it. Without this a wakeup turn parked beside
    the continuation finished the work with no parent, and the task never
    completed (#123). A turn that already names a parent keeps it.
    """
    owners = []
    for row in settled_rows:
        reply_to = (_parse_json(row.get("payload")) or {}).get("agent_message_reply_to")
        if reply_to:
            owners.append((float(row.get("position") or 0), reply_to))
    if not owners:
        return
    cursor.execute("SELECT payload FROM turns WHERE id=%s FOR UPDATE", (turn_id,))
    current = cursor.fetchone()
    if current is None:
        return
    payload = dict(_parse_json(current.get("payload")) or {})
    kept = payload.get("agent_message_reply_to") or max(owners, key=lambda item: item[0])[1]
    payload["agent_message_reply_to"] = kept
    # Carry explicit failures as durable context, not a second reply_to: the
    # live turn's report must never be attributed to a different parent (#127).
    displaced = {item["turn_id"]: item for item in payload.get("agent_message_displaced", [])}
    for row in settled_rows:
        previous = _parse_json(row.get("payload")) or {}
        for item in previous.get("agent_message_displaced", []):
            displaced[item["turn_id"]] = item
        owner = previous.get("agent_message_reply_to")
        if owner and owner != kept:
            displaced[row["id"]] = {
                "owner": owner, "turn_id": row["id"], "position": float(row.get("position") or 0),
            }
    if displaced:
        payload["agent_message_displaced"] = list(displaced.values())
    cursor.execute("UPDATE turns SET payload=%s WHERE id=%s", (json.dumps(payload), turn_id))
    logger.info(
        "turns: turn %s inherits reply_to %s from a settled parked continuation",
        turn_id, payload["agent_message_reply_to"],
    )


def settle_parked_turns(
    session_id: str, exclude_turn_id: Optional[str] = None,
    *, resolved_before: Optional[datetime] = None,
    turn_ids: Optional[List[str]] = None, _conn: Any = None,
    only_if_idle: bool = False,
    observed_park: Optional[Dict[str, Any]] = None,
    can_settle: Optional[Callable[[], bool]] = None,
    user_stop: bool = False,
) -> int:
    """Settle every ``parked`` turn row for ``session_id`` to ``completed``.

    ``'parked'`` is a TERMINAL state that ``settle_turn`` deliberately refuses
    to move — so once the background work a turn parked on has finished, nothing
    transitions the row out of ``parked`` and ``lifecycle_state.compute`` shows
    the session parked forever. This is the escape hatch: called ONLY when no
    background work remains (a CLI-owned wake has come to rest, or a fresh
    app-turn is starting), it flips the stale parked rows to ``completed``,
    mirroring ``settle_turn``'s column handling (``stop_reason``/``ended_at``).
    Does NOT loosen ``settle_turn``'s own guard.

    ``exclude_turn_id`` protects the turn currently going live (the self-heal
    call site) from settling itself, and inherits a settled continuation's
    ``agent_message_reply_to`` (:func:`_inherit_reply_to`). ``resolved_before`` restricts reconcile to
    parks whose foreground ended before a completed successor started. In that
    reconcile mode, take the session admission lock and recheck ownership,
    successor completion and absence of busy/newer parked turns in the UPDATE
    itself; a queued wake starting or a handoff after candidate selection must
    not let the sweep settle its predecessor. ``only_if_idle`` uses that same
    admission lock and rejects a concurrent queued/live turn; worker dispatch
    recovery uses it after proving the parked tasks have drained. Recovery
    also supplies ``observed_park``: its id, run_id and ended_at identify the
    observed park interval, not merely a logical turn that can resume/repark.
    ``can_settle`` rechecks in-memory work under the admission lock (it must
    not open another DB transaction). A changed interval or failed recheck
    returns zero so the caller retries from a fresh observation.
    ``user_stop`` marks a settlement the owner's Stop caused with
    ``interrupt_mode='stop'``, like any stopped turn, so the chat reads Stopped
    (:func:`turn_stopped`) and a reboot keeps the Stop. The row still completes
    as ``parked_settled``: its reply and usage stand.
    Returns the row count.
    """
    sql = (
        "UPDATE turns SET state='completed', "
        "stop_reason=COALESCE(stop_reason, 'parked_settled'), ended_at=NOW()"
        + (", interrupt_mode='stop' " if user_stop else " ")
        + "WHERE session_id=%s AND state='parked' "
    )
    params: tuple = (session_id,)
    if turn_ids is not None:
        if not turn_ids:
            return 0
        sql += "AND id IN (" + ",".join(["%s"] * len(turn_ids)) + ") "
        params += tuple(turn_ids)
    if exclude_turn_id is not None:
        sql += "AND id != %s "
        params += (exclude_turn_id,)
    if resolved_before is not None:
        sql += (
            "AND ended_at <= %s "
            "AND EXISTS (SELECT 1 FROM sessions owner "
            "WHERE owner.id=%s AND owner.instance_id=%s) "
            "AND EXISTS (SELECT 1 FROM turns later "
            "WHERE later.session_id=turns.session_id AND later.state='completed' "
            "AND later.started_at >= turns.ended_at AND later.started_at <= %s) "
            "AND NOT EXISTS (SELECT 1 FROM turns busy "
            "WHERE busy.session_id=%s AND ("
            "busy.state IN ('queued','running','interrupting','draining') OR "
            "(busy.state='parked' AND (busy.ended_at IS NULL OR busy.ended_at > %s)))) "
        )
        # Session-wide guards are uncorrelated so they run once, not once per
        # parked row (a session may have a long completed-turn history).
        params += (resolved_before, session_id, settings.effective_instance_id,
                   resolved_before, session_id, resolved_before)
    if observed_park is not None:
        sql += (
            "AND id=%s AND run_id IS NOT DISTINCT FROM %s "
            "AND ended_at IS NOT DISTINCT FROM %s "
        )
        params += (observed_park["id"], observed_park.get("run_id"),
                   observed_park.get("ended_at"))
    if only_if_idle:
        sql += (
            "AND NOT EXISTS (SELECT 1 FROM turns busy "
            "WHERE busy.session_id=%s "
            "AND busy.state IN ('queued','running','interrupting','draining')) "
        )
        params += (session_id,)
    with (nullcontext(_conn) if _conn is not None else get_db()) as conn:
        cursor = conn.cursor()
        # Even unconditional repair may append a completion event. Acquire its
        # run/counter prefix BEFORE admission and the parked turn UPDATE, not
        # after holding the row a concurrent delete/recorder needs.
        _lock_for_event_write(cursor, session_id)
        if can_settle is not None and not can_settle():
            return 0
        cursor.execute(sql + "RETURNING id, payload, position", params)
        rows = cursor.fetchall()
        if exclude_turn_id is not None and rows:
            _inherit_reply_to(cursor, exclude_turn_id, rows)
        # Commit the lifecycle transition and its only terminal event together.
        # An append failure leaves the row parked, so Stop/repair can retry.
        from app.db import session_events

        events = []
        for row in rows or []:
            payload = _parse_json(row.get("payload")) or {}
            if "parked_usage" in payload:
                events.append({
                    "id": f"parked-completed-{row['id']}",
                    "type": "turn.completed", "turn_id": row["id"],
                    "payload": {"stop_reason": "parked_settled", "usage": payload["parked_usage"]},
                })
        if events:
            session_events.append_events(session_id, events, _conn=conn)
        # The park is over: bank its counted segment. Inside the caller's
        # transaction when it lent one (a second connection could wait on the
        # session-row lock that transaction holds); otherwise after commit.
        if rows and _conn is not None:
            _close_park_segment_on(conn.cursor(), session_id, True)
    if rows and _conn is None:
        close_park_segment(session_id)
    if events and _conn is None:
        session_events.notify_session_write(session_id, "session_events")
    return len(rows or [])


def mark_settled_park_stopped(session_id: str, observed_park: Dict[str, Any]) -> int:
    """Mark a park a Stop named as stopped after another writer settled it first.

    A Stop's receipt names the parks it applies to, and :func:`settle_parked_turns`
    with ``user_stop`` settles each one. Other cleanup can settle that park in
    between, such as the post-park Monitor check while the Stop latch holds, so the
    Stop's guarded write finds no parked row. The park was still the Stop's, so its
    settlement keeps the Stop: the same row and run, settled as a park, with no
    interrupt mode yet. A park that resumed has a new run id and is left alone.
    Returns the row count.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE turns SET interrupt_mode='stop' WHERE session_id=%s AND id=%s "
            "AND run_id IS NOT DISTINCT FROM %s AND state='completed' "
            "AND stop_reason='parked_settled' AND interrupt_mode IS NULL",
            (session_id, observed_park["id"], observed_park.get("run_id")),
        )
        return cursor.rowcount or 0


def requeue_turn(turn_id: str) -> Optional[Dict[str, Any]]:
    """Return a live turn to the ``queued`` state, releasing the session's live
    slot while KEEPING its ``position`` (so it re-enters at the front, ahead of
    anything queued after it). Clears the run binding. Returns the re-queued
    turn row, or ``None`` if the turn was not live.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT overrides FROM turns WHERE id=%s FOR UPDATE", (turn_id,))
        original = cursor.fetchone()
        overrides = _row(original).get("overrides", {}) if original else {}
        overrides.pop("_permission_explicit", None)
        cursor.execute(
            "UPDATE turns SET state='queued', run_id=NULL, instance_id=NULL, "
            "started_at=NULL, interrupt_mode=NULL, stop_background=FALSE, overrides=%s "
            "WHERE id=%s AND state IN ('running','interrupting','draining') "
            "AND (stop_reason IS NULL OR stop_reason <> 'recording_failed') RETURNING *",
            (json.dumps(overrides), turn_id),
        )
        result = _row(cursor.fetchone())
        if result is not None:
            generation_jobs.turn_runs_again(cursor, result["session_id"], _to_utc(result["created_at"]).timestamp())
    if result is not None:
        _record_session_work(result.get("session_id"))
    return result


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

def get_turn(turn_id: str) -> Optional[Dict[str, Any]]:
    """Return a single turn by id, or ``None``."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM turns WHERE id=%s", (turn_id,))
        row = cursor.fetchone()
    return _row(row)


def get_turn_by_command(session_id: str, command_id: str, *, _conn=None) -> Optional[Dict[str, Any]]:
    """The session's first turn queued with ``command_id``, or ``None``."""
    with (nullcontext(_conn) if _conn is not None else get_db()) as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM turns WHERE session_id=%s AND command_id=%s "
            "ORDER BY insert_order ASC, created_at ASC, position ASC, id ASC LIMIT 1",
            (session_id, command_id),
        )
        row = cursor.fetchone()
    return _row(row)


def get_answering_turn(turn_id: str) -> Optional[Dict[str, Any]]:
    """The turn whose answer is the answer to ``turn_id``: the last that went on
    with it (a retry, a continuation after compaction, a wake), else the turn it
    joined, else itself. A follow-up the owner asked for is not a key's."""
    turn = get_turn(turn_id)
    if turn and turn.get("stop_reason") == "steered" and turn.get("parent_turn_id"):
        turn = get_turn(turn["parent_turn_id"])
    if turn is None:
        return None
    owners = api_user_scope.owner_asked(turn["payload"], turn["source"])
    with get_db() as conn:
        cursor = conn.cursor()
        while True:
            cursor.execute(
                "SELECT * FROM turns WHERE session_id=%s AND parent_turn_id=%s "
                "AND started_at IS NOT NULL AND insert_order>%s ORDER BY insert_order DESC",
                (turn["session_id"], turn["id"], turn["insert_order"]))
            follow_up = next(
                (row for row in map(_row, cursor.fetchall())
                 if row["source"] not in api_user_scope.REQUEST_SOURCES
                 and api_user_scope.owner_asked(row["payload"], row["source"]) == owners), None)
            if follow_up is None:
                return turn
            turn = follow_up


def get_live_turn(session_id: str, *, _conn=None) -> Optional[Dict[str, Any]]:
    """Return the session's single live (running|interrupting|draining) turn, or
    ``None``."""
    with (nullcontext(_conn) if _conn is not None else get_db()) as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM turns "
            "WHERE session_id=%s AND state IN ('running','interrupting','draining') "
            "LIMIT 1",
            (session_id,),
        )
        row = cursor.fetchone()
    return _row(row)


def running_agent(session_id: str, saved: str | None) -> str | None:
    """The agent at work in this chat: its live turn's, else ``saved`` (the
    chat's own). A message queued behind a live turn may already have changed
    the chat's agent, and what the live turn does is still its own agent's."""
    return (get_live_turn(session_id) or {}).get("profile_id") or saved


def session_turn_activity(session_id: str) -> tuple[bool, Optional[datetime]]:
    """Whether a turn is live in this session, and when one last was.

    Live is the busy rule of ``streaming_status``: a live turn row, or a
    lease-valid run. A turn outside the scheduler (API, automation) holds only
    a run while it works, and its turn row is written a little after the run is
    released, so the run's last renewal or release counts as well as the turn's
    end. One statement, so a turn that ends or resumes meanwhile is seen in one
    state or the other. ``started_at`` is no substitute for the state: a turn
    that parks and resumes keeps its row and is stamped afresh. A row that
    never ran (still queued, or removed from the queue) counts as neither.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT MAX(CASE WHEN state IN ('running','interrupting','draining') THEN 1 ELSE 0 END) AS live, "
            "MAX(CASE WHEN started_at IS NOT NULL THEN ended_at END) AS turn_ended, "
            "EXISTS (SELECT 1 FROM runs WHERE session_id=%s AND state='active' "
            "AND lease_expires_at >= NOW()) AS leased, "
            "(SELECT MAX(updated_at) FROM runs WHERE session_id=%s) AS run_seen "
            "FROM turns WHERE session_id=%s",
            (session_id, session_id, session_id),
        )
        row = cursor.fetchone()
    ends = [end for end in (_to_utc(row["turn_ended"]), _to_utc(row["run_seen"])) if end is not None]
    return bool(row["live"] or row["leased"]), max(ends, default=None)


def get_latest_turn(session_id: str) -> Optional[Dict[str, Any]]:
    """Return the session's most recently created turn (any state), or ``None``.

    Used to read the caller's most recent per-turn ``overrides`` (e.g. the
    permission mode the user picked in the composer) when a Task-dispatched
    worker inherits its parent's effective permission level. A parked
    continuation's queue row resolves to the logical turn it resumed. A
    progress note moved to the held store (#960) is not a turn of the chat.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM turns WHERE session_id=%s "
            "AND NOT (state='aborted' AND COALESCE(stop_reason, '')='held_progress') "
            "ORDER BY insert_order DESC, created_at DESC, position DESC, id DESC LIMIT 1",
            (session_id,),
        )
        row = cursor.fetchone()
    latest = _row(row)
    if latest and latest.get("stop_reason") == "steered" and latest.get("parent_turn_id"):
        return get_turn(latest["parent_turn_id"])
    return latest


def latest_caller(session_id: str) -> Optional[str]:
    """The caller stamped on the session's most recent stamped turn, or None.

    ``turn_manager`` stamps each human turn's overrides with who sent it
    (``session_modes.CALLER_KEY``); a turn nobody sent (a wake, a background
    completion) runs as the latest one that was. Includes a queued or steered
    row: the newest message decides, which never lifts a ceiling it set.
    """
    from app.core.session_modes import CALLER_KEY

    with get_db() as conn:
        cursor = conn.cursor()
        # A text match narrows the scan; the key itself is read below.
        cursor.execute(
            "SELECT overrides FROM turns WHERE session_id=%s AND CAST(overrides AS TEXT) LIKE %s "
            "ORDER BY insert_order DESC, created_at DESC, position DESC, id DESC LIMIT 5",
            (session_id, f'%"{CALLER_KEY}"%'),
        )
        rows = cursor.fetchall()
    for row in rows:
        value = (_parse_json(row["overrides"]) or {}).get(CALLER_KEY)
        if isinstance(value, str) and value:
            return value
    return None


def get_latest_run_turn(session_id: str) -> Optional[Dict[str, Any]]:
    """The session's most recent turn that ran (or will run), or ``None``.

    Like :func:`get_latest_turn`, minus the rows :func:`absorb_queued_turn`
    retired: a message steered into a live turn settles its queue row
    ``completed`` at once, while the turn that read it is still running.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM turns WHERE session_id=%s "
            "AND NOT (state='completed' AND COALESCE(stop_reason, '')='steered') "
            # A progress note moved to the held store (#960) never runs.
            "AND NOT (state='aborted' AND COALESCE(stop_reason, '')='held_progress') "
            "ORDER BY insert_order DESC, created_at DESC, position DESC, id DESC LIMIT 1",
            (session_id,),
        )
        row = cursor.fetchone()
    return _row(row)


def owner_retry_target(turn: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Original request behind an owner Retry, never a later queued message.

    Walk started rows as in the unattended-provider guard. Every Retry in
    the chain must itself be the owner's. Missing or older evidence grants
    nothing. The caller must still check the original request's authority.
    """
    if (turn.get("source") != "resume" or not turn.get("id")
            or (turn.get("payload") or {}).get(PERSON_ENTERED_KEY) is not True):
        return None
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT source, payload, overrides FROM turns WHERE session_id=%s AND id<>%s "
            "AND started_at IS NOT NULL ORDER BY started_at DESC, insert_order DESC LIMIT 20",
            (turn["session_id"], turn["id"]),
        )
        for row in _rows(cursor.fetchall()):
            if row["source"] != "resume":
                return row
            if row["payload"].get(PERSON_ENTERED_KEY) is not True:
                break
    return None


def get_latest_started_turn(session_id: str) -> Optional[Dict[str, Any]]:
    """The latest turn that actually executed, ignoring never-started queue rows.

    Unlike :func:`get_latest_run_turn`, this is execution order, not queue/history
    order. ``started_at`` is refreshed when a parked turn resumes, so that turn
    is current again even if other rows were enqueued more recently.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM turns WHERE session_id=%s AND started_at IS NOT NULL "
            "ORDER BY started_at DESC, insert_order DESC, created_at DESC, position DESC, id DESC LIMIT 1",
            (session_id,),
        )
        row = cursor.fetchone()
    return _row(row)


def get_queued_turns(session_id: str, *, skip_stopped: bool = False) -> List[Dict[str, Any]]:
    """Return all ``queued`` turns for a session, ordered front-to-back by
    ``position``. ``skip_stopped`` leaves out what a Stop is still settling: it
    never runs, so nothing may be handed to it, merged into it or wait for it."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM turns WHERE session_id=%s AND state='queued' "
            "ORDER BY position ASC, insert_order ASC, created_at ASC, id ASC",
            (session_id,),
        )
        rows = cursor.fetchall()
        if skip_stopped and rows:
            stopped = stopped_turns(cursor, session_id)
            rows = [row for row in rows if row["id"] not in stopped]
    return _rows(rows)


def session_waiting_to_start(session_id: str) -> bool:
    """Queued work with no live turn, from ONE statement/snapshot.

    Newer removed/terminal rows cannot hide an older queued start. The atomic
    no-live check also prevents a queued follow-up from exempting a live provider
    from its first-frame watchdog during the queued-to-running handoff.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT 1 FROM turns WHERE session_id=%s AND state='queued' "
            "AND NOT EXISTS (SELECT 1 FROM turns live WHERE live.session_id=%s "
            "AND live.state IN ('running','interrupting','draining')) LIMIT 1",
            (session_id, session_id),
        )
        return cursor.fetchone() is not None


def session_has_unsettled_turns(session_id: str) -> bool:
    """True iff the session has ANY turn row outside the terminal states
    (i.e. ``queued``, ``running``, ``interrupting`` or ``draining``) — the
    busy predicate behind ``turn_manager.wait_session_idle``.

    ONE statement on purpose. Two separate reads ("no live turn" via
    :func:`get_live_turn`, then "no queued turns" via :func:`get_queued_turns`),
    each on its own connection/transaction, would race the queued→running
    handoff: ``start_turn`` flips the row out of the second-checked set (queued)
    into the first-checked set (live), so a flip landing between the two reads
    is invisible to both and a waiter declares the session idle while its turn
    is actually running. A single SELECT sees one consistent snapshot, so a turn is always in
    exactly one of the counted states or terminal — there is no in-between to
    fall through.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT 1 FROM turns WHERE session_id=%s "
            "AND state NOT IN ('completed','aborted','parked') LIMIT 1",
            (session_id,),
        )
        return cursor.fetchone() is not None


def pop_ready(session_id: str) -> Optional[Dict[str, Any]]:
    """Return the front (lowest ``position``) ``queued`` turn for a session, or
    ``None`` if the queue is empty. One a Stop is still settling is passed over:
    ``start_turn`` refuses it, and what was sent since must not wait behind it.

    Despite the name, this does NOT mutate — it is a peek. Ownership is taken by
    a subsequent ``start_turn`` guarded transition, so a queued turn is never
    dropped before it is actually claimed (a crashed claim leaves the row queued
    for the next ``pop_ready``).
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM turns WHERE session_id=%s AND state='queued' "
            "ORDER BY position ASC, insert_order ASC, created_at ASC, id ASC LIMIT 1",
            (session_id,),
        )
        row = cursor.fetchone()
        stopped = stopped_turns(cursor, session_id) if row else ()
        if row and row["id"] in stopped:
            cursor.execute(
                f"SELECT * FROM turns WHERE session_id=%s AND state='queued' AND id NOT IN ({phs(len(stopped))}) "
                "ORDER BY position ASC, insert_order ASC, created_at ASC, id ASC LIMIT 1",
                (session_id, *stopped),
            )
            row = cursor.fetchone()
    return _row(row)


def list_claimable_sessions(session_ids: Optional[List[str]] = None) -> List[str]:
    """Return the DISTINCT session ids that have at least one ``queued`` turn and
    NO live run lease — the candidate set for the cross-runner claim loop.

    The anti-join treats an ``active`` run with a LAPSED lease as absent: a
    crashed owner's stale row must not block another runner from claiming — the
    claimer's ``runs.claim_run`` reaps it atomically on the way in. Sessions
    only (not turns): the claim loop resolves placement per SESSION and kicks
    the scheduler, which orders the queue itself.

    ``session_ids`` (optional) narrows the anti-join to just those sessions.
    The claim loop wants the whole cluster-wide candidate set and passes
    nothing; a read-path caller that only needs "which of THESE rows are
    claimable" (the session-list ``degraded`` derivation, which runs on every
    sidebar poll) passes its page and gets the same answer without scanning
    every queued turn in the database.

    The narrowing is a pure WHERE filter on ``t.session_id``, applied to the
    identical join and predicates, so the result is EXACTLY
    ``set(list_claimable_sessions()) & set(session_ids)`` — never a different
    rule. Duplicates and falsy ids are dropped; an explicitly empty list is
    answered with ``[]`` and no query at all (``IN ()`` is a syntax error in
    Postgres). Passing ``None`` (the default) keeps the full scan.

    A session with nothing queued but what a Stop is still settling is left out:
    there is nothing to start (:func:`pop_ready`).
    """
    sql = (
        "SELECT DISTINCT t.session_id FROM turns t "
        "LEFT JOIN runs r ON r.session_id = t.session_id "
        "AND r.state = 'active' AND r.lease_expires_at >= NOW() "
        "WHERE t.state = 'queued' AND r.id IS NULL"
    )
    params: tuple = ()
    if session_ids is not None:
        wanted = [sid for sid in dict.fromkeys(session_ids) if sid]
        if not wanted:
            return []
        sql += f" AND t.session_id IN ({phs(len(wanted))})"
        params = tuple(wanted)

    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(sql, params)
        rows = cursor.fetchall()
        stopped = stopped_turns(cursor) if rows else ()
        if stopped:
            cursor.execute(sql + f" AND t.id NOT IN ({phs(len(stopped))})", (*params, *stopped))
            rows = cursor.fetchall()
    return [r["session_id"] if isinstance(r, dict) else r[0] for r in rows]


def list_interrupting_for_runner(runner_id: str) -> List[Dict[str, Any]]:
    """Return the ``interrupting`` turns this runner is executing (the
    interrupt-observe pass).

    ``instance_id`` on a live turn is stamped exclusively by ``start_turn`` with
    the EXECUTING runner's id, so this filter is exactly "my
    in-flight turns whose durable interrupt intent was flipped" — including
    flips made by a FOREIGN install's WS handler, which the in-process interrupt
    executor cannot deliver across installs.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM turns WHERE state='interrupting' AND instance_id=%s",
            (runner_id,),
        )
        rows = cursor.fetchall()
    return _rows(rows)


# ---------------------------------------------------------------------------
# Reaping dead-lease live turns
# ---------------------------------------------------------------------------

def reap_expired(skip_turn_ids: Collection[str] = ()) -> List[Dict[str, Any]]:
    """Resolve every live turn whose run lease is dead (run missing, not active,
    or lapsed) — the crash/kill recovery sweep.

    ``skip_turn_ids`` are turns the calling process is still executing. Their
    lease can be dead while the task runs on (it stops itself once the
    heartbeat notices), and requeueing one would let the next claim start it a
    second time. They are left live and not returned, but their lapsed runs
    are still fenced: the local heartbeat must stop, not recover after a sweep.

    A dead-lease live turn is resolved by its ``source`` and ``state``:

    * ``running`` ``user`` / ``queue`` / ``agent_message`` / ``promotion`` turns
      are **re-queued**
      at their original position so accepted messages survive a runner crash,
      and so are the wakes that are a finished generation's only notice;
    * ``interrupting`` / ``draining`` turns are **aborted** regardless of
      source: the user already asked this turn to stop, so retrying it would
      re-run the very prompt they interrupted (replayed user message,
      re-spawned Task workers) on a session the UI shows as stopped;
    * every other source is **aborted** (``stop_reason='lease_expired'``).

    Returns the list of turn rows as they were BEFORE resolution (so a caller
    can see what was reaped and how each was routed via its ``source``).
    """
    # Recovery may wait on ordinary row holders and sweep many runs. Keep the
    # reserved admission, but do not inherit the short heartbeat SQL deadline.
    with get_lease_db(lock_timeout_ms=5000, statement_timeout_ms=15000) as conn:
        cursor = conn.cursor()
        # Serialize with late heartbeats and claims before resolving any turn.
        # A heartbeat that wins keeps its turn; a reaper that wins fences the
        # old owner permanently, so it cannot revive a requeued turn.
        # Lock in session order first (step R in app/db/session_locks.py): a
        # bare UPDATE takes rows in any order and can deadlock with a hand-off
        # that claims several of these sessions in one transaction.
        cursor.execute(
            "SELECT id FROM runs WHERE state='active' AND lease_expires_at < NOW() "
            "ORDER BY session_id, id FOR UPDATE",
        )
        cursor.fetchall()
        cursor.execute(
            "UPDATE runs SET state='expired', updated_at=NOW() "
            "WHERE state='active' AND lease_expires_at < NOW()",
        )
        cursor.execute(
            "SELECT t.* FROM turns t "
            "LEFT JOIN runs r ON t.run_id = r.id "
            "WHERE t.state IN ('running','interrupting','draining') "
            "AND (t.stop_reason IS NULL OR t.stop_reason <> 'recording_failed') "
            "AND (r.id IS NULL OR r.state <> 'active' OR r.lease_expires_at < NOW())",
        )
        skip = set(skip_turn_ids)
        dead = [t for t in _rows(cursor.fetchall()) if t["id"] not in skip]
        banked: List[tuple] = []
        for turn in dead:
            if turn["state"] == "running" and (
                turn["source"] in ("user", "queue", "agent_message", "promotion")
                or str(turn.get("command_id")).startswith(GENERATION_WAKE)
            ):
                # Recovery is a continuation, not a new owner send. We cannot
                # establish that the old grant is still current after a crash.
                overrides = dict(turn.get("overrides") or {})
                overrides.pop("_permission_explicit", None)
                cursor.execute(
                    "UPDATE turns SET state='queued', run_id=NULL, instance_id=NULL, "
                    "started_at=NULL, interrupt_mode=NULL, stop_background=FALSE, overrides=%s "
                    "WHERE id=%s AND state IN ('running','interrupting','draining') "
                    "AND (stop_reason IS NULL OR stop_reason <> 'recording_failed')",
                    (json.dumps(overrides), turn["id"]),
                )
                generation_jobs.turn_runs_again(cursor, turn["session_id"], _to_utc(turn["created_at"]).timestamp())
                banked.append((turn["session_id"], None))
            else:
                cursor.execute(
                    "UPDATE turns SET state='aborted', stop_reason='lease_expired', "
                    "ended_at=NOW() "
                    "WHERE id=%s AND state IN ('running','interrupting','draining') "
                    "AND (stop_reason IS NULL OR stop_reason <> 'recording_failed') "
                    "RETURNING started_at, ended_at",
                    (turn["id"],),
                )
                ended = cursor.fetchone()
                if ended:
                    _generation_wake_ended(conn, turn)
                banked.append((
                    turn["session_id"],
                    {"started_at": ended["started_at"], "ended_at": ended["ended_at"],
                     "run_id": turn.get("run_id")} if ended else None,
                ))
    for session_id, ended_row in banked:
        if ended_row is None:
            _record_session_work(session_id)
        else:
            _wake_poster(session_id)
            _bank_live_segment(
                session_id, ended_row["started_at"], _dead_runner_end(ended_row)
            )
    return dead

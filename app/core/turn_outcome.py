"""app/core/turn_outcome.py — the shared reader that derives a settled turn's
outcome and text from the V2 ``session_events`` log.

Every non-WebSocket intake path enrols its prompt through
:mod:`app.core.turn_manager` (``submit`` → ``wait_session_idle``) and then has to
answer the same two questions from the durable log rather than by sniffing
frames off a live stream: *did the turn succeed, and what did the assistant
say?* Automation asked them first; the REST ``/api/v1/conversation`` endpoint and
the connector inbound path now ask them too, so the three helpers live here
instead of on ``AutomationManager``.

The log is the record: :func:`final_turn_outcome` reads the session's LAST
terminal turn event and :func:`extract_final_assistant_text` concatenates the
text deltas of that same latest attempt (including a park). An unreadable log
yields an empty outcome, which callers treat as "nothing derivable"; only a log
with a damaged block raises, so that it never passes for an empty one.
Callers holding a submitted turn's receipt pass ``turn_id`` to both readers;
that selects only its latest attempt even if a later turn has already finished.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List

from app.db.event_blocks import DamagedBlockError
from app.db.session_questions import surviving_events

logger = logging.getLogger(__name__)


def load_session_events(session_id: str, from_seq: int = 0) -> List[Dict[str, Any]]:
    """Read the V2 ``session_events`` log for a session in seq order, whole or
    after ``from_seq``.
    A reader error yields ``[]`` (the callers treat an empty log as "no
    derivable outcome"); a damaged block raises ``DamagedBlockError``."""
    from app.db import session_events as session_events_db

    try:
        return session_events_db.read_events(session_id, from_seq)
    except DamagedBlockError:
        raise
    except Exception:  # noqa: BLE001
        return []


def _load_latest_attempt(session_id: str, turn_id: str | None) -> List[Dict[str, Any]]:
    """:func:`_latest_attempt` of the log, reading it only from that attempt's start."""
    from app.db import session_events as session_events_db

    try:
        start = session_events_db.get_last_lifecycle_event(session_id, ("turn.started",), turn_id=turn_id)
    except DamagedBlockError:
        raise
    except Exception:  # noqa: BLE001
        return []
    # No start (a backfilled log, an unknown id): the whole log decides.
    return _latest_attempt(load_session_events(session_id, start["seq"] - 1 if start else 0), turn_id)


def _latest_attempt(
    events: List[Dict[str, Any]], turn_id: str | None = None,
) -> List[Dict[str, Any]]:
    """A logical turn can start again; never borrow text/outcomes across attempts.

    An explicit turn id is a receipt, not a hint: unknown ids return no events,
    and untagged historical markers cannot borrow another turn's outcome.
    """
    if turn_id is not None:
        events = [ev for ev in events if ev.get("turn_id") == turn_id]
    for index in range(len(events) - 1, -1, -1):
        if events[index].get("event_type") == "turn.started":
            turn_id = events[index].get("turn_id")
            return [ev for ev in events[index:] if ev.get("turn_id") in (turn_id, None)]
    return events  # Historical/backfilled logs may not contain turn.started.


def _last_terminal(events: List[Dict[str, Any]]) -> Dict[str, Any] | None:
    return next((ev for ev in reversed(events) if ev.get("event_type") in
                 ("turn.completed", "turn.aborted", "turn.parked")), None)


def final_turn_outcome(session_id: str, turn_id: str | None = None) -> Dict[str, Any]:
    """Derive a settled turn's outcome from the session's LAST terminal turn
    event (``turn.completed`` / ``turn.aborted`` / ``turn.parked``).

    Replaces the headless handler's WS-frame sniffing — the durable log is
    now the record. Returns ``{"usage", "error", "interrupted",
    "terminal_found"}``:

    * ``turn.completed`` → ``usage`` = its usage summary, no error;
    * ``turn.aborted`` with ``reason == 'interrupt'`` → ``interrupted`` True
      (a genuine stop that settled before the timeout);
    * any other ``turn.aborted`` (error / crash / escalation / lease) →
      ``error`` = the aborted ``message`` or a reason-derived string;
    * ``turn.parked`` → clean run with its recorded usage (or the immediately
      preceding completion's usage for legacy logs).

    ``terminal_found`` says whether a terminal event existed AT ALL (mirrors
    ``provider_agent.final_turn_outcome``). It is the difference between "the
    turn finished cleanly with no usage" and "the log knows nothing about a
    settled turn" — two states the rest of the dict renders identically, which
    is how a caller that read the log while a turn was still running (or whose
    turn crashed before its recorder wrote anything) used to stamp a bogus
    empty SUCCESS. Callers that only care about the derived outcome may keep
    ignoring it; callers that just waited a submitted turn out must fail
    closed on it (``AutomationManager._run_prompt_as_session`` does).
    """
    events = _load_latest_attempt(session_id, turn_id)
    terminal = _last_terminal(events)
    result: Dict[str, Any] = {
        "usage": {},
        "error": None,
        "interrupted": False,
        "terminal_found": terminal is not None,
    }
    if terminal is None:
        return result
    etype = terminal.get("event_type")
    payload = terminal.get("payload") or {}
    if etype == "turn.completed":
        # A completed stream can still end before the model finishes the
        # task. Preserve the distinction for unattended callers.
        result["terminal_reason"] = payload.get("terminal_reason")
        usage = payload.get("usage")
        result["usage"] = usage if isinstance(usage, dict) else {}
    elif etype == "turn.parked":
        if isinstance(payload.get("usage"), dict):
            result["usage"] = payload["usage"]
            return result
        # Legacy logs: runtime appended an unfenced park marker AFTER the recorder's done
        # event. The marker has no turn_id or usage, but must not erase the
        # completed model call's accounting in automation/connector/REST intake.
        # Only the immediately preceding terminal can belong to this park;
        # never borrow usage across an abort, an older park, or the start of
        # this turn (a parked turn whose own done event was never written).
        before_park = False
        for ev in reversed(events):
            if ev is terminal:
                before_park = True
                continue
            if before_park and ev.get("event_type") in (
                "turn.completed", "turn.aborted", "turn.parked", "turn.started",
            ):
                if ev.get("event_type") == "turn.completed":
                    usage = (ev.get("payload") or {}).get("usage")
                    result["usage"] = usage if isinstance(usage, dict) else {}
                break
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


def extract_final_assistant_text(session_id: str, turn_id: str | None = None) -> str:
    """Final assistant text of the turn — feeds output delivery and the
    runs-list preview. Derived from the V2 session event log: the turn
    recorder streams assistant text as ``assistant.text_delta`` events and
    the v2 path no longer dual-writes ``session_messages``, so this
    concatenates the latest settled attempt's text-delta payloads in seq order.
    Parks/aborts must not return an older completed answer; a resumed attempt
    must not re-deliver text from earlier attempts of the same logical turn.
    Never raises (returns "")."""
    events = _load_latest_attempt(session_id, turn_id)
    terminal = _last_terminal(events)
    target_turn_id = terminal.get("turn_id") if terminal else None
    if target_turn_id is None:
        for ev in reversed(events):
            if ev.get("event_type") in ("assistant.text_delta", "message.assistant"):
                target_turn_id = ev.get("turn_id")
                break
    if target_turn_id is None:
        return ""

    parts: List[str] = []
    for ev in surviving_events(events):
        if ev.get("turn_id") != target_turn_id:
            continue
        etype = ev.get("event_type")
        payload = ev.get("payload") or {}
        if etype == "assistant.text_delta":
            text = payload.get("text")
        elif etype == "message.assistant":
            # Consolidated assistant event (history backfill) — text kind only.
            if payload.get("kind") not in (None, "text"):
                continue
            text = payload.get("content")
        else:
            continue
        if isinstance(text, str):
            parts.append(text)
    return "".join(parts).strip()

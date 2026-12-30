"""Agent-requested hand-off: "wrap up and continue this on DesktopWorker".

The owner used to ask "find a stop point, commit and push so I can pick up on
another machine", then move the session by hand. ``HandOffSession`` lets the
agent queue that: it validates the target worker and stores the request; when
the turn (and any background work) has finished, the app runs the ordinary
move (``app.api.sessions.move_session_to``): commit and push the branch through
Git, sync the target's checkout and context, then transfer ownership. A
hand-off note and the outcome are recorded in the session itself, never in a
file the owner cannot reach.

The owner queues the same hand-off when a chat is running or parked (#1819):
the worker selector and "Resume here" offer "Move when this turn ends", which
calls ``queue_move`` on the owning worker. "Stop and move now" stops the work
as the Stop button does, then moves. The rules (#1819):

* Busy means a live turn, a queued turn, background work, or a wake-up about
  to fire (``busy_state``). Queued messages run first: "Moving after the
  queued messages".
* Every queued move, the owner's and the agent's, waits at most
  IDLE_TIMEOUT_S. Then it is cancelled and the chat says what still ran.
* The owner's messages sent while a move waits are HELD (``hold``) and sent
  on the new worker after the move, in order (``deliver_held``). Each stays
  in the ``session_moves`` row until the new worker has it, and travels with
  its id as the turn's ``command_id``, so a resend after a lost reply is
  dropped there. When the move is cancelled, fails, expires or is refused,
  they are sent here instead. A message that cannot be sent is named in the
  chat; none is dropped silently. One whose send went unanswered is never
  named as not sent: the new worker is asked whether it has it by id.
* Approval and Vault cards refuse the move. Question-only waits
  detach their callback and carry a durable card; its answer starts a new turn.
* Pending wake-ups move with the chat (``app.network.handoff``). They remain
  durably dormant on the receiver until holding ends; a held human message
  cancels them before any overdue wake can run (#1963).
* The outcome and any message the new worker did not take are recorded in the
  chat on the worker that owns it after the move (the ``note`` operation).
* A move the AGENT queued (HandOffSession) resumes the chat on the new worker
  (#2012): after the held messages, one system-authored turn carrying the
  hand-off note (``_resume_turn``). The owner's own move does not, nor does a
  move the owner stopped. A new worker on an older version (``move_wakes``
  below 2) gets no resume turn, and the outcome says so.
* A queued move is a ``session_moves`` row (``app.db.session_moves``), so a
  restart of this worker resumes it (``resume_queued``) with its held
  messages instead of dropping it.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

# How long a queued hand-off waits for the turn and background work to end.
IDLE_TIMEOUT_S = 600
POLL_S = 2.0
SUBTYPE = "handoff"
# A pending wake-up due this soon counts as work that is about to run.
WAKE_SOON_S = 60
# Held messages carry a queue id with this prefix (never a turn id).
HELD_PREFIX = "held-"
# The owner's own messages; only these are held while a move waits.
HOLD_SOURCES = ("user", "queue")
# Held messages are retried to the new worker for this long after the move
# (or after a restart), then the chat names the ones it did not take.
FORWARD_WINDOW_S = 300
FORWARD_RETRY_S = 2.0
FORWARD_RETRY_MAX_S = 30.0
# A held message whose send may have applied (``control.MaybeApplied``) is
# marked with this key in its ``session_moves`` entry, so a delivery that runs
# out of time, before or after a restart, asks the new worker about it by id
# (``held-status``) instead of telling the owner to send it again.
ATTEMPTED_KEY = "maybe_sent"
# Command ids per ``held-status`` question.
HELD_STATUS_BATCH = 100
# What the new worker's "note" operation accepts in a hand-off row's data.
NOTE_STATUSES = ("moved", "held_failed", "resume_failed")
NOTE_KEYS = ("handoff_id", "status", "worker", "count", "unconfirmed", "messages", "reason", "resume")
# An agent's hand-off resumes the chat on the new worker (#2012): one turn
# after the held messages, marked with this payload key and sent with a
# command id built from the move's request time, so a resend is dropped there.
RESUME_PAYLOAD = "handoff_resume"
RESUME_COMMAND_PREFIX = "handoff-resume-"
# #1419: the turn that tells the agent its hand-off ended here without moving.
FAILED_PAYLOAD = "handoff_failed"
FAILED_COMMAND_PREFIX = "handoff-failed-"
# A peer's note is kept to this: the first NOTE_MESSAGES texts, each cut to
# NOTE_MESSAGE_CHARS, and at most NOTE_DATA_CHARS of JSON in all.
NOTE_MESSAGES = 50
NOTE_MESSAGE_CHARS = 2000
NOTE_DATA_CHARS = 120_000


@dataclass
class PendingHandoff:
    target_id: str
    label: str
    note: str
    requested_at: float
    # "agent" (HandOffSession) or "owner" (worker selector / Resume here).
    by: str = "agent"
    cancelled: bool = False
    # Epoch deadline; 0 means requested_at + IDLE_TIMEOUT_S.
    expires_at: float = 0.0
    # While True, the owner's new messages wait for the move (``hold``).
    holding: bool = field(default=True)
    handoff_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    # Set while the move is ending here (#1419); a failed end leaves it set.
    ending: str = ""
    # The chat's Stop sequence when the agent asked (#1419); None for an
    # owner's move or a row from an older build, which get no notice.
    stop_seq: Optional[int] = None
    # Whether the owner asked for the turn that queued it, in an API key's chat.
    owner_asked: Optional[bool] = None

    def __post_init__(self) -> None:
        if not self.expires_at:
            self.expires_at = self.requested_at + IDLE_TIMEOUT_S


_pending: Dict[str, PendingHandoff] = {}
_running: set[str] = set()
# Blocks replacement requests until cancellation has recorded its outcome.
_cancelling: set[str] = set()
# Hand-offs taken from _pending that are waiting for the session to go idle.
_waiting: Dict[str, PendingHandoff] = {}
# Hand-offs whose move is under way.
_moving: Dict[str, PendingHandoff] = {}
# Sessions whose held messages are being sent to their new worker.
_delivering: set[str] = set()
_tasks: set[asyncio.Task] = set()
# Serialises a move starting (``_claim``) against a cancel, so a cancel either
# stops the move or is refused as already started; never both.
_state_lock = threading.Lock()
# Serialises holding a message against releasing the held list, so a message
# is either held (and later released with the rest) or submitted after them.
_hold_lock = threading.RLock()
# The session whose held messages this thread is sending here (``_submit_here``).
_releasing = threading.local()
_store_lock = threading.Lock()


def _store_path():
    """Legacy (#1826) note of queued hand-offs; read once by ``announce_dropped``."""
    from app.core.config import settings

    return settings.data_dir / "pending-handoffs.json"


def _load_store() -> Dict[str, Dict[str, str]]:
    """``{session_id: {"worker", "by"}}`` for the queued hand-offs on disk."""
    try:
        value = json.loads(_store_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    return {str(sid): {"worker": str(entry.get("worker") or ""), "by": str(entry.get("by") or "agent")}
            for sid, entry in value.items() if isinstance(entry, dict)}


def _save(session_id: str, pending: PendingHandoff) -> None:
    from app.db import session_moves

    session_moves.save(session_id, target_id=pending.target_id, label=pending.label, note=pending.note,
                       requested_by=pending.by, requested_at=pending.requested_at,
                       expires_at=pending.expires_at, handoff_id=pending.handoff_id, stop_seq=pending.stop_seq,
                       owner_asked=pending.owner_asked)


def _workers() -> Dict[str, Any]:
    from app.network import runners

    return runners.directory()


def resolve_worker(worker: str) -> Dict[str, Any]:
    """The online worker named by label or device id. Raises ``ValueError``."""
    from app.network import runners

    wanted = (worker or "").strip()
    if not wanted:
        raise ValueError("Name the worker to hand off to (its name as shown in the app, or its device id).")
    row = runners.resolve_worker(wanted, instead="pick another worker", refused="nothing was queued",
                                 listing=_workers())
    if row.get("is_self"):
        raise ValueError(f"{row.get('device_name')} is this worker; name another worker to hand off to.")
    return row


def _refuse_incapable(session_id: str, target_id: str) -> None:
    """Raise ``ValueError`` when the chat's provider row cannot run on the target (#1519)."""
    from app.core import provider_capability

    reason = provider_capability.session_refusal(target_id, session_id)
    if reason:
        raise ValueError(f"{reason} Nothing was queued; pick another worker.")


def _without_checkout(session_id: str) -> bool:
    """True for a no-project chat: it moves its history only, with no branch (#639).

    An unreadable or missing row keeps the Git wording rather than guessing.
    """
    from app.core.session_modes import session_mode_of
    from app.db import database

    try:
        row = database.get_session(session_id)
    except Exception:  # noqa: BLE001 — wording only
        return False
    return (bool(row) and session_mode_of(row) == "chat"
            and not any(row.get(key) for key in ("project_id", "project_v2_id", "branch")))


def request(session_id: str, worker: str, note: str = "") -> Dict[str, Any]:
    """Queue a hand-off of ``session_id`` to ``worker`` for when the turn ends."""
    from app.core import archive_guard

    if archive_guard.is_archived(session_id):
        raise ValueError(archive_guard.refusal("This chat", "be handed off to another worker"))
    from app.core import owner_agent, task_handoff
    from app.network.handoff import check_unfinished_wakes

    task_handoff.refuse_move(session_id)
    owner_agent.refuse_move(session_id)  # the agent's chat, or one that held Google's tools
    check_unfinished_wakes(session_id)
    row = resolve_worker(worker)
    _refuse_incapable(session_id, row["device_id"])
    how = ("moves this session and its history there" if _without_checkout(session_id)
           else "commits and pushes the branch and moves this session there")
    # Read before taking _state_lock: busy_state does DB work (#1416).
    holding = _holding_text(session_id)
    from app.core import api_user_scope
    from app.db import wakeups

    stop_seq = wakeups.current_stop_seq(session_id)  # any later Stop cancels the failure notice
    asked = bool(api_user_scope.message_asked(session_id, session_id))
    with _state_lock:
        _check_cancelling(session_id)
        current = _active(session_id)
        if current is not None and current.ending:
            raise ValueError(f"The last hand-off to {current.label} ended ({current.ending}) and is still "
                             "being closed. Call HandOffSession again in a minute.")
        if current is not None and current.target_id != row["device_id"]:
            raise ValueError(f"A move to {current.label} is already queued. Cancel it first.")
        # No wrap-up summary: the whole conversation moves, and a summary
        # written as the last message reads as "done" on the new worker.
        message = ("End this turn now with one line saying the move is queued; do not summarize the "
                   "work, your whole conversation moves with you. Once the turn and any background "
                   f"work end, the app {how}.{holding}")
        if current is not None:
            # The same move again: the queued one stands (with its time limit).
            return {"queued": True, "worker": current.label, "handoff_id": current.handoff_id,
                    "message": f"Hand-off to {current.label} is already queued. {message}"}
        pending = PendingHandoff(row["device_id"], str(row.get("device_name") or row["device_id"]),
                                 " ".join((note or "").split())[:2000], time.time(), stop_seq=stop_seq,
                                 owner_asked=asked)
        _save(session_id, pending)
        _pending[session_id] = pending
        return {"queued": True, "worker": pending.label, "handoff_id": pending.handoff_id,
                "message": f"Hand-off to {pending.label} is queued. {message}"}


def _holding_text(session_id: str) -> str:
    """What holds a just-queued move besides the calling turn, for its result (#1416).

    The calling turn is always running, so ``running`` is left out. Empty when
    the state cannot be read: the result then says nothing either way.
    """
    try:
        state = busy_state(session_id)
    except Exception:  # noqa: BLE001 — wording only
        logger.warning("Could not read what holds the move of %s", session_id, exc_info=True)
        return ""
    parts: List[str] = []
    queued = int(state.get("queued") or 0)
    if queued:
        parts.append("1 queued message" if queued == 1 else f"{queued} queued messages")
    tasks = [" ".join(str(task).split())[:80] for task in state.get("tasks") or []]
    if tasks:
        shown = ", ".join(tasks[:5]) + (f" and {len(tasks) - 5} more" if len(tasks) > 5 else "")
        parts.append(f"1 background task: {shown}" if len(tasks) == 1
                     else f"{len(tasks)} background tasks: {shown}")
    if state.get("wake"):
        parts.append("a wake-up due within a minute")
    if not parts:
        return " Nothing else holds it now."
    minutes = max(1, round(IDLE_TIMEOUT_S / 60))
    return (f" Held by {'; '.join(parts)}. Stop them or let them end: the move waits at most "
            f"{minutes} minutes, then it is cancelled.")


def _check_cancelling(session_id: str) -> None:
    if session_id in _cancelling:
        raise ValueError("A move is being cancelled. Wait for its outcome before queuing another.")


def _queue_owner(session_id: str, pending: PendingHandoff) -> None:
    with _state_lock:
        _check_cancelling(session_id)
        current = _active(session_id)
        if current is not None:
            raise ValueError(f"A move to {current.label} is already queued. Cancel it first.")
        _save(session_id, pending)
        _pending[session_id] = pending


def pending_for(session_id: str) -> Optional[PendingHandoff]:
    return _pending.get(session_id) or _waiting.get(session_id) or _moving.get(session_id)


def _active(session_id: str) -> Optional[PendingHandoff]:
    pending = pending_for(session_id)
    return pending if pending is not None and not pending.cancelled else None


# ---------------------------------------------------------------------------
# Held messages
# ---------------------------------------------------------------------------

def holds(session_id: str) -> bool:
    """Whether the owner's new messages to ``session_id`` wait for a queued move.

    A cancelled move holds too until its held messages are released here
    (``_release_here_sync`` or ``_end_here_sync`` ends it), so a newer message never runs before them.
    """
    pending = pending_for(session_id)
    return bool(pending and pending.holding)


@contextmanager
def commit_holding(session_id: str, target_id: str):
    """Close an exported agent-resume queue with the ownership transaction.

    A human either enters its counted held list before commit, or observes
    holding=False and the committed new owner. A failed commit leaves holding
    unchanged. Owner moves/legacy resumes retain their finalize-based barrier.
    """
    from app.db import session_moves

    with _hold_lock:
        pending = pending_for(session_id)
        exported = False
        if pending and pending.by == "agent" and pending.target_id == target_id:
            row = session_moves.get(session_id) or {}
            exported = (row.get("resume_exported") and row.get("target_id") == target_id
                        and row.get("handoff_id") == pending.handoff_id)
        yield  # The caller's database transaction commits before we continue.
        if exported:
            pending.holding = False


def moving(session_id: str) -> bool:
    """Whether the move of ``session_id`` is under way (begin may have sent its wakes)."""
    return session_id in _moving


def hold(session_id: str, source: str, submit: Dict[str, Any]) -> Optional[str]:
    """Hold an owner's message while a move waits. Returns its queue id, or None.

    ``submit`` is the keyword arguments of ``turn_manager._submit_blocking``;
    they are replayed as they are, here or on the new worker.
    """
    if source not in HOLD_SOURCES or getattr(_releasing, "session", None) == session_id:
        return None
    from app.core.turn_manager import VOICE_DELEGATION

    if (submit.get("payload") or {}).get(VOICE_DELEGATION):
        return None
    from app.db import session_moves

    # Checked only under the lock: a cancel releasing the held messages holds
    # it, so this message is held before the release or sent after it.
    with _hold_lock:
        if not holds(session_id):
            return None
        # A retry whose first acknowledgement was lost (a forwarded message
        # resent with its command id) finds the held copy too, not just turns
        # already admitted to the DB: it is held once.
        if submit.get("command_id"):
            existing = next((entry for entry in held_view(session_id)
                             if entry.get("command_id") == submit["command_id"]), None)
            if existing:
                return existing["id"]
        held_id = HELD_PREFIX + uuid.uuid4().hex
        entry = {"id": held_id, "source": source, "held_at": time.time(),
                 **{key: value for key, value in submit.items() if value is not None}}
        from app.core import message_admission

        # Hold/release keeps its established lock order. The cancellation fence
        # covers only this durable write, not the call that acquired _hold_lock.
        with message_admission.submission(session_id, source, submit.get("command_id")):
            try:
                if not session_moves.append_held(session_id, json.loads(json.dumps(entry, default=str))):
                    return None
            except Exception:  # noqa: BLE001 — never lose the message: send it normally
                logger.warning("Could not hold a message for the queued move of %s", session_id, exc_info=True)
                return None
    return held_id


def held_view(session_id: str) -> List[Dict[str, Any]]:
    """The held messages of ``session_id``, oldest first (queue chips)."""
    if pending_for(session_id) is None:
        return []
    from app.db import session_moves

    row = session_moves.get(session_id)
    return list((row or {}).get("held") or [])


def drop_held(session_id: str, held_id: str) -> bool:
    """Remove one held message (its queue chip's x)."""
    from app.db import session_moves

    with _hold_lock:
        return session_moves.remove_held(session_id, held_id)


# ``person_entered`` is the held message's own admission, replayed unchanged.
_SUBMIT_KEYS = ("prompt", "profile_id", "project_id", "worktree_id", "overrides",
                "explicit_permission", "payload", "command_id", "person_entered")


Released = Tuple[int, List[Dict[str, Any]]]


def _held_caller(entry: Dict[str, Any]) -> Optional[str]:
    """Who sent a held message: the stamp ``turn_manager`` put on it before it
    was held (#641). Re-sent here or on the new worker, the message keeps its
    caller, so the owner's own message keeps the owner's tools there and a
    preview or unknown one stays restricted. None (stamped unknown) otherwise.
    """
    from app.core.session_modes import turn_caller

    return turn_caller(entry.get("overrides"))


def _submit_here(session_id: str, held: List[Dict[str, Any]]) -> Released:
    """Queue ``held`` here as one unit: a move queued while they are sent
    (by the turn of the first) never holds the rest (``hold``). Returns how
    many were sent and the ones refused."""
    from app.core import turn_manager

    sent = 0
    unsent: List[Dict[str, Any]] = []
    _releasing.session = session_id
    try:
        for entry in held:
            try:
                turn_manager.submit(session_id, str(entry.get("source") or "user"), no_kick=True,
                                    caller=_held_caller(entry),
                                    **{key: entry[key] for key in _SUBMIT_KEYS if key in entry})
                sent += 1
            except Exception:  # noqa: BLE001 — one refused message must not stop the rest
                logger.warning("Could not send a held message of %s here", session_id, exc_info=True)
                unsent.append(entry)
    finally:
        _releasing.session = None
    return sent, unsent


def _release_here_sync(session_id: str, pending: Optional[PendingHandoff]) -> Released:
    """Stop holding and send the held messages here, in order."""
    from app.db import session_moves

    with _hold_lock:
        if pending is not None:
            pending.holding = False
        row = session_moves.take(session_id)
        return _submit_here(session_id, list((row or {}).get("held") or []))


def _quoted(entries: List[Dict[str, Any]]) -> str:
    """The messages' texts for the chat: “first”, “second”."""
    texts = []
    for entry in entries:
        text = " ".join(str(entry.get("prompt") or "").split())
        texts.append("“" + (text[:200] + "…" if len(text) > 200 else text) + "”")
    return ", ".join(texts)


def _messages(count: int) -> str:
    return "1 of your messages" if count == 1 else f"{count} of your messages"


async def _notify(session_id: str, entries: List[Dict[str, Any]], message: str) -> None:
    """Tell the owner outside the chat too: a chat on another worker or an archived one."""
    try:
        from app.services.notification_service import emit_notification

        user = next((str((entry.get("payload") or {}).get("api_user_id"))
                     for entry in entries if (entry.get("payload") or {}).get("api_user_id")), "admin")
        await emit_notification(user, severity="warning", title="Messages not sent", message=message,
                                category="handoff_held_failed", session_id=session_id)
    except Exception:  # noqa: BLE001 — the chat row is the main report
        logger.warning("Could not notify about unsent messages of %s", session_id, exc_info=True)


async def _report_unsent_here(session_id: str, unsent: List[Dict[str, Any]],
                              handoff_id: Optional[str] = None) -> None:
    """Name the held messages this worker refused too (an archived chat)."""
    if not unsent:
        return
    from app.core import archive_guard

    archived = await asyncio.to_thread(archive_guard.is_archived, session_id)
    reason = " because this chat is archived" if archived else ""
    content = f"Could not send {_messages(len(unsent))} here{reason}: {_quoted(unsent)}. Send them again."
    await _record(session_id, content, {"handoff_id": handoff_id, "status": "held_failed", "count": len(unsent),
                                        "messages": [str(entry.get("prompt") or "") for entry in unsent],
                                        "reason": "archived" if reason else "refused"})
    await _notify(session_id, unsent, content)


async def _queue_changed(session_id: str) -> None:
    from app.core.session_runtime import _broadcast_queue_after_start

    await _broadcast_queue_after_start(session_id)


def _resend_safe(target_id: str) -> bool:
    """Whether ``target_id`` drops a repeated held message (``move_wakes`` 1+)."""
    from app.network.handoff import carries_wakes

    try:
        return carries_wakes(target_id)
    except Exception:  # noqa: BLE001 — unknown: never send twice
        return False


def _held_command_id(entry: Dict[str, Any]) -> str:
    """The id a held message travels with; the new worker drops a repeat of it."""
    return str(entry.get("command_id") or entry.get("id") or "")


def _first_held(session_id: str, skip: Iterable[str] = ()) -> Optional[Dict[str, Any]]:
    """The oldest held message whose id is not in ``skip``."""
    from app.db import session_moves

    skipped = set(skip)
    held = (session_moves.get(session_id) or {}).get("held") or []
    return next((entry for entry in held
                 if not (isinstance(entry, dict) and str(entry.get("id") or "") in skipped)), None)


def _delivered(session_id: str, entry: Dict[str, Any]) -> None:
    from app.db import session_moves

    with _hold_lock:
        session_moves.remove_held(session_id, str(entry.get("id") or ""))


def _set_attempted(session_id: str, entry: Dict[str, Any], attempted: bool) -> bool:
    """Record whether a send of ``entry`` may have reached the new worker.
    False when it is no longer held (the owner removed it)."""
    from app.db import session_moves

    with _hold_lock:
        stored = session_moves.mark_held(session_id, str(entry.get("id") or ""), ATTEMPTED_KEY, attempted)
    if not attempted:
        entry.pop(ATTEMPTED_KEY, None)
    elif stored:
        entry[ATTEMPTED_KEY] = True
    return stored


async def _arrived(session_id: str, target_id: str, command_ids: List[str]) -> Tuple[Set[str], bool]:
    """Ask ``target_id`` which of ``command_ids`` it has for ``session_id``.

    Returns ``(present, older)``. ``present`` is what it confirmed (a turn with
    that id, or a message it holds for its own move). ``older`` is True when it
    refused the question: a version without ``held-status``, or a worker that
    no longer runs the chat. Unreachable or unanswered: nothing confirmed.
    """
    from app.network import control

    present: Set[str] = set()
    for start in range(0, len(command_ids), HELD_STATUS_BATCH):
        batch = command_ids[start:start + HELD_STATUS_BATCH]
        try:
            result = await control.call(target_id, "session-move", {
                "session_id": session_id, "op": "held-status", "command_ids": batch})
        except control.ControlRefused:
            logger.info("%s cannot say which messages of %s it has", target_id, session_id, exc_info=True)
            return present, True
        except Exception:  # noqa: BLE001 — a read: unreachable or unanswered confirms nothing
            logger.warning("Could not ask %s which messages of %s it has", target_id, session_id, exc_info=True)
            return present, False
        answer = result.get("present") if isinstance(result, dict) else None
        if isinstance(answer, list):
            present.update(value for value in answer if isinstance(value, str) and value in batch)
    return present, False


def _held_present(session_id: str, command_ids: Any) -> List[str]:
    """New owner: which of ``command_ids`` it has for ``session_id`` (``held-status``).

    The rule the forwarded-turn handler drops a repeat by (a turn with that
    ``command_id``), plus a message held here for this worker's own move.
    """
    if (not isinstance(command_ids, list) or len(command_ids) > HELD_STATUS_BATCH
            or any(not isinstance(value, str) or not 0 < len(value) <= 200 for value in command_ids)):
        raise ValueError("Invalid held-status question")
    from app.db import session_moves, turns

    held = {_held_command_id(entry) for entry in (session_moves.get(session_id) or {}).get("held") or []
            if isinstance(entry, dict)}
    return [value for value in dict.fromkeys(command_ids)
            if value in held or turns.get_turn_by_command(session_id, value) is not None]


def _take_rest(session_id: str) -> List[Dict[str, Any]]:
    from app.db import session_moves

    with _hold_lock:
        row = session_moves.take(session_id)
    return list((row or {}).get("held") or [])


def _label(device_id: str, fallback: str = "") -> str:
    from app.network import runners

    try:
        row = runners.find(device_id) or {}
    except Exception:  # noqa: BLE001 — a label only
        row = {}
    return str(row.get("device_name") or fallback or "the other worker")


async def _tell(session_id: str, owner: str, content: str, data: Dict[str, Any]) -> bool:
    """Record a hand-off row in the chat on ``owner``, which now runs it.

    Rows recorded here would not reach that chat. When the owner cannot take
    the row (offline, or a version without the ``note`` operation) it is
    recorded here. Returns whether the owner took it.
    """
    from app.network import control

    try:
        await control.call(owner, "session-move",
                           {"session_id": session_id, "op": "note", "content": content, "data": data})
        return True
    except Exception:  # noqa: BLE001 — recorded here instead
        logger.info("Could not record the hand-off row of %s on %s; recording it here",
                    session_id, owner, exc_info=True)
    await _record(session_id, content, data)
    return False


def _self_label() -> str:
    from app.network import engine

    try:
        ctx = engine.context()
    except Exception:  # noqa: BLE001 — a label only
        ctx = None
    fallback = "the previous worker"
    return _label(ctx.device_id, fallback) if ctx is not None else fallback


def resume_plan(session_id: str, pending: PendingHandoff, owner: str) -> Optional[str]:
    """Whether the move of ``session_id`` to ``owner`` resumes the chat there (#2012).

    ``None``: no resume is due (an ordinary owner's move, a cancelled one, or a
    chat the owner stopped). ``"send"``: one resume turn follows the held
    messages. ``"question"``: a detached blocking card waits for its answer,
    which carries the hand-off note. ``"unsupported"`` / ``"unknown"``: due, but ``owner`` runs an
    older version (or has not reported its capabilities), so the chat stays
    idle there as before and the outcome says so. Sync (capability lookup).
    """
    if pending.cancelled:
        return None
    from app.db import interactions

    # Pending cards own the next input. A target-confirmed resolution still
    # owns the continuation even if it mirrors back before the move reply.
    # A source-side answer/cancel before commit did not carry the new note.
    if interactions.has_detached_handoff_question(session_id, pending.handoff_id):
        return "question"
    if pending.by != "agent":
        return None
    from app.core.task_registry import task_registry

    if task_registry.is_user_stopped(session_id):
        return None
    from app.network.handoff import resume_carry

    try:
        carry = resume_carry(owner)
    except Exception:  # noqa: BLE001 — unknown: never risk a second turn
        logger.warning("Could not read the capabilities of %s", owner, exc_info=True)
        carry = None
    if carry is None:
        return "unknown"
    return "send" if carry else "unsupported"


def _handoff_context(pending: PendingHandoff, label: str) -> str:
    reason = ", as you requested with HandOffSession." if pending.by == "agent" else " at the owner's request."
    from fluid.context.time_awareness import absolute_time
    from datetime import datetime, timezone

    prompt = (f"[hand-off] Moved from {_self_label()} to {label}{reason} "
              f"At {absolute_time(datetime.now(timezone.utc), 'UTC')}.")
    if pending.note:
        prompt += f" Your hand-off note: {pending.note}"
    return prompt


def _resume_turn(session_id: str, pending: PendingHandoff, label: str) -> Dict[str, Any]:
    """The turn that resumes an agent's hand-off on ``label`` (``control.submit_turn`` kwargs).

    A server-originated ``wakeup`` turn: it neither lifts a Stop nor counts as
    the owner's message. It runs under the chat's own agent and binding, in an
    API key's chat those of whoever asked for the move. Sync (DB).
    """
    from app.core import turn_scheduler
    from app.core.api_user_scope import OWNER_ASKED_KEY
    from app.db import database

    session = database.get_session(session_id) or {}
    source = _self_label()
    prompt = _handoff_context(pending, label)
    # Judge "done" against the request, not the last message: an earlier
    # wording let a pre-move summary read as finished work, and the next
    # turn stopped early or redid steps already done.
    prompt += (" Your whole conversation moved with you: carry on from your last step. Processes, "
               "servers and browser sessions on the old worker did not move, so check the current "
               "state (git status and log in a checkout) before relying on it. Judge what is left "
               "against the owner's request, not your last message. Do not redo finished steps or "
               "invent new work; if nothing is left, say so in one line.")
    return {"prompt": prompt, "source": "wakeup",
            **turn_scheduler.follow_up_run(session, pending.owner_asked is True),
            "project_id": session.get("project_id"),
            "payload": {RESUME_PAYLOAD: {"from": source, "note": pending.note, "handoff_id": pending.handoff_id},
                        **({OWNER_ASKED_KEY: True} if pending.owner_asked else {})},
            "command_id": RESUME_COMMAND_PREFIX + pending.handoff_id}


def is_resume_turn(payload: Any) -> bool:
    return isinstance(payload, dict) and bool(payload.get(RESUME_PAYLOAD))


def drop_resume(session_id: str, payload: Any) -> bool:
    """New owner: whether a forwarded resume turn is dropped (the chat is stopped here)."""
    if not is_resume_turn(payload):
        return False
    from app.core.task_registry import task_registry

    return task_registry.is_user_stopped(session_id)


async def deliver_held(session_id: str, target_id: str, label: str,
                       resume: Optional[Dict[str, Any]] = None) -> None:
    """Send the held messages of ``session_id``, oldest first, to ``target_id``.

    ``target_id`` owns the chat now. Each message stays in the
    ``session_moves`` row until the new worker has it, so a crash or restart
    here resends the rest (``resume_queued``). It travels with a stable
    ``command_id``: a worker that has the move protocol (``move_wakes``)
    drops a repeat, so a send whose reply was lost is retried. An older worker
    gets each message once; one whose reply was lost is named in the chat as
    unconfirmed instead of being sent twice. A refusal, or no answer within
    FORWARD_WINDOW_S, ends the delivery and the chat names what was not sent.

    ``resume`` (``_resume_turn``) is sent last, once every held message is
    there, with the same retries; the row is kept until then, so a restart
    resends it and the new worker drops the repeat.
    """
    if session_id in _delivering:
        return
    _delivering.add(session_id)
    try:
        await _deliver(session_id, target_id, label, resume)
    except Exception:  # noqa: BLE001 — the rest stay stored; the next boot resends them
        logger.warning("Could not send the held messages of %s to %s", session_id, target_id, exc_info=True)
    finally:
        _delivering.discard(session_id)


def _waited(deadline: float, delay: float) -> Optional[str]:
    """The reason to give up when retrying after ``delay`` would pass ``deadline``."""
    if time.time() + delay <= deadline:
        return None
    minutes = max(1, round(FORWARD_WINDOW_S / 60))
    return f" (it did not answer for {minutes} minute{'' if minutes == 1 else 's'})"


async def _send_resume(session_id: str, target_id: str, resume: Dict[str, Any],
                       deadline: float, handoff_id: Optional[str]) -> Tuple[str, bool]:
    """Send the resume turn to ``target_id``.

    Returns ``(reason, unconfirmed)``: why it was not sent ("" when it was),
    and whether it may have arrived all the same (a send went unanswered and
    ``target_id`` could not confirm its id; an older worker that cannot be
    asked keeps the plain reason). Only a worker that drops a repeated
    ``command_id`` gets one (``resume_plan``), so a send whose reply was lost
    is retried with the same id. That a send may have arrived is stored in
    the move row before each send (``resume_attempted``), and cleared only
    when nothing could have arrived, so it outlives a restart here.
    """
    from app.db import session_moves
    from app.network import control

    def attempted(value: bool) -> Any:
        return asyncio.to_thread(session_moves.set_resume_attempted, session_id, str(handoff_id or ""), value)

    row = await asyncio.to_thread(session_moves.get, session_id)
    maybe = bool((row or {}).get("resume_attempted"))
    delay = FORWARD_RETRY_S
    while True:
        prior = maybe
        if not prior:
            await attempted(True)
        try:
            await control.submit_turn(target_id, session_id, **resume)
            return "", False
        except control.ControlRefused as exc:
            if not prior:
                await attempted(False)
            reason = f" ({exc})" if str(exc) else ""
            break
        except control.MaybeApplied:
            maybe = True
            logger.warning("No answer to the hand-off resume of %s from %s", session_id, target_id,
                           exc_info=True)
        except control.RunnerUnreachable:
            # Nothing reached the new worker: retried.
            if not prior:
                await attempted(False)
            logger.warning("Could not send the hand-off resume of %s to %s", session_id, target_id,
                           exc_info=True)
        except Exception:  # noqa: BLE001 — unknown whether it left: retried, never called not sent
            maybe = True
            logger.warning("Could not send the hand-off resume of %s to %s", session_id, target_id,
                           exc_info=True)
        waited = _waited(deadline, delay)
        if waited is not None:
            reason = waited
            break
        await asyncio.sleep(delay)
        delay = min(delay * 2, FORWARD_RETRY_MAX_S)
    if not maybe:
        return reason, False
    command_id = str(resume.get("command_id") or "")
    present, older = await _arrived(session_id, target_id, [command_id])
    if command_id in present:
        return "", False
    return reason, not older


class _SourceRevoked(Exception):
    pass


def _check_source_membership():
    from app.network import engine, membership

    ctx = engine.context()
    member = ctx.member(ctx.device_id) if ctx else None
    if member is not None and member.status == membership.STATUS_REVOKED:
        raise _SourceRevoked


async def _report_revoked_source(session_id, label):
    from app.db import session_moves

    row = await asyncio.to_thread(session_moves.get, session_id)
    entries = (row or {}).get("held") or []
    content = (f"Delivery to {label} stopped because this worker was revoked. "
               f"Your held messages remain saved on this worker: {_quoted(entries)}. "
               "Check the destination before sending them again.")
    await _record(session_id, content, {"handoff_id": (row or {}).get("handoff_id"),
                                       "status": "held_failed", "reason": "source_revoked",
                                       "worker": label, "messages": [entry.get("prompt") or "" for entry in entries]})
    await _notify(session_id, entries, content)


async def _finalize_moved_wakes(session_id: str, target_id: str, *, release: bool) -> None:
    from app.network import control
    from app.db import session_moves
    from app.db.base import parse_jsonb

    # Keep the durable human-message evidence until the receiver finalizes its
    # dormant wakes. A lost reply is safe to retry; source boot resumes the row.
    delay = FORWARD_RETRY_S
    while True:
        await asyncio.to_thread(_check_source_membership)
        row = await asyncio.to_thread(session_moves.get, session_id)
        if not row or not row.get("wake_token"):
            break
        try:
            # The token belongs to this transfer's recorded destination, not
            # whichever owner a later replicated session row happens to name.
            result = await control.call(row["target_id"], "handoff", {
                "session_id": session_id, "phase": "finalize-wakes",
                "token": row["wake_token"], "superseded": bool(row.get("wakes_superseded")), "release": release,
                "superseded_by": parse_jsonb(row.get("superseded_by")),
            })
            if result.get("finalized" if release else "accepted"):
                break
        except Exception:  # noqa: BLE001 — keep the evidence and retry, never arm early
            logger.warning("Could not finalize moved wakes of %s on %s", session_id, target_id, exc_info=True)
        await asyncio.sleep(delay)
        delay = min(delay * 2, FORWARD_RETRY_MAX_S)


async def _deliver(session_id: str, target_id: str, label: str,
                   resume: Optional[Dict[str, Any]] = None) -> None:
    try:
        await _deliver_active(session_id, target_id, label, resume)
    except _SourceRevoked:
        await _report_revoked_source(session_id, label)


async def _deliver_active(session_id: str, target_id: str, label: str,
                          resume: Optional[Dict[str, Any]] = None) -> None:
    from app.network import control
    from app.db import session_moves

    row = await asyncio.to_thread(session_moves.get, session_id)
    handoff_id = (row or {}).get("handoff_id")
    # Also repairs the receiver's ownership if its commit reply was lost.
    await _finalize_moved_wakes(session_id, target_id, release=False)
    resend_safe = await asyncio.to_thread(_resend_safe, target_id)
    deadline = time.time() + FORWARD_WINDOW_S
    delay = FORWARD_RETRY_S
    # Marked messages an older worker may have that are not sent again. They
    # stay held, marked, until the end names them, so another restart here
    # meanwhile still knows them.
    skipped: Set[str] = set()
    reason = ""
    while True:
        await asyncio.to_thread(_check_source_membership)
        entry = await asyncio.to_thread(_first_held, session_id, skipped)
        if entry is None:
            break
        prior = bool(entry.get(ATTEMPTED_KEY))
        if prior and not resend_safe:
            # A send before a restart here may have arrived, and an older
            # worker cannot drop a repeat.
            skipped.add(str(entry.get("id") or ""))
            continue
        # Marked before the send and cleared only when nothing can have
        # arrived, so a restart while its answer is outstanding still knows.
        if not prior and not await asyncio.to_thread(_set_attempted, session_id, entry, True):
            continue  # the owner removed it meanwhile
        try:
            await control.submit_turn(
                target_id, session_id, prompt=str(entry.get("prompt") or ""),
                source=str(entry.get("source") or "user"), profile_id=entry.get("profile_id"),
                project_id=entry.get("project_id"), overrides=entry.get("overrides"),
                payload=entry.get("payload"), owner_send=bool(entry.get("explicit_permission")),
                person_entered=entry.get("person_entered") is True,
                command_id=_held_command_id(entry), caller=_held_caller(entry))
        except control.ControlRefused as exc:
            if not prior:
                await asyncio.to_thread(_set_attempted, session_id, entry, False)
            reason = f" ({exc})" if str(exc) else ""
            break
        except control.MaybeApplied:
            logger.warning("No answer to held message of %s from %s", session_id, target_id, exc_info=True)
            if not resend_safe:
                # It may have arrived and an older worker cannot drop a repeat.
                skipped.add(str(entry.get("id") or ""))
                continue
        except control.RunnerUnreachable:
            # Nothing reached the new worker: retried.
            if not prior:
                await asyncio.to_thread(_set_attempted, session_id, entry, False)
            logger.warning("Could not send held message of %s to %s", session_id, target_id, exc_info=True)
        except Exception:  # noqa: BLE001 — unknown whether it left: the mark stays, retried
            logger.warning("Could not send held message of %s to %s", session_id, target_id, exc_info=True)
        else:
            await asyncio.to_thread(_delivered, session_id, entry)
            delay = FORWARD_RETRY_S
            continue
        waited = _waited(deadline, delay)
        if waited is not None:
            reason = waited
            break
        await asyncio.sleep(delay)
        delay = min(delay * 2, FORWARD_RETRY_MAX_S)
    # Out of time or refused: a message whose send went unanswered may be
    # there. Ask by id; one it has was delivered.
    older = not resend_safe
    left = ((await asyncio.to_thread(session_moves.get, session_id)) or {}).get("held") or []
    attempted = [entry for entry in left if isinstance(entry, dict) and entry.get(ATTEMPTED_KEY)]
    if attempted:
        present, refused = await _arrived(session_id, target_id, [_held_command_id(entry) for entry in attempted])
        older = older or refused
        for entry in attempted:
            if _held_command_id(entry) in present:
                await asyncio.to_thread(_delivered, session_id, entry)
    # Publish only after human delivery: preserved held-peer wakes cannot run
    # ahead of the person's newer instruction either.
    await _finalize_moved_wakes(session_id, target_id, release=True)
    resume_reason: Optional[str] = None
    resume_unconfirmed = False
    if resume is not None and await asyncio.to_thread(_first_held, session_id) is None:
        # Every held message is there: the resume runs after them. The row
        # stays until it is sent, so a restart resends it (dropped there).
        resume_reason, resume_unconfirmed = await _send_resume(session_id, target_id, resume, deadline,
                                                               handoff_id)
    rest = await asyncio.to_thread(_take_rest, session_id)
    unsent = [entry for entry in rest if not entry.get(ATTEMPTED_KEY)]
    unconfirmed = [entry for entry in rest if entry.get(ATTEMPTED_KEY)]
    if resume_unconfirmed:
        await _tell(session_id, target_id,
                    f"{label} did not confirm that this chat continued there{resume_reason}. "
                    "It may already be running; check there before sending a message.",
                    {"handoff_id": handoff_id, "status": "resume_failed", "worker": label,
                     "reason": str(resume_reason).strip(" ()"), "unconfirmed": 1})
    elif resume_reason:
        await _tell(session_id, target_id,
                    f"Could not continue this chat on {label}{resume_reason}. Send a message there to continue.",
                    {"handoff_id": handoff_id, "status": "resume_failed", "worker": label, "reason": resume_reason.strip(" ()")})
    parts = []
    if unsent:
        parts.append(f"Could not send {_messages(len(unsent))} to {label}{reason}: {_quoted(unsent)}. "
                     "Send them again there.")
    if unconfirmed:
        if older:
            check = "Check there before sending them again."
        elif len(unconfirmed) == 1:
            check = "It may already have arrived; check there before sending it again."
        else:
            check = "They may already have arrived; check there before sending them again."
        parts.append(f"{label} did not confirm {_messages(len(unconfirmed))}: {_quoted(unconfirmed)}. {check}")
    if not parts:
        return
    if resume is not None and resume_reason is None:
        parts.append("This chat was not resumed there.")
    content = " ".join(parts)
    told = await _tell(session_id, target_id, content, {
        "handoff_id": handoff_id, "status": "held_failed", "worker": label, "count": len(unsent), "unconfirmed": len(unconfirmed),
        "messages": [str(entry.get("prompt") or "") for entry in unsent + unconfirmed]})
    if not told:
        await _notify(session_id, unsent + unconfirmed, content)


def _spawn(coro) -> None:
    task = asyncio.get_running_loop().create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


# ---------------------------------------------------------------------------
# Busy and waiting
# ---------------------------------------------------------------------------

def cancel(session_id: str) -> bool:
    """Cancel a queued hand-off; held messages are sent here. Sync.

    A move already under way is not cancelled. The caller kicks the turn
    scheduler so released messages start.
    """
    return _cancel_counting(session_id) is not None


async def _record(session_id: str, content: str, data: Dict[str, Any]) -> None:
    try:
        from app.core.turn_recorder import record_drained_event

        await record_drained_event(session_id, {"type": "system", "subtype": SUBTYPE,
                                                "content": content, "data": {**data, "content": content}})
    except Exception:  # noqa: BLE001 — the row is a report
        logger.warning("Could not record hand-off row for %s", session_id, exc_info=True)


def busy_state(session_id: str) -> Dict[str, Any]:
    """What keeps ``session_id`` from moving now.

    ``{"running", "tasks", "queued", "wake"}``: ``running`` is a live turn or
    one waiting in the turn queue; ``tasks`` names its running background
    tasks (subagents, Monitors, background shells) and a media generation that
    will still come to the chat by itself; ``queued`` counts the
    turns waiting in the queue (they run before the move); ``wake`` is True
    when a scheduled wake-up is due within WAKE_SOON_S (overdue wakes must
    still have a live timer here). Wake diagnostics add ``wake_due_at``,
    ``wake_overdue`` and ``wake_armed`` when a wake holds the move. The handoff's
    own idle gate refuses a move while any turn runs or is queued.
    """
    from app.core import streaming_status
    from app.core.task_registry import task_registry
    from app.db import turns as turns_db
    from app.db import wakeups

    from app.db import generation_jobs
    from app.db.base import get_db
    from app.network.handoff import _live_tasks, task_subject

    tasks = [task_subject(task.get("subject") or task.get("agent")) or "Background task"
             for task in task_registry.get_active(session_id)]
    with get_db() as conn:
        if not tasks:
            # Match the transfer's idle gate: pending local launches and durable
            # remote tasks are work too, even when get_active's running-only view
            # is empty (notably after a restart). Wait rather than start and fail.
            tasks = _live_tasks(conn.cursor(), session_id)
        # Not one the person has to ask for: their message would be held here
        # until the move, so that move is refused at once and says so.
        if generation_jobs.holding(conn.cursor(), session_id)[0] in ("running", "coming"):
            tasks = [*tasks, "A media generation"]
    try:
        # One SELECT over queued/running/interrupting/draining, so a turn
        # flipping from queued to running is never missed between two reads.
        unsettled = bool(turns_db.session_has_unsettled_turns(session_id))
        queued = len(turns_db.get_queued_turns(session_id)) if unsettled else 0
    except Exception:
        logger.warning("Could not read the turn queue for %s", session_id, exc_info=True)
        unsettled, queued = False, 0
    wake_state = {"wake": False}
    try:
        from app.core import wakeup_service

        now = time.time()
        due = []
        for row in wakeups.get_session_wakeups(session_id):
            fire_at = float(row.get("fire_at") or 0)
            armed = wakeup_service.is_armed(row["id"])
            # A durable-first crash can leave an overdue row without a timer.
            # It is not executing here: carry it through the normal transfer
            # for the receiver to re-arm instead of waiting until expiry (or
            # until an owner's message happens to supersede it).
            if fire_at <= now + WAKE_SOON_S and (fire_at > now or armed):
                due.append((fire_at, armed))
        if due:
            fire_at, armed = min(due)
            wake_state = {"wake": True, "wake_due_at": fire_at,
                          "wake_overdue": fire_at <= now, "wake_armed": armed}
    except Exception:
        logger.warning("Could not read the wake-ups of %s", session_id, exc_info=True)
    running = unsettled or bool(streaming_status.has_active_run(session_id))
    return {"running": running, "tasks": tasks, "queued": queued, **wake_state}


def _is_busy(state: Dict[str, Any]) -> bool:
    return bool(state["running"] or state["tasks"] or state.get("wake"))


def _busy(session_id: str) -> bool:
    return _is_busy(busy_state(session_id))


def _busy_words(state: Dict[str, Any]) -> str:
    """``state`` in plain words: "the turn, 2 queued messages and Build"."""
    parts: List[str] = []
    queued = int(state.get("queued") or 0)
    if state.get("running") and not queued:
        parts.append("the turn")
    elif queued:
        parts.append("the turn and 1 queued message" if queued == 1 else f"the turn and {queued} queued messages")
    parts.extend(state.get("tasks") or [])
    if state.get("wake"):
        parts.append("a scheduled wake-up")
    if not parts:
        return ""
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def _detach_question_rows(session_id: str, rows: List[Dict[str, Any]],
                          turn_id: Optional[str] = None, *, handoff_context: str = "",
                          handoff_id: Optional[str] = None,
                          target_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Cancel callbacks and save replacement cards in ONE transaction.

    No question can disappear if the process stops between detaching the turn
    and transferring it. An answer which won the race is never replaced.
    """
    from app.db.base import get_db
    from app.db import interactions, turns
    from app.network.handoff import open_prompt, _has_live_tasks

    replacements = []
    with get_db() as conn:
        cur = conn.cursor()
        # Share turn admission's lock: a queued turn or a later approval must
        # not be swept into this question-only snapshot.
        cur.execute("SELECT id FROM sessions WHERE id=%s FOR UPDATE", (session_id,))
        cur.fetchone()
        if open_prompt(cur, session_id, allow_questions=True) or _has_live_tasks(cur, session_id):
            return []
        cur.execute("SELECT 1 FROM turns WHERE session_id=%s AND state='queued' LIMIT 1", (session_id,))
        if cur.fetchone():
            return []
        if turn_id:
            cur.execute("SELECT state FROM turns WHERE id=%s AND session_id=%s FOR UPDATE", (turn_id, session_id))
            turn = cur.fetchone()
            if not turn or turn["state"] != "running":
                return []
        for row in rows:
            if not interactions.cancel_interaction(row["id"], _conn=conn):
                continue
            request_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "handoff-question:" + row["id"]))
            payload = {"request_id": request_id, "tool_use_id": request_id,
                       "questions": row["payload"]["questions"], "nonblocking": True,
                       "handoff_detached": True, "handoff_context": handoff_context,
                       "handoff_id": handoff_id, "handoff_turn_id": turn_id,
                       "handoff_target_id": target_id}
            iid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"question:{session_id}:{request_id}"))
            cur.execute("INSERT INTO pending_interactions (id,session_id,kind,payload,state) "
                        "VALUES (%s,%s,'question',%s,'pending') ON CONFLICT (id) DO NOTHING",
                        (iid, session_id, json.dumps(payload)))
            replacements.append({"old": row, "payload": payload})
        if replacements and turn_id:
            # Fence turn admission/steering in this transaction. The live
            # provider still needs interrupting before we notify its callback.
            turns.interrupt_turn(session_id, "stop", turn_id=turn_id,
                                 source="session_handoff", _conn=conn)
    return replacements


class QuestionMoveUnsupported(ValueError):
    """A known older receiver cannot keep an unanswered question."""


async def _prepare_questions(session_id: str, state: Dict[str, Any], pending: PendingHandoff) -> bool:
    """Retry transient preparation failures without dropping a queued move.

    Cancellation still propagates. Only a deliberate mixed-version refusal
    ends the move; committed replacement cards survive all other failures.
    """
    try:
        return await _prepare_questions_once(session_id, state, pending)
    except QuestionMoveUnsupported:
        raise
    except Exception:  # noqa: BLE001 — retain the durable move and retry
        logger.warning("Could not prepare question cards for hand-off of %s; will retry",
                       session_id, exc_info=True)
        return False


async def _prepare_questions_once(session_id: str, state: Dict[str, Any], pending: PendingHandoff) -> bool:
    """Detach only a foreground question wait, never live tools/background work.

    CLI AskUserQuestion and Fluid AskUser with _nonblocking are already posted
    cards. Only Fluid AskUser without _nonblocking holds a callback to cancel
    and re-ask as a durable card whose answer queues a fresh turn.
    """
    if state["tasks"] or state.get("queued") or state.get("wake"):
        return True
    from app.db import interactions, turns
    from app.core import interaction_events, interaction_wait, session_runtime
    from app.core.user_question_handler import user_question_handler
    from app.network.handoff import question_carry

    rows = await asyncio.to_thread(interactions.get_pending_interactions, session_id)
    if not rows or await asyncio.to_thread(_open_prompt, session_id):
        return True
    carry = await asyncio.to_thread(question_carry, pending.target_id)
    if carry is None:
        return False  # Presence has not reported capabilities yet; keep waiting.
    if not carry:
        raise QuestionMoveUnsupported("Update the target worker before moving an unanswered question.")
    blocking = [r for r in rows if not r["payload"].get("nonblocking")]
    live = await asyncio.to_thread(turns.get_live_turn, session_id)
    runtime = session_runtime.get_live_runtime(session_id)
    if not blocking:
        # A transient failure after the detach transaction may have prevented
        # interrupt/notify. Retry those steps for the SAME captured turn only.
        if live and runtime and any(r["payload"].get("handoff_turn_id") == live["id"]
                                    and r["payload"].get("handoff_id") == pending.handoff_id for r in rows):
            await runtime.interrupt("stop", source="session_handoff")
            interaction_wait.notify_changed(session_id)
        return True
    if live:
        if runtime is None or not interaction_wait.has_waiters(session_id):
            return True
        # A question may be one member of a parallel tool batch. Only stop the
        # turn when every unreturned tool is one of the captured questions.
        from app.db import session_event_store
        from app.db.base import get_db, parse_jsonb

        def only_questions():
            with get_db() as conn:
                from app.core.user_question_handler import FLUID_QUESTION_TOOLS, questions_from_tool_input

                open_tools = {}
                for event in session_event_store.read(conn.cursor(), session_id, ("event_type", "payload"),
                                                      turn_id=live["id"], types=("tool.use", "tool.result")):
                    payload = parse_jsonb(event["payload"]) or {}
                    tool = payload.get("tool_use_id")
                    if event["event_type"] == "tool.use":
                        open_tools[tool] = payload
                    else:
                        open_tools.pop(tool, None)
                unmatched = list(blocking)
                for tool, payload in open_tools.items():
                    match = next((r for r in unmatched if r["payload"].get("tool_use_id") == tool), None)
                    if match is None and payload.get("name") in FLUID_QUESTION_TOOLS:
                        # Defensive compatibility: current Fluid always supplies
                        # a tool id and posts nonblocking cards. Older adapters
                        # may use request_id, with a rendered single-question
                        # schema rather than the tool.use event's raw questions.
                        questions = questions_from_tool_input(payload.get("input"))
                        shapes = [questions]
                        if len(questions) == 1:
                            from fluid.tools.builtins.ask_user import _render_message

                            shapes.append(questions_from_tool_input({
                                "question": _render_message(questions[0]), "schema": questions[0]}))
                        match = next((r for r in unmatched
                                      if r["payload"].get("tool_use_id") == r["payload"].get("request_id")
                                      and questions and r["payload"].get("questions") in shapes), None)
                    if match is None:
                        return False
                    unmatched.remove(match)
                return bool(open_tools)

        if not await asyncio.to_thread(only_questions):
            return True
    elif state["running"]:
        return True  # An active run without its question turn is not safe to stop.
    replacements = await asyncio.to_thread(_detach_question_rows, session_id, blocking,
                                          live["id"] if live else None,
                                          handoff_context=_handoff_context(pending, pending.label),
                                          handoff_id=pending.handoff_id, target_id=pending.target_id)
    if not replacements:
        return True
    # Interrupt the live provider BEFORE explicitly waking the cancelled
    # callback. A failed interrupt is retried from the durable replacement.
    if live:
        await runtime.interrupt("stop", source="session_handoff")
    interaction_wait.notify_changed(session_id)
    from app.core.sync_engine import sync_engine
    from app.db import database

    session = await asyncio.to_thread(database.get_session, session_id) or {}
    async def broadcast(event):
        await sync_engine.broadcast_user_question(session.get("api_user_id") or "admin", event)

    for replacement in replacements:
        old = replacement["old"]
        await interaction_events.emit_interaction_expired(
            session_id, old["id"], old["payload"].get("request_id"), "cancelled")
        payload = replacement["payload"]
        await user_question_handler.post_question(
            session_id=session_id, request_id=payload["request_id"], tool_use_id=payload["tool_use_id"],
            questions=payload["questions"], broadcast_func=broadcast)
    return True


async def _wait_idle(session_id: str, pending: PendingHandoff) -> bool:
    last_log = 0.0
    last_kick = None
    while time.time() < pending.expires_at:
        if pending.cancelled:
            return False
        state = await asyncio.to_thread(busy_state, session_id)
        now = time.monotonic()
        if state.get("queued") and (last_kick is None or now - last_kick >= 60):
            # Only repair a missed kick when admission could succeed. Repeated
            # kicks over live work create refusal logs and lease churn.
            from app.core import turn_manager
            from app.db import runs, turns as turns_db

            if (not await asyncio.to_thread(turns_db.get_live_turn, session_id)
                    and not await asyncio.to_thread(runs.get_active_run, session_id)):
                turn_manager._kick(session_id)
                last_kick = now
        prepared = await _prepare_questions(session_id, state, pending)
        if prepared and not await asyncio.to_thread(_busy, session_id):
            return True
        now = time.monotonic()
        if not last_log or now - last_log >= 60:
            wake_detail = ""
            if "wake_due_at" in state:
                wake_detail = (f" (wake due_at={state['wake_due_at']:.3f}, "
                               f"overdue={state['wake_overdue']}, timer={state['wake_armed']})")
            # Task subjects can be command lines: the log counts tasks instead.
            count = len(state.get("tasks") or [])
            logged = {**state, "tasks": [f"{count} background {'task' if count == 1 else 'tasks'}"] if count else []}
            logger.info("Hand-off waiting for session %s: %s%s", session_id,
                        _busy_words(logged) or "preparing question cards or target capabilities", wake_detail)
            last_log = now
        await asyncio.sleep(POLL_S)
    return False


def _open_prompt(session_id: str) -> bool:
    from app.db.base import get_db
    from app.network.handoff import open_prompt

    with get_db() as conn:
        return open_prompt(conn.cursor(), session_id, allow_questions=True)


def _sent_here(sent: int) -> str:
    if not sent:
        return ""
    return " Your message was sent here." if sent == 1 else f" Your {sent} messages were sent here."


def _noun(pending: PendingHandoff) -> str:
    return "Move" if pending.by == "owner" else "Hand-off"


async def _expire(session_id: str, pending: PendingHandoff) -> str:
    """The move waited IDLE_TIMEOUT_S: cancel it, say what still ran, release here."""
    state = await asyncio.to_thread(busy_state, session_id)
    still = _busy_words(state)
    still_text = f" Still running: {still}." if still else ""
    if state.get("tasks") and not state.get("running"):
        # Not every task has a working Stop (a background command does not):
        # name what to do without promising a stop that may not happen.
        still_text += " Let that work finish or stop it, then move again."
    minutes = max(1, round(IDLE_TIMEOUT_S / 60))
    reason = (f"{_noun(pending)} to {pending.label} cancelled: this chat was still busy after "
              f"{minutes} minutes.{still_text}")
    sent, unsent = await _end_here(session_id, pending, reason)
    outcome = reason + _sent_here(sent)
    await _record(session_id, outcome, {"handoff_id": pending.handoff_id, "status": "timeout", "worker": pending.label, "by": pending.by,
                                        "still": still})
    await _report_unsent_here(session_id, unsent, pending.handoff_id)
    return outcome


def _notice_wake(session_id: str, pending: PendingHandoff, reason: str) -> Optional[Dict[str, Any]]:
    """The ordinary persisted wake-up (``pending_wakeups``) that tells an agent
    its move ended here, or None: never for an owner's move, a cancelled one,
    or a stopped, archived or deleted chat. From its commit on the wake-up
    service owns it, like any wake: Stop, refused admission, delete, restart."""
    if pending.by != "agent" or pending.cancelled or pending.stop_seq is None:
        return None
    from app.core import archive_guard, turn_scheduler
    from app.core.config import settings
    from app.db import database

    if archive_guard.is_archived(session_id):
        return None
    session = database.get_session(session_id)
    if not session:
        return None
    context, _ = turn_scheduler.requester_context(session_id, pending.owner_asked is True)
    run = turn_scheduler.follow_up_run(session, pending.owner_asked is True, context)
    return {"id": FAILED_COMMAND_PREFIX + pending.handoff_id, "session_id": session_id, "source": FAILED_PAYLOAD,
            "prompt": (f"[hand-off] Your HandOffSession move did not happen: {reason} This chat still runs on "
                       "this worker. Fix the cause and call HandOffSession again, or tell the owner why you cannot."),
            "fire_at": time.time(), "reason": "hand-off notice", "stop_seq": pending.stop_seq,
            "instance_id": settings.effective_instance_id, "owner_asked": pending.owner_asked,
            "profile_id": context.get("profile_id") or session.get("profile_id"),
            "project_id": context.get("project_id") or session.get("project_id"),
            "model": (context.get("overrides") or {}).get("model"), "overrides": run.get("overrides")}


def notice_payload(session_id: str, wakeup_id: str, asked: bool) -> Dict[str, Any]:
    """The payload the notice wake fires with: the chain context any wake of
    this chat inherits (root, depth, a remote origin's restriction), so the
    notice can do no more than the turn that called HandOffSession could.
    ``asked``: whether the owner asked for that turn."""
    from app.core import turn_scheduler

    context, _ = turn_scheduler.requester_context(session_id, asked)
    return {**turn_scheduler._context_payload(context),
            FAILED_PAYLOAD: {"handoff_id": wakeup_id[len(FAILED_COMMAND_PREFIX):]}}


def _here(session: Dict[str, Any]) -> bool:
    from app.network import control

    return control.owner_of(session) is None


def notice_owed(row: Dict[str, Any]) -> bool:
    """Whether a wake that keeps its row (``wakeup_service._keeps_row``) is
    still to be delivered: its row is there, no Stop since the request cancelled it, and the chat runs here."""
    from app.db import database, wakeups

    if not wakeups.pending_not_stopped(str(row.get("id"))):
        return False
    session = database.get_session(str(row.get("session_id")))
    return bool(session) and _here(session)


def wait_released() -> None:
    """Return once no move is releasing held messages here. A notice wake is
    written inside the same ``_hold_lock`` hold that sends its move's held
    messages, so a firer that saw the row and passes this queues after them."""
    with _hold_lock:
        pass


def _retire(session_id: str, pending: PendingHandoff) -> None:
    """Stop answering for this move, so a new request queues a new move instead
    of finding this one "already queued". Never removes one queued after it."""
    with _state_lock:
        for table in (_waiting, _moving):
            if table.get(session_id) is pending:
                del table[session_id]


def _end_here_sync(session_id: str, pending: PendingHandoff, reason: str,
                   release: bool) -> Tuple[Released, Optional[Dict[str, Any]]]:
    """End the move here. One transaction takes its queued row (``release``)
    and writes the agent's notice wake; then the move is retired and its held
    messages sent as one unit no newer move can hold (``_submit_here``).
    Returns ((sent, unsent), the written wake). A raise leaves the move queued
    and ending (``request`` refuses a new one) for ``_end_here`` to retry."""
    from app.db import session_moves

    with _state_lock:
        pending.ending = reason
    wake = _notice_wake(session_id, pending, reason)  # its reads stay outside _hold_lock
    with _hold_lock:
        if pending.cancelled:  # a cancel holds _hold_lock until it has released the move
            wake = None
        row, written = session_moves.take_ended(session_id, pending.handoff_id, take=release, wake=wake,
                                                still_here=_here)
        if release:
            pending.holding = False
        _retire(session_id, pending)
        sent, unsent = _submit_here(session_id, list(row.get("held") or [])) if row else (0, [])
    return (sent, unsent), written


# Seconds between attempts to end a move whose transaction raised; the last
# repeats until it succeeds. A restart before then resumes the queued move.
END_RETRY_DELAYS: Tuple[float, ...] = (1, 2, 4, 8, 16, 32, 60)


async def _end_here(session_id: str, pending: PendingHandoff, reason: str, *, release: bool = True) -> Released:
    """#1419: the move ended here without moving (``reason``). Its held
    messages run here, then an agent that queued it is told by one ordinary
    wake-up that fires after them. Holds no lock while it waits to retry."""
    for attempt in itertools.count():
        try:
            (sent, unsent), wake = await asyncio.to_thread(_end_here_sync, session_id, pending, reason, release)
            break
        except Exception:  # noqa: BLE001 — the move stays queued; retried below
            log = logger.error if attempt == len(END_RETRY_DELAYS) else logger.warning
            log("Could not end the hand-off %s of %s here; retrying", pending.handoff_id, session_id, exc_info=True)
        await asyncio.sleep(END_RETRY_DELAYS[min(attempt, len(END_RETRY_DELAYS) - 1)])
    if sent:
        from app.core import turn_manager

        turn_manager._kick(session_id)
    if wake:
        from app.core import wakeup_service

        wakeup_service.arm_persisted(wake)
    await _queue_changed(session_id)
    return sent, unsent


def _claim(session_id: str, pending: PendingHandoff) -> bool:
    """Start the move (or its expiry) unless a cancel came first.

    From here a cancel is refused and a second move cannot be queued, so the
    end of this one never deletes another's row. No await comes between the
    wait ending and this.
    """
    with _state_lock:
        _waiting.pop(session_id, None)
        if pending.cancelled:
            return False
        _moving[session_id] = pending
        return True


def _owner_now(session_id: str) -> Optional[str]:
    """The worker that owns ``session_id`` now, when it is not this one."""
    from app.db import database
    from app.network import control

    session = database.get_session(session_id)
    return control.owner_of(session) if session else None


async def _moved(session_id: str, pending: PendingHandoff, owner: str) -> str:
    """The chat now runs on ``owner``: say so there, then send it the held messages."""
    label = pending.label if owner == pending.target_id else _label(owner)
    from app.db import session_moves

    row = await asyncio.to_thread(session_moves.get, session_id) or {}
    exported = row.get("resume_exported") and owner == row.get("target_id")
    plan = await asyncio.to_thread(resume_plan, session_id, pending, owner)
    if exported and plan in ("unknown", "unsupported"):
        plan = "send"  # begin, not a later capability report, chose the protocol.
    branch = "" if await asyncio.to_thread(_without_checkout, session_id) else " on the same branch"
    outcome = f"Handed off to {label}. Open this chat there to continue{branch}."
    if plan == "send":
        outcome = f"Handed off to {label}. This chat continues there{branch}."
    elif plan == "question":
        from app.db import interactions

        waiting = await asyncio.to_thread(interactions.has_detached_handoff_question,
                                          session_id, pending.handoff_id, pending_only=True)
        if waiting:
            outcome = f"Handed off to {label}. Its question card is waiting there; answering it carries the hand-off note."
        else:
            outcome = f"Handed off to {label}. Its question card was already answered or dismissed there; no extra continue turn was added."
    elif plan == "unsupported":
        outcome += f" {label} runs an older version that cannot resume it by itself: send a message there."
    elif plan == "unknown":
        outcome += f" {label} has not reported that it can resume it by itself: send a message there."
    data: Dict[str, Any] = {"handoff_id": pending.handoff_id, "status": "moved", "worker": label}
    if plan:
        data["resume"] = plan
    await _tell(session_id, owner, outcome, data)
    with _hold_lock:
        pending.holding = False
    resume = None
    if plan == "send" and not exported:
        try:
            resume = await asyncio.to_thread(_resume_turn, session_id, pending, label)
        except Exception:  # noqa: BLE001 — the held messages still go
            logger.warning("Could not prepare the hand-off resume of %s", session_id, exc_info=True)
    await deliver_held(session_id, owner, label, resume)
    return outcome


async def _failed(session_id: str, pending: PendingHandoff, error: Any) -> str:
    """The move raised. Ownership decides what happened, not the error: a move
    whose reply was lost may have finished on the new worker."""
    for attempt in itertools.count():
        try:
            owner = await asyncio.to_thread(_owner_now, session_id)
            break
        except Exception:  # noqa: BLE001 — unknown is never taken as "still here"
            logger.warning("Could not read the owner of %s after a failed move; retrying", session_id,
                           exc_info=True)
        await asyncio.sleep(END_RETRY_DELAYS[min(attempt, len(END_RETRY_DELAYS) - 1)])
    if owner is not None:
        from app.network.handoff import log_reason
        logger.warning("Move of %s raised (%s) but it now runs on %s", session_id, log_reason(error), owner)
        return await _moved(session_id, pending, owner)
    reason = f"{_noun(pending)} to {pending.label} failed: {error}"
    sent, unsent = await _end_here(session_id, pending, reason, release=pending.holding)
    outcome = reason + _sent_here(sent)
    await _record(session_id, outcome, {"handoff_id": pending.handoff_id, "status": "failed", "worker": pending.label})
    await _report_unsent_here(session_id, unsent, pending.handoff_id)
    return outcome


async def run_pending(session_id: str) -> Optional[str]:
    """Run a queued hand-off once ``session_id`` is idle. Returns the outcome text."""
    with _state_lock:
        if session_id in _running:
            return None
        pending = _pending.pop(session_id, None)
        if pending is None:
            return None
        _running.add(session_id)
        _waiting[session_id] = pending
    try:
        idle = await _wait_idle(session_id, pending)
        if not _claim(session_id, pending):
            return None
        if not idle:
            return await _expire(session_id, pending)
        if await asyncio.to_thread(_open_prompt, session_id):
            from app.network.handoff import OPEN_PROMPT

            reason = f"{_noun(pending)} to {pending.label} cancelled. {OPEN_PROMPT}"
            sent, unsent = await _end_here(session_id, pending, reason)
            outcome = reason + _sent_here(sent)
            await _record(session_id, outcome, {"handoff_id": pending.handoff_id, "status": "failed", "worker": pending.label,
                                                "by": pending.by, "reason": "open_prompt"})
            await _report_unsent_here(session_id, unsent, pending.handoff_id)
            return outcome
        note = f" Note: {pending.note}" if pending.note else ""
        await _record(session_id, f"Handing off to {pending.label}.{note}",
                      {"handoff_id": pending.handoff_id, "status": "started", "worker": pending.label, "note": pending.note})
        from fastapi import HTTPException

        from app.api.sessions import move_session_to
        from app.db import database

        session = await asyncio.to_thread(database.get_session, session_id)
        try:
            await move_session_to(session_id, session or {}, pending.target_id)
        except HTTPException as exc:
            return await _failed(session_id, pending, exc.detail)
        return await _moved(session_id, pending, pending.target_id)
    except Exception as exc:  # noqa: BLE001 — never break turn teardown
        logger.warning("Hand-off failed for %s", session_id, exc_info=True)
        return await _failed(session_id, pending, exc)
    finally:
        _retire(session_id, pending)
        with _state_lock:
            _running.discard(session_id)
        # A move queued while a cancelled one was still winding down.
        schedule(session_id)


def _owner_state(session_id: str) -> Dict[str, Any]:
    """GET /handoff pending.progress is null until the first receiver poll, then
    {step: str, elapsed_seconds: float, step_elapsed_seconds: float}. Times are
    receiver-measured seconds, not a percentage or a source wall-clock epoch.
    """
    pending = _active(session_id)
    from app.network.handoff import progress

    return {"busy": busy_state(session_id),
            "pending": ({"handoff_id": pending.handoff_id, "worker": pending.label, "target_id": pending.target_id, "by": pending.by,
                         "moving": session_id in _moving, "progress": progress(session_id)}
                        if pending else None)}


async def queue_move(session_id: str, target: str, *, stop: bool = False) -> Dict[str, Any]:
    """The owner's "Move when this turn ends" (#1819), on the owning worker.

    Queues the same hand-off HandOffSession does and starts waiting at once:
    the move runs when the turn, the queued messages and background work end.
    ``stop`` stops that work first, as the Stop button does ("Stop and move
    now"). An open approval or access card refuses it, unless the Stop
    dismisses it. Question cards follow the chat once its other work ends.
    """
    from app.core import owner_agent
    from app.network import runners
    from app.network.handoff import OPEN_PROMPT, check_unfinished_wakes

    await asyncio.to_thread(owner_agent.refuse_move, session_id)
    await asyncio.to_thread(check_unfinished_wakes, session_id)
    current = _active(session_id)
    if current is not None:
        raise ValueError(f"A move to {current.label} is already queued. Cancel it first.")
    if not stop and await asyncio.to_thread(_open_prompt, session_id):
        raise ValueError(OPEN_PROMPT)
    row = await asyncio.to_thread(resolve_worker, runners.resolve_runner_id(target) or target)
    await asyncio.to_thread(_refuse_incapable, session_id, row["device_id"])
    label = str(row.get("device_name") or row["device_id"])
    pending = PendingHandoff(row["device_id"], label, "", time.time(), by="owner")
    await asyncio.to_thread(_queue_owner, session_id, pending)
    state = await asyncio.to_thread(busy_state, session_id)
    after = "queued" if state.get("queued") and not stop else "turn"
    text = (f"Move to {label} queued for after the queued messages." if after == "queued"
            else f"Move to {label} queued for when this turn ends.")
    await _record(session_id, text, {"handoff_id": pending.handoff_id, "status": "queued", "worker": label, "by": "owner", "after": after})
    if stop:
        from app.core.desktop_lifecycle import stop_session_work

        await stop_session_work(session_id, source="session_handoff")
    # Start waiting now: a parked chat has no turn end left to start it.
    schedule(session_id)
    return {"queued": True, "handoff_id": pending.handoff_id, "worker": label, "after": after}


async def cancel_move(session_id: str) -> Dict[str, Any]:
    """Drop a queued move, the owner's or the agent's, and say so in the chat.

    Held messages are sent here. A move already under way is not cancelled.
    """
    # Reservation is acquired synchronously with request admission. Keep it
    # through recording, including when there was no pending move at all.
    with _state_lock:
        _check_cancelling(session_id)
        _cancelling.add(session_id)
        pending = pending_for(session_id)
    try:
        return await _cancel_move_reserved(session_id, pending)
    finally:
        with _state_lock:
            _cancelling.discard(session_id)


async def _cancel_move_reserved(session_id: str, pending: Optional[PendingHandoff]) -> Dict[str, Any]:
    handoff_id = pending.handoff_id if pending else None
    released = await asyncio.to_thread(_cancel_counting, session_id)
    if released is None:
        moving = _moving.get(session_id)
        if moving is not None:
            raise ValueError(f"The move to {moving.label} has already started.")
        if pending is not None or session_id in _running:
            # A move ending right now records its own outcome.
            return {"cancelled": False, "handoff_id": handoff_id}
        # Nothing is queued: a row left "queued" (an earlier version, a lost
        # restart note) would keep showing a move. This row ends it.
        await _record(session_id, "No move is queued for this chat.",
                      {"handoff_id": handoff_id, "status": "cancelled", "worker": "", "by": "owner", "reason": "nothing_queued"})
        return {"cancelled": False, "handoff_id": handoff_id}
    sent, unsent = released
    from app.core import turn_manager

    label = pending.label if pending else ""
    target = f" to {label}" if label else ""
    await _record(session_id, f"Queued move{target} cancelled.{_sent_here(sent)}",
                  {"handoff_id": handoff_id, "status": "cancelled", "worker": label, "by": "owner"})
    turn_manager._kick(session_id)
    await _queue_changed(session_id)
    await _report_unsent_here(session_id, unsent, handoff_id)
    return {"cancelled": True, "handoff_id": handoff_id}


def _cancel_counting(session_id: str) -> Optional[Released]:
    """``cancel`` that returns the held messages it sent here (None: nothing cancelled).

    A move that has started (``_claim``) is not cancelled. The release holds
    ``_hold_lock`` from the cancel on, so a message sent meanwhile is held and
    released after the older ones, never queued ahead of them.
    """
    with _hold_lock:
        with _state_lock:
            if session_id in _moving:
                return None
            pending = _pending.pop(session_id, None)
            if pending is None:
                waiting = _waiting.get(session_id)
                if waiting is None or waiting.cancelled:
                    return None
                pending = waiting
            pending.cancelled = True
        return _release_here_sync(session_id, pending)


async def handle_control(body: Dict[str, Any], from_device: str) -> Dict[str, Any]:
    """The ``session-move`` control action: another worker's UI asks the owner."""
    from app.db.async_database import run_sync
    from app.network import control, engine

    member = engine.require_context().member(from_device)
    if not member or member.kind != "worker" or member.status != "active":
        raise PermissionError("Only active account workers may queue a move.")
    session_id = str(body.get("session_id") or "")
    session = await run_sync(control._require_owned, session_id)
    op = str(body.get("op") or "")
    if op == "note":
        return await _note(session_id, body.get("content"), body.get("data"))
    if op == "held-status":
        return {"present": await run_sync(_held_present, session_id, body.get("command_ids"))}
    if op == "queue":
        from app.core.provider_agent import is_subagent_row
        from app.api.git_owner import SUBAGENT_GIT_REFUSED
        if is_subagent_row(session):
            raise PermissionError(SUBAGENT_GIT_REFUSED)
    return await owner_op(session_id, op, body.get("target"), stop=bool(body.get("stop")))


async def _note(session_id: str, content: Any, data: Any) -> Dict[str, Any]:
    """Record the old owner's hand-off row (the outcome, unsent messages) here,
    on the worker that now runs the chat, so its open chats show it."""
    if not isinstance(content, str) or not content.strip() or not isinstance(data, dict):
        raise ValueError("Invalid hand-off note")
    if data.get("status") not in NOTE_STATUSES:
        raise ValueError("Unknown hand-off note")
    kept = {key: data[key] for key in NOTE_KEYS if key in data}
    if "messages" in kept:
        messages = kept["messages"] if isinstance(kept["messages"], list) else []
        kept["messages"] = [str(text)[:NOTE_MESSAGE_CHARS] for text in messages[:NOTE_MESSAGES]]
    if len(json.dumps(kept, default=str, ensure_ascii=False)) > NOTE_DATA_CHARS:
        raise ValueError("Hand-off note too large")
    content = content if len(content) <= 8000 else content[:7999] + "…"
    await _record(session_id, content, kept)
    return {"recorded": True}


async def owner_op(session_id: str, op: str, target: Optional[str] = None, *, stop: bool = False) -> Dict[str, Any]:
    """Run ``op`` (status, queue, cancel) here, on the session's owning worker."""
    if op == "status":
        return await asyncio.to_thread(_owner_state, session_id)
    if op == "queue":
        if not isinstance(target, str) or not target.strip():
            raise ValueError("Name the worker to move to.")
        return await queue_move(session_id, target, stop=stop)
    if op == "cancel":
        return await cancel_move(session_id)
    raise ValueError("Unknown move operation")


async def route(session: Dict[str, Any], op: str, target: Optional[str] = None, *, stop: bool = False) -> Dict[str, Any]:
    """``owner_op`` on whichever worker runs ``session``: here, or by control call."""
    from app.network import control

    owner = control.owner_of(session)
    if owner is None:
        return await owner_op(session["id"], op, target, stop=stop)
    body: Dict[str, Any] = {"session_id": session["id"], "op": op}
    if target:
        body["target"] = target
    if stop:
        body["stop"] = True
    return await control.call(owner, "session-move", body)


async def resume_queued() -> int:
    """Boot: pick up the queued moves this worker held before it restarted.

    A move that has not expired waits again; an expired one is cancelled as
    any expired move is. Either way its held messages are kept: sent after
    the move, or here. A session that now runs on another worker gets the
    held messages it did not have yet there (``deliver_held``, retried until
    the link to it is up); a deleted one is forgotten. Returns how many moves
    wait again.
    """
    from app.db import database, session_moves
    from app.network import control

    resumed = 0
    for row in await asyncio.to_thread(session_moves.list_all):
        session_id = str(row["session_id"])
        if pending_for(session_id) is not None:
            continue
        try:
            session = await asyncio.to_thread(database.get_session, session_id)
            if not session:
                await asyncio.to_thread(session_moves.take, session_id)
                continue
            try:
                await asyncio.to_thread(_check_source_membership)
            except _SourceRevoked:
                await _report_revoked_source(session_id, row["label"])
                continue
            owner = control.owner_of(session)
            pending = PendingHandoff(str(row["target_id"]), str(row["label"]), str(row.get("note") or ""),
                                     float(row["requested_at"]), by=str(row.get("requested_by") or "agent"),
                                     expires_at=float(row["expires_at"]),
                                     handoff_id=row.get("handoff_id") or str(uuid.uuid4()),
                                     stop_seq=row.get("stop_seq"), owner_asked=row.get("owner_asked"))
            if not row.get("handoff_id"):
                await asyncio.to_thread(_save, session_id, pending)
            if owner is not None:
                # The move finished before the restart: its held messages go
                # there, then an agent hand-off's resume (dropped there if it
                # already took it).
                pending.holding = False
                label = pending.label if owner == pending.target_id else _label(owner)
                resume = None
                exported = row.get("resume_exported") and owner == row.get("target_id")
                if not exported and await asyncio.to_thread(resume_plan, session_id, pending, owner) == "send":
                    resume = await asyncio.to_thread(_resume_turn, session_id, pending, label)
                _spawn(deliver_held(session_id, owner, label, resume))
                continue
            if time.time() >= pending.expires_at:
                with _state_lock:
                    if session_id in _running or pending_for(session_id) is not None:
                        continue
                    # Reserved like a live end: a request now is refused as closing.
                    pending.ending = "it ran out of time before this worker restarted"
                    _running.add(session_id)
                    _moving[session_id] = pending
                try:
                    await _expire(session_id, pending)
                finally:
                    _retire(session_id, pending)
                    with _state_lock:
                        _running.discard(session_id)
                continue
            _pending[session_id] = pending
            schedule(session_id)
            resumed += 1
        except Exception:  # noqa: BLE001 — one unreadable row must not stop the rest
            logger.warning("Could not resume the queued move of %s", session_id, exc_info=True)
    return resumed


async def announce_dropped() -> int:
    """Boot: say in each chat that the restart dropped its queued hand-off.

    Moves queued before ``session_moves`` existed (#1826) lived only in memory
    and a file in the data dir; nothing will run them. A ``cancelled`` row
    ends the chat's queued state the same way the owner's Cancel does. A
    session that now runs on another worker, no longer exists, or waits again
    (``resume_queued``) gets no row. Returns how many chats were told.
    """
    from app.db import database
    from app.network import control

    def _take() -> Dict[str, Dict[str, str]]:
        with _store_lock:
            stored = _load_store()
            try:
                _store_path().unlink(missing_ok=True)
            except OSError:
                logger.warning("Could not clear the queued hand-off notes", exc_info=True)
            return stored

    told = 0
    for session_id, entry in (await asyncio.to_thread(_take)).items():
        if pending_for(session_id) is not None:
            continue  # queued again since boot: still live
        try:
            session = await asyncio.to_thread(database.get_session, session_id)
            if not session or control.owner_of(session) is not None:
                continue
        except Exception:  # noqa: BLE001 — one unreadable row must not stop the rest
            logger.warning("Could not check dropped hand-off for %s", session_id, exc_info=True)
            continue
        label = entry["worker"]
        target = f" to {label}" if label else ""
        await _record(session_id,
                      f"Queued move{target} cancelled: the app restarted before the move ran. "
                      "Queue it again if you still want to move this chat.",
                      {"handoff_id": None, "status": "cancelled", "worker": label,
                       "by": entry["by"], "reason": "restart"})
        told += 1
    return told


async def on_boot() -> None:
    """Startup: resume moves kept in the database, then the legacy note."""
    try:
        from app.network.handoff import recover_history_staging
        from app.core import wakeup_service

        if await asyncio.to_thread(recover_history_staging):
            await wakeup_service.rehydrate_pending()
    except Exception:  # noqa: BLE001 — keep queued-move recovery independent
        logger.warning("Could not recover staged hand-off history", exc_info=True)
    try:
        await resume_queued()
    except Exception:  # noqa: BLE001 — boot continues
        logger.warning("Could not resume queued moves", exc_info=True)
    await announce_dropped()
    from app.network.handoff import recover_revoked_transfers
    try:
        await asyncio.to_thread(recover_revoked_transfers)
    except Exception:  # noqa: BLE001 — boot continues
        logger.warning("Could not recover revoked transfers", exc_info=True)


def schedule(session_id: str) -> None:
    """Turn-end hook: start a queued hand-off in the background (never blocks)."""
    if session_id in _pending and session_id not in _running:
        _spawn(run_pending(session_id))

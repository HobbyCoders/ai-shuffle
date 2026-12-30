"""Away mode: the owner stepped away, so the agent decides and reports back.

The per-session flag (``sessions.away_mode``), inherited by Task workers, OR
shared ``system_settings.global_away_mode`` governs a chat. Global Away covers
only the owner's visible top-level chats and their Task workers, not API-key
users, automations or voice calls. It never changes any per-chat flag. Both
switches are read mid-session; while effective Away is on:

* A question tool (fluid ``AskUser``, Claude's ``AskUserQuestion``) does not
  park on the owner. It returns at once with each question's recommended
  option (the label marked "(Recommended)", else the first option), and every
  such decision is recorded on the session as an ``away_decision`` system row.
* An approval prompt (tool permission, computer-use access, a Vault
  confirmation) is NOT granted. It is deferred with a clear result instead of
  waiting on a card nobody is watching. Away mode never widens permissions.
* Each turn carries a short reminder telling the model the owner is away.
  After an Away instruction was delivered, the first model turn with Away off
  explicitly cancels it, even if compaction or a restart hid the old reminder.
  Read-only previews and slash commands do not acknowledge that cancellation.

Chats another of the owner's chats starts with StartSession get Away-style
handling without the flag (:func:`assistant_work`): their questions are
answered the same way, and their approval prompts are raised in the starting
chat (``provider_agent_approvals``) where the owner answers the real card.
Anything that cannot be routed there, such as a Vault request, is
deferred exactly as Away mode defers it. Nothing more is ever granted. This
applies to every owner chat (#371 step 5).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Set

logger = logging.getLogger(__name__)

AWAY_NOTE = (
    "Owner is away — recommended default applied; list this decision in your "
    "final 'Decisions made for you' table."
)

CONTEXT_NOTE = (
    "<system-reminder>\n"
    "The owner is away. Do not ask questions; take recommended defaults; end "
    "with a 'Decisions made for you' table (decision, what you chose, how to "
    "reverse).\n"
    "</system-reminder>"
)

OWNER_BACK_NOTE = (
    "<system-reminder>\n"
    "The owner is back. Away mode is OFF. This supersedes every earlier Away "
    "reminder, including Away rules copied into a compaction summary or saved "
    "session notes. Questions are allowed again in ordinary chats: ask when "
    "clarification or approval is needed instead of taking an Away default. "
    "Do not add a 'Decisions made for you' table unless the owner explicitly "
    "asks for one. This cancels only Away mode, not separate assistant-started "
    "work instructions or permission requirements.\n"
    "</system-reminder>"
)

# Durable delivery receipts live outside the model's compactable transcript.
_CONTEXT_EVENT = "away.context_delivered"

DEFERRED_MESSAGE = (
    "Owner away; deferred. This action needs the owner's approval and Away mode "
    "never grants it. Do not retry it or reach the same effect another way: "
    "continue with work that does not need it, and list it as 'deferred — "
    "needs owner approval' in your final 'Decisions made for you' table."
)

ASSISTANT_WORK_NOTE = (
    "<system-reminder>\n"
    "Another of the owner's chats started this chat. Do not ask questions: any "
    "question is answered with its recommended option, so state the assumptions "
    "you make. Approvals you need are shown to the owner in that chat. Your final "
    "reply goes back to it automatically; do not also send it with MessageSession.\n"
    "</system-reminder>"
)

REPORTED_AWAY_NOTE = (
    "<system-reminder>\n"
    "Your final reply goes back to the owner's assistant automatically; list any "
    "deferred approvals in it.\n"
    "</system-reminder>"
)

OPEN_ENDED_ANSWER = (
    "No answer (the owner is away). Use your best judgment and state the "
    "assumption you made."
)

DECISION_SUBTYPE = "away_decision"

_RECOMMENDED = re.compile(r"\(\s*recommended\s*\)", re.IGNORECASE)


def picked_away(value: object) -> Optional[bool]:
    """Away as a new chat's create asks for it: true, false or absent, nothing else.

    Off is stored as absent, a flag never set. The WebSocket and worker network
    creates call this; the HTTP creates declare the same rule on their models.
    """
    if value is None or isinstance(value, bool):
        return value or None
    raise ValueError("away_mode must be true or false")


def card_owner(payload: Mapping[str, Any]) -> Optional[bool]:
    """Whether the owner's request put up this card; None when it does not say."""
    from app.core.api_user_scope import ASKED_BY_KEY, owner_asked

    asked = payload.get(ASKED_BY_KEY)
    return owner_asked(asked, "user") if asked else None


def is_away(session_id: Optional[str], *, owner: Optional[bool] = None, asked_in: Optional[str] = None) -> bool:
    """Whether Away mode governs ``session_id``. Never raises (False on error).

    A delegated worker session inherits its parent's flag: its approval
    prompts are raised on the parent's UI, which nobody is watching either.

    In an API key's chat the owner and the key each have their own flag.
    ``owner`` says whose request this is for; without it the turn running in
    ``asked_in`` (a worker whose prompt shows here) or the chat does.
    """
    if not session_id:
        return False
    try:
        from app.db.base import get_db

        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT s.away_mode AS away, s.is_worker AS is_worker, "
                "p.away_mode AS parent_away, COALESCE(s.api_user_id, "
                "CASE WHEN s.is_worker THEN p.api_user_id END) AS api_user_id, "
                "s.owner_away_mode AS owner_away, p.owner_away_mode AS owner_parent_away FROM sessions s "
                "LEFT JOIN sessions p ON p.id = s.parent_session_id "
                "WHERE s.id = %s",
                (session_id,),
            )
            row = cursor.fetchone()
        if not row:
            return False
        if row["api_user_id"]:
            if owner is None:
                from app.core.api_user_scope import owner_asks
                from app.db import database

                asking = asked_in or session_id
                owner = owner_asks(asking, database.get_session(asking))
            if owner:
                row = {**dict(row), "away": row["away"] if row["is_worker"] else row["owner_away"],
                       "parent_away": row["owner_parent_away"]}
        if bool(row["away"]) or (bool(row["is_worker"]) and bool(row["parent_away"])):
            return True
        # Only the global-on path pays for the extra ownership/identity reads.
        return global_away_enabled() and globally_covered(session_id)
    except Exception:  # noqa: BLE001 — absent flag means present owner
        logger.debug("away_mode read failed for %s", session_id, exc_info=True)
        return False


GLOBAL_SETTING = "global_away_mode"


def global_away_enabled() -> bool:
    from app.db.settings import get_system_setting_cached

    return get_system_setting_cached(GLOBAL_SETTING) == "1"


def globally_covered(session_id: str) -> bool:
    """Global Away's scope, deliberately narrower than an explicit chat flag."""
    from app.core.session_orchestration import is_owner_session
    from app.db import sessions

    row = sessions.get_session(session_id)
    if not row:
        return False
    if row.get("is_worker"):
        parent = row.get("parent_session_id")
        return bool(parent and is_owner_session(parent))
    return is_owner_session(row)


async def is_away_async(session_id: Optional[str], *, owner: Optional[bool] = None,
                        asked_in: Optional[str] = None) -> bool:
    return await asyncio.to_thread(is_away, session_id, owner=owner, asked_in=asked_in)


def assistant_work(session_id: Optional[str]) -> bool:
    """Whether ``session_id`` is a local chat another owner chat started and
    whose approval prompts are routed back to that chat.

    The same rule ``provider_agent_approvals`` uses to route the prompts
    (:func:`~app.core.session_orchestration.approval_starter`), so a chat whose
    questions are answered for it always has somewhere its approvals are seen.
    Remote starts keep their own flag (``assistant_work`` in the start body):
    there approvals cannot reach the starter, so Away would defer them.
    Never raises (False on error): an unknown chat keeps ordinary behaviour.
    """
    if not session_id:
        return False
    try:
        from app.core.session_orchestration import approval_starter

        return approval_starter(session_id) is not None
    except Exception:  # noqa: BLE001 — absent marker means an ordinary chat
        logger.debug("assistant_work check failed for %s", session_id, exc_info=True)
        return False


def answers_questions(session_id: Optional[str], *, owner: Optional[bool] = None) -> bool:
    """Whether questions in ``session_id`` get recommended defaults at once."""
    return is_away(session_id, owner=owner) or assistant_work(session_id)


async def answers_questions_async(session_id: Optional[str], *, owner: Optional[bool] = None,
                                  asked_in: Optional[str] = None) -> bool:
    """:func:`answers_questions`, for the request :func:`is_away` takes."""
    if await is_away_async(session_id, owner=owner, asked_in=asked_in):
        return True
    return await asyncio.to_thread(assistant_work, session_id)


def turn_note(session_id: Optional[str]) -> Optional[str]:
    """The per-turn reminder: Away mode, work another owner chat started, the
    owner's pending yes/no questions in this chat, or None."""
    notes = [note for note in (_mode_note(session_id), _confirm_note(session_id)) if note]
    return "\n\n".join(notes) if notes else None


def _confirm_note(session_id: Optional[str]) -> Optional[str]:
    try:
        from app.core import owner_confirm
        from app.core.session_orchestration import is_owner_session

        return owner_confirm.context_note(session_id) if is_owner_session(session_id) else None
    except Exception:  # noqa: BLE001 — the reminder is best-effort
        logger.debug("confirmation note failed for %s", session_id, exc_info=True)
        return None


def _mode_note(session_id: Optional[str]) -> Optional[str]:
    if is_away(session_id):
        try:
            from app.core.session_orchestration import _start_turn

            start = _start_turn(session_id) if session_id else None
        except Exception:  # noqa: BLE001 — the reminder is best-effort
            start = None
        if ((start or {}).get("payload") or {}).get("orchestration_report_device"):
            return CONTEXT_NOTE + "\n\n" + REPORTED_AWAY_NOTE
        return CONTEXT_NOTE
    notes = []
    if session_id:
        try:
            if _last_delivered_away(session_id):
                notes.append(OWNER_BACK_NOTE)
        except Exception:
            logger.warning("Away context read failed for %s", session_id, exc_info=True)
    if assistant_work(session_id):
        notes.append(ASSISTANT_WORK_NOTE)
    return "\n\n".join(notes) if notes else None


def _last_delivered_away(session_id: str) -> bool:
    """Read-only, so previews and compact hooks cannot consume a transition.

    Before receipts existed, the original user nodes still contain the Away
    reminder even when their rendered history has been folded into a summary.
    This session-scoped fallback covers those sessions without treating a chat
    which merely had its flag toggled as having received an Away instruction.
    """
    from app.db import session_event_store
    from app.db.base import get_db

    with get_db() as conn:
        cursor = conn.cursor()
        row = session_event_store.last(cursor, session_id, ("payload",), types=(_CONTEXT_EVENT,))
        if row:
            payload = row["payload"]
            if isinstance(payload, str):
                payload = json.loads(payload)
            return payload.get("away") is True
        from app.db.history_indexing import search_table
        # This is context inheritance, not search: pending imported text must
        # still preserve an unattended chat's owner policy.
        native_source = search_table(cursor, "fluid_session_nodes", "n", include_pending=True)
        cursor.execute(
            f"SELECT 1 FROM {native_source} JOIN sessions s "
            "ON n.session_id=s.sdk_session_id WHERE s.id=%s "
            "AND n.message->>'role'='user' AND n.message::text LIKE %s LIMIT 1",
            (session_id, "%The owner is away. Do not ask questions%"),
        )
        return cursor.fetchone() is not None


def record_context_delivery(session_id: str, note: str, turn_id: str) -> None:
    """Acknowledge the exact note sent, only once model output is observed.

    No output (spawn failure, blocked hook, rejected submit) leaves the note
    pending. A crash before this receipt may repeat the cancellation, never
    silently lose it. Stable event IDs make output/event replay idempotent.
    """
    away = CONTEXT_NOTE in note
    if not away and OWNER_BACK_NOTE not in note:
        return
    # Record every delivered Away turn, even when its mode matches the latest
    # receipt (or legacy transcript). Skipping that turn's stable ID lets a
    # late replay append its old mode after the owner-back cancellation.
    from app.db import session_events

    session_events.append_events_with_lock_retry(session_id, [{
        "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"away-context:{session_id}:{turn_id}")),
        "type": _CONTEXT_EVENT,
        "turn_id": turn_id,
        "payload": {"away": away},
    }])


def _labels(question: Dict[str, Any]) -> List[str]:
    labels = []
    for option in question.get("options") or []:
        if isinstance(option, dict):
            label = str(option.get("label") or "").strip()
        else:
            label = str(option or "").strip()
        if label:
            labels.append(label)
    return labels


def recommended_answer(question: Dict[str, Any]) -> str:
    """The option an away owner gets: "(Recommended)" ones, else the first."""
    labels = _labels(question)
    if not labels:
        return OPEN_ENDED_ANSWER
    picks = [label for label in labels if _RECOMMENDED.search(label)]
    if not picks:
        return labels[0]
    return ", ".join(picks) if question.get("multiSelect") else picks[0]


def auto_answers(questions: List[Dict[str, Any]]) -> Dict[str, str]:
    """``{question text: chosen answer}`` in the order the questions came."""
    answers: Dict[str, str] = {}
    for question in questions:
        if not isinstance(question, dict):
            continue
        text = str(question.get("question") or "").strip()
        if text:
            answers[text] = recommended_answer(question)
    return answers


def format_answers(answers: Dict[str, str]) -> str:
    """The tool result the model reads in place of the owner's answer."""
    lines = [AWAY_NOTE]
    lines.extend(f'- "{question}" → {answer}' for question, answer in answers.items())
    return "\n".join(lines)


async def record_decision(session_id: str, data: Dict[str, Any], content: str) -> None:
    """Append one ``away_decision`` system row to the session. Never raises."""
    try:
        from app.core.turn_recorder import record_drained_event

        await record_drained_event(session_id, {
            "type": "system",
            "subtype": DECISION_SUBTYPE,
            "content": content,
            "data": {**data, "content": content},
        })
    except Exception:  # noqa: BLE001 — the row is a report, never a gate
        logger.warning("Could not record away decision for %s", session_id, exc_info=True)


async def record_answers(
    session_id: str, questions: List[Dict[str, Any]], answers: Dict[str, str]
) -> None:
    decisions = []
    for question in questions:
        if not isinstance(question, dict):
            continue
        text = str(question.get("question") or "").strip()
        if text in answers:
            decisions.append({
                "question": text,
                "header": str(question.get("header") or ""),
                "choice": answers[text],
            })
    if not decisions:
        return
    content = "; ".join(f"{d['header'] or d['question']} → {d['choice']}" for d in decisions)
    await record_decision(session_id, {"kind": "answered", "decisions": decisions}, content)


async def answer_if_away(
    session_id: Optional[str], questions: List[Dict[str, Any]]
) -> Optional[str]:
    """The immediate tool result for ``questions`` when away, else ``None``."""
    if not questions or not await answers_questions_async(session_id):
        return None
    answers = auto_answers(questions)
    if not answers:
        return None
    await record_answers(str(session_id), questions, answers)
    return format_answers(answers)


async def defer_if_away(session_id: Optional[str], action: str, *, asked_in: Optional[str] = None) -> Optional[str]:
    """``DEFERRED_MESSAGE`` (recorded on the session) when away, else ``None``.

    Callers use this only where a PERSON would otherwise be asked; it never
    allows anything. A chat the owner's assistant started is deferred the same
    way when a prompt reaches it here instead of the assistant's conversation.
    """
    if not await answers_questions_async(session_id, asked_in=asked_in):
        return None
    await record_decision(
        str(session_id),
        {"kind": "deferred", "action": action},
        f"Deferred until you are back: {action}",
    )
    return DEFERRED_MESSAGE


def make_question_auto_answer(
    resolve_session_id: Callable[[], Optional[str]],
) -> Callable[[List[Dict[str, Any]]], Awaitable[Optional[str]]]:
    """Fluid's ``ctx.extra["auto_answer_questions"]`` hook for one session."""

    async def _auto_answer(questions: List[Dict[str, Any]]) -> Optional[str]:
        try:
            # The resolver may fall back to a DB lookup: keep it off the loop.
            session_id = await asyncio.to_thread(resolve_session_id)
            # Native AskUser and the bundled CLI both pass here before
            # writing the durable outbox. A redirect is not a user answer.
            from app.core import voice_questions

            if voice_questions.on_call(session_id):
                return voice_questions.redirect(questions)
            return await answer_if_away(session_id, questions)
        except Exception:  # noqa: BLE001 — fall back to posting the question
            logger.warning("Away auto-answer failed", exc_info=True)
            return None

    return _auto_answer


def _still_asked(session_id: str) -> Set[str]:
    """The waiting cards of ``session_id`` that Away mode leaves alone: in an API
    key's chat, those of the side that is not away. Blocking."""
    from app.core import api_user_scope
    from app.db import database, interactions

    if not api_user_scope.session_api_user_id(database.get_session(session_id)):
        return set()
    cards = [row.get("payload") or {} for row in interactions.get_pending_interactions(session_id)]
    away = {owner: answers_questions(session_id, owner=owner) for owner in {card_owner(card) for card in cards}}
    return {str(card.get("request_id")) for card in cards if not away[card_owner(card)]}


async def release_pending_questions(session_id: str) -> int:
    """Answer every question already waiting, that Away governs, with its default.

    Used when Away mode is switched on after a question was posted, so a
    session parked on the owner resumes. Returns how many requests answered.
    """
    from app.core.user_question_handler import user_question_handler

    pending = await asyncio.to_thread(user_question_handler.get_pending_questions, session_id)
    kept = await asyncio.to_thread(_still_asked, session_id) if pending else set()
    released = 0
    for item in pending:
        if item.get("request_id") in kept:
            continue
        questions = [q for q in (item.get("questions") or []) if isinstance(q, dict)]
        answers = auto_answers(questions)
        if not answers or not item.get("request_id"):
            continue
        if await user_question_handler.respond(item["request_id"], session_id, answers, human_input=False):
            released += 1
            await record_answers(session_id, questions, answers)
    return released


async def release_pending_approvals(session_id: str) -> int:
    """Resolve permission cards as Away denials, never the UI's requeue-defer.

    Includes provider-agent/starter proxies, remote-task proxies, safety checks
    and owner_confirm cards: all use the same permission interaction/waiter.
    A guarded answer wins once; no saved permission rules or approval passes.
    """
    from app.core import interaction_events, interaction_wait, remote_task_approvals
    from app.core.permission_handler import PERMISSION_KIND
    from app.db import interactions

    rows = await asyncio.to_thread(interactions.get_pending_interactions, session_id)
    kept = await asyncio.to_thread(_still_asked, session_id) if rows else set()
    released = 0
    for row in rows:
        if row.get("kind") != PERMISSION_KIND or (row.get("payload") or {}).get("request_id") in kept:
            continue
        payload = row.get("payload") or {}
        tag = payload.get("provider_agent") or {}
        remote_id = tag.get("remote_approval_id") if isinstance(tag, dict) else None
        if remote_id and not remote_task_approvals.has_live_relay(remote_id):
            # Keep it pending until restoration can forward the denial to the child.
            continue
        answer = {"decision": "deny", "behavior": "deny", "message": DEFERRED_MESSAGE}
        if not await asyncio.to_thread(interactions.answer_interaction, row["id"], answer):
            continue
        released += 1
        interaction_wait.notify_changed(session_id)
        action = f"permission for {payload.get('tool_name') or 'tool'}"
        await record_decision(session_id, {"kind": "deferred", "action": action},
                              f"Deferred until you are back: {action}")
        await interaction_events.emit_interaction_answered(
            session_id, row["id"], payload.get("request_id"), answer,
        )
        # A parked owner_confirm call may already have returned "not run yet".
        # It has no waiter now: use its existing wake path, without an approval
        # pass, so the agent hears that it may continue without this action.
        from app.core import owner_confirm

        if owner_confirm.approval_of(payload):
            answered = await asyncio.to_thread(interactions.get_interaction, row["id"])
            await owner_confirm.answered_elsewhere(session_id, answered, "deny")
    return released

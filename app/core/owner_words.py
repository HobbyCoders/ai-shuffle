"""The words a person wrote in one turn row, for the memory learner.

Most turns are not the owner speaking: a finished task, a wake, another
agent's message and a subagent's brief all start one. The learner takes what
the owner wrote as evidence of what the owner wants, so the host states those
words on every message it hands an engine (``UserTurn.user_words`` and
``Steer.user_words``), read here from the row's own admission and never
guessed from the text.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from app.db import turns as turns_db

logger = logging.getLogger(__name__)

#: Set on a row whose message an engine already delivered (and journaled) once:
#: a steer whose turn died, or whose delivery was never settled.
_DELIVERED_KEYS = ("requeued_from_turn_id", "steer_already_delivered")


def owner_words(turn: Optional[Dict[str, Any]]) -> str:
    """What the person who entered ``turn`` wrote, or "" when nobody did.

    A message the app wrote counts as the part its client says was typed
    (``turns.OWNER_WORDS_KEY``). A question-card answer counts as what was
    written into it: the question and its options are the agent's words, also
    when picked. A row that was delivered before says nothing new. A voice
    call's request (written by
    the voice model), Away's answer and a preview link's message are not
    person-entered (``turns.person_entered``). Blocking DB read for an
    answer only. Never raises: unknown words are no words."""
    try:
        if not turns_db.person_entered(turn):
            return ""
        assert turn is not None
        payload = turns_db._parse_json(turn.get("payload")) or {}
        if payload.get("question_answer_human_input") is False:
            return ""
        if any(payload.get(key) for key in _DELIVERED_KEYS):
            return ""
        typed = payload.get(turns_db.OWNER_WORDS_KEY)
        if isinstance(typed, str):
            return typed.strip()
        if "question_request_id" in payload:
            return _answer(turn.get("session_id"), payload["question_request_id"])
        return str(turn.get("prompt") or "")
    except Exception:  # noqa: BLE001 — learning never costs a turn
        logger.warning("could not read who wrote turn %s", (turn or {}).get("id"), exc_info=True)
        return ""


def _answer(session_id: Any, request_id: Any) -> str:
    """What the user wrote into the question card ``request_id``."""
    from app.core.user_question_handler import QUESTION_KIND
    from app.db.base import get_db, parse_jsonb

    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT payload, answer FROM pending_interactions "
            "WHERE session_id=%s AND kind=%s AND payload ->> 'request_id'=%s LIMIT 1",
            (str(session_id or ""), QUESTION_KIND, str(request_id or "")))
        row = cursor.fetchone()
    if not row:
        return ""
    return written_answers(parse_jsonb(row.get("payload")), parse_jsonb(row.get("answer")))


def written_answers(question: Any, answer: Any) -> str:
    """The answers of a stored envelope that are not the card's own options:
    a skipped or dismissed question has none."""
    questions = question.get("questions") if isinstance(question, dict) else None
    if not isinstance(questions, list) or not isinstance(answer, dict):
        return ""
    written = []
    for index, item in enumerate(questions):
        if not isinstance(item, dict) or item.get("picker"):
            continue
        given = answer.get(str(item.get("question") or item.get("header") or f"question_{index}"))
        options = [str(o.get("label") if isinstance(o, dict) else o) for o in item.get("options") or []]
        for part in given if isinstance(given, list) else [given]:
            if isinstance(part, str) and part.strip() and not _picked(
                    part.strip(), options, bool(item.get("multiSelect") or item.get("multi_select"))):
                written.append(part.strip())
    return "\n".join(written)


def _picked(text: str, options: list[str], several: bool) -> bool:
    """Whether ``text`` is what the card sends for picked options: one label,
    or in a multiple-choice question some of them joined with ", "."""
    labels = {o.strip() for o in options if o.strip()}
    if not several:
        return text in labels
    starts, seen = [0], {0}
    while starts:
        at = starts.pop()
        for label in labels:
            end = at + len(label)
            if not text.startswith(label, at):
                continue
            if end == len(text):
                return True
            if text.startswith(", ", end) and end + 2 not in seen:
                seen.add(end + 2)
                starts.append(end + 2)
    return False


def turn_owner_words(turn: Dict[str, Any]) -> str:
    """:func:`owner_words` of the row that began ``turn``'s retry chain: a
    failover retry sends that row's message again. Blocking DB reads."""
    from app.core.turn_scheduler import _retry_chain_origin

    return owner_words(_retry_chain_origin(turn))

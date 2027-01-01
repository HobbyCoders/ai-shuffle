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

#: The most of one question-card answer the learner is handed.
_ANSWER_CHARS = 65_536


def owner_words(turn: Optional[Dict[str, Any]]) -> str:
    """What the person who entered ``turn`` wrote, or "" when nobody did.

    A question-card answer counts as its answer alone: its prompt repeats the
    question and options the agent wrote. A voice call's request (written by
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
        if "question_request_id" in payload:
            return _answer(turn.get("session_id"), payload["question_request_id"])
        return str(turn.get("prompt") or "")
    except Exception:  # noqa: BLE001 — learning never costs a turn
        logger.warning("could not read who wrote turn %s", (turn or {}).get("id"), exc_info=True)
        return ""


def _answer(session_id: Any, request_id: Any) -> str:
    from app.core.model_override import _answer_text
    from app.db.base import get_db

    with get_db() as conn:
        return _answer_text(conn.cursor(), str(session_id or ""), request_id, [_ANSWER_CHARS]) or ""


def turn_owner_words(turn: Dict[str, Any]) -> str:
    """:func:`owner_words` of the row that began ``turn``'s retry chain: a
    failover retry sends that row's message again. Blocking DB reads."""
    from app.core.turn_scheduler import _retry_chain_origin

    return owner_words(_retry_chain_origin(turn))

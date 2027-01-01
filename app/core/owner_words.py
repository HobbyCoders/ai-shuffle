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
from collections import Counter
from typing import Any, Dict, Optional

from app.db import turns as turns_db

logger = logging.getLogger(__name__)

#: Set on a row whose message an engine already delivered (and journaled) once:
#: a steer whose turn died, or whose delivery was never settled.
_DELIVERED_KEYS = ("requeued_from_turn_id", "steer_already_delivered")


#: Who sent a worktree chat's opening message. Not ``user_id``, which other checks
#: (a usage reset's approval) read as the owner having typed it in the chat.
WORDS_BY_KEY = "words_by"


def owner_words_payload(words: Any) -> Dict[str, str]:
    """The payload part for a send whose client named the typed words in it
    ("" for none); nothing when it named none, so the whole prompt is theirs."""
    return {turns_db.OWNER_WORDS_KEY: words[:65_536]} if isinstance(words, str) else {}


def owner_words(turn: Optional[Dict[str, Any]]) -> str:
    """What the person who entered ``turn`` wrote, or "" when nobody did.

    A message the app wrote counts as the part its client says was typed
    (``turns.OWNER_WORDS_KEY``). A question-card answer counts as what was
    written into it: the question and its options are the agent's words, also
    when picked (:func:`written_answers`, kept on the row when it is admitted).
    A row that was delivered before says nothing new. In a chat of another
    account's device nothing is the owner's: it has no memory of its own, and
    must not teach theirs. A voice call's request
    (written by the voice model), Away's answer and a preview link's message
    are not person-entered (``turns.person_entered``). Never raises: unknown
    words are no words."""
    try:
        if not turns_db.person_entered(turn):
            return ""
        assert turn is not None
        payload = turns_db._parse_json(turn.get("payload")) or {}
        if payload.get("question_answer_human_input") is False:
            return ""
        if any(payload.get(key) for key in _DELIVERED_KEYS):
            return ""
        if not _own_memory(turn.get("session_id")):
            return ""
        typed = payload.get(turns_db.OWNER_WORDS_KEY)
        if isinstance(typed, str):
            return _in_part(typed.strip(), str(turn.get("prompt") or ""))
        if "question_request_id" in payload:
            return ""  # from before the answer's words were kept on the row
        return str(turn.get("prompt") or "")
    except Exception:  # noqa: BLE001 — learning never costs a turn
        logger.warning("could not read who wrote turn %s", (turn or {}).get("id"), exc_info=True)
        return ""


def owner_chat(session_id: Any, row: Optional[Dict[str, Any]] = None) -> bool:
    """Whether the chat is the installation owner's, or an agent's working for
    one of theirs (it carries the same label). Blocking DB reads; raises when
    they fail."""
    from app.core import session_orchestration
    from app.db import sessions

    row = row or sessions.get_session(str(session_id or ""))
    return bool(row) and session_orchestration._owner(row) == session_orchestration._OWNER_CHAT


def _own_memory(session_id: Any) -> bool:
    """Whether the chat may teach the memory it reads: an API user has their own."""
    from app.core.api_user_scope import session_api_user_id
    from app.db import sessions

    row = sessions.get_session(str(session_id or ""))
    return not row or bool(session_api_user_id(row)) or owner_chat(session_id, row)


def words_sent(turn: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """``allow``: whether the installation's owner sent ``turn``'s message, known
    for sure, so it can give agents lasting leave (``fluid.codemode.standing``);
    ``at``: when it was sent. A message forwarded by another worker does not
    count, since an agent there can write one. Never raises. Blocking."""
    from app.core.action_tools import _install_owner
    from app.core.time_awareness import owner_message_receipt

    try:
        assert turn is not None
        payload = turns_db._parse_json(turn.get("payload")) or {}
        return {
            # A parked turn keeps its own row when another message resumes it.
            "allow": bool(turns_db.person_entered(turn) and not payload.get("continued_turn")
                          and _install_owner({"user_id": payload.get(WORDS_BY_KEY), **payload}) and owner_chat(turn.get("session_id"))),
            "at": owner_message_receipt({**turn, "payload": payload})["owner_message_at"],
        }
    except Exception:  # noqa: BLE001 — unknown is no
        logger.warning("could not read who sent turn %s", (turn or {}).get("id"), exc_info=True)
        return {"allow": False, "at": None}


def _in_part(typed: str, message: str) -> str:
    """``typed``, marked when the message said more than that: read alone it
    may lack what it answers or depends on (``standing`` keeps none of those)."""
    from fluid.codemode.standing import PART_MARK

    whole = not typed or typed.split() == message.split()
    return typed if whole else f"{typed} {PART_MARK}"


def written_answers(question: Any, answer: Any) -> str:
    """The answers of a stored envelope that are not the card's own options:
    a skipped or dismissed question has none. Neither has one that shares its
    key with another: the envelope holds one answer for both."""
    questions = question.get("questions") if isinstance(question, dict) else None
    if not isinstance(questions, list) or not isinstance(answer, dict):
        return ""
    cards = [(str(item.get("question") or item.get("header") or f"question_{index}"), item)
             for index, item in enumerate(questions) if isinstance(item, dict)]
    asked = Counter(key for key, _ in cards)
    written = []
    for key, item in cards:
        if item.get("picker") or asked[key] > 1:
            continue
        given = answer.get(key)
        options = [str(o.get("label") if isinstance(o, dict) else o) for o in item.get("options") or []]
        for part in given if isinstance(given, list) else [given]:
            if isinstance(part, str) and part.strip() and not _picked(
                    part.strip(), options, bool(item.get("multiSelect") or item.get("multi_select"))):
                written.append(part.strip())
    return "\n".join(written)


def _picked(text: str, options: list[str], several: bool) -> bool:
    """Whether ``text`` is what the card sends for picked options: one label,
    or in a multiple-choice question some of them, each once, joined with ", "
    (UserQuestion.svelte ``answer``), trimmed like every answer."""
    if not several:
        return text in {option.strip() for option in options}

    def extends(sofar: str, left: list[str]) -> bool:
        for index, label in enumerate(left):
            joined = sofar + label
            if joined.strip() == text:
                return True
            if text.startswith((joined + ", ").lstrip()) and extends(joined + ", ", left[:index] + left[index + 1:]):
                return True
        return False

    return extends("", [option for option in dict.fromkeys(options) if option.strip()])


def turn_owner_words(turn: Dict[str, Any]) -> tuple[str, Dict[str, Any]]:
    """:func:`owner_words` and :func:`words_sent` of the row that began ``turn``'s retry chain: a
    failover retry sends that row's message again. Blocking DB reads."""
    from app.core.turn_scheduler import _retry_chain_origin

    origin = _retry_chain_origin(turn)
    words = owner_words(origin)
    return words, words_sent(origin) if words else {"allow": False, "at": None}

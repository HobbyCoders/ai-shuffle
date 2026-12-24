"""Durable trailing-prose question projection for session-list consumers.

The string predicate is a literal port of work-log.ts's asksQuestion; shared
fixtures live in tests/fixtures/prose_questions.json. Read the persisted tail,
not a process-local stream buffer, so recorder flushes and restarts agree.
"""
from __future__ import annotations

import re

# JavaScript \s/trim include BOM but not Python's extra control separators.
_JS_SPACE = (
    "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
    "\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)
_NONSPACE = f"[^{_JS_SPACE}]"


def _strip_url(match: re.Match) -> str:
    target = match[1]
    end = len(target.rstrip(".,;:!?)]'\""))
    return target[end:] if end else match[0]


def _strip_trailing_list(prose: str) -> str:
    # Keep the full input: a list/code span may extend beyond any bounded tail.
    lines = prose.split("\n")
    end = len(lines) - 1
    while end > 0 and re.fullmatch(r"[ \t\r]*", lines[end]):
        end -= 1
    list_end = end
    while end > 0 and re.match(r"^[ \t]*(?:[-*+]|\d+[.)])[ \t]", lines[end]):
        end -= 1
    # A list needs a preceding newline; do not strip the first line or blanks
    # before the list. The old \r?\n also consumed one preceding CR.
    return "\n".join(lines[:end + 1]).removesuffix("\r") if end < list_end else prose


def asks_question(content: str) -> bool:
    """A final question, not an earlier self-question followed by narration."""
    prose = re.sub(r"`[^`]*`", "", content)
    # Consume failed candidates too, unchanged, so nested openers are not retried.
    prose = re.sub(r"\]\([^\)" + _JS_SPACE + r"]*\)?",
                   lambda m: "]" if m[0].endswith(")") else m[0], prose)
    prose = re.sub(r"<https?://[^>" + _JS_SPACE + r"]*>?",
                   lambda m: "" if m[0].endswith(">") else m[0], prose)
    prose = re.sub(r"(?<![a-zA-Z0-9_])https?://(" + _NONSPACE + r"+)", _strip_url, prose)
    # A trailing list can contain the choices offered by the final question.
    prose = _strip_trailing_list(prose)
    # Markdown emphasis, link labels and quotes may wrap the last sentence.
    return re.search(r"\?[\"'’”)*_\]" + _JS_SPACE + r"]*$", prose) is not None


# These events close the reducer's open text bubble. Other cards/usage do not
# become prose, and must not hide an earlier question.
_CLOSE_TEXT = {
    "turn.started", "turn.completed", "turn.aborted", "turn.parked",
    "message.assistant", "assistant.thinking_delta",
    "tool.use", "tool.input_delta", "subagent.started", "system.note",
    "system.compaction_boundary", "team.member_started",
}


# System notes that end a model attempt (the reducer's markAttemptBoundary).
ATTEMPT_NOTES = ("provider_retry", "attempt_discarded")


def discards_attempt(kind, payload) -> bool:
    """Whether this event takes back what the model wrote since its attempt began.

    The one test for it on the server, matching the reducer's foldDroppedAttempt:
    the provider dropped the connection or the app process died (both a
    connection_dropped retry note), or a safety check declined the call.
    """
    if kind != "system.note":
        return False
    subtype = (payload or {}).get("subtype")
    return subtype == "attempt_discarded" or (
        subtype == "provider_retry" and (payload.get("data") or {}).get("cause") == "connection_dropped")


_ATTEMPT_TEXT = ("assistant.text_delta", "assistant.thinking_delta", "message.assistant")


def surviving_events(events) -> list:
    """``events`` (a chat's or a turn's, oldest first) without the text of
    discarded attempts, for a reader that puts a reply together from them.

    After the app stopped, the whole run is made again, so all it wrote goes, not
    just its last attempt. The chat itself still shows the finished part."""
    kept = []
    run = start = 0  # Where the current run and attempt begin in ``kept``.
    for event in events:
        kind, payload = event.get("event_type"), event.get("payload") or {}
        if not is_transcript_only_turn(event.get("turn_id")):
            if discards_attempt(kind, payload):
                if (payload.get("data") or {}).get("app_stopped"):
                    start = run
                kept[start:] = [
                    e for e in kept[start:]
                    if e.get("event_type") not in _ATTEMPT_TEXT or is_transcript_only_turn(e.get("turn_id"))
                ]
            if starts_attempt(kind, payload):
                start = len(kept)
            if kind == "turn.started":
                run = len(kept)
        kept.append(event)
    return kept


def starts_attempt(kind, payload) -> bool:
    """Whether a new model attempt starts after this event (markAttemptBoundary)."""
    if kind == "message.user":
        return not payload.get("not_sent")
    return kind in ("turn.started", "tool.result") or (
        kind == "system.note" and payload.get("subtype") in ATTEMPT_NOTES)


def is_transcript_only_turn(turn_id) -> bool:
    """A turn written for the transcript only (a voice exchange, a brief).

    The reducer's isTranscriptOnlyTurn: it can land in the middle of the agent's
    model call, is no part of it, and survives that call being dropped.
    """
    return isinstance(turn_id, str) and turn_id.startswith(("voice-", "brief-"))


def _tail(cursor, session_id, *, lifecycle_only=False):
    """Newest surviving events first, bounded pages; skip rewound branches."""
    before = None
    while True:
        sql = "SELECT seq, event_type, payload, turn_id FROM session_events WHERE session_id = %s"
        params = [session_id]
        if lifecycle_only:
            sql += " AND event_type IN ('turn.started', 'turn.parked', 'turn.completed', 'turn.aborted', 'transcript.rewound')"
        if before is not None:
            sql += " AND seq < %s"
            params.append(before)
        limit = 1 if lifecycle_only else 128
        cursor.execute(sql + f" ORDER BY seq DESC LIMIT {limit}", tuple(params))
        rows = cursor.fetchall()
        if not rows:
            return
        from app.db.session_events import _parse_payload
        for row in rows:
            seq = int(row["seq"])
            if before is not None and seq >= before:
                continue
            before = seq
            payload = _parse_payload(row["payload"])
            if row["event_type"] == "transcript.rewound":
                cut = payload.get("from_seq")
                if isinstance(cut, int) and not isinstance(cut, bool):
                    before = min(before, cut)
                continue
            yield seq, row["event_type"], payload, row["turn_id"]


def _attempt_start(cursor, session_id, retry_seq):
    """The reducer's attemptStartSeq: user, turn start, result, retry or discard note."""
    for seq, kind, payload, turn_id in _tail(cursor, session_id):
        if seq >= retry_seq or is_transcript_only_turn(turn_id):
            continue
        if starts_attempt(kind, payload):
            return seq
    return 0


def trailing_question_seq(cursor, session_id):
    """Newest nonempty rendered prose, respecting bubble/attempt origins.

    Deliveries and steers do not close the reducer's openTextId. A steer can
    answer a bubble even when subsequent deltas advance that earlier bubble's
    event position. A dropped attempt hides only bubbles CREATED after the
    attempt boundary, not a bubble spanning a mid-stream delivery/steer.
    """
    from app.db.sessions import is_user_message

    # Closing a text bubble (e.g. for a tool call) is not ending a turn.
    # Respect the newest surviving run boundary, including after a rewind.
    # Marker-less legacy/voice messages AFTER a terminal boundary are fresh
    # prose, not part of that old turn (including after settle + reopen).
    inactive_through = 0
    for seq, kind, _, _ in _tail(cursor, session_id, lifecycle_only=True):
        if kind == "turn.started":
            return None
        if kind in ("turn.parked", "turn.aborted"):
            inactive_through = seq
        break

    closed = False
    pieces = []
    position = origin = None
    user_seq = None
    dropped_since = None

    def finish():
        text = "".join(reversed(pieces)).strip(_JS_SPACE)
        if not text or (dropped_since is not None and origin > dropped_since):
            return False, None
        answered_mid_stream = user_seq is not None and origin < user_seq < position
        return True, position if closed and origin > inactive_through and not answered_mid_stream and asks_question(text) else None

    dismissed_through = 0
    for seq, kind, payload, turn_id in _tail(cursor, session_id):
        if seq <= dismissed_through:
            return finish()[1] if pieces else None
        if kind == "system.note" and payload.get("subtype") in ("background_tasks_changed", "model_info"):
            continue
        if pieces and kind in _CLOSE_TEXT:
            found, question = finish()
            if found:
                return question
            pieces = []
            position = origin = None
        # Abort dismissal survives later tool-only wake turns. Any newer prose
        # has already been considered above; never resurrect this older prefix.
        if kind == "turn.aborted":
            return None
        # Settlement dismisses the prose before this durable boundary. Keeping
        # the boundary in the log prevents later task/usage events resurrecting
        # the old question (and lets a new question after reopen project normally).
        if kind == "system.note" and payload.get("subtype") == "session_settled":
            # A post-commit event may arrive after fresh prose. Dismiss only
            # the log prefix captured by the settlement, in the same epoch.
            cursor.execute("SELECT id FROM session_events WHERE session_id=%s ORDER BY seq LIMIT 1", (session_id,))
            first = cursor.fetchone()
            epoch = str(first["id"]) if first else None
            if payload.get("epoch") in (None, epoch):
                cutoff = payload.get("through_seq", seq)
                if isinstance(cutoff, int):
                    dismissed_through = max(dismissed_through, cutoff)
            continue
        if kind == "message.user" and is_user_message("user", payload):
            user_seq = seq if user_seq is None else user_seq
        if discards_attempt(kind, payload):
            dropped_since = _attempt_start(cursor, session_id, seq)
        hidden = dropped_since is not None and seq > dropped_since and not is_transcript_only_turn(turn_id)
        if kind in ("tool.use", "tool.input_delta") and payload.get("name") in ("AskUser", "AskUserQuestion"):
            if not hidden:
                return None
        if kind == "message.assistant" and payload.get("kind") in (None, "text"):
            text = (payload.get("content") or "").strip(_JS_SPACE)
            if text and not hidden:
                return seq if seq > inactive_through and asks_question(text) else None
        if kind == "assistant.text_delta":
            # A live tail cannot ask yet. Read a stream only once it closes.
            if not closed and (payload.get("text") or "").strip(_JS_SPACE):
                return None
            if position is None:
                position = seq
            origin = seq
            pieces.append(payload.get("text") or "")
        elif kind in _CLOSE_TEXT:
            closed = True
    return finish()[1]


def record_question(cursor, session_id, *, force_notify=False):
    """Called inside append's counter-serialized transaction; return a wake."""
    seq = trailing_question_seq(cursor, session_id)
    cursor.execute(
        "SELECT id FROM session_events WHERE session_id = %s ORDER BY seq LIMIT 1",
        (session_id,),
    )
    first = cursor.fetchone()
    epoch = str(first["id"]) if first else None
    # Serialize timestamp writers without blocking composer inserts' FK
    # KEY SHARE checks while append later takes their advisory lock.
    cursor.execute(
        "SELECT api_user_id, updated_at, last_assistant_question_seq, last_assistant_question_epoch, "
        "last_user_message_seq, last_user_message_epoch FROM sessions WHERE id = %s FOR NO KEY UPDATE",
        (session_id,),
    )
    row = cursor.fetchone()
    if row is None or (not force_notify and (
        row["last_assistant_question_seq"], row["last_assistant_question_epoch"]
    ) == (seq, epoch)):
        return None
    from datetime import datetime, timedelta, timezone

    # A first, still-streaming delta only establishes a null projection's
    # epoch. It must not turn a backfilled/idle session into recent activity.
    # Actual question changes do refresh the catalog's incremental scan key.
    changed = row["last_assistant_question_seq"] != seq
    now = datetime.now(timezone.utc)
    if changed and row["updated_at"] is not None:
        previous = datetime.fromisoformat(str(row["updated_at"]))
        if previous.tzinfo is None:
            previous = previous.replace(tzinfo=timezone.utc)
        # Windows clocks can repeat across commits; wall clocks can also move
        # backwards. Hold the session row lock while advancing its revision.
        now = max(now, previous + timedelta(microseconds=1))
    cursor.execute(
        "UPDATE sessions SET last_assistant_question_seq = %s, last_assistant_question_epoch = %s, "
        "updated_at = CASE WHEN %s THEN %s ELSE updated_at END WHERE id = %s RETURNING updated_at",
        (seq, epoch, changed, now.isoformat(), session_id),
    )
    from app.core.session_payload import serialize_session_updated_at

    updated_at = serialize_session_updated_at(cursor.fetchone()["updated_at"])
    owner = row["api_user_id"]
    updates = {
        "updated_at": updated_at,
        "last_assistant_question_seq": seq,
        "last_assistant_question_epoch": epoch,
        "last_user_message_seq": row["last_user_message_seq"],
        "last_user_message_epoch": row["last_user_message_epoch"],
    }

    def notify():
        from app.core.global_events import global_events
        global_events.lifecycle(owner, {
            "type": "user_session_updated", "session_id": session_id, "updates": updates,
        }, user_type="admin" if owner is None else "api_user")

    return notify

"""Pending interaction state machine — the ``pending_interactions`` table.

An *interaction* is a durable prompt awaiting a user answer (permission prompt,
tool approval, …) with a TTL. This module is pure CRUD over the state machine
``pending -> answered | cancelled | expired``; every transition is a single
guarded UPDATE so an already-answered or lapsed interaction cannot be answered
twice. Emitting session events on these transitions is Phase-1 wiring and lives
elsewhere — this module deliberately does not touch the event log.
"""

from __future__ import annotations

from contextlib import nullcontext
import hashlib
import json
import logging
import secrets
import time
import uuid
from typing import Any, Dict, List, Optional

from app.db.base import get_db, parse_jsonb as _parse_json, rows_to_list
from app.db.session_events import notify_session_write

logger = logging.getLogger(__name__)

#: Payload key of a request's codes in connector chats: chat -> four-digit code.
CHAT_CODES_KEY = "chat_codes"
_CHAT_CODE_LOCK_KEY = 718234977
#: Codes drawn in a chat, kept on this worker (``app.network.policy`` keeps
#: ``network_`` settings local). A closed request's row can be deleted with its
#: session, so the row cannot be what remembers them.
CHAT_CODES_USED_PREFIX = "network_connector_codes:"
#: Longest a request carrying a code stays open: its TTL is at most 15 minutes.
_CODED_REQUEST_LONGEST_OPEN_SECONDS = 3600


def _parse_row(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    row["payload"] = _parse_json(row.get("payload"))
    row["answer"] = _parse_json(row.get("answer"))
    return row


def create_interaction(
    session_id: str,
    kind: str,
    payload: Dict[str, Any],
    ttl_seconds: Optional[int],
    run_id: Optional[str] = None,
    *,
    interaction_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a pending interaction; a None TTL means no automatic expiry."""
    interaction_id = interaction_id or str(uuid.uuid4())
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO pending_interactions "
            "(id, session_id, run_id, kind, payload, state, expires_at) "
            "VALUES (%s, %s, %s, %s, %s, 'pending', "
            "NOW() + (%s * INTERVAL '1 second')) "
            "ON CONFLICT (id) DO UPDATE SET id=EXCLUDED.id RETURNING *",
            (
                interaction_id,
                session_id,
                run_id,
                kind,
                json.dumps(payload or {}),
                ttl_seconds,
            ),
        )
        row = cursor.fetchone()
    parsed = _parse_row(dict(row))
    assert parsed is not None  # RETURNING * always yields exactly one row
    notify_session_write(session_id, "pending_interactions")
    return parsed


def _session_of(cursor, interaction_id: str) -> Optional[str]:
    cursor.execute("SELECT session_id FROM pending_interactions WHERE id=%s", (interaction_id,))
    row = cursor.fetchone()
    return row["session_id"] if row else None


def answer_interaction(
    interaction_id: str,
    answer: Dict[str, Any],
    answered_by_device: Optional[str] = None,
    *,
    _conn: Any = None,
) -> bool:
    """Answer a still-pending, unexpired interaction. False otherwise."""
    session_id = None
    with (nullcontext(_conn) if _conn is not None else get_db()) as conn:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE pending_interactions SET state='answered', answer=%s, "
            "answered_by_device=%s, answered_at=NOW() "
            "WHERE id=%s AND state='pending' AND (expires_at IS NULL OR expires_at >= NOW())",
            (json.dumps(answer or {}), answered_by_device, interaction_id),
        )
        answered = cursor.rowcount > 0
        if answered and _conn is None:
            session_id = _session_of(cursor, interaction_id)
    # With ``_conn`` the caller commits, and notifies after its commit.
    notify_session_write(session_id, "pending_interactions")
    return answered


def _mark_handoff_resolved_on_target(cursor, interaction_id: str) -> None:
    """Stamp target resolution inside its answer/cancel transaction, never on a mirror."""
    cursor.execute(
        "SELECT i.payload, s.owner_device_id FROM pending_interactions i "
        "JOIN sessions s ON s.id=i.session_id WHERE i.id=%s AND i.kind='question'",
        (interaction_id,),
    )
    row = cursor.fetchone()
    payload = dict(_parse_json(row["payload"]) or {}) if row else {}
    target_id = payload.get("handoff_target_id")
    if not (payload.get("handoff_detached") and payload.get("handoff_id") and target_id):
        return
    from app.network import engine

    ctx = engine.context()
    if ctx is None or ctx.device_id != target_id or row["owner_device_id"] != target_id:
        return
    payload["handoff_resolved_on_target"] = True
    cursor.execute("UPDATE pending_interactions SET payload=%s WHERE id=%s",
                   (json.dumps(payload), interaction_id))


def answer_question_and_enqueue(
    row: Dict[str, Any], answer: Dict[str, Any], answered_by_device: Optional[str],
    prompt: str, context: Dict[str, Any], *, human_input: bool = True,
    person_entered: Any = False,
    handoff_context_confirmed: bool = False,
) -> bool:
    """Accept an answer and its user turn in one commit; retries cannot enqueue twice.

    Only an authenticated human answer grants a fresh peer-chain budget. Away
    answers retain ancestry, even though they use the same question producer.
    ``person_entered`` is the admission's own statement that the owner entered
    the answer (``user_question_handler.respond``), never inferred from
    ``human_input``: omitted, the answer turn is not person-entered.
    """
    from app.db import turns

    from app.core.owner_words import written_answers

    # A "user" row keeps the folder list it names, but this one would be the
    # context turn's copy: name none, so it runs with the chat's stored folders.
    overrides = {key: value for key, value in (context.get("overrides") or {}).items()
                 if key != "workspace_project_ids"}
    with get_db() as conn:
        # Admission precedes the prompt row, as in settlement/deletion. Taking
        # the interaction first reverses enqueue_turn's session lock below.
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM sessions WHERE id=%s FOR UPDATE", (row["session_id"],))
        if cursor.fetchone() is None:
            return False
        if not answer_interaction(row["id"], answer, answered_by_device, _conn=conn):
            return False
        if handoff_context_confirmed:
            _mark_handoff_resolved_on_target(conn.cursor(), row["id"])
        profile_id = context.get("profile_id")
        if not profile_id:
            # Legacy terminal turns can have no profile. Like a normal send or
            # background wake, an answer must inherit the session's agent then.
            cursor = conn.cursor()
            cursor.execute("SELECT profile_id FROM sessions WHERE id=%s", (row["session_id"],))
            session = cursor.fetchone()
            profile_id = session["profile_id"] if session else None
        queued = turns.enqueue_turn(
            row["session_id"], "user", prompt=prompt,
            profile_id=profile_id, project_id=context.get("project_id"),
            worktree_id=context.get("worktree_id"), overrides=overrides,
            # Only an authenticated answer lifts a Stop on any install, and a
            # stamp copied from the context turn must not stand in for one.
            payload={**{key: value for key, value in (context.get("payload") or {}).items()
                        if key != turns.PERSON_INPUT_KEY},
                     **({turns.PERSON_INPUT_KEY: True} if human_input else {}),
                     "deferred_user_record": True,
                     "question_answer_human_input": human_input,
                     # The rest of the row is the card's; a context turn's own
                     # typed words are not this message's.
                     turns.OWNER_WORDS_KEY: written_answers(row.get("payload"), answer) if human_input else "",
                     "question_request_id": (row.get("payload") or {}).get("request_id")},
            command_id=f"question-answer-{row['id']}",
            # Only as the answering admission stated it (the owner's own card
            # answer); Away's answer states nothing, and a context turn's key
            # never carries.
            person_entered=person_entered if human_input is True else False, _conn=conn,
        )
        if human_input and queued.get("id"):
            # enqueue_turn holds the session admission lock. Reset the saved
            # live/parked context too: an answer may steer into a running turn,
            # or resume a parked logical turn without changing that turn's id.
            # The new answer row is the durable budget root in every case.
            cursor = conn.cursor()
            cursor.execute("SELECT id, payload FROM turns WHERE session_id=%s AND "
                           "(id=%s OR state IN ('running','interrupting','draining','parked')) "
                           "ORDER BY id FOR UPDATE", (row["session_id"], queued["id"]))
            for turn in cursor.fetchall():
                payload = dict(_parse_json(turn.get("payload")) or {})
                payload.pop("orchestration_depth", None)
                payload.pop("orchestration_remote_origin", None)
                payload["orchestration_root"] = queued["id"]
                cursor.execute("UPDATE turns SET payload=%s WHERE id=%s",
                               (json.dumps(payload), turn["id"]))
    notify_session_write(row.get("session_id"), "pending_interactions")
    return True


def cancel_interaction(interaction_id: str, *, _conn: Any = None) -> bool:
    """Cancel a pending interaction. False if it is no longer pending, or is a
    request already let go "not run yet" (:func:`mark_interaction_released`):
    its answer or expiry ends that one. Guarded here, so a release that lands
    after the caller read the row still wins."""
    session_id = None
    with (nullcontext(_conn) if _conn is not None else get_db()) as conn:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE pending_interactions SET state='cancelled' "
            "WHERE id=%s AND state='pending' AND payload->>'released' IS NULL",
            (interaction_id,),
        )
        cancelled = cursor.rowcount > 0
        if cancelled:
            _mark_handoff_resolved_on_target(cursor, interaction_id)
            if _conn is None:
                session_id = _session_of(cursor, interaction_id)
    notify_session_write(session_id, "pending_interactions")
    return cancelled


def expire_interaction(interaction_id: str) -> bool:
    """Expire one still-pending interaction whose waiter's own deadline lapsed.

    Guarded on ``pending`` like every other transition, so an answer, cancel or
    sweep that won first is kept and this returns False.
    """
    session_id = None
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE pending_interactions SET state='expired' "
            "WHERE id=%s AND state='pending'",
            (interaction_id,),
        )
        if cursor.rowcount > 0:
            session_id = _session_of(cursor, interaction_id)
    notify_session_write(session_id, "pending_interactions")
    return session_id is not None


def expire_due_interactions_detailed(*, stop=None) -> List[Dict[str, Any]]:
    """Expire every pending interaction past its TTL, returning the swept rows
    (id, session_id, kind, parsed payload) so the sweeper can NOTIFY each
    affected session and emit a durable ``interaction.expired`` (reason=ttl)
    carrying the row's ``request_id`` (nested in ``payload``)."""
    from app.db.retention import mutate_batches
    rows = []
    # One bounded pass keeps the shared sweep driver responsive. The next tick
    # resumes remaining expired rows; RETURNING still owns exactly-once emission.
    mutate_batches("pending_interactions", "state='pending' AND expires_at < NOW()",
                   update="state='expired'", returning="id, session_id, kind, payload",
                   consume=rows.extend, stop=stop, max_batches=1)
    for row in rows:
        row["payload"] = _parse_json(row.get("payload"))
    for session_id in {row.get("session_id") for row in rows}:
        notify_session_write(session_id, "pending_interactions")
    return rows


def get_answered_interactions(session_id: str, kind: Optional[str] = None) -> List[Dict[str, Any]]:
    """List a session's answered interactions oldest-first (optionally by kind).

    Used by the v2 permission adapter to derive the *deferred* set: rows
    answered with ``decision == 'defer'`` that have not been requeued.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        if kind is None:
            cursor.execute(
                "SELECT * FROM pending_interactions "
                "WHERE session_id=%s AND state='answered' ORDER BY created_at",
                (session_id,),
            )
        else:
            cursor.execute(
                "SELECT * FROM pending_interactions "
                "WHERE session_id=%s AND state='answered' AND kind=%s "
                "ORDER BY created_at",
                (session_id, kind),
            )
        rows = rows_to_list(cursor.fetchall())
    return [r for r in (_parse_row(row) for row in rows) if r is not None]


def mark_interaction_requeued(interaction_id: str) -> bool:
    """Stamp ``requeued: true`` into an answered interaction's answer JSON.

    Requeue of a deferred permission creates a NEW
    pending row carrying the same FE request_id; this stamp on the OLD
    answered-defer row keeps it out of the derived deferred set so the FE
    never sees the same request as both deferred and pending. Read-modify-write
    in Python (not a JSONB ``||``) so the SQLite test shim stays compatible.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT answer FROM pending_interactions "
            "WHERE id=%s AND state='answered'",
            (interaction_id,),
        )
        row = cursor.fetchone()
        if row is None:
            return False
        answer = _parse_json(row["answer"]) or {}
        answer["requeued"] = True
        cursor.execute(
            "UPDATE pending_interactions SET answer=%s "
            "WHERE id=%s AND state='answered'",
            (json.dumps(answer), interaction_id),
        )
        return cursor.rowcount > 0


def _mark_pending_flag(interaction_id: str, key: str) -> bool:
    """Stamp ``key: true`` into a still-pending interaction's payload.

    Read-modify-write in Python (not a JSONB ``||``) so the SQLite test shim
    stays compatible; the UPDATE is guarded on ``pending``, so it serializes
    against an answer, a cancel or an expiry (each also guarded on ``pending``):
    either the stamp lands while the row is pending, or it is refused. True
    when the row is pending and now carries the stamp.
    """
    session_id = None
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT session_id, payload FROM pending_interactions "
            "WHERE id=%s AND state='pending' FOR UPDATE",
            (interaction_id,),
        )
        row = cursor.fetchone()
        if row is None:
            return False
        payload = dict(_parse_json(row["payload"]) or {})
        if payload.get(key):
            return True
        payload[key] = True
        cursor.execute(
            "UPDATE pending_interactions SET payload=%s WHERE id=%s AND state='pending'",
            (json.dumps(payload), interaction_id),
        )
        if cursor.rowcount > 0:
            session_id = row["session_id"]
    notify_session_write(session_id, "pending_interactions")
    return session_id is not None


def _open_chat_codes(cursor: Any, chat: str) -> Dict[str, Dict[str, Any]]:
    cursor.execute(
        "SELECT * FROM pending_interactions "
        "WHERE state='pending' AND (expires_at IS NULL OR expires_at >= NOW()) "
        "ORDER BY created_at"
    )
    rows = [_parse_row(row) for row in rows_to_list(cursor.fetchall())]
    return {
        row["payload"][CHAT_CODES_KEY][chat]: row
        for row in rows
        if row and chat in ((row.get("payload") or {}).get(CHAT_CODES_KEY) or {})
    }


def open_chat_codes(chat: str) -> Dict[str, Dict[str, Any]]:
    """Code -> row of each open request asked in ``chat``, oldest first."""
    with get_db() as conn:
        return _open_chat_codes(conn.cursor(), chat)


def _used_chat_codes(cursor: Any, key: str, now: int) -> Dict[str, int]:
    """Code -> the time it may be drawn again, for codes still retired."""
    cursor.execute("SELECT value FROM system_settings WHERE key=%s", (key,))
    row = cursor.fetchone()
    used = _parse_json(row["value"]) if row else None
    return {code: until for code, until in (used or {}).items() if until > now}


def assign_chat_code(interaction_id: str, chat: str) -> Optional[str]:
    """Give a still-pending request a four-digit code in ``chat`` and return it.

    The code is on the row, so it survives a restart with the request. It is
    unique among this worker's open requests in that chat; the lock stops two
    requests opening together from drawing the same one. Once drawn it is not
    drawn again in that chat for as long as a reply to it can still be on its
    way, so a late reply cannot land on a newer request.

    None when the request is no longer pending, or every code is in use.
    """
    from app.db import agent_actions
    from app.db.connectors import ANSWER_CLAIM_TTL_SECONDS

    now = int(time.time())
    used_key = CHAT_CODES_USED_PREFIX + hashlib.sha256(chat.encode()).hexdigest()
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", (_CHAT_CODE_LOCK_KEY,))
        cursor.execute(
            "SELECT session_id, payload FROM pending_interactions "
            "WHERE id=%s AND state='pending' FOR UPDATE",
            (interaction_id,),
        )
        row = cursor.fetchone()
        if row is None:
            return None
        # The agent's pending actions take "send 4821" replies in the same chats.
        open_codes = set(_open_chat_codes(cursor, chat)) | agent_actions.codes_in_use(cursor)
        used = _used_chat_codes(cursor, used_key, now)
        free = [f"{n:04d}" for n in range(10000) if f"{n:04d}" not in open_codes and f"{n:04d}" not in used]
        if not free:
            return None
        code = secrets.choice(free)
        payload = dict(_parse_json(row["payload"]) or {})
        payload[CHAT_CODES_KEY] = {**(payload.get(CHAT_CODES_KEY) or {}), chat: code}
        cursor.execute(
            "UPDATE pending_interactions SET payload=%s WHERE id=%s AND state='pending'",
            (json.dumps(payload), interaction_id),
        )
        if cursor.rowcount == 0:
            return None
        used[code] = now + ANSWER_CLAIM_TTL_SECONDS + _CODED_REQUEST_LONGEST_OPEN_SECONDS
        cursor.execute(
            "INSERT INTO system_settings (key,value) VALUES (%s,%s) "
            "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
            (used_key, json.dumps(used)),
        )
    notify_session_write(row["session_id"], "pending_interactions")
    return code


def mark_interaction_parked(interaction_id: str) -> bool:
    """An owner-chat approval whose waiting call should be let go "not run
    yet" (``app.core.owner_confirm``, #523): the row stays pending and
    answerable, and its waiter (any install) sees the stamp on its next read."""
    return _mark_pending_flag(interaction_id, "parked")


def mark_interaction_released(interaction_id: str) -> bool:
    """The waiter of a parked approval is letting its call go "not run yet".

    Written by the waiter itself, before it returns the placeholder, and only
    while the row is still pending. An answer that lands first wins instead
    (the waiter then returns that answer and the call runs or is denied as
    usual), so ``released`` on an answered or expired row means its call was
    really let go and nobody else will report the outcome.
    """
    return _mark_pending_flag(interaction_id, "released")


def has_detached_handoff_question(session_id: str, handoff_id: str, *, pending_only: bool = False) -> bool:
    """Pending or target-resolved cards own the handoff's continuation.

    A source-side answer/cancel before commit did not carry the note. Only a
    resolution stamped by the owning target suppresses the later resume.
    """
    state_filter = "state='pending'" if pending_only else "(state='pending' OR payload->'handoff_resolved_on_target'='true')"
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT 1 FROM pending_interactions WHERE session_id=%s AND kind='question' "
            "AND payload->'handoff_detached'='true' AND payload->>'handoff_id'=%s "
            "AND " + state_filter + " LIMIT 1",
            (session_id, handoff_id),
        )
        return cursor.fetchone() is not None


def get_pending_interactions(session_id: str) -> List[Dict[str, Any]]:
    """List a session's pending, unexpired interactions oldest-first."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM pending_interactions "
            "WHERE session_id=%s AND state='pending' AND (expires_at IS NULL OR expires_at >= NOW()) "
            "ORDER BY created_at",
            (session_id,),
        )
        rows = rows_to_list(cursor.fetchall())
    return [r for r in (_parse_row(row) for row in rows) if r is not None]


def get_all_pending(kind: str) -> List[Dict[str, Any]]:
    """Every chat's pending, unexpired interactions of ``kind``, oldest first."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM pending_interactions "
            "WHERE state='pending' AND kind=%s AND (expires_at IS NULL OR expires_at >= NOW()) "
            "ORDER BY created_at",
            (kind,),
        )
        rows = rows_to_list(cursor.fetchall())
    return [r for r in (_parse_row(row) for row in rows) if r is not None]


def get_interaction(interaction_id: str) -> Optional[Dict[str, Any]]:
    """Fetch a single interaction by id, or None."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM pending_interactions WHERE id=%s", (interaction_id,)
        )
        row = cursor.fetchone()
    return _parse_row(dict(row) if row else None)

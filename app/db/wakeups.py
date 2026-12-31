"""Durable per-session wakeups (#598).

A wakeup is a pending "re-fire this prompt at ``fire_at``" record. Producers
(``ScheduleWakeup``, the usage-limit resume, hand-off resumes, held peer
messages) persist here so an app restart rehydrates and re-arms them instead of
dropping a bare in-process ``asyncio.sleep`` timer.

``fire_at`` is stored as a unix epoch (seconds, DOUBLE PRECISION) rather than a
TIMESTAMPTZ so the rehydrate "remaining delay" math is timezone- and
test-shim-agnostic (the SQLite conformance shim stores numbers verbatim).

Firing is a *claim*: :func:`claim_wakeup` deletes the row and reports whether it
won the delete, so a rehydrated timer and a peer install can race to fire without
double-firing.
"""

from __future__ import annotations

import json
import logging
import time
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.db import generation_jobs
from app.db.base import get_cursor, get_db, parse_jsonb, rows_to_list

logger = logging.getLogger(__name__)

#: A session's Stop sequence, for a row being armed now; takes the session id.
#: A Stop that commits after this read cancels the row, whatever else happens to
#: it. Read here, never held, so a Stop waiting on anything does not hold up a wake.
CURRENT_STOP_SEQ = "COALESCE((SELECT stop_seq FROM session_stops WHERE session_id = %s), 0)"
#: What a Stop has not cancelled, on a query of ``pending_wakeups``.
_NOT_STOPPED = (
    "(source = 'profile_cancelled' OR stop_seq IS NULL OR stop_seq >= COALESCE((SELECT s.stop_seq FROM session_stops s "
    "WHERE s.session_id = pending_wakeups.session_id), 0))"
)

#: ``fire_at`` of a held row with no timer (``wakeup_service.NEVER_FIRE_AT``).
_NEVER_FIRE_AT = 253402300799.0

#: Rows that start no work when they come due: a removed agent's one-line
#: notice, and the retired idle watchdog's nudges (dropped at boot).
_NOT_WORK_SOURCES = ("profile_cancelled", "idle_watchdog")

#: ``source`` prefix of the wake that hands a finished generation to its chat,
#: one source per job. A person's message does not answer it, so it is not
#: superseded by one: the row is the only thing that tells the agent.
GENERATION_SOURCE = "generation_done:"
_NOT_GENERATION = f"SUBSTR({{column}}, 1, {len(GENERATION_SOURCE)}) <> '{GENERATION_SOURCE}'"


def armed_wake_sql(session_column: str) -> str:
    """SQL ``EXISTS`` for: the session in ``session_column`` has a wake that
    will start a turn on its own.

    A chat that scheduled a wakeup is waiting on it, the same as one waiting on
    a background task, so the sidebar and the state peers see read it as
    parked rather than idle. Not counted: a held row with no timer (it rides
    the next turn and never starts one), a row that starts no work, and a row
    a Stop cancelled but could not delete. Takes no parameters.
    """
    return f"EXISTS (SELECT 1 {_armed_wakes_of(session_column)})"


def next_wake_sql(session_column: str) -> str:
    """SQL scalar: when the first of the wakes :func:`armed_wake_sql` counts is
    due (epoch seconds), or NULL when there is none. Takes no parameters."""
    return f"(SELECT MIN(w.fire_at) {_armed_wakes_of(session_column)})"


def _armed_wakes_of(session_column: str) -> str:
    sources = ", ".join(f"'{s}'" for s in _NOT_WORK_SOURCES)
    return (
        f"FROM pending_wakeups w WHERE w.session_id = {session_column} "
        f"AND w.fire_at < {_NEVER_FIRE_AT} AND w.source NOT IN ({sources}) "
        "AND (w.stop_seq IS NULL OR w.stop_seq >= COALESCE((SELECT st.stop_seq "
        "FROM session_stops st WHERE st.session_id = w.session_id), 0))"
    )


def armed_wake_shown_at(session_id: str, wake_at: float) -> Optional[Dict[str, Any]]:
    """The first wake :func:`armed_wake_sql` counts for the chat that is due at
    exactly the time shown (``id``, ``source``, ``fire_at``), or None: a repeated
    cancel must not take a wake due just after."""
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(f"SELECT w.id, w.source, w.fire_at {_armed_wakes_of('%s')} ORDER BY w.fire_at ASC",
                       (session_id,))
        rows = rows_to_list(list(cursor.fetchall() or []))
    return next((row for row in rows if shown_time(row["fire_at"]).timestamp() == wake_at), None)


def shown_time(fire_at: float) -> datetime:
    """When a wake is due, at the precision ``next_wake_at`` carries."""
    return datetime.fromtimestamp(float(fire_at), timezone.utc)


def waiting_until(fire_at: Optional[float], *, work_running: bool) -> Optional[str]:
    """``next_wake_at`` (ISO-8601 UTC) for a chat whose first armed wake is due
    at ``fire_at``: set only while the chat has nothing to do before then.

    None while background work runs, and None for a wake that is already due:
    its turn is about to start, so the chat is not resting on a clock.
    """
    if fire_at is None or work_running or fire_at <= time.time():
        return None
    return shown_time(fire_at).isoformat()


def create_wakeup(
    *,
    id: str,
    session_id: str,
    prompt: str,
    fire_at: float,
    profile_id: Optional[str] = None,
    project_id: Optional[str] = None,
    reason: Optional[str] = None,
    model: Optional[str] = None,
    source: str = "schedule_wakeup",
    instance_id: Optional[str] = None,
    created_at: Any = None,
    stop_seq: Optional[int] = None,
    owner_asked: Optional[bool] = None,
    overrides: Any = None,
    _conn: Any = None,
) -> Dict[str, Any]:
    """Insert a pending wakeup and return the persisted row as a dict.

    ``model`` is the scheduling turn's effective model; the wake replays it as a
    query-level model override so it never fires on the profile default.

    ``created_at`` and ``stop_seq`` are when the wake was first armed, for a retry
    of it: every rule that sets a wake against a person's message or a Stop reads
    them. ``owner_asked``: the owner asked for the work that armed it, in a
    key's chat (``api_user_scope.OWNER_ASKED_KEY``), and ``overrides`` all the
    settings of that work there (:func:`run_settings`). ``_conn`` writes it in the
    caller's transaction.
    """
    with (nullcontext(_conn) if _conn is not None else get_db()) as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            f"""INSERT INTO pending_wakeups
                (id, session_id, profile_id, project_id, prompt, reason, model,
                 source, instance_id, fire_at, owner_asked, overrides, created_at, stop_seq)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        COALESCE(%s, NOW()), COALESCE(%s, {CURRENT_STOP_SEQ}))""",
            (id, session_id, profile_id, project_id, prompt, reason, model,
             source, instance_id, float(fire_at), owner_asked, stored_settings(overrides), created_at, stop_seq, session_id),
        )
        cursor.execute("SELECT created_at, stop_seq FROM pending_wakeups WHERE id = %s", (id,))
        armed = cursor.fetchone()
    return {
        "id": id,
        "owner_asked": owner_asked,
        "overrides": overrides,
        "session_id": session_id,
        "profile_id": profile_id,
        "project_id": project_id,
        "prompt": prompt,
        "reason": reason,
        "model": model,
        "source": source,
        "instance_id": instance_id,
        "fire_at": float(fire_at),
        "created_at": armed["created_at"],
        "stop_seq": armed["stop_seq"],
    }


def stored_settings(overrides: Any) -> Optional[str]:
    overrides = parse_jsonb(overrides)
    return None if overrides is None else json.dumps(overrides)


def run_settings(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The settings a wake's turn runs with: all those of the work that armed it in
    an API key's chat, else its model."""
    stored = parse_jsonb(row.get("overrides"))
    if isinstance(stored, dict):
        return stored
    return {"model": row["model"]} if row.get("model") else None


def claim_wakeup(wakeup_id: str) -> bool:
    """Atomically claim a wakeup for firing by deleting its row.

    Returns True iff this call won the delete (the row existed and is now gone).
    A losing caller (already fired / claimed by a peer install or a rehydrated
    timer) gets False and must NOT fire.

    A wake a Stop cancelled is gone too, and also gets False: the Stop's own delete
    can time out behind a held row, and this is where any install meets its record
    (``session_stops``). A profile-removed notice is not work, and still goes out.
    """
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "SELECT session_id, source, stop_seq FROM pending_wakeups WHERE id = %s",
            (wakeup_id,),
        )
        row = cursor.fetchone()
        cursor.execute(
            "DELETE FROM pending_wakeups WHERE id = %s", (wakeup_id,)
        )
        deleted = cursor.rowcount
        if not (deleted and deleted > 0):
            return False
        if row and _cancelled_by_stop(cursor, row):
            logger.info("wakeup %s (session %s) dropped: a Stop since it was armed cancelled it",
                        wakeup_id, row["session_id"])
            generation_jobs.wake_stopped(conn, wakeup_id)
            return False
    return True


def current_stop_seq(session_id: str) -> int:
    """The session's Stop sequence now: a wake stamped with it is cancelled by any later Stop."""
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(f"SELECT {CURRENT_STOP_SEQ} AS stop_seq", (session_id,))
        return int(cursor.fetchone()["stop_seq"])


def pending_not_stopped(wakeup_id: str) -> bool:
    """Whether the wake is still pending and no Stop since it was armed cancelled it.

    Read without claiming, for a wake that keeps its row until its turn exists."""
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(f"SELECT 1 FROM pending_wakeups WHERE id = %s AND {_NOT_STOPPED}", (wakeup_id,))
        return cursor.fetchone() is not None


def _cancelled_by_stop(cursor: Any, row: Dict[str, Any]) -> bool:
    """Whether a user Stop came after this wake was armed, and so cancelled it.

    No sequence means an older install armed it and could not place it: it fires
    as it would have there, and a Stop still reaches it by deleting it.
    """
    if row.get("source") == "profile_cancelled" or row.get("stop_seq") is None:
        return False
    cursor.execute("SELECT stop_seq FROM session_stops WHERE session_id = %s",
                   (row["session_id"],))
    latest = cursor.fetchone()
    return latest is not None and int(row["stop_seq"]) < int(latest["stop_seq"])


#: Only one requester's wakes, in an API key's chat.
_REQUESTERS = (" AND (COALESCE(owner_asked, FALSE) = %s OR NOT EXISTS (SELECT 1 FROM sessions s "
               "WHERE s.id = pending_wakeups.session_id AND s.api_user_id IS NOT NULL))")


#: Released after the messages held for a move, whoever sent one.
_AFTER_HELD = ("handoff_resume", "held_peer_promotion")


def outlasting(wakes: Any, sides: Any) -> List[Dict[str, Any]]:
    """The moved ``wakes`` of an API key's chat that messages leave alone: a message
    supersedes the timers of its own requester (``sides``: whether each was the
    owner's), as in :func:`pop_session_wakeups`."""
    return [wake for wake in wakes or []
            if wake.get("source") in _AFTER_HELD or bool(wake.get("owner_asked")) not in sides]


def _supersede_staged(cursor: Any, session_id: str, keep_peer: bool, asked: Optional[bool]) -> None:
    """Supersession also covers wakes staged by a moving chat. This serializes with
    receiver finalization, which locks the same row."""
    if asked is not None:
        cursor.execute(
            "SELECT token, wakes, (SELECT s.api_user_id FROM sessions s WHERE s.id = handoff_wakes.session_id) AS api_key "
            "FROM handoff_wakes WHERE session_id=%s AND finalized=FALSE ORDER BY token FOR UPDATE", (session_id,))
        staged = rows_to_list(list(cursor.fetchall() or []))
        if not staged:
            return
        if staged[0]["api_key"]:
            for row in staged:
                cursor.execute("UPDATE handoff_wakes SET wakes=%s, resume_wait=TRUE WHERE token=%s",
                               (json.dumps(outlasting(parse_jsonb(row["wakes"]), [asked])), row["token"]))
            return
    cursor.execute("UPDATE handoff_wakes SET superseded=TRUE, keep_peer=keep_peer AND %s "
                   "WHERE session_id=%s AND finalized=FALSE", (keep_peer, session_id))


def pop_session_wakeups(
    session_id: str,
    source: Optional[str] = None,
    *,
    exclude_source: Optional[str] = None,
    asked: Optional[bool] = None,
) -> List[str]:
    """Delete a session's pending wakeups and return the deleted row ids.

    The ids are what the caller needs to cancel the matching *in-process*
    timers (:mod:`app.core.wakeup_service` keys its live timer tasks by wakeup
    id), so the delete and the disarm stay in step. Read-then-delete inside one
    connection rather than ``DELETE ... RETURNING`` so the SQLite conformance
    shim runs the same statements as Postgres.

    A peer install's armed timer is unaffected and safe: its
    :func:`claim_wakeup` finds no row and no-ops.

    ``exclude_source`` keeps that source's rows when ``source`` is None.
    A human input (which excludes held_peer_promotion) supersedes timers, not
    the note-bearing handoff_resume or a failed hand-off's notice (sent after the
    held messages it would see as newer). Delete uses no exclusion and retires it.

    ``asked``: in an API key's chat, only wakes the owner asked for (True) or did
    not (False); a chat of the owner's has one requester, so all of them.
    """
    whose, who = ("", ()) if asked is None else (_REQUESTERS, (asked,))
    with get_db() as conn:
        cursor = get_cursor(conn)
        if source is None:
            _supersede_staged(cursor, session_id, exclude_source == "held_peer_promotion", asked)
        if source is None and exclude_source is not None:
            cursor.execute(
                "SELECT id FROM pending_wakeups WHERE session_id = %s "
                "AND (source IS NULL OR source <> %s) "
                + ("AND (source IS NULL OR (source NOT IN ('handoff_resume', 'handoff_failed') "
                   f"AND {_NOT_GENERATION.format(column='source')}))"
                   if exclude_source == "held_peer_promotion" else "") + whose,
                (session_id, exclude_source, *who),
            )
            ids = [r["id"] for r in rows_to_list(list(cursor.fetchall() or []))]
            for wakeup_id in ids:
                cursor.execute(
                    "DELETE FROM pending_wakeups WHERE id = %s", (wakeup_id,)
                )
            return ids
        if source is None:
            cursor.execute(
                "SELECT id FROM pending_wakeups WHERE session_id = %s " + whose,
                (session_id, *who),
            )
        else:
            cursor.execute(
                "SELECT id FROM pending_wakeups WHERE session_id = %s "
                "AND source = %s " + whose,
                (session_id, source, *who),
            )
        ids = [r["id"] for r in rows_to_list(list(cursor.fetchall() or []))]
        if not ids:
            return []
        for wakeup_id in ids:
            cursor.execute("DELETE FROM pending_wakeups WHERE id = %s", (wakeup_id,))
    return ids


def pop_named_wakeups(session_id: str, wake_ids: List[str], handoff_tokens: List[str]) -> List[str]:
    """A Stop's cancel: only the wakes and staged moves its receipt names.

    Returns the ids it deleted. One the Stop did not name is a newer turn's.
    """
    with get_db() as conn:
        cursor = get_cursor(conn)
        for token in handoff_tokens:
            cursor.execute("UPDATE handoff_wakes SET superseded=TRUE, keep_peer=FALSE "
                           "WHERE token=%s AND session_id=%s AND finalized=FALSE",
                           (token, session_id))
        deleted = []
        for wakeup_id in wake_ids:
            cursor.execute("DELETE FROM pending_wakeups WHERE id=%s AND session_id=%s",
                           (wakeup_id, session_id))
            if cursor.rowcount and cursor.rowcount > 0:
                deleted.append(wakeup_id)
                generation_jobs.wake_stopped(conn, wakeup_id)
    return deleted


def superseded_by_person(wakeup_id: str) -> bool:
    """Whether a person has sent a message since this wake was armed.

    Their send cancels the wake, but that delete can time out behind a held row
    and the send goes on. This is the same rule read at the wake's own firing,
    with the same exemptions as the send's cancel, and in an API key's chat the
    same rule: only a message of the wake's own requester. A plain read, so no row
    lock holds it up.
    """
    newer = ("FROM pending_wakeups w JOIN turns t ON t.session_id=w.session_id "
             "LEFT JOIN sessions s ON s.id=w.session_id "
             "WHERE w.id=%s AND t.created_at>w.created_at "
             "AND t.payload ->> 'person_input' IS NOT NULL "
             "AND (w.source IS NULL OR (w.source NOT IN ('held_peer_promotion', 'handoff_resume', 'handoff_failed') "
             f"AND {_NOT_GENERATION.format(column='w.source')})) ")
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(f"SELECT s.api_user_id, w.owner_asked {newer} LIMIT 1", (wakeup_id,))
        found = cursor.fetchone()
        if found is None or not found["api_user_id"]:
            return found is not None
        from app.core.api_user_scope import owner_asked

        cursor.execute(f"SELECT t.source, t.payload {newer}", (wakeup_id,))
        return any(owner_asked(parse_jsonb(row["payload"]) or {}, row["source"]) == bool(found["owner_asked"])
                   for row in cursor.fetchall())


def take_session_wakeups(
    session_id: str, source: str, split: Optional[Callable[[str], Tuple[str, str]]] = None,
) -> List[Dict[str, Any]]:
    """Delete a session's pending wakeups of one ``source``; return the rows.

    Oldest ``fire_at`` first. Each row is deleted by id, so a row inserted
    after the read is left for the next caller, and a row a timer already
    claimed is simply not returned. Nor is one a Stop cancelled.

    ``split`` divides a prompt into ``(taken, left)``. A row with something left
    stays with that as its prompt, and is returned with what was taken and
    ``left`` set. All of it is one transaction: a failure takes nothing.
    """
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "SELECT * FROM pending_wakeups WHERE session_id = %s "
            "AND source = %s ORDER BY fire_at ASC",
            (session_id, source),
        )
        rows = rows_to_list(list(cursor.fetchall() or []))
        taken = []
        for row in rows:
            part, left = split(str(row.get("prompt") or "")) if split else (None, "")
            if left and not _cancelled_by_stop(cursor, row):
                if part:
                    cursor.execute("UPDATE pending_wakeups SET prompt = %s WHERE id = %s AND prompt = %s",
                                   (left, row["id"], row["prompt"]))
                    if cursor.rowcount and cursor.rowcount > 0:
                        taken.append({**row, "prompt": part, "left": True})
                continue
            cursor.execute(
                "DELETE FROM pending_wakeups WHERE id = %s", (row["id"],)
            )
            if cursor.rowcount and cursor.rowcount > 0 and not _cancelled_by_stop(cursor, row):
                taken.append(row)
    return taken


def merge_session_wakeup(
    *,
    id: str,
    session_id: str,
    source: str,
    prompt: str,
    fire_at: float,
    prepend: bool = False,
    profile_id: Optional[str] = None,
    project_id: Optional[str] = None,
    reason: Optional[str] = None,
    model: Optional[str] = None,
    instance_id: Optional[str] = None,
    clean: Callable[[str], str] = str,
    _conn: Any = None,
) -> tuple[Dict[str, Any], List[str]]:
    """Fold a session's pending wakeups of one ``source`` into one new row.

    In one transaction: delete the existing rows, then insert one row whose
    prompt is theirs (oldest ``fire_at`` first) joined with ``prompt`` by a
    blank line (``prompt`` goes first when ``prepend``), and whose ``fire_at``
    is the earliest of theirs, or ``fire_at`` when there were none. A row a
    timer claimed before the delete is not folded in, so its text is never
    written twice; no crash between the delete and the insert can lose the
    old text. A row a Stop cancelled is deleted without being folded in: the new
    row belongs after that Stop, and the old text must not come back with it.
    Returns the new row and the ids of the rows it replaced. ``clean`` is applied
    to each row's own prompt before it is joined with another.
    ``_conn`` joins a caller's transaction (a queued row moved into the store).
    """
    with (nullcontext(_conn) if _conn is not None else get_db()) as conn:
        cursor = get_cursor(conn)
        # One arm boundary for both filtering and stamping. A Stop after this
        # read cancels the entire merge, even if its insert happens after Stop.
        cursor.execute(f"SELECT {CURRENT_STOP_SEQ} AS stop_seq", (session_id,))
        stop_seq = int(cursor.fetchone()["stop_seq"])
        cursor.execute(
            "SELECT * FROM pending_wakeups "
            "WHERE session_id = %s AND source = %s "
            "AND (stop_seq IS NULL OR stop_seq <= %s) ORDER BY fire_at ASC",
            (session_id, source, stop_seq),
        )
        existing = rows_to_list(list(cursor.fetchall() or []))
        replaced, kept = [], []
        for row in existing:
            cursor.execute(
                "DELETE FROM pending_wakeups WHERE id = %s "
                "AND (stop_seq IS NULL OR stop_seq <= %s)", (row["id"], stop_seq)
            )
            if cursor.rowcount and cursor.rowcount > 0:
                replaced.append(row)
                if (row.get("source") == "profile_cancelled" or row.get("stop_seq") is None
                        or int(row["stop_seq"]) >= stop_seq):
                    kept.append(row)
        texts = [clean(str(r.get("prompt") or "")) for r in kept]
        parts = [prompt, *texts] if prepend else [*texts, prompt]
        text = "\n\n".join(p.strip() for p in parts if p and p.strip())
        if kept:
            fire_at = min(float(r.get("fire_at") or 0.0) for r in kept)
        cursor.execute(
            """INSERT INTO pending_wakeups
                (id, session_id, profile_id, project_id, prompt, reason, model,
                 source, instance_id, fire_at, stop_seq)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s)""",
            (id, session_id, profile_id, project_id, text, reason, model,
             source, instance_id, float(fire_at), stop_seq),
        )
        cursor.execute("SELECT created_at, stop_seq FROM pending_wakeups WHERE id = %s", (id,))
        armed = cursor.fetchone()
    row = {
        "id": id,
        "session_id": session_id,
        "profile_id": profile_id,
        "project_id": project_id,
        "prompt": text,
        "reason": reason,
        "model": model,
        "source": source,
        "instance_id": instance_id,
        "fire_at": float(fire_at),
        "created_at": armed["created_at"],
        "stop_seq": armed["stop_seq"],
    }
    return row, [str(r["id"]) for r in replaced]


def sessions_with_wakeup_text(source: str, needle: str) -> List[str]:
    """Sessions holding a ``source`` row whose prompt contains ``needle``."""
    escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "SELECT DISTINCT session_id FROM pending_wakeups WHERE source = %s "
            "AND prompt LIKE %s ESCAPE '\\'",
            (source, f"%{escaped}%"),
        )
        return [r["session_id"] for r in rows_to_list(list(cursor.fetchall() or []))]


def get_session_wakeups(session_id: str, source: Optional[str] = None) -> List[Dict[str, Any]]:
    """A session's pending wakeups (all, or of one ``source``), oldest ``fire_at`` first.

    Not one a Stop cancelled and could not delete: it is not pending, and must not
    travel with a hand-off to a worker that never saw the Stop.
    """
    with get_db() as conn:
        cursor = get_cursor(conn)
        if source is None:
            cursor.execute(
                f"SELECT * FROM pending_wakeups WHERE session_id = %s AND {_NOT_STOPPED} "
                f"ORDER BY fire_at ASC",
                (session_id,),
            )
        else:
            cursor.execute(
                "SELECT * FROM pending_wakeups WHERE session_id = %s "
                f"AND source = %s AND {_NOT_STOPPED} ORDER BY fire_at ASC",
                (session_id, source),
            )
        return rows_to_list(list(cursor.fetchall() or []))


def delete_session_wakeups(session_id: str, source: Optional[str] = None) -> int:
    """Delete a session's pending wakeups (optionally only of one ``source``).

    Returns the number of rows removed. Used to keep the watchdog idempotent
    (clear a stale idle nudge) and to tidy up when a session is deleted. Thin
    count-returning wrapper over :func:`pop_session_wakeups`.
    """
    return len(pop_session_wakeups(session_id, source))


def get_pending_wakeups(instance_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Return pending wakeups (all, or scoped to one install), oldest fire first.

    Boot rehydration passes this install's id so a shared-DB fleet re-arms only
    its own wakeups; each install owns the sessions it pooled.
    """
    with get_db() as conn:
        cursor = get_cursor(conn)
        if instance_id is None:
            cursor.execute(
                "SELECT * FROM pending_wakeups ORDER BY fire_at ASC"
            )
        else:
            cursor.execute(
                "SELECT * FROM pending_wakeups WHERE instance_id = %s "
                "ORDER BY fire_at ASC",
                (instance_id,),
            )
        rows = cursor.fetchall() or []
    return rows_to_list(list(rows))


def session_has_pending(session_id: str, source: Optional[str] = None) -> bool:
    """True iff the session has a pending wakeup (optionally of one ``source``)."""
    with get_db() as conn:
        cursor = get_cursor(conn)
        if source is None:
            cursor.execute(
                "SELECT 1 FROM pending_wakeups WHERE session_id = %s LIMIT 1",
                (session_id,),
            )
        else:
            cursor.execute(
                "SELECT 1 FROM pending_wakeups WHERE session_id = %s "
                "AND source = %s LIMIT 1",
                (session_id, source),
            )
        return cursor.fetchone() is not None


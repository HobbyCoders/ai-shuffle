"""Append-only per-session event log (v2 core).

Every observable thing that happens in a session is recorded here as an ordered
event. Sequence numbers (``seq``) are dense and monotonic per session, allocated
atomically through the ``session_event_counters`` companion table so a batched
append reserves a contiguous ``[first_seq, last_seq]`` range in one statement.

Appends are optionally *fenced* by the owning run's ``fence_token`` (see
``app.db.runs``): a runner that has been superseded — its run no longer
``active`` or its token bumped — is rejected with :class:`FenceViolation` before
any rows are written, so a stale/lost runner can never interleave events.

The log is append-only by design: there are deliberately no delete/truncate
helpers. Readers tail by ``seq > from_seq``. A best-effort ``pg_notify`` on the
``session_events`` channel wakes the gateway; delivery must not depend on it (the
gateway also polls), and ``pg_notify`` does not exist on the SQLite test shim, so
the notify is guarded and non-fatal. It is sent in its own transaction after the
events commit (:func:`send_wake`), never inside theirs: see that function.

The ONE exception to "append-only" is :func:`compact_session_deltas` — a
retention pass for idle sessions that is *lossless by construction*: it
performs exactly the merge the SSE replay already performs at read time
(``app.api.events._coalesce_deltas``), so the bytes a client receives are
unchanged. Nothing is ever deleted that a replay would have delivered. See its
docstring for the full safety argument.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import psycopg2
import psycopg2.extensions

from app.db.base import get_db, get_event_db, rows_to_list

# Same Postgres-illegal code-point scrub the Postgres session store applies at its
# own JSON boundary — see the comment block above ``_PG_ILLEGAL_RE`` there for
# why NUL and lone surrogates have to go before an INSERT sees them.
from app.core.pg_session_store import _scrub_pg_illegal
from app.core.transcript_replay import reader_epoch

logger = logging.getLogger(__name__)

NOTIFY_CHANNEL = "session_events"
COMPACTION_AUDIT_PREFIX_LIMIT = 100

# Post-commit wake for the worker network, installed by
# ``app.network.startup`` (app.db never imports app.network). Called with
# ``(session_id, collection)`` after a local write to a session's events,
# prompts or run state commits, so peers see it without waiting for the
# scanner's idle backoff. It must be cheap and must not touch the database.
_session_write_hook: Optional[Callable[[str, str], None]] = None


def set_session_write_hook(hook: Optional[Callable[[str, str], None]]) -> None:
    global _session_write_hook
    _session_write_hook = hook


def notify_session_write(session_id: Optional[str], collection: str) -> None:
    """Tell the network a session's shared state changed. Never raises."""
    if session_id:
        from app.services.attention_dispatcher import wake
        wake(session_id)
    hook = _session_write_hook
    if hook is None or not session_id:
        return
    try:
        hook(session_id, collection)
    except Exception:
        logger.debug("Session write hook failed for %s", session_id, exc_info=True)


def send_wake(session_id: str, max_seq: int, *, recheck_log: bool = False) -> None:
    """Wake session readers, after the events are committed. Never raises.

    PostgreSQL takes one server-wide lock when a transaction that issued NOTIFY
    commits and holds it through that commit's WAL flush. A notify inside an
    event transaction therefore made every other event commit queue behind one
    slow flush until ``lock_timeout`` cancelled it, ending that agent's turn
    (#1065). A transaction that only notifies writes no WAL it must flush, so it
    holds the lock for microseconds and can only ever lose its own wake.

    All app mirror notifications use this post-commit path too. An external
    notifier can still hold the lock, so the wait stays short. A failed wake
    reaches this process directly and is retried once in a bounded, coalescing
    background batch. Delivery remains best effort; the periodic re-sync is
    the final fallback if the retry fails or its bounded queue is full.

    A quiet worker sends at once, on this thread. While one send is under way the
    others join the next batch, so a hundred streaming agents share a handful of
    notify transactions instead of paying for one per event batch.
    """
    collected = getattr(_wake_scope, "wakes", None)
    if collected is not None:
        _merge_wake(collected, session_id, max_seq, recheck_log)
        return
    _dispatch_wakes({session_id: (max_seq, recheck_log)})


_wake_scope = threading.local()


@contextmanager
def one_wake():
    """Send the wakes this thread asks for inside as one, at the end.

    For a transaction that writes many events one by one: each asks for a wake
    of its own once it commits, and each would be a notify transaction.
    """
    if getattr(_wake_scope, "wakes", None) is not None:
        yield
        return
    _wake_scope.wakes = wakes = {}
    try:
        yield
    finally:
        _wake_scope.wakes = None
        if wakes:
            _dispatch_wakes(wakes)


def _dispatch_wakes(wakes: Dict[str, Tuple[int, bool]]) -> None:
    global _wakes_sending
    with _wake_lock:
        if _wakes_sending:
            for session_id, wake in wakes.items():
                _merge_wake(_wakes_waiting, session_id, *wake)
            return
        _wakes_sending = True
    _send_wakes(wakes)
    with _wake_lock:
        if not _wakes_waiting:
            _wakes_sending = False
            return
    # Not here: the caller is a turn's own write and must not drain everyone else's.
    try:
        threading.Thread(target=_drain_wakes, name="event-wake", daemon=True).start()
    except RuntimeError:  # no thread to be had
        _drain_wakes()


_WAKE_BATCH_SECONDS = 0.01
_wake_lock = threading.Lock()
_wakes_sending = False
# session_id -> (highest seq, recheck_log): one entry per session, so never more
# than the sessions being written right now.
_wakes_waiting: Dict[str, Tuple[int, bool]] = {}


def _merge_wake(waiting: Dict[str, Tuple[int, bool]], session_id: str, max_seq: int,
                recheck_log: bool) -> None:
    """Keep a session's highest cursor and never discard a log-recheck hint."""
    seq, recheck = waiting.get(session_id, (max_seq, False))
    waiting[session_id] = (max(max_seq, seq), recheck_log or recheck)


def _drain_wakes() -> None:
    global _wakes_sending
    while True:
        time.sleep(_WAKE_BATCH_SECONDS)
        with _wake_lock:
            if not _wakes_waiting:
                _wakes_sending = False
                return
            batch = dict(_wakes_waiting)
            _wakes_waiting.clear()
        _send_wakes(batch)


def _wake_payload(session_id: str, max_seq: int, recheck_log: bool) -> str:
    body: Dict[str, Any] = {"session_id": session_id, "max_seq": max_seq}
    if recheck_log:
        body["recheck_log"] = True
    return json.dumps(body)


# One notify-only transaction for a whole batch: a held lock costs one 250ms
# wait, not one per session.
_WAKE_SQL = ("SELECT set_config('lock_timeout', '250ms', true), pg_notify(%s, payload) "
             "FROM unnest(%s::text[]) AS wake(payload)")


def _send_wakes(wakes: Dict[str, Tuple[int, bool]]) -> None:
    """One notify transaction for these sessions. Never raises."""
    payloads = [_wake_payload(sid, *wake) for sid, wake in wakes.items()]
    try:
        with get_db() as conn:
            try:
                conn.cursor().execute(_WAKE_SQL, (NOTIFY_CHANNEL, payloads))
            except psycopg2.Error:
                raise
            except Exception:  # pg_notify is absent on the SQLite test shim
                logger.debug("pg_notify on %s failed (non-fatal)", NOTIFY_CHANNEL, exc_info=True)
    except Exception as exc:
        logger.debug("pg_notify on %s failed (non-fatal)", NOTIFY_CHANNEL, exc_info=True)
        if isinstance(exc, psycopg2.Error):
            for (session_id, (max_seq, recheck_log)), payload in zip(wakes.items(), payloads):
                _retry_wake(session_id, max_seq, recheck_log)
                try:
                    from app.core.event_gateway import get_gateway

                    get_gateway()._handle_payload(payload)
                except Exception:
                    logger.debug("Local wake failed for %s", session_id, exc_info=True)


# A single short-lived daemon, not one timer/thread per lost event. A burst for
# one session keeps its highest cursor and never discards a log-recheck hint.
_wake_retry_lock = threading.Lock()
_wake_retries: Dict[str, Tuple[int, bool]] = {}
_wake_retry_running = False


def _retry_wake(session_id: str, max_seq: int, recheck_log: bool) -> None:
    global _wake_retry_running
    with _wake_retry_lock:
        if session_id not in _wake_retries and len(_wake_retries) >= 1024:
            logger.warning("Wake retry queue full; readers will use periodic re-sync")
            return
        _merge_wake(_wake_retries, session_id, max_seq, recheck_log)
        if not _wake_retry_running:
            _wake_retry_running = True
            try:
                threading.Thread(target=_resend_wakes, name="event-wake-retry", daemon=True).start()
            except Exception:
                _wake_retry_running = False
                logger.warning("Cannot start wake retry; readers will use periodic re-sync", exc_info=True)


def _resend_wakes() -> None:
    global _wake_retry_running
    while True:
        time.sleep(0.5)
        with _wake_retry_lock:
            pending = dict(_wake_retries)
            _wake_retries.clear()
        payloads = [_wake_payload(sid, *wake) for sid, wake in pending.items()]
        try:
            with get_db() as conn:
                conn.cursor().execute(_WAKE_SQL, (NOTIFY_CHANNEL, payloads))
        except Exception:
            logger.warning("Wake retry failed; readers will use periodic re-sync", exc_info=True)
        with _wake_retry_lock:
            if not _wake_retries:
                _wake_retry_running = False
                return


# Streamed output and progress ticks of a running turn. A batch of only these
# commits without waiting for the disk (``base.skip_flush_wait``): the conversation
# node or turn ending that follows does wait, and makes them durable with it.
# A tool call, its result and token usage are not here: they record something that
# already happened outside the database, sometimes nowhere else.
PROGRESS_EVENT_TYPES = frozenset({
    "assistant.text_delta", "assistant.thinking_delta", "tool.input_delta",
    "tool.started", "turn.provider_alive", "subagent.progress", "team.member_progress",
})


class FenceViolation(Exception):
    """Raised when an append is rejected because the run fence no longer holds
    (run missing, not active, or token superseded)."""


class SessionMissingError(ValueError):
    """The counter-serialized writer lost admission to session deletion."""


def _require_session(cursor: Any, session_id: str, *, events=None) -> None:
    """Recheck AFTER the counter lock, with a fresh READ COMMITTED snapshot.

    Delete takes that same lock before removing the session. Its commit may
    have won while our counter upsert waited, so the upsert alone is not proof
    that the session still exists. Raising unwinds the writer transaction,
    including a counter recreated by the upsert.
    """
    cursor.execute("SELECT id FROM sessions WHERE id = %s", (session_id,))
    if cursor.fetchone() is not None:
        return
    # Stop's durable warning outbox intentionally survives chat deletion. Only
    # replaying its EXACT stored warning may cross that boundary: no caller flag,
    # backfill/copy exemption, arbitrary subtype or forged payload grants access.
    if events and len(events) == 1:
        event = events[0]
        if event.get("type") == "system.note" and event.get("id"):
            cursor.execute("SELECT session_id, data FROM stop_incomplete_notices WHERE id=%s",
                           (event["id"],))
            notice = cursor.fetchone()
            if notice and notice["session_id"] == session_id and event == {
                "id": event["id"], "type": "system.note",
                "payload": {"subtype": "stop_incomplete", "data": _parse_payload(notice["data"])},
            }:
                return
    raise SessionMissingError(f"session {session_id!r} does not exist")


def _parse_payload(raw: Any) -> Dict[str, Any]:
    """Parse the payload field, handling both str (test shim TEXT) and dict."""
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return raw if isinstance(raw, dict) else {}


# Same bounded recovery window as the async recorder. No caller-owned
# transaction may be retried here: its preceding work belongs to the caller.
LOCK_RETRY_DELAYS_SECONDS = (0.1, 0.25, 0.5, 1.0, 2.0, 4.0)


def append_events_with_lock_retry(
    session_id: str,
    events: List[Dict[str, Any]],
    run_id: Optional[str] = None,
    fence_token: Optional[int] = None,
) -> Tuple[int, int]:
    """Recover standalone synchronous writes only from server-confirmed rollback.

    Each attempt owns a fresh transaction and rechecks the run fence. Connection
    loss, statement timeout and every other uncertain outcome propagate without
    replay, even for events with stable IDs.
    """
    return with_lock_retry(session_id, len(events), lambda: append_events(
        session_id, events, run_id=run_id, fence_token=fence_token))


def with_lock_retry(session_id: str, count: int, write: Callable[[], Any]) -> Any:
    """Run ``write``, one whole transaction, again after a confirmed lock timeout."""
    for delay in (*LOCK_RETRY_DELAYS_SECONDS, None):
        try:
            return write()
        except psycopg2.errors.LockNotAvailable:
            if delay is None:
                raise
            logger.warning("lock timeout writing %d event(s) for %s; rolled back, retrying in %.2fs",
                           count, session_id, delay)
            time.sleep(delay)


def append_events_in(conn: Any, session_id: str, events: List[Dict[str, Any]]) -> None:
    """Append in the caller's transaction, and tell the network once it commits."""
    from app.db.base import after_commit

    append_events(session_id, events, _conn=conn)
    after_commit(conn, lambda: notify_session_write(session_id, "session_events"))


def append_events(
    session_id: str,
    events: List[Dict[str, Any]],
    run_id: Optional[str] = None,
    fence_token: Optional[int] = None,
    *,
    _conn: Any = None,
) -> Tuple[int, int]:
    """Append a batch of events, returning the ``(first_seq, last_seq)`` range.

    All work happens in one transaction: fence check, atomic seq allocation and
    row inserts. A best-effort wake follows the commit. Raises :class:`FenceViolation` if a
    supplied ``run_id`` no longer owns the session, ``ValueError`` if ``events``
    is empty, the session no longer exists, or ``run_id`` has no ``fence_token``.

    An optional stable ``id`` makes replay inserts idempotent. Duplicate IDs
    still reserve sequence slots; the returned range is the allocation, not
    a guarantee of one new row per slot (replay cursors allow gaps). Task updates
    stamped with an older incarnation than the durable card are also omitted.
    That check holds the counter lock through insertion, so a restart cannot
    race it, even when admission to the database blocked after a caller's check.
    Legacy updates without a token remain unfenced.
    """
    if not events:
        raise ValueError("events must be non-empty")
    if run_id is not None and fence_token is None:
        raise ValueError("fence_token is required when run_id is provided")

    n = len(events)
    progress = all(event["type"] in PROGRESS_EVENT_TYPES for event in events)
    # With a caller-owned transaction, the caller also sends the post-commit
    # network wake; the reader wake below waits for that caller's commit.
    with (get_event_db(progress=progress) if _conn is None else nullcontext(_conn)) as conn:
        cursor = conn.cursor()

        # 1. Fence check — reject a stale/superseded runner before writing.
        if run_id is not None:
            cursor.execute(
                "SELECT state, fence_token FROM runs WHERE id = %s FOR SHARE",
                (run_id,),
            )
            row = cursor.fetchone()
            actual = None if row is None else row["fence_token"]
            if row is None or row["state"] != "active" or actual != fence_token:
                raise FenceViolation(
                    f"fence violation for session {session_id!r} run {run_id!r}: "
                    f"expected active token {fence_token!r}, got "
                    f"state={None if row is None else row['state']!r} "
                    f"token={actual!r}"
                )

        # 2. Allocate N contiguous seqs atomically.
        cursor.execute(
            "INSERT INTO session_event_counters (session_id, next_seq) "
            "VALUES (%s, %s) "
            "ON CONFLICT (session_id) DO UPDATE "
            "SET next_seq = session_event_counters.next_seq + %s "
            "RETURNING next_seq",
            (session_id, n, n),
        )
        last_seq = int(cursor.fetchone()["next_seq"])
        first_seq = last_seq - n + 1
        _require_session(cursor, session_id, events=events)

        # 3. Insert one row per event.
        params = [
            (
                event.get("id") or str(uuid.uuid4()),
                session_id,
                first_seq + i,
                run_id,
                event.get("turn_id"),
                event["type"],
                json.dumps(_scrub_pg_illegal(event.get("payload", {}))),
                event.get("command_id"),
            )
            for i, event in enumerate(events)
        ]
        from app.db.base import after_commit
        from app.db.sessions import is_user_message, _record_user_message

        insert_sql = (
            "INSERT INTO session_events "
            "(id, session_id, seq, run_id, turn_id, event_type, payload, command_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (id) DO NOTHING"
        )
        user_params, other_params = [], []
        for event, values in zip(events, params):
            target = user_params if (
                event["type"] == "message.user"
                and is_user_message("user", event.get("payload"))
            ) else other_params
            target.append(values)
        # Only genuinely inserted events may project a question or invalidate
        # a suggestion: a stable-id replay is not fresh activity/completion.
        inserted_other = False
        activity_seq = completion_seq = 0
        for values in other_params:
            if values[5] == "task.updated":
                payload = _parse_payload(values[6])
                incarnation = payload.get("task_incarnation")
                if incarnation and payload.get("task_id"):
                    # The counter UPDATE above serializes every event writer.
                    # Read AFTER that lock, and retain it through the INSERT.
                    # Per-start tokens are monotonically increasing UTC ISO
                    # timestamps (TaskRegistry.start_task), including on clock
                    # rollback. MAX also tolerates older out-of-order history;
                    # untagged legacy events neither fence nor erase the fence.
                    cursor.execute(
                        "SELECT MAX(payload->>'task_incarnation') AS incarnation "
                        "FROM session_events WHERE session_id = %s "
                        "AND event_type = 'task.updated' AND payload->>'task_id' = %s",
                        (session_id, payload["task_id"]),
                    )
                    current = cursor.fetchone()["incarnation"]
                    if current and incarnation < current:
                        continue
            cursor.execute(insert_sql + " RETURNING seq", values)
            inserted = cursor.fetchone()
            if inserted is not None:
                inserted_other = True
                if values[5] == "turn.started":
                    activity_seq = max(activity_seq, int(inserted["seq"]))
                elif values[5] == "turn.completed":
                    completion_seq = max(completion_seq, int(inserted["seq"]))
        # The event log is authoritative on the EXECUTING worker. API, relay,
        # connector and automation turns need not have a legacy message row.
        # RETURNING distinguishes delivery from a retry of a stable event id;
        # backfills/copies use separate helpers and never advance the revision.
        user_seq = None
        for values in user_params:
            cursor.execute(insert_sql + " RETURNING seq", values)
            inserted = cursor.fetchone()
            if inserted is not None:
                user_seq = int(inserted["seq"])
        question_notify = None
        if inserted_other or user_seq is not None:
            from app.db.session_questions import record_question

            # Rewinds retain the log epoch but remove causal user anchors in
            # the discarded branch. The question projection reads surviving
            # prose only. Both writes share the append transaction.
            cursor.execute(
                "SELECT seq, payload FROM session_events WHERE session_id = %s "
                "AND seq >= %s AND seq <= %s AND event_type = 'transcript.rewound' ORDER BY seq",
                (session_id, first_seq, last_seq),
            )
            rewinds = cursor.fetchall()
            for rewind in rewinds:
                cut = _parse_payload(rewind["payload"]).get("from_seq")
                if isinstance(cut, int) and not isinstance(cut, bool):
                    cursor.execute(
                        "UPDATE sessions SET last_user_message_seq = NULL, last_user_message_epoch = NULL "
                        "WHERE id = %s AND last_user_message_seq >= %s AND last_user_message_seq < %s",
                        (session_id, cut, rewind["seq"]),
                    )
                    if user_seq is not None and cut <= user_seq < rewind["seq"]:
                        user_seq = None
            if user_seq is None:
                question_notify = record_question(cursor, session_id, force_notify=bool(rewinds))
            # Otherwise _record_user_message projects it while writing the row,
            # then captures both pairs in the single user-activity broadcast.
        if user_seq is not None:
            now = datetime.now(timezone.utc).isoformat()
            notify = _record_user_message(cursor, session_id, "user", now, seq=user_seq)
            if notify:
                after_commit(conn, notify)
            activity_seq = max(activity_seq, user_seq)
        elif question_notify:
            after_commit(conn, question_notify)
        # Both user and question session-row updates precede the suggestion
        # advisory lock. Nothing below may update the session row under it.
        if activity_seq or completion_seq:
            from app.db import composer_suggestions

            if activity_seq:
                composer_suggestions.supersede(conn, session_id)
            if completion_seq > activity_seq:
                composer_suggestions.complete(conn, session_id)

        # 4. Wake readers only once this commits, and never from inside it.
        if _conn is not None:
            after_commit(conn, lambda: send_wake(session_id, last_seq))

    # Outside the block: the commit is done, and neither the event write slot
    # nor a connection is held while the wake runs.
    if _conn is None:
        notify_session_write(session_id, "session_events")
        send_wake(session_id, last_seq)
    return first_seq, last_seq


def raise_counters_to_log(cursor: Any) -> int:
    """Raise every missing or lagging counter to its session's highest ``seq``.

    Each writer keeps its own session's counter there. A copy of the rows made
    outside them (an import, an older build's one) may not have. A counter that
    is ahead stays. One index probe per session; writes only what it repairs.
    """
    cursor.execute("""
        INSERT INTO session_event_counters (session_id, next_seq)
        WITH heads AS MATERIALIZED (
            SELECT s.id AS session_id,
                (SELECT MAX(e.seq) FROM session_events e WHERE e.session_id = s.id) AS top
            FROM sessions s)
        SELECT h.session_id, h.top FROM heads h
        LEFT JOIN session_event_counters k ON k.session_id = h.session_id
        WHERE h.top > COALESCE(k.next_seq, -1)
        ORDER BY h.session_id
        ON CONFLICT (session_id) DO UPDATE SET next_seq = CASE
            WHEN session_event_counters.next_seq > EXCLUDED.next_seq THEN session_event_counters.next_seq
            ELSE EXCLUDED.next_seq END""")
    return max(0, cursor.rowcount or 0)


def can_backfill_events(session_id: str, *, allow_empty: bool = True, _conn: Any = None) -> bool:
    """Whether the log is empty or contains only cancellation events (a peer
    cancelled from the queue, or a queued send withdrawn: neither has a row).

    A reconnect uses ``allow_empty=False``: a cancellation-only log may still
    need history, but an empty log cannot validate a client's existing cursor.
    This is only a hint outside the counter lock; the writer rechecks it there.
    """
    populated = "" if allow_empty else (
        " AND EXISTS (SELECT 1 FROM session_events WHERE session_id = %s)"
    )
    params = (session_id,) if allow_empty else (session_id, session_id)
    with (get_db() if _conn is None else nullcontext(_conn)) as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT NOT EXISTS (SELECT 1 FROM session_events WHERE session_id = %s "
            "AND event_type NOT IN ('queue.cancelled', 'queued_message.withdrawn'))"
            + populated + " AS eligible", params,
        )
        return bool(cursor.fetchone()["eligible"])


def append_backfill_events(
    session_id: str,
    events: List[Dict[str, Any]],
) -> Optional[Tuple[int, int]]:
    """Append legacy history once, after any cancellation-only prefix.

    Cancellation has no transcript row and cannot mark history as imported.
    Any other existing event refuses backfill, returning ``None``. The counter
    lock serializes this check and allocation against recorders, cancellation,
    and competing backfills. The check runs in a separate statement AFTER the
    lock is acquired so a writer that waited sees the preceding writer's events.

    Returns the ``(first_seq, last_seq)`` range, with unfenced ``run_id=None``.
    Raises ``ValueError`` if ``events`` is empty or the session no longer exists.
    """
    if not events:
        raise ValueError("events must be non-empty")

    n = len(events)
    with get_db() as conn:
        cursor = conn.cursor()

        cursor.execute(
            "INSERT INTO session_event_counters (session_id, next_seq) VALUES (%s, 0) "
            "ON CONFLICT (session_id) DO NOTHING", (session_id,),
        )
        cursor.execute(
            "SELECT next_seq FROM session_event_counters WHERE session_id = %s FOR UPDATE",
            (session_id,),
        )
        cursor.fetchone()
        _require_session(cursor, session_id)
        if not can_backfill_events(session_id, _conn=conn):
            return None
        cursor.execute(
            "UPDATE session_event_counters SET next_seq = next_seq + %s "
            "WHERE session_id = %s RETURNING next_seq", (n, session_id),
        )
        last_seq = int(cursor.fetchone()["next_seq"])
        first_seq = last_seq - n + 1

        # Insert one row per event — always unfenced (run_id=None).
        params = [
            (
                str(uuid.uuid4()),
                session_id,
                first_seq + i,
                None,
                event.get("turn_id"),
                event["type"],
                json.dumps(_scrub_pg_illegal(event.get("payload", {}))),
                event.get("command_id"),
            )
            for i, event in enumerate(events)
        ]
        cursor.executemany(
            "INSERT INTO session_events "
            "(id, session_id, seq, run_id, turn_id, event_type, payload, command_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            params,
        )

    send_wake(session_id, last_seq)
    return first_seq, last_seq


_EVENT_COLUMNS = (
    "id", "session_id", "seq", "run_id", "turn_id", "event_type", "payload",
    "command_id", "created_at",
)


def get_events(
    session_id: str, from_seq: int = 0, limit: int = 500,
    event_types: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    """Return events with ``seq > from_seq`` ordered ascending, up to ``limit``,
    of ``event_types`` only when given."""
    of_types = f"AND event_type IN ({', '.join(['%s'] * len(event_types))}) " if event_types else ""
    with get_db() as conn:
        # Plain tuples: a full replay reads every row of the log, and the dict
        # cursor's per-key writes were a third of that time.
        cursor = conn.cursor(cursor_factory=psycopg2.extensions.cursor)
        cursor.execute(
            f"SELECT {', '.join(_EVENT_COLUMNS)} FROM session_events "
            f"WHERE session_id = %s AND seq > %s {of_types}ORDER BY seq ASC LIMIT %s",
            (session_id, from_seq, *(event_types or ()), limit),
        )
        rows = [
            dict(zip(_EVENT_COLUMNS, row)) if isinstance(row, tuple) else dict(row)
            for row in cursor.fetchall()
        ]
    for row in rows:
        row["payload"] = _parse_payload(row.get("payload"))
    return rows


# How much of a long chat its first paint needs (get_tail_window_start). The
# byte figure counts stored payload text, close to what the feed then sends.
TAIL_WINDOW_TURNS = 30
TAIL_WINDOW_BYTES = 4 * 1024 * 1024
# Leaving out less than this saves nothing the reader could notice, and a chat
# loaded whole never has to load its older part later.
TAIL_WINDOW_MIN_SKIPPED_ROWS = 1000
_TAIL_SCAN_PAGE = 500
# As in the page's startedSessionId (frontend/src/lib/utils/background-work.ts).
_STARTED_SESSION = re.compile(r'"session_id"\s*:\s*"[^"]+"')
# Every other task state reads as running (TASK_STATE_MAP in the reducer).
_ENDED_TASK_STATES = (
    "completed", "done", "success", "failed", "error", "killed", "cancelled",
)


def _oldest_open_owner(session_id: str) -> Optional[int]:
    """Seq of the oldest thing still open in this log, or ``None`` when all is done.

    Open means the page lists it or lets the owner act on it: a background
    task, subagent or swarm whose last ``task.updated`` is not an end, and an
    unanswered question or approval. A prompt row whose request never reached
    the log has no place in it, so it counts as seq 0 and no window covers it.
    """
    from app.db.interactions import get_pending_interactions

    pending = [
        "interaction-requested:" + row["id"]
        for row in get_pending_interactions(session_id)
        if row["kind"] in ("permission", "question")
    ]
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT MIN(first_seq) AS seq FROM ("
            "SELECT payload->>'state' AS state, "
            "MIN(seq) OVER (PARTITION BY payload->>'task_id') AS first_seq, "
            "ROW_NUMBER() OVER (PARTITION BY payload->>'task_id' ORDER BY seq DESC) AS position "
            "FROM session_events WHERE session_id = %s AND event_type = 'task.updated'"
            ") AS tasks WHERE position = 1 AND state NOT IN ("
            + ", ".join(["%s"] * len(_ENDED_TASK_STATES)) + ")",
            (session_id, *_ENDED_TASK_STATES),
        )
        task_seq = cursor.fetchone()["seq"]
        seqs = [] if task_seq is None else [int(task_seq)]
        if pending:
            cursor.execute(
                "SELECT seq FROM session_events WHERE session_id = %s AND id IN ("
                + ", ".join(["%s"] * len(pending)) + ")",
                (session_id, *pending),
            )
            asked = [int(row["seq"]) for row in cursor.fetchall()]
            seqs += asked if len(asked) == len(pending) else [0]
    return min(seqs, default=None)


def _first_turn_starts(session_id: str) -> Dict[str, int]:
    """Where each turn began: its first ``turn.started``, not a re-run's."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT turn_id, MIN(seq) AS seq FROM session_events "
            "WHERE session_id = %s AND event_type = 'turn.started' GROUP BY turn_id",
            (session_id,),
        )
        return {row["turn_id"]: int(row["seq"]) for row in cursor.fetchall()}


def _earliest_cut_since(session_id: str, seq: int) -> Optional[int]:
    """The lowest prompt a rewind at or after ``seq`` went back to."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT payload FROM session_events "
            "WHERE session_id = %s AND seq >= %s AND event_type = 'transcript.rewound'",
            (session_id, seq),
        )
        cuts = [_parse_payload(row["payload"]).get("from_seq") for row in cursor.fetchall()]
    return min((cut for cut in cuts if isinstance(cut, int)), default=None)


def get_tail_window_start(
    session_id: str, before: Optional[int] = None, turns_wanted: Optional[int] = None
) -> Optional[int]:
    """Seq of the turn a long chat can be opened from, or ``None`` for all of it.

    With ``before`` (where the turns a reader already holds begin) the answer
    is where the page in front of them begins, by the same rules. A page then
    needs no look at open work: the turns after it hold all of it. Its limits
    always hold: leaving out little is worth it for an open, but a page that
    took in the rest of the log could be of any size.
    ``turns_wanted`` asks for a page of another size, its byte limit with it.

    Reads newest first and stops at :data:`TAIL_WINDOW_TURNS` turns or before
    the turn that would pass :data:`TAIL_WINDOW_BYTES`; the newest turn is
    always whole, whatever its size. It goes on past that many turns until it
    holds every turn that still owns something open (:func:`_oldest_open_owner`),
    and answers ``None`` when that does not fit: a slower open is fine, a list
    of running work that misses some of it is not.

    The answer is the ``turn.started`` of a turn that still shows its own
    prompt, so the caller can fold from there to the end of the log. These are
    never a start:

    * a turn a later ``transcript.rewound`` removed. The cut is the PROMPT's
      seq, so the removed turn's ``turn.started`` survives it as an empty shell;
    * any later run of a turn: one carried on (``continued``) or run again
      after a crash. The turn's rows belong to its first start;
    * a wake-up, which has no prompt of its own, or a steer's position;
    * a voice exchange or a brief, which can land inside another turn.

    Rows of removed turns still count towards the size: they are sent too.
    """
    from app.db.session_questions import is_transcript_only_turn

    max_turns = turns_wanted or TAIL_WINDOW_TURNS
    max_bytes = TAIL_WINDOW_BYTES * max_turns // TAIL_WINDOW_TURNS
    least_skipped = TAIL_WINDOW_MIN_SKIPPED_ROWS if before is None else 1
    start: Optional[int] = None
    open_from: Optional[int] = None
    first_starts: Dict[str, int] = {}
    turns = 0
    size = 0
    cut = _earliest_cut_since(session_id, before) if before is not None else None
    prompt_turn: Optional[str] = None
    first_scan = True
    while True:
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT seq, event_type, turn_id, "
                "octet_length(CAST(payload AS TEXT)) AS size, "
                "CASE WHEN event_type IN ('turn.started', 'message.user', 'transcript.rewound') "
                "THEN payload END AS payload "
                "FROM session_events WHERE session_id = %s"
                + (" AND seq < %s" if before is not None else "")
                + " ORDER BY seq DESC LIMIT %s",
                (session_id, *(() if before is None else (before,)), _TAIL_SCAN_PAGE),
            )
            rows = rows_to_list(cursor.fetchall())
        if first_scan:
            if not rows or int(rows[0]["seq"]) <= least_skipped:
                return None
            if before is None:
                open_from = _oldest_open_owner(session_id)
            first_scan = False
            first_starts = _first_turn_starts(session_id)
        for row in rows:
            seq, kind, turn_id = int(row["seq"]), row["event_type"], row["turn_id"]
            size += int(row["size"] or 0)
            covered = start is not None and (open_from is None or start <= open_from)
            if start is not None and size > max_bytes:
                return start if covered else None
            before = seq
            if kind not in ("turn.started", "message.user", "transcript.rewound"):
                continue
            payload = _parse_payload(row["payload"])
            if kind == "transcript.rewound":
                from_seq = payload.get("from_seq")
                if isinstance(from_seq, int) and (cut is None or from_seq < cut):
                    cut = from_seq
            elif (cut is not None and seq >= cut) or is_transcript_only_turn(turn_id):
                continue
            elif kind == "message.user":
                if payload.get("checkpoint_backed") is not False:
                    prompt_turn = turn_id
            elif turn_id and prompt_turn == turn_id and first_starts.get(turn_id) == seq:
                prompt_turn = None
                start = seq
                turns += 1
                if turns >= max_turns and (open_from is None or start <= open_from):
                    return start if start > least_skipped else None
        if len(rows) < _TAIL_SCAN_PAGE:
            return None


def get_launches_before(session_id: str, before_seq: int) -> List[Dict[str, Any]]:
    """The chats and agents started before ``before_seq``, as slim event rows.

    A window (:func:`get_tail_window_start`) leaves their cards out, yet a chat
    started long ago can be working now, or be woken by a message later. The
    page needs to know every one of them to list it, stop it, open its
    transcript and name it. Only what that takes is kept: no prompts or
    results. Launches a rewind removed are gone from the full transcript too.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"SELECT {', '.join(_EVENT_COLUMNS)} FROM session_events WHERE session_id = %s AND seq < %s "
            "AND (event_type = 'subagent.started' "
            "OR (event_type = 'tool.use' AND payload->>'name' LIKE '%%StartSession')) ORDER BY seq",
            (session_id, before_seq),
        )
        launches = rows_to_list(cursor.fetchall())
        if not launches:
            return []
        for row in launches:
            row["payload"] = _parse_payload(row["payload"])
        uses = [row for row in launches if row["event_type"] == "tool.use"]
        results: Dict[str, Dict[str, Any]] = {}
        if uses:
            tool_ids = [str(row["payload"].get("tool_use_id")) for row in uses]
            cursor.execute(
                "SELECT payload FROM session_events WHERE session_id = %s AND seq > %s "
                "AND event_type = 'tool.result' AND payload->>'tool_use_id' IN ("
                + ", ".join(["%s"] * len(tool_ids)) + ") ORDER BY seq",
                (session_id, uses[0]["seq"], *tool_ids),
            )
            for row in cursor.fetchall():
                payload = _parse_payload(row["payload"])
                results[str(payload.get("tool_use_id"))] = payload
        cursor.execute(
            "SELECT seq, payload FROM session_events "
            "WHERE session_id = %s AND event_type = 'transcript.rewound'",
            (session_id,),
        )
        cuts = [
            (_parse_payload(row["payload"]).get("from_seq"), int(row["seq"]))
            for row in cursor.fetchall()
        ]
    kept: List[Dict[str, Any]] = []
    for row in launches:
        seq, payload = int(row["seq"]), row["payload"]
        if any(isinstance(cut, int) and cut <= seq < at for cut, at in cuts):
            continue
        if row["event_type"] == "subagent.started":
            kept.append({**row, "payload": {k: v for k, v in payload.items() if k != "prompt_preview"}})
            continue
        done = results.get(str(payload.get("tool_use_id")), {})
        started = _STARTED_SESSION.search(str(done.get("content_preview") or ""))
        if done.get("is_error") or not started:
            continue
        kept.append({**row, "payload": {
            "tool_use_id": payload.get("tool_use_id"), "name": payload.get("name"),
            "input": {"title": (payload.get("input") or {}).get("title")},
        }})
        kept.append({**row, "id": f"{row['id']}-result", "event_type": "tool.result", "payload": {
            "tool_use_id": payload.get("tool_use_id"), "is_error": False,
            "content_preview": "{" + started.group(0) + "}",
        }})
    return kept


def read_events(
    session_id: str, from_seq: int = 0, event_types: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    """Every event :func:`get_events` has after ``from_seq``, read in pages."""
    page = {"event_types": event_types} if event_types else {}
    events: List[Dict[str, Any]] = []
    while batch := get_events(session_id, from_seq=from_seq, limit=500, **page):
        events.extend(batch)
        if len(batch) < 500:
            break
        from_seq = batch[-1].get("seq") or from_seq
    return events


#: Turn boundaries. All are in ``idx_session_events_lifecycle``, so a read of
#: these types alone costs the number of turns, not the length of the log.
TURN_LIFECYCLE_TYPES = ("turn.started", "turn.parked", "turn.completed", "turn.aborted")


def get_last_lifecycle_event(
    session_id: str, event_types: Sequence[str], *, turn_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """The newest turn boundary of ``event_types`` (of turn ``turn_id`` when given)."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT seq, turn_id, event_type, payload FROM session_events WHERE session_id = %s "
            f"AND event_type IN ({', '.join(['%s'] * len(event_types))}) "
            f"{'AND turn_id = %s ' if turn_id is not None else ''}ORDER BY seq DESC LIMIT 1",
            (session_id, *event_types, *(() if turn_id is None else (turn_id,))),
        )
        row = cursor.fetchone()
    return {**dict(row), "payload": _parse_payload(row["payload"])} if row else None


def get_turn_terminal(session_id: str, turn_id: str) -> Optional[Dict[str, Any]]:
    """The payload of turn ``turn_id``'s ``turn.completed`` or ``turn.aborted`` event."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT payload FROM session_events WHERE session_id=%s AND turn_id=%s"
            " AND event_type IN ('turn.completed','turn.aborted') ORDER BY seq DESC LIMIT 1",
            (session_id, turn_id),
        )
        row = cursor.fetchone()
    return _parse_payload(row["payload"]) if row else None


def get_latest_task_updates(session_id: str) -> List[Dict[str, Any]]:
    """Latest durable task projection per id, including pre-fix stale starts."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT payload FROM ("
            "SELECT payload, ROW_NUMBER() OVER ("
            "PARTITION BY payload->>'task_id' ORDER BY seq DESC) AS position "
            "FROM session_events WHERE session_id = %s AND event_type = 'task.updated'"
            ") AS tasks WHERE position = 1",
            (session_id,),
        )
        return [_parse_payload(row["payload"]) for row in cursor.fetchall()]


def newest_event_times(session_ids: list[str]) -> dict[str, str]:
    """Each session's newest transcript event as an ISO time; absent when it has none."""
    times: dict[str, str] = {}
    with get_db() as conn:
        cursor = conn.cursor()
        for session_id in session_ids:
            cursor.execute(
                "SELECT created_at FROM session_events WHERE session_id = %s "
                "ORDER BY seq DESC LIMIT 1",
                (session_id,),
            )
            row = cursor.fetchone()
            if row is not None and row["created_at"] is not None:
                stamp = row["created_at"]
                times[session_id] = stamp if isinstance(stamp, str) else stamp.isoformat()
    return times


def get_latest_swarm_snapshots(session_id: str) -> list[dict[str, Any]]:
    """Latest durable publication per workflow, without replaying the transcript.

    Rank only swarm events in SQL and transfer/parse only the winning payloads.
    First-publication order matches the historical replay reader, including for
    mirrored sessions and after process restarts. No in-memory projection can
    hide a publication from another process.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT payload FROM ("
            "SELECT payload, ROW_NUMBER() OVER ("
            "PARTITION BY payload->'swarm'->>'id' ORDER BY seq DESC) AS position, "
            "MIN(seq) OVER (PARTITION BY payload->'swarm'->>'id') AS first_seq "
            "FROM session_events WHERE session_id = %s AND event_type = 'swarm.updated'"
            ") AS swarms WHERE position = 1 ORDER BY first_seq",
            (session_id,),
        )
        payloads = [_parse_payload(row["payload"]) for row in cursor.fetchall()]
    return [payload["swarm"] for payload in payloads if isinstance(payload.get("swarm"), dict)]


def get_compaction_events_before(session_id: str, before_seq: int) -> List[Dict[str, Any]]:
    """Newest durable audit cards in an elided prefix, in transcript order.

    Hydration is bounded even when a session has years of compactions.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, session_id, seq, run_id, turn_id, event_type, payload, "
            "command_id, created_at FROM session_events "
            "WHERE session_id = %s AND seq < %s "
            "AND event_type = 'system.compaction_boundary' ORDER BY seq DESC LIMIT %s",
            (session_id, before_seq, COMPACTION_AUDIT_PREFIX_LIMIT),
        )
        rows = rows_to_list(cursor.fetchall())
    for row in rows:
        row["payload"] = _parse_payload(row.get("payload"))
    return list(reversed(rows))


def get_latest_system_note(session_id: str, subtype: str) -> Optional[Dict[str, Any]]:
    """Read the last note of a subtype, including across runtime restarts."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT payload FROM session_events "
            "WHERE session_id = %s AND event_type = 'system.note' "
            "AND payload ->> 'subtype' = %s ORDER BY seq DESC LIMIT 1",
            (session_id, subtype),
        )
        row = cursor.fetchone()
    return _parse_payload(row["payload"]) if row else None


def get_events_multi(
    cursors: Dict[str, int], limit: int = 500
) -> List[Dict[str, Any]]:
    """Tail SEVERAL sessions in ONE query, each from its own ``seq`` cursor.

    ``cursors`` maps ``session_id -> from_seq``; a row is returned when its
    session is in the map and its ``seq`` exceeds THAT session's cursor. Rows
    come back ordered by ``seq`` then ``session_id``, and ``limit`` is a GLOBAL
    row cap the caller sizes for the whole batch.

    Exists for the ProviderAgent worker feed. Worker fan-out is uncapped, and
    one poller per worker would put N reads per tick through the sync-executor
    pool purely to mirror progress, risking ``PoolError`` bursts when executor
    count outruns pool max. One query per parent turn replaces N.

    Ordering by ``seq`` first (not ``session_id``) is deliberate: ``seq`` is
    per-session and every worker starts near 1, so a global ``LIMIT`` is shared
    roughly evenly instead of being consumed by whichever session sorts first.

    An empty ``cursors`` yields ``[]`` without touching the DB.
    """
    if not cursors:
        return []
    clauses = " OR ".join(["(session_id = %s AND seq > %s)"] * len(cursors))
    params: List[Any] = []
    for session_id, from_seq in cursors.items():
        params.append(session_id)
        params.append(int(from_seq or 0))
    params.append(int(limit))
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, session_id, seq, run_id, turn_id, event_type, payload, "
            "command_id, created_at FROM session_events "
            f"WHERE {clauses} ORDER BY seq ASC, session_id ASC LIMIT %s",
            tuple(params),
        )
        rows = rows_to_list(cursor.fetchall())
    for row in rows:
        row["payload"] = _parse_payload(row.get("payload"))
    return rows


def has_subagent_started(session_id: str, task_id: str) -> bool:
    """True if a ``subagent.started`` event for ``task_id`` exists in the log.

    Used by the ``stop_session_task`` durable force-settle fallback: post-restart
    the registry AND the ``background_tasks`` table may hold nothing for an
    orphaned sub-agent, but its launch event is still in the append-only log and
    the UI card is still rendering it "running". The card joins on
    ``tool_use_id == started task_id`` (see ``SubagentStarted.task_id``). The
    ``task_id`` filter runs SQL-side via the ``payload->>'task_id'`` JSON text
    extractor — supported by both Postgres (JSONB) and the SQLite test shim
    (native ``->>`` on JSON stored as TEXT, sqlite3 ≥ 3.46).
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT 1 FROM session_events "
            "WHERE session_id = %s AND event_type = 'subagent.started' "
            "AND payload->>'task_id' = %s LIMIT 1",
            (session_id, task_id),
        )
        return cursor.fetchone() is not None


def get_user_seq_for_turn(session_id: str, turn_id: str) -> Optional[int]:
    """First ``message.user`` seq for a durable turn id, or ``None`` if unsafe.

    Fluid's persisted ``TurnStarted`` event gives a direct node-to-turn bridge.
    The first app user row with that same turn id is the real turn start; later
    mid-turn steers reuse the id and are deliberately ignored. Append-only logs
    containing a rewind cannot be sliced safely because obsolete branch events
    remain before the reducer's logical truncation, so they replay in full.
    """
    if not turn_id:
        return None
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT 1 FROM session_events "
            "WHERE session_id = %s AND event_type = 'transcript.rewound' LIMIT 1",
            (session_id,),
        )
        if cursor.fetchone() is not None:
            return None
        cursor.execute(
            "SELECT MIN(seq) AS seq FROM session_events "
            "WHERE session_id = %s AND event_type = 'message.user' "
            "AND turn_id = %s",
            (session_id, turn_id),
        )
        row = cursor.fetchone() or {}
    seq = row.get("seq")
    return int(seq) if seq is not None else None


# Epoch reported for a session whose log holds no rows (new, or just cleared).
EMPTY_LOG_EPOCH = "0"


def get_log_epoch(session_id: str) -> str:
    """Identity of the session's current event log, for resuming SSE clients.

    It is the id of the log's lowest-seq row. That id is fixed for the life of
    a log and replaced whenever the log is wiped and re-seeded:
    ``clear_session`` deletes every row and the counter, so the next seq 1 gets
    a fresh uuid. A client resuming at ``from_seq`` with an older epoch knows
    its cursor points into a log that no longer exists.

    Derived, not stored: no schema change, and every path that rewrites the log
    is covered without having to remember to bump a column. Delta compaction
    keeps a merged run's FIRST id on its survivor, and the network mirror and
    handoff copy ids verbatim, so neither changes the epoch of a live log.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id FROM session_events WHERE session_id = %s "
            "ORDER BY seq ASC LIMIT 1",
            (session_id,),
        )
        row = cursor.fetchone()
    return str(row["id"]) if row else EMPTY_LOG_EPOCH


# A worker's log can be rewritten beneath rows that survive: repair fills a gap
# under a terminal row a client is resting on, so neither the first row's id nor
# the cursor changes. Mirrors must agree on the first row's id (the network
# compares it between workers), so what tells a resuming client is separate and
# local: a token this worker sets when that happens. Clients echo the reader
# epoch back whole, so a log that was never rewritten looks exactly as it did.
def get_rewrite_token(session_id: str) -> Optional[str]:
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT rewrite_token FROM session_event_counters WHERE session_id = %s",
            (session_id,),
        )
        row = cursor.fetchone()
    return row["rewrite_token"] if row else None


def get_reader_epoch(session_id: str) -> str:
    """:func:`get_log_epoch` plus the rewrite token, in one statement. For resuming readers."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT (SELECT id FROM session_events WHERE session_id = %s "
            "ORDER BY seq ASC LIMIT 1) AS epoch, "
            "(SELECT rewrite_token FROM session_event_counters WHERE session_id = %s) AS token",
            (session_id, session_id),
        )
        row = cursor.fetchone()
    if row is None or row["epoch"] is None:
        return EMPTY_LOG_EPOCH
    return reader_epoch(str(row["epoch"]), row["token"])


def mark_log_rewritten(cur: Any, session_id: str) -> None:
    """Record, durably and in the rewrite's transaction, that rows beneath readers changed.

    A client resuming later, even across a restart, sees the new token. A
    connected reader finds it at its next check; the periodic reconcile is
    what guarantees there is one.
    """
    cur.execute(
        "INSERT INTO session_event_counters (session_id, next_seq, rewrite_token) VALUES (%s, 0, %s) "
        "ON CONFLICT (session_id) DO UPDATE SET rewrite_token = EXCLUDED.rewrite_token",
        (session_id, uuid.uuid4().hex[:12]),
    )


def note_log_rewritten(cur: Any, session_id: str) -> None:
    """:func:`mark_log_rewritten`, and send connected readers to check it on commit."""
    mark_log_rewritten(cur, session_id)
    notify_log_recheck(cur, session_id, 0)


#: Set in the ``data`` of a ``system.note`` whose text was removed in place.
REDACTED_KEY = "redacted"


def redact_note(cur: Any, session_id: str, event_id: str, fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Overwrite ``fields`` in the ``data`` of ``system.note`` ``event_id`` in place: a true rewrite.

    For text that must leave the app (``google_workspace.retention``): the
    row keeps its id and seq and only its payload changes; the data also
    gets :data:`REDACTED_KEY`. Runs in the caller's transaction, under the
    session's counter lock, and marks the log rewritten, so a reader resuming
    anywhere replays from the start. Returns the rewritten row (for the
    caller to publish to mirrors), or None when there is no such note or it
    already holds those values: running it again changes nothing.
    """
    cur.execute(
        "SELECT next_seq FROM session_event_counters WHERE session_id = %s FOR UPDATE", (session_id,))
    cur.execute(
        "SELECT * FROM session_events WHERE session_id = %s AND id = %s AND event_type = 'system.note'",
        (session_id, event_id),
    )
    row = cur.fetchone()
    if row is None:
        return None
    row = dict(row)
    payload = dict(_parse_payload(row.get("payload")))
    held = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    data = {**held, **fields, REDACTED_KEY: True}
    if held == data:
        return None
    payload["data"] = data
    row["payload"] = _scrub_pg_illegal(payload)
    cur.execute(
        "UPDATE session_events SET payload = %s WHERE session_id = %s AND seq = %s",
        (json.dumps(row["payload"]), session_id, row["seq"]),
    )
    note_log_rewritten(cur, session_id)
    return row


def _note_mirrored_redaction(cur: Any, session_id: str, seq: int, record: Dict[str, Any]) -> None:
    """A redacted note from the owner replacing a row held here rewrites this log too.

    The owner's :func:`redact_note` marks its own log; this marks the
    mirror's, so a reader or a cached view of it starts again from the
    redacted text instead of keeping the old one.
    """
    payload = _parse_payload(record.get("payload"))
    data = payload.get("data") if isinstance(payload, dict) else None
    if record.get("event_type") != "system.note" or not isinstance(data, dict) or data.get(REDACTED_KEY) is not True:
        return
    cur.execute("SELECT payload FROM session_events WHERE session_id = %s AND seq = %s", (session_id, seq))
    held = cur.fetchone()
    if held is not None and _parse_payload(held["payload"]) != payload:
        note_log_rewritten(cur, session_id)


def notify_log_recheck(cur: Any, session_id: str, max_seq: int) -> None:
    """Wake after the mirror commits, never hold the notify lock across its WAL flush."""
    from app.db.base import after_commit

    connection = getattr(cur, "connection", None)
    if connection is not None:  # PostgreSQL cursor; no NOTIFY on the SQLite shim.
        after_commit(connection, lambda: send_wake(session_id, max_seq, recheck_log=True))


def has_event_at(session_id: str, seq: int) -> bool:
    """True if the log still holds a row at exactly ``seq``."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT 1 FROM session_events WHERE session_id = %s AND seq = %s",
            (session_id, seq),
        )
        return cursor.fetchone() is not None


def get_log_check(session_id: str, seq: int) -> Tuple[str, bool]:
    """``(get_reader_epoch, has_event_at(seq))`` in one statement.

    The live SSE reader's probe after a mirror write: a mirror replacing the
    held fragments of a merged run (:func:`fit_mirrored_delta`) keeps the
    epoch but removes rows a reader may sit on.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT (SELECT id FROM session_events WHERE session_id = %s "
            "ORDER BY seq ASC LIMIT 1) AS epoch, "
            "(SELECT rewrite_token FROM session_event_counters WHERE session_id = %s) AS token, "
            "(SELECT 1 FROM session_events WHERE session_id = %s AND seq = %s) AS present",
            (session_id, session_id, session_id, seq),
        )
        row = cursor.fetchone()
    if row is None or row["epoch"] is None:
        return EMPTY_LOG_EPOCH, False
    return reader_epoch(str(row["epoch"]), row["token"]), row["present"] is not None


def get_tool_use_seqs(
    session_id: str, from_seq: int = 0
) -> Dict[Tuple[Optional[str], str], int]:
    """Map ``(turn_id, tool_use_id) -> last tool.use seq`` for ``seq > from_seq``.

    The SSE backfill uses it to drop ``tool.input_delta`` rows whose complete
    input a later ``tool.use`` row repeats. Only ``tool.use`` rows have their
    payload read.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT seq, turn_id, payload->>'tool_use_id' AS tool_use_id "
            "FROM session_events WHERE session_id = %s AND seq > %s "
            "AND event_type = 'tool.use'",
            (session_id, from_seq),
        )
        rows = rows_to_list(cursor.fetchall())
    seqs: Dict[Tuple[Optional[str], str], int] = {}
    for row in rows:
        tool_use_id = row.get("tool_use_id")
        if not tool_use_id:
            continue
        key = (row.get("turn_id"), str(tool_use_id))
        seqs[key] = max(int(row["seq"]), seqs.get(key, 0))
    return seqs


def get_watermark(session_id: str, *, at_seq: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """Read the materialized log ceiling, epoch and tail identity in one statement.

    Unlike the allocation counter, this reflects replicated clears/deletes too.
    An absent session is unavailable; an existing empty log is (0, "0", "0").
    ``at_seq`` reads the identity at an observed owner's ceiling instead of our
    latest row, so newer local appends do not invalidate that owner's witness.
    """
    tail_filter = " AND seq = %s" if at_seq is not None else ""
    params = (at_seq, session_id) if at_seq is not None else (session_id,)
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT COALESCE((SELECT MAX(seq) FROM session_events WHERE session_id = s.id), 0) AS seq, "
            "COALESCE((SELECT id FROM session_events WHERE session_id = s.id "
            "ORDER BY seq LIMIT 1), '0') AS epoch, "
            "COALESCE((SELECT id FROM session_events WHERE session_id = s.id"
            + tail_filter + " ORDER BY seq DESC LIMIT 1), '0') AS tail_id "
            "FROM sessions s WHERE s.id = %s",
            params,
        )
        row = cursor.fetchone()
    return {"seq": int(row["seq"]), "epoch": str(row["epoch"]), "tail_id": str(row["tail_id"])} if row else None


def get_reader_watermark(session_id: str, *, at_seq: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """:func:`get_watermark` with the reader epoch, for views built from the log.

    The token is read first: a rewrite between the two reads then costs one
    extra rebuild, where the other order would keep a view of the old log.
    """
    token = get_rewrite_token(session_id)
    watermark = get_watermark(session_id, at_seq=at_seq)
    if watermark is not None:
        watermark["epoch"] = reader_epoch(watermark["epoch"], token)
    return watermark


def get_max_seq(session_id: str) -> int:
    """Return the highest allocated seq for a session (0 if none)."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT next_seq FROM session_event_counters WHERE session_id = %s",
            (session_id,),
        )
        row = cursor.fetchone()
    return int(row["next_seq"]) if row else 0


def notify_session(session_id: str) -> None:
    """Fire a best-effort NOTIFY tick on the events channel WITHOUT appending
    an event (turn-claim wake).

    Used by the placement submit/interrupt seams to wake peer runners' claim
    loops instantly instead of waiting out their 5s slow poll. The payload
    carries the session's REAL current max_seq so every existing consumer of
    the channel (SSE re-checks, busy-status re-derivation) sees an honest,
    at-worst-redundant tick — never a fabricated seq. Purely a latency
    optimization: correctness rides the slow poll, so failure here (SQLite
    shim, transient conn error) is swallowed.
    """
    try:
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT next_seq FROM session_event_counters WHERE session_id = %s",
                (session_id,),
            )
            row = cursor.fetchone()
            max_seq = int(row["next_seq"]) if row else 0
            cursor.execute(
                "SELECT pg_notify(%s, %s)",
                (
                    NOTIFY_CHANNEL,
                    json.dumps({"session_id": session_id, "max_seq": max_seq}),
                ),
            )
    except Exception:
        logger.debug(
            "notify_session on %s failed (non-fatal)", NOTIFY_CHANNEL, exc_info=True
        )


def copy_session_events(
    source_session_id: str,
    dest_session_id: str,
) -> int:
    """Copy the app event log onto a new session (fork).

    The V2 chat renders from ``session_events``, not from the fluid node tree
    or ``fluid_session_events``. A fork that only copies those leaves the dest
    log empty, so ``history_backfill`` reconstructs a single-turn approximation
    (``turn_id='backfill'``) and the chat collapses every work group into one.

    Rewrites ``session_id``, allocates fresh event ids, preserves ``seq`` /
    ``turn_id`` / ``event_type`` / ``payload`` / ``command_id`` / ``created_at``.
    ``run_id`` is dropped — runs belong to the parent. The dest counter is
    created at ``N`` so later live appends continue after the copied prefix.

    Exclusive-create on the dest counter: if dest already has events, return 0.
    Empty source also returns 0 (no counter is created, so backfill can still
    run).
    """
    if source_session_id == dest_session_id:
        raise ValueError("source and dest session ids must differ")

    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT seq, turn_id, event_type, payload, command_id, created_at "
            "FROM session_events WHERE session_id = %s ORDER BY seq",
            (source_session_id,),
        )
        rows = rows_to_list(cursor.fetchall())
        if not rows:
            return 0

        n = len(rows)
        cursor.execute(
            "INSERT INTO session_event_counters (session_id, next_seq) "
            "VALUES (%s, %s) "
            "ON CONFLICT (session_id) DO NOTHING "
            "RETURNING next_seq",
            (dest_session_id, n),
        )
        allocated = cursor.fetchone() is not None
        # Fork commits its destination before copying. Delete may have won the
        # counter while we read the source: reject and roll back its recreation.
        _require_session(cursor, dest_session_id)
        if not allocated:
            return 0

        params = []
        for i, row in enumerate(rows, start=1):
            payload = dict(_parse_payload(row.get("payload")))
            if payload.get("session_id") == source_session_id:
                payload["session_id"] = dest_session_id
            params.append(
                (
                    str(uuid.uuid4()),
                    dest_session_id,
                    i,
                    None,
                    row.get("turn_id"),
                    row["event_type"],
                    json.dumps(_scrub_pg_illegal(payload)),
                    row.get("command_id"),
                    row.get("created_at"),
                )
            )
        cursor.executemany(
            "INSERT INTO session_events "
            "(id, session_id, seq, run_id, turn_id, event_type, payload, "
            "command_id, created_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            params,
        )
    return n


# ----------------------------------------------------------------------
# Retention: lossless delta compaction for idle sessions
# ----------------------------------------------------------------------

# The delta types the SSE replay already merges at read time
# (``app.api.events._COALESCE_TYPES``). Kept as a literal rather than an import
# so the db layer never reaches up into the api layer; the pairing is asserted
# by tests/db/test_session_events_compaction.py.
COMPACTABLE_DELTA_TYPES: Tuple[str, ...] = (
    "assistant.text_delta",
    "assistant.thinking_delta",
)

# Rows at the tail of a session are never touched, so no plausible live cursor
# can sit inside a compacted run (see the safety argument below).
DEFAULT_KEEP_TAIL_EVENTS = 1000
# How long a session must sit idle before maintenance compacts its deltas.
# Short on purpose: until compaction runs, every open of the session reads and
# decodes one row per 150 ms streaming flush. A resuming client whose cursor
# was merged away is caught by the SSE feed's cursor check and reloaded, so the
# window no longer has to outlast every plausible reconnect.
DELTA_COMPACTION_IDLE_HOURS = 1.0
# Per-call work caps: this runs inside the periodic maintenance transaction.
DEFAULT_MAX_RUNS_PER_SESSION = 500
DEFAULT_MAX_SESSIONS = 25
_MAX_SCAN_ROWS = 50_000

# Round-robin cursor over session ids so successive maintenance passes work
# through the whole table instead of re-scanning the same first N sessions.
_compaction_cursor: str = ""


def _run_key(row: Dict[str, Any]) -> Tuple[Any, Any, Any]:
    """What makes two delta rows part of the same run (mirrors ``_delta_key``)."""
    return (row.get("event_type"), row.get("turn_id"), row.get("run_id"))


def _delta_runs(
    rows: Sequence[Dict[str, Any]], max_runs: int
) -> List[Tuple[int, int]]:
    """Return ``(first_seq, last_seq)`` for each mergeable delta run.

    A run is a maximal group of CONSECUTIVE rows (consecutive in the log's read
    order, which is what the replay coalescer sees — seq numbers need not be
    contiguous) sharing one ``(event_type, turn_id, run_id)`` key, where the
    type is coalescable. Single-row runs are skipped: there is nothing to merge.
    """
    runs: List[Tuple[int, int]] = []
    key: Optional[Tuple[Any, Any, Any]] = None
    first = last = 0
    count = 0
    for row in rows:
        if row.get("event_type") in COMPACTABLE_DELTA_TYPES:
            row_key = _run_key(row)
            if count and row_key == key:
                last = int(row["seq"])
                count += 1
                continue
            if count > 1:
                runs.append((first, last))
                if len(runs) >= max_runs:
                    return runs
            key = row_key
            first = last = int(row["seq"])
            count = 1
            continue
        if count > 1:
            runs.append((first, last))
            if len(runs) >= max_runs:
                return runs
        key, count = None, 0
    if count > 1:
        runs.append((first, last))
    return runs[:max_runs]


def compact_session_deltas(
    session_id: str,
    *,
    keep_tail_events: int = DEFAULT_KEEP_TAIL_EVENTS,
    max_runs: int = DEFAULT_MAX_RUNS_PER_SESSION,
    cursor: Optional[Any] = None,
    dry_run: bool = False,
) -> Tuple[int, int]:
    """Merge historical streaming-delta runs in place. Returns ``(runs, rows)``.

    ``session_events`` grows forever: a streamed answer costs one row per ~100 ms
    chunk, and nothing else prunes them. This is the retention pass, and it
    is deliberately a COMPACTION rather than a deletion.

    What it does, per run of consecutive same-key delta rows: joins their text
    into the run's payload, keeps ONE row carrying the FIRST row's envelope
    (id / created_at / command_id / turn_id / run_id / type) at the LAST row's
    ``seq``, and deletes the rest.

    Safety argument
    ---------------
    * **The wire output is unchanged.** That surviving row is byte-for-byte what
      ``app.api.events._merged_row`` already builds for this run on every
      replay: the coalescer merges consecutive same-key delta rows into one
      frame carrying the joined text, the first row's envelope and the LAST
      row's seq. Compaction therefore removes only rows the replay never emitted
      individually in the first place. It is not a truncation of history and
      does not depend on (nor interact with) the compacted-prefix elision: no
      renderable content is lost even for a session whose Fluid transcript later
      becomes unreadable and whose elision falls back to a full replay.
    * **Partial runs stay safe.** If a run straddles the retention ceiling, the
      part below it merges and the rest stays as individual rows; at read time
      the coalescer merges survivor + remainder into the identical single frame
      with the identical final seq. The same holds for a run split by the
      per-call work cap.
    * **``seq > from_seq`` stays gap-free and duplicate-free.** Seqs are never
      reused or renumbered, and the SSE cursor is ``max(seq)`` of what the client
      was actually sent (``sse-feed.ts``), never an assumption about density —
      so the numeric holes left behind are unobservable. A fresh load
      (``from_seq=0``) and any reconnect whose cursor lies at or below a run's
      first seq, or at or above its last, receive exactly what they did before.
    * **The one divergent case is excluded by the retention ceiling.** A cursor
      landing strictly INSIDE a compacted run would now receive the run's whole
      merged text instead of its tail. Only the last ``keep_tail_events`` seqs
      of a session can hold a live cursor, and those are never touched;
      callers additionally restrict this to idle sessions with no active run
      (:func:`compact_idle_session_deltas`). A client that disconnected
      mid-run and resumes after the run was merged sends a cursor whose row
      no longer exists; the SSE feed checks for exactly that when the client
      sends its log epoch and answers with a ``reset`` and a full reload
      (``app.api.events.event_stream``).
    * **Nothing else reads these rows.** Turn-outcome and worker-progress
      readers reconstruct text from the LAST turn's deltas — inside the retained
      tail. ``get_user_seq_for_turn`` (the elision bridge) reads ``message.user``
      rows, ``has_subagent_started`` reads ``subagent.started``; neither is
      compactable. ``copy_session_events`` (fork) copies the merged rows and
      renders identically.

    Pass ``cursor`` to run inside a caller's transaction; the maintenance job
    commits each bounded session separately. ``dry_run`` reports what would change
    without writing.
    """
    if keep_tail_events < 0 or max_runs <= 0:
        return 0, 0

    if cursor is not None:
        return _compact_session_deltas(
            cursor, session_id, keep_tail_events, max_runs, dry_run
        )
    with get_db() as conn:
        return _compact_session_deltas(
            conn.cursor(), session_id, keep_tail_events, max_runs, dry_run
        )


def _compact_session_deltas(
    cur: Any,
    session_id: str,
    keep_tail_events: int,
    max_runs: int,
    dry_run: bool,
) -> Tuple[int, int]:
    # The counter row is the fence for rewriting this log. Compaction writes back
    # what it read, so it holds the fence from before the read until commit, or a
    # transcript repair committing in between is overwritten with the old text.
    # Maintenance never queues for it: a busy session waits for the next pass.
    cur.execute(
        "SELECT next_seq FROM session_event_counters WHERE session_id = %s"
        + ("" if dry_run else " FOR UPDATE SKIP LOCKED"),
        (session_id,),
    )
    row = cur.fetchone()
    if not row:
        return 0, 0
    ceiling = int(row["next_seq"]) - int(keep_tail_events)
    if ceiling <= 1:
        return 0, 0

    cur.execute(
        "SELECT seq, event_type, turn_id, run_id FROM session_events "
        "WHERE session_id = %s AND seq <= %s ORDER BY seq ASC LIMIT %s",
        (session_id, ceiling, _MAX_SCAN_ROWS),
    )
    scanned = rows_to_list(cur.fetchall())
    runs = _delta_runs(scanned, max_runs)
    if not runs:
        return 0, 0

    compacted = 0
    deleted = 0
    for first_seq, last_seq in runs:
        cur.execute(
            "SELECT id, seq, payload, command_id, created_at FROM session_events "
            "WHERE session_id = %s AND seq >= %s AND seq <= %s ORDER BY seq ASC",
            (session_id, first_seq, last_seq),
        )
        members = rows_to_list(cur.fetchall())
        if len(members) < 2:
            continue  # raced with a concurrent change — leave it alone
        head = members[0]
        text = "".join(
            (_parse_payload(m.get("payload")).get("text") or "") for m in members
        )
        payload = dict(_parse_payload(head.get("payload")))
        payload["text"] = text
        # Say which seqs the survivor stands for, so a mirror holding some of
        # them can tell (:func:`fit_mirrored_delta`). A head merged before
        # already names its run's first seq.
        payload[MERGED_FROM_KEY] = _merged_from(head) or int(head["seq"])
        compacted += 1
        deleted += len(members) - 1
        if dry_run:
            continue
        cur.execute(
            "DELETE FROM session_events "
            "WHERE session_id = %s AND seq >= %s AND seq < %s",
            (session_id, first_seq, last_seq),
        )
        # The survivor becomes the exact row the replay coalescer would have
        # produced: the FIRST row's envelope carried at the LAST row's seq.
        cur.execute(
            "UPDATE session_events SET id = %s, payload = %s, command_id = %s, "
            "created_at = %s WHERE session_id = %s AND seq = %s",
            (
                head["id"],
                json.dumps(_scrub_pg_illegal(payload)),
                head.get("command_id"),
                head.get("created_at"),
                session_id,
                last_seq,
            ),
        )
    return compacted, deleted


# ----------------------------------------------------------------------
# Mirrors: one rule for merged delta runs on every apply path (#1278)
# ----------------------------------------------------------------------
#
# The owner's compaction replaces a run of fragments with ONE row: the first
# fragment's id at the last fragment's seq, carrying ``merged_from_seq`` (the
# run's first seq). A worker may hold any prefix of the original fragments, a
# merged row, or both, arriving in any order, from the owner or another mirror.
# Every path that writes a mirrored transcript row (ordinary sync, state copy,
# transcript backfill) goes through :func:`fit_mirrored_delta` before writing,
# and the bulk paths fall back to it whenever :func:`delta_rows_need_fitting`
# says so. It has exactly three outcomes:
#
# * **covered**: every held row the incoming merged row replaces is proven to
#   be inside it, so they are replaced in this transaction. Identity is the
#   proof, never the text: the run's id is its first fragment's, so a held row
#   with that id anchors the run's start, and rows contiguous after it are the
#   fragments that followed. A merged row with no anchor proves nothing about
#   rows it does not name;
# * **skipped**: a merged row held here already stands for the incoming row;
# * **unproven**: anything else (two merged runs that only partly overlap, a
#   held row with no anchor to the incoming run's first fragment). Nothing is
#   deleted and nothing is guessed: the held rows stay and the session is
#   queued for a whole-log reinstall from its owner (:mod:`app.network.transcripts`).
#
# Text is still compared, but only as a veto: one fragment repeated ("ha") sits
# inside any other string of it, so a match cannot show two rows are the same.
#
# A merged row from before ``merged_from_seq`` names its first seq only by its
# id: the row holding that id at a lower seq proves where the run starts.
#
# A connected reader sitting inside a replaced run is reset by the SSE reader
# (``app.api.events``). It checks the rows it is about to deliver, in the same
# read, with ``transcript_replay.merged_row_crosses_cursor``. A reader resting
# on a row above the run has no row of its own to miss, so a rewrite beneath
# surviving rows also calls :func:`note_log_rewritten`. Hand-off is not covered
# here: its import makes the log exactly the old owner's (``handoff``).

MERGED_FROM_KEY = "merged_from_seq"


def _merged_from(row: Dict[str, Any]) -> Optional[int]:
    """First seq a merged delta row stands for, or None for an original fragment."""
    value = _parse_payload(row.get("payload")).get(MERGED_FROM_KEY)
    if type(value) is int and 0 < value < int(row["seq"]):
        return value
    return None


def _with_merged_from(record: Dict[str, Any], first_seq: int) -> Dict[str, Any]:
    payload = dict(_parse_payload(record.get("payload")))
    payload[MERGED_FROM_KEY] = int(first_seq)
    return {**record, "payload": payload}


def _delta_text(row: Dict[str, Any]) -> str:
    return _parse_payload(row.get("payload")).get("text") or ""


def _held_rows(cur: Any, session_id: str, low: int, high: int) -> List[Dict[str, Any]]:
    cur.execute(
        "SELECT id, seq, event_type, turn_id, run_id, payload FROM session_events "
        "WHERE session_id = %s AND seq >= %s AND seq <= %s ORDER BY seq ASC",
        (session_id, int(low), int(high)),
    )
    return rows_to_list(cur.fetchall())


def _contiguous_run(rows: Sequence[Dict[str, Any]], key: Tuple[Any, Any, Any], expected: int) -> bool:
    """Rows of this run, each starting exactly where the previous one ended."""
    for row in rows:
        if _run_key(row) != key or (_merged_from(row) or int(row["seq"])) != expected:
            return False
        expected = int(row["seq"]) + 1
    return True


def _covered_from_head(
    cur: Any, session_id: str, key: Tuple[Any, Any, Any], head_id: Any, low: int, high: int, text: str
) -> Optional[List[int]]:
    """Held seqs in ``[low, high]`` proven inside a merged run headed by ``head_id``.

    None when they are not. Proof starts at the run's first fragment: the first
    row held here must be that id, and the rest must follow it without a gap.
    A row before the head, or no head at all, has nothing tying it to this run.
    """
    rows = _held_rows(cur, session_id, low, high)
    if not rows:
        return []
    head = rows[0]
    if head["id"] != head_id or _run_key(head) != key:
        return None
    if not _contiguous_run(rows[1:], key, int(head["seq"]) + 1):
        return None
    if not text.startswith("".join(_delta_text(row) for row in rows)):
        return None
    return [int(row["seq"]) for row in rows]


def _covered_under_held_merge(
    cur: Any, session_id: str, key: Tuple[Any, Any, Any],
    head_seq: int, start: int, held_seq: int, record_text: str, held_text: str,
) -> Optional[List[int]]:
    """Held seqs between an arriving head at ``head_seq`` and its merged row at ``held_seq``."""
    rows = _held_rows(cur, session_id, start, held_seq - 1)
    if not rows:
        return []
    if int(rows[0]["seq"]) <= head_seq or not _contiguous_run(rows, key, head_seq + 1):
        return None
    if not held_text.startswith(record_text + "".join(_delta_text(row) for row in rows)):
        return None
    return [int(row["seq"]) for row in rows]


def _delete_seqs(cur: Any, session_id: str, seqs: Sequence[int]) -> None:
    for start in range(0, len(seqs), 500):
        part = seqs[start:start + 500]
        cur.execute(
            "DELETE FROM session_events WHERE session_id = %s AND seq IN ("
            + ", ".join(["%s"] * len(part)) + ")",
            (session_id, *part),
        )


def _queue_reinstall(cur: Any, session_id: str, seq: int, reason: str) -> None:
    """Leave the log as it is and ask for the owner's copy of the whole of it."""
    logger.warning(
        "Session %s: cannot reconcile the mirrored delta at seq %s (%s); "
        "keeping the held rows and queueing a reinstall from the owner",
        session_id, seq, reason)
    cur.execute(
        "INSERT INTO network_transcript_repairs (session_id, reason, token) VALUES (%s, %s, %s) "
        "ON CONFLICT (session_id) DO UPDATE SET token = EXCLUDED.token",
        (session_id, reason, uuid.uuid4().hex),
    )


def fit_mirrored_delta(
    cur: Any, session_id: str, seq: int, record: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """Apply the merged-run rule to a mirrored row about to be written here.

    Returns the record to write, or None when the caller keeps what it holds.
    Writing a merged row first removes the held rows it is proven to cover.
    Call it inside the write's transaction, after last-writer-wins chose to
    write. Two indexed queries for an ordinary fragment; other rows are
    returned unchanged.
    """
    if record.get("event_type") not in COMPACTABLE_DELTA_TYPES:
        _note_mirrored_redaction(cur, session_id, int(seq), record)
        return record
    seq = int(seq)
    key = _run_key(record)
    text = _delta_text(record)
    incoming_first = _merged_from(record)
    cur.execute(
        "SELECT id, session_id, seq, event_type, turn_id, run_id, payload FROM session_events "
        "WHERE id = %s",
        (record.get("id"),),
    )
    same_id = next((dict(row) for row in cur.fetchall()
                    if row["session_id"] == session_id and _run_key(row) == key), None)
    if same_id is not None and int(same_id["seq"]) > seq:
        # The head of a run held merged. A run's id is its first fragment's,
        # so this seq is where the held row starts, whatever it says so far.
        held_seq = int(same_id["seq"])
        start = incoming_first or seq
        held_first = _merged_from(same_id)
        if held_first is None or held_first > start:
            seqs = _covered_under_held_merge(
                cur, session_id, key, seq, start, held_seq, text, _delta_text(same_id))
            if seqs is not None:
                _delete_seqs(cur, session_id, seqs)
                if seqs:
                    note_log_rewritten(cur, session_id)
                cur.execute(
                    "UPDATE session_events SET payload = %s WHERE session_id = %s AND seq = %s",
                    (json.dumps(_scrub_pg_illegal(_with_merged_from(same_id, start)["payload"])),
                     session_id, held_seq),
                )
            else:
                _queue_reinstall(cur, session_id, seq, "held rows outside a merged run")
        return None

    first = incoming_first
    if same_id is not None:
        # The same run under the same head: its earliest known start holds.
        known = [first, _merged_from(same_id)]
        if int(same_id["seq"]) < seq:
            known.append(int(same_id["seq"]))
        first = min((value for value in known if value is not None), default=None)

    cur.execute(
        "SELECT id, seq, event_type, turn_id, run_id, payload FROM session_events "
        "WHERE session_id = %s AND seq >= %s ORDER BY seq ASC LIMIT 1",
        (session_id, seq),
    )
    above = cur.fetchone()
    if above is not None:
        above = dict(above)
        if (above.get("event_type") in COMPACTABLE_DELTA_TYPES and _run_key(above) == key
                and above["id"] != record.get("id")):
            held_first = _merged_from(above)
            if held_first is not None and held_first <= seq:
                if held_first > (first or seq):
                    _queue_reinstall(cur, session_id, seq, "merged runs partly overlap")
                return None
            if int(above["seq"]) == seq and first is None:
                # Another row of this run under another id at this very seq:
                # one of the two is a merge from before runs named their first
                # seq. Keep the held row; ask for the owner's copy unless it
                # plainly contains this one and nothing was written beneath it.
                cur.execute(
                    "SELECT event_type, turn_id, run_id FROM session_events "
                    "WHERE session_id = %s AND seq < %s ORDER BY seq DESC LIMIT 1",
                    (session_id, seq),
                )
                below = cur.fetchone()
                if text not in _delta_text(above):
                    _queue_reinstall(cur, session_id, seq, "merged run of unknown start")
                elif below is not None and below["event_type"] in COMPACTABLE_DELTA_TYPES \
                        and _run_key(below) == key:
                    _queue_reinstall(cur, session_id, seq, "fragments beneath a merged run")
                return None
    if first is None:
        return record
    seqs = _covered_from_head(cur, session_id, key, record.get("id"), first, seq, text)
    if seqs is None:
        _queue_reinstall(cur, session_id, seq, "held rows without a proven place in the run")
        return None
    _delete_seqs(cur, session_id, [held for held in seqs if held != seq])
    cur.execute("SELECT 1 FROM session_events WHERE session_id = %s AND seq > %s LIMIT 1", (session_id, seq))
    if cur.fetchone() is not None:
        note_log_rewritten(cur, session_id)
    return record if incoming_first == first else _with_merged_from(record, first)


def delta_rows_need_fitting(cur: Any, records: Sequence[Dict[str, Any]]) -> bool:
    """Whether a bulk insert of these mirrored rows must take the per-record path.

    True when one of them is a merged row, shares its id with a held row, or
    falls inside a merged run held here: :func:`fit_mirrored_delta` must see
    those. Cheap for the common case, an append past everything held.
    """
    deltas = [r for r in records if r.get("event_type") in COMPACTABLE_DELTA_TYPES]
    if not deltas:
        return False
    if any(_merged_from(r) is not None for r in deltas):
        return True
    ids = [r.get("id") for r in deltas]
    for start in range(0, len(ids), 500):
        part = ids[start:start + 500]
        cur.execute("SELECT 1 FROM session_events WHERE id IN (" + ", ".join(["%s"] * len(part))
                    + ") LIMIT 1", tuple(part))
        if cur.fetchone() is not None:
            return True
    by_session: Dict[str, List[int]] = {}
    for r in deltas:
        by_session.setdefault(r["session_id"], []).append(int(r["seq"]))
    types = ", ".join(["%s"] * len(COMPACTABLE_DELTA_TYPES))
    for session_id, seqs in by_session.items():
        low, high = min(seqs), max(seqs)
        # A merged row covering seq s is the first row held at or above s.
        cur.execute(
            "SELECT seq, payload FROM session_events WHERE session_id = %s AND seq >= %s "
            f"AND seq <= %s AND event_type IN ({types})",
            (session_id, low, high, *COMPACTABLE_DELTA_TYPES),
        )
        rows = rows_to_list(cur.fetchall())
        cur.execute(
            "SELECT seq, event_type, payload FROM session_events WHERE session_id = %s AND seq > %s "
            "ORDER BY seq ASC LIMIT 1",
            (session_id, high),
        )
        after = cur.fetchone()
        if after is not None and after["event_type"] in COMPACTABLE_DELTA_TYPES:
            rows.append(dict(after))
        if any((_merged_from(row) or high + 1) <= high for row in rows):
            return True
    return False


def compact_idle_session_deltas(
    older_than_days: float = 7,
    *,
    older_than_hours: Optional[float] = None,
    keep_tail_events: int = DEFAULT_KEEP_TAIL_EVENTS,
    max_sessions: int = DEFAULT_MAX_SESSIONS,
    max_runs_per_session: int = DEFAULT_MAX_RUNS_PER_SESSION,
    cursor: Optional[Any] = None,
    stop=None,
) -> Dict[str, int]:
    """Compact delta runs for sessions idle longer than the given window.

    Called from ``app.db.database.run_database_maintenance`` (step 2d) with
    ``older_than_hours=DELTA_COMPACTION_IDLE_HOURS``. ``older_than_hours``,
    when given, replaces ``older_than_days``. A non-positive window disables
    the pass and touches nothing.

    Idleness comes from ``sessions.updated_at``, the same signal
    ``prune_fluid_delta_events`` uses: a streaming session bumps it constantly,
    so an active session can never fall inside the cutoff. Sessions with no
    ``sessions`` row are skipped — there is no signal to age them by. Work is
    capped per pass (``max_sessions``) and resumes from a module-level
    round-robin cursor, so a large install is covered over successive passes
    instead of one long transaction.

    Returns ``{"sessions": n, "runs": n, "rows": n}`` (rows = rows removed).
    """
    global _compaction_cursor
    idle_hours = (
        float(older_than_hours)
        if older_than_hours is not None
        else float(older_than_days) * 24
    )
    if idle_hours <= 0 or max_sessions <= 0:
        return {"sessions": 0, "runs": 0, "rows": 0}

    cutoff = (
        datetime.now(timezone.utc) - timedelta(hours=idle_hours)
    ).isoformat()

    from app.db.retention import set_timeout

    def _candidates(cur):
        global _compaction_cursor
        set_timeout(cur)
        candidates = _idle_candidates(
            cur, cutoff, keep_tail_events, max_sessions, _compaction_cursor
        )
        if not candidates and _compaction_cursor:
            # Wrapped past the end — restart the rotation from the beginning.
            _compaction_cursor = ""
            candidates = _idle_candidates(
                cur, cutoff, keep_tail_events, max_sessions, ""
            )
        return candidates

    def _work(candidates, cur=None):
        global _compaction_cursor
        totals = {"sessions": 0, "runs": 0, "rows": 0}
        for session_id in candidates:
            if stop is not None and stop.is_set():
                break
            _compaction_cursor = session_id
            try:
                if cursor is not None:
                    runs, rows = _compact_session_deltas(
                        cur, session_id, keep_tail_events, max_runs_per_session, False)
                else:
                    with get_db() as batch_conn:
                        batch_cur = batch_conn.cursor()
                        set_timeout(batch_cur)
                        runs, rows = _compact_session_deltas(
                            batch_cur, session_id, keep_tail_events, max_runs_per_session, False)
            except Exception:
                logger.warning(
                    "session_events: delta compaction failed for %s",
                    session_id, exc_info=True,
                )
                continue
            if rows:
                totals["sessions"] += 1
                totals["runs"] += runs
                totals["rows"] += rows
        return totals

    if stop is not None and stop.is_set():
        return {"sessions": 0, "runs": 0, "rows": 0}
    if cursor is not None:
        totals = _work(_candidates(cursor), cursor)
    else:
        with get_db() as conn:
            candidates = _candidates(conn.cursor())
        totals = _work(candidates)

    if totals["rows"]:
        logger.info(
            "session_events: compacted %d delta run(s) into %d fewer row(s) "
            "across %d session(s) idle more than %g hour(s)",
            totals["runs"], totals["rows"], totals["sessions"], idle_hours,
        )
    return totals


def _idle_candidates(
    cur: Any,
    cutoff: str,
    keep_tail_events: int,
    limit: int,
    after_session_id: str,
) -> List[str]:
    """Idle sessions with enough history to be worth compacting, id-ordered."""
    # The lease-valid-active-run exclusion is belt-and-braces on top of the
    # idle window (a streaming session bumps ``sessions.updated_at`` constantly,
    # so it cannot be inside the cutoff anyway) — the predicate is verbatim from
    # app/db/runs.py. It runs over at most ``limit`` candidate rows, not a list
    # page, so the correlated probe is not a hot path.
    cur.execute(
        "SELECT c.session_id AS session_id FROM session_event_counters c "
        "JOIN sessions s ON s.id = c.session_id "
        "WHERE c.next_seq > %s AND s.updated_at < %s AND c.session_id > %s "
        "AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.session_id = c.session_id "
        "AND r.state = 'active' AND r.lease_expires_at >= NOW()) "
        "ORDER BY c.session_id ASC LIMIT %s",
        (int(keep_tail_events) + 1, cutoff, after_session_id, int(limit)),
    )
    return [r["session_id"] for r in rows_to_list(cur.fetchall())]

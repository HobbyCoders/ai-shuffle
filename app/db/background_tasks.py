"""Durable background-task snapshots.

``task_registry`` (in-memory, rebuilt empty on restart) mirrors every task
transition into the ``background_tasks`` table through
``app.core.task_persistence``. Two recovery readers depend on these rows —
both keyed off the fact that the in-memory registry is empty after a restart:

- boot reconcile marks this install's stale non-terminal rows killed
  (``mark_stale_background_tasks_killed``);
- the stop-task durable force-settle fallback reads a single row
  (``get_background_task`` / ``mark_background_task_killed``) to settle a task
  the UI still shows "running" when nothing survives in memory.

Sidebar list/search reads and user-scoped updates use shared running-task
presence.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any, Dict, List, Optional, Tuple

from app.core.config import settings
from app.db.base import get_db, rows_to_list

logger = logging.getLogger(__name__)

# Terminal task statuses — a row in any of these needs no further reconcile.
# Single source of truth shared with ``query_session_lifecycle`` (import it,
# do not re-list) and used to build the stale-sweep SQL ``NOT IN`` predicate.
TERMINAL_STATUSES: tuple = ("completed", "error", "killed")


def _task_text(text: Optional[str]) -> Optional[str]:
    """Render NUL in free-form task text for PostgreSQL without hiding byte loss.

    Monitor stdout (including binary output) reaches terminal summaries verbatim.
    PostgreSQL rejects U+0000 in text, aborting even unrelated rows in the batch.
    Show each NUL as U+2400 SYMBOL FOR NULL in this durable mirror only; this is
    a lossy display representation, not an encoding to decode on restore. Live
    output, ordinary Unicode, literal escapes and generated identifiers stay
    unchanged. One-for-one replacement also preserves the existing text bounds.
    """
    return text.replace("\x00", "␀") if text is not None else None


def _ended_by_shutdown(snapshot: Dict[str, Any]) -> bool:
    """Whether this snapshot is a task the server's own shutdown stopped.

    Such a row owes its parent one note on the parent's next turn
    (``restart_note_owed``): a shutdown stop wakes nobody, so without the note
    the parent goes on waiting for a task that no longer runs. A user's Stop
    (reason ``user_stopped``) owes nothing.
    """
    from app.core.task_registry import SERVER_SHUTDOWN_REASON

    return snapshot.get("status") == "killed" and snapshot.get("reason") == SERVER_SHUTDOWN_REASON


def owed_restart_notes(session_id: str, limit: int = 500) -> List[Dict[str, Any]]:
    """The session's tasks a server shutdown stopped that it was not told of yet."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """SELECT task_id, kind, title, agent, roster_name FROM background_tasks
                 WHERE session_id = %s AND restart_note_owed AND status = 'killed'
                 ORDER BY updated_at, task_id LIMIT %s""",
            (session_id, int(limit)),
        )
        return rows_to_list(cursor.fetchall())


def clear_restart_notes(session_id: str, task_ids: List[str]) -> None:
    """Record that the session's next turn carried the note for ``task_ids``."""
    if not task_ids:
        return
    with get_db() as conn:
        conn.cursor().execute(
            "UPDATE background_tasks SET restart_note_owed = FALSE WHERE session_id = %s "
            f"AND task_id IN ({', '.join(["%s"] * len(task_ids))})",
            (session_id, *task_ids),
        )


def create_order_guard(cursor: Any) -> None:
    """Invalidate provenance written by pre-nonce installs, even at equal clocks.

    New writers still cannot launder cached scope: their upsert must clear any
    candidate at/below the legacy write's durable input boundary. Install this
    and backfill in the same schema transaction; no old statement is rejected.
    """
    from app.db.base import column_exists
    if not column_exists(cursor, "background_tasks", "turn_order_write_nonce"):
        return  # existing schema: its additive column pass installs the guard
    cursor.execute("""CREATE OR REPLACE FUNCTION background_task_order_guard()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE boundary BIGINT;
        BEGIN
            IF (TG_OP = 'INSERT' AND NEW.turn_order_write_nonce IS NULL) THEN
                SELECT COALESCE(MAX(insert_order), 0) INTO boundary FROM turns
                    WHERE session_id = NEW.session_id;
                NEW.turn_order_invalid_through := GREATEST(NEW.turn_order_invalid_through, boundary,
                    COALESCE(NEW.turn_order, -1), COALESCE(NEW.turn_order_upper_bound, -1));
                NEW.turn_order := NULL;
                NEW.turn_order_upper_bound := NULL;
                NEW.turn_order_incarnation := NULL;
                NEW.owner_asked := NULL;
                NEW.remote_stop_scope := NULL;
            ELSIF TG_OP = 'UPDATE' THEN
                IF NEW.turn_order_write_nonce IS NOT DISTINCT FROM OLD.turn_order_write_nonce THEN
                    SELECT COALESCE(MAX(insert_order), 0) INTO boundary FROM turns
                        WHERE session_id = NEW.session_id;
                    NEW.turn_order_invalid_through := GREATEST(OLD.turn_order_invalid_through, boundary,
                        COALESCE(OLD.turn_order, -1), COALESCE(OLD.turn_order_upper_bound, -1));
                    NEW.turn_order := NULL;
                    NEW.turn_order_upper_bound := NULL;
                    NEW.turn_order_incarnation := NULL;
                    NEW.owner_asked := NULL;
                NEW.remote_stop_scope := NULL;
                END IF;
            END IF;
            RETURN NEW;
        END $$""")
    cursor.execute("""DO $$ BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname='trg_background_task_order_guard'
                       AND tgrelid='background_tasks'::regclass) THEN
            CREATE TRIGGER trg_background_task_order_guard BEFORE INSERT OR UPDATE ON background_tasks
            FOR EACH ROW EXECUTE FUNCTION background_task_order_guard();
        END IF;
        END $$""")


def owner_asked(session_id: str, task_id: str) -> Optional[bool]:
    """Whether the owner asked for a task, as stored when it started."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT owner_asked FROM background_tasks WHERE session_id=%s AND task_id=%s",
                       (session_id, task_id))
        row = cursor.fetchone()
    return row["owner_asked"] if row else None


def upsert_background_task(snapshot: Dict[str, Any]) -> None:
    """Insert-or-update one task snapshot (latest state wins).

    ``snapshot`` is the coalesced record built by ``task_registry`` (see
    ``TaskRegistry._persist_task_state``). The row is stamped with THIS
    install's instance id — several installs share one Postgres and each
    mirrors only its own registry.
    """
    upsert_background_tasks([snapshot])


def upsert_background_tasks(snapshots: List[Dict[str, Any]]) -> None:
    """Persist a coalesced batch in one transaction."""
    if not snapshots:
        return
    def bounded_summary(snapshot: Dict[str, Any]) -> Optional[str]:
        text = _task_text(snapshot.get("summary")) or ""
        if len(text) <= 20_000:
            return text or None
        marker = "\n… [middle of terminal summary clipped] …\n"
        keep = 20_000 - len(marker)
        return text[:keep // 2] + marker + text[-(keep - keep // 2):]

    # Safe literal join: TERMINAL_STATUSES is a module constant.
    terminal_list = ", ".join(f"'{s}'" for s in TERMINAL_STATUSES)
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.executemany(
            f"""INSERT INTO background_tasks (
                    task_id, session_id, instance_id, kind, is_sdk_background,
                    tool_use_id, title, status, terminal_notified,
                    started_at, updated_at, summary, reason, report_path, report_chars,
                    agent, roster_name, model, remote_device_id, assignment_owner, turn_order, turn_order_upper_bound,
                    turn_order_incarnation, turn_order_write_nonce, remote_stop_scope,
                    restart_note_owed, owner_asked
                ) VALUES ({", ".join(["%s"] * 27)})
                ON CONFLICT (task_id, session_id) DO UPDATE SET
                    instance_id = EXCLUDED.instance_id,
                    kind = EXCLUDED.kind,
                    is_sdk_background = EXCLUDED.is_sdk_background,
                    tool_use_id = EXCLUDED.tool_use_id,
                    title = EXCLUDED.title,
                    status = EXCLUDED.status,
                    terminal_notified = EXCLUDED.terminal_notified,
                    started_at = EXCLUDED.started_at,
                    updated_at = EXCLUDED.updated_at,
                    turn_order_write_nonce = EXCLUDED.turn_order_write_nonce,
                    remote_stop_scope = EXCLUDED.remote_stop_scope,
                    owner_asked = EXCLUDED.owner_asked,
                    turn_order = CASE
                        WHEN EXCLUDED.turn_order > background_tasks.turn_order_invalid_through
                            THEN EXCLUDED.turn_order ELSE NULL END,
                    turn_order_upper_bound = CASE
                        WHEN EXCLUDED.turn_order > background_tasks.turn_order_invalid_through THEN NULL
                        WHEN EXCLUDED.turn_order_upper_bound > background_tasks.turn_order_invalid_through
                            THEN EXCLUDED.turn_order_upper_bound
                        WHEN background_tasks.started_at IS NOT DISTINCT FROM EXCLUDED.started_at
                            THEN background_tasks.turn_order_upper_bound
                        ELSE NULL END,
                    turn_order_incarnation = CASE
                        WHEN EXCLUDED.turn_order > background_tasks.turn_order_invalid_through
                          OR EXCLUDED.turn_order_upper_bound > background_tasks.turn_order_invalid_through
                            THEN EXCLUDED.started_at
                        WHEN background_tasks.started_at IS NOT DISTINCT FROM EXCLUDED.started_at
                            THEN background_tasks.turn_order_incarnation
                        ELSE NULL END,
                    summary = EXCLUDED.summary,
                    reason = EXCLUDED.reason,
                    report_path = EXCLUDED.report_path,
                    report_chars = EXCLUDED.report_chars,
                    agent = EXCLUDED.agent,
                    roster_name = EXCLUDED.roster_name,
                    model = EXCLUDED.model,
                    remote_device_id = EXCLUDED.remote_device_id,
                    assignment_owner = background_tasks.assignment_owner AND EXCLUDED.assignment_owner,
                    -- Decided on the write that ends the task; a rewrite of a
                    -- terminal row keeps it (a resumed task ends anew).
                    restart_note_owed = CASE
                        WHEN background_tasks.status NOT IN ({terminal_list})
                            THEN EXCLUDED.restart_note_owed
                        ELSE background_tasks.restart_note_owed END
                WHERE background_tasks.remote_stop_scope IS NULL OR
                    (EXCLUDED.remote_stop_scope IS NOT NULL AND
                     CAST(EXCLUDED.remote_stop_scope ->> 'epoch' AS BIGINT) >=
                     CAST(background_tasks.remote_stop_scope ->> 'epoch' AS BIGINT))""",
            [(
                snapshot.get("task_id"),
                snapshot.get("session_id"),
                settings.effective_instance_id,
                snapshot.get("kind"),
                bool(snapshot.get("is_sdk_background")),
                snapshot.get("tool_use_id"),
                _task_text(snapshot.get("title")),
                snapshot.get("status"),
                bool(snapshot.get("terminal_notified")),
                snapshot.get("started_at"),
                snapshot.get("updated_at"),
                bounded_summary(snapshot),
                (_task_text(snapshot.get("reason")) or "")[:256] or None,
                (_task_text(snapshot.get("report_path")) or "")[:4096] or None,
                snapshot.get("report_chars"),
                (_task_text(snapshot.get("agent")) or "")[:256] or None,
                (_task_text(snapshot.get("name")) or "")[:256] or None,
                (_task_text(snapshot.get("model")) or "")[:256] or None,
                snapshot.get("remote_device_id") or None,
                bool(snapshot.get("assignment_owner", True)),
                snapshot.get("turn_order"),
                snapshot.get("turn_order_upper_bound"),
                snapshot.get("started_at") if (snapshot.get("turn_order") is not None or
                                               snapshot.get("turn_order_upper_bound") is not None) else None,
                uuid.uuid4().hex,
                json.dumps(snapshot["remote_stop_scope"]) if snapshot.get("remote_stop_scope") else None,
                _ended_by_shutdown(snapshot),
                snapshot.get("owner_asked"),
            ) for snapshot in snapshots],
        )


def get_stop_order_proofs(session_id: str, task_ids: List[str]) -> Dict[str, Dict[str, Any]]:
    if not task_ids:
        return {}
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT task_id, started_at, turn_order, turn_order_upper_bound, turn_order_incarnation, remote_stop_scope "
                       "FROM background_tasks WHERE session_id=%s AND task_id IN (" +
                       ",".join(["%s"] * len(task_ids)) + ")", (session_id, *task_ids))
        return {row["task_id"]: dict(row) for row in cursor.fetchall()}


def get_running_task_presence(session_ids: List[str]) -> Dict[str, Dict[str, Any]]:
    """Shared durable presence and DB owner, including sessions with no work.

    No instance filter: a peer's work is just as visible as this install's.
    Only running rows count; retained terminal history never pins the sidebar.
    A wakeup the chat scheduled counts too (:func:`app.db.wakeups.armed_wake_sql`):
    the chat is waiting on it, so it must not read as idle until it fires.
    ``next_wake_at`` tells that wait apart from work that runs now
    (:func:`app.db.wakeups.waiting_until`).
    """
    from app.db.wakeups import next_wake_sql, waiting_until

    ids = list(dict.fromkeys(session_ids))
    if not ids:
        return {}
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"""SELECT s.id, s.api_user_id,
                       EXISTS (SELECT 1 FROM background_tasks b
                               WHERE b.session_id = s.id AND b.status = 'running') AS task_running,
                       {next_wake_sql('s.id')} AS next_fire_at
                  FROM sessions s WHERE s.id IN ({', '.join(["%s"] * len(ids))})""",
            ids,
        )
        return {
            row["id"]: {"api_user_id": row["api_user_id"],
                        "has_running_tasks": bool(row["task_running"]) or row["next_fire_at"] is not None,
                        "next_wake_at": waiting_until(row["next_fire_at"], work_running=bool(row["task_running"]))}
            for row in rows_to_list(cursor.fetchall())
        }


#: Kill attribution the boot reconcile stamps on a row the restart stranded.
#: ``task_registry`` reads a ``killed`` row carrying it back as "interrupted".
SERVER_RESTART_REASON = "server_restart"


def mark_stale_background_tasks_killed(
    summary: Optional[str] = None,
    *, stop=None,
) -> List[Dict[str, Any]]:
    """Boot reconcile: mark THIS install's non-terminal rows killed.

    Background work never survives a server restart, so any own-instance row
    still "running" at boot was stranded by the previous process. The one
    exception is a Task child running on another worker (``remote_device_id``
    set): the restart did not stop it and its report still comes back, so its
    row stays running. Mirrors
    ``startup_reconcile._clear_stale_parked_markers`` (instance-scoped; peer
    installs' rows are never touched). Each flipped row is stamped with reason
    ``server_restart`` (and ``summary`` when given) so a later read can tell a
    restart casualty from an ordinary kill. Returns the flipped rows (dicts with
    ``task_id``, ``session_id``, ``tool_use_id``, ``title``, ``kind``, ``agent``,
    ``roster_name``, ``model``, ``started_at``, ``terminal_notified``) so the
    caller can emit a terminal
    ``task.updated`` frame per row, settle the UI chip, rebuild the registry
    and tell each parent what was interrupted.
    """
    instance_id = settings.effective_instance_id
    # Safe literal join: TERMINAL_STATUSES is a module constant of trusted
    # string literals, never user input.
    terminal_list = ", ".join(f"'{s}'" for s in TERMINAL_STATUSES)
    from app.db.retention import mutate_batches
    rows = []
    mutate_batches("background_tasks",
        f"instance_id = %s AND status NOT IN ({terminal_list}) AND remote_device_id IS NULL",
        (instance_id,), keys=("task_id", "session_id"),
        update="status = 'killed', updated_at = CURRENT_TIMESTAMP, reason = %s, summary = COALESCE(%s, summary)",
        update_params=(SERVER_RESTART_REASON, summary),
        returning="task_id, session_id, tool_use_id, title, kind, agent, roster_name, model, started_at, terminal_notified",
        consume=rows.extend, stop=stop)
    return rows


def settle_never_started_remote_tasks(reason: str, *, stop=None) -> List[Dict[str, Any]]:
    """Boot repair: end the rows of a remote Task its target never started.

    The parent closes such a dispatch (``remote_tasks.completion_id`` =
    never-started), wakes the caller, then sets ``delivered_at``. The terminal
    status itself reaches this table only through the asynchronous snapshot
    queue, so a parent that died before the queue drained left the root's or
    caller's row ``running`` with ``remote_device_id`` set: the stale sweep
    skips it, and it reads as live work forever (a hand-off refuses to move
    the chat). Only dispatches already delivered are repaired (an undelivered
    close is the tracking replay's to finish), only rows still non-terminal
    (a terminal outcome is never overwritten), only this install's rows. The
    caller was woken, so the row is latched notified. Idempotent: the root
    and caller rows may commit in separate batches, and a restart between
    them is repaired by the next boot. Returns the changed rows (``task_id``,
    ``session_id``).
    """
    from app.db.remote_tasks import NEVER_STARTED_COMPLETION
    from app.db.retention import mutate_batches

    terminal_list = ", ".join(f"'{s}'" for s in TERMINAL_STATUSES)
    rows: List[Dict[str, Any]] = []
    mutate_batches("background_tasks",
        f"instance_id = %s AND status NOT IN ({terminal_list}) AND EXISTS ("
        "SELECT 1 FROM remote_tasks r WHERE r.worker_session_id = background_tasks.task_id "
        "AND r.completion_id = %s AND r.delivered_at IS NOT NULL "
        "AND background_tasks.session_id IN (r.root_session_id, r.owner_session_id))",
        (settings.effective_instance_id, NEVER_STARTED_COMPLETION), keys=("task_id", "session_id"),
        update=("status = 'error', reason = %s, terminal_notified = TRUE, "
                "updated_at = CURRENT_TIMESTAMP, turn_order_write_nonce = %s"),
        update_params=(reason, uuid.uuid4().hex),
        returning="task_id, session_id", consume=rows.extend, stop=stop)
    return rows


def list_session_terminal_background_tasks(
    session_id: str, limit: int = 200,
) -> List[Dict[str, Any]]:
    """A session's finished task rows, newest first, for rebuilding its registry.

    After a restart the in-memory registry is empty, so a parent asking for its
    workers (``TaskList``, ``ListAgents``, ``SendMessage``) has only these rows
    left. Only terminal rows, plus Task children running on another worker
    (``remote_device_id`` set): any other non-terminal row belongs to live work
    (another install's, or this process's own, which is already in memory),
    whereas a remote child keeps running across this worker's restart. Bounded
    so a long-lived session cannot pull its whole history into memory.
    """
    terminal_list = ", ".join(f"'{s}'" for s in TERMINAL_STATUSES)
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"""SELECT task_id, session_id, kind, tool_use_id, title, status,
                       started_at, updated_at, summary, reason, report_path,
                       report_chars, agent, roster_name, model, remote_device_id,
                       assignment_owner, terminal_notified, turn_order, turn_order_upper_bound, turn_order_incarnation, remote_stop_scope, owner_asked
                  FROM background_tasks
                 WHERE session_id = %s
                   AND (status IN ({terminal_list}) OR remote_device_id IS NOT NULL)
                 ORDER BY updated_at DESC
                 LIMIT %s""",
            (session_id, int(limit)),
        )
        return rows_to_list(cursor.fetchall())


def list_stale_nonterminal_background_tasks(
    older_than_seconds: int,
) -> List[Dict[str, Any]]:
    """THIS install's non-terminal rows not updated for ``older_than_seconds``.

    Feed for the periodic stale-task sweep (``startup_reconcile.
    settle_stale_background_task_rows``): a non-terminal row this old whose
    task the in-memory registry no longer knows can never settle on its own —
    the boot reconcile only runs at boot, and an install can stay up for weeks.
    Read-only; instance-scoped like the boot sweep. A Task child running on
    another worker is never stale here: its row settles when its report
    arrives. Returns dicts with
    ``task_id``, ``session_id``, ``tool_use_id``, ``title``, ``status``.
    """
    instance_id = settings.effective_instance_id
    # Safe literal join: TERMINAL_STATUSES is a module constant of trusted
    # string literals, never user input.
    terminal_list = ", ".join(f"'{s}'" for s in TERMINAL_STATUSES)
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"""SELECT task_id, session_id, tool_use_id, title, status
                  FROM background_tasks
                 WHERE instance_id = %s
                   AND status NOT IN ({terminal_list})
                   AND remote_device_id IS NULL
                   AND updated_at < NOW() - make_interval(secs => %s)""",
            (instance_id, older_than_seconds),
        )
        return rows_to_list(cursor.fetchall())


def list_sessions_with_killed_swarms(
    session_id: Optional[str] = None, limit: int = 200,
) -> List[str]:
    """Sessions holding a killed Swarm workflow row of THIS install, newest first.

    Feed for orphaned-Swarm settlement (``app.core.swarm.settle_orphans``). A
    coordinator that finishes publishes its terminal snapshot BEFORE it settles
    its own task row (id ``swarm_…``), so a snapshot can only be left
    ``running`` when something else ended that row: a restart reap, the stale
    sweep or a stop, all of which write ``killed``. Instance-scoped: another
    install's workflow is that install's to settle. Pass ``session_id`` to ask
    about one session. Read-only and bounded.
    """
    scope = " AND session_id = %s" if session_id else ""
    params: tuple = (settings.effective_instance_id, "swarm_%")
    if session_id:
        params += (session_id,)
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"""SELECT session_id FROM background_tasks
                 WHERE instance_id = %s AND task_id LIKE %s
                   AND status = 'killed'{scope}
                 GROUP BY session_id
                 ORDER BY MAX(updated_at) DESC
                 LIMIT %s""",
            (*params, int(limit)),
        )
        rows = rows_to_list(cursor.fetchall())
    return [str(row["session_id"]) for row in rows if row.get("session_id")]


def list_session_nonterminal_background_tasks(
    session_id: str,
) -> List[Dict[str, Any]]:
    """THIS install's still-running rows for ONE session.

    Feed for the park watchdog (``startup_reconcile.sweep_stalled_parks``):
    when a session has been parked past the hard ceiling with no wake, these
    are the tasks it is parked ON, and forcing their terminal frames is what
    wakes it. Read-only; instance-scoped like the other sweeps.
    """
    instance_id = settings.effective_instance_id
    # Safe literal join: TERMINAL_STATUSES is a module constant of trusted
    # string literals, never user input.
    terminal_list = ", ".join(f"'{s}'" for s in TERMINAL_STATUSES)
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"""SELECT task_id, session_id, tool_use_id, title, status, kind,
                       remote_device_id
                  FROM background_tasks
                 WHERE instance_id = %s
                   AND session_id = %s
                   AND status NOT IN ({terminal_list})""",
            (instance_id, session_id),
        )
        return rows_to_list(cursor.fetchall())


def worker_progress_evidence(
    worker_session_id: str, window_seconds: int,
) -> Optional[str]:
    """Why a local Task worker's session counts as alive, or ``None``.

    Feed for the park watchdog's force stage: a parent parked on a worker that
    is still doing its job is waiting, not stranded, and its task must not be
    settled by a timer. A Task worker's task id IS its session id. Two kinds of
    evidence count, both read from durable rows so they hold whichever process
    wrote them:

    * ``"recent_activity"`` — the worker's newest transcript event is younger
      than ``window_seconds``. Every turn start, model message, tool call and
      tool result is an event, so a worker that is thinking, editing or running
      tools keeps this fresh; a hung or finished one stops writing.
    * ``"parked_on_own_work"`` — the worker is itself parked (its last turn is
      ``parked`` with no turn after it) on background work of its own that is
      still running, e.g. a Monitor watching CI. That park is bounded by the
      same watchdog on the worker's session, so waiting on it cannot be
      unbounded: if the worker's own wait is lost, the watchdog breaks it and
      the worker either writes again or goes quiet and is reaped next time.

    Anything else — no session, a quiet transcript, a worker idle at rest —
    returns ``None`` and the watchdog settles the task as before. Instance-
    scoped where it reads task rows, like the other sweeps.
    """
    instance_id = settings.effective_instance_id
    terminal_list = ", ".join(f"'{s}'" for s in TERMINAL_STATUSES)
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """SELECT created_at > NOW() - make_interval(secs => %s) AS fresh
                  FROM session_events
                 WHERE session_id = %s
                 ORDER BY seq DESC
                 LIMIT 1""",
            (int(window_seconds), worker_session_id),
        )
        row = cursor.fetchone()
        if row is not None and bool(row["fresh"]):
            return "recent_activity"
        cursor.execute(
            f"""SELECT 1 AS parked
                  FROM turns t
                 WHERE t.session_id = %s
                   AND t.state = 'parked'
                   AND NOT EXISTS (
                         SELECT 1 FROM turns t2
                          WHERE t2.session_id = t.session_id
                            AND t2.created_at > t.ended_at
                            AND NOT (t2.state = 'aborted'
                                     AND COALESCE(t2.stop_reason, '') = 'held_progress'))
                   AND EXISTS (
                         SELECT 1 FROM background_tasks b
                          WHERE b.session_id = t.session_id
                            AND b.instance_id = %s
                            AND b.status NOT IN ({terminal_list}))
                 LIMIT 1""",
            (worker_session_id, instance_id),
        )
        if cursor.fetchone() is not None:
            return "parked_on_own_work"
    return None


def sessions_with_live_work(session_ids: list[str]) -> set[str]:
    """Those of these sessions with a running background task or an armed wakeup."""
    from app.db.wakeups import armed_wake_sql

    if not session_ids:
        return set()
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"""SELECT s.id FROM sessions s
                 WHERE s.id IN ({", ".join(["%s"] * len(session_ids))})
                   AND (EXISTS (SELECT 1 FROM background_tasks b
                                 WHERE b.session_id = s.id AND b.status = 'running')
                        OR {armed_wake_sql("s.id")})""",
            tuple(session_ids),
        )
        return {row["id"] for row in cursor.fetchall()}


def latest_worker_steps(worker_session_ids: List[str]) -> Dict[str, Tuple[str, Dict[str, Any]]]:
    """Each worker's newest tool call or message, as ``(event type, payload)``.

    Reasoning is skipped: it is not addressed to anyone. A live turn records a
    message only as text deltas; the newest ones since the last input are
    joined into one.
    """
    from app.db import session_event_store
    from app.db.session_events import _parse_payload

    steps: Dict[str, Tuple[str, Dict[str, Any]]] = {}
    with get_db() as conn:
        cursor = conn.cursor()
        for worker_id in worker_session_ids:
            written = ""
            try:
                newest = session_event_store.read(
                    cursor, worker_id, ("event_type", "payload"), limit=20, newest_first=True,
                    types=("tool.use", "message.assistant", "assistant.text_delta", "message.user", "turn.started"))
            except session_event_store.DamagedBlockError as exc:
                session_event_store.leave_out(worker_id, "Showing a worker's progress", exc)
                continue
            for row in newest:
                payload = _parse_payload(row["payload"])
                if row["event_type"] == "assistant.text_delta":
                    written = str(payload.get("text") or payload.get("delta") or "") + written
                elif written.strip():
                    break
                elif (row["event_type"] in ("tool.use", "message.assistant")
                      and payload.get("kind") != "thinking"):
                    steps[worker_id] = (row["event_type"], payload)
                    break
            if written.strip():
                steps[worker_id] = ("message.assistant", {"content": written})
    return steps


def get_background_task(task_id: str, session_id: str) -> Optional[Dict[str, Any]]:
    """Read one durable task row (or ``None``) by its (task_id, session_id) key.

    Used by the ``stop_session_task`` durable force-settle fallback: post-restart
    the in-memory registry is empty, so the only remaining truth for a task the
    UI still shows "running" is this row. Returns the columns needed to settle
    it: ``task_id``, ``session_id``, ``kind``, ``tool_use_id``, ``title``,
    ``status``, ``started_at``, ``updated_at``.

    The two timestamps are also what ``TaskRegistry._durable_task`` needs: when
    nothing survives in memory this row is the only answer ``TaskGet`` can give
    a parent asking about its own finished worker, and a record with no times on
    it reads as a task that never ran.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """SELECT task_id, session_id, kind, tool_use_id, title, status,
                       started_at, updated_at, summary, reason, report_path, report_chars,
                       agent, roster_name, model, remote_device_id,
                       assignment_owner, terminal_notified, turn_order, turn_order_upper_bound, turn_order_incarnation, remote_stop_scope, owner_asked
                  FROM background_tasks
                 WHERE task_id = %s AND session_id = %s""",
            (task_id, session_id),
        )
        row = cursor.fetchone()
    return dict(row) if row is not None else None


def settle_background_task_row(task_id: str, session_id: str, status: str) -> bool:
    """Write a terminal ``status`` to ONE row that is still non-terminal.

    For a task the in-memory registry already finished whose terminal snapshot
    never landed (the persistence queue drops a failed write). A row that is
    already terminal is left alone. Returns True when a row changed.
    """
    if status not in TERMINAL_STATUSES:
        raise ValueError(f"not a terminal status: {status!r}")
    terminal_list = ", ".join(f"'{s}'" for s in TERMINAL_STATUSES)
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"""UPDATE background_tasks
                   SET status = %s, updated_at = CURRENT_TIMESTAMP, turn_order_write_nonce = %s
                 WHERE task_id = %s AND session_id = %s
                   AND status NOT IN ({terminal_list})""",
            (status, uuid.uuid4().hex, task_id, session_id),
        )
        return (cursor.rowcount or 0) > 0


def mark_background_task_killed(task_id: str, session_id: str) -> None:
    """Flip ONE durable task row to ``killed`` by its (task_id, session_id) key.

    Single-row counterpart to ``mark_stale_background_tasks_killed`` used by the
    ``stop_session_task`` durable force-settle fallback when it reaps a
    still-non-terminal row.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """UPDATE background_tasks
                   SET status = 'killed', updated_at = CURRENT_TIMESTAMP, turn_order_write_nonce = %s
                 WHERE task_id = %s AND session_id = %s""",
            (uuid.uuid4().hex, task_id, session_id),
        )

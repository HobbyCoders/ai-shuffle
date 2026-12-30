"""The owner's spending and run-time limits: the one policy for background work.

The app enforces these, never the model. Only the owner-only limits API changes
them (``/api/v1/owner/limits``, shown in Settings > Usage); no
model-facing tool can raise, switch off or reset them. Historical SQL and peer
accounting identifiers are compatibility, not a dedicated assistant runner.

They are the only money and run-time control for background work. The
owner's agent, its duties and tasks, watches and the chats a task hands work
to have no budget, cap or time limit of their own; columns older builds kept
for those are not read. With a limit off, nothing stops that work for money
or time; with it on, everything below is counted together and stopped here.

What counts
-----------
Owner coordination chats (``orchestration_limits.role``: a no-project owner
chat) and every job they start: Task workers and the chats they start with
StartSession, nested or not, and the project chats a task hands work to
(``task_handoffs``). Watch alert generation is charged from admission; a
duty's run holds its reservation while in flight (``_work_held``); watch
investigation chats, duty runs and live watch turns are charged through
usage_log. Investigation chats and duty runs are jobs for the job time limit.

Task workers and chats a coordination chat started on another worker count too
(``assistant_remote_jobs``). That worker books their turns in its own
``usage_log``, so the spend is charged to this limit only. Every pass of
:func:`enforce` asks each such worker (control action ``remote-usage``) for the
job's cumulative cost: the job's own turns, the Task workers it started there
and its running turns' per-call costs. The rise over the highest total seen
before is booked once, here, when it is learned (``assistant_remote_costs``),
so an answer seen twice, a restart or a worker that comes back after being
unreachable never counts a dollar twice and never loses one. Cost a worker
could not report yet counts on the day it arrives. A worker on a release
without the action is read from its mirrored ``sessions.total_cost_usd``
instead.

The cost source is the one automations and Stats use: the per-turn
``usage_log`` booking of the turn's reported ``total_cost_usd``. A turn counts
on the day it is booked. For subscription legs that figure is the app's
API-price estimate (fluid prices the call from its model table; the Claude
CLI reports its own estimate), so the limit holds for them too. A model the
price table does not know books $0, which the run-time limit still covers.
Turns still running add their per-call ``turn.usage`` costs from the event
log, so one long turn cannot run past the limit before it settles. Turns the
owner typed in a coordination chat or a job are not counted or stopped.

The day starts at midnight in the owner's timezone preference when one is
recorded (Settings > General > Time zone), else UTC.

Enforcement
-----------
* At the limit, new background work is refused (Task, StartSession,
  MessageSession, watch investigations) and unattended turns in jobs do not start.
* ``enforce`` runs on the watch manager's loop: at the limit it stops the
  live unattended turns of coordination work with the ordinary Stop path, and
  it stops a job that has worked longer than the job time limit. Turns a
  person started inside a job are left alone.
* A job on another worker is stopped the way that kind of job is stopped
  from here. A Task child goes through the one remote stop path, as Stop on
  its card or Swarm cancel does: the supervisor's teardown when it has a
  record here, else ``remote_task.stop_remote_child``. That stop is durable
  (sent again when the worker answers), withdraws the child's approval
  prompts here and makes a later SendMessage refuse to resume it. A chat gets
  the ``interrupt`` control action on each running turn, as Stop on a
  mirrored chat does. Turns a person started there are left alone too.
* SendMessage to a Task child on another worker is refused at the limit
  (``message_refusal``), as the turn it would start is for a local child.
"""

from __future__ import annotations
from typing import Any

import json
import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Optional

from app.core import owner_services as service
from app.db import owner_state as store, session_event_store, spending_limits as limits_db
from app.db.async_database import run_sync
from app.db.base import get_db, row_to_dict

logger = logging.getLogger(__name__)

WHERE_TO_CHANGE = "only the owner can change it in Settings > Usage"
WARN_FRACTION = 0.8
# Turn sources a person started. Inside a job these are never stopped or
# refused by the limits: the owner chose to run them.
PERSON_SOURCES = frozenset({"user", "queue", "worktree", "resume", "api", "answer"})
LIVE_STATES = ("running", "interrupting", "draining")
# A linked session created this close to (or after) its link was started by
# the research loop, so its whole working time is the job's run time.
CREATED_BY_ASSISTANT = timedelta(minutes=5)
_CHUNK = 400

# Jobs on another worker (``assistant_remote_jobs``).
from app.core.owner_compat import (
    REMOTE_USAGE_ACTION,
    SPENDING_INTERRUPT_SOURCE,
    SPENDING_STOP_REASON_PREFIX,
    SPENDING_USAGE_SCOPE,
)
REMOTE_WIRE_VERSION = 1
REMOTE_TIMEOUT = 15.0
MAX_REMOTE_IDS = 200
MAX_REMOTE_TURNS = 20
#: A cumulative cost above this is not believed.
MAX_REPORTED_USD = 1_000_000.0
#: A job its worker reported idle, with nothing new spent, for this long is
#: not asked about any more.
REMOTE_IDLE_FOR = timedelta(hours=24)
TASK_JOB, CHAT_JOB = "task", "chat"
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def assistant_id():
    return service.assistant_id()


def _utc(value) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _money(value) -> str:
    return f"${value:,.2f}"


def _duration(minutes) -> str:
    if minutes % 60 == 0:
        hours = minutes // 60
        return f"{hours}-hour" if hours else f"{minutes}-minute"
    return f"{minutes}-minute"


# ---------------------------------------------------------------------------
# The day
# ---------------------------------------------------------------------------

def owner_timezone():
    """``(tzinfo, name)`` from the owner's timezone preference, else UTC.

    "local" (follow the browser) reads the zone the browser last resolved
    (``timezone_resolved``, as chats' time context does); none saved is UTC.
    Both keys are read under the owner's own preference identity first. Only
    when neither is saved there (say, the zone was saved before the worker was
    linked to an account) does any non-API identity's count, newest first per
    key, as before.
    """
    from zoneinfo import ZoneInfo

    from app.core.preference_identity import principal_preference_identity
    keys = "key IN ('timezone','timezone_resolved')"
    try:
        try:
            identity = principal_preference_identity({"kind": "admin"})
        except Exception:  # noqa: BLE001 - no owner identity: the fallback below
            identity = None
        with get_db() as conn:
            cursor = conn.cursor()
            rows = []
            if identity:
                cursor.execute(f"SELECT key, value FROM user_preferences WHERE user_type=%s AND user_id=%s "
                               f"AND {keys}", identity)
                rows = [row_to_dict(r) for r in cursor.fetchall()]
            if not rows:
                cursor.execute(f"SELECT key, value FROM user_preferences WHERE user_type<>'api_user' AND {keys} "
                               "ORDER BY updated_at DESC")
                rows = [row_to_dict(r) for r in cursor.fetchall()]
        prefs: dict[str, Any] = {}
        for row in rows:  # Newest first: the first of each key wins.
            value = row.get("value")
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except ValueError:
                    pass
            prefs.setdefault(row["key"], value)
        value = prefs.get("timezone")
        if not value or value == "local":
            value = prefs.get("timezone_resolved")
        if isinstance(value, str) and value and value != "local":
            return ZoneInfo(value), value
    except Exception:  # noqa: BLE001 - an unreadable or unknown zone is UTC
        logger.debug("Assistant limits: owner timezone unreadable", exc_info=True)
    return timezone.utc, "UTC"


def day_window(now=None):
    """``(day, start, resets_at, timezone name)``; start and resets_at in UTC."""
    tz, name = owner_timezone()
    local = (now or datetime.now(timezone.utc)).astimezone(tz)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    # Next local midnight; normalise through UTC so DST days are right.
    following = (start + timedelta(days=1, hours=2)).replace(hour=0, minute=0, second=0, microsecond=0)
    return local.date().isoformat(), start.astimezone(timezone.utc), following.astimezone(timezone.utc), name


# ---------------------------------------------------------------------------
# What coordination work spent today
# ---------------------------------------------------------------------------


def _tracked(cursor: Any, roles: dict[str, Any]) -> dict[str, Any]:
    """``{session_id: counted-from}`` for coordinators, their jobs and research runs."""
    tracked: dict = {sid: None for sid in roles}
    cursor.execute(
        "SELECT e.session_id,e.created_at FROM watch_events e JOIN watches w ON w.id=e.watch_id "
        "WHERE w.worker_id=%s AND e.session_id IS NOT NULL "
        "AND e.route IN ('investigate','work')",
        (assistant_id(),),
    )
    for row in cursor.fetchall():
        sid = row["session_id"]
        since = _utc(row["created_at"])
        if sid not in tracked or (since and (tracked[sid] is None or since < tracked[sid])):
            tracked[sid] = since
    return tracked


def _chunks(ids):
    ids = list(ids)
    for index in range(0, len(ids), _CHUNK):
        yield ids[index:index + _CHUNK]


def _watch_turns(cursor: Any, owned: Any = None) -> dict[str, set[str]]:
    """Live deliveries count only their own turns, even after a watch stops.

    ``owned`` decides whether a remote delivery's receipt is this worker's
    (default ``owner_services._owned_here``); a removal that cannot read this
    worker's device id passes each device assumption explicitly instead
    (:func:`_removal_rows`)."""
    cursor.execute(
        "SELECT e.session_id, COALESCE(e.turn_id,t.id) AS turn_id "
        "FROM watch_events e JOIN watches w ON w.id=e.watch_id "
        "LEFT JOIN turns t ON t.session_id=e.session_id "
        "AND t.command_id=COALESCE(e.command_id,e.id) "
        "WHERE w.worker_id=%s AND e.route='live' AND e.session_id IS NOT NULL",
        (assistant_id(),),
    )
    rows = list(cursor.fetchall())
    # Remote executors never replicate executable watch rows. Their receiver
    # receipts identify only the host-admitted watch commands, not owner turns
    # elsewhere in the same (possibly project-bound) creating chat.
    cursor.execute(
        "SELECT t.session_id,t.id AS turn_id,s.instance_id,s.owner_device_id,s.api_user_id "
        "FROM watch_receipts r JOIN turns t ON t.command_id=r.event_id AND t.source='watch' "
        "JOIN sessions s ON s.id=t.session_id",
    )
    # Reuse admission's device-first predicate, including its standalone fallback.
    # A matching legacy instance must not override another device's ownership.
    rows.extend(row for row in cursor.fetchall() if (owned or service._owned_here)(row))
    tracked: dict[str, set[str]] = {}
    for row in rows:
        if row["turn_id"]:
            tracked.setdefault(row["session_id"], set()).add(row["turn_id"])
    return tracked


def _attempt_of(key: Any) -> tuple[str | None, str | None]:
    """``(run, start)`` of the attempt a turn's settlement key names, else Nones."""
    try:
        value = json.loads(key) if isinstance(key, str) else None
    except ValueError:
        return None, None
    if isinstance(value, list) and len(value) == 4 and isinstance(value[2], str) and value[2]:
        return value[2], str(value[3])
    return None, None


def _attempt_records(cursor: Any, turn_ids: Any) -> dict[tuple[str, str], dict[str, Any]]:
    """``{(turn, run): record}`` of who started each attempt of ``turn_ids``
    (``turn_attempt_sources``, written as each attempt starts)."""
    records: dict[tuple[str, str], dict[str, Any]] = {}
    for ids in _chunks(sorted({turn for turn in turn_ids if turn})):
        cursor.execute("SELECT turn_id, run_id, source, human_input FROM turn_attempt_sources"
                       f" WHERE turn_id IN ({', '.join(['%s'] * len(ids))})", tuple(ids))
        for row in cursor.fetchall():
            records[(row["turn_id"], row["run_id"])] = row_to_dict(row)
    return records


def _attempt_person(source: Any, payload: Any, record: dict[str, Any] | None) -> bool:
    """Whether an attempt was a person's input: its own record (``record``,
    from :func:`_attempt_records`), which no later change to the turn's row
    alters, else the row's (an attempt with no run, or started by an earlier
    build)."""
    if record is not None:
        return _person_input(record.get("source"),
                             {"question_answer_human_input": record.get("human_input")})
    return _person_input(source, payload)


def _booked_items(
    cursor: Any,
    tracked: dict[str, Any],
    start: datetime,
    roles: dict[str, Any] | None = None,
    watch_turns: Any = None,
) -> list[tuple[str, str, float, Any]]:
    """``(settlement key, session, cost, booked at)`` of each counted booking."""
    from app.db.analytics import _TURN_ID_LEN
    roles = roles or {}
    items = []
    for chunk in _chunks(tracked):
        marks = ", ".join(["%s"] * len(chunk))
        # Same primary-key settlement join as analytics: [session, turn, attempt].
        cursor.execute(
            "SELECT ul.id, ul.settlement_key, ul.session_id, ul.cost_usd, ul.created_at, t.source,"
            " t.payload, t.id AS turn_id FROM usage_log ul LEFT JOIN turns t ON"
            " t.session_id=ul.session_id AND"
            f" t.id=substr(ul.settlement_key, length(ul.session_id)+6, {_TURN_ID_LEN}) WHERE"
            f" ul.session_id IN ({marks}) AND ul.created_at >= %s",
            (*chunk, start),
        )
        rows = cursor.fetchall()
        records = _attempt_records(cursor, [row["turn_id"] for row in rows if roles.get(row["session_id"])])
        for row in rows:
            allowed = (watch_turns or {}).get(row["session_id"])
            if allowed is not None and row["turn_id"] not in allowed:
                continue
            kind = roles.get(row["session_id"])
            record = records.get((row["turn_id"], _attempt_of(row["settlement_key"])[0]))
            if kind and _attempt_person(row["source"], row["payload"], record):
                continue
            since = tracked.get(row["session_id"])
            booked_at = _utc(row["created_at"])
            if since is not None and booked_at is not None and booked_at < since:
                continue
            items.append((row["settlement_key"] or f"usage:{row['id']}", row["session_id"],
                          max(0.0, float(row["cost_usd"] or 0)), row["created_at"]))
    return items


def _booked(
    cursor: Any,
    tracked: dict[str, Any],
    start: datetime,
    roles: dict[str, Any] | None = None,
    watch_turns: Any = None,
) -> float:
    return math.fsum(cost for _k, _s, cost, _at in _booked_items(cursor, tracked, start, roles, watch_turns))


def has_live_turns() -> bool:
    """Whether any local turn could be selected by the enforcement pass."""
    with get_db() as conn:
        cursor = conn.cursor()
        # Match the partial index idx_turns_one_live_per_session, even for a generic plan.
        cursor.execute("SELECT 1 FROM turns WHERE state IN ('running','interrupting','draining') LIMIT 1")
        return cursor.fetchone() is not None


def _live_turns(cursor, session_ids):
    turns = []
    states = ", ".join(["%s"] * len(LIVE_STATES))
    for chunk in _chunks(session_ids):
        marks = ", ".join(["%s"] * len(chunk))
        cursor.execute(f"SELECT * FROM turns WHERE session_id IN ({marks}) AND state IN ({states})",
                       (*chunk, *LIVE_STATES))
        turns.extend(row_to_dict(row) for row in cursor.fetchall())
    return turns


def _call_cost(usage):
    """One per-call usage record's cost, or ``None`` when it does not count:
    no ``model_call_index`` (a coalesced gauge), or no positive numeric cost.
    Only a record that counts claims its call index, so a costless context
    snapshot of a call (the delegated leg writes one with the call's index)
    never hides the call's paid record, whichever is read first."""
    if not isinstance(usage, dict) or usage.get("model_call_index") is None:
        return None
    cost = usage.get("cost_usd")
    if not isinstance(cost, (int, float)) or isinstance(cost, bool) or cost <= 0:
        return None
    return float(cost)


def _in_flight(cursor, tracked, live, roles=None):
    """Per-call costs of turns not booked yet (their current attempt only).

    Records without a ``model_call_index`` are coalesced gauges and would
    count a call several times; they wait for the turn's booking instead.
    Each call counts once, by :func:`_call_cost`.
    """
    return math.fsum(cost for _k, _s, cost, _at in _in_flight_items(cursor, tracked, live, roles))


def _in_flight_items(cursor, tracked, live, roles=None):
    """:func:`_in_flight`'s calls as ``(key, session, cost, at)``.

    An attempt's booking covers its own calls (booking first): a live turn
    whose current attempt already booked (its exact settlement key, which
    the producer captured from this row) adds none of them, so the live
    figure and what a delete keeps count that attempt once. An earlier
    attempt's booking, even under the same run id, covers nothing here."""
    from app.core.query_persistence import usage_settlement_key
    items = []
    for turn in live:
        if turn["session_id"] in (roles or {}) and _person_input(turn.get("source"), turn.get("payload")):
            continue
        cursor.execute("SELECT 1 FROM usage_log WHERE session_id=%s AND settlement_key=%s LIMIT 1",
                       (turn["session_id"], usage_settlement_key(turn["session_id"], turn)))
        if cursor.fetchone():
            continue
        since = max(filter(None, (_utc(turn.get("started_at")), tracked.get(turn["session_id"]))), default=None)
        seen = set()
        try:
            calls = session_event_store.read(cursor, turn["session_id"], ("payload", "created_at"),
                                             turn_id=turn["id"], types=("turn.usage",), packed_since=since)
        except session_event_store.DamagedBlockError as exc:
            session_event_store.leave_out(turn["session_id"], "Counting spend", exc)
            continue
        for row in calls:
            at = _utc(row["created_at"])
            if since is not None and at is not None and at < since:
                continue
            payload = row["payload"]
            if isinstance(payload, str):
                payload = json.loads(payload)
            usage = (payload or {}).get("usage")
            cost = _call_cost(usage)
            if cost is None or usage["model_call_index"] in seen:
                continue
            seen.add(usage["model_call_index"])
            run = turn.get("run_id") or turn["id"]
            items.append((f"call:{turn['session_id']}:{run}:{usage['model_call_index']}",
                          turn["session_id"], cost, row["created_at"]))
    return items


def _unbooked_items(
    cursor: Any, tracked: dict[str, Any], live: list[dict[str, Any]], start: datetime,
    roles: dict[str, Any] | None = None, watch_turns: Any = None,
) -> list[tuple[str, str, float, Any]]:
    """``(key, session, cost, at)`` of each paid call an attempt reported and
    never booked: an attempt an app restart cut off, or one whose booking
    never came, once it is no longer the live attempt :func:`_in_flight`
    counts. Each call counts once (its run and call index), on the day it was
    made; an attempt a booking names (its settlement key's run) is counted by
    that booking instead. A duty run settled without a booking adds only what
    its settlement exceeds these calls by (``_work_held``). Records without a
    run id are left to :func:`_in_flight`."""
    roles = roles or {}
    live_runs = {turn["run_id"] for turn in live if turn.get("run_id")}
    items = []
    for chunk in _chunks(tracked):
        marks = ", ".join(["%s"] * len(chunk))
        # Only a session whose run lease was active in the window can hold
        # calls from it: most tracked sessions are long-finished runs.
        cursor.execute(
            f"SELECT DISTINCT session_id FROM runs WHERE session_id IN ({marks})"
            " AND (updated_at >= %s OR heartbeat_at >= %s)", (*chunk, start, start))
        chunk = [row["session_id"] for row in cursor.fetchall()]
        if not chunk:
            continue
        marks = ", ".join(["%s"] * len(chunk))
        # A booking comes after its attempt's calls, so today's are enough.
        cursor.execute(
            f"SELECT session_id, settlement_key FROM usage_log WHERE session_id IN ({marks})"
            " AND settlement_key IS NOT NULL AND created_at >= %s", (*chunk, start))
        booked = {(row["session_id"], _attempt_of(row["settlement_key"])[0]) for row in cursor.fetchall()}
        cursor.execute(
            "SELECT session_id, run_id, turn_id, payload, created_at FROM session_events WHERE"
            f" session_id IN ({marks}) AND event_type='turn.usage' AND run_id IS NOT NULL"
            " AND created_at >= %s", (*chunk, start))
        found = [row_to_dict(row) for row in cursor.fetchall()]
        # The rows are all there is, unless a chat was packed since ``start``.
        for sid in session_event_store.chats_with(cursor, chunk, ("turn.usage",), packed_since=start):
            try:
                packed = session_event_store.read(
                    cursor, sid, ("session_id", "run_id", "turn_id", "payload", "created_at"), types=("turn.usage",),
                    match=session_event_store.written_since(start), packed_since=start)
            except session_event_store.DamagedBlockError as exc:
                session_event_store.leave_out(sid, "Counting spend", exc)
                continue
            found += [row for row in packed if row["run_id"] is not None]
        events = [row for row in found
                  if row["run_id"] not in live_runs and (row["session_id"], row["run_id"]) not in booked]
        turn_ids = sorted({event["turn_id"] for event in events if event.get("turn_id")})
        records = _attempt_records(cursor, turn_ids)
        turns = {}
        for ids in _chunks(turn_ids):
            cursor.execute(f"SELECT id, source, payload FROM turns WHERE id IN ({', '.join(['%s'] * len(ids))})",
                           tuple(ids))
            turns.update({row["id"]: row_to_dict(row) for row in cursor.fetchall()})
        seen = set()
        for event in events:
            sid, run = event["session_id"], event["run_id"]
            allowed = (watch_turns or {}).get(sid)
            if allowed is not None and event.get("turn_id") not in allowed:
                continue
            since = tracked.get(sid)
            at = _utc(event["created_at"])
            if since is not None and at is not None and at < since:
                continue
            usage = (_payload(event["payload"]) or {}).get("usage")
            cost = _call_cost(usage)
            if cost is None or (sid, run, usage["model_call_index"]) in seen:
                continue
            seen.add((sid, run, usage["model_call_index"]))
            turn = turns.get(event.get("turn_id")) or {}
            if roles.get(sid) and _attempt_person(turn.get("source"), turn.get("payload"),
                                                  records.get((event.get("turn_id"), run))):
                continue
            items.append((f"call:{sid}:{run}:{usage['model_call_index']}", sid, cost, event["created_at"]))
    return items


def _unbooked(cursor, tracked, live, start, roles=None, watch_turns=None):
    return math.fsum(cost for _k, _s, cost, _at in _unbooked_items(cursor, tracked, live, start, roles,
                                                                   watch_turns))


def _snapshot(cursor):
    """Read everything that follows from one snapshot. A clear or delete
    moves a session's spend from its bookings and events to what it keeps in
    one commit, and a booking takes over its attempt's calls in one commit;
    statements reading them one by one could each see a different side of
    such a commit and count the spend twice or not at all. The first
    statement of the transaction (``get_db`` gives each block its own)."""
    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")


class _DeviceUnreadable(Exception):
    """This worker's device id cannot be read right now."""


def _device_id_or_unreadable():
    """This worker's device id (None off a network), for the two spending
    reads that can wait on it (a removal, :func:`_role_for_removal`, and the
    kept rows that wait on it, :func:`_carry_counts`).

    Raises :class:`_DeviceUnreadable` when the identity is missing or invalid
    (``IdentityError``) or the identity read itself was denied access to its
    folder or file (``IdentityUnreadable``, typed where the denial happens).
    Every other failure raises as it is: a database error, a timeout, another
    protection failure, an error about another file. Nothing is read again to
    classify the error, the identity is never replaced, and network startup
    is untouched."""
    from app.network import identity, runners

    try:
        return runners.self_device_id()
    except (identity.IdentityError, identity.IdentityUnreadable) as exc:
        raise _DeviceUnreadable(exc) from exc


def _carry_counts(rows):
    """The rows of ``assistant_limit_carry`` that count, of ``rows`` (each
    with ``pending_owner_device`` and ``pending_if_ours``). Job marks settle
    the same way, strictly, where a role is resolved
    (``orchestration_limits._Reads.handoff``).

    A row kept while this worker's device id could not be read names the owner
    device its attribution waits on (:func:`carry_removed`): it counts if that
    device is this worker's (``pending_if_ours``), or, for an owner-typed turn
    of a watch-tracked chat, if it is not. With the device id still
    unreadable, every such row counts: the total may be high until it is read
    again, never low, so it can never let more work start."""
    rows = list(rows)
    if not any(row.get("pending_owner_device") for row in rows):
        return rows
    try:
        device = _device_id_or_unreadable()
    except _DeviceUnreadable:
        return rows
    return [row for row in rows if not row.get("pending_owner_device")
            or (row["pending_owner_device"] == device) == bool(row.get("pending_if_ours", True))]


def _carried(cursor, start):
    """What background sessions spent and a clear or a delete removed the
    records of (``carry_removed``), counted on the day it was spent."""
    cursor.execute("SELECT cost_usd, pending_owner_device, pending_if_ours FROM assistant_limit_carry"
                   " WHERE assistant_id=%s AND booked_at >= %s", (assistant_id(), start))
    return math.fsum(max(0.0, float(row["cost_usd"] or 0)) for row in _carry_counts(cursor.fetchall()))


def _removal_items(cursor, session_id, roles, deleting, owned=None):
    """``(key, session, cost, at)`` of what the limits count for
    ``session_id`` under ``roles`` (and ``owned``, :func:`_watch_turns`),
    from the records a clear (``deleting`` False: unbooked attempts) or a
    delete (also bookings and live calls) removes, exactly as the limits'
    own readers select them."""
    tracked = {sid: since for sid, since in _tracked(cursor, roles).items() if sid == session_id}
    watch_turns = {}
    if session_id not in tracked:
        turns_here = _watch_turns(cursor, owned).get(session_id)
        if not turns_here:
            return []
        watch_turns = {session_id: turns_here}
        tracked = {session_id: None}
    live = [turn for turn in _live_turns(cursor, [session_id])
            if session_id not in watch_turns or turn["id"] in watch_turns[session_id]]
    items = _unbooked_items(cursor, tracked, live, _EPOCH, roles, watch_turns)
    if deleting:
        items += _booked_items(cursor, tracked, _EPOCH, roles, watch_turns)
        items += _in_flight_items(cursor, tracked, live, roles)
    return items


def _removal_rows(cursor, session_id, kind, pending, deleting):
    """``(item, pending owner device, counts if ours)`` to keep for
    ``session_id``. With the role known (``pending`` None), every counted
    item counts. With only the device comparison left open, the limits'
    selection is taken both ways, the chat this worker's (``kind``) and not
    (no role): what both select, with the same amount, counts either way and
    is kept once unconditionally; what only the first selects counts if the
    chat is this worker's; what only the second selects (owner-typed turns
    a watch-tracked chat counts when it is no coordinator here) counts if it
    is not."""
    roles = {session_id: kind} if kind in ("coordinator", "job") else {}
    if pending is None:
        return [(item, None, True) for item in _removal_items(cursor, session_id, roles, deleting)]

    def owned_if(ours_device):
        # A remote receipt's chat naming the pending device is this worker's
        # exactly when that device is (device first, as ``_owned_here`` with
        # a context); a legacy chat without one keeps the install rule.
        def owned(row):
            if not row or row.get("api_user_id") is not None:
                return False
            if row.get("owner_device_id"):
                return (row["owner_device_id"] == pending) == ours_device
            return row.get("instance_id") == assistant_id()
        return owned

    ours = _removal_items(cursor, session_id, roles, deleting, owned_if(True))
    theirs = _removal_items(cursor, session_id, {}, deleting, owned_if(False))
    common = set(ours) & set(theirs)
    rows = [(item, None, True) for item in ours if item in common]
    rows += [(item, pending, True) for item in ours if item not in common]
    rows += [(item, pending, False) for item in theirs if item not in common]
    keys = [item[0] for item, _device, _if in rows]
    if len(keys) != len(set(keys)):
        # One record selected both ways with different amounts: no split of it
        # is exact, so the removal rolls back rather than keep a wrong figure.
        raise ValueError(f"Session {session_id}: a record's amount differs by owner; nothing removed")
    return rows


def carry_removed(conn: Any, session_id: str, *, deleting: bool) -> int:
    """Keep a background session's spend before its records go; rows kept.

    Called in the transaction of a clear (``deleting=False``: its per-call
    usage events go, so what attempts reported and never booked is kept) or a
    delete (``deleting=True``: its ``usage_log`` rows are unlinked and its
    events go, so every counted booking, every unbooked attempt and the live
    attempt's calls are kept). Only what the limits count for this session
    is kept, each on the day it was spent and once per key, so it is never
    counted twice and never lost. A session the limits do not track keeps
    nothing. A failed read raises, so the clear or delete rolls back with it
    rather than lose spend the limits count.

    With this worker's device id unreadable, only the device comparison is
    left open (:func:`_role_for_removal`): what counts either way is kept as
    usual, once; what counts only if the chat is (or is not) this worker's is
    kept waiting on its owner device (:func:`_removal_rows`). :func:`_carry_counts` settles them once the
    device id is read again. A later keep of the same record with the device
    id readable replaces the waiting one.
    """
    cursor = conn.cursor()
    if not _has_spend_records(cursor, session_id):
        return 0  # Nothing a limit could count: no role or identity is read.
    kind, pending = _role_for_removal(session_id)
    rows = _removal_rows(cursor, session_id, kind, pending, deleting)
    aid = assistant_id()
    kept = 0
    for (key, sid, cost, at), device, if_ours in rows:
        if cost <= 0:
            continue
        cursor.execute(
            "INSERT INTO assistant_limit_carry (key, assistant_id, session_id, cost_usd, booked_at,"
            " pending_owner_device, pending_if_ours) VALUES (%s,%s,%s,%s,%s,%s,%s)"
            " ON CONFLICT (key) DO UPDATE SET pending_owner_device=NULL, pending_if_ours=TRUE"
            " WHERE EXCLUDED.pending_owner_device IS NULL"
            " AND assistant_limit_carry.pending_owner_device IS NOT NULL",
            (key, aid, sid, cost, at or datetime.now(timezone.utc), device, if_ours))  # noqa: UP017 - the module's style
        kept += cursor.rowcount or 0
    return kept


def _has_spend_records(cursor: Any, session_id: str) -> bool:
    """Whether ``session_id`` has any record :func:`carry_removed` could keep:
    a booking, or a per-call usage event (an unbooked or live attempt's).
    Without one the carry keeps nothing whatever the session's role is."""
    cursor.execute("SELECT 1 FROM usage_log WHERE session_id=%s LIMIT 1", (session_id,))
    if cursor.fetchone():
        return True
    return session_event_store.has(cursor, session_id, types=("turn.usage",))


def _role_for_removal(session_id: str) -> tuple[str | None, str | None]:
    """``(role, pending owner device)`` of ``session_id`` for a clear or
    delete about to remove its records.

    Whether this worker's device id can be read is asked directly, not
    inferred from role lookup (which returns early for automation and API
    chats, legacy rows and more without ever reading it): what the limits
    count can hang on the device even then, through a remote watch receipt.
    Readable: the role, nothing pending. Unreadable: the device left open is
    the chat's own owner device, else the one its ancestry names; the role
    (``orchestration_limits.role_deferred``) holds only if every device it
    named is that one, and :func:`_removal_rows` settles receipts and role
    under the same assumption. No device to leave open (a legacy chat whose
    ancestry names none): the role as resolved, nothing pending. A failed
    database read raises (the clear or delete rolls back, nothing is lost);
    the removal is never refused for the device id."""
    from app.core.orchestration_limits import role, role_deferred
    from app.db import sessions

    try:
        _device_id_or_unreadable()
    except _DeviceUnreadable as exc:
        missing = exc.__cause__
    else:
        return role(session_id, strict=True), None
    kind, devices = role_deferred(session_id)
    device = (sessions.get_session(session_id) or {}).get("owner_device_id")
    if device is None and len(devices) == 1:
        device = next(iter(devices))
    if device is None:
        return (None, None) if devices else (kind, None)
    if kind in ("coordinator", "job") and devices - {device}:
        kind = None
    logger.warning("Session %s: its spend is kept waiting on its owner device: this worker's "
                   "identity could not be read (%s)", session_id, missing)
    return kind, device


def keep_descendant_jobs(conn: Any, session_id: str) -> int:
    """Before ``session_id`` is deleted, mark the chats it started that are
    jobs of the owner's limits (Task workers it is the parent of, chats it
    started with StartSession) as jobs for good; how many were marked.

    Their role comes from this session (``orchestration_limits._role``), and
    the delete detaches them from it; without the mark their spend from then
    on would stop counting. Their own descendants resolve through them. Runs
    in the delete's transaction; a failed read raises and the delete rolls
    back. With this worker's device id unreadable a mark waits on the one
    owner device its ancestry names (:func:`_role_for_removal`): it makes a
    job only there, and a later mark with the device id readable replaces it.
    """
    cursor = conn.cursor()
    cursor.execute("SELECT id FROM sessions WHERE parent_session_id=%s", (session_id,))
    children = {row["id"] for row in cursor.fetchall()}
    cursor.execute(
        "SELECT session_id, payload FROM turns WHERE command_id LIKE 'orchestration:start:%%'"
        " AND CAST(payload AS TEXT) LIKE %s", ("%" + session_id + "%",))
    children |= {row["session_id"] for row in cursor.fetchall()
                 if (_payload(row["payload"]) or {}).get("orchestration_sender") == session_id}
    marked = 0
    for child in sorted(children - {session_id}):
        kind, pending = _role_for_removal(child)
        if kind == "job":
            cursor.execute(
                "INSERT INTO assistant_job_marks (session_id, assistant_id, pending_owner_device)"
                " VALUES (%s,%s,%s) ON CONFLICT (session_id) DO UPDATE SET pending_owner_device=NULL"
                " WHERE EXCLUDED.pending_owner_device IS NULL"
                " AND assistant_job_marks.pending_owner_device IS NOT NULL", (child, assistant_id(), pending))
            marked += cursor.rowcount or 0
    return marked


def forget_job_mark(conn: Any, session_id: str) -> None:
    """Drop ``session_id``'s own job mark as it is deleted, after
    :func:`carry_removed` kept its spend (the mark is what made it a job)."""
    conn.cursor().execute("DELETE FROM assistant_job_marks WHERE session_id=%s", (session_id,))


def turn_spend(session_id: str, turn_id: str) -> float:
    """What one turn has cost so far, in USD: its ``usage_log`` booking once the
    turn has settled, else the per-call costs recorded while it runs.

    The duty run engine checks a run's per-run cap against this while the run
    is going (``app.core.duty_runs.enforce``).
    """
    from app.db.analytics import _TURN_ID_LEN
    with get_db() as conn:
        cursor = conn.cursor()
        _snapshot(cursor)
        cursor.execute(
            "SELECT cost_usd FROM usage_log WHERE session_id=%s AND settlement_key IS NOT NULL"
            f" AND substr(settlement_key, length(session_id)+6, {_TURN_ID_LEN})=%s",
            (session_id, turn_id),
        )
        booked = [max(0.0, float(row["cost_usd"] or 0)) for row in cursor.fetchall()]
        if booked:
            return math.fsum(booked)
        cursor.execute("SELECT * FROM turns WHERE session_id=%s AND id=%s", (session_id, turn_id))
        turn = row_to_dict(cursor.fetchone())
        return _in_flight(cursor, {session_id: None}, [turn]) if turn else 0.0


def _run_counted(cursor, session_id, start, live=(), since=None, roles=None):
    """What the limits count for duty run session ``session_id`` from its own
    records since ``start``: its bookings, its live and unbooked calls and
    what was kept for it at a clear or delete, each on the day it happened."""
    one = {session_id: since}
    own = [turn for turn in live if turn["session_id"] == session_id]
    return (_booked(cursor, one, start, roles) + _in_flight(cursor, one, own, roles)
            + _unbooked(cursor, one, own, start, roles) + _kept_for(cursor, session_id, start))


def _run_extra(cursor, row, start, live=(), since=None, roles=None):
    """What one duty run (a ``watch_events`` row) adds today on top of
    :func:`_run_counted`, by the one rule for a run's cost (:func:`run_cost`).

    In flight: what is left of its reservation after everything counted for
    it on any day, so runs firing together see each other before usage lands.
    Settled without a booking: what its effective cost exceeds its calls by,
    on the day it was admitted. Booked: nothing, the booking is the cost."""
    sid = row["session_id"]
    if row["status"] == "delivered":
        if row["cost_usd"] is None or (sid and _booked_or_kept(cursor, sid)):
            return 0.0
        admitted = _utc(row.get("admitted_at") or row.get("created_at"))
        if admitted is not None and admitted < start:
            return 0.0
        counted = _run_counted(cursor, sid, _EPOCH, live, since, roles) if sid else 0.0
        return max(0.0, float(row["cost_usd"]) - counted)
    counted = _run_counted(cursor, sid, _EPOCH, live, since, roles) if sid else 0.0
    return max(0.0, float(row["reserved_usd"] or 0) - counted)


def run_cost(session_id: str | None, reserved: float, *, ran: bool) -> float:
    """A duty run's effective cost: the one figure its event settles at, its
    post shows, its watch's total adds and the owner's limits count for it.

    Everything counted for its session on any day (bookings first; calls no
    booking covers; spend kept at a clear or delete). A run that ran and was
    never booked costs at least its reservation (never guessed at $0)."""
    if not session_id:
        return float(reserved) if ran else 0.0
    with get_db() as conn:
        cursor = conn.cursor()
        _snapshot(cursor)
        counted = _run_counted(cursor, session_id, _EPOCH)
        if ran and not _booked_or_kept(cursor, session_id):
            return max(counted, float(reserved or 0))
        return counted


def duty_spend_today(watch_ids, now=None):
    """``{watch_id: today's spend}`` of duties, by the rule the owner's daily
    limit counts each of their runs (:func:`_run_counted` + :func:`_run_extra`):
    the Agent's own report is a subset of the limit's figure, never a
    different figure for the same run."""
    _, start, _, _ = day_window(now)
    spent = {watch_id: 0.0 for watch_id in watch_ids}
    with get_db() as conn:
        cursor = conn.cursor()
        _snapshot(cursor)
        rows = []
        for chunk in _chunks(list(spent)):
            marks = ", ".join(["%s"] * len(chunk))
            cursor.execute(
                f"SELECT e.* FROM watch_events e WHERE e.watch_id IN ({marks}) AND (e.status IN"
                " ('admitted','running') OR (e.status='delivered' AND (COALESCE(e.admitted_at,e.created_at)>=%s"
                " OR EXISTS (SELECT 1 FROM runs r WHERE r.session_id=e.session_id"
                " AND (r.updated_at>=%s OR r.heartbeat_at>=%s))"
                " OR EXISTS (SELECT 1 FROM assistant_limit_carry k WHERE k.session_id=e.session_id"
                " AND k.booked_at>=%s))))",
                (*chunk, start, start, start, start))
            rows += [row_to_dict(row) for row in cursor.fetchall()]
        live = _live_turns(cursor, sorted({row["session_id"] for row in rows if row.get("session_id")}))
        for row in rows:
            sid = row.get("session_id")
            today = _run_counted(cursor, sid, start, live) if sid else 0.0
            spent[row["watch_id"]] += today + _run_extra(cursor, row, start, live)
    return spent


def _work_held(cursor, tracked, live, start, roles, exclude=None):
    """What duty runs add on top of their sessions' own records today
    (:func:`_run_extra`, the one rule for a run's cost, :func:`run_cost`).

    ``(held, settled)``: the reservations still held by runs in flight, and
    what settled runs without a booking add, each summed exactly
    (``math.fsum``) so the answer does not depend on row order.
    ``exclude``: one event left out, as if it were not admitted.
    """
    cursor.execute(
        "SELECT e.id,e.status,e.session_id,e.reserved_usd,e.cost_usd,e.admitted_at,e.created_at"
        " FROM watch_events e JOIN watches w ON w.id=e.watch_id WHERE w.worker_id=%s"
        " AND w.action='work' AND (e.status IN ('admitted','running') OR (e.status='delivered'"
        " AND COALESCE(e.admitted_at,e.created_at)>=%s))",
        (assistant_id(), start),
    )
    held: list[float] = []
    settled: list[float] = []
    for row in list(cursor.fetchall()):
        if exclude is not None and row["id"] == exclude:
            continue
        extra = _run_extra(cursor, row_to_dict(row), start, live, tracked.get(row["session_id"]), roles)
        (settled if row["status"] == "delivered" else held).append(extra)
    return math.fsum(held), math.fsum(settled)


def _booked_or_kept(cursor, session_id):
    """Whether ``session_id`` has a booking, linked or kept at its delete."""
    cursor.execute("SELECT 1 FROM usage_log WHERE session_id=%s LIMIT 1", (session_id,))
    if cursor.fetchone():
        return True
    cursor.execute("SELECT pending_owner_device, pending_if_ours FROM assistant_limit_carry"
                   " WHERE session_id=%s AND key NOT LIKE 'call:%%'", (session_id,))
    return bool(_carry_counts(cursor.fetchall()))


def _kept_for(cursor, session_id, start):
    """What was kept for ``session_id`` at a clear or delete, since ``start``."""
    cursor.execute("SELECT cost_usd, pending_owner_device, pending_if_ours FROM assistant_limit_carry"
                   " WHERE session_id=%s AND booked_at >= %s", (session_id, start))
    return math.fsum(max(0.0, float(row["cost_usd"] or 0)) for row in _carry_counts(cursor.fetchall()))


def _remote_booked(cursor, start):
    """What jobs on other workers spent, as booked here since ``start``."""
    cursor.execute("SELECT cost_usd FROM assistant_remote_costs WHERE assistant_id=%s AND booked_at >= %s",
                   (assistant_id(), start))
    return sum(max(0.0, float(row["cost_usd"] or 0)) for row in cursor.fetchall())


def _measure(
    now: datetime | None = None, limits: dict[str, Any] | None = None,
    exclude_work_event: str | None = None,
) -> dict[str, Any]:
    """Spend today plus what enforcement needs, from one connection.

    Coordination chats and their jobs only matter to a limit that is on, so
    with both limits off only research runs and remote jobs are measured.

    ``spent`` counts duty runs' reservations, ``real`` does not; both are
    summed exactly from the same parts (``math.fsum``), never one derived
    from the other by subtraction. ``exclude_work_event``: a work event whose
    own reservation is left out (``limit_reached``).
    """
    day, start, resets_at, tz_name = day_window(now)
    from app.core.orchestration_limits import tracked_roles
    limits = limits or limits_db.get(assistant_id())
    on = limits["spend_limit_enabled"] or limits["job_limit_enabled"]
    roles = tracked_roles(now) if on else {}
    with get_db() as conn:
        cursor = conn.cursor()
        _snapshot(cursor)
        tracked = _tracked(cursor, roles)
        # A project chat is not background work merely because it received a watch.
        watch_turns = {sid: ids for sid, ids in _watch_turns(cursor).items() if sid not in tracked}
        tracked.update({sid: None for sid in watch_turns})
        live = _live_turns(cursor, tracked) if tracked else []
        live = [
            turn
            for turn in live
            if turn["session_id"] not in watch_turns
            or turn["id"] in watch_turns[turn["session_id"]]
        ]
        parts = [
            _booked(cursor, tracked, start, roles, watch_turns),
            _in_flight(cursor, tracked, live, roles),
            _unbooked(cursor, tracked, live, start, roles, watch_turns),
        ] if tracked else []
        parts.append(_remote_booked(cursor, start))
        parts.append(_carried(cursor, start))
        # Duty runs' reservations gate new work; stopping running work
        # (``plan``) waits for real spend, so a run is never stopped by its own.
        held, settled = _work_held(cursor, tracked, live, start, roles, exclude_work_event)
        parts.append(settled)
        cursor.execute(
            "SELECT e.cost_usd,e.reserved_usd,e.status FROM watch_events e JOIN watches w ON"
            " w.id=e.watch_id WHERE w.worker_id=%s AND e.route IN ('alert','remote') AND"
            " COALESCE(e.admitted_at,e.created_at)>=%s AND (e.route='alert' OR NOT EXISTS ("
            " SELECT 1 FROM watch_receipts r JOIN turns t ON t.command_id=r.event_id "
            " AND t.source='watch' WHERE r.event_id=e.id))",
            (assistant_id(), start),
        )
        parts.extend(
            float(r["cost_usd"] if r["cost_usd"] is not None else r["reserved_usd"])
            for r in cursor.fetchall()
            if r["status"] in ("admitted", "running", "delivered")
        )
        from app.core.generation_budget import reserved
        parts.append(float(reserved(cursor, day)))
    return dict(day=day, start=start, resets_at=resets_at, timezone=tz_name,
                spent=math.fsum([*parts, held]), real=math.fsum(parts), held=held,
                tracked=tracked, live=live, roles=roles)


def status(now=None, exclude_work_event=None):
    """Today's spend against the owner's limits (the API and GetUsage view).

    ``limit_reached`` is THE answer to "may new background work start": the
    watch manager asks it before admitting an event, and ``duty_runs.deliver``
    asks it again with ``exclude_work_event`` (that admitted event's own
    reservation left out) before starting the run, so both read one
    predicate over the same unrounded parts and cannot disagree about one
    state. ``spent_today_usd`` is for display only.
    """
    limits = limits_db.get(assistant_id())
    measured = _measure(now, limits, exclude_work_event)
    spent = measured["spent"]
    cap = limits["daily_spend_limit_usd"]
    on = limits["spend_limit_enabled"]
    return dict(
        spend_limit_enabled=on, daily_spend_limit_usd=cap,
        job_limit_enabled=limits["job_limit_enabled"], max_job_minutes=limits["max_job_minutes"],
        spent_today_usd=round(spent, 4), day=measured["day"], timezone=measured["timezone"],
        resets_at=measured["resets_at"].isoformat(),
        limit_reached=bool(on and spent >= cap),
        warning=bool(on and spent >= cap * WARN_FRACTION),
    )


# ---------------------------------------------------------------------------
# Gates
# ---------------------------------------------------------------------------

def _reached_text(state):
    return (f"Today's {_money(state['daily_spend_limit_usd'])} spending limit is reached "
            f"({_money(state['spent_today_usd'])} spent), so no new work starts until tomorrow; "
            f"{WHERE_TO_CHANGE}.")


def start_refusal(session_id):
    """Why ``session_id`` may not start or wake background work now, or None.

    Covers Task workers, StartSession and MessageSession for coordination
    chats and their jobs.
    """
    from app.core.orchestration_limits import start_refusal as check
    return check(session_id)


def assert_can_start(session_id):
    reason = start_refusal(session_id)
    if reason:
        raise ValueError(reason)


def _job_minutes(session, now):
    worked = int(session.get("work_ms") or 0)
    started = _utc(session.get("work_started_at"))
    if started is not None:
        worked += max(0, int((now - started).total_seconds() * 1000))
    return worked / 60000.0


def _created_by_assistant(cursor: Any, session: dict[str, Any]) -> bool:
    """Whether a watch created ``session`` for its run: an investigation chat,
    or a duty's own work session. Its whole working time is then the job's."""
    cursor.execute(
        "SELECT MIN(e.created_at) AS linked FROM watch_events e JOIN watches w ON w.id=e.watch_id "
        "WHERE w.worker_id=%s AND e.session_id=%s AND e.route IN ('investigate','work')",
        (assistant_id(), session["id"]),
    )
    linked = _utc((row_to_dict(cursor.fetchone()) or {}).get("linked"))
    created = _utc(session.get("created_at"))
    return linked is not None and created is not None and created >= linked - CREATED_BY_ASSISTANT


def _job_over_time(session_id, minutes, now, *, coordination=False):
    """``coordination``: a job a coordination chat started (its own StartSession
    marker or Task parentage proves it was created for that work)."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM sessions WHERE id=%s", (session_id,))
        session = row_to_dict(cursor.fetchone())
        if not session or not (coordination or _created_by_assistant(cursor, session)):
            return False
        # A successor of the retired coordinator hand-off (existing rows only)
        # has its own display clock, but not a fresh job budget.
        cursor.execute("SELECT prior_work_ms FROM coordinator_handoffs WHERE successor_session_id=%s", (session_id,))
        receipt = row_to_dict(cursor.fetchone())
        inherited = int(receipt["prior_work_ms"]) / 60000.0 if receipt else 0
        return inherited + _job_minutes(session, now) >= minutes


def _person_input(source, payload=None):
    # Shared with orchestration admission; Away answers are not owner input (#373).
    return source in PERSON_SOURCES and (_payload(payload) or {}).get("question_answer_human_input") is not False


def turn_refusal(session_id, source=None, *, payload=None):
    """Why a new model turn in ``session_id`` may not start, or None.

    A coordination chat or job starts no unattended turn at the limit, and a
    job none past its job time limit; a turn the owner started in it runs.
    """
    from app.core.orchestration_limits import turn_refusal as check
    return check(session_id, source, payload=payload)


# ---------------------------------------------------------------------------
# What the model sees
# ---------------------------------------------------------------------------

ROLE_CONTEXT = (
    "Spending limits: the owner sets a daily spending limit for you and all the work you start, and a run-time "
    "limit for each background job. The app enforces them and stops work that reaches them; you cannot change, "
    "raise or reset them. Only the owner can, in Settings > Usage. To answer how much you have "
    "spent today, call GetUsage and read its session_usage field.")


def role_context(session_id):
    """Static text for a coordination chat's system prompt (no per-turn values)."""
    try:
        from app.core.orchestration_limits import role as coordination_role
        kind = coordination_role(session_id)
        if not kind:
            return ""
        return ROLE_CONTEXT + (" Owner-typed turns in ordinary coordination chats are exempt; "
                               "automated Away answers are not." if kind == "coordinator" else "")
    except Exception:  # noqa: BLE001
        logger.debug("Assistant limits: role context unavailable", exc_info=True)
        return ""


def policy():
    """The owner's limits as configured, without measuring spend (cheap).

    What an agent is told about money: ``daily_limit_usd`` / ``max_job_minutes``
    are None when that limit is off. There is no other limit to report.
    """
    limits = limits_db.get(assistant_id())
    return {
        "daily_limit_on": limits["spend_limit_enabled"],
        "daily_limit_usd": limits["daily_spend_limit_usd"] if limits["spend_limit_enabled"] else None,
        "job_limit_on": limits["job_limit_enabled"],
        "max_job_minutes": limits["max_job_minutes"] if limits["job_limit_enabled"] else None,
    }


def policy_sentence(state=None):
    """One sentence on the owner's limits for an agent's context."""
    state = state or policy()
    daily = (f"a {_money(state['daily_limit_usd'])} daily spending limit" if state["daily_limit_on"]
             else "no daily spending limit")
    job = (f"a {_duration(state['max_job_minutes'])} time limit per background job"
           if state["job_limit_on"] else "no time limit per background job")
    return (f"The owner's limits in Settings > Usage are the only ones for background work: {daily} and "
            f"{job}; {WHERE_TO_CHANGE}.")


def session_usage(session_id):
    """GetUsage's ``session_usage`` block for coordination chats and their jobs, else None."""
    from app.core.orchestration_limits import role
    if role(session_id) is None:
        return None
    state = status()
    return {
        "available": True,
        "scope": SPENDING_USAGE_SCOPE,
        "spent_today_usd": state["spent_today_usd"],
        "daily_limit_usd": state["daily_spend_limit_usd"] if state["spend_limit_enabled"] else None,
        "daily_limit_on": state["spend_limit_enabled"],
        "limit_reached": state["limit_reached"],
        "max_job_minutes": state["max_job_minutes"] if state["job_limit_enabled"] else None,
        "day": state["day"], "timezone": state["timezone"], "resets_at": state["resets_at"],
        "note": ("Today's spend for coordination chats and every job they started, on this worker "
                 "or another one, in US dollars at API prices (subscription use is an estimate). Another "
                 "worker's spend counts once that worker reports it, about once a minute. Only the owner "
                 "can change these limits."),
    }


# ---------------------------------------------------------------------------
# Enforcement (the assistant manager's loop)
# ---------------------------------------------------------------------------

def _label(cursor, session_id):
    cursor.execute("SELECT title FROM sessions WHERE id=%s", (session_id,))
    return (row_to_dict(cursor.fetchone()) or {}).get("title") or None


def plan(now=None):
    """``(status, stops)``: the turns the limits stop on this pass.

    Each stop is ``(session_id, turn_id, reason, label)`` with reason
    ``daily_limit`` or ``job_time``. Turns already stopped are left out.
    """
    now = now or datetime.now(timezone.utc)
    limits = limits_db.get(assistant_id())
    measured = _measure(now, limits)
    state = dict(
        spend_limit_enabled=limits["spend_limit_enabled"], daily_spend_limit_usd=limits["daily_spend_limit_usd"],
        job_limit_enabled=limits["job_limit_enabled"], max_job_minutes=limits["max_job_minutes"],
        spent_today_usd=round(measured["spent"], 4), day=measured["day"],
        limit_reached=bool(limits["spend_limit_enabled"]
                           and measured["real"] >= limits["daily_spend_limit_usd"]),
    )
    stops = []
    coordinators = {sid for sid, kind in measured["roles"].items() if kind == "coordinator"}
    with get_db() as conn:
        cursor = conn.cursor()
        for turn in measured["live"]:
            sid = turn["session_id"]
            if limits_db.stopped(turn["id"]):
                continue
            person = _person_input(turn.get("source"), turn.get("payload"))
            if state["limit_reached"] and not person:
                stops.append((sid, turn["id"], "daily_limit", _label(cursor, sid)))
                continue
            if sid in coordinators or person or not limits["job_limit_enabled"]:
                continue
            cursor.execute("SELECT * FROM sessions WHERE id=%s", (sid,))
            session = row_to_dict(cursor.fetchone())
            coordination_job = measured["roles"].get(sid) == "job"
            if (session and (coordination_job or _created_by_assistant(cursor, session))
                    and _job_minutes(session, now) >= limits["max_job_minutes"]):
                stops.append((sid, turn["id"], "job_time", session.get("title") or None))
    return state, stops


async def enforce(now=None):
    """Compatibility for the background loop."""
    from app.core.orchestration_limits import enforce as apply
    return await apply(now)


# ---------------------------------------------------------------------------
# Jobs on another worker
# ---------------------------------------------------------------------------

def _payload(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return value if isinstance(value, dict) else None


def _started_by(payload, device_id):
    """Whether a session's first turn records ``device_id`` as the worker that started it."""
    return bool(payload) and device_id in (payload.get("task_report_device"),
                                           payload.get("orchestration_remote_origin"),
                                           payload.get("orchestration_report_device"))


def _job_usage(cursor, session_id, from_device, now):
    """What one job ``from_device`` started here has spent, and its live turns."""
    from app.network import control

    cursor.execute("SELECT * FROM sessions WHERE id=%s", (session_id,))
    session = row_to_dict(cursor.fetchone())
    if not session or session.get("api_user_id") or control.owner_of(session) is not None:
        return {"known": False}
    # Creation timestamps can tie (especially rows enqueued in one transaction).
    # Do not mistake a later answer for the first turn's remote provenance.
    cursor.execute("SELECT payload FROM turns WHERE session_id=%s "
                   "ORDER BY created_at ASC, position ASC, id ASC LIMIT 1", (session_id,))
    first = row_to_dict(cursor.fetchone())
    if not _started_by(_payload((first or {}).get("payload")), from_device):
        return {"known": False}
    # Task workers it started here: every one of them, nested or not, names
    # the job (their chain's root on this worker) as its parent.
    cursor.execute("SELECT id FROM sessions WHERE parent_session_id=%s AND is_worker=TRUE", (session_id,))
    ids = [session_id] + [row["id"] for row in cursor.fetchall()]
    tracked = {sid: None for sid in ids}
    live = _live_turns(cursor, ids)
    cost = (_booked(cursor, tracked, _EPOCH) + _in_flight(cursor, tracked, live)
            + _unbooked(cursor, tracked, live, _EPOCH))
    own = [turn for turn in live if turn["session_id"] == session_id][:MAX_REMOTE_TURNS]
    return {
        "known": True,
        "cost_usd": round(cost, 6),
        "running": bool(live),
        "turns": [{"turn_id": turn["id"], "person": _person_input(turn.get("source"), turn.get("payload"))}
                  for turn in own],
        "job_minutes": round(_job_minutes(session, now), 3),
    }


def answer_remote_usage(body, from_device, now=None):
    """``remote-usage`` on the worker that runs the jobs. Blocking.

    Answers only for sessions this worker owns whose first turn records
    ``from_device`` as the worker that started them (a Task child it
    dispatched, a chat it started); any other id reads as unknown. The cost
    is cumulative: the job's own turns, the Task workers it started here and
    its running turns' per-call costs. Raises ``PermissionError`` /
    ``ValueError`` (a named refusal).
    """
    from app.core.remote_task import _require_worker_member

    _require_worker_member(from_device)
    if not isinstance(body, dict) or body.get("version") != REMOTE_WIRE_VERSION:
        raise ValueError("Unsupported usage request version")
    ids = body.get("session_ids")
    if (not isinstance(ids, list) or not ids or len(ids) > MAX_REMOTE_IDS
            or any(not isinstance(i, str) or not i.strip() or len(i) > 200 for i in ids)):
        raise ValueError(f"session_ids must list 1 to {MAX_REMOTE_IDS} ids")
    now = now or datetime.now(timezone.utc)
    with get_db() as conn:
        cursor = conn.cursor()
        jobs = {sid: _job_usage(cursor, sid, from_device, now) for sid in dict.fromkeys(ids)}
    return {"version": REMOTE_WIRE_VERSION, "jobs": jobs}


async def handle_remote_usage(body, from_device):
    """``remote-usage`` control action."""
    return await run_sync(answer_remote_usage, body, from_device)


def _number(value, ceiling):
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or value < 0:
        return None
    return min(float(value), ceiling)


def _entry(value):
    """One job in a ``remote-usage`` answer, validated, else None."""
    if not isinstance(value, dict):
        return None
    if value.get("known") is False:
        return {"known": False}
    cost = _number(value.get("cost_usd"), MAX_REPORTED_USD)
    if value.get("known") is not True or cost is None:
        return None
    raw = value.get("turns") if isinstance(value.get("turns"), list) else []
    turns = [{"turn_id": t["turn_id"], "person": t.get("person") is not False}
             for t in raw[:MAX_REMOTE_TURNS]
             if isinstance(t, dict) and isinstance(t.get("turn_id"), str) and 0 < len(t["turn_id"]) <= 200]
    return {"known": True, "cost_usd": cost, "running": value.get("running") is True or bool(turns),
            "turns": turns, "job_minutes": _number(value.get("job_minutes"), 10.0 ** 7) or 0.0}


def _book_mirrored(aid, session_ids, at):
    """A worker without ``remote-usage``: book from its mirrored session cost."""
    from app.db import database

    for session_id in session_ids:
        row = database.get_session(session_id)
        if row is not None:
            store.record_remote_usage(aid, session_id, row.get("total_cost_usd") or 0, active=False, at=at)


async def refresh_remote(now=None):
    """Ask each worker that runs a remote job what the job has spent; book the rise.

    Returns the jobs whose worker answered, each with its live turns and
    minutes worked, for :func:`plan_remote`. A worker that cannot be reached
    keeps what was counted for it and is asked again on the next pass; one on
    an older release is read from the mirror. Never asks anyone when the
    assistant has no remote jobs.
    """
    from app.network import control

    aid = assistant_id()
    at = now or datetime.now(timezone.utc)
    jobs = await run_sync(store.remote_jobs_to_check, aid, REMOTE_IDLE_FOR, at)
    by_device: dict = {}
    for job in jobs:
        by_device.setdefault(job["device_id"], []).append(job)
    observed = []
    for device_id, group in by_device.items():
        for index in range(0, len(group), MAX_REMOTE_IDS):
            chunk = group[index:index + MAX_REMOTE_IDS]
            ids = [job["session_id"] for job in chunk]
            try:
                answer = await control.call(device_id, REMOTE_USAGE_ACTION,
                                            {"version": REMOTE_WIRE_VERSION, "session_ids": ids},
                                            timeout=REMOTE_TIMEOUT)
            except control.ControlRefused as exc:
                logger.info("Assistant limits: %s refused remote-usage (%s); reading its mirror", device_id, exc)
                await run_sync(_book_mirrored, aid, ids, at)
                continue
            except Exception as exc:  # noqa: BLE001 - unreachable: asked again next pass
                logger.info("Assistant limits: %s did not answer remote-usage: %s", device_id, exc)
                continue
            entries = answer.get("jobs") if isinstance(answer, dict) else None
            for job in chunk:
                entry = _entry(entries.get(job["session_id"])) if isinstance(entries, dict) else None
                if entry is None:
                    continue
                if not entry["known"]:
                    await run_sync(store.note_remote_unknown, aid, job["session_id"], at)
                    continue
                await run_sync(store.record_remote_usage, aid, job["session_id"], entry["cost_usd"],
                               active=entry["running"], at=at)
                observed.append({**job, **entry})
    return observed


def plan_remote(state, observed):
    """The remote jobs the limits stop on this pass.

    Each stop is a dict with ``session_id``, ``device_id``, ``kind``,
    ``label``, ``reason`` and ``turn_ids`` (the live turns no person started).
    A job with a live turn already stopped is left out.
    """
    stops = []
    for job in observed:
        turn_ids = [turn["turn_id"] for turn in job["turns"] if not turn["person"]]
        if not turn_ids:
            continue
        if state["limit_reached"]:
            reason = "daily_limit"
        elif state["job_limit_enabled"] and job["job_minutes"] >= state["max_job_minutes"]:
            reason = "job_time"
        else:
            continue
        if any(limits_db.stopped(turn["turn_id"]) for turn in job["turns"]):
            continue
        stops.append(dict(session_id=job["session_id"], device_id=job["device_id"], kind=job["kind"],
                          label=job.get("label"), reason=reason, turn_ids=turn_ids))
    return stops


_STOP_TEXT = {"daily_limit": "Stopped at the assistant's daily spending limit",
              "job_time": "Stopped at the assistant's job time limit"}


async def _stop_remote(stop):
    """Stop one remote job. True when the stop was made (recorded once, then announced).

    A Task child goes through the S8 stop path only (teardown, else
    ``stop_remote_child``), so its approvals are withdrawn and a message
    cannot resume it, as for any other stop. A stop its worker refused
    before (an older release) is not sent again every pass.
    """
    from app.network import control

    session_id, device_id = stop["session_id"], stop["device_id"]
    if stop["kind"] == TASK_JOB:
        from app.core import provider_agent_supervisor as supervisor
        from app.core.remote_task import stop_remote_child
        from app.db import remote_tasks

        dispatch = await run_sync(remote_tasks.get_dispatch, session_id)
        if dispatch and dispatch.get("stop_state") == remote_tasks.STOP_REFUSED:
            logger.info("Assistant limits: %s refused to stop %s before; not asking again",
                        device_id, session_id)
            return False
        text = _STOP_TEXT[stop["reason"]]
        reason = SPENDING_STOP_REASON_PREFIX + stop["reason"]
        record = supervisor.get_worker(dispatch["root_session_id"], session_id) if dispatch else None
        if record is not None:
            result = await supervisor.teardown_worker(record, reason=reason, summary=text,
                                                      preview=text + ".")
        else:
            result = await stop_remote_child(session_id, dispatch["target_device_id"] if dispatch else device_id,
                                             reason=reason, summary=text)
        if (result or {}).get("outcome") == "remote_stop_refused":
            logger.warning("Assistant limits: could not stop %s on %s: %s", session_id, device_id,
                           (result or {}).get("detail"))
            return False
        return True
    stopped = False
    for turn_id in stop["turn_ids"]:
        answer = await control.interrupt(
            device_id, session_id, "stop", turn_id=turn_id, source=SPENDING_INTERRUPT_SOURCE,
        )
        stopped = stopped or bool((answer or {}).get("interrupted"))
    return stopped


def message_refusal(worker_session_id):
    """Why SendMessage may not reach the assistant's Task child on another
    worker now, or None. Never raises.

    At the limit a message would start an unattended turn there that this
    worker's turn check cannot see, so it is refused here, as that turn is
    refused for a local child.
    """
    try:
        if store.get_remote_job(assistant_id(), worker_session_id) is None:
            return None
        state = status()
    except Exception:  # noqa: BLE001 - never block unrelated messages
        logger.warning("Assistant limits: message check failed for %s", worker_session_id, exc_info=True)
        return None
    return _reached_text(state) if state["limit_reached"] else None


def wake_remote_job(worker_session_id):
    """A message resumed the assistant's Task child on another worker: ask
    about its spend again even if it had aged out as idle. Never raises."""
    try:
        store.wake_remote_job(assistant_id(), worker_session_id)
    except Exception:  # noqa: BLE001
        logger.debug("Assistant limits: could not wake %s", worker_session_id, exc_info=True)

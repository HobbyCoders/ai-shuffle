"""Owner coordination admission and spending enforcement.

Accounting and the limits API use spending_limits' storage, day boundaries
and remote cumulative-cost protocol.
"""
import json
import logging
from datetime import datetime, timezone

log = logging.getLogger(__name__)


def _retired_homes(strict=False):
    """Ids of the retired assistant homes the #371 migration deleted.

    Chats a home started with StartSession survive it, but their starter row
    is gone; they stay coordination jobs so the limits still cover them.
    """
    from app.db.database import RETIRED_ASSISTANT_HOMES_MARKER
    from app.db.settings import get_system_setting
    try:
        raw = get_system_setting(RETIRED_ASSISTANT_HOMES_MARKER)
        return frozenset(json.loads(raw)) if raw else frozenset()
    except Exception:  # noqa: BLE001 — an unreadable marker leaves the ordinary rule
        if strict:
            raise
        log.warning("Coordination roles: could not read the retired assistant homes", exc_info=True)
        return frozenset()


def tracked_roles(now=None):
    """Coordinators and jobs among today's booked, running or leased rows.

    Only those rows can affect today's limits. Their rows, start markers,
    principals and ancestry are read in bounded batches (one pass per
    ancestry level), never one query per session.
    """
    from app.core import spending_limits as accounting
    from app.db.base import get_db
    start = accounting.day_window(now)[1]
    with get_db() as conn:
        cursor = conn.cursor()
        # A session whose attempt a restart cut off has neither a booking nor
        # a live turn, but its run lease was active today: its unbooked calls
        # still count (``spending_limits._unbooked_items``).
        cursor.execute("SELECT session_id FROM usage_log WHERE created_at >= %s "
                       "UNION SELECT session_id FROM turns WHERE state IN ('running','interrupting','draining') "
                       "UNION SELECT session_id FROM runs WHERE updated_at >= %s OR heartbeat_at >= %s",
                       (start, start, start))
        ids = [row["session_id"] for row in cursor.fetchall() if row["session_id"]]
    if not ids:
        return {}
    view = _Batch(ids)
    memo = {}
    return {sid: kind for sid in ids if (kind := _role(sid, memo, view=view)) in ("coordinator", "job")}


class _Reads:
    """One session's role inputs, read on demand (``role``).

    ``strict``: a read that fails raises rather than read as absent, so a
    destructive path can roll back instead of losing what the role decides.
    ``defer_device``: this worker's device id cannot be read; each ownership
    check that needs it is assumed to pass and records the device it named
    (``assumed``), for :func:`role_deferred`. Nothing else is assumed."""

    def __init__(self, strict=False, defer_device=False):
        self.strict = strict
        self.defer_device = defer_device
        self.assumed = set()

    def device_is_ours(self, device):
        """Whether ``device`` is this worker's (deferred: recorded, assumed)."""
        if self.defer_device:
            self.assumed.add(device)
            return True
        from app.network import runners
        return device == runners.self_device_id()

    def ours(self, row):
        """Whether ``row`` is this worker's own chat: its owner device, or for
        a legacy row without one, its install."""
        from app.core.config import settings
        owner = row.get("owner_device_id")
        if owner:
            return self.device_is_ours(owner)
        return row.get("instance_id") == settings.effective_instance_id

    def row(self, session_id):
        from app.db import sessions
        return sessions.get_session(session_id)

    def owner(self, row):
        from app.core.session_orchestration import is_owner_session
        return is_owner_session(row, strict=self.strict)

    def start_payload(self, session_id):
        from app.core.session_orchestration import _start_turn
        return (_start_turn(session_id) or {}).get("payload") or {}

    def retired_home(self, session_id):
        if not hasattr(self, "_retired"):
            self._retired = _retired_homes(self.strict)
        return session_id in self._retired

    def handoff(self, session_id):
        """Whether ``session_id`` is a project chat a task handed work to, or
        a chat a deleted coordinator or job started (``assistant_job_marks``)."""
        from app.db.base import get_db
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT 1 FROM task_handoffs WHERE session_id=%s", (session_id,))
            if cursor.fetchone():
                return True
            cursor.execute("SELECT pending_owner_device FROM assistant_job_marks WHERE session_id=%s",
                           (session_id,))
            mark = cursor.fetchone()
        return mark is not None and self._mark_counts(mark["pending_owner_device"])

    def _mark_counts(self, pending):
        """A job mark made while this worker's identity was unreadable names
        the device it holds for; it makes a job only on that device."""
        return pending is None or self.device_is_ours(pending)


class _Batch(_Reads):
    """The same inputs for many sessions, preloaded with bounded queries."""

    def __init__(self, ids):
        from app.core import spending_limits as accounting
        self.strict = False
        self.defer_device = False
        self.assumed = set()
        self.rows, self.starts, self.principals, self.memo = {}, {}, {}, {}
        self.handoffs = set()
        self.marks = {}
        self.principals_ok = True
        self._retired = _retired_homes()
        wanted, asked = set(ids), set()
        # One pass per ancestry level (workers' parents, StartSession senders).
        for _ in range(_MAX_DEPTH + 1):
            wanted -= asked
            if not wanted:
                break
            asked |= wanted
            for chunk in accounting._chunks(sorted(wanted)):
                self._load(chunk)
            wanted = {ancestor for sid in wanted if (ancestor := self._ancestor(sid))}

    def _load(self, chunk):
        from app.db.base import get_db, row_to_dict
        from app.db.turns import _parse_json
        marks = ", ".join(["%s"] * len(chunk))
        with get_db() as conn:
            cursor = conn.cursor()
            # Each row joined with its StartSession marker (earliest wins, as in _start_turn).
            cursor.execute(
                "SELECT s.*, t.payload AS start_payload_, t.created_at AS start_at_ "
                "FROM sessions s LEFT JOIN turns t ON t.session_id=s.id "
                f"AND t.command_id LIKE 'orchestration:start:%%' WHERE s.id IN ({marks})", tuple(chunk))
            for raw in cursor.fetchall():
                row = row_to_dict(raw)
                payload, at = row.pop("start_payload_"), row.pop("start_at_")
                self.rows[row["id"]] = row
                earlier = self.starts.get(row["id"])
                if payload is not None and (earlier is None or (at is not None and at < earlier[0])):
                    self.starts[row["id"]] = (at, _parse_json(payload) or {})
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute(f"SELECT session_id FROM task_handoffs WHERE session_id IN ({marks})", tuple(chunk))
            self.handoffs.update(row["session_id"] for row in cursor.fetchall())
            cursor.execute(f"SELECT session_id, pending_owner_device FROM assistant_job_marks"
                           f" WHERE session_id IN ({marks})", tuple(chunk))
            self.marks.update((row["session_id"], row["pending_owner_device"]) for row in cursor.fetchall())
        try:
            with get_db() as conn:
                cursor = conn.cursor()
                cursor.execute(f"SELECT * FROM mobile_tool_identity WHERE session_id IN ({marks})", tuple(chunk))
                for raw in cursor.fetchall():
                    record = row_to_dict(raw)
                    self.principals[record["session_id"]] = record
        except Exception:  # noqa: BLE001 — unreadable identities grant no role
            log.warning("Coordination roles: could not read session principals", exc_info=True)
            self.principals_ok = False

    def _ancestor(self, session_id):
        row = self.rows.get(session_id) or {}
        if row.get("is_worker"):
            return row.get("parent_session_id")
        payload = self.start_payload(session_id)
        return None if payload.get("orchestration_remote_origin") else payload.get("orchestration_sender")

    def row(self, session_id):
        return self.rows.get(session_id)

    def handoff(self, session_id):
        if session_id in self.handoffs:
            return True
        return session_id in self.marks and self._mark_counts(self.marks[session_id])

    def owner(self, row):
        if not self.principals_ok:
            return False
        from app.core.session_orchestration import is_owner_session
        return is_owner_session(row, principal=self.principals.get(row["id"]), memo=self.memo)

    def start_payload(self, session_id):
        start = self.starts.get(session_id)
        return start[1] if start and isinstance(start[1], dict) else {}


_MAX_DEPTH = 12


def _role(session_id, memo, depth=0, *, view=None):
    from app.core.session_modes import session_mode_of
    view = view or _Reads()
    if not session_id or session_id in memo or depth >= _MAX_DEPTH:
        return memo.get(session_id)
    memo[session_id] = None  # Cycles never acquire a role.
    row = view.row(session_id)
    if not row or row.get("api_user_id") or row.get("automation_id"):
        return None
    if not view.ours(row):
        return None
    if view.handoff(session_id):
        # A project chat a task handed work to (``task_handoff.bind``), or a
        # chat a deleted coordinator or job started (its worker or StartSession
        # chat, detached by that delete): background work, under the owner's
        # one limit like any job.
        kind = "job"
    elif row.get("is_worker"):
        kind = "job" if _role(row.get("parent_session_id"), memo, depth + 1, view=view) else None
    elif view.owner(row):
        payload = view.start_payload(session_id)
        sender = payload.get("orchestration_sender")
        if sender and not payload.get("orchestration_remote_origin"):
            if view.retired_home(sender) and view.row(sender) is None:
                # Started by a retired assistant home the migration deleted (#371).
                kind = "job"
            else:
                # A project owner's independent project work is not a coordination job.
                kind = "job" if _role(sender, memo, depth + 1, view=view) else None
        else:
            kind = ("coordinator" if session_mode_of(row) == "chat" and not row.get("hidden")
                    and not (row.get("project_id") or row.get("project_v2_id")) else None)
    else:
        kind = None
    memo[session_id] = kind
    return kind


def role(session_id, *, strict=False):
    """Resolve just this row and its durable starter/worker ancestry, never a scan.

    ``strict``: a failed read raises (``_Reads``) instead of reading as "no role"."""
    return _role(session_id, {}, view=_Reads(strict))


def role_deferred(session_id):
    """``(role, devices)`` for a clear or delete while this worker's device id
    cannot be read: the role ``session_id`` has if every owner device its
    ancestry names is this worker's, and those devices. Reads are strict.
    The role holds only if all of them are this worker's device: two different
    ones can never all be, so the caller treats that as no role."""
    view = _Reads(strict=True, defer_device=True)
    return _role(session_id, {}, view=view), set(view.assumed)


def start_refusal(session_id):
    from app.core import spending_limits as accounting
    try:
        if role(session_id) is None:
            return None
        state = accounting.status()
        return accounting._reached_text(state) if state["limit_reached"] else None
    except Exception:  # noqa: BLE001 — legacy unrelated sessions must remain usable
        log.warning("Coordination spending admission failed for %s", session_id, exc_info=True)
        return None


def assert_can_start(session_id):
    reason = start_refusal(session_id)
    if reason:
        raise ValueError(reason)


def turn_refusal(session_id, source=None, *, payload=None):
    from app.core import spending_limits as accounting
    try:
        kind = role(session_id)
        if kind is None or accounting._person_input(source, payload):
            return None
        state = accounting.status()
        if state["limit_reached"]:
            return accounting._reached_text(state)
        if (kind == "job" and state["job_limit_enabled"]
                and accounting._job_over_time(session_id, state["max_job_minutes"], datetime.now(timezone.utc),
                                              coordination=True)):
            return (f"This background job passed its {accounting._duration(state['max_job_minutes'])} limit, so it does not "
                    f"start again; {accounting.WHERE_TO_CHANGE}.")
    except Exception:  # noqa: BLE001 — match existing accounting failure behaviour
        log.warning("Coordination turn admission failed for %s", session_id, exc_info=True)
    return None


async def enforce(now=None):
    """Stop work past the limits. Never raises."""
    from app.core import turn_manager, spending_limits as accounting
    from app.db.async_database import run_sync
    try:
        observed = await accounting.refresh_remote(now)
    except Exception:
        log.exception("Assistant limits: could not collect the spend of jobs on other workers")
        observed = []
    try:
        # Remote booking above is unconditional. Only the stop plans need
        # today's spend, and neither can act without a turn to interrupt.
        if not observed and not await run_sync(accounting.has_live_turns):
            return
        state, stops = await run_sync(accounting.plan, now)
        remote = await run_sync(accounting.plan_remote, state, observed)
    except Exception:
        log.exception("Assistant limits: could not measure today's spend")
        return
    aid = accounting.assistant_id()
    for session_id, turn_id, reason, label in stops:
        try:
            row = await turn_manager.interrupt_async(session_id, "stop", turn_id=turn_id, source="assistant")
            if row is not None:
                await run_sync(accounting.limits_db.record_stop, aid, session_id, turn_id, reason, label)
                log.info("Assistant limits: stopped turn %s in %s (%s)", turn_id, session_id, reason)
        except Exception:
            log.exception("Assistant limits: could not stop turn %s", turn_id)
    for stop in remote:
        try:
            if await accounting._stop_remote(stop):
                await run_sync(accounting.limits_db.record_stop, aid, stop["session_id"], stop["turn_ids"][0],
                               stop["reason"], stop["label"])
                log.info("Assistant limits: stopped %s %s on %s (%s)", stop["kind"], stop["session_id"],
                            stop["device_id"], stop["reason"])
        except Exception:
            log.exception("Assistant limits: could not stop %s on %s", stop["session_id"], stop["device_id"])

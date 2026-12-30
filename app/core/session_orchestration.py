"""Owner-scoped top-level session coordination and sidebar management.

Coordination queues peer-authored turns, never user commands. Sidebar tools only
change membership. Identity, permissions and ancestry come from the host.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from app.core import api_user_scope
from fluid.context.peer import format_peer_message
from fluid.tools.hardening import defang_harness_markers
from fluid.tools.registry import ToolOutcome

log = logging.getLogger(__name__)
# Owner-approved: a 32-item batch with ~8 management actions per item.
# Descendants share this budget; loop/depth and daily-spend guards still apply.
MAX_ACTIONS = 256
MAX_STARTS = 32
# A StartSession on another worker is recorded here as a settled receipt turn
# under the chain's origin, so dedupe and the chain budget stay on the caller.
# The prefix keeps the row off every real session (including the new chat's
# local mirror, which has the bare id).
REMOTE_RECEIPT_PREFIX = "orchestration-remote:"
REMOTE_ACTION = "orchestration-start"
# A distinct action fails closed on older peers; a flag on the create action
# could be ignored and turn a legacy readback into an unapproved creation.
REMOTE_READBACK_ACTION = "orchestration-start-readback"
# A chat the owner's assistant started on another worker sends its report back
# to the assistant's worker with this action when it comes to rest.
REPORT_ACTION = "orchestration-report"
# A MessageSession to a chat another worker runs is relayed to that worker with
# this action; it applies its own peer checks before queueing (#2011).
MESSAGE_ACTION = "orchestration-message"
# ListSessions(state='active') asks each online worker for its eligible chats
# with this action: only that worker knows which of them the user stopped.
PEERS_ACTION = "orchestration-peers"
# Caller-side accounting for a relayed message, as REMOTE_RECEIPT_PREFIX is for
# a remote start. A separate prefix keeps report lookups on start receipts.
REMOTE_MESSAGE_PREFIX = "orchestration-remote-message:"
# ``_owner()`` of a chat the owner runs (no API key, the install's admin). Only
# such chats message across workers, as only they start chats there.
_OWNER_CHAT = (None, "install-admin")
# The destination answers after one local transaction; a slow tunnel still fits.
REMOTE_TIMEOUT = 20
# ListSessions waits this long for another worker before listing without it.
PEERS_TIMEOUT = 8
# Give stale presence a chance without making powered-off workers delay lists.
OFFLINE_PEERS_TIMEOUT = 1
_COMMAND_RE = re.compile(r"orchestration:start:[0-9a-f]{64}")
_MESSAGE_COMMAND_RE = re.compile(r"orchestration:message:[0-9a-f]{64}")
_LIST_FIELDS = ("id", "title", "status", "profile_id", "project_id", "project_v2_id",
                "branch", "model", "updated_at", "is_active", "snoozed_until", "owner_device_id")
REPORT_STATUSES = ("completed", "failed", "stopped")
MAX_NEEDS_OWNER = 10
# Turn sources that begin work in a chat. Continuations (unpark, auto-continue,
# failover) belong to the most recent of these.
_ORIGIN_SOURCES = ("user", "queue", "api", "agent_message")


def _text(data, key, limit):
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"{key} must be a non-empty string of at most {limit} characters")
    return value.strip()


def _top_level(row, *, allow_settled=False):
    """An open, visible top-level chat row, wherever it runs."""
    return bool(row and not row.get("hidden") and (allow_settled or row.get("is_active"))
                and not row.get("is_worker") and not row.get("parent_session_id")
                and row.get("mode") != "voice")


def _local_top_level(row, *, allow_settled=False):
    from app.core.config import settings
    from app.network.runners import self_device_id
    if not _top_level(row, allow_settled=allow_settled):
        return False
    # Explicit execution ownership supersedes the legacy install identifier
    # (which can survive a handoff or a reinstall).
    owner = row.get("owner_device_id")
    return (owner == self_device_id() if owner else
            row.get("instance_id") == settings.effective_instance_id)


def _as_owner_chat(owner, memo=None, *, strict=False):
    """``owner`` with the install owner's own account counted as the owner.

    A chat the owner starts from a signed-in phone or browser is labelled
    ``account:<their account>``. Every worker of the network belongs to that
    account, so the chat is the owner's chat on each of them, as the image and
    transcript checks already decide (``same_install_owner``). Without this a
    worker that mirrors such a chat refused it as a peer (#2218).
    ``memo``: a dict shared across one batch of rows, so the owner account is
    resolved once for the batch rather than once per row.
    """
    api_user_id, label = owner
    if api_user_id is None and label.startswith("account:"):
        if memo is not None and "account" in memo:
            account = memo["account"]
        else:
            from app.core.preference_identity import local_owner_account
            try:
                account = local_owner_account()
            except Exception:  # An unreadable owner account fails closed (unless strict).
                if strict:
                    raise
                account = None
            if memo is not None:
                memo["account"] = account
        if account and label == "account:" + account:
            return _OWNER_CHAT
    return owner


def _list_entry(row):
    entry = {key: row.get(key) for key in _LIST_FIELDS}
    for key in ("updated_at", "snoozed_until"):
        stamp = entry.get(key)
        if hasattr(stamp, "isoformat"):
            entry[key] = stamp.isoformat()
    return entry


#: What ``run_state`` says, for the tool note: an agent asked about a "stuck"
#: chat needs to know whether it is running, waiting or done before it digs.
#: The states themselves are explained in the ListSessions description, which
#: the caller already holds; the note adds only what it does not say.
RUN_STATE_NOTE = (
    "run_state is sampled now by the worker that runs the chat (working includes a queued turn; "
    "failed is idle after a failed turn; unknown is not reported). "
    "Open one with SessionView; owner chats can read its worker's log with "
    "GetAppLogs(worker=..., search=<session id>).")


def _with_run_states(entries):
    """Set ``run_state`` on listing entries (in place), never failing the listing.

    A chat this worker runs is sampled now. Another worker's chat reads the
    summary that worker last published, when it is that worker's own.
    """
    from app.network import runners, session_runtime
    ids = [e["id"] for e in entries if e.get("run_state") is None]
    if not ids:
        return entries
    try:
        local = session_runtime.owned_states(runners.own_device_id(), session_ids=ids)
        published = session_runtime.for_sessions([i for i in ids if i not in local])
    except Exception:  # noqa: BLE001 - a listing without states beats no listing
        log.warning("ListSessions: could not read run states", exc_info=True)
        local, published = {}, {}
    for entry in entries:
        if entry.get("run_state") is not None:
            continue
        summary = published.get(entry["id"]) or {}
        mirrored = (summary.get("state") if summary.get("owner_device_id")
                    and summary.get("owner_device_id") == entry.get("owner_device_id") else None)
        state = local.get(entry["id"])
        if state is None and mirrored in session_runtime.STATES:
            state = mirrored
            entry["run_state_source"] = "last published"
        entry["run_state"] = state if state in session_runtime.STATES else "unknown"
    return entries


def _peer_run_state(entry):
    """The state a peer reported for its own chat, or None (older peer, bad value)."""
    from app.network.session_runtime import STATES
    state = entry.get("run_state") if isinstance(entry, dict) else None
    return state if isinstance(state, str) and state in STATES else None


def _principal(session_id):
    from app.db import mobile_tool_identity
    return mobile_tool_identity.read(session_id)


_READ_PRINCIPAL = object()


def _owner(row, principal=_READ_PRINCIPAL, memo=None, *, strict=False):
    from app.db.mobile_tool_identity import mirrored
    if principal is _READ_PRINCIPAL:
        principal = _principal(row["id"])
    principal = principal or mirrored(row)
    # A handed-off chat can retain only its owner label. Do not turn a foreign
    # labelled chat into an install-owner chat just because no credential is here.
    return _as_owner_chat((row.get("api_user_id"), (principal or {}).get("owner", "install-admin")), memo,
                          strict=strict)


def is_owner_session(row_or_id, *, principal=_READ_PRINCIPAL, memo=None, strict=False):
    """Owner top-level authority.

    Settled sessions retain ownership for report validation, never wake authority.
    API users, delegated workers and foreign paired principals fail closed.
    ``principal``: the row's ``mobile_tool_identity`` record when a batch
    already read it (None: there is none); omitted, it is read here.
    ``memo``: see :func:`_as_owner_chat`. ``strict``: a read that fails
    raises instead of answering False, for accounting that must tell a failed
    read from a chat that is not the owner's (``spending_limits.carry_removed``);
    authority checks keep the default, failing closed.
    """
    from app.db import sessions
    try:
        row = sessions.get_session(row_or_id) if isinstance(row_or_id, str) else row_or_id
        return bool(row and not row.get("is_worker") and not row.get("parent_session_id")
                    and not row.get("automation_id")
                    and row.get("mode") != "voice" and not row.get("api_user_id")
                    and not row.get("hidden")
                    and _owner(row, principal, memo, strict=strict) == _OWNER_CHAT)
    except Exception:  # An unreadable identity grants nothing (unless strict).
        if strict:
            raise
        return False


def _caller(session_id, *, allow_settled=False):
    from app.db import sessions, turns
    from app.core import mobile_tool_identity
    from app.core.task_registry import task_registry
    from app.core.session_snooze import runs_work
    row = sessions.get_session(session_id) if session_id else None
    # A snoozed chat's own running work (a watch turn, a limit resume) keeps its
    # tools; as a receiver or in a listing it still counts as settled.
    if not _local_top_level(row, allow_settled=allow_settled or runs_work(row)):
        raise ValueError("Top-level orchestration requires an active, local, visible top-level chat.")
    if task_registry.is_user_stopped(session_id):
        raise ValueError("The user stopped this session; only the user may continue it.")
    principal = _principal(session_id)
    mobile_tool_identity.validate(principal)
    # A chat it starts, or a message it sends, is the running agent's. The saved
    # agent stays beside it for _recheck, which compares with the stored row.
    saved = row.get("profile_id")
    return {**row, "profile_id": turns.running_agent(session_id, saved), "saved_profile_id": saved}


def _list_caller(session_id):
    """The caller of a read-only listing (ListSessions).

    A duty's background run (#2261) sits in a hidden session, which is not a
    top-level chat, but its ``sessions.read`` capability lets it list the
    owner's chats. Only its local work-session marker and an open row prove
    that; its ceiling refuses every other orchestration tool. Everyone else
    goes through :func:`_caller`.
    """
    from app.db import sessions
    from app.db.watches import work_session_marker
    row = sessions.get_session(session_id) if session_id else None
    if (row and row.get("hidden") and row.get("is_active") and not row.get("api_user_id")
            and not row.get("parent_session_id") and work_session_marker(session_id)):
        return row
    return _caller(session_id, allow_settled=True)


def _check_peer_id(session_id):
    from app.core import owner_agent
    if session_id in owner_agent.private_conversation_ids():
        raise ValueError("Session is not an eligible peer; use ListSessions.")


def _target(caller, session_id, *, allow_stopped=False, owner=None):
    """``owner``: whose chat the receiver must be, when the caller is a chat on
    another worker (its ``_owner()`` cannot be read here)."""
    from app.db import sessions
    from app.core.task_registry import task_registry
    _check_peer_id(session_id)
    row = sessions.get_session(session_id)
    expected = owner if owner is not None else _owner(caller)
    if (session_id == caller["id"] or not _local_top_level(row)
            or _owner(row) != expected):
        raise ValueError("Session is not an eligible peer; use ListSessions.")
    if not allow_stopped and task_registry.is_user_stopped(session_id):
        raise ValueError("The receiver was stopped by the user; it will not be restarted.")
    from app.core import antigravity
    refusal = antigravity.agent_message_refusal(row)
    if refusal:
        # Refused before anything is queued: the receiver keeps its state.
        raise ValueError(refusal)
    from app.core import mobile_tool_identity
    mobile_tool_identity.validate(_principal(session_id))
    return row


def recheck_message_scope(payload, receiver_id):
    """Revalidate a queued MessageSession without turning a mirror into a caller.

    A remote row was admitted by the authenticated control action, whose worker
    checked the sender and chain budget. Recheck that worker's membership and
    the local receiver's current owner/scope; it is not a local sender chat.
    """
    sender_id = payload["orchestration_sender"]
    # Transport describes this message, not the inherited chain ancestry.
    # Only producers stamp it; _context_payload never inherits it.
    transport = payload.get("orchestration_message_transport")
    origin = payload.get("orchestration_remote_origin")
    forwarded = payload.get("forwarded_by_device")
    if transport not in (None, "local", "remote"):
        raise PermissionError("Peer message has invalid transport provenance.")
    # Already-queued messages predate the transport stamp. Their forwarding
    # identity still selects the remote check; local rows validate the caller.
    if transport == "remote" or "forwarded_by_device" in payload:
        if (transport == "local" or not isinstance(forwarded, str)
                or not forwarded or origin != forwarded):
            raise PermissionError("Remote peer message has inconsistent authenticated provenance.")
        _calling_worker(forwarded, "message chats here")
        _target({"id": sender_id}, receiver_id, owner=_OWNER_CHAT)
    else:
        _target(_caller(sender_id), receiver_id)


def list_sessions(session_id, data):
    from app.db import sessions
    from app.core.task_registry import task_registry
    caller = _list_caller(session_id)
    scope = data.get("scope", "project")
    state = data.get("state", "active")
    if state == "archived":
        state = "settled"  # cached tool input compatibility
    if state not in ("active", "settled", "archived", "all"):
        raise ValueError("state must be active, settled, archived or all")
    if scope not in ("project", "all"):
        raise ValueError("scope must be project or all")
    offset = data.get("offset", 0)
    if type(offset) is not int or offset < 0:
        raise ValueError("offset must be a non-negative integer")
    rows = sessions.get_sessions(api_user_id=caller.get("api_user_id") or "",
                                 active_only=state == "active", limit=100, offset=offset)
    result = []
    caller_owner = _owner(caller)
    from app.core import owner_agent
    from app.core.session_management import visible_session
    private = owner_agent.private_conversation_ids()
    for row in rows:
        if row["id"] in private:
            continue
        if state == "active":
            eligible = _local_top_level(row) and not task_registry.is_user_stopped(row["id"])
        else:
            eligible = visible_session(row)
        if row["id"] == session_id or not eligible or _owner(row) != caller_owner:
            continue
        # A snoozed chat is not settled: it wakes on its own (state='all' shows it).
        if state == "settled" and (row.get("is_active") or row.get("snoozed_until")):
            continue
        if scope == "project" and (
            row.get("project_v2_id") or row.get("project_id")
        ) != (caller.get("project_v2_id") or caller.get("project_id")):
            continue
        result.append(_list_entry(row))
    _with_run_states(result)
    return {"sessions": result, "next_offset": offset + len(rows) if len(rows) == 100 else None,
            "note": "Active means open in the sidebar, not necessarily generating. "
                    + RUN_STATE_NOTE + " No transcripts or credentials included."}


# ---------------------------------------------------------------------------
# Peers on other workers (#2011): listed and messaged through the owning
# worker's control channel, which applies its own peer checks.
# ---------------------------------------------------------------------------

def _same_project(row, caller):
    return ((row.get("project_v2_id") or row.get("project_id"))
            == (caller.get("project_v2_id") or caller.get("project_id")))


def _calling_worker(from_device, what):
    """The member record of the worker asking, or PermissionError."""
    from app.network import engine, membership
    ctx = engine.context()
    member = ctx.member(from_device) if ctx else None
    if (ctx is None or from_device == ctx.device_id or member is None
            or member.kind != membership.KIND_WORKER or member.status != membership.STATUS_ACTIVE):
        raise PermissionError(f"Only active workers of this account may {what}.")
    return member


def _mirror_owner(row):
    from app.db.mobile_tool_identity import mirrored
    return _as_owner_chat((row.get("api_user_id"), (mirrored(row) or {}).get("owner", "install-admin")))


def _remote_peer(caller, session_id):
    """The worker that runs ``session_id`` when another worker does, else None.

    The mirror supplies routing and a fail-closed owner fence (older peers do
    not enforce carried labels); the destination checks current eligibility.
    """
    from app.db import sessions
    from app.network import control, engine
    if engine.context() is None:
        return None
    row = sessions.get_session(session_id)
    if not row or session_id == caller["id"]:
        return None
    device = control.owner_of(row)
    if device is None:
        return None
    # Keep the carried-owner fence through rolling upgrades: an older
    # destination may treat an unbound foreign-labelled chat as install-owned.
    if _mirror_owner(row) != _owner(caller):
        raise ValueError("Session is not an eligible peer; use ListSessions.")
    if _owner(caller) != _OWNER_CHAT:
        # A tool identity is a credential of THIS install and cannot travel.
        raise PermissionError("Only the owner's chats can message chats on another worker.")
    return _peer_worker(device, session_id)


def _peer_worker(device, session_id):
    from app.network import runners
    worker = next((w for w in runners.other_workers() if w["device_id"] == device), None)
    if worker is None:
        raise ValueError(f"Session {session_id} runs on {_device_name(device)}, which is no longer "
                         "an active worker of this account.")
    # A stale heartbeat is not a refusal. The bounded authenticated control
    # request below is the liveness check and reports an unreachable worker.
    return {"device_id": device, "device_name": worker["device_name"]}


def _peer_workers(session_id):
    """The other workers ListSessions asks, or [] (not networked, not an owner chat)."""
    from app.network import engine, runners
    caller = _list_caller(session_id)
    if engine.context() is None or _owner(caller) != _OWNER_CHAT:
        return []
    return runners.other_workers()


async def _ask_for_peers(worker, session_id=None):
    """``(entries, None)`` from one online worker, or ``(None, why not)``."""
    from app.network import control
    name = worker["device_name"]
    deadline = PEERS_TIMEOUT if worker["online"] else OFFLINE_PEERS_TIMEOUT
    try:
        # control.call's timeout is per route/attempt, not an overall deadline.
        answer = await asyncio.wait_for(
            control.call(worker["device_id"], PEERS_ACTION,
                         {"session_id": session_id} if session_id else {}, timeout=deadline),
            timeout=deadline)
    except asyncio.TimeoutError:
        return None, f"{name} (timed out)"
    except control.ControlRefused as exc:
        if "Unknown control action" in str(exc):
            return None, f"{name} (runs an older release)"
        return None, f"{name} (refused: {exc})"
    except control.RunnerUnreachable:  # maybe-applied: a read
        return None, f"{name} (could not be reached)"
    entries = answer.get("sessions") if isinstance(answer, dict) else None
    if not isinstance(entries, list):
        return None, f"{name} (gave an invalid answer)"
    # New peers vouch for carried owner labels. Without a local mirror an
    # older peer's principal-only listing cannot establish the owner boundary.
    checked = answer.get("enforces_owner_labels") is True
    return [{**entry, "_owner_labels_checked": checked} for entry in entries
            if isinstance(entry, dict)], None


def _mirrored_peers(session_id, data, answers):
    """Owner-vouched entries, even before their catalog rows arrive here.

    Existing mirrors fence execution and account ownership, including when
    the destination has not yet upgraded its carried-label checks.
    """
    from app.db import sessions
    from app.network import control
    caller = _list_caller(session_id)
    from app.core import owner_agent
    private = owner_agent.private_conversation_ids()
    scope = data.get("scope", "project")
    out = []
    for worker, entries in answers:
        for entry in entries[:100]:
            peer_id = entry.get("id") if isinstance(entry, dict) else None
            if not isinstance(peer_id, str) or peer_id == session_id or peer_id in private:
                continue
            row = sessions.get_session(peer_id)
            if row and (control.owner_of(row) != worker["device_id"]
                        or _mirror_owner(row) != _OWNER_CHAT):
                continue
            if row is None and not entry.get("_owner_labels_checked"):
                continue
            # The owner just checked eligibility. Catalog replication can lag
            # behind this response, including the very existence of the row.
            if scope == "project" and not _same_project(entry, caller):
                continue
            out.append({**_list_entry(entry), "owner_device_id": worker["device_id"],
                        "worker": worker["device_name"], "run_state": _peer_run_state(entry)})
    # An older peer reports no state: fall back to the summary it publishes.
    return _with_run_states(out)


async def _discover_remote_peer(session_id, target_id):
    """Bound the complete lookup, including local reads and all peer routes."""
    try:
        return await asyncio.wait_for(_discover_peer_from_workers(session_id, target_id),
                                      timeout=PEERS_TIMEOUT)
    except asyncio.TimeoutError as exc:
        raise ValueError("Peer discovery timed out; retry ListSessions.") from exc


async def _discover_peer_from_workers(session_id, target_id):
    """Resolve a missing catalog row through authenticated owner listings.
    No mirror or runnable local session is fabricated.
    """
    from app.db import sessions
    if await asyncio.to_thread(sessions.get_session, target_id):
        return None
    workers = await asyncio.to_thread(_peer_workers, session_id)
    answers = await asyncio.gather(*(_ask_for_peers(w, target_id) for w in workers))
    matches = [w for w, (entries, _) in zip(workers, answers)
               if entries is not None and any(e.get("id") == target_id and e.get("_owner_labels_checked")
                                              for e in entries)]
    if len(matches) > 1:
        raise ValueError("More than one worker claims this session; retry after synchronization.")
    return matches[0] if matches else None


async def list_everywhere(session_id, data):
    """ListSessions: this worker's rows, plus for state='active' (first page)
    the owner's active chats on other online workers, each vouched for by the
    worker that runs it."""
    result = await asyncio.to_thread(list_sessions, session_id, data)
    if data.get("state", "active") != "active" or data.get("offset", 0):
        return result
    workers = await asyncio.to_thread(_peer_workers, session_id)
    if not workers:
        return result
    answers = await asyncio.gather(*(_ask_for_peers(w) for w in workers))
    missed = [problem for _, problem in answers if problem]
    vouched = [(w, entries) for w, (entries, _) in zip(workers, answers) if entries is not None]
    result["sessions"].extend(await asyncio.to_thread(_mirrored_peers, session_id, data, vouched))
    result["note"] += (" Chats with a worker field run on that worker; MessageSession relays to them.")
    if missed:
        result["note"] += " Not listed: chats on " + ", ".join(missed) + "."
    return result


def accept_peer_listing(body, from_device):
    """``orchestration-peers``: this worker's chats another worker's owner chat
    may message, after every local rule (stopped included)."""
    from app.db import sessions
    from app.core.task_registry import task_registry
    from app.core import owner_agent
    _calling_worker(from_device, "list chats here")
    private = owner_agent.private_conversation_ids()
    if body.get("session_id") is not None:
        row = sessions.get_session(_text(body, "session_id", 200))
        rows = [row] if row else []
    else:
        rows = sessions.get_sessions(api_user_id="", active_only=True, limit=100)
    return {"enforces_owner_labels": True,
            "sessions": _with_run_states(
                [_list_entry(row) for row in rows
                 if row["id"] not in private and _local_top_level(row)
                 and not task_registry.is_user_stopped(row["id"]) and _owner(row) == _OWNER_CHAT])}


async def handle_peer_listing(body, from_device):
    from app.db.async_database import run_sync
    return await run_sync(accept_peer_listing, body, from_device)


def _context(session_id, *, allow_empty=False, _conn=None):
    from app.core import turn_scheduler
    from app.core.provider import session_admission
    from app.db import sessions, turns
    # A new user/peer turn can be running while an older turn remains parked.
    # Its ancestry and permissions take precedence over the parked context.
    db_args = {"_conn": _conn} if _conn is not None else {}
    context = (turns.get_live_turn(session_id, **db_args)
               or turn_scheduler._latest_context_turn(session_id, **db_args))
    if not allow_empty and session_admission.keys_run(session_id):  # Which may have no turn of its own.
        context = turn_scheduler.requester_context(session_id, False, context)[0]
        context = context if context.get("id") else None
    if not context and allow_empty:
        row = sessions.get_session(session_id)
        return {"id": None, "payload": {}, "worktree_id": row.get("worktree_id"),
                "overrides": {key: row[key] for key in (
                    "model", "permission_mode", "effort", "context_window", "fast"
                ) if row.get(key) is not None}}
    if not context:
        raise ValueError("The session has no saved turn context.")
    return context


def _delivery_status(turn):
    """Bounded durable receipt, not an acknowledgement or automatic peer reply."""
    from app.core.task_registry import task_registry
    from app.core.turn_scheduler import HELD_PROGRESS_STOP_REASON
    if turn.get("state") == "aborted" and turn.get("stop_reason") == HELD_PROGRESS_STOP_REASON:
        return "held"
    if turn.get("state") == "aborted" or task_registry.is_user_stopped(turn["session_id"]):
        return "stopped"
    if turn.get("state") == "queued":
        return "queued"
    if turn.get("state") in ("completed", "parked"):
        return "consumed"
    return "begun"


def _remote_worker(value, listing=None):
    """The StartSession ``worker`` pick: None for this worker, else its directory row.

    Only an online, active worker of this account network qualifies. Anything
    else is refused by name; a bad pick never falls back to starting here.
    """
    if value is None:
        return None
    from app.network import runners
    row = runners.resolve_worker(value, instead="omit worker to start here",
                                 refused="nothing was started", listing=listing)
    if row["is_self"]:
        return None
    return {"device_id": row["device_id"], "device_name": row["device_name"],
            "capabilities": row.get("capabilities") or {}}


def _start_turn(session_id):
    """The turn StartSession queued to begin ``session_id``, or None."""
    from app.db import turns
    from app.db.base import get_db
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM turns WHERE session_id=%s AND command_id LIKE 'orchestration:start:%%' "
                       "ORDER BY created_at ASC LIMIT 1", (session_id,))
        return turns._row(cursor.fetchone())


def _home_of_start(session_id, start):
    payload = (start or {}).get("payload") or {}
    home = payload.get("orchestration_sender")
    if not home or home == session_id or payload.get("orchestration_remote_origin"):
        return None
    if is_owner_session(home):
        return home
    from app.db import sessions
    # A host-written start marker still owes a report after its starter was
    # deleted. This is delivery-only: a missing row cannot grant any powers.
    return home if sessions.get_session(home) is None else None


def parent_or_starter(session_id):
    """The chat a Task worker belongs to, or the one that started this chat, or None.

    Whatever state that chat is in (``started_by_owner`` asks who can be told).
    A read that fails raises.
    """
    from app.db import sessions
    row = sessions.get_session(session_id) or {}
    if row.get("is_worker"):
        return row.get("parent_session_id")
    payload = (_start_turn(session_id) or {}).get("payload") or {}
    return None if payload.get("orchestration_remote_origin") else payload.get("orchestration_sender")


def started_by_owner(session_id):
    """The owner starter to report/route approvals to, not a permission grant.

    Durable: read from the chat's StartSession turn, whose sender and command id
    the host wrote. Never raises; any doubt answers None (ordinary behaviour).
    """
    if not session_id:
        return None
    try:
        return _home_of_start(session_id, _start_turn(session_id))
    except Exception:  # noqa: BLE001 — absent marker means an ordinary chat
        log.debug("started_by_owner failed for %s", session_id, exc_info=True)
        return None


def approval_starter(session_id):
    """The starter that may receive this chat's approval prompts, or None.

    Unlike :func:`started_by_owner` (reports may still be owed to a deleted
    or settled starter), a prompt is only routed to an existing, active,
    non-archived owner session someone can see; otherwise the ordinary owner
    approval path applies. Never raises.
    """
    starter = started_by_owner(session_id)
    if not starter:
        return None
    try:
        from app.db import sessions
        row = sessions.get_session(starter)
        if not row or not is_owner_session(row):
            return None
        return starter if _top_level(row) else None
    except Exception:  # noqa: BLE001 — doubt keeps the prompt on the ordinary path
        log.debug("approval_starter failed for %s", session_id, exc_info=True)
        return None


def _resolve_project(value):
    """A project the owner registered, by id, name or local checkout path."""
    if not isinstance(value, str) or not value.strip() or len(value) > 500:
        raise ValueError("project must be a project name, id or path of at most 500 characters")
    wanted = value.strip()
    from app.db import checkouts, projects_v2
    rows = projects_v2.list_projects_v2()
    matches = [row for row in rows if row["id"] == wanted]
    if not matches:
        matches = [row for row in rows if (row.get("name") or "").casefold() == wanted.casefold()]
    if not matches:
        checkout = checkouts.get_checkout_by_path(wanted)
        if checkout:
            matches = [row for row in rows if row["id"] == checkout.get("project_id")]
    if len(matches) > 1:
        raise ValueError(f"More than one project is named {wanted!r}; pass its id instead: "
                         + ", ".join(row["id"] for row in matches) + ".")
    if not matches:
        names = sorted({row.get("name") or row["id"] for row in rows}, key=str.casefold)
        listed = ", ".join(names[:40]) + (f" and {len(names) - 40} more" if len(names) > 40 else "")
        raise ValueError(f"Unknown project {wanted!r}; nothing was started. "
                         f"Registered projects: {listed or 'none'}.")
    return matches[0]


def _checked_out_here(project_v2_id):
    from app.core.config import settings
    from app.db import checkouts
    return checkouts.has_active_base_checkout(project_v2_id, settings.effective_instance_id)


async def _project_placement(sender_id, data):
    """Where StartSession's ``project`` runs: the project and None (this worker)
    or the online worker that has it checked out.

    Only an owner top-level, non-API session may name a project. The name is resolved
    against registered projects only and grants nothing: the chat uses the
    checkout and grants the chosen worker already has.
    """
    if not await asyncio.to_thread(is_owner_session, sender_id):
        raise ValueError("project requires an owner top-level session, not an API or delegated session.")
    project = await asyncio.to_thread(_resolve_project, data.get("project"))
    name = project.get("name") or project["id"]
    if data.get("worker") is not None:
        remote = await asyncio.to_thread(_remote_worker, data.get("worker"))
        if remote is None and not await asyncio.to_thread(_checked_out_here, project["id"]):
            raise ValueError(f"{name} is not checked out on this worker; nothing was started.")
        # A chosen remote worker re-checks its own checkout and refuses by name.
        return {"project": project, "remote": remote}
    if await asyncio.to_thread(_checked_out_here, project["id"]):
        return {"project": project, "remote": None}
    from app.network import engine, git as network_git, runners
    if engine.context() is None:
        raise ValueError(f"{name} is not checked out on this worker; nothing was started. "
                         "Ask the owner to open or clone it here first.")
    checked = ["this worker (not checked out)"]
    listing = await asyncio.to_thread(runners.directory)
    for row in listing["runners"]:
        if row["is_self"]:
            continue
        if not row["online"]:
            checked.append(f"{row['device_name']} (offline)")
            continue
        try:
            remote = await asyncio.to_thread(_remote_worker, row["device_id"], listing)
            eligible = remote is not None and await network_git.eligible(row["device_id"], project["id"])
        except Exception:  # noqa: BLE001 — one unreachable worker never blocks the others
            log.info("Could not check %s for project %s", row["device_id"], project["id"], exc_info=True)
            checked.append(f"{row['device_name']} (could not be checked)")
            continue
        if eligible:
            return {"project": project, "remote": remote}
        checked.append(f"{row['device_name']} (not checked out)")
    raise ValueError(f"No online worker has {name} checked out, so nothing was started. "
                     f"Checked: {', '.join(checked)}. Ask the owner to open or clone it on a worker first.")


def _model_examples():
    """The owner's subagent default, named as an example by ``model`` inputs."""
    try:
        from app.core import subagent_default
        return tuple(filter(None, (subagent_default.effective().model,)))
    except Exception:  # noqa: BLE001 — the examples are advisory
        log.debug("Could not read the subagent default for a model example", exc_info=True)
        return ()


def start_session_spec(session_id=None, *, agent_conversation=None):
    """StartSession's spec; its ``model`` names the owner's subagent default
    as an example. Any eligible model is accepted and checked (#1830). In the
    owner agent's conversation it also takes ``task_id`` (#2261 T5):
    ``agent_conversation`` when the caller already knows (no database read),
    else looked up for ``session_id``."""
    from fluid.tools.builtins.session_orchestration import start_session_spec as build
    task_handoff = bool(agent_conversation)
    if agent_conversation is None and session_id:
        try:
            from app.core.agent_settings import is_agent_conversation
            task_handoff = is_agent_conversation(session_id)
        except Exception:  # noqa: BLE001 — without it the field is simply not offered
            log.debug("Could not tell whether %s is the agent conversation", session_id, exc_info=True)
    return build(_model_examples(), task_handoff=task_handoff)


def _runtime_model(ctx):
    """Current producing runtime's binding, never a previous launch stamp/default."""
    from app.core import model_override
    supplier = ctx.extra.get("session_runtime_model")
    if supplier is None:
        return None
    model, provider_id = supplier()
    return model_override.app_id(provider_id, model)


def _inherited_model(sender, overrides, runtime_model=None):
    """The app-format model a new chat inherits from ``sender`` (None = unbound)."""
    from app.core import model_override
    from app.core.query_options import decode_provider_model, is_native_claude_model
    value = overrides.get("model") or sender.get("model")
    if not value:
        return runtime_model
    provider_id = sender.get("provider_id")
    if decode_provider_model(value) is not None:
        return model_override.app_id(None, value)
    if provider_id and is_native_claude_model(value):
        # A native Claude pick on a provider chat runs natively unless that
        # provider itself serves the id (query_options' rebind rule).
        from app.core.provider_agent import keeps_bare_pick
        from app.db.model_providers import resolve_model_provider
        if not keeps_bare_pick(resolve_model_provider(provider_id), value):
            provider_id = None
    return model_override.app_id(provider_id, value)


_FULL_CLAUDE_ID = re.compile(r"claude-[a-z0-9][a-z0-9.\-]*(?:\[1m\])?")


def _full_claude_id(model):
    """``model`` if it has the shape of a full Claude id an inherited binding
    may carry (the resolver's 300-character limit; the stored ``[1m]`` suffix
    is allowed), else None. Shape only: says nothing about who may run it."""
    if isinstance(model, str) and len(model) <= 300 and _FULL_CLAUDE_ID.fullmatch(model):
        return model
    return None


def _inherited_choice(model, *, runs_here):
    """The model an inherited (not requested) binding names.

    On a subscription a full Claude id such as ``claude-mythos-5-1`` stays
    itself: the sender already runs it, and its CLI fails the turn visibly if
    it does not know it. Explicit requests keep :func:`model_override.resolve`'s
    alias-only rule; this path grants no new consent.
    """
    from app.core import model_override
    from app.core.model_registry import keeps_own_id

    text = _full_claude_id(model.strip() if isinstance(model, str) else None)
    if text and keeps_own_id(text):
        return model_override.Choice(text, None, text)
    return model_override.resolve(model, runs_here=runs_here)


def _request_identity(sender_id, data, action):
    request_id = _text(data, "request_id", 120)
    command_id = "orchestration:" + action + ":" + hashlib.sha256(
        (sender_id + ":" + request_id).encode()).hexdigest()
    fingerprint = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    return command_id, fingerprint


def _request_receipt(cursor, root_id, command_id, fingerprint):
    """One execution scope, shared by consent replay and the locked queue."""
    from app.db import turns
    cursor.execute("SELECT * FROM turns WHERE parent_turn_id=%s AND command_id=%s",
                   (root_id, command_id))
    previous = turns._row(cursor.fetchone())
    if previous and previous["payload"].get("orchestration_fingerprint") != fingerprint:
        raise ValueError("request_id was already used with different arguments.")
    return previous


ORIGIN_GONE = ("Orchestration origin no longer exists. Retry after the owner's next message, "
               "which starts a new chain; nothing was sent or started.")


def _arrived_by_move(session):
    """Whether this worker took ``session`` over by a hand-off (its ownership receipt)."""
    from app.db.base import parse_jsonb
    placement = parse_jsonb((session or {}).get("placement"))
    return isinstance(placement, dict) and bool((placement.get("handoff") or {}).get("token"))


# Written on every request receipt queued under a stand-in root: the missing
# root it stands in for. Receipts are the chain's dedupe and budget rows, so
# the stand-in is fixed in the same transaction that first counts against it.
STAND_IN_KEY = "orchestration_stands_in_for"


def _chain_root(cursor, sender, context, *, lock=False):
    """The turn that scopes this call's dedupe and budget: the chain's root.

    Human input starts a chain (the turn itself); automated turns carry its
    ``orchestration_root``. After a hand-off (#1417) that can be a turn on the
    worker the chat ran on before. The chain then continues here under one
    local stand-in, so every report of that chain shares one budget and dedupe
    scope: the root of the receipts already marked as standing in for it, or
    else the oldest turn of this chat carrying the missing root. Only a chat
    that arrived by a move picks a stand-in, and only while the recorded root
    is missing here; any other missing root (a deleted turn) still refuses.
    ``lock`` locks the returned row, serialising budget checks per chain.
    """
    recorded = (context.get("payload") or {}).get("orchestration_root")
    root = recorded or context["id"]
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute("SELECT id FROM turns WHERE id=%s" + suffix, (root,))
    if cursor.fetchone():
        return root
    if recorded:
        cursor.execute("SELECT receipt.parent_turn_id AS id FROM turns receipt "
                       "JOIN turns stand_in ON stand_in.id = receipt.parent_turn_id "
                       "WHERE stand_in.session_id=%s AND receipt.payload ->> %s = %s "
                       "ORDER BY receipt.created_at ASC, receipt.id ASC LIMIT 1",
                       (sender["id"], STAND_IN_KEY, recorded))
        row = cursor.fetchone()
        if row is None and _arrived_by_move(sender):
            cursor.execute("SELECT id FROM turns WHERE session_id=%s AND payload ->> 'orchestration_root'=%s "
                           "ORDER BY insert_order ASC, created_at ASC, id ASC LIMIT 1",
                           (sender["id"], recorded))
            row = cursor.fetchone()
        if row:
            if lock:
                cursor.execute("SELECT id FROM turns WHERE id=%s FOR UPDATE", (row["id"],))
            return row["id"]
    raise ValueError(ORIGIN_GONE)


def _stand_in(context, root_id):
    """The receipt payload that marks ``root_id`` as the stand-in of the
    chain's missing root; empty when the recorded root is the root."""
    recorded = (context.get("payload") or {}).get("orchestration_root")
    return {STAND_IN_KEY: recorded} if recorded and recorded != root_id else {}


def _locked_root(cursor, sender, context, root_id):
    """Inside the queuing transaction: lock ``root_id`` and check it is still the root."""
    if _chain_root(cursor, sender, context, lock=True) != root_id:
        raise ValueError("Orchestration chain changed while queuing; retry the same request.")


def _start_model_scope(sender, context, data, principal, runtime_model=None, *, root_id):
    """Bind an answer/readback to the caller and input checked before the wait.

    Exclude turn state/lease timestamps: settlement is not a new owner request.
    Include payload and prompt because an in-place owner wake can keep its id.
    ``root_id`` is :func:`_chain_root` for ``context``.
    """
    command_id, fingerprint = _request_identity(sender["id"], data, "start")
    return {
        "root_id": root_id,
        "command_id": command_id, "fingerprint": fingerprint,
        "context": {key: context.get(key) for key in ("id", "source", "prompt", "payload", "overrides")},
        "sender": {key: sender.get(key) for key in (
            "id", "api_user_id", "instance_id", "owner_device_id", "profile_id",
            "provider_id", "model", "permission_mode", "project_id", "project_v2_id",
        )},
        "principal": principal,
        "runtime_model": runtime_model,
    }


def _start_model_plan(sender_id, data, remote, runtime_model=None):
    """Resolve the model and exact queue receipt before consulting the owner.

    A receipt only permits readback in its original root with identical args;
    it is never authority to execute in another owner turn or after deletion.
    """
    from app.core import model_override
    from app.db.base import get_db
    sender = _caller(sender_id)
    context = _context(sender_id)
    overrides = context.get("overrides") or {}
    baseline = _inherited_model(sender, overrides, runtime_model)
    with get_db() as conn:
        cursor = conn.cursor()
        scope = _start_model_scope(sender, context, data, _principal(sender_id), runtime_model,
                                   root_id=_chain_root(cursor, sender, context))
        previous = _request_receipt(cursor, scope["root_id"], scope["command_id"], scope["fingerprint"])
    if previous and previous["session_id"].startswith(REMOTE_RECEIPT_PREFIX):
        # Recovery uses only the reserved body, never today's catalog/baseline.
        # Missing legacy proof is read-only at the destination, not new authority.
        return {"scope": scope, "receipt_id": previous["id"], "unchanged": True}
    try:
        choice = model_override.resolve(data.get("model"), sender.get("provider_id"),
                                        runs_here=remote is None)
    except ValueError as exc:
        raise ValueError(f"{exc} Nothing was started.") from None
    record = (previous["payload"].get("model_override") or {}) if previous else {}
    if record and (record.get("model"), record.get("provider_id")) != (choice.model, choice.provider_id):
        raise ValueError("Model replay choice changed; use a new request_id to check consent again.")
    return {"model": choice.model, "provider_id": choice.provider_id, "model_id": choice.model_id,
            "baseline": baseline, "profile_id": sender.get("profile_id"), "scope": scope,
            "receipt_id": previous["id"] if previous else None,
            "unchanged": ((choice.model == baseline and choice.provider_id is not None)
                          or bool(previous and previous["payload"].get("model_unchanged"))),
            **{key: record[key] for key in ("source", "memory_id", "accepted") if key in record}}


async def _confirm_start_model(sender_id, data, placement, runtime_model=None):
    """Check StartSession's ``model`` and, when it switches models, that the
    user asked for it (named it, or the owner approved). Returns a scoped plan
    for :func:`_queue` (marked unchanged for the inherited model), or None when
    no model was passed. Raises PermissionError with the refusal."""
    if data.get("model") is None:
        return None
    from app.core import model_override
    if placement is not None:
        remote = placement["remote"]
    else:
        remote = await asyncio.to_thread(_remote_worker, data.get("worker"))
    plan = await asyncio.to_thread(_start_model_plan, sender_id, data, remote, runtime_model)
    if plan["receipt_id"] or plan["unchanged"]:
        return plan
    title = str(data.get("title") or "").strip()[:80] or "new chat"
    action = f"start the chat “{title}” on {model_override.label(plan['model'])}"
    if plan["model"] != plan["baseline"]:
        action += f" instead of {model_override.label(plan['baseline']) if plan['baseline'] else 'your model'}"
    accepted = await model_override.accept(
        sender_id, plan["profile_id"], model=plan["model"], baseline=plan["baseline"], action=action)
    if accepted is None:
        plan["unchanged"] = True
        return plan
    plan["source"] = accepted.source
    plan.update(accepted.record())
    return plan


def _start_overrides(overrides, plan, mapped):
    """The new chat's first-turn overrides for a switched model: the caller's,
    with model and run settings replaced so the turn cannot rebind back."""
    result = {key: value for key, value in overrides.items()
              if key not in ("model", "provider", "effort", "context_window", "fast", "speed")}
    result["model"] = plan["model"]
    result.update({key: value for key, value in mapped.items() if value is not None})
    return result


def _override_record(plan):
    """What the chat and the receipt record about a switched model."""
    record = {"model": plan["model"], "provider_id": plan["provider_id"],
              "source": plan.get("source"), "instead_of": plan.get("baseline")}
    record.update({key: plan[key] for key in ("memory_id", "accepted") if plan.get(key)})
    return record


def _remote_session_id(command_id):
    # Deterministic, so a retried request lands on the same chat on the destination.
    return str(uuid5(NAMESPACE_URL, "ai-shuffle:" + command_id))


def _started_permission_mode(sender, overrides, *, for_owner):
    """The permission binding a chat started by ``sender`` is created with.

    The sender's CURRENT binding, never the permission mode copied onto its
    continuation's overrides: after the owner tightens the sender, that copy
    still says the old, looser mode, and a new session's binding is exactly
    what every one of its turns resolves from. A ceiling the sender's turn
    carries (a connector's) caps it. ``None`` (the sender has no binding)
    leaves the new chat unbound too, so it follows the same agent's mode.

    A no-project (chat) starter passes its mode on too: Bypass starts its
    children in Bypass, Auto in Auto (owner decision, #486, replacing the
    #415/#416 rule that started them on Ask). Its mode is resolved as its own
    turns run it, so an unbound chat never hands a child a mode the chat
    itself cannot run in (its agent's Accept Edits runs the chat on Ask).
    StartSession takes no permission argument; the owner can change the
    child afterwards.

    In an API key's chat the mode is that of whoever asked (``for_owner``).
    """
    from app.core.session_modes import permission_ceiling, session_mode_of, turn_permission_mode
    from app.db.sessions import settings_for

    sender = settings_for(sender, owner=for_owner)

    ceiling = permission_ceiling({"_permission_ceiling": (overrides or {}).get("_permission_ceiling")},
                                 {**sender, "is_worker": False})
    if not ceiling and session_mode_of(sender) != "chat":
        return sender.get("permission_mode")
    return turn_permission_mode({"_permission_ceiling": ceiling}, sender, _profile_config(sender))


def _profile_config(row):
    from app.db import database
    profile = database.get_profile(row.get("profile_id")) if row.get("profile_id") else None
    return (profile or {}).get("config") if profile else None


def _remote_body(sender, data, overrides, payload, prompt, command_id, fingerprint, *,
                 project_v2_id=None, assistant=False, model_plan=None, permission_mode=None,
                 runtime_model=None):
    """What the destination needs to make the chat. No path, worktree, branch,
    credential or tool identity: those belong to this install.

    ``assistant``: the owner's assistant asked, so the chat reports back here
    and runs with Away handling there (approvals cannot travel back).
    ``model_plan``: a model the user asked for (#1830); the destination
    re-checks that it can run there and maps the run settings again.
    ``permission_mode``: :func:`_started_permission_mode`, the new chat's
    binding (the destination caps it again with its own agent and policy)."""
    body = {
        "session_id": _remote_session_id(command_id), "command_id": command_id,
        "fingerprint": fingerprint, "title": _text(data, "title", 160), "prompt": prompt,
        "peer_message_content": payload["peer_message_content"],
        "sender_session_id": payload["orchestration_sender"],
        "sender_label": payload["peer_sender_label"],
        "depth": payload["orchestration_depth"],
        "profile_id": sender["profile_id"],
        "project_v2_id": project_v2_id or sender.get("project_v2_id"),
        "provider_id": sender.get("provider_id"),
        "model": overrides.get("model") or sender.get("model"),
        "effort": overrides.get("effort", sender.get("effort")),
        "permission_mode": permission_mode,
        "context_window": sender.get("context_window"),
    }
    from app.core.provider_agent import _caller_speed, speed_is_fast
    parent_speed = _caller_speed(sender)
    body["fast"] = speed_is_fast(parent_speed)
    if model_plan:
        from app.core import model_override
        mapped = model_override.settings_for_model(
            model_plan["model"], model_plan["provider_id"], effort=body["effort"],
            context_window=body["context_window"], fast=body["fast"])
        body.update(model=model_plan["model"], provider_id=model_plan["provider_id"], **mapped)
        body["model_choice"] = _override_record(model_plan)
    else:
        # Bind even an omitted/no-op model to the original canonical leg. The
        # existing choice field also prevents older receivers rebinding a native
        # inheritance through their agent's provider. It grants no new consent.
        from app.core import model_override
        inherited = _inherited_model(sender, overrides, runtime_model)
        if not inherited:
            raise ValueError("The inherited remote model is unknown; pass an explicit model.")
        picked = _inherited_choice(inherited, runs_here=False)
        body.update(model=picked.model, provider_id=picked.provider_id,
                    model_choice={"model": picked.model, "provider_id": picked.provider_id},
                    model_inherited=True)
    if assistant:
        body["report_back"] = True
        # Explicit, so a receiver never falls back to the old report_back
        # default: approvals cannot travel back here, so no chat's remote
        # start runs in Away mode on the receiver.
        body["assistant_work"] = False
    from app.core.model_effort import resolve_child_effort, resolve_child_fast, resolve_child_speed
    # ``speed`` is for a peer that reads it. Unfitted: that receiver fits it to
    # its own copy of the row, which may offer Ultrafast where this copy does
    # not. An older peer ignores it and may trust ``fast`` as sent (its model
    # mapper checks only the route), so ``fast`` is the owner's resolved pick
    # fitted here, as before ``speed``: a saved off or a model without Fast
    # never becomes a paid fast child there.
    body["speed"] = resolve_child_speed(body["model"], body["provider_id"], parent=parent_speed,
                                        caller=sender, profile_id=sender["profile_id"], fit=False)
    body["fast"] = resolve_child_fast(body["model"], body["provider_id"], parent=body["fast"],
                                      caller=sender, profile_id=sender["profile_id"])
    body["effort_explicit"] = data.get("effort") is not None
    body["effort"] = resolve_child_effort(body["model"], body["provider_id"], explicit=data.get("effort"),
                                          parent=overrides.get("effort", sender.get("effort")), caller=sender)
    return body


def _remote_replay_body(previous, command_id, fingerprint, permission_mode):
    """Only a complete canonical reservation can authorize remote recovery.

    Legacy/partial metadata permits querying an existing child, never creating
    one from a newly resolved model or the caller's current inherited settings.
    Tightened or unbound permissions likewise permit readback only.
    """
    from app.core.model_registry import model_values
    from app.core.query_options import decode_provider_model
    from app.core.session_modes import strictest_permission_mode

    identity = {"session_id": _remote_session_id(command_id),
                "command_id": command_id, "fingerprint": fingerprint}
    body = previous["payload"].get("remote_start_body")
    if isinstance(body, dict) and all(body.get(key) == value for key, value in identity.items()):
        choice = body.get("model_choice")
        if isinstance(choice, dict):
            model, provider = choice.get("model"), choice.get("provider_id")
            decoded = decode_provider_model(model) if isinstance(model, str) else None
            # An inherited subscription binding may be a full Claude id (see
            # _inherited_choice); an explicit choice is always an alias. Shape
            # only: the sender's sign-in may have changed since the binding was
            # saved, and the destination checks whether it can run it.
            native = provider is None and isinstance(model, str) and (
                model in model_values() or (body.get("model_inherited") is True and _full_claude_id(model)))
            canonical = native or (decoded is not None and decoded[0] == provider)
            if (canonical and body.get("model") == model and body.get("provider_id") == provider
                    and all(key in body for key in (
                        "title", "prompt", "peer_message_content", "sender_session_id", "sender_label",
                        "depth", "profile_id", "permission_mode", "effort", "context_window", "fast"))):
                saved_mode = body["permission_mode"]
                # A canonical model snapshot is not a lasting permission grant.
                # Preserve the original, but only if current authority permits it.
                if (saved_mode and permission_mode
                        and strictest_permission_mode(saved_mode, permission_mode) == saved_mode):
                    return body, False
    return identity, True


def _remote_text(body, key, limit, *, required=True):
    value = body.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"{key} must be a non-empty string of at most {limit} characters")
    return value


def accept_remote_start(body, from_device, *, readback_only=False):
    """Destination side of a StartSession aimed at this worker (synchronous).

    The caller already applied its permission gates, dedupe and chain budget.
    This worker re-checks everything it owns: the asking device, the agent and
    the project checkout, and makes the chat idempotent on its id.
    """
    from app.core.config import settings
    from app.db import checkouts, database, model_providers, sessions, turns
    from app.db.base import get_db, transaction
    from app.network import control, engine, membership

    ctx = engine.context()
    member = ctx.member(from_device) if ctx else None
    if (ctx is None or from_device == ctx.device_id or member is None
            or member.kind != membership.KIND_WORKER or member.status != membership.STATUS_ACTIVE):
        raise PermissionError("Only active workers of this account may start chats here.")
    session_id = _remote_text(body, "session_id", 64)
    try:
        UUID(session_id)
    except ValueError:
        raise ValueError("session_id must be a UUID") from None
    command_id = _remote_text(body, "command_id", 120)
    if not _COMMAND_RE.fullmatch(command_id) or _remote_session_id(command_id) != session_id:
        raise ValueError("Invalid StartSession request identity")
    fingerprint = _remote_text(body, "fingerprint", 64)

    def receipt(turn, created):
        row = sessions.get_session(session_id) or {}
        return {"session_id": session_id, "turn_id": turn["id"], "created": created,
                "status": "queued" if created else "already_queued",
                "delivery_status": _delivery_status(turn),
                "report_back": bool((turn.get("payload") or {}).get("orchestration_report_device")),
                "assistant_work": bool(row.get("away_mode")),
                "model": row.get("model"), "provider_id": row.get("provider_id")}

    if sessions.get_session(session_id) is not None:
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM turns WHERE session_id=%s AND command_id=%s", (session_id, command_id))
            turn = turns._row(cursor.fetchone())
        if turn is None:
            raise ValueError("A different chat already uses this id; nothing was started.")
        if (turn.get("payload") or {}).get("orchestration_fingerprint") != fingerprint:
            raise ValueError("request_id was already used with different arguments.")
        return receipt(turn, False)
    if readback_only:
        raise ValueError("No existing remote StartSession receipt; the execution binding does not authorize creation. "
                         "Use a new request_id to check current consent; nothing was started.")
    title = _remote_text(body, "title", 160).strip()
    _remote_text(body, "prompt", 20000)  # validate legacy wire field; never trust its frame
    from fluid.tools.hardening import defang_harness_markers
    content = defang_harness_markers(_remote_text(body, "peer_message_content", 8000))
    sender_session = _remote_text(body, "sender_session_id", 200)
    prompt = _peer_prompt(sender_session, content)
    sender_label = _remote_text(body, "sender_label", 400)
    depth = body.get("depth")
    if type(depth) is not int or depth < 1:
        raise ValueError("Invalid peer-chain depth")
    profile_id = _remote_text(body, "profile_id", 200)
    project_v2_id = _remote_text(body, "project_v2_id", 200, required=False)
    model = _remote_text(body, "model", 300, required=False)
    effort = _remote_text(body, "effort", 40, required=False)
    permission_mode = control._valid_permission_mode(body.get("permission_mode"))
    context_window = body.get("context_window")
    if context_window is not None and (type(context_window) is not int or context_window <= 0):
        raise ValueError("Invalid context_window")
    fast = body.get("fast")
    if fast is not None and not isinstance(fast, bool):
        raise ValueError("Invalid fast")
    from app.core.model_speed import normalize_speed, resolve_speed
    speed = body.get("speed")
    if speed is not None and normalize_speed(speed) is None:
        raise ValueError("Invalid speed")
    provider_id = body.get("provider_id") if isinstance(body.get("provider_id"), str) else None
    worker_name = member.name or from_device

    report_back = body.get("report_back") is True
    # Older senders only used report_back for legacy-home work.
    assistant_work = body.get("assistant_work", report_back)
    if type(assistant_work) is not bool:
        raise ValueError("assistant_work must be true or false")
    choice = body.get("model_choice") if isinstance(body.get("model_choice"), dict) else None
    inherited = body.get("model_inherited", False)
    if inherited is not False and inherited is not True:
        raise ValueError("Invalid model_inherited")
    if inherited and choice is None:
        # Senders write the flag and the binding together; legacy packets
        # without the flag keep the old path.
        raise ValueError("An inherited model needs its model_choice binding")

    if database.get_profile(profile_id) is None:
        raise ValueError(f"The agent {profile_id!r} does not exist on this worker; nothing was started.")
    if project_v2_id and not checkouts.has_active_base_checkout(project_v2_id, settings.effective_instance_id):
        raise ValueError("This project is not checked out on this worker; open or clone it here first. "
                         "Nothing was started.")
    if choice is not None:
        # A model the user asked for on the calling worker (#1830): it must run
        # HERE, never quietly on something else, and the inherited settings are
        # mapped against this worker's provider rows.
        from app.core import model_override
        if inherited and (choice.get("model") != model or choice.get("provider_id") != provider_id):
            # The sender writes the same binding in both places (see the
            # inherited branch of the remote-start body).
            raise ValueError("The inherited model binding does not match the request. Nothing was started.")
        if inherited and provider_id is not None and _full_claude_id(model):
            # Replay's rule: a full Claude id travels only as a native binding.
            raise ValueError("An inherited Claude model id cannot name a provider. Nothing was started.")
        try:
            picked = (_inherited_choice(choice.get("model"), runs_here=True) if inherited
                      else model_override.resolve(choice.get("model"), runs_here=True))
        except ValueError as exc:
            raise ValueError(f"{exc} Nothing was started.") from None
        if picked.model != model_override.active_account_model(choice.get("model")):
            # The sender already resolved and authorized this canonical id.
            # A receiver's similar id/display name cannot authorize a substitute.
            raise ValueError(f"The exact model id {choice.get('model')!r} cannot run on this worker. "
                             f"Choose one of: {picked.model}. Nothing was started.")
        provider_id, model = picked.provider_id, picked.model
        if not inherited:
            mapped = model_override.settings_for_model(model, provider_id, effort=effort,
                                                       context_window=context_window, fast=fast)
            effort, context_window, fast = mapped["effort"], mapped["context_window"], mapped["fast"]
    elif provider_id and model_providers.resolve_model_provider(provider_id) is None:
        provider_id = None
    from app.core.model_effort import resolve_child_effort
    effort_explicit = body.get("effort_explicit", False)
    if not isinstance(effort_explicit, bool):
        raise ValueError("Invalid effort_explicit")
    effort = resolve_child_effort(model, provider_id,
                                  explicit=effort if effort_explicit else None, parent=effort)
    from app.core.model_effort import resolve_child_speed
    from app.core.provider_agent import speed_is_fast
    # The sender's tier (an older sender sends only ``fast``: Fast at most),
    # fitted again to what this worker's own row can run.
    parent_speed = (resolve_speed(fast, speed) if fast is not None
                    else normalize_speed(speed) if speed is not None else None)
    speed = resolve_child_speed(model, provider_id, parent=parent_speed, profile_id=profile_id)
    fast = speed_is_fast(speed)
    payload = {
        "orchestration_depth": depth, "orchestration_sender": sender_session,
        "orchestration_fingerprint": fingerprint, "orchestration_remote_origin": from_device,
        "peer_message_content": content,
        "peer_sender_label": f"{sender_label} (on {worker_name})",
        "forwarded_by_device": from_device,
    }
    if choice is not None and not inherited:
        payload["model_override"] = {
            "model": model, "provider_id": provider_id,
            "source": choice.get("source") if choice.get("source") in (
                "named_by_user", "remembered_by_owner", "approved_by_owner") else None,
            "instead_of": choice.get("instead_of") if isinstance(choice.get("instead_of"), str) else None}
    if report_back:
        # The owner's assistant asked: report back to its worker when done.
        payload["orchestration_report_device"] = from_device
    overrides = {key: value for key, value in (("model", model), ("effort", effort),
                                                ("permission_mode", permission_mode)) if value}
    if speed is not None:
        overrides.update(fast=fast, speed=speed)
    checkout = (_start_checkout({"project_v2_id": project_v2_id, "profile_id": profile_id}, session_id,
                                named_project=True) if project_v2_id else None)
    with _UnusedCheckout(checkout) as unused, transaction() as conn:
        sessions.create_session(
            session_id=session_id, title=title, profile_id=profile_id, project_v2_id=project_v2_id,
            is_active=True, provider_id=provider_id,
            derive_provider_from_profile=provider_id is None and choice is None,
            model=model, effort=effort, permission_mode=permission_mode,
            context_window=context_window, fast=fast, speed=speed,
            worktree_path=checkout.path if checkout else None,
            worktree_branch=checkout.branch if checkout else None, _conn=conn)
        if checkout:
            conn.cursor().execute("UPDATE sessions SET branch=%s WHERE id=%s", (checkout.branch, session_id))
            overrides["system_prompt_append"] = _checkout_note(checkout)
            unused.kept = True
        if report_back and assistant_work:
            # Approvals cannot travel back to the assistant's worker, so Away
            # mode applies as is: questions get the recommended option and
            # approvals are deferred (never granted) and listed in the report.
            conn.cursor().execute("UPDATE sessions SET away_mode=TRUE WHERE id=%s", (session_id,))
        turn = turns.enqueue_turn(session_id, "agent_message", prompt=prompt, profile_id=profile_id,
                                  overrides=overrides, payload=payload, command_id=command_id, _conn=conn)
    log.info("StartSession from worker %s created chat %s", from_device, session_id)
    return receipt(turn, True)


async def handle_remote_start_readback(body, from_device):
    """Read-only recovery; an older peer refuses this action instead of creating."""
    from app.db.async_database import run_sync
    return await run_sync(accept_remote_start, body, from_device, readback_only=True)


async def handle_remote_start(body, from_device):
    """``orchestration-start`` control action: make the chat, then wake it."""
    from app.core import turn_scheduler
    from app.db.async_database import run_sync
    result = await run_sync(accept_remote_start, body, from_device)
    if result["created"]:
        turn_scheduler.kick(result["session_id"])
        try:
            from app.core.sync_engine import sync_engine
            from app.network import catalog
            await run_sync(catalog.publish_owned)
            await sync_engine.broadcast_user_session_created("admin", result["session_id"])
        except Exception:
            log.exception("Remote StartSession queued, but publishing the new chat failed")
    from app.network import engine
    ctx = engine.context()
    result["owner_device_id"] = ctx.device_id if ctx else None
    return result


def _recheck(cursor, snapshots, principals):
    """Recheck eligibility using THIS connection. Nested pool checkouts while
    holding the origin lock can deadlock under concurrent fanout. No model
    input can turn an archived/foreign/worker chat into a peer."""
    from app.db.mobile_tool_identity import lock_paired_credential
    # Deterministic device lock order; renewal cannot pass the recheck and then
    # leave a newly started chat with the sender's retired credential.
    for sid in sorted(principals, key=lambda sid: (principals[sid] or {}).get("principal_id", "")):
        lock_paired_credential(cursor, principals[sid])
    for snapshot in snapshots:
        cursor.execute("SELECT * FROM sessions WHERE id=%s", (snapshot["id"],))
        current = cursor.fetchone()
        stored = {**snapshot, "profile_id": snapshot.get("saved_profile_id", snapshot.get("profile_id"))}
        if not _local_top_level(current) or any(
            current.get(key) != stored.get(key) for key in (
                "api_user_id", "instance_id", "owner_device_id", "profile_id",
                "provider_id", "model", "permission_mode", "project_id", "project_v2_id",
            )
        ):
            raise ValueError("Session scope or permissions changed; rediscover the peer.")
        cursor.execute("SELECT * FROM mobile_tool_identity WHERE session_id=%s", (snapshot["id"],))
        identity = cursor.fetchone()
        if (dict(identity) if identity else None) != principals[snapshot["id"]]:
            raise ValueError("Session owner changed; rediscover the peer.")


def _peer_prompt(sender_id, text):
    prompt = format_peer_message(sender_id, text, "same-owner").strip()
    return prompt.replace("another agent in this session", "another top-level session", 1)


_POLICY_WORDS = ("cyber_policy", "content_policy", "policy rejection", "policy violation", "safety policy")
_PEER_REPLY_NOTE = ("No automatic reply or completion notification. Peers can reply with MessageSession "
                    "unless the sender is the pinned Agent, which cannot receive peer messages.")
_QUEUED_NOTE = ("Queued is not delivered. Retry the same request_id to read queued/held/begun/consumed/stopped "
                "status. " + _PEER_REPLY_NOTE)
_HELD_NOTE = ("Held: the chat is not working now, so this progress note rides its next wake. "
              "Do not resend; use alert only if it must act now.")


def _message_kind(data):
    """MessageSession's kind; a missing one (an older caller) is alert."""
    from fluid.context.peer import message_kind
    return message_kind(data.get("kind"))


def _reply_credit(cursor, sender_id, target_id):
    """One reply per durable incoming request, including one still queued while
    the recipient works. Replies never grant another credit. The caller holds
    the sender session lock, so different chains cannot spend the same credit.
    Receipts are the consumption record: a definitely refused remote delivery
    deletes its receipt and returns the credit; an uncertain delivery keeps it.
    """
    cursor.execute(
        "SELECT incoming.id FROM turns incoming WHERE incoming.session_id=%s "
        "AND ((incoming.source='agent_message' AND "
        "COALESCE(CAST(incoming.payload ->> 'continued_turn' AS TEXT), 'false') NOT IN ('true','1')) OR "
        "((incoming.source NOT IN ('user','queue','api') OR "
        "CAST(incoming.payload ->> 'question_answer_human_input' AS TEXT) IN ('false','0')) AND "
        "CAST(incoming.payload ->> 'continued_turn' AS TEXT) IN ('true','1') AND "
        "incoming.payload ->> 'birth_source'='agent_message' AND "
        "CAST(incoming.payload ->> 'orchestration_reply_eligible' AS TEXT) IN ('true','1') AND "
        "incoming.payload ->> 'orchestration_reply_credit'=incoming.id)) "
        "AND incoming.state<>'aborted' AND COALESCE(incoming.stop_reason, '')<>'steered' "
        "AND incoming.payload ->> 'orchestration_sender'=%s "
        "AND incoming.payload ->> 'orchestration_reply_to' IS NULL "
        "AND incoming.payload ->> 'orchestration_reply_receipt' IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM turns reply WHERE reply.session_id IN (%s, %s) "
        "AND (reply.payload ->> 'orchestration_reply_to'=incoming.id OR "
        "reply.payload ->> 'orchestration_reply_receipt'=incoming.id)) "
        "ORDER BY incoming.insert_order DESC, incoming.created_at DESC, incoming.position DESC, incoming.id DESC LIMIT 1",
        (sender_id, target_id, target_id, REMOTE_MESSAGE_PREFIX + target_id))
    row = cursor.fetchone()
    return row["id"] if row else None


def _reserve_remote_message(sender, context, peer, *, session_id, text, root_id, depth,
                            command_id, fingerprint, kind="alert"):
    """Reserve a MessageSession to a chat ``peer`` runs: a settled receipt in
    the caller's chain (dedupe and budget stay here, as for a remote start)
    and the body for the owning worker, which builds and queues the peer row."""
    from app.core.task_registry import task_registry
    from app.db import turns
    from app.db.base import transaction
    principals = {sender["id"]: _principal(sender["id"])}
    body = {"session_id": session_id, "command_id": command_id, "fingerprint": fingerprint,
            "message": defang_harness_markers(text), "sender_session_id": sender["id"],
            "sender_label": str(sender.get("title") or sender["id"])[:400], "depth": depth + 1,
            "kind": kind}
    with transaction() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM sessions WHERE id=%s FOR UPDATE", (sender["id"],))
        _locked_root(cursor, sender, context, root_id)
        cursor.execute("SELECT * FROM turns WHERE parent_turn_id=%s AND command_id=%s",
                       (root_id, command_id))
        previous = turns._row(cursor.fetchone())
        _recheck(cursor, (sender,), principals)
        if previous:
            if previous["payload"].get("orchestration_fingerprint") != fingerprint:
                raise ValueError("request_id was already used with different arguments.")
            if previous["session_id"] != REMOTE_MESSAGE_PREFIX + session_id:
                # Queued here before the chat moved to another worker.
                return {"session_id": previous["session_id"], "turn_id": previous["id"],
                        "status": "already_queued", "delivery_status": _delivery_status(previous),
                        "created": False, "note": "Existing request receipt. " + _QUEUED_NOTE}
            # Re-ask the owning worker: it answers with the message it queued.
            if previous["payload"].get("orchestration_reply_to"):
                body["reply_to"] = previous["payload"]["orchestration_reply_to"]
            return {"remote_message": peer, "receipt_id": previous["id"], "reserved": False, "body": body}
        reply_to = _reply_credit(cursor, sender["id"], session_id)
        cursor.execute("SELECT command_id FROM turns WHERE parent_turn_id=%s AND command_id LIKE 'orchestration:%%' "
                       "AND payload ->> 'orchestration_reply_to' IS NULL "
                       "AND payload ->> 'orchestration_reply_receipt' IS NULL", (root_id,))
        if reply_to is None and len(cursor.fetchall()) >= MAX_ACTIONS:
            raise ValueError(f"Orchestration budget reached ({MAX_ACTIONS} actions / {MAX_STARTS} new sessions per chain); "
                             "ask the user to continue.")
        if context.get("state") == "aborted":
            raise ValueError("A participating session was aborted; the user must continue it first.")
        if task_registry.is_user_stopped(sender["id"]):
            raise ValueError("The user stopped a participating session.")
        receipt_payload = {"orchestration_fingerprint": fingerprint, "remote_device_id": peer["device_id"],
                           "remote_session_id": session_id, **_stand_in(context, root_id)}
        if reply_to:
            receipt_payload["orchestration_reply_to"] = body["reply_to"] = reply_to
        receipt = turns.enqueue_turn(
            REMOTE_MESSAGE_PREFIX + session_id, "agent_message", profile_id=sender["profile_id"],
            command_id=command_id, parent_turn_id=root_id,
            payload=receipt_payload, _conn=conn)
        # Settled at birth: a receipt is accounting, never runnable work.
        cursor.execute("UPDATE turns SET state='completed', started_at=NOW(), ended_at=NOW(), "
                       "stop_reason='remote_message' WHERE id=%s", (receipt["id"],))
    return {"remote_message": peer, "receipt_id": receipt["id"], "reserved": True, "body": body}


async def _message_remote(plan, sender_id, sender_generation):
    """Relay a reserved MessageSession to the worker that runs the chat."""
    from app.core.task_registry import task_registry
    from app.network import control
    peer = plan["remote_message"]
    name = peer["device_name"]
    session_id = plan["body"]["session_id"]

    async def release():
        # Only a reservation this call made, and only when nothing was queued.
        if plan["reserved"]:
            await asyncio.to_thread(_delete_receipt, plan["receipt_id"], REMOTE_MESSAGE_PREFIX)

    if task_registry.stop_invalidated(sender_id, sender_generation):
        await release()
        raise ValueError("The user stopped this session; nothing was sent.")
    try:
        # The message wakes the chat there, on its provider row (#1519).
        await control.refuse_incapable(peer["device_id"], session_id)
        answer = await asyncio.wait_for(
            control.call(peer["device_id"], MESSAGE_ACTION, plan["body"], timeout=REMOTE_TIMEOUT),
            timeout=REMOTE_TIMEOUT)
    except control.ControlRefused as exc:
        await release()
        reason = str(exc)
        if "Unknown control action" in reason:
            reason = "it runs an older release; update it first"
        raise ValueError(f"{name} refused the message: {reason}") from exc
    except (control.MaybeApplied, asyncio.TimeoutError) as exc:
        # A lost response or an overall deadline may follow a successful send.
        raise ValueError(f"{name} delivery is uncertain: {exc} Retry with the same request_id; "
                         "it never queues the message twice.") from exc
    except control.RunnerUnreachable as exc:
        # No route reached the peer. Return this call's reservation/credit;
        # a previous uncertain delivery's receipt must still remain durable.
        await release()
        raise ValueError(f"{name} could not be reached: {exc} No route reached the peer on this attempt.") from exc
    if not isinstance(answer, dict) or answer.get("session_id") != session_id:
        raise ValueError(f"{name} gave an invalid answer; retry with the same request_id.")
    return {"session_id": session_id, "turn_id": answer.get("turn_id"),
            "status": answer.get("status") or "queued",
            "delivery_status": answer.get("delivery_status") or "queued", "created": False,
            "url": "/?session=" + session_id, "worker": {"device_id": peer["device_id"], "name": name},
            "note": f"Relayed to {name}, which runs this chat. " + _QUEUED_NOTE}


def accept_remote_message(body, from_device):
    """Receiving side of a MessageSession relayed from another worker (#2011).

    The sender's worker checked its own chat, the dedupe and the chain budget.
    This worker applies its own peer checks to the receiver (an owner chat,
    not archived, stopped, hidden or delegated) and queues the same attributed
    peer row a local MessageSession queues. Never authoritative user input.
    """
    from app.core import turn_scheduler
    from app.core.task_registry import task_registry
    from app.db import turns
    from app.db.base import transaction
    member = _calling_worker(from_device, "message chats here")
    session_id = _remote_text(body, "session_id", 200)
    command_id = _remote_text(body, "command_id", 120)
    if not _MESSAGE_COMMAND_RE.fullmatch(command_id):
        raise ValueError("Invalid MessageSession request identity")
    fingerprint = _remote_text(body, "fingerprint", 64)
    content = defang_harness_markers(_remote_text(body, "message", 8000).strip())
    sender_session = _remote_text(body, "sender_session_id", 200)
    sender_label = _remote_text(body, "sender_label", 400)
    depth = body.get("depth")
    if type(depth) is not int or depth < 1:
        raise ValueError("Invalid peer-chain depth")
    # An older sender names no kind: alert, so it wakes as it always did.
    kind = _message_kind(body)
    # A retry may read its receipt after Stop; fresh work is refused below.
    target = _target({"id": sender_session}, session_id, allow_stopped=True, owner=_OWNER_CHAT)

    def receipt(turn, created):
        return {"session_id": session_id, "turn_id": turn["id"], "created": created,
                "status": "queued" if created else "already_queued",
                "delivery_status": _delivery_status(turn)}

    target_context = _context(session_id, allow_empty=True)
    terminal = turn_scheduler._turn_terminal_payload(session_id, target_context["id"])
    payload = turn_scheduler._context_payload(target_context)
    # The sender's chain budget stays on its worker: this turn roots its own
    # (hops still count), and like a remotely started chat it cannot fan out.
    payload.pop("orchestration_root", None)
    payload.update(orchestration_depth=depth, orchestration_sender=sender_session,
                   orchestration_fingerprint=fingerprint, orchestration_remote_origin=from_device,
                   peer_message_content=content,
                   peer_sender_label=f"{sender_label} (on {member.name or from_device})",
                   orchestration_message_transport="remote", forwarded_by_device=from_device)
    payload[turn_scheduler.AGENT_MESSAGE_KIND_KEY] = kind
    if body.get("reply_to") is not None:
        payload["orchestration_reply_to"] = _remote_text(body, "reply_to", 200)
    principals = {session_id: _principal(session_id)}
    with transaction() as conn:
        cursor = conn.cursor()
        # Serializes a retry racing the first relay of the same request.
        cursor.execute("SELECT id FROM sessions WHERE id=%s FOR UPDATE", (session_id,))
        cursor.execute("SELECT * FROM turns WHERE session_id=%s AND command_id=%s", (session_id, command_id))
        previous = turns._row(cursor.fetchone())
        if previous:
            if (previous.get("payload") or {}).get("orchestration_fingerprint") != fingerprint:
                raise ValueError("request_id was already used with different arguments.")
            return receipt(previous, False)
        _recheck(cursor, (target,), principals)
        if task_registry.is_user_stopped(session_id):
            raise ValueError("The receiver was stopped by the user; it will not be restarted.")
        if target_context.get("state") == "aborted":
            raise ValueError("A participating session was aborted; the user must continue it first.")
        if any(word in str(terminal.get("errors") or "").casefold() for word in _POLICY_WORDS):
            raise ValueError("The target has a policy rejection; ask the user rather than replaying it.")
        turn = turns.enqueue_turn(
            session_id, "agent_message", prompt=_peer_prompt(sender_session, content),
            profile_id=target["profile_id"], project_id=target.get("project_id"),
            worktree_id=target_context.get("worktree_id") or target.get("worktree_id"),
            overrides=target_context.get("overrides") or {}, payload=payload,
            command_id=command_id, _conn=conn)
    log.info("MessageSession from worker %s queued for chat %s", from_device, session_id)
    return receipt(turn, True)


async def handle_remote_message(body, from_device):
    """``orchestration-message`` control action: queue the peer row, then wake
    the receiver exactly as a local MessageSession does."""
    from app.core import turn_scheduler
    from app.core.task_registry import task_registry
    from app.db import turns
    from app.db.async_database import run_sync
    target_id = _remote_text(body, "session_id", 200)
    generation = task_registry.stop_generation(target_id)
    async with turn_scheduler.message_resume_lock(target_id):
        result = await run_sync(accept_remote_message, body, from_device)
        if result["created"]:
            if task_registry.stop_invalidated(target_id, generation):
                await run_sync(turns.remove_queued_turn, result["turn_id"])
                raise ValueError("The receiver was stopped by the user; queued work was cancelled.")
            if result["turn_id"] in await _wake_peer(target_id):
                result["delivery_status"] = "held"
    return result


async def _wake_peer(session_id):
    """A peer row was queued: steer it in at the next boundary or wake the chat.

    A progress note for a chat with no live turn is held instead (#960);
    returns the ids of the rows held."""
    from app.core import turn_scheduler
    from app.core.session_runtime import try_steer_pending
    from app.db import turns
    await try_steer_pending(session_id)
    held = await turn_scheduler.hold_queued_progress(session_id)
    if not held or await asyncio.to_thread(turns.pop_ready, session_id) is not None:
        turn_scheduler.note_wake_pending(session_id)
        turn_scheduler.kick(session_id)
    try:
        from app.api.chat_ws_handler import _v2_queue_view, _v2_peer_queue_view
        from app.core.sync_engine import sync_engine
        queue = await asyncio.to_thread(_v2_queue_view, session_id)
        peers = await asyncio.to_thread(_v2_peer_queue_view, session_id)
        await sync_engine.broadcast_queue_updated(session_id, queue, pending_peer_messages=peers)
    except Exception:
        log.exception("Peer message queued, but queue broadcast failed")
    return held


def _start_checkout(sender, new_id, *, named_project=False):
    """The new chat's own worktree and branch, or None when the caller has none.

    A chat bound to a branch never hands that branch to the chat it starts:
    another chat in the same folder could switch it mid-turn. The new chat gets
    a ``chore/chat-<id>`` worktree forked from the caller's committed HEAD, as
    a Task worker does, whatever its tool surface; the ``chore/`` name is one
    an origin restricted to fix/, feat/ and chore/ branches accepts. A caller
    in the project's main checkout (no branch) keeps sharing it, as before.
    """
    if not named_project and not (sender.get("branch") or sender.get("worktree_branch")):
        return None
    from app.core.worker_checkout import WorkerCheckoutError, chat_branch, prepare_worker_checkout
    try:
        checkout = prepare_worker_checkout(sender, new_id, sender.get("profile_id"),
                                           share_read_only=False, branch=chat_branch(new_id))
    except WorkerCheckoutError as exc:
        raise ValueError(f"Could not give the new chat its own checkout: {exc} "
                         "Nothing was started.") from exc
    if checkout is None and not named_project:
        raise ValueError("This chat's branch has no Git checkout on this worker, so the new chat "
                         "cannot get its own branch. Nothing was started.")
    return checkout


class _UnusedCheckout:
    """A checkout made for a start before the chain lock, removed again unless
    the start that made it committed (an error, a refusal or a duplicate
    request all leave it unused)."""

    def __init__(self, checkout):
        self.checkout = checkout
        self.kept = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.checkout is not None and (exc_type is not None or not self.kept):
            from app.core.worker_checkout import discard_unused_worker_checkout
            try:
                discard_unused_worker_checkout(self.checkout)
            except Exception:  # noqa: BLE001 — keep the original outcome
                log.warning("Could not reclaim the unused checkout %s", self.checkout.path, exc_info=True)
        return False


_CHECKOUT_NOTE_RE = re.compile(r"# Your checkout\nThis chat runs in its own checkout [^\n]*\n?")


def _checkout_note(checkout):
    """What the new chat is told about its checkout on its first turn."""
    return ("# Your checkout\n"
            f"This chat runs in its own checkout {checkout.path} on branch "
            f"'{checkout.branch}', forked from commit {checkout.base_commit} of the chat that "
            f"started it (branch '{checkout.parent_branch}'). Uncommitted changes there were not "
            "copied. Work and commit here; you may rename or switch this checkout's own branch "
            "(push only fix/, feat/ or chore/ names). Never check out, switch, rename or remove "
            "a branch or worktree of another chat's checkout: the app refuses it.")


def _started_chat_run(sender, overrides, *, plan=None, payload=None, explicit_effort=None,
                      runtime_model=None):
    """The new chat's provider, model, effort and speed, inherited from
    ``sender`` unless ``plan`` names a model; returns ``(run, first_turn_overrides)``.

    Called before the chain transaction: the effort and speed picks and the
    device id read on their own pooled connections, which must not be checked
    out while that transaction holds one.
    """
    from app.core.provider_agent import _caller_speed, speed_is_fast
    run = {"provider_id": sender.get("provider_id"),
           "model": overrides.get("model") or sender.get("model"),
           "effort": overrides.get("effort", sender.get("effort")),
           "context_window": sender.get("context_window")}
    parent_speed = _caller_speed(sender)
    run["fast"] = speed_is_fast(parent_speed)
    if not run["model"] and runtime_model:
        from app.core.query_options import decode_provider_model
        decoded = decode_provider_model(runtime_model)
        run.update(model=runtime_model, provider_id=decoded[0] if decoded else None)
    parent_effort = run["effort"]
    if plan:
        # A model the user asked for (#1830): its provider, and only
        # the inherited settings that still apply to it.
        from app.core import model_override
        mapped = model_override.settings_for_model(
            plan["model"], plan["provider_id"], effort=run["effort"],
            context_window=run["context_window"], fast=run["fast"])
        run.update(provider_id=plan["provider_id"], model=plan["model"], **mapped)
        overrides = _start_overrides(overrides, plan, mapped)
        payload["model_override"] = _override_record(plan)
    from app.core.model_effort import resolve_child_effort, resolve_child_speed
    run["effort"] = resolve_child_effort(run["model"], run["provider_id"],
                                         explicit=explicit_effort, parent=parent_effort, caller=sender)
    # The owner's pick for the new chat's model, else the caller's tier as it
    # stands now, fitted to what the new chat's row can run.
    run["speed"] = resolve_child_speed(run["model"], run["provider_id"], parent=parent_speed,
                                       caller=sender, profile_id=sender["profile_id"])
    run["fast"] = speed_is_fast(run["speed"])
    # The new chat runs where its own row binds it, never in a cwd
    # copied from the caller's turn.
    overrides = {**{k: v for k, v in overrides.items() if k not in ("fast", "speed", "cwd")},
                 "effort": run["effort"]}
    if run["speed"] is not None:
        overrides.update(fast=run["fast"], speed=run["speed"])
    # create_session stamps the row with this worker's device id; a worker in
    # no network reads that from the database on every call.
    try:
        from app.network import runners
        run["self_device_id"] = runners.self_device_id()
    except Exception:  # noqa: BLE001 — stamping is best-effort; NULL means "this worker"
        run["self_device_id"] = None
    return run, overrides


def _create_started_chat(conn, sender, *, new_id, title, run, overrides, started_mode, for_owner, checkout,
                         principal, workspace, mode, note=None):
    """The new chat's row with ``run`` (:func:`_started_chat_run`), inheriting
    ``sender``'s agent and permission binding.

    Runs in the caller's transaction; returns ``(row, first_turn_overrides)``.
    """
    from app.db import mobile_tool_identity, sessions
    cursor = conn.cursor()
    workspace = dict(workspace)
    if checkout is not None:
        workspace.update(project_v2_id=checkout.project_v2_id, worktree_id=None,
                         worktree_branch=checkout.branch, worktree_path=checkout.path)
    if note:
        # A caller that was itself started in a checkout carries that note on
        # its overrides; it describes the caller's folder, not this chat's.
        append = _CHECKOUT_NOTE_RE.sub("", overrides.get("system_prompt_append") or "").strip()
        overrides["system_prompt_append"] = f"{append}\n\n{note}" if append else note
    target = sessions.create_session(
        session_id=new_id, title=title, profile_id=sender["profile_id"],
        api_user_id=sender.get("api_user_id"), is_active=True,
        provider_id=run["provider_id"], derive_provider_from_profile=False,
        model=run["model"], effort=run["effort"],
        # As for a Task worker: what the owner started keeps the owner's mode,
        # and a key's own messages to it start on Ask.
        permission_mode="default" if for_owner and sender.get("api_user_id") else started_mode,
        owner_permission_mode=started_mode if for_owner else None,
        context_window=run["context_window"], fast=run["fast"], speed=run["speed"],
        mode=mode, _conn=conn, _self_device_id=run["self_device_id"], **workspace,
    )
    if checkout is not None:
        cursor.execute("UPDATE sessions SET branch=%s WHERE id=%s", (checkout.branch, new_id))
    if "workspace_project_ids" in overrides:
        # The first turn copies the caller's folder list, and a copied
        # list runs as the chat's STORED one (#1852): store the
        # caller's current folders on the new chat so it keeps them.
        from app.core.workspace_folders import normalize_workspace_project_ids
        try:
            inherited = normalize_workspace_project_ids(sender.get("workspace_project_ids"))
        except ValueError:
            inherited = []
        # The new chat's own project is its primary, never an extra
        # folder (as ``PUT /workspace-folders`` saves it).
        own = {target.get("project_id"), target.get("project_v2_id")} - {None}
        inherited = [item for item in inherited if item not in own]
        cursor.execute("UPDATE sessions SET workspace_project_ids=%s WHERE id=%s",
                       (json.dumps(inherited), new_id))
    mobile_tool_identity.bind(new_id, principal, new=True, conn=conn)
    # A sender with only a label (a worker, or a chat run here after a
    # handoff) passes that on (#1877); a recorded sender's was stamped.
    mobile_tool_identity.inherit_label(new_id, sender["id"], conn)
    return target, overrides


def _queue(sender_id, data, action, placement=None, model_plan=None, discovered_peer=None,
           runtime_model=None):
    """``placement`` is :func:`_project_placement`'s answer for a StartSession
    that named a project (the owner's assistant only). ``model_plan`` is
    :func:`_confirm_start_model`'s scoped answer when the call passed ``model``;
    an unchanged plan keeps the inherited settings but still binds the check
    to the caller's input."""
    from app.db import sessions, turns
    from app.db.base import transaction
    from app.core import turn_scheduler
    from app.core.task_registry import task_registry

    sender = _caller(sender_id)
    context = _context(sender_id)
    if ((context.get("payload") or {}).get("_assistant_proactive") is not None
            or (context.get("overrides") or {}).get("_assistant_proactive") is not None):
        raise PermissionError("Background observation cannot start or message sessions.")
    from app.core import orchestration_limits
    orchestration_limits.assert_can_start(sender_id)  # The owner's daily spending limit.
    command_id, fingerprint = _request_identity(sender_id, data, action)
    text = _text(data, "prompt" if action == "start" else "message", 8000)
    # Human input starts a fresh budget; all automated descendants share it.
    ancestry = context.get("payload") or {}
    from app.db.base import get_db
    with get_db() as conn:
        root_id = _chain_root(conn.cursor(), sender, context)
    # The depth is recorded for tracing only: the owner decided chains have no
    # hop limit (guardrails such as Stop, settle and the action and start
    # budgets are theirs to use).
    depth = int(ancestry.get("orchestration_depth") or 0)
    # A chain begun by another worker's StartSession has its budget over there;
    # it may message local peers but never fan out into more chats.
    remote_origin = ancestry.get("orchestration_remote_origin")
    if action == "start" and remote_origin:
        raise ValueError("This chat was started from another worker and cannot start more chats; "
                         "ask the user to continue.")
    if action != "start" and data.get("worker") is not None:
        raise ValueError("worker applies only to StartSession.")
    if action != "start" and data.get("project") is not None:
        raise ValueError("project applies only to StartSession.")
    if action != "start" and data.get("model") is not None:
        raise ValueError("model applies only to StartSession.")
    if action == "start" and data.get("model") is not None and not isinstance(model_plan, dict):
        raise ValueError("model was not checked; nothing was started.")
    plan = model_plan if model_plan and not model_plan.get("unchanged") else None
    if placement is None and data.get("project") is not None:
        raise ValueError("project is available only in the owner's own chats; omit it.")
    if placement is not None:
        remote = placement["remote"]
    else:
        remote = _remote_worker(data.get("worker")) if action == "start" else None
        from app.core.session_modes import runtime_session_mode
        if (remote is not None
                and not (sender.get("project_id") or sender.get("project_v2_id"))
                and runtime_session_mode(sender) == "chat"):
            # The other worker would make a code session with a shell and no
            # project; same rule as a code-capable Task from a ceiling chat.
            # The owner's own no-project chat already is one (#641).
            raise ValueError("StartSession on another worker from a chat must name a registered project. "
                             "Pass project= too (or omit worker); nothing was started.")
    # Chats the owner's assistant starts report back to it and route their
    # approvals to its conversation; every other caller is unchanged.
    assistant = action == "start" and is_owner_session(sender)
    project_v2_id = placement["project"]["id"] if placement is not None else None
    # A start for one of the agent's tasks (#2261 T5): checked here, counted
    # and set to Ask in the chat's own transaction (task_handoff.bind).
    handoff_task = None
    if action == "start" and data.get("task_id") is not None:
        from app.core import task_handoff
        handoff_task = task_handoff.check_start(sender_id, data["task_id"], project_v2_id, remote is not None)
    if remote is not None:
        from app.core.mobile_tool_identity import owner_principal
        # A tool identity is a credential of THIS install and cannot travel; the
        # destination runs the chat as its owner, so only owner chats may ask.
        # The owner's own paired phone or browser is the owner (#2218).
        if sender.get("api_user_id") or not owner_principal(_principal(sender_id)):
            raise PermissionError("Only the owner's chats can start chats on another worker.")
        from app.core.runner_capabilities import START_SESSION_PERMISSIONS_VERSION
        capability = (remote.get("capabilities") or {}).get("start_session_permissions", 0)
        if assistant and (
                type(capability) is not int or capability < START_SESSION_PERMISSIONS_VERSION):
            raise ValueError(f"{remote['device_name']} cannot separate report-back from assistant permissions; "
                             "update that worker before retrying. Nothing was started.")
    if action != "start":
        target_id = _text(data, "session_id", 200)
        peer = _remote_peer(sender, target_id)
        if (peer is None and discovered_peer is not None
                and sessions.get_session(data["session_id"]) is None):
            # Revalidate the caller and membership after the network lookup.
            if _owner(sender) != _OWNER_CHAT:
                raise PermissionError("Only the owner's chats can message chats on another worker.")
            peer = _peer_worker(discovered_peer["device_id"], data["session_id"])
        if peer is not None:
            _check_peer_id(target_id)
            return _reserve_remote_message(
                sender, context, peer, session_id=_text(data, "session_id", 200), text=text,
                root_id=root_id, depth=depth, command_id=command_id, fingerprint=fingerprint,
                kind=_message_kind(data))
    target = sender if action == "start" else _target(sender, _text(data, "session_id", 200), allow_stopped=True)
    target_context = context if action == "start" else _context(target["id"], allow_empty=True)
    principals = {sid: _principal(sid) for sid in {sender_id, target["id"]}}
    if model_plan and model_plan.get("scope") != _start_model_scope(
            sender, context, data, principals[sender_id], runtime_model, root_id=root_id):
        raise ValueError("Model consent context changed; retry from the current owner request.")
    # Never retry a rejected peer's work by waking it through a different tool.
    terminal = turn_scheduler._turn_terminal_payload(target["id"], target_context["id"])
    errors = str(terminal.get("errors") or "").casefold()
    asked = (api_user_scope.message_asked if action == "start" else api_user_scope.peer_stamp)(
        target["id"], sender_id)
    # In a key's chat the message goes on with settings of its own requester.
    inherited, agent = target_context, None
    if action != "start" and target.get("api_user_id") and target_context["id"]:
        inherited, _ = turn_scheduler.requester_context(
            target["id"], asked.get(api_user_scope.OWNER_ASKED_KEY) is True, target_context)
        agent = inherited.get("profile_id")
    refusal = None
    if action != "start":
        refusal = api_user_scope.message_refusal(target["id"], sender_id, lambda: agent)
    elif target.get("api_user_id") and not asked:
        refusal = api_user_scope.worker_refusal(target["api_user_id"], target["profile_id"])
    if refusal:
        raise PermissionError(refusal)
    payload = turn_scheduler._context_payload(inherited)
    # Keep transport attribution from the RECEIVER, never the sender.
    payload.update(orchestration_root=root_id, orchestration_depth=depth + 1,
                   orchestration_sender=sender_id, orchestration_fingerprint=fingerprint,
                   peer_message_content=defang_harness_markers(text),
                   peer_sender_label=sender.get("title") or sender_id)
    if action == "message":
        from app.core.turn_scheduler import AGENT_MESSAGE_KIND_KEY
        payload["orchestration_message_transport"] = "local"
        payload[AGENT_MESSAGE_KIND_KEY] = _message_kind(data)
    if remote_origin:
        payload["orchestration_remote_origin"] = remote_origin
    if target.get("api_user_id"):
        payload["api_user_id"] = target["api_user_id"]
    payload.update(asked)
    prompt = _peer_prompt(sender_id, defang_harness_markers(text))
    overrides = inherited.get("overrides") or {}
    # Read before the chain lock below: it may look up the sender's agent.
    for_owner = payload.get(api_user_scope.OWNER_ASKED_KEY) is True
    started_mode = _started_permission_mode(sender, overrides, for_owner=for_owner) if action == "start" else None
    if handoff_task is not None:
        started_mode = task_handoff.ASK
        overrides = {key: value for key, value in overrides.items() if key != "permission_mode"}
    # The new chat's own checkout is made before the chain lock below: Git
    # work and its nested connections must not run under that lock.
    new_id = str(uuid4()) if action == "start" else None
    checkout_parent = sender
    if placement is not None:
        checkout_parent = {"project_v2_id": project_v2_id}
    checkout = None
    run = None
    if action == "start" and remote is None:
        # Its effort and speed picks read on their own connections, so they
        # are made here and not under the chain lock either (before the
        # checkout, which only the block below cleans up).
        run, overrides = _started_chat_run(sender, overrides, plan=plan, payload=payload,
                                           explicit_effort=data.get("effort"),
                                           runtime_model=runtime_model)
        checkout = (_start_checkout(checkout_parent, new_id, named_project=True)
                    if placement is not None else _start_checkout(checkout_parent, new_id))
    with _UnusedCheckout(checkout) as unused, transaction() as conn:
        cursor = conn.cursor()
        # Lock both session rows in a stable order before the chain root:
        # enqueue_turn locks the recipient too, so sender-first would deadlock
        # simultaneous X->Y / Y->X replies. This also serializes reply credits.
        # This path enqueues turns only: it never appends or locks runs/counters.
        for sid in sorted({sender_id, target["id"]}):
            cursor.execute("SELECT id FROM sessions WHERE id=%s FOR UPDATE", (sid,))
        _locked_root(cursor, sender, context, root_id)
        previous = _request_receipt(cursor, root_id, command_id, fingerprint)
        _recheck(cursor, (sender, target), principals)
        if model_plan:
            # Re-read on the locked connection, not a nested pool checkout.
            # A new owner turn or an in-place human wake invalidates the answer.
            current_context = _context(sender_id, _conn=conn)
            if model_plan.get("scope") != _start_model_scope(
                    sender, current_context, data, principals[sender_id], runtime_model,
                    root_id=_chain_root(cursor, sender, current_context)):
                raise ValueError("Model consent context changed; retry from the current owner request.")
            if model_plan.get("receipt_id") and (
                    not previous or previous["id"] != model_plan["receipt_id"]):
                raise ValueError("Model replay receipt no longer exists; retry to check consent again.")
        if previous:
            made_remotely = previous["session_id"].startswith(REMOTE_RECEIPT_PREFIX)
            if made_remotely and (remote is None or remote["device_id"] != previous["payload"].get("remote_device_id")):
                # An automatic worker pick may differ on retry; the chat stays
                # where the first request made it.
                device = previous["payload"].get("remote_device_id")
                remote = {"device_id": device, "device_name": _device_name(device)}
            if remote is not None and made_remotely:
                # Replay the original binding or ask only for existing state.
                # Never rebuild an authorized execution from today's inheritance.
                body, readback_only = _remote_replay_body(previous, command_id, fingerprint, started_mode)
                return {"remote": remote, "receipt_id": previous["id"], "reserved": False,
                        "readback_only": readback_only, "body": body}
            return {"session_id": previous["session_id"], "turn_id": previous["id"],
                    "status": "already_queued", "delivery_status": _delivery_status(previous),
                    "created": False,
                    "note": "Existing request receipt. No automatic reply; retry the same request_id to read delivery status."}
        reply_to = _reply_credit(cursor, sender_id, target["id"]) if action == "message" else None
        if reply_to:
            payload["orchestration_reply_to"] = reply_to
        cursor.execute("SELECT command_id FROM turns WHERE parent_turn_id=%s AND command_id LIKE 'orchestration:%%' "
                       "AND payload ->> 'orchestration_reply_to' IS NULL "
                       "AND payload ->> 'orchestration_reply_receipt' IS NULL", (root_id,))
        commands = [row["command_id"] for row in cursor.fetchall()]
        if ((reply_to is None and len(commands) >= MAX_ACTIONS)
                or (action == "start" and sum(c.startswith("orchestration:start:") for c in commands) >= MAX_STARTS)):
            raise ValueError(f"Orchestration budget reached ({MAX_ACTIONS} actions / {MAX_STARTS} new sessions per chain); ask the user to continue.")
        # A receipt may be read after Stop, but fresh work must still fail closed.
        if context.get("state") == "aborted" or target_context.get("state") == "aborted":
            raise ValueError("A participating session was aborted; the user must continue it first.")
        if any(word in errors for word in _POLICY_WORDS):
            raise ValueError("The target has a policy rejection; ask the user rather than replaying it.")
        if task_registry.is_user_stopped(sender_id) or task_registry.is_user_stopped(target["id"]):
            raise ValueError("The user stopped a participating session.")
        if remote is not None:
            body = _remote_body(sender, data, overrides, payload, prompt, command_id, fingerprint,
                                project_v2_id=project_v2_id, assistant=assistant, model_plan=plan,
                                permission_mode=started_mode, runtime_model=runtime_model)
            receipt_payload = {"orchestration_fingerprint": fingerprint, "remote_device_id": remote["device_id"],
                               "remote_session_id": body["session_id"], "remote_start_body": body,
                               **_stand_in(context, root_id)}
            if plan:
                receipt_payload["model_override"] = _override_record(plan)
            if assistant:
                # Where that chat's report is delivered, and the chain it belongs to.
                receipt_payload.update(report_to=sender_id, orchestration_depth=depth + 1)
            receipt = turns.enqueue_turn(
                REMOTE_RECEIPT_PREFIX + body["session_id"], "agent_message",
                profile_id=sender["profile_id"], command_id=command_id, parent_turn_id=root_id,
                payload=receipt_payload, _conn=conn)
            # Settled at birth: a receipt is accounting, never runnable work.
            cursor.execute("UPDATE turns SET state='completed', started_at=NOW(), ended_at=NOW(), "
                           "stop_reason='remote_start' WHERE id=%s", (receipt["id"],))
            return {"remote": remote, "receipt_id": receipt["id"], "reserved": True, "body": body}
        if action == "start":
            # A named project runs in that project's checkout here, never in
            # the caller's workspace.
            workspace = {} if placement is not None else {
                "project_id": sender.get("project_id"), "project_v2_id": sender.get("project_v2_id"),
                "worktree_id": sender.get("worktree_id"), "worktree_branch": sender.get("worktree_branch"),
                "worktree_path": sender.get("worktree_path")}
            if placement is not None:
                workspace["project_v2_id"] = project_v2_id
            target, overrides = _create_started_chat(
                conn, sender, new_id=new_id, title=_text(data, "title", 160), run=run,
                overrides=overrides, started_mode=started_mode, for_owner=for_owner, checkout=checkout,
                principal=principals[sender_id], workspace=workspace,
                mode=None if placement is not None else sender.get("mode"),
                note=_checkout_note(checkout) if checkout is not None else None)
            if handoff_task is not None:
                note = task_handoff.handoff_note(handoff_task)
                append = (overrides.get("system_prompt_append") or "").strip()
                overrides["system_prompt_append"] = f"{append}\n\n{note}" if append else note
            if checkout is not None:
                unused.kept = True
        turn = turns.enqueue_turn(
            target["id"], "agent_message", prompt=prompt,
            profile_id=agent or target["profile_id"], project_id=target.get("project_id"),
            worktree_id=None if placement is not None or checkout is not None else (
                target_context.get("worktree_id") or target.get("worktree_id")),
            overrides=overrides, payload={**payload, **_stand_in(context, root_id)}, command_id=command_id,
            parent_turn_id=root_id, _conn=conn,
        )
        if handoff_task is not None:
            # Refused (a spent count or budget, a task ended meanwhile): the
            # chat, its turn and the receipt roll back with it.
            task_handoff.bind(conn, session_id=target["id"], task_id=handoff_task["id"],
                              project_id=project_v2_id, action_id=None, start_turn_id=turn["id"])
    result = {"session_id": target["id"], "turn_id": turn["id"], "status": "queued",
              "delivery_status": "queued", "created": action == "start", "url": "/?session=" + target["id"],
              "note": _QUEUED_NOTE}
    if action == "start":
        result.update(_model_receipt(target, plan))
        if checkout is not None:
            result["checkout"] = {"path": checkout.path, "branch": checkout.branch,
                                  "base_commit": checkout.base_commit}
            result["note"] += (" It runs in its own checkout on branch " + checkout.branch
                               + ", forked from your committed HEAD; your uncommitted changes were "
                               "not copied, and it cannot switch your branch.")
        elif placement is None and sender.get("project_v2_id"):
            result["note"] += (" It shares this project's main checkout with you; "
                               "coordinate file ownership.")
    if assistant:
        project = placement["project"] if placement is not None else None
        result["note"] = (
            ("Runs in " + (project.get("name") or project["id"]) + " on this worker. " if project else "")
            + result["note"].replace(
                _PEER_REPLY_NOTE,
                "It reports back to you automatically when it finishes or fails; do not ask it to use "
                "MessageSession. Its questions get the recommended option; approvals it needs appear "
                "to the owner in this conversation."))
        if project:
            result["project"] = {"id": project["id"], "name": project.get("name")}
    return result


def _model_receipt(row, plan, *, model=None, provider_id=None):
    """The provider and model a started chat actually runs on, for the receipt."""
    from app.core import model_override
    model = model or (row or {}).get("model")
    provider_id = provider_id if row is None else (row or {}).get("provider_id")
    out = {"model": model, "provider": {"id": provider_id, "name": model_override.provider_label(provider_id)}}
    if plan:
        out["model_override"] = {"source": plan.get("source"), "instead_of": plan.get("baseline"),
                                 **{key: plan[key] for key in ("memory_id", "accepted") if plan.get(key)}}
    return out


def _device_name(device_id):
    try:
        from app.network import runners
        for row in runners.directory()["runners"]:
            if row["device_id"] == device_id:
                return row["device_name"]
    except Exception:  # noqa: BLE001 — a label only
        log.debug("worker name lookup failed for %s", device_id, exc_info=True)
    return device_id


async def _start_remote(plan, sender_id, sender_generation):
    """Ask the chosen worker to make the chat ``_queue`` reserved a receipt for."""
    from app.core.task_registry import task_registry
    from app.network import control
    remote = plan["remote"]
    name = remote["device_name"]

    async def release():
        # Only a request this call reserved, and only when nothing was made, is
        # given back; a retry of the same request_id stays safe either way.
        if plan["reserved"]:
            await asyncio.to_thread(_delete_receipt, plan["receipt_id"])

    if task_registry.stop_invalidated(sender_id, sender_generation):
        await release()
        raise ValueError("The user stopped this session; nothing was started.")
    if not plan.get("readback_only"):
        # A capability-gated provider row cannot run there (#1519).
        from app.core import provider_capability
        refusal = await asyncio.to_thread(
            provider_capability.picks_refusal, remote["device_id"],
            [plan["body"].get("provider_id")], [plan["body"].get("model")],
            profile_id=plan["body"].get("profile_id"))
        if refusal:
            await release()
            raise ValueError(f"{refusal} Nothing was started; pick another worker or provider.")
    try:
        action = REMOTE_READBACK_ACTION if plan.get("readback_only") else REMOTE_ACTION
        answer = await control.call(remote["device_id"], action, plan["body"], timeout=REMOTE_TIMEOUT)
    except control.ControlRefused as exc:
        await release()
        reason = str(exc)
        if "Unknown control action" in reason:
            reason = "it runs an older release; update it first"
        raise ValueError(f"{name} refused the new chat: {reason}") from exc
    except control.RunnerUnreachable as exc:
        # maybe-applied: it may exist; keep the receipt so a retry with the same
        # request_id reads it back instead of making a second chat.
        raise ValueError(f"{name} could not be reached: {exc} Retry with the same request_id; "
                         "it never makes a second chat.") from exc
    if (not isinstance(answer, dict) or answer.get("session_id") != plan["body"]["session_id"]
            or (plan.get("readback_only") and answer.get("created") is not False)):
        raise ValueError(f"{name} gave an invalid answer; retry with the same request_id.")
    owner = answer.get("owner_device_id") or remote["device_id"]
    await asyncio.to_thread(_link_remote_chat, sender_id, answer["session_id"], owner, plan["body"].get("title"))
    result = {"session_id": answer["session_id"], "turn_id": answer.get("turn_id"),
              "status": answer.get("status") or "queued",
              "delivery_status": answer.get("delivery_status") or "queued",
              "created": bool(answer.get("created")),
              "worker": {"device_id": owner, "name": name},
              "url": "/?session=" + answer["session_id"],
              "note": (f"Runs on {name}, in this project's checkout there (not your worktree), with no "
                       "vault grants. Queued is not delivered; retry the same request_id to read "
                       "its status. It cannot start further chats; the user sees it "
                       "in the sidebar once the worker publishes it.")}
    # What the destination actually made it on; an older release does not
    # say, so the request's own model stands in.
    choice = None if plan["body"].get("model_inherited") else plan["body"].get("model_choice")
    result.update(_model_receipt(
        None, {"source": choice.get("source"), "baseline": choice.get("instead_of")} if choice else None,
        model=answer.get("model") or plan["body"].get("model"),
        provider_id=answer.get("provider_id") if "model" in answer else plan["body"].get("provider_id")))
    if plan["body"].get("report_back", answer.get("report_back")):
        if answer.get("report_back"):
            result["note"] = (f"Runs on {name}, in the project's checkout there, with no Vault "
                              "grants. It reports back to you automatically when it finishes or fails.")
            if answer.get("assistant_work", plan["body"].get("assistant_work", True)):
                result["note"] += (" It runs in Away mode there: questions get the recommended option and "
                                   "approvals are held back for the owner and listed in its report.")
            else:
                result["note"] += " It keeps its permission binding; report-back does not enable Away mode."
        else:
            result["note"] += (f" {name} runs an older release, so this chat will not report back on "
                               "its own; tell the owner to check it there.")
    return result


def _link_remote_chat(sender_id, session_id, device_id, title):
    """Count a chat made on another worker against the owner's spending limit
    when a coordination chat (or one of its jobs) asked for it. Never raises."""
    try:
        from app.core.owner_services import link_remote_job
        link_remote_job(sender_id, session_id, device_id, "chat", title)
    except Exception:  # noqa: BLE001 — the chat exists either way
        log.warning("Could not link remote chat %s to the assistant's limits", session_id, exc_info=True)


def _delete_receipt(receipt_id, prefix=REMOTE_RECEIPT_PREFIX):
    from app.db.base import get_db
    with get_db() as conn:
        conn.cursor().execute("DELETE FROM turns WHERE id=%s AND session_id LIKE %s",
                              (receipt_id, prefix + "%"))


# ---------------------------------------------------------------------------
# Report-back: a chat the owner's assistant started tells the assistant when
# it comes to rest, through the same wake path Task completions use.
# ---------------------------------------------------------------------------

def _origin_turn(session_id, settled):
    """The turn that began the work ``settled`` finished (itself, or the most
    recent user/queue/peer turn before a continuation)."""
    from app.db import turns
    from app.db.base import get_db
    if turns.logical_source(settled) in _ORIGIN_SOURCES:
        return settled
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM turns WHERE session_id=%s AND "
                       "(source IN ('user','queue','api','agent_message') OR "
                       "(source NOT IN ('user','queue','api') AND "
                       "CAST(payload ->> 'continued_turn' AS TEXT) IN ('true','1') AND "
                       "payload ->> 'birth_source' IN ('user','queue','api','agent_message'))) "
                       "AND state IN ('completed','aborted') "
                       "AND COALESCE(stop_reason, '') NOT IN ('steered', 'held_progress') "
                       "AND position <= %s "
                       "ORDER BY position DESC LIMIT 1", (session_id, settled.get("position") or 0))
        return turns._row(cursor.fetchone())


# On a settled turn's payload, once its report was handed over: the turn's own
# id, so a payload copied to another turn claims nothing.
REPORT_SENT_KEY = "report_sent"


def note_report_sent(turn_id, conn=None):
    """Record on ``turn_id`` that its report was handed over. Blocking."""
    from contextlib import nullcontext
    from app.db import turns
    from app.db.base import transaction
    with (nullcontext(conn) if conn is not None else transaction()) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM turns WHERE id=%s FOR UPDATE", (turn_id,))
        row = turns._row(cursor.fetchone())
        if row:
            cursor.execute("UPDATE turns SET payload=%s WHERE id=%s",
                           (json.dumps({**(row.get("payload") or {}), REPORT_SENT_KEY: turn_id}), turn_id))


def _reported_turns(session_id, home=None):
    """The turns of ``session_id`` whose report was handed over. Blocking.

    ``home``: the starter here. Its admission receipt is written with the wake,
    so it also covers a stop between that and :func:`note_report_sent`."""
    from app.db.base import get_db
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id, payload ->> 'report_sent' AS sent FROM turns "
                       "WHERE session_id=%s AND state='completed'", (session_id,))
        rows = [dict(row) for row in cursor.fetchall()]
        receipts = {}
        if home:
            cursor.execute("SELECT id, payload FROM pending_interactions WHERE session_id=%s AND kind=%s",
                           (home, REPORT_RECEIPT_KIND))
            receipts = {row["id"]: row["payload"] for row in cursor.fetchall()}
    # A deferral has a receipt too, but the starter never got that report.
    taken = {key for key, payload in receipts.items() if _DEFERRED_REPORT not in str(payload)}
    return {row["id"] for row in rows if row["sent"] == row["id"] or report_event_id(
        home, {"task_id": session_id, "agent_message_turn_id": row["id"]}) in taken}


def _turn_report(session_id, turn_id, outcome, origin_id, *, bound=True, reported=()):
    """``(status, report text, needs-owner items)`` for one settled turn.

    Needs-owner items are approvals deferred since ``origin_id`` began.
    A wake's report includes what the turns before it closed with, back to the
    last of ``reported`` (the turns whose report the reader already has)."""
    from app.core import provider_agent
    from app.core.away_mode import DECISION_SUBTYPE
    from app.core.task_registry import task_registry
    from app.db.event_blocks import DamagedBlockError
    try:
        events = provider_agent._load_session_events(
            session_id, turn_id, reported=reported, since_turn=origin_id)
    except DamagedBlockError as exc:
        # Whoever waits for this report hears why there is none.
        log.error("Report of chat %s: %s", session_id, exc)
        return "failed", provider_agent.unreadable_report(exc), []
    turn_events = [event for event in events if event.get("turn_id") == turn_id]
    blocks, _ = provider_agent.closing_text(events, turn_id, reported=reported)
    text = "\n\n".join(blocks)
    failed = outcome == "aborted"
    for event in turn_events:
        payload = event.get("payload") or {}
        kind = event.get("event_type")
        if kind == "turn.aborted":
            failed = True
            text = payload.get("message") or "The chat was interrupted before it finished."
        elif kind == "turn.completed" and payload.get("is_error"):
            failed = True
            text = str(payload.get("errors") or "The chat failed.")
    since = min((event.get("seq") or 0 for event in events if event.get("turn_id") == origin_id), default=0)
    needs = []
    for event in events:
        payload = event.get("payload") or {}
        data = payload.get("data") or {}
        if (event.get("event_type") == "system.note" and payload.get("subtype") == DECISION_SUBTYPE
                and data.get("kind") == "deferred" and (event.get("seq") or 0) >= since):
            needs.append(str(data.get("action") or "an action that needs approval")[:300])
    if task_registry.is_user_stopped(session_id):
        status = "stopped"
    else:
        status = "failed" if failed else "completed"
    report = text or "The chat ended without a written report."
    if bound:
        report, _ = provider_agent.bound_report(report)
    return status, report, list(dict.fromkeys(needs))[:MAX_NEEDS_OWNER]


def build_started_report(session_id, settled, outcome):
    """The report frame for a settled chat the owner's assistant started, with
    where it goes: ``(home session id or None, origin device or None, frame)``.
    None when nothing is owed (an ordinary chat, work the owner began in that
    chat themselves, a parked turn). Blocking."""
    if outcome not in ("completed", "aborted"):
        return None
    start = _start_turn(session_id)
    if not start:
        return None
    start_payload = start.get("payload") or {}
    home = _home_of_start(session_id, start)
    device = start_payload.get("orchestration_report_device")
    if not home and not device:
        return None
    from app.db import sessions, turns
    origin = _origin_turn(session_id, settled)
    origin_payload = (origin or {}).get("payload") or {}
    # Work the owner typed into that chat is theirs, not a job to report.
    if (not origin or turns.logical_source(origin) != "agent_message"
            or origin_payload.get("orchestration_sender") != start_payload.get("orchestration_sender")):
        return None
    status, report, needs = _turn_report(session_id, settled["id"], outcome, origin["id"],
                                         reported=_reported_turns(session_id, home))
    row = sessions.get_session(session_id) or {}
    frame = {"task_id": session_id, "status": status, "summary": defang_harness_markers(report),
             "agent_message_turn_id": settled["id"], "kind": "session",
             "title": defang_harness_markers(str(row.get("title") or "")[:160])}
    if needs:
        frame["needs_owner"] = needs
    if home:
        # The wake joins the chain that started this chat, so reports never
        # grant a fresh StartSession budget; only owner input does.
        frame["orchestration_root"] = origin_payload.get("orchestration_root")
        frame["orchestration_depth"] = origin_payload.get("orchestration_depth")
    return home, (None if home else device), frame


async def record_started_report(starter_id, frame, *, started_here=False):
    """Retain report-backs independently of the disposable starter chat.
    ``started_here``: see ``working_record.record_report``."""
    import functools
    from app.core.working_record import record_report
    await asyncio.to_thread(functools.partial(record_report, starter_id, frame, started_here=started_here))


_DEFERRED_REPORT = "deferred-report:"


async def defer_started_report(starter_id, frame, admit=None, *, reason=None):
    """A settled starter retains the report on its child, never receives a wake.

    With ``reason`` (the starter's worker cannot run its provider row, #1519)
    the report is kept on the child whatever the starter's state, with that
    reason in the event.

    Called under the scheduler's delivery lock, for both local and remote reports.
    The stable event also deduplicates repeated settlement/transport deliveries.
    Answers False when the starter takes a wake, else ``deferred``, or
    ``moved`` when ``admit`` (``admit_report``) finds another worker runs the
    starter now: the deferral is written in admit's transaction, with the
    report's receipt, so it is never kept on a worker that does not run the
    starter (#1443).
    """
    import functools
    from contextlib import nullcontext
    from app.db import sessions, session_event_store, session_events
    from app.core.task_registry import user_stop_holds
    from app.core.session_snooze import runs_work
    row = await asyncio.to_thread(sessions.get_session, starter_id)
    # A snoozed starter still takes its report (without waking), like an active one.
    if (reason is None and runs_work(row) and row.get("status") != "archived"
            and not await user_stop_holds(starter_id)):
        return False
    event_id = _DEFERRED_REPORT + hashlib.sha256(
        f"{starter_id}:{frame.get('task_id')}:{frame.get('agent_message_turn_id')}".encode()).hexdigest()
    def record(given=None):
        from app.db.base import transaction
        with (nullcontext(given) if given is not None else transaction()) as conn:
            cursor = conn.cursor()
            # Keep the durable receipt on the child, including if the starter
            # disappeared between settlement and delivery. Never recreate it.
            from app.db.session_locks import lock_session_runtime
            receipt_session = frame.get("task_id")
            if not lock_session_runtime(cursor, receipt_session):
                receipt_session = starter_id
                if not lock_session_runtime(cursor, receipt_session):
                    return False
            # On the child, or on a starter that stood in for a missing child.
            if any(session_event_store.by_id(cursor, held, [event_id], ("id",))
                   for held in {frame.get("task_id"), starter_id} if held):
                return False
            session_events.append_events(receipt_session, [{"id": event_id, "type": "orchestration.report_deferred",
                "payload": {"starter_session_id": starter_id, "child_session_id": frame.get("task_id"),
                            "child_turn_id": frame.get("agent_message_turn_id"),
                            **({"reason": reason[:500]} if reason else {})}}], _conn=conn)
            return True
    if admit is not None:
        noted = []
        def write(conn):
            noted.append(record(conn))
            return {"id": event_id}
        # record() appends an event under the child's (or starter's) runtime
        # locks: admit takes them before the starter's session row.
        verdict, _row = await asyncio.to_thread(
            functools.partial(admit, write, runtime=(frame.get("task_id"), starter_id)))
        if verdict == "moved":
            return "moved"
        recorded = verdict == "written" and noted and noted[0]
    else:
        recorded = await asyncio.to_thread(record)
    if recorded:
        from app.services.notification_service import emit_notification
        await emit_notification("admin", title="Session work finished",
            message=f"{frame.get('title') or 'Started session'}: {frame.get('status') or 'finished'}. Open the child session for its report.",
            category="session_report:" + str(frame.get("task_id")), session_id=frame.get("task_id"), push=True)
    return "deferred"


async def report_settled_start(session_id, settled, outcome):
    """Settlement hook: send a started chat's report to the assistant. Never
    raises, except the cancellation of a shutdown: a report to another worker
    cancelled before it was sent is kept on the started chat first (#1597)."""
    frame = sender = None
    # Whether the report's request may have reached that worker (control.call
    # clears it again after an attempt that provably did not).
    dispatched = [False]
    try:
        # A task's hand-off reports to its task, never as a turn (#2261 T5).
        from app.core import task_handoff
        if await task_handoff.route_report(session_id, settled, outcome):
            return
        built = await asyncio.to_thread(build_started_report, session_id, settled, outcome)
        if not built:
            return
        home, device, remote_frame = built
        if home:
            # The first delivery of this worker's own settled chat: nothing
            # retries it, so it may steer into a live turn without a receipt.
            if await deliver_started_report(home, remote_frame, steer=True) in _HANDED_OVER:
                await asyncio.to_thread(note_report_sent, settled["id"])
            return
        frame = remote_frame
        from app.core import provider_capability
        from app.network import control
        sender = await asyncio.to_thread(_report_sender, session_id)
        # The report would wake the assistant's chat there (#1519). A worker
        # that cannot run its provider row is not sent it: the report stays on
        # the started chat, as for a deleted starter. Sent later, it would
        # have no receipt there, so it could arrive twice or not at all.
        reason = await asyncio.to_thread(provider_capability.session_refusal, device, sender)
        if reason:
            from app.core import turn_scheduler
            async with turn_scheduler._terminal_delivery_lock(sender or session_id):
                # build_started_report returned the device only from the
                # start receipt accept_remote_start wrote for that worker's
                # StartSession, for an origin turn the same sender sent.
                await record_started_report(sender, frame, started_here=True)
                await defer_started_report(sender, frame, reason=reason)
            log.warning("Report of started chat %s kept on that chat, not sent: %s", session_id, reason)
            return
        # Nothing durable says this report is owed, and the receiving worker
        # keeps no receipt of it, so it is never resent. One that may have
        # arrived counts as sent; the next report repeats only a refused one.
        try:
            answer = await control.call(
                device, REPORT_ACTION, {"session_id": session_id, "report": frame},
                timeout=REMOTE_TIMEOUT, on_dispatch=lambda sent: dispatched.__setitem__(0, sent))
        except control.RunnerUnreachable as exc:
            if control.may_have_applied(exc):
                await asyncio.to_thread(note_report_sent, settled["id"])
            raise
        # An older worker does not name the outcome.
        if not isinstance(answer, dict) or answer.get("outcome", "admitted") in _HANDED_OVER:
            await asyncio.to_thread(note_report_sent, settled["id"])
    except asyncio.CancelledError:
        # A shutdown (or restart) cancelled the send. Before the request left,
        # the report is kept on the started chat with the owner notified, as
        # for a starter that cannot take it; after, it may have arrived and is
        # never kept or sent twice.
        if frame is not None and not dispatched[0]:
            await asyncio.shield(_keep_unsent_report(session_id, sender, frame))
        elif frame is not None:
            await asyncio.shield(asyncio.to_thread(note_report_sent, settled["id"]))
        raise
    except Exception:  # noqa: BLE001 — a report never breaks settlement
        log.warning("Could not report started chat %s back to the assistant", session_id, exc_info=True)


async def _keep_unsent_report(session_id, sender, frame):
    """Keep a report whose send was cancelled before it left on the started chat."""
    from app.core import turn_scheduler
    try:
        if sender is None:
            sender = await asyncio.to_thread(_report_sender, session_id)
        async with turn_scheduler._terminal_delivery_lock(sender or session_id):
            await record_started_report(sender, frame, started_here=True)
            await defer_started_report(sender, frame,
                                       reason="The app shut down before the report was sent to the assistant's worker.")
        log.warning("Report of started chat %s kept on that chat: the app shut down before it was sent", session_id)
    except Exception:  # noqa: BLE001 — shutting down: the database may already be closing
        log.warning("Could not keep the unsent report of started chat %s", session_id, exc_info=True)


def accept_remote_report(body, from_device):
    """Assistant side of a report from a chat it started on another worker.

    Only the worker that holds the chat may report it, only for a StartSession
    receipt the assistant made there, and only into the current home.
    """
    from app.db import turns
    from app.db.base import get_db
    from app.network import engine, membership
    ctx = engine.context()
    member = ctx.member(from_device) if ctx else None
    if (ctx is None or from_device == ctx.device_id or member is None
            or member.kind != membership.KIND_WORKER or member.status != membership.STATUS_ACTIVE):
        raise PermissionError("Only active workers of this account may report chats here.")
    session_id = _remote_text(body, "session_id", 64)
    report = body.get("report")
    if not isinstance(report, dict):
        raise ValueError("report must be an object")
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM turns WHERE session_id=%s", (REMOTE_RECEIPT_PREFIX + session_id,))
        receipt = turns._row(cursor.fetchone())
    payload = (receipt or {}).get("payload") or {}
    home = payload.get("report_to")
    if not receipt or payload.get("remote_device_id") != from_device or not home:
        raise PermissionError("No report was requested for this chat.")
    if not is_owner_session(home):
        raise ValueError("The owner session that started this chat is gone.")
    status = report.get("status")
    if status not in REPORT_STATUSES:
        raise ValueError("Invalid report status")
    turn_id = _remote_text(report, "agent_message_turn_id", 64)
    summary = report.get("summary") if isinstance(report.get("summary"), str) else ""
    from app.core.provider_agent import bound_report
    needs = report.get("needs_owner") or []
    if not isinstance(needs, list):
        raise ValueError("Invalid needs_owner")
    title = report.get("title") if isinstance(report.get("title"), str) else ""
    frame = {"task_id": session_id, "status": status, "agent_message_turn_id": turn_id,
             "summary": bound_report(defang_harness_markers(summary) or "The chat ended without a written report.")[0],
             "kind": "session", "title": defang_harness_markers(title[:160]),
             "worker": member.name or from_device,
             "orchestration_root": receipt.get("parent_turn_id"),
             "orchestration_depth": payload.get("orchestration_depth")}
    needs = [defang_harness_markers(str(item)[:300]) for item in needs[:MAX_NEEDS_OWNER] if str(item).strip()]
    if needs:
        frame["needs_owner"] = needs
    return home, frame


async def handle_remote_report(body, from_device):
    """``orchestration-report`` control action: wake the assistant with the report.

    The receipt that admits it is fixed at start; when the assistant has moved
    to another worker since, the report is forwarded there (#1443).
    """
    from app.db.async_database import run_sync
    home, frame = await run_sync(accept_remote_report, body, from_device)
    # The settled chat's worker sends this once and never resends it (a reply
    # it lost is MaybeApplied), so like a local first delivery it may steer.
    outcome = await deliver_started_report(home, frame, steer=True)
    return {"delivered": True, "outcome": outcome}


# ---------------------------------------------------------------------------
# Reports for an assistant another worker runs now (#1443)
#
# Each worker has its own database and ``turns`` is not synced, so a report
# turn queued here for a chat that moved away would never run. A report the
# chat here cannot take now is kept in this worker's outbox (settled rows under
# REPORT_OUTBOX, never runnable work) and sent to the worker that runs the chat
# until that worker takes it or passes it on. Every admission, first local,
# forwarded or deferred, goes through admit_report: in one transaction it
# rechecks ownership under the session row lock the hand-off flips it under,
# writes the wake (or the deferral) and records the report's stable id as a
# receipt on the chat itself (a pending_interactions row of kind
# REPORT_RECEIPT_KIND). The hand-off carries those receipts with the chat, so
# a retry after a lost reply or a restart wakes nobody twice on any worker.
# A worker that only passes the report on keeps no receipt.
# ---------------------------------------------------------------------------

FORWARD_REPORT_ACTION = "orchestration-report-forward"
REPORT_OUTBOX = "orchestration-report-outbox"
REPORT_RECEIPT_KIND = "orchestration_report"
_FORWARD_PENDING = "report_forward_pending"
_FORWARD_REFUSED = "report_forward_refused"
# Outcomes of a local admission: the report is taken (woken now or kept on
# the started chat for a parent at rest), or refused by policy for good.
_DELIVERED = ("admitted", "steered", "deferred")
_FINAL = ("suppressed", "refused", "gone")
# The starter has the report, or the outbox delivers it. A deferred one stayed
# on the started chat, so the chat's next report carries its text.
_HANDED_OVER = ("admitted", "steered", "forwarded")
# One forwarding pass follows a chat that keeps moving this many workers; the
# last holder keeps the report and retries it later.
MAX_FORWARD_HOPS = 4
_FORWARD_RETRY_SECONDS = (5, 15, 30, 60, 120, 300)
_delivery_tasks: set = set()
_report_locks: dict = {}


def _report_lock(name):
    """One outbox pass and one inbox delivery at a time, per event loop."""
    loop = asyncio.get_running_loop()
    lock = _report_locks.get((name, loop))
    if lock is None:
        lock = _report_locks[(name, loop)] = asyncio.Lock()
    return lock


def report_event_id(home, frame):
    """One id per report: the started chat, the turn it reports, and its home."""
    key = f"{home}:{frame.get('task_id')}:{frame.get('agent_message_turn_id')}"
    return "orchestration:report:" + hashlib.sha256(key.encode()).hexdigest()


def _report_owner(home):
    """The worker that runs ``home`` when another one does, else None."""
    from app.db import sessions
    from app.network import control
    row = sessions.get_session(home)
    return control.owner_of(row) if row else None


def _report_sender(session_id):
    """The assistant chat that started ``session_id`` (on whichever worker), or None."""
    start = _start_turn(session_id)
    return ((start or {}).get("payload") or {}).get("orchestration_sender")


def _owe_forward(home, device, frame, hops):
    """Keep the report in the outbox. One pending row per report id; True when new."""
    from app.db import turns
    from app.db.base import transaction
    event_id = report_event_id(home, frame)
    with transaction() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM turns WHERE session_id=%s AND command_id=%s AND stop_reason=%s",
                       (REPORT_OUTBOX, event_id, _FORWARD_PENDING))
        if cursor.fetchone():
            return False
        row = turns.enqueue_turn(REPORT_OUTBOX, "agent_message", command_id=event_id, payload={
            "home": home, "device_id": device, "report": frame, "hops": hops,
            "attempts": 0, "next_attempt_at": 0}, _conn=conn)
        # Settled at birth, like the remote start receipts: never runnable.
        cursor.execute("UPDATE turns SET state='completed', started_at=NOW(), ended_at=NOW(), "
                       "stop_reason=%s WHERE id=%s", (_FORWARD_PENDING, row["id"]))
    return True


def pending_forwarded_reports():
    """Outbox rows still to deliver."""
    from app.db import turns
    from app.db.base import get_db
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM turns WHERE session_id=%s AND state='completed' AND stop_reason=%s "
                       "ORDER BY insert_order", (REPORT_OUTBOX, _FORWARD_PENDING))
        return [turns._row(row) for row in cursor.fetchall()]


def _settle_forward(row_id, *, delivered=False, refused=None, attempts=None, device=None, deferred=None):
    """Delete a delivered row, refuse it for good, defer it (``deferred``:
    kept pending and re-checked on the next pass, no backoff), or retry it
    with backoff."""
    import time
    from app.db.base import get_db
    with get_db() as conn:
        cursor = conn.cursor()
        if delivered:
            cursor.execute("DELETE FROM turns WHERE id=%s AND session_id=%s", (row_id, REPORT_OUTBOX))
            return
        cursor.execute("SELECT payload FROM turns WHERE id=%s", (row_id,))
        found = cursor.fetchone()
        if not found:
            return
        payload = found["payload"]
        payload = dict(json.loads(payload) if isinstance(payload, str) else payload or {})
        if refused is not None:
            payload["error"] = refused[:500]
            cursor.execute("UPDATE turns SET stop_reason=%s, payload=%s WHERE id=%s",
                           (_FORWARD_REFUSED, json.dumps(payload), row_id))
            return
        payload["device_id"] = device or payload.get("device_id")
        if deferred is not None:
            payload["deferred"] = deferred[:500]
            payload["next_attempt_at"] = 0
            cursor.execute("UPDATE turns SET payload=%s WHERE id=%s", (json.dumps(payload), row_id))
            return
        payload.pop("deferred", None)
        payload["attempts"] = attempts
        delay = _FORWARD_RETRY_SECONDS[min(max(attempts - 1, 0), len(_FORWARD_RETRY_SECONDS) - 1)]
        payload["next_attempt_at"] = time.time() + delay
        cursor.execute("UPDATE turns SET payload=%s WHERE id=%s", (json.dumps(payload), row_id))


def admit_report(home, event_id, write, *, runtime=()):
    """Admit a report for ``home`` here, once: ``write(conn)`` queues its wake.

    One transaction: the session row lock (the hand-off flips ownership under
    it), the ownership recheck, the receipt lookup, the write and the receipt.
    The receipt is a row of ``home`` keyed by ``event_id``, so it moves with
    the chat (``app.network.handoff``). Answers ``(verdict, row)``:
    ``written``, ``duplicate`` (admitted before, here or on a worker the chat
    came from), ``moved`` (another worker runs ``home`` now), ``gone`` or
    ``unwritten`` (nothing written: ``write`` answered no row). A ``write``
    that answers None changes nothing and only probes the verdict.
    ``runtime``: chats whose run and event-counter locks ``write`` takes.
    They are taken first, with ``home``'s, in the order of
    ``app.db.session_locks`` (run, counter, session; never run or counter
    after a session row), the order a chat delete uses.
    """
    from app.db.base import transaction
    from app.network import control
    if not event_id:
        raise ValueError("A report is admitted only with its report id")
    with transaction() as conn:
        cursor = conn.cursor()
        if runtime:
            from app.db.session_locks import lock_session_runtimes
            lock_session_runtimes(cursor, {home, *[sid for sid in runtime if sid]})
        cursor.execute("SELECT * FROM sessions WHERE id=%s FOR UPDATE", (home,))
        row = cursor.fetchone()
        if row is None:
            return "gone", None
        if control.owner_of(dict(row)) is not None:
            return "moved", None
        cursor.execute("SELECT session_id FROM pending_interactions WHERE id=%s AND kind=%s",
                       (event_id, REPORT_RECEIPT_KIND))
        if cursor.fetchone():
            return "duplicate", None
        written = write(conn)
        if not written or not written.get("id") or written.get("state") not in (None, "queued"):
            return "unwritten", written
        cursor.execute(
            "INSERT INTO pending_interactions (id, session_id, kind, payload, state, answered_at) "
            "VALUES (%s, %s, %s, %s, 'answered', NOW())",
            (event_id, home, REPORT_RECEIPT_KIND, json.dumps({"turn_id": str(written["id"])})))
        return "written", written


async def _admit_here(home, frame, event_id, *, steer):
    """Wake ``home`` here if this worker runs it. Answers the outcome:
    ``_DELIVERED``, ``_FINAL``, or ``moved``/``moving``/``failed`` to retry."""
    import functools
    from app.core import session_handoff, turn_scheduler
    if session_handoff.pending_for(home) is not None:
        return "moving"  # a move of this chat is under way here: wait for its outcome
    if await asyncio.to_thread(_report_owner, home) is not None:
        return "moved"
    if not await asyncio.to_thread(_has_session, home):
        return "gone"
    return await turn_scheduler.on_started_session_terminal(
        home, frame, steer=steer, admit=functools.partial(admit_report, home, event_id))


async def deliver_started_report(home, frame, *, hops=0, steer=False, event_id=None):
    """Wake ``home`` with a started chat's report on the worker that runs it.

    Here when this worker runs it; otherwise, or when it cannot take it now,
    the report goes to the outbox and is sent to its owner, so nothing is
    queued on a worker that does not run the chat (#1443). Also the path of
    the mirror case: a started chat that moved away reports from its new
    worker to the one that still runs ``home``. Answers the local outcome, or
    ``forwarded`` once the outbox holds it. A report another worker sent here
    (``hops``) goes to the outbox only when the chat moved on, and not past
    the hop limit: otherwise the sender keeps it and retries later.
    ``steer``: only for a first delivery nothing retries
    (``on_started_session_terminal``).
    """
    # Every admission carries the report's id, the first local one too, so a
    # retry after an unclear commit or a restart finds its receipt.
    receipt = event_id or report_event_id(home, frame)
    outcome = await _admit_here(home, frame, receipt, steer=steer)
    if outcome == "gone" and not hops:
        outcome = await _absent_starter(home, frame)
    if outcome in _DELIVERED or outcome in _FINAL:
        return outcome
    if outcome != "moved" and hops:
        return outcome  # this worker runs the chat but cannot take it now: the sender retries
    if outcome == "moved" and hops >= MAX_FORWARD_HOPS:
        log.info("Report of started chat %s for %s left with the sender: the chat keeps moving between workers",
                 frame.get("task_id"), home)
        return "retry"
    owner = await asyncio.to_thread(_report_owner, home)
    await asyncio.to_thread(_owe_forward, home, owner, frame, hops)
    log.info("Report from started chat %s for %s (%s) kept to send to %s",
             frame.get("task_id"), home, outcome, owner or "the worker that runs it")
    _start_delivery()
    return "forwarded"


def _start_delivery():
    """Send the outbox now, without waiting for the next sweep."""
    task = asyncio.create_task(deliver_forwarded_reports())
    _delivery_tasks.add(task)
    task.add_done_callback(_delivery_tasks.discard)


async def deliver_forwarded_reports(*, force=False):
    """Send every due outbox report to the worker that runs its chat now.

    Run after each new report and from the remote report sweep (boot, then
    every 30 s). An unreachable or older owner is retried with backoff; one
    that lacks a provider capability the chat names is re-checked on every
    pass and sent once it reports it (#1519); a refusal by that worker is
    final and kept as ``report_forward_refused``. Returns how many were
    delivered or passed on."""
    async with _report_lock("outbox"):
        return await _deliver_forwarded_locked(force)


async def _deliver_forwarded_locked(force):
    import time
    from app.core import provider_capability
    from app.network import control
    delivered = 0
    for row in await asyncio.to_thread(pending_forwarded_reports):
        payload = row.get("payload") or {}
        if not force and float(payload.get("next_attempt_at") or 0) > time.time():
            continue
        home, frame = payload.get("home"), payload.get("report") or {}
        attempts = int(payload.get("attempts") or 0) + 1
        device = payload.get("device_id")
        try:
            # Follow the chat if it moved again; back here, it wakes here.
            owner = await asyncio.to_thread(_report_owner, home)
            if owner is None:
                outcome = await _admit_here(home, frame, row["command_id"], steer=False)
                if outcome == "gone" and not int(payload.get("hops") or 0):
                    outcome = await _absent_starter(home, frame)
                if outcome in _DELIVERED:
                    await asyncio.to_thread(_settle_forward, row["id"], delivered=True)
                    delivered += 1
                elif outcome in _FINAL:
                    await asyncio.to_thread(_settle_forward, row["id"], refused=outcome)
                else:
                    await asyncio.to_thread(_settle_forward, row["id"], attempts=attempts)
                continue
            device = owner
            body = {"home": home, "event_id": row["command_id"], "report": frame,
                    "hops": int(payload.get("hops") or 0) + 1}
            # The report wakes home there (#1519): a worker that cannot run its
            # provider row gets it once updated. Kept pending and re-checked
            # here on every pass, warned about once.
            reason = await asyncio.to_thread(provider_capability.session_refusal, device, home)
            if reason:
                if reason != payload.get("deferred"):
                    log.warning("Report of started chat %s for %s kept until that worker is updated: %s",
                                frame.get("task_id"), home, reason)
                await asyncio.to_thread(_settle_forward, row["id"], device=device, deferred=reason)
                continue
            answer = await asyncio.wait_for(
                control.call(device, FORWARD_REPORT_ACTION, body, timeout=REMOTE_TIMEOUT),
                timeout=REMOTE_TIMEOUT)
        except control.ControlRefused as exc:
            if "Unknown control action" in str(exc):
                # An older owner: kept until that worker is updated.
                await asyncio.to_thread(_settle_forward, row["id"], attempts=attempts)
                continue
            log.warning("Worker refused the report of started chat %s for %s: %s",
                        frame.get("task_id"), home, exc)
            await asyncio.to_thread(_settle_forward, row["id"], refused=str(exc))
            continue
        except Exception as exc:  # noqa: BLE001 — unreachable or a lost reply: retry later
            log.info("Report of started chat %s for %s not delivered yet: %s",
                     frame.get("task_id"), home, exc or type(exc).__name__)
            await asyncio.to_thread(_settle_forward, row["id"], attempts=attempts, device=device)
            continue
        answer = answer if isinstance(answer, dict) else {}
        if answer.get("delivered") is True or answer.get("forwarded") is True:
            # Admitted there, or that worker's outbox holds it now.
            await asyncio.to_thread(_settle_forward, row["id"], delivered=True)
            delivered += 1
        elif answer.get("final") is True:
            log.warning("Worker did not take the report of started chat %s for %s: %s",
                        frame.get("task_id"), home, answer.get("outcome"))
            await asyncio.to_thread(_settle_forward, row["id"], refused=str(answer.get("outcome") or "refused"))
        else:
            await asyncio.to_thread(_settle_forward, row["id"], attempts=attempts, device=device)
    return delivered


def _has_session(session_id):
    from app.db import sessions
    return sessions.get_session(session_id) is not None


def _starter_deleted(session_id):
    """True when ``session_id``, absent here, was deleted, not merely not
    synced here yet. Positive evidence only (sessions have no undelete): the
    durable record the delete wrote here (``sessions.chat_was_deleted``), the
    process-local mark, or ``sync_records`` knowing a chat whose row is gone
    (the sync engine's rule). Having no network now proves nothing: a worker
    that left may join again and receive the chat. Without any of them the
    report stays retryable."""
    from app.db import sessions
    from app.db.base import get_db
    from app.db.session_locks import deleted_sessions
    if _has_session(session_id):
        return False
    if deleted_sessions([session_id]) or sessions.chat_was_deleted(session_id):
        return True
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT 1 FROM sync_records WHERE collection='sessions' AND record_id=%s", (session_id,))
        return cursor.fetchone() is not None


async def _absent_starter(home, frame):
    """A report of a chat this worker holds for a starter absent here.

    Deleted: the report stays on the child (``orchestration.report_deferred``),
    as before #1443, and nothing is woken. Otherwise the starter has not
    reached this worker yet, or came back: ``retry``, so the report waits in
    the outbox and goes through guarded admission or forwarding later."""
    from app.core import turn_scheduler
    if not await asyncio.to_thread(_starter_deleted, home):
        return "retry"
    async with turn_scheduler._terminal_delivery_lock(home):
        await record_started_report(home, frame)
        if await defer_started_report(home, frame):
            return "deferred"
    return "retry"


def accept_forwarded_report(body, from_device):
    """Receiving side of a report another worker forwards: the checks, and the
    report as the frame a local one would be. Same trust as a relayed
    MessageSession: an active worker of this account, into an owner chat."""
    member = _calling_worker(from_device, "forward reports here")
    home = _remote_text(body, "home", 200)
    report = body.get("report")
    if not isinstance(report, dict):
        raise ValueError("report must be an object")
    event_id = _remote_text(body, "event_id", 120)
    if event_id != report_event_id(home, report):
        raise ValueError("Invalid report identity")
    hops = body.get("hops")
    if type(hops) is not int or not 1 <= hops <= MAX_FORWARD_HOPS:
        raise ValueError("Invalid report hops")
    from app.db import sessions
    if sessions.get_session(home) is None or not is_owner_session(home):
        raise ValueError("The owner session that started this chat is not here.")
    status = report.get("status")
    if status not in REPORT_STATUSES:
        raise ValueError("Invalid report status")
    from app.core.provider_agent import bound_report
    summary = report.get("summary") if isinstance(report.get("summary"), str) else ""
    title = report.get("title") if isinstance(report.get("title"), str) else ""
    needs = report.get("needs_owner") or []
    if not isinstance(needs, list):
        raise ValueError("Invalid needs_owner")
    frame = {"task_id": _remote_text(report, "task_id", 200), "status": status,
             "agent_message_turn_id": _remote_text(report, "agent_message_turn_id", 64),
             "summary": bound_report(defang_harness_markers(summary)
                                     or "The chat ended without a written report.")[0],
             "kind": "session", "title": defang_harness_markers(title[:160])}
    for key in ("orchestration_root", "orchestration_depth"):
        value = report.get(key)
        if isinstance(value, (str, int)) and not isinstance(value, bool) and len(str(value)) <= 200:
            frame[key] = value
    worker = report.get("worker")
    if isinstance(worker, str) and worker.strip():
        frame["worker"] = defang_harness_markers(worker[:200])
    needs = [defang_harness_markers(str(item)[:300]) for item in needs[:MAX_NEEDS_OWNER] if str(item).strip()]
    if needs:
        frame["needs_owner"] = needs
    return home, frame, event_id, hops, member


async def handle_forwarded_report(body, from_device):
    """``orchestration-report-forward``: admit the report here once per report
    id, or keep it to pass on when the chat moved again.

    ``delivered`` only when the report is admitted here (now or before);
    ``forwarded`` once this worker's outbox holds it; ``final`` for a refusal
    by policy. Anything else (``retry``) leaves the sender's copy pending."""
    from app.db.async_database import run_sync
    home, frame, event_id, hops, _ = await run_sync(accept_forwarded_report, body, from_device)
    async with _report_lock("inbox"):
        outcome = await deliver_started_report(home, frame, hops=hops, steer=False, event_id=event_id)
    if outcome in _DELIVERED:
        return {"delivered": True, "outcome": outcome}
    if outcome == "forwarded":
        return {"delivered": False, "forwarded": True}
    if outcome in _FINAL:
        return {"delivered": False, "final": True, "outcome": outcome}
    return {"delivered": False, "retry": True, "outcome": outcome}


_FRACTIONAL_SECONDS = re.compile(r"(T\d\d:\d\d:\d\d)\.\d+")


def _listing_text(result):
    """ListSessions' model-facing text: the listing without null fields,
    sub-second timestamps or JSON padding. A 100-chat page was ~37k chars.
    The structured ``ui`` copy keeps the full rows."""
    def slim(entry):
        out = {}
        for key, value in entry.items():
            if value is None:
                continue
            if key in ("updated_at", "snoozed_until") and isinstance(value, str):
                value = _FRACTIONAL_SECONDS.sub(r"\1", value, count=1)
            out[key] = value
        return out
    slimmed = {**result, "sessions": [slim(e) if isinstance(e, dict) else e
                                      for e in result.get("sessions") or ()]}
    return json.dumps(slimmed, separators=(",", ":"))


def make_handler(supplier):
    async def handle(action, data, ctx):
        from app.core import turn_scheduler
        from app.core.task_registry import task_registry
        from app.db import turns
        from app.network import control, session_active
        try:
            sender_id = supplier()
            if action == "list":
                result = await list_everywhere(sender_id, data)
                return ToolOutcome(text=_listing_text(result), ui=result)
            elif action in ("settle", "unsettle", "archive"):
                from app.core.session_management import manage
                result = await manage(sender_id, data, action)
            else:
                target_id = sender_id if action == "start" else data.get("session_id")
                sender_generation = task_registry.stop_generation(sender_id)
                target_generation = task_registry.stop_generation(target_id)
                # Worker checks may take a network round trip: before the lock.
                placement = (await _project_placement(sender_id, data)
                             if action == "start" and data.get("project") is not None else None)
                # A model choice may wait for the owner's answer: also before the lock.
                model_plan = (await _confirm_start_model(sender_id, data, placement, _runtime_model(ctx))
                              if action == "start" else None)
                discovered_peer = (await _discover_remote_peer(sender_id, _text(data, "session_id", 200))
                                   if action == "message" else None)
                async with turn_scheduler.message_resume_lock(target_id):
                    result = await asyncio.to_thread(_queue, sender_id, data, action, placement, model_plan,
                                                     discovered_peer,
                                                     _runtime_model(ctx) if action == "start" else None)
                    if "remote" in result:
                        # The destination kicks and publishes its own chat;
                        # nothing here is local work to wake or broadcast.
                        result = await _start_remote(result, sender_id, sender_generation)
                        return ToolOutcome(text=json.dumps(result), ui=result)
                    relay = "remote_message" in result
                    if not relay and result.get("delivery_status") == "queued" and (
                            task_registry.stop_invalidated(sender_id, sender_generation)
                            or task_registry.stop_invalidated(target_id, target_generation)):
                        await asyncio.to_thread(turns.remove_queued_turn, result["turn_id"])
                        raise ValueError("The user stopped a participating session; queued work was cancelled.")
                    if not relay and result.get("delivery_status") == "queued":
                        if result.get("turn_id") in await _wake_peer(result["session_id"]):
                            result.update(delivery_status="held", note=_HELD_NOTE)
                if relay:
                    # Outside the lock: the owning worker takes its own, then
                    # queues, wakes and publishes the message.
                    result = await _message_remote(result, sender_id, sender_generation)
                    return ToolOutcome(text=json.dumps(result), ui=result)
                if result.get("created"):
                    try:
                        from app.core.sync_engine import sync_engine
                        from app.db import sessions
                        row = await asyncio.to_thread(sessions.get_session, result["session_id"])
                        await sync_engine.broadcast_user_session_created(row.get("api_user_id") or "admin", row["id"])
                    except Exception:
                        log.exception("Session queued, but sidebar broadcast failed")
            return ToolOutcome(text=json.dumps(result), ui=result)
        except (ValueError, PermissionError, LookupError, control.RunnerUnreachable,
                control.ControlRefused, session_active.MembershipUpdateFailed) as exc:  # maybe-applied: remote sends word it
            return ToolOutcome(text=str(exc), is_error=True)
    return handle

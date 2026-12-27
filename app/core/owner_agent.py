"""The owner's always-on agent and its one conversation (issue #2261, phase 1).

Nothing here runs until the owner explicitly creates the agent: ``ensure`` is
called only by ``POST /api/v1/owner/agent``. The agent lives on one always-on
worker, chosen as watch placement chooses one. Its conversation is an ordinary
no-project owner chat pinned to that worker, and it can't be moved or
unpinned. Duties and posts point at the agent row, so a deleted conversation is
replaced and the agent survives.

One agent per account: creation asks every worker on the account (control
action ``owner-agent``, operation ``read``) and refuses while any of them
cannot answer. Other workers show the agent from the display copy published as
the shared setting ``agent_directory:<device_id>``; that copy is never taken as
proof that no agent exists. Accounts can still merge later (two standalone
workers that each made an agent, then paired); then the later agent is set
aside for good once the earlier one's worker confirms it (see ``settle``) and
every worker ends with the same one.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time as clock
import unicodedata
import uuid
import weakref
from datetime import datetime, time, timezone
from typing import Any

from app.core.owner_services import assistant_id
from app.db import agent_posts as posts_store
from app.db import database
from app.db import owner_agents as store
from app.db.async_database import run_sync

logger = logging.getLogger(__name__)

DIRECTORY_PREFIX = "agent_directory:"
#: The live-sync name the sidebar re-reads the agent on.
RESOURCE = "owner_agent"
CONTROL_ACTION = "owner-agent"
STATUS_IDLE = "idle"
STATUS_WORKING = "working"
STATUS_QUIET = "quiet"
PROBE_TIMEOUT_SECONDS = 10  # One peer's answer in ``settle``.
MOVE_REFUSAL = ("This is the agent's conversation. It stays on the agent's worker "
                "and can't be moved or unpinned.")
DELETE_REFUSAL = ("This is the agent's conversation. It can't be deleted "
                  "while the agent uses it.")
SETTLE_REFUSAL = ("This is the agent's conversation. It stays active while the agent "
                  "uses it, so it can't be settled, snoozed or archived.")


# ---------------------------------------------------------------------------
# Quiet hours
# ---------------------------------------------------------------------------

def _clock(value: str) -> time:
    hours, minutes = str(value).split(":", 1)
    return time(int(hours), int(minutes))


def in_quiet_hours(agent: dict[str, Any], now: datetime | None = None) -> bool:
    """Whether ``now`` falls in the agent's quiet hours, in the owner's time zone."""
    from app.core.spending_limits import owner_timezone

    try:
        start, end = _clock(agent["quiet_start"]), _clock(agent["quiet_end"])
    except (KeyError, TypeError, ValueError):
        return False
    if start == end:
        return False
    tz, _name = owner_timezone()
    local = (now or datetime.now(timezone.utc)).astimezone(tz).time()
    if start < end:
        return start <= local < end
    return local >= start or local < end


# ---------------------------------------------------------------------------
# The conversation
# ---------------------------------------------------------------------------

def _profile_id(preferred: str | None) -> str:
    if preferred and database.get_profile(preferred):
        return preferred
    profiles = database.get_all_profiles()
    if not profiles:
        raise ValueError("No agents are configured; create an agent before creating the owner agent")
    return profiles[0]["id"]


def _create_conversation(profile_id: str, name: str, conn: Any = None) -> str:
    """A visible no-project owner chat pinned to this worker."""
    session_id = str(uuid.uuid4())
    database.create_session(
        session_id,
        profile_id,
        title=name,
        mode="chat",
        is_active=True,
        target_instance_id=assistant_id(),
        _conn=conn,
    )
    return session_id


def _owned_here(session: dict[str, Any]) -> bool:
    """Whether this worker runs ``session`` (False for a mirror of another's)."""
    from app.network import control

    return control.owner_of(session) is None


def _usable(session_id: str | None) -> bool:
    if not session_id:
        return False
    session = database.get_session(session_id)
    return bool(session) and _owned_here(session)


def ensure_conversation(agent: dict[str, Any]) -> tuple[str, bool]:
    """The agent's conversation id, making a fresh one if it is gone.

    A conversation this worker no longer owns (moved away before moves were
    refused) counts as gone: posts are never written into a mirror.
    Returns ``(session_id, created)``. Only the agent's home worker calls this.
    An agent retired or set aside meanwhile keeps the conversation it has
    (``created`` False) and the fresh chat is deleted again.
    """
    current = agent.get("conversation_session_id")
    if _usable(current):
        return current, False
    profile_id = _profile_id(agent.get("profile_id"))
    fresh = _create_conversation(profile_id, agent.get("name") or store.DEFAULT_NAME)
    from app.db.base import get_db

    with get_db() as conn:
        row = store.lock(agent["id"], conn) or {}
        winner = row.get("conversation_session_id")
        if not row or row.get("set_aside_at"):
            # Never attach a chat to an agent that is no longer live.
            keep_winner = True
        else:
            # A concurrent caller may have replaced it already: keep theirs.
            keep_winner = bool(winner and winner != current and _usable(winner))
        if not keep_winner:
            conn.cursor().execute(
                "UPDATE owner_agents SET conversation_session_id=%s,profile_id=%s,"
                "updated_at=NOW() WHERE id=%s AND set_aside_at IS NULL", (fresh, profile_id, agent["id"]),
            )
    if keep_winner:
        database.delete_session(fresh)
        return winner or current, False
    logger.info("Owner agent %s has a new conversation %s", agent["id"], fresh)
    return fresh, True


def _claim(name: str | None) -> dict[str, Any]:
    return store.claim(
        profile_id=_profile_id(None), home_device_id=_home_device_id(),
        name=name or store.DEFAULT_NAME,
    )


class _ClaimGone(Exception):
    """The claim vanished before it was finished; roll the new chat back."""


def _finish_claim(claim: dict[str, Any]) -> bool:
    """Give a claim its conversation, making it the agent; True when it did.

    The chat and the claim's completion commit together, so a crash never
    leaves a saved chat that no agent row points at.
    """
    from app.db.base import get_db

    profile_id = _profile_id(claim.get("profile_id"))
    try:
        with get_db() as conn:
            session_id = _create_conversation(profile_id, claim.get("name") or store.DEFAULT_NAME, conn)
            if not store.finish_claim(claim["id"], session_id, profile_id, conn):
                raise _ClaimGone
    except _ClaimGone:
        return False
    logger.info("Created the owner agent %s with conversation %s", claim["id"], session_id)
    return True


def _ready_here() -> tuple[dict[str, Any], bool]:
    """The finished agent here with a live conversation: ``(agent, created)``."""
    agent = store.get_for_owner()
    if agent is None:
        raise ValueError("Creating the agent was interrupted; try again")
    _sid, created = ensure_conversation(agent)
    return store.get(agent["id"]), created


# ---------------------------------------------------------------------------
# Which agent is active
# ---------------------------------------------------------------------------
#
# Creation checks every worker, but accounts can merge after creation
# (pairing two standalone workers that each made an agent). A worker whose
# agent sees a current member's published agent ranked earlier (earliest
# stored ``created_at``, ties to the smaller id) asks that member directly
# whether it still holds that agent; only a yes sets its own agent aside for
# good (``owner_agents.set_aside_at``, see ``settle``). A display copy alone
# never retires an agent, because it can be stale. Stored values only, never
# "now", so a wrong clock cannot make workers disagree. A set-aside row is
# never revived: this worker then behaves exactly as if it held no agent, and
# its chat is an ordinary chat. The earliest agent's holder never gets a yes
# from an earlier one, so once its worker is reachable one agent is active.
# When its worker leaves the account there is no agent until the owner
# creates one again.

def _stamp(value: Any) -> str | None:
    """``created_at`` as one comparable UTC string; None when absent or unreadable."""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        moment = value
    else:
        try:
            moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _rank(entry: dict[str, Any]) -> tuple[bool, str, str, bool]:
    # An entry without created_at (an older build) ranks after every dated one.
    stamp = _stamp(entry.get("created_at"))
    return (stamp is None, stamp or "", str(entry.get("id") or ""), not entry.get("local"))


def earliest(entries: list[dict[str, Any]]) -> dict[str, Any] | None:
    return min(entries, key=_rank) if entries else None


def _member_ids() -> set[str]:
    from app.network import runners

    return {row["id"] for row in runners.directory()["runners"] if not row.get("is_self")}


def member_entries() -> list[dict[str, Any]]:
    """Agents published by workers that are still members of the account.

    An agent this worker had retired on its home worker (``retire``) is left
    out until that worker's withdrawn copy syncs here, and one renamed from
    here has its new name (``_renamed``).
    """
    members = _member_ids()
    return [_renamed(entry) for entry in cached_entries()
            if entry["placement_device_id"] in members and entry.get("id") not in _RETIRED_HERE]


def local_active() -> dict[str, Any] | None:
    """This worker's agent; None when it holds none or it was set aside.

    Every reader of this worker's agent goes through here. An agent that a
    display copy outranks stays active until ``settle`` confirms the earlier
    one with its worker.
    """
    return store.get_for_owner()


async def settle() -> bool:
    """Set this worker's agent aside once an earlier agent is confirmed live.

    Run from the watch manager loop, never on a read. For each current
    member whose display copy ranks earlier, ask that worker directly
    (``read`` over the control action) for the agent it holds. Only the same
    agent id, still ranked earlier by the stored values it reports, from a
    worker still on the account after answering, retires this one. An
    unreachable or older worker, one that doesn't answer within
    ``PROBE_TIMEOUT_SECONDS``, or a different or empty answer, retires
    nothing: the next peer is asked, and the next pass asks again. True when
    this call set the agent aside.
    """
    from app.network import control

    row = await run_sync(store.get_for_owner)
    if row is None:
        return False
    own = {"id": row["id"], "created_at": row.get("created_at"), "local": True}
    earlier = sorted((entry for entry in await run_sync(member_entries) if _rank(entry) < _rank(own)),
                     key=_rank)
    for entry in earlier:
        device = entry["placement_device_id"]
        try:
            # Per peer, so one that hangs never stops the next being asked.
            async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
                answer = await control.call(device, CONTROL_ACTION, {"operation": "read"})
        except (control.ControlRefused, control.RunnerUnreachable, TimeoutError):
            # maybe-applied: "read" writes nothing on the peer, so a lost answer changed nothing.
            continue  # Unknown, not "no agent": move on, decide nothing.
        held = answer.get("agent") if isinstance(answer, dict) else None
        if not isinstance(held, dict) or held.get("id") != entry["id"]:
            continue
        if earliest([own, dict(held, local=False)]) is own:
            continue
        if device not in await run_sync(_member_ids):
            continue  # Removed while answering.
        # The same all-or-nothing step as a retire: its duties stop (saying
        # why) and its undelivered posts are dropped with it.
        done = await run_sync(store.retire, row["id"], SET_ASIDE_REASON)
        if done is not None:
            logger.info("Owner agent %s is set aside: %s holds the earlier agent %s (%s)",
                        row["id"], device, entry["id"], _retired_counts(done))
            return True
        return False
    return False


def remote_active() -> dict[str, Any] | None:
    """The agent another current member publishes (the earliest, while sync settles)."""
    return earliest(member_entries())


def private_conversation_ids() -> set[str]:
    """Conversations other chats cannot address or discover (blocking).

    Read once per listing. During a split, protect *every* published Agent,
    not just the one currently winning the directory election. The receiving
    worker always checks its own live row, even before publication.
    """
    from app.network import runners

    agent = local_active()
    ids = {agent["conversation_session_id"]} if agent else set()
    entries = cached_entries()
    own_device = runners.own_device_id() if entries else None
    for entry in entries:
        if entry["placement_device_id"] == own_device:
            continue  # local_active is authoritative even after retirement
        sid = entry.get("conversation_session_id")
        if isinstance(sid, str) and sid and entry.get("id") not in _RETIRED_HERE:
            ids.add(sid)
    return ids


def is_conversation(session_id: str | None) -> bool:
    """Whether ``session_id`` is the active agent's conversation.

    Every owner delete and settle asks this (``refuse_delete``,
    ``refuse_settle``), so a chat no published display copy names is answered
    without reading the account's membership: ``remote_active`` only ever
    returns one of those copies.
    """
    if not session_id:
        return False
    agent = local_active()
    if agent is None:
        if not any(entry.get("conversation_session_id") == session_id
                   for entry in cached_entries()):
            return False
        agent = remote_active()
    return bool(agent) and agent.get("conversation_session_id") == session_id


def refuse_move(session_id: str | None) -> None:
    """Refuse to move or unpin the agent's conversation off its home worker,
    and any chat that has held Google's tools (``fence.refuse_leaving``)."""
    if is_conversation(session_id):
        raise ValueError(MOVE_REFUSAL)
    from app.core.google_workspace import fence

    fence.refuse_leaving(session_id)


def refuse_delete(session_id: str | None) -> None:
    """Refuse the owner's delete of the active agent's conversation (blocking).

    One rule for every entry a delete comes through (the chat DELETE, the
    batch delete, a peer's forwarded "session-delete"): they all pass
    ``app.api.sessions._delete_session``, which calls this. A set-aside
    agent's old conversation is an ordinary chat and stays deletable.
    """
    if is_conversation(session_id):
        raise PermissionError(DELETE_REFUSAL)


def refuse_settle(session_id: str | None) -> None:
    """Refuse to settle, snooze or archive the active agent's conversation (blocking).

    The pinned row has no un-settle, so a settled conversation would drop out
    of the owner's view until the next message. Every write that settles a
    chat calls this first, through ``session_active.refuse_agent_settle``.
    """
    if is_conversation(session_id):
        raise PermissionError(SETTLE_REFUSAL)


def _home_device_id() -> str:
    from app.core.watch_placement import canonical

    return canonical(assistant_id())


# ---------------------------------------------------------------------------
# Display copy and API views
# ---------------------------------------------------------------------------

def status(agent: dict[str, Any]) -> str:
    from app.db import turns

    if in_quiet_hours(agent):
        return STATUS_QUIET
    sid = agent.get("conversation_session_id")
    if sid and turns.session_has_unsettled_turns(sid):
        return STATUS_WORKING
    return STATUS_IDLE


def waiting_count(agent: dict[str, Any]) -> int:
    """Actions the owner has to look at: waiting, handed to them, or unsure.

    The sidebar's count (it travels in the display copy). Held posts are not
    counted: see :func:`posts_waiting_count`.
    """
    from app.db import agent_actions as actions_store

    return actions_store.count(agent["id"], actions_store.NEEDS_OWNER)


def needs_reply(agent: dict[str, Any]) -> bool:
    """Whether the agent waits for the owner to write back in its conversation:
    a post asked for his answer, or its own ``NotifyDevices`` request stands.

    With :func:`waiting_count` and the cards in the conversation this is why
    the sidebar row says "Needs you", the same waits the phone's alert follows.
    """
    from app.services.attention_dispatcher import standing_request

    sid = agent.get("conversation_session_id")
    return bool(sid) and (posts_store.needs_reply(agent["id"], sid) or standing_request(sid))


def posts_waiting_count(agent: dict[str, Any]) -> int:
    """Posts kept back for the owner (held in quiet hours or not yet delivered)."""
    return (posts_store.count(agent["id"], posts_store.HELD)
            + posts_store.count(agent["id"], posts_store.PENDING))


def directory_entry(agent: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": agent["id"],
        "name": agent["name"],
        "conversation_session_id": agent.get("conversation_session_id"),
        "home_device_id": agent.get("home_device_id"),
        # Every worker picks the active agent by this stored value.
        "created_at": _stamp(agent.get("created_at")),
        "status": status(agent),
        "waiting_count": waiting_count(agent),
        # Absent from an older worker's copy, which readers take as false.
        "needs_reply": needs_reply(agent),
    }


def view(agent: dict[str, Any]) -> dict[str, Any]:
    entry = directory_entry(agent)
    out = {key: agent.get(key) for key in (
        "id", "name", "profile_id", "conversation_session_id", "home_device_id",
        "quiet_start", "quiet_end", "triage_model", "draft_model",
    )}
    out["created_at"] = entry["created_at"]
    updated = agent.get("updated_at")
    out["updated_at"] = updated.isoformat() if isinstance(updated, datetime) else updated
    out.update(status=entry["status"], waiting_count=entry["waiting_count"],
               needs_reply=entry["needs_reply"])
    return out


def publish() -> None:
    """Publish this worker's agent display copy as a shared setting.

    Only an active agent is published. Dormant without one: nothing is
    written, except that a copy published before this worker's agent was set
    aside is withdrawn (an empty list), so no worker shows it as the agent.
    Publishing never sets an agent aside (``settle`` does).
    Like ``watch_directory:``, a standalone worker (no network context)
    publishes nothing.
    """
    from app.network import engine

    ctx = engine.cached_context()
    if ctx is None:
        return
    key = DIRECTORY_PREFIX + ctx.device_id
    current = database.get_system_setting(key)
    agent = local_active()
    if agent is None:
        if current not in (None, "[]"):
            database.set_system_setting(key, "[]")
        return
    value = json.dumps([directory_entry(agent)], sort_keys=True)
    if current != value:
        database.set_system_setting(key, value)


def announce_change() -> None:
    """Have the owner's open screens read the agent again now.

    A post or a decided action changes whether it needs the owner without
    moving its chat's row, so the sidebar would lag the phone until its next
    poll. Never raises.
    """
    from app.core.global_events import global_events

    try:
        global_events.resources_changed(RESOURCE)
    except Exception:  # noqa: BLE001 - the sidebar also polls
        logger.debug("Agent change announcement failed", exc_info=True)


def cached_entries() -> list[dict[str, Any]]:
    """Every published agent display copy, with the device that published it."""
    from app.db.base import get_db

    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT key, value FROM system_settings WHERE key LIKE 'agent_directory:%%'")
        rows = c.fetchall()
    out = []
    for row in rows:
        try:
            items = json.loads(row["value"])
        except (TypeError, ValueError):
            continue
        device = str(row["key"])[len(DIRECTORY_PREFIX):]
        out.extend(dict(item, placement_device_id=device) for item in items if isinstance(item, dict))
    return out


# ---------------------------------------------------------------------------
# Entry points (API and peer control)
# ---------------------------------------------------------------------------

async def _broadcast_created(session_id: str) -> None:
    try:
        from app.core.sync_engine import sync_engine

        await sync_engine.broadcast_user_session_created(
            user_id="admin", session_id=session_id, source_device_id=None,
        )
    except Exception:  # noqa: BLE001 - the sidebar also refreshes on its own
        logger.warning("Could not announce the agent conversation", exc_info=True)


def _creation_lock() -> asyncio.Lock:
    """One creation at a time on this worker (per event loop)."""
    loop = asyncio.get_running_loop()
    lock = _CREATION_LOCKS.get(loop)
    if lock is None:
        lock = _CREATION_LOCKS[loop] = asyncio.Lock()
    return lock


_CREATION_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary())


def _local_answer() -> dict[str, Any]:
    """This worker's answer to a peer's "do you hold the agent?" read."""
    row = store.get_any_for_owner()
    if row is None:
        return {"agent": None, "claiming": False}
    if store.is_claim(row):
        return {"agent": None, "claiming": True}
    return {"agent": view(row), "claiming": False}


def _unfinished_row() -> tuple[dict[str, Any] | None, bool]:
    """The live row here, and whether creation still has to run for it."""
    row = store.get_any_for_owner()
    return row, row is None or store.is_claim(row)


def _holds_live_row() -> bool:
    """A claim, or an agent that is not set aside, is held here."""
    return store.get_any_for_owner() is not None


async def _survey() -> dict[str, Any]:
    """Ask every other worker on the account whether it holds the agent.

    Returns ``{agents, claims, failed}``: the agents reported (each with the
    ``placement_device_id`` that reported it), the labels of workers holding
    a creation claim, and a refusal message for each worker that could not
    answer. Every worker is asked even after one fails, so an unrelated
    offline worker never hides an agent that exists. A worker on an older
    version has no ``owner-agent`` action and so cannot hold an agent; its
    "unknown control action" counts as no agent. The synced directory is not
    proof that no agent exists and is not consulted here.
    """
    from app.network import control, runners

    out: dict[str, Any] = {"agents": [], "claims": [], "failed": []}
    listing = await run_sync(runners.directory)
    for row in listing["runners"]:
        if row.get("is_self"):
            continue
        label = row.get("device_name") or row["id"]
        offline = (f"Can't confirm no agent exists yet: {label} is offline. Bring it "
                   "online, or remove it from your account, then try again.")
        if not row.get("online"):
            out["failed"].append(offline)
            continue
        try:
            answer = await control.call(row["id"], CONTROL_ACTION, {"operation": "read"})
        except control.ControlRefused as exc:
            if not exc.unknown_action:
                out["failed"].append(f"Can't confirm no agent exists yet: {label} refused the check ({exc})")
            continue
        except control.RunnerUnreachable:
            # maybe-applied: "read" writes nothing on the peer; a lost answer still refuses.
            out["failed"].append(offline)
            continue
        agent = answer.get("agent")
        if isinstance(agent, dict):
            out["agents"].append(dict(agent, placement_device_id=agent.get("placement_device_id") or row["id"]))
        elif answer.get("claiming"):
            out["claims"].append({"device_id": row["id"], "label": label})
    return out


async def ensure_here(name: str | None = None) -> dict[str, Any]:
    """Create the agent on THIS worker, or return the active one.

    Creation is claim, then check, then finish: a claim row (no conversation)
    is inserted, every other worker is asked whether it holds the agent or a
    claim, and only when none does, and every worker answered, does the claim
    get its conversation. Of two workers creating at once, at least one sees
    the other's claim and backs off. A claim left by a crash is picked up by
    the next create here. Agents that meet later (pairing) are settled by
    setting the later one aside (``settle``), not here.
    """
    finished = False
    async with _creation_lock():
        row, unfinished = await run_sync(_unfinished_row)
        if unfinished:
            claim = row or await run_sync(_claim, name)
            try:
                survey = await _survey()
            except Exception:
                await run_sync(store.drop_claim, claim["id"])
                raise
            if survey["agents"] or survey["failed"] or survey["claims"]:
                await run_sync(store.drop_claim, claim["id"])
                if survey["agents"]:
                    return await _repaired(earliest(survey["agents"]))
                if survey["failed"]:
                    raise ValueError(survey["failed"][0])
                raise ValueError(f"The agent is being created on {survey['claims'][0]['label']} "
                                 "right now; try again in a moment")
            finished = await run_sync(_finish_claim, claim)
        agent, created = await run_sync(_ready_here)
    if created or finished:
        # After the claim's transaction committed, so the sidebar can load it.
        await _broadcast_created(agent["conversation_session_id"])
    await run_sync(publish)
    return await run_sync(view, agent)


async def read() -> dict[str, Any] | None:
    """The active agent: the full row here, a peer's display copy, or None."""
    agent = await run_sync(local_active)
    if agent:
        return await run_sync(view, agent)
    entry = await run_sync(remote_active)
    return dict(entry, remote=True) if entry else None


async def repair_here(agent_id: str) -> dict[str, Any] | None:
    """Give the live agent ``agent_id`` here a working chat; None when it isn't here.

    Never creates an agent: a caller forwarding on a display copy that has
    gone stale then carries on through the normal check and placement.
    Under the creation lock, so a retire here runs wholly before or after it.
    Only the control action calls this, never code already holding the lock
    (``ensure_here`` reaches a repair on another worker, over the network).
    """
    async with _creation_lock():
        agent = await run_sync(local_active)
        if agent is None or agent["id"] != agent_id:
            return None
        _sid, created = await run_sync(ensure_conversation, agent)
        agent = await run_sync(local_active)
    if agent is None or agent["id"] != agent_id:
        return None  # Set aside meanwhile (an account merge's settle pass).
    if created:
        await _broadcast_created(agent["conversation_session_id"])
        await run_sync(publish)
    return await run_sync(view, agent)


async def _ensure_on(target: str, known: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Ask ``target`` to ensure the agent.

    With ``known`` (a display copy) the call only repairs that exact agent:
    None when ``target`` no longer holds it, the copy itself when ``target``
    is offline.
    """
    from app.core import watch_placement
    from app.network import control

    body: dict[str, Any] = {"operation": "ensure"}
    if known is not None:
        body["agent_id"] = known["id"]
    try:
        answer = await control.call(target, CONTROL_ACTION, body)
    except control.ControlRefused as exc:
        label = await run_sync(watch_placement.label, target)
        if exc.unknown_action:
            # Never fall back to another home: the owner chose this one.
            raise ValueError(f"{label} needs an AI Shuffle update before it can hold the agent. "
                             "Update it, or choose another worker.") from exc
        raise ValueError(str(exc)) from exc
    except control.RunnerUnreachable as exc:
        # maybe-applied: "ensure" is idempotent on the target (a retry returns the
        # agent or claim it made), and every later create surveys that worker first.
        if known is not None:
            return dict(known, remote=True)
        label = await run_sync(watch_placement.label, target)
        raise ValueError(f"The agent's worker {label} is unavailable; try again when it is online") from exc
    agent = answer.get("agent") if isinstance(answer, dict) else None
    return dict(agent, remote=True) if isinstance(agent, dict) else None


async def _repaired(found: dict[str, Any]) -> dict[str, Any]:
    """An agent another worker reported, after its home repaired the chat.

    Offline, or gone meanwhile: the reported view, as GET would show it.
    """
    return await _ensure_on(found["placement_device_id"], found) or dict(found, remote=True)


async def ensure(worker_id: str | None = None) -> dict[str, Any]:
    """Create the agent explicitly, or return the active one."""
    from app.core import watch_placement

    if await run_sync(_holds_live_row):
        return await ensure_here()
    # From here this worker holds no agent (none, or only a set-aside one).
    known = await run_sync(remote_active)
    if known:
        # Its holder replaces a deleted conversation; offline, its copy is
        # returned. A holder without that agent creates nothing, and the
        # normal check and placement below decide.
        repaired = await _ensure_on(known["placement_device_id"], known)
        if repaired is not None:
            return repaired
    survey = await _survey()
    if survey["agents"]:
        return await _repaired(earliest(survey["agents"]))
    if survey["failed"]:
        raise ValueError(survey["failed"][0])
    if survey["claims"]:
        # Its holder finishes the claim it holds.
        return await _ensure_on(survey["claims"][0]["device_id"])
    target = await run_sync(watch_placement.resolve, worker_id)
    if watch_placement.local(target):
        return await ensure_here()
    return await _ensure_on(target)


# ---------------------------------------------------------------------------
# Retiring the agent (the owner's way back)
# ---------------------------------------------------------------------------
#
# Retiring sets the agent aside exactly as ``settle`` does after a merge
# (``owner_agents.set_aside``, permanent): every reader here then treats this
# worker as holding no agent, its conversation becomes an ordinary chat, and
# the next ``ensure`` creates a fresh agent with a fresh conversation (the
# one-live-row index ignores set-aside rows). Its duties stop and its
# undelivered posts are dropped. Alert watches the owner made in the
# conversation are ordinary watches (no ``agent_duties`` row) and stay.

RETIRED_REASON = "The agent was retired"
#: Shown on the duties of an agent ``settle`` set aside after an account merge.
SET_ASIDE_REASON = "Your agent on another worker took over after the accounts were joined"


def _retired_counts(done: dict[str, Any]) -> str:
    """``owner_agents.retire``'s result for the log, in plain words."""
    duties, posts = len(done["stopped"]), int(done["dropped"])
    actions = int(done.get("cancelled") or 0)
    return (f"{duties} dut{'y' if duties == 1 else 'ies'} stopped, "
            f"{posts} undelivered post{'' if posts == 1 else 's'} dropped, "
            f"{actions} open action{'' if actions == 1 else 's'} cancelled")

#: Agent ids this worker retired on their home worker, hidden from
#: ``member_entries`` until the home worker's withdrawn copy syncs here.
_RETIRED_HERE: set[str] = set()


def _retire_local(agent_id: str | None = None) -> bool:
    """Retire this worker's active agent (blocking); True when this call did.

    With ``agent_id``, only that agent: a forwarded request on a stale copy
    retires nothing. Setting it aside, stopping its duties and dropping its
    undelivered posts commit together (``owner_agents.retire``): if any of it
    fails, none of it happened and the agent is still there to retire again.
    """
    agent = local_active()
    if agent is None or (agent_id is not None and agent["id"] != agent_id):
        return False
    done = store.retire(agent["id"], RETIRED_REASON)
    if done is None:
        return False
    logger.info("Owner agent %s retired by the owner (%s)", agent["id"], _retired_counts(done))
    return True


async def retire_here(agent_id: str | None = None) -> dict[str, Any]:
    """Retire the agent this worker holds; ``{"retired": bool}``, idempotent."""
    from app.core.watch_manager import watch_manager

    async with _creation_lock():  # Never beside a creation or a repair here.
        retired = await run_sync(_retire_local, agent_id)
    # Every time, not only when this call retired: a retire whose commit
    # landed just before a crash still withdraws the copy when asked again.
    await run_sync(publish)
    watch_manager.notify()
    return {"retired": retired}


async def retire() -> dict[str, Any]:
    """The owner retires the agent, wherever it lives (``DELETE /owner/agent``).

    On its home worker it is retired here; elsewhere the request goes to the
    home worker, as creation does. Raises ``ValueError`` (a sentence for the
    owner) when the home worker is offline or too old. No active agent
    answers ``{"retired": False}``.
    """
    from app.core import watch_placement
    from app.network import control

    known = None if await run_sync(local_active) is not None else await run_sync(remote_active)
    if known is None:
        # Held here, or held nowhere (which still withdraws this worker's copy).
        return await retire_here()
    target = known["placement_device_id"]
    try:
        answer = await control.call(target, CONTROL_ACTION, {"operation": "retire", "agent_id": known["id"]})
    except control.ControlRefused as exc:
        label = await run_sync(watch_placement.label, target)
        if exc.unknown_action:
            raise ValueError(f"{label} needs an AI Shuffle update before its agent can be retired. "
                             "Update it, then try again.") from exc
        raise ValueError(str(exc)) from exc
    except control.RunnerUnreachable as exc:
        # maybe-applied: retiring is idempotent on the home worker; asking again answers cleanly.
        label = await run_sync(watch_placement.label, target)
        raise ValueError(f"The agent's worker {label} is offline. Bring it online, "
                         "then retire the agent again.") from exc
    retired = answer.get("retired") if isinstance(answer, dict) else None
    if not isinstance(retired, bool):
        raise ValueError(f"{await run_sync(watch_placement.label, target)} gave an answer this "
                         "worker could not read; try again.")
    # Either answer from its home worker means that agent is no longer active
    # there: retired now, or earlier (a lost answer, another worker first).
    # A set-aside agent never comes back, so hide its copy until the home
    # worker's withdrawn copy syncs here.
    _RETIRED_HERE.add(known["id"])
    return {"retired": retired}


# ---------------------------------------------------------------------------
# Renaming the agent
# ---------------------------------------------------------------------------

NAME_MAX = 80  # As the ordinary agents' names (``AgentIdentity``).
#: What a worker that predates an operation of ``handle`` refuses it with.
UNKNOWN_OPERATION = "Unknown owner agent control operation"


def clean_name(value: Any) -> str:
    """The name the owner typed, trimmed; ``ValueError`` when it can't be one."""
    name = value.strip() if isinstance(value, str) else ""
    if not 1 <= len(name) <= NAME_MAX:
        raise ValueError(f"The agent's name must be 1 to {NAME_MAX} characters")
    kinds = {unicodedata.category(char) for char in name}
    if kinds & {"Cc", "Cs", "Zl", "Zp"} or kinds <= {"Cf"}:
        raise ValueError("The agent's name must be one line of ordinary characters")
    return name


#: Agents this worker renamed on their home worker: ``id -> (new name, names its
#: copy here may still show, when to stop)``. The old name must not come back
#: on the row while the home worker's new copy is on its way.
_RENAMED_HERE: dict[str, tuple[str, frozenset[str], float]] = {}
RENAME_SYNC_SECONDS = 30


def _renamed(entry: dict[str, Any]) -> dict[str, Any]:
    """``entry`` under the name given to it here, until its new copy arrives."""
    agent_id = str(entry.get("id"))
    held = _RENAMED_HERE.get(agent_id)
    if held is None:
        return entry
    name, stale, until = held
    if entry.get("name") in stale and clock.monotonic() < until:
        return dict(entry, name=name)
    _RENAMED_HERE.pop(agent_id, None)
    return entry


def _rename_local(agent_id: str | None, name: str) -> dict[str, Any] | None:
    """Rename this worker's active agent (blocking); its new row, or None.

    With ``agent_id``, only that agent, as ``_retire_local``.
    """
    agent = local_active()
    if agent is None or (agent_id is not None and agent["id"] != agent_id):
        return None
    row = store.update_settings(agent["id"], {"name": name})
    if row is not None:
        publish()
    return row


async def rename_here(agent_id: str | None, name: str) -> dict[str, Any] | None:
    """Rename the agent this worker holds; its view, or None when it isn't here."""
    from app.core.agent_settings import retitle_conversation

    async with _creation_lock():  # Never beside a repair, which titles a new chat.
        row = await run_sync(_rename_local, agent_id, name)
    if row is None:
        return None
    await retitle_conversation(row["conversation_session_id"], row["name"])
    announce_change()
    return await run_sync(view, row)


async def rename(name: str) -> dict[str, Any]:
    """The owner renames the agent, wherever it lives (``PATCH /owner/agent``).

    Goes to the home worker as ``retire`` does, and raises ``ValueError`` (a
    sentence for the owner) when there is no agent, or its worker is offline
    or too old; nothing is renamed then.
    """
    from app.core import watch_placement
    from app.core.agent_settings import retitle_conversation
    from app.network import control

    name = clean_name(name)
    gone = "There is no agent to rename. It may have been retired."
    known = None if await run_sync(local_active) is not None else await run_sync(remote_active)
    if known is None:
        renamed = await rename_here(None, name)
        if renamed is None:
            raise ValueError(gone)
        return renamed
    target = known["placement_device_id"]
    try:
        answer = await control.call(
            target, CONTROL_ACTION, {"operation": "rename", "agent_id": known["id"], "name": name})
    except control.ControlRefused as exc:
        # A worker without this route still has the action, just not the operation.
        if exc.unknown_action or UNKNOWN_OPERATION in str(exc):
            label = await run_sync(watch_placement.label, target)
            raise ValueError(f"{label} needs an AI Shuffle update before its agent can be renamed. "
                             "Update it, then try again.") from exc
        raise ValueError(str(exc)) from exc
    except control.RunnerUnreachable as exc:
        label = await run_sync(watch_placement.label, target)
        if control.may_have_applied(exc):
            raise ValueError(f"The agent's worker {label} did not confirm the new name. Check the "
                             "name in a moment, and rename the agent again if it is the old one.") from exc
        raise ValueError(f"The agent's worker {label} is offline. Bring it online, "
                         "then rename the agent again.") from exc
    agent = answer.get("agent") if isinstance(answer, dict) else None
    if not isinstance(agent, dict):
        raise ValueError(gone)
    _name, stale, _until = _RENAMED_HERE.get(known["id"], ("", frozenset(), 0.0))
    _RENAMED_HERE[known["id"]] = (name, (stale | {str(known.get("name"))}) - {name},
                                  clock.monotonic() + RENAME_SYNC_SECONDS)
    # This worker's copy of the chat follows now, as after any rename.
    if agent.get("conversation_session_id"):
        await retitle_conversation(agent["conversation_session_id"], name)
    return dict(agent, remote=True)


async def handle(body: dict[str, Any], from_device: str) -> dict[str, Any]:
    """Authenticated owner-worker control for the agent.

    ``read`` reports whether this worker holds the agent or a creation claim;
    ``ensure`` creates the agent here (after checking every other worker), or
    with ``agent_id`` only repairs that agent and answers ``None`` when it is
    not held here; ``retire`` with ``agent_id`` retires that agent if this
    worker holds it; ``rename`` with ``agent_id`` and ``name`` renames that
    agent and answers ``None`` when it is not held here; ``actions`` lists its pending actions and ``decide``
    decides one (``agent_actions.handle_control``).
    """
    operation = body.get("operation")
    if operation in ("actions", "decide"):
        from app.core import agent_actions

        return await agent_actions.handle_control(body, from_device)
    if operation == "read":
        return await run_sync(_local_answer)
    if operation == "ensure":
        if body.get("agent_id"):
            return {"agent": await repair_here(str(body["agent_id"]))}
        return {"agent": await ensure_here()}
    if operation == "retire":
        agent_id = body.get("agent_id")
        if not isinstance(agent_id, str) or not agent_id:
            raise ValueError("agent_id is required to retire the agent")
        return await retire_here(agent_id)
    if operation == "rename":
        agent_id = body.get("agent_id")
        if not isinstance(agent_id, str) or not agent_id:
            raise ValueError("agent_id is required to rename the agent")
        return {"agent": await rename_here(agent_id, clean_name(body.get("name")))}
    raise ValueError(UNKNOWN_OPERATION)

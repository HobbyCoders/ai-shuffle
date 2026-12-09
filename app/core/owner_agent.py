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
proof that no agent exists.
"""

from __future__ import annotations

import asyncio
import json
import logging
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
CONTROL_ACTION = "owner-agent"
STATUS_IDLE = "idle"
STATUS_WORKING = "working"
STATUS_QUIET = "quiet"
MOVE_REFUSAL = ("This is the agent's conversation. It stays on the agent's worker "
                "and can't be moved or unpinned.")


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


def _create_conversation(profile_id: str, name: str) -> str:
    """A visible no-project owner chat pinned to this worker."""
    session_id = str(uuid.uuid4())
    database.create_session(
        session_id,
        profile_id,
        title=name,
        mode="chat",
        is_active=True,
        target_instance_id=assistant_id(),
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
        # A concurrent caller may have replaced it already: keep theirs.
        keep_winner = bool(winner and winner != current and _usable(winner))
        if not keep_winner:
            conn.cursor().execute(
                "UPDATE owner_agents SET conversation_session_id=%s,profile_id=%s,"
                "updated_at=NOW() WHERE id=%s", (fresh, profile_id, agent["id"]),
            )
    if keep_winner:
        database.delete_session(fresh)
        return winner, False
    logger.info("Owner agent %s has a new conversation %s", agent["id"], fresh)
    return fresh, True


def _claim(name: str | None) -> dict[str, Any]:
    return store.claim(
        profile_id=_profile_id(None), home_device_id=_home_device_id(),
        name=name or store.DEFAULT_NAME,
    )


def _finish_claim(claim: dict[str, Any]) -> None:
    """Give a claim its conversation, making it the agent."""
    profile_id = _profile_id(claim.get("profile_id"))
    session_id = _create_conversation(profile_id, claim.get("name") or store.DEFAULT_NAME)
    if not store.finish_claim(claim["id"], session_id, profile_id):
        database.delete_session(session_id)
        return
    logger.info("Created the owner agent %s with conversation %s", claim["id"], session_id)


def _ready_here() -> tuple[dict[str, Any], bool]:
    """The finished agent here with a live conversation: ``(agent, created)``."""
    agent = store.get_for_owner()
    if agent is None:
        raise ValueError("Creating the agent was interrupted; try again")
    _sid, created = ensure_conversation(agent)
    return store.get(agent["id"]), created


def is_conversation(session_id: str | None) -> bool:
    """Whether ``session_id`` is the agent's conversation (here or published)."""
    if not session_id:
        return False
    agent = store.get_for_owner()
    if agent and agent.get("conversation_session_id") == session_id:
        return True
    return any(entry.get("conversation_session_id") == session_id for entry in cached_entries())


def refuse_move(session_id: str | None) -> None:
    """Refuse to move or unpin the agent's conversation off its home worker."""
    if is_conversation(session_id):
        raise ValueError(MOVE_REFUSAL)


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
    """Posts kept back for the owner (held in quiet hours or not yet delivered)."""
    return (posts_store.count(agent["id"], posts_store.HELD)
            + posts_store.count(agent["id"], posts_store.PENDING))


def directory_entry(agent: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": agent["id"],
        "name": agent["name"],
        "conversation_session_id": agent.get("conversation_session_id"),
        "home_device_id": agent.get("home_device_id"),
        "status": status(agent),
        "waiting_count": waiting_count(agent),
    }


def view(agent: dict[str, Any]) -> dict[str, Any]:
    entry = directory_entry(agent)
    out = {key: agent.get(key) for key in (
        "id", "name", "profile_id", "conversation_session_id", "home_device_id",
        "quiet_start", "quiet_end", "triage_model", "draft_model", "daily_cap_usd",
    )}
    for key in ("created_at", "updated_at"):
        value = agent.get(key)
        out[key] = value.isoformat() if isinstance(value, datetime) else value
    out.update(status=entry["status"], waiting_count=entry["waiting_count"])
    return out


def publish() -> None:
    """Publish this worker's agent display copy as a shared setting.

    Dormant without an agent: nothing is written. Like ``watch_directory:``,
    a standalone worker (no network context) publishes nothing.
    """
    from app.network import engine

    agent = store.get_for_owner()
    if agent is None:
        return
    ctx = engine.cached_context()
    if ctx is None:
        return
    value = json.dumps([directory_entry(agent)], sort_keys=True)
    key = DIRECTORY_PREFIX + ctx.device_id
    if database.get_system_setting(key) != value:
        database.set_system_setting(key, value)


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


def _peer_entry() -> dict[str, Any] | None:
    """An agent published by another current member of the network."""
    from app.network import runners

    members = {row["id"] for row in runners.directory()["runners"] if not row["is_self"]}
    for entry in cached_entries():
        if entry["placement_device_id"] in members:
            return entry
    return None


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


async def _survey() -> dict[str, Any] | None:
    """Ask every other worker on the account whether it holds the agent.

    Returns the first worker that holds the agent or a creation claim, as
    ``{device_id, label, agent, claiming}``, or None when none does. Raises
    ``ValueError`` naming a worker that cannot answer: creation must not go
    ahead on a guess. A worker on an older version has no ``owner-agent``
    action and so cannot hold an agent; its "unknown control action" counts
    as no agent. The synced directory is display only and is not consulted.
    """
    from app.network import control, runners

    listing = await run_sync(runners.directory)
    for row in listing["runners"]:
        if row.get("is_self"):
            continue
        label = row.get("device_name") or row["id"]
        offline = (f"Can't confirm no agent exists yet: {label} is offline. Bring it "
                   "online, or remove it from your account, then try again.")
        if not row.get("online"):
            raise ValueError(offline)
        try:
            answer = await control.call(row["id"], CONTROL_ACTION, {"operation": "read"})
        except control.ControlRefused as exc:
            if exc.unknown_action:
                continue
            raise ValueError(f"Can't confirm no agent exists yet: {label} refused the check ({exc})") from exc
        except control.RunnerUnreachable as exc:
            raise ValueError(offline) from exc
        if answer.get("agent") or answer.get("claiming"):
            return {"device_id": row["id"], "label": label,
                    "agent": answer.get("agent"), "claiming": bool(answer.get("claiming"))}
    return None


async def ensure_here(name: str | None = None) -> dict[str, Any]:
    """Create the agent on THIS worker, or return the one that exists.

    Creation is claim, then check, then finish: a claim row (no conversation)
    is inserted, every other worker is asked whether it holds the agent or a
    claim, and only when none does does the claim get its conversation. Of two
    workers creating at once, at least one sees the other's claim and backs
    off, so the account never ends with two agents. A claim left by a crash is
    picked up by the next create here.
    """
    async with _creation_lock():
        row = await run_sync(store.get_any_for_owner)
        if row is None or store.is_claim(row):
            claim = row or await run_sync(_claim, name)
            try:
                found = await _survey()
            except Exception:
                await run_sync(store.drop_claim, claim["id"])
                raise
            if found:
                await run_sync(store.drop_claim, claim["id"])
                if found["agent"]:
                    return dict(found["agent"], remote=True)
                raise ValueError(f"The agent is being created on {found['label']} right now; "
                                 "try again in a moment")
            await run_sync(_finish_claim, claim)
        agent, created = await run_sync(_ready_here)
    if created:
        await _broadcast_created(agent["conversation_session_id"])
    await run_sync(publish)
    return await run_sync(view, agent)


async def read() -> dict[str, Any] | None:
    """The agent: the full row here, a peer's display copy, or None."""
    agent = await run_sync(store.get_for_owner)
    if agent:
        return await run_sync(view, agent)
    entry = await run_sync(_peer_entry)
    return dict(entry, remote=True) if entry else None


async def _ensure_on(target: str) -> dict[str, Any]:
    from app.core import watch_placement
    from app.network import control

    try:
        answer = await control.call(target, CONTROL_ACTION, {"operation": "ensure"})
    except control.ControlRefused as exc:
        label = await run_sync(watch_placement.label, target)
        if exc.unknown_action:
            # Never fall back to another home: the owner chose this one.
            raise ValueError(f"{label} needs an AI Shuffle update before it can hold the agent. "
                             "Update it, or choose another worker.") from exc
        raise ValueError(str(exc)) from exc
    except control.RunnerUnreachable as exc:
        label = await run_sync(watch_placement.label, target)
        raise ValueError(f"The agent's worker {label} is unavailable; try again when it is online") from exc
    return dict(answer["agent"], remote=True)


async def ensure(worker_id: str | None = None) -> dict[str, Any]:
    """Create the agent explicitly, or return the one that already exists."""
    from app.core import watch_placement

    if await run_sync(store.get_any_for_owner):
        return await ensure_here()
    found = await _survey()
    if found:
        # Its holder returns it, or finishes the claim it holds.
        return await _ensure_on(found["device_id"])
    target = await run_sync(watch_placement.resolve, worker_id)
    if watch_placement.local(target):
        return await ensure_here()
    return await _ensure_on(target)


async def handle(body: dict[str, Any], from_device: str) -> dict[str, Any]:
    """Authenticated owner-worker control for the agent.

    ``read`` reports whether this worker holds the agent or a creation claim;
    ``ensure`` creates the agent here (after checking every other worker).
    """
    operation = body.get("operation")
    if operation == "read":
        return await run_sync(_local_answer)
    if operation == "ensure":
        return {"agent": await ensure_here()}
    raise ValueError("Unknown owner agent control operation")

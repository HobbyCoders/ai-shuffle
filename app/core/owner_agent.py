"""The owner's always-on agent and its one conversation (issue #2261, phase 1).

Nothing here runs until the owner explicitly creates the agent: ``ensure`` is
called only by ``POST /api/v1/owner/agent``. The agent lives on one always-on
worker, chosen as watch placement chooses one. Its conversation is an ordinary
no-project owner chat pinned to that worker. Duties and posts point at the
agent row, so a deleted conversation is replaced and the agent survives.

Other workers learn about the agent from the display copy published as the
shared setting ``agent_directory:<device_id>``.
"""

from __future__ import annotations

import json
import logging
import uuid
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


def ensure_conversation(agent: dict[str, Any]) -> tuple[str, bool]:
    """The agent's conversation id, making a fresh one if it was deleted.

    Returns ``(session_id, created)``. Only the agent's home worker calls this.
    """
    current = agent.get("conversation_session_id")
    if current and database.get_session(current):
        return current, False
    profile_id = _profile_id(agent.get("profile_id"))
    fresh = _create_conversation(profile_id, agent.get("name") or store.DEFAULT_NAME)
    from app.db.base import get_db

    with get_db() as conn:
        row = store.lock(agent["id"], conn) or {}
        winner = row.get("conversation_session_id")
        # A concurrent caller may have replaced it already: keep theirs.
        keep_winner = bool(winner and winner != current and database.get_session(winner))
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


def ensure_local(name: str | None = None) -> tuple[dict[str, Any], bool]:
    """Create the agent on THIS worker, or return the existing one.

    Returns ``(agent, conversation_created)``.
    """
    existing = store.get_for_owner()
    if existing:
        _sid, created = ensure_conversation(existing)
        return store.get(existing["id"]), created
    profile_id = _profile_id(None)
    agent_name = name or store.DEFAULT_NAME
    session_id = _create_conversation(profile_id, agent_name)
    agent = store.create(
        profile_id=profile_id, conversation_session_id=session_id,
        home_device_id=_home_device_id(), name=agent_name,
    )
    if agent["conversation_session_id"] != session_id:
        # Another request created the agent first; keep its conversation only.
        database.delete_session(session_id)
        _sid, created = ensure_conversation(agent)
        return store.get(agent["id"]), created
    logger.info("Created the owner agent %s with conversation %s", agent["id"], session_id)
    return agent, True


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


async def ensure_here(name: str | None = None) -> dict[str, Any]:
    agent, created = await run_sync(ensure_local, name)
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


async def ensure(worker_id: str | None = None) -> dict[str, Any]:
    """Create the agent explicitly, or return the one that already exists."""
    from app.core import watch_placement
    from app.network import control

    if await run_sync(store.get_for_owner):
        return await ensure_here()
    target = None
    peer = await run_sync(_peer_entry)
    if peer:
        target = peer["placement_device_id"]
    else:
        target = await run_sync(watch_placement.resolve, worker_id)
        if watch_placement.local(target):
            return await ensure_here()
    try:
        answer = await control.call(target, CONTROL_ACTION, {"operation": "ensure"})
    except control.RunnerUnreachable as exc:
        label = await run_sync(watch_placement.label, target)
        raise ValueError(f"The agent's worker {label} is unavailable; try again when it is online") from exc
    return dict(answer["agent"], remote=True)


async def handle(body: dict[str, Any], from_device: str) -> dict[str, Any]:
    """Authenticated owner-worker control: create the agent on this worker."""
    if body.get("operation") == "ensure":
        return {"agent": await ensure_here()}
    raise ValueError("Unknown owner agent control operation")

"""
Session helper functions, models, and shared state.

Extracted from sessions.py for maintainability.
"""

from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import HTTPException, Request, status
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, StrictBool, field_validator

import threading
import time

from app.core import streaming_status
from app.db import database
from app.db.async_database import run_sync
from app.db.event_blocks import DamagedBlockError
from app.db.api_users import get_api_users_by_ids
from app.db.tags import get_tags_for_sessions
from app.db.background_tasks import get_running_task_presence
from app.db.turns import latest_turn_outcomes
from app.db.sessions import get_fork_info_for_sessions
from app.db.projects import get_projects_by_ids
from app.db.projects_v2 import (
    get_projects_v2_by_ids,
    get_projects_v2_by_origins,
)
from app.api.auth import get_api_user_from_request

import logging
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Throttle for session sync — at most once per 60 s per project
# ---------------------------------------------------------------------------
_SESSION_SYNC_THROTTLE_S = 60.0
_last_sync_times: dict[str, float] = {}  # project_id -> monotonic timestamp


# ---------------------------------------------------------------------------
# Request / Response models
# ---------------------------------------------------------------------------

class BatchDeleteRequest(BaseModel):
    """Request body for batch delete operation"""
    session_ids: List[str]


class SessionActiveUpdate(BaseModel):
    """Request body for setting a session's active status"""
    is_active: bool
    #: Decode-only: True means Settle; False/None use explicit is_active.
    #: Neither value restores old work or clears an explicit user Stop.
    archived: Optional[bool] = None
    #: Snooze: with ``is_active=False``, the time (ISO-8601 with a timezone)
    #: the chat goes back to Active on its own. Must be in the future.
    #: Activating or settling without it clears any snooze.
    snoozed_until: Optional[datetime] = None


class SessionImportResponse(BaseModel):
    """Response for session import"""
    session_id: str
    title: Optional[str]
    message_count: int
    status: str


class ImportJSONLRequest(BaseModel):
    """Request body for importing a JSONL session"""
    jsonl_path: str
    profile_id: Optional[str] = None
    project_id: Optional[str] = None


class ImportJSONLResponse(BaseModel):
    """Response for JSONL session import"""
    session_id: str
    sdk_session_id: str
    title: Optional[str]
    message_count: int
    status: str


class ForkSessionRequest(BaseModel):
    """Request body for forking a session.

    ``message_index`` is optional: omit it (or send ``null``) to fork the
    ENTIRE conversation — the sessions-board "Fork" action, which duplicates a
    whole session rather than branching from a specific message. When provided,
    the fork happens up to and including that 0-based display-message index.
    """
    message_index: Optional[int] = None
    #: Fork onto this worker instead of the one that runs the chat: the fork
    #: is made there, then moved like "Move to another worker".
    target_instance_id: Optional[str] = None


class ForkSessionResponse(BaseModel):
    """Response for session fork"""
    session_id: str
    title: Optional[str]
    parent_session_id: str
    fork_point_message_index: int
    message_count: int
    status: str
    #: The fork's own branch, when it got its own checkout.
    branch: Optional[str] = None
    #: Set when a fork to another worker was made but could not be moved
    #: there: the fork stays on the worker that runs the parent chat.
    move_error: Optional[str] = None


class AdoptRequest(BaseModel):
    """Request body for POST /sessions/{id}/adopt.

    Empty / omitted body is pin-to-here (today's Resume here). ``follow=true``
    is unpin: take ownership here and drop the sticky placement pin.
    """
    follow: bool = False


class AdoptSessionResponse(BaseModel):
    """Response for the cross-device 'Resume here' adopt action.

    ``adopted`` is True when ownership was re-pointed to this install; False
    when the session was already local (a no-op — the caller just opens it).
    ``status`` is ``adopted``, ``already_local``, or ``unpinned``.
    """
    session_id: str
    instance_id: str
    adopted: bool
    status: str


class MoveSessionRequest(BaseModel):
    """Request body for the push-direction 'Move to device' action.

    ``target_instance_id`` is the install id (``installs.id`` /
    ``sessions.instance_id``) that should own the session from here on.
    """
    target_instance_id: str = Field(..., min_length=1)


class QueueMoveRequest(BaseModel):
    """Request body for "Move when this turn ends" (POST /sessions/{id}/handoff).

    ``target_instance_id`` names the destination worker; omitted, it is this
    worker ("Resume here"). ``stop`` stops the chat's work first, as the Stop
    button does, then moves ("Stop and move now").
    """
    target_instance_id: Optional[str] = Field(default=None, max_length=200)
    stop: bool = False


class MoveSessionResponse(BaseModel):
    """Response for the cross-device 'Move to device' action.

    ``moved`` is True when ownership was re-pointed to the target; False when the
    session already belonged to it (a no-op). ``instance_id`` is the owner AFTER
    the call. ``pending_live_run`` stays on the wire as ``false``: a live run
    409s instead of queueing the move (turn-end persist would otherwise restore
    the old disk's ``sdk_session_id``).
    """
    session_id: str
    instance_id: str
    moved: bool
    status: str
    pending_live_run: bool = False


class CreateWorktreeSessionRequest(BaseModel):
    """Request body for creating a session with a worktree"""
    # XOR with project_v2_id — exactly one is required (400 if both/neither).
    project_id: Optional[str] = None
    project_v2_id: Optional[str] = None
    branch_name: str
    # None (or blank) forks a new branch from the repository's own default
    # branch, resolved by the worker that holds the checkout.
    base_branch: Optional[str] = None
    profile_id: Optional[str] = None
    create_new_branch: bool = False  # False = use existing branch, True = create new branch
    # Optional first-prompt kickoff — when ``prompt`` is set the backend
    # persists the user message, migrates any pending uploads into the new
    # worktree, and submits a durable first turn, so the query runs server-side
    # regardless of WS state.
    prompt: Optional[str] = None
    # The sender's command identity for ``prompt`` (``client-`` + 32 hex, as on
    # a WebSocket query). It is stamped on the first turn so the transcript's
    # ``message.user`` matches the sender's local row by id, not by text: the
    # stored prompt names the checkout's copy of each upload (#1351).
    client_message_id: Optional[str] = None
    # What the user typed in ``prompt`` when the app wrote the rest of it.
    owner_words: Optional[str] = None
    # The composer's run picks (model, effort, permission mode, ...). With a
    # prompt they ride the first turn; without one they are stored on the new
    # session as its run binding, the same values that turn would have stored.
    overrides: Optional[dict] = None
    pending_upload_paths: Optional[List[str]] = None
    # Composer device pick. When set to another install's id the session is
    # created PINNED to it: no local checkout is materialized, a durable
    # ``ensure_worktree`` git op is queued for that install instead, and any
    # ``pending_upload_paths`` travel as upload blobs on the first turn. The
    # response's ``worktree_path`` is None for a remote target — the path does
    # not exist on this machine and never will.
    target_instance_id: Optional[str] = None
    # Away as picked in the composer: stored with the chat, before any turn.
    away_mode: Optional[StrictBool] = None

    @field_validator("base_branch")
    @classmethod
    def _blank_base_is_default(cls, value: Optional[str]) -> Optional[str]:
        return (value or "").strip() or None


class WorktreeSessionResponse(BaseModel):
    """Response for worktree session creation"""
    session_id: str
    # Legacy worktree row id — NULL on the v2 branch-intake path (a NEW branch
    # session has no legacy worktree row; it records only sessions.branch and its
    # deterministic checkout is materialized lazily at spawn).
    worktree_id: Optional[str] = None
    branch_name: str
    # None: a new branch forked from the repository's default branch.
    base_branch: Optional[str] = None
    # The materialized checkout path (v2) or the legacy worktree path.
    worktree_path: Optional[str] = None
    status: str
    # True when ``prompt`` was provided and the backend has already submitted
    # the first turn. Frontend uses this flag to skip sending a redundant WS
    # ``query`` message.
    query_started: bool = False
    upload_migration_errors: Optional[List[str]] = None
    # What was stored: False when the worker that runs the chat can't take it.
    away_mode: bool = False


class ChatMayExist(HTTPException):
    """A create that failed with its chat perhaps made: the worker that runs it
    was reached and its answer was lost, or the chat is stored here."""


class CreateChatRoute(APIRoute):
    """A route that creates a chat. A refusal says that no chat was made
    (``not_created``), so its sender may use the draft's one-time picks again.
    Anything else, :class:`ChatMayExist` or a server error, does not say so."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def run(request: Request):
            try:
                return await handler(request)
            except ChatMayExist:
                raise
            except HTTPException as exc:
                return JSONResponse({"detail": exc.detail, "not_created": True},
                                    status_code=exc.status_code, headers=exc.headers)

        return run


LEGACY_WORKTREE_ELSEWHERE = "A legacy worktree cannot be moved to another runner."


def legacy_worktree_fields(project_id: Optional[str], worktree_id: str) -> Dict[str, Any]:
    """What a new chat stores to run in a legacy worktree of its project.

    Shared by both creates without a new checkout: ``POST /sessions`` and a
    first message on the chat socket. Blocking.
    """
    if not project_id:
        raise HTTPException(400, "A worktree needs its project_id.")
    worktree = database.get_worktree(worktree_id)
    repository = database.get_git_repository_by_project(project_id)
    if not worktree or not repository or worktree.get("repository_id") != repository.get("id"):
        raise HTTPException(404, "Worktree not found in this project.")
    return {
        "worktree_id": worktree_id,
        # The branch is what the chat's folder is resolved from.
        "worktree_branch": worktree["branch_name"],
        "worktree_path": worktree["worktree_path"],
    }


async def stored_away(asked: Optional[bool], session_id: str) -> bool:
    """Whether a chat created with Away on has it, for the reply to its sender.

    Its owner may be a worker too old to take Away with the create
    (``control.create_session`` then unset it here); the composer says so.
    """
    row = await run_sync(database.get_session, session_id) if asked else None
    return bool((row or {}).get("away_mode"))


# ---------------------------------------------------------------------------
# Transcript parsing
# ---------------------------------------------------------------------------

def parse_session_history_via_store(
    sdk_session_id: str, working_dir: str, *, use_cache: bool = True,
    heal_from_jsonl: bool = True,
) -> tuple[list, dict]:
    """Parse a session transcript from the Postgres session store (postgres_only).

    Synchronous (call via ``run_sync``). Builds a sync ``store_loader`` over
    the session-store reader functions that matches entries on ``session_id`` (+subpath) ALONE —
    the stored ``project_key`` is the on-disk folder name and diverges from any
    cwd-derived key, so we never reconstruct it (see
    ``app/core/pg_session_store.py``). Delegates to
    :func:`app.core.jsonl_parser.parse_session_history_from_store`, which runs
    the entries through the SAME transform as the JSONL path. Returns the same
    ``(messages, usage_data)`` shape as ``parse_session_history``.

    ``use_cache=False`` forces a fresh parse straight from the store entries,
    bypassing ``_store_parse_cache``.
    ``heal_from_jsonl=False`` skips the store-miss JSONL backfill.
    """
    from app.core.pg_session_store import (
        _load_entries_by_session_id_sync,
        _store_version_by_session_id_sync,
        lazy_backfill_session_from_jsonl,
    )
    from app.core.jsonl_parser import parse_session_history_from_store

    # Store miss → almost always a pre-cutover session whose JSONL was never
    # bulk-backfilled before the postgres_only flip. Heal the store from the
    # local JSONL before parsing so the chat renders its history instead of
    # empty. Guarded inside (count, summary tombstone, JSONL idle-mtime,
    # advisory lock) so it is a cheap no-op for new/live/stored sessions.
    count, _ = _store_version_by_session_id_sync(sdk_session_id)
    if count == 0 and heal_from_jsonl:
        lazy_backfill_session_from_jsonl(sdk_session_id, working_dir)

    def _store_loader(session_id: str, subpath: Optional[str] = None) -> list:
        return _load_entries_by_session_id_sync(session_id, subpath)

    def _store_version_loader(session_id: str) -> tuple[int, int]:
        # Cheap (count, max_id) stamp so a cached parse from before a rewind on
        # THIS or another install (shared Postgres) is dropped on read rather
        # than served verbatim — the cross-install "rewind still broken" bug.
        return _store_version_by_session_id_sync(session_id)

    return parse_session_history_from_store(
        sdk_session_id,
        working_dir,
        _store_loader,
        use_cache=use_cache,
        store_version_loader=_store_version_loader,
    )


# ---------------------------------------------------------------------------
# Access control helpers
# ---------------------------------------------------------------------------

def resolve_api_user_profile(api_user: Optional[dict], requested: Optional[str]) -> Optional[str]:
    """Return the agent an API user may run, enforcing its assigned agents.

    ``api_user['profile_ids']`` (the ``api_user_profiles`` junction) is the
    restriction. Unrestricted callers (the owner passes ``None``; an API user
    with no assigned agents) get ``requested`` back unchanged. A restricted
    user asking for an agent outside the set gets 403; one that names no agent
    runs its only agent, or gets 400 listing the allowed ids when it has
    several. When every assigned agent has been deleted (assignments outlive
    their agent: ``missing_profile_ids``) the key has no usable agent: 409.
    """
    allowed = (api_user or {}).get("profile_ids") or []
    if not allowed:
        return requested
    if requested:
        if requested not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"This API key is not allowed to use agent '{requested}'.",
            )
        return requested
    missing = set((api_user or {}).get("missing_profile_ids") or [])
    if all(profile_id in missing for profile_id in allowed):
        names = ", ".join(f"'{profile_id}'" for profile_id in allowed)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"This API key has no usable agent: its assigned agents ({names}) were deleted. "
                   "Ask the owner to assign an existing agent to this key.",
        )
    if len(allowed) == 1:
        return allowed[0]
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Specify 'profile': this API key may use agents "
               + ", ".join(allowed) + ".",
    )


def api_user_may_use_profile(api_user: Optional[dict], profile_id: Optional[str]) -> bool:
    """True when ``api_user`` may use agent ``profile_id``.

    The owner (``None``) and an API user with no assigned agents are
    unrestricted; otherwise the agent must be in ``api_user['profile_ids']``.
    """
    allowed = (api_user or {}).get("profile_ids") or []
    return not allowed or profile_id in allowed


def api_user_profile_filter(api_user: Optional[dict], requested: Optional[str]) -> Optional[str]:
    """The profile filter for a restricted API user's session list/search.

    A requested agent outside the assigned set is 403; with no request, a
    single assigned agent becomes the filter (several leave it unset — the
    list is already limited to the caller's own sessions).
    """
    allowed = (api_user or {}).get("profile_ids") or []
    if not allowed:
        return requested
    if requested:
        if requested not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied to this profile",
            )
        return requested
    return allowed[0] if len(allowed) == 1 else None


_WORKER_OWNER_DEPTH = 8


def api_user_owns_session(api_user: dict, session: dict) -> bool:
    """True when ``session`` belongs to API user ``api_user``.

    A session belongs to the key that started it (``sessions.api_user_id``,
    the same column the session list filters on). Worker sessions an agent
    spawns (``is_worker``) are minted without one and belong to whoever owns
    the session that spawned them. Every other session with no
    ``api_user_id`` is the owner's, and a fork belongs to whoever forked it.
    """
    caller = api_user.get("id")
    if not caller:
        return False
    row: Optional[dict] = session
    for _ in range(_WORKER_OWNER_DEPTH):
        owner = row.get("api_user_id")
        if owner or not row.get("is_worker") or not row.get("parent_session_id"):
            return owner == caller
        row = database.get_session(row["parent_session_id"])
        if not row:
            return False
    return False


def check_session_access_for_api_user(api_user: Optional[dict], session: dict) -> None:
    """Enforce an API user's access to a session.

    Pure helper (no Request): ``api_user`` is None for the owner (full
    access). An API user may act only on its own sessions
    (:func:`api_user_owns_session`), and only while the session is inside its
    project and agent scope, so a project-limited key reaches a session with
    no project only when that session is its own. Raises
    HTTPException(403) on refusal. Extracted from :func:`check_session_access`
    so non-HTTP callers (the chat and sync WebSockets, the browser panel) use
    the exact same rule.
    """
    if not api_user:
        return  # Admin has full access

    if not api_user_owns_session(api_user, session):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied to this session"
        )

    # Check project restriction
    # (a projectless session passes only because it is the caller's own).
    if api_user.get("project_id") and session.get("project_id"):
        if api_user["project_id"] != session["project_id"]:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied to this session"
            )

    # Check agent restriction (assigned agents, ``profile_ids``)
    if not api_user_may_use_profile(api_user, session.get("profile_id")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied to this session"
        )


def refuse_owners_worker(api_user: Optional[dict], session: dict) -> None:
    """403 when an API user would send to, answer in or change a worker the owner
    started. Reading, stopping and forking one stay open to it."""
    from app.core import api_user_scope

    refusal = api_user and api_user_scope.worker_refusal_for({"api_user_id": api_user.get("id")}, session)
    if refusal:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=refusal)


def check_session_access(request: Request, session: dict, *, changes: Optional[bool] = None) -> None:
    """Check that the request's API user owns ``session`` and has it in scope, and
    may change it when the request does (``changes``; by default any that is not
    a read)."""
    api_user = get_api_user_from_request(request)
    check_session_access_for_api_user(api_user, session)
    if api_user and (changes if changes is not None
                     else getattr(request, "method", "GET") not in ("GET", "HEAD")):
        refuse_owners_worker(api_user, session)


async def require_session(request: Request, session_id: str, *, changes: Optional[bool] = None) -> dict:
    """Fetch a session, verify it exists, and check access in one call.
    ``changes`` is as in :func:`check_session_access`: False for a Stop or a fork.

    Replaces the repeated pattern of:
        existing = await run_sync(database.get_session, session_id)
        if not existing: raise HTTPException(404)
        check_session_access(request, existing)

    Returns the session dict if valid.
    Raises HTTPException(404) if not found, HTTPException(403) if access denied.
    """
    session = await run_sync(database.get_session, session_id)
    if not session:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Session not found: {session_id}"
        )
    check_session_access(request, session, changes=changes)
    return session


TRANSCRIPT_ACCESS_DENIED = "Access denied to this session"


async def check_transcript_access(request: Request, session: dict) -> None:
    """:func:`check_session_access`, plus the account rule tool images use.

    For a paired controller (an account phone or a directly paired device)
    the transcript follows ``app.core.artifact_access.paired_client_may_read``,
    on the worker that runs the chat and on a mirror (#1877): another
    member's phone or a direct controller is refused a chat it may not see
    the images of. The owner login and API keys are unchanged.
    """
    check_session_access(request, session, changes=False)
    client = getattr(request.state, "paired_client", None)
    if not client:
        return
    from app.core.artifact_access import paired_client_may_read
    if not await run_sync(paired_client_may_read, client, session):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=TRANSCRIPT_ACCESS_DENIED)


async def require_transcript_session(request: Request, session_id: str) -> dict:
    """:func:`require_session` for a route that returns transcript content."""
    session = await require_session(request, session_id, changes=False)
    await check_transcript_access(request, session)
    return session


def socket_may_read_transcript(principal: Optional[dict], session: dict) -> bool:
    """:func:`check_transcript_access`'s account rule for a socket's principal.

    Blocking (call it off the event loop). Only a paired controller is
    checked; the owner login and API keys get True (their own checks apply).
    The device is looked up by the credential that opened the socket.
    """
    if not principal or principal.get("kind") != "paired":
        return True
    client = database.get_paired_client_by_session_hash(principal["credential_hash"])
    if not client or client["id"] != principal["principal_id"]:
        return False
    from app.core.artifact_access import paired_client_may_read
    return bool(paired_client_may_read(client, session))


def filter_readable_sessions(request: Request, items: list) -> list:
    """Drop the chats a paired controller may not read (search results).

    Blocking (call it off the event loop). Items are session-shaped dicts;
    the owner login and API keys get ``items`` back unchanged.
    """
    client = getattr(request.state, "paired_client", None)
    if not client:
        return items
    from app.core.artifact_access import paired_client_may_read
    readable = []
    for item in items:
        row = item if isinstance(item, dict) else item.model_dump()
        session = database.get_session(row.get("id")) if row.get("id") else None
        if session and paired_client_may_read(client, session):
            readable.append(item)
    return readable


# ---------------------------------------------------------------------------
# Enrichment helpers
# ---------------------------------------------------------------------------

def is_pinned(session_row: dict) -> bool:
    """True when ``placement.where`` is an explicit ``runner:<id>`` pin.

    Computed at read (never persisted). NULL / anywhere / capability
    placements are not pins — those still auto-adopt.
    """
    from app.core.placement import _normalize_placement

    placement = _normalize_placement(session_row.get("placement"))
    where = (placement or {}).get("where") or ""
    return isinstance(where, str) and where.startswith("runner:")


def retain_sdk_session_id(
    session_row: dict, destination_instance_id: str
) -> Optional[str]:
    """Keep ``sdk_session_id`` iff it is still usable on the destination.

    Fluid ids live in shared ``fluid_sessions`` (resume works on any install).
    CLI JSONL lives on one disk: keep only when the destination is this
    install and the file exists. Otherwise return None (caller clears).
    """
    sdk = session_row.get("sdk_session_id") or None
    if not sdk:
        return None

    from app.core.provider.fluid_transcript import is_fluid_session

    if is_fluid_session(sdk):
        return sdk

    from app.core.config import settings

    if destination_instance_id != settings.effective_instance_id:
        return None

    from app.core.jsonl_parser import get_session_jsonl_path
    from app.core.message_resolver import resolve_working_dir

    try:
        cwd = resolve_working_dir(session_row)
    except Exception:  # noqa: BLE001 — missing cwd must not block the clear
        cwd = "/workspace"
    if get_session_jsonl_path(sdk, cwd):
        return sdk
    return None


def apply_sdk_session_keep(session_row: dict, destination_instance_id: str) -> None:
    """Clear ``sdk_session_id`` when :func:`retain_sdk_session_id` returns None.

    Logs the reason (``no_local_jsonl`` / ``cross_install_move`` / ``not_fluid``).
    DB transcript is the history that always survives.
    """
    sdk = session_row.get("sdk_session_id")
    if not sdk:
        return
    if retain_sdk_session_id(session_row, destination_instance_id):
        return

    from app.core.config import settings

    if destination_instance_id != settings.effective_instance_id:
        reason = "cross_install_move"
    else:
        reason = "no_local_jsonl"
    database.update_session(session_row["id"], sdk_session_id="")
    session_row["sdk_session_id"] = None
    logger.info(
        "Cleared sdk_session_id for session %s (reason=%s, not_fluid)",
        session_row.get("id"),
        reason,
    )


def is_session_degraded(
    session_row: dict,
    claimable_ids: set,
    installs_map: Optional[dict] = None,
) -> bool:
    """Derive the transient ``degraded`` state for one session.

    ``degraded`` is True IFF ALL of:
      1. the session has a QUEUED turn and no live run — i.e. its id is in
         ``claimable_ids`` (the ``turns.list_claimable_sessions`` candidate set,
         the same source of truth the cross-runner claim loop uses);
      2. ``resolve_placement(session_row).kind == "none"`` — no capable runner is
         online to execute it.

    Single oracle: ``placement.resolve_placement`` (never raw ``installs.online``
    or the legacy cloud/sync paths). Derive-on-read only — nothing is persisted.
    Any exception anywhere ⇒ False (this NEVER raises, so a listing can never
    500 on the derivation).

    ``installs_map`` (optional) is a preloaded install registry snapshot handed
    to the resolver. The enrichment pipeline has already read the registry for
    its device annotations, so passing it makes the whole page cost ONE registry
    read instead of two per degraded candidate. Omit it and the resolver reads
    the registry itself, exactly as before.
    """
    try:
        # Not a queued-with-no-live-run candidate ⇒ not degraded.
        if session_row.get("id") not in claimable_ids:
            return False

        from app.core.placement import resolve_placement

        return resolve_placement(session_row, installs_map=installs_map).kind == "none"
    except Exception:  # noqa: BLE001 — derivation must never break the listing
        logger.debug(
            "degraded derivation failed for %s",
            session_row.get("id"), exc_info=True,
        )
        return False


# ---------------------------------------------------------------------------
# Batched lookups for the listing-enrichment pipeline
#
# The enrichment pipeline runs on EVERY sidebar poll, so every lookup it makes
# has to be batched: one query for the whole page, never one per row. The SQL
# now lives beside its siblings in the DB layer
# (``app.db.projects.get_projects_by_ids`` — which also owns the per-id
# fallback — and ``app.db.projects_v2.get_projects_v2_by_ids`` /
# ``get_projects_v2_by_origins``). Only the composition and the degrade-to-
# full-scan policy are here, because they are the LISTING's policy: the two
# targeted ``projects_v2`` reads are one logical lookup, so a failure in either
# falls back to the single old full scan rather than to two of them.
# ---------------------------------------------------------------------------

def _projects_v2_targeted(pv2_ids, origins) -> tuple[dict[str, dict], dict[str, str]]:
    """``(by_id, origin_to_id)`` for just the projects this page references.

    Replaces the full ``list_projects_v2()`` scan that ran on every listing:
    only the ``project_v2_id``s carried by the page's sessions and the origins
    of the page's legacy projects can ever be looked up, so only those are read.
    Falls back to that full scan if either targeted read fails, so behaviour is
    unchanged when the schema or driver disagrees.
    """
    by_id: dict[str, dict] = {}
    origin_to_id: dict[str, str] = {}
    try:
        by_id = dict(get_projects_v2_by_ids(pv2_ids))
        origin_to_id = {
            origin: row["id"]
            for origin, row in get_projects_v2_by_origins(origins).items()
            if row.get("id")
        }
        return by_id, origin_to_id
    except Exception:  # noqa: BLE001 — enrichment must never break the listing
        logger.debug(
            "Targeted projects_v2 lookup failed; falling back to full scan",
            exc_info=True,
        )
        by_id, origin_to_id = {}, {}

    # Fallback: the old full scan.
    try:
        from app.db import projects_v2 as projects_v2_db

        for row in projects_v2_db.list_projects_v2():
            by_id[row["id"]] = row
            if row.get("origin"):
                origin_to_id[row["origin"]] = row["id"]
    except Exception:  # noqa: BLE001
        logger.debug("Failed to load projects_v2 for enrichment", exc_info=True)
    return by_id, origin_to_id


def _annotate_cluster_fields(sessions: List[dict]) -> None:
    """Annotate each session (in place) with owning-device + project info.

    On a shared database every install's sessions are now visible together, so
    each row needs to say *which* device owns it, whether that device is online,
    and whether it can be controlled from here. We also resolve project names
    server-side: the frontend ``$projects`` map is instance-filtered, so a
    cross-install session's project would otherwise render as unknown.

    Cheap and fully batched — a fixed number of queries regardless of page
    size: one registry read (``get_installs_map``), ONE ``IN (...)`` read for
    every distinct legacy project (non-instance-filtered, so cross-install
    projects resolve too), targeted ``projects_v2`` reads for only the ids /
    origins this page references, and one claimable-sessions read.
    """
    if not sessions:
        return

    from app.core.config import settings
    from app.core.project_resolver import origin_for_legacy_project
    me = settings.effective_instance_id

    # Batch: installs registry (id -> row, each carrying an in-DB ``online``
    # flag). Control (send/interrupt) flows through the shared DB — the ``runs``
    # lease claim loop and durable ``pending_interactions`` — so it depends only
    # on the owning install being online, never on its ``base_url``.
    try:
        installs_map = database.get_installs_map()
    except Exception:  # noqa: BLE001 — annotation must never break the listing
        logger.debug("Failed to load installs registry for enrichment", exc_info=True)
        installs_map = {}

    # Batch: resolve project names + link groups with ONE non-instance-filtered
    # ``IN (...)`` read (was ``get_project`` per distinct project — an N+1 on
    # every sidebar poll) so projects owned by another install still resolve.
    # The link group lets the board fold same-repo clones from every install
    # into one logical project.
    project_names: dict[str, str] = {}
    project_link_groups: dict[str, Optional[str]] = {}
    # v2-projects: origin of each legacy project (link_group_id or synth
    # ``local:<id>``), derived from the SAME already-fetched project row — no
    # extra DB call. Used to self-heal ``origin``/``project_v2_id`` for sessions
    # whose ``project_v2_id`` column is still NULL (created before the seed).
    project_origins: dict[str, str] = {}
    for pid, proj in get_projects_by_ids(
        s.get("project_id") for s in sessions
    ).items():
        project_names[pid] = proj.get("name") or proj.get("path") or pid
        project_link_groups[pid] = proj.get("link_group_id")
        project_origins[pid] = origin_for_legacy_project(proj)

    # v2-projects: resolve each session's origin-keyed project + origin token
    # with TARGETED reads for just the ids/origins this page references (never a
    # per-session DB call, and never a full ``list_projects_v2`` table scan
    # per request). ``origin`` is 1:1 with ``link_group_id`` for grouped
    # projects, so the board folds identically.
    pv2_by_id, pv2_origin_to_id = _projects_v2_targeted(
        (s.get("project_v2_id") for s in sessions),
        project_origins.values(),
    )

    # Degraded derivation. Read the queued-with-no-live-run candidate set
    # ONCE (batched — never a per-session query); each degraded derivation then
    # just tests membership + resolves placement.
    claimable_ids: set = set()
    try:
        from app.db.turns import list_claimable_sessions

        # Targeted anti-join over THIS page's ids only — the no-argument form is
        # a full ``turns ⋈ runs`` DISTINCT scan, and this runs on every listing.
        # Same predicates, just a WHERE on ``t.session_id``, so the result is
        # exactly the page's subset of the full candidate set.
        claimable_ids = set(
            list_claimable_sessions(
                session_ids=[s["id"] for s in sessions if s.get("id")]
            )
        )
    except Exception:  # noqa: BLE001 — annotation must never break the listing
        logger.debug(
            "Failed to load claimable sessions for degraded derivation",
            exc_info=True,
        )
        claimable_ids = set()

    my_install = installs_map.get(me)
    try:
        from app.network import runners as _runners
        my_device = _runners.own_device_id()
    except Exception:  # noqa: BLE001
        my_device = None
    from app.network.session_runtime import for_sessions, STATES
    # A summary is matched against the row's owner, so a row with no owner has none to read.
    runtime = for_sessions([
        s["id"] for s in sessions
        if s.get("owner_device_id") and s["owner_device_id"] != my_device
    ])
    for session in sessions:
        owner_device = session.get("owner_device_id")
        # The owner decides, and only rows with no owner read instance_id.
        # instance_id is per worker and is not synced: a move writes the target
        # there on the sender only, so it can keep naming a worker that has
        # since passed the chat on, or the previous one after a hand-back.
        inst = owner_device or session.get("instance_id")
        is_remote = bool(inst) and inst != me and inst != my_device
        session["is_remote"] = is_remote
        session["is_pinned"] = is_pinned(session)

        # Pass the registry snapshot read above: resolve_placement would
        # otherwise re-read it (twice) per degraded candidate.
        session["degraded"] = is_session_degraded(
            session, claimable_ids, installs_map=installs_map
        )

        if is_remote:
            install = installs_map.get(inst)
            online = bool(
                install and install.get("online") and install.get("approved", True)
            )
            session["device_name"] = install.get("device_name") if install else None
            session["device_online"] = online
            # Controllable whenever the owning install is online: send/interrupt
            # ride the shared DB (runs lease + pending_interactions), which needs
            # no ``base_url``. Offline owner → history stays readable but read-only.
            session["controllable"] = bool(online and install)
            summary = runtime.get(session["id"], {})
            state = summary.get("state")
            reported = state if summary.get("owner_device_id") == owner_device and state in STATES else None
            # Any turns kept here predate the move: the owner's summary alone says how
            # its latest ended, failed or not. An older owner never reports a failure.
            session["last_turn_failed"] = reported == "failed"
            # The owner's summary has no stopped state, so a mirror's row reads Done.
            session["last_turn_stopped"] = False
            session["remote_runtime_state"] = (
                "offline" if not online else
                "idle" if reported == "failed" else reported or "unknown"
            )
            # Its wakes are armed on the owner, so only the owner's summary knows.
            session["next_wake_at"] = summary.get("next_wake_at") if online and reported == "parked" else None
        else:
            # Local or legacy (NULL instance_id): always controllable from here.
            session["device_name"] = my_install.get("device_name") if my_install else None
            session["device_online"] = True
            session["controllable"] = True

        pid = session.get("project_id")
        # Legacy ids are per worker: on a chat another worker runs, a project
        # here with the row's id can be an unrelated one (#1659). The shared
        # project names and groups such a row when this worker knows it. A chat
        # this worker runs stays with its local project whatever its shared id
        # is: a relinked or unlinked project's chats keep their first one.
        shared = pv2_by_id.get(session.get("project_v2_id")) if is_remote else None
        if shared and shared.get("name"):
            session["project_name"] = shared["name"]
        elif pid and pid in project_names:
            session["project_name"] = project_names[pid]
        if not shared and pid and project_link_groups.get(pid):
            session["link_group_id"] = project_link_groups[pid]

        # v2-projects: emit project_v2_id + origin. Authoritative source is the
        # session's own ``project_v2_id`` column; fall back to the legacy project's
        # origin for self-heal-pending rows. Both resolved from the batched
        # ``pv2_by_id`` / ``pv2_origin_to_id`` maps — no per-session query.
        # Unconditional since PR-B (the ``v2_projects`` kill switch was removed).
        pv2_id = session.get("project_v2_id")
        origin = None
        if pv2_id and pv2_id in pv2_by_id:
            origin = pv2_by_id[pv2_id].get("origin")
        else:
            legacy_origin = project_origins.get(pid) if pid else None
            if legacy_origin and legacy_origin in pv2_origin_to_id:
                pv2_id = pv2_origin_to_id[legacy_origin]
                origin = legacy_origin
        if pv2_id:
            session["project_v2_id"] = pv2_id
            if not session.get("project_name"):
                session["project_name"] = pv2_by_id.get(pv2_id, {}).get("name")
        if origin:
            session["origin"] = origin


def enrich_sessions_with_tags(sessions: List[dict]) -> List[dict]:
    """Add tags array, has_forks field, and api_user_name to each session.

    Uses batch DB queries (2 total) instead of per-session queries to avoid
    O(N) round-trips that slow down with session count.
    """
    if not sessions:
        return sessions

    session_ids = [s["id"] for s in sessions]

    # Batch-lookup API user names — ONE ``IN (...)`` query for the whole page.
    # (This was a ``get_api_user`` call per distinct user id: an N+1 on the
    # hottest endpoint in the app.)
    api_user_ids = [s["api_user_id"] for s in sessions if s.get("api_user_id")]
    api_user_names: dict[str, str] = {}
    if api_user_ids:
        try:
            users = get_api_users_by_ids(api_user_ids)
        except Exception:  # noqa: BLE001 — enrichment must never break the listing
            logger.debug("Batched api_user lookup failed", exc_info=True)
            users = {}
        api_user_names = {
            uid: (user.get("name") or user.get("username") or uid)
            for uid, user in users.items()
        }

    # Batch: tags for all sessions (1 query instead of N)
    tags_by_session = get_tags_for_sessions(session_ids)

    # Batch: fork info for all sessions (2 queries instead of N)
    fork_info_by_session = get_fork_info_for_sessions(session_ids)
    presence = get_running_task_presence(session_ids)
    outcomes = latest_turn_outcomes(session_ids)
    busy = streaming_status.busy_session_ids(session_ids)

    for session in sessions:
        sid = session["id"]
        session["tags"] = tags_by_session.get(sid, [])
        session["has_running_tasks"] = presence.get(sid, {}).get("has_running_tasks", False)
        session["next_wake_at"] = presence.get(sid, {}).get("next_wake_at")
        session["last_turn_failed"] = outcomes.get(sid) == "failed"
        session["last_turn_stopped"] = outcomes.get(sid) == "stopped"
        # A turn runs now: a page that just loaded reads it here until the
        # socket's streaming snapshot arrives (#1527).
        session["is_streaming"] = sid in busy
        fork_info = fork_info_by_session.get(sid)
        session["has_forks"] = fork_info["has_forks"] if fork_info else False
        if session.get("api_user_id"):
            session["api_user_name"] = api_user_names.get(session["api_user_id"])

    # Annotate owning device + project (cross-install sharing).
    _annotate_cluster_fields(sessions)
    return sessions


def enrich_search_results_with_tags(results: list) -> list:
    """Add tags array and has_forks field to each search result.

    Uses batch DB queries (2 total) instead of per-result queries to avoid
    O(N) round-trips that slow down with result count.
    """
    if not results:
        return results

    session_ids = [r["id"] for r in results]

    # Batch: tags for all results (1 query instead of N)
    tags_by_session = get_tags_for_sessions(session_ids)

    # Batch: fork info for all results (2 queries instead of N)
    fork_info_by_session = get_fork_info_for_sessions(session_ids)
    presence = get_running_task_presence(session_ids)
    outcomes = latest_turn_outcomes(session_ids)

    for result in results:
        sid = result["id"]
        result["tags"] = tags_by_session.get(sid, [])
        result["has_running_tasks"] = presence.get(sid, {}).get("has_running_tasks", False)
        result["next_wake_at"] = presence.get(sid, {}).get("next_wake_at")
        result["last_turn_failed"] = outcomes.get(sid) == "failed"
        result["last_turn_stopped"] = outcomes.get(sid) == "stopped"
        fork_info = fork_info_by_session.get(sid)
        result["has_forks"] = fork_info["has_forks"] if fork_info else False

    # Annotate owning device + project (cross-install sharing).
    _annotate_cluster_fields(results)
    return results


# ---------------------------------------------------------------------------
# One-thread-hop listing helpers
#
# The listing query and the whole enrichment pipeline are both synchronous
# psycopg2 work. Running them as two ``run_sync`` calls costs two thread hops
# per request; running the enrichment on the event loop would block EVERY
# concurrent request for the duration of 6-10 queries. These
# wrappers let a handler do the lot in ONE ``run_sync``.
# ---------------------------------------------------------------------------

def show_settings(sessions: List[dict], viewer: Optional[dict]) -> None:
    """Put on each row the permission mode and Away mode ``viewer``'s own requests
    use there: ``viewer`` is the API key that reads, None the owner. In place."""
    from app.db.sessions import settings_for

    for session in sessions:
        session.update(settings_for(session, owner=viewer is None))


def fetch_and_enrich_sessions(fetch, *, viewer=None, **kwargs):
    """Run ``fetch(**kwargs)`` and enrich its sessions — one thread hop.

    ``fetch`` is a synchronous listing function (``database.get_sessions``,
    ``get_sessions_paginated``, ``get_sessions_cursor``); it may return a bare
    list or a tuple whose FIRST element is the list. The return value is passed
    through unchanged (enrichment mutates the rows in place).
    """
    result = fetch(**kwargs)
    sessions = result[0] if isinstance(result, tuple) else result
    enrich_sessions_with_tags(sessions)
    show_settings(sessions, viewer)
    return result


def fetch_and_enrich_search_results(fetch, *, viewer=None, **kwargs):
    """``fetch_and_enrich_sessions`` for the search endpoints."""
    result = fetch(**kwargs)
    results = result[0] if isinstance(result, tuple) else result
    enrich_search_results_with_tags(results)
    show_settings(results, viewer)
    return result


# ---------------------------------------------------------------------------
# Shared filter logic
# ---------------------------------------------------------------------------

async def _apply_session_filters(
    request: Request,
    project_id: Optional[str],
    profile_id: Optional[str],
    api_user_id: Optional[str],
    admin_only: bool,
    api_users_only: bool,
    sync_claude_sessions: bool,
) -> tuple:
    """Apply API user restrictions and sync Claude sessions.

    Shared logic for list_sessions / list_sessions_paginated / list_sessions_cursor:
    1. Force project/profile/api_user_id from API user restrictions
    2. Auto-sync Claude Code sessions for the project (disk scan offloaded
       to a worker thread so it never blocks the event loop)
    3. Build filter_api_user_id and filter_api_users_only from the flags

    Returns (project_id, profile_id, filter_api_user_id, filter_api_users_only).
    """
    api_user = get_api_user_from_request(request)

    # Force API user restrictions
    if api_user:
        if api_user.get("project_id"):
            project_id = api_user["project_id"]
        profile_id = api_user_profile_filter(api_user, profile_id)
        # API users can only see their own sessions
        api_user_id = api_user["id"]
        admin_only = False
        api_users_only = False

    # Auto-sync Claude Code sessions (only for specific project, not global).
    # Throttled to at most once per 60 s per project — disk scan + N DB
    # lookups is too expensive to run on every list request.
    if sync_claude_sessions and project_id:
        now = time.monotonic()
        last = _last_sync_times.get(project_id, 0.0)
        if now - last >= _SESSION_SYNC_THROTTLE_S:
            try:
                from app.core.session_sync import session_sync_service
                _last_sync_times[project_id] = now
                # Offload the disk scan + N DB lookups to a worker thread.
                # Run inline (as before) it blocked the event loop for the full
                # scan, freezing EVERY concurrent request — the observed "all
                # endpoints return at the same elapsed time" stall. Throttle is
                # stamped before the await so a concurrent list request inside
                # the same 60 s window still skips the scan.
                sync_result = await run_sync(
                    session_sync_service.sync_project_sessions,
                    project_id=project_id,
                    profile_id=profile_id or "default",
                )
                if sync_result["imported_count"] > 0:
                    logger.debug(
                        f"Auto-imported {sync_result['imported_count']} Claude Code sessions "
                        f"for project {project_id}"
                    )
            except Exception as e:
                # Don't fail the request if sync fails - just log and continue
                logger.warning(f"Failed to auto-sync Claude Code sessions: {e}")

    # Determine api_user_id filter value:
    # - admin_only=True  -> filter for sessions with api_user_id IS NULL
    # - api_users_only=True -> filter for sessions with api_user_id IS NOT NULL
    # - api_user_id set  -> filter for that specific user
    # - otherwise        -> show all sessions
    filter_api_user_id = None
    filter_api_users_only = False
    if admin_only:
        filter_api_user_id = ""  # Empty string signals "IS NULL" in database.get_sessions
    elif api_users_only:
        filter_api_users_only = True
    elif api_user_id:
        filter_api_user_id = api_user_id

    return project_id, profile_id, filter_api_user_id, filter_api_users_only


# ---------------------------------------------------------------------------
# Transcript payload shaping
#
# A raw transcript carries untruncated tool inputs (a Write call carries the
# whole file) and inline base64 screenshot data URIs — multi-megabyte JSON per
# open and per legacy ``/live`` poll. The helpers below add, in the API layer:
#   * opt-in keyset pagination over the message list (newest window first,
#     cursor for older) with a generous default cap so existing clients are
#     unaffected;
#   * a display cap on tool INPUTS, mirroring the 2000-char cap the parser
#     already applies to tool OUTPUTS, with a truncation indicator;
#   * substitution of an inline screenshot data URI by its content-addressed
#     artifact URL when those bytes are already in the artifact store (the
#     exact form the SSE path emits, which the frontend already renders).
# ---------------------------------------------------------------------------

# Messages returned when the caller does not ask for a specific window. Chosen
# well above any normal transcript so the default response is byte-identical
# for ordinary sessions; it exists to bound the pathological ones.
DEFAULT_MESSAGE_PAGE_LIMIT = 2000
MAX_MESSAGE_PAGE_LIMIT = 10000

# Per-string display cap for tool INPUTS — same budget the parser applies to
# tool outputs (``jsonl_parser.MAX_DISPLAY_OUTPUT_SIZE``), kept as an
# independent constant so the two can diverge without a cross-module import.
MAX_TOOL_INPUT_CHARS = 2000

# Guard against pathological nesting when walking a tool-input structure.
_MAX_TOOL_INPUT_DEPTH = 6


# Appended to a capped string; also the marker that makes capping idempotent.
_TRUNCATION_MARKER = "[... truncated"


def _truncate_display_text(value: str) -> str:
    """Cap one string for display, with an explicit marker (parser's format)."""
    return (
        f"{value[:MAX_TOOL_INPUT_CHARS]}\n\n"
        f"{_TRUNCATION_MARKER} - {len(value) // 1024}KB total]"
    )


def _already_capped(value: str) -> bool:
    """True when ``value`` is a string this module already truncated.

    Keeps capping idempotent: a value that survived one pass (the cap plus its
    marker is itself longer than the cap) must not be truncated again, which
    would stack markers and lie about the original size.
    """
    return value[MAX_TOOL_INPUT_CHARS:].startswith(f"\n\n{_TRUNCATION_MARKER}")


def _cap_value(value, depth: int = 0):
    """Recursively cap long strings inside a tool-input value.

    Returns ``(new_value, truncated)``. The input is never mutated: a copy is
    made only on the branches that actually contain an over-long string, so an
    untruncated payload keeps its original object identity.
    """
    if isinstance(value, str):
        if len(value) > MAX_TOOL_INPUT_CHARS and not _already_capped(value):
            return _truncate_display_text(value), True
        return value, False
    if depth >= _MAX_TOOL_INPUT_DEPTH:
        return value, False
    if isinstance(value, dict):
        capped: dict = {}
        truncated = False
        for key, item in value.items():
            new_item, item_truncated = _cap_value(item, depth + 1)
            capped[key] = new_item
            truncated = truncated or item_truncated
        return (capped, True) if truncated else (value, False)
    if isinstance(value, list):
        capped_list = []
        truncated = False
        for item in value:
            new_item, item_truncated = _cap_value(item, depth + 1)
            capped_list.append(new_item)
            truncated = truncated or item_truncated
        return (capped_list, True) if truncated else (value, False)
    return value, False


def cap_tool_input(tool_input):
    """Cap a message's ``toolInput`` for display.

    Returns ``(tool_input, truncated)`` — the same object when nothing needed
    capping, so unaffected messages are untouched.
    """
    if not isinstance(tool_input, (dict, list, str)):
        return tool_input, False
    return _cap_value(tool_input)


def screenshot_artifact_url(data_uri) -> Optional[str]:
    """``/api/v1/artifacts/<sha256>`` for an inline screenshot already stored.

    The turn recorder content-addresses screenshot bytes into the artifact
    store as they stream (``app.core.artifact_ingest``), and the SSE path emits
    exactly this URL — which the frontend already renders. So whenever the
    bytes are on disk here we can hand a REST client the URL instead of a
    multi-megabyte base64 data URI. Returns None when the screenshot is not a
    data URI or its bytes are not in the store (then the data URI is kept, and
    the transcript still renders).
    """
    try:
        from app.core.artifact_ingest import content_hash, parse_screenshot_data_uri
        from app.core.artifact_store import artifact_path

        parsed = parse_screenshot_data_uri(data_uri)
        if not parsed:
            return None
        digest = content_hash(parsed[0])
        if artifact_path(digest) is None:
            return None
        return f"/api/v1/artifacts/{digest}"
    except Exception:  # noqa: BLE001 — never break a transcript read
        logger.debug("screenshot artifact lookup failed", exc_info=True)
        return None


def compact_messages_for_display(messages: List[dict]) -> None:
    """Cap tool inputs and de-inline stored screenshots, in place.

    Applied to the messages actually being SENT (i.e. after pagination), so the
    cost is proportional to the response, not to the transcript.
    """
    for msg in messages:
        if not isinstance(msg, dict):
            continue

        # Tool input: camelCase is the field the frontend reads; the detail
        # endpoint also emits the snake_case alias pointing at the SAME object,
        # so both are rewritten from ONE capped copy (never capped twice).
        raw_input = msg.get("toolInput")
        input_key_present = "toolInput" in msg
        if raw_input is None:
            raw_input = msg.get("tool_input")
        capped, truncated = cap_tool_input(raw_input)
        if truncated:
            if input_key_present:
                msg["toolInput"] = capped
            if "tool_input" in msg:
                msg["tool_input"] = capped
            metadata = msg.get("metadata")
            metadata = dict(metadata) if isinstance(metadata, dict) else {}
            metadata["toolInputTruncated"] = True
            metadata["tool_input_truncated"] = True
            msg["metadata"] = metadata

        # Screenshot: prefer the artifact URL over the inline base64 payload.
        screenshot = msg.get("toolScreenshot")
        if isinstance(screenshot, str) and screenshot.startswith("data:"):
            url = screenshot_artifact_url(screenshot)
            if url:
                msg["toolScreenshot"] = url


def resolve_message_page_limit(limit) -> int:
    """Clamp a caller-supplied message limit into the allowed range.

    Anything that is not a plain int (None, or an unevaluated FastAPI ``Query``
    default when the endpoint function is called directly, as several tests and
    internal callers do) means "unspecified" and takes the default.
    """
    if not isinstance(limit, int) or isinstance(limit, bool):
        return DEFAULT_MESSAGE_PAGE_LIMIT
    return max(1, min(limit, MAX_MESSAGE_PAGE_LIMIT))


def paginate_messages(
    messages: List[dict],
    limit: Optional[int] = None,
    before_seq: Optional[int] = None,
) -> tuple[List[dict], dict]:
    """Keyset window over an oldest→newest transcript, newest page first.

    ``seq`` is a message's 0-based position in the full transcript (transcripts
    are append-only, so a position is a stable cursor). With no ``before_seq``
    the NEWEST ``limit`` messages are returned — what a client opening a session
    wants — and ``next_before_seq`` walks backwards through older pages.

    Returns ``(page, pagination)`` where ``pagination`` carries ``total``,
    ``returned``, ``limit``, ``first_seq``/``last_seq``, ``has_more`` (older
    messages exist) and ``next_before_seq`` (the cursor for them).
    """
    page_limit = resolve_message_page_limit(limit)
    # Same leniency as the limit: a non-int cursor means "from the end".
    if not isinstance(before_seq, int) or isinstance(before_seq, bool):
        before_seq = None
    total = len(messages)
    end = total if before_seq is None else max(0, min(before_seq, total))
    start = max(0, end - page_limit)
    page = messages[start:end]
    return page, {
        "total": total,
        "returned": len(page),
        "limit": page_limit,
        "first_seq": start if page else None,
        "last_seq": end - 1 if page else None,
        "has_more": start > 0,
        "next_before_seq": start if start > 0 else None,
        "has_more_after": end < total,
    }


def finalize_transcript(
    session_id: str,
    messages: List[dict],
    *,
    limit: Optional[int] = None,
    before_seq: Optional[int] = None,
) -> tuple[List[dict], dict]:
    """Attach cost/user metadata, paginate, and compact — ONE thread hop.

    Every step here is synchronous DB or CPU work that must stay off the event
    loop. Cost attachment walks the WHOLE transcript (turn indices
    must line up with ``usage_log`` rows), so it runs before the window is
    taken; the display caps then apply only to the messages being sent.
    """
    from app.core.cost_utils import attach_cost_metadata, attach_user_message_metadata

    attach_event_positions(messages, session_id)
    attach_cost_metadata(messages, session_id)
    # Store/JSONL transcripts drop the DB row's user-message metadata
    # (e.g. automation_id/automation_run_id) — merge it back.
    attach_user_message_metadata(messages, session_id)

    page, pagination = paginate_messages(messages, limit, before_seq)
    compact_messages_for_display(page)
    for message in page:
        message.setdefault("seq", None)
        message.setdefault("epoch", None)
    return page, pagination


def load_event_message_window(
    session_id: str, *, limit: Optional[int] = None, before_seq: Optional[int] = None,
) -> Optional[tuple[list[dict], dict, bool]]:
    """Try a proven event-only window; None preserves full replay for every other source.

    Local Fluid/store transcripts still take their richer, unchanged full path.
    The dark canonical TS records are intentionally not a serving capability.
    """
    from collections import Counter, deque
    from app.core.cost_utils import attach_cost_metadata
    from app.db.session_message_windows import (
        read_event_message_window, read_window_usage, read_window_user_metadata,
    )

    page_limit = resolve_message_page_limit(limit)
    before = before_seq if isinstance(before_seq, int) and not isinstance(before_seq, bool) else None
    try:
        window = read_event_message_window(session_id, page_limit, before)
        if window is None or window.epoch is None:
            return None
        messages = project_event_messages(session_id, window.rows, epoch=window.epoch)
        # Check the entire suffix's ordered identities, not only a count that
        # could hide one dropped and one duplicated boundary. Fail closed.
        if [m['id'] for m in messages] != window.ids or len(messages) + window.offset != window.total:
            return None
        usage = read_window_usage(session_id, window.turn_offset,
                                  window.total_turns - window.turn_offset)
        attach_cost_metadata(messages, session_id, turn_offset=window.turn_offset,
                             total_turns=window.total_turns, usage_entries=usage,
                             usage_offset=window.turn_offset)
        contents = Counter(m.get('content', '') for m in messages if m.get('role') == 'user')
        metadata = {key: deque(values) for key, values in
                    read_window_user_metadata(session_id, window.source_start, contents).items()}
        for message in messages:
            if message.get('role') != 'user':
                continue
            queue = metadata.get(message.get('content', ''))
            item = queue.popleft() if queue else None
            if item:
                message['metadata'] = {**item, **(message.get('metadata') or {})}
        page = messages[window.start - window.offset:window.end - window.offset]
        pagination = {
            'total': window.total, 'returned': len(page), 'limit': page_limit,
            'first_seq': window.start if page else None,
            'last_seq': window.end - 1 if page else None,
            'has_more': window.start > 0,
            'next_before_seq': window.start if window.start > 0 else None,
            'has_more_after': window.end < window.total,
        }
        compact_messages_for_display(page)
        return page, pagination, True
    except Exception:
        # Unsupported database/old schema or an unsafe shape must never change
        # what the caller sees. The full reader remains the compatibility path.
        logger.debug('Event message window unavailable for %s', session_id, exc_info=True)
        return None


def attach_event_positions(messages: list[dict], session_id: str) -> None:
    """Reconcile rich local transcripts with the authoritative event projection.

    Fluid/store IDs are not event IDs and their parser has no event sequence.
    Keep every local field/bubble; only attach positions, before pagination or
    display truncation. Match exact rendered text (or a stable tool-use ID), in
    occurrence order. Different occurrence counts are ambiguous: leave those
    positions null rather than assigning an unrelated question's sequence.
    """
    from collections import defaultdict

    if not messages or all(m.get("seq") is not None and m.get("epoch") for m in messages):
        return
    try:
        projected, _ = load_event_messages(session_id)
    except DamagedBlockError:
        raise
    except Exception:
        # A temporarily unavailable log must not destroy the richer local
        # transcript or claim a position that could clear an unanswered mark.
        for message in messages:
            message["seq"], message["epoch"] = None, None
        return

    def key(message):
        kind = message.get("type") or "text"
        if kind == "tool_use":
            tool_id = message.get("toolId") or message.get("tool_use_id")
            return (kind, tool_id) if tool_id else None
        if kind in {"text", "thinking"} and message.get("content"):
            return (message.get("role"), kind, message.get("thinkingSubtype"), message["content"])
        return None

    by_id = {m["id"]: m for m in projected}
    local_groups, event_groups = defaultdict(list), defaultdict(list)
    used = set()
    for message in messages:
        match = by_id.get(message.get("id"))
        message["seq"] = match["seq"] if match else None
        message["epoch"] = match["epoch"] if match else None
        if match:
            used.add(match["id"])
        elif (signature := key(message)) is not None:
            local_groups[signature].append(message)
    for message in projected:
        if message["id"] not in used and (signature := key(message)) is not None:
            event_groups[signature].append(message)
    for signature, local in local_groups.items():
        events = event_groups.get(signature, [])
        if len(events) == len(local):
            for message, event in zip(local, events):
                message["seq"], message["epoch"] = event["seq"], event["epoch"]


# An approval an older version asked in words (``assistant_confirm``) is one
# transcript card per request id, settled in place. New requests use the
# regular prompt and never reach this. Mirrors the frontend reducer's projection
# (frontend/src/lib/utils/assistant-confirm.ts) so a reload reads the same (#483).
APPROVAL_CARD_SUBTYPE = "assistant_confirm_request"
# Earlier outcomes that make a same-question card a retry ("Asked again").
RETRIED_APPROVAL_STATUSES = frozenset({"declined", "expired"})


def _approval_card_id(request_id: Any) -> Optional[str]:
    return f"assistant-confirm-{request_id}" if isinstance(request_id, str) and request_id else None


def _approval_card(event: dict, earlier: list[dict]) -> Optional[dict]:
    """The card fields for an ``interaction.requested`` event, or None."""
    request = event.get("request") if isinstance(event.get("request"), dict) else {}
    confirm = request.get("assistant_confirm")
    card_id = _approval_card_id(event.get("request_id"))
    if event.get("kind") != "permission" or not isinstance(confirm, dict) or card_id is None:
        return None
    # A safety check keeps its buttons, even on a row an earlier build marked.
    from app.core.owner_confirm import is_guardrail
    if is_guardrail(request.get("tool_name"), request.get("tool_input")):
        return None

    def clean(value: Any) -> str:
        return " ".join(value.split()) if isinstance(value, str) else ""

    question = clean(confirm.get("question")) or f"May I use {request.get('tool_name') or 'a tool'}? Yes or no."
    # Only a repeat of a request the owner declined or that expired is "asked
    # again"; running an approved action a second time is a new first ask.
    attempt = 1 + sum(1 for m in earlier if m.get("systemSubtype") == APPROVAL_CARD_SUBTYPE
                      and (m.get("systemData") or {}).get("question") == question
                      and (m.get("systemData") or {}).get("status") in RETRIED_APPROVAL_STATUSES)
    data: dict = {"request_id": event["request_id"], "question": question}
    for key in ("action", "asker", "chat_session_id"):
        if clean(confirm.get(key)):
            data[key] = clean(confirm.get(key))
    data.update(status="pending", attempt=attempt)
    return {"id": card_id, "role": "system", "type": "system", "content": question,
            "systemSubtype": APPROVAL_CARD_SUBTYPE, "systemData": data}


def _approval_status(event: dict) -> Optional[str]:
    if event.get("type") == "interaction.expired":
        return "expired" if event.get("reason") == "ttl" else "cancelled"
    answer = event.get("answer") if isinstance(event.get("answer"), dict) else {}
    decision = answer.get("decision") or answer.get("behavior")
    return {"allow": "approved", "deny": "declined"}.get(decision)


def local_store_is_stale(session: dict) -> bool:
    """Whether this worker's harness store must not render the chat.

    A worker a chat moved away from keeps its store, which stops at the move;
    the owner's later turns reach this worker only through the event mirror.
    So a chat another network device owns renders from the mirror once the
    mirror holds events (a chat with no mirrored events yet keeps its store).
    An unreadable event counter keeps the store: a stale transcript beats a
    blank one, and the mirror read would hit the same failing database.
    """
    owner = session.get("owner_device_id")
    if not owner:
        return False
    from app.network.runners import self_device_id

    me = self_device_id()
    if not me or owner == me:
        return False
    from app.db.session_events import get_max_seq

    try:
        return get_max_seq(session["id"]) != 0
    except Exception:
        logger.exception("Failed to check event history for %s", session.get("id"))
        return False


def _message_time(message: dict) -> Optional[float]:
    """A transcript message's timestamp as epoch seconds (naive means UTC)."""
    from datetime import datetime, timezone

    metadata = message.get("metadata")
    value = (metadata.get("timestamp") if isinstance(metadata, dict) else None) or message.get("timestamp")
    if isinstance(value, str) and value:
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.timestamp()


def _first_user_content(messages: List[dict]) -> Optional[str]:
    return next((m.get("content") for m in messages if m.get("role") == "user"), None)


def history_before_mirror(store_messages: List[dict], mirror_messages: List[dict]) -> List[dict]:
    """The local store's turns that predate everything the event mirror holds.

    A chat whose early turns ran here before the event log existed (or were
    never mirrored) has them only in this worker's store; after a move the
    mirror starts at the owner's later turns (#917). Only store messages
    older than the mirror's first timestamped message qualify, and none at
    all when the mirror opens with the store's first prompt: either way the
    mirror already covers that history and repeating it would duplicate turns.
    Untimestamped store messages go with the timestamped ones around them;
    a store with no older timestamp contributes nothing.
    """
    start, first_prompt = _mirror_seam(mirror_messages)
    if start is None or not store_messages:
        return []
    if first_prompt and first_prompt == _first_user_content(store_messages):
        return []
    end = 0
    for index, message in enumerate(store_messages):
        stamp = _message_time(message)
        if stamp is None:
            continue
        if stamp >= start:
            break
        end = index + 1
    else:
        end = len(store_messages) if end else 0
    lead = store_messages[:end]
    # Clock skew at the seam: the store's copy of the mirror's first prompt
    # may stamp slightly earlier. Only the lead's LAST prompt, stamped within
    # the skew window, can be that copy; an earlier repeat is real history.
    last = next((i for i in range(len(lead) - 1, -1, -1) if lead[i].get("role") == "user"), None)
    if first_prompt and last is not None and lead[last].get("content") == first_prompt:
        stamp = _message_time(lead[last])
        if stamp is not None and start - stamp <= _SEAM_SKEW_SECONDS:
            return lead[:last]
    return lead


def _mirror_seam(mirror_messages: List[dict]) -> tuple[Optional[float], Optional[str]]:
    """The mirror's first timestamp and first prompt: where store history ends."""
    start = next((t for m in mirror_messages if (t := _message_time(m)) is not None), None)
    return start, _first_user_content(mirror_messages)


_SEAM_SKEW_SECONDS = 5.0

# (session id, transform, store version, mirror seam) -> built lead rows. A
# moved chat's store no longer changes, so polls reuse one answer instead of
# re-parsing. Reads run in the thread pool: the lock guards eviction.
_PRE_MOVE_CACHE_MAX = 256
_pre_move_cache: dict[tuple, List[dict]] = {}
_pre_move_cache_lock = threading.Lock()


def prepend_pre_move_history(session: dict, mirror_messages: List[dict], build) -> List[dict]:
    """Lead a moved chat's mirror transcript with store-only earlier turns.

    ``build`` is the endpoint's transform (``build_detail_messages`` or
    ``build_live_messages``). A failed store read keeps the mirror alone,
    except for a damaged block, which is raised.
    An empty store returns at once (no JSONL heal on this read path), and a
    store answer is cached per store version and mirror seam. Message
    positions stay stable for ``paginate_messages``: the lead is fixed for a
    given store version and sits before the mirror, which only grows at
    the end.
    """
    import copy

    sdk_session_id = session.get("sdk_session_id")
    if not mirror_messages or not sdk_session_id:
        return mirror_messages
    try:
        from app.core.message_resolver import resolve_working_dir
        from app.core.pg_session_store import _store_version_by_session_id_sync
        from app.core.provider.fluid_transcript import fluid_live_messages, is_fluid_session

        key = None
        if is_fluid_session(sdk_session_id):
            parsed, _usage = fluid_live_messages(sdk_session_id, resolve_working_dir(dict(session)))
        else:
            version = _store_version_by_session_id_sync(sdk_session_id)
            if not version[0]:
                return mirror_messages
            head = mirror_messages[0]
            key = (session["id"], build.__name__, tuple(version), head.get("epoch"),
                   head.get("id"), *_mirror_seam(mirror_messages))
            with _pre_move_cache_lock:
                cached = _pre_move_cache.get(key)
            if cached is not None:
                return copy.deepcopy(cached) + mirror_messages
            parsed, _usage = parse_session_history_via_store(
                sdk_session_id, resolve_working_dir(dict(session)), heal_from_jsonl=False)
        lead = history_before_mirror(parsed or [], mirror_messages)
        built = build(session["id"], lead) if lead else []
        if key is not None:
            with _pre_move_cache_lock:
                if key not in _pre_move_cache and len(_pre_move_cache) >= _PRE_MOVE_CACHE_MAX:
                    _pre_move_cache.pop(next(iter(_pre_move_cache)))
                _pre_move_cache[key] = copy.deepcopy(built)
        return built + mirror_messages
    except DamagedBlockError:
        raise  # The mirror alone would look like the whole chat.
    except Exception:
        logger.exception("Failed to read pre-move history for %s", session.get("id"))
        return mirror_messages


def load_event_messages(session_id: str) -> tuple[list[dict], bool]:
    """Project the persisted event mirror when no local transcript is available.

    Read in bounded event pages, but paginate only AFTER projection: a bubble
    may span pages and a late tool result updates an earlier tool card. The
    presence flag is independent of rendered messages (an event-only turn must
    never resurrect legacy user rows). Errors propagate so callers cannot
    mistake an unavailable mirror for a session with no event history.

    This is a REST transcript fold, not the frontend UI reducer: transient
    execution/task/retry presentation remains the event feed's responsibility.
    The envelope and harness-reminder filtering are shared with SSE via _wire.
    """
    from itertools import chain
    from app.db import session_events

    def rows():
        cursor = 0
        while page := session_events.get_events(session_id, cursor, limit=500):
            yield from page
            cursor = page[-1]["seq"]

    source = iter(rows())
    first = next(source, None)
    if first is None:
        return [], False
    return project_event_messages(session_id, chain((first,), source)), True


def _agent_post_revision(data) -> float:
    """An agent post's revision as the UI reducer reads it: a finite number, else 0."""
    import math

    value = data.get("revision") if isinstance(data, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return 0
    return value


def project_event_messages(session_id: str, rows, *, epoch=None) -> list[dict]:
    """The REST fold, shared by full replay and proven complete source windows."""
    import re
    from urllib.parse import quote
    from app.api.events import _wire
    from app.core.harness_reminders import mark_reply_before_note
    from app.db.session_questions import is_transcript_only_turn

    messages: list[dict] = []
    tools: dict[str, dict] = {}
    # Approval cards asked in words, by card id (see _approval_card).
    approvals: dict[str, dict] = {}
    # Owner-agent post cards by post_id: a later revision updates the card in
    # place (see _agent_post_revision), as the UI reducer's insertAgentPost.
    posts: dict[str, dict] = {}
    origins: dict[str, int] = {}
    open_message = None
    current_profile = None
    # The reducer's attemptStartSeq: the last event that ended a model
    # attempt. A discarded attempt's output is what came after it, apart from
    # transcript-only turns (voice, briefs): they run beside the attempt, so
    # they never move this and a discard leaves their messages.
    attempt_start = 0
    transcript_only: set[str] = set()

    def append(event: dict, **fields) -> dict:
        msg = {
            "id": event["id"], "seq": event["seq"], "epoch": epoch,
            "role": "assistant", "type": "text",
            "content": "", "streaming": False, **fields,
        }
        timestamp = event.get("timestamp") or event.get("created_at")
        metadata = {"timestamp": timestamp} if timestamp else {}
        if event.get("model"):
            metadata["model"] = event["model"]
        if metadata:
            msg["metadata"] = metadata
        profile = event.get("profile_id") or current_profile
        if profile:
            msg["profile_id"] = msg["profileId"] = profile
        messages.append(msg)
        origins[msg["id"]] = event["seq"]
        if is_transcript_only_turn(event.get("turn_id")):
            transcript_only.add(msg["id"])
        return msg

    for row in rows:
        if epoch is None:
            epoch = str(row["id"])
        # Exactly the envelope/reminder projection used by SSE replay.
        event = _wire(row)
        kind = event["type"]
        not_sent = kind == "message.user" and bool(event.get("not_sent"))
        if not is_transcript_only_turn(event.get("turn_id")) and not not_sent and (
            kind in ("turn.started", "message.user", "tool.result")
            or (kind == "system.note" and event.get("subtype") == "provider_retry")
        ):
            attempt_start = event["seq"]
        if kind == "turn.started":
            open_message = None
            current_profile = event.get("profile_id")
        elif not_sent:
            # Written as Stop lands: what the stopped turn is still flushing
            # keeps growing its own row above this one, as in the reducer.
            row_message = append(event, role="user", content=event.get("content") or "")
            row_message["metadata"] = {
                **row_message.get("metadata", {}), "not_sent": True, "not_sent_id": event["id"],
                "upload_paths": event.get("upload_paths") or [],
            }
        elif kind == "message.user":
            open_message = None
            # A steered user message can have a different sender; it must
            # not relabel the assistant already executing this turn.
            if current_profile is None or event.get("turn_id") in (None, "backfill"):
                current_profile = event.get("profile_id")
            if event.get("app_note"):
                mark_reply_before_note(messages)
            if event.get("content") or not event.get("app_note"):
                append(event, role="user", content=event.get("content") or "")
        elif kind in ("assistant.text_delta", "assistant.thinking_delta"):
            msg_type = "thinking" if kind == "assistant.thinking_delta" else "text"
            subtype = (event.get("subtype") or None) if msg_type == "thinking" else None
            if (
                open_message is None
                or open_message["type"] != msg_type
                or open_message.get("thinkingSubtype") != subtype
            ):
                open_message = append(event, id=f"{msg_type}-{event['id']}", type=msg_type)
                if subtype:
                    open_message["thinkingSubtype"] = subtype
            open_message["seq"] = event["seq"]
            previous, piece = open_message["content"], event.get("text") or ""
            if msg_type == "thinking" and previous.rstrip().endswith("**") and piece.lstrip().startswith("**"):
                open_message["content"] = previous.rstrip() + "\n\n" + piece.lstrip()
            else:
                open_message["content"] += piece
        elif kind == "message.assistant":
            open_message = None
            msg_type = "thinking" if event.get("kind") == "thinking" else "text"
            msg = append(event, type=msg_type, content=event.get("content") or "")
            if msg_type == "thinking" and event.get("subtype"):
                msg["thinkingSubtype"] = event["subtype"]
        elif kind in ("tool.use", "tool.input_delta"):
            tool_id = event.get("tool_use_id")
            if not tool_id:
                continue
            tool = tools.get(tool_id)
            # Updating arguments on an existing card does not interrupt
            # text streamed later in the log; opening a new card does.
            if kind == "tool.use" or tool is None:
                open_message = None
            if tool is None:
                tool = append(event, id=f"tooluse-{tool_id}", type="tool_use", toolId=tool_id, toolStatus="running")
                tools[tool_id] = tool
            tool["seq"] = event["seq"]
            if kind == "tool.use":
                tool["toolName"] = event.get("name") or ""
                tool["toolInput"] = event.get("input") or {}
                screenshot = event.get("screenshot")
                if screenshot:
                    artifact = re.fullmatch(r"/api/v1/artifacts/([0-9a-f]{64})(?:\?[^#]*)?", screenshot)
                    tool["toolScreenshot"] = (
                        f"/api/v1/artifacts/{artifact[1]}?session_id={quote(session_id, safe='')}"
                        if artifact else screenshot
                    )
            else:
                tool["partialToolInput"] = tool.get("partialToolInput", "") + (event.get("partial_json") or "")
                if not tool.get("toolName"):
                    tool["toolName"] = event.get("name") or ""
        elif kind == "tool.result":
            tool = tools.get(event.get("tool_use_id"))
            if tool is not None:
                tool["seq"] = event["seq"]
                tool["toolResult"] = event.get("content_preview") or ""
                tool["toolStatus"] = "error" if event.get("is_error") else "complete"
                hashes = event.get("artifact_hashes") or []
                digest = next((h for h in hashes if isinstance(h, str) and re.fullmatch(r"[0-9a-f]{64}", h)), None)
                if digest and not tool.get("toolScreenshot"):
                    tool["toolScreenshot"] = f"/api/v1/artifacts/{digest}?session_id={quote(session_id, safe='')}"
        elif kind == "system.note":
            if event.get("subtype") in ("background_tasks_changed", "model_info"):
                continue
            if event.get("subtype") == "attempt_discarded":
                # A model call the engine dropped (a provider safety check
                # declined it): its text, thinking and tool cards go, as in
                # the UI reducer. No card of its own.
                since = attempt_start
                attempt_start = event["seq"]
                open_message = None
                messages = [
                    m for m in messages
                    if not (m["role"] == "assistant" and m["type"] in ("text", "thinking", "tool_use")
                            and origins[m["id"]] > since and m["id"] not in transcript_only)
                ]
                origins = {m["id"]: origins[m["id"]] for m in messages}
                tools = {m["toolId"]: m for m in messages if m.get("toolId")}
                approvals = {k: m for k, m in approvals.items() if k in origins}
                posts = {k: m for k, m in posts.items() if m["id"] in origins}
                continue
            data = event.get("data") or {}
            if event.get("subtype") == "unsent_restored":
                # The row went back to the composer, as in the UI reducer.
                restored = data.get("message_id")
                messages = [m for m in messages
                            if not ((m.get("metadata") or {}).get("not_sent") and m["id"] == restored)]
                origins.pop(restored, None)
                continue
            post_id = data.get("post_id") if event.get("subtype") == "agent_post" else None
            if isinstance(post_id, str) and post_id in posts:
                # A later revision of a card already shown replaces its data
                # where it sits; a revision no newer changes nothing. Like the
                # reducer, it closes no open reply.
                shown = posts[post_id]
                if _agent_post_revision(data) > _agent_post_revision(shown["systemData"]):
                    shown["content"] = data.get("content") or data.get("text") or ""
                    shown["systemData"] = data
                continue
            open_message = None
            card = append(event, role="system", type="system", content=data.get("content") or data.get("text") or "",
                          systemSubtype=event.get("subtype"), systemData=data)
            if isinstance(post_id, str) and post_id:
                posts[post_id] = card
        elif kind == "system.compaction_boundary":
            open_message = None
            data = event.get("data") or {}
            subtype = "compact_boundary" if event.get("subtype") == "compact_boundary" and data.get("compact_metadata") else "compaction_boundary"
            append(event, role="system", type="system", systemSubtype=subtype, systemData=data)
        elif kind == "interaction.requested":
            card = _approval_card(event, messages)
            if card is None:
                continue
            existing = approvals.get(card["id"])
            if existing is not None:
                # A deferred request re-asked under the same id.
                existing["systemData"]["status"] = "pending"
                continue
            open_message = None
            approvals[card["id"]] = append(event, **card)
        elif kind in ("interaction.answered", "interaction.expired"):
            existing = approvals.get(_approval_card_id(event.get("request_id")))
            status = _approval_status(event) if existing is not None else None
            if status:
                existing["systemData"]["status"] = status
        elif kind == "transcript.rewound":
            from_seq = event.get("from_seq")
            if isinstance(from_seq, int) and not isinstance(from_seq, bool):
                messages = [m for m in messages if origins[m["id"]] < from_seq]
                origins = {m["id"]: origins[m["id"]] for m in messages}
                tools = {m["toolId"]: m for m in messages if m.get("toolId")}
                approvals = {k: m for k, m in approvals.items() if k in origins}
                posts = {k: m for k, m in posts.items() if m["id"] in origins}
                if open_message is not None and open_message["id"] not in origins:
                    open_message = None
        elif kind in ("turn.completed", "turn.aborted", "turn.parked"):
            open_message = None
    return messages


def build_detail_messages(session_id: str, jsonl_messages: List[dict]) -> List[dict]:
    """Transform parsed transcript entries into ``GET /sessions/{id}`` messages.

    Moved verbatim out of the endpoint so the whole transform (which also
    resolves per-message profiles from the DB) runs in a worker thread instead
    of on the event loop.

    Per-message profile resolution: JSONL/store entries carry no DB row id, so
    each user message's profile is read from the DB user rows by matching
    content and consuming the match in order (cached to avoid re-loading all DB
    messages). Popping left-to-right assigns the correct profile even when the
    profile changed mid-session and the same prompt text repeats. (This must
    reach the response: the SessionMessage model carries profile_id/profileId,
    which the frontend reads to label each bubble.)
    """
    from app.core.cost_utils import build_profile_queues

    profile_queues = build_profile_queues(session_id)
    messages: List[dict] = []

    # Use camelCase for frontend compatibility (toolName, toolInput, toolId)
    current_turn_profile = None
    for i, m in enumerate(jsonl_messages):
        # A user row reads its OWN profile from the ordered per-content queue
        # built from the DB user rows; that profile then carries to the turn's
        # assistant/thinking rows (which the transcript stores without a
        # profile) so each bubble keeps the profile that produced it instead of
        # falling back to the session's CURRENT profile when the user switches
        # selection.
        if m.get("role") == "user":
            queue = profile_queues.get(m.get("content", ""))
            current_turn_profile = queue.popleft() if queue else None
        msg_profile_id = current_turn_profile
        # Timestamps live in metadata (not Pydantic datetime fields); the
        # frontend reads them directly from metadata for display.
        msg_data = {
            "id": m.get("id", i),
            "seq": m.get("seq"),
            "epoch": m.get("epoch"),
            "role": m.get("role", "user"),
            "content": m.get("content", ""),
            "type": m.get("type"),  # Critical for tool_use/tool_result rendering
            "subtype": m.get("subtype"),  # For system messages (e.g., local_command)
            "systemSubtype": m.get("systemSubtype"),  # Frontend-compatible system subtype
            "systemData": m.get("systemData"),  # Structured data for system messages
            "toolName": m.get("toolName"),  # camelCase for frontend
            "toolInput": m.get("toolInput"),  # camelCase for frontend
            "toolId": m.get("toolId"),
            "toolResult": m.get("toolResult"),  # Tool output grouped with tool_use
            "toolStatus": m.get("toolStatus"),  # Status: running, complete, error
            "toolScreenshot": m.get("toolScreenshot"),  # Inline screenshot (Chrome/computer-use, Read of image)
            "tool_name": m.get("toolName"),  # Also include snake_case for compatibility
            "tool_input": m.get("toolInput"),  # Also include snake_case for compatibility
            "metadata": m.get("metadata"),
            "profile_id": msg_profile_id,
            "profileId": msg_profile_id,
            "created_at": None  # Let Pydantic use default; timestamp is in metadata
        }
        # Include subagent-specific fields if present
        if m.get("type") == "subagent":
            msg_data["agentId"] = m.get("agentId")
            msg_data["agentType"] = m.get("agentType")
            msg_data["agentDescription"] = m.get("agentDescription")
            msg_data["agentStatus"] = m.get("agentStatus")
            msg_data["agentChildren"] = m.get("agentChildren")
        messages.append(msg_data)
    return messages


# Optional fields the live wire shape carries when present (system, tool,
# subagent, metadata).
_OPTIONAL_LIVE_FIELDS = (
    "uuid",  # Raw JSONL entry uuid — lets the UI rewind by uuid directly
    "subtype", "systemSubtype", "systemData",
    "toolName", "toolId", "toolInput", "toolResult", "toolStatus",
    "toolScreenshot",  # inline screenshot (Chrome/computer-use, Read of image)
    "agentId", "agentType", "agentDescription", "agentPrompt",
    "agentStatus", "agentChildren", "agentUsage",
    "metadata",
)


def build_live_messages(session_id: str, jsonl_messages: List[dict]) -> List[dict]:
    """Transform parsed transcript entries into ``GET /sessions/{id}/live`` messages.

    Moved verbatim out of the endpoint (see ``build_detail_messages``) so the
    transform AND the profile-id resolution it triggers run off the event loop.
    """
    from app.core.cost_utils import attach_turn_profile_ids

    messages: List[dict] = []
    for m in jsonl_messages:
        msg = {
            "id": m.get("id", ""),
            "seq": m.get("seq"),
            "epoch": m.get("epoch"),
            "role": m.get("role", "user"),
            "type": m.get("type", "text"),
            "content": m.get("content", ""),
            "streaming": False,
        }
        for field in _OPTIONAL_LIVE_FIELDS:
            value = m.get(field)
            if value is not None:
                msg[field] = value
        messages.append(msg)

    # Per-message profile resolution — same ordered-queue merge as
    # GET /{id}: JSONL entries carry no DB row id, so each user message
    # consumes its content's queue built from the DB rows, and that profile
    # carries to the turn's assistant/thinking rows so each bubble keeps the
    # profile that produced it (rather than re-labelling to the session's
    # CURRENT profile on a switch).
    attach_turn_profile_ids(session_id, messages)
    return messages

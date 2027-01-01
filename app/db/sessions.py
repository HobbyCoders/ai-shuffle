"""Session and message database operations."""

from __future__ import annotations

import functools
import json
import re
import threading
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, TypedDict

from app.core.session_modes import normalize_session_mode, storage_session_mode
from app.db import session_event_store
from app.db.base import get_db, get_cursor, row_to_dict, rows_to_list, logger
from app.db.compat import ph, sql_ilike


# ============================================================================
# Cross-install session sharing
# ============================================================================

def _share_sessions_across_installs() -> bool:
    """True when sessions are shared across every install on a shared database.

    Default ON: a shared-database fleet sees every install's sessions in one
    place. Set the ``cluster_share_sessions`` system setting to a falsey value
    ("off"/"false"/"0") for per-install isolation.

    Read through the short-TTL memo: this runs on EVERY ``get_sessions*`` /
    ``search_sessions*`` call — i.e. on every sidebar refresh — for a value
    that changes approximately never. Writes
    through ``app.db.settings`` invalidate the memo immediately, so a toggle
    from this install takes effect at once; another install's toggle is picked
    up within the memo TTL.
    """
    from app.db import database
    val = database.get_system_setting_cached("cluster_share_sessions")
    if val is None:
        return True
    return val.strip().lower() not in ("0", "false", "off", "no")


def _instance_filter(_ph: str, col_prefix: str = "") -> tuple[str, list]:
    """SQL fragment + params restricting session rows to this install.

    Returns ``("", [])`` when sessions are shared cluster-wide (the default), so
    the caller's query returns every install's sessions. Otherwise returns an
    " AND (<col>instance_id = ? OR <col>instance_id IS NULL)" fragment plus the
    bound instance id. The fragment is written to slot in after an existing
    WHERE clause (callers use ``WHERE 1=1`` or ``WHERE st.tag_id = ?``).
    """
    if _share_sessions_across_installs():
        return "", []
    from app.core.config import settings
    return (
        f" AND ({col_prefix}instance_id = {_ph} OR {col_prefix}instance_id IS NULL)",
        [settings.effective_instance_id],
    )


# ============================================================================
# TypedDict definitions
# ============================================================================

class SessionRow(TypedDict):
    """Full session row from SELECT * FROM sessions."""
    id: str
    project_id: Optional[str]
    profile_id: Optional[str]
    api_user_id: Optional[str]
    sdk_session_id: Optional[str]
    worktree_id: Optional[str]
    worktree_branch: Optional[str]
    worktree_path: Optional[str]
    cloud_branch: Optional[str]
    automation_id: Optional[str]
    title: Optional[str]
    status: str
    is_active: bool
    total_cost_usd: float
    total_tokens_in: int
    total_tokens_out: int
    turn_count: int
    created_at: str
    updated_at: str
    last_user_message_at: Optional[str]
    last_user_message_seq: Optional[int]
    last_user_message_epoch: Optional[str]
    last_assistant_question_seq: Optional[int]
    last_assistant_question_epoch: Optional[str]
    parent_session_id: Optional[str]
    fork_point_message_index: Optional[int]
    v2_stream: bool
    # Owning install. Stamped at creation — this install's
    # ``effective_instance_id``, or the composer's device pick.
    instance_id: Optional[str]
    # Explicit placement, e.g. ``{"where": "runner:<id>"}``. NULL means the
    # implicit "follows its owner" default; a non-NULL value is a deliberate pin
    # (device pick / /move / /adopt) and is never auto-overridden.
    placement: Optional[Dict[str, Any]]
    working_set_ref: Optional[str]
    context_usage_json: Optional[Dict[str, Any]]
    provider_id: Optional[str]
    # Effective model the SDK/CLI session was last launched (or switched) with.
    # A record of what RAN — distinct from ``model`` below, which is what the
    # user picked.
    launched_model: Optional[str]
    # The FIRST model this session ever ran on, written once and never
    # overwritten. ``launched_model`` answers "what is it on now"; a session
    # that switched mid-flight lost the answer to "what did it start on"
    # entirely. NULL on rows created before the column existed.
    first_model: Optional[str]
    # The run binding chosen when this session was created. ``model`` is
    # the raw pick: a bare id/alias, or a ``prov:<providerId>:<modelId>``
    # composite that also settles ``provider_id``. NULL on older rows, which
    # fall back to ``launched_model`` and then the agent's legacy config.
    model: Optional[str]
    effort: Optional[str]
    permission_mode: Optional[str]
    # A delegated worker's dispatch ceiling, fixed at creation; NULL for every
    # other session. See ``session_modes.turn_permission_mode``.
    permission_ceiling: Optional[str]
    context_window: Optional[int]
    # Per-session fast mode: TRUE asks the leg for its expedited service,
    # NULL/FALSE runs standard.
    fast: Optional[bool]
    # Speed tier refining ``fast`` (app/core/model_speed.py): ``ultrafast``
    # with ``fast`` TRUE runs Ultrafast; anything else follows ``fast``.
    speed: Optional[str]
    # Sidepanel mode: NULL for a 'code' session (the full agentic surface, and
    # every row predating this column), 'chat' for the web-only chat surface,
    # 'voice' for an OpenAI Realtime call. See
    # ``app.core.session_modes``.
    mode: Optional[str]
    voice_config: Optional[Dict[str, Any]]
    # List-visibility flag: TRUE keeps the row out of the sessions-list
    # queries (wake-word "command" voice sessions); NULL/FALSE = visible.
    hidden: Optional[bool]
    # Persisted PR lifecycle. NULL = unknown; the sidepanel may still
    # infer an open PR from GitHub. pr_state is 'open' / 'merged' / 'closed'.
    pr_number: Optional[int]
    pr_url: Optional[str]
    pr_state: Optional[str]
    # Every PR this chat and its sub-agent workers opened, newest last:
    # ``{number, url, state, title, branch, source}``. NULL on older rows.
    pull_requests: Optional[List[Dict[str, Any]]]
    # The native leg's "# Workspace facts" snapshot, rendered once and reused
    # byte-for-byte on every later connect (see
    # ``set_session_workspace_facts``). NULL until the first native connect.
    workspace_facts: Optional[Dict[str, Any]]


class SessionSearchResult(TypedDict):
    """Session search result with match info."""
    id: str
    project_id: Optional[str]
    profile_id: Optional[str]
    api_user_id: Optional[str]
    title: Optional[str]
    status: str
    is_active: bool
    total_cost_usd: float
    total_tokens_in: int
    total_tokens_out: int
    turn_count: int
    created_at: str
    updated_at: str
    match_type: str
    match_snippet: Optional[str]
    match_time: Optional[str]


class SessionSearchResultPaginated(TypedDict):
    """Session search result with match info (paginated query includes extra columns)."""
    id: str
    project_id: Optional[str]
    profile_id: Optional[str]
    api_user_id: Optional[str]
    title: Optional[str]
    status: str
    is_active: bool
    total_cost_usd: float
    total_tokens_in: int
    total_tokens_out: int
    cache_creation_tokens: Optional[int]
    cache_read_tokens: Optional[int]
    context_tokens: Optional[int]
    turn_count: int
    parent_session_id: Optional[str]
    fork_point_message_index: Optional[int]
    created_at: str
    updated_at: str
    match_type: str
    match_snippet: Optional[str]
    match_time: Optional[str]
    match_count: int


class SessionMessageRow(TypedDict):
    """Full session message row from SELECT * FROM session_messages."""
    id: int
    session_id: str
    role: str
    content: str
    tool_name: Optional[str]
    tool_input: Optional[Dict[str, Any]]
    metadata: Optional[Dict[str, Any]]
    profile_id: Optional[str]
    version: int
    created_at: str
    updated_at: str


class SyncLogRow(TypedDict):
    """Sync log entry."""
    id: int
    session_id: str
    event_type: str
    entity_type: str
    entity_id: Optional[str]
    data: Optional[Dict[str, Any]]
    created_at: str


class ForkInfo(TypedDict):
    """Fork relationship info for a session."""
    has_forks: bool
    fork_parent_id: Optional[str]


# ============================================================================
# Session Operations
# ============================================================================

def get_session(session_id: str) -> Optional[SessionRow]:
    """Get a session by ID"""
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute("SELECT * FROM sessions WHERE id = %s", (session_id,))
        return row_to_dict(cursor.fetchone())


def get_session_by_sdk_id(sdk_session_id: str) -> Optional[SessionRow]:
    """Get a session by SDK session ID (the Claude Code session ID)"""
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute("SELECT * FROM sessions WHERE sdk_session_id = %s", (sdk_session_id,))
        return row_to_dict(cursor.fetchone())


def get_sessions(
    project_id: Optional[str] = None,
    profile_id: Optional[str] = None,
    status: Optional[str] = None,
    api_user_id: Optional[str] = None,
    api_users_only: bool = False,
    active_only: bool = False,
    tag_id: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    include_hidden: bool = False
) -> List[SessionRow]:
    """Get sessions with optional filters.

    Hidden sessions (wake-word "command" voice sessions) are excluded
    unless ``include_hidden`` is True; they stay fetchable via get_session.
    """
    base_query, params, col_prefix = _session_list_scope(
        project_id=project_id, profile_id=profile_id, status=status,
        api_user_id=api_user_id, api_users_only=api_users_only, active_only=active_only,
        tag_id=tag_id, include_hidden=include_hidden,
    )
    with get_db() as conn:
        return _offset_page(get_cursor(conn), base_query, params, col_prefix, limit, offset)


def _offset_page(cursor, base_query: str, params: list[Any], col_prefix: str,
                 limit: int, offset: int) -> List[SessionRow]:
    columns = "DISTINCT s.*" if col_prefix else "*"
    placeholder = ph()
    cursor.execute(
        f"SELECT {columns} {base_query} ORDER BY {col_prefix}updated_at DESC "
        f"LIMIT {placeholder} OFFSET {placeholder}",
        params + [limit, offset],
    )
    return rows_to_list(cursor.fetchall())


def get_sessions_paginated(
    project_id: Optional[str] = None,
    profile_id: Optional[str] = None,
    status: Optional[str] = None,
    api_user_id: Optional[str] = None,
    api_users_only: bool = False,
    active_only: bool = False,
    tag_id: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    include_hidden: bool = False
) -> tuple[List[SessionRow], int]:
    """Get sessions with optional filters, returning items and total count.

    Hidden sessions are excluded from BOTH the items and the total
    unless ``include_hidden`` is True — the filter lives in the shared WHERE
    clause so hidden rows never inflate the count.

    Returns:
        Tuple of (sessions list, total count)
    """
    base_query, params, col_prefix = _session_list_scope(
        project_id=project_id, profile_id=profile_id, status=status,
        api_user_id=api_user_id, api_users_only=api_users_only, active_only=active_only,
        tag_id=tag_id, include_hidden=include_hidden,
    )
    with get_db() as conn:
        cursor = get_cursor(conn)
        count = "COUNT(DISTINCT s.id)" if tag_id else "COUNT(*)"
        cursor.execute(f"SELECT {count} as cnt {base_query}", params)
        total = cursor.fetchone()["cnt"]
        return _offset_page(cursor, base_query, params, col_prefix, limit, offset), total


def _session_list_scope(
    project_id=None, profile_id=None, status=None, api_user_id=None,
    api_users_only=False, active_only=False, tag_id=None, include_hidden=False,
    exclude_archived=False, membership=None, device_id=None,
):
    """One visibility/membership predicate for offset pages, keyset pages and counts."""
    _ph = ph()
    if tag_id:
        inst_sql, inst_params = _instance_filter(_ph, "s.")
        base_query = f"""FROM sessions s
                       INNER JOIN session_tags st ON s.id = st.session_id
                       WHERE st.tag_id = {_ph}{inst_sql}"""
        params: List[Any] = [tag_id, *inst_params]
        col_prefix = "s."
    else:
        inst_sql, inst_params = _instance_filter(_ph, "")
        base_query = f"FROM sessions WHERE 1=1{inst_sql}"
        params = [*inst_params]
        col_prefix = ""

    if project_id:
        base_query += f" AND {col_prefix}project_id = {_ph}"
        params.append(project_id)
    if profile_id:
        base_query += f" AND {col_prefix}profile_id = {_ph}"
        params.append(profile_id)
    if status:
        base_query += f" AND {col_prefix}status = {_ph}"
        params.append(status)
    if active_only:
        base_query += f" AND {col_prefix}is_active = TRUE"
    # exclude_archived is a decode-only compatibility argument.
    if api_users_only:
        base_query += f" AND {col_prefix}api_user_id IS NOT NULL"
    elif api_user_id is not None:
        if api_user_id:
            base_query += f" AND {col_prefix}api_user_id = {_ph}"
            params.append(api_user_id)
        else:
            base_query += f" AND {col_prefix}api_user_id IS NULL"
    if not include_hidden:
        # NULL = visible (older rows). ``is_worker`` is the materialized
        # delegated-worker flag, so no per-row ``NOT EXISTS (... turns ...)``
        # probe is needed.
        base_query += f" AND COALESCE({col_prefix}hidden, FALSE) = FALSE"
        base_query += f" AND COALESCE({col_prefix}is_worker, FALSE) = FALSE"

    # A snoozed chat is settled with a wake time: it has its own list.
    if membership == "active":
        base_query += f" AND {col_prefix}is_active = TRUE"
    elif membership == "settled":
        base_query += f" AND COALESCE({col_prefix}is_active, FALSE) = FALSE AND {col_prefix}snoozed_until IS NULL"
    elif membership == "snoozed":
        base_query += f" AND COALESCE({col_prefix}is_active, FALSE) = FALSE AND {col_prefix}snoozed_until IS NOT NULL"
    if device_id:
        base_query += f" AND {col_prefix}instance_id = {_ph}"
        params.append(device_id)
    return base_query, params, col_prefix


def count_sessions(**filters) -> int:
    """Count the same visible cohort as get_sessions_cursor, without enrichment."""
    base_query, params, col_prefix = _session_list_scope(**filters)
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(f"SELECT COUNT(DISTINCT {col_prefix}id) AS cnt {base_query}", params)
        return cursor.fetchone()["cnt"]


def get_sessions_cursor(
    project_id: Optional[str] = None,
    profile_id: Optional[str] = None,
    status: Optional[str] = None,
    api_user_id: Optional[str] = None,
    api_users_only: bool = False,
    active_only: bool = False,
    tag_id: Optional[str] = None,
    limit: int = 50,
    cursor: Optional[str] = None,
    cursor_id: Optional[str] = None,
    include_hidden: bool = False,
    exclude_archived: bool = False,
    membership: Optional[str] = None,
    device_id: Optional[str] = None,
) -> tuple[List[Dict[str, Any]], Optional[str], Optional[str], bool]:
    """Get sessions using cursor-based pagination (keyset pagination).

    Uses (updated_at, id) as the cursor key for deterministic ordering.

    Hidden sessions are excluded unless ``include_hidden`` is True —
    the filter is part of the shared WHERE clause, so the limit+1 has_more
    probe never counts hidden rows. ``exclude_archived`` is accepted as a
    legacy no-op; converted history belongs in ordinary Settled paging.

    Returns:
        Tuple of (sessions, next_cursor, next_cursor_id, has_more)
    """
    base_query, params, col_prefix = _session_list_scope(
        project_id=project_id, profile_id=profile_id, status=status,
        api_user_id=api_user_id, api_users_only=api_users_only, active_only=active_only,
        tag_id=tag_id, include_hidden=include_hidden, exclude_archived=exclude_archived,
        membership=membership, device_id=device_id,
    )

    # Cursor condition: seek past the last seen (updated_at, id)
    if cursor and cursor_id:
        base_query += f" AND ({col_prefix}updated_at < %s OR ({col_prefix}updated_at = %s AND {col_prefix}id < %s))"
        params.extend([cursor, cursor, cursor_id])

    with get_db() as conn:
        db_cursor = get_cursor(conn)

        # Request limit+1 to detect has_more without a COUNT query
        fetch_limit = limit + 1
        if tag_id:
            data_query = f"SELECT DISTINCT s.* {base_query} ORDER BY s.updated_at DESC, s.id DESC LIMIT %s"
        else:
            data_query = f"SELECT * {base_query} ORDER BY updated_at DESC, id DESC LIMIT %s"
        db_cursor.execute(data_query, params + [fetch_limit])
        rows = rows_to_list(db_cursor.fetchall())

        has_more = len(rows) > limit
        if has_more:
            rows = rows[:limit]

        next_cursor: Optional[str] = None
        next_cursor_id: Optional[str] = None
        if rows and has_more:
            last = rows[-1]
            last_updated = last["updated_at"]
            next_cursor = last_updated.isoformat() if hasattr(last_updated, "isoformat") else last_updated
            next_cursor_id = last["id"]

        return rows, next_cursor, next_cursor_id, has_more


# create_session reads this worker's device id itself unless told it.
_LOOKUP = object()


def _refuse_reserved_session_id(session_id: Any, work_session: Any) -> None:
    """Refuse a work-run session id to anyone but the run engine, and the
    engine any id other than its event's own work session id."""
    from app.core.session_modes import reserved_work_session_id, work_session_id

    if not work_session:
        if reserved_work_session_id(session_id):
            raise ValueError("Session ids under 'watch-work-' are reserved for background work runs")
        return
    watch_id = work_session.get("watch_id") if isinstance(work_session, Mapping) else None
    event_id = work_session.get("event_id") if isinstance(work_session, Mapping) else None
    if (
        not isinstance(watch_id, str) or not watch_id
        or not isinstance(event_id, str) or not event_id
        or session_id != work_session_id(event_id)
    ):
        raise ValueError("A work session needs its watch and event, under its event's own id")


def create_session(
    session_id: str,
    profile_id: str,
    project_id: Optional[str] = None,
    title: Optional[str] = None,
    api_user_id: Optional[str] = None,
    parent_session_id: Optional[str] = None,
    fork_point_message_index: Optional[int] = None,
    worktree_id: Optional[str] = None,
    worktree_branch: Optional[str] = None,
    worktree_path: Optional[str] = None,
    automation_id: Optional[str] = None,
    *,
    is_active: bool = False,
    provider_id: Optional[str] = None,
    derive_provider_from_profile: bool = True,
    model: Optional[str] = None,
    effort: Optional[str] = None,
    permission_mode: Optional[str] = None,
    permission_ceiling: Optional[str] = None,
    context_window: Optional[int] = None,
    fast: Optional[bool] = None,
    speed: Optional[str] = None,
    mode: Optional[str] = None,
    hidden: bool = False,
    is_worker: bool = False,
    target_instance_id: Optional[str] = None,
    project_v2_id: Optional[str] = None,
    branch: Optional[str] = None,
    voice_config: Optional[Dict[str, Any]] = None,
    work_session: Optional[Mapping[str, str]] = None,
    away_mode: Optional[bool] = None,
    owner_permission_mode: Optional[str] = None,
    owner_away_mode: Optional[bool] = None,
    owner_worker: bool = False,
    worker_launch: Optional[Mapping[str, Any]] = None,
    _conn=None,
    _self_device_id: Any = _LOOKUP,
) -> SessionRow:
    """Create a new session

    Every session is created v2_stream=TRUE: the V2 event log is the only
    streaming path, so there is no non-V2 creation mode to distinguish.

    Args:
        session_id: Unique session identifier
        profile_id: Agent profile to use
        project_id: Optional legacy project to work in. NULL is a valid INSERT
            when composing by ``project_v2_id`` alone (no local ``projects`` row).
        title: Optional session title
        api_user_id: Optional API user owner
        parent_session_id: For forked sessions
        fork_point_message_index: Fork point index
        worktree_id: Optional worktree to link this session to
        worktree_branch: Optional branch name (persisted for display after worktree deletion)
        worktree_path: Optional worktree path (persisted for display after worktree deletion)
        automation_id: Automation that created this session (NULL = user/API session)
        project_v2_id: Optional origin-keyed project. Stamped at create so a
            remote-only compose is a DIRECT resolver hit on the first send.
        branch: Logical V2 branch. Bind at insert so even the first post-commit
            publication sees the checkout, never a session in the base folder.
        is_active: Whether the session starts in the Active group (user-initiated
            sessions are created active; imported/background ones are not)
        provider_id: Explicit model_providers binding for this session. When
            supplied it WINS over the profile-derived value below — the caller
            is binding the session to a provider the profile knows nothing
            about (ProviderAgent cross-provider workers). ``None`` (or "")
            falls back to a ``prov:`` model composite, then the profile.
        derive_provider_from_profile: When false, preserve an explicit native
            binding (``provider_id=None``) instead of falling back to the
            profile's top-level provider. Task workers use this because their
            provider comes from the caller, not the target profile.
        model: The model chosen for THIS session. Agents do not pin
            one, so this is the session's binding: a bare id/alias, or a
            ``prov:<providerId>:<modelId>`` composite. A composite also
            supplies the session's provider when no explicit ``provider_id``
            was passed, so the pick binds model and provider together.
            ``None`` leaves the row unbound and resolution falls back (see
            ``query_options.build_options_from_profile``).
        effort: Reasoning effort chosen for this session, or ``None``.
        permission_mode: Permission mode chosen for this session, or ``None``.
        permission_ceiling: A delegated worker's dispatch ceiling, or ``None``.
        context_window: Explicit input-window limit in tokens, or ``None`` to use
            the selected model/provider's registered default.
        fast: Fast mode chosen for this session, or ``None`` to leave the
            row unbound (the session runs at standard speed).
        speed: The speed tier (``standard``/``fast``/``ultrafast``); when set it
            decides ``fast`` too. See :mod:`app.core.model_speed`.
        mode: Sidepanel mode for this session — ``'chat'`` for the web-only
            chat surface, ``'voice'`` for an OpenAI Realtime voice call,
            ``'code'``/``None`` for the ordinary agentic surface.
            ``'code'`` (and anything unrecognized) persists as NULL; the API
            model coalesces it back to ``'code'``.
        hidden: Keep this session out of the sessions-list queries —
            wake-word "command" voice sessions are born hidden so they never
            flash into "recent sessions". List-visibility only: the row is
            still fetchable by id.
        is_worker: Mark this session as a delegated ProviderAgent worker.
            Workers are also created ``hidden=True``; this flag is the durable,
            queryable fact the list queries filter on. ``False`` (the default)
            = a normal session.
        target_instance_id: Create this session OWNED BY another install (the
            composer's device picker). The row is stamped with that install as
            ``instance_id`` AND with an EXPLICIT sticky ``placement`` pin
            (``{"where": "runner:<id>"}``), exactly like
            :func:`pin_session_placement` writes — the user chose this device,
            so the choice must survive sends from any other device (an implicit
            NULL-placement pin would be auto-adoptable). ``None`` (the default):
            this install owns the row and ``placement`` stays NULL.
        work_session: ``{"watch_id": ..., "event_id": ...}`` when the run
            engine creates a background work run's own session, under
            ``session_modes.work_session_id(event_id)``. The row is stored in
            the Chat mode whatever ``mode`` says, and its local
            ``work_sessions`` marker (what classifies it) is written in the
            same transaction. Ids under ``session_modes.WORK_SESSION_PREFIX``
            are reserved for it: every other caller (chat, REST, peers) is
            refused one.
        _conn: Optional existing DB connection for transaction grouping
    """
    from app.core.config import settings
    _refuse_reserved_session_id(session_id, work_session)
    if work_session:
        # A work run's transport is the Chat lane's (no setting sources,
        # plugins or hooks), whatever the caller passed.
        mode = "chat"
    now = datetime.now(timezone.utc).isoformat()
    target_instance_id = (target_instance_id or "").strip() or None
    project_v2_id = (project_v2_id or "").strip() or None
    project_id = project_id or None
    if api_user_id and project_id is None and project_v2_id is None:
        # A project-limited API key never owns a projectless session (its cwd
        # would be the workspace root holding every project): file it under
        # the key's project, exactly as the REST create routes do. Every
        # create path — chat WebSocket, REST, workers — goes through here.
        from app.db.api_users import get_api_user
        _api_user = get_api_user(api_user_id, _conn=_conn, include_removed=True)
        if _api_user and _api_user.get("project_id"):
            project_id = _api_user["project_id"]
    instance_id = target_instance_id or settings.effective_instance_id
    # Per-session provider binding: resolve the profile's
    # configured provider ONCE, at creation, and stamp it into
    # sessions.provider_id. Every subsequent turn/spawn reads THIS binding (see
    # query_options.build_options_from_profile), so editing the profile later
    # never reroutes a live session. NULL = no provider binding;
    # a native profile (no config.provider) and an unresolvable profile both
    # stay NULL.
    #
    # An EXPLICIT ``provider_id`` argument short-circuits that resolution and
    # wins: a ProviderAgent worker session is bound to the provider the
    # tool call named, not to whatever its (inherited) profile happens to
    # configure.
    resolved_provider_id = (provider_id or "").strip() or None
    # The session's own run binding. A ``prov:`` composite carries the
    # provider with the model, so an explicit provider_id aside, the user's
    # model pick is what binds the session to a provider — the agent's legacy
    # config.provider is only consulted when neither says anything.
    selected_model = (model or "").strip() or None
    selected_effort = (effort or "").strip() or None
    selected_permission_mode = (permission_mode or "").strip() or None
    selected_permission_ceiling = (permission_ceiling or "").strip() or None
    try:
        selected_context_window = int(context_window) if context_window else None
    except (TypeError, ValueError):
        selected_context_window = None
    if selected_context_window is not None and selected_context_window <= 0:
        selected_context_window = None
    from app.core.model_speed import stored_pair

    _pair = stored_pair(fast, speed)
    selected_fast, selected_speed = _pair["fast"], _pair["speed"]
    if resolved_provider_id is None and selected_model:
        from app.core.query_options import decode_provider_model

        decoded = decode_provider_model(selected_model)
        if decoded:
            resolved_provider_id = decoded[0]
            derive_provider_from_profile = False
    if resolved_provider_id is None and derive_provider_from_profile:
        try:
            from app.db.profiles import get_profile
            _profile = get_profile(profile_id)
            if _profile:
                resolved_provider_id = (_profile.get("config") or {}).get("provider") or None
        except Exception:  # noqa: BLE001 — binding is best-effort; NULL = native
            resolved_provider_id = None
    # ``'code'`` is stored as NULL so a new code session is indistinguishable
    # from every row written before modes existed; normalizing first means an
    # unknown string is filed as code rather than persisted verbatim.
    resolved_mode = storage_session_mode(normalize_session_mode(mode))
    # Worker network: the device this session executes on. A target that is
    # a network device id (the composer's runner picker) owns the row; a
    # legacy instance id maps through the network's legacy map; otherwise the
    # row is ours.
    owner_device_id = None
    try:
        from app.network import runners as _runners
        if target_instance_id:
            resolved = _runners.resolve_runner_id(target_instance_id)
            owner_device_id = resolved if _runners.find(resolved) else None
        elif _self_device_id is not _LOOKUP:
            # Read by a caller that holds a transaction, before it opened it:
            # the lookup checks out its own connection.
            owner_device_id = _self_device_id
        else:
            owner_device_id = _runners.self_device_id()
    except Exception:  # noqa: BLE001 — stamping is best-effort; NULL means "this worker"
        owner_device_id = None
    columns = ["id", "profile_id", "project_id", "project_v2_id", "title", "api_user_id", "parent_session_id", "fork_point_message_index", "worktree_id", "worktree_branch", "worktree_path", "automation_id", "instance_id", "owner_device_id", "is_active", "v2_stream", "created_at", "updated_at", "provider_id", "model", "effort", "permission_mode", "permission_ceiling", "context_window", "fast", "speed", "mode", "hidden", "is_worker"]
    params = [session_id, profile_id, project_id, project_v2_id, title, api_user_id, parent_session_id, fork_point_message_index, worktree_id, worktree_branch, worktree_path, automation_id, instance_id, owner_device_id, is_active, True, now, now, resolved_provider_id, selected_model, selected_effort, selected_permission_mode, selected_permission_ceiling, selected_context_window, selected_fast, selected_speed, resolved_mode, hidden, bool(is_worker)]
    if branch is not None:
        columns.append("branch")
        params.append(branch)
    if away_mode is not None:
        columns.append("away_mode")
        params.append(bool(away_mode))
    if api_user_id:
        for column, value in (("owner_permission_mode", owner_permission_mode), ("owner_away_mode", owner_away_mode)):
            if value is not None:
                columns.append(column)
                params.append(value)
        if owner_worker and is_worker:
            columns.append("owner_worker")
            params.append(True)
        elif worker_launch and is_worker:
            columns.append("worker_launch")
            params.append(json.dumps(worker_launch))
    if voice_config is not None:
        columns.append("voice_config")
        params.append(json.dumps(voice_config))
    if target_instance_id:
        # Serialized to a JSON string (not a dict) so the SQLite test shim, which
        # stores JSONB columns as TEXT, round-trips identically to Postgres —
        # same handling as pin_session_placement / adopt_session.
        columns.append("placement")
        params.append(json.dumps({"where": f"runner:{target_instance_id}"}))
    # RETURNING * instead of a follow-up get_session(): one round trip, and the
    # row returned is exactly the one just written.
    sql = f"""INSERT INTO sessions ({", ".join(columns)})
               VALUES ({", ".join(["%s"] * len(columns))})
               RETURNING *"""
    params = tuple(params)

    def _insert(cursor: Any) -> SessionRow:
        cursor.execute(sql, params)
        row = row_to_dict(cursor.fetchone())
        if parent_session_id and fork_point_message_index is not None:
            # A fork copies the conversation, so it keeps the Google fence's
            # stored fact (app/core/google_workspace/fence.py) with it.
            cursor.execute(
                "UPDATE sessions SET google_data_at = (SELECT p.google_data_at FROM sessions p WHERE p.id = %s) "
                "WHERE id = %s", (parent_session_id, session_id))
        if work_session:
            from app.db.watches import mark_work_session

            mark_work_session(cursor, session_id, work_session["watch_id"], work_session["event_id"])
        return row

    if _conn is not None:
        return _insert(get_cursor(_conn))
    with get_db() as conn:
        return _insert(get_cursor(conn))


def create_session_with_stats(
    session_id: str,
    profile_id: str,
    project_id: Optional[str] = None,
    title: Optional[str] = None,
    api_user_id: Optional[str] = None,
    sdk_session_id: Optional[str] = None,
    total_cost_usd: float = 0.0,
    total_tokens_in: int = 0,
    total_tokens_out: int = 0,
    turn_count: int = 0,
    created_at: Optional[str] = None
) -> SessionRow:
    """Create a new session with all stats in a single atomic transaction.

    This is used for importing sessions where all metadata is known upfront.
    Using a single transaction ensures no orphaned sessions if any part fails.

    Args:
        session_id: Unique session identifier
        profile_id: Agent profile to use
        project_id: Optional project to work in
        title: Optional session title
        api_user_id: Optional API user owner
        sdk_session_id: Optional Claude SDK session ID for imported sessions
        total_cost_usd: Total cost in USD
        total_tokens_in: Total input tokens
        total_tokens_out: Total output tokens
        turn_count: Number of conversation turns
        created_at: Optional creation timestamp (ISO format), defaults to now
    """
    from app.core.config import settings
    _refuse_reserved_session_id(session_id, False)
    now = datetime.now(timezone.utc).isoformat()
    ts_created = created_at or now
    instance_id = settings.effective_instance_id
    _phs13 = ", ".join(["%s"] * 13)
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            f"""INSERT INTO sessions (
                id, profile_id, project_id, title, api_user_id,
                sdk_session_id, total_cost_usd, total_tokens_in, total_tokens_out, turn_count,
                instance_id, created_at, updated_at
            ) VALUES ({_phs13}) RETURNING *""",
            (session_id, profile_id, project_id, title, api_user_id,
             sdk_session_id, total_cost_usd, total_tokens_in, total_tokens_out, turn_count,
             instance_id, ts_created, now)
        )
        return row_to_dict(cursor.fetchone())


def update_session(
    session_id: str,
    sdk_session_id: Optional[str] = None,
    title: Optional[str] = None,
    status: Optional[str] = None,
    cost_increment: float = 0,
    tokens_in_increment: int = 0,
    tokens_out_increment: int = 0,
    turn_increment: int = 0,
    cache_read_increment: int = 0,
    cache_creation_increment: int = 0,
    model_calls_increment: int = 0,
    worktree_id: Optional[str] = None,
    last_input_tokens: Optional[int] = None,
    cache_creation_tokens: Optional[int] = None,
    cache_read_tokens: Optional[int] = None,
    launched_model: Optional[str] = None,
    v2_stream: Optional[bool] = None,
    _conn=None,
) -> Optional[SessionRow]:
    """Update a session with usage stats

    Args:
        sdk_session_id: Set to an SDK session ID, or empty string "" to clear (NULL)
        worktree_id: Set to a worktree ID to link, or empty string "" to unlink
        cache_read_increment / cache_creation_increment: per-turn cache tokens
            ADDED to the cumulative ``total_cache_*`` columns. ``tokens_in_increment``
            carries FRESH input only (usage is normalized Anthropic-style), so
            these are the rest of the prompt — without them a cache-heavy session's
            cumulative totals miss most of what it actually sent.
        model_calls_increment: API hops inside the turn, added to
            ``total_model_calls``. Distinct from ``turn_increment``, which counts
            USER-VISIBLE turns (one per completed turn).
        last_input_tokens / cache_creation_tokens / cache_read_tokens: absolute
            per-turn context-window values for the latest turn. These overwrite
            (not increment) so the context bar reflects the most recent turn —
            they are a SNAPSHOT, which is exactly why the cumulative columns above
            have to exist separately.
        launched_model: Effective model the session was launched (or switched)
            with, persisted at spawn/link time so the host-op guard can read it
            without waiting for turn-end message commits. Also seeds
            ``first_model`` on the FIRST write only (COALESCE) — that column
            records what the session started on and is never overwritten.
    """
    if status == "archived":
        # The legacy archive form settles: the agent's conversation refuses it
        # here too, so no caller can skip the rule (PATCH checks it earlier).
        from app.network import session_active

        session_active.refuse_agent_settle(session_id, False)
    updates = ["updated_at = %s"]
    values = [datetime.now(timezone.utc).isoformat()]

    if sdk_session_id is not None:
        updates.append("sdk_session_id = %s")
        # Empty string means clear (set to NULL) — used after a full rewind
        # empties the transcript, so the next turn starts a fresh SDK session
        # instead of resuming a conversation that no longer exists.
        values.append(sdk_session_id if sdk_session_id else None)
    if title is not None:
        updates.append("title = %s")
        values.append(title)
    if status is not None:
        updates.append("status = %s")
        values.append("active" if status == "archived" else status)
        if status == "archived":
            # The legacy archive form is a settle: it also ends a snooze.
            updates.append("is_active = FALSE")
            updates.append("snoozed_until = NULL")
    # Truthiness (not `!= 0`) on purpose: a None increment passes `!= 0` and
    # emits `col = col + NULL`, which NULLs the column for good — that is what
    # broke GET /api/v1/sessions/cursor (pydantic float validation on
    # total_cost_usd) once a provider started reporting None usage/cost.
    if cost_increment:
        updates.append("total_cost_usd = total_cost_usd + %s")
        values.append(cost_increment)
    if tokens_in_increment:
        updates.append("total_tokens_in = total_tokens_in + %s")
        values.append(tokens_in_increment)
    if tokens_out_increment:
        updates.append("total_tokens_out = total_tokens_out + %s")
        values.append(tokens_out_increment)
    if turn_increment:
        updates.append("turn_count = turn_count + %s")
        values.append(turn_increment)
    if cache_read_increment:
        updates.append(
            "total_cache_read_tokens = COALESCE(total_cache_read_tokens, 0) + %s"
        )
        values.append(cache_read_increment)
    if cache_creation_increment:
        updates.append(
            "total_cache_creation_tokens = "
            "COALESCE(total_cache_creation_tokens, 0) + %s"
        )
        values.append(cache_creation_increment)
    if model_calls_increment:
        updates.append(
            "total_model_calls = COALESCE(total_model_calls, 0) + %s"
        )
        values.append(model_calls_increment)
    if worktree_id is not None:
        updates.append("worktree_id = %s")
        # Empty string means unlink (set to NULL)
        values.append(worktree_id if worktree_id else None)
    if last_input_tokens is not None:
        updates.append("last_input_tokens = %s")
        values.append(last_input_tokens)
    if cache_creation_tokens is not None:
        updates.append("cache_creation_tokens = %s")
        values.append(cache_creation_tokens)
    if cache_read_tokens is not None:
        updates.append("cache_read_tokens = %s")
        values.append(cache_read_tokens)
    if launched_model is not None:
        updates.append("launched_model = %s")
        values.append(launched_model)
        # Same write, second column, set-once semantics: COALESCE keeps the
        # FIRST value and ignores every later one, so no caller has to remember
        # to pass it and no mid-session switch can clobber it. Doing it here
        # rather than at the call sites is deliberate — ``launched_model`` is
        # persisted from four separate spawn/switch paths, and an attribution
        # column that depends on all of them remembering is one that will
        # eventually be wrong.
        updates.append("first_model = COALESCE(first_model, %s)")
        values.append(launched_model)
    if v2_stream is not None:
        updates.append("v2_stream = %s")
        values.append(bool(v2_stream))

    values.append(session_id)

    # RETURNING * makes this ONE statement instead of UPDATE-then-SELECT, on a
    # path every turn hits several times.
    with (nullcontext(_conn) if _conn is not None else get_db()) as conn:
        cursor = get_cursor(conn)
        if status == "archived":
            # Trusted legacy DB callers must update the shared projection too;
            # otherwise an older membership row can undo this settle on peers.
            from app.network import session_active
            from app.db import network as store
            store.lock_state(cursor)
            cursor.execute("SELECT id FROM sessions WHERE id=%s FOR UPDATE", (session_id,))
            if cursor.fetchone():
                session_active._record_active(cursor, session_id, False)
        cursor.execute(
            f"UPDATE sessions SET {', '.join(updates)} WHERE id = %s RETURNING *",
            values
        )
        return row_to_dict(cursor.fetchone())


def _provider_for_model_pick(
    session_id: str, pick: str
) -> tuple[Optional[str], bool]:
    """Resolve what a model pick means for a session's ``provider_id``.

    Returns ``(provider_id, should_write)``. Mirrors the two rebind shapes the
    turn itself applies: a ``prov:<providerId>:<modelId>`` composite names its
    provider outright, and a plain native-Claude pick that the currently bound
    provider does not curate drops the session back to the native leg. Anything
    else (a bare model belonging to the bound provider, a custom id) leaves the
    binding untouched — as does any lookup failure, since a stale binding is far
    better than one wrongly cleared.
    """
    from app.core.query_options import decode_provider_model, is_native_claude_model

    decoded = decode_provider_model(pick)
    if decoded:
        return decoded[0], True
    if not is_native_claude_model(pick):
        return None, False

    row = get_session(session_id)
    bound = (row or {}).get("provider_id")
    if not bound:
        return None, False
    try:
        from app.db.model_providers import resolve_model_provider
        from app.core.provider_agent import keeps_bare_pick

        if keeps_bare_pick(resolve_model_provider(bound, include_token=False), pick):
            return None, False
    except Exception:  # noqa: BLE001 — never clear a binding on a lookup failure
        logger.debug(
            "run-binding: could not check provider %s for model %s", bound, pick,
            exc_info=True,
        )
        return None, False
    return None, True


#: Who sets a chat's permission mode or Away mode, for :func:`settings_for`.
SET_BY_OWNER = "owner"  # for the whole chat
SENT_BY_OWNER = "owner_message"  # with a message, for the owner's own requests


def settings_for(row: Optional[Mapping[str, Any]], *, owner: bool) -> Optional[Mapping[str, Any]]:
    """``row`` with the permission mode and Away mode of whoever asked.

    In an API key's chat ``permission_mode`` and ``away_mode`` are for the key's
    requests; the owner's use what the owner set there, else the defaults. Every
    other chat has one of each, and so does a worker, which has one requester."""
    if not owner or not row or not row.get("api_user_id") or row.get("is_worker"):
        return row
    return {**row, "permission_mode": row.get("owner_permission_mode"),
            "away_mode": row.get("owner_away_mode")}


_AGENT_MODE = "(SELECT a.config->>'permission_mode' FROM agents a WHERE a.id = sessions.profile_id)"


def keep_owner_permission_mode(cursor: Any) -> None:
    """Upgrade: a mode stored in a key's chat before each had their own is the
    key's, and the owner's too where it asks or the agent's own mode is looser."""
    from app.core.session_modes import PERMISSION_MODE_STRICTNESS

    whens = " ".join(f"WHEN '{mode}' THEN {i}" for i, mode in enumerate(PERMISSION_MODE_STRICTNESS))
    cursor.execute(
        "UPDATE sessions SET owner_permission_mode = permission_mode "
        "WHERE api_user_id IS NOT NULL AND COALESCE(permission_mode, '') <> '' AND NOT COALESCE(is_worker, FALSE) "
        f"AND (CASE permission_mode {whens} ELSE 0 END = 0 "
        f"OR CASE permission_mode {whens} ELSE 0 END < CASE {_AGENT_MODE} {whens} ELSE 0 END)")


def owner_mode_from_older(cursor: Any, record: Mapping[str, Any]) -> Optional[str]:
    """The owner's mode in a key's chat for a ``record`` from a worker that
    keeps one mode per chat: as here, unless the record's asks or is stricter."""
    from app.core.session_modes import strictest_permission_mode

    cursor.execute("SELECT owner_permission_mode AS mode FROM sessions WHERE id = %s", (record["id"],))
    row = cursor.fetchone()
    held = row["mode"] if row else None
    stored = record.get("permission_mode")
    if not stored or not record.get("api_user_id") or record.get("is_worker"):
        return held
    if strictest_permission_mode(stored) == "default":
        return stored
    runs = held
    if not runs:
        cursor.execute("SELECT config->>'permission_mode' AS mode FROM agents WHERE id = %s", (record.get("profile_id"),))
        row = cursor.fetchone()
        runs = (row["mode"] if row else None) or "default"
    return stored if strictest_permission_mode(stored, runs) != strictest_permission_mode(runs) else held


def _set_for(column: str, value: Any, set_by: Optional[str]) -> tuple:
    """``(assignments, values)`` that store ``column`` for whoever set it. A
    setting that does not say is the key's, in a key's chat. A worker's is its
    own (:func:`settings_for`)."""
    if set_by is None:
        return [f"{column} = %s"], [value]
    owners = f"owner_{column} = CASE WHEN api_user_id IS NULL OR is_worker THEN NULL ELSE %s END"
    if set_by == SENT_BY_OWNER:
        return [f"{column} = CASE WHEN api_user_id IS NULL OR is_worker THEN %s ELSE {column} END", owners], [value, value]
    return [f"{column} = %s", owners], [value, value]


def set_session_run_binding(
    session_id: str,
    *,
    model: Optional[str] = None,
    effort: Optional[str] = None,
    permission_mode: Optional[str] = None,
    context_window: Optional[int] = None,
    fast: Optional[bool] = None,
    workspace_project_ids: Optional[List[str]] = None,
    preserve_provider: bool = False,
    clear_effort: bool = False,
    away_mode: Optional[bool] = None,
    fast_pinned: Optional[bool] = None,
    speed: Optional[str] = None,
    set_by: Optional[str] = None,
) -> None:
    """Persist the run binding a turn actually used onto its session.

    Agents do not pin a model, so the session row carries the choice. The
    composer sends its current selection with every send; writing it back here
    makes a mid-session switch stick server-side, which is what lets another
    device — and a server-initiated turn such as a wakeup, automation, or
    connector message — run on the model the user last chose rather than on a
    default.

    The model also settles ``provider_id``, mirroring the rebind the turn itself
    performs (see ``query_options.build_options_from_profile``) so the row never
    disagrees with the leg the turn ran on: a ``prov:<providerId>:<modelId>``
    composite binds that provider, and a plain native-Claude pick the bound
    provider does not curate clears the binding back to native. Voice context
    updates pass ``preserve_provider`` because that provider funds Realtime,
    while the model binding selects a worker.

    ``None`` leaves a field alone; only non-empty values are written (a turn
    that sent no override must not erase the binding). ``fast`` is the one
    exception to "non-empty": it is a BOOLEAN, so ``False`` is a real value the
    user picked and is written through — only ``None`` (the field was absent)
    leaves the row alone. ``clear_effort`` explicitly removes the session's
    effort binding (the live settings endpoint's model-default choice).
    ``fast_pinned`` marks a delegated worker whose fast mode the owner set in
    the worker's own chat, so a parent's later toggle leaves it alone.
    ``set_by`` (:data:`SET_BY_OWNER`, :data:`SENT_BY_OWNER`) is who chose the
    permission mode and Away mode; None is the key, in a key's chat.
    """
    updates: List[str] = []
    values: List[Any] = []

    clean_model = (model or "").strip()
    if clean_model:
        updates.append("model = %s")
        values.append(clean_model)
        if not preserve_provider:
            rebound_provider, rebind = _provider_for_model_pick(session_id, clean_model)
            if rebind:
                updates.append("provider_id = %s")
                values.append(rebound_provider)
    clean_effort = (effort or "").strip()
    if clean_effort or clear_effort:
        updates.append("effort = %s")
        values.append(clean_effort or None)
    clean_permission = (permission_mode or "").strip()
    if clean_permission:
        columns, stored = _set_for("permission_mode", clean_permission, set_by)
        updates += columns
        values += stored
    try:
        clean_context_window = int(context_window) if context_window else None
    except (TypeError, ValueError):
        clean_context_window = None
    if clean_context_window is not None and clean_context_window > 0:
        updates.append("context_window = %s")
        values.append(clean_context_window)
    # Boolean binding: False is a real pick ("turn fast mode off"), so it
    # must reach the row. Only an absent field (None) is a no-op.
    # ``speed`` and ``fast`` are stored as one agreeing pair
    # (app/core/model_speed.stored_pair): a ``speed`` pick writes the ``fast``
    # it implies, and ``fast`` alone (an older client) is normalized against
    # the row's current pair inside the UPDATE itself (the right-hand side
    # reads the old values), so no read races a concurrent write.
    from app.core.model_speed import normalize_speed, stored_pair

    speed_pick = normalize_speed(speed)
    if speed_pick is not None:
        pair = stored_pair(speed=speed_pick)
        updates += ["fast = %s", "speed = %s"]
        values += [pair["fast"], pair["speed"]]
    elif fast:
        updates += ["fast = %s",
                    "speed = CASE WHEN fast AND speed = 'ultrafast' THEN 'ultrafast' ELSE 'fast' END"]
        values.append(True)
    elif fast is not None:
        updates += ["fast = %s", "speed = %s"]
        values += [False, "standard"]
    # Away mode is boolean the same way: False is "the owner is back".
    if away_mode is not None:
        columns, stored = _set_for("away_mode", bool(away_mode), set_by)
        updates += columns
        values += stored
    if fast_pinned is not None:
        updates.append("fast_pinned = %s")
        values.append(bool(fast_pinned))

    # An empty list explicitly removes every additional folder.
    if workspace_project_ids is not None:
        from app.core.workspace_folders import normalize_workspace_project_ids
        updates.append("workspace_project_ids = %s")
        values.append(json.dumps(normalize_workspace_project_ids(workspace_project_ids)))

    if not updates:
        return
    values.append(session_id)
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            f"UPDATE sessions SET {', '.join(updates)} WHERE id = %s",
            values,
        )


def set_session_agent(session_id: str, agent_id: str, *, by_key: bool = False) -> bool:
    """Make ``agent_id`` the chat's agent; True when that changed the row.

    An agent that no longer exists changes nothing. ``by_key``: an API key
    picked it, so the owner's requests keep the permission mode they had.
    """
    keep = (", owner_permission_mode = CASE WHEN api_user_id IS NULL OR is_worker THEN owner_permission_mode "
            f"ELSE COALESCE(owner_permission_mode, {_AGENT_MODE}, 'default') END" if by_key else "")
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            f"UPDATE sessions SET profile_id = %s{keep} WHERE id = %s "
            "AND (profile_id IS NULL OR profile_id <> %s) "
            "AND EXISTS (SELECT 1 FROM agents WHERE id = %s)",
            (agent_id, session_id, agent_id, agent_id),
        )
        return cursor.rowcount > 0


def set_session_voice_binding(session_id: str, config: Dict[str, Any]) -> None:
    """Pin call transport separately from the conversation's text model/provider."""
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "UPDATE sessions SET voice_config = %s WHERE id = %s",
            (json.dumps(config), session_id),
        )


def patch_voice_session_context(session_id: str, changes: Dict[str, Any], *, set_by: Optional[str] = None) -> None:
    """Apply a validated sparse voice PATCH: missing is unchanged, null clears.

    The Realtime funding provider is deliberately outside this allowlist. Turn
    binding retains its separate None-means-inherit contract. ``set_by`` is as
    in :func:`set_session_run_binding`.
    """
    allowed = {"model", "effort", "permission_mode", "context_window", "fast"}
    if changes.keys() - allowed:
        raise ValueError("Unsupported voice context field")
    if not changes:
        return
    kept = []
    if changes.get("fast") is True:
        # The fast-only rule (model_speed.stored_pair), read in the UPDATE: an
        # attached chat keeps a stored Ultrafast; a voice row runs Fast at most.
        kept = ["speed = CASE WHEN COALESCE(mode, '') <> 'voice' AND fast "
                "AND speed = 'ultrafast' THEN 'ultrafast' ELSE 'fast' END"]
    elif "fast" in changes:
        from app.core.model_speed import stored_pair

        changes = {**changes, **stored_pair(changes["fast"])}
    assignments, values = list(kept), []
    for field, value in changes.items():
        columns, stored = _set_for(field, value, set_by if field == "permission_mode" else None)
        assignments += columns
        values += stored
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            f"UPDATE sessions SET {', '.join(assignments)} WHERE id = %s",
            [*values, session_id],
        )


def set_session_context_usage(session_id: str, data: Dict[str, Any]) -> None:
    """Persist the latest SDK context-window usage breakdown for a session.

    ``data`` is the raw SDK ``get_context_usage()`` payload. It is wrapped as
    ``{"captured_at": <iso>, "data": <data>}`` and stored in the nullable
    ``sessions.context_usage_json`` JSONB column, overwriting any prior
    snapshot. Serialized to a JSON string so the SQLite test shim (which stores
    JSONB columns as TEXT) round-trips identically to Postgres.
    """
    wrapped = {
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "data": data,
    }
    payload_json = json.dumps(wrapped)
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "UPDATE sessions SET context_usage_json = %s WHERE id = %s",
            (payload_json, session_id),
        )


def get_session_context_usage_snapshot(session_id: str) -> Optional[Dict[str, Any]]:
    """Read the persisted context-usage snapshot for a session.

    Returns the wrapped ``{"captured_at": <iso>, "data": {...}}`` dict, or
    ``None`` when the column is empty / the session does not exist. Decodes the
    JSONB value (Postgres returns a dict; the SQLite test shim stores TEXT).
    """
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "SELECT context_usage_json FROM sessions WHERE id = %s",
            (session_id,),
        )
        row = cursor.fetchone()
    if not row:
        return None
    raw = row["context_usage_json"] if not isinstance(row, (tuple, list)) else row[0]
    if raw is None:
        return None
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except (ValueError, TypeError):
            return None
    return raw


def set_session_workspace_facts(session_id: str, snapshot: Dict[str, Any]) -> None:
    """Persist the session's "# Workspace facts" snapshot, replacing any prior one.

    ``snapshot`` is the adapter's ``{"v", "card", "cwd", "preview_expires_at",
    "captured_at"}`` dict. Serialized to a JSON string so the SQLite test shim
    (which stores JSONB as TEXT) round-trips the card's exact bytes, the same
    way ``set_session_context_usage`` does.
    """
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "UPDATE sessions SET workspace_facts = %s WHERE id = %s",
            (json.dumps(snapshot), session_id),
        )


def get_session_workspace_facts(session_id: str) -> Optional[Dict[str, Any]]:
    """The persisted "# Workspace facts" snapshot, or None when the column is
    empty, unreadable, or the session does not exist."""
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "SELECT workspace_facts FROM sessions WHERE id = %s",
            (session_id,),
        )
        row = cursor.fetchone()
    if not row:
        return None
    raw = row["workspace_facts"] if not isinstance(row, (tuple, list)) else row[0]
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            return None
    return raw if isinstance(raw, dict) else None


def adopt_session(session_id: str, instance_id: str) -> Optional[SessionRow]:
    """Re-point a session's owning install to ``instance_id`` (cross-device adopt).

    Backs the sessions-board "Resume here" action: on a shared database a
    session created by another install can be taken over locally by rewriting
    its ``instance_id`` to this install's id. The same UPDATE also dual-writes ``placement = {"where": "runner:<instance_id>"}`` —
    unconditionally, matching the unconditional ``instance_id`` rewrite and
    applying even to ``"anywhere"`` sessions, because adopt MEANS "resume
    locally". Without this, an existing ``runner:<old-owner>`` pin would
    survive the adopt and the placement resolver would keep routing turns to
    the OLD owner. ``sdk_session_id`` / ``worktree_id`` / ``worktree_branch``
    stay put so history resumes and the existing ``recreate_worktree``
    adopt-on-disk path (worktree_manager) rebinds any worktree; ``cloud_branch``
    is deliberately NEVER written. ``updated_at`` IS bumped so
    the adopted session surfaces at the top of the board on the new device.
    Returns the updated row, or ``None`` if no such session exists.

    The push-direction ``POST /sessions/{id}/move`` ("Move to device…") issues
    the SAME write with a peer's install id instead of the local one — the
    ownership + placement dual-write is identical whichever direction the user
    drives it from.
    """
    from app.core.global_away_mode import release_session_after_commit

    now = datetime.now(timezone.utc).isoformat()
    placement_json = json.dumps({"where": f"runner:{instance_id}"})
    with get_db() as conn:
        release_session_after_commit(conn, session_id)
        cursor = get_cursor(conn)
        cursor.execute(
            "UPDATE sessions SET instance_id = %s, placement = %s, "
            "updated_at = %s WHERE id = %s RETURNING *",
            (instance_id, placement_json, now, session_id),
        )
        return row_to_dict(cursor.fetchone())


def adopt_session_follow(session_id: str, instance_id: str) -> Optional[SessionRow]:
    """Take over a session's ownership WITHOUT pinning it (send-path auto-adopt).

    The quiet counterpart of :func:`adopt_session`: the sending install becomes
    the owner (``instance_id``) so the turn runs here, but ``placement`` is
    deliberately LEFT ALONE. Callers only ever reach this for a session whose
    placement is already NULL — an IMPLICIT pin — so not writing one keeps
    the session implicitly pinned to whoever last sent from it, i.e. still
    auto-adoptable by the next device. Writing a ``runner:<id>`` pin here would
    silently upgrade a "follows me" session into a sticky one.

    ``sdk_session_id`` / ``worktree_*`` / ``cloud_branch`` stay untouched exactly
    like ``adopt_session`` (history resumes; ``cloud_branch`` is never written).
    ``updated_at`` IS bumped, mirroring adopt. Returns the updated row, or
    ``None`` if no such session exists.
    """
    from app.core.global_away_mode import release_session_after_commit

    now = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        release_session_after_commit(conn, session_id)
        cursor = get_cursor(conn)
        cursor.execute(
            "UPDATE sessions SET instance_id = %s, updated_at = %s "
            "WHERE id = %s RETURNING *",
            (instance_id, now, session_id),
        )
        return row_to_dict(cursor.fetchone())


def unpin_session(session_id: str, instance_id: str) -> Optional[SessionRow]:
    """Take ownership and drop the sticky pin (follow-me / unpin).

    Writes ``instance_id`` AND ``placement = NULL`` so the session follows
    whoever sends next (send-path auto-adopt). Used by ``POST /adopt {follow: true}``.
    ``sdk_session_id`` is left for the caller to apply the keep-predicate.
    ``updated_at`` is bumped, mirroring adopt. Returns the updated row, or
    ``None`` if no such session exists.
    """
    from app.core.global_away_mode import release_session_after_commit

    now = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        release_session_after_commit(conn, session_id)
        cursor = get_cursor(conn)
        cursor.execute(
            "UPDATE sessions SET instance_id = %s, placement = %s, "
            "updated_at = %s WHERE id = %s RETURNING *",
            (instance_id, None, now, session_id),
        )
        return row_to_dict(cursor.fetchone())


def pin_session_placement(session_id: str, runner_id: str) -> bool:
    """Sticky-pin a session to ``runner_id``.

    One UPDATE writes both halves of the dual-write: ``placement`` becomes the
    canonical ``{"where": "runner:<id>"}`` pin AND the legacy ``instance_id``
    owner column is re-pointed so every ``instance_id`` reader (board filters)
    agrees with the new truth. ``cloud_branch`` is deliberately NEVER written.

    Called by the FIRST winner of ``start_turn`` on an "anywhere"/capability
    placement — after this the session is runner-pinned and stays put (CLI
    state now lives on that runner's disk). Any capability ``constraints`` in
    the prior placement are INTENTIONALLY dropped at pin time: a pin means
    "the CLI conversation state lives here", and pins are validated by
    online + capability only at resolve time — capability re-validation does
    not apply to pins, so carrying the constraints forward
    would add nothing and could wedge a session whose winner later loses an
    incidental capability. ``updated_at`` is not bumped: a claim is not a
    user-visible edit and must not resort the board. Returns True if a row was
    updated.
    """
    from app.core.global_away_mode import release_session_after_commit

    placement_json = json.dumps({"where": f"runner:{runner_id}"})
    with get_db() as conn:
        release_session_after_commit(conn, session_id)
        cursor = get_cursor(conn)
        cursor.execute(
            "UPDATE sessions SET placement = %s, instance_id = %s "
            "WHERE id = %s",
            (placement_json, runner_id, session_id),
        )
        return cursor.rowcount > 0


def set_session_project(session_id: str, project_id: str) -> Optional[SessionRow]:
    """Re-point a session at a different ``project_id`` (cross-device rebind).

    On a shared database a session's project row is machine-specific; when the
    session is adopted / resumed on an install that only has its OWN clone of
    the same repo (a link-group sibling), the worktree/cwd resolution rebinds
    onto that local project and records the swap here so subsequent resolution
    is stable. Deliberately kept separate from the stats-oriented
    :func:`update_session` — this is a targeted column write that bumps
    ``updated_at`` and nothing else. Returns the updated row, or ``None`` when
    no such session exists.
    """
    now = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "UPDATE sessions SET project_id = %s, updated_at = %s "
            "WHERE id = %s RETURNING *",
            (project_id, now, session_id),
        )
        return row_to_dict(cursor.fetchone())


def attach_session_project(
    session_id: str, project_id: str, project_v2_id: Optional[str],
    owned: Optional[Callable[[dict], bool]] = None,
) -> Optional[SessionRow]:
    """Give a no-project session its project, once (issue #371 step 4).

    One conditional write turns the row into an ordinary project session:
    ``mode`` goes from ``'chat'`` to NULL (code) and the project columns are
    set. The ``WHERE`` keeps it one-way and race-free: a row that already has a
    project, or is not a no-project session, is left alone and ``None`` comes
    back, so a second attach (or a stale tab) can never re-point a session.

    The same write puts the session back on Ask (``permission_mode =
    'default'``). Auto and Bypass were chosen for a session that could only
    reach the web, memory and orchestration tools; carried over, the next turn
    would get a shell and file edits with no prompts. It is set whatever the
    old binding was: a NULL binding falls back to the agent's own default
    (which may be Bypass), and a stored Accept Edits ran as Ask until now.

    The write holds the session row lock that turn admission takes
    (``turns.enqueue_turn``) and raises :class:`AttachBusy`, writing nothing,
    while the session has a turn queued or live. No turn can be admitted
    between that check and the write. ``owned`` re-checks, under the same
    lock, that this worker still runs the row: a hand-off that committed
    after the caller's own check raises :class:`AttachMoved`.
    """
    now = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute("SELECT * FROM sessions WHERE id = %s FOR UPDATE", (session_id,))
        locked = cursor.fetchone()
        if locked is None:
            return None
        if owned is not None and not owned(row_to_dict(locked)):
            raise AttachMoved(session_id)
        cursor.execute(
            "SELECT DISTINCT state FROM turns WHERE session_id = %s AND state IN "
            "('queued','running','interrupting','draining','parked')",
            (session_id,),
        )
        states = {row["state"] for row in cursor.fetchall()}
        if states:
            raise AttachBusy(session_id, background_only=states == {"parked"})
        cursor.execute(
            "UPDATE sessions SET project_id = %s, project_v2_id = %s, mode = NULL, "
            "permission_mode = 'default', "
            "owner_permission_mode = CASE WHEN api_user_id IS NULL THEN NULL ELSE 'default' END, "
            "updated_at = %s WHERE id = %s AND mode = 'chat' "
            "AND project_id IS NULL AND project_v2_id IS NULL RETURNING *",
            (project_id, project_v2_id, now, session_id),
        )
        return row_to_dict(cursor.fetchone())


class AttachMoved(Exception):
    """The row moved to another worker, so :func:`attach_session_project`
    wrote nothing."""


class AttachBusy(Exception):
    """A turn is queued or live, so :func:`attach_session_project` wrote nothing.

    ``background_only``: the only turn is parked on background work (a
    sub-agent or a background shell), so the session looks done in the list.
    """

    def __init__(self, session_id: str, *, background_only: bool = False):
        super().__init__(session_id)
        self.background_only = background_only


def set_session_branch(
    session_id: str, branch: Optional[str], project_v2_id: Optional[str] = None
) -> Optional[SessionRow]:
    """Bind a session to a logical ``branch`` (and optionally its origin-keyed
    ``project_v2_id``) — the v2 branch-intake path.

    Replaces the legacy ``worktrees`` row + md5-hash dir for a NEW branch session:
    the session records only its logical ``sessions.branch`` and ``project_v2_id``;
    the deterministic per-runner checkout is materialized lazily by the resolver
    at spawn (``project_resolver.resolve_cwd`` → ``checkout_manager.ensure_checkout``).
    ``worktree_id``/``worktree_branch``/``worktree_path`` are left NULL. A targeted
    column write (like :func:`set_session_project`), not a stats update. Returns the
    updated row, or ``None`` when no such session exists.
    """
    now = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        cursor = get_cursor(conn)
        if project_v2_id is not None:
            cursor.execute(
                "UPDATE sessions SET branch = %s, project_v2_id = %s, "
                "updated_at = %s WHERE id = %s RETURNING *",
                (branch, project_v2_id, now, session_id),
            )
        else:
            cursor.execute(
                "UPDATE sessions SET branch = %s, updated_at = %s "
                "WHERE id = %s RETURNING *",
                (branch, now, session_id),
            )
        return row_to_dict(cursor.fetchone())


def resync_session_branch(session_id: str, branch: str) -> Optional[SessionRow]:
    """Correct a session's recorded branch to the one its checkout is really on.

    :func:`set_session_branch` is the *intake* write — the user picks a branch,
    the app records it. Nothing wrote it again afterwards, so a session whose
    agent ran a plain ``git checkout -b`` inside its worktree kept the old name
    in its row forever, and everything reading that row (the sidebar's PR state
    most visibly) kept answering about the branch the session had left. The
    session that shipped the sidebar's second-PR fix desynced its own row this
    way.

    Writes ``branch`` and — only when the session already carries the legacy
    ``worktree_branch`` — that column too, since PR reconciliation prefers it.
    A session that never had one does not acquire one here: an empty
    ``worktree_branch`` is how the v2 branch-intake path marks itself, and
    filling it in would make a v2 session look legacy. Returns the updated row,
    or ``None`` when no such session exists.
    """
    now = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "UPDATE sessions SET branch = %s, "
            "worktree_branch = CASE "
            "WHEN worktree_branch IS NULL OR worktree_branch = '' "
            "THEN worktree_branch ELSE %s END, "
            "updated_at = %s WHERE id = %s RETURNING *",
            (branch, branch, now, session_id),
        )
        return row_to_dict(cursor.fetchone())


# A chat that ships many PRs keeps the newest ones; the sidebar summarises.
MAX_SESSION_PULL_REQUESTS = 50
_PR_STATES = frozenset({"open", "merged", "closed"})


def decode_pull_requests(raw: Any) -> List[Dict[str, Any]]:
    """The ``pull_requests`` column as a clean list (tolerates NULL/TEXT/junk)."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return []
    if not isinstance(raw, list):
        return []
    entries: List[Dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            number = int(item.get("number"))
        except (TypeError, ValueError):
            continue
        state = str(item.get("state") or "").lower()
        if number <= 0 or state not in _PR_STATES:
            continue
        entries.append({
            "number": number,
            "url": item.get("url") or None,
            "state": state,
            "title": item.get("title") or None,
            "branch": item.get("branch") or None,
            "source": "subagent" if item.get("source") == "subagent" else "session",
        })
    return entries


def _same_pull_request(entry: Dict[str, Any], number: int, url: Optional[str]) -> bool:
    if entry.get("number") != number:
        return False
    # Numbers repeat across repositories; two known URLs must agree.
    return not (url and entry.get("url") and entry["url"] != url)


def merge_pull_request(
    entries: List[Dict[str, Any]], entry: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """Upsert ``entry`` (by number + URL) without losing known fields.

    A known title, branch or URL is never replaced by an unknown one, and the
    first recorded source wins (a sub-agent's PR stays a sub-agent's PR when
    a later merge reaches the parent another way).
    """
    out = [dict(e) for e in entries]
    for existing in out:
        if _same_pull_request(existing, entry["number"], entry.get("url")):
            for key in ("url", "title", "branch"):
                if entry.get(key):
                    existing[key] = entry[key]
            if entry.get("state"):
                existing["state"] = entry["state"]
            return out
    out.append({
        "number": entry["number"],
        "url": entry.get("url") or None,
        "state": entry["state"],
        "title": entry.get("title") or None,
        "branch": entry.get("branch") or None,
        "source": "subagent" if entry.get("source") == "subagent" else "session",
    })
    return out[-MAX_SESSION_PULL_REQUESTS:]


def update_session_pr_state(
    session_id: str,
    *,
    pr_number: Optional[int] = None,
    pr_url: Optional[str] = None,
    pr_state: Optional[str] = None,
    pr_title: Optional[str] = None,
    pr_branch: Optional[str] = None,
    pr_source: str = "session",
    primary: bool = True,
) -> Optional[SessionRow]:
    """Write persisted PR lifecycle fields on a session. Does not touch is_active.

    ``primary`` writes the single ``pr_*`` columns (the session's own latest
    PR), where only columns whose argument is not None are updated, so a merge
    can flip ``pr_state`` without re-supplying number/url. Every write also
    upserts the PR into the ``pull_requests`` list; ``primary=False`` touches
    only that list (a sub-agent's PR on its parent, or an older PR this chat
    moved on from). A row from before the list existed seeds it with its
    single PR first, so no PR is forgotten. Returns the updated row, or None
    when no such session exists.
    """
    now = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "SELECT pr_number, pr_url, pr_state, pull_requests, branch, worktree_branch"
            " FROM sessions WHERE id = %s FOR UPDATE",
            (session_id,),
        )
        current = row_to_dict(cursor.fetchone())
        if not current:
            return None

        entries = decode_pull_requests(current.get("pull_requests"))
        legacy_state = str(current.get("pr_state") or "").lower()
        if not entries and current.get("pr_number") and legacy_state in _PR_STATES:
            entries = [{
                "number": int(current["pr_number"]),
                "url": current.get("pr_url") or None,
                "state": legacy_state,
                "title": None,
                "branch": current.get("branch") or current.get("worktree_branch") or None,
                "source": "session",
            }]
        number = pr_number if pr_number is not None else (
            current.get("pr_number") if primary else None
        )
        listed = list(entries)
        if number is not None:
            known = next(
                (e for e in entries if _same_pull_request(e, int(number), pr_url)), None
            )
            state = pr_state or (known or {}).get("state")
            if state in _PR_STATES:
                url = pr_url or (
                    current.get("pr_url") if primary and pr_number is None else None
                )
                listed = merge_pull_request(entries, {
                    "number": int(number),
                    "url": url,
                    "state": state,
                    "title": pr_title,
                    "branch": pr_branch,
                    "source": pr_source,
                })

        updates = ["updated_at = %s"]
        values: list = [now]
        if primary:
            for column, value in (
                ("pr_number", pr_number), ("pr_url", pr_url), ("pr_state", pr_state)
            ):
                if value is not None:
                    updates.append(f"{column} = %s")
                    values.append(value)
        if listed != decode_pull_requests(current.get("pull_requests")):
            updates.append("pull_requests = %s")
            values.append(json.dumps(listed))
        if len(updates) == 1:
            cursor.execute("SELECT * FROM sessions WHERE id = %s", (session_id,))
            return row_to_dict(cursor.fetchone())
        values.append(session_id)
        cursor.execute(
            f"UPDATE sessions SET {', '.join(updates)} WHERE id = %s RETURNING *",
            values,
        )
        return row_to_dict(cursor.fetchone())


def list_sessions_by_pr_number(pr_number: int) -> list:
    """Sessions that already carry this pull-request number."""
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "SELECT * FROM sessions WHERE pr_number = %s",
            (pr_number,),
        )
        return [row_to_dict(r) for r in cursor.fetchall()]


def list_sessions_listing_pr(pr_number: int, pr_url: Optional[str] = None) -> list:
    """Sessions whose ``pull_requests`` list holds this PR.

    A text prefilter narrows the scan (Postgres renders jsonb as
    ``"number": 5,``; a compact JSON write reads ``"number":5,``); the
    decoded list decides.
    """
    number = int(pr_number)
    with get_db() as conn:
        cursor = get_cursor(conn)
        patterns = [
            f'%"number":{gap}{number}{end}%' for gap in (" ", "") for end in (",", "}")
        ]
        cursor.execute(
            "SELECT * FROM sessions WHERE pull_requests IS NOT NULL AND ("
            + " OR ".join(["CAST(pull_requests AS TEXT) LIKE %s"] * len(patterns))
            + ")",
            patterns,
        )
        rows = [row_to_dict(r) for r in cursor.fetchall()]
    return [
        row for row in rows
        if any(_same_pull_request(e, number, pr_url)
               for e in decode_pull_requests(row.get("pull_requests")))
    ]


def list_sessions_for_cleanup(project_id: str,
                              project_v2_id: Optional[str | Iterable[str]] = None,
                              session_ids: Optional[Iterable[str]] = None, *,
                              columns: tuple[str, ...]) -> list:
    """All potential checkout users, including hidden workers and older sessions.

    Unlike the sidebar list, this safety query has no page or install filter.
    V2 sessions may have no legacy project_id, or a different legacy alias.
    ``project_v2_id`` may list several identities of one folder (a project
    linked late keeps its placeholder, #802).
    ``session_ids`` narrows it to those sessions (an activity check that
    already knows which sessions can be active); empty reads nothing.
    ``columns`` names every session column the caller and the helpers it passes
    the rows to use. It has no default: a whole row carries large JSON columns,
    and a long-used project has thousands of rows.
    """
    v2_ids = ([project_v2_id] if isinstance(project_v2_id, str)
              else sorted(set(project_v2_id or ()))) or [project_id]
    sql = (f"SELECT {', '.join(columns)} FROM sessions WHERE (project_id = %s "
           f"OR project_v2_id IN ({', '.join(["%s"] * len(v2_ids))}))")
    params: list = [project_id, *v2_ids]
    if session_ids is not None:
        ids = sorted(set(session_ids))
        if not ids:
            return []
        sql += f" AND id IN ({', '.join(["%s"] * len(ids))})"
        params.extend(ids)
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(sql, tuple(params))
        rows = cursor.fetchall()
    # Decode after the connection is back in the pool.
    return [row_to_dict(r) for r in rows]


def list_sessions_for_branch(project_id: str, branch: str) -> list:
    """Sessions on this project whose logical branch matches ``branch``."""
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "SELECT * FROM sessions WHERE project_id = %s"
            " AND (worktree_branch = %s OR branch = %s)",
            (project_id, branch, branch),
        )
        return [row_to_dict(r) for r in cursor.fetchall()]


def list_sessions_for_v2_branch(project_v2_id: str, branch: str) -> list:
    """Sessions bound to ``branch`` of origin-keyed project ``project_v2_id``."""
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "SELECT * FROM sessions WHERE project_v2_id = %s"
            " AND (worktree_branch = %s OR branch = %s)",
            (project_v2_id, branch, branch),
        )
        return [row_to_dict(r) for r in cursor.fetchall()]


def latest_pr_number_for_branch(
    branch: str, project_v2_id: Optional[str] = None
) -> Optional[int]:
    """Most recently updated PR number recorded on a session for ``branch``."""
    if not branch:
        return None
    with get_db() as conn:
        cursor = get_cursor(conn)
        if project_v2_id:
            cursor.execute(
                "SELECT pr_number FROM sessions WHERE pr_number IS NOT NULL "
                "AND (branch = %s OR worktree_branch = %s) "
                "AND project_v2_id = %s "
                "ORDER BY updated_at DESC LIMIT 1",
                (branch, branch, project_v2_id),
            )
        else:
            cursor.execute(
                "SELECT pr_number FROM sessions WHERE pr_number IS NOT NULL "
                "AND (branch = %s OR worktree_branch = %s) "
                "ORDER BY updated_at DESC LIMIT 1",
                (branch, branch),
            )
        row = cursor.fetchone()
    if not row:
        return None
    d = row_to_dict(row)
    n = d.get("pr_number")
    try:
        return int(n) if n is not None else None
    except (TypeError, ValueError):
        return None


#: Serializes this process's parked-marker writes per session (striped, so the
#: set stays bounded). See :func:`set_session_parked_task_kind`.
_PARKED_MARKER_LOCKS = tuple(threading.Lock() for _ in range(64))


def set_session_parked_task_kind(
    session_id: str, kind: Optional[str], *,
    still_valid: Optional[Callable[[], bool]] = None,
) -> bool:
    """Persist (or clear, with ``None``) the durable parked marker.

    Non-NULL means the parent turn ended while background work was still
    running — the session is "parked" awaiting an unpark follow-up (``kind``
    is the task kind pinning it, e.g. ``"agent"`` or ``"shell"``). Written at
    turn end by ``turn_finalize.persist_turn_end_state``, cleared at the next
    turn start, and force-cleared at boot by
    ``app.core.startup_reconcile`` since no background work survives a server
    restart. Deliberately does NOT touch ``updated_at`` — a park/unpark marker
    write must not reorder the sessions list. Returns True if a row was
    updated.

    ``still_valid`` is the writer's condition for the write (#1285): the
    writing turn still holds the chat; for an idle clear, nothing is left to
    park on; for a turn-end write with no turn, the task registry still gives
    the kind being written. It runs under a per-session lock that every write here holds
    through its commit, so a stale writer writes nothing, and one that passed
    the check commits before any later writer's update. A write without it
    is still ordered by the lock. It must be synchronous and must not touch
    the database (it runs on this thread, before the connection is taken).
    """
    with _PARKED_MARKER_LOCKS[hash(session_id) % len(_PARKED_MARKER_LOCKS)]:
        if still_valid is not None and not still_valid():
            return False
        with get_db() as conn:
            cursor = get_cursor(conn)
            cursor.execute(
                "UPDATE sessions SET parked_task_kind = %s WHERE id = %s",
                (kind, session_id),
            )
            return cursor.rowcount > 0


def set_working_set_ref(session_id: str, value: Optional[str]) -> bool:
    """Persist (or clear, with ``None``) the session's working-set scratch-ref
    pointer.

    Non-NULL is a JSON blob (``{"ref", "sha", "runner_id"}``) recording the
    dangling stash the last runner pushed to ``origin`` for this session;
    ``None`` clears it once a restore consumes the changes. Like
    :func:`set_session_parked_task_kind` this deliberately does NOT touch
    ``updated_at`` — a working-set pointer write is machinery, not a
    user-visible edit, and must not reorder the sessions board. Returns True if
    a row was updated."""
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "UPDATE sessions SET working_set_ref = %s WHERE id = %s",
            (value, session_id),
        )
        return cursor.rowcount > 0


#: Session-scoped RUNTIME tables that carry a ``session_id`` but no foreign key
#: into ``sessions``, so nothing cascades for them. Every one of these describes
#: how a session RAN — its turn queue, its event log and seq counter, its runner
#: leases, its pending prompts, its background-task mirror. None of it means
#: anything once the session is gone, and all of it is what the live DB was
#: found holding for sessions deleted months earlier. Deleting them here gives
#: them the same lifetime the FK-carrying tables (``session_messages``,
#: ``sync_log``, ``session_tags``, ``queued_messages``) already get for free.
#: A mirror applying the chat's tombstone clears the same list
#: (``engine._delete_mirrored_session_runtime``).
_SESSION_RUNTIME_TABLES = (
    "turns",
    "session_events",
    "session_event_counters",
    "runs",
    "pending_interactions",
    "background_tasks",
    "session_task_chips",
    "session_stops",
)


def delete_session(session_id: str, *, expected_project_id: Optional[str] = None,
                   matches: Optional[Callable[[dict], bool]] = None) -> bool:
    """Delete a session, its messages, and its session-scoped runtime rows.

    Three different lifetimes, deliberately:

    * **Runtime state is deleted** (``_SESSION_RUNTIME_TABLES``). It has no
      meaning without the session and no FK to remove it, so it simply
      accumulated — orphan ``turns`` / ``session_events`` / ``runs`` rows for
      sessions that no longer exist.
    * **The usage ledger is UNLINKED, not deleted** (``usage_log.session_id ->
      NULL``). Those rows are the spend history the analytics endpoints
      aggregate; deleting them would silently rewrite finished cost reports for
      past days. This is exactly what ``delete_profile`` already does with
      ``usage_log.profile_id``, and what the schema's own soft links
      (``connector_sessions``, ``automation_runs``) express as
      ``ON DELETE SET NULL``.
    * **Child sessions SURVIVE, unlinked** (``parent_session_id -> NULL``).
      A child here is a fork or a ProviderAgent worker: an independently
      readable transcript with its own row in the session lists. Cascading the
      delete down the tree would destroy conversations the user never asked to
      remove, so the pointer is cleared instead — the same ``ON DELETE SET
      NULL`` shape ``sessions`` already uses for ``project_id`` /
      ``profile_id`` / ``worktree_id``. Their own runtime rows stay valid
      because their session rows do.

    All of it runs in the single transaction that drops the session row, so a
    failure leaves the session and its dependents intact together.

    ``expected_project_id`` makes the delete conditional (project deletion):
    the chat is deleted only if it still belongs to that project once its
    session row is locked. A chat moved to another project meanwhile (a
    cross-device resume or worktree reopen) is left untouched and this returns
    False. Nothing outside the transaction runs before that check: the
    wake and scratch-ref cleanup run after the delete commits. ``matches`` is
    the general form: a predicate on the locked session row (project removal
    passes its binding and owner check, ``app/db/projects.py``).
    """
    if expected_project_id is not None:
        inner = matches

        def matches(row):  # noqa: F811 - narrows the caller's predicate
            return row["project_id"] == expected_project_id and (inner is None or inner(row))
    conditional = matches is not None
    if not conditional:
        # Best-effort scratch-ref cleanup before the row dies, so a
        # hard-deleted session leaves no dangling working-set ref on origin. Fully
        # flag-gated and failure-swallowed — flag OFF (or no ref) issues ZERO git
        # commands, and any git failure never blocks the delete.
        _cleanup_working_set_ref(session_id)
        _cleanup_pending_wakeups(session_id)
    deleted, remembered = _delete_session_rows(session_id, matches, _deleting_worker())
    if conditional and deleted:
        _cleanup_working_set_ref(session_id, row=deleted)
        _cleanup_pending_wakeups(session_id)
    if remembered:
        _publish_owner_deletion(session_id)
    return bool(deleted)


def _deleting_worker() -> tuple:
    """``(device_id, instance_id, error)`` for the owner check, before the delete's transaction.

    Python only: no connection and no statement. The identity and instance id
    are cached in memory after their first read, which happens here and never
    under the delete's locks. If either cannot be read, the ids are None: the
    delete then runs as on main and remembers nothing.
    """
    from app.network import engine

    ctx = engine._context
    try:
        if ctx is not None:
            device_id = ctx.device_id
        else:
            from app.network import identity
            device_id = identity.load(create=False).device_id
        return device_id, engine._my_instance_id(), None
    except Exception as exc:  # noqa: BLE001 - never fail a delete over the fact
        return None, None, exc


def _remember_owner_deletion(cursor, session_id: str, row: dict, worker: tuple) -> bool:
    """Record, in the delete's transaction, that this worker deleted its own chat (#1308).

    Only the owner writes it: the locked row names this device (or, for a
    legacy row, this instance), the catalog publisher's rule. A forwarded
    delete runs on the owner; a mirror, a materialized tombstone or a stale row
    of another owner writes nothing. Incoming sync never recreates a chat with
    this fact (``engine._refuse_deleted_session``), and its tombstone is owed
    while a live version of it is this worker's sync record
    (``engine.publish_session_deletions``). Returns whether it was written.

    Writing it can never fail the delete. One read of network_state on the
    delete's own connection (no lock) names the network that authorizes the
    fact; off a network nothing is written. A worker that cannot read its
    own identity cannot tell whether it owns the chat, so it remembers nothing
    and warns: that delete behaves as on main. The writes run in a savepoint,
    so a failed statement leaves the delete's transaction usable.
    """
    device_id, instance_id, error = worker
    cursor.execute("SELECT network_id FROM network_state WHERE id = 1")
    network = cursor.fetchone()
    if network is None:
        return False
    if device_id is None:
        logger.warning("Session %s was deleted without remembering it for sync: this worker's "
                       "identity could not be read (%s)", session_id, error)
        return False
    owner = row.get("owner_device_id")
    if owner != device_id and (owner or (row.get("instance_id") or "") != instance_id):
        return False
    from app.db import network as network_store
    from app.db.database import _savepoint

    try:
        with _savepoint(cursor, "sp_owner_deletion"):
            network_store.remember_session_deletion(cursor, session_id, network_id=network["network_id"])
    except Exception:  # noqa: BLE001 - rolled back to the savepoint; the delete goes on
        logger.warning("Could not remember the deletion of session %s for sync", session_id, exc_info=True)
        return False
    return True


def _publish_owner_deletion(session_id: str) -> None:
    """Publish the owner's tombstone now; the owner scan retries what this cannot."""
    try:
        from app.network import engine

        engine.publish_session_deletions(session_ids=[session_id])
    except Exception:  # noqa: BLE001 — the delete has committed and the fact is durable
        logger.warning("Could not publish the deletion of session %s yet", session_id, exc_info=True)


def _delete_session_rows(session_id: str, matches: Optional[Callable[[dict], bool]], worker: tuple):
    """The transaction of :func:`delete_session`.

    Returns ``(row, pending)``: the deleted row (for post-commit cleanup),
    or None when the chat is gone or, conditional, no longer ``matches``
    (it now belongs to another project or worker); and whether the owner's
    tombstone waits to be published.
    """
    with get_db() as conn:
        cursor = get_cursor(conn)
        # Unlink touches surviving children too. Match multi-session writers'
        # sorted runtime prefixes, not parent-first then arbitrary child rows.
        from app.db.session_locks import (
            lock_handoff_creation, lock_handoff_history, lock_multi_session_mutation,
            lock_session_runtimes, mark_sessions_deleted,
        )
        # This optimistic read takes no row lock. The gate below is the first
        # blocking lock; re-read under it before taking any runtime prefix.
        cursor.execute("SELECT id FROM sessions WHERE id=%s OR parent_session_id=%s ORDER BY id",
                       (session_id, session_id))
        family = {session_id, *(row["id"] for row in cursor.fetchall())}
        lock_multi_session_mutation(cursor)
        cursor.execute("SELECT id FROM sessions WHERE parent_session_id=%s ORDER BY id", (session_id,))
        family.update(row["id"] for row in cursor.fetchall())
        # The cascade below deletes this chat's staged hand-off rows: take
        # their headers (H) after the gate and before any run/counter/session
        # lock, the order in app/db/session_locks.py (#1215). X first: no
        # header may be created between this scan and the cascade.
        lock_handoff_creation(cursor, [session_id])
        lock_handoff_history(cursor, session_id)
        locked = lock_session_runtimes(cursor, family)
        row = locked.get(session_id)
        if matches is not None and (row is None or not matches(dict(row))):
            # Re-checked under the session lock: a chat moved to another
            # project after the caller listed it keeps its data (review S10).
            return None, False
        # Before this delete changes anything they are resolved from: chats
        # this one started stay jobs of the owner's spending limits (their role
        # came from it, and they are detached below).
        from app.core.spending_limits import keep_descendant_jobs
        keep_descendant_jobs(conn, session_id)
        # Under this chat's counter: a mirror op that arrives after this
        # delete commits must store nothing (#1222).
        mark_sessions_deleted([session_id])
        cursor.execute(
            "UPDATE sessions SET parent_session_id = NULL "
            "WHERE parent_session_id = %s",
            (session_id,),
        )
        # A task's chat: its uncharged spend goes to the task before its
        # rows stop being the chat's, so the task's budget figure never drops.
        from app.db import task_runs
        task_runs.charge_deleted(conn, session_id)
        # Background work: what the owner's spending limits count for it today
        # is kept before its usage rows stop being its own and its events go.
        from app.core.spending_limits import carry_removed
        carry_removed(conn, session_id, deleting=True)
        from app.core.spending_limits import forget_job_mark
        forget_job_mark(conn, session_id)  # Only now: its role was read from it.
        cursor.execute(
            "UPDATE usage_log SET session_id = NULL WHERE session_id = %s",
            (session_id,),
        )
        from app.db.stop_receipts import prune_consumed
        prune_consumed(cursor, session_id=session_id)
        # Unconsumed Stop authority is not mutable runtime state: its owning
        # install must still attempt cleanup even after this chat disappears.
        # A copy of another worker's chat (deleted here once its owner
        # confirmed) drops its event versions with its events: the owner's
        # tombstone that follows finds no events left to name them.
        mirror = (worker[0] is not None and row is not None
                  and row.get("owner_device_id") not in (None, worker[0]))
        for table in _SESSION_RUNTIME_TABLES:
            if table == "session_events":
                session_event_store.delete(cursor, session_id, keep_versions=not mirror)
                continue
            # Table names are a module-level literal tuple, never user input.
            cursor.execute(
                f"DELETE FROM {table} WHERE session_id = %s", (session_id,)
            )
        from app.db.generation_jobs import session_deleted
        session_deleted(cursor, session_id)
        cursor.execute("DELETE FROM sessions WHERE id = %s", (session_id,))
        if cursor.rowcount <= 0:
            return None, False
        record_deleted_chat(cursor, session_id)
        deleted = dict(row)
        return deleted, _remember_owner_deletion(cursor, session_id, deleted, worker)


# Durable proof that a chat was deleted here (#1443): one settled ``turns`` row
# per deleted chat under this fixed id, written in the delete's transaction. A
# started chat that settles later defers its report onto itself instead of
# keeping it for a starter that may still arrive. The process-local mark in
# session_locks is lost on restart and evicted after 1024 deletes, and
# ``sync_records`` is cleared on leaving the network; this row is neither.
# A chat deleted elsewhere is recorded when its tombstone is applied here
# (``engine.materialize``).
DELETED_CHATS = "deleted-chats"
DELETED_CHAT_DAYS = 90


def record_deleted_chat(cursor: Any, session_id: str) -> None:
    """Record ``session_id`` as deleted, in the caller's transaction, and drop
    records older than ``DELETED_CHAT_DAYS``. Idempotent: a chat already
    recorded gets no second row. Call it only once the session row is gone.
    Takes no lock beyond the new row and the rows it prunes."""
    from datetime import timedelta
    import uuid
    cutoff = datetime.now(timezone.utc) - timedelta(days=DELETED_CHAT_DAYS)
    cursor.execute("DELETE FROM turns WHERE session_id = %s AND created_at < %s",
                   (DELETED_CHATS, cutoff))
    cursor.execute("SELECT 1 FROM turns WHERE session_id = %s AND command_id = %s LIMIT 1",
                   (DELETED_CHATS, session_id))
    if cursor.fetchone() is not None:
        return
    cursor.execute(
        "INSERT INTO turns (id, session_id, state, source, command_id, position, "
        "started_at, ended_at, stop_reason) "
        "VALUES (%s, %s, 'completed', 'agent_message', %s, 0, NOW(), NOW(), 'deleted_chat')",
        (f"turn-{uuid.uuid4().hex}", DELETED_CHATS, session_id),
    )


def chat_was_deleted(session_id: str) -> bool:
    """True when ``session_id`` was deleted here, or its deletion was applied
    here, in the last ``DELETED_CHAT_DAYS`` days."""
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute("SELECT 1 FROM turns WHERE session_id = %s AND command_id = %s LIMIT 1",
                       (DELETED_CHATS, session_id))
        return cursor.fetchone() is not None


def _cleanup_pending_wakeups(session_id: str) -> None:
    """Drop the session's pending wakeups (and disarm their local timers).

    ``pending_wakeups`` carries no FK to ``sessions``, so without this a
    deleted session's armed wake survives and later fires a turn against a row
    that no longer exists. Best-effort: a failure here never blocks the delete.
    """
    try:
        from app.core import wakeup_service

        wakeup_service.cancel_session_wakeups(session_id)
    except Exception:  # pragma: no cover - best-effort cleanup
        logger.debug(
            "pending-wakeup cleanup failed for session %s", session_id,
            exc_info=True,
        )


def _cleanup_working_set_ref(session_id: str, *, row: Optional[dict] = None) -> None:
    """Delete the session's working-set scratch ref (local + origin) on hard
    delete. No-op unless the row actually carries a ref, so sessions without
    one make no new git calls. Swallows everything. ``row`` is the already
    deleted row when the cleanup runs after the delete commits."""
    try:
        row = row if row is not None else get_session(session_id)
        if not row or not row.get("working_set_ref"):
            return
        from app.core import project_resolver
        from app.core import working_set

        cwd = project_resolver.resolve_existing_cwd(row)
        if not cwd:
            return
        working_set.delete_scratch_ref(session_id, Path(cwd))
    except Exception:  # pragma: no cover - best-effort cleanup
        logger.debug(
            "sessions: working-set ref cleanup failed for %s",
            session_id, exc_info=True,
        )


def set_session_active(
    session_id: str, is_active: bool, archived: Optional[bool] = None,
    snoozed_until: Optional[str] = None,
) -> Optional[SessionRow]:
    """Set the is_active flag (and optionally the archive state) for a session
    and return the updated session. Archiving always leaves Active; restoring
    only touches a row that is actually archived.

    ``snoozed_until`` (canonical ISO UTC) with ``is_active=False`` snoozes the
    chat; any other change clears a snooze.

    On a networked worker a plain membership change is shared sidebar state,
    committed independently of execution ownership."""
    from app.network import engine, session_active
    is_active = False if archived else is_active
    if is_active or archived:
        snoozed_until = None
    if engine.context() is not None:
        return session_active.write_shared(session_id, is_active, snoozed_until)
    session_active.refuse_agent_settle(session_id, is_active)
    _ph = ph()
    with get_db() as conn:
        cursor = get_cursor(conn)
        status_sql, params = archive_status_sql(archived, _ph)
        cursor.execute(
            f"""UPDATE sessions SET is_active = {_ph}, snoozed_until = {_ph}, updated_at = {_ph}{status_sql}
               WHERE id = {_ph} RETURNING *""",
            (False if archived else is_active, snoozed_until, datetime.now(timezone.utc).isoformat(),
             *params, session_id)
        )
        return row_to_dict(cursor.fetchone())


def archive_status_sql(archived: Optional[bool], placeholder: str) -> tuple[str, tuple]:
    """The ``status`` assignment for an archive change, as SQL plus params."""
    return (f", status = CASE WHEN status = {placeholder} THEN {placeholder} ELSE status END",
            ("archived", "active"))


def set_sessions_active(
    session_ids: List[str], is_active: bool, archived: Optional[bool] = None
) -> List[SessionRow]:
    """Set-based ``set_session_active`` for a worker that is not networked.

    One UPDATE covers every id; callers report missing ids individually.
    Networked workers must use the per-session membership paths instead.
    """
    if not session_ids:
        return []
    from app.network import session_active
    for session_id in session_ids:
        session_active.refuse_agent_settle(session_id, False if archived else is_active)
    _ph = ph()
    marks = ", ".join([_ph] * len(session_ids))
    status_sql, status_params = archive_status_sql(archived, _ph)
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            f"""UPDATE sessions SET is_active = {_ph}, snoozed_until = NULL, updated_at = {_ph}{status_sql}
               WHERE id IN ({marks}) RETURNING *""",
            (False if archived else is_active, datetime.now(timezone.utc).isoformat(),
             *status_params, *session_ids)
        )
        return rows_to_list(cursor.fetchall())


def get_sessions_by_ids(session_ids: List[str]) -> Dict[str, SessionRow]:
    """Fetch many sessions in one query, keyed by id; unknown ids are absent."""
    if not session_ids:
        return {}
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(f"SELECT * FROM sessions WHERE id IN ({', '.join(["%s"] * len(session_ids))})",
                       tuple(session_ids))
        return {row["id"]: row for row in rows_to_list(cursor.fetchall())}


def get_settled_sessions(api_user_id: str, limit: int, offset: int = 0) -> List[SessionRow]:
    """Settled (inactive) list-visible top-level rows, newest first.

    A snoozed chat is left out: it is in the sidebar's Snoozed list, and a
    sweep over "all settled" must not cancel the owner's wake time.

    A coarse prefilter for bulk sidebar management. ``api_user_id`` follows
    ``get_sessions``: an empty string selects admin rows (NULL). Callers still
    apply the per-row visibility, owner and project checks ListSessions uses.
    """
    _ph = ph()
    inst_sql, params = _instance_filter(_ph, "")
    query = (f"SELECT * FROM sessions WHERE 1=1{inst_sql}"
             " AND (is_active IS NULL OR is_active = FALSE) AND snoozed_until IS NULL"
             " AND COALESCE(hidden, FALSE) = FALSE AND COALESCE(is_worker, FALSE) = FALSE"
             " AND parent_session_id IS NULL")
    params = list(params)
    if api_user_id:
        query += f" AND api_user_id = {_ph}"
        params.append(api_user_id)
    else:
        query += " AND api_user_id IS NULL"
    query += f" ORDER BY updated_at DESC, id LIMIT {_ph} OFFSET {_ph}"
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(query, (*params, limit, offset))
        return rows_to_list(cursor.fetchall())


def set_session_hidden(session_id: str, hidden: bool) -> Optional[SessionRow]:
    """Set the list-visibility flag for a session and return the updated
    session. Hidden sessions drop out of the list queries but stay fully
    functional and fetchable by id."""
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            """UPDATE sessions SET hidden = %s, updated_at = %s
               WHERE id = %s RETURNING *""",
            (hidden, datetime.now(timezone.utc).isoformat(), session_id)
        )
        return row_to_dict(cursor.fetchone())


def list_worker_children(session_id: str) -> List[Dict[str, Any]]:
    """The delegated workers (Task/Swarm) ``session_id`` itself dispatched, for speed inheritance.

    Workers only: a fork or a peer chat also records a parent, but it is the
    owner's own chat, not a subagent. A worker's ``parent_session_id`` is its
    ROUTING parent, the root for a nested dispatch (``provider_agent.dispatch_worker``);
    the session that dispatched it keeps its own assignment row in
    ``background_tasks`` (the edge ``agent_messaging._persisted_parents``
    reads: ``kind='agent'``, ``assignment_owner``, this install). So a worker
    is its dispatcher's: the session other than its routing parent holding
    such a row, else its routing parent (a worker with no row at all, from
    before those rows, included). A ``SendMessage`` to a finished worker
    leaves a reporting row (``assignment_owner`` false), never an edge.
    """
    from app.core.config import settings

    edge = ("SELECT 1 FROM background_tasks b WHERE b.task_id = s.id AND b.kind = 'agent' "
            "AND b.assignment_owner = TRUE AND b.instance_id = %s")
    instance = settings.effective_instance_id
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            f"SELECT s.* FROM sessions s WHERE s.is_worker = TRUE AND ("
            f"(s.parent_session_id = %s AND NOT EXISTS ({edge} "
            f"AND b.session_id <> s.parent_session_id AND b.session_id <> s.id)) "
            f"OR (COALESCE(s.parent_session_id, '') <> %s AND EXISTS ({edge} AND b.session_id = %s)))",
            (session_id, instance, session_id, instance, session_id),
        )
        return rows_to_list(cursor.fetchall())


def session_has_forks(session_id: str) -> bool:
    """Check if a session has any forked children"""
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "SELECT COUNT(*) as count FROM sessions WHERE parent_session_id = %s",
            (session_id,)
        )
        row = cursor.fetchone()
        if row is None:
            return False
        count = row["count"]
        return count > 0


def get_fork_info_for_sessions(session_ids: list[str]) -> dict[str, ForkInfo]:
    """Get fork parent/child info for multiple sessions in a single query.

    Returns {session_id: {'has_forks': bool, 'fork_parent_id': str|None}}
    for all requested session_ids.
    """
    if not session_ids:
        return {}
    placeholders = ','.join(["%s"] * len(session_ids))

    # Initialize defaults
    result: dict[str, ForkInfo] = {
        sid: {'has_forks': False, 'fork_parent_id': None}
        for sid in session_ids
    }

    with get_db() as conn:
        cursor = get_cursor(conn)

        # Find which sessions have children (i.e., are fork parents)
        cursor.execute(
            f'''SELECT parent_session_id, COUNT(*) as fork_count
                FROM sessions
                WHERE parent_session_id IN ({placeholders})
                GROUP BY parent_session_id''',
            session_ids
        )
        for row in cursor.fetchall():
            row = row_to_dict(row)
            parent_id = row['parent_session_id']
            if parent_id in result:
                result[parent_id]['has_forks'] = row['fork_count'] > 0

        # Get fork parent info for sessions that are themselves forks
        cursor.execute(
            f'''SELECT id, parent_session_id
                FROM sessions
                WHERE id IN ({placeholders})
                AND parent_session_id IS NOT NULL''',
            session_ids
        )
        for row in cursor.fetchall():
            row = row_to_dict(row)
            result[row['id']]['fork_parent_id'] = row['parent_session_id']

    return result


# ============================================================================
# Session Message Operations
# ============================================================================

def get_session_messages(session_id: str) -> List[SessionMessageRow]:
    """Get all messages for a session"""
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            f"SELECT * FROM session_messages WHERE session_id = {ph()} ORDER BY created_at ASC, id ASC",
            (session_id,)
        )
        rows = rows_to_list(cursor.fetchall())
        for row in rows:
            if row.get("tool_input"):
                row["tool_input"] = json.loads(row["tool_input"]) if isinstance(row["tool_input"], str) else row["tool_input"]
            if row.get("metadata"):
                row["metadata"] = json.loads(row["metadata"]) if isinstance(row["metadata"], str) else row["metadata"]
        return rows


def is_user_message(role: str, metadata: Optional[Dict[str, Any]] = None) -> bool:
    """User/owner-configured prompts count; autonomous deliveries do not."""
    metadata = metadata or {}
    return role in ("user", "command") and metadata.get("source") not in {
        "agent_message", "wakeup", "unpark", "unpark_pump", "auto_continue",
        "promotion", "voice_system_note", "task_notification",
    } and not metadata.get("agent_wake") and not metadata.get("not_sent")


def _record_user_message(cursor, session_id: str, role: str, now: str, metadata=None, *, seq=None):
    """Shared revision write for authoritative events and legacy messages.

    Guard against a slower transaction overwriting a newer message revision.
    The global feed reaches tabs that have never subscribed to this chat;
    paired/account clients and other workers receive scoped invalidations.
    """
    if not is_user_message(role, metadata):
        return None
    if seq is None:
        # Legacy rows have no event sequence. Preserve the last authoritative
        # sequence rather than clearing it or inventing a causal position.
        cursor.execute(
            f"UPDATE sessions SET last_user_message_at = {ph()}, updated_at = {ph()} "
            f"WHERE id = {ph()} AND (last_user_message_at IS NULL OR last_user_message_at < {ph()}) "
            "RETURNING api_user_id, updated_at, last_user_message_seq, last_user_message_epoch, "
            "last_assistant_question_seq, last_assistant_question_epoch",
            (now, now, session_id, now),
        )
    else:
        # Authoritative append: project the assistant counterpart before
        # capturing the combined row snapshot. This is part of the session-row
        # write phase, before append takes any composer-suggestion advisory lock.
        from app.db.session_questions import record_question

        record_question(cursor, session_id)
        # Read the SSE log identity in the SAME transaction as the append and
        # stamp. Never derive it later for a delayed broadcast or snapshot.
        cursor.execute(
            f"SELECT id FROM session_events WHERE session_id = {ph()} ORDER BY seq ASC LIMIT 1",
            (session_id,),
        )
        epoch = str(cursor.fetchone()["id"])
        # Event order is authoritative even if the wall clock moves backwards.
        # Keep any newer question revision stamped above in this transaction.
        cursor.execute(
            f"UPDATE sessions SET last_user_message_at = {ph()}, last_user_message_seq = {ph()}, "
            f"last_user_message_epoch = {ph()}, "
            f"updated_at = CASE WHEN updated_at > {ph()} THEN updated_at ELSE {ph()} END WHERE id = {ph()} "
            f"AND (last_user_message_seq IS NULL OR last_user_message_seq < {ph()} "
            f"OR last_user_message_epoch IS NULL OR last_user_message_epoch != {ph()}) "
            "RETURNING api_user_id, updated_at, last_user_message_seq, last_user_message_epoch, "
            "last_assistant_question_seq, last_assistant_question_epoch",
            (now, seq, epoch, now, now, session_id, seq, epoch),
        )
    row = cursor.fetchone()
    if row is None:
        return None
    from app.core.session_payload import serialize_session_updated_at

    updated_at = serialize_session_updated_at(row["updated_at"])
    owner = row["api_user_id"]

    def notify():
        from app.core.global_events import global_events

        global_events.lifecycle(owner, {
            "type": "user_session_updated",
            "session_id": session_id,
            "updates": {
                "updated_at": updated_at,
                "last_user_message_at": now,
                "last_user_message_seq": row["last_user_message_seq"],
                "last_user_message_epoch": row["last_user_message_epoch"],
                "last_assistant_question_seq": row["last_assistant_question_seq"],
                "last_assistant_question_epoch": row["last_assistant_question_epoch"],
            },
        }, user_type="admin" if owner is None else "api_user")

    return notify


def add_session_message(
    session_id: str,
    role: str,
    content: str,
    tool_name: Optional[str] = None,
    tool_input: Optional[Dict[str, Any]] = None,
    metadata: Optional[Dict[str, Any]] = None,
    profile_id: Optional[str] = None,
    jsonl_uuid: Optional[str] = None,
    _conn=None
) -> SessionMessageRow:
    """Add a message to a session

    Args:
        session_id: The session ID
        role: Message role (user, assistant, system)
        content: Message content
        tool_name: Optional tool name for tool_use messages
        tool_input: Optional tool input for tool_use messages
        metadata: Optional metadata dict
        profile_id: Optional profile ID that created this message (for per-query tracking)
        jsonl_uuid: Optional Claude SDK JSONL entry uuid. Persisting this
            enables rewind to truncate DB rows and JSONL entries together.
            For user rows written before the SDK echoes them, leave this
            None and backfill later via ``set_message_jsonl_uuid``.
        _conn: Optional existing DB connection for transaction grouping
    """
    now = datetime.now(timezone.utc).isoformat()
    params = (session_id, role, content, tool_name,
              json.dumps(tool_input) if tool_input else None,
              json.dumps(metadata) if metadata else None,
              profile_id,
              jsonl_uuid,
              now)
    _ph = ph()
    _phs9 = ", ".join([_ph] * 9)
    sql = f"""INSERT INTO session_messages
             (session_id, role, content, tool_name, tool_input, metadata, profile_id, jsonl_uuid, created_at)
             VALUES ({_phs9}) RETURNING id"""

    with nullcontext(_conn) if _conn is not None else get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(sql, params)
        lastrowid = cursor.fetchone()["id"]
        notify = _record_user_message(cursor, session_id, role, now, metadata)
        if notify:
            from app.db.base import after_commit
            from app.db.composer_suggestions import supersede

            supersede(conn, session_id)
            after_commit(conn, notify)

    msg = {
        "id": lastrowid,
        "session_id": session_id,
        "role": role,
        "content": content,
        "tool_name": tool_name,
        "tool_input": tool_input,
        "metadata": metadata,
        "profile_id": profile_id,
        "jsonl_uuid": jsonl_uuid,
        "created_at": now
    }

    # Update in-memory profile map cache (avoids DB re-read on next load)
    if role == "user" and profile_id and content:
        from app.core.cost_utils import update_profile_map
        update_profile_map(session_id, content, profile_id)

    # Same for the metadata map cache — every user row, even metadata-less
    # ones, so the per-content queues stay aligned with the DB rows.
    if role == "user" and content:
        from app.core.cost_utils import update_user_metadata_map
        update_user_metadata_map(session_id, content, metadata)

    return msg


def add_session_messages_batch(
    messages: List[Dict[str, Any]],
    _conn=None
) -> List[SessionMessageRow]:
    """Insert multiple session messages in a single transaction.

    Each dict in *messages* must have keys: session_id, role, content.
    Optional keys: tool_name, tool_input, metadata, profile_id, jsonl_uuid.

    Returns the list of inserted message dicts (with ids assigned).
    """
    if not messages:
        return []

    now = datetime.now(timezone.utc).isoformat()
    _phs9 = ", ".join(["%s"] * 9)
    sql = f"""INSERT INTO session_messages
             (session_id, role, content, tool_name, tool_input, metadata, profile_id, jsonl_uuid, created_at)
             VALUES ({_phs9}) RETURNING id"""

    results: List[SessionMessageRow] = []
    notifications = []

    def _do_insert(conn):
        cursor = get_cursor(conn)
        for msg in messages:
            tool_input = msg.get("tool_input")
            metadata = msg.get("metadata")
            jsonl_uuid = msg.get("jsonl_uuid")
            params = (
                msg["session_id"],
                msg["role"],
                msg["content"],
                msg.get("tool_name"),
                json.dumps(tool_input) if tool_input else None,
                json.dumps(metadata) if metadata else None,
                msg.get("profile_id"),
                jsonl_uuid,
                now,
            )
            cursor.execute(sql, params)
            lastrowid = cursor.fetchone()["id"]
            notify = _record_user_message(cursor, msg["session_id"], msg["role"], now, metadata)
            if notify:
                from app.db.composer_suggestions import supersede

                supersede(conn, msg["session_id"])
                notifications.append(notify)
            results.append({
                "id": lastrowid,
                "session_id": msg["session_id"],
                "role": msg["role"],
                "content": msg["content"],
                "tool_name": msg.get("tool_name"),
                "tool_input": tool_input,
                "metadata": metadata,
                "profile_id": msg.get("profile_id"),
                "jsonl_uuid": jsonl_uuid,
                "created_at": now,
            })

    with nullcontext(_conn) if _conn is not None else get_db() as conn:
        _do_insert(conn)
        from app.db.base import after_commit
        for notify in notifications:
            after_commit(conn, notify)

    return results


def clear_session_conversation(session_id: str) -> Optional[str]:
    """Clear a session's conversation IN PLACE — wipe its transcript/messages but
    KEEP the session row (and its ``worktree_id`` link).

    Semantics: this is the "Clear session" row action. Unlike
    :func:`delete_session` (which removes the row entirely) or a rewind (which
    truncates to a checkpoint), this resets the whole conversation to empty while
    preserving the session's identity (id / title / project / worktree) so the
    user stays put and the next prompt starts a fresh SDK conversation.

    Under ``SESSION_STORE_MODE=postgres_only`` the chat view is read back from
    ``session_store_entries`` keyed by the session's ``sdk_session_id`` — NOT from
    ``session_messages``. So a durable
    clear must: wipe the SDK transcript store rows, NULL ``sdk_session_id`` so the
    read path skips the (now stale) transcript and returns nothing, drop the
    legacy ``session_messages`` rows, zero the persisted usage counters, and —
    because the v2 SSE feed renders the transcript by replaying
    ``session_events`` from seq 0 — drop the event log and its seq counter too
    (see the inline comment below for why the counter resets rather than
    continuing).

    Returns the previous ``sdk_session_id`` (or None) so the caller can
    background-clean its JSONL file / pooled subprocess.
    """
    with get_db() as conn:
        cursor = get_cursor(conn)

        # Match delete before any event/counter/mirror mutation.
        from app.db.session_locks import lock_session_runtime
        srow = lock_session_runtime(cursor, session_id)
        if srow is None:
            return None
        prev_sdk_sid = srow["sdk_session_id"] if isinstance(srow, dict) else srow[0]
        # A task's chat: its unbooked earlier attempts live only in the events.
        from app.db import task_runs
        task_runs.charge_cleared(conn, session_id)
        # Background work: unbooked attempts the owner's limits count live
        # only in the events this clears.
        from app.core.spending_limits import carry_removed
        carry_removed(conn, session_id, deleting=False)

        if prev_sdk_sid:
            # Wipe the SDK transcript mirror so postgres_only reads return nothing.
            # session_id-only match (the SDK UUID is unique per session); subagent
            # transcripts (subpath != NULL) for this session are swept too.
            cursor.execute(
                "DELETE FROM session_store_entries WHERE session_id = %s",
                (prev_sdk_sid,),
            )
            cursor.execute(
                "DELETE FROM session_store_summaries WHERE session_id = %s",
                (prev_sdk_sid,),
            )

        # Drop the legacy chat-history rows for this session.
        cursor.execute(
            "DELETE FROM session_messages WHERE session_id = %s",
            (session_id,),
        )

        # Drop the v2 event log AND its seq counter — in this same transaction.
        # The SSE feed replays ``session_events`` from seq 0 as the transcript
        # authority, so rows left here resurrect the "cleared" conversation on
        # every fresh hydration (hard reload, new tab, transcript-cache miss)
        # no matter what the wipes above did. Deleting the counter row too puts
        # the session in exactly a brand-new session's state: the next append
        # re-seeds the counter and allocates from seq 1, and ``get_max_seq``
        # (which reads ONLY the counter) reports 0 instead of claiming events
        # an empty log doesn't hold. That reset is safe for live SSE
        # subscribers — every read path filters ``seq > cursor``, so a tab
        # still tailing the old high cursor simply goes quiet until the
        # ``user_session_cleared`` broadcast restarts its feed from seq 0;
        # continuing the old counter instead would splice the NEXT
        # conversation's events onto the stale transcript of any tab that
        # missed that broadcast. Same treatment ``delete_session`` gives both
        # tables via ``_SESSION_RUNTIME_TABLES``. Deleting every row also
        # changes the log epoch (``session_events.get_log_epoch``, the id of the
        # first row), which is how a tab resuming with ``from_seq`` + ``epoch``
        # learns its cursor is stale and gets a ``reset`` instead of silence.
        session_event_store.delete(cursor, session_id, keep_versions=True)
        cursor.execute(
            "DELETE FROM session_event_counters WHERE session_id = %s",
            (session_id,),
        )
        # A reinstall queued for the old log would bring the conversation back.
        from app.db.network import clear_transcript_repair
        clear_transcript_repair(cursor, session_id)
        # The worker network publishes only ``seq > published_seq``; with the
        # log restarting at seq 1 the cursor must restart too, or mirrors stay
        # frozen until the new transcript outgrows the old one.
        cursor.execute(
            "DELETE FROM network_catalog_cursors WHERE session_id = %s",
            (session_id,),
        )

        # The failure a cleared transcript showed is gone with it (#1032).
        from app.db import turns as turns_db

        turns_db.mark_conversation_reset(session_id, cursor=cursor)

        # Unlink the SDK session and zero the persisted usage counters. Nulling
        # sdk_session_id makes the read path skip the transcript block entirely
        # (so even before the background JSONL cleanup runs, a reload is empty),
        # and the next prompt mints a fresh SDK session. update_session() can't
        # express the NULL (its ``sdk_session_id=None`` means "leave unchanged"),
        # so write it directly here alongside the counter reset.
        cursor.execute(
            """UPDATE sessions
                   SET sdk_session_id = NULL,
                       last_user_message_seq = NULL,
                       last_user_message_epoch = NULL,
                       last_assistant_question_seq = NULL,
                       last_assistant_question_epoch = NULL,
                       total_cost_usd = 0,
                       total_tokens_in = 0,
                       total_tokens_out = 0,
                       turn_count = 0,
                       updated_at = %s
                 WHERE id = %s""",
            (datetime.now(timezone.utc).isoformat(), session_id),
        )
        # Tell every shared SSE reader (``app.api.events._SessionTail``, on any
        # install) that this log was replaced. Each one still holds the OLD
        # log's cursor, so without this it skips the restarted seq 1, 2, 3 …
        # as already sent and a tab that reattaches to it never sees the next
        # reply. The recheck makes the reader compare log epochs and close;
        # its clients reset or move to a fresh reader. Sent after the commit:
        # see send_wake for why a transaction that writes must not notify.
        from app.db.base import after_commit
        from app.db.session_events import send_wake

        after_commit(conn, lambda: send_wake(session_id, 0, recheck_log=True))
        return prev_sdk_sid


def set_message_jsonl_uuid(message_id: int, jsonl_uuid: str) -> bool:
    """Backfill the JSONL uuid on an existing message row.

    User messages are persisted synchronously (before the SDK sees them), so
    their uuid is not known at insert time. When the SDK later streams the
    echoed ``UserMessage``, the caller invokes this to link the DB row back
    to its JSONL entry.

    Returns True if a row was updated, False if the id did not match.
    """
    _ph = ph()
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            f"UPDATE session_messages SET jsonl_uuid = {_ph} WHERE id = {_ph}",
            (jsonl_uuid, message_id)
        )
        return cursor.rowcount > 0


def _fts_query_term(query: str) -> str:
    """Convert a user search query into a Postgres FTS query string.

    Returns the cleaned query string as-is since plainto_tsquery handles
    tokenization natively.
    """
    cleaned = query.strip()
    if not cleaned:
        return ""
    return cleaned


def _search_literal_pattern(text: str) -> str:
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _search_settings(cursor) -> None:
    """Transaction-local, like recall's search.

    No JIT: the reminder-stripping expressions push these plans over its cost
    thresholds; compiling them cost about 1.4 s per query on 30k rows for an
    index-driven statement that executes in well under that.

    Read ahead: a phrase is in thousands of pages all over the search table, and the
    file cache is too small to keep them (app/core/page_cache.py). By default
    PostgreSQL waits for one after the other. Asking for 128 at a time more than
    halved the time per MB on an SSD. A PostgreSQL that cannot do this (on Windows and
    macOS) refuses any value but 0. Only its default says so: 0 there, 1 elsewhere."""
    cursor.execute("SELECT set_config('jit', 'off', true) AS jit, "
                   "set_config(name, CASE WHEN boot_val::int = 0 THEN setting "
                   "ELSE greatest(setting::int, least(128, max_val::int))::text END, true) AS read_ahead "
                   "FROM pg_settings WHERE name = 'effective_io_concurrency'")


def _store_visible_text() -> str:
    """The text search matches and quotes of the Claude Code entry ``sse``."""
    from app.core.harness_reminders import sql_search_visible_text
    entry_content = "sse.entry #> '{message,content}'"
    return f"""CASE
                WHEN sse.entry->>'type' IS DISTINCT FROM 'user' THEN sse_entry_text(sse.entry)
                WHEN jsonb_typeof({entry_content}) = 'string'
                    THEN {sql_search_visible_text("sse.entry #>> '{message,content}'")}
                ELSE (SELECT string_agg({sql_search_visible_text("block ->> 'text'")}, ' ')
                      FROM jsonb_array_elements(
                          CASE WHEN jsonb_typeof({entry_content}) = 'array'
                          THEN {entry_content} ELSE '[]'::jsonb END) AS block
                      WHERE block ->> 'type' = 'text')
            END"""


def _store_search_ctes(
    projection: str, placeholder: str, entry_source: str, fts_source: str, instance_sql: str,
) -> str:
    """``store_hits`` and ``store_matches``: Claude Code transcript search.

    The ``sse_entry_text`` predicate (full text or a literal match) picks
    candidates as before; it also drops meta and sidechain entries. The full
    text arm is one id lookup through the ``idx_sse_fts`` GIN index
    (``fts_source``, aliased ``e``, from ``search_table``) instead of a
    ``to_tsvector`` per row: the literal ``OR`` kept PostgreSQL from using the
    index. The text search matches and quotes is then
    computed once per candidate (``OFFSET 0`` keeps the planner from inlining
    it into each recheck): a user entry's text blocks through
    :func:`~app.core.harness_reminders.search_visible_text`, so the reminders
    the harness appended are neither matched nor quoted. Only each session's
    latest surviving entry gets a ``ts_headline``.

    Parameters, in order: fts, literal, instance, literal, fts, fts.
    """
    visible = _store_visible_text()
    return f"""
        store_hits AS (
            SELECT DISTINCT ON (c.session_pk) c.session_pk, c.visible, c.created_at
            FROM (
                SELECT s.id AS session_pk, sse.created_at, {visible} AS visible
                FROM {entry_source}
                INNER JOIN sessions s ON s.sdk_session_id = sse.session_id
                WHERE sse.subpath IS NULL
                AND (sse.id IN (SELECT e.id FROM {fts_source}
                        WHERE e.subpath IS NULL
                        AND to_tsvector('english', sse_entry_text(e.entry)) @@ plainto_tsquery('english', {placeholder}))
                     OR sse_entry_text(sse.entry) ILIKE {placeholder})
                AND COALESCE(s.status, 'active') <> 'failed'{instance_sql}
                ORDER BY s.id
                OFFSET 0
            ) c
            WHERE c.visible ILIKE {placeholder}
                OR to_tsvector('english', c.visible) @@ plainto_tsquery('english', {placeholder})
            ORDER BY c.session_pk, c.created_at DESC
        ),
        store_matches AS (
            SELECT
                {projection},
                'content' as match_type,
                ts_headline('english', h.visible, plainto_tsquery('english', {placeholder}),
                    'MaxFragments=1,MaxWords=20,MinWords=5') as match_snippet,
                h.created_at as match_time
            FROM store_hits h
            INNER JOIN sessions s ON s.id = h.session_pk
        ),"""


def _native_visible_texts() -> str:
    """Joins ``texts.content`` to the native message ``n``: what search matches and quotes."""
    from app.core.harness_reminders import sql_opens_with_check_in, sql_search_visible_text
    native_content = ("CASE WHEN jsonb_typeof(n.message->'content') = 'array' "
                      "THEN n.message->'content' ELSE '[]'::jsonb END")
    return f"""CROSS JOIN LATERAL (
                SELECT string_agg(block->>'text', ' ' ORDER BY ord) AS spaced,
                    string_agg(block->>'text', '' ORDER BY ord) AS joined
                FROM jsonb_array_elements({native_content}) WITH ORDINALITY AS blocks(block, ord)
                WHERE block->>'kind' = 'text'
            ) raw
            CROSS JOIN LATERAL (
                SELECT CASE
                    WHEN n.message->>'role' IS DISTINCT FROM 'user' THEN raw.spaced
                    WHEN jsonb_typeof(n.message->'submitted_prompt') = 'number'
                        AND (n.message->>'submitted_prompt')::numeric
                            BETWEEN 0 AND length(COALESCE(raw.joined, ''))
                        AND NOT {sql_opens_with_check_in("COALESCE(raw.joined, '')")}
                        THEN left(COALESCE(raw.joined, ''), (n.message->>'submitted_prompt')::int)
                    ELSE (SELECT string_agg({sql_search_visible_text("block->>'text'")}, ' ' ORDER BY ord)
                          FROM jsonb_array_elements({native_content}) WITH ORDINALITY AS blocks(block, ord)
                          WHERE block->>'kind' = 'text')
                END AS content
                OFFSET 0
            ) texts"""


def _native_search_cte(
    projection: str, placeholder: str, instance_sql: str, cursor: Any, query: str,
) -> tuple[str, str]:
    """Prefilter on the compact projection, then check visible text exactly.

    A first-token prefix fits inside one overlapping projection piece, even
    when a phrase spans text blocks or a token exceeds the chunk size. Markers
    for oversized rows and cap-reaching pieces remain candidates even after
    truncated promotion. The final text/role predicate checks the entire visible
    text and excludes tool results, metadata, system prompts and the harness
    reminder blocks stored at the tail of a user message: up to the stored
    ``submitted_prompt`` end offset where the engine recorded one, else (and for
    the app's own check-in prompt) each text block through
    ``search_visible_text``. Both are text the projection
    indexes, so the prefilter never drops a row the final check would match.
    A string ``submitted_prompt`` (a transformed prompt, e.g. a custom command)
    is not indexed by the projection, so it is not matched either; its
    expanded body is.
    """
    from app.db import session_recall
    from app.db.history_indexing import search_table
    native_source = search_table(cursor, "fluid_session_nodes", "n")
    if session_recall.native_search_ready(cursor):
        recall_source = search_table(cursor, session_recall.TABLE, "r")
        prefilter = f"""(n.session_id, n.node_id) IN (
            SELECT r.session_id, r.row_key FROM {recall_source}
            WHERE r.source = 'n' AND r.part >= 0 AND r.body ILIKE {placeholder}
            UNION ALL
            SELECT r.session_id, r.row_key FROM {recall_source}
            WHERE r.source = 'n' AND r.part = {session_recall.PENDING}
            UNION ALL
            SELECT r.session_id, r.row_key FROM {recall_source}
            WHERE r.source = 'n' AND r.part >= {session_recall.NATIVE_CAPPED_PART}
        )"""
        pattern = _search_literal_pattern(query.split()[0][:session_recall.CHUNK_OVERLAP + 1])
    else:
        # Correct degraded mode on old/partial installs or without pg_trgm.
        prefilter = f"n.message::text ILIKE {placeholder}"
        pattern = _search_literal_pattern(json.dumps(query.split()[0], ensure_ascii=False)[1:-1])
    return f"""
        native_matches AS (
            SELECT DISTINCT ON (s.id)
                {projection},
                'content' as match_type,
                substring(texts.content FROM greatest(1, strpos(lower(texts.content), lower({placeholder})) - 60)
                    FOR 240) as match_snippet,
                to_timestamp(n.ts) as match_time
            FROM {native_source}
            INNER JOIN sessions s ON s.sdk_session_id = n.session_id
            {_native_visible_texts()}
            WHERE {prefilter}
            AND texts.content ILIKE {placeholder}
            AND n.message->>'role' IN ('user', 'assistant')
            AND COALESCE(s.status, 'active') <> 'failed'{instance_sql}
            ORDER BY s.id, n.ts DESC
        ),
    """, pattern


def search_sessions(
    query: str,
    project_id: Optional[str] = None,
    profile_id: Optional[str] = None,
    api_user_id: Optional[str] = None,
    admin_only: bool = False,
    limit: int = 20
) -> List[SessionSearchResult]:
    """
    Search sessions by title and message content.
    Uses Postgres tsvector for content search (fast indexed lookup) with ILIKE
    for title search (titles are short, always fast).
    Returns sessions with matching snippets showing where the match was found.

    Every CTE excludes ``status = 'failed'``. ``'failed'`` is the
    ProviderAgent verdict on a worker session whose dispatch errored (see
    ``app.core.provider_agent.WORKER_FAILED_STATUS``): the transcript stays
    readable from the session lists, but a dead worker must not compete with
    real conversations for search hits. A new turn on such a session revives it
    to ``'active'`` and it becomes searchable again.
    """
    if not query or not query.strip():
        return []

    literal_pattern = _search_literal_pattern(query.strip())
    search_term = literal_pattern
    fts_query = _fts_query_term(query)
    _ph = ph()
    # Cross-install sharing (default): no per-install clause. Isolation mode:
    # restrict both CTEs to this install (legacy NULL rows visible everywhere).
    inst_sql, inst_params = _instance_filter(_ph, "s.")
    inst_sql += " AND COALESCE(s.hidden, FALSE) = FALSE AND COALESCE(s.is_worker, FALSE) = FALSE"

    with get_db() as conn:
        cursor = get_cursor(conn)
        from app.db.history_indexing import search_table
        message_source = search_table(cursor, "session_messages", "sm")
        entry_source = search_table(cursor, "session_store_entries", "sse")

        # Search titles with ILIKE, legacy message content + full store history
        # with tsvector FTS. Use DISTINCT ON (id) to deduplicate sessions that
        # match in more than one place, keeping the best match (title > content).
        # store_matches searches session_store_entries (the JSONB transcript
        # mirror) via the IMMUTABLE sse_entry_text() + idx_sse_fts GIN index —
        # under postgres_only the assistant/tool history lives there, not in
        # session_messages. Joined to sessions on sdk_session_id.
        # match_count = COUNT(*) OVER (PARTITION BY id) taken BEFORE the final
        # dedupe, i.e. how many of {title, legacy-content, store-content} hit.
        projection = (
            "s.id, s.project_id, s.profile_id, s.api_user_id, s.title, s.status, s.is_active, "
            "s.total_cost_usd, s.total_tokens_in, s.total_tokens_out, s.turn_count, "
            "s.created_at, s.updated_at"
        )
        native_cte, native_pattern = _native_search_cte(projection, _ph, inst_sql, cursor, query)
        store_ctes = _store_search_ctes(
            projection, _ph, entry_source, search_table(cursor, "session_store_entries", "e"), inst_sql)
        sql = f"""
        WITH title_matches AS (
            SELECT
                s.id, s.project_id, s.profile_id, s.api_user_id, s.title,
                s.status, s.is_active, s.total_cost_usd, s.total_tokens_in, s.total_tokens_out,
                s.turn_count, s.created_at, s.updated_at,
                'title' as match_type,
                s.title as match_snippet,
                s.updated_at as match_time
            FROM sessions s
            WHERE {sql_ilike('s.title')}
            AND COALESCE(s.status, 'active') <> 'failed'{inst_sql}
        ),
        content_matches AS (
            SELECT DISTINCT ON (s.id)
                s.id, s.project_id, s.profile_id, s.api_user_id, s.title,
                s.status, s.is_active, s.total_cost_usd, s.total_tokens_in, s.total_tokens_out,
                s.turn_count, s.created_at, s.updated_at,
                'content' as match_type,
                ts_headline('english', sm.content, plainto_tsquery('english', {_ph}),
                    'MaxFragments=1,MaxWords=20,MinWords=5') as match_snippet,
                sm.created_at as match_time
            FROM {message_source}
            INNER JOIN sessions s ON s.id = sm.session_id
            WHERE (sm.content_tsv @@ plainto_tsquery('english', {_ph}) OR sm.content ILIKE {_ph})
            AND sm.role IN ('user', 'assistant')
            AND COALESCE(s.status, 'active') <> 'failed'{inst_sql}
            ORDER BY s.id, sm.created_at DESC
        ),
        {store_ctes}
        {native_cte}
        all_matches AS (
            SELECT *, COUNT(*) OVER (PARTITION BY id) as match_count
            FROM (
                SELECT * FROM title_matches
                UNION ALL
                SELECT * FROM content_matches
                UNION ALL
                SELECT * FROM store_matches
                UNION ALL
                SELECT * FROM native_matches
            ) unioned
        )
        SELECT DISTINCT ON (id) *
        FROM all_matches
        WHERE 1=1
        """
        # Param order follows CTE order: title ILIKE needs search_term (+
        # instance_id when isolated); content ts_headline + WHERE @@ each need
        # fts_query (+ instance_id); store follows _store_search_ctes.
        params: List[Any] = [
            search_term, *inst_params,
            fts_query, fts_query, literal_pattern, *inst_params,
            fts_query, literal_pattern, *inst_params, literal_pattern, fts_query, fts_query,
            query.strip(), native_pattern, literal_pattern, *inst_params,
        ]

        # Add filters
        if project_id:
            sql += f" AND project_id = {_ph}"
            params.append(project_id)
        if profile_id:
            sql += f" AND profile_id = {_ph}"
            params.append(profile_id)
        if admin_only:
            sql += " AND api_user_id IS NULL"
        elif api_user_id:
            sql += f" AND api_user_id = {_ph}"
            params.append(api_user_id)

        sql += f"""
        ORDER BY id,
            CASE WHEN match_type = 'title' THEN 0 ELSE 1 END
        LIMIT {_ph}
        """
        params.append(limit)

        _search_settings(cursor)
        cursor.execute(sql, params)
        results = rows_to_list(cursor.fetchall())

        return results


# Most rows a search lists from one index. A word in more of them is common: it is
# then looked for in each chat, newest first, until the page is full.
_SEARCH_LIST_ROWS = 20_000
# So few chats are searched one by one without listing pieces first.
_SEARCH_NEAR_CHATS = 150
# Characters of a query the index is asked for. With the opening of a harness note
# behind them they still fit the part of a stored piece that overlaps the next one.
_SEARCH_HEAD_CHARS = 80
# Chats per statement when each is searched by itself: the first batch and the largest.
# A batch that takes a second or more is followed by a smaller one, so that none comes
# near the 30 seconds a statement may take.
_SEARCH_BATCH_CHATS = (50, 400)


def _search_scope(
    placeholder: Callable[[str], str], project_id: Optional[str], profile_id: Optional[str],
    api_user_id: Optional[str], admin_only: bool,
) -> tuple[str, Dict[str, Any]]:
    """The chats a paginated search may return: SQL over ``sessions s``, and its parameters in order."""
    # Cross-install sharing (default): no per-install clause. Isolation mode:
    # only this install's sessions (legacy NULL rows visible everywhere).
    sql, instance = _instance_filter(placeholder("instance"), "s.")
    params: Dict[str, Any] = dict(zip(("instance",), instance))
    sql += (" AND COALESCE(s.hidden, FALSE) = FALSE AND COALESCE(s.is_worker, FALSE) = FALSE"
            " AND COALESCE(s.status, 'active') <> 'failed'")
    filters = {"project_id": project_id, "profile_id": profile_id,
               "api_user_id": None if admin_only else api_user_id}
    for column, value in filters.items():
        if value:
            sql += f" AND s.{column} = {placeholder(column)}"
            params[column] = value
    if admin_only:
        sql += " AND s.api_user_id IS NULL"
    return sql, params


def _search_piece_patterns(query: str) -> tuple[str, List[str], bool]:
    """What the stored pieces of every message that holds ``query`` must match.

    ``(phrase, cuts, indexed)`` for a query lowercased by the database. The
    projection holds the same text as the message, except that

    * text blocks are joined by a newline, not a space: ``_`` stands for a space.
      Empty blocks are left out of it, so the phrase ends before two spaces.
    * it still has the harness notes that search cuts out of a user message. A
      match across a cut starts with some words of the query and then, in the
      projection, the note's opening line (``cuts``).

    Prompts that search joins without any separator: :func:`_search_joined_prompts`.

    ``indexed``: the trigram index can look the phrase up. Letters other than A
    to Z are not in it in the C locale.
    """
    from app.core.harness_reminders import _OPEN

    def pattern(text: str) -> str:
        return _search_literal_pattern(text)[1:-1].replace(" ", "_")

    head = re.split(r"\s{2}", query)[0][:_SEARCH_HEAD_CHARS]
    cuts = [f"%{pattern(head[:at])}\n{pattern(_OPEN[:4])}%" for at, char in enumerate(head) if char in " \n"]
    return f"%{pattern(head)}%", cuts, re.search(r"[0-9a-z]{3}", head) is not None


def _search_batches(chats: List[Any], stop: Optional[SearchStop]) -> Iterator[List[Any]]:
    """``chats`` in batches for one statement each. The time one takes sets the size of the next."""
    size, largest = _SEARCH_BATCH_CHATS
    while chats:
        if stop:
            stop.check()
        started = time.monotonic()
        yield chats[:size]
        chats = chats[size:]
        size = min(size * 2, largest) if time.monotonic() - started < 1 else max(size // 2, 1)


def _search_joined_prompts(
    cursor: Any, pieces: str, word: str, sdk_ids: List[str], stop: Optional[SearchStop],
) -> List[Any]:
    """The native prompts of these chats that search joins from several blocks with nothing between.

    It does so up to a numeric ``submitted_prompt``; one within the first block
    joins nothing. The projection has a newline there, at no known place of the
    query, so these prompts take the test of :func:`_native_search_cte`: the
    first word. The app writes none; other users of the engine may.

    ``search_index`` knows them. Until that index is built, PostgreSQL reads every
    message of these chats.
    """
    from app.db.search_index import JOINED_PROMPT

    # A statement of its own: PostgreSQL shares no scan among its workers in one that
    # calls sse_entry_text(). Without the index it does here because the first condition
    # of JOINED_PROMPT, which says no more than its CASE, tells it that few rows match.
    sql = f"""
        WITH prompts AS MATERIALIZED (
            SELECT session_id, node_id AS row_key, ts FROM fluid_session_nodes
            WHERE session_id = ANY(%s) AND {JOINED_PROMPT}
        )
        SELECT * FROM prompts p WHERE EXISTS (
            SELECT 1 FROM {pieces} WHERE r.source = 'n' AND r.session_id = p.session_id AND r.row_key = p.row_key
            AND r.part >= 0 AND r.body LIKE %s OFFSET 0)
        """
    prompts: List[Any] = []
    for batch in _search_batches(sdk_ids, stop):
        cursor.execute(sql, (batch, word))
        prompts += cursor.fetchall()
    return prompts


def _search_content_page(
    cursor: Any, query: str, scope: str, params: Dict[str, Any], wanted: int,
    stop: Optional[SearchStop] = None,
) -> Optional[List[Any]]:
    """The first ``wanted`` chats whose messages, but not title, hold ``query``: newest first.

    None when the projection cannot stand in for the transcripts here, so the
    caller has to read those. The rule for a match is that of
    :func:`_store_search_ctes` and :func:`_native_search_cte`; this only finds the
    messages worth testing and tests them chat by chat, so it stops at a full page.

    Each source lists its candidates from an index, up to ``_SEARCH_LIST_ROWS``.
    One that has more, or whose words no index holds, is searched within each
    chat instead, and so are all when a page is sure to fill within the newest
    ``_SEARCH_NEAR_CHATS``. Chats searched like that are taken in batches, newest
    first; the caller's snapshot makes the statements one search. Either way every
    message that can match is tested, so these limits change the time and never the
    answer. Rows the projection holds only in part are always candidates.

    Once ``search_index.SESSION_INDEX`` is there, the pieces are listed for the newest
    chats first. Most pieces in a list of all chats are of no use: their chat is older
    than the page ends, or one that search never returns. But each list looks the phrase
    up in the whole index, so there are only a few, however many batches follow. What no
    index can look up for some chats alone is listed once for all of them.
    """
    from app.db import history_indexing, search_index, session_recall
    from app.db.history_indexing import search_table

    if not session_recall.native_search_ready(cursor):
        return None
    if not session_recall.stored_forms(cursor, ())[1]:
        return None  # ICU: a piece of the lowercased text is not the lowercased piece.
    cursor.execute("SELECT lower(%s) AS query", (query,))
    lowered = cursor.fetchone()["query"]
    phrase, cuts, indexed = _search_piece_patterns(lowered)
    words = lowered.split()
    partial = f"(r.part = {session_recall.PENDING} OR r.part >= {session_recall.NATIVE_CAPPED_PART})"
    ts_query = "plainto_tsquery('english', %(query)s)"
    messages = search_table(cursor, "session_messages", "sm")
    entry_table = search_table(cursor, "session_store_entries", "sse")
    node_table = search_table(cursor, "fluid_session_nodes", "n")
    spoken = "sm.role IN ('user', 'assistant')"
    in_message = f"sm.content_tsv @@ {ts_query} OR sm.content ILIKE %(literal)s"
    # A message that an older build imported may be promoted before all its pieces are.
    pieces = search_table(cursor, session_recall.TABLE, "r", include_pending=True)
    holds = {
        "s": "r.body LIKE %(phrase)s",
        "n": " OR ".join(["r.body LIKE %(phrase)s", *(f"r.body LIKE %(cut{i})s" for i in range(len(cuts)))]),
    }

    def rows_of(source: str, *arms: str) -> str:
        return " UNION ALL ".join(
            f"SELECT r.session_id, r.row_key, r.ts FROM {pieces} WHERE r.source = '{source}' AND {arm}" for arm in arms)

    in_part = (f"r.part = {session_recall.PENDING}", f"r.part >= {session_recall.NATIVE_CAPPED_PART}")

    def within_chat(source: str, every_piece: str, matching: str) -> str:
        # OFFSET keeps the text conditions away from the trigram index, which
        # would be read once per chat.
        return f"""SELECT r.row_key, r.ts FROM (
                SELECT r.row_key, r.ts, r.part, r.body FROM {pieces}
                WHERE ({every_piece} OR {matching}) AND r.source = '{source}' AND r.session_id = c.sdk_session_id
                OFFSET 0
            ) r WHERE {every_piece} OR (r.part >= 0 AND ({holds[source]})) OR {partial}"""

    entry_words = f"""
            SELECT e.session_id, e.id::text AS row_key, EXTRACT(EPOCH FROM e.created_at)::float8 AS ts
            FROM {search_table(cursor, "session_store_entries", "e")}
            WHERE e.subpath IS NULL AND to_tsvector('english', sse_entry_text(e.entry)) @@ {ts_query}"""
    untitled = f"FROM sessions s WHERE (s.title ILIKE %(literal)s) IS NOT TRUE{scope}"
    largest = _SEARCH_BATCH_CHATS[1]
    prompts: List[Any] = []
    params = {
        **params, "query": query, "phrase": phrase,
        **{f"cut{i}": cut for i, cut in enumerate(cuts)},
        "listed": _SEARCH_LIST_ROWS, "near": _SEARCH_NEAR_CHATS, "largest": largest,
    }

    by_batch = indexed and history_indexing._valid(cursor, search_index.SESSION_INDEX)

    def by_source(rows: List[Any]) -> Dict[str, Optional[List[Any]]]:
        found = {source: [row for row in rows if row["source"] == source] for source in "sn"}
        return {source: rows if len(rows) < _SEARCH_LIST_ROWS else None for source, rows in found.items()}

    @functools.cache
    def once() -> Dict[str, Optional[List[Any]]]:
        """The candidates no index can look up for a batch alone: entries by their words, and rows
        the projection holds only in part. For every batch PostgreSQL would read those of all
        chats: it does not combine two indexes that rest on the same condition, here
        ``subpath IS NULL``. By source; None for ``_SEARCH_LIST_ROWS`` or more."""
        cursor.execute(f"""
            (SELECT 's' AS source, x.* FROM ({entry_words} UNION ALL {rows_of("s", *in_part)}) x LIMIT %(listed)s)
            UNION ALL
            (SELECT 'n', x.* FROM ({rows_of("n", *in_part)}) x LIMIT %(listed)s)""", params)
        return by_source(cursor.fetchall())

    def rare(parts: List[str]) -> bool:
        """Whether PostgreSQL expects few pieces to hold all of these, going by its statistics."""
        cursor.execute("SELECT reltuples FROM pg_class WHERE oid = %s::regclass", (session_recall.TABLE,))
        most = min(cursor.fetchone()["reltuples"] / 100, _SEARCH_LIST_ROWS)
        cursor.execute(f"EXPLAIN (FORMAT JSON) SELECT FROM {session_recall.TABLE} WHERE "
                       + " AND ".join(["body LIKE %s"] * len(parts)), [_search_literal_pattern(part) for part in parts])
        return cursor.fetchone()["QUERY PLAN"][0]["Plan"]["Plan Rows"] < most

    @functools.cache
    def pieces_in(start: int, end: Optional[int], few: bool) -> Dict[str, Optional[List[Any]]]:
        """The pieces that hold the phrase in these of the chats, listed like :func:`once`."""
        text, chat = holds, "r.session_id IN (SELECT unnest(%(transcripts)s::text[]))"
        if end or not few:
            # Patterns that PostgreSQL cannot see when it plans. It would expect next to no
            # piece to hold a phrase, and read those of all chats that have its words anywhere.
            text = {source: re.sub(r"%\(\w+\)s", r"(SELECT \g<0>)", holds[source]) for source in "sn"}
            chat = "r.session_id = ANY(%(transcripts)s)"
        cursor.execute(" UNION ALL ".join(
            f"(SELECT '{source}' AS source, x.* FROM ("
            f"{rows_of(source, f'r.part >= 0 AND ({text[source]}) AND {chat}')}) x LIMIT %(listed)s)" for source in "sn"),
            {**params, "transcripts": [row["sdk_session_id"] for row in untitled_chats()[start:end]]})
        return by_source(cursor.fetchall())

    @functools.cache
    def untitled_chats() -> List[Any]:
        cursor.execute(f"SELECT s.id, s.sdk_session_id {untitled} ORDER BY s.updated_at DESC, s.id DESC", params)
        return cursor.fetchall()

    def given_rows(name: str) -> str:
        return (f"SELECT * FROM unnest(%({name}_chats)s::text[], %({name}_keys)s::text[], "
                f"%({name}_times)s::float8[]) {name}(session_id, row_key, ts)")

    def page(
        wanted: int, batch: Optional[List[Any]] = None, known: Optional[Dict[str, Optional[List[Any]]]] = None,
    ) -> tuple[List[Any], bool]:
        """The first ``wanted`` matches among all chats, or in ``batch``, with its pieces taken
        from the list ``known`` or each chat searched by itself; and whether the search ended
        after the ``largest`` newest chats."""
        message_words = f"SELECT sm.session_id FROM {messages} WHERE {spoken} AND sm.content_tsv @@ {ts_query}"
        entry_pieces = rows_of("s", f"r.part >= 0 AND ({holds['s']})", *in_part)
        node_pieces = rows_of("n", f"r.part >= 0 AND ({holds['n']})", *in_part) + " UNION ALL SELECT * FROM prompts"
        all_pieces = all_nodes = False
        if batch is None:
            entries, all_entries = entry_words, "(SELECT COUNT(*) FROM ew) = %(listed)s"
            near = """SELECT COUNT(*) BETWEEN 1 AND %(near)s AS yes
                FROM chats c INNER JOIN last_known k ON (c.updated_at, c.id) >= (k.updated_at, k.id)"""
            given = {"entry": [], "node": prompts}
        else:
            entries, all_entries = given_rows("entry"), once()["s"] is None
            near = f"SELECT {known is None} AS yes"
            message_words = f"""SELECT c.id AS session_id FROM chats c WHERE EXISTS (
                SELECT 1 FROM {messages} WHERE sm.session_id = c.id AND {spoken} AND ({in_message}) OFFSET 0)"""
            given = {"entry": once()["s"] or [], "node": prompts}
            if known is not None:
                entry_pieces = given_rows("piece")
                node_pieces = given_rows("native") + " UNION ALL SELECT * FROM prompts"
                all_pieces, all_nodes = known["s"] is None, None in (known["n"], once()["n"])
                given["piece"] = known["s"] or []
                given["native"] = (once()["n"] or []) + (known["n"] or [])
            ours = {row["sdk_session_id"] for row in batch}
            given = {name: [row for row in rows if row["session_id"] in ours] for name, rows in given.items()}
        for name, rows in given.items():
            for column, key in (("chats", "session_id"), ("keys", "row_key"), ("times", "ts")):
                params[f"{name}_{column}"] = [row[key] for row in rows]
        # MATERIALIZED: planned as if read to the end. With the LIMIT in view PostgreSQL
        # may choose to read the whole table for a word it wrongly expects to be common.
        cursor.execute(f"""
        WITH chats AS MATERIALIZED (
            SELECT s.id, s.sdk_session_id, s.updated_at,
                ROW_NUMBER() OVER (ORDER BY s.updated_at DESC, s.id DESC) AS place
            {untitled}{" AND s.id = ANY(%(batch)s)" if batch is not None else ""}
        ),
        message_words AS MATERIALIZED ({message_words}),
        entry_words AS MATERIALIZED ({entries}),
        mw AS MATERIALIZED (SELECT * FROM message_words LIMIT %(listed)s),
        ew AS MATERIALIZED (SELECT * FROM entry_words LIMIT %(listed)s),
        -- The chat that would fill the page if only the full-text matches counted.
        -- When it is near, checking every chat up to it is less work than any list.
        last_known AS (
            SELECT c.updated_at, c.id FROM chats c
            WHERE c.id IN (SELECT session_id FROM mw) OR c.sdk_session_id IN (SELECT session_id FROM ew)
            ORDER BY c.updated_at DESC, c.id DESC LIMIT 1 OFFSET %(wanted)s - 1
        ),
        near AS MATERIALIZED ({near}),
        message_literal AS MATERIALIZED (
            SELECT sm.session_id FROM {messages}
            WHERE {spoken} AND sm.content ILIKE %(literal)s
        ),
        entry_pieces AS MATERIALIZED ({entry_pieces}),
        prompts AS ({given_rows("node")}),
        node_pieces AS MATERIALIZED ({node_pieces}),
        ml AS MATERIALIZED (SELECT * FROM message_literal
            WHERE NOT ({batch is not None} OR (SELECT yes FROM near)) LIMIT %(listed)s),
        ep AS MATERIALIZED (SELECT * FROM entry_pieces WHERE NOT (SELECT yes FROM near) LIMIT %(listed)s),
        np AS MATERIALIZED (SELECT * FROM node_pieces WHERE NOT (SELECT yes FROM near) LIMIT %(listed)s),
        in_each_chat AS MATERIALIZED (
            SELECT entries OR entry_pieces OR node_pieces OR messages AS some, w.*
            FROM (
                SELECT {all_entries} AS entries,
                    {all_pieces} OR near.yes OR (SELECT COUNT(*) FROM ep) = %(listed)s AS entry_pieces,
                    {all_nodes} OR near.yes OR (SELECT COUNT(*) FROM np) = %(listed)s AS node_pieces,
                    {batch is not None and len(batch) <= largest} OR near.yes OR (SELECT COUNT(*) FROM mw) = %(listed)s
                        OR (SELECT COUNT(*) FROM ml) = %(listed)s AS messages
                FROM near
            ) w
        ),
        ranked AS (
            SELECT c.*, entries.keys AS entry_keys, entries.times AS entry_times,
                nodes.keys AS node_keys, nodes.times AS node_times
            FROM chats c CROSS JOIN in_each_chat each
            LEFT JOIN (SELECT session_id, array_agg(row_key) AS keys, array_agg(ts) AS times
                       FROM (SELECT * FROM ew UNION ALL SELECT * FROM ep) x GROUP BY session_id
            ) entries ON entries.session_id = c.sdk_session_id
            LEFT JOIN (SELECT session_id, array_agg(row_key) AS keys, array_agg(ts) AS times
                       FROM np GROUP BY session_id) nodes ON nodes.session_id = c.sdk_session_id
            WHERE CASE WHEN each.some THEN c.place <= %(largest)s
                ELSE entries.keys IS NOT NULL OR nodes.keys IS NOT NULL
                    OR c.id IN (SELECT session_id FROM mw UNION ALL SELECT session_id FROM ml) END
        ),
        page AS MATERIALIZED (
            SELECT c.id, c.updated_at, hit.match_snippet, hit.match_time
            FROM (SELECT * FROM ranked ORDER BY updated_at DESC, id DESC) c
            CROSS JOIN LATERAL (
                (SELECT ts_headline('english', sm.content, {ts_query},
                        'MaxFragments=1,MaxWords=20,MinWords=5') AS match_snippet, sm.created_at AS match_time
                FROM (SELECT * FROM {messages}
                      WHERE sm.session_id = c.id AND {spoken} AND ({in_message})
                      ORDER BY sm.created_at DESC, sm.id DESC LIMIT 1) sm)
                UNION ALL
                (SELECT ts_headline('english', hit.visible, {ts_query},
                        'MaxFragments=1,MaxWords=20,MinWords=5'), hit.created_at
                FROM (
                    SELECT entry.visible, entry.created_at
                    FROM (SELECT k.row_key, k.ts FROM (
                              SELECT * FROM unnest(c.entry_keys, c.entry_times) k(row_key, ts)
                              UNION ALL {within_chat("s", "(SELECT entries FROM in_each_chat)",
                                                     "(SELECT entry_pieces FROM in_each_chat)")}
                          ) k GROUP BY k.row_key, k.ts ORDER BY k.ts DESC, k.row_key DESC) k
                    CROSS JOIN LATERAL (
                        SELECT {_store_visible_text()} AS visible, sse_entry_text(sse.entry) AS stored, sse.created_at
                        FROM {entry_table}
                        WHERE sse.id = k.row_key::bigint AND sse.subpath IS NULL
                        OFFSET 0
                    ) entry
                    WHERE (entry.visible ILIKE %(literal)s OR to_tsvector('english', entry.visible) @@ {ts_query})
                        AND (entry.stored ILIKE %(literal)s OR to_tsvector('english', entry.stored) @@ {ts_query})
                    LIMIT 1
                ) hit)
                UNION ALL
                (SELECT substring(node.content FROM
                        greatest(1, strpos(lower(node.content), lower(%(query)s)) - 60) FOR 240), to_timestamp(k.ts)
                FROM (SELECT k.row_key, k.ts FROM (
                          SELECT * FROM unnest(c.node_keys, c.node_times) k(row_key, ts)
                          UNION ALL {within_chat("n", "FALSE", "(SELECT node_pieces FROM in_each_chat)")}
                          UNION ALL SELECT p.row_key, p.ts FROM prompts p WHERE p.session_id = c.sdk_session_id
                              AND (SELECT node_pieces FROM in_each_chat)  -- else they are among node_keys
                      ) k GROUP BY k.row_key, k.ts ORDER BY k.ts DESC, k.row_key DESC) k
                CROSS JOIN LATERAL (
                    SELECT texts.content FROM {node_table}
                    {_native_visible_texts()}
                    WHERE n.session_id = c.sdk_session_id AND n.node_id = k.row_key
                    AND n.message->>'role' IN ('user', 'assistant')
                    OFFSET 0
                ) node
                WHERE node.content ILIKE %(literal)s
                LIMIT 1)
                LIMIT 1
            ) hit
            ORDER BY c.updated_at DESC, c.id DESC
            LIMIT %(wanted)s
        )
        SELECT s.*, 'content' AS match_type, page.match_snippet, page.match_time, each.some AS ended_early
        FROM in_each_chat each LEFT JOIN page ON TRUE LEFT JOIN sessions s ON s.id = page.id
        ORDER BY page.updated_at DESC, page.id DESC
        """, {**params, "wanted": wanted, "batch": [row["id"] for row in batch or ()]})
        found = rows_to_list(cursor.fetchall())
        ended_early = [row.pop("ended_early") for row in found][0]
        return [row for row in found if row["id"]], ended_early

    def in_batches(wanted: int, chats: List[Any], known: Optional[Dict[str, Optional[List[Any]]]] = None) -> List[Any]:
        rows: List[Any] = []
        for batch in _search_batches(chats, stop):
            rows += page(wanted - len(rows), batch, known)[0]
            if len(rows) == wanted:
                break
        return rows

    def search() -> List[Any]:
        if not by_batch:
            rows, ended_early = page(wanted) if indexed else ([], False)
            if len(rows) < wanted and (ended_early or not indexed):
                rows += in_batches(wanted - len(rows), untitled_chats()[largest if ended_early else 0:])
            return rows
        # Four lists at most, as each looks the phrase up in the whole index: the newest chats,
        # up to two that should fill the page going by the hits so far, and all the rest.
        # Chats that hold a phrase of rare words are likely too few for a page: one list of all.
        in_index = [word for word in words[:5] if re.search(r"[0-9a-z]{3}", word)]
        few = rare(in_index or words[:1])
        rows, total = [], len(untitled_chats())
        start, end, lists = 0, None if few and in_index[1:] else _SEARCH_BATCH_CHATS[0], 0
        while len(rows) < wanted and start < total:
            if stop:
                stop.check()
            known, chats, lists = pieces_in(start, end, few), untitled_chats()[start:end], lists + 1
            if end and not start:
                rows = in_batches(wanted, chats, known)
            else:
                found, ended_early = page(wanted - len(rows), chats, known)
                rows += found
                if ended_early and len(rows) < wanted:
                    rows += in_batches(wanted - len(rows), chats[largest:], known)
            if end is None:
                break
            likely = max(int(1.4 * end * wanted / len(rows)), end * 3 // 2) if rows else total
            start, end = end, likely if lists < 3 and 2 * likely < total else None
        return rows

    rows = search()
    if not words[1:]:
        return rows  # One word has to be whole in a piece, and the phrase finds it there.
    # Nothing after the end of a full page can change it.
    end = "AND ((s.updated_at, s.id) < (%(end_time)s, %(end_id)s)) IS NOT TRUE" if len(rows) == wanted else ""
    cursor.execute(f"SELECT DISTINCT s.sdk_session_id AS id {untitled} AND s.sdk_session_id IS NOT NULL {end}",
                   {**params, "end_time": rows[-1]["updated_at"], "end_id": rows[-1]["id"]} if end else params)
    word = _search_literal_pattern(words[0][:session_recall.CHUNK_OVERLAP + 1])
    prompts = _search_joined_prompts(cursor, pieces, word, [row["id"] for row in cursor.fetchall()], stop)
    if prompts:
        rows = search()
    return rows


def _search_page_unindexed(
    cursor: Any, query: str, literal: str, scope: str, scope_params: List[Any], limit: int, offset: int,
) -> List[Any]:
    """One page of title and content matches, by reading every transcript."""
    from app.db.history_indexing import search_table
    _ph = ph()
    message_source = search_table(cursor, "session_messages", "sm")
    entry_source = search_table(cursor, "session_store_entries", "sse")
    # Uses DISTINCT ON (id) to deduplicate sessions, preferring title matches
    # over content matches. store_matches searches the JSONB transcript mirror
    # (session_store_entries): under postgres_only the assistant/tool history
    # lives there, not in session_messages.
    native_cte, native_pattern = _native_search_cte("s.*", _ph, scope, cursor, query)
    sql = f"""
        WITH title_matches AS (
            SELECT
                s.*,
                'title' as match_type,
                s.title as match_snippet,
                s.updated_at as match_time
            FROM sessions s
            WHERE {sql_ilike('s.title')}{scope}
        ),
        content_matches AS (
            SELECT DISTINCT ON (s.id)
                s.*,
                'content' as match_type,
                ts_headline('english', sm.content, plainto_tsquery('english', {_ph}),
                    'MaxFragments=1,MaxWords=20,MinWords=5') as match_snippet,
                sm.created_at as match_time
            FROM {message_source}
            INNER JOIN sessions s ON s.id = sm.session_id
            WHERE (sm.content_tsv @@ plainto_tsquery('english', {_ph}) OR sm.content ILIKE {_ph})
            AND sm.role IN ('user', 'assistant'){scope}
            ORDER BY s.id, sm.created_at DESC
        ),
        {_store_search_ctes("s.*", _ph, entry_source,
                            search_table(cursor, "session_store_entries", "e"), scope)}
        {native_cte}
        deduped_matches AS (
            SELECT DISTINCT ON (id) *
            FROM (
                SELECT * FROM title_matches
                UNION ALL
                SELECT * FROM content_matches
                UNION ALL
                SELECT * FROM store_matches
                UNION ALL
                SELECT * FROM native_matches
            ) unioned
            ORDER BY id, CASE WHEN match_type = 'title' THEN 0 ELSE 1 END
        )
        SELECT * FROM deduped_matches
        ORDER BY
            CASE WHEN match_type = 'title' THEN 0 ELSE 1 END,
            updated_at DESC, id DESC
        LIMIT {_ph} OFFSET {_ph}
        """
    # Param order follows CTE order; store follows _store_search_ctes.
    cursor.execute(sql, [
        literal, *scope_params,
        query, query, literal, *scope_params,
        query, literal, *scope_params, literal, query, query,
        query, native_pattern, literal, *scope_params,
        limit, offset,
    ])
    return rows_to_list(cursor.fetchall())


class SearchStop:
    """Lets another thread end a search nobody waits for any more."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._conn: Any = None
        self._stopped = False

    @contextmanager
    def watching(self, conn: Any) -> Iterator[None]:
        """While the search has ``conn``, :meth:`stop` cancels what runs on it."""
        with self._lock:
            self.check()
            self._conn = conn
        try:
            yield
        finally:
            with self._lock:
                self._conn = None

    def check(self) -> None:
        if self._stopped:
            raise InterruptedError("The search was stopped")

    def stop(self) -> None:
        """Returns at once; a thread cancels the query until the search has given its connection back."""
        self._stopped = True
        threading.Thread(target=self._cancel, name="search-stop", daemon=True).start()

    def _cancel(self) -> None:
        while True:
            with self._lock:
                if self._conn is None:
                    return
                self._conn.cancel()
            time.sleep(0.1)  # A cancel between two statements is lost: again.


def search_sessions_paginated(
    query: str,
    project_id: Optional[str] = None,
    profile_id: Optional[str] = None,
    api_user_id: Optional[str] = None,
    admin_only: bool = False,
    limit: int = 20,
    offset: int = 0,
    stop: Optional[SearchStop] = None,
) -> tuple[List[SessionSearchResultPaginated], int]:
    """
    Search sessions by title and message content with pagination.
    Matches titles and user/assistant messages across legacy, SDK and native
    transcripts. Literal substring matching supplements legacy full-text search.
    Title matches come first, then the chats updated last.

    Excludes ``status = 'failed'`` everywhere, for the reasons
    spelled out on :func:`search_sessions`.

    Returns:
        Tuple of (results list, total). The search stops once the page is full, so
        ``total`` counts the matches up to the end of this page, and one more when
        others follow.
    """
    query = (query or "").strip()
    if not query:
        return [], 0

    literal = _search_literal_pattern(query)
    scope_args = (project_id, profile_id, api_user_id, admin_only)
    scope, params = _search_scope(lambda name: f"%({name})s", *scope_args)
    wanted = limit + 1  # one more than the page, to know whether others follow

    with get_db() as conn, (stop.watching(conn) if stop else nullcontext()):
        cursor = get_cursor(conn)
        # One snapshot for all statements: a chat that changes meanwhile is neither
        # returned twice nor missed. Readers in it block no writer.
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        _search_settings(cursor)
        titled = f"FROM sessions s WHERE s.title ILIKE %(literal)s{scope}"
        params["literal"] = literal
        cursor.execute(
            f"SELECT s.*, 'title' AS match_type, s.title AS match_snippet, s.updated_at AS match_time {titled} "
            "ORDER BY s.updated_at DESC, s.id DESC LIMIT %(limit)s OFFSET %(offset)s",
            {**params, "limit": wanted, "offset": offset})
        rows = rows_to_list(cursor.fetchall())
        total = offset + len(rows)
        if len(rows) < wanted:
            if offset and not rows:  # also right for a page past the last match
                cursor.execute(f"SELECT COUNT(*) AS n {titled}", params)
                total = cursor.fetchone()["n"]
            found = _search_content_page(cursor, query, scope, params, offset + wanted - total, stop)
            if found is None:
                scope, params = _search_scope(lambda _name: ph(), *scope_args)
                scan = (cursor, query, literal, scope, list(params.values()))
                rows = _search_page_unindexed(*scan, wanted, offset)
                total = offset + len(rows) if rows or not offset else len(_search_page_unindexed(*scan, offset, 0))
            else:
                rows += found[max(offset - total, 0):]
                total += len(found)
    return rows[:limit], total


# ============================================================================
# Sync Log Operations (for cross-device synchronization)
# ============================================================================

def add_sync_log(
    session_id: str,
    event_type: str,
    entity_type: str,
    entity_id: Optional[str] = None,
    data: Optional[Dict[str, Any]] = None
) -> SyncLogRow:
    """Add an entry to the sync log for polling fallback"""
    now = datetime.now(timezone.utc).isoformat()
    _phs6 = ", ".join(["%s"] * 6)
    sql = f"""INSERT INTO sync_log (session_id, event_type, entity_type, entity_id, data, created_at)
               VALUES ({_phs6}) RETURNING id"""
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            sql,
            (session_id, event_type, entity_type, entity_id,
             json.dumps(data, default=str) if data else None, now)
        )
        lastrowid = cursor.fetchone()["id"]
        return {
            "id": lastrowid,
            "session_id": session_id,
            "event_type": event_type,
            "entity_type": entity_type,
            "entity_id": entity_id,
            "data": data,
            "created_at": now
        }


def get_sync_logs(
    session_id: str,
    since_id: int = 0,
    limit: int = 100
) -> List[SyncLogRow]:
    """Get sync log entries for a session since a given ID"""
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            """SELECT * FROM sync_log
               WHERE session_id = %s AND id > %s
               ORDER BY id ASC
               LIMIT %s""",
            (session_id, since_id, limit)
        )
        rows = rows_to_list(cursor.fetchall())
        for row in rows:
            if row.get("data"):
                row["data"] = json.loads(row["data"]) if isinstance(row["data"], str) else row["data"]
        return rows


def get_latest_sync_id(session_id: str) -> int:
    """Get the latest sync log ID for a session"""
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "SELECT MAX(id) as max_id FROM sync_log WHERE session_id = %s",
            (session_id,)
        )
        row = cursor.fetchone()
        if row is None:
            return 0
        max_id = row["max_id"]
        return max_id or 0


from app.core.resource_sync import install_database_mutations as _install_resource_sync

_install_resource_sync(
    globals(), 'sessions',
    'create_session create_session_with_stats update_session set_session_run_binding patch_voice_session_context adopt_session adopt_session_follow unpin_session pin_session_placement set_session_project attach_session_project set_session_branch resync_session_branch update_session_pr_state set_session_parked_task_kind set_working_set_ref delete_session set_session_active set_session_hidden clear_session_conversation',
    scope='session',
)

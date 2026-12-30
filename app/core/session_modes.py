"""Session modes — the sidepanel surface a session belongs to.

Three modes, persisted on the pre-existing ``sessions.mode`` column:

============  ==============  ===========================================
mode          stored value    what it is
============  ==============  ===========================================
``code``      ``NULL``        the full agentic surface (projects, agents,
                              branches, worktrees, every tool)
``chat``      ``'chat'``      no checkout; owner top-level sessions coordinate
                              projects, sessions and app tools with read-only
                              registered-project access; other chats stay narrow
``voice``     ``'voice'``     an OpenAI Realtime call
============  ==============  ===========================================

**Why NULL means 'code'.** Rows created before modes existed carry NULL, so
NULL is the code mode and new code sessions keep storing NULL;
``storage_session_mode`` maps the API form to storage.

**Why chat mode is enforced server-side.** The user still picks whatever agent
they like in chat mode; the mode is a CEILING over that agent's own tool
configuration, not a substitute for it. Binding the restriction to a special
"chat agent" would leak the moment someone switched agents, edited that agent,
or the session was resumed from another device. So the narrowing happens where
the tool surface is actually built (``query_options``) and where the permission
callback independently rebuilds it (``query_engine``), off the session row —
the one fact that travels with the session everywhere.

**Where the READ fence is actually enforced.** Not, on its own, in the app's
``can_use_tool`` callback: neither runtime consults that callback for a call it
has already decided to allow (fluid auto-allows a ``risk="safe"`` tool under the
``on_write`` policy; the delegated CLI auto-approves a bare ``--allowed-tools``
name). So the path half lives in the tool itself, with the callback kept as a
further line of defence:

* both legs — ``Read`` is served by the handle-confined attachment reader
  (``app.core.attachment_read``); on the delegated leg the CLI's own Read and
  shell/file tools are banned outright (``harness_adapter._delegated_disallowed``).
* native leg — a ``Read``-scoped fluid rule pair (deny, then allow the uploads
  glob; ``harness_adapter._chat_mode_rules``) remains as defense in depth.

Import-light on purpose (``app.core.tool_access`` and fluid's permission-mode
table); ``chat_uploads_dir`` imports settings lazily to avoid a cycle.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, List, Mapping, Optional, Tuple

from fluid.permissions.edit_guard import edit_stays_in_project
from fluid.permissions.modes import ACCEPT_EDITS_TOOLS as _FLUID_ACCEPT_EDITS_TOOLS

from app.core.google_workspace.tools import CAPABILITY_TOOLS as _GOOGLE_TOOLS
from app.core.google_workspace.tools import MODEL_TOOLS as _GOOGLE_MODEL_TOOLS
from app.core.google_workspace.tools import STATUS_TOOL as _GOOGLE_STATUS_TOOL

_GOOGLE_CONVERSATION_TOOLS = (*_GOOGLE_MODEL_TOOLS, _GOOGLE_STATUS_TOOL)
from app.core.tool_access import (
    DENY_ALL,
    ToolAccess,
    intersect_tool_surfaces,
    matches_any,
    resolve_tool_access,
    with_job_lookup,
)

# The three sidepanel surfaces. Order is the switcher's order.
SESSION_MODES: Tuple[str, ...] = ("code", "chat", "voice")

DEFAULT_SESSION_MODE = "code"

# The whole tool surface a chat session may reach: general web lookup, plus a
# reader for the files the user attached to the chat itself. ``Read`` is on the
# list because the composer keeps its attach button and an attachment reaches
# the model as an ``@<fullPath>`` text reference — without a reader the model
# can see the filename and nothing else. Memory tools can change only the
# authenticated owner's bounded fact store. Resource tools below enforce
# explicit grants inside their handlers; no worker shell is exposed.
# ``Read`` is fenced to the uploads directory by
# ``chat_mode_read_permitted`` (the name half of the ceiling is this list; the
# path half is that function).
CHAT_MODE_MEMORY_TOOLS: List[str] = [
    "Remember", "Recall", "Forget",
    "mcp__builtins__Remember", "mcp__builtins__Recall", "mcp__builtins__Forget",
]
CHAT_MODE_RESOURCE_TOOLS: List[str] = [
    f"mcp__chat-access__{name}" for name in (
        "RequestChatAccess", "ChatResources", "ChatListFiles", "ChatReadFile", "ChatWriteFile", "ChatRunCommand",
        "ChatHttpRequest", "ChatCopySecret",
    )
]
# The question card. It only asks the owner and reaches no file, shell or
# network, so a chat may use it like any other lane. Fluid's name; the
# delegated leg's surface expansion adds the CLI's AskUserQuestion. Without it
# a chat agent whose picker shows the question tool enabled could not call it,
# and the model rightly answered "AskUser isn't available".
CHAT_MODE_QUESTION_TOOLS: List[str] = ["AskUser"]
CHAT_MODE_BASIC_TOOL_SURFACE: List[str] = [
    "WebSearch", "WebFetch", "Read", "mcp__attachments__Read",
    # App-session intent only: the host stores it transactionally, without
    # project/file access or execution. Agent-specific allow/deny still applies.
    "Plan",
    # Shows a page in the chat; a file only through this lane's own reader.
    "ShowPage", "mcp__builtins__ShowPage",
    # Native generation and unified generation store only session-owned
    # artifacts in chat mode, never local paths.
    "GenerateNativeImage", "GenerateNativeVideo",
    *[f"mcp__ai-tools__{name}" for name in ("generateImage", "generateVideo", "generateAudio", "textTo3D", "searchModels", "getGeneration")],
    *CHAT_MODE_QUESTION_TOOLS, *CHAT_MODE_MEMORY_TOOLS, *CHAT_MODE_RESOURCE_TOOLS,
    # Loads a deferred tool's schema (app-config, ai-tools and the rarely used
    # tools stay out of the prompt). It reads the session's own filtered view:
    # a tool outside this ceiling is neither found nor loaded. The delegated
    # chat lane still bans the CLI's copy (``_delegated_disallowed``).
    "ToolSearch",
]

# Owner top-level chats coordinate work without acquiring worker execution.
CHAT_MODE_ORCHESTRATION_TOOLS = [
    "ListSessions", "SessionView", "SessionSearch", "StartSession", "MessageSession",
    "SettleSession", "UnsettleSession", "ArchiveSession", "HandOffSession",
    "ListAgents", "Task", "TaskGet", "TaskList", "TaskOutput", "TaskStop", "SendMessage",
]
CHAT_MODE_APP_TOOLS = [
    "GetAppLogs", "GetAppErrors", "DeployStatus", "GetUsage", "UseUsageReset", "NotifyDevices",
    "ScheduleWakeup", "CronCreate", "CronList", "CronDelete", "WorkingRecord",
]
CHAT_MODE_TOOL_SURFACE: List[str] = [
    *CHAT_MODE_BASIC_TOOL_SURFACE,
    "Glob",
    "Grep",
    "mcp__attachments__Glob",
    "mcp__attachments__Grep",
    "mcp__app-config__*",
    *CHAT_MODE_ORCHESTRATION_TOOLS,
    *CHAT_MODE_APP_TOOLS,
    "CreateWatch",
    "ListWatches",
    "PauseWatch",
    "StopWatch",
    *(
        f"mcp__builtins__{name}"
        for name in ("CreateWatch", "ListWatches", "PauseWatch", "StopWatch")
    ),
    *(f"mcp__builtins__{name}" for name in [*CHAT_MODE_ORCHESTRATION_TOOLS, *CHAT_MODE_APP_TOOLS]),
    # Google's read/draft tools and the sign-in status: registered only in the
    # owner agent's conversation (google_workspace.tools.conversation_tools),
    # so other chats have nothing under these names to reach.
    *_GOOGLE_CONVERSATION_TOOLS,
    *(f"mcp__builtins__{name}" for name in _GOOGLE_CONVERSATION_TOOLS),
]

# Where the chat lane's attachments land, under the workspace root. ONE shared
# directory rather than one per session: a brand-new chat has no session id at
# the moment the file is uploaded, so there is nothing to key a per-session
# folder on. Files therefore stay readable across chats, which is the same
# guarantee the project lane's ``uploads/`` folder already gives.
CHAT_UPLOADS_DIRNAME = "chat-uploads"

# Where the owner's own no-project chats (and their projectless subagents) run,
# under the workspace root (#641, owner decision). Not the uploads folder: that
# stays the uploads folder and the restricted lane's cwd. The chats read
# chat-uploads as an extra directory (``query_options``), and the folder can
# never be registered as a project (``app.api.projects``).
OWNER_CHAT_DIRNAME = "no-project"

# Tools whose reads the path half of the ceiling has to gate. Only ``Read`` is
# on ``CHAT_MODE_TOOL_SURFACE``, so in practice nothing else can reach the
# callback anyway; the set exists so the gate is keyed on a name it recognises
# rather than on "everything that is not a web tool". Public because the fluid
# rule pair (``harness_adapter._chat_mode_rules``) and the permission callback
# in ``query_engine`` have to name the same tools this predicate gates.
CHAT_MODE_READ_TOOLS = frozenset({"Read", "mcp__attachments__Read"})

# Names a chat session must be denied OUTRIGHT rather than merely left off the
# allow list. fluid's code mode exempts its own four surface tools from the CE12
# allowlist (``NativeLoop._tool_permitted`` short-circuits on
# ``source == CODE_MODE_SOURCE``), so an allow list of web tools does not remove
# ``run_python`` — only a deny does. Without this a chat session on a native leg
# would be handed a Python kernel, which is a strictly larger surface than the
# lane it was sold as. The primary fix is that the adapter does not BUILD a code
# mode session for this lane at all; this list is the belt for that braces, and
# it deliberately leaves the three read-only surface tools alone so a
# mis-wired build degrades visibly instead of granting a kernel silently.
CHAT_MODE_DENIED_TOOLS: List[str] = ["run_python", "save_skill", "delete_skill", "save_plugin"]

# ``Read``'s own parameter is ``file_path`` (fluid's read tool schema). The
# aliases are read defensively — a relayed or re-serialized tool call that spelt
# it differently must not slip past the fence by presenting a key this function
# does not know to look at.
_CHAT_MODE_READ_PATH_KEYS: Tuple[str, ...] = ("file_path", "filePath", "path")


def normalize_session_mode(value: Any) -> str:
    """Coerce anything into one of ``SESSION_MODES``.

    NULL, blank and unrecognized values all resolve to ``'code'`` — an unknown
    string must never reach a client or a tool-surface decision, and the safe
    reading of "I don't know what this is" is the mode every pre-existing row
    is in.
    """
    if not isinstance(value, str):
        return DEFAULT_SESSION_MODE
    text = value.strip().lower()
    if text in SESSION_MODES:
        return text
    return DEFAULT_SESSION_MODE


def session_mode_of(session_row: Optional[Mapping[str, Any]]) -> str:
    """The mode of a raw ``sessions`` row dict; ``'code'`` when there is no row.

    A missing row is treated as a code session because that is what every
    non-session spawn (override/project-only builds, tests) has always been.
    """
    if not session_row:
        return DEFAULT_SESSION_MODE
    return normalize_session_mode(session_row.get("mode"))


#: Session ids the watch manager gives the no-project chat a matching
#: ``investigate`` watch runs in (``watch-<event id>``). Nobody is watching
#: those turns, so they keep the chat ceiling (#641).
WATCH_SESSION_PREFIX = "watch-"
#: Session ids a ``work`` duty's background run gets (``work_session_id``).
WORK_SESSION_PREFIX = WATCH_SESSION_PREFIX + "work-"

_NOT_TOP_LEVEL_OWNER_KEYS: Tuple[str, ...] = (
    "api_user_id", "is_worker", "parent_session_id", "automation_id", "hidden",
)


def _has_project(row: Mapping[str, Any]) -> bool:
    return bool(row.get("project_id") or row.get("project_v2_id"))


# ── Who sent a turn (#641) ───────────────────────────────────────────────────
#
# The lane of the owner's no-project chat follows the caller the server
# authenticated, never the stored principal alone: a chat the owner's UI
# created over REST has no principal record, and neither does one the preview
# cookie continues. ``turn_manager`` stamps every human turn (``user`` and
# ``queue``) with its caller under :data:`CALLER_KEY` in the turn's overrides,
# from the principal the socket or request authenticated. A turn nobody
# stamped (a wake, a background completion) runs as the latest stamped turn
# of its chat did. Only :data:`CALLER_AUTHENTICATED` can lift the ceiling; a
# missing caller on a human turn is :data:`CALLER_UNKNOWN`, which keeps it.
CALLER_KEY = "_caller"
CALLER_AUTHENTICATED = "authenticated"
CALLER_PREVIEW = "preview"
CALLER_UNKNOWN = "unknown"
CALLERS: frozenset[str] = frozenset({CALLER_AUTHENTICATED, CALLER_PREVIEW, CALLER_UNKNOWN})


def caller_of(principal: Optional[Mapping[str, Any]]) -> str:
    """The :data:`CALLER_KEY` value for a turn sent by ``principal``.

    The agent browser's preview cookie is :data:`CALLER_PREVIEW`, and so is any
    credential sent with one; no principal is :data:`CALLER_UNKNOWN`; any other
    authenticated principal is :data:`CALLER_AUTHENTICATED` (the owner checks
    that follow still decide whether its chat is the owner's).
    """
    from app.core.mobile_tool_identity import PREVIEW_LIMITED_KEY, PREVIEW_PRINCIPAL_ID

    if not principal:
        return CALLER_UNKNOWN
    if principal.get(PREVIEW_LIMITED_KEY):
        return CALLER_PREVIEW
    if principal.get("kind") == "admin" and principal.get("principal_id") == PREVIEW_PRINCIPAL_ID:
        return CALLER_PREVIEW
    return CALLER_AUTHENTICATED


#: Principal kinds the host authenticates as the owner: the owner's login or
#: the local listener (``admin``) and the owner's paired devices (``paired``,
#: the phone app). An API key (``api_user``) is someone the owner let in.
_OWNER_KINDS = frozenset({"admin", "paired"})


def person_entry(principal: Optional[Mapping[str, Any]]) -> Any:
    """Whether the owner entered what ``principal`` sent: the ONE decision.

    Every admission point of a person's own input (the chat socket's send,
    queue and steer and its HTTP transport, the socket's question-card answer,
    a worktree or branch chat's opening prompt) passes this value as
    ``person_entered``; none states its own. ``True`` only for a sender the
    host authenticated as the owner (:data:`CALLER_AUTHENTICATED` and not an
    API key). The agent browser's preview link is ``turns.ENTRY_PREVIEW`` (it
    names the refusal, never a pass); an API key and no principal are
    ``False``.
    """
    from app.db.turns import ENTRY_PREVIEW

    caller = caller_of(principal)
    if caller == CALLER_PREVIEW:
        return ENTRY_PREVIEW
    return caller == CALLER_AUTHENTICATED and (principal or {}).get("kind") in _OWNER_KINDS


def composer_owner(principal: Optional[Mapping[str, Any]]) -> bool:
    """Whether ``principal`` holds the install owner's authority, live.

    :func:`person_entry` is True for every paired device; this is the narrower
    rule ``require_admin`` applies: the owner's login or local listener, or a
    paired device whose account owns this install (``account_owner_admin``,
    re-derived from the device's own credential, never from a payload).
    Blocking.
    """
    if person_entry(principal) is not True:
        return False
    if principal.get("kind") == "admin":
        return True
    credential = principal.get("credential_hash")
    if principal.get("kind") != "paired" or not credential:
        return False
    from app.db import database

    try:
        client = database.get_paired_client_by_session_hash(credential)
    except Exception:  # noqa: BLE001 — a failed check grants nothing
        return False
    return bool(client) and client.get("id") == principal.get("principal_id") \
        and client.get("account_owner_admin") is True


def turn_caller(overrides: Optional[Mapping[str, Any]]) -> Optional[str]:
    """The stamped caller of a turn's ``overrides``, or None when unstamped."""
    value = (overrides or {}).get(CALLER_KEY) if isinstance(overrides, Mapping) else None
    return value if isinstance(value, str) and value else None


def _chat_caller(session_id: str, caller: Optional[str]) -> Optional[str]:
    """``caller`` when the turn being built carries one, else the chat's latest
    stamped turn's (None for a chat with none, e.g. one from before #641)."""
    if caller is not None or not session_id:
        return caller
    from app.db import turns as turns_db

    return turns_db.latest_caller(session_id)


def owner_workspace_chat(
    row: Optional[Mapping[str, Any]], *, caller: Optional[str] = None,
) -> bool:
    """True for the owner's own no-project chat, which runs as a normal session (#641).

    Such a chat gets a project chat's whole tool surface, governed by its
    permission mode, in :func:`owner_chat_cwd`. Everything else without a
    project keeps the chat ceiling: API-key and non-owner chats, chats the
    agent browser's preview cookie sends (``mobile_tool_identity``'s preview
    principal), watch investigations (:data:`WATCH_SESSION_PREFIX`),
    automations, workers and hidden rows.

    ``caller`` is the stamped caller of the turn being built (:func:`turn_caller`);
    without one, the chat's latest stamped turn decides. Any caller but
    :data:`CALLER_AUTHENTICATED` keeps the ceiling, so a turn the preview cookie
    sent, or a human turn no caller was recorded for, never gets the shell.
    Blocking (reads the principal and the turns).
    """
    if not row or _has_project(row) or session_mode_of(row) not in ("chat", "code"):
        return False
    # A chat-lane fork names its parent too, yet it is the owner's own chat:
    # workers, the other rows naming one, are marked ``is_worker``. A legacy
    # fork stored without a lane keeps the folder its transcript resumes in.
    fork = row.get("mode") == "chat"
    if any(row.get(key) for key in _NOT_TOP_LEVEL_OWNER_KEYS if not (fork and key == "parent_session_id")):
        return False
    session_id = str(row.get("id") or "")
    if session_id.startswith(WATCH_SESSION_PREFIX):
        return False
    try:
        stamped = _chat_caller(session_id, caller)
    except Exception:  # noqa: BLE001 — an unreadable caller grants nothing
        return False
    if stamped is not None and stamped != CALLER_AUTHENTICATED:
        return False
    from app.core.mobile_tool_identity import PREVIEW_PRINCIPAL_ID
    from app.core import session_orchestration
    from app.core.session_orchestration import is_owner_session

    try:
        # The same read ``is_owner_session`` makes, done once for both checks.
        principal = session_orchestration._principal(session_id) if session_id else None
    except Exception:  # noqa: BLE001 — an unreadable principal grants nothing
        return False
    if principal and principal.get("principal_id") == PREVIEW_PRINCIPAL_ID:
        return False
    # Only the tool surface looks past a fork's parent: orchestration authority
    # (``is_owner_session`` on the row itself) still refuses it.
    return is_owner_session({**row, "parent_session_id": None}, principal=principal)


def owner_chat_cwd() -> Path:
    """The working directory of an owner no-project chat, created if missing.

    ``<workspace>/no-project`` (:data:`OWNER_CHAT_DIRNAME`, owner decision,
    #641). The shell and file tools reach the rest of the machine as a project
    chat's do. The delegated CLI auto-approves reads only inside its cwd and
    added directories (this folder and chat-uploads), so Ask still prompts
    before reading other projects. Subagents started without ``project=`` run
    here too.
    """
    target = owner_chat_dir()
    target.mkdir(parents=True, exist_ok=True)
    return target


def owner_chat_dir() -> Path:
    """Absolute, resolved path of :data:`OWNER_CHAT_DIRNAME` (not created).

    Resolved like :func:`chat_uploads_dir`: the workspace root is resolved and
    the name joined after, so replacing the folder with a link cannot redefine
    the root.
    """
    from app.core.config import settings

    return settings.effective_workspace_dir.resolve() / OWNER_CHAT_DIRNAME


def runs_in_owner_chat_folder(
    row: Optional[Mapping[str, Any]], *, caller: Optional[str] = None,
) -> bool:
    """Whether a session runs in :func:`owner_chat_cwd`: the owner's no-project
    chat itself, or a Task worker it started without a project (workers share
    the folder, as a non-Git project's share its main folder). A worker row
    names its root chat as ``parent_session_id``. ``caller``: as for
    :func:`owner_workspace_chat`. Blocking.
    """
    if not row or _has_project(row):
        return False
    if owner_workspace_chat(row, caller=caller):
        return True
    parent_id = row.get("parent_session_id")
    if not parent_id or not row.get("is_worker") or session_mode_of(row) == "chat":
        return False
    from app.db import database

    try:
        parent = database.get_session(str(parent_id))
    except Exception:  # noqa: BLE001 — an unreadable parent keeps the default cwd
        return False
    return owner_workspace_chat(parent)


def runtime_session_mode(
    row: Optional[Mapping[str, Any]], *, caller: Optional[str] = None,
) -> str:
    """The lane a session's tools are built for, which may differ from its stored mode.

    * The owner's own no-project chat (:func:`owner_workspace_chat`) runs as
      ``code``, whether it is stored as ``chat`` or as a legacy NULL row (#641).
    * Any other projectless owner-labelled legacy row is confined to ``chat``,
      including rows arriving from old peers (#553). Storage migration
      supplies the stored mode to clients (and the attach-project affordance).
    * API, delegated, automation and hidden rows retain their existing policy.

    It grants no owner authority: orchestration still checks the authenticated
    principal. ``caller``: as for :func:`owner_workspace_chat`.
    """
    mode = session_mode_of(row)
    if not row or mode == "voice" or _has_project(row):
        return mode
    if mode == "chat":
        return "code" if owner_workspace_chat(row, caller=caller) else "chat"
    if any(row.get(key) for key in _NOT_TOP_LEVEL_OWNER_KEYS):
        return mode
    if owner_workspace_chat(row, caller=caller):
        return "code"
    from app.core.session_orchestration import is_owner_session

    return "chat" if is_owner_session(row) else mode


def storage_session_mode(mode: Any) -> Optional[str]:
    """The value to write to ``sessions.mode`` for ``mode``.

    ``'code'`` stores NULL so a new code session is byte-identical to every row
    that predates this feature — nothing downstream has to learn a second
    spelling for "ordinary session".
    """
    normalized = normalize_session_mode(mode)
    if normalized == DEFAULT_SESSION_MODE:
        return None
    return normalized


def permission_mode_for_session_mode(permission_mode: Any, mode: Any) -> Any:
    """Normalize the retired ``plan`` mode, which runs as Ask everywhere.

    Every session, with or without a project, runs in the mode it was given
    (#641: the owner's no-project chat is a normal session, Accept Edits
    included). On a chat that keeps the ceiling, Bypass, Auto and Accept
    Edits only stop prompts: the tool ceiling (allow list, deny rules, the
    delegated leg's PreToolUse policy) and the handle-confined reader still
    apply, and Accept Edits has no edit tool there to approve. ``mode`` is kept
    so existing callers need no change.
    """
    # Old saved sessions and clients may still send the retired mode.
    if permission_mode == "plan":
        return "default"
    return permission_mode


# The one tool every mode short of Bypass puts to a person: the computer-use
# access request (see ``app.mcp.computer_use.access``).
COMPUTER_USE_REQUEST_ACCESS = "mcp__computer-use__request_access"

# The tools Accept Edits approves on its own, on every leg: fluid's
# ``ACCEPT_EDITS_TOOLS`` (Edit, Write, MultiEdit, NotebookEdit — the file-edit
# tools, which is what the mode means in Claude Code). The app adds no name of
# its own: none of its in-proc MCP tools (``mcp__builtins__*``, vault,
# computer-use) edits a workspace file, and code mode's ``run_python`` is a
# kernel, not an edit, so it asks like ``Bash`` does. Re-exported here so the
# approver, the no-approver paths and the tests read the one table.
ACCEPT_EDITS_TOOLS: frozenset[str] = _FLUID_ACCEPT_EDITS_TOOLS


# Shows a page in the chat and changes nothing: no mode asks about it. Its
# handler refuses any file the chat could not read without a prompt
# (``app.core.show_page``). The engines grant it as a ``safe`` tool; this covers
# Antigravity, which asks the host about every tool outside Bypass.
DISPLAY_TOOLS: frozenset[str] = frozenset({"mcp__builtins__ShowPage"})


def effective_permission_mode(permission_mode: Any, *, delegated: bool) -> Any:
    """The permission mode a session actually runs in on its leg.

    Only the delegated Claude CLI implements the classifier-backed ``auto``
    mode, so a legacy ``auto`` selection runs as Ask (``default``) on every
    other provider. The engine (``HarnessAdapter.connect`` /
    ``set_permission_mode``) and the app's approver (``query_engine``'s
    ``can_use_tool``) both read the mode through this, so the prompt a person
    sees follows the policy the engine applies. Anything else is returned as-is.
    """
    if permission_mode == "auto" and not delegated:
        return "default"
    return permission_mode


#: Permission modes from the strictest to the most permissive, the order
#: :func:`mode_approves_without_prompt` implies: Ask approves nothing on its
#: own, Accept Edits only the edit tools, the classifier mode ``auto`` all but
#: the computer-use request, Bypass everything.
PERMISSION_MODE_STRICTNESS: tuple[str, ...] = (
    "default", "acceptEdits", "auto", "bypassPermissions",
)


def strictest_permission_mode(*modes: Any) -> str:
    """The strictest of ``modes``, for a ceiling that may only lower a mode.

    ``None`` and ``""`` mean "no limit from this side" and are skipped. The
    retired ``plan`` and any unknown value count as ``default`` (fail closed).
    With nothing to compare the answer is ``default``.
    """
    ranks = []
    for mode in modes:
        if mode in (None, ""):
            continue
        ranks.append(PERMISSION_MODE_STRICTNESS.index(mode)
                     if mode in PERMISSION_MODE_STRICTNESS else 0)
    return PERMISSION_MODE_STRICTNESS[min(ranks)] if ranks else "default"


def permission_ceiling(overrides: Optional[Mapping[str, Any]],
                       session: Optional[Mapping[str, Any]]) -> Optional[str]:
    """The ceiling that caps a turn's mode, or ``None`` when nothing limits it.

    The strictest of the ceiling the turn carries (a dispatch or connector
    limit copied with its context) and the session's durable
    ``permission_ceiling`` (a delegated worker's dispatch mode, fixed when it
    was created). A worker with neither predates the durable ceiling: its
    turn's own permission override is a limit, never a grant, else Ask.
    """
    overrides = overrides or {}
    session = session or {}
    limits = [overrides.get("_permission_ceiling"), session.get("permission_ceiling")]
    if any(limits):
        return strictest_permission_mode(*limits)
    if session.get("is_worker"):
        return overrides.get("permission_mode") or "default"
    return None


def turn_permission_mode(overrides: Optional[Mapping[str, Any]], session: Optional[Mapping[str, Any]],
                         config: Optional[Mapping[str, Any]] = None, *, resume: bool = False) -> str:
    """The permission mode a turn runs in.

    Only an enqueue-time owner choice (``_permission_explicit``, never on a
    resume) grants a turn its own mode, and never more than the CURRENT
    binding: that send stored its pick as the binding, so a looser pick on a
    still-queued message means the owner has tightened the chat since, and a
    later tightening wins. Every other turn uses the session's CURRENT
    binding. A NULL binding (a chat created without a pick, an assistant
    home, a row older than bindings) means the session's agent profile
    ``config`` decides, as it did before turn provenance. A missing
    session row or an unresolvable profile (``config`` None) fails closed to
    Ask. :func:`permission_ceiling` caps every outcome.
    """
    overrides = overrides or {}
    if not session:
        return "default"
    current = session.get("permission_mode")
    explicit = overrides.get("_permission_explicit") is True and not resume
    if explicit and overrides.get("permission_mode"):
        mode = overrides["permission_mode"]
        if current:
            mode = strictest_permission_mode(mode, current)
    elif current:
        mode = current
    elif config is not None:
        mode = config.get("permission_mode") or "default"
    else:
        mode = "default"
    ceiling = permission_ceiling(overrides, session)
    if ceiling:
        mode = strictest_permission_mode(mode, ceiling)
    return permission_mode_for_session_mode(mode, session.get("mode"))


def session_edit_roots(session_id: Any, cwd: Any, add_dirs: Any = None):
    """The folders outside its working folder a session may edit under Accept
    Edits, as a callable for ``mode_approves_without_prompt``'s
    ``extra_roots``: the folders the session was given (``add_dirs``) and its
    own scratch folder. The scratch folder is the one the host resolves for
    this session id, never one read off the path being edited, so another
    session's scratch is not this session's to edit. Worked out only when an
    edit lands outside the working folder; a lookup that fails adds nothing,
    and the edit asks."""
    def roots() -> list:
        folders = list(add_dirs or ())
        try:
            from app.core.harness_state import session_scratch_dir

            scratch = session_scratch_dir(session_id, cwd)
        except Exception:  # noqa: BLE001 - no scratch folder known: ask
            scratch = None
        if scratch:
            folders.append(scratch)
        return folders

    return roots


def mode_approves_without_prompt(
    permission_mode: Any,
    tool_name: str,
    tool_input: Any = None,
    *,
    cwd: Optional[str] = None,
    extra_roots: Any = None,
) -> bool:
    """Whether a session in ``permission_mode`` approves this call on its own.

    The rule for a call the runtime asked about: Ask (``default``, the retired
    ``plan``, or no mode) puts it to a person; Bypass approves everything;
    Accept Edits approves the edit-class tools (:data:`ACCEPT_EDITS_TOOLS`)
    for the project's own files and puts everything else — a shell command, a
    Python cell, a web fetch, screen control — to a person exactly as Ask
    does; the delegated CLI's classifier mode ``auto`` approves everything
    except the computer-use access request.

    "The project's own files" is fluid's answer
    (:func:`fluid.permissions.edit_guard.edit_stays_in_project`), from the
    call's ``tool_input``, the session's working folder ``cwd`` and the
    ``extra_roots`` the session may also write (:func:`session_edit_roots`:
    its ``add_dirs`` and its own scratch folder). An edit
    outside them, or to a file that configures a tool, starts programs or
    holds credentials, is not approved by the mode: ``~/.bashrc``,
    ``.git/hooks/pre-commit``, ``.claude/settings.json``. A caller that does
    not pass the input or the folder gets no approval for an edit, so a new
    call site cannot bring the name-only rule back.

    The interactive approver, the release of pending prompts on a mode change
    and both no-approver paths (``HarnessAdapter.receive_events`` /
    ``_answer_without_approver``) decide through this, so a run with nobody
    watching allows exactly what a watched one would.
    """
    if permission_mode == "bypassPermissions" or tool_name in DISPLAY_TOOLS:
        return True
    if permission_mode in (None, "", "default", "plan"):
        return False
    if permission_mode == "acceptEdits":
        return tool_name in ACCEPT_EDITS_TOOLS and edit_stays_in_project(
            tool_input, cwd, extra_roots
        )
    return tool_name != COMPUTER_USE_REQUEST_ACCESS


#: Claude Code ``decision_reason_type`` values that can carry one of its
#: safety checks (``subcommandResults`` nests them inside a compound command).
SAFETY_CHECK_REASON_TYPES = frozenset({"safetyCheck", "subcommandResults"})


def safety_check_needs_person(reason_type: Any, classifier_approvable: Any) -> bool:
    """Whether the claude CLI asks because of a safety check only a person
    may pass (``classifier_approvable`` false, e.g. a removal whose target is
    a shell variable). The CLI asks for these even in bypassPermissions."""
    return reason_type in SAFETY_CHECK_REASON_TYPES and classifier_approvable is False


def bypass_refuses(permission_mode: Any, reason_type: Any, classifier_approvable: Any) -> bool:
    """Bypass approves every call the CLI asks about except a safety check
    that needs a person: that one is denied at once (owner policy, #105).
    Ask and Accept Edits put it to a person as any other prompt."""
    return (
        permission_mode == "bypassPermissions"
        and safety_check_needs_person(reason_type, classifier_approvable)
    )


def safety_check_denial(reason: Optional[str]) -> str:
    """What the model reads when Bypass refuses a safety-checked call."""
    detail = f" ({reason})" if reason else ""
    return (
        f"Claude Code's safety check needs a person for this command{detail}. "
        "Bypass mode refuses it; rewrite it with literal paths or a safer form."
    )


def narrow_tool_access_for_mode(access: ToolAccess, mode: Any, *, owner_session: bool = False) -> ToolAccess:
    """Compose an agent's own ``ToolAccess`` with the ceiling its mode imposes.

    Only chat mode has a ceiling. Code mode is the full surface by definition,
    and voice sessions DISPATCH worker agents — clipping their
    tools would break the very thing a voice call is for — so both are returned
    untouched.

    For chat, the agent's surface is intersected with ``CHAT_MODE_TOOL_SURFACE``
    (the narrower of two surfaces wins, and ``intersect_tool_surfaces``
    already handles None-means-unrestricted and pattern/exact cross-matching).
    An EMPTY intersection means the agent's own config already denies the web
    tools, and it must not be returned as ``allowed=[]`` — an empty allow list
    reads as *unrestricted* on the runtime legs, which would silently widen the
    surface. It becomes a ``["*"]`` deny instead.
    """
    if normalize_session_mode(mode) != "chat":
        return access

    ceiling = CHAT_MODE_TOOL_SURFACE if owner_session else CHAT_MODE_BASIC_TOOL_SURFACE
    surface = intersect_tool_surfaces(access.allowed, ceiling)
    if not surface:
        return ToolAccess(
            allowed=None, disallowed=[DENY_ALL, *(access.disallowed or [])]
        )
    # The deny list is not merely the allow list's complement here — see
    # ``CHAT_MODE_DENIED_TOOLS`` for the one family the allow list cannot remove.
    blocked = list(access.disallowed or [])
    blocked.extend(name for name in CHAT_MODE_DENIED_TOOLS if name not in blocked)
    return ToolAccess(allowed=surface, disallowed=blocked)


def chat_uploads_dir() -> Path:
    """Absolute, resolved path of the chat lane's upload directory.

    Resolved (not merely joined) because it is one side of a containment
    comparison: if the workspace root reaches the agent through a symlink, an
    unresolved base would never be a prefix of the resolved target and every
    legitimate read would be denied.

    ``settings`` is imported here rather than at module scope to keep this
    module's import graph as light as its docstring promises.
    """
    from app.core.config import settings

    # Never let replacing chat-uploads itself redefine the authorized root.
    return settings.effective_workspace_dir.resolve() / CHAT_UPLOADS_DIRNAME


def ensure_chat_uploads_dir() -> Path:
    """``chat_uploads_dir()``, created on disk if it is not there yet.

    A chat session RUNS in this directory (it is the session cwd — see the
    module docstring on where the read fence is enforced), and a cwd that does
    not exist fails the spawn with an opaque OS error long before anything
    explains why. Creating it here is also what makes the delegated CLI's
    in-working-directory read auto-approval line up with the fence instead of
    silently falling back to some parent.
    """
    target = chat_uploads_dir()
    target.mkdir(parents=True, exist_ok=True)
    return target


def chat_mode_read_glob() -> str:
    """The uploads directory as a recursive path glob, for permission rules.

    fluid's rule matcher normalizes both pattern and value to forward slashes,
    and its ``*`` crosses separators — so one ``.../**`` covers the folder's
    whole subtree. Built from the same resolved path as the fence so the rule
    and ``chat_mode_read_permitted`` can never disagree about where the fence is.
    """
    return f"{chat_uploads_dir().as_posix()}/**"


def chat_mode_read_permitted(tool_name: str, tool_input: Any) -> bool:
    """False when a chat session's file read would escape the uploads directory.

    True for every tool that is not a file read, and for a read whose resolved
    target is inside ``chat_uploads_dir()``. This is the PATH half of the chat
    ceiling; the NAME half is ``CHAT_MODE_TOOL_SURFACE``. Both halves are needed:
    the name half puts ``Read`` on the surface at all, and without this the lane
    would have handed a projectless chat a reader for the whole disk.

    The containment test is deliberately paranoid, because this is the only
    thing standing between "read my attachment" and "read anything on this
    machine":

    * ``resolve()`` first, so ``..`` segments and symlinks are gone before the
      comparison — a symlink planted inside the uploads folder points at its
      target here, not at itself.
    * ``is_relative_to`` on the resolved paths, never a string prefix: a sibling
      directory named ``chat-uploads-evil`` shares the prefix of the uploads
      path and would sail through ``startswith``.
    * A relative path resolves against the WORKSPACE ROOT — the base the
      composer's ``chat-uploads/foo.png`` spelling is written against — and only
      that one, even though a chat session's cwd is now the uploads folder
      itself. Admitting a second base would make this predicate answer "yes" to
      a spelling whose caller meant an escape (``chat-uploads/../secret.env``
      lands back inside the fence when resolved from the uploads folder), and a
      security predicate that has to be read twice to see which base rescued a
      path is one nobody can audit. Nothing is lost by the strictness: a bare
      cwd-relative filename is resolved and admitted by the runtimes themselves
      (fluid's rule matcher normalizes against cwd; the attachment reader
      resolves a relative path against the uploads folder), so such a call
      never reaches this function.
    * Anything unreadable as a path — missing key, blank, non-string, non-dict
      input, an OS that refuses to resolve it — is DENIED. A file read the fence
      cannot evaluate is not a file read it may wave through.
    """
    if tool_name not in CHAT_MODE_READ_TOOLS:
        return True

    raw: Optional[str] = None
    if isinstance(tool_input, Mapping):
        for key in _CHAT_MODE_READ_PATH_KEYS:
            value = tool_input.get(key)
            if isinstance(value, str) and value.strip():
                raw = value.strip()
                break
    if raw is None:
        return False

    try:
        from app.core.config import settings

        uploads = chat_uploads_dir()
        target = Path(raw)
        if not target.is_absolute():
            # Taken from settings rather than from ``uploads.parent`` so a
            # symlinked uploads folder cannot quietly move the base out from
            # under the comparison.
            target = settings.effective_workspace_dir / target
        target = target.resolve()
    except (OSError, ValueError, RuntimeError):
        return False

    # is_relative_to is true for the directory itself as well as its contents,
    # which is the answer we want for both.
    return target.is_relative_to(uploads)

# Background observation has a separate, host-enforced ceiling. Unknown tools
# are denied: risk="safe" is NOT evidence of read-only behavior (notifications,
# schedules, gateways, browser actions and remote commands can mutate).
PROACTIVE_TOOL_SURFACE = ["WebSearch", "WebFetch"]
PROACTIVE_DENIED_TOOLS = [
    "Bash", "Monitor", "Write", "Edit", "NotebookEdit", "Read", "Grep", "Glob",
    "Task", "Agent", "Swarm", "StartSession", "MessageSession", "RemoteTrigger",
    "SettleSession", "UnsettleSession", "ArchiveSession",
    "TaskStop", "Remember", "Forget", "NotifyDevices", "ScheduleWakeup",
    "CronCreate", "CronDelete", "RequestChatAccess", "ChatRunCommand",
    "ChatWriteFile", "ChatHttpRequest", "ChatCopySecret", "GenerateNativeImage", "GenerateNativeVideo", "Skill", "ToolSearch",
    "run_python", "list_tools", "search_tools", "read_tool_docs",
    "save_skill", "delete_skill", "save_plugin",
]


def proactive_tool_denial(
    metadata: dict[str, Any], session_id: str, name: str, tool_input: Any = None
) -> Any:
    """Checked by both CLI PreToolUse and bundled/native registry dispatch.

    Never trust a source's or child's proposed permission mode. Only durable
    owner policy plus matching admission provenance authorizes observation.
    ``tool_input`` is the call's arguments: a work run's ceiling checks file
    paths and Gmail actions in them (``work_run_ceiling``); a work-run call
    whose arguments were not passed is judged as empty and fails closed.
    """
    if metadata is None:
        return None
    # The CLI qualifies our bundled builtin; arbitrary MCP tools never match.
    # Decide by name first: most denials need no database round trip, which
    # matters because the delegated CLI hook calls this synchronously.
    leaf = name.removeprefix("mcp__fluid_bundled__")
    if is_work_run(metadata):
        denial = work_run_denial(metadata, name, tool_input)
        if denial:
            return denial
    else:
        from app.core.watches import tool_surface

        watch_surface = tool_surface(metadata)
        if leaf not in (watch_surface if watch_surface is not None else PROACTIVE_TOOL_SURFACE):
            return "Background assistant observation is read-only; this tool is denied."
    from app.core.owner_services import assert_proactive_allowed
    try:
        assert_proactive_allowed(metadata, session_id)
    except (ValueError, PermissionError) as exc:
        return str(exc)
    except Exception:
        # The delegated harness treats a generic policy exception as "no
        # opinion" and falls back to the CLI's permission mode. This ceiling
        # is mandatory, so outages/malformed durable state must be an explicit
        # deny even under bypass, not an exception that can fail open.
        import logging
        logging.getLogger(__name__).exception("Proactive authorization recheck failed")
        return "Background assistant authorization is unavailable; this tool is denied."
    return None


def narrow_tool_access_for_proactive(access: Any, metadata: dict[str, Any]) -> Any:
    if metadata is None:
        return access
    from app.core.watches import tool_surface

    watch_surface = tool_surface(metadata)
    surface = intersect_tool_surfaces(
        access.allowed, watch_surface if watch_surface is not None else PROACTIVE_TOOL_SURFACE
    )
    return ToolAccess(
        allowed=surface or None,
        disallowed=[*(access.disallowed or []), *proactive_denied_tools(metadata),
                    *([] if surface else [DENY_ALL])],
    )


def lane_tool_access(config: Optional[Mapping[str, Any]], session_mode: Any, *,
                     owner_session: bool = False, proactive: Any = None,
                     session_id: Optional[str] = None) -> ToolAccess:
    """An agent's own tool lists under its session's lane: what every turn starts from.

    ``build_options_from_profile`` and the permission callback both read this.
    A work turn gets its own lane (:func:`work_lane_tool_access`) instead of
    its session's.
    """
    if is_work_run(proactive):
        return work_lane_tool_access(config, proactive, session_id)
    access = narrow_tool_access_for_mode(resolve_tool_access(config), session_mode, owner_session=owner_session)
    return narrow_tool_access_for_proactive(access, proactive)


def work_lane(proactive: Any, session_id: Optional[str]) -> bool:
    """Whether a turn runs in the work lane: its provenance is a work run's AND
    it holds against the durable rows for ``session_id`` right now
    (``watches.assert_allowed``: the dedicated session on the work route, the
    watch active with these capabilities, the event admitted or running).

    Never the session id or the session's mode alone. False for any other
    turn; a work turn that fails validation is not in the lane and callers
    give it nothing (``work_lane_tool_access``, the options builder raises).
    """
    if not is_work_run(proactive) or not session_id:
        return False
    from app.core.owner_services import assert_proactive_allowed

    try:
        assert_proactive_allowed(proactive, session_id)
    except Exception:  # noqa: BLE001 — anything unvouched-for is outside the lane
        return False
    return True


def work_lane_tool_access(config: Optional[Mapping[str, Any]], proactive: Any,
                          session_id: Optional[str]) -> ToolAccess:
    """A validated work turn's tool lists: the agent's own, narrowed to exactly
    its duty's ceiling (``work_run_ceiling``), with every background deny.

    The Chat lane's tool and file ceiling is not applied on top: a work
    session sits under the watch prefix (so it is not the owner's no-project
    chat), but its surface is its duty's, which the Chat ceiling would strip
    of Write, Edit and the Gmail pair. A work turn that does not validate
    gets nothing at all, not the Chat surface.
    """
    if not work_lane(proactive, session_id):
        return ToolAccess(allowed=None, disallowed=[DENY_ALL])
    from app.core.watches import tool_surface

    # The agent's lists can only narrow the duty's tools. Each tool is decided
    # once, by the names its picker really lists it under (the catalog's:
    # ``Read`` only by its Harness name, ``gmail_invoke`` only by its App
    # name, ``GetUsage`` by both), and every spelling of it then follows that
    # one answer: removed if a deny entry matches any of its names, kept only
    # if an allow entry does. The run-only pair (the outcome tool,
    # GitHubRead) is the duty's alone to grant, and PrepareAction is every
    # run's: no list removes them. Any other
    # tool no picker lists cannot be named by a list, so a profile with any
    # restriction leaves it out (fails closed).
    from app.core.tool_catalog import picker_names

    profile = resolve_tool_access(config)

    def permitted(leaf: str) -> bool:
        if leaf in WORK_RUN_ONLY_TOOLS or leaf in WORK_ALWAYS_GRANTED:
            return True
        names = picker_names(leaf)
        if not names:
            return not (profile.allowed or profile.disallowed)
        if profile.disallowed and any(matches_any(n, profile.disallowed) for n in names):
            return False
        return not profile.allowed or any(matches_any(n, profile.allowed) for n in names)

    duty = list(tool_surface(proactive) or [])
    surface = [name for name in duty if permitted(_work_tool_leaf(name))]
    blocked = proactive_denied_tools(proactive)
    blocked.extend(name for name in CHAT_MODE_DENIED_TOOLS if name not in blocked)
    if not surface:
        blocked.append(DENY_ALL)
    return ToolAccess(allowed=surface or None, disallowed=blocked)


def turn_tool_surface(allowed: Optional[List[str]], disallowed: Optional[List[str]],
                      overrides: Optional[Mapping[str, Any]]) -> Tuple[Optional[List[str]], Optional[List[str]]]:
    """``(surface, deny list)`` once a turn's ``tool_allowlist`` and ``tool_denylist`` apply.

    A non-empty ``tool_allowlist`` is a Task-dispatched agent's whole tool
    surface, and the agent's own allow list composes with it as an intersection.
    ``disallowed`` comes back unchanged when nothing adds to it.
    """
    overrides = overrides or {}
    listed = overrides.get("tool_allowlist")
    # An all-blank list degrades to None rather than to an empty allowlist: [] on
    # the engine would mean "no tools at all", which is never what a malformed
    # ``tools:`` line asked for.
    dispatch_surface = ([str(t).strip() for t in listed if str(t).strip()]
                        if isinstance(listed, (list, tuple)) else []) or None
    surface = intersect_tool_surfaces(allowed, with_job_lookup(dispatch_surface))
    if surface == []:
        # An empty intersection is a real answer ("the agent and the dispatch
        # definition have no tool in common"), but an empty list on the engine
        # degrades to unrestricted. Express it as a total deny instead: deny
        # beats allow on both legs.
        surface = None
        if DENY_ALL not in (disallowed or []):
            disallowed = [*(disallowed or []), DENY_ALL]
    # A Task-dispatched file/plugin agent's ``disallowedTools``: deny beats
    # allow on both legs, so appending is enough to enforce it.
    denylist = overrides.get("tool_denylist")
    if isinstance(denylist, (list, tuple)):
        denied = [str(t).strip() for t in denylist if str(t).strip()]
        current = list(disallowed or [])
        disallowed = current + [t for t in denied if t not in current]
    return surface, disallowed


def install_proactive_registry_guard(
    registry: Any, metadata: dict[str, Any], session_id: str
) -> Any:
    """Dispatch is the final fence even under bypass and safe auto-approval.

    No external MCP, arbitrary file reads, delegation or code-mode kernel is
    constructed for these turns. This also gates direct bundled-server calls.
    """
    if metadata is None:
        return registry
    import asyncio
    from fluid.tools.registry import ToolOutcome

    dispatch = registry.dispatch

    async def guarded_dispatch(name, input, ctx=None, **kwargs):
        denial = await asyncio.to_thread(proactive_tool_denial, metadata, session_id, name, input)
        if denial:
            return ToolOutcome(text=denial, is_error=True)
        return await dispatch(name, input, ctx, **kwargs)
    registry.dispatch = guarded_dispatch
    return registry


# ---------------------------------------------------------------------------
# Work runs: the background run of a ``work`` duty
# ---------------------------------------------------------------------------
#
# A work run is a watch run whose provenance says ``action="work"``
# (``app.core.watches.metadata``). Alert and investigate runs keep the
# read-only ceiling above. A work run's ceiling is built from the duty's
# capability list instead, and everything a capability does not grant is
# denied. It is enforced by the same fence as every proactive run: registry
# dispatch on both legs and the delegated CLI's PreToolUse hook, on every
# call, in every permission mode including Bypass. Nothing in a work run asks
# the owner (``harness_adapter``): a call is allowed or it is denied.
#
# In phase 1 a work run never sends, posts or deletes anything outside the
# app. It may read, and it may write only inside its own scratch folder.

#: The tools each capability grants, by canonical name (transport prefixes
#: off, see ``_work_tool_leaf``). The vocabulary is complete: a capability not
#: listed here is refused, and so is every tool none of them grants.
WORK_CAPABILITY_TOOLS: dict[str, Tuple[str, ...]] = {
    # Exact paths only. Glob and Grep stay denied: they open whatever a
    # search root holds, and a symlink or junction there reaches outside.
    "files": ("Read", "Write", "Edit"),
    "web.search": ("WebSearch",),
    "web.fetch": ("WebFetch",),
    "github.read": ("GitHubRead",),
    "sessions.read": ("ListSessions", "SessionView", "SessionSearch"),
    "usage.read": ("GetUsage",),
    # The old Gmail connector pair and Google's own tools: only one family is
    # registered for a run (``google_workspace.backend.mail_backend``).
    "mail.read": ("gmail_actions", "gmail_invoke", *_GOOGLE_TOOLS["mail.read"]),
    "mail.draft": ("gmail_actions", "gmail_invoke", *_GOOGLE_TOOLS["mail.draft"]),
    "calendar.read": _GOOGLE_TOOLS["calendar.read"],
    "drive.read": _GOOGLE_TOOLS["drive.read"],
}
WORK_FILE_TOOLS = frozenset(WORK_CAPABILITY_TOOLS["files"])

#: The one tool every work run has whatever its capabilities: how it reports
#: its outcome to the run engine (``app.core.duty_runs``). It writes only the
#: run's own outcome row in the app's database, never anything outside it.
WORK_OUTCOME_TOOL = "DutyOutcome"
#: The second tool every work run has (#2261 phase 2): it proposes a send,
#: reply, post or delete as a pending action the owner decides on a card
#: (``app.core.action_tools``). It only stores the proposal in the app's
#: database; nothing leaves the app unless the owner approves it.
WORK_PREPARE_TOOL = "PrepareAction"
#: Granted to every work run whatever its capabilities or profile lists.
WORK_ALWAYS_GRANTED = frozenset({WORK_OUTCOME_TOOL, WORK_PREPARE_TOOL})

#: Tools registered only for a work run, so no profile's tool picker can list
#: them: the duty's confirmed capabilities alone govern them, and the outcome
#: tool is always there (``work_lane_tool_access``).
WORK_RUN_ONLY_TOOLS = frozenset({WORK_OUTCOME_TOOL, "GitHubRead"})

#: Gmail is ONE generic tool whose ``action`` argument decides what it does,
#: so sending cannot be blocked by tool name. Each mail capability is an
#: explicit allow list of action ids: a new Gmail action is refused until it
#: is added here. Send, reply, forward, trash, delete, label and modify are in
#: none of them.
WORK_MAIL_ACTIONS: dict[str, frozenset] = {
    "mail.read": frozenset(
        {"search_messages", "list_messages", "read_message", "get_profile", "list_labels"}
    ),
    "mail.draft": frozenset({"create_draft"}),
}

#: Each of these sends text the model chooses to someone else: a fetched URL,
#: a search query (the search provider), a GitHub path or query. Any of them
#: could carry mail, calendar or Drive text out, so a duty with any of those
#: capabilities may not also have one of these. Refused when the duty is
#: created and again here, at the permission check.
WORK_MAIL_EXCLUDES = frozenset({"web.fetch", "web.search", "github.read"})
WORK_DATA_CAPABILITIES = frozenset({"mail.read", "mail.draft", *_GOOGLE_TOOLS})

# Named on the deny list whatever the capabilities, unless one grants it: the
# read-only ceiling's list, every orchestration tool, Cron and watch tools,
# the Vault and chat-resource tools, and the delegated CLI's other file and
# shell spellings. The allow list and the per-call check already refuse
# anything else; this is the visible wall on top.
_WORK_ALWAYS_DENIED: Tuple[str, ...] = (
    *PROACTIVE_DENIED_TOOLS,
    *CHAT_MODE_ORCHESTRATION_TOOLS,
    "CronList", "CreateWatch", "ListWatches", "PauseWatch", "StopWatch",
    "HandOffSession", "WorkingRecord", "InstallPlugin", "AndroidAction",
    "ChatResources", "ChatListFiles", "ChatReadFile", "mcp__chat-access__*",
    "MultiEdit", "NotebookRead", "LS", "LSP", "PowerShell",
    "mcp__attachments__Read", "mcp__attachments__Glob", "mcp__attachments__Grep",
    # Deciding an action is the owner's alone (app.core.action_tools).
    "DecideAction", "mcp__builtins__DecideAction",
)

# Keys a file tool's path can arrive under (fluid and the CLI use
# ``file_path`` and ``path``; the others are read defensively so a respelt
# argument cannot slip past by presenting a key this check does not know).
_WORK_PATH_KEYS: Tuple[str, ...] = ("file_path", "filePath", "path", "notebook_path")
_WORK_DUTY_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


def is_work_run(metadata: Any) -> bool:
    """Whether proactive ``metadata`` is a work run's (not alert/investigate)."""
    from app.core.watches import ACTION_WORK

    return (
        isinstance(metadata, Mapping)
        and metadata.get("kind") == "watch"
        and metadata.get("action") == ACTION_WORK
    )


def work_scratch_dir(duty_id: str) -> Path:
    """The scratch folder of duty ``duty_id``: ``<workspace>/agent/scratch/<id>``.

    The workspace root is resolved, the three folders under it are not: if any
    of them is replaced by a symlink, every resolved target lands outside this
    path and the file check refuses it (the same choice as ``chat_uploads_dir``).
    The run engine creates the folder; this only names it.
    """
    if not isinstance(duty_id, str) or not _WORK_DUTY_ID.fullmatch(duty_id):
        raise ValueError("Invalid duty id for a scratch folder")
    from app.core.config import settings

    return settings.effective_workspace_dir.resolve() / "agent" / "scratch" / duty_id


def prepare_work_scratch(scratch_dir: Any) -> Path:
    """Create a work run's scratch folder and return it, refusing any redirection.

    The folder must be its own resolution, before and after it is created: a
    symlink (or, on Windows, a junction) anywhere under the workspace root,
    ``agent``, ``scratch`` or the duty folder itself, would put the run's
    folder and working directory somewhere the per-call file check then
    refuses. Raises ``ValueError``; nothing is created through a redirected
    parent, and a redirected folder is never used as the working directory.
    """
    if not isinstance(scratch_dir, (str, Path)) or not str(scratch_dir):
        raise ValueError("A work run needs its scratch folder")
    folder = Path(scratch_dir)
    if not folder.is_absolute() or folder.resolve() != folder:
        raise ValueError("The work scratch folder resolves outside its root")
    folder.mkdir(parents=True, exist_ok=True)
    if folder.resolve(strict=True) != folder or not folder.is_dir():
        raise ValueError("The work scratch folder resolves outside its root")
    return folder


def _work_tool_leaf(name: Any) -> str:
    """A tool name without the bundled bridge's and the app server's prefixes.

    ``mcp__fluid_bundled__mcp__builtins__gmail_invoke`` and ``gmail_invoke``
    are one tool. Each prefix comes off at most once, in this order; any
    other ``mcp__<server>__`` name keeps its server and is never granted.
    """
    text = str(name or "")
    text = text.removeprefix("mcp__fluid_bundled__")
    return text.removeprefix("mcp__builtins__")


class WorkRunCeiling:
    """What a work run may call, built from a duty's capabilities and scratch folder.

    ``surface``: the granted tools in every spelling a leg registers them
    under (the allow list). ``denied``: the deny list. ``check(name, input)``:
    the per-call decision, ``None`` to allow or the denial text.
    ``mail_actions``: the Gmail action ids the capabilities allow.
    """

    def __init__(self, capabilities: frozenset, scratch: Path) -> None:
        self.capabilities = capabilities
        self.scratch = scratch
        self.tools = frozenset(
            tool for capability in capabilities for tool in WORK_CAPABILITY_TOOLS[capability]
        ) | WORK_ALWAYS_GRANTED
        self.mail_actions = frozenset().union(
            *(WORK_MAIL_ACTIONS.get(capability, frozenset()) for capability in capabilities)
        )
        self.surface: Tuple[str, ...] = tuple(
            spelling
            for tool in sorted(self.tools)
            for spelling in (tool, f"mcp__builtins__{tool}")
        )
        self.denied: Tuple[str, ...] = tuple(dict.fromkeys(
            name for name in _WORK_ALWAYS_DENIED if name not in self.tools
        ))

    def check(self, name: Any, tool_input: Any) -> Optional[str]:
        leaf = _work_tool_leaf(name)
        if leaf not in self.tools:
            return (
                f"Background work runs may use only the tools their duty's capabilities "
                f"grant; {name} is not one of them."
            )
        if leaf in WORK_FILE_TOOLS:
            return self._file_denial(leaf, tool_input)
        if leaf == "gmail_invoke":
            return self._mail_denial(tool_input)
        if leaf == "GitHubRead":
            from app.core.github_read import problem

            reason = problem(tool_input)
            return f"GitHubRead refused: {reason}" if reason else None
        return None

    def _inside(self, raw: Any) -> bool:
        """Whether ``raw`` names a path inside the scratch folder.

        Absolute only: a relative path resolves against a working directory
        this check cannot see. Surrounding whitespace is refused rather than
        stripped, because the tool would not strip it. ``resolve()`` removes
        ``..`` and follows symlinks before the comparison, and
        ``is_relative_to`` compares whole path parts, so a sibling folder that
        shares the name's prefix is outside.
        """
        if not isinstance(raw, str) or not raw or raw != raw.strip():
            return False
        try:
            path = Path(raw)
            if not path.is_absolute():
                return False
            target = path.resolve()
        except (OSError, ValueError, RuntimeError):
            return False
        return target.is_relative_to(self.scratch)

    def _file_denial(self, leaf: str, tool_input: Any) -> Optional[str]:
        given = (
            [tool_input[key] for key in _WORK_PATH_KEYS if key in tool_input]
            if isinstance(tool_input, Mapping) else []
        )
        if not given or not all(self._inside(raw) for raw in given):
            return (
                f"Background work runs may use {leaf} only on a file inside "
                f"{self.scratch}; pass its absolute path."
            )
        return None

    def _mail_denial(self, tool_input: Any) -> Optional[str]:
        action = tool_input.get("action") if isinstance(tool_input, Mapping) else None
        # Exact ids only: the gateway compares the same string.
        if isinstance(action, str) and action in self.mail_actions:
            return None
        allowed = ", ".join(sorted(self.mail_actions)) or "none"
        return (
            f"Background work runs may not use Gmail action {action!r}. "
            f"Allowed by this duty: {allowed}. Describe anything else in the outcome."
        )


def work_capabilities(capabilities: Any) -> frozenset:
    """The ONE check of a duty's capability list, used when the duty is created
    (``app.core.duty_capabilities.validate``) and again by the ceiling.

    Raises ValueError for an unknown capability, a capability list that is not
    a list of names, or mail, calendar or Drive together with ``web.fetch``,
    ``web.search`` or ``github.read``.
    """
    if not isinstance(capabilities, (list, tuple)) or not all(
        isinstance(capability, str) for capability in capabilities
    ):
        raise ValueError("Duty capabilities must be a list of capability names")
    unknown = sorted(set(capabilities) - set(WORK_CAPABILITY_TOOLS))
    if unknown:
        raise ValueError(
            f"Unknown duty capability: {', '.join(unknown)}."
            f" Use {', '.join(WORK_CAPABILITY_TOOLS)}."
        )
    granted = frozenset(capabilities)
    outward = sorted(granted & WORK_MAIL_EXCLUDES)
    if granted & WORK_DATA_CAPABILITIES and outward:
        raise ValueError(
            "A duty that reads mail, calendar or Drive, or drafts mail, cannot also search the web,"
            f" fetch web pages or read GitHub ({', '.join(outward)}): those send text out and could"
            " carry what it read with them. Split the work into two duties."
        )
    return granted


def work_run_ceiling(capabilities: Any, scratch_dir: Any) -> WorkRunCeiling:
    """THE seam for work runs: a duty's capability list and scratch folder in,
    its allowed tools, deny list and per-call check out.

    Raises ValueError for anything it cannot vouch for: anything
    :func:`work_capabilities` refuses, or a scratch folder that is not an
    absolute path.
    """
    granted = work_capabilities(capabilities)
    if not isinstance(scratch_dir, (str, Path)) or not str(scratch_dir):
        raise ValueError("A work run needs its scratch folder")
    scratch = Path(scratch_dir)
    if not scratch.is_absolute() or ".." in scratch.parts:
        raise ValueError("A work run's scratch folder must be an absolute path")
    return WorkRunCeiling(granted, scratch)


def _ceiling_from(metadata: Mapping[str, Any]) -> WorkRunCeiling:
    return work_run_ceiling(metadata.get("capabilities"), metadata.get("scratch_dir"))


def work_run_denial(metadata: Mapping[str, Any], name: str, tool_input: Any) -> Optional[str]:
    """The name-and-arguments half of a work run's fence (no database read).

    Provenance is rechecked after it by ``proactive_tool_denial``; a forged
    capability list or scratch folder fails that recheck.
    """
    try:
        ceiling = _ceiling_from(metadata)
    except (ValueError, TypeError) as exc:
        return f"Background work run refused: {exc}"
    return ceiling.check(name, tool_input)


def work_tool_surface(metadata: Mapping[str, Any]) -> List[str]:
    """A work run's allow list; empty (deny all) when its ceiling is invalid."""
    try:
        return list(_ceiling_from(metadata).surface)
    except (ValueError, TypeError):
        return []


def proactive_denied_tools(metadata: Any) -> List[str]:
    """The deny list a proactive run adds: the read-only one for alert and
    investigate, the capability-built one for a work run (everything, when
    its ceiling is invalid)."""
    if not is_work_run(metadata):
        return list(PROACTIVE_DENIED_TOOLS)
    try:
        return list(_ceiling_from(metadata).denied)
    except (ValueError, TypeError):
        return [DENY_ALL]


def work_session_id(event_id: str) -> str:
    """The dedicated session the work run of watch event ``event_id`` runs in.

    A work run runs nowhere else (``watches.assert_allowed``): never in the
    duty creator's chat, never through cross-worker delivery. The id sits
    under :data:`WATCH_SESSION_PREFIX`, so the session keeps the chat ceiling,
    and event ids are hex digests, so it never equals an investigation's
    ``watch-<event id>``.
    """
    return WORK_SESSION_PREFIX + str(event_id)


def reserved_work_session_id(session_id: Any) -> bool:
    """Whether ``session_id`` is under :data:`WORK_SESSION_PREFIX`.

    A naming convention only, used by the admission refusals (no client or
    peer may supply such an id). It classifies nothing: a row with such an id
    that arrived any other way (catalog replication, a restore of a peer's
    data) is an ordinary chat. :func:`is_work_session` decides.
    """
    return isinstance(session_id, str) and session_id.startswith(WORK_SESSION_PREFIX)


def is_work_session(session_id: Any) -> bool:
    """Whether ``session_id`` is a dedicated work-run session on this worker.

    Decided by the durable LOCAL marker (``work_sessions``) that only the run
    engine's creation path writes (``create_session(work_session=...)``), in
    the same transaction as the row. Never synced or replicated, and removed
    with its session. The id prefix is required too, but never enough.
    Database errors propagate; callers refuse on them.
    """
    if not reserved_work_session_id(session_id):
        return False
    from app.db.watches import work_session_marker

    return work_session_marker(session_id) is not None


def work_run_for_session(
    session_id: Optional[str], *, active_only: bool = False
) -> Optional[dict[str, Any]]:
    """The work-run provenance on ``session_id``'s newest work turn, or None.

    ``active_only`` counts only turns that have not completed or aborted.
    Database errors propagate; callers refuse on them.
    """
    if not session_id:
        return None
    from app.core.watches import ACTION_WORK
    from app.db.base import get_db

    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT payload, overrides FROM turns WHERE session_id=%s AND ("
            "payload->'_assistant_proactive'->>'action'=%s OR "
            "overrides->'_assistant_proactive'->>'action'=%s"
            ")" + (" AND state NOT IN ('completed','aborted')" if active_only else "")
            + " ORDER BY position DESC LIMIT 1",
            (session_id, ACTION_WORK, ACTION_WORK),
        )
        row = cursor.fetchone()
    if not row:
        return None
    for column in ("payload", "overrides"):
        value = row[column]
        if isinstance(value, str):
            value = json.loads(value)
        meta = (value or {}).get("_assistant_proactive")
        if is_work_run(meta):
            return dict(meta)
    # The row matched on the action but carries no readable provenance.
    return {"kind": "watch", "action": ACTION_WORK}


def work_run_mail_actions(session_id: Optional[str]) -> Optional[frozenset]:
    """The Gmail action ids ``session_id`` may invoke as a work run, or None
    for a session that is not running one (ordinary Gmail access).

    A dedicated work session (:func:`is_work_session`: the local marker, not
    the id) is a work session for good, whatever its turns say, even after
    its watch is deleted. Any other session counts as one only while
    a turn carrying work provenance is still open in it: no route writes such
    a turn there (``watches.assert_allowed`` refuses it), and a stray one must
    not change the chat's Gmail access once it has ended.

    The provenance is revalidated against the durable rows on every call
    (watch status and capabilities, event, worker, session, deadline:
    ``watches.assert_allowed``); stale or unreadable provenance allows no
    action at all, never ordinary access.
    """
    try:
        dedicated = is_work_session(session_id)
    except Exception:  # noqa: BLE001 — an unreadable marker allows nothing
        return frozenset()
    meta = work_run_for_session(session_id, active_only=not dedicated)
    if meta is None:
        return frozenset() if dedicated else None
    from app.core.owner_services import assert_proactive_allowed

    try:
        assert_proactive_allowed(meta, session_id)
        return _ceiling_from(meta).mail_actions
    except Exception:  # noqa: BLE001 — stale or unreadable provenance allows nothing
        return frozenset()

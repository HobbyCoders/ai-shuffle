"""
App Configuration SDK MCP Server — AI-powered configuration via chat.

Exposes AI Shuffle's configuration surfaces (hooks, automations, MCP servers,
profiles, projects, connectors) as SDK MCP tools.  The Claude agent can call these
tools directly in conversation to configure the system on the user's behalf.

Architecture:
  - Tools call the database/service layer in-process (no HTTP round-trip).
  - Only registered for admin sessions with ``app_config_tools`` enabled.
  - Every write tool enforces admin access as a runtime check.
  - Destructive operations (delete) require ``confirm=true``.
  - Secrets are sanitized from all read results.

Tool naming convention: ``mcp__app-config__<toolName>``

Module layout (split for maintainability):
  - config_helpers.py      — constants, result formatting, sanitization
  - config_hooks.py        — hook CRUD tools
  - config_automations.py  — automation CRUD tools
  - config_mcp_servers.py  — MCP server management tools
  - config_profiles.py     — profile CRUD tools
  - config_projects.py     — project listing and registration
  - config_connectors.py   — connector status/toggle tools
  - config_subagents.py    — subagent CRUD tools
"""

import logging
from typing import Any, Callable

from app.mcp.config_automations import _create_automation_tools
from app.mcp.config_connectors import _create_connector_tools
from app.mcp.config_generation import _create_generation_tools
from app.mcp.config_helpers import _tool_result
from app.mcp.config_hooks import _create_hook_tools
from app.mcp.config_mcp_servers import _create_mcp_tools
from app.mcp.config_profiles import _create_profile_tools
from app.mcp.config_projects import _create_project_tools
from app.mcp.config_subagents import _create_subagent_tools
from app.mcp.tool_aliases import APP_CONFIG_MERGES, APP_CONFIG_SERVER

logger = logging.getLogger(__name__)


# ============================================================================
# System Prompt
# ============================================================================

APP_CONFIG_SYSTEM_PROMPT = """
## AI Shuffle configuration
App-config manages projects, hooks, automations, MCP servers, profiles, subagents and connectors. Call config action=capabilities first; list before creating to avoid duplicates. Before writing, tell the user exactly what you will create or change and the key parameters; wait for acknowledgment. Never delete without explicit confirmation of what will be lost. Afterwards confirm and say where to find or change it in the UI.
Hook commands run with the app's permissions: explain each one. Automations run real sessions with real tools and cost: always set max_cost_per_run and max_runs_per_day. Add only MCP servers the user explicitly requests. Never expose webhook secrets, API keys or HMAC tokens; connector secrets go through the Settings UI.
"""


# ============================================================================
# Discovery Tools
# ============================================================================

def _create_discovery_tools() -> list:
    """Create the getConfigCapabilities discovery tool."""
    from app.db import database
    from app.db.async_database import run_sync
    from app.mcp.inproc import tool

    tools = []

    @tool(
        "getConfigCapabilities",
        "Call first for config options and counts.",
        {"type": "object", "properties": {}},
    )
    async def get_capabilities(args: dict) -> dict:
        def _load_stats():
            """The three discovery counts in ONE hop.

            Contiguous, independent reads with nothing between them — folding
            them into a single closure costs one thread hop instead of three
            separate stalls of the event loop, and this tool is the one an
            agent is told to call FIRST in every config turn.
            """
            return (
                database.get_app_hooks(),
                database.get_all_automations(),
                database.get_all_profiles(),
            )

        all_hooks, all_automations, all_profiles = await run_sync(_load_stats)

        return _tool_result({
            "hook_events": [
                {"event": "PreToolUse", "description": "Before a tool executes. Can block (return {\"decision\":\"block\",\"reason\":\"...\"}) or allow. Requires tool_matcher regex."},
                {"event": "PostToolUse", "description": "After a tool completes. For logging/notifications. Requires tool_matcher regex."},
                {"event": "Stop", "description": "When Claude finishes responding. Gets full transcript (120s timeout)."},
                {"event": "SessionStart", "description": "When a new session begins."},
                {"event": "SessionEnd", "description": "When a session ends."},
                {"event": "UserPromptSubmit", "description": "When the user submits a message, before Claude processes it."},
                {"event": "PreCompact", "description": "Before context compaction occurs."},
                {"event": "SubagentStop", "description": "When a subagent finishes."},
                {"event": "Notification", "description": "For notification routing."},
            ],
            "hook_types": [
                {"type": "bash", "description": "Shell command. Receives TOOL_NAME, TOOL_INPUT, SESSION_ID env vars. Must output JSON for Pre/PostToolUse decisions."},
                {"type": "webhook", "description": "HTTP POST with optional HMAC-SHA256 signing."},
                {"type": "message", "description": "Template-based message with {{tool_name}}, {{tool_input}} substitution."},
            ],
            "automation_triggers": [
                {"type": "cron", "description": "Cron expression + timezone (e.g., '0 9 * * 1-5' = weekdays at 9am).", "examples": [
                    "0 9 * * 1-5  (weekdays 9am)",
                    "0 * * * *    (every hour)",
                    "*/15 * * * * (every 15 min)",
                    "0 8 * * 1    (Monday 8am)",
                ]},
                {"type": "interval", "description": "Fixed seconds between runs (minimum 60)."},
                {"type": "webhook", "description": "Triggered by external HTTP POST with HMAC verification."},
            ],
            "mcp_server_types": [
                {"type": "stdio", "description": "Local process via stdin/stdout. Needs command + args."},
                {"type": "sse", "description": "Remote Server-Sent Events. Needs url."},
                {"type": "http", "description": "Remote HTTP API. Needs url."},
            ],
            "mcp_scopes": [
                {"scope": "user", "description": "Global — available to all projects."},
                {"scope": "local", "description": "Project-specific, gitignored."},
                {"scope": "project", "description": "Project-specific, committed to git."},
            ],
            "available_connectors": [
                "telegram", "discord", "slack", "whatsapp", "line",
                "signal", "imessage", "teams", "bluebubbles",
                "spotify", "hue", "home_assistant", "gmail", "plaid",
            ],
            "common_tool_matchers": {
                "Bash": "Matches the Bash/shell tool",
                "Edit": "Matches the file Edit tool",
                "Write": "Matches the file Write tool",
                "Read": "Matches the file Read tool",
                ".*": "Matches any tool (use with caution)",
            },
            "projects": {
                "list_tool": "projects action=list",
                "create_tool": "projects action=create",
                "source": "Folder path on this worker, or a new workspace folder if omitted. No git clone URL.",
                "change_repository_tool": "projects action=change_repository",
                "change_repository": "Point an existing project at another Git repository or a fork on "
                                     "every worker at once; it stays one project.",
            },
            "generation_preferences": {
                "tool": "config action=generation_get / generation_remember / generation_forget",
                "kinds": ["image", "video", "audio", "3d"],
                "job_choices": "Optional job_id pins an existing automation choice.",
            },
            "current_stats": {
                "hooks": len(all_hooks),
                "automations": len(all_automations),
                "profiles": len(all_profiles),
            },
        })

    tools.append(get_capabilities)
    return tools


# ============================================================================
# Server Factory
# ============================================================================

def get_app_config_tool_names() -> list[str]:
    """
    Return the list of MCP tool names for allowed_tools registration.

    Names follow the ``mcp__app-config__<toolName>`` convention: one tool per
    resource, each with an ``action`` argument. The old per-operation names
    (``app.mcp.tool_aliases``) are not listed; they stay callable as hidden
    aliases and every tool list or rule that names one still applies.
    """
    # All tools are always registered — admin check is at runtime inside each tool
    return [f"mcp__{APP_CONFIG_SERVER}__{name}" for name in APP_CONFIG_MERGES]


# What each merged tool says. Each action's required arguments come first,
# optional ones in brackets; the handler names any missing or unexpected one.
_MERGED_DESCRIPTIONS: dict[str, str] = {
    "config": (
        "App configuration overview and generation picks. Actions: capabilities (call "
        "first: options, examples and counts); generation_get [kind]; generation_remember "
        "kind, choice, confirm=true [job_id]; generation_forget kind, confirm=true [job_id]. "
        "Guard commands with a hook (PreToolUse on Bash); schedule work with an automation "
        "(cron, interval or webhook trigger); services are MCP servers; reusable setups are "
        "profiles; folders are projects; Telegram/Discord/Slack are connectors (secrets in "
        "Settings). Generation picks: searchModels IDs only, never guessed; job_id pins an "
        "existing automation's pick; a write needs the user's acknowledgment first; only a "
        "pick with a verified price is saved, and saving approves no spending."
    ),
    "hooks": (
        "Hooks: run a bash command or POST a webhook on an AI Shuffle event. Actions: list "
        "[scope, event]; get hook_id; create name, event, hook_type [command or url, "
        "tool_matcher (required for PreToolUse/PostToolUse), scope, timeout, enabled]; update "
        "hook_id [fields to change, secret, clear_secret]; delete hook_id, confirm=true "
        "(cannot be undone); toggle hook_id, enabled; test hook_id (fires it with sample data)."
    ),
    "automations": (
        "Automations: a prompt run on a cron schedule, an interval or a webhook. Actions: list "
        "[status, enabled_only]; get automation_id (config, budget, recent runs); create name, "
        "trigger_type, prompt, profile_id [cron_expression, cron_timezone or interval_seconds, "
        "budget and run settings]; update automation_id [fields to change; model='' clears the "
        "model]; delete automation_id, confirm=true (removes its run history); toggle "
        "automation_id, enabled; trigger automation_id (run now); runs automation_id [limit]. "
        "Always set budget limits. A new automation is enabled and fires on schedule at once; "
        "pass enabled=false to create it paused."
    ),
    "mcpServers": (
        "MCP server configs in scope user (global), local (project, gitignored) or project "
        "(committed). Actions: list [scope]; add name, server_type [command, args, env for "
        "stdio; url for sse/http; scope, description], active after a session restart; remove "
        "name, scope, confirm=true (cannot be undone); toggle name, enabled (user scope)."
    ),
    "profiles": (
        "Agent profiles. Actions: list; get profile_id; create name [settings]; update "
        "profile_id [fields to change; omitted stay, null clears an agent setting, add/remove "
        "edit the tool lists, prompt_edits edit the prompt]; delete profile_id, confirm=true "
        "(built-in profiles cannot be deleted; their sessions are kept, unlinked)."
    ),
    "subagents": (
        "Subagents. Actions: list; get subagent_id; create name, description, prompt [tools, "
        "model, skills, memory, mcp_servers, provider_models]; update subagent_id [fields to "
        "change; omitted stay, add/remove edit lists, prompt_edits edit the prompt]; delete "
        "subagent_id, confirm=true. provider_models holds Task models keyed by caller provider "
        "(__native__ Claude, __voice__ voice); model is the legacy fallback."
    ),
    "connectors": (
        "Connectors (Telegram, Discord, Slack and others). Actions: list; status connector_id; "
        "toggle connector_id, active (start or stop)."
    ),
    "projects": (
        "This worker's projects. Actions: list (ID, name, folder); create name [id, path, "
        "description] registers a folder, creating it if needed (list first; no Git cloning); "
        "change_repository project, remote_url [keep_upstream for a fork] points a project at "
        "another repository on every worker at once (never clone a second copy or add a "
        "project for this)."
    ),
}

# Property descriptions the merged schemas say once, shorter than the
# per-operation schemas repeated them. "" drops a description the name says.
_PROPERTY_DESCRIPTIONS: dict[str, dict[str, str]] = {
    "hooks": {
        "hook_id": "",
        "confirm": "true only after the user confirmed the deletion.",
        "enabled": "",
        "scope": "app (global) or project (current project); list also takes all.",
        "timeout": "Seconds (default 30, max 300).",
    },
    "automations": {
        "automation_id": "",
        "confirm": "true only after the user confirmed the deletion.",
        "enabled": "Active now (default true on create).",
        "profile_id": "Profile to run with (profiles action=list).",
    },
    "mcpServers": {
        "confirm": "true only after the user confirmed the removal.",
        "scope": "user, local or project; list also takes all (default).",
    },
    "profiles": {
        "profile_id": "",
        "confirm": "true only after the user confirmed the deletion.",
    },
    "subagents": {
        "subagent_id": "",
        "confirm": "true only after the user confirmed the deletion.",
    },
    "connectors": {"connector_id": ""},
    "projects": {"project": "Project ID or name (from action=list)."},
}


def _merged_tools(per_operation: list) -> list:
    """The app-config surface: one tool per resource (``APP_CONFIG_MERGES``)."""
    from app.mcp.action_tools import ActionSpec, merge_action_tool
    from app.mcp.tool_aliases import replaces_note

    by_name = {getattr(t, "name", ""): t for t in per_operation}
    merged = []
    for tool_name, actions in APP_CONFIG_MERGES.items():
        specs = {}
        for action, old in actions.items():
            old_name, own_action = (old, None) if isinstance(old, str) else old
            if old_name not in by_name:
                continue
            specs[action] = ActionSpec(
                by_name[old_name], {"action": own_action} if own_action else {},
            )
        if specs:
            merged.append(merge_action_tool(
                tool_name,
                _MERGED_DESCRIPTIONS[tool_name] + replaces_note(tool_name),
                specs,
                property_descriptions=_PROPERTY_DESCRIPTIONS.get(tool_name),
            ))
    return merged


def collect_app_config_tools(
    is_admin: bool = False,
    project_id: str | None = None,
    project_dir: str | None = None,
    *, generation_preferences_writable: bool | Callable[[], bool] = False,
) -> list:
    """The ``@tool`` objects of the app-config surface, no server around them.

    One tool per resource (``APP_CONFIG_MERGES``), each running the
    per-operation handlers by ``action``. Shared by
    :func:`create_app_config_server` (chat sessions, wrapped in an SDK MCP
    server, which adds the hidden old names) and the voice bridge, which
    declares the same tools on the OpenAI Realtime sideband and calls their
    handlers in-process. Returns an empty list when the SDK is unavailable —
    the caller degrades, never fails. ``generation_preferences_writable`` may
    be a host callback evaluated on each write, so pooled tool servers follow
    the current turn's context.
    """
    try:
        import app.mcp.inproc  # noqa: F401 — the tool factories need @tool
    except ImportError:
        logger.debug("Fluid tool helpers not available — app-config tools disabled")
        return []

    per_operation: list = []
    per_operation.extend(_create_discovery_tools())
    per_operation.extend(_create_hook_tools(is_admin, project_id))
    per_operation.extend(_create_automation_tools(is_admin, project_id))
    per_operation.extend(_create_mcp_tools(is_admin, project_dir))
    per_operation.extend(_create_profile_tools(is_admin))
    per_operation.extend(_create_project_tools(is_admin))
    per_operation.extend(_create_connector_tools(is_admin))
    per_operation.extend(_create_subagent_tools(is_admin))
    per_operation.extend(_create_generation_tools(is_admin, writable=generation_preferences_writable))
    return _merged_tools(per_operation)


def create_app_config_server(
    is_admin: bool = False,
    project_id: str | None = None,
    project_dir: str | None = None,
    *, generation_preferences_writable: bool | Callable[[], bool] = False,
) -> Any | None:
    """
    Create the app-config SDK MCP server with all configuration tools.

    Args:
        is_admin: Whether the current session is an admin session.
                  Write tools check this at runtime.
        project_id: Current project *identifier* for project-scoped hook and
                  automation queries.
        project_dir: Current project *directory* (filesystem path) for the MCP
                  server tools' LOCAL/PROJECT scope .mcp.json files. This is a
                  path, not an identifier — do not pass project_id here.

    Returns:
        McpSdkServerConfig from create_tool_server(), or None on failure.
    """
    try:
        from app.mcp.inproc import create_tool_server
    except ImportError:
        logger.debug("Fluid tool helpers not available — app-config tools disabled")
        return None

    merged = collect_app_config_tools(
        is_admin, project_id, project_dir,
        generation_preferences_writable=generation_preferences_writable,
    )
    if not merged:
        return None
    from app.mcp.action_tools import legacy_alias_tools
    from app.mcp.tool_aliases import APP_CONFIG_ALIASES

    # The old per-operation names: callable, listed nowhere (discoverable=False).
    all_tools = merged + legacy_alias_tools(merged, list(APP_CONFIG_ALIASES))

    logger.info(
        "Registering %d app-config tool(s) as MCP tools (admin=%s, project=%s)",
        len(merged), is_admin, project_id,
    )

    from app.mcp.sdk_compat import patch_sdk_server
    server = patch_sdk_server(create_tool_server(
        name="app-config",
        version="1.0.0",
        tools=all_tools,
    ), all_tools)
    # Some schemas depend on live state (the subagent model enums follow the
    # Claude Code list), so a pooled chat must rebuild when they change.
    server["schema_signature"] = schema_signature(all_tools)
    return server


def schema_signature(tools: list) -> str:
    """A stable hash of the tools' names and input schemas."""
    import hashlib
    import json

    shapes = sorted((getattr(t, "name", ""), json.dumps(getattr(t, "input_schema", None), sort_keys=True,
                                                         default=str)) for t in tools)
    return hashlib.sha256(json.dumps(shapes).encode()).hexdigest()[:16]

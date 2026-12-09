"""Old tool names that still work after a family was merged. One table, one place.

Each merged family maps every old tool name to the action of the new tool that
replaced it. Importing this module registers the table with
``fluid.tools.aliases``, which every permission gate consults, so a saved
rule, hook matcher, profile tool list or agent tool list written against an
old name keeps deciding the same operation.

Removal: these aliases were added in :data:`ALIASES_ADDED_IN` and stay for one
release. Deleting a family's entries here (and the guard test that lists them,
``tests/mcp/test_tool_aliases.py``) retires its old names everywhere: the
hidden old-name tools, the "Replaces:" lists in the new descriptions, and the
old-name matching. Before deleting, move the per-action risk and approval
tables that are still keyed by old name (``fluid_tool_bridge.APP_CONFIG_RISK_MAP``,
``background_permissions.TOOL_LEVELS``) to per-action keys, and decide what
happens to stored rules and lists that still name old tools.

Adding a family: map its old names below, build its merged tools with
``app.mcp.action_tools.merge_action_tool``, register the old names as hidden
tools with ``legacy_alias_tools``, and add its per-action risk classes.
"""

from __future__ import annotations

from typing import Mapping, Union

from fluid.tools import aliases as _aliases
from fluid.tools.aliases import ActionAlias

#: The release these aliases first shipped in; delete them in the next one.
ALIASES_ADDED_IN = "1.3.11"

#: Whether the delegated bridge also lists the old names to the claude CLI (as
#: deferred tools, never in any fluid catalog). Off: an old name the CLI never
#: saw fails there once and the model finds the new tool through ToolSearch
#: (each new description names the old tools it replaces). On: old-name calls
#: also work inside the CLI, at the cost of every old name in each chat's
#: deferred list and duplicate ToolSearch hits.
LIST_OLD_NAMES_TO_CLAUDE_CLI = False

APP_CONFIG_SERVER = "app-config"

#: app-config, merged 2026-12: {new tool: {action: old tool | (old tool, its own action)}}.
APP_CONFIG_MERGES: Mapping[str, Mapping[str, Union[str, tuple]]] = {
    "config": {
        "capabilities": "getConfigCapabilities",
        "generation_get": ("generationPreferences", "get"),
        "generation_remember": ("generationPreferences", "remember"),
        "generation_forget": ("generationPreferences", "forget"),
    },
    "hooks": {
        "list": "listHooks", "get": "getHook", "create": "createHook",
        "update": "updateHook", "delete": "deleteHook", "toggle": "toggleHook",
        "test": "testHook",
    },
    "automations": {
        "list": "listAutomations", "get": "getAutomation", "create": "createAutomation",
        "update": "updateAutomation", "delete": "deleteAutomation",
        "toggle": "toggleAutomation", "trigger": "triggerAutomation",
        "runs": "getAutomationRuns",
    },
    "mcpServers": {
        "list": "listMcpServers", "add": "addMcpServer", "remove": "removeMcpServer",
        "toggle": "toggleMcpServer",
    },
    "profiles": {
        "list": "listProfiles", "get": "getProfile", "create": "createProfile",
        "update": "updateProfile", "delete": "deleteProfile",
    },
    "subagents": {
        "list": "listSubagents", "get": "getSubagent", "create": "createSubagent",
        "update": "updateSubagent", "delete": "deleteSubagent",
    },
    "connectors": {
        "list": "listConnectors", "status": "getConnectorStatus", "toggle": "toggleConnector",
    },
    "projects": {
        "list": "listProjects", "create": "createProject",
        "change_repository": "changeProjectRepository",
    },
}


def _family(server: str, merges: Mapping[str, Mapping[str, Union[str, tuple]]]) -> tuple:
    out = []
    for tool, actions in merges.items():
        for action, old in actions.items():
            name, legacy_action = (old, None) if isinstance(old, str) else old
            out.append(ActionAlias(
                legacy=f"mcp__{server}__{name}", tool=f"mcp__{server}__{tool}",
                action=action, legacy_action=legacy_action,
            ))
    return tuple(out)


APP_CONFIG_ALIASES = _family(APP_CONFIG_SERVER, APP_CONFIG_MERGES)

_aliases.register(APP_CONFIG_ALIASES, cli_listed=LIST_OLD_NAMES_TO_CLAUDE_CLI)

#: ``fluid.tools.aliases`` with this table registered: app code imports it from
#: here, so the table is always loaded before a gate asks about a name.
aliases = _aliases


def old_tool_names(tool: str) -> list:
    """The old tool names a new app-config tool replaces, in action order."""
    names: list = []
    for old in APP_CONFIG_MERGES.get(tool, {}).values():
        name = old if isinstance(old, str) else old[0]
        if name not in names:
            names.append(name)
    return names


def replaces_note(tool: str) -> str:
    """`` Replaces: a, b.`` for a new tool's description, so a search for an old
    name lands on it. Goes away with the aliases."""
    names = old_tool_names(tool)
    return f" Replaces: {', '.join(names)}." if names else ""

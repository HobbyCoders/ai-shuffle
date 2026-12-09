"""The merged app-config family and the old names that still run.

The alias table (``app.mcp.tool_aliases``) maps each old tool to the action of
the merged tool that replaced it. It is listed here in full so the release that
deletes it (one release after ``ALIASES_ADDED_IN``) is a visible change to this
file, not a silent one. The family guard keeps the merged tools few and their
documentation clearly smaller than the 37 tools they replaced (25,161 chars of
code-mode docs measured on 2026-12-08 with scripts/measure_prompt_catalog.py).
"""

from __future__ import annotations

import json

import pytest

from app.core.provider.fluid_tool_bridge import register_recorded_sdk_servers
from app.mcp import tool_aliases
from app.mcp.app_config_sdk import (
    collect_app_config_tools,
    create_app_config_server,
    get_app_config_tool_names,
)
from fluid.codemode.projection import Projection
from fluid.tools import aliases
from fluid.tools.registry import ToolCtx, ToolRegistry

# (old tool, new tool, action[, the old tool's own action value])
EXPECTED_ALIASES = [
    ("getConfigCapabilities", "config", "capabilities"),
    ("generationPreferences", "config", "generation_get", "get"),
    ("generationPreferences", "config", "generation_remember", "remember"),
    ("generationPreferences", "config", "generation_forget", "forget"),
    ("listHooks", "hooks", "list"),
    ("getHook", "hooks", "get"),
    ("createHook", "hooks", "create"),
    ("updateHook", "hooks", "update"),
    ("deleteHook", "hooks", "delete"),
    ("toggleHook", "hooks", "toggle"),
    ("testHook", "hooks", "test"),
    ("listAutomations", "automations", "list"),
    ("getAutomation", "automations", "get"),
    ("createAutomation", "automations", "create"),
    ("updateAutomation", "automations", "update"),
    ("deleteAutomation", "automations", "delete"),
    ("toggleAutomation", "automations", "toggle"),
    ("triggerAutomation", "automations", "trigger"),
    ("getAutomationRuns", "automations", "runs"),
    ("listMcpServers", "mcpServers", "list"),
    ("addMcpServer", "mcpServers", "add"),
    ("removeMcpServer", "mcpServers", "remove"),
    ("toggleMcpServer", "mcpServers", "toggle"),
    ("listProfiles", "profiles", "list"),
    ("getProfile", "profiles", "get"),
    ("createProfile", "profiles", "create"),
    ("updateProfile", "profiles", "update"),
    ("deleteProfile", "profiles", "delete"),
    ("listSubagents", "subagents", "list"),
    ("getSubagent", "subagents", "get"),
    ("createSubagent", "subagents", "create"),
    ("updateSubagent", "subagents", "update"),
    ("deleteSubagent", "subagents", "delete"),
    ("listConnectors", "connectors", "list"),
    ("getConnectorStatus", "connectors", "status"),
    ("toggleConnector", "connectors", "toggle"),
    ("listProjects", "projects", "list"),
    ("createProject", "projects", "create"),
    ("changeProjectRepository", "projects", "change_repository"),
]

MERGED = ["config", "hooks", "automations", "mcpServers", "profiles", "subagents", "connectors", "projects"]
# The 37 old tools' code-mode docs were 25,161 chars; the merged family must
# stay clearly below that, not just carry fewer names.
FAMILY_DOCS_CEILING = 17_500


def test_the_alias_table_is_exactly_this_and_dated():
    listed = [
        (a.legacy.rsplit("__", 1)[-1], a.tool.rsplit("__", 1)[-1], a.action)
        + ((a.legacy_action,) if a.legacy_action else ())
        for a in tool_aliases.APP_CONFIG_ALIASES
    ]
    assert listed == EXPECTED_ALIASES
    assert all(a.legacy.startswith("mcp__app-config__") for a in tool_aliases.APP_CONFIG_ALIASES)
    # Delete the table (and this test) one release after this one.
    assert tool_aliases.ALIASES_ADDED_IN == "1.3.11"
    # The CLI is shown only the new names (owner decision 2026-12-08).
    assert tool_aliases.LIST_OLD_NAMES_TO_CLAUDE_CLI is False
    assert not any(aliases.cli_listed(a.legacy) for a in tool_aliases.APP_CONFIG_ALIASES)


def test_each_new_tool_names_its_old_tools_for_search():
    by_name = {t.name: t for t in collect_app_config_tools(True)}
    assert sorted(by_name) == sorted(MERGED)
    for name, tool in by_name.items():
        old = list(dict.fromkeys(row[0] for row in EXPECTED_ALIASES if row[1] == name))
        assert tool.description.endswith(f" Replaces: {', '.join(old)}."), name


def test_a_refused_merged_call_names_its_action():
    hooks = "mcp__app-config__hooks"
    assert aliases.unavailable(hooks, {"action": "delete"}) == (
        f"tool not available in this session: {hooks} action=delete")
    assert aliases.unavailable(hooks, {"action": "nope"}).endswith(hooks)
    assert aliases.unavailable("Bash", {"action": "delete"}).endswith(": Bash")


def _registry(tmp_path) -> ToolRegistry:
    """The family registered as every session registers it."""
    registry = ToolRegistry()
    server = create_app_config_server(is_admin=True, project_dir=str(tmp_path))
    register_recorded_sdk_servers(registry, {"app-config": server})
    return registry


def _docs_size(registry: ToolRegistry) -> int:
    """The family's catalog text as scripts/measure_prompt_catalog.py counts it."""
    from types import SimpleNamespace

    from app.core.provider.harness_adapter import _code_mode_tool_sections

    projection = Projection(registry.list_tools(loaded_only=False))
    codemode = SimpleNamespace(_projection=lambda: projection)
    sections = _code_mode_tool_sections(codemode, deferred=frozenset(), registry=registry)
    return sum(len(text) for text, name in sections if name in get_app_config_tool_names())


def test_family_guard_count_and_size(tmp_path):
    assert get_app_config_tool_names() == [f"mcp__app-config__{n}" for n in MERGED]
    registry = _registry(tmp_path)
    listed = [s.name for s in registry.list_tools(loaded_only=False)]
    assert listed == [f"mcp__app-config__{n}" for n in MERGED]
    assert _docs_size(registry) <= FAMILY_DOCS_CEILING


def test_old_names_run_but_are_listed_nowhere(tmp_path):
    registry = _registry(tmp_path)
    listed = {s.name for s in registry.list_tools(loaded_only=False)}
    deferred = {s.name for s in registry.deferred_tools()}
    for row in EXPECTED_ALIASES:
        old = f"mcp__app-config__{row[0]}"
        assert old not in listed and old not in deferred
        assert registry.get(old) is not None, old  # still dispatchable
    assert not [s for s in registry.search_tools("deleteHook") if aliases.is_legacy(s.name)]
    # Code mode: an importable stub for old code, and nothing in the catalog.
    hidden = [registry.get(n) for n in aliases.legacy_names()]
    projection = Projection(registry.list_tools(loaded_only=False), hidden=hidden)
    leaves = {leaf for leaf, _ in projection.entries()}
    assert "deleteHook" not in leaves and "hooks" in leaves
    assert "deleteHook" in projection.sources()
    assert "mcp__app-config__deleteHook" in projection.sources()["deleteHook"]
    assert projection.docs("deleteHook") is None
    assert projection.search("deleteHook") == [] or all(
        leaf != "deleteHook" for leaf, _ in projection.search("deleteHook")
    )


@pytest.mark.asyncio
async def test_an_old_name_call_runs_as_the_new_action(tmp_path):
    registry = _registry(tmp_path)
    ctx = ToolCtx(cwd=str(tmp_path))
    old = await registry.dispatch("mcp__app-config__getConfigCapabilities", {}, ctx)
    new = await registry.dispatch("mcp__app-config__config", {"action": "capabilities"}, ctx)
    assert '"success": false' not in new.text
    assert old.text == new.text
    # An old tool that took its own action maps that value.
    refused = await registry.dispatch(
        "mcp__app-config__generationPreferences", {"action": "nope"}, ctx,
    )
    assert '"success": false' in refused.text and "Unknown action" in refused.text


@pytest.mark.asyncio
@pytest.mark.parametrize("args,expected", [
    ({}, "hooks: no action is not valid. Set action to one of: list, get, create, update, delete, toggle, test."),
    ({"action": "erase"}, 'hooks: action="erase" is not valid.'),
    ({"action": "delete"}, "hooks action=delete: missing hook_id, confirm."),
    ({"action": "list", "hook_id": "h1"}, "hooks action=list: does not take hook_id"),
])
async def test_a_bad_call_names_the_action_and_the_argument(tmp_path, args, expected):
    registry = _registry(tmp_path)
    outcome = await registry.dispatch("mcp__app-config__hooks", args, ToolCtx(cwd=str(tmp_path)))
    # The family's own error envelope, as every app-config tool reports errors.
    result = json.loads(outcome.text)
    assert result["success"] is False
    assert expected in result["error"]


@pytest.mark.asyncio
async def test_a_null_for_an_argument_the_action_does_not_take_is_ignored(tmp_path):
    registry = _registry(tmp_path)
    outcome = await registry.dispatch(
        "mcp__app-config__config", {"action": "capabilities", "kind": None}, ToolCtx(cwd=str(tmp_path)),
    )
    assert '"success": false' not in outcome.text

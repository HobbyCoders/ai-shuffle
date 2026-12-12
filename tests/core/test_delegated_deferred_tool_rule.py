"""Harness text never names a deferred tool without saying how to load it.

On the Claude Code leg the CLI keeps every bridged app tool outside
DELEGATED_LOADED_TOOLS, and every tool of an ``--mcp-config`` server not
marked ``alwaysLoad`` (the browser), behind its ToolSearch. The prompt,
reminders and trimmed-result placeholders name several of them (history,
Plan, memory, the task tools, the worker-messaging stand-ins), and a direct
call fails until the schema is loaded: 42 of 131 main-chat tool errors in
the 2026-12-02 audit. The delegated prompt carries one line that says how to
load them whenever a tool the harness names to the session is in fact deferred.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.core.provider import harness_adapter as ha
from app.core.provider.fluid_tool_bridge import BRIDGE_DEFER_ENV, delegated_bridge_deferred
from app.core.provider.types import SessionOptions
from scripts.measure_prompt_catalog import compile_fixture

SID = "11111111-1111-1111-1111-111111111111"


@pytest.fixture(autouse=True)
def _bridge_defaults(monkeypatch):
    # The worker running the suite may set the kill switch; tests set their own.
    monkeypatch.delenv(BRIDGE_DEFER_ENV, raising=False)


def test_native_prompt_has_no_cli_toolsearch_line():
    compiled, _, _ = compile_fixture(native=True)
    native_text = "\n\n".join(s.text for s in compiled.sections)
    assert ha.DELEGATED_DEFERRED_RULE not in native_text


def test_every_tool_name_in_the_delegated_prompt_is_callable():
    """The full owner surface's compiled delegated prompt names app tools only
    by their exact callable names, never as a suffix to compose: "the app's
    tools ending in __Task" became mcp__fluid_bundled__mcp__builtins__
    mcp__builtins__Task (2026-12-07), and the bare tools' prefix differs."""
    import re
    compiled, _, specs = compile_fixture(native=False)
    callable_names = {ha._BUNDLED_CLI_PREFIX + spec.name for spec in specs}
    named = set(re.findall(r"mcp__[\w-]+", compiled.text))
    # The browser server is the CLI's own --mcp-config connection, not bridged.
    bridged = {name for name in named if not name.startswith("mcp__browser__")}
    assert {ha._bundled_cli_name(t) for t in ("Task", "Monitor", "Glob")} <= bridged
    assert bridged <= callable_names, sorted(bridged - callable_names)
    assert not re.search(r"(?<![\w])__[A-Z]", compiled.text), "a composable suffix"
    assert "select:<its full mcp__ name>" in compiled.text


def _offering(*tools):
    return lambda tool: tool in tools


@pytest.mark.parametrize("mode", ["code", "chat"])
def test_rule_follows_whether_a_named_tool_is_deferred(monkeypatch, mode):
    options = SessionOptions(model="opus", cwd="/fixture", extra={"session_mode": mode})
    names = ha._delegated_names_deferred
    # Bridge deferral on: a deferred tool named by a reminder (Recall) or by
    # the block itself (ListAgents) needs the line, except on the chat lane,
    # which bans the CLI's ToolSearch and so defers nothing.
    assert names(options, _offering("Recall"), [], {}) is (mode == "code")
    assert names(options, _offering(), ["ListAgents"], {}) is (mode == "code")
    # Only always-loaded tools named: nothing to load.
    assert names(options, _offering(), ["Task", "Monitor"], {}) is False
    # Offered and deferred, but named by no harness text: no line.
    assert names(options, _offering("WorktreeReport"), [], {}) is False
    # Kill switch: every bridged tool is loaded; only an external browser
    # server (deferred by the CLI itself) still needs the line.
    monkeypatch.setenv(BRIDGE_DEFER_ENV, "0")
    assert names(options, _offering("Recall"), ["ListAgents"], {}) is False
    assert names(
        options, _offering("Recall"), ["ListAgents"],
        {"browser": {"type": "stdio", "command": "node"}},
    ) is (mode == "code")
    monkeypatch.delenv(BRIDGE_DEFER_ENV)
    # Nothing offered or named: no line.
    assert names(options, _offering(), [], {}) is False
    # A blocklist that walls ToolSearch: never point at it.
    options.disallowed_tools = ["ToolSearch"]
    assert names(options, _offering("Recall"), ["ListAgents"], {}) is False


def _app_tools_block(options, registry, external_servers=None):
    blocks = ha._delegated_tool_blocks(options, registry, external_servers=external_servers or {})
    return next((b for b in blocks if b.startswith("# App tools on this session")), "")


@pytest.fixture
def delegated_registry(tmp_path, monkeypatch):
    from app.core import cli_tool_surface
    from app.mcp.builtin_tools import create_builtin_tools_server

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("FLUID_GUIDANCE_HOME", str(home))
    monkeypatch.setattr(ha, "_cli_ships_search_tools", lambda: True)
    cli_tool_surface.reset_cli_tools()
    server = create_builtin_tools_server(session_id=SID, is_admin=True, model="opus", cwd=str(tmp_path))

    async def build(surface=None, env=None):
        options = SessionOptions(
            model="opus", cwd=str(tmp_path), mcp_servers={"builtins": server},
            tool_allowlist=surface, env=env or {}, extra={"session_mode": "code"},
        )
        return options, await ha.HarnessAdapter()._build_registry(options, native=False)

    yield build
    cli_tool_surface.reset_cli_tools()


@pytest.mark.asyncio
async def test_restricted_profile_gets_the_line_for_the_stand_ins_it_names(delegated_registry):
    """A profile allowing only ToolSearch and the worker-messaging tools, with
    no browser: the block tells the model to use the app's ListAgents and
    SendMessage, both deferred, so it must say how to load them."""
    options, registry = await delegated_registry(["ToolSearch", "ListAgents", "SendMessage"])
    block = _app_tools_block(options, registry)
    assert ("mcp__fluid_bundled__mcp__builtins__ListAgents and "
            "mcp__fluid_bundled__mcp__builtins__SendMessage") in block
    assert ha.DELEGATED_DEFERRED_RULE in block
    # Antigravity reaches deferred tools through the bridge's own proxies,
    # not the CLI's ToolSearch: no line on that leg.
    agy = "\n".join(ha._delegated_tool_blocks(options, registry, leg="antigravity", external_servers={}))
    assert ha.DELEGATED_DEFERRED_RULE not in agy


@pytest.mark.asyncio
async def test_task_note_recommends_only_offered_launch_tools(delegated_registry):
    """Review S3: a profile allowing TaskOutput but neither launch tool was
    told to hand long-running work to the app's Monitor or Task."""
    options, registry = await delegated_registry(["ToolSearch", "TaskOutput"])
    block = _app_tools_block(options, registry)
    assert "mcp__fluid_bundled__mcp__builtins__TaskOutput" in block
    assert "hand long-running work" not in block
    options, registry = await delegated_registry(["ToolSearch", "TaskOutput", "Monitor"])
    block = _app_tools_block(options, registry)
    assert "hand long-running work to the app's Monitor." in block
    options, registry = await delegated_registry()
    assert "hand long-running work to the app's Monitor or Task." in _app_tools_block(options, registry)


@pytest.mark.asyncio
async def test_every_harness_named_tool_is_a_deferred_bridged_tool(delegated_registry):
    """The tools the mid-conversation producers name are bridged tools. The
    history tools every placeholder and digest names are always loaded, so a
    call right after a compaction needs no ToolSearch; the memory reminder's
    tools stay deferred and the general rule covers them."""
    from fluid.context.trim import _placeholder
    from fluid.engine import claude_mod_compaction

    deferred = delegated_bridge_deferred()
    placeholder = str(_placeholder("node_1", 10))
    assert 'HistoryExpand("node_1")' in placeholder
    source = open(claude_mod_compaction.__file__, encoding="utf-8").read()
    assert 'HistoryExpand("{node_id}") shows the whole call' in source
    options, registry = await delegated_registry()
    ha.register_recall_tools(registry, claude_mod=True, claude_mod_compaction=True)
    names = {spec.name for spec in registry.list_tools(loaded_only=False)}
    # (Plan is checked on the full owner fixture above.)
    for tool in ("HistoryExpand", "HistorySearch"):
        assert tool in ha._HARNESS_NAMED_TOOLS
        assert ha._bundled_registry_name(tool) in names
        assert not deferred(ha._bundled_registry_name(tool))
        assert ha._bundled_cli_name(tool) in _app_tools_block(options, registry)
    for tool in ("Recall", "Remember", "Forget"):
        assert tool in ha._HARNESS_NAMED_TOOLS
        assert ha._bundled_registry_name(tool) in names
        assert deferred(ha._bundled_registry_name(tool))
    assert ha.DELEGATED_DEFERRED_RULE in _app_tools_block(options, registry)

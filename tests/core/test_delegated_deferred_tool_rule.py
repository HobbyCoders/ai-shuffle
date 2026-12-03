"""Harness text never names a deferred tool without saying how to load it.

On the Claude Code leg the CLI keeps every bridged app tool outside
DELEGATED_LOADED_TOOLS, and every tool of an ``--mcp-config`` server not
marked ``alwaysLoad`` (the browser), behind its ToolSearch. The prompt,
reminders and trimmed-result placeholders name several of them (history,
Plan, memory, the task tools, the worker-messaging stand-ins), and a direct
call fails until the schema is loaded: 42 of 131 main-chat tool errors in
the 2026-12-02 audit. The delegated prompt carries one line that says how to
load them whenever a tool the session is offered is in fact deferred.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.core.provider import harness_adapter as ha
from app.core.provider.fluid_tool_bridge import BRIDGE_DEFER_ENV, delegated_bridge_deferred
from app.core.provider.types import SessionOptions
from scripts.measure_prompt_catalog import compile_fixture

SID = "11111111-1111-1111-1111-111111111111"
CLI_ENV = "ENABLE_TOOL_SEARCH"


@pytest.fixture(autouse=True)
def _cli_defaults(monkeypatch):
    # The worker running the suite may set either switch; each test sets its own.
    monkeypatch.delenv(BRIDGE_DEFER_ENV, raising=False)
    monkeypatch.delenv(CLI_ENV, raising=False)


def test_delegated_prompt_says_how_to_load_the_deferred_tools_it_names():
    compiled, _, _ = compile_fixture(native=False)
    text = compiled.text
    deferred = delegated_bridge_deferred()
    named = set(re.findall(r"mcp__fluid_bundled__(\w+)", text))
    # The real compile names bridged tools the CLI keeps deferred (Plan,
    # Remember, Recall, SessionSearch, the task tools, GetAppLogs).
    assert {"Plan", "mcp__builtins__Remember"} <= named
    assert any(deferred(name) for name in named)
    # Said once, not per section.
    assert text.count("ToolSearch `select:") == 1
    assert text.count(ha.DELEGATED_DEFERRED_RULE) == 1


def test_native_prompt_has_no_cli_toolsearch_line():
    compiled, _, _ = compile_fixture(native=True)
    native_text = "\n\n".join(s.text for s in compiled.sections)
    assert ha.DELEGATED_DEFERRED_RULE not in native_text


# Loaded (Task) and deferred (Plan, Recall) bridged tools.
REGISTERED = ["mcp__builtins__Task", "Plan", "mcp__builtins__Recall"]


@pytest.mark.parametrize("mode", ["code", "chat"])
def test_rule_follows_whether_an_offered_tool_is_deferred(monkeypatch, mode):
    options = SessionOptions(model="opus", cwd="/fixture", extra={"session_mode": mode})
    # Bridge deferral on: offered app tools are deferred, except on the chat
    # lane, which bans the CLI's ToolSearch and so defers nothing.
    assert ha._delegated_names_deferred(options, REGISTERED, {}) is (mode == "code")
    # Only always-loaded tools are offered: nothing is deferred.
    assert ha._delegated_names_deferred(options, ["mcp__builtins__Task"], {}) is False
    # Kill switch: every bridged tool is loaded; only an external browser
    # server (deferred by the CLI itself) still needs the line.
    monkeypatch.setenv(BRIDGE_DEFER_ENV, "0")
    assert ha._delegated_names_deferred(options, REGISTERED, {}) is False
    assert ha._delegated_names_deferred(
        options, REGISTERED, {"browser": {"type": "stdio", "command": "node"}},
    ) is (mode == "code")
    monkeypatch.delenv(BRIDGE_DEFER_ENV)
    # Nothing is offered: no line.
    assert ha._delegated_names_deferred(options, [], {}) is False
    # A blocklist that walls ToolSearch: never point at it.
    options.disallowed_tools = ["ToolSearch"]
    assert ha._delegated_names_deferred(options, REGISTERED, {}) is False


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
    assert "__ListAgents and __SendMessage" in block
    assert ha.DELEGATED_DEFERRED_RULE in block
    # Antigravity reaches deferred tools through the bridge's own proxies,
    # not the CLI's ToolSearch: no line on that leg.
    agy = "\n".join(ha._delegated_tool_blocks(options, registry, leg="antigravity", external_servers={}))
    assert ha.DELEGATED_DEFERRED_RULE not in agy


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["profile", "host"])
@pytest.mark.parametrize(("value", "off"), [
    ("false", True), ("0", True), (" OFF ", True), ("auto:100", True),
    ("true", False), ("auto", False), ("auto:50", False), ("", False),
])
async def test_cli_tool_search_switch_in_the_start_up_env(delegated_registry, monkeypatch, where, value, off):
    """ENABLE_TOOL_SEARCH off in the CLI's environment loads every tool up
    front, so the prompt must not point at ToolSearch."""
    env = {}
    if where == "profile":
        env = {CLI_ENV: value}
    else:
        monkeypatch.setenv(CLI_ENV, value)
    options, registry = await delegated_registry(env=env)
    block = _app_tools_block(options, registry)
    assert (ha.DELEGATED_DEFERRED_RULE in block) is not off
    # The browser server cannot bring the line back while ToolSearch is off.
    browser = {"browser": {"type": "stdio", "command": "node"}}
    assert (ha.DELEGATED_DEFERRED_RULE in _app_tools_block(options, registry, browser)) is not off


@pytest.mark.asyncio
async def test_every_harness_named_tool_is_a_deferred_bridged_tool(delegated_registry):
    """The tools the mid-conversation producers name (trimmed-result
    placeholders, compaction digests, the memory reminder) are bridged tools
    the CLI defers, so the general rule covers them."""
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
    for tool in ("HistoryExpand", "Recall", "Remember", "Forget", "ListAgents", "SendMessage"):
        assert ha._bundled_registry_name(tool) in names
        assert deferred(ha._bundled_registry_name(tool))
    assert ha.DELEGATED_DEFERRED_RULE in _app_tools_block(options, registry)

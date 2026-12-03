"""Harness text never names a deferred tool without saying how to load it.

On the Claude Code leg the CLI keeps every bridged app tool outside
DELEGATED_LOADED_TOOLS, and every tool of an ``--mcp-config`` server not
marked ``alwaysLoad`` (the browser), behind its ToolSearch. The prompt,
reminders and trimmed-result placeholders name several of them (history,
Plan, memory, the task tools), and a direct call fails until the schema is
loaded: 42 of 131 main-chat tool errors in the 2026-12-02 audit. The
delegated prompt carries one line that says how to load them, only when a
named tool is in fact deferred.
"""
from __future__ import annotations

import re

import pytest

from app.core.provider import harness_adapter as ha
from app.core.provider.fluid_tool_bridge import BRIDGE_DEFER_ENV, delegated_bridge_deferred
from app.core.provider.types import SessionOptions
from scripts.measure_prompt_catalog import compile_fixture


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


def _offered_all(_tool: str) -> bool:
    return True


@pytest.mark.parametrize("mode", ["code", "chat"])
def test_rule_follows_whether_a_named_tool_is_deferred(monkeypatch, mode):
    options = SessionOptions(model="opus", cwd="/fixture", extra={"session_mode": mode})
    # Bridge deferral on: named app tools are deferred, except on the chat
    # lane, which bans the CLI's ToolSearch and so defers nothing.
    monkeypatch.delenv(BRIDGE_DEFER_ENV, raising=False)
    assert ha._delegated_names_deferred(options, _offered_all, {}) is (mode == "code")
    # Kill switch: every bridged tool is loaded; only an external browser
    # server (deferred by the CLI itself) still needs the line.
    monkeypatch.setenv(BRIDGE_DEFER_ENV, "0")
    assert ha._delegated_names_deferred(options, _offered_all, {}) is False
    assert ha._delegated_names_deferred(
        options, _offered_all, {"browser": {"type": "stdio", "command": "node"}},
    ) is (mode == "code")
    # Nothing named is offered: no line.
    monkeypatch.delenv(BRIDGE_DEFER_ENV, raising=False)
    assert ha._delegated_names_deferred(options, lambda _t: False, {}) is False
    # A blocklist that walls ToolSearch: never point at it.
    options.disallowed_tools = ["ToolSearch"]
    assert ha._delegated_names_deferred(options, _offered_all, {}) is False


def test_placeholder_and_reminder_tool_names_are_covered():
    """The tools the mid-conversation producers name gate the line too."""
    from fluid.context.trim import _placeholder
    from fluid.engine import claude_mod_compaction

    deferred = delegated_bridge_deferred()
    placeholder = str(_placeholder("node_1", 10))
    assert 'HistoryExpand("node_1")' in placeholder
    source = open(claude_mod_compaction.__file__, encoding="utf-8").read()
    assert 'HistoryExpand("{node_id}") shows the whole call' in source
    # The memory reminder names Recall, Remember and Forget.
    for tool in ("HistoryExpand", "Recall", "Remember", "Forget"):
        assert tool in ha._HARNESS_NAMED_TOOLS
        assert deferred(ha._bundled_registry_name(tool))

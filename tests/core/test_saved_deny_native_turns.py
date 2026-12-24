"""A saved Deny in whole native turns, for calls that never raise a prompt.

A read-class call (``echo``, Read, Grep, WebFetch, a safe app tool) is allowed
without a prompt, so the app's approver never sees it. The saved rules must
still decide it: in every scope, from a tool call and from ``run_python``, with
or without a project, a hook or a parent chat. Only Bypass ignores them.
Same harness as ``test_hooks_in_live_turns``.
"""

from __future__ import annotations

import asyncio
import sys

import pytest

from app.core import provider_agent_approvals
from app.core.permission_handler import permission_handler
from app.core.provider import delegated_saved_rules
from app.core.query_engine import execute_query
from app.db import database
from tests.core.test_hooks_in_live_turns import (
    ALLOW,
    SCOPES,
    SID,
    _chat,
    _hook,
    _result_text,
    _turn,
    _unreadable,
)
from tests.core.test_hooks_in_live_turns import _workspace as _workspace
from tests.core.test_hooks_in_live_turns import (
    no_connector_delivery as no_connector_delivery,
)
from tests.core.test_hooks_in_live_turns import (
    no_gateway_listener as no_gateway_listener,
)
from tests.core.test_hooks_in_live_turns import no_push as no_push
from tests.core.test_hooks_in_live_turns import (
    reset_backfill_memo_on_setup as reset_backfill_memo_on_setup,
)
from tests.core.test_hooks_in_live_turns import (
    reset_interaction_wait_state as reset_interaction_wait_state,
)
from tests.core.test_unattended_native_runs import Messages, _interactions
from tests.core.test_unattended_native_runs import _isolated_home as _isolated_home
from tests.core.test_unattended_native_runs import project as project
from tests.core.test_unattended_native_runs import provider as provider
from tests.core.test_unattended_native_runs import pump_calls as pump_calls
from tests.shared_fixtures import clean_task_registry as clean_task_registry

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell")

DENIED = "Denied by saved rule"
ECHO = {"command": "echo QA_ECHO"}


def _json_call(name, args):
    return Messages.tool_calls([{"id": "toolu_1", "name": name, "args": args}])


def _cell_call(name, args):
    # ``name`` is imported under its kernel spelling; every tool here has one.
    code = f"from tools import {name}\nprint({name}(**{args!r}))"
    return Messages.tool_calls([{"id": "toolu_1", "name": "run_python", "args": {"code": code}}])


CALLS = pytest.mark.parametrize("call", [_json_call, _cell_call], ids=["json", "run_python"])


def _rules(tool, decision="deny"):
    """The two rules the owner saved: the wrapper is allowed, the tool is not."""
    database.add_permission_rule("agent-1", "run_python", None, "allow")
    database.add_permission_rule("agent-1", tool, None, decision)


@CALLS
@SCOPES
@pytest.mark.parametrize("mode", ["default", "acceptEdits", "auto"])
@pytest.mark.parametrize("hook", [False, True], ids=["no-hook", "hook-allows"])
async def test_a_saved_deny_stops_a_command_no_prompt_would_ask_about(
    provider, project, test_db, call, project_id, mode, hook,
):
    _chat(project, mode, project_id)
    if hook:
        _hook("approver", ALLOW, tool_matcher="Bash")
    _rules("Bash")
    provider.script(call("Bash", ECHO), Messages.text("Done."))

    await _turn(project_id, "run it")

    assert DENIED in _result_text(provider, 1)
    assert "exit code 0" not in _result_text(provider, 1)
    assert _interactions(test_db, SID) == []


@CALLS
@SCOPES
async def test_without_a_matching_deny_the_command_still_runs_unasked(
    provider, project, test_db, call, project_id,
):
    _chat(project, "default", project_id)
    database.add_permission_rule("agent-1", "run_python", None, "allow")
    database.add_permission_rule("agent-1", "Bash", "git push*", "deny")
    provider.script(call("Bash", ECHO), Messages.text("Done."))

    await _turn(project_id, "run it")

    assert "QA_ECHO" in _result_text(provider, 1) and DENIED not in _result_text(provider, 1)
    assert _interactions(test_db, SID) == []


@CALLS
async def test_bypass_still_ignores_a_saved_deny(provider, project, call):
    _chat(project, "bypassPermissions")
    _rules("Bash")
    provider.script(call("Bash", ECHO), Messages.text("Done."))

    await _turn(None, "run it")

    assert "QA_ECHO" in _result_text(provider, 1) and DENIED not in _result_text(provider, 1)


@CALLS
@pytest.mark.parametrize("tool, args", [
    ("Read", {"file_path": "notes.txt"}),
    ("Grep", {"pattern": "alpha"}),
    ("Glob", {"pattern": "*.txt"}),
    ("WebFetch", {"url": "http://127.0.0.1:9/"}),
])
async def test_a_saved_deny_stops_read_class_tools(provider, project, call, tool, args):
    _chat(project, "default", "proj-1")
    _rules(tool)
    provider.script(call(tool, args), Messages.text("Done."))

    await _turn("proj-1", "look")

    assert DENIED in _result_text(provider, 1)


async def test_a_saved_deny_stops_a_safe_app_tool(provider, project):
    _chat(project, "default")
    _rules("mcp__builtins__ListWatches")
    provider.script(_json_call("mcp__builtins__ListWatches", {}), Messages.text("Done."))

    await _turn(None, "look")

    assert DENIED in _result_text(provider, 1)


@CALLS
@pytest.mark.parametrize("asked_on", [SID, "parent"], ids=["this-chat", "parent-chat"])
async def test_a_deny_remembered_for_the_chat_or_its_parent_stops_the_command(
    provider, project, monkeypatch, call, asked_on,
):
    """A Task worker's prompts, and the rules saved on them, live on its parent chat."""
    _chat(project, "default", "proj-1")
    database.add_permission_rule("agent-1", "run_python", None, "allow")
    monkeypatch.setitem(permission_handler._session_rules, asked_on, [])
    permission_handler._add_session_rule_idempotent(asked_on, "Bash", None, "deny")
    if asked_on == "parent":
        database.create_session("parent", "agent-1", title="p", mode="code")
        provider_agent_approvals.register_route(
            worker_session_id=SID, parent_session_id="parent", label="Worker")
    try:
        provider.script(call("Bash", ECHO), Messages.text("Done."))
        await _turn("proj-1", "run it", asked_on=asked_on)
    finally:
        provider_agent_approvals.reset_routes()

    assert DENIED in _result_text(provider, 1)


@CALLS
async def test_an_agents_deny_beats_an_allow_remembered_for_the_chat(
    provider, project, monkeypatch, call,
):
    _chat(project, "default")
    monkeypatch.setitem(permission_handler._session_rules, SID, [])
    permission_handler._add_session_rule_idempotent(SID, "Bash", None, "allow")
    _rules("Bash")
    provider.script(call("Bash", ECHO), Messages.text("Done."))

    await _turn(None, "run it")

    assert DENIED in _result_text(provider, 1)


@pytest.mark.parametrize("readable, text", [
    (True, DENIED), (False, "the saved permission rules could not be read"),
])
async def test_a_run_nobody_watches_refuses_the_command(
    provider, project, monkeypatch, readable, text,
):
    _chat(project, "default", "proj-1")
    _rules("Bash")
    if not readable:
        monkeypatch.setattr(delegated_saved_rules, "saved_rule_decision", _unreadable)
    provider.script(_json_call("Bash", ECHO), Messages.text("Done."))

    await asyncio.wait_for(
        execute_query(prompt="run it", profile_id="agent-1", project_id="proj-1"), 20)

    assert text in _result_text(provider, 1)

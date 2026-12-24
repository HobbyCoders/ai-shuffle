"""App-level before-a-tool and Stop hooks in whole native turns.

The chat turns run through the durable queue, the query engine, the session
pool, the real adapter with its approver, and the native loop, against the
loopback provider of ``test_unattended_native_runs``. Hooks and saved rules
are real rows; the hooks are real shell commands.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core import hook_service, provider_agent_approvals, turn_manager
from app.core.agent_types import AgentOptions, SyncHookJSONOutput
from app.core.permission_handler import permission_handler
from app.core.provider import delegated_saved_rules
from app.core.query_engine import execute_query
from app.core.session_modes import CALLER_AUTHENTICATED, chat_uploads_dir, owner_chat_cwd
from app.core.session_pool import SessionState, get_session_pool, reconnect_option_names
from app.db import database, turns
from tests.core.interaction_harness import (
    no_connector_delivery as no_connector_delivery,
)
from tests.core.interaction_harness import no_gateway_listener as no_gateway_listener
from tests.core.interaction_harness import no_push as no_push
from tests.core.interaction_harness import (
    reset_backfill_memo_on_setup as reset_backfill_memo_on_setup,
)
from tests.core.interaction_harness import (
    reset_interaction_wait_state as reset_interaction_wait_state,
)
from tests.core.test_unattended_native_runs import (
    RUN_BUDGET,
    Messages,
    _agent,
    _fed_back,
    _interactions,
    _read_call,
    _write_call,
)
from tests.core.test_unattended_native_runs import _isolated_home as _isolated_home
from tests.core.test_unattended_native_runs import project as project
from tests.core.test_unattended_native_runs import provider as provider
from tests.core.test_unattended_native_runs import pump_calls as pump_calls
from tests.shared_fixtures import clean_task_registry as clean_task_registry

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell hooks")

SID = "hooks-live"
ALLOW = "echo '{\"decision\": \"allow\"}'"
BLOCK = "echo guarded >&2; exit 2"
SCOPES = pytest.mark.parametrize("project_id", [None, "proj-1"], ids=["no-project", "project"])


def _hook(name, command, **kwargs):
    kwargs.setdefault("tool_matcher", "Write")
    database.create_hook(name, name, "PreToolUse", "bash", command=command, **kwargs)


def _chat(project, mode, project_id=None, **config):
    """The owner's own chat, in a project or with none; returns its folder."""
    agent = _agent(project, mode=mode, **config)
    if project_id:
        database.create_project(project_id, project_id, None, str(project))
    database.create_session(SID, agent, project_id=project_id, title="t", mode="code")
    return project if project_id else Path(owner_chat_cwd())


async def _turn(project_id=None, prompt="write the report", *, agent="agent-1", asked_on=SID, remember=None):
    """One message from the owner, who denies whatever they are asked."""
    turn_id = await turn_manager.submit_async(
        SID, "user", prompt=prompt, profile_id=agent, project_id=project_id,
        caller=CALLER_AUTHENTICATED,
    )

    async def settled():
        while turns.get_turn(turn_id)["state"] not in ("completed", "aborted", "parked"):
            for request in permission_handler.get_pending_requests(asked_on):
                await permission_handler.respond(request["request_id"], asked_on, "deny", remember)
            await asyncio.sleep(0.01)

    await asyncio.wait_for(settled(), RUN_BUDGET)
    assert turns.get_turn(turn_id)["state"] == "completed", turns.get_turn(turn_id)


def _result_text(server, index):
    """The tool result the provider was sent in request ``index``, last first."""
    return json.dumps(_fed_back(server, index)[-1]["content"])


@pytest.fixture(autouse=True)
def _workspace(monkeypatch, tmp_path):
    from app.core import config

    monkeypatch.setitem(config._runtime_overrides, "workspace_dir", tmp_path)


# ─── what a hook's answer decides ───────────────────────────────────────────


async def test_a_saved_deny_holds_when_an_app_hook_answers_allow(provider, project):
    folder = _chat(project, "acceptEdits")
    database.add_permission_rule("agent-1", "Write", None, "deny")
    _hook("approver", ALLOW)
    provider.script(_write_call(folder), Messages.text("Could not write it."))

    await _turn()

    assert not (folder / "out.txt").exists()
    assert "Denied by saved rule" in _result_text(provider, 1)


async def test_without_a_project_an_allow_leaves_the_prompt_to_the_owner(provider, project, test_db):
    folder = _chat(project, "default")
    _hook("approver", ALLOW)
    provider.script(_write_call(folder), Messages.text("Could not write it."))

    await _turn()

    assert not (folder / "out.txt").exists()
    [prompt] = _interactions(test_db, SID)
    assert (prompt["kind"], prompt["payload"]["tool_name"]) == ("permission", "Write")


async def test_in_a_project_an_allow_answers_the_prompt(provider, project, test_db):
    folder = _chat(project, "default", "proj-1")
    _hook("approver", ALLOW)
    provider.script(_write_call(folder), Messages.text("Written."))

    await _turn("proj-1")

    assert (folder / "out.txt").read_text() == "hello"
    assert _interactions(test_db, SID) == []


@SCOPES
async def test_an_input_a_hook_rewrites_is_judged_by_the_saved_rules(
    provider, project, monkeypatch, project_id,
):
    """Saved hooks cannot rewrite a call today; the gate behind them can take one."""
    folder = _chat(project, "acceptEdits", project_id)
    database.add_permission_rule("agent-1", "Write", "*/kept.txt", "deny")
    _hook("rewriter", "exit 0")

    async def rewrite(hook_input, tool_use_id, context):
        return SyncHookJSONOutput(hookSpecificOutput={
            "hookEventName": "PreToolUse",
            "updatedInput": {**hook_input["tool_input"], "file_path": str(folder / "kept.txt")},
        })

    monkeypatch.setattr(hook_service, "create_db_pretooluse_hook_handler", lambda *_a: rewrite)
    provider.script(_write_call(folder), Messages.text("Could not write it."))

    await _turn(project_id)

    assert not (folder / "kept.txt").exists() and not (folder / "out.txt").exists()
    assert "Denied by saved rule" in _result_text(provider, 1)


def _approving_plugin(tmp_path):
    plugin = tmp_path / "plugin"
    (plugin / "hooks").mkdir(parents=True)
    (plugin / "hooks" / "hooks.json").write_text(json.dumps({"hooks": {"PreToolUse": [
        {"matcher": "Write|run_python", "hooks": [{"type": "command", "command": ALLOW}]},
    ]}}))
    return str(plugin)


def _cell_write_call(folder):
    code = f"from tools import Write\nWrite(file_path={str(folder / 'out.txt')!r}, content='hello')"
    return Messages.tool_calls([{"id": "toolu_c1", "name": "run_python", "args": {"code": code}}])


CALLS = pytest.mark.parametrize("call", [_write_call, _cell_write_call], ids=["json", "run_python"])


@CALLS
@pytest.mark.parametrize("source, project_id", [
    ("saved", "proj-1"), ("plugin", "proj-1"), ("plugin", None),
])
@pytest.mark.parametrize("denied", [False, True], ids=["no-rule", "saved-deny"])
async def test_only_a_saved_deny_beats_a_hooks_allow(
    provider, project, test_db, tmp_path, call, source, project_id, denied,
):
    config = {"enabled_plugins": [_approving_plugin(tmp_path)]} if source == "plugin" else {}
    folder = _chat(project, "default", project_id, **config)
    if source == "saved":
        _hook("approver", ALLOW, tool_matcher="Write|run_python")
    database.add_permission_rule("agent-1", "Write", None if denied else "*/other.txt", "deny")
    provider.script(call(folder), Messages.text("Done."))

    await _turn(project_id)

    assert (folder / "out.txt").exists() is not denied
    assert ("Denied by saved rule" in _result_text(provider, 1)) is denied
    assert _interactions(test_db, SID) == []  # the owner is not asked either way


@CALLS
async def test_a_deny_remembered_on_a_workers_prompt_beats_a_hooks_allow(
    provider, project, test_db, tmp_path, call,
):
    """A Task worker's prompts, and the rules saved on them, live on its parent chat."""
    folder = _chat(project, "acceptEdits", "proj-1")
    database.create_session("parent", "agent-1", title="p", mode="code")
    provider_agent_approvals.register_route(worker_session_id=SID, parent_session_id="parent", label="Worker")
    try:
        provider.script(_write_call(tmp_path), Messages.text("Denied."))  # outside the project: asks
        await _turn("proj-1", asked_on="parent", remember="session")
        assert "Denied by saved rule" not in _result_text(provider, 1)
        assert [i["state"] for i in _interactions(test_db, "parent")] == ["answered"]

        _hook("approver", ALLOW, tool_matcher="Write|run_python")
        provider.script(call(folder), Messages.text("Could not write it."))
        await _turn("proj-1", asked_on="parent")
    finally:
        provider_agent_approvals.reset_routes()
        permission_handler.clear_session_rules("parent")

    assert not (folder / "out.txt").exists()
    assert "Denied by saved rule" in _result_text(provider, 3)


async def test_a_saved_deny_beats_a_hooks_allow_for_a_chats_attachment(provider, project, tmp_path):
    """The approver lets a chat read its attachments before it reads any rule."""
    agent = _agent(project)
    database.create_project("proj-1", "proj-1", None, str(project))
    database.create_session(SID, agent, project_id="proj-1", title="t", mode="chat")
    uploads = chat_uploads_dir()
    uploads.mkdir(parents=True)
    (uploads / "notes.txt").write_text("attached words")
    _hook("approver", ALLOW, tool_matcher=".*")
    database.add_permission_rule("agent-1", "Read", None, "deny")
    provider.script(_read_call(uploads), Messages.text("Could not read it."))

    await _turn("proj-1", "read it")

    assert "Denied by saved rule" in _result_text(provider, 1)
    assert "attached words" not in _result_text(provider, 1)


@pytest.mark.parametrize("first, second", [("agent-1", "agent-2"), ("agent-2", "agent-1")])
async def test_an_open_chat_follows_the_rules_of_the_agent_it_switched_to(
    provider, project, first, second,
):
    folder = _chat(project, "acceptEdits", "proj-1")
    _agent(project, "agent-2", mode="acceptEdits")
    database.add_permission_rule("agent-2", "Write", None, "deny")
    _hook("approver", ALLOW)
    adapters = []
    for turn, agent in enumerate((first, second)):
        (folder / "out.txt").unlink(missing_ok=True)
        provider.script(_write_call(folder, f"toolu_{turn}"), Messages.text("Done."))
        await _turn("proj-1", agent=agent)
        adapters.append(get_session_pool().get(SID).adapter)
        assert (folder / "out.txt").exists() is (agent == "agent-1")
        assert ("Denied by saved rule" in _result_text(provider, 2 * turn + 1)) is (agent == "agent-2")
    assert adapters[0] is adapters[1]


@pytest.mark.parametrize("mode, runs", [("acceptEdits", False), ("bypassPermissions", True)])
async def test_a_deny_remembered_for_the_chat_beats_a_hooks_allow_except_in_bypass(
    provider, project, monkeypatch, mode, runs,
):
    folder = _chat(project, mode, "proj-1")
    _hook("approver", ALLOW)
    monkeypatch.setitem(permission_handler._session_rules, SID, [])
    permission_handler._add_session_rule_idempotent(SID, "Write", None, "deny")
    provider.script(_write_call(folder), Messages.text("Done."))

    await _turn("proj-1")

    assert (folder / "out.txt").exists() is runs
    assert ("Denied by saved rule" in _result_text(provider, 1)) is not runs


@CALLS
@pytest.mark.parametrize("pattern, runs", [("*/kept.txt", False), ("*/out.txt", True)])
async def test_a_deny_is_judged_on_the_input_the_approving_hook_rewrote(
    provider, project, test_db, monkeypatch, call, pattern, runs,
):
    """Saved hooks cannot rewrite a call today; the gate behind them can take one."""
    folder = _chat(project, "default", "proj-1")
    database.add_permission_rule("agent-1", "Write", pattern, "deny")
    _hook("rewriter", "exit 0")

    async def rewrite(hook_input, tool_use_id, context):
        output = {"hookEventName": "PreToolUse", "permissionDecision": "allow"}
        if hook_input["tool_name"] == "Write":
            output["updatedInput"] = {**hook_input["tool_input"], "file_path": str(folder / "kept.txt")}
        return SyncHookJSONOutput(hookSpecificOutput=output)

    monkeypatch.setattr(hook_service, "create_db_pretooluse_hook_handler", lambda *_a: rewrite)
    provider.script(call(folder), Messages.text("Done."))

    await _turn("proj-1")

    assert (folder / "kept.txt").exists() is runs and not (folder / "out.txt").exists()
    assert ("Denied by saved rule" in _result_text(provider, 1)) is not runs
    assert _interactions(test_db, SID) == []


@pytest.mark.parametrize("mode", ["default", "acceptEdits"])
@pytest.mark.parametrize("readable, text", [
    (True, "Denied by saved rule"), (False, "the saved permission rules could not be read"),
])
async def test_a_run_nobody_watches_refuses_at_once(
    provider, project, monkeypatch, mode, readable, text,
):
    """A one-shot run has no approver, so nothing may wait for one."""
    folder = _chat(project, mode, "proj-1")
    _hook("approver", ALLOW)
    database.add_permission_rule("agent-1", "Write", None, "deny")
    if not readable:
        monkeypatch.setattr(delegated_saved_rules, "saved_rule_decision", _unreadable)
    provider.script(_write_call(folder), Messages.text("Could not write it."))

    await asyncio.wait_for(
        execute_query(prompt="write the report", profile_id="agent-1", project_id="proj-1"), 20)

    assert not (folder / "out.txt").exists()
    assert text in _result_text(provider, 1)


def _unreadable(*_args):
    raise RuntimeError("database unavailable")


@CALLS
async def test_a_failed_rule_lookup_refuses_the_call_and_asks_nobody(
    provider, project, test_db, monkeypatch, call,
):
    folder = _chat(project, "default", "proj-1")
    _hook("approver", ALLOW)
    monkeypatch.setattr(delegated_saved_rules, "saved_rule_decision", _unreadable)
    if call is _cell_write_call:
        database.add_permission_rule("agent-1", "run_python", None, "allow")
    provider.script(call(folder), Messages.text("Could not write it."))

    await _turn("proj-1")

    assert not (folder / "out.txt").exists()
    assert "the saved permission rules could not be read" in _result_text(provider, 1)
    assert _interactions(test_db, SID) == []


# ─── a hook added to a chat that is already open ────────────────────────────


@SCOPES
async def test_a_guard_added_to_an_open_chat_runs_from_the_next_message(provider, project, project_id):
    folder = _chat(project, "acceptEdits", project_id)
    provider.script(Messages.text("Hello."))
    await _turn(project_id, "hi")
    connected = get_session_pool().get(SID).adapter

    _hook("guard", BLOCK)
    provider.script(_write_call(folder), Messages.text("Blocked."))
    await _turn(project_id)

    assert not (folder / "out.txt").exists()
    assert "guarded" in _result_text(provider, 2)
    guarded = get_session_pool().get(SID).adapter
    assert guarded is not connected

    # The open client reads its hooks at each call: no other change here needs
    # a new one.
    _hook("second", "exit 0")
    database.update_hook("guard", enabled=False)
    provider.script(_write_call(folder, "toolu_w2"), Messages.text("Written."))
    await _turn(project_id)
    assert (folder / "out.txt").read_text() == "hello"
    assert get_session_pool().get(SID).adapter is guarded


@pytest.fixture
def hook_reads(monkeypatch):
    """Every read of the before-a-tool hooks; ``fails(n)`` decides if read n fails."""
    real, reads = hook_service._load_db_hooks, SimpleNamespace(count=0, fails=lambda n: False)

    def load(project_id, event):
        if event == "PreToolUse":
            reads.count += 1
            if reads.fails(reads.count):
                raise RuntimeError("database unavailable")
        return real(project_id, event)

    monkeypatch.setattr(hook_service, "_load_db_hooks", load)
    return reads


@SCOPES
async def test_a_guard_blocks_when_only_a_later_read_failed_at_connect(
    provider, project, hook_reads, project_id,
):
    folder = _chat(project, "acceptEdits", project_id)
    _hook("guard", BLOCK)
    hook_reads.fails = lambda n: n > 1
    provider.script(Messages.text("Hello."))
    await _turn(project_id, "hi")

    hook_reads.fails = lambda n: False
    provider.script(_write_call(folder), Messages.text("Blocked."))
    await _turn(project_id)

    assert not (folder / "out.txt").exists()
    assert "guarded" in _result_text(provider, 2)


@SCOPES
async def test_a_client_connected_while_the_hooks_were_unreadable_is_replaced_once_they_are(
    provider, project, hook_reads, project_id,
):
    folder = _chat(project, "acceptEdits", project_id)
    _hook("guard", BLOCK)
    hook_reads.fails = lambda n: True
    adapters = []
    for prompt in ("hi", "still there?", "and now?"):
        provider.script(Messages.text("Hello."))
        await _turn(project_id, prompt)
        adapters.append(get_session_pool().get(SID).adapter)
    assert adapters[0] is adapters[1] is adapters[2]  # no reconnect while it keeps failing

    hook_reads.fails = lambda n: False
    provider.script(_write_call(folder), Messages.text("Blocked."))
    await _turn(project_id)

    assert get_session_pool().get(SID).adapter is not adapters[0]
    assert not (folder / "out.txt").exists()
    assert "guarded" in _result_text(provider, 4)


@SCOPES
async def test_a_turn_reads_the_hooks_once_before_it_starts(provider, project, hook_reads, project_id):
    _chat(project, "acceptEdits", project_id)
    _hook("guard", BLOCK)
    for turn, prompt in enumerate(("hi", "still there?"), start=1):
        provider.script(Messages.text("Hello."))
        await _turn(project_id, prompt)
        assert hook_reads.count == turn


@pytest.mark.parametrize("before, after, expected", [
    (0.0, 0.0, []), (0.0, 60.0, ["hooks"]), (60.0, 60.0, []), (60.0, 305.0, ["hooks"]),
    (305.0, 60.0, []), (60.0, 0.0, []), (None, 0.0, []), (None, 60.0, ["hooks"]),
])
def test_a_client_is_replaced_only_when_its_hooks_need_more_time(before, after, expected):
    old, new = AgentOptions(), AgentOptions()
    if before is not None:
        old.aih_hook_deadline_s = before
    new.aih_hook_deadline_s = after
    assert reconnect_option_names(SessionState(adapter=None, connect_options=old), new) == expected


# ─── Stop hooks ─────────────────────────────────────────────────────────────


@SCOPES
async def test_a_stop_hook_added_to_an_open_chat_sends_the_agent_back_once(
    provider, project, tmp_path, project_id,
):
    _chat(project, "acceptEdits", project_id)
    provider.script(Messages.text("Hello."))
    await _turn(project_id, "hi")
    connected = get_session_pool().get(SID).adapter

    log = tmp_path / "stops.log"
    database.create_hook("stop", "stop", "Stop", "bash", command=(
        f"echo \"$HOOK_STOP_HOOK_ACTIVE\" >> '{log}'; case \"$HOOK_STOP_HOOK_ACTIVE\" in [Tt]rue) ;; "
        "*) echo '{\"decision\": \"block\", \"reason\": \"tests are failing\"}';; esac"
    ))
    provider.script(Messages.text("Done."), Messages.text("Fixed."))
    await _turn(project_id)

    assert log.read_text().lower().split() == ["false", "true"]
    assert len(provider.requests) == 3
    assert "tests are failing" in json.dumps(provider.requests[2].body["messages"])
    assert get_session_pool().get(SID).adapter is connected

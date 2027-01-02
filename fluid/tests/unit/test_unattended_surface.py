"""What an unattended one-shot run puts in front of the model, and what an
attended run keeps exactly as before."""
import asyncio
import io
import json
import os
import signal
import socket
import sys

import pytest
from fluid.cli import __main__ as cli_main
from fluid.cli.__main__ import run_once
from fluid.cli.config import host_of, make_engine, mark_unattended
from fluid.cli.host import Worker
from fluid.cli.prompt import (
    UNATTENDED_DEFERRED_TOOLS,
    PromptProfile,
    compose_base_prompt,
)
from fluid.config.loader import BUILTIN_DEFAULTS
from fluid.config.model import HarnessConfig
from fluid.context.agents import AgentDefinition
from fluid.events import UserTurn
from fluid.store.base import MemoryStore
from fluid.tools.builtins import register_builtins
from fluid.tools.registry import ToolRegistry

from tests.unit.test_tool_loop import ScriptedProvider, _text, _tool

# A stock `fluid chat` / `fluid run` on a terminal: the full standalone surface.
ATTENDED_TOOLS = {
    "AskUser", "Bash", "Edit", "Forget", "GetUsage", "Glob", "Grep",
    "HistoryExpand", "HistorySearch", "Ledger", "ListAgents", "Monitor", "Note",
    "Plan", "Read", "Recall", "Remember", "SendMessage", "Skill", "Swarm",
    "Task", "ToolSearch", "WebFetch", "WebSearch", "Write",
}


def _system(request) -> str:
    if isinstance(request.system, str):
        return request.system
    return "\n".join(str(b.get("text", "")) for b in request.system)


def _config(tmp_path, allowed=None, policy="on_write") -> HarnessConfig:
    return HarnessConfig.from_dict(dict(
        BUILTIN_DEFAULTS, cwd=str(tmp_path), tools={"allowed": allowed, "disallowed": []},
        permission={"approval_policy": policy},
    ))


async def _run(tmp_path, script, allowed=None, policy="on_write"):
    provider = ScriptedProvider(script)
    rc = await run_once(_config(tmp_path, allowed, policy), MemoryStore(), "fix the build",
                        provider=provider, out=io.StringIO())
    assert rc == 0
    return provider


async def test_unattended_run_starts_with_core_tools_and_defers_the_rest(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.StringIO())  # piped: nobody attached
    provider = await _run(tmp_path, [
        _tool("t1", "ToolSearch", json.dumps({"query": "select:Task"})),
        _text("done"),
    ])
    first = {t["name"] for t in provider.requests[0].tools}
    deferred = ATTENDED_TOOLS & UNATTENDED_DEFERRED_TOOLS
    assert deferred == {"Task", "Swarm", "ListAgents", "SendMessage", "Remember",
                        "Recall", "Forget", "Ledger", "GetUsage",
                        "Monitor", "Plan", "Note", "AskUser"}
    assert first == ATTENDED_TOOLS - deferred
    # Still reachable: the deferred catalog names them and ToolSearch loads one.
    catalog = provider.requests[0].messages[-1].text()
    assert all(name in catalog for name in deferred)
    second = {t["name"] for t in provider.requests[1].tools}
    assert second == first | {"Task"}
    # The prompt does not send the model to a tool it cannot see yet.
    system = _system(provider.requests[0])
    for prose in ("Use Swarm", "Use Remember", "Use Task to delegate",
                  "lists what the Task tool can delegate to"):
        assert prose not in system


async def test_a_server_that_must_outlive_the_run_is_started_detached(tmp_path, monkeypatch):
    """A monitored server dies with the run's process, yet the run reported it
    as running."""
    def rules(provider):
        bash = next(t for t in provider.requests[0].tools if t["name"] == "Bash")
        return _system(provider.requests[0]), bash["description"]

    monkeypatch.setattr(sys, "stdin", io.StringIO())
    system, bash = rules(await _run(tmp_path, [_text("done")]))
    assert "Do not rely on a background task after this run ends" in system
    assert "must stay up after this run ends: `(nohup COMMAND > LOG 2>&1 < /dev/null &)`" in bash
    assert "Use Monitor" not in bash and "CLI's own Bash" not in bash
    # Code mode's request carries no Bash description, so its prompt says how.
    assert "(nohup COMMAND" in compose_base_prompt(PromptProfile(attended=False, code_mode=True))

    for allowed in (["Bash", "Monitor"], ["Monitor"]):
        for serves in (True, False):
            provider = await _run(tmp_path, [
                _tool("t1", "Monitor", json.dumps(
                    {"command": "true || npm run dev", "serves": serves})),
                _text("done"), _text("done"),
            ], allowed=allowed, policy="never_ask")
            monitor = next(t for t in provider.requests[0].tools if t["name"] == "Monitor")
            assert "cannot provide a server that must stay up" in monitor["description"]
            receipt = provider.requests[1].messages[-1].content[-1].content[0].text
            assert "do not rely on a Monitor process after it ends" in receipt

    async def answer(event):
        return "eu-west"

    monkeypatch.setattr(cli_main, "tty_question_responder", lambda: answer)
    system, bash = rules(await _run(tmp_path, [_text("done")]))
    assert "nohup" not in system
    assert "untracked. Use Monitor" in bash


@pytest.mark.skipif(sys.platform == "win32", reason="the POSIX form of the command")
async def test_a_detached_server_answers_after_the_run(tmp_path, monkeypatch):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    # Chained, as models write it: the call must not wait for the server.
    command = (f"mkdir -p www && (nohup {sys.executable} -m http.server {port} --bind "
               "127.0.0.1 > server.log 2>&1 < /dev/null & echo $! > server.pid)")
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    await asyncio.wait_for(_run(tmp_path, [
        _tool("t1", "Bash", json.dumps({"command": command, "cwd": str(tmp_path)})),
        _text("done"),
    ], allowed=["Bash"], policy="never_ask"), timeout=20)
    try:
        for _ in range(100):
            with socket.socket() as client:
                if client.connect_ex(("127.0.0.1", port)) == 0:
                    break
            await asyncio.sleep(0.1)
        else:
            raise AssertionError("the server is gone")
    finally:
        os.kill(int((tmp_path / "server.pid").read_text()), signal.SIGTERM)


async def test_the_claude_leg_is_told_which_bash_can_leave_a_server_running():
    """The CLI takes down what its own Bash started, detached or not. The rule
    is on fluid's Bash, so a worker reads it and a session without it is not
    sent to it."""
    from fluid.engine.delegated import DelegatedLoop

    from tests.unit.test_delegated import _cmd

    registry = ToolRegistry()
    register_builtins(registry)
    loop = DelegatedLoop(
        store=MemoryStore(), model="claude-fake", claude_cmd=_cmd(), registry=registry)
    try:
        mark_unattended(loop)
        bash = registry.get("Bash").description
        mark_unattended(loop)
        assert registry.get("Bash").description == bash
    finally:
        await loop.aclose()
    assert "(nohup COMMAND" in bash and "CLI's own Bash starts ends with the run" in bash
    for tools in (frozenset({"Bash", "Read"}), frozenset({"Read"})):
        text = compose_base_prompt(PromptProfile(attended=False, delegated=True, tools=tools))
        assert "anything the CLI's own Bash started, after this run ends" in text
        assert "mcp__fluid_bundled__Bash" not in text


@pytest.mark.parametrize(("claude", "tools", "attended", "expected"), [
    (False, (), False, "(nohup COMMAND"),
    (False, ("Read", "Monitor"), False, "a background task after this run ends."),
    (False, ("Read",), False, None),
    (False, (), True, None),
    (True, (), False, "anything the CLI's own Bash started"),
])
async def test_a_subagent_is_told_what_outlives_the_run(
    tmp_path, claude, tools, attended, expected,
):
    """A worker reads its agent body instead of the base prompt, and here its
    request has no Bash description either."""
    denied = ["mcp__fluid_bundled__Bash"] if claude else []
    definition = AgentDefinition(name="helper", path="", tools=tools) if tools else None
    config = HarnessConfig.from_dict(dict(
        BUILTIN_DEFAULTS, cwd=str(tmp_path), code_mode=not claude,
        tools={"allowed": None, "disallowed": denied},
    ))
    provider = None if claude else ScriptedProvider([_text("done")])
    engine = make_engine(config, MemoryStore(), provider=provider, attended=attended,
                         provider_name="claude" if claude else None)
    host = host_of(engine)
    worker = Worker(task_id="w", kind="task", description="helper")
    child = None
    try:
        child = await host._build_child(definition, worker)
        if claude:
            system = child.system
        else:
            await host._run_child(child, worker.worker_session_id, UserTurn(content="go"))
            request = provider.requests[0]
            assert "Bash" not in {t["name"] for t in request.tools}
            system = _system(request)
    finally:
        if child is not None:
            await child.aclose()
        await host.aclose()
        await engine.aclose()
    if expected:
        assert system.count(expected) == 1
        assert ("nohup" in system) == ("nohup" in expected)
    else:
        assert "after this run ends" not in system


async def test_an_allowed_tool_stays_loaded_when_toolsearch_is_not_allowed(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    provider = await _run(tmp_path, [_text("done")], allowed=["Bash", "Task"])
    assert {t["name"] for t in provider.requests[0].tools} == {"Bash", "Task"}
    assert "Use Task to delegate" in _system(provider.requests[0])


async def test_a_restricted_surface_with_toolsearch_still_defers(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    provider = await _run(tmp_path, [_text("done")], allowed=["Bash", "Task", "ToolSearch"])
    assert {t["name"] for t in provider.requests[0].tools} == {"Bash", "ToolSearch"}
    assert "Task" in provider.requests[0].messages[-1].text()  # the deferred catalog
    assert "Use Task to delegate" not in _system(provider.requests[0])


def _write_agent(tmp_path) -> None:
    agents = tmp_path / ".agents" / "agents"
    agents.mkdir(parents=True)
    (agents / "reviewer.md").write_text(
        "---\nname: reviewer\ndescription: Reviews a diff for bugs.\n---\nYou review diffs.\n",
        encoding="utf-8",
    )


async def test_configured_agent_types_keep_task_loaded(tmp_path, monkeypatch):
    """The prompt's agent-types list is Task's only roster, so a run that
    lists agent types carries Task's schema from the first request."""
    _write_agent(tmp_path)
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    provider = await _run(tmp_path, [_text("done")])
    first = provider.requests[0]
    system = _system(first)
    assert "# Available agent types" in system
    assert "- reviewer: Reviews a diff for bugs." in system
    tools = {t["name"] for t in first.tools}
    assert "Task" in tools
    assert tools == ATTENDED_TOOLS - (UNATTENDED_DEFERRED_TOOLS - {"Task"})
    assert "Use Task to delegate" in system
    task = next(t for t in first.tools if t["name"] == "Task")
    assert "Monitor's job" not in task["description"]


async def test_attended_run_keeps_the_full_tool_list(tmp_path, monkeypatch):
    async def answer(event):
        return "eu-west"

    monkeypatch.setattr(cli_main, "tty_question_responder", lambda: answer)
    provider = await _run(tmp_path, [_text("done")])
    assert {t["name"] for t in provider.requests[0].tools} == ATTENDED_TOOLS

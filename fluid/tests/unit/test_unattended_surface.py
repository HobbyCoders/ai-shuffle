"""What an unattended one-shot run puts in front of the model, and what an
attended run keeps exactly as before."""
import io
import json
import sys

from fluid.cli import __main__ as cli_main
from fluid.cli.__main__ import run_once
from fluid.cli.prompt import UNATTENDED_DEFERRED_TOOLS
from fluid.config.loader import BUILTIN_DEFAULTS
from fluid.config.model import HarnessConfig
from fluid.store.base import MemoryStore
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


def _config(tmp_path, allowed=None) -> HarnessConfig:
    return HarnessConfig.from_dict(dict(
        BUILTIN_DEFAULTS, cwd=str(tmp_path), tools={"allowed": allowed, "disallowed": []},
    ))


async def _run(tmp_path, script, allowed=None):
    provider = ScriptedProvider(script)
    rc = await run_once(_config(tmp_path, allowed), MemoryStore(), "fix the build",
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
    assert "Background tasks stop when this run ends." in system
    assert "nohup COMMAND > LOG 2>&1 < /dev/null &" in system
    assert "stay up after this run ends" in bash and "Use Monitor" not in bash
    provider = await _run(tmp_path, [_text("done")], allowed=["Bash", "Monitor"])
    monitor = next(t for t in provider.requests[0].tools if t["name"] == "Monitor")
    assert "stops when the run ends" in monitor["description"]

    async def answer(event):
        return "eu-west"

    monkeypatch.setattr(cli_main, "tty_question_responder", lambda: answer)
    system, bash = rules(await _run(tmp_path, [_text("done")]))
    assert "nohup" not in system
    assert "untracked. Use Monitor" in bash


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


async def test_attended_run_keeps_the_full_tool_list(tmp_path, monkeypatch):
    async def answer(event):
        return "eu-west"

    monkeypatch.setattr(cli_main, "tty_question_responder", lambda: answer)
    provider = await _run(tmp_path, [_text("done")])
    assert {t["name"] for t in provider.requests[0].tools} == ATTENDED_TOOLS

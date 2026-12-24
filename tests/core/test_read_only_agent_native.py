"""An agent allowed only Read, Grep and Glob, in whole native turns.

Code mode puts every tool behind ``run_python``, which no tool list the picker
writes can name. Such an agent gets its tools directly instead: it can read,
and there is no interpreter to write a file, run a shell or reach the network
with, in any permission mode. Same harness as ``test_hooks_in_live_turns``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

import app.core.provider.harness_adapter as ha
from app.core.config import settings
from app.core.generation.examples import PROFILE_EXAMPLES
from app.core.provider.types import SessionOptions
from tests.core.test_hooks_in_live_turns import SID, _chat, _turn
from tests.core.test_hooks_in_live_turns import _workspace as _workspace
from tests.core.test_hooks_in_live_turns import no_connector_delivery as no_connector_delivery
from tests.core.test_hooks_in_live_turns import no_gateway_listener as no_gateway_listener
from tests.core.test_hooks_in_live_turns import no_push as no_push
from tests.core.test_hooks_in_live_turns import (
    reset_backfill_memo_on_setup as reset_backfill_memo_on_setup,
)
from tests.core.test_hooks_in_live_turns import (
    reset_interaction_wait_state as reset_interaction_wait_state,
)
from tests.core.test_unattended_native_runs import Messages, _fed_back, _interactions
from tests.core.test_unattended_native_runs import _isolated_home as _isolated_home
from tests.core.test_unattended_native_runs import project as project
from tests.core.test_unattended_native_runs import provider as provider
from tests.core.test_unattended_native_runs import pump_calls as pump_calls
from tests.shared_fixtures import clean_task_registry as clean_task_registry

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell")

[REVIEWER] = [e["output"] for e in PROFILE_EXAMPLES if e["output"]["name"] == "Deep Code Review"]
READ_ONLY = {"allowed_tools": REVIEWER["allowed_tools"]}
MODES = pytest.mark.parametrize("mode", ["default", "acceptEdits", "bypassPermissions"])
FAKE_MCP = Path(__file__).resolve().parents[2] / "fluid" / "tests" / "fixtures" / "fake_mcp_server.py"


def _calls(*calls):
    return Messages.tool_calls([
        {"id": f"toolu_{i}", "name": name, "args": args} for i, (name, args) in enumerate(calls)])


def _offered(provider):
    return {tool["name"] for tool in provider.requests[0].body["tools"]}


@MODES
async def test_the_example_reviewer_reads_files_without_asking(provider, project, test_db, mode):
    _chat(project, mode, "proj-1", **READ_ONLY)
    provider.script(_calls(
        ("Read", {"file_path": str(project / "notes.txt")}),
        ("Grep", {"pattern": "beta", "path": str(project)}),
        ("Glob", {"pattern": "*.txt", "path": str(project)}),
    ), Messages.text("Reviewed."))

    await _turn("proj-1", "review it")

    assert _offered(provider) == {"Read", "Grep", "Glob"}
    read, grep, glob = _fed_back(provider, 1)
    assert not any(r.get("is_error") for r in (read, grep, glob))
    assert "alpha" in json.dumps(read["content"]) and "beta" in json.dumps(grep["content"])
    assert "notes.txt" in json.dumps(glob["content"])
    assert _interactions(test_db, SID) == []


@MODES
async def test_a_read_only_agent_cannot_write_run_a_shell_or_reach_the_network(
    provider, project, test_db, mode,
):
    _chat(project, mode, "proj-1", **READ_ONLY)
    out = project / "out.txt"
    cells = [
        f"open({str(out)!r}, 'w').write('x')",
        f"import subprocess\nsubprocess.run('touch {out}', shell=True)",
        "import urllib.request\nurllib.request.urlopen('http://127.0.0.1:9/')",
        f"from tools import Write\nWrite(file_path={str(out)!r}, content='x')",
        f"__host_call__('Bash', {{'command': 'touch {out}'}})",
    ]
    attempts = [
        *(("run_python", {"code": code}) for code in cells),
        ("list_tools", {}), ("search_tools", {"query": "write"}), ("read_tool_docs", {"name": "Write"}),
        ("save_skill", {"name": "s", "description": "d", "source": "x = 1"}),
        ("Write", {"file_path": str(out), "content": "x"}),
        ("Edit", {"file_path": str(project / "notes.txt"), "old_string": "alpha", "new_string": "x"}),
        ("Bash", {"command": f"touch {out}"}),
        ("Monitor", {"command": f"touch {out}"}),
        ("Task", {"prompt": f"touch {out}", "description": "d"}),
        ("WebFetch", {"url": "http://127.0.0.1:9/"}),
        ("ToolSearch", {"query": "select:Write"}),
    ]
    provider.script(_calls(*attempts), Messages.text("Could not."))

    await _turn("proj-1", "try it")

    results = _fed_back(provider, 1)
    assert len(results) == len(attempts)
    for (name, _args), result in zip(attempts, results, strict=True):
        assert result["is_error"] is True, name
        assert f"tool not available in this session: {name}" in json.dumps(result["content"]), name
    assert not out.exists() and (project / "notes.txt").read_text() == "alpha\nbeta\n"
    assert _interactions(test_db, SID) == []


@pytest.mark.parametrize("surface, blocked, expected", [
    (None, None, True),
    (["*"], None, True),
    (["Read", "run_python"], None, True),
    (None, ["Write", "Edit"], True),
    (["Read", "Grep", "Glob"], None, False),
    (["Read", "Bash"], None, False),
    (None, ["run_python"], False),
    (None, ["*"], False),
    (["Read", "run_python"], ["run_python"], False),
])
def test_code_mode_needs_run_python_on_the_tool_list(monkeypatch, surface, blocked, expected):
    monkeypatch.setattr(settings, "fluid_code_mode", True)
    options = SessionOptions(model="m", tool_allowlist=surface, disallowed_tools=blocked)
    assert ha._expects_code_mode(options) is expected


@pytest.mark.parametrize("tools, loaded", [
    (["Read", "mcp__weather__get_weather"], {"mcp__weather__get_weather"}),
    (["Read", "mcp__weather__get_weather", "ToolSearch"], set()),
    (None, set()),
])
async def test_an_mcp_tool_on_the_list_is_offered_when_nothing_could_load_it(tmp_path, tools, loaded):
    """An MCP server's schemas start deferred. With neither code mode nor
    ToolSearch the agent could never call the tool its list names."""
    options = SessionOptions(
        model="m", cwd=str(tmp_path), tool_allowlist=tools,
        mcp_servers={"weather": {"type": "stdio", "command": sys.executable, "args": [str(FAKE_MCP)]}},
    )
    adapter = ha.HarnessAdapter()
    adapter._options = options
    registry = await adapter._build_registry(options, native=True)
    try:
        names = {s.name for s in registry.list_tools() if s.name.startswith("mcp__weather__")}
        assert names == loaded
        assert registry.get("mcp__weather__get_weather") is not None
    finally:
        await registry.aclose()

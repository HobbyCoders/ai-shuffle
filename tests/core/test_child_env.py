"""Worker interpreter settings belong to the worker, not project subprocesses."""
import json
import os
import subprocess
import sys

import pytest

from app.core.hook_executor import hook_base_env
from app.core.process_tree import child_env
from app.core.terminals import shell_environment


@pytest.mark.parametrize("surface", ["monitor", "terminal", "hook"])
def test_child_env_surfaces_drop_worker_python_settings(monkeypatch, tmp_path, surface):
    names = ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")
    for name in names:
        monkeypatch.setenv(name, "worker-runtime-must-not-leak")
    # Monitor shells use process_tree.child_env; terminals have a stricter
    # credential policy; plugin hooks use hook_base_env.
    env = {"monitor": child_env, "terminal": lambda: shell_environment("bash", "/bin/bash"),
           "hook": hook_base_env}[surface]()
    probe = "import os, json; print(json.dumps({k: os.environ.get(k) for k in " + repr(names) + "}))"
    result = subprocess.run([sys.executable, "-c", probe], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == dict.fromkeys(names)


LIVE_DATA = {
    "DATA_DIR": "/live/data", "SHUFFLE_CONTAINER_UPDATES": "/live/data/application-updates",
    "SHUFFLE_UPDATE_POLICY_FILE": "/live/update-policy.json",
}
# Reports only these names, so a failure never shows the rest of the environment.
CONTROL = {"LIVE_DATA_CONTROL": "seen"}
_PROBE = """import json, os, pathlib
names = %r
pathlib.Path(__file__).with_suffix(".json").write_text(json.dumps({k: os.environ[k] for k in names if k in os.environ}))
"""


@pytest.fixture
def probe(monkeypatch, tmp_path):
    """The running app's own names, and a script that records which of them it got."""
    monkeypatch.delenv("FLUID_CHILD_ENV_PASSTHROUGH", raising=False)
    for name, value in {**LIVE_DATA, **CONTROL}.items():
        monkeypatch.setenv(name, value)
    script = tmp_path / "probe.py"
    script.write_text(_PROBE % [*LIVE_DATA, *CONTROL])
    return script


def _command(probe):
    return f'"{sys.executable}" "{probe}"'


async def _monitor(probe, monkeypatch):
    import asyncio

    from app.core import process_ledger
    from app.mcp import builtin_tools

    monkeypatch.setattr(process_ledger, "record_process", lambda *args, **kwargs: None)
    task = await builtin_tools._spawn_background(_command(probe), str(probe.parent), None)
    try:
        await asyncio.wait_for(task._reader_task, 10)
    finally:
        builtin_tools._background_tasks.pop(task.task_id, None)


async def _app_hook(probe, monkeypatch):
    from app.core.hook_executor import execute_bash_hook

    await execute_bash_hook({"command": _command(probe)}, {})


async def _app_guard_hook(probe, monkeypatch):
    from app.core.hook_service import _execute_db_bash_hook

    await _execute_db_bash_hook({"command": _command(probe)}, {}, str(probe.parent))


async def _plugin_hook(probe, monkeypatch):
    from app.core.hook_service import execute_plugin_hook

    await execute_plugin_hook({"command": _command(probe)}, {}, str(probe.parent))


async def _node_plugin(probe, monkeypatch):
    from app.mcp import node_worker

    start = node_worker.asyncio.create_subprocess_exec

    async def run_probe(*args, env, **kwargs):
        process = await start(sys.executable, str(probe), env=env)
        await process.wait()
        raise RuntimeError("probe ran in place of node")

    monkeypatch.setattr(node_worker.asyncio, "create_subprocess_exec", run_probe)
    with pytest.raises(RuntimeError, match="in place of node"):
        await node_worker.NodeWorker("worker.mjs")._start()


@pytest.mark.parametrize("route", [_monitor, _app_hook, _app_guard_hook, _plugin_hook, _node_plugin],
                         ids=lambda route: route.__name__.strip("_"))
async def test_agent_routes_do_not_see_the_running_apps_data(route, probe, monkeypatch):
    """#2439: a script run from a checkout reached the live database this way."""
    await route(probe, monkeypatch)
    assert json.loads(probe.with_suffix(".json").read_text()) == CONTROL


def test_the_owners_terminal_keeps_the_apps_data_folders(probe):
    """Only the owner can open one, and maintenance commands run there."""
    env = shell_environment("bash", "/bin/bash")
    assert {**LIVE_DATA, **CONTROL}.items() <= env.items()
    # The Claude sign-in has its own PTY, and that is not the owner's shell.
    from app.core.claude_cli_login import _login_env

    assert not LIVE_DATA.keys() & _login_env({}).keys()


def test_child_env_git_clone_does_not_reintroduce_worker_python_env(monkeypatch, tmp_path):
    from unittest.mock import Mock
    from app.core.git_service import GitService

    names = {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"}
    for name in names:
        monkeypatch.setenv(name, "worker-runtime")
    service = GitService()
    run = Mock(return_value=subprocess.CompletedProcess([], 1, "", "test refusal"))
    monkeypatch.setattr(service, "_run_git", run)
    service.clone_repo(str(tmp_path), "https://example.com/project.git")
    assert not names & run.call_args.kwargs["env"].keys()


def test_child_env_monitor_explicit_project_overlay_survives(monkeypatch):
    names = {"PYTHONPATH": "project-python", "PYTHONHOME": "project-home", "VIRTUAL_ENV": "project-venv"}
    for name in names:
        monkeypatch.setenv(name, "worker-runtime")
    assert names.items() <= child_env(names).items()


def test_child_env_monitor_shells_get_the_agent_git_settings(monkeypatch):
    """A shell the app starts for an agent (Monitor, a background command)
    runs model-chosen commands like the Bash tool does, so it gets the same
    git settings: a planted bare-shaped folder is not a repository and no
    config file can name a program for a status read."""
    from fluid.tools.child_env import AGENT_GIT_CONFIG

    for name in [n for n in os.environ if n.startswith("GIT_CONFIG_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "safe.bareRepository")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "all")

    env = child_env()
    count = int(env["GIT_CONFIG_COUNT"])
    entries = [(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(count)]
    # Ours go after the inherited entry, and git uses the last one for a key.
    assert entries == [("safe.bareRepository", "all"), *AGENT_GIT_CONFIG]

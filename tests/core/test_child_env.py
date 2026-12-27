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
_PRINT_LIVE_DATA = (
    "import os, json; print('seen=' + json.dumps({k: v for k, v in os.environ.items() if '/live/' in v}))"
)


@pytest.mark.parametrize("surface", ["monitor", "terminal", "hook"])
def test_agent_surfaces_do_not_see_the_running_apps_data(monkeypatch, tmp_path, surface):
    """#2439: a script run from a checkout reached the live database this way."""
    for name, value in LIVE_DATA.items():
        monkeypatch.setenv(name, value)
    env = {"monitor": child_env, "terminal": lambda: shell_environment("bash", "/bin/bash"),
           "hook": hook_base_env}[surface]()
    result = subprocess.run([sys.executable, "-c", _PRINT_LIVE_DATA], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=10)
    assert result.stdout.strip() == "seen={}", result.stderr
    # The app itself keeps its own folder.
    assert LIVE_DATA.items() <= dict(os.environ).items()


async def test_a_real_monitor_shell_does_not_see_the_running_apps_data(monkeypatch, tmp_path):
    import asyncio

    from app.core import process_ledger
    from app.mcp import builtin_tools

    for name, value in LIVE_DATA.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(process_ledger, "record_process", lambda *args, **kwargs: None)
    script = tmp_path / "probe.py"
    script.write_text(_PRINT_LIVE_DATA)
    task = await builtin_tools._spawn_background(f'"{sys.executable}" "{script}"', str(tmp_path), None)
    try:
        await asyncio.wait_for(task._reader_task, 10)
        assert "seen={}" in [line.rstrip("\r") for line in task.lines]
    finally:
        builtin_tools._background_tasks.pop(task.task_id, None)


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

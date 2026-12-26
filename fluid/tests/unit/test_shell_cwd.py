"""The ``cwd`` of a Bash or Monitor call is one folder for the check and the run.

A host serves many sessions from one process, so a relative ``cwd`` must start
from the session's folder. It started from the process's own, which for an
installed app is its install folder: ``npm ci`` with ``cwd="frontend"``
replaced the app's dependencies (#2336). Every test here runs with the process
in another folder that has the same subfolders.
"""

from __future__ import annotations

import asyncio
import ntpath
import os
import sys
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace

import pytest

from fluid.cli.host import CliHost
from fluid.permissions.engine import PermissionEngine
from fluid.permissions.rules import Rule
from fluid.tools import bash_file_guard
from fluid.tools import shell as shell_mod
from fluid.tools.builtins import read
from fluid.tools.builtins.bash import SPEC as BASH_SPEC
from fluid.tools.builtins.bash import handler as bash_handler
from fluid.tools.registry import ToolCtx, ToolOutcome, ToolRegistry
from fluid.tools.shell import shell_cwd

PRINT_CWD = f'"{sys.executable}" -c "import os; print(os.getcwd())"'


@pytest.fixture
def folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The session's checkout, and the process's own folder shaped like it."""
    checkout, install = tmp_path / "checkout", tmp_path / "install"
    for root in (checkout, install):
        (root / "frontend").mkdir(parents=True)
    monkeypatch.chdir(install)
    return SimpleNamespace(checkout=checkout, install=install)


async def _bash(command: str, session: Path, cwd: str | None) -> ToolOutcome:
    call = {"command": command} | ({} if cwd is None else {"cwd": cwd})
    return await bash_handler(call, ToolCtx(cwd=str(session)))


async def _monitor(command: str, session: Path, cwd: str | None) -> ToolOutcome:
    """The CLI host's Monitor, waited for: its output or its refusal."""
    host = CliHost(config=None, store=None)
    call = {"command": command} | ({} if cwd is None else {"cwd": cwd})
    started = await host.monitor_spawn(call, ToolCtx(cwd=str(session)))
    if isinstance(started, ToolOutcome):
        assert host.workers == {}
        return started
    worker = host.workers[started.task_id]
    await asyncio.wait_for(worker.task, 30)
    return ToolOutcome(text=worker.output())


TOOLS = pytest.mark.parametrize("run", [_bash, _monitor], ids=["Bash", "Monitor"])


@TOOLS
@pytest.mark.parametrize("case", ["omitted", "relative", "absolute", "dot", "parent"])
async def test_the_command_starts_in_the_folder_the_call_names(folders, run, case) -> None:
    session, cwd, expected = {
        "omitted": (folders.checkout, None, folders.checkout),
        "relative": (folders.checkout, "frontend", folders.checkout / "frontend"),
        "absolute": (folders.checkout, str(folders.install), folders.install),
        "dot": (folders.checkout, ".", folders.checkout),
        "parent": (folders.checkout / "frontend", "..", folders.checkout),
    }[case]
    out = await run(PRINT_CWD, session, cwd)
    assert not out.is_error, out.text
    assert os.path.realpath(out.text.strip()) == os.path.realpath(expected)


@TOOLS
@pytest.mark.parametrize("cwd", ["only-in-install", "~", "~/frontend", "$HOME"])
async def test_a_relative_folder_that_is_missing_runs_nothing(folders, run, cwd) -> None:
    (folders.install / "only-in-install").mkdir()
    out = await run("echo ran > proof.txt", folders.checkout, cwd)
    assert out.is_error
    assert "Nothing was run" in out.text and os.path.join(str(folders.checkout), cwd) in out.text
    assert list(folders.checkout.parent.rglob("proof.txt")) == []


@TOOLS
async def test_a_relative_cwd_without_a_session_folder_is_refused(folders, run) -> None:
    out = await run(PRINT_CWD, "", "frontend")
    assert out.is_error and "Pass an absolute path" in out.text


@TOOLS
async def test_parent_of_a_link_is_the_folder_the_kernel_opens(folders, run, requires_symlinks) -> None:
    """``link/..`` is the target's parent, not the folder holding the link."""
    target = folders.install / "elsewhere" / "deep"
    target.mkdir(parents=True)
    (folders.checkout / "link").symlink_to(target, target_is_directory=True)
    out = await run(PRINT_CWD, folders.checkout, "link/..")
    assert out.text.strip() == os.path.realpath(target.parent)
    assert shell_cwd("link/..", str(folders.checkout)) == os.path.realpath(target.parent)


def test_windows_paths_never_lean_on_the_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shell_mod, "PurePath", PureWindowsPath)
    monkeypatch.setattr(shell_mod, "os", SimpleNamespace(
        path=ntpath, fspath=os.fspath, PathLike=os.PathLike))
    session = "D:\\work\\repo"
    assert shell_cwd("frontend/src", session) == "D:\\work\\repo\\frontend\\src"
    assert shell_cwd("..\\other", session) == "D:\\work\\other"
    for absolute in ("C:\\other", "C:/other", "\\\\server\\share\\x"):
        assert shell_cwd(absolute, session) == absolute
    # Rooted without a drive: the session's drive, not the process's.
    assert shell_cwd("\\other", session) == "D:\\other"
    # Relative to a drive's current folder, which is process state.
    assert shell_cwd("C:sub", session) is None
    assert shell_cwd("D:sub", session) is None


# ── The permission check reads the same folder ──


def _decision(command: str, cwd: str, session: Path) -> str:
    return PermissionEngine("on_write").decide(
        BASH_SPEC, {"command": command, "cwd": cwd}, cwd=str(session)).decision


def test_a_relative_cwd_is_rated_where_the_command_runs(folders, requires_symlinks) -> None:
    """A harmless folder of that name under the process must not vouch for the
    session's one, nor the other way round."""
    secrets = folders.checkout.parent / ".aws"
    secrets.mkdir()
    (folders.checkout / "conf").symlink_to(secrets, target_is_directory=True)
    (folders.install / "conf").mkdir()
    assert _decision("cat credentials", "conf", folders.checkout) == "ask"
    assert _decision("cat credentials", "conf", folders.install) == "allow"
    # Padding is part of the name for the kernel, so it is for the check.
    (folders.checkout / "conf ").symlink_to(secrets, target_is_directory=True)
    (folders.checkout / "conf").unlink()
    (folders.checkout / "conf").mkdir()
    assert _decision("cat credentials", "conf ", folders.checkout) == "ask"


def test_a_folder_the_check_cannot_place_asks(folders) -> None:
    engine = PermissionEngine("on_write")
    call = {"command": "ls", "cwd": "frontend"}
    assert engine.decide(BASH_SPEC, call).decision == "ask"
    assert engine.decide(BASH_SPEC, call, cwd=str(folders.checkout)).decision == "allow"


def test_the_file_guard_asks_the_rules_about_the_file_the_command_opens(folders) -> None:
    """A denied Read is not suggested in place of the command."""
    registry = ToolRegistry()
    registry.register_builtin(read.SPEC, read.handler)
    denied = str(folders.checkout / "frontend" / "private.txt")
    permissions = PermissionEngine("on_write", rules=[
        Rule(tool="Read", decision="deny", input_globs={"file_path": denied})])
    ctx = ToolCtx(cwd=str(folders.checkout))

    def guard(cwd: str) -> str | None:
        return bash_file_guard.guard_input(
            "Bash", {"command": "cat private.txt", "cwd": cwd}, registry, ctx, permissions=permissions)

    assert guard("frontend") is None
    assert "Use Read" in guard(".")

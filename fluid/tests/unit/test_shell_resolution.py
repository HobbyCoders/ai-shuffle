"""Shell resolution for the Bash/Monitor tools (fluid.tools.shell)."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest

from fluid.context.environment import environment_block
from fluid.tools import shell as shell_mod
from fluid.tools.builtins.bash import handler as bash_handler
from fluid.tools.registry import ToolCtx
from fluid.tools.shell import ShellInfo, describe, resolve_shell


@pytest.fixture(autouse=True)
def _fresh_cache():
    resolve_shell.cache_clear()
    yield
    resolve_shell.cache_clear()


@pytest.fixture()
def windows_env(monkeypatch: pytest.MonkeyPatch):
    """Pretend to be Windows with no Git install anywhere."""
    monkeypatch.setattr(shell_mod.sys, "platform", "win32")
    monkeypatch.setattr(shell_mod.os, "name", "nt")
    for var in ("FLUID_SHELL", "ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("COMSPEC", r"C:\Windows\System32\cmd.exe")
    monkeypatch.setattr(shutil, "which", lambda *_a, **_k: None)


def test_override_path_wins(windows_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fake = tmp_path / "bash.exe"
    fake.write_bytes(b"")
    monkeypatch.setenv("FLUID_SHELL", str(fake))
    info = resolve_shell()
    assert info.name == "git-bash"
    assert info.argv_prefix == (str(fake), "-c")
    assert str(fake) in describe(info)
    assert "POSIX" in describe(info)


def test_system32_bash_is_skipped(windows_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    wsl_dir = tmp_path / "Windows" / "System32"
    wsl_dir.mkdir(parents=True)
    wsl = wsl_dir / "bash.exe"
    wsl.write_bytes(b"")
    monkeypatch.setattr(shutil, "which", lambda *_a, **_k: str(wsl))
    info = resolve_shell()
    assert info.name == "cmd"


def test_falls_back_to_cmd(windows_env):
    info = resolve_shell()
    assert info.name == "cmd"
    assert info.argv_prefix == (r"C:\Windows\System32\cmd.exe", "/d", "/s", "/c")
    assert describe(info).startswith("cmd.exe")
    assert "cmd syntax" in describe(info)


def test_path_bash_is_used_when_program_files_missing(
    windows_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    git_bash = tmp_path / "Git" / "bin" / "bash.exe"
    git_bash.parent.mkdir(parents=True)
    git_bash.write_bytes(b"")
    monkeypatch.setattr(shutil, "which", lambda *_a, **_k: str(git_bash))
    assert resolve_shell().name == "git-bash"


def test_resolve_is_cached(windows_env):
    assert resolve_shell() is resolve_shell()


def test_environment_block_names_resolved_shell(tmp_path: Path):
    info = resolve_shell()
    block = environment_block(tmp_path)
    line = next(ln for ln in block.splitlines() if ln.startswith("Shell:"))
    assert line == f"Shell: {describe(info)}"
    assert info.path in line


@pytest.mark.skipif(sys.platform != "win32", reason="Git Bash lookup is Windows-only")
def test_this_machine_resolves_git_bash_when_installed():
    info = resolve_shell()
    assert info.name in {"git-bash", "cmd"}
    assert os.path.isfile(info.path) or info.name == "cmd"


@pytest.mark.asyncio
async def test_bash_tool_runs_posix_syntax(tmp_path: Path):
    info = resolve_shell()
    if not info.posix:
        pytest.skip("no POSIX shell available on this machine")
    out = await bash_handler(
        {"command": "echo $0 && printf 'a\\nb\\n' | wc -l"}, ToolCtx(cwd=str(tmp_path))
    )
    assert not out.is_error, out.text
    lines = [ln.strip() for ln in out.text.strip().splitlines()]
    assert lines[-1] == "2"


@pytest.mark.asyncio
async def test_bash_tool_mkdir_p_and_cwd(tmp_path: Path):
    if not resolve_shell().posix:
        pytest.skip("no POSIX shell available on this machine")
    out = await bash_handler(
        {"command": "mkdir -p notes && printf 'x' > notes/a.txt && cat notes/a.txt"},
        ToolCtx(cwd=str(tmp_path)),
    )
    assert not out.is_error, out.text
    assert (tmp_path / "notes" / "a.txt").read_text() == "x"


def test_describe_posix_shape():
    info = ShellInfo(name="posix", path="/bin/sh", argv_prefix=("/bin/sh", "-c"))
    assert describe(info) == "/bin/sh (the Bash tool uses POSIX shell syntax)"


# ── POSIX: a deliberate interactive shell is kept, otherwise bash when installed ──


def _file(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    return str(path)


@pytest.fixture()
def posix_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """No ``$SHELL``, no bash on PATH and none at the fixed locations.

    Returns a function that installs a bash: on PATH (``which``) or at the
    first fixed location (``fallback``)."""
    monkeypatch.delenv("SHELL", raising=False)
    monkeypatch.setattr(shutil, "which", lambda *_a, **_k: None)
    missing = str(tmp_path / "absent" / "bash")
    monkeypatch.setattr(shell_mod, "_BASH_FALLBACKS", (missing, missing))

    def install(where: str) -> str:
        bash = _file(tmp_path / where / "bash")
        if where == "which":
            monkeypatch.setattr(
                shutil, "which", lambda name, *_a, **_k: bash if name == "bash" else None
            )
        else:
            monkeypatch.setattr(shell_mod, "_BASH_FALLBACKS", (bash, missing))
        return bash

    return install


def _resolved(path: str) -> ShellInfo:
    return ShellInfo(name="posix", path=path, argv_prefix=(path, "-c"))


@pytest.mark.parametrize("where", ["which", "fallback"])
def test_posix_without_shell_uses_installed_bash(posix_env, where):
    bash = posix_env(where)
    assert shell_mod._resolve_posix() == _resolved(bash)


@pytest.mark.parametrize("name", ["sh", "dash", "ash", "fish", "nu"])
def test_posix_non_interactive_or_foreign_shell_gives_way_to_bash(
    posix_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
):
    monkeypatch.setenv("SHELL", _file(tmp_path / "usr" / name))
    bash = posix_env("which")
    assert shell_mod._resolve_posix() == _resolved(bash)


def test_posix_missing_shell_file_gives_way_to_bash(
    posix_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("SHELL", str(tmp_path / "gone" / "zsh"))
    bash = posix_env("fallback")
    assert shell_mod._resolve_posix() == _resolved(bash)


@pytest.mark.parametrize("name", ["bash", "zsh", "ksh"])
def test_posix_interactive_shell_is_kept_even_with_bash_installed(
    posix_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
):
    chosen = _file(tmp_path / "chosen" / name)
    monkeypatch.setenv("SHELL", chosen)
    posix_env("which")
    assert shell_mod._resolve_posix() == _resolved(chosen)


@pytest.mark.parametrize(
    ("shell_var", "expected"),
    [
        (None, "/bin/sh"),
        ("dash", "dash"),  # a Bourne-style $SHELL that exists is still used
        ("ash", "ash"),
        ("sh", "sh"),
        ("fish", "/bin/sh"),
        ("missing-zsh", "/bin/sh"),
    ],
)
def test_posix_without_bash_keeps_todays_result(
    posix_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell_var, expected
):
    if shell_var == "missing-zsh":
        monkeypatch.setenv("SHELL", str(tmp_path / "gone" / "zsh"))
    elif shell_var is not None:
        path = _file(tmp_path / "usr" / shell_var)
        monkeypatch.setenv("SHELL", path)
        expected = path if expected == shell_var else expected
    assert shell_mod._resolve_posix() == _resolved(expected)


def test_posix_bash_must_be_an_absolute_regular_file(
    posix_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A ``bash`` directory on PATH, or one PATH finds through a relative
    entry, is not used: the fixed location is."""
    (tmp_path / "dir" / "bash").mkdir(parents=True)
    found = iter([str(tmp_path / "dir" / "bash"), os.path.join("rel", "bash")])
    bash = posix_env("fallback")
    monkeypatch.setattr(shutil, "which", lambda *_a, **_k: next(found))
    assert shell_mod._resolve_posix() == _resolved(bash)
    assert shell_mod._resolve_posix() == _resolved(bash)


def test_posix_resolution_is_what_resolve_shell_returns_off_windows(
    posix_env, monkeypatch: pytest.MonkeyPatch
):
    bash = posix_env("which")
    monkeypatch.setattr(shell_mod.sys, "platform", "linux")
    monkeypatch.setattr(shell_mod.os, "name", "posix")
    info = resolve_shell()
    assert info == _resolved(bash)
    assert shell_mod._is_bash(info)
    assert describe(info).startswith(f"{bash} (")

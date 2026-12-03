"""Which shell runs Bash and Monitor commands.

Models write POSIX shell far more reliably than cmd.exe, and the read-only
classifier in ``bash_risk`` parses POSIX syntax. Claude Code runs its Bash tool
through Git Bash on Windows for the same reason, so fluid does too: when Git
Bash is installed, commands go through ``bash.exe -c``; only when it is missing
do they fall back to ``cmd.exe``. On POSIX the user's ``$SHELL`` is used when it
is a Bourne-style shell, otherwise ``/bin/sh``.

:func:`resolve_shell` is cached for the process; :func:`describe` renders the
``Shell:`` line of the environment block so the prompt always names the shell
that actually runs, with the syntax the model should write for it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

ENV_OVERRIDE = "FLUID_SHELL"

_POSIX_SHELL_NAMES = {"sh", "bash", "zsh", "dash", "ash", "ksh"}


@dataclass(frozen=True)
class ShellInfo:
    """How to launch a command string: ``argv_prefix + [command]``."""

    name: str  # "posix" | "git-bash" | "cmd"
    path: str
    argv_prefix: tuple[str, ...]

    @property
    def posix(self) -> bool:
        return self.name != "cmd"


def _is_wsl_bash(candidate: str) -> bool:
    """``System32\\bash.exe`` is the WSL launcher, not a shell for this host."""
    parts = [p.lower() for p in Path(candidate).parts]
    return "system32" in parts


def _windows_candidates() -> list[str]:
    env = os.environ
    found: list[str] = []
    override = env.get(ENV_OVERRIDE)
    if override:
        found.append(override)
    for root_var in ("ProgramFiles", "ProgramFiles(x86)"):
        root = env.get(root_var)
        if root:
            found.append(os.path.join(root, "Git", "bin", "bash.exe"))
    local = env.get("LOCALAPPDATA")
    if local:
        found.append(os.path.join(local, "Programs", "Git", "bin", "bash.exe"))
    on_path = shutil.which("bash.exe") or shutil.which("bash")
    if on_path:
        found.append(on_path)
    return found


def _resolve_windows() -> ShellInfo:
    for candidate in _windows_candidates():
        if _is_wsl_bash(candidate):
            continue
        if os.path.isfile(candidate):
            return ShellInfo(name="git-bash", path=candidate, argv_prefix=(candidate, "-c"))
    comspec = os.environ.get("COMSPEC") or "cmd.exe"
    return ShellInfo(name="cmd", path=comspec, argv_prefix=(comspec, "/d", "/s", "/c"))


def _resolve_posix() -> ShellInfo:
    user_shell = os.environ.get("SHELL") or ""
    if (
        user_shell
        and os.path.basename(user_shell) in _POSIX_SHELL_NAMES
        and os.path.isfile(user_shell)
    ):
        path = user_shell
    else:
        path = "/bin/sh"
    return ShellInfo(name="posix", path=path, argv_prefix=(path, "-c"))


@lru_cache(maxsize=1)
def resolve_shell() -> ShellInfo:
    """The shell the Bash and Monitor tools run commands through (cached)."""
    if sys.platform == "win32" or os.name == "nt":
        return _resolve_windows()
    return _resolve_posix()


# ── A failed pipeline stage hidden behind the last one ──
#
# Without pipefail a shell reports only the last stage of a pipeline, so
# ``pytest | tail -20`` exits 0 when the tests failed. pipefail is not the
# answer: it changes how the command runs (``seq 1 200000 | head -1 && echo
# next`` stops before ``next``, ``if … | grep -q`` takes the wrong branch).
# Instead the command runs exactly as written, and this snippet, appended on
# its own line, reads the statuses of the last pipeline it executed. Only
# when the command ended with status 0 and an earlier stage of that pipeline
# exited non-zero (other than 141, the SIGPIPE a stage gets when ``head``
# stops reading) does it print one line naming the stage and exit with that
# stage's status; otherwise its status is the command's own.
#
# It must be the first thing to run after the command (any command resets
# PIPESTATUS) and bash only: dash has no PIPESTATUS and rejects the array
# syntax. Arithmetic and ``[[ ]]`` are keywords, so an alias or function of
# the user's shell cannot shadow them; ``set -e``/``set -u`` and ``set -x``
# leave it alone (conditions are exempt, every name is assigned before use,
# and its stderr, where xtrace writes, goes to /dev/null; the note leaves on
# fd 3, a copy of the real stderr).
PIPELINE_SIGPIPE_STATUS = 141
PIPELINE_REPORT_SNIPPET = (
    '{ __fluid_rc=$? __fluid_ps=("${PIPESTATUS[@]}") __fluid_i=0\n'
    "while (( __fluid_rc == 0 && __fluid_i < ${#__fluid_ps[@]} - 1 )); do\n"
    "if (( __fluid_ps[__fluid_i] != 0"
    f" && __fluid_ps[__fluid_i] != {PIPELINE_SIGPIPE_STATUS} )); then\n"
    "\\builtin printf 'pipeline stage %d of %d exited %d; the last stage exited 0\\n'"
    " $((__fluid_i + 1)) ${#__fluid_ps[@]} ${__fluid_ps[__fluid_i]} >&3\n"
    "__fluid_rc=${__fluid_ps[__fluid_i]}\n"
    "fi\n"
    "__fluid_i=$((__fluid_i + 1))\n"
    "done\n"
    "(exit $__fluid_rc); } 3>&2 2>/dev/null"
)


def _is_bash(info: ShellInfo) -> bool:
    path = getattr(info, "path", "")
    return getattr(info, "posix", False) and os.path.basename(path).lower() in ("bash", "bash.exe")


def _ends_in_background(command: str) -> bool | None:
    """Whether the command's last token is ``&`` (None when it cannot tell).

    An asynchronous command does not update PIPESTATUS, so after ``a | b;
    server &`` the snippet would read ``a | b`` and could report a stage that
    is not the last thing the command ran. Quotes and escapes are honoured
    and a ``#`` that starts a word comments out the rest of its line, as in
    the shell; an unclosed quote (also a here-document body holding an
    apostrophe) is answered None."""
    quote: str | None = None
    last = ""  # the last character outside quotes, escapes and comments
    before = ""  # the character just before ``last``
    prev = "\n"
    i = 0
    while i < len(command):
        ch = command[i]
        if quote is not None:
            if quote == '"' and ch == "\\":
                i += 1
            elif ch == quote:
                quote = None
            last = "w"
        elif ch == "\\":
            i += 1
            last = "w"
        elif ch in "'\"":
            quote, last = ch, "w"
        elif ch == "#" and (prev.isspace() or prev in ";&|()<>"):
            end = command.find("\n", i)
            i = len(command) if end < 0 else end
            prev = "\n"
            continue
        elif not ch.isspace():
            before, last = prev, ch
        prev = ch
        i += 1
    if quote is not None:
        return None
    # ``&&``, ``|&`` and ``>&`` cannot end a command that parses.
    return last == "&" and before not in ("&", "|", ">", "<")


def _parses(command: str, info: ShellInfo) -> bool:
    """True when the shell parses the command cleanly, executing nothing.

    Appending a line to a command that does not parse would change its
    error (an unbalanced quote swallows the next line; an unterminated
    here-document takes it as its body), so such a command runs unwrapped.
    A warning on stderr (a here-document closed by end of file) counts as
    not clean."""
    env = {k: v for k, v in os.environ.items() if k not in ("BASH_ENV", "ENV")}
    try:
        done = subprocess.run(
            [info.path, "-n", "-c", command], stdin=subprocess.DEVNULL,
            capture_output=True, timeout=5, env=env, check=False,
            **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}),
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return done.returncode == 0 and not done.stderr.strip()


def pipeline_report_command(command: str, info: ShellInfo | None = None) -> str | None:
    """``command`` with :data:`PIPELINE_REPORT_SNIPPET` on a line after it,
    or None when it must run exactly as given.

    Unchanged: a shell other than bash, a command with no ``|`` (no
    pipeline to report), one ending in a backslash (it would join the next
    line), one whose last command runs in the background, or one the shell
    does not parse cleanly. Blocking (the parse check starts the shell with
    ``-n``): async callers run it in a thread."""
    info = info or resolve_shell()
    if not _is_bash(info) or "|" not in command or command.endswith("\\"):
        return None
    if _ends_in_background(command) is not False or not _parses(command, info):
        return None
    return f"{command}\n{PIPELINE_REPORT_SNIPPET}"


def claude_code_bash(env: Mapping[str, str]) -> ShellInfo | None:
    """The bash Claude Code's own Bash tool runs commands through, given the
    CLI's environment, or None when it would run another shell.

    Not :func:`resolve_shell`: Claude Code honours ``CLAUDE_CODE_SHELL``, then a
    bash or zsh ``$SHELL``, and otherwise finds bash itself (checked on the
    real CLI: with ``SHELL=/bin/sh`` or no ``SHELL`` it still ran bash)."""
    if sys.platform == "win32" or os.name == "nt":
        info = _resolve_windows()
        return info if info.name == "git-bash" else None
    for candidate in (env.get("CLAUDE_CODE_SHELL"), env.get("SHELL")):
        if not candidate:
            continue
        name = os.path.basename(candidate)
        if name == "bash" and os.path.isfile(candidate):
            return ShellInfo(name="posix", path=candidate, argv_prefix=(candidate, "-c"))
        if name == "zsh" or candidate == env.get("CLAUDE_CODE_SHELL"):
            return None
    found = shutil.which("bash", path=env.get("PATH"))
    return ShellInfo(name="posix", path=found, argv_prefix=(found, "-c")) if found else None


def pipeline_argv(command: str, info: ShellInfo | None = None) -> list[str]:
    """The argv that runs ``command`` and reports a hidden failed stage.

    Byte-for-byte ``[*argv_prefix, command]`` wherever
    :func:`pipeline_report_command` leaves the command alone."""
    info = info or resolve_shell()
    return [*info.argv_prefix, pipeline_report_command(command, info) or command]


def describe(info: ShellInfo | None = None) -> str:
    """The text after ``Shell:`` in the environment block."""
    info = info or resolve_shell()
    if info.name == "git-bash":
        return (
            f"Git Bash ({info.path}): the Bash tool runs POSIX sh syntax; "
            "Windows paths with backslashes must be quoted or written with "
            "forward slashes"
        )
    if info.name == "cmd":
        return (
            f"cmd.exe ({info.path}): the Bash tool uses Windows cmd syntax, not "
            "PowerShell or POSIX shell syntax"
        )
    return f"{info.path} (the Bash tool uses POSIX shell syntax)"

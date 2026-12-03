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
import shlex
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
# when the command ended with status 0, the last stage of that pipeline
# exited 0 and an earlier stage exited non-zero (other than 141, the SIGPIPE
# a stage gets when ``head`` stops reading) does it print one line naming
# the stage and exit with that stage's status; otherwise its status is the
# command's own. (``! a | b`` can end 0 with its last stage failed: nothing
# is hidden there.) A command that set its own EXIT trap still gets the
# note, but keeps its status: the trap reads ``$?`` and must see what it
# saw before.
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
    '{ __fluid_rc=$? __fluid_ps=("${PIPESTATUS[@]}") __fluid_i=0 __fluid_hit=0\n'
    "while (( __fluid_rc == 0 && __fluid_hit == 0"
    " && __fluid_ps[${#__fluid_ps[@]} - 1] == 0 && __fluid_i < ${#__fluid_ps[@]} - 1 )); do\n"
    "if (( __fluid_ps[__fluid_i] != 0"
    f" && __fluid_ps[__fluid_i] != {PIPELINE_SIGPIPE_STATUS} )); then\n"
    "\\builtin printf 'pipeline stage %d of %d exited %d; the last stage exited 0\\n'"
    " $((__fluid_i + 1)) ${#__fluid_ps[@]} ${__fluid_ps[__fluid_i]} >&3\n"
    "__fluid_hit=${__fluid_ps[__fluid_i]}\n"
    "fi\n"
    "__fluid_i=$((__fluid_i + 1))\n"
    "done\n"
    "if (( __fluid_hit )) && [[ -z $(\\builtin trap -p EXIT) ]]; then __fluid_rc=$__fluid_hit; fi\n"
    "(exit $__fluid_rc); } 3>&2 2>/dev/null"
)

# Whether the command in ``$__fluid_cmd`` gets the snippet: bash text, true
# (status 0) only when it has a ``|``, does not end in a backslash (it would
# join the appended line), does not end in ``&`` (an asynchronous command
# leaves PIPESTATUS at an earlier pipeline) and parses cleanly on its own
# (an unbalanced quote or an unterminated here-document would swallow the
# appended line; a warning, such as a here-document closed by end of file,
# counts as not clean). Only the end of the text is looked at, so a
# here-document body is never read as shell syntax. The one gate for every
# path: :func:`pipeline_report_command` runs it in a bash of its own, the
# startup file of :func:`pipeline_report_bash_env` inside Claude Code's.
PIPELINE_GATE = (
    '__fluid_t=${__fluid_cmd%"${__fluid_cmd##*[![:space:]]}"}\n'
    "[[ $__fluid_cmd == *'|'* && $__fluid_cmd != *'\\' && $__fluid_t != *'&' ]]"
    ' && __fluid_err=$(BASH_ENV= ENV= "$BASH" -n -c "$__fluid_cmd" 2>&1 </dev/null)'
    " && [[ -z $__fluid_err ]]"
)


def _is_bash(info: ShellInfo) -> bool:
    path = getattr(info, "path", "")
    return getattr(info, "posix", False) and os.path.basename(path).lower() in ("bash", "bash.exe")


def _gate_passes(command: str, info: ShellInfo) -> bool:
    """:data:`PIPELINE_GATE` on ``command``, in a bash of its own that runs
    nothing of the command (the parse check is ``bash -n``)."""
    env = {k: v for k, v in os.environ.items() if k not in ("BASH_ENV", "ENV")}
    try:
        done = subprocess.run(
            [info.path, "-c", f"__fluid_cmd=$1\n{PIPELINE_GATE}", "fluid", command],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=5, env=env, check=False,
            **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}),
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return done.returncode == 0


def pipeline_report_command(command: str, info: ShellInfo | None = None) -> str | None:
    """``command`` with :data:`PIPELINE_REPORT_SNIPPET` on a line after it,
    or None when it must run exactly as given.

    Unchanged: a shell other than bash, and every command
    :data:`PIPELINE_GATE` turns away. Blocking (the gate starts bash):
    async callers run it in a thread."""
    info = info or resolve_shell()
    if not _is_bash(info) or "|" not in command or not _gate_passes(command, info):
        return None
    return f"{command}\n{PIPELINE_REPORT_SNIPPET}"


def _double_quoted(value: str) -> str:
    """``value`` inside double quotes, as bash expands ``$BASH_ENV``."""
    return '"' + value.replace('"', '\\"') + '"'


def pipeline_report_bash_env(user_bash_env: str | None = None) -> str:
    """The ``BASH_ENV`` startup file that gives Claude Code's own Bash tool
    the same report, with nothing rewritten where the CLI can see it.

    The CLI runs each command as ``bash -c "source <snapshot> && … && eval
    '<command>' && pwd -P >| <file>"``, and builds the snapshot once per
    process in a ``bash -c -l`` that saves every shell function it has. Only
    that snapshot shell is sure to read this file: a tool shell whose stdin
    is a socket and whose ``SHLVL`` is unset takes bash's remote-shell path
    and reads ``~/.bashrc`` instead. So the snapshot shell defines a function
    named ``eval``, the snapshot carries it into every tool shell, and the
    CLI's own ``eval '<command>'`` calls it. Called from the top level with
    one argument (the CLI's call), it removes itself, so an ``eval`` inside
    the command is the builtin, puts back the user's ``BASH_ENV`` for every
    process the command starts, and evaluates the command with the snippet
    appended when :data:`PIPELINE_GATE` lets it, else exactly as written.
    Any other call (the snapshot's own ``eval`` lines, one inside a sourced
    file or a function) is ``builtin eval "$@"``. A CLI that stops calling
    plain ``eval`` or saving functions leaves the command alone, and so does
    a user with no ``~/.bashrc``: the CLI saves functions only after sourcing
    the user's startup file.

    The command runs inside the function, so a few things differ from a
    top-level run (bash lets neither BASH_SOURCE nor LINENO be set): shell
    error messages name the snapshot file and a line in it where they named
    ``bash`` and the command's line; a top-level ``return`` or ``local``
    works instead of failing; FUNCNAME and BASH_SOURCE show the function.

    Every other bash that reads this file (a tool shell that does, a hook)
    only gets the user's own ``BASH_ENV`` sourced and put back, as bash
    would have done; nothing is defined there."""
    restore = (f"builtin export BASH_ENV={shlex.quote(user_bash_env)}"
               if user_bash_env else "builtin unset BASH_ENV")
    lines = [
        "# Written by Fluid for one Claude Code process: reports a pipeline stage",
        "# that failed behind a last stage that exited 0. See fluid/tools/shell.py.",
        "builtin unset BASH_ENV",
    ]
    if user_bash_env:
        path = _double_quoted(user_bash_env)
        lines += [f"if [[ -r {path} ]]; then builtin . {path}; fi", restore]
    lines += [
        'if [[ ${BASH_EXECUTION_STRING-} == *SNAPSHOT_FILE=* ]]; then',
        "eval() {",
        '  if [[ $# -ne 1 || ${#FUNCNAME[@]} -gt 2 || ${FUNCNAME[1]-main} != main ]]; then',
        '    builtin eval "$@"',
        "    builtin return",
        "  fi",
        "  builtin unset -f eval",
        f"  {restore}",
        '  builtin local __fluid_cmd="$1" __fluid_t __fluid_err',
        *("  " + line for line in f"if {PIPELINE_GATE}; then".splitlines()),
        f"    __fluid_cmd+=$'\\n'{shlex.quote(PIPELINE_REPORT_SNIPPET)}",
        "  fi",
        "  builtin set --",
        '  builtin eval "$__fluid_cmd"',
        "}",
        "fi",
        "",
    ]
    return "\n".join(lines)


def bash_env_value(path: str) -> str:
    """``path`` as the value of ``BASH_ENV``: bash expands the value as if
    double-quoted, and Git Bash reads ``C:/…`` but not every ``C:\\…``."""
    if os.name == "nt":
        path = Path(path).as_posix()
    return path.replace("\\", "\\\\").replace("$", "\\$").replace("`", "\\`").replace('"', '\\"')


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

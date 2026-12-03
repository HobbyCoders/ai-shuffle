"""Which shell runs Bash and Monitor commands.

Models write POSIX shell far more reliably than cmd.exe, and the read-only
classifier in ``bash_risk`` parses POSIX syntax. Claude Code runs its Bash tool
through Git Bash on Windows for the same reason, so fluid does too: when Git
Bash is installed, commands go through ``bash.exe -c``; only when it is missing
do they fall back to ``cmd.exe``. On POSIX the user's ``$SHELL`` is used when it
names an existing bash, zsh or ksh. Otherwise (unset, missing, ``sh``/``dash``/
``ash``, or not Bourne-style such as fish) bash is used when it is installed:
the tool is called Bash, models write bash syntax, and a failed pipeline stage
behind ``tail`` is reported only under bash (see below). Without bash it is an
existing Bourne-style ``$SHELL``, else ``/bin/sh``.

:func:`resolve_shell` is cached for the process; :func:`describe` renders the
``Shell:`` line of the environment block so the prompt always names the shell
that actually runs, with the syntax the model should write for it.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

ENV_OVERRIDE = "FLUID_SHELL"

_POSIX_SHELL_NAMES = {"sh", "bash", "zsh", "dash", "ash", "ksh"}
# A ``$SHELL`` someone chose to work in; kept as it is.
_INTERACTIVE_SHELL_NAMES = {"bash", "zsh", "ksh"}
# Where bash is looked for when PATH has none.
_BASH_FALLBACKS = ("/bin/bash", "/usr/bin/bash")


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


def _installed_bash() -> str | None:
    """bash on PATH, else at a fixed location: an absolute path to a file."""
    for candidate in (shutil.which("bash"), *_BASH_FALLBACKS):
        if candidate and os.path.isabs(candidate) and os.path.isfile(candidate):
            return candidate
    return None


def _resolve_posix() -> ShellInfo:
    user_shell = os.environ.get("SHELL") or ""
    name = os.path.basename(user_shell)
    usable = bool(user_shell) and name in _POSIX_SHELL_NAMES and os.path.isfile(user_shell)
    if usable and name in _INTERACTIVE_SHELL_NAMES:
        path = user_shell
    else:
        path = _installed_bash() or (user_shell if usable else "/bin/sh")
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
# when the command ended with status 0, started no background job, the last
# stage of that pipeline exited 0 and an earlier stage exited non-zero
# (other than 141, the SIGPIPE a stage gets when ``head`` stops reading) does
# it print one line naming the stage and exit with that stage's status;
# otherwise it exits with the command's own status. (``! a | b`` can end 0
# with its last stage failed: nothing is hidden there. After a background
# job PIPESTATUS may describe an earlier pipeline, so ``$!`` being set means
# nothing is reported.) An EXIT trap that arrived without the word ``trap``
# in the command (a sourced file) keeps the command's status: the trap reads
# ``$?``. (In POSIX mode bash shows a reset EXIT trap inside ``$( )``, so
# there nothing is reported either.) The note is printed only when the
# status is changed, never beside a kept one.
#
# It must be the first thing to run after the command (any command resets
# PIPESTATUS) and bash only: dash has no PIPESTATUS and rejects the array
# syntax. It runs no command that can fail or fire an ERR trap: assignments,
# arithmetic and ``[[ ]]`` conditions, a note whose failure is absorbed, and
# ``exit``. Its stderr, where xtrace writes, is /dev/null; the note leaves on
# fd 3, a copy of the real stderr, and when that copy cannot be made (stderr
# closed) the note is dropped and the status logic runs the same.
PIPELINE_SIGPIPE_STATUS = 141
PIPELINE_REPORT_SNIPPET = (
    '{ __fluid_rc=$? __fluid_ps=("${PIPESTATUS[@]}") __fluid_bg=${!:-}'
    " __fluid_i=0 __fluid_hit=0 __fluid_at=0\n"
    "while (( __fluid_rc == 0 && __fluid_hit == 0 && ${#__fluid_bg} == 0"
    " && __fluid_ps[${#__fluid_ps[@]} - 1] == 0 && __fluid_i < ${#__fluid_ps[@]} - 1 )); do\n"
    "if (( __fluid_ps[__fluid_i] != 0"
    f" && __fluid_ps[__fluid_i] != {PIPELINE_SIGPIPE_STATUS} )); then"
    " __fluid_hit=${__fluid_ps[__fluid_i]} __fluid_at=$((__fluid_i + 1)); fi\n"
    "__fluid_i=$((__fluid_i + 1))\n"
    "done\n"
    "__fluid_out=$__fluid_rc\n"
    "if (( __fluid_hit )) && [[ -z $(\\builtin trap -p EXIT) ]]; then __fluid_out=$__fluid_hit; fi\n"
    "} 2>/dev/null\n"
    "{ (( __fluid_out == __fluid_rc )) || \\builtin printf"
    " 'pipeline stage %d of %d exited %d; the last stage exited 0\\n'"
    ' "$__fluid_at" "${#__fluid_ps[@]}" "$__fluid_hit" >&3 || __fluid_at=0\n'
    '\\builtin exit "$__fluid_out"; } 3>&2 2>/dev/null || \\builtin exit "$__fluid_out"'
)

# Only plain commands get the snippet; everything else runs exactly as
# today. Left alone: no ``|``; longer than the cap (the snippet must not
# push a launch past E2BIG on Linux or the 32,767-character command line on
# Windows); ending in a backslash (it would join the appended line); not
# parsing cleanly on its own (an unbalanced quote or an unterminated
# here-document would swallow the appended line; a warning counts as not
# clean); and any command that could change what the snippet sees or does:
# the word ``trap`` (an EXIT trap reads ``$?`` and PIPESTATUS, an ERR or
# DEBUG trap would run around the snippet), ``alias`` (an alias can rename
# a reserved word the snippet uses), ``builtin`` (a function of that name
# would replace it), ``enable`` (it can switch off ``exit``), the names
# ``BASH_ALIASES`` (aliases without the word), ``BASH_XTRACEFD`` (xtrace
# leaving the snippet's /dev/null) and ``__fluid_`` (the snippet's own
# variables, which a ``readonly`` would break), and ``set``/``shopt``
# touching verbose (it echoes the snippet's lines as bash reads them; plain
# xtrace needs no gate, the snippet traces into /dev/null).
PIPELINE_REPORT_MAX_CHARS = 8192
_UNINSTRUMENTED_WORDS = re.compile(
    r"(?<![\w-])(?:trap|alias|builtin|enable)(?![\w-])|BASH_ALIASES|BASH_XTRACEFD|__fluid_"
)
_OPTION_COMMAND = re.compile(r"(?<![\w-])(?:set|shopt)(?![\w-])([^\n;&|]*)")
_VERBOSE_FLAG = re.compile(r"[-+][A-Za-z]*v[A-Za-z]*")


def _is_bash(info: ShellInfo) -> bool:
    path = getattr(info, "path", "")
    return getattr(info, "posix", False) and os.path.basename(path).lower() in ("bash", "bash.exe")


def _plain(command: str) -> bool:
    """Whether the text alone allows the snippet (see above)."""
    if "|" not in command or len(command) > PIPELINE_REPORT_MAX_CHARS or command.endswith("\\"):
        return False
    if _UNINSTRUMENTED_WORDS.search(command):
        return False
    for options in _OPTION_COMMAND.finditer(command):
        for word in options.group(1).split():
            if word == "verbose" or _VERBOSE_FLAG.fullmatch(word):
                return False
    return True


def _parses_cleanly(command: str, info: ShellInfo) -> bool:
    """``bash -n``: nothing of the command runs, and any message means no."""
    env = {k: v for k, v in os.environ.items() if k not in ("BASH_ENV", "ENV")}
    try:
        done = subprocess.run(
            [info.path, "-n", "-c", command],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=5, env=env, check=False,
            **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}),
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return done.returncode == 0 and not done.stdout and not done.stderr


def pipeline_report_command(command: str, info: ShellInfo | None = None) -> str | None:
    """``command`` with :data:`PIPELINE_REPORT_SNIPPET` on a line after it,
    or None when it must run exactly as given.

    Unchanged: a shell other than bash, and every command that is not plain
    (see above). Blocking (the parse check starts bash): async callers run
    it in a thread."""
    info = info or resolve_shell()
    if not _is_bash(info) or not _plain(command) or not _parses_cleanly(command, info):
        return None
    return f"{command}\n{PIPELINE_REPORT_SNIPPET}"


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

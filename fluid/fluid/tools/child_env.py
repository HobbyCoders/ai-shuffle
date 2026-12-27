"""The environment agent-driven subprocesses inherit from the host process.

A Bash command or a delegated CLI child runs model-chosen commands, so it must
not inherit the host's own secrets: an app admin password, a lifecycle token,
database connection settings or stray ``*_TOKEN`` / ``*_SECRET`` values. Those
are dropped from the inherited environment. Worker interpreter settings
(``PYTHONPATH``, ``PYTHONHOME``, ``VIRTUAL_ENV``) are also dropped: they describe
the worker runtime, not the project a shell or Git hook is about to run. So are
the names of the app's own data folders (:data:`HOST_DATA_NAMES`).
App-internal Python children may explicitly use ``preserve_python_env=True``;
never use that exception for agent commands or Git. Everything a caller layers on top
afterwards (settings ``env``, the provider keys a session injects on purpose)
is left alone, because that is a deliberate hand-over, not inheritance.

The list mirrors what the desktop shell already strips from the worker
(``desktop/src/main/worker.ts``). ``FLUID_CHILD_ENV_PASSTHROUGH`` names extra
variables (comma separated) that should still reach children.
"""

from __future__ import annotations

import contextlib
import contextvars
import os
import re
import subprocess
import sys
from collections.abc import Iterable, Iterator, Mapping

PYTHON_ENV_NAMES = frozenset({"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"})
# Where the running app keeps its own data: the folder its database connection
# is read from, and the update state it writes. Not secrets, but a project's
# script that reads one of these names would work on the live install (#2439).
HOST_DATA_NAMES = frozenset({"DATA_DIR", "SHUFFLE_CONTAINER_UPDATES", "SHUFFLE_UPDATE_POLICY_FILE"})

PASSTHROUGH_ENV = "FLUID_CHILD_ENV_PASSTHROUGH"
# Set by a caller in the environment it hands over (never in the host's own):
# comma-separated names to drop from what the child INHERITS, for a variable
# that is allowed in general but must not reach this particular child (an
# Anthropic key the operator set on the container, while the user chose to run
# Claude Code on their subscription). The marker itself never reaches the child.
UNSET_ENV = "FLUID_CHILD_ENV_UNSET"

# Host-only secrets, dropped by exact name (case-insensitive).
_DENY_NAMES = frozenset({
    "SHUFFLE_DESKTOP_LIFECYCLE_TOKEN", "SHUFFLE_DESKTOP_ATTACH_TOKEN", "SHUFFLE_DESKTOP_LISTENER_TOKEN",
    "OWNER_PASSWORD", "LICENSE_KEY",
    "ADMIN_PASSWORD", "ADMIN_USERNAME", "SECRET_KEY", "CLUSTER_SECRET",
    "DATABASE_URL", "DSN", "JWT_SECRET", "SESSION_SECRET", "AUTH_SECRET",
})
# Database connection settings: libpq's PG* family, POSTGRES_* and DATABASE_*.
# PGID is the container's group id (PUID/PGID), not a libpq setting.
_DENY_PREFIX_RE = re.compile(r"^(?:PG(?!ID$)|POSTGRES_|DATABASE_)", re.IGNORECASE)
# Credential-shaped names.
_DENY_SUFFIX_RE = re.compile(
    r"(?:_SECRET|_TOKEN|_PASSWORD|_PASSWD|_API_KEY|_PRIVATE_KEY|_ACCESS_KEY|"
    r"_SECRET_KEY|_SECRET_ACCESS_KEY|_ACCESS_KEY_ID|_CREDENTIALS|_DSN|"
    r"_COOKIE|_SIGNING_KEY|_ENCRYPTION_KEY|_JWT_KEY)$",
    re.IGNORECASE,
)
# The Claude subscription token the stock CLI reads from its environment.
CLAUDE_OAUTH_TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
# Claude Code cloud/gateway authentication belongs ONLY to the delegated CLI.
# Do not allow these through generic inheritance, explicit tool overlays, or
# FLUID_CHILD_ENV_PASSTHROUGH. Non-secret account/endpoint selectors are included:
# inheriting them without the key can silently route another child elsewhere.
CLAUDE_AUTH_NAMES = frozenset({
    "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_CUSTOM_HEADERS",
    # A Claude subscription token set on the host: only the stock ``claude``
    # program may see it (``claude_cli_env_with_overlay``, ``claude_program_env``).
    CLAUDE_OAUTH_TOKEN_ENV,
    "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_QUOTA_PROJECT", "GCLOUD_PROJECT",
    "GOOGLE_EXTERNAL_ACCOUNT_ALLOW_EXECUTABLES", "CLOUDSDK_CONFIG",
    "IDENTITY_ENDPOINT", "IDENTITY_HEADER", "IDENTITY_SERVER_THUMBPRINT", "IMDS_ENDPOINT",
    "MSI_ENDPOINT", "MSI_SECRET",
})
CLAUDE_AUTH_PREFIXES = (
    "AWS_", "AZURE_", "CLOUD_ML_", "VERTEX_REGION_", "ANTHROPIC_VERTEX_",
    "ANTHROPIC_FOUNDRY_", "ANTHROPIC_BEDROCK_", "CLAUDE_CODE_USE_",
    "CLAUDE_CODE_SKIP_",
)


def is_claude_auth(name: str) -> bool:
    upper = name.upper()
    return upper in CLAUDE_AUTH_NAMES or upper.startswith(CLAUDE_AUTH_PREFIXES)


def scrub_claude_auth_env(environ: Mapping[str, str]) -> dict[str, str]:
    """Remove CLI-only cloud credentials AND routing settings, without mutation."""
    cloud_configured = bool(environ.get("ANTHROPIC_BASE_URL") or environ.get("ANTHROPIC_AUTH_TOKEN") or any(
        environ.get("CLAUDE_CODE_USE_" + name) in ("1", "true") for name in ("BEDROCK", "VERTEX", "FOUNDRY")
    ))
    return {k: v for k, v in environ.items() if not is_claude_auth(k)
            and not (cloud_configured and k.upper() == "ANTHROPIC_API_KEY")}


# What tools legitimately use from the inherited environment even though the
# name looks like a credential: model-provider and fal.ai keys an operator set
# on the container, and the GitHub CLI token. Plain variables (PATH, HOME,
# LANG, TERM, proxies, ...) never match the deny rules in the first place.
ALLOWED_CREDENTIAL_NAMES = frozenset({
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
    "OPENAI_API_KEY", "OPENROUTER_API_KEY", "XAI_API_KEY", "GEMINI_API_KEY",
    "GOOGLE_API_KEY", "FAL_KEY", "FAL_API_KEY",
    "GH_TOKEN", "GITHUB_TOKEN",
})


def _passthrough(environ: Mapping[str, str]) -> frozenset[str]:
    raw = environ.get(PASSTHROUGH_ENV) or ""
    return frozenset(p.strip().upper() for p in raw.split(",") if p.strip())


def is_host_secret(name: str, extra_allowed: frozenset[str] = frozenset()) -> bool:
    """True when ``name`` must not be inherited by an agent subprocess."""
    upper = name.upper()
    # A passthrough may allow a build/deploy token, never the app database or
    # authentication secrets. These remain private even with a broad override.
    if is_app_secret(upper) or is_claude_auth(upper):
        return True
    if upper in ALLOWED_CREDENTIAL_NAMES or upper in extra_allowed:
        return False
    return bool(_DENY_PREFIX_RE.match(upper) or _DENY_SUFFIX_RE.search(upper))


def is_app_secret(name: str) -> bool:
    """True for the host app's own secrets (admin password, lifecycle tokens,
    database settings): the named part of :func:`is_host_secret`, without the
    credential-suffix rule that also matches the owner's own ``*_TOKEN``s."""
    upper = name.upper()
    return upper in _DENY_NAMES or upper.endswith("_DSN") or bool(_DENY_PREFIX_RE.match(upper))


def scrub_child_env(environ: Mapping[str, str] | None = None, *,
                    preserve_python_env: bool = False) -> dict[str, str]:
    """Copy inherited env without host secrets, worker Python settings or the
    app's own data folders.

    ``preserve_python_env`` is only for app-internal Python children, which
    also keep the data folders. Neither passthrough nor this exception bypasses
    secret filtering. Settings overlays are applied afterwards and may
    deliberately supply their own Python env or data folder.
    """
    source = os.environ if environ is None else environ
    keep = _passthrough(source)
    host_only = frozenset() if preserve_python_env else PYTHON_ENV_NAMES | (HOST_DATA_NAMES - keep)
    return {k: v for k, v in scrub_claude_auth_env(source).items()
            if k.upper() not in {PASSTHROUGH_ENV, UNSET_ENV}
            and k.upper() not in host_only
            and not is_host_secret(k, keep)}


def _names(raw: str | None) -> list[str]:
    return [p.strip() for p in (raw or "").split(",") if p.strip()]


# Git settings every shell that runs model-chosen commands gets, as
# command-scope config (``GIT_CONFIG_COUNT``, git 2.31+), which outranks a
# repository's own config file. They work the same on Linux, macOS and
# Windows. An older git ignores what it does not know, which is why the Bash
# classifier asks :func:`git_hardening_supported` before it rates a git
# command read-only.
#
# ``git status`` is rated read-only and runs unprompted, but git runs the
# program a repository's config names, and a folder of plain files (``HEAD``,
# ``config``, ``objects/``, ``refs/``) is a repository to git: a clone can
# ship one, and ``git -C that/folder status`` then ran its ``core.fsmonitor``
# command.
#
# * ``safe.bareRepository=explicit`` (git 2.38+): git refuses a bare-shaped
#   folder it merely found; one named with ``--git-dir`` still works, and so
#   do normal checkouts and linked worktrees.
# * ``core.fsmonitor=false``: no config file can name a program for the
#   status reads (the app's own git calls already set this, see #436).
AGENT_GIT_CONFIG: tuple[tuple[str, str], ...] = (
    ("safe.bareRepository", "explicit"),
    ("core.fsmonitor", "false"),
)


def harden_git_env(env: dict[str, str]) -> dict[str, str]:
    """Append :data:`AGENT_GIT_CONFIG` to ``env``'s git config and return it.

    Entries already present are kept and ours go after them, so ours win.
    Calling it twice adds nothing. A malformed ``GIT_CONFIG_COUNT`` is left
    alone: git rejects it, so every git command fails closed.
    """
    try:
        count = int(env.get("GIT_CONFIG_COUNT") or 0)
    except ValueError:
        return env
    if count < 0:
        return env
    # The value git would use for each key now: the last entry wins.
    current = {
        env.get(f"GIT_CONFIG_KEY_{i}", "").lower(): env.get(f"GIT_CONFIG_VALUE_{i}")
        for i in range(count)
    }
    for key, value in AGENT_GIT_CONFIG:
        if current.get(key.lower()) == value:
            continue
        env[f"GIT_CONFIG_KEY_{count}"] = key
        env[f"GIT_CONFIG_VALUE_{count}"] = value
        count += 1
    env["GIT_CONFIG_COUNT"] = str(count)
    return env


# Whether git may run unprompted in the project this process works in.
#
# The settings above stop git using a repository-shaped folder it merely
# found, which is what a clone can carry. They do not make a checkout's own
# ``.git`` safe: git runs the filters, diff drivers, signature programs and
# hooks that ``.git`` names, on ``git status`` and ``git diff`` too, and no
# option turns all of that off. So a folder's ``.git`` counts as the project's
# own configuration. The ``fluid`` CLI names the checkouts its owner has
# trusted (``fluid.config.trust``): in any other checkout the harness runs no
# git of its own and the Bash classifier rates no git command read-only. The
# question is asked of the checkout git would open, not of the folder the
# session started in: a trusted session can be pointed at another checkout.
# A host that never calls the setter (the app, whose projects the owner
# registered himself) has no such list and git runs as before.
_TRUSTED_GIT_ROOTS: tuple[str, ...] | None = None


def set_trusted_git_roots(roots: Iterable[str | os.PathLike[str]] | None) -> None:
    """Name the checkouts git may run in unprompted; None lifts the limit."""
    global _TRUSTED_GIT_ROOTS
    _TRUSTED_GIT_ROOTS = (
        None if roots is None else tuple(os.path.realpath(os.fspath(r)) for r in roots)
    )


def git_trust_limited() -> bool:
    """True when a host named the checkouts git may run in unprompted."""
    return _TRUSTED_GIT_ROOTS is not None


def checkout_of(folder: str | os.PathLike[str]) -> str | None:
    """The repository git opens when started in ``folder`` (a real path): the
    nearest folder at or above it that holds a ``.git`` entry or is itself
    shaped like a repository, or None when there is none.

    This is the rule ``fluid.config.trust`` uses for a project's root. git
    itself skips a ``.git`` that is not a repository and looks further up;
    that only matters for a broken ``.git`` inside a trusted folder, whose
    files the owner has already let configure the run.
    """
    current = os.fspath(folder)
    while True:
        if os.path.lexists(os.path.join(current, ".git")) or (
            os.path.isfile(os.path.join(current, "HEAD"))
            and os.path.isdir(os.path.join(current, "objects"))
            and os.path.isdir(os.path.join(current, "refs"))
        ):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent


def git_trusted_in(folder: str | os.PathLike[str] | None) -> bool:
    """Whether git may run unprompted when started in ``folder``.

    Always True for a host that named no checkouts. Otherwise the repository
    git would open from there must be one of the named ones; a folder in no
    repository at all gives git nothing to read. An unknown folder is not
    trusted.
    """
    roots = _TRUSTED_GIT_ROOTS
    if roots is None:
        return True
    if not folder:
        return False
    try:
        checkout = checkout_of(os.path.realpath(os.fspath(folder)))
    except (OSError, TypeError, ValueError):
        return False
    return checkout is None or checkout in roots


# ``GIT_CONFIG_COUNT`` came with git 2.31 and ``safe.bareRepository`` with
# 2.38. An older git reads neither and says nothing, so the settings above
# protect nothing there.
GIT_HARDENING_MIN_VERSION = (2, 38)
_GIT_VERSION_RE = re.compile(r"\bgit version (\d+)\.(\d+)")


def git_version_supports_hardening(version_output: str) -> bool:
    """True when ``git --version`` output names a git that honours
    :data:`AGENT_GIT_CONFIG` (``git version 2.47.0.windows.1``,
    ``git version 2.39.5 (Apple Git-154)``)."""
    match = _GIT_VERSION_RE.search(version_output or "")
    if match is None:
        return False
    return (int(match.group(1)), int(match.group(2))) >= GIT_HARDENING_MIN_VERSION


# The settings ``env`` of the session whose tool call is being rated. Rating a
# call never runs anything with it: it is only looked at, by
# :func:`launch_changes_program_lookup`. Set by ``PermissionEngine.decide``
# around the risk hook.
_LAUNCH_OVERLAY: contextvars.ContextVar[Mapping[str, str] | None] = contextvars.ContextVar(
    "fluid_launch_env_overlay", default=None
)


# The folder that session's shells start in when the call names none.
_LAUNCH_CWD: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "fluid_launch_cwd", default=None
)


@contextlib.contextmanager
def launch_context(overlay: Mapping[str, str] | None, cwd: str | None = None) -> Iterator[None]:
    """Rate tool calls for shells that get ``overlay`` on top of the host
    environment (a session's settings ``env``, or None) and start in ``cwd``
    (the session's working folder) unless the call names another. Both are
    only read while a call is rated; rating starts no process."""
    env_token = _LAUNCH_OVERLAY.set(overlay or None)
    cwd_token = _LAUNCH_CWD.set(cwd or None)
    try:
        yield
    finally:
        _LAUNCH_CWD.reset(cwd_token)
        _LAUNCH_OVERLAY.reset(env_token)


def launch_cwd() -> str | None:
    """The working folder of the session whose tool call is being rated."""
    return _LAUNCH_CWD.get()


def shell_env(overlay: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment a Bash or Monitor shell starts with: the host's,
    scrubbed, the session's settings ``env`` on top, then the git settings."""
    from fluid.context.settings_stack import layered_env

    return harden_git_env(layered_env(dict(overlay) if overlay else None, base=scrub_child_env()))


# Settings ``env`` names that decide which program a command name runs, or
# that make the shell, the dynamic loader or git run or read something else
# first. Compared in upper case: Windows names are case-insensitive (``Path``).
_LOOKUP_ENV_NAMES = frozenset({
    "PATH", "PATHEXT", "COMSPEC",                       # where a name is found
    "ENV", "BASH_ENV", "ZDOTDIR", "SHELLOPTS", "BASHOPTS",  # shell startup
    "HOME", "USERPROFILE", "XDG_CONFIG_HOME",           # ~, and git's own config
})
_LOOKUP_ENV_PREFIXES = ("GIT_", "BASH_FUNC_", "LD_", "DYLD_", "MSYS", "CYGWIN")


def changes_program_lookup(overlay: Mapping[str, str] | None) -> bool:
    """True when a settings ``env`` can change which program a command runs.

    The Bash classifier knows what the worker's own ``cat``, ``ls`` and
    ``git`` do. A session whose settings put another folder on ``PATH``, name
    a shell startup file, preload a library or reconfigure git runs something
    this module has not looked at, so no command of that session is rated
    read-only: each one asks. Nothing is executed to find out.
    """
    for name in overlay or ():
        upper = str(name).upper()
        if upper in _LOOKUP_ENV_NAMES or upper.startswith(_LOOKUP_ENV_PREFIXES):
            return True
    return False


def launch_changes_program_lookup() -> bool:
    """:func:`changes_program_lookup` for the session whose call is being rated."""
    return changes_program_lookup(_LAUNCH_OVERLAY.get())


# What git said, per shell, environment and git file found on PATH.
_GIT_ANSWERS: dict[tuple[object, ...], bool] = {}


def _git_on_path(env: Mapping[str, str]) -> tuple[str, int, int] | None:
    """The git file a PATH search finds now, with its size and change time.

    Part of the key an answer is kept under: a git installed later, earlier on
    PATH or over the old one, is a different git and is asked again.
    """
    import shutil

    found = shutil.which("git", path=env.get("PATH", os.defpath))
    if found is None:
        return None
    try:
        info = os.stat(found)
    except OSError:
        return None
    return os.path.realpath(found), info.st_size, info.st_mtime_ns


def _git_probe() -> tuple[list[str], str | None, dict[str, str], tuple[object, ...]] | None:
    """How the worker's git is asked its version, and the key the answer is
    kept under: through the shell a Bash command gets, started the way agent
    commands are (the spawn runner under Docker agent isolation), with the
    host's scrubbed environment and none of a session's settings. Git Bash on
    Windows puts its own git ahead of PATH, and that is the one asked.

    None, so nothing is asked and no git command is rated read-only, under
    ``cmd.exe``: the classifier rates nothing read-only there, and ``cmd``
    looks for a program in the working folder before PATH, so the question
    would start a ``git.cmd`` the project ships. The question is never asked
    from the session's folder either: it runs in the shell's own folder, so a
    PATH with ``.`` or an empty entry cannot make it start the project's
    ``./git``."""
    from fluid.tools import agent_runner
    from fluid.tools.shell import resolve_shell

    shell = resolve_shell()
    if not shell.posix:
        return None
    try:
        argv, cwd, env = agent_runner.wrap(
            [*shell.argv_prefix, "git --version"], None, shell_env()
        )
    except OSError:
        return None
    if cwd is None:
        cwd = os.path.dirname(os.path.realpath(shell.path))
        if not cwd or not os.path.isdir(cwd):
            return None
    key = (tuple(argv), cwd, tuple(sorted(env.items())), _git_on_path(env))
    return list(argv), cwd, dict(env), key


def git_hardening_supported() -> bool:
    """True when the worker's own git is known to honour
    :data:`AGENT_GIT_CONFIG`.

    A lookup, nothing more: rating a tool call happens before a rule, a hook
    or a person has had a say on it, so it must not start a program. The
    answer is the one :func:`learn_git_version` recorded for the git a PATH
    search finds now. False when none was recorded (no session started yet,
    or a git that appeared on PATH since), and when that git is missing, too
    old or did not answer: the Bash classifier then rates no git command
    read-only, so each one asks instead of running unprotected. A session
    whose settings ``env`` could select another git is not looked up at all;
    the classifier rates none of its commands read-only
    (:func:`changes_program_lookup`).
    """
    probe = _git_probe()
    return probe is not None and _GIT_ANSWERS.get(probe[3]) is True


def learn_git_version() -> None:
    """Ask the worker's git its version once and keep the answer.

    For the moment a session starts, where no tool call is waiting on a rule,
    a hook or a person: the host already runs this same git from this same
    PATH for its own work. Never call it while a call is being rated. The
    answer is kept per git file found on PATH, so a git installed later is
    unknown, and its commands ask, until the next session starts.
    """
    probe = _git_probe()
    if probe is None:
        return
    argv, cwd, env, key = probe
    if key in _GIT_ANSWERS:
        return
    if len(_GIT_ANSWERS) >= 16:
        _GIT_ANSWERS.clear()
    _GIT_ANSWERS[key] = _ask_git_version(argv, cwd, env)


def _ask_git_version(argv: list[str], cwd: str | None, env: Mapping[str, str]) -> bool:
    kwargs: dict[str, object] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        done = subprocess.run(  # noqa: S603 - fixed argv, no model or session input
            list(argv),
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
            check=False,
            **kwargs,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0 and git_version_supports_hardening(done.stdout)


def child_env_with_overlay(overlay: Mapping[str, str] | None,
                           environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The inherited environment (scrubbed), minus the names the overlay's
    ``FLUID_CHILD_ENV_UNSET`` lists, with the overlay on top."""
    env = scrub_child_env(environ)
    extra = dict(overlay or {})
    unset = {name.upper() for name in _names(extra.pop(UNSET_ENV, None))}
    env = {name: value for name, value in env.items() if name.upper() not in unset}
    env.update(scrub_claude_auth_env(extra))
    return env


def claude_cli_env_with_overlay(overlay: Mapping[str, str] | None,
                                environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The delegated ``claude`` subprocess only: restore its explicit allowlist.

    Host cloud credentials are still scrubbed. The app supplies the owner's
    selected method as an overlay; no other child may call this exception.
    """
    env = child_env_with_overlay(overlay, environ)
    env.update({k: v for k, v in (overlay or {}).items() if is_claude_auth(k)})
    if any(is_claude_auth(k) for k in (overlay or {})) and (overlay or {}).get("ANTHROPIC_API_KEY"):
        env["ANTHROPIC_API_KEY"] = overlay["ANTHROPIC_API_KEY"]
    _restore_host_oauth_token(env, overlay, environ)
    # The CLI's own Bash tool inherits this environment.
    return harden_git_env(env)


def _restore_host_oauth_token(env: dict[str, str], overlay: Mapping[str, str] | None,
                              environ: Mapping[str, str] | None) -> None:
    """Give the ``claude`` program the host's subscription token, and nothing else.

    Skipped when the caller's overlay names it in ``FLUID_CHILD_ENV_UNSET`` (an
    API-key, cloud or off mode) or routes the CLI some other way (a gateway,
    base URL or cloud selector), so the token never goes to another endpoint.
    """
    source = os.environ if environ is None else environ
    token = source.get(CLAUDE_OAUTH_TOKEN_ENV)
    extra = overlay or {}
    if not token or CLAUDE_OAUTH_TOKEN_ENV in env:
        return
    unset = {n.upper() for n in _names(extra.get(UNSET_ENV))}
    other_route = any(is_claude_auth(k) and k.upper() != CLAUDE_OAUTH_TOKEN_ENV for k in extra)
    if CLAUDE_OAUTH_TOKEN_ENV not in unset and not other_route:
        env[CLAUDE_OAUTH_TOKEN_ENV] = token


def claude_program_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment for a one-off run of the stock ``claude`` program (for
    example ``claude auth status``): scrubbed, plus the host's subscription
    token so the CLI reports the sign-in it would actually use."""
    env = scrub_child_env(environ)
    _restore_host_oauth_token(env, None, environ)
    return env


def run_trampoline(command: list[str], environ: Mapping[str, str] | None = None) -> int:
    """MCP launch trampoline. Its config masks CLI auth values before Python
    starts; remove even those empty names before starting the actual server.

    POSIX replaces this process with the server (``exec``). Windows has no
    exec: ``os.exec*`` starts a new process and ends this one, so the CLI would
    be left watching a process that already exited (and the emulation can
    crash outright with a large environment, 0xC0000005). There the server runs
    as a child with this process's stdio, and its exit code is passed on.
    """
    if not command:
        raise SystemExit("missing child command")
    env = scrub_claude_auth_env(os.environ if environ is None else environ)
    if env.get("ANTHROPIC_API_KEY") == "":
        env.pop("ANTHROPIC_API_KEY")
    if os.name != "nt":
        os.execvpe(command[0], command, env)
    import shutil
    import subprocess

    # CreateProcess searches the parent's PATH and ignores PATHEXT; resolve
    # against the child's PATH so `npx` finds npx.cmd as exec would.
    program = shutil.which(command[0], path=env.get("PATH")) or command[0]
    try:
        return subprocess.call([program, *command[1:]], env=env)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    import sys

    sys.exit(run_trampoline(sys.argv[1:]))

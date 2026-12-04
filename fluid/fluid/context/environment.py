"""Environment-context gathering for the prompt compiler.

Claude Code injects an environment block (cwd, platform, OS, date, git state)
into its system prompt; fluid gathers the same facts itself so every consumer
gets that context without assembling it app-side. All gathering is best-effort:
a missing git binary, a non-repo cwd, or a slow subprocess degrades to omitting
that line, never to an exception.
"""

from __future__ import annotations

import os
import platform as _platform
import subprocess
import sys
from fluid.context.time_awareness import RELATIVE_TIME_RULE, turn_time_lines
from pathlib import Path

from fluid.tools.child_env import git_trusted_in, harden_git_env, scrub_child_env
from fluid.tools.shell import describe as describe_shell

_GIT_TIMEOUT = 3.0  # seconds; env gathering must never stall a session start


def _run_git(cwd: str, *args: str) -> str | None:
    # git runs the programs a checkout's own ``.git`` names, on a status read
    # too, so none is started in a checkout the owner has not trusted: the
    # prompt goes without its git lines there. Elsewhere it gets the same
    # settings an agent's shell gets (no found bare repository, no fsmonitor).
    if not git_trusted_in(cwd):
        return None
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT,
            env=harden_git_env(scrub_child_env()),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def _os_version() -> str:
    try:
        if sys.platform == "darwin":
            return f"macOS {_platform.mac_ver()[0]}"
        return f"{_platform.system()} {_platform.release()}"
    except Exception:
        return _platform.system() or "unknown"


def _parse_porcelain2(porcelain: str) -> tuple[dict[str, str], dict[str, int]]:
    """``git status --porcelain=2 --branch`` → (branch facts, change counts)."""
    branch: dict[str, str] = {}
    counts = {"staged": 0, "modified": 0, "untracked": 0, "conflicts": 0}
    for line in porcelain.splitlines():
        if line.startswith("# branch.head"):
            branch["head"] = line.split(maxsplit=2)[-1]
        elif line.startswith("# branch.upstream"):
            branch["upstream"] = line.split(maxsplit=2)[-1]
        elif line.startswith("# branch.ab"):
            parts = line.split()
            if len(parts) >= 4:
                branch["ahead"] = parts[2].lstrip("+")
                branch["behind"] = parts[3].lstrip("-")
        elif line.startswith(("1 ", "2 ")):
            xy = line.split(maxsplit=2)[1]
            if len(xy) == 2:
                if xy[0] != ".":
                    counts["staged"] += 1
                if xy[1] != ".":
                    counts["modified"] += 1
        elif line.startswith("u "):
            counts["conflicts"] += 1
        elif line.startswith("? "):
            counts["untracked"] += 1
    return branch, counts


def is_git_work_tree(cwd: str) -> bool:
    """Whether ``cwd`` is inside a git work tree (False when git is missing)."""
    return _run_git(cwd, "rev-parse", "--is-inside-work-tree") == "true"


def git_context(cwd: str) -> str | None:
    """Branch (with upstream/ahead-behind), change counts, recent commits.

    Returns ``None`` when ``cwd`` is not inside a git work tree (or git is
    unavailable), so callers can omit the section entirely.
    """
    parts = git_context_parts(cwd)
    if parts is None:
        return None
    lines, recent = parts
    if recent:
        lines.append("Recent commits:\n" + recent)
    return "\n".join(lines) or None


def git_context_parts(cwd: str) -> tuple[list[str], str | None] | None:
    """:func:`git_context` in two parts: the branch and working-tree lines,
    which change within a turn's work, and the recent commits (``git log
    --oneline -5``), which change only on a commit. ``None`` outside a git
    work tree."""
    if not is_git_work_tree(cwd):
        return None
    lines: list[str] = []
    porcelain = _run_git(cwd, "status", "--porcelain=2", "--branch")
    branch, counts = _parse_porcelain2(porcelain or "")
    head = branch.get("head", "")
    if head and head != "(detached)":
        line = f"Current branch: {head}"
        if branch.get("upstream"):
            line += f" → {branch['upstream']}"
            ahead, behind = branch.get("ahead", "0"), branch.get("behind", "0")
            if ahead != "0" or behind != "0":
                line += f" (ahead {ahead}, behind {behind})"
        lines.append(line)
    elif head == "(detached)":
        lines.append("Current branch: (detached HEAD)")
    else:
        fallback = _run_git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
        if fallback:
            lines.append(f"Current branch: {fallback}")
    if porcelain is not None:
        changed = [
            f"{n} {label}"
            for label, n in (
                ("staged", counts["staged"]),
                ("modified", counts["modified"]),
                ("untracked", counts["untracked"]),
                ("conflicted", counts["conflicts"]),
            )
            if n
        ]
        lines.append(
            "Working tree: clean" if not changed else "Working tree: " + ", ".join(changed)
        )
    return lines, _run_git(cwd, "log", "--oneline", "-5")


# ─── project facts: manifests, package managers, verify commands ─────────────

# Manifest filenames that mark a project root and are worth naming.
_MANIFESTS = (
    "pyproject.toml", "setup.py", "requirements.txt",
    "package.json", "tsconfig.json", "deno.json",
    "Cargo.toml", "go.mod", "pom.xml", "build.gradle",
    "Gemfile", "composer.json", "mix.exs", "pubspec.yaml",
    "CMakeLists.txt", "Makefile", "Dockerfile",
)

# Lockfile → package manager, in priority order per ecosystem.
_PY_LOCKFILES = (("uv.lock", "uv"), ("poetry.lock", "poetry"), ("Pipfile.lock", "pipenv"))
_JS_LOCKFILES = (
    ("pnpm-lock.yaml", "pnpm"), ("bun.lockb", "bun"), ("bun.lock", "bun"),
    ("yarn.lock", "yarn"), ("package-lock.json", "npm"),
)

# package.json scripts / Makefile targets worth surfacing as verify commands.
_VERIFY_TARGETS = ("test", "tests", "lint", "typecheck", "check", "build", "fmt", "format")
_MAX_VERIFY_COMMANDS = 8
_MAX_FACT_FILE_BYTES = 256 * 1024


def _read_small(path: Path) -> str:
    try:
        if not path.is_file() or path.stat().st_size > _MAX_FACT_FILE_BYTES:
            return ""
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def project_facts(cwd: str) -> str | None:
    """Manifest, package-manager, and verify-command lines for the prompt.

    Hands the model its verification loop up front — which manifests exist,
    which package manager the lockfiles imply, and the exact test/lint/build
    entry points — instead of making it rediscover them every session. A few
    stats plus two small file reads; never raises, ``None`` when nothing was
    detected.
    """
    import json as _json

    root = Path(cwd)
    manifests = [m for m in _MANIFESTS if (root / m).is_file()]
    managers = list(dict.fromkeys(
        pm for lock, pm in (*_PY_LOCKFILES, *_JS_LOCKFILES) if (root / lock).is_file()
    ))

    verify: list[str] = []
    if (root / "scripts" / "run_tests.sh").is_file():
        verify.append("scripts/run_tests.sh")
    if (root / "package.json").is_file():
        # Any JSON shape can sit in a project's package.json: only an object
        # whose "scripts" is an object names scripts; anything else is skipped.
        try:
            manifest = _json.loads(_read_small(root / "package.json") or "{}")
        except (ValueError, RecursionError):
            manifest = None
        scripts = manifest.get("scripts") if isinstance(manifest, dict) else None
        if not isinstance(scripts, dict):
            scripts = {}
        js_pm = next((pm for lock, pm in _JS_LOCKFILES if (root / lock).is_file()), "npm")
        verify.extend(f"{js_pm} run {name}" for name in _VERIFY_TARGETS if name in scripts)
    if (root / "pytest.ini").is_file() or "[tool.pytest" in _read_small(root / "pyproject.toml"):
        verify.append("uv run pytest" if (root / "uv.lock").is_file() else "pytest")
    makefile = _read_small(root / "Makefile")
    if makefile:
        import re as _re

        verify.extend(
            f"make {name}" for name in _VERIFY_TARGETS
            if _re.search(rf"^{_re.escape(name)}\s*:", makefile, _re.MULTILINE)
        )

    lines: list[str] = []
    if manifests:
        line = f"Project manifests: {', '.join(manifests[:6])}"
        if managers:
            line += f" ({'/'.join(managers)})"
        lines.append(line)
    if verify:
        deduped = list(dict.fromkeys(verify))[:_MAX_VERIFY_COMMANDS]
        lines.append(f"Verify commands (discovered, not executed): {'; '.join(deduped)}")
    return "\n".join(lines) if lines else None


def environment_block(
    cwd: str | os.PathLike[str] = ".",
    *,
    include_volatile: bool = True,
    worker: str | None = None,
    shell: bool = True,
) -> str:
    """The compiled prompt's environment section (always renders).

    ``shell=False`` leaves out the ``Shell:`` line, for a host whose agent
    runs its own shell tool rather than Fluid's (``describe_shell`` names
    Fluid's resolved shell, which may not be the one that agent runs).

    Facts that cannot be gathered are omitted line-by-line; the block itself is
    always non-empty (cwd at minimum).

    ``worker`` is the host's text naming which machine this session runs on
    (fluid cannot know the host's worker network, so it renders the lines it
    is given, verbatim, right after the shell line). It is session-stable — it
    only changes when the session moves to another worker, which rebuilds the
    prompt there — so it belongs in this cached half. ``None``/blank omits it.

    ``include_volatile=False`` leaves out the facts that change under a running
    session — today's date, the branch, the working-tree counts, the recent
    commits — and keeps the ones fixed for its lifetime (cwd, platform, shell,
    whether cwd is a repository, the project manifests). The prompt compiler
    builds the system prompt that way and the engine re-renders the volatile
    half onto each turn with :func:`environment_note`: compiled in, a new day
    or a commit rewrote the cached prompt prefix for every session on the
    host.
    """
    cwd_str = str(Path(cwd).resolve()) if cwd else str(Path.cwd())
    lines = [
        "# Environment",
        f"Working directory: {cwd_str}",
        f"Platform: {sys.platform}",
        f"OS: {_os_version()}",
    ]
    if shell:
        lines.append(f"Shell: {describe_shell()}")
    lines.append(RELATIVE_TIME_RULE)
    if worker and worker.strip():
        lines.append(worker.strip())
    if include_volatile:
        lines.extend(turn_time_lines())
        git = git_context(cwd_str)
        in_repo = git is not None
    else:
        git = None
        in_repo = is_git_work_tree(cwd_str)
    lines.append("Git repository: yes" if in_repo else "Git repository: no")
    if git is not None:
        lines.append(git)
    facts = project_facts(cwd_str)
    if facts:
        lines.append(facts)
    if git is not None or facts:
        lines.append(
            "(git and project lines are a snapshot from session start — "
            "re-check before relying on them)"
        )
    return "\n".join(lines)


# Header of the environment details block: the recent commits and runtime
# facts, which change far less often than the per-turn lines. The native
# loop sends the block only when the path does not already hold this exact
# copy, inside the host-pinned range, and the compactor keeps the newest
# copy in view through any fold (CompactionConfig.pinned_blocks).
ENVIRONMENT_DETAILS_HEADER = "# Environment details\n"
# Per-turn date and branch; the newest pinned copy survives a digest (#1656).
ENVIRONMENT_NOTE_HEADER = "Environment as of this message:\n"


def environment_note_parts(
    cwd: str | os.PathLike[str] = ".", *, time_context: dict | None = None,
) -> tuple[str, str]:
    """The volatile environment facts as two system-reminders: the per-turn
    note (date, branch, working tree) and the details block (recent commits,
    runtime facts) under :data:`ENVIRONMENT_DETAILS_HEADER`.

    The counterpart of ``environment_block(include_volatile=False)``. Always
    renders — the date alone is worth the line — and never raises.
    """
    cwd_str = str(Path(cwd).resolve()) if cwd else str(Path.cwd())
    lines = turn_time_lines(**(time_context or {}))
    details: list[str] = []
    git = git_context_parts(cwd_str)
    if git is not None:
        head, recent = git
        lines.extend(head)
        if recent:
            details.append("Recent commits:\n" + recent)
    from fluid.context.runtime_facts import runtime_facts

    details.append(runtime_facts(cwd_str))
    body = "\n".join(lines)
    details_body = "\n".join(details)
    note = f"<system-reminder>\n{ENVIRONMENT_NOTE_HEADER}{body}\n</system-reminder>"
    return note, f"<system-reminder>\n{ENVIRONMENT_DETAILS_HEADER}{details_body}\n</system-reminder>"


def environment_note(cwd: str | os.PathLike[str] = ".", *, time_context: dict | None = None) -> str:
    """Both parts of :func:`environment_note_parts` as one text, for a
    request-only note that is never stored."""
    note, details = environment_note_parts(cwd, time_context=time_context)
    return f"{note}\n\n{details}"

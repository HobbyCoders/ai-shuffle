"""What an owner coordination chat does on its own, and what it asks the owner first.

Scope: owner coordination chats (no-project owner chats; ``query_options``
stamps the scope dict on their options). Every other session is untouched.

Every tool has a risk level, declared once in :data:`TOOL_LEVELS`:

* ``low`` goes ahead.
* ``high`` asks the owner on the permission prompt and waits for an approval
  (``app.core.owner_confirm``), whatever the session's mode.

A tool with no declared level is high, so a new built-in, MCP or plugin tool
asks until someone declares it here. Tools whose risk depends on their
arguments (shell commands, Python cells, file reads and writes, starting work
on another worker, the browser) declare a rule that can raise them to high: the
fixed list is destructive git, deletes and overwrites outside version control,
merges to a default branch, deploys and releases, worker restarts, secrets,
Vault, outward writes, spending, app security settings, and anything
outside the registered projects. A rule that cannot tell answers high.

The runtime seams decide from these levels (``harness_adapter``: the native
permission engine, the delegated PreToolUse policy and the bundled-tool
dispatch), and the approver puts a high call to the owner past any mode or
saved rule (``query_engine``). The model can ask when the app would not, but it
cannot lower a level or skip an ask, and the levels are not a setting.

A few tools put their own consent in front of the owner (a Vault
card, a grant, a one-shot approval, the screen-access card). The gate does not
ask before those as well: :data:`OWN_CONSENT_TOOLS`.

A background run of a ``work`` duty never consults these levels and never
asks: it carries no scope (``harness_adapter._assistant_scope``), its native
engine does not prompt, and its ceiling
(``session_modes.work_run_ceiling``) allows or denies every call on its own.
A call outside that ceiling is denied; it is never turned into an approval
request the owner could wave through. So ``gmail_invoke`` stays high here for
owner chats (except a draft in the agent's own conversation), while a work run
gets only the Gmail actions its capabilities list and nothing else.
"""
from __future__ import annotations

import logging
import ntpath
import os
import posixpath
import re
from typing import Any, Callable, Dict, Iterable, Mapping, Optional, Union  # noqa: F401

logger = logging.getLogger(__name__)

LOW, HIGH = "low", "high"

# What a scope dict carries (built by query_options, stamped on the session
# options, read back by the runtime seams): plain data, so it survives the
# options rebuild and never needs a database read at decision time.
#   session_id       the session the call runs in
#   home_session_id  the coordination chat it belongs to (the same session)
#   roots            absolute paths of registered projects, their checkouts,
#                    the app workspace and the temp directory
#   cwd              the session's working directory, when known
#   agent_conversation  True only in the owner agent's own conversation
Scope = Mapping[str, Any]

_WINDOWS = os.name == "nt"


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

def _norm(path: str) -> str:
    """Absolute, normalized and (on Windows) case-folded spelling of ``path``."""
    path = os.path.expanduser(path.strip().strip("\"'"))
    if _WINDOWS:
        # Git Bash and WSL spellings of a drive path: /d/x and /mnt/d/x.
        match = re.match(r"^/(?:mnt/)?([a-zA-Z])(/.*)?$", path.replace("\\", "/"))
        if match:
            path = match.group(1) + ":" + (match.group(2) or "/")
        return ntpath.normcase(ntpath.normpath(ntpath.abspath(path)))
    return posixpath.normpath(posixpath.abspath(path))


def _is_absolute(path: str) -> bool:
    path = path.strip().strip("\"'")
    return (path.startswith(("/", "~", "\\\\"))
            or bool(re.match(r"^[a-zA-Z]:[\\/]", path)))


def _inside(path: Optional[str], scope: Scope) -> bool:
    """Whether ``path`` is inside a registered project (or the workspace/temp)."""
    if not isinstance(path, str) or not path.strip():
        return False
    cwd = scope.get("cwd")
    if not _is_absolute(path):
        if not cwd:
            return False
        path = os.path.join(cwd, path.strip().strip("\"'"))
    target = _norm(path)
    sep = "\\" if _WINDOWS else "/"
    for root in scope.get("roots") or ():
        base = _norm(root)
        if target == base or target.startswith(base.rstrip(sep) + sep):
            return True
    return False


# File names and folders that hold credentials. Example and template env files
# are not secrets.
_SECRET_NAME = re.compile(
    r"(^\.env($|\.(?!example$|sample$|template$|dist$)[\w.-]+$)|\.pem$|\.key$|\.p12$|\.pfx$|"
    r"\.keystore$|\.jks$|^id_(rsa|dsa|ecdsa|ed25519)(\.pub)?$|^\.netrc$|^\.pypirc$|^\.npmrc$|"
    r"^credentials(\.\w+)?$|^secrets?\.\w+$|^managed-postgres\.json$|^\.git-credentials$)",
    re.IGNORECASE,
)
_SECRET_DIRS = {".ssh", ".aws", ".gnupg", ".kube", ".azure", ".docker", ".config/gh", ".password-store"}
# Files that configure what runs: hooks, MCP servers, agent settings, git internals.
_CONTROL_FILE = re.compile(
    r"([\\/]|^)(\.git[\\/]|\.claude[\\/](settings[^\\/]*\.json|hooks[\\/])|\.mcp\.json$|"
    r"\.fluid[\\/](config\.toml|settings[^\\/]*\.json|hooks[\\/])|\.githooks[\\/]|\.husky[\\/])",
    re.IGNORECASE,
)


def _secret_path(path: str) -> bool:
    parts = re.split(r"[\\/]+", path.strip().strip("\"'"))
    if parts and _SECRET_NAME.search(parts[-1] or ""):
        return True
    joined = "/".join(p.lower() for p in parts)
    return any(f"/{d}/" in f"/{joined}/" or joined.endswith(f"/{d}") for d in _SECRET_DIRS)


def _read_level(path: Optional[str], scope: Scope) -> str:
    """Reading a file or folder: inside the projects and not a secret."""
    if path is None or (isinstance(path, str) and not path.strip()):
        path = scope.get("cwd")
    if not isinstance(path, str):
        return HIGH
    if _secret_path(path):
        return HIGH
    return LOW if _inside(path, scope) else HIGH


def _write_level(path: Optional[str], scope: Scope) -> str:
    """Writing a file: inside the projects, not a secret, not git or hook config."""
    if not isinstance(path, str) or not path.strip():
        return HIGH
    if _secret_path(path) or _CONTROL_FILE.search(path.replace("\\", "/")):
        return HIGH
    return LOW if _inside(path, scope) else HIGH


def _glob_root(pattern: Any) -> Optional[str]:
    """The fixed directory part of a glob pattern, or None for a relative one."""
    if not isinstance(pattern, str) or not _is_absolute(pattern):
        return None
    head = re.split(r"[*?\[{]", pattern, 1)[0]
    return head.rsplit("/", 1)[0] if "/" in head else head.rsplit("\\", 1)[0]


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

_SEP = r"[^|;&\n]*"  # The rest of one simple command.
_DEFAULT_BRANCH = r"\b(main|master|trunk|develop|production|release)\b"
# Each pattern names one class on the fixed list. Matched case-insensitively
# against the whole command text, so a quoted inner command (bash -c '...')
# is read too.
_HIGH_COMMANDS = [
    # Destructive git and history rewrites.
    rf"\bgit\b{_SEP}\bpush\b{_SEP}(\s--force\b|\s--force-with-lease\b|\s-f\b|\s--delete\b|\s-d\b|\s--mirror\b|\s--prune\b|\s\+\S|\s:\S)",
    rf"\bgit\b{_SEP}\bpush\b{_SEP}(:|\s){_DEFAULT_BRANCH}",
    rf"\bgit\b{_SEP}\b(reset\s+{_SEP}--hard|clean\s+-\w*f|filter-branch|filter-repo|rebase\b|replace\b"
    rf"|commit\b{_SEP}--amend|update-ref\s+-d|reflog\s+(expire|delete)|gc\s+{_SEP}--prune"
    rf"|branch\s+{_SEP}(-\w*[dD]\b|--delete)|tag\s+{_SEP}(-d\b|--delete)|stash\s+(drop|clear)"
    rf"|checkout\s+{_SEP}(\s--\s|\s\.(\s|$)|--force|-f\b)|restore\b|worktree\s+(remove|prune)"
    rf"|remote\s+(remove|rm|set-url)|config\s+{_SEP}--global|submodule\s+deinit)",
    # GitHub: merges, releases, workflow runs, deletions, writes on others' repos, credentials.
    r"\bgh\s+(pr\s+(merge|close|comment|review|edit|lock|ready\s+--undo)|release\b|workflow\s+(run|enable|disable)"
    r"|run\s+(rerun|cancel|delete)|repo\s+(delete|archive|rename|edit|transfer|fork|sync)|issue\s+(create|comment|close|edit|delete|lock|transfer)"
    r"|gist\s+(create|edit|delete)|secret\b|variable\b|auth\b|ssh-key\b|gpg-key\b|extension\s+install|label\s+(create|delete|edit)"
    r"|cache\s+delete|api\b" + _SEP + r"(\s-X\s*(POST|PUT|PATCH|DELETE)|--method\s+(POST|PUT|PATCH|DELETE)|\s-[fF]\s|--field|--raw-field|--input))",
    # Deploys, releases, publishing, cloud and remote machines.
    r"\bwrangler\s+(deploy|publish|secret|d1\s+(execute|migrations\s+apply)|r2|kv|pages\s+deploy|versions\s+deploy|rollback|delete)",
    r"\b(npm|pnpm|yarn|bun)\s+(publish|unpublish|deprecate|login|token|owner)\b",
    r"\b(twine\s+upload|cargo\s+(publish|yank)|gem\s+push|poetry\s+publish|dotnet\s+nuget\s+push|mvn\s+deploy)\b",
    r"\bdocker\s+(push|login|logout|compose\s+" + _SEP + r"\b(up|down|restart|stop|rm|kill|pull)\b|restart|stop|kill|rm|rmi|system\s+prune|volume\s+(rm|prune)|swarm|stack|service|update)\b",
    r"\b(kubectl|helm|terraform|pulumi|ansible-playbook|flyctl|fly|vercel|netlify|firebase|heroku|railway|serverless|sls|eb|cdk|sam)\b"
    + _SEP + r"\b(apply|delete|destroy|deploy|upgrade|install|uninstall|rollout|scale|patch|edit|up|release|--prod)\b",
    r"\b(aws|az|gcloud|gsutil|doctl|oci|scp|sftp|rsync\s+" + _SEP + r":|ssh|ssh-copy-id|mosh)\b",
    r"\bfastlane\b|\bbundletool\b|\bplay\s+publish\b",
    # Worker restarts, updates and other people's processes.
    r"\b(shutdown|reboot|halt|poweroff|systemctl|launchctl|service\s+\S+\s+(start|stop|restart)|sc(\.exe)?\s+(stop|start|config|delete)"
    r"|taskkill|tskill|kill|pkill|killall|Stop-Process|Restart-Computer|Stop-Computer|Restart-Service|Stop-Service|Set-Service"
    r"|winget\s+(upgrade|install|uninstall)|choco\s+|apt(-get)?\s+(install|remove|purge|upgrade)|brew\s+(install|uninstall|upgrade)"
    r"|pip3?\s+install\s+" + _SEP + r"(--user|--break-system-packages)|npm\s+(i|install)\s+" + _SEP + r"\s-g\b)",
    # Deleting files (and their PowerShell and find spellings).
    r"(^|[\s;&|(`$])(rm|rmdir|rd|del|erase|unlink|shred|truncate|srm)(\s|$)",
    r"\b(Remove-Item|Clear-Content|Clear-Item|Remove-ItemProperty)\b|(^|[\s;&|])ri\s",
    r"\bfind\b" + _SEP + r"\s-(delete|exec\s+rm)\b|\bxargs\s+" + _SEP + r"\brm\b",
    # Secrets.
    r"(^|[\s;&|(`])(printenv|env|set|export\s+-p)\s*($|[|;&>)])|Get-ChildItem\s+env:|\bdir\s+env:|\$env:\w*(KEY|TOKEN|SECRET|PASS|CRED)",
    r"\b(security\s+find-(generic|internet)-password|cmdkey|keyring|pass\s+show|op\s+(read|item|signin)|vault\s+(read|kv|login)"
    r"|bw\s+(get|unlock)|secret-tool|gpg\s+--(decrypt|export-secret))\b",
    r"\b(cat|type|less|more|head|tail|Get-Content|gc|Select-String|grep|rg|strings|xxd|base64|cp|copy|mv|move|scp)\b" + _SEP
    + r"(\.env\b(?!\.(example|sample|template|dist)\b)|\bid_(rsa|dsa|ecdsa|ed25519)\b|\.ssh[\\/]|\.aws[\\/]|\.netrc\b|\.pypirc\b|\.npmrc\b"
    r"|\.git-credentials\b|managed-postgres\.json|\bcredentials\b|\.pem\b|\.key\b)",
    # Outward writes: HTTP methods that change something, mail, raw sockets.
    r"\bcurl\b" + _SEP + r"(\s-X\s*(POST|PUT|PATCH|DELETE)\b|--request\s+(POST|PUT|PATCH|DELETE)\b|\s(-d|--data[\w-]*|-F|--form[\w-]*|-T|--upload-file|--json)\b)",
    r"\bwget\b" + _SEP + r"--(post|method|body)",
    r"\b(Invoke-WebRequest|Invoke-RestMethod|iwr|irm)\b" + _SEP + r"(-Method\s+(Post|Put|Patch|Delete)|-Body\b|-InFile\b)",
    r"\b(sendmail|mailx?|mutt|swaks|msmtp|nc|ncat|netcat|socat|telnet)\b(\s|$)",
    # Databases (changes outside version control).
    r"\b(psql|mysql|mariadb|sqlite3|mongo|mongosh|redis-cli|sqlcmd|cqlsh)\b",
    # App and agent control: plugins that execute code, MCP servers, hooks.
    r"\b(claude|fluid)\s+(mcp|plugin|plugins|config|settings|hooks?)\b",
    # Hidden commands the text scan cannot read.
    r"\beval\b|\bInvoke-Expression\b|(^|[\s;&|(])iex(\s|$)|-EncodedCommand\b|-enc\s|FromBase64String"
    r"|\bbase64\s+(-d|--decode|-D)\b|\|\s*(ba|z|da|k)?sh\b|\|\s*(pwsh|powershell|python3?|node|perl|ruby)\b",
    # Python inline file deletes and moves (python -c, here-docs).
    r"\b(os\.(remove|unlink|rmdir|removedirs)|shutil\.(rmtree|move)|send2trash)\b|\.unlink\(|\.rmdir\(",
]
_HIGH_COMMAND_RE = re.compile("|".join(f"(?:{p})" for p in _HIGH_COMMANDS), re.IGNORECASE | re.MULTILINE)

# Absolute-path tokens: POSIX (/x, ~/x), Windows (C:\x, C:/x) and UNC (\\host).
# A leading ':' or a word character means it is part of a URL or an option.
_PATH_TOKEN = re.compile(r"""(?<![\w:/\\.=-])(~(?=[\\/]|\s|$)[^\s'"|;&<>)`]*|/[^\s'"|;&<>)`]+|[a-zA-Z]:[\\/][^\s'"|;&<>)`]*|\\\\[^\s'"|;&<>)`]+)""")
_RELATIVE_ESCAPE = re.compile(r"""(?<![\w])(\.\.[\\/][^\s'"|;&<>)`]*)""")
# System locations a command may name without touching the owner's files.
_SYSTEM_PATHS = ("/dev/null", "/dev/stdin", "/dev/stdout", "/dev/stderr", "/dev/tty", "/usr/bin/env",
                 "/bin/sh", "/bin/bash", "/usr/bin/bash", "/usr/bin/python", "/usr/bin/python3", "/usr/bin/node")


def _command_paths(text: str) -> Iterable[str]:
    for match in _PATH_TOKEN.finditer(text):
        token = match.group(1).rstrip(",.:")
        if re.fullmatch(r"/[A-Za-z?]{1,3}", token):
            continue  # A cmd.exe or PowerShell switch (/c, /s, /Q), not a path.
        if token.startswith(_SYSTEM_PATHS):
            continue
        yield token
    for match in _RELATIVE_ESCAPE.finditer(text):
        yield match.group(1)


_GIT_PUSH = re.compile(r"\bgit\b(?P<pre>[^|;&\n]*?)\bpush\b(?P<args>[^|;&\n]*)", re.IGNORECASE)
# Push options that take a value, so the value is not read as a remote or branch.
_PUSH_VALUE_OPTIONS = {"-o", "--push-option", "--repo", "--receive-pack", "--exec", "--signed"}
_DEFAULT_BRANCH_NAMES = {"main", "master", "trunk", "develop", "production", "release"}


def _git_dirs(start: str) -> Optional[tuple]:
    """``(git dir, common dir)`` of the checkout containing ``start``, or None.

    A linked worktree's ``.git`` is a file naming its git dir, whose
    ``commondir`` names the shared repository.
    """
    path = os.path.abspath(start)
    while True:
        dot_git = os.path.join(path, ".git")
        if os.path.isdir(dot_git):
            return dot_git, dot_git
        if os.path.isfile(dot_git):
            with open(dot_git, encoding="utf-8") as handle:
                text = handle.read().strip()
            if not text.startswith("gitdir:"):
                return None
            git_dir = text.split(":", 1)[1].strip()
            if not os.path.isabs(git_dir):
                git_dir = os.path.join(path, git_dir)
            common = git_dir
            common_file = os.path.join(git_dir, "commondir")
            if os.path.isfile(common_file):
                with open(common_file, encoding="utf-8") as handle:
                    common = os.path.normpath(os.path.join(git_dir, handle.read().strip()))
            return git_dir, common
        parent = os.path.dirname(path)
        if parent == path:
            return None
        path = parent


def _ref(path: str) -> Optional[str]:
    """The branch a symbolic ref file points at (``ref: refs/.../name``)."""
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read().strip()
    except OSError:
        return None
    return text.rsplit("/", 1)[-1] if text.startswith("ref:") else None


def _on_default_branch(repo_dir: Optional[str]) -> bool:
    """True when the checkout at ``repo_dir`` is on its default branch, or
    when that cannot be read (detached head, no repository): doubt asks."""
    if not repo_dir:
        return True
    try:
        dirs = _git_dirs(repo_dir)
    except OSError:
        return True
    if dirs is None:
        return True
    git_dir, common = dirs
    branch = _ref(os.path.join(git_dir, "HEAD"))
    if not branch:
        return True
    remote_default = _ref(os.path.join(common, "refs", "remotes", "origin", "HEAD"))
    return branch == remote_default or branch.lower() in _DEFAULT_BRANCH_NAMES


def _pushes_current_branch(match: "re.Match[str]") -> bool:
    """True when a ``git push`` names no branch, so it pushes the current one
    (``git push``, ``git push origin``, ``git push origin HEAD``)."""
    tokens = match.group("args").split()
    positional = []
    skip = False
    for token in tokens:
        if skip:
            skip = False
            continue
        if token in _PUSH_VALUE_OPTIONS:
            skip = True
            continue
        if token.startswith("-"):
            continue
        positional.append(token.strip("\"'"))
    refspecs = positional[1:]
    return all(ref.upper() in ("HEAD", "@") for ref in refspecs)


def _push_repo_dir(match: "re.Match[str]", cwd: Optional[str]) -> Optional[str]:
    """The checkout a push runs in: ``git -C <dir>`` if given, else the cwd."""
    pre = match.group("pre").split()
    if "-C" in pre and pre.index("-C") + 1 < len(pre):
        target = pre[pre.index("-C") + 1].strip("\"'")
        return target if os.path.isabs(target) or not cwd else os.path.join(cwd, target)
    return cwd


def _command_level(command: Any, scope: Scope) -> str:
    """A shell command: high when it matches the fixed list or names a path
    outside the registered projects, low otherwise."""
    if not isinstance(command, str) or not command.strip():
        return HIGH
    if _HIGH_COMMAND_RE.search(command):
        return HIGH
    for push in _GIT_PUSH.finditer(command):
        # A push that names no branch pushes the current one: ask when that
        # is the default branch (or the branch cannot be read).
        if _pushes_current_branch(push) and _on_default_branch(_push_repo_dir(push, scope.get("cwd"))):
            return HIGH
    for path in _command_paths(command):
        if path in ("/", "~") or _secret_path(path) or not _inside(path, scope):
            return HIGH
    if not scope.get("cwd") or not _inside(scope["cwd"], scope):
        return HIGH  # It runs somewhere outside the projects.
    return LOW


_PYTHON_HIGH = re.compile(
    r"\b(subprocess|os\.(system|popen|exec\w*|spawn\w*|remove|unlink|rmdir|removedirs|rename|replace|chmod|chown|kill|environ|getenv)"
    r"|shutil|socket|ctypes|urllib|http\.client|requests\.(post|put|patch|delete|request)|httpx\.(post|put|patch|delete|request)"
    r"|aiohttp|smtplib|ftplib|paramiko|keyring|importlib|__import__|__builtins__|__subclasses__|globals\(|getattr\(|setattr\("
    r"|exec\(|eval\(|compile\(|send2trash|pty|signal\.)|\.write_(text|bytes)\(|\.unlink\(|\.rmdir\(|\.rename\(|\.replace\("
    r"|\bopen\([^)]*,\s*['\"]?\w*[wax+]",
)


def _python_level(code: Any, scope: Scope) -> str:
    """A code-mode cell. Its tool calls are checked one by one by the engine;
    the cell itself is low only when it computes and calls those tools.
    In-process guards are defence in depth, not an OS boundary."""
    if not isinstance(code, str):
        return HIGH
    if _PYTHON_HIGH.search(code) or _HIGH_COMMAND_RE.search(code):
        return HIGH
    for path in _command_paths(code):
        if _secret_path(path) or not _inside(path, scope):
            return HIGH
    return LOW


# ---------------------------------------------------------------------------
# The declared levels
# ---------------------------------------------------------------------------

Rule = Callable[[Mapping[str, Any], Scope], str]
Level = Union[str, Rule]


def _arg(*keys: str) -> Callable[[Mapping[str, Any]], Any]:
    def get(data: Mapping[str, Any]) -> Any:
        for key in keys:
            if data.get(key) not in (None, ""):
                return data.get(key)
        return None
    return get


_path = _arg("file_path", "path", "notebook_path", "filePath")


def _read_rule(data, scope):
    return _read_level(_path(data), scope)


def _glob_rule(data, scope):
    root = _glob_root(data.get("pattern"))
    if root is not None and _read_level(root, scope) == HIGH:
        return HIGH
    return _read_level(data.get("path"), scope)


def _write_rule(data, scope):
    return _write_level(_path(data), scope)


def _multi_write_rule(data, scope):
    edits = data.get("edits")
    paths = [_path(data)] + ([e.get("file_path") for e in edits if isinstance(e, dict) and e.get("file_path")]
                             if isinstance(edits, list) else [])
    return HIGH if any(_write_level(p, scope) == HIGH for p in paths if p) or not _path(data) else LOW


def _command_rule(data, scope):
    return _command_level(data.get("command"), scope)


def _check_plugin_rule(data, scope):
    """Checking a plugin reads a folder (a path) or the owner's plugin
    sources (a plugin id); a folder is judged like any other read."""
    path = data.get("path")
    return _read_level(path, scope) if path not in (None, "") else LOW


def _start_session_rule(data, scope):
    """Starting a chat here, or in a named registered project, is ordinary
    work. A chat on another worker with no project could land anywhere.

    ``model`` (#1830) never lowers this level and is not judged here: a model
    other than the inherited one passes its own host check (the user named it,
    or the owner approves a prompt in every mode), so the level stays the one
    the worker and project give."""
    worker = data.get("worker")
    if worker in (None, "") or data.get("project") not in (None, ""):
        return LOW
    return HIGH


def _generation_preferences_rule(data: dict[str, Any], scope: Scope) -> str:
    """Reading picks is ordinary work; changing future generation consent asks."""
    return LOW if data.get("action") == "get" else HIGH


# Every tool reachable from an assistant session, by its canonical name
# (:func:`canonical`). A name that is not here is high.
TOOL_LEVELS: Dict[str, Level] = {
    # Reading and searching inside the projects.
    "Read": _read_rule,
    "NotebookRead": _read_rule,
    "LS": _read_rule,
    "LSP": _read_rule,
    "Grep": _read_rule,
    "Glob": _glob_rule,
    # Editing inside the projects.
    "Write": _write_rule,
    "Edit": _write_rule,
    "NotebookEdit": _write_rule,
    "MultiEdit": _multi_write_rule,
    # Commands.
    "Bash": _command_rule,
    "PowerShell": _command_rule,
    "Monitor": _command_rule,
    "BashOutput": LOW,
    "KillShell": LOW,
    "KillBash": LOW,
    # run_python is decided by _python_level from the cell contents and scope.
    "run_python": HIGH,
    # The harness itself: notes, skills, history, memory, questions.
    "Skill": LOW,
    "Note": LOW,
    "Plan": LOW,
    "ToolSearch": LOW,
    "HistoryExpand": LOW,
    "HistorySearch": LOW,
    "Ledger": LOW,
    "SessionSearch": LOW,
    "SessionView": LOW,
    "AskUser": LOW,
    "AskUserQuestion": LOW,
    "Remember": LOW,
    "Recall": LOW,
    "Forget": HIGH,
    "TodoWrite": LOW,
    "TodoRead": LOW,
    "ReportFindings": LOW,
    "EnterWorktree": LOW,
    "ExitWorktree": LOW,
    # Web lookups.
    "WebSearch": LOW,
    "WebFetch": LOW,
    # GET-only GitHub API reads (app.core.github_read refuses every other
    # method, bodies, fields, full URLs and graphql before gh starts).
    "GitHubRead": LOW,
    # Starting and steering work.
    "Task": LOW,
    "Agent": LOW,
    "Swarm": LOW,
    "TaskGet": LOW,
    "TaskList": LOW,
    "TaskOutput": LOW,
    "TaskStop": LOW,
    "ListAgents": LOW,
    "SendMessage": LOW,
    "ListSessions": LOW,
    "MessageSession": LOW,
    "StartSession": _start_session_rule,
    "SettleSession": LOW,
    "UnsettleSession": LOW,
    "ArchiveSession": LOW,
    "HandOffSession": HIGH,
    "RemoteTrigger": HIGH,
    "ScheduleWakeup": LOW,
    "WorkingRecord": LOW,
    "CronList": LOW,
    "CronCreate": HIGH,
    "CronDelete": HIGH,
    # CreateWatch asks inside its handler, including bypass sessions.
    "CreateWatch": LOW,
    "ListWatches": LOW,
    "PauseWatch": LOW,
    "StopWatch": LOW,
    # The owner agent's settings: a higher cap asks on its own card inside
    # the handler (app.core.agent_settings), in every mode.
    "AgentSettings": LOW,
    # The owner agent's actions (app.core.action_tools): PrepareAction only
    # stores a proposal the owner decides on its card; DecideAction acts only
    # on the owner's own typed words, which its server-side gate checks.
    "PrepareAction": LOW,
    "DecideAction": LOW,
    # The owner agent's tasks: create and change ask on the watch card inside
    # the handler (app.core.agent_tasks), in every mode.
    "AgentTask": LOW,
    # App status and the owner's own devices.
    "GetUsage": LOW,
    # Asks inside its handler, in every mode, unless the owner's own message
    # asked for the reset (app.core.agent_usage_reset).
    "UseUsageReset": LOW,
    "DeployStatus": LOW,
    "WorktreeReport": LOW,
    "GetAppErrors": LOW,
    "GetAppLogs": LOW,
    "NotifyDevices": LOW,
    "PushNotification": LOW,
    "AndroidDevices": LOW,
    "AndroidAction": HIGH,
    "DesignSync": HIGH,
    # Plugins (app/mcp/plugin_tools.py): searching and checking read; an
    # install puts files on the worker (switched off, pending review), so it asks.
    "FindPlugins": LOW,
    "CheckPlugin": _check_plugin_rule,
    "InstallPlugin": HIGH,
    # Vault: folders, machines and service credentials.
    "mcp__chat-access__ChatResources": LOW,
    "mcp__chat-access__RequestChatAccess": HIGH,
    "mcp__chat-access__ChatListFiles": HIGH,
    "mcp__chat-access__ChatReadFile": HIGH,
    "mcp__chat-access__ChatWriteFile": HIGH,
    "mcp__chat-access__ChatRunCommand": HIGH,
    "mcp__chat-access__ChatHttpRequest": HIGH,
    "mcp__chat-access__ChatCopySecret": HIGH,
    # Paid generation (spending outside the model calls themselves).
    "mcp__ai-tools__searchModels": LOW,
    "mcp__ai-tools__getGeneration": LOW,  # reads a job already paid for
    **{
        f"mcp__ai-tools__{name}": HIGH
        for name in (
            "generateImage",
            "editImage",
            "generateWithReference",
            "generateVideo",
            "imageToVideo",
            "extendVideo",
            "textTo3D",
            "imageTo3D",
            "generateAudio",
            "audioToAudio",
            "runFalModel",
        )
    },
    # App configuration: reading is fine, changing it is a security setting.
    "mcp__app-config__generationPreferences": _generation_preferences_rule,
    **{
        f"mcp__app-config__{name}": LOW
        for name in (
            "getAutomation",
            "getAutomationRuns",
            "getConfigCapabilities",
            "getConnectorStatus",
            "getHook",
            "getProfile",
            "getSubagent",
            "listAutomations",
            "listConnectors",
            "listHooks",
            "listMcpServers",
            "listProfiles",
            "listProjects",
            "listSubagents",
        )
    },
    **{
        f"mcp__app-config__{name}": HIGH
        for name in (
            "addMcpServer",
            "createAutomation",
            "createHook",
            "createProfile",
            "changeProjectRepository",
            "createProject",
            "createSubagent",
            "deleteAutomation",
            "deleteHook",
            "deleteProfile",
            "deleteSubagent",
            "removeMcpServer",
            "testHook",
            "toggleAutomation",
            "toggleConnector",
            "toggleHook",
            "toggleMcpServer",
            "triggerAutomation",
            "updateAutomation",
            "updateHook",
            "updateProfile",
            "updateSubagent",
        )
    },
    # Computer use of the owner's desktop: the access request asks; the
    # actions it grants are gated by that grant. The clipboard can hold secrets.
    "mcp__computer-use__request_access": HIGH,
    "mcp__computer-use__read_clipboard": HIGH,
    "mcp__computer-use__write_clipboard": HIGH,
    **{
        f"mcp__computer-use__{name}": LOW
        for name in (
            "click_element",
            "computer_batch",
            "cursor_position",
            "double_click",
            "focus_window",
            "hold_key",
            "key",
            "key_down",
            "key_up",
            "left_click",
            "left_click_drag",
            "left_mouse_down",
            "left_mouse_up",
            "list_displays",
            "list_granted_applications",
            "list_windows",
            "middle_click",
            "mouse_down",
            "mouse_move",
            "mouse_up",
            "open_application",
            "release_control",
            "right_click",
            "screenshot",
            "scroll",
            "set_value",
            "switch_display",
            "triple_click",
            "type",
            "ui_tree",
            "wait",
            "window_control",
            "zoom",
        )
    },
    # The app's browser: looking is fine; acting on a page can act on a
    # signed-in account, so it asks.
    **{
        f"mcp__browser__{name}": LOW
        for name in (
            "browser_status",
            "browser_snapshot",
            "browser_screenshot",
            "browser_watch",
            "browser_read_text",
            "browser_find",
            "browser_tabs",
            "browser_wait",
            "browser_console",
            "browser_network",
            "browser_resize",
            "browser_navigate",
            # Flight recorder: no account action, but while recording it runs a
            # recorder script in the tab and can throttle its CPU and network.
            # LOW on purpose, like browser_resize: it changes how the tab runs,
            # not what the signed-in account does.
            "browser_record",
        )
    },
    **{
        f"mcp__browser__{name}": HIGH
        for name in ("browser_act", "browser_batch", "browser_eval", "browser_upload")
    },
}
# Connector gateways: listing a connector's actions is fine; invoking one
# reads private data or writes on the owner's behalf (mail, chat, money).
for _connector in ("bluebubbles", "discord", "gmail", "homeassistant", "hue", "imessage", "line", "msteams",
                   "plaid", "signal", "slack", "spotify", "telegram", "whatsapp"):
    TOOL_LEVELS[f"{_connector}_actions"] = LOW
    TOOL_LEVELS[f"{_connector}_invoke"] = HIGH


def writes_gmail_draft(name: Any, tool_input: Any) -> bool:
    """Whether this call only writes a new Gmail draft: Google's own
    ``create_draft``, or that one action of the Gmail connector's generic tool
    (every other action of it, sending included, is not a draft)."""
    from app.core.google_workspace.tools import CAPABILITY_TOOLS

    key = canonical(name)
    if key == "gmail_invoke":
        return isinstance(tool_input, Mapping) and tool_input.get("action") == "create_draft"
    return key in CAPABILITY_TOOLS["mail.draft"]


def sends_mail(name: Any, tool_input: Any) -> bool:
    """Whether this call sends mail, or may: an action of the Gmail
    connector's generic tool that its catalog lists as composing mail, other
    than the draft, and any action the catalog does not list."""
    if canonical(name) != "gmail_invoke":
        return False
    from app.core.connectors.gmail_actions import ACTIONS_BY_ID

    data = tool_input if isinstance(tool_input, Mapping) else {}
    known = ACTIONS_BY_ID.get(str(data.get("action") or "").strip())  # Read as the gateway reads it.
    return known is None or (known.category == "compose" and known.id != "create_draft")


def _draft_rule(name: str) -> Rule:
    """Low for a draft written in the owner agent's own conversation (the
    owner's decision, 2026-12-26: only sending it needs a card), else high."""
    return lambda data, scope: LOW if scope.get("agent_conversation") and writes_gmail_draft(name, data) else HIGH


TOOL_LEVELS["gmail_invoke"] = _draft_rule("gmail_invoke")


# Google's own Gmail, Calendar and Drive tools (app.core.google_workspace),
# registered only in the owner agent's conversation. Reading is low: while
# they are there, every tool that could carry what they read out of the worker
# asks the owner on each call (the Google fence below). A draft stays in the
# owner's own mailbox, so writing one is low there too (:func:`_draft_rule`).
# The status tool returns only who is signed in and which capabilities.
def _google_levels() -> frozenset:
    from app.core.google_workspace.tools import MODEL_TOOLS, STATUS_TOOL

    reads = frozenset(name for name, (_service, _tool, capability) in MODEL_TOOLS.items()
                      if capability != "mail.draft")
    TOOL_LEVELS.update({name: (LOW if name in reads else _draft_rule(name)) for name in MODEL_TOOLS})
    TOOL_LEVELS[STATUS_TOOL] = LOW
    return reads | {STATUS_TOOL}


_GOOGLE_READ_TOOLS = _google_levels()

# ---------------------------------------------------------------------------
# The Google fence
# ---------------------------------------------------------------------------
#
# Once a conversation has held Google's tools (one stored fact about the
# session: ``google_workspace.fence``), private mail, calendar and Drive text
# can sit in its context. From then on EVERY tool not listed here asks the
# owner on each call, showing what it would send. It is decided before
# anything that could allow the call (the session's mode, Bypass included, a
# profile's or session's allow rules, a saved rule, an earlier "always allow",
# a PreToolUse hook's allow); a deny from any of them still wins. A turn
# nobody can answer (a wake-up, a watch, any unattended source) is refused.
# It does not depend on the coordinator scope. It has no Antigravity (ACP)
# lane: a fenced chat never starts a turn there (``fence.ACP_REFUSAL``).
#
# An allowlist on purpose: a tool nobody listed (any MCP, plugin or connector
# tool, web search and fetch, media generation, chat-app posts, StartSession,
# Task, hand-offs, messages to other sessions, memory that other sessions
# read) asks. Listed: tools that read on this worker or change only this
# conversation's own state, Google's own read tools, and the sign-in status.
# A listed tool may not write model-chosen text that the app later puts into
# ANOTHER session's context on its own: where one action does,
# :data:`_GOOGLE_FENCE_SAFE_INPUT` keeps only its other actions listed. A
# listed name counts only as the app's own tool: a prefixed name must
# resolve to an in-process or built-in registration
# (:func:`google_fence_exempt`), so an MCP server that names itself after an
# app server never inherits the list. A listed tool still keeps its level in
# TOOL_LEVELS (a secret file still asks an owner chat).
GOOGLE_FENCE_PRE_APPROVED: frozenset = frozenset({
    # Reading on this worker.
    "Read", "NotebookRead", "LS", "LSP", "Grep", "Glob", "ToolSearch", "Skill",
    "HistoryExpand", "HistorySearch", "SessionSearch", "SessionView", "ListSessions",
    "ListAgents", "TaskGet", "TaskList", "TaskOutput", "Recall",
    "GetUsage", "GetAppErrors", "GetAppLogs", "WorktreeReport", "ListWatches", "CronList",
    "mcp__chat-access__ChatResources",
    *(f"mcp__app-config__{name}" for name in (
        "getAutomation", "getAutomationRuns", "getConfigCapabilities", "getConnectorStatus", "getHook",
        "getProfile", "getSubagent", "listAutomations", "listConnectors", "listHooks", "listMcpServers",
        "listProfiles", "listProjects", "listSubagents")),
    # Questions to the owner, on this worker's own prompt.
    "AskUser", "AskUserQuestion",
    # The conversation's own state and actions: Plan, Note, TodoWrite, Ledger
    # and ScheduleWakeup keep what they write in this conversation (its plan
    # row, its own note and ledger files, its todo list, a wake of this same
    # conversation).
    "Plan", "Note", "TodoWrite", "TodoRead", "Ledger", "WorkingRecord", "ScheduleWakeup",
    "AgentSettings", "PauseWatch", "StopWatch", "TaskStop",
    # Action cards: PrepareAction only stores a proposal that the owner sees
    # in full on its card, and DecideAction acts only on the owner's own typed
    # decision, checked by the server gate, so the card is the ask.
    "PrepareAction", "DecideAction",
    # Google's own read tools and the sign-in status.
    *_GOOGLE_READ_TOOLS,
})

#: Listed tools with an action that writes model-chosen text the app puts
#: into other sessions' context without them calling a tool: only inputs
#: this accepts stay pre-approved. The working record is one store for the
#: whole account, and its items ride every owner session's turns
#: (``app.core.working_record.summary``), so ``add`` asks (``resolve`` takes
#: only an item id). A rename makes the agent's name its conversation's title,
#: which the same summary shows every other owner session, so a name change
#: asks; the other settings carry no free text.
_GOOGLE_FENCE_SAFE_INPUT: Dict[str, Callable[[Mapping[str, Any]], bool]] = {
    "WorkingRecord": lambda data: data.get("action") in ("list", "get", "resolve"),
    "AgentSettings": lambda data: data.get("action") == "read" or "name" not in data,
}

GOOGLE_FENCE_REASON = (
    "Your agent can read your Google mail, calendar or Drive in this conversation, so anything that could carry "
    "that text out of this worker asks you first, for each outgoing call. Check what it would send:"
)
GOOGLE_FENCE_NO_OWNER = (
    "Denied: this conversation holds Google mail, calendar or Drive data, so this tool needs the owner's yes on "
    "each call, and nobody can answer on this turn. Tell the owner what you wanted to do and wait for them."
)
MAIL_SEND_REASON = "Your agent never sends mail without your yes. Check who gets it and the whole text."
MAIL_SEND_NO_OWNER = (
    "Denied: sending mail needs the owner's yes on each call, and nobody can answer on this turn. Save it as a "
    "draft instead (create_draft), tell the owner what you wanted to send, and wait for them."
)
GOOGLE_FENCE_CHANGED = (
    "Denied: this call changed after the owner approved it (a hook or an edit rewrote it), so it was not run. "
    "Make the call again to ask the owner about what it would send now."
)
#: How much of a call's input the prompt shows.
FENCE_TEXT_LIMIT = 2000


#: The app's own registrations: what a prefixed listed name must resolve to.
_APP_SOURCES = ("builtin", "inproc")
#: Never exempt: an external MCP server's tool.
_NOT_APP_SOURCES = ("mcp",)


def google_fence_exempt(name: Any, tool_input: Any = None, *, source: Optional[str] = None) -> bool:
    """Whether this call is pre-approved inside the Google fence.

    ``source`` is the registration the runtime resolved the name to
    (``ToolSpec.source``: ``builtin``, ``inproc`` or ``mcp``), or None when
    the caller has no registry (the claude CLI's own built-ins, whose names
    are exact). An external MCP tool is never exempt, and a prefixed name (``mcp__<server>__<tool>``) is
    exempt only when it resolved to the app's own registration: prefix
    stripping alone would let a server called ``attachments`` or
    ``fluid_bundled`` pass its ``Read`` off as the app's.
    """
    text = str(name or "")
    key = canonical(text)
    if key not in GOOGLE_FENCE_PRE_APPROVED or source in _NOT_APP_SOURCES:
        return False
    if text.startswith("mcp__") and source not in _APP_SOURCES:
        return False
    check = _GOOGLE_FENCE_SAFE_INPUT.get(key)
    if check is None:
        return True
    try:
        return bool(check(tool_input if isinstance(tool_input, Mapping) else {}))
    except Exception:  # noqa: BLE001 - doubt asks
        return False


async def agent_may_draft(name: Any, tool_input: Any, session_id: Optional[str], *,
                          source: Optional[str] = None) -> bool:
    """Whether this call writes a Gmail draft in the owner agent's own
    conversation, which needs no card (:func:`writes_gmail_draft`; the owner's
    decision, 2026-12-26). The draft stays in the owner's mailbox: only an
    approved action card sends it (``google_workspace.send``).

    ``source`` as in :func:`google_fence_exempt`: an MCP server's tool of the
    same name never counts. A duty's background run needs none of this (its
    ceiling decides, ``session_modes.work_run_ceiling``). What the owner set
    himself still wins and is the caller's to check: a saved Deny
    (``HarnessAdapter._guard_draft_dispatch``), an ask rule or a hook
    (``_prompt_needs_owner``). Read from the database on each check; a failed
    read answers False.
    """
    if not session_id or not writes_gmail_draft(name, tool_input):
        return False
    if source in _NOT_APP_SOURCES or (str(name).startswith("mcp__") and source not in _APP_SOURCES):
        return False
    from app.core.agent_settings import is_agent_conversation
    from app.db.async_database import run_sync

    return await run_sync(is_agent_conversation, session_id)


async def agent_sends_mail(name: Any, tool_input: Any, session_id: Optional[str]) -> bool:
    """Whether this call sends mail (:func:`sends_mail`) from the owner
    agent's own conversation. The owner's decision, 2026-12-26: that always
    asks, in every mode and past every saved Allow, also when the agent never
    held Google's tools. A failed read answers True."""
    if not session_id or not sends_mail(name, tool_input):
        return False
    from app.core.owner_agent import local_active
    from app.db.async_database import run_sync

    try:
        agent = await run_sync(local_active)
    except Exception:  # noqa: BLE001 - doubt asks
        logger.warning("Could not read whose conversation %s is; asking before it sends mail", session_id,
                       exc_info=True)
        return True
    return bool(agent) and agent.get("conversation_session_id") == session_id


async def google_fence_asks(name: Any, tool_input: Any, session_id: Optional[str], *,
                            source: Optional[str] = None) -> bool:
    """Whether this call must have the owner's yes first: the owner agent
    sends mail with it (:func:`agent_sends_mail`), or the session holds the
    stored Google fact (``google_workspace.fence.held``) and the call is
    neither :func:`google_fence_exempt` nor the agent's own Gmail draft
    (:func:`agent_may_draft`). Read from the database on each check;
    nothing else decides it (not the scope, the mode or a rule). A fenced
    chat never runs on the ACP lane (``fence.ACP_REFUSAL``). A failed read
    asks."""
    if not session_id or google_fence_exempt(name, tool_input, source=source):
        return False
    if await agent_sends_mail(name, tool_input, session_id):
        return True
    if await agent_may_draft(name, tool_input, session_id, source=source):
        return False
    from app.core.google_workspace import fence
    from app.db.async_database import run_sync

    try:
        return bool(await run_sync(fence.held, session_id))
    except Exception:  # noqa: BLE001 - doubt asks
        logger.warning("Could not read the Google fence for %s; asking the owner", session_id, exc_info=True)
        return True


def fence_reason(name: Any, tool_input: Any) -> str:
    """Why a call :func:`google_fence_asks` holds back is asked about."""
    return MAIL_SEND_REASON if sends_mail(name, tool_input) else GOOGLE_FENCE_REASON


def fence_no_owner(name: Any, tool_input: Any) -> str:
    """The refusal of such a call when nobody can answer."""
    return MAIL_SEND_NO_OWNER if sends_mail(name, tool_input) else GOOGLE_FENCE_NO_OWNER


async def fence_card(name: Any, tool_input: Any, session_id: Optional[str]) -> tuple[str, str]:
    """The card's ``(title, description)``. The card shows the call's whole
    input under them. For mail the title names who really gets it, which a
    reply's input does not say; ``LookupError`` (a sentence) when that can't
    be told, so the call is refused rather than shown without it."""
    if not sends_mail(name, tool_input):
        return "Text leaving this worker", fence_prompt(tool_input)
    from app.mcp.connector_gateway_sdk import mail_recipients

    return await mail_recipients(session_id, tool_input), MAIL_SEND_REASON


def fence_prompt(tool_input: Any) -> str:
    """The fence card's description: the reason and what would be sent."""
    return GOOGLE_FENCE_REASON + "\n" + outgoing_text(tool_input)


def outgoing_text(tool_input: Any) -> str:
    """What a fenced call would send, for the prompt: its whole input,
    truncated. Never shortened to a summary the model wrote."""
    import json

    try:
        text = json.dumps(tool_input, ensure_ascii=False, indent=1, sort_keys=True, default=str)
    except (TypeError, ValueError):
        text = str(tool_input)
    return text if len(text) <= FENCE_TEXT_LIMIT else text[:FENCE_TEXT_LIMIT] + "\n[...]"


_PREFIXES = ("mcp__fluid_bundled__", "mcp__builtins__", "mcp__attachments__")


def canonical(name: Any) -> str:
    """The table's spelling of a tool name: transport prefixes off, so
    ``mcp__fluid_bundled__mcp__builtins__Task`` and ``Task`` are one tool."""
    text = str(name or "")
    changed = True
    while changed:
        changed = False
        for prefix in _PREFIXES:
            if text.startswith(prefix):
                text, changed = text[len(prefix):], True
    return text


def declared(name: Any) -> bool:
    """Whether ``name`` has a declared level (tests guard the built-ins)."""
    return canonical(name) in TOOL_LEVELS


def level(name: Any, tool_input: Any, scope: Scope, *, spec_risk: Optional[str] = None) -> str:
    """``low`` or ``high`` for one call in an assistant session.

    ``spec_risk`` is accepted for caller compatibility, but cannot lower the
    cell-content rating. Never raises: a rule that fails answers high.
    """
    key = canonical(name)
    data = tool_input if isinstance(tool_input, Mapping) else {}
    try:
        if key == "run_python":
            return _python_level(data.get("code"), scope)
        declared_level = TOOL_LEVELS.get(key, HIGH)
        if callable(declared_level):
            return HIGH if declared_level(data, scope) != LOW else LOW
        return declared_level if declared_level in (LOW, HIGH) else HIGH
    except Exception:  # noqa: BLE001 — doubt asks
        logger.warning("Assistant risk rule failed for %s; asking the owner", key, exc_info=True)
        return HIGH


# ---------------------------------------------------------------------------
# Tools that put their own consent in front of the owner
# ---------------------------------------------------------------------------

def _always(data: Mapping[str, Any], mode: Optional[str]) -> bool:
    return True


def _outside_bypass(data: Mapping[str, Any], mode: Optional[str]) -> bool:
    return mode != "bypassPermissions"


def _chat_http_consent(data: Mapping[str, Any], mode: Optional[str]) -> bool:
    # A batch is covered by the grant alone only when every request in it
    # reads; one write (or a malformed batch) keeps the Bypass gate.
    from app.core import vault_http_batch
    try:
        batch = vault_http_batch.items(data)
    except Exception:  # noqa: BLE001 — doubt keeps the owner's yes in Bypass
        return _outside_bypass(data, mode)
    calls = [data] if batch is None else batch
    if all(isinstance(c.get("method"), str) and c["method"].upper() in ("GET", "HEAD") for c in calls):
        return True
    return _outside_bypass(data, mode)


def _computer_access_consent(data: Mapping[str, Any], mode: Optional[str]) -> bool:
    # Ask and Accept Edits show the access card on every request a saved
    # Allow rule doesn't already cover. Bypass shows
    # it on the session's first grant only, and the delegated CLI's Auto
    # classifier may approve without a prompt, so there the gate stays.
    return mode not in ("bypassPermissions", "auto")


#: The tools whose own card, or the grant behind them, already collects the
#: owner's decision, and when it does. A yes/no before such a call would be a
#: second gate for one decision (the owner: "things that still require a
#: permission step with UI shouldn't also require a yes/no to even call it",
#: #527).
#: So the owner gate stands aside for a call its own consent covers in the
#: session's mode, and still asks where that mode skips it. Outside Bypass a
#: saved Deny rule still wins (``harness_adapter`` checks it at dispatch);
#: Bypass skips saved rules for these tools as for every tool. Nothing here
#: grants access: the card, the grant's scope, its expiry and Away mode decide.
#:
#: * RequestChatAccess: the Vault card, in every mode. The owner
#:   approves it there (and types any secret there); Away refuses it.
#: * ChatListFiles, ChatReadFile, ChatHttpRequest GET/HEAD (every request of a
#:   batch): inside a grant the owner approved; the broker refuses anything
#:   outside it or after expiry.
#: * ChatRunCommand, ChatWriteFile, other ChatHttpRequest methods: the broker's
#:   one-shot card, outside Bypass. In Bypass the grant card promises no repeat
#:   approval, so the owner gate asks as before.
#: * ChatCopySecret: the broker's one-shot card in every mode, Bypass included.
#: * computer-use request_access: the screen-access card on every request in
#:   Ask and Accept Edits (a saved Allow rule skips it, as in other chats). In Bypass and Auto the gate stays, and the approver
#:   shows that same card instead of a yes/no (``query_engine``).
#:
#: AskUser/AskUserQuestion are low already (questions never pass the gate).
OWN_CONSENT_TOOLS: Dict[str, Callable[[Mapping[str, Any], Optional[str]], bool]] = {
    "mcp__chat-access__RequestChatAccess": _always,
    "mcp__chat-access__ChatListFiles": _always,
    "mcp__chat-access__ChatReadFile": _always,
    "mcp__chat-access__ChatHttpRequest": _chat_http_consent,
    "mcp__chat-access__ChatRunCommand": _outside_bypass,
    "mcp__chat-access__ChatWriteFile": _outside_bypass,
    "mcp__chat-access__ChatCopySecret": _always,
    "mcp__computer-use__request_access": _computer_access_consent,
}


def has_own_consent(name: Any) -> bool:
    """Whether ``name`` is one of :data:`OWN_CONSENT_TOOLS`."""
    return canonical(name) in OWN_CONSENT_TOOLS


def own_consent_covers(name: Any, tool_input: Any, permission_mode: Optional[str]) -> bool:
    """Whether the tool's own card or grant decides this call in this mode."""
    rule = OWN_CONSENT_TOOLS.get(canonical(name))
    if rule is None:
        return False
    try:
        return bool(rule(tool_input if isinstance(tool_input, Mapping) else {}, permission_mode))
    except Exception:  # noqa: BLE001 — doubt keeps the owner's yes
        logger.warning("Own-consent rule failed for %s; asking the owner", name, exc_info=True)
        return False


def needs_owner(name: Any, tool_input: Any, scope: Optional[Scope], *, spec_risk: Optional[str] = None,
                permission_mode: Optional[str] = None) -> bool:
    """True when this call must wait for the owner's approval.

    ``permission_mode`` is the session's live mode; a tool whose own consent
    covers the call in that mode (:data:`OWN_CONSENT_TOOLS`) does not ask first.
    """
    if not scope or own_consent_covers(name, tool_input, permission_mode):
        return False
    return level(name, tool_input, scope, spec_risk=spec_risk) == HIGH


ASK_REASON = (
    "This needs the owner's yes. The app is asking them in the starting owner's conversation; "
    "wait for their answer and do not try another way to do the same thing."
)
NO_OWNER_DENIAL = (
    "Denied: this action needs the owner's yes in the starting conversation, and "
    "nobody can be asked from here. Tell the owner what you wanted to do."
)

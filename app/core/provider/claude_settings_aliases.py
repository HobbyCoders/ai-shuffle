"""Claude settings rules that name a merged tool's old names (delegated leg).

The claude CLI applies the permission rules of the settings files it loads to
the names it is shown. After a tool family is merged (``app.mcp.tool_aliases``)
it is shown only the new tool (``mcp__fluid_bundled__mcp__app-config__hooks``),
so a ``deny`` or ``ask`` rule a user wrote for an old tool
(``mcp__fluid_bundled__mcp__app-config__deleteHook``) no longer matches there.
This module finds those rules so the bridge can still apply them to the action
the old tool became: a deny refuses the call, naming the rule; an ask puts the
call to the app's approver.

Only rules that name an old spelling and NOT the new tool are applied here: a
rule that also matches the new tool (``mcp__fluid_bundled__*``) is the CLI's own
business and it already applied it. Both spellings of the old name count, the
bridged one and the registry one (``mcp__app-config__deleteHook``).

An ``allow`` rule for an old name is not reproduced: the CLI asks once more for
that action, which the app's approver answers. Hook matchers in Claude settings
that name old tools cannot be reproduced either; the docs say to update them.

Files read, as the CLI loads them for the session's ``setting_sources`` (None:
all three): user (the CLI's config folder) ``settings.json``; project ``<cwd>/.claude/settings.json``;
local ``<cwd>/.claude/settings.local.json``. Managed (policy) settings always
load. Only ``permissions.deny`` and ``permissions.ask`` are read; nothing else
in a file is kept or logged. A file that is missing or not valid JSON adds no
rules, as the CLI would load none from it.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

BUNDLED_PREFIX = "mcp__fluid_bundled__"

#: The CLI's managed (policy) settings file, per platform. Always loaded.
_MANAGED_SETTINGS = {
    "darwin": "/Library/Application Support/ClaudeCode/managed-settings.json",
    "win32": r"C:\ProgramData\ClaudeCode\managed-settings.json",
}
_MANAGED_SETTINGS_DEFAULT = "/etc/claude-code/managed-settings.json"


@dataclass(frozen=True)
class SettingsRule:
    """One ``deny`` / ``ask`` entry and the settings scope it came from."""

    decision: str  # "deny" | "ask"
    rule: str
    scope: str  # "user" | "project" | "local" | "managed"


def settings_files(
    setting_sources: Optional[Sequence[str]],
    cwd: Optional[str],
    user_dir: Optional[Path] = None,
) -> List[Tuple[str, Path]]:
    """``(scope, path)`` of every settings file the CLI loads for this session.

    ``user_dir`` is the CLI's config folder (the ``CLAUDE_CONFIG_DIR`` it is
    spawned with); None reads this process's, else ``~/.claude``.
    """
    sources = ("user", "project", "local") if setting_sources is None else tuple(setting_sources)
    files: List[Tuple[str, Path]] = []
    if "user" in sources:
        if user_dir is None:
            configured = os.environ.get("CLAUDE_CONFIG_DIR")
            user_dir = Path(configured).expanduser() if configured else Path.home() / ".claude"
        files.append(("user", user_dir / "settings.json"))
    if cwd:
        if "project" in sources:
            files.append(("project", Path(cwd) / ".claude" / "settings.json"))
        if "local" in sources:
            files.append(("local", Path(cwd) / ".claude" / "settings.local.json"))
    files.append(("managed", Path(_MANAGED_SETTINGS.get(sys.platform, _MANAGED_SETTINGS_DEFAULT))))
    return files


# path -> (mtime_ns, size, rules); a file is re-read only when it changes.
_CACHE: Dict[str, Tuple[int, int, Tuple[SettingsRule, ...]]] = {}


def _file_rules(scope: str, path: Path) -> Tuple[SettingsRule, ...]:
    try:
        stat = path.stat()
    except OSError:
        return ()
    key = str(path)
    cached = _CACHE.get(key)
    if cached is not None and cached[:2] == (stat.st_mtime_ns, stat.st_size):
        return cached[2]
    rules: Tuple[SettingsRule, ...] = ()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        logger.warning("Claude %s settings could not be read as JSON; no rules taken from it", scope)
        data = None
    permissions = data.get("permissions") if isinstance(data, dict) else None
    if isinstance(permissions, dict):
        rules = tuple(
            SettingsRule(decision, entry.strip(), scope)
            for decision in ("deny", "ask")
            for entry in (permissions.get(decision) or ())
            if isinstance(entry, str) and entry.strip()
        )
    _CACHE[key] = (stat.st_mtime_ns, stat.st_size, rules)
    return rules


def load_rules(files: Iterable[Tuple[str, Path]]) -> List[SettingsRule]:
    return [rule for scope, path in files for rule in _file_rules(scope, path)]


def rule_matches(rule: str, name: str) -> bool:
    """Whether one settings rule names ``name``, as the CLI reads MCP rules:
    the exact name, the whole server (``mcp__server``), or a ``*`` glob
    (``mcp__server__*``). A rule with a specifier (``Tool(...)``) is not an
    MCP tool rule."""
    if "(" in rule:
        return False
    if rule == name:
        return True
    if rule.startswith("mcp__") and "__" not in rule[len("mcp__"):] and name.startswith(rule + "__"):
        return True
    return "*" in rule and fnmatch.fnmatchcase(name, rule)


def _spellings(registry_name: str) -> Tuple[str, str]:
    bare = registry_name[len(BUNDLED_PREFIX):] if registry_name.startswith(BUNDLED_PREFIX) else registry_name
    return bare, BUNDLED_PREFIX + bare


def old_name_rule(
    rules: Iterable[SettingsRule], name: str, tool_input: Any,
) -> Optional[Tuple[SettingsRule, str]]:
    """The settings rule that decides this merged call through an old name.

    ``(rule, old name)`` for the first deny that names the old tool of the
    call's action (either spelling) without naming the new tool; else the
    first such ask; else None (not a merged call, or no such rule).
    """
    from app.mcp.tool_aliases import aliases

    args = tool_input if isinstance(tool_input, dict) else {}
    alias = aliases.action_alias(name, args)
    if alias is None or not aliases.is_merged(name):
        return None
    old = _spellings(alias.legacy)
    new = _spellings(alias.tool)
    found: Dict[str, SettingsRule] = {}
    for rule in rules:
        if rule.decision in found:
            continue
        if any(rule_matches(rule.rule, n) for n in new):
            continue
        if any(rule_matches(rule.rule, n) for n in old):
            found[rule.decision] = rule
    for decision in ("deny", "ask"):
        if decision in found:
            return found[decision], alias.legacy
    return None


def deny_message(rule: SettingsRule, old_name: str, name: str, tool_input: Any) -> str:
    action = tool_input.get("action") if isinstance(tool_input, dict) else None
    tool = name.rsplit("__", 1)[-1]
    return (
        f"Denied by the deny rule `{rule.rule}` in your Claude {rule.scope} settings: "
        f"it names {old_name.rsplit('__', 1)[-1]}, which is now {tool} action={action}. "
        "Do not retry this action through another tool."
    )

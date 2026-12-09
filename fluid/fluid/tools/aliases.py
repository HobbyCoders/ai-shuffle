"""Action aliases: the old names of tools merged into one tool per resource.

A family of single-purpose tools (``listHooks``, ``createHook``, ``deleteHook``
...) can be merged into one tool with an ``action`` argument (``hooks``). The
host registers which old name is which action of which new tool
(:func:`register`); this module answers every question a gate asks about a
call in either spelling, so rules and lists written against the old names keep
deciding the same operations:

* :func:`call_forms` — every ``(name, input)`` a rule or hook matcher may be
  written against for one concrete call: the call itself and its counterpart.
  ``hooks`` with ``action="delete"`` is also ``deleteHook`` without the action;
  ``deleteHook`` is also ``hooks`` with ``action="delete"``. A rule or matcher
  that selects either form selects the call.
* :func:`gate_name` — the name a session's tool surface (allow and deny lists)
  is checked against for one call: the old name of the call's action. A
  surface predicate made alias-aware with :func:`allowed_by` /
  :func:`denied_by` then permits the call exactly when it permitted that old
  tool before the merge, or when it names the new tool.
* :func:`allowed_by` / :func:`denied_by` — name-only surface checks (what to
  list): a new tool is listed when any of its actions is permitted and hidden
  when its own name is denied or every old name is.

Names may carry the delegated bridge's transport prefix
(``mcp__fluid_bundled__``); the counterpart keeps the same prefix.

The registry knows nothing about aliases: an old name stays callable because
the host registers it as a non-discoverable tool (``ToolSpec.discoverable``),
which no catalog, deferred list or ToolSearch shows.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping

BUNDLED_PREFIX = "mcp__fluid_bundled__"
ACTION_KEY = "action"


@dataclass(frozen=True)
class ActionAlias:
    """One old tool name and the action of the new tool it became.

    ``legacy_action`` is set when the old tool itself took an ``action``
    argument: that value of it (``generationPreferences`` ``action="get"``) is
    this alias, and the old tool spans several aliases.
    """

    legacy: str
    tool: str
    action: str
    legacy_action: str | None = None


_BY_LEGACY: dict[str, tuple[ActionAlias, ...]] = {}
_BY_TOOL: dict[str, dict[str, ActionAlias]] = {}
# Old names the delegated bridge lists to the claude CLI (deferred), when the
# host asks for that (see ``register``'s ``cli_listed``). Empty by default.
_CLI_LISTED: set[str] = set()


def register(aliases: Iterable[ActionAlias], *, cli_listed: bool = False) -> None:
    """Add a family's aliases. Idempotent; re-registering replaces an entry."""
    for alias in aliases:
        group = [a for a in _BY_LEGACY.get(alias.legacy, ()) if a.action != alias.action]
        _BY_LEGACY[alias.legacy] = (*group, alias)
        _BY_TOOL.setdefault(alias.tool, {})[alias.action] = alias
        if cli_listed:
            _CLI_LISTED.add(alias.legacy)
        else:
            _CLI_LISTED.discard(alias.legacy)


def registered() -> tuple[ActionAlias, ...]:
    """Every registered alias, in registration order of the old names."""
    return tuple(a for group in _BY_LEGACY.values() for a in group)


def legacy_names() -> tuple[str, ...]:
    """The old names, unprefixed registry spellings."""
    return tuple(_BY_LEGACY)


def cli_listed(name: str) -> bool:
    """Whether the delegated bridge lists this old name to the claude CLI."""
    return _split(name)[1] in _CLI_LISTED


def _split(name: str) -> tuple[str, str]:
    text = str(name or "")
    if text.startswith(BUNDLED_PREFIX):
        return BUNDLED_PREFIX, text[len(BUNDLED_PREFIX):]
    return "", text


def is_merged(name: str) -> bool:
    return _split(name)[1] in _BY_TOOL


def is_legacy(name: str) -> bool:
    return _split(name)[1] in _BY_LEGACY


def actions_of(name: str) -> tuple[str, ...]:
    """A merged tool's actions, in registration order (empty otherwise)."""
    return tuple(_BY_TOOL.get(_split(name)[1], {}))


def legacy_of(name: str) -> tuple[str, ...]:
    """A merged tool's old names, prefixed like ``name``, without repeats."""
    prefix, core = _split(name)
    seen: dict[str, None] = {}
    for alias in _BY_TOOL.get(core, {}).values():
        seen[prefix + alias.legacy] = None
    return tuple(seen)


def merged_of(name: str) -> str | None:
    """An old name's merged tool, prefixed like ``name``."""
    prefix, core = _split(name)
    group = _BY_LEGACY.get(core)
    return prefix + group[0].tool if group else None


def action_alias(name: str, input: Mapping[str, Any] | None) -> ActionAlias | None:
    """The alias one concrete call is, in either spelling, or None.

    A merged call whose ``action`` is unknown, and an old ``action`` tool call
    whose action value is unknown, are no alias: the tool refuses them itself.
    """
    _prefix, core = _split(name)
    args = input or {}
    actions = _BY_TOOL.get(core)
    if actions is not None:
        action = args.get(ACTION_KEY)
        return actions.get(action) if isinstance(action, str) else None
    for alias in _BY_LEGACY.get(core, ()):
        if alias.legacy_action is None or args.get(ACTION_KEY) == alias.legacy_action:
            return alias
    return None


def to_merged(name: str, input: Mapping[str, Any] | None) -> tuple[str, dict[str, Any]] | None:
    """An old-name call as the merged tool's call (None when not an old name)."""
    prefix, core = _split(name)
    if core not in _BY_LEGACY:
        return None
    alias = action_alias(name, input)
    if alias is None:
        return None
    args = {k: v for k, v in (input or {}).items() if k != ACTION_KEY}
    return prefix + alias.tool, {ACTION_KEY: alias.action, **args}


def to_legacy(name: str, input: Mapping[str, Any] | None) -> tuple[str, dict[str, Any]] | None:
    """A merged call as its old tool's call (None when not a known action)."""
    prefix, core = _split(name)
    if core not in _BY_TOOL:
        return None
    alias = action_alias(name, input)
    if alias is None:
        return None
    args = {k: v for k, v in (input or {}).items() if k != ACTION_KEY}
    if alias.legacy_action is not None:
        args = {ACTION_KEY: alias.legacy_action, **args}
    return prefix + alias.legacy, args


def call_forms(name: str, input: Mapping[str, Any] | None) -> list[tuple[str, dict[str, Any]]]:
    """``[(name, input)]`` plus the call's counterpart spelling, when it has one."""
    args = dict(input or {})
    forms = [(name, args)]
    other = to_legacy(name, args) or to_merged(name, args)
    if other is not None:
        forms.append(other)
    return forms


def call_names(name: str, input: Mapping[str, Any] | None) -> tuple[str, ...]:
    """The names of :func:`call_forms` (for name matchers that see no input)."""
    return tuple(n for n, _ in call_forms(name, input))


def gate_name(name: str, input: Mapping[str, Any] | None) -> str:
    """The name a tool-surface predicate judges this call by.

    For a merged call with a known action, the old name of that action (same
    prefix); otherwise ``name``. Judged by an alias-aware predicate
    (:func:`allowed_by` / :func:`denied_by`) this permits the call exactly when
    the old tool, or the merged tool, is permitted.
    """
    legacy = to_legacy(name, input)
    return legacy[0] if legacy is not None else name


def unavailable(name: str, input: Mapping[str, Any] | None) -> str:
    """The refusal for a call the tool surface does not permit.

    A merged call names its action, so a model whose other actions still run
    can tell which operation was refused.
    """
    alias = action_alias(name, input) if _split(name)[1] in _BY_TOOL else None
    action = f" action={alias.action}" if alias is not None else ""
    return f"tool not available in this session: {name}{action}"


def spellings(name: str) -> tuple[str, ...]:
    """``name`` plus its old names (merged tool) or its merged tool (old name)."""
    merged = merged_of(name)
    if merged is not None:
        return (name, merged)
    return (name, *legacy_of(name))


def allowed_by(name: str, match: Callable[[str], bool]) -> bool:
    """An allow surface's verdict on ``name``: any spelling matches.

    For a merged tool this lists it when at least one action is permitted; the
    per-call gate (:func:`gate_name`) then refuses the actions that are not.
    """
    return any(match(s) for s in spellings(name))


def denied_by(name: str, match: Callable[[str], bool]) -> bool:
    """A deny list's verdict on ``name``.

    An old name is denied when it or its merged tool is. A merged tool is
    denied (hidden) when its own name is, or when every old name is; a deny on
    some old names only refuses those actions at the per-call gate.
    """
    if match(name):
        return True
    merged = merged_of(name)
    if merged is not None:
        return match(merged)
    legacy = legacy_of(name)
    return bool(legacy) and all(match(n) for n in legacy)


def surface_permits(
    name: str,
    allow: Callable[[str], bool] | None,
    deny: Callable[[str], bool] | None,
) -> bool:
    """Allow surface then deny list, alias-aware (deny wins)."""
    if deny is not None and denied_by(name, deny):
        return False
    return allow is None or allowed_by(name, allow)


def session_allowed(
    always_allowed: Mapping[str, Any], name: str, input: Mapping[str, Any] | None
) -> bool:
    """Whether an "allow always" recorded under the call's other spelling
    covers it. ``always_allowed`` maps a tool name to the labels allowed, or
    to None for every call (``PermissionEngine`` / ``DelegatedLoop``); a merged
    tool's labels are its old names (:func:`session_scope`)."""
    alias = action_alias(name, input)
    if alias is None:
        return False
    prefix, _core = _split(name)
    if is_merged(name):
        key = prefix + alias.legacy
        return key in always_allowed and always_allowed[key] is None
    labels = always_allowed.get(prefix + alias.tool, ())
    return labels is None or alias.legacy in labels


def granted(name: str, input: Mapping[str, Any] | None, match: Callable[[str], bool]) -> bool:
    """Whether a grant list written per old name (``match``) pre-approves this
    merged call: the old name of its action is granted. False for any other
    call, which the grant list judges by its own name."""
    if not is_merged(name):
        return False
    gate = gate_name(name, input)
    return gate != name and match(gate)


def session_scope(name: str) -> Callable[[dict[str, Any]], frozenset[str] | None] | None:
    """A ``ToolSpec.session_scope`` for a merged tool: an "allow always" covers
    the old tool of the action it was given for, as it did before the merge
    (the old name is the label, so the actions of one old ``action`` tool
    share one allow, as they did)."""
    if not is_merged(name):
        return None

    def scope(input: dict[str, Any]) -> frozenset[str] | None:
        alias = action_alias(name, input)
        return frozenset({alias.legacy}) if alias is not None else None

    return scope

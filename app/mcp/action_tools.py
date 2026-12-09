"""One tool per resource with an ``action`` argument, built from per-action tools.

A tool family written as one ``@tool`` per operation (``listHooks``,
``createHook``, ``deleteHook`` ...) is offered to models as one tool per
resource (``hooks``) without rewriting a handler:

* :func:`merge_action_tool` builds the merged tool. Its schema is ``action``
  plus the union of the per-action tools' arguments; its handler checks the
  call against the chosen action's own schema (required arguments, arguments
  that action does not take, enum values) and answers a mistake with one error
  naming the action and the argument, then runs the per-action handler, so
  results are the per-action tool's results.
* :func:`legacy_alias_tools` keeps the old names callable: each becomes a
  non-discoverable tool (listed nowhere) whose handler is the merged tool's,
  with its action filled in. Which old name is which action comes from the
  family's alias table (``app.mcp.tool_aliases``), the one place a later
  release deletes them from.

Permissions follow the old names through ``fluid.tools.aliases`` (registered by
the alias table): rules, hook matchers, tool lists and risk classes written
against an old name apply to the same action of the merged tool.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from typing import Any, Mapping

from app.mcp.config_helpers import _error


@dataclass(frozen=True)
class ActionSpec:
    """One action of a merged tool: the per-action tool that implements it.

    ``fixed`` are arguments the merged tool always passes to that handler (an
    old tool that took its own ``action`` argument gets its value here); a
    caller may not set them.
    """

    tool: Any
    fixed: Mapping[str, Any] = field(default_factory=dict)


def _types(prop: Mapping[str, Any]) -> list:
    raw = prop.get("type")
    if raw is None:
        return []
    return list(raw) if isinstance(raw, list) else [raw]


def _merge_property(variants: list[dict[str, Any]], description: str | None) -> dict[str, Any]:
    """One schema for a property several actions take, wide enough for each.

    Identical variants collapse to one. Otherwise the widest: the union of
    types and of enum values, the nested shape of the first variant that has
    one. Per-action limits are checked by the handler, not the schema.
    """
    unique = []
    for v in variants:
        if v not in unique:
            unique.append(v)
    if len(unique) == 1:
        merged = copy.deepcopy(unique[0])
    else:
        merged = copy.deepcopy(max(unique, key=lambda v: len(str(v.get("description") or ""))))
        types: list = []
        for v in unique:
            for t in _types(v):
                if t not in types:
                    types.append(t)
        if types:
            merged["type"] = types[0] if len(types) == 1 else types
        if any("enum" in v for v in unique):
            if all("enum" in v for v in unique):
                values: list = []
                for v in unique:
                    for value in v["enum"]:
                        if value not in values:
                            values.append(value)
                merged["enum"] = values
            else:
                merged.pop("enum", None)
        for key in ("minimum", "maximum"):
            if not all(v.get(key) == merged.get(key) for v in unique):
                merged.pop(key, None)
    if description is not None:
        if description:
            merged["description"] = description
        else:
            merged.pop("description", None)
    return merged


def _schema(tool: Any) -> dict[str, Any]:
    schema = getattr(tool, "input_schema", None) or {}
    return schema if isinstance(schema, dict) else {}


def merged_schema(
    actions: Mapping[str, ActionSpec],
    descriptions: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """``action`` plus the union of every action's arguments.

    ``descriptions`` replaces a property's description (an empty string drops
    it), so the merged schema says once what the per-action schemas repeated.
    """
    variants: dict[str, list[dict[str, Any]]] = {}
    for spec in actions.values():
        for key, prop in (_schema(spec.tool).get("properties") or {}).items():
            if key in spec.fixed or key == "action":
                continue
            variants.setdefault(key, []).append(prop)
    overrides = descriptions or {}
    properties: dict[str, Any] = {"action": {"type": "string", "enum": list(actions)}}
    for key, group in variants.items():
        properties[key] = _merge_property(group, overrides.get(key))
    return {
        "type": "object",
        "properties": properties,
        "required": ["action"],
        "additionalProperties": False,
    }


def _action_args(spec: ActionSpec) -> tuple[dict[str, Any], list[str]]:
    schema = _schema(spec.tool)
    props = {k: v for k, v in (schema.get("properties") or {}).items() if k not in spec.fixed}
    required = [k for k in (schema.get("required") or []) if k not in spec.fixed]
    return props, required


def _enum_error(tool_name: str, action: str, key: str, value: Any, prop: Mapping[str, Any]) -> str | None:
    allowed = prop.get("enum")
    if not isinstance(allowed, list) or value in allowed:
        return None
    shown = ", ".join(json.dumps(v) if not isinstance(v, str) else v for v in allowed)
    return f"{tool_name} action={action}: {key} must be one of {shown} (got {json.dumps(value, default=str)})."


def check_call(tool_name: str, actions: Mapping[str, ActionSpec], args: Mapping[str, Any]) -> tuple[str | None, str | None, dict[str, Any]]:
    """``(error, action, handler_args)`` for one call of a merged tool.

    The error names the action and every missing or unexpected argument, so a
    model can fix the call in one retry. A ``null`` for an argument the action
    does not take counts as absent.
    """
    action = args.get("action")
    if action not in actions:
        choices = ", ".join(actions)
        got = "no action" if action is None else f"action={json.dumps(action, default=str)}"
        return f"{tool_name}: {got} is not valid. Set action to one of: {choices}.", None, {}
    spec = actions[action]
    props, required = _action_args(spec)
    given = {k: v for k, v in args.items() if k != "action" and not (v is None and k not in props)}
    missing = [k for k in required if given.get(k) is None]
    unexpected = [k for k in given if k not in props]
    problems = []
    if missing:
        problems.append(f"missing {', '.join(missing)}")
    if unexpected:
        takes = ", ".join(props) or "no other arguments"
        problems.append(f"does not take {', '.join(unexpected)} (it takes: {takes})")
    if problems:
        return f"{tool_name} action={action}: {'; '.join(problems)}.", action, {}
    for key, value in given.items():
        if value is None:
            continue
        error = _enum_error(tool_name, action, key, value, props[key])
        if error:
            return error, action, {}
    return None, action, {**spec.fixed, **given}


def merge_action_tool(
    name: str,
    description: str,
    actions: Mapping[str, ActionSpec],
    *,
    property_descriptions: Mapping[str, str] | None = None,
) -> Any:
    """The merged tool: one ``action`` per entry of ``actions``.

    The returned object carries ``actions`` (the ActionSpecs, for aliases and
    risk classes) next to the usual ``@tool`` fields.
    """
    from app.mcp.inproc import tool

    schema = merged_schema(actions, property_descriptions)

    @tool(name, description, schema)
    async def handler(args: dict[str, Any]) -> dict:
        error, action, call_args = check_call(name, actions, args or {})
        if error:
            return _error(error)
        return await actions[action].tool.handler(call_args)

    handler.actions = dict(actions)  # type: ignore[attr-defined]
    return handler


def legacy_alias_tools(merged: list[Any], aliases: list[Any]) -> list[Any]:
    """Non-discoverable tools for every old name of the ``merged`` tools.

    ``aliases`` are ``fluid.tools.aliases.ActionAlias`` entries whose ``tool``
    is ``mcp__<server>__<merged name>``. Each old tool keeps its own schema
    (the shape old callers send) and runs through the merged tool's handler,
    so the action's checks and result are the merged tool's.
    """
    from fluid.tools.inproc import InprocTool

    by_name = {getattr(t, "name", ""): t for t in merged}
    groups: dict[str, list[Any]] = {}
    for alias in aliases:
        groups.setdefault(alias.legacy, []).append(alias)
    out: list[Any] = []
    for legacy, group in groups.items():
        target = by_name.get(group[0].tool.rpartition("__")[2])
        if target is None:
            continue
        spec = target.actions[group[0].action]
        old = spec.tool
        by_legacy_action = {a.legacy_action: a.action for a in group}

        def make(target: Any = target, by_legacy_action: dict = by_legacy_action) -> Any:
            async def call(args: dict[str, Any]) -> dict:
                args = dict(args or {})
                if None in by_legacy_action:
                    action = by_legacy_action[None]
                else:
                    action = by_legacy_action.get(args.pop("action", None))
                    if action is None:
                        return _error(f"Unknown action. Use one of: {', '.join(k for k in by_legacy_action if k)}.")
                return await target.handler({**args, "action": action})
            return call

        out.append(InprocTool(
            name=legacy.rpartition("__")[2],
            description=getattr(old, "description", "") or "",
            input_schema=_schema(old),
            handler=make(),
            discoverable=False,
        ))
    return out

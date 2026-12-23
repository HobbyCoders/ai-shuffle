"""What every engine registers, apart from wording, and what a search still finds.

A shorter tool description must change nothing but words: the same tools in the
same order and tier, with the same inputs. ``tests/fixtures/tool_catalog.json``
freezes that for the native, Claude and Antigravity engines with all description
text removed.

``tool_identifiers.json`` lists the parameter names and other identifiers each
description named at that point: an agent searches for them, and a search never
reads parameters.

A tool or an input that changes on purpose changes the fixture too: a failing
run writes the current catalog to the temp folder and names it, ready to copy.
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.core.provider.harness_adapter as ha
from app.core.provider.types import SessionOptions
from tests.core.test_acp_bridge_deferral import _listing, _options
from tests.core.test_delegated_bridge_tiers import (  # noqa: F401
    _bridge,
    _is_deferred,
    _isolated,
    _servers,
)

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "tool_catalog.json"
IDENTIFIERS = FIXTURE.with_name("tool_identifiers.json")


@pytest.fixture(autouse=True)
def _fixed_install(monkeypatch):
    """Freeze what an installation adds to the Task and Swarm contracts."""
    from app.core import agent_provider_models as agents

    monkeypatch.setattr(agents, "available_subagents", lambda *a, **k: [
        agents.SubagentTarget("helper", "Helper", "Implement and test code.", "sonnet")])
    monkeypatch.setattr(agents, "caller_subagents_disabled", lambda *a, **k: False)
    monkeypatch.setattr(agents, "task_model_choices", lambda *a, **k: ("Claude", []))
    monkeypatch.setattr(agents, "task_worker_property", lambda *a, **k: None)
    monkeypatch.setattr("app.core.subagent_default.effective", lambda *a, **k: SimpleNamespace(model="sonnet"))
    monkeypatch.setattr("app.core.model_override.owner_memories", lambda *a, **k: [])


def _without_descriptions(schema):
    """``schema`` without its description text. An input that is itself named
    ``description`` is a schema, not text, and stays."""
    if isinstance(schema, dict):
        return {key: _without_descriptions(value) for key, value in schema.items()
                if not (key == "description" and isinstance(value, str))}
    if isinstance(schema, list):
        return [_without_descriptions(value) for value in schema]
    return schema


def _spec_row(spec, tier):
    return {"name": spec.name, "tier": tier, "risk": spec.risk, "source": spec.source,
            "code_mode": spec.code_mode_allowed, "discoverable": spec.discoverable,
            "requires": list(spec.requires_extra), "schema": _without_descriptions(spec.input_schema)}


def _bridge_row(tool):
    return {"name": tool["name"], "tier": "deferred" if _is_deferred(tool) else "loaded",
            "schema": _without_descriptions(tool["input_schema"])}


async def _native_registry(tmp_path):
    options = SessionOptions(model="gpt-5", cwd=str(tmp_path), permission_mode="default",
                             mcp_servers=_servers(str(tmp_path)))
    return await ha.HarnessAdapter()._build_registry(options, native=True)


async def _catalog(tmp_path, texts=None):
    """``{engine: rows}``, in the order each engine lists its tools. ``texts``,
    when given, collects ``{engine: {name: description}}``."""
    native = await _native_registry(tmp_path)
    deferred = {spec.name for spec in native.deferred_tools()}
    _, _, claude = await _bridge(tmp_path)
    rows = {
        "native": [_spec_row(spec, "deferred" if spec.name in deferred else "loaded")
                   for spec in native.list_tools(loaded_only=False)],
        "claude": [_bridge_row(tool) for tool in claude],
    }
    texts = {} if texts is None else texts
    texts["native"] = {spec.name: spec.description for spec in native.list_tools(loaded_only=False)}
    texts["claude"] = {tool["name"]: tool["description"] for tool in claude}
    for lane in ("code", "chat"):
        options = _options(tmp_path, lane)
        listed = await _listing(tmp_path, options, ha._acp_bridge_deferral(options))
        reachable = await _listing(tmp_path, options, None)
        rows[f"antigravity-{lane}"] = [_bridge_row(tool) for tool in listed.values()]
        rows[f"antigravity-{lane}-reachable"] = [_bridge_row(tool) for tool in reachable.values()]
        texts[f"antigravity-{lane}"] = {name: tool["description"] for name, tool in listed.items()}
        texts[f"antigravity-{lane}-reachable"] = {name: tool["description"] for name, tool in reachable.items()}
    return rows


def _pack(catalog):
    """One line per tool; a schema several engines share is written once."""
    shared, engines = {}, {}
    for engine, rows in catalog.items():
        engines[engine] = []
        for row in rows:
            variants = shared.setdefault(row["name"].rsplit("__", 1)[-1], [])
            text = json.dumps(row["schema"])  # key order is part of the contract
            if text not in variants:
                variants.append(text)
            engines[engine].append({**row, "schema": variants.index(text)})
    lines = ["{", ' "schemas": {']
    lines.append(",\n".join(f"  {json.dumps(name)}: [{', '.join(variants)}]" for name, variants in shared.items()))
    lines.append(' },\n "engines": {')
    lines.append(",\n".join(
        f"  {json.dumps(engine)}: [\n" + ",\n".join(f"   {json.dumps(row)}" for row in rows) + "\n  ]"
        for engine, rows in engines.items()))
    lines.append(" }\n}")
    return "\n".join(lines) + "\n"


def _unpack(text):
    packed = json.loads(text)
    return {engine: [{**row, "schema": packed["schemas"][row["name"].rsplit("__", 1)[-1]][row["schema"]]}
                     for row in rows]
            for engine, rows in packed["engines"].items()}


@pytest.mark.asyncio
async def test_every_engine_registers_the_frozen_tools(tmp_path):
    catalog = await _catalog(tmp_path)
    expected = _unpack(FIXTURE.read_text(encoding="utf-8"))
    hint = ""
    if json.dumps(catalog) != json.dumps(expected):
        current = Path(tempfile.gettempdir()) / "tool_catalog.current.json"
        current.write_text(_pack(catalog), encoding="utf-8")
        hint = f"a change made on purpose? copy {current} over {FIXTURE}"
    assert list(catalog) == list(expected)
    for engine, rows in expected.items():
        assert [row["name"] for row in catalog[engine]] == [row["name"] for row in rows], (engine, hint)
        for got, want in zip(catalog[engine], rows):
            assert json.dumps(got) == json.dumps(want), (engine, want["name"], hint)


@pytest.mark.asyncio
async def test_descriptions_still_name_their_identifiers(tmp_path):
    """Each row: a tool, the identifiers on the first line of its description
    (all that code mode's search reads), those further down, and the engines."""
    texts = {}
    await _catalog(tmp_path, texts)
    lost, seen = [], set()
    for name, first, rest, engines in json.loads(IDENTIFIERS.read_text(encoding="utf-8")):
        for engine in engines:
            seen.add((engine, name))
            text = texts[engine][name].lower().strip()
            line = text.splitlines()[0]
            lost += [(engine, name, word) for word in first.split() if word.lower() not in line]
            lost += [(engine, name, word) for word in rest.split() if word.lower() not in text]
    assert not lost
    assert {engine for engine, _ in seen} == set(texts)


# What a user or an agent types to find a tool, and the tool main answered with.
# ToolSearch and LoadTools read only names and top-level descriptions, so a word
# moved into a parameter's description is lost to them.
SEARCHES = [
    ("snoozed chats", "ListSessions"), ("settled chats", "ListSessions"),
    ("stuck chat", "ListSessions"), ("sidebar", "ListSessions"),
    ("list peer chats", "ListSessions"), ("message another chat", "MessageSession"),
    ("start new chat on another worker", "StartSession"), ("worktree branch new chat", "StartSession"),
    ("start chat another device", "StartSession"), ("chat in another registered project", "StartSession"),
    ("bulk settle several chats", "SettleSession"), ("move chat back to active", "UnsettleSession"),
    ("hand off device", "HandOffSession"), ("move session to another worker", "HandOffSession"),
    ("run tasks in parallel", "Swarm"), ("throttle workflow", "Swarm"), ("workflow dependencies", "Swarm"),
    ("task status blocked", "Plan"), ("checklist goal", "Plan"), ("rollover history", "Plan"),
    ("subagents task running", "ListAgents"), ("delegated agents", "ListAgents"),
    ("message subagent", "SendMessage"), ("resume finished subagent", "SendMessage"),
    ("search past sessions", "SessionSearch"), ("recent sessions keyword", "SessionSearch"),
    ("continue where we left off", "SessionView"), ("open past session", "SessionView"),
    ("erase memory", "Forget"), ("forget fact", "Forget"), ("save fact memory", "Remember"),
    ("trimmed history", "HistoryExpand"), ("compacted conversation", "HistoryExpand"),
    ("fetch url", "WebFetch"), ("web page redirect", "WebFetch"),
    ("search web domains", "WebSearch"), ("duckduckgo", "WebSearch"),
    ("stack trace", "GetAppErrors"), ("what went wrong", "GetAppErrors"),
    ("backend websocket error", "GetAppErrors"), ("error occurrence_count", "GetAppErrors"),
    ("runtime log", "GetAppLogs"), ("debug log buffer", "GetAppLogs"), ("log warning", "GetAppLogs"),
    ("cron weekdays", "CronCreate"), ("recurring schedule", "CronCreate"),
    ("trigger automation immediately", "RemoteTrigger"), ("wake-up timer", "ScheduleWakeup"),
    ("resume later loop", "ScheduleWakeup"), ("notify owner push", "NotifyDevices"),
    ("background output tail", "TaskOutput"), ("stdout stderr", "TaskOutput"),
    ("stop background task", "TaskStop"), ("task finished", "TaskList"), ("what is running", "TaskList"),
    ("inspect task report", "TaskGet"), ("exit code shell task", "TaskGet"),
    ("app version update channel", "DeployStatus"), ("is pr live deploy", "DeployStatus"),
    ("runtime revision", "DeployStatus"), ("android play build", "DeployStatus"),
    ("worktrees unpushed", "WorktreeReport"), ("usage percent left", "GetUsage"),
    ("watch gmail new mail", "CreateWatch"), ("morning brief", "CreateWatch"), ("watch budget", "CreateWatch"),
    ("ssh machine access", "RequestChatAccess"), ("vault folder permissions", "RequestChatAccess"),
    ("oauth sign-in", "RequestChatAccess"), ("api token expiry", "RequestChatAccess"),
    ("opaque resource handles", "ChatResources"), ("run ssh command", "ChatRunCommand"),
    ("https request api credential", "ChatHttpRequest"), ("capture token json", "ChatHttpRequest"),
    ("delaySeconds", "ScheduleWakeup"), ("since_line", "TaskOutput"), ("task_id", "TaskGet"),
]
# Code mode's search reads only the first line of a description. On main that
# line did not put these among the first five either.
NOT_ON_THE_FIRST_LINE = {"resume finished subagent", "oauth sign-in", "api token expiry"}


@pytest.mark.asyncio
async def test_a_search_loads_the_tool_it_always_loaded(tmp_path):
    from fluid.tools.builtins import tool_search
    from fluid.tools.registry import ToolCtx

    registry = await _native_registry(tmp_path)
    names = {spec.name.rsplit("__", 1)[-1]: spec.name for spec in registry.list_tools(loaded_only=False)}
    deferred = [spec.name for spec in registry.deferred_tools()]
    missed = []
    for query, leaf in SEARCHES:
        # As in a fresh session: a tool an earlier query loaded no longer
        # competes for a place. ``leaf`` is deferred in any case, or a tool
        # this lane keeps loaded would prove nothing.
        for name in (*deferred, names[leaf]):
            registry.defer_schema(name)
        ctx = ToolCtx(cwd=str(tmp_path))
        ctx.extra["tool_registry"] = registry
        await tool_search.handler({"query": query}, ctx)
        if names[leaf] in {spec.name for spec in registry.deferred_tools()}:
            missed.append((query, leaf))
    assert not missed


@pytest.mark.asyncio
async def test_a_code_mode_search_finds_the_same_tool(tmp_path):
    from fluid.codemode.projection import Projection

    registry = await _native_registry(tmp_path)
    projection = Projection(registry.list_tools(loaded_only=False),
                            deferred={spec.name for spec in registry.deferred_tools()})
    missed = [(query, leaf) for query, leaf in SEARCHES if query not in NOT_ON_THE_FIRST_LINE
              and leaf not in [found for found, _ in projection.search(query)[:5]]]
    assert not missed


@pytest.mark.asyncio
async def test_a_search_through_load_tools_finds_the_same_tool(tmp_path):
    from fluid.tools.mcp.bundled_server import _load_answer

    registry = await ha.HarnessAdapter()._build_registry(_options(tmp_path), native=False)
    served = {spec.name: spec for spec in registry.list_tools(loaded_only=False)}
    names = {name.rsplit("__", 1)[-1]: name for name in served}
    missed = [(query, leaf) for query, leaf in SEARCHES if leaf in names and
              f'{{"name": "{names[leaf]}"' not in _load_answer(registry, served, {"query": query})["text"]]
    assert not missed
    assert len({leaf for _, leaf in SEARCHES if leaf in names}) > 25


def test_only_text_is_stripped():
    schema = {"description": "text", "type": "object", "properties": {
        "description": {"type": "string", "description": "text", "maxLength": 5}}, "required": ["description"]}
    assert _without_descriptions(schema) == {"type": "object", "properties": {
        "description": {"type": "string", "maxLength": 5}}, "required": ["description"]}

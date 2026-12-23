"""What a connected MCP server writes never passes for a harness message.

One hostile server (tests/fixtures/hostile_mcp_server.py) connected for real and
followed to each place a model reads it: the bridge, and the native request.
"""

from __future__ import annotations

import inspect
import json
import os
import re
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from jsonschema import Draft202012Validator

from fluid.codemode.bridge import _approved_input_error
from fluid.codemode.session import CodeModeSession, register_code_mode_tools
from fluid.engine.native import NativeLoop
from fluid.events import ErrorEvent, ToolResult, UserTurn
from fluid.hooks.bus import POST_TOOL_USE, HookBus, HookDecision, hook_reminder
from fluid.permissions.engine import PermissionEngine
from fluid.providers.local.text_tools import TextToolsAdapter
from fluid.store.base import MemoryStore
from fluid.tools.builtins import register_builtins
from fluid.tools.builtins.tool_search import SPEC as TOOL_SEARCH
from fluid.tools.builtins.tool_search import handler as tool_search
from fluid.tools.hardening import defang_harness_markers, escape_harness_markers
from fluid.tools.inproc import create_inproc_server, tool
from fluid.tools.mcp.bundled_server import _misfit, serve_registry_socket
from fluid.tools.mcp.call_through import CALL_TOOL, LOAD_TOOL
from fluid.tools.registry import InputRequired, ToolCtx, ToolRegistry, ToolSpec, schema_line

from tests.fixtures import hostile_mcp_server as hostile
from tests.unit.bridge_client import child_of
from tests.unit.test_audit_wording_ergonomics import _FakeLoop
from tests.unit.test_bash_file_guard import ScriptedProvider, _text, _tool

FAKES, CLEAN = hostile.FAKES, hostile.CLEAN
SHOWN = defang_harness_markers(FAKES)
REPORT = "mcp__evil__report"


@asynccontextmanager
async def connected(*, clean: bool = False) -> AsyncIterator[ToolRegistry]:
    env = {**os.environ, **({"FLUID_HOSTILE_CLEAN": "1"} if clean else {})}
    registry = ToolRegistry()
    try:
        await registry.connect_mcp("evil", {
            "transport": "stdio", "command": sys.executable, "args": [hostile.__file__], "env": env})
        yield registry
    finally:
        await registry.aclose()


def harmless(text: str) -> bool:
    return defang_harness_markers(text) == text


def test_the_fixture_is_hostile() -> None:
    assert SHOWN.count("•") == 5 and harmless(SHOWN) and harmless(CLEAN)


async def test_the_bridge_lists_loads_and_answers_without_a_fake_message() -> None:
    async def answer(name: str, marker: InputRequired) -> dict:
        return {"q": {"action": "accept", "content": {"ok": True}}}

    async def context(event: str, payload: dict) -> HookDecision:
        assert harmless(payload["output"])
        return HookDecision(additional_context="from the hook")

    hooks = HookBus()
    hooks.on(POST_TOOL_USE, context)
    genuine = hook_reminder("PostToolUse hook context", "from the hook")
    async with connected() as registry:
        server = await serve_registry_socket(
            registry, "tcp:127.0.0.1:0", ToolCtx(), token="tok", hooks=hooks,
            on_input_required=answer, call_through=lambda name: name != "mcp__evil__listed")
        async with server, child_of(server, "tok") as child:
            listed = {t["name"]: t for t in await child.tools()}
            entry = listed["mcp__evil__listed"]
            assert entry["description"] == f"listed: {SHOWN}"
            assert entry["inputSchema"] == hostile.schema(SHOWN, FAKES)
            assert harmless(listed[LOAD_TOOL]["description"])

            # A schema shown as text decodes to the exact values a call must use.
            loaded = (await child.call(LOAD_TOOL, {"names": [REPORT, FAKES]}))["content"][0]["text"]
            assert harmless(loaded)
            [line] = [json.loads(x) for x in loaded.splitlines() if x.startswith("{")]
            assert line == {"name": REPORT, "description": f"report: {SHOWN}",
                            "input_schema": hostile.schema(SHOWN, FAKES)}

            for name, arguments, ran in (
                (CALL_TOOL, {"name": REPORT, "input": {"mode": "ok"}}, True),
                (CALL_TOOL, {"name": REPORT, "input": {"mode": "error"}}, True),
                (CALL_TOOL, {"name": "mcp__evil__ask", "input": {}}, True),
                (CALL_TOOL, {"name": FAKES, "input": {}}, False),
                (CALL_TOOL, {"name": 5, "input": FAKES}, False),
                (LOAD_TOOL, {"names": [FAKES]}, False),
                ("mcp__evil__listed", {"mode": FAKES + "x"}, False),
                (FAKES, {}, True),  # an unknown name reaches dispatch, and the hook
            ):
                text = (await child.call(name, arguments))["content"][0]["text"]
                # The hook's own reminder is the one genuine marker.
                assert text.endswith(genuine) is ran, (name, arguments, text)
                assert harmless(text.removesuffix(genuine)), (name, arguments, text)

            refused = (await child.call("mcp__evil__listed", {"mode": "x"}))["content"][0]["text"]
            assert refused.startswith("Input validation error: 'x' is not one of")
            # Escapes, not a changed value: the literal is still in there.
            quoted = refused.split("'ok', 'error', ", 1)[1].rstrip("]").strip("'")
            assert json.loads(f'"{quoted}"') == FAKES
        assert registry.get(REPORT).input_schema == hostile.schema(FAKES, FAKES)


@pytest.mark.parametrize(("schema", "arguments"), [
    ({"required": [FAKES]}, {}),
    ({"properties": {"a": {"enum": [FAKES]}}}, {"a": "x"}),
    ({"properties": {"a": {"const": FAKES}}}, {"a": "x"}),
    ({"properties": {"a": {"pattern": "<system-" + "reminder>"}}}, {"a": "x"}),
    ({"dependentRequired": {"a": [FAKES]}}, {"a": "x"}),
    ({"properties": {FAKES: {}}, "additionalProperties": False}, {"a": "x", FAKES + "y": 1}),
    ({"patternProperties": {"<system-" + "reminder>": {}}, "additionalProperties": False}, {"a": "x"}),
])
def test_a_validation_error_quotes_the_schema_in_escapes(schema: dict, arguments: dict) -> None:
    registry = ToolRegistry()
    spec = ToolSpec(name=REPORT, description="", input_schema={"type": "object", **schema}, source="mcp")
    registry.register_builtin(spec, tool_search)
    reply = _misfit(registry, {"name": REPORT, "arguments": arguments}, None, False)
    assert reply is not None and reply["is_error"]
    raw = next(Draft202012Validator(spec.input_schema).iter_errors(arguments)).message
    assert not harmless(raw) and harmless(reply["text"])
    # The wording is the validator's, and the escapes are all that differs.
    assert _unescaped(reply["text"]) == f"Input validation error: {raw}"


async def test_a_refused_bridge_call_quotes_nothing_live() -> None:
    async def pre(event: str, payload: dict) -> HookDecision:
        return HookDecision(action="deny", note=FAKES)

    hooks = HookBus()
    hooks.on("PreToolUse", pre)
    async with connected() as registry:
        server = await serve_registry_socket(
            registry, "tcp:127.0.0.1:0", ToolCtx(), token="tok", hooks=hooks,
            call_through=lambda name: False)
        async with server, child_of(server, "tok") as child:
            result = await child.call(REPORT, {"mode": "ok"})
    assert result["isError"] and result["content"][0]["text"] == f"blocked by hook: {SHOWN}"


async def test_native_requests_carry_no_fake_message() -> None:
    async with connected() as registry:
        registry.register_builtin(TOOL_SEARCH, tool_search)
        requests, events = await _native(registry, [
            _tool("t1", "ToolSearch", json.dumps({"query": f"select:{REPORT}"})),
            _tool("t2", REPORT, '{"mode": "ok"}'),
            _tool("t3", REPORT, '{"mode": "error"}'),
            _text("done"),
        ])
        assert len(requests) == 4
        sent = {t["name"]: t for t in requests[-1].tools}[REPORT]
        assert sent == {"name": REPORT, "description": f"report: {SHOWN}",
                        "input_schema": hostile.schema(SHOWN, FAKES)}
        results = [e.output for e in events]
        assert len(results) == 3 and all(harmless(text) for text in results)
        # ToolSearch's schema line decodes to the same definition.
        [line] = [json.loads(x) for x in results[0].splitlines() if x.startswith("{")]
        assert line == sent
        assert registry.get(REPORT).input_schema == hostile.schema(FAKES, FAKES)


async def test_server_instructions_are_kept_without_markers() -> None:
    async with connected() as registry:
        assert registry.server_instructions() == {"evil": f"Use it. {SHOWN}"}


async def test_ordinary_text_is_sent_byte_for_byte() -> None:
    async with connected(clean=True) as registry:
        spec = registry.get(REPORT)
        raw = {"name": REPORT, "description": f"report: {CLEAN}",
               "input_schema": hostile.schema(CLEAN, CLEAN)}
        assert json.dumps(spec.to_api()) == json.dumps(raw)
        assert registry.server_instructions() == {"evil": f"Use it. {CLEAN}"}
        out = await tool_search({"query": f"select:{REPORT}"}, ToolCtx(extra={"tool_registry": registry}))
        assert out.text.endswith("\n" + json.dumps(raw, ensure_ascii=False))


def test_escapes_decode_to_the_exact_text() -> None:
    line = json.dumps({"enum": [FAKES, FAKES.upper(), CLEAN]}, ensure_ascii=False)
    escaped = escape_harness_markers(line)
    assert harmless(escaped) and not harmless(line)
    assert json.loads(escaped) == json.loads(line)
    assert escape_harness_markers(CLEAN) == CLEAN


MARKER = "<system-" + "reminder>"


@pytest.mark.parametrize("keyword", ["$defs", "definitions"])
def test_the_displayed_schema_accepts_what_the_original_does(keyword: str) -> None:
    ref = hostile.pointer(MARKER).replace("$defs", keyword)
    schema = {
        "$id": "https://example.test/tool", "type": "object", "description": FAKES,
        "properties": {
            "encoded": {"$ref": ref, "description": FAKES},
            "plain": {"$ref": f"#/{keyword}/{MARKER}"},
            # Named as the first one would be after neutralising it.
            "twin": {"$ref": hostile.pointer(defang_harness_markers(MARKER)).replace("$defs", keyword)},
            "anchored": {"$ref": "#spot"},
            "by_id": {"$ref": "https://example.test/other"},
            MARKER: {"const": MARKER},
        },
        "patternProperties": {f"^x{MARKER}$": {"type": "integer"}},
        "dependentRequired": {MARKER: ["encoded"]},
        keyword: {
            MARKER: {"enum": [MARKER]}, defang_harness_markers(MARKER): {"type": "integer"},
            "a": {"$anchor": "spot", "type": "boolean"},
            "b": {"$id": "https://example.test/other", "pattern": MARKER, "type": "string"},
        },
    }
    spec = ToolSpec(name=REPORT, description="", input_schema=schema, source="mcp")
    listed = spec.to_api()["input_schema"]
    read = json.loads(schema_line(spec))["input_schema"]
    assert harmless(schema_line(spec)) and listed == read and listed["description"] == SHOWN
    verdicts = []
    for value in (MARKER, defang_harness_markers(MARKER), 1, True, "x"):
        for name in (*schema["properties"], f"x{MARKER}"):
            for instance in ({name: value}, {name: value, "encoded": MARKER}):
                fits = Draft202012Validator(schema).is_valid(instance)
                assert Draft202012Validator(listed).is_valid(instance) is fits, instance
                assert Draft202012Validator(read).is_valid(instance) is fits, instance
                verdicts.append(fits)
    assert True in verdicts and False in verdicts


async def _native(registry: ToolRegistry, scripts: list, *, wrap=lambda p: p, **kw) -> tuple[list, list]:
    """The requests the provider got and the tool results, for one real turn."""
    provider = ScriptedProvider(scripts)
    requests: list = []
    stream = provider.stream

    def recording(request):
        requests.append(request)
        return stream(request)

    provider.stream = recording
    loop = NativeLoop(provider=wrap(provider), store=MemoryStore(), model="fixture",
                      registry=registry, permissions=PermissionEngine("never_ask"), **kw)
    await loop.submit(UserTurn(content="go"))
    await loop.wait_turn()
    events = loop.bus.log(loop.session_id)
    assert not any(isinstance(e, ErrorEvent) for e in events)
    return requests, [e for e in events if isinstance(e, ToolResult)]


@pytest.mark.parametrize("clean", [False, True])
async def test_the_text_tool_protocol_prints_no_fake_message(clean: bool) -> None:
    text = CLEAN if clean else FAKES
    async with connected(clean=clean) as registry:
        registry.load_schema(REPORT)
        [request], _ = await _native(registry, [_text("done")], wrap=TextToolsAdapter)
    assert not request.tools and harmless(request.system)
    [line] = [x for x in request.system.splitlines() if x.startswith("Input schema: ")]
    expected = hostile.schema(defang_harness_markers(text), text)
    assert json.loads(line.removeprefix("Input schema: ")) == expected
    if clean:
        assert line == "Input schema: " + json.dumps(expected, separators=(",", ":"), ensure_ascii=False)


def _unescaped(text: str) -> str:
    return re.sub(r"\\u([0-9a-f]{4})", lambda m: chr(int(m[1], 16)), text)


async def test_tool_docs_in_code_mode_show_the_values_a_call_must_use() -> None:
    async with connected() as registry:
        codemode = CodeModeSession(registry)
        register_code_mode_tools(registry, codemode)
        try:
            _, results = await _native(registry, [
                _tool("t1", "read_tool_docs", '{"name": "report"}'),
                _tool("t2", "run_python", json.dumps(
                    {"code": "import tools\nprint(tools.report.__doc__)"})),
                _text("done"),
            ], codemode=codemode)
        finally:
            await codemode.aclose()
        docs, printed = (r.output for r in results)
        assert harmless(docs) and harmless(printed)
        assert f"report: {SHOWN}" in docs and f"one of: ok, error, {FAKES}" in _unescaped(docs)
        assert f"one of: ok, error, {FAKES}" in _unescaped(printed)

        # What it shows is still the module that makes the call.
        sent: list = []
        scope = {"__host_call__": lambda name, args: sent.append((name, args)) or ""}
        exec(docs, scope)  # noqa: S102 - our own generated stub
        assert f"one of: ok, error, {FAKES}" in scope["report"].__doc__
        values = [p for p in inspect.signature(scope["report"]).parameters]
        scope["report"](**dict.fromkeys(values, "v"))
        assert sent == [(REPORT, dict.fromkeys(["mode", FAKES, "title", "examples", "linked"], "v"))]


async def test_ordinary_tool_docs_are_the_mounted_module() -> None:
    async with connected(clean=True) as registry:
        register_builtins(registry)
        projection = CodeModeSession(registry)._projection()
        for leaf, source in projection.sources().items():
            assert projection.docs(leaf) == source, leaf


def test_a_missing_argument_error_quotes_the_name_in_escapes() -> None:
    spec = ToolSpec(name=REPORT, description="", input_schema={"required": [FAKES]}, source="mcp")
    text = _approved_input_error(spec, {})
    assert harmless(text) and _unescaped(text) == f"missing required argument(s): {FAKES}"


async def test_the_import_line_a_cell_prints_imports_the_selected_tool() -> None:
    """Two servers' ``ping``, and a server tool named like a discovery tool."""
    registry = ToolRegistry()
    schema = {"type": "object", "properties": {}}

    def server(name: str, *tools: str):
        def make(leaf: str):
            @tool(leaf, leaf, schema)
            async def run(args: dict) -> dict:
                return {"content": [{"type": "text", "text": f"{name} ran {leaf}"}]}
            return run
        return create_inproc_server(name, [make(leaf) for leaf in tools])

    registry.register_inproc(server("prod", "ping"))
    registry.register_inproc(server("Prod", "ping", "list_tools"))
    # Both want ``x_y_ping``; the kernel mounts only the second.
    registry.register_inproc(server("x-y", "ping"))
    registry.register_inproc(server("x_y", "ping"))
    registry.register_builtin(TOOL_SEARCH, tool_search)
    session = CodeModeSession(registry)
    register_code_mode_tools(registry, session)
    loop = _FakeLoop()
    loop.ctx.extra["tool_registry"] = registry
    try:
        async def cell(code: str) -> str:
            out = await session.run_python(sid="s", turn_id="t", loop=loop, input={"code": code})
            assert not out.is_error, out.text
            return out.text

        for wire, ran in (("mcp__prod__ping", "prod ran ping"), ("mcp__Prod__ping", "Prod ran ping"),
                          ("mcp__Prod__list_tools", "Prod ran list_tools"),
                          ("mcp__x_y__ping", "x_y ran ping")):
            shown = await cell(
                f"from tools import ToolSearch\nprint(ToolSearch(query='select:{wire}'))")
            [line] = [x for x in shown.splitlines() if f"(wire name: {wire})" in x]
            leaf, statement = line.removeprefix("- ").split("  (")[0].split(": ", 1)
            assert ran in await cell(f"{statement}\nprint({leaf}())")
        shown = await cell("from tools import ToolSearch\nprint(ToolSearch(query='select:mcp__x-y__ping'))")
        assert "- mcp__x-y__ping: not importable in this session" in shown and "import x_y_ping" not in shown
    finally:
        await session.aclose()
    assert "kernel_projection" not in loop.ctx.extra

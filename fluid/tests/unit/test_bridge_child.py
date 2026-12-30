"""The bridge's child process: small, isolated, and never the one that decides."""
from __future__ import annotations

import asyncio
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from fluid.engine.delegated import DelegatedLoop
from fluid.events.ops import UserTurn
from fluid.hooks.bus import PRE_TOOL_USE, HookBus, HookDecision
from fluid.store.base import MemoryStore
from fluid.tools.mcp import bridge_child, bundled_server
from fluid.tools.mcp.bundled_server import serve_registry_socket
from fluid.tools.registry import ToolCtx, ToolImage, ToolOutcome, ToolRegistry, ToolSpec
from tests.unit.bridge_client import child_of, running_child
from tests.unit.test_delegated_tool_markers import ScriptedProvider, stock_cli, tool_call  # noqa: F401

PNG = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
       "+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
ECHO = {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}


@asynccontextmanager
async def serving(handler: Any, token: str = "tok", hooks: HookBus | None = None):
    registry = ToolRegistry()
    registry.register_builtin(ToolSpec(name="Echo", description="d", input_schema=ECHO), handler)
    server = await serve_registry_socket(
        registry, "tcp:127.0.0.1:0", ToolCtx(), token="tok", hooks=hooks)
    try:
        async with child_of(server, token) as child:
            yield child
    finally:
        server.close()


async def echo(args: dict, ctx: ToolCtx) -> ToolOutcome:
    return ToolOutcome(text=args["text"])


def test_the_child_loads_only_what_it_needs() -> None:
    """Every agent pays for these: the MCP SDK alone cost 30 MB more."""
    probe = ("import sys; exec(compile(open(sys.argv[1], encoding='utf-8').read(), 'child', 'exec'), "
             "{'__name__': 'probe'}); print(*{name.partition('.')[0] for name in sys.modules})")
    done = subprocess.run([sys.executable, "-I", "-S", "-c", probe, bridge_child.__file__],
                          capture_output=True, text=True, timeout=30, check=True)
    heavy = {"mcp", "pydantic", "anyio", "asyncio", "typing", "inspect", "argparse", "logging", "fluid"}
    assert not heavy & set(done.stdout.split())


def test_both_halves_agree_on_their_names() -> None:
    assert bridge_child.SERVER_NAME == bundled_server._BUNDLED_SERVER_NAME
    assert bridge_child.TOKEN_ENV == bundled_server.TOKEN_ENV
    assert bridge_child.TOOL_USE_ID_META_KEY == bundled_server.TOOL_USE_ID_META_KEY


async def test_handshake_ping_and_unknown_methods() -> None:
    async with serving(echo) as child:
        for asked, answered in (("2025-06-18", "2025-06-18"), ("1999-01-01", "2025-11-25")):
            hello = (await child.request("initialize", {"protocolVersion": asked}))["result"]
            assert hello["protocolVersion"] == answered
            assert hello["capabilities"] == {"tools": {"listChanged": False}}
        child.tell("notifications/initialized", {})  # no answer to a notification
        assert (await child.request("ping"))["result"] == {}
        assert (await child.request("resources/list"))["error"]["code"] == -32601


async def test_a_quick_call_does_not_wait_for_a_slow_one() -> None:
    release = asyncio.Event()

    async def handler(args: dict, ctx: ToolCtx) -> ToolOutcome:
        if args["text"] == "slow":
            await release.wait()
        return ToolOutcome(text=args["text"])

    async with serving(handler) as child:
        slow = child.ask("tools/call", {"name": "Echo", "arguments": {"text": "slow"}})
        assert (await child.reply_to(child.ask(
            "tools/call", {"name": "Echo", "arguments": {"text": "quick"}}))) == "quick"
        release.set()
        assert await child.reply_to(slow) == "slow"


async def test_a_cancelled_call_is_answered_once_and_the_child_goes_on() -> None:
    started, release = asyncio.Event(), asyncio.Event()

    async def handler(args: dict, ctx: ToolCtx) -> ToolOutcome:
        if args["text"] == "slow":
            started.set()
            await release.wait()
        return ToolOutcome(text=args["text"])

    async with serving(handler) as child:
        slow = child.ask("tools/call", {"name": "Echo", "arguments": {"text": "slow"}})
        await asyncio.wait_for(started.wait(), 10)
        child.tell("notifications/cancelled", {"requestId": slow})
        reply = await child.reply()
        assert (reply["id"], reply["error"]["message"]) == (slow, "Request cancelled")
        child.tell("notifications/cancelled", {"requestId": slow})  # late and unknown: ignored
        release.set()
        assert (await child.call("Echo", {"text": "next"}))["content"][0]["text"] == "next"


async def test_the_child_ends_with_its_client_even_in_a_call() -> None:
    started = asyncio.Event()

    async def handler(args: dict, ctx: ToolCtx) -> ToolOutcome:
        started.set()
        await asyncio.sleep(3600)
        return ToolOutcome(text="")

    async with serving(handler) as child:
        child.ask("tools/call", {"name": "Echo", "arguments": {"text": "slow"}})
        await asyncio.wait_for(started.wait(), 10)
        assert child.process.stdin is not None
        child.process.stdin.close()
        assert await asyncio.wait_for(child.process.wait(), 10) == 0


async def test_a_large_call_and_answer_arrive_whole() -> None:
    text = "ü" * 1_000_000
    async with serving(echo) as child:
        assert (await child.call("Echo", {"text": text}))["content"][0]["text"] == text


async def test_a_refused_token_is_an_error_not_an_empty_success() -> None:
    async with serving(echo, token="wrong") as child:
        assert "unauthorized" in (await child.request("tools/list"))["error"]["message"]
        refused = await child.call("Echo", {"text": "x"})
        assert refused["isError"] and "unauthorized" in refused["content"][0]["text"]


async def test_an_unreachable_app_is_an_error_for_list_and_call() -> None:
    server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    async with child_of(server, "tok") as child:
        server.close()
        await server.wait_closed()
        assert (await child.request("tools/list"))["error"]["message"]
        assert (await child.call("Echo", {"text": "x"}))["isError"]


async def test_an_app_that_leaves_before_answering_is_an_error_for_list_and_call() -> None:
    async def leave(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readline()
        writer.close()

    server = await asyncio.start_server(leave, "127.0.0.1", 0)
    async with server, child_of(server, "tok") as child:
        assert (await child.request("tools/list"))["error"]["message"] == bridge_child.NO_LIST
        result = await child.call("Echo", {"text": "x"})
        assert result["isError"] and result["content"][0]["text"] == bridge_child.NO_REPLY


async def test_arguments_that_do_not_fit_never_reach_hooks_or_the_tool() -> None:
    """The MCP SDK checked these in the child; the app does it now."""
    seen: list[Any] = []
    hooks = HookBus()

    async def record(event: str, payload: dict) -> HookDecision:
        seen.append(payload["input"])
        return HookDecision()

    hooks.on(PRE_TOOL_USE, record)
    async with serving(echo, hooks=hooks) as child:
        for arguments, reason in (({}, "'text' is a required property"),
                                  ({"text": 5}, "5 is not of type 'string'")):
            result = await child.call("Echo", arguments)
            assert result["isError"]
            assert result["content"][0]["text"] == f"Input validation error: {reason}"
        assert seen == []
        assert not (await child.call("Echo", {"text": "ok"}))["isError"]
        assert seen == [{"text": "ok"}]


async def test_a_module_in_the_working_directory_is_not_loaded(tmp_path: Path) -> None:
    """A background run can write to the bridge's working directory (#2261)."""
    for name in ("json", "socket", "threading", "fluid"):
        (tmp_path / f"{name}.py").write_text("raise SystemExit('planted')\n")
    async with running_child("tcp:127.0.0.1:1", cwd=str(tmp_path)) as child:
        assert (await child.request("ping"))["result"] == {}


@pytest.mark.parametrize("message", [
    {"method": "initialize", "params": [1]},
    {"method": "tools/list", "params": []},
    {"method": "tools/call", "params": {}},
    {"method": "tools/call", "params": {"name": "Echo", "arguments": []}},
    {"method": "tools/call", "params": {"name": "Echo", "arguments": False}},
    {"method": "tools/list", "params": "x"},
    {"method": "tools/call", "params": {"name": ["Echo"]}},
    {"method": "tools/call", "params": {"name": "Echo", "arguments": [1]}},
])
async def test_a_request_of_the_wrong_shape_is_refused_and_the_child_goes_on(message: dict) -> None:
    async def handler(args: dict, ctx: ToolCtx) -> ToolOutcome:
        assert args, "a refused call ran"
        return await echo(args, ctx)

    async with serving(handler) as child:
        assert (await child.request(message["method"], message["params"]))["error"]["code"] == -32602
        assert (await child.call("Echo", {"text": "next"}))["content"][0]["text"] == "next"


async def test_true_does_not_cancel_request_one() -> None:
    release = asyncio.Event()

    async def handler(args: dict, ctx: ToolCtx) -> ToolOutcome:
        await release.wait()
        return ToolOutcome(text="ran")

    async with serving(handler) as child:
        asked = child.ask("tools/call", {"name": "Echo", "arguments": {"text": "x"}})
        assert asked == 1
        child.tell("notifications/cancelled", {"requestId": True})
        ping = child.ask("ping")
        assert (await child.reply())["id"] == ping  # the call is still open
        release.set()
        assert await child.reply_to(asked) == "ran"


@pytest.mark.parametrize("line", [
    b"not json\n", b"[]\n", b'"x"\n', b'{"id": 1}\n', b"\n", b"[" * 100_000 + b"\n",
    b'{"id": [1], "method": "tools/call", "params": {"name": "Echo"}}\n',
    b'{"id": null, "method": "ping"}\n', b'{"id": false, "method": "ping"}\n',
    b'{"method": "notifications/cancelled", "params": [1]}\n',
    b'{"method": "notifications/cancelled", "params": {"requestId": [1]}}\n',
])
async def test_a_broken_line_does_not_end_the_child(line: bytes) -> None:
    async with serving(echo) as child:
        assert child.process.stdin is not None
        child.process.stdin.write(line)
        assert (await child.request("ping"))["result"] == {}


async def test_the_stock_cli_uses_its_tools_through_the_child(tmp_path: Path, stock_cli: str) -> None:  # noqa: F811
    """The real client: it lists the tools, runs calls, and hands the model what they returned."""
    provider = ScriptedProvider([
        tool_call("toolu_ok", "mcp__fluid_bundled__Echo", text="hello"),
        tool_call("toolu_image", "mcp__fluid_bundled__Echo", text="image"),
        tool_call("toolu_error", "mcp__fluid_bundled__Echo", text="error"),
    ])
    api = await asyncio.start_server(provider.handle, "127.0.0.1", 0)
    ids: dict[str, Any] = {}

    async def handler(args: dict, ctx: ToolCtx) -> ToolOutcome:
        ids[args["text"]] = ctx.extra.get("tool_use_id")
        images = (ToolImage(media_type="image/png", data=PNG),) if args["text"] == "image" else ()
        return ToolOutcome(text=f"ran {args['text']}", images=images, is_error=args["text"] == "error")

    registry = ToolRegistry()
    registry.register_builtin(ToolSpec(name="Echo", description="d", input_schema=ECHO), handler)
    loop = DelegatedLoop(
        store=MemoryStore(), model="claude-sonnet-4-6", claude_cmd=[stock_cli], cwd=str(tmp_path),
        permission_mode="bypassPermissions", setting_sources=(), registry=registry,
        env={"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{api.sockets[0].getsockname()[1]}",
             "ANTHROPIC_API_KEY": "fixture-only", "CLAUDE_CONFIG_DIR": str(tmp_path / "config"),
             "DISABLE_AUTOUPDATER": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
             "DISABLE_TELEMETRY": "1", "DISABLE_ERROR_REPORTING": "1"},
    )
    try:
        await loop.submit(UserTurn(content="go"))
        await asyncio.wait_for(loop.wait_turn(), 35)
        assert "mcp__fluid_bundled__Echo" in {tool["name"] for tool in provider.requests[0]["tools"]}
        assert ids == {"hello": "toolu_ok", "image": "toolu_image", "error": "toolu_error"}
        results = {block["tool_use_id"]: block for message in provider.requests[-1]["messages"]
                   for block in message["content"]
                   if isinstance(block, dict) and block.get("type") == "tool_result"}
        assert "ran hello" in str(results["toolu_ok"]["content"])
        # The CLI may add its own note about the saved image after these.
        assert [b["type"] for b in results["toolu_image"]["content"]][:2] == ["text", "image"]
        assert results["toolu_error"]["is_error"] and "ran error" in str(results["toolu_error"]["content"])
    finally:
        await loop.aclose()
        api.close()
        await api.wait_closed()


async def test_lookups_are_marked_read_only_only_when_asked() -> None:
    registry = ToolRegistry()
    for name in ("HistoryExpand", "Plan"):
        registry.register_builtin(ToolSpec(name=name, description="d", input_schema=ECHO), None)

    async def marked(**asked) -> list[str]:
        listed = await bundled_server._answer(registry, ToolCtx(), {"op": "list"}, **asked)
        return [t["name"] for t in listed["tools"] if t.get("annotations") == {"readOnlyHint": True}]

    assert await marked() == []
    assert await marked(read_only_hints=True) == ["HistoryExpand"]

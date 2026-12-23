"""The CLI's tool_use id crosses the bundled bridge.

Claude Code sends the id of the tool call it is making in the tools/call
request's ``_meta`` (``claudecode/toolUseId``, seen in 2.1.285). The bridge
used to drop it: hooks saw ``tool_use_id=None`` and host tools that key their
UI card or background task on the id (Task, Monitor) had nothing to key on.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from fluid.hooks.bus import POST_TOOL_USE, PRE_TOOL_USE, HookBus, HookDecision
from fluid.tools.inproc import create_inproc_server, tool
from fluid.tools.mcp.bundled_server import TOOL_USE_ID_META_KEY, serve_registry_socket
from fluid.tools.registry import (
    ToolCtx,
    ToolOutcome,
    ToolRegistry,
    ToolSpec,
    current_tool_use_id,
)
from tests.unit.bridge_client import child_of


@asynccontextmanager
async def _served(reg: ToolRegistry, ctx: ToolCtx, hooks: HookBus | None = None):
    server = await serve_registry_socket(
        reg, "tcp:127.0.0.1:0", ctx, token="tok", hooks=hooks,
    )
    try:
        async with child_of(server, "tok") as child:
            yield child
    finally:
        server.close()
        await server.wait_closed()


def _recording_registry() -> tuple[ToolRegistry, list[tuple[str, Any]]]:
    seen: list[tuple[str, Any]] = []
    reg = ToolRegistry()

    async def builtin(args: dict, ctx: ToolCtx) -> ToolOutcome:
        seen.append(("ctx", ctx.extra.get("tool_use_id")))
        seen.append(("var", current_tool_use_id.get()))
        return ToolOutcome(text="ok")

    reg.register_builtin(
        ToolSpec(name="Probe", description="d", input_schema={"type": "object", "properties": {}}),
        builtin,
    )

    @tool("probe", "inproc probe", {"type": "object", "properties": {}})
    async def inproc_probe(args: dict) -> dict:
        seen.append(("inproc", current_tool_use_id.get()))
        return {"content": [{"type": "text", "text": "ok"}]}

    reg.register_inproc(create_inproc_server("host", [inproc_probe]))
    return reg, seen


async def test_meta_id_reaches_hooks_and_the_handler() -> None:
    reg, seen = _recording_registry()
    bus = HookBus()
    hook_ids: list[tuple[str, Any]] = []

    async def record(event: str, payload: dict) -> HookDecision:
        hook_ids.append((event, payload.get("tool_use_id")))
        return HookDecision()

    async def allowed(payload: dict) -> None:
        hook_ids.append(("allowed", payload.get("tool_use_id")))

    bus.on(PRE_TOOL_USE, record)
    bus.on(POST_TOOL_USE, record)
    bus.on_tool_allowed(allowed)

    async with _served(reg, ToolCtx(), bus) as child:
        result = await child.call("Probe", meta={TOOL_USE_ID_META_KEY: "toolu_X"})

    assert result["content"][0]["text"] == "ok"
    assert hook_ids == [
        (PRE_TOOL_USE, "toolu_X"), ("allowed", "toolu_X"), (POST_TOOL_USE, "toolu_X"),
    ]
    assert seen == [("ctx", "toolu_X"), ("var", "toolu_X")]


async def test_inproc_tool_reads_the_id_from_the_context_var() -> None:
    reg, seen = _recording_registry()
    async with _served(reg, ToolCtx()) as child:
        await child.call("mcp__host__probe", meta={TOOL_USE_ID_META_KEY: "toolu_Y"})
    assert seen == [("inproc", "toolu_Y")]
    assert current_tool_use_id.get() is None


async def test_a_call_without_meta_still_works() -> None:
    reg, seen = _recording_registry()
    bus = HookBus()
    hook_ids: list[Any] = []

    async def record(event: str, payload: dict) -> HookDecision:
        hook_ids.append(payload.get("tool_use_id"))
        return HookDecision()

    bus.on(PRE_TOOL_USE, record)
    async with _served(reg, ToolCtx(), bus) as child:
        result = await child.call("Probe")

    assert result["content"][0]["text"] == "ok"
    assert hook_ids == [None]
    assert seen == [("ctx", None), ("var", None)]

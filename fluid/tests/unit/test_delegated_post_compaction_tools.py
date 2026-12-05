"""Offline stock-CLI contract: deferred bridge tools around a Fluid compaction.

Set FLUID_TEST_CLAUDE_BIN to opt in. No provider credentials are used: an
isolated Claude Code CLI talks to a local scripted Messages API, with its
ToolSearch on and Fluid's bundled bridge and Claude mod (compaction) live.
Assertions read the Messages API requests the CLI sends.

Measured on 2.1.335 (2026-12-04): a deferred tool loaded by ToolSearch stays
loaded only while that ToolSearch result is in the conversation. Claude Code's
own summarizer carries the list over its boundary; a compaction the mod
answers replays its rows as text, so even a ToolSearch row Fluid keeps with
its handle comes back empty and the tool is unloaded. The history tools every
trimmed result names are always loaded; for the rest, Fluid's put-back after
the compaction names them with the ToolSearch call that loads them again.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess

import pytest

from fluid.engine.delegated import CLAUDE_MOD_SINCE, DelegatedLoop, _version_at_least
from fluid.events.ops import UserTurn
from fluid.hooks.bus import HookBus
from fluid.store.base import MemoryStore
from fluid.tools.builtins import history_expand, history_search, plan
from fluid.tools.registry import ToolRegistry

ALWAYS_LOADED = {"HistoryExpand", "HistorySearch"}
PLAN = "mcp__fluid_bundled__Plan"
HISTORY = ("mcp__fluid_bundled__HistoryExpand", "mcp__fluid_bundled__HistorySearch")
BULK = "".join(f"fixture line {i:05d} " + "x" * 80 + "\n" for i in range(1500))


class ScriptedProvider:
    """Answers each Messages API request with ``script(request)``: content
    blocks for the reply. Every request is kept."""

    def __init__(self, script):
        self.script = script
        self.requests: list[dict] = []

    async def handle(self, reader, writer):
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            length = next((int(line.split(b":", 1)[1]) for line in headers.split(b"\r\n")
                           if line.lower().startswith(b"content-length:")), 0)
            body = await reader.readexactly(length)
            path = headers.split(b" ")[1]
            if b"/messages" not in path or b"count_tokens" in path:
                payload = json.dumps({"input_tokens": 20}).encode()
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                             + str(len(payload)).encode() + b"\r\nConnection: close\r\n\r\n" + payload)
                await writer.drain()
                return
            request = json.loads(body)
            self.requests.append(request)
            content = self.script(request) or [{"type": "text", "text": "Done."}]
            calls = any(b["type"] == "tool_use" for b in content)
            message = {"id": f"msg_{len(self.requests)}", "type": "message", "role": "assistant",
                       "model": request["model"], "content": [], "stop_reason": None,
                       "stop_sequence": None, "usage": {"input_tokens": 20, "output_tokens": 1}}
            events = [("message_start", {"type": "message_start", "message": message})]
            for i, block in enumerate(content):
                initial = {**block, **({"input": {}} if block["type"] == "tool_use" else {"text": ""})}
                delta = ({"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
                         if block["type"] == "tool_use" else {"type": "text_delta", "text": block["text"]})
                events += [("content_block_start", {"type": "content_block_start", "index": i, "content_block": initial}),
                           ("content_block_delta", {"type": "content_block_delta", "index": i, "delta": delta}),
                           ("content_block_stop", {"type": "content_block_stop", "index": i})]
            events += [("message_delta", {"type": "message_delta", "delta": {
                "stop_reason": "tool_use" if calls else "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": 1}}), ("message_stop", {"type": "message_stop"})]
            data = "".join(f"event: {kind}\ndata: {json.dumps(event)}\n\n" for kind, event in events).encode()
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: "
                         + str(len(data)).encode() + b"\r\nConnection: close\r\n\r\n" + data)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()


@pytest.fixture
def stock_cli(monkeypatch):
    cli = os.environ.get("FLUID_TEST_CLAUDE_BIN")
    if not cli:
        pytest.skip("set FLUID_TEST_CLAUDE_BIN for the offline stock CLI contract check")
    keep = {key: value for key, value in os.environ.items()
            if key in {"PATH", "HOME", "USERPROFILE", "TMPDIR", "SYSTEMROOT", "WINDIR"}}
    monkeypatch.setattr(os, "environ", keep)
    version = subprocess.run([cli, "--version"], capture_output=True, text=True,
                             timeout=60, env=keep).stdout.strip()
    if not _version_at_least(version, CLAUDE_MOD_SINCE):
        pytest.skip(f"CLI {version!r} predates the mod ({CLAUDE_MOD_SINCE})")
    return cli


def call(id: str, name: str, **input) -> dict:
    return {"type": "tool_use", "id": id, "name": name, "input": input}


def _phase(request: dict) -> str:
    """The latest "Phase ..." line the user typed (tool results excluded)."""
    for message in reversed(request["messages"]):
        if message["role"] != "user":
            continue
        content = message["content"]
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
        for block in reversed(blocks):
            text = block.get("text", "") if isinstance(block, dict) and block.get("type") == "text" else ""
            if text.startswith("Phase "):
                return text
    return ""


def _results(request: dict) -> dict[str, dict]:
    return {b["tool_use_id"]: b for m in request["messages"] if isinstance(m["content"], list)
            for b in m["content"] if isinstance(b, dict) and b.get("type") == "tool_result"}


def _tools(request: dict) -> dict[str, dict]:
    return {t.get("name"): t for t in request.get("tools", []) if isinstance(t, dict)}


async def test_history_tools_load_without_search_and_the_put_back_names_unloaded_tools(
        tmp_path, stock_cli):
    fixture = tmp_path / "bulk.txt"
    fixture.write_text(BULK, encoding="utf-8")
    registry = ToolRegistry()
    for mod in (history_expand, history_search, plan):
        registry.register_builtin(mod.SPEC, mod.handler)

    def script(request: dict) -> list[dict]:
        text = _phase(request)
        done = set(_results(request))
        if text.startswith("Phase one"):
            # HistorySearch straight away (no ToolSearch), then load Plan and
            # use it, then fill the context so Fluid has something to compact.
            steps = [call("t_search", HISTORY[1], query="fixture"),
                     call("t_ts", "ToolSearch", query=f"select:{PLAN}"),
                     call("t_plan1", PLAN, action="get")]
            steps += [call(f"t_read{i}", "Read", file_path=str(fixture), offset=1 + 250 * i, limit=250)
                      for i in range(6)]
            return next(([step] for step in steps if step["id"] not in done), [])
        return []

    provider = ScriptedProvider(script)
    server = await asyncio.start_server(provider.handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    loop = DelegatedLoop(
        store=MemoryStore(), model="claude-sonnet-4-6", claude_cmd=[stock_cli],
        cwd=str(tmp_path), permission_mode="bypassPermissions", hooks=HookBus(),
        setting_sources=(), claude_mod=True, claude_mod_compaction=True, registry=registry,
        bridge_deferred=lambda name: name not in ALWAYS_LOADED,
        env={"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}", "ANTHROPIC_API_KEY": "fixture-only",
             "CLAUDE_CONFIG_DIR": str(tmp_path / "config"), "DISABLE_AUTOUPDATER": "1",
             "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_TELEMETRY": "1",
             "DISABLE_ERROR_REPORTING": "1", "ENABLE_TOOL_SEARCH": "true"},
    )
    answers = []
    opened = loop._open_compaction
    loop._open_compaction = lambda txn: (answers.append(txn), opened(txn))[1]
    try:
        await loop.submit(UserTurn(content="Phase one: search, load Plan, read the fixture."))
        await asyncio.wait_for(loop.wait_turn(), 90)
        first, last = provider.requests[0], provider.requests[-1]
        tools = _tools(first)
        # The history tools are in the very first request with their schema:
        # callable without a ToolSearch round trip. Plan is not.
        for name in HISTORY:
            assert name in tools and not tools[name].get("defer_loading"), name
        assert PLAN not in tools
        results = _results(last)
        assert not results["t_search"].get("is_error"), results["t_search"]
        assert PLAN in _tools(last) and not results["t_plan1"].get("is_error")
        before = len(provider.requests)

        await loop.submit(UserTurn(content="/compact"))
        await asyncio.wait_for(loop.wait_turn(), 90)
        assert answers, "Fluid did not answer the compaction"
        await loop.submit(UserTurn(content="Phase three: carry on."))
        await asyncio.wait_for(loop.wait_turn(), 90)
        after = next(r for r in provider.requests[before:] if _phase(r).startswith("Phase three"))
        tools = _tools(after)
        for name in HISTORY:
            assert name in tools and not tools[name].get("defer_loading"), name
        if PLAN not in tools:
            # The CLI unloaded it: the put-back must say how to load it again.
            sent = json.dumps(after["messages"])
            assert "unloaded again" in sent and f'select:{PLAN}' in sent, sent[-4000:]
    finally:
        await loop.aclose()
        server.close()
        await server.wait_closed()

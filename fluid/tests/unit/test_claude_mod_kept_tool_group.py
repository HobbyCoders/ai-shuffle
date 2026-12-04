"""Offline stock-CLI contract: a parallel tool group Fluid keeps survives its compaction.

Set FLUID_TEST_CLAUDE_BIN to opt in. No provider credentials are used: an
isolated Claude Code CLI talks to a local scripted Messages API with Fluid's
Claude mod (compaction) live. Assertions read the Messages API requests the
CLI sends after the compaction.

Seen on a real install (2026-12-04, CLI 2.1.335): after each compaction the
mod answered, every call of a parallel group but the last came back to the
model as ``[Tool result missing due to internal error]`` although Fluid had
stored, and kept, its real result; the model then ran the calls again. Claude
Code rebuilds a kept row (one with a handle) unless it equals the engine's own
row, and the mod handed back the slimmed copy it posts to Fluid: so each call
of the group became its own assistant message with a new id, and Claude Code's
pairing repair put the placeholder in place of every result not right after
its call. The same rebuild turned a kept ToolSearch result into empty text,
which unloaded the tool it had loaded.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess

import pytest

import fluid.engine.delegated as delegated
from fluid.engine.delegated import CLAUDE_MOD_SINCE, DelegatedLoop, _version_at_least
from fluid.events.ops import UserTurn
from fluid.hooks.bus import HookBus
from fluid.store.base import MemoryStore
from fluid.tools.builtins import history_expand, history_search, plan
from fluid.tools.registry import ToolRegistry

PLAN = "mcp__fluid_bundled__Plan"
MISSING = "[Tool result missing due to internal error]"
BULK = "".join(f"fixture line {i:05d} " + "x" * 80 + "\n" for i in range(1500))


class ScriptedProvider:
    """Answers each Messages API request with ``script(request)``, the
    content blocks of the reply. Every request is kept."""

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
                events += [("content_block_start", {"type": "content_block_start", "index": i,
                                                    "content_block": initial}),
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


def _text(result: dict) -> str:
    content = result.get("content")
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in content or [] if isinstance(b, dict))


def _cut(rows: list[dict], ids: set[str]) -> list[dict]:
    """Rows as Fluid sends them when it shortened these calls' old inputs:
    each such row gives up its handle and is rebuilt from what it says."""
    out = []
    for row in rows:
        if any(u["tool_use_id"] in ids for u in row.get("toolUses", [])):
            row = {k: v for k, v in row.items() if k != "handle"}
            row["toolUses"] = [{**u, "input": {**u["input"]}} for u in row["toolUses"]]
        out.append(row)
    return out


# Which calls of the group Fluid shortens: none (the whole group is Claude
# Code's own), one (the group is mixed) or all (wholly rebuilt).
@pytest.mark.parametrize("cut", [(), ("t_group1",), ("t_group0", "t_group1", "t_group2")],
                         ids=["kept", "one-cut", "all-cut"])
async def test_a_kept_parallel_group_keeps_every_result_after_the_compaction(
        tmp_path, stock_cli, monkeypatch, cut):
    if cut:
        real = delegated.compact_messages
        monkeypatch.setattr(delegated, "compact_messages",
                            lambda *a, **k: _cut(real(*a, **k), set(cut)))
    fixture = tmp_path / "bulk.txt"
    fixture.write_text(BULK, encoding="utf-8")
    marks = []
    for i in range(3):
        mark = tmp_path / f"mark{i}.txt"
        mark.write_text(f"group marker {i}\n", encoding="utf-8")
        marks.append(mark)
    group = [f"t_group{i}" for i in range(3)]
    # The bridge carries the compaction route; Plan is deferred behind ToolSearch.
    registry = ToolRegistry()
    for mod in (history_expand, history_search, plan):
        registry.register_builtin(mod.SPEC, mod.handler)

    def script(request: dict) -> list[dict]:
        if not _phase(request).startswith("Phase one"):
            return []
        done = set(_results(request))
        # Fill the context so Fluid has something to compact, then one
        # ToolSearch load and one parallel group (three calls in one reply) as
        # the newest work.
        reads = [call(f"t_read{i}", "Read", file_path=str(fixture), offset=1 + 250 * i, limit=250)
                 for i in range(6)]
        step = next(([r] for r in reads if r["id"] not in done), None)
        if step is not None:
            return step
        if "t_ts" not in done:
            return [call("t_ts", "ToolSearch", query=f"select:{PLAN}")]
        if group[0] not in done:
            return [call(tid, "Read", file_path=str(mark)) for tid, mark in zip(group, marks)]
        return []

    provider = ScriptedProvider(script)
    server = await asyncio.start_server(provider.handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    loop = DelegatedLoop(
        store=MemoryStore(), model="claude-sonnet-4-6", claude_cmd=[stock_cli],
        cwd=str(tmp_path), permission_mode="bypassPermissions", hooks=HookBus(),
        setting_sources=(), claude_mod=True, claude_mod_compaction=True, registry=registry,
        bridge_deferred=lambda name: name == "Plan",
        env={"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}", "ANTHROPIC_API_KEY": "fixture-only",
             "CLAUDE_CONFIG_DIR": str(tmp_path / "config"), "DISABLE_AUTOUPDATER": "1",
             "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_TELEMETRY": "1",
             "DISABLE_ERROR_REPORTING": "1", "ENABLE_TOOL_SEARCH": "true"},
    )
    answers = []
    opened = loop._open_compaction
    loop._open_compaction = lambda txn: (answers.append(txn), opened(txn))[1]
    try:
        await loop.submit(UserTurn(content="Phase one: read the fixture, then the three markers."))
        await asyncio.wait_for(loop.wait_turn(), 90)
        results = _results(provider.requests[-1])
        for i, tid in enumerate(group):
            assert f"group marker {i}" in _text(results[tid]), results[tid]
        before = len(provider.requests)

        await loop.submit(UserTurn(content="/compact"))
        await asyncio.wait_for(loop.wait_turn(), 90)
        assert answers, "Fluid did not answer the compaction"
        await loop.submit(UserTurn(content="Phase three: carry on."))
        await asyncio.wait_for(loop.wait_turn(), 90)
        after = next(r for r in provider.requests[before:] if _phase(r).startswith("Phase three"))
        results = _results(after)
        sent = json.dumps(after["messages"])
        assert [tid for tid, r in results.items() if _text(r) == MISSING] == []
        assert MISSING not in sent, sent[-6000:]
        # Every call of the group is still answered by its own real result.
        for i, tid in enumerate(group):
            assert tid in results, sent[-6000:]
            assert not results[tid].get("is_error"), results[tid]
            assert f"group marker {i}" in _text(results[tid]), results[tid]
        # The kept ToolSearch row is Claude Code's own again (its tool_reference,
        # not text), so the tool it loaded is still loaded.
        assert results["t_ts"]["content"] == [{"type": "tool_reference", "tool_name": PLAN}], results["t_ts"]
        assert PLAN in [t.get("name") for t in after.get("tools", [])]
    finally:
        await loop.aclose()
        server.close()
        await server.wait_closed()

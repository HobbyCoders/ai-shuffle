"""Reply settlement: every tool call a reply announced gets exactly one result.

A reply can end abnormally at any stage — a Stop or an engine close after a
tool call was announced, while the tool runs, while its PostToolUse hook runs,
on a provider error mid-stream, or on a crash out of the dispatch. Whatever the
stage, each announced ToolUse must be answered by exactly one ToolResult before
the turn's terminal event, in the live event log, in the stored event log, and
in the stored transcript a reopened session reads. Otherwise the tool card in
the chat stays open forever and the transcript disagrees with the log until
another turn happens to repair it at request time.

The read-before-edit ledger follows the same rule: a Read authorizes an Edit
only once it has a real result, live and after a reopen.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections import Counter
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from fluid.engine.native import NativeLoop
from fluid.events import Interrupt, UserTurn
from fluid.events.model import (
    ErrorEvent,
    Interrupted,
    ToolResult,
    ToolUse,
    TurnComplete,
)
from fluid.hooks.bus import POST_TOOL_USE, HookBus
from fluid.messages import Image, Message, Text, ToolResultBlock, ToolUseBlock
from fluid.permissions.engine import PermissionEngine
from fluid.providers.base import ProviderCaps, StreamChunk
from fluid.store.base import SessionNode, new_id
from fluid.store.jsonl import JsonlStore
from fluid.tools.builtins import register_builtins
from fluid.tools.inproc import create_inproc_server, tool
from fluid.tools.registry import ToolCtx, ToolRegistry

TERMINALS = (TurnComplete, Interrupted, ErrorEvent)


def _tool_block(index: int, call_id: str, name: str, args: str) -> list[StreamChunk]:
    return [
        StreamChunk("block_start", {"index": index, "block_type": "tool_use",
                                    "tool_name": name, "tool_use_id": call_id}),
        StreamChunk("tool_args_delta", {"index": index, "partial_json": args}),
        StreamChunk("block_stop", {"index": index}),
    ]


def _tools(*calls: tuple[str, str, str]) -> list[StreamChunk]:
    chunks = [StreamChunk("message_start", {"usage": {"input_tokens": 10}})]
    for index, call in enumerate(calls):
        chunks += _tool_block(index, *call)
    return chunks + [
        StreamChunk("usage", {"usage": {"output_tokens": 5}, "stop_reason": "tool_use"}),
        StreamChunk("message_stop", {}),
    ]


def _text(text: str) -> list[StreamChunk]:
    return [
        StreamChunk("block_start", {"index": 0, "block_type": "text"}),
        StreamChunk("text_delta", {"index": 0, "text": text}),
        StreamChunk("block_stop", {"index": 0}),
        StreamChunk("usage", {"usage": {}, "stop_reason": "end_turn"}),
    ]


HANG = object()  # in a script: block forever at this point


class Provider:
    """Plays scripts in order; ``HANG`` in a script parks the stream there."""

    name = "anthropic"
    caps = ProviderCaps()

    def __init__(self, scripts: list[list[Any]]) -> None:
        self.scripts = scripts
        self.calls = 0
        self.parked = asyncio.Event()

    async def stream(self, request: Any) -> AsyncIterator[StreamChunk]:
        script = self.scripts[min(self.calls, len(self.scripts) - 1)]
        self.calls += 1
        for chunk in script:
            if chunk is HANG:
                self.parked.set()
                await asyncio.Event().wait()
            yield chunk


def _hang_tool(started: asyncio.Event):
    @tool("hang", "Wait forever", {"type": "object"})
    async def hang(args: dict) -> dict:
        started.set()
        await asyncio.Event().wait()
        return {"content": []}

    return hang


def _quick_tool():
    @tool("quick", "Answer at once", {"type": "object"})
    async def quick(args: dict) -> dict:
        return {"content": [{"type": "text", "text": "quick result"}]}

    return quick


def _loop(store: JsonlStore, provider: Provider, *, tools=(), hooks=None,
          builtins: bool = False, cwd: Path | None = None, sid: str | None = None) -> NativeLoop:
    registry = ToolRegistry()
    if builtins:
        register_builtins(registry)
    if tools:
        registry.register_inproc(create_inproc_server("t", list(tools)))
    kw: dict[str, Any] = {}
    if cwd is not None:
        kw["ctx"] = ToolCtx(cwd=str(cwd), session_id=sid)
    return NativeLoop(
        provider=provider, store=store, model="m", registry=registry, hooks=hooks,
        permissions=PermissionEngine("never_ask"), session_id=sid, **kw,
    )


async def _end(loop: NativeLoop, how: str) -> None:
    if how == "stop":
        await loop.submit(Interrupt())
        await asyncio.wait_for(loop.wait_turn(), 5)
    elif how == "close":
        await asyncio.wait_for(loop.aclose(), 5)
    else:
        raise AssertionError(how)


def _paired(events: list[Any]) -> None:
    """Each announced call has exactly one result, all before the terminal."""
    uses = [e.tool_use_id for e in events if isinstance(e, ToolUse)]
    assert uses, "the scenario announced no tool call"
    results = Counter(e.tool_use_id for e in events if isinstance(e, ToolResult))
    assert results == Counter(uses), (uses, results)
    terminal = max(i for i, e in enumerate(events) if isinstance(e, TERMINALS))
    last_result = max(i for i, e in enumerate(events) if isinstance(e, ToolResult))
    assert last_result < terminal


async def _assert_settled(loop: NativeLoop, tmp_path: Path) -> list[ToolResultBlock]:
    sid = loop.session_id
    _paired(loop.bus.log(sid))
    reopened = JsonlStore(tmp_path, lock=False)
    _paired(await reopened.events_since(sid, 0))
    nodes = await reopened.load_path(sid)
    blocks = [b for n in nodes for b in n.message.content]
    stored_uses = [b.id for b in blocks if isinstance(b, ToolUseBlock)]
    stored_results = [b for b in blocks if isinstance(b, ToolResultBlock)]
    assert Counter(b.tool_use_id for b in stored_results) == Counter(stored_uses)
    return stored_results


def _store(tmp_path: Path) -> JsonlStore:
    return JsonlStore(tmp_path)


# ─── after a tool call was announced, before it ran ──────────────────────────


@pytest.mark.parametrize("how", ["stop", "close"])
async def test_reply_ended_after_a_call_was_announced(tmp_path, how) -> None:
    provider = Provider([[
        StreamChunk("message_start", {"usage": {"input_tokens": 10}}),
        *_tool_block(0, "c1", "mcp__t__quick", "{}"),
        HANG,
    ]])
    loop = _loop(_store(tmp_path), provider, tools=[_quick_tool()])
    await loop.submit(UserTurn(content="go"))
    await asyncio.wait_for(provider.parked.wait(), 5)
    await _end(loop, how)
    await _assert_settled(loop, tmp_path)
    result = next(e for e in loop.bus.log(loop.session_id) if isinstance(e, ToolResult))
    assert result.is_error and "did not complete" in result.output


# ─── while the tool runs ─────────────────────────────────────────────────────


@pytest.mark.parametrize("how", ["stop", "close"])
async def test_reply_ended_while_a_tool_runs(tmp_path, how) -> None:
    started = asyncio.Event()
    provider = Provider([_tools(("c1", "mcp__t__hang", "{}")), _text("never")])
    loop = _loop(_store(tmp_path), provider, tools=[_hang_tool(started)])
    await loop.submit(UserTurn(content="go"))
    await asyncio.wait_for(started.wait(), 5)
    await _end(loop, how)
    [stored] = await _assert_settled(loop, tmp_path)
    assert stored.is_error


async def test_a_finished_call_keeps_its_real_result_when_the_next_is_cut(tmp_path) -> None:
    """The first call of a batch finished; the engine closed during the second.
    The first call's real result is what the transcript keeps."""
    started = asyncio.Event()
    provider = Provider([
        _tools(("c1", "mcp__t__quick", "{}"), ("c2", "mcp__t__hang", "{}")),
        _text("never"),
    ])
    loop = _loop(_store(tmp_path), provider, tools=[_quick_tool(), _hang_tool(started)])
    await loop.submit(UserTurn(content="go"))
    await asyncio.wait_for(started.wait(), 5)
    await _end(loop, "close")
    stored = {b.tool_use_id: b for b in await _assert_settled(loop, tmp_path)}
    assert not stored["c1"].is_error
    assert "quick result" in stored["c1"].content[0].text
    assert stored["c2"].is_error


@pytest.mark.parametrize("how", ["stop", "close"])
async def test_a_call_cut_after_its_result_went_out_keeps_that_result(
    tmp_path, monkeypatch, how,
) -> None:
    """The result (with its image) is published, then the reply ends while the
    image is conditioned: the call keeps that one result, image included."""
    from fluid.engine import native

    release = threading.Event()
    conditioning = asyncio.Event()
    running = asyncio.get_running_loop()

    def slow_condition(media_type: str, data: str) -> tuple[str, str]:
        running.call_soon_threadsafe(conditioning.set)
        release.wait(5)
        return media_type, data

    monkeypatch.setattr(native, "condition_image", slow_condition)

    @tool("shot", "Screenshot", {"type": "object"})
    async def shot(args: dict) -> dict:
        return {"content": [{"type": "text", "text": "a screenshot"},
                            {"type": "image", "mimeType": "image/png", "data": "iVBORw0KGgo="}]}

    provider = Provider([_tools(("c1", "mcp__t__shot", "{}")), _text("never")])
    loop = _loop(_store(tmp_path), provider, tools=[shot])
    await loop.submit(UserTurn(content="go"))
    await asyncio.wait_for(conditioning.wait(), 5)
    try:
        await _end(loop, how)
    finally:
        release.set()
    [stored] = await _assert_settled(loop, tmp_path)
    assert not stored.is_error
    assert stored.content[0].text == "a screenshot"
    assert [type(b) for b in stored.content] == [Text, Image]


class _SlowResultStore(JsonlStore):
    """A real result's write waits on ``gate`` and lands even when the caller
    is cancelled meanwhile, as an off-loop database transaction does."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.gate = asyncio.Event()
        self.writing = asyncio.Event()

    async def append_event(self, session_id: str, event: Any) -> None:
        if isinstance(event, ToolResult) and not event.is_error:
            self.writing.set()
            await asyncio.shield(asyncio.ensure_future(self._land(session_id, event)))
            return
        await super().append_event(session_id, event)

    async def _land(self, session_id: str, event: Any) -> None:
        await self.gate.wait()
        await JsonlStore.append_event(self, session_id, event)


@pytest.mark.parametrize("how", ["stop", "close"])
async def test_reply_ended_while_a_result_is_being_written(tmp_path, how) -> None:
    store = _SlowResultStore(tmp_path)
    provider = Provider([_tools(("c1", "mcp__t__quick", "{}")), _text("never")])
    loop = _loop(store, provider, tools=[_quick_tool()])
    await loop.submit(UserTurn(content="go"))
    await asyncio.wait_for(store.writing.wait(), 5)
    ending = asyncio.ensure_future(_end(loop, how))
    await asyncio.sleep(0.05)
    store.gate.set()
    await ending
    [stored] = await _assert_settled(loop, tmp_path)
    assert not stored.is_error


async def test_stop_then_close_while_a_result_is_being_written(tmp_path) -> None:
    """Stop cuts the dispatch mid-write, then a close cuts the Stop's own
    wait: the result that lands is still the call's only one."""
    store = _SlowResultStore(tmp_path)
    provider = Provider([_tools(("c1", "mcp__t__quick", "{}")), _text("never")])
    loop = _loop(store, provider, tools=[_quick_tool()])
    await loop.submit(UserTurn(content="go"))
    await asyncio.wait_for(store.writing.wait(), 5)
    await loop.submit(Interrupt())
    await asyncio.sleep(0.05)
    closing = asyncio.ensure_future(asyncio.wait_for(loop.aclose(), 10))
    await asyncio.sleep(0.05)
    store.gate.set()
    await closing
    [stored] = await _assert_settled(loop, tmp_path)
    assert not stored.is_error


async def test_stop_while_a_result_write_outlasts_any_cutoff(tmp_path) -> None:
    """A slow database commit (past the 5 s settlement once allowed) is
    still the call's only result: no synthetic one queues behind it."""
    store = _SlowResultStore(tmp_path)
    provider = Provider([_tools(("c1", "mcp__t__quick", "{}")), _text("never")])
    loop = _loop(store, provider, tools=[_quick_tool()])
    await loop.submit(UserTurn(content="go"))
    await asyncio.wait_for(store.writing.wait(), 5)
    await loop.submit(Interrupt())
    await asyncio.sleep(5.3)
    store.gate.set()
    await asyncio.wait_for(loop.wait_turn(), 5)
    [stored] = await _assert_settled(loop, tmp_path)
    assert not stored.is_error


class _RefusesOneSyntheticResult(JsonlStore):
    """Refuses the first synthetic (error) result event once."""

    refused = False

    async def append_event(self, session_id: str, event: Any) -> None:
        if isinstance(event, ToolResult) and event.is_error and not self.refused:
            self.refused = True
            raise RuntimeError("store unavailable")
        await super().append_event(session_id, event)


async def test_a_refused_synthetic_result_is_retried(tmp_path) -> None:
    store = _RefusesOneSyntheticResult(tmp_path)
    started = asyncio.Event()
    provider = Provider([_tools(("c1", "mcp__t__hang", "{}")), _text("never")])
    loop = _loop(store, provider, tools=[_hang_tool(started)])
    await loop.submit(UserTurn(content="go"))
    await asyncio.wait_for(started.wait(), 5)
    await _end(loop, "close")
    assert store.refused
    [stored] = await _assert_settled(loop, tmp_path)
    assert stored.is_error


class _RefusingResultsStore(JsonlStore):
    """Refuses to store a tool-results node ``refusals`` times, and notes
    whether one was stored when the turn's ending was written."""

    def __init__(self, root: Path, refusals: int) -> None:
        super().__init__(root)
        self.refusals = refusals
        self.results_stored = False
        self.stored_before_ending: bool | None = None

    async def append(self, session_id: str, node: SessionNode) -> Any:
        holds_results = any(isinstance(b, ToolResultBlock) for b in node.message.content)
        if holds_results and self.refusals > 0:
            self.refusals -= 1
            raise RuntimeError("store unavailable")
        stored = await super().append(session_id, node)
        self.results_stored = self.results_stored or holds_results
        return stored

    async def append_event(self, session_id: str, event: Any) -> None:
        if isinstance(event, TERMINALS) and self.stored_before_ending is None:
            self.stored_before_ending = self.results_stored
        await super().append_event(session_id, event)


@pytest.mark.parametrize("refusals", [2, 99])
async def test_a_refused_results_node_is_retried_or_its_reads_revoked(tmp_path, refusals) -> None:
    """A Read finished and the next call was cut; the store refuses the
    results node. Settlement retries it; if it never lands, the Read (whose
    result the model will never see) authorizes nothing."""
    work = tmp_path / "work"
    work.mkdir()
    target = work / "mod.py"
    target.write_text("value = 1\n", encoding="utf-8")
    started = asyncio.Event()
    store = _RefusingResultsStore(tmp_path / "store", refusals)
    sid = (await store.create_session()).session_id
    provider = Provider([
        _tools(("r1", "Read", json.dumps({"file_path": str(target)})), ("c2", "mcp__t__hang", "{}")),
        _text("never"),
    ])
    loop = _loop(store, provider, tools=[_hang_tool(started)], builtins=True, cwd=work, sid=sid)
    await loop.submit(UserTurn(content="go"))
    await asyncio.wait_for(started.wait(), 5)
    await _end(loop, "close")
    _paired(loop.bus.log(sid))
    if refusals == 2:
        stored = {b.tool_use_id: b for b in await _assert_settled(loop, tmp_path / "store")}
        assert not stored["r1"].is_error and stored["c2"].is_error
        assert str(target.resolve()) in loop.ctx.read_files
        # The retries land the results before the ending is announced.
        assert store.stored_before_ending is True
    else:
        assert str(target.resolve()) not in loop.ctx.read_files
        assert store.stored_before_ending is False


# ─── during the PostToolUse hook ─────────────────────────────────────────────


@pytest.mark.parametrize("how", ["stop", "close"])
async def test_reply_ended_during_the_post_tool_hook(tmp_path, how) -> None:
    in_hook = asyncio.Event()
    hooks = HookBus()

    async def slow_hook(_event: str, _payload: dict):
        in_hook.set()
        await asyncio.Event().wait()

    hooks.on(POST_TOOL_USE, slow_hook)
    provider = Provider([_tools(("c1", "mcp__t__quick", "{}")), _text("never")])
    loop = _loop(_store(tmp_path), provider, tools=[_quick_tool()], hooks=hooks)
    await loop.submit(UserTurn(content="go"))
    await asyncio.wait_for(in_hook.wait(), 5)
    await _end(loop, how)
    await _assert_settled(loop, tmp_path)


# ─── on a provider error mid-stream ──────────────────────────────────────────


async def test_provider_error_after_a_call_was_announced(tmp_path) -> None:
    provider = Provider([[
        StreamChunk("message_start", {"usage": {"input_tokens": 10}}),
        *_tool_block(0, "c1", "mcp__t__quick", "{}"),
        StreamChunk("error", {"message": "overloaded", "retriable": False}),
    ]])
    loop = _loop(_store(tmp_path), provider, tools=[_quick_tool()])
    await loop.submit(UserTurn(content="go"))
    await asyncio.wait_for(loop.wait_turn(), 10)
    await _assert_settled(loop, tmp_path)


# ─── on a crash out of the dispatch ──────────────────────────────────────────


async def test_a_crash_out_of_the_dispatch(tmp_path) -> None:
    provider = Provider([_tools(("c1", "mcp__t__quick", "{}")), _text("never")])
    loop = _loop(_store(tmp_path), provider, tools=[_quick_tool()])

    async def crash(*_args: Any, **_kw: Any):
        raise RuntimeError("dispatch blew up")

    loop._gated_call = crash  # type: ignore[method-assign]
    await loop.submit(UserTurn(content="go"))
    await asyncio.wait_for(loop.wait_turn(), 5)
    assert isinstance(loop.bus.log(loop.session_id)[-1], ErrorEvent)
    [stored] = await _assert_settled(loop, tmp_path)
    assert stored.is_error
    result = next(e for e in loop.bus.log(loop.session_id) if isinstance(e, ToolResult))
    assert "dispatch blew up" in result.output


# ─── the read-before-edit ledger (#1771) ─────────────────────────────────────


async def test_a_read_cut_off_before_its_result_authorizes_nothing(tmp_path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    target = work / "mod.py"
    target.write_text("value = 1\n", encoding="utf-8")
    in_hook = asyncio.Event()
    hooks = HookBus()

    async def slow_hook(_event: str, _payload: dict):
        in_hook.set()
        await asyncio.Event().wait()

    hooks.on(POST_TOOL_USE, slow_hook)
    store = _store(tmp_path / "store")
    sid = (await store.create_session()).session_id
    provider = Provider([
        _tools(("r1", "Read", json.dumps({"file_path": str(target)}))), _text("never"),
    ])
    loop = _loop(store, provider, hooks=hooks, builtins=True, cwd=work, sid=sid)
    await loop.submit(UserTurn(content="read it"))
    await asyncio.wait_for(in_hook.wait(), 5)
    await _end(loop, "stop")
    assert str(target.resolve()) not in loop.ctx.read_files
    assert not loop.ctx.read_windows
    assert not loop.ctx.read_seen


async def test_a_read_with_no_stored_result_authorizes_nothing_after_a_reopen(tmp_path) -> None:
    """A transcript written before settlement existed (or by a process that
    died mid-dispatch) holds a Read with no result at all."""
    target = tmp_path / "mod.py"
    target.write_text("value = 1\n", encoding="utf-8")
    store = _store(tmp_path / "store")
    sid = (await store.create_session()).session_id
    await store.append(sid, SessionNode(
        node_id=new_id("node"), parent_id=None,
        message=Message(role="assistant", content=[
            ToolUseBlock(id="r1", name="Read", input={"file_path": str(target)}),
        ]),
    ))
    loop = _loop(store, Provider([_text("ok")]), builtins=True, cwd=tmp_path, sid=sid)
    await loop._rehydrate_read_files(sid, (await store.get_session(sid)).head_node_id)
    assert loop.ctx.read_files == set()


async def test_a_read_with_a_real_result_still_authorizes(tmp_path) -> None:
    target = tmp_path / "work" / "mod.py"
    target.parent.mkdir()
    target.write_text("value = 1\n", encoding="utf-8")
    store = _store(tmp_path / "store")
    sid = (await store.create_session()).session_id
    provider = Provider([
        _tools(("r1", "Read", json.dumps({"file_path": str(target)}))), _text("read it"),
    ])
    loop = _loop(store, provider, builtins=True, cwd=target.parent, sid=sid)
    await loop.submit(UserTurn(content="read it"))
    await asyncio.wait_for(loop.wait_turn(), 5)
    assert str(target.resolve()) in loop.ctx.read_files
    again = _loop(store, Provider([_text("ok")]), builtins=True, cwd=target.parent, sid=sid)
    await again._rehydrate_read_files(sid, (await store.get_session(sid)).head_node_id)
    assert str(target.resolve()) in again.ctx.read_files



def test_antigravity_answers_a_call_the_agent_never_finished() -> None:
    """The Antigravity path closes its turn through ``TurnMapper.finish`` on
    every ending (stop, failed or cancelled prompt): a call the agent started
    and never reported finished is answered there, live and in the stored
    segments, and a finished call keeps its own result."""
    from fluid.engine.acp.mapping import UNFINISHED_TOOL_TEXT, TurnMapper
    from fluid.messages import ToolResultBlock as Block

    mapper = TurnMapper(session_id="s", turn_id="t")
    events: list = []
    for call_id, status in (("a1", "completed"), ("a2", None)):
        events += mapper.map_update({"sessionUpdate": "tool_call", "toolCallId": call_id,
                                     "title": "ls", "kind": "execute", "status": "pending"})
        if status:
            events += mapper.map_update({"sessionUpdate": "tool_call_update", "toolCallId": call_id,
                                         "status": status, "rawOutput": "ok"})
    trailing, segments = mapper.finish()
    events += trailing

    results = {e.tool_use_id: e for e in events if isinstance(e, ToolResult)}
    assert set(results) == {"a1", "a2"}
    assert not results["a1"].is_error
    assert results["a2"].is_error and results["a2"].output == UNFINISHED_TOOL_TEXT
    stored = [b for role, blocks in segments if role == "tool_results" for b in blocks
              if isinstance(b, Block)]
    assert sorted(b.tool_use_id for b in stored) == ["a1", "a2"]
    assert mapper.finish() == ([], [])  # settled once

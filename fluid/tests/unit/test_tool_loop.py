"""M2 — the tool-using engine loop: round-trip, permissions, deny rules, plan mode.

Uses a fake provider that replays a scripted list of StreamChunks per model
call, so the whole loop runs offline.
"""

import asyncio
import json
from collections.abc import AsyncIterator

import pytest

from fluid.engine.native import NativeLoop
from fluid.events import (
    ErrorEvent,
    Interrupt,
    Interrupted,
    PermissionRequest,
    RespondPermission,
    ToolResult,
    ToolUse,
    TurnComplete,
    Usage,
    UserTurn,
)
from fluid.context.compaction import CompactionConfig
from fluid.context.trim import TrimConfig
from fluid.hooks.bus import POST_TOOL_USE, PRE_TOOL_USE, HookBus, HookDecision
from fluid.messages import ToolResultBlock
from fluid.permissions.engine import PermissionEngine
from fluid.permissions.rules import Rule
from fluid.providers.base import ProviderCaps, ProviderRequest, StreamChunk
from fluid.store.base import MemoryStore
from fluid.tools.inproc import create_inproc_server, tool
from fluid.tools.registry import ToolCtx, ToolRegistry


def _text(text: str) -> list[StreamChunk]:
    return [
        StreamChunk("message_start", {"usage": {"input_tokens": 10}}),
        StreamChunk("block_start", {"index": 0, "block_type": "text"}),
        StreamChunk("text_delta", {"index": 0, "text": text}),
        StreamChunk("block_stop", {"index": 0}),
        StreamChunk("usage", {"usage": {"output_tokens": 5}, "stop_reason": "end_turn"}),
        StreamChunk("message_stop", {}),
    ]


def _tool(
    tuid: str, name: str, args_json: str, *, stop_reason: str = "tool_use"
) -> list[StreamChunk]:
    return [
        StreamChunk("message_start", {"usage": {"input_tokens": 10}}),
        StreamChunk("block_start",
                    {"index": 0, "block_type": "tool_use", "tool_name": name, "tool_use_id": tuid}),
        StreamChunk("tool_args_delta", {"index": 0, "partial_json": args_json}),
        StreamChunk("block_stop", {"index": 0}),
        StreamChunk("usage", {"usage": {"output_tokens": 5}, "stop_reason": stop_reason}),
        StreamChunk("message_stop", {}),
    ]


class ScriptedProvider:
    name = "anthropic"
    caps = ProviderCaps(explicit_cache_breakpoints=True, max_cache_breakpoints=4)

    def __init__(self, scripts: list[list[StreamChunk]]) -> None:
        self.scripts = scripts
        self.calls = 0
        self.requests: list[ProviderRequest] = []

    async def stream(self, request: ProviderRequest) -> AsyncIterator[StreamChunk]:
        self.requests.append(request)
        script = self.scripts[min(self.calls, len(self.scripts) - 1)]
        self.calls += 1
        for chunk in script:
            yield chunk


def _weather_server():
    @tool("get_weather", "Get weather", {"type": "object", "properties": {"city": {"type": "string"}}})
    async def get_weather(args: dict) -> dict:
        return {"content": [{"type": "text", "text": f"{args['city']}: sunny"}]}

    return create_inproc_server("wx", [get_weather])


async def _first_event(loop: NativeLoop, sid: str, kind: type):
    holder: dict = {}
    done = asyncio.Event()

    async def watch() -> None:
        async for e in loop.bus.subscribe(sid):
            if isinstance(e, kind):
                holder["e"] = e
                done.set()
                return

    task = asyncio.create_task(watch())
    return holder, done, task


async def test_tool_round_trip() -> None:
    registry = ToolRegistry()
    registry.register_inproc(_weather_server())
    provider = ScriptedProvider([
        _tool("t1", "mcp__wx__get_weather", '{"city": "Paris"}'),
        _text("It is sunny in Paris."),
    ])
    store = MemoryStore()
    loop = NativeLoop(
        provider=provider, store=store, model="claude-sonnet-5",
        registry=registry, permissions=PermissionEngine("never_ask"),
    )
    await loop.submit(UserTurn(content="weather in Paris?"))
    await loop.wait_turn()

    events = loop.bus.log(loop.session_id)
    results = [e for e in events if isinstance(e, ToolResult)]
    assert len(results) == 1
    assert results[0].output == "Paris: sunny"
    assert not results[0].is_error

    done = next(e for e in events if isinstance(e, TurnComplete))
    assert done.num_model_calls == 2
    assert done.stop_reason == "end_turn"
    assert provider.calls == 2


async def test_tool_call_reported_with_end_turn_stop_reason_is_dispatched() -> None:
    """llama.cpp, vLLM and Ollama builds send ``finish_reason: stop`` next to
    tool_calls; the call still has to run or the ToolUse is left unanswered."""
    registry = ToolRegistry()
    registry.register_inproc(_weather_server())
    provider = ScriptedProvider([
        _tool("t1", "mcp__wx__get_weather", '{"city": "Paris"}', stop_reason="end_turn"),
        _text("It is sunny in Paris."),
    ])
    loop = NativeLoop(
        provider=provider, store=MemoryStore(), model="m",
        registry=registry, permissions=PermissionEngine("never_ask"),
    )
    await loop.submit(UserTurn(content="weather in Paris?"))
    await loop.wait_turn()

    events = loop.bus.log(loop.session_id)
    uses = [e for e in events if isinstance(e, ToolUse)]
    results = [e for e in events if isinstance(e, ToolResult)]
    assert [e.tool_use_id for e in uses] == ["t1"]
    assert [e.tool_use_id for e in results] == ["t1"]
    assert results[0].output == "Paris: sunny"
    assert provider.calls == 2
    done = next(e for e in events if isinstance(e, TurnComplete))
    assert done.num_model_calls == 2
    assert done.stop_reason == "end_turn"


async def test_tool_call_without_a_registry_ends_the_turn() -> None:
    """No registry means nothing can run the call: the turn ends on it."""
    provider = ScriptedProvider([
        _tool("t1", "mcp__wx__get_weather", '{"city": "Paris"}'),
        _text("must not be called"),
    ])
    loop = NativeLoop(provider=provider, store=MemoryStore(), model="m")
    await loop.submit(UserTurn(content="weather?"))
    await loop.wait_turn()

    events = loop.bus.log(loop.session_id)
    assert provider.calls == 1
    # Nothing ran it, but the announced call is still answered (#1770).
    [result] = [e for e in events if isinstance(e, ToolResult)]
    assert result.is_error and "did not complete" in result.output
    done = next(e for e in events if isinstance(e, TurnComplete))
    assert done.stop_reason == "tool_use"


async def test_explicit_model_call_cap_halts_with_ordered_tool_pairs() -> None:
    registry = ToolRegistry()
    registry.register_inproc(_weather_server())
    provider = ScriptedProvider([
        _tool("t1", "mcp__wx__get_weather", '{"city":"Paris"}'),
        _tool("t2", "mcp__wx__get_weather", '{"city":"London"}'),
        _text("must not be called"),
    ])
    loop = NativeLoop(
        provider=provider, store=MemoryStore(), model="m", registry=registry,
        permissions=PermissionEngine("never_ask"),
        max_model_calls_per_turn=2,
    )
    await loop.submit(UserTurn(content="weather"))
    await loop.wait_turn()

    events = loop.bus.log(loop.session_id)
    assert provider.calls == 2
    uses = [event for event in events if isinstance(event, ToolUse)]
    results = [event for event in events if isinstance(event, ToolResult)]
    assert [event.tool_use_id for event in uses] == ["t1", "t2"]
    assert [event.tool_use_id for event in results] == ["t1", "t2"]
    assert all(
        next(i for i, event in enumerate(events) if event is use)
        < next(i for i, event in enumerate(events) if event is result)
        for use, result in zip(uses, results)
    )
    done = next(event for event in events if isinstance(event, TurnComplete))
    assert done.stop_reason == "max_calls"


async def test_large_existing_context_does_not_trigger_an_automatic_limit() -> None:
    # This history alone would trip any cumulative-prompt ceiling an embedder
    # might once have imposed. Without an explicitly supplied policy the
    # provider remains the source of truth and the corrective turn is sent.
    provider = ScriptedProvider([_text("x" * 700_000), _text("continued")])
    store = MemoryStore()
    loop = NativeLoop(provider=provider, store=store, model="m")
    await loop.submit(UserTurn(content="same prompt"))
    await loop.wait_turn()
    assert provider.calls == 1

    await loop.submit(UserTurn(content="corrective message"))
    await loop.wait_turn()
    assert provider.calls == 2
    completed = [
        event for event in loop.bus.log(loop.session_id)
        if isinstance(event, TurnComplete)
    ]
    assert completed[-1].num_model_calls == 1
    assert completed[-1].stop_reason == "end_turn"


async def test_turn_has_no_ceiling_below_the_configured_call_cap() -> None:
    registry = ToolRegistry()
    registry.register_inproc(_weather_server())
    provider = ScriptedProvider([
        *[
            _tool(f"t{i}", "mcp__wx__get_weather", '{"city":"Paris"}')
            for i in range(51)
        ],
        _text("finished after the provider chose to stop"),
    ])
    loop = NativeLoop(
        provider=provider, store=MemoryStore(), model="m", registry=registry,
        permissions=PermissionEngine("never_ask"),
    )
    await loop.submit(UserTurn(content="keep going until you are done"))
    await loop.wait_turn()

    events = loop.bus.log(loop.session_id)
    assert provider.calls == 52
    assert len([event for event in events if isinstance(event, ToolResult)]) == 51
    done = next(event for event in events if isinstance(event, TurnComplete))
    assert done.num_model_calls == 52
    assert done.stop_reason == "end_turn"


async def test_disabled_compaction_resends_large_tool_results_verbatim() -> None:
    """An embedder that owns its own context policy turns rewriting off and
    gets the stored history back byte-for-byte."""
    large_result = "x" * 500_000

    @tool("blob", "Return a large result", {"type": "object", "properties": {}})
    async def blob(args: dict) -> dict:
        return {"content": [{"type": "text", "text": large_result}]}

    registry = ToolRegistry()
    registry.register_inproc(create_inproc_server("large", [blob]))
    provider = ScriptedProvider([
        _tool("t-large", "mcp__large__blob", "{}"),
        _text("finished"),
    ])
    loop = NativeLoop(
        provider=provider, store=MemoryStore(), model="m", registry=registry,
        permissions=PermissionEngine("never_ask"),
        compaction=CompactionConfig(enabled=False, trim=TrimConfig(enabled=False)),
    )
    await loop.submit(UserTurn(content="get the full result"))
    await loop.wait_turn()

    resent_results = [
        block
        for message in provider.requests[1].messages
        for block in message.content
        if isinstance(block, ToolResultBlock)
    ]
    assert len(resent_results) == 1
    assert resent_results[0].content[0].text == large_result


def _text_and_tool(text: str, tuid: str, name: str, args_json: str) -> list[StreamChunk]:
    return [
        StreamChunk("message_start", {"usage": {"input_tokens": 10}}),
        StreamChunk("block_start", {"index": 0, "block_type": "text"}),
        StreamChunk("text_delta", {"index": 0, "text": text}),
        StreamChunk("block_stop", {"index": 0}),
        StreamChunk("block_start", {
            "index": 1, "block_type": "tool_use", "tool_name": name,
            "tool_use_id": tuid,
        }),
        StreamChunk("tool_args_delta", {"index": 1, "partial_json": args_json}),
        StreamChunk("block_stop", {"index": 1}),
        StreamChunk("usage", {"usage": {"output_tokens": 5}, "stop_reason": "tool_use"}),
        StreamChunk("message_stop", {}),
    ]


async def test_interrupted_stream_closes_request_and_keeps_request_id_usage() -> None:
    started = asyncio.Event()
    closed = asyncio.Event()

    class HangingProvider:
        name = "openrouter"
        caps = ProviderCaps()
        calls = 0

        async def stream(self, request):
            self.calls += 1
            try:
                yield StreamChunk("provider_request", {
                    "provider_requests": {
                        "logical_call_id": "logical-1",
                        "attempts": [{
                            "attempt": 1, "status": 200,
                            "generation_id": "gen-physical-1",
                        }],
                    }
                })
                yield StreamChunk("message_start", {"usage": {}})
                started.set()
                await asyncio.Event().wait()
            finally:
                closed.set()

    provider = HangingProvider()
    loop = NativeLoop(provider=provider, store=MemoryStore(), model="m")
    await loop.submit(UserTurn(content="perform the requested interrupted provider operation"))
    await asyncio.wait_for(started.wait(), timeout=5)
    await loop.submit(Interrupt())
    await asyncio.wait_for(loop.wait_turn(), timeout=5)

    assert closed.is_set()
    assert provider.calls == 1
    events = loop.bus.log(loop.session_id)
    usage = next(event for event in events if isinstance(event, Usage))
    assert usage.raw["model_call_index"] == 1
    assert usage.raw["projected_prompt_tokens"] > 0
    assert usage.raw["provider_requests"]["attempts"][0]["generation_id"] == (
        "gen-physical-1"
    )
    assert any(isinstance(event, Interrupted) for event in events)


async def test_direct_close_settles_observed_stream_usage_once() -> None:
    started = asyncio.Event()
    closed = asyncio.Event()

    class HangingProvider:
        name = "openrouter"
        caps = ProviderCaps()

        async def stream(self, request):
            try:
                yield StreamChunk("message_start", {"usage": {"input_tokens": 123}})
                yield StreamChunk("usage", {"usage": {"output_tokens": 7}})
                started.set()
                await asyncio.Event().wait()
            finally:
                closed.set()

    store = MemoryStore()
    loop = NativeLoop(provider=HangingProvider(), store=store, model="m")
    await loop.submit(UserTurn(content="hello"))
    await asyncio.wait_for(started.wait(), 5)
    await asyncio.wait_for(loop.aclose(), 5)
    await loop.aclose()
    events = await store.events_since(loop.session_id, 0)
    terminals = [e for e in events if isinstance(e, (Interrupted, TurnComplete, ErrorEvent))]
    assert len(terminals) == 1
    assert terminals[0].message == "engine closed"
    assert terminals[0].usage["input_tokens"] == 123
    assert terminals[0].usage["output_tokens"] == 7
    assert terminals[0].num_model_calls == 1
    assert len([e for e in events if isinstance(e, Usage)]) == 1
    assert closed.is_set()
    assert loop._turn_task.cancelled()


async def test_direct_close_during_tool_cancels_dispatch_and_preserves_usage() -> None:
    started, closed = asyncio.Event(), asyncio.Event()

    @tool("hang", "Wait", {"type": "object"})
    async def hang(args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    registry = ToolRegistry()
    registry.register_inproc(create_inproc_server("test", [hang]))
    store = MemoryStore()
    loop = NativeLoop(
        provider=ScriptedProvider([_tool("c1", "mcp__test__hang", "{}")]),
        store=store, model="m", registry=registry,
        permissions=PermissionEngine("never_ask"),
    )
    await loop.submit(UserTurn(content="go"))
    await asyncio.wait_for(started.wait(), 5)
    await asyncio.wait_for(asyncio.gather(loop.aclose(), loop.aclose()), 5)
    events = await store.events_since(loop.session_id, 0)
    terminals = [e for e in events if isinstance(e, (Interrupted, TurnComplete, ErrorEvent))]
    assert len(terminals) == 1
    assert terminals[0].usage["input_tokens"] == 10
    assert terminals[0].usage["output_tokens"] == 5
    assert terminals[0].num_model_calls == 1
    assert len([e for e in events if isinstance(e, Usage)]) == 1
    assert len([e for e in events if isinstance(e, ToolResult)]) == 1
    assert closed.is_set()


async def test_close_during_terminal_persistence_does_not_duplicate_terminal() -> None:
    writing, release = asyncio.Event(), asyncio.Event()

    class SlowStore(MemoryStore):
        async def append_event(self, sid, event):
            if isinstance(event, TurnComplete):
                writing.set()
                await release.wait()
            await super().append_event(sid, event)

    store = SlowStore()
    loop = NativeLoop(provider=ScriptedProvider([_text("done")]), store=store, model="m")
    await loop.submit(UserTurn(content="go"))
    await asyncio.wait_for(writing.wait(), 5)
    close_started = asyncio.Event()
    original_close = loop._close_background_lifecycle

    async def observe_close():
        close_started.set()
        await original_close()

    loop._close_background_lifecycle = observe_close
    # Race a task cancellation with close while durable publication holds the
    # lifecycle lock. Closing alone waits on that lock before cancelling.
    loop._turn_task.cancel()
    closing = asyncio.create_task(loop.aclose())
    await asyncio.wait_for(close_started.wait(), 5)
    assert loop._turn_task.cancelling()
    release.set()
    await asyncio.wait_for(closing, 5)
    events = await store.events_since(loop.session_id, 0)
    assert len([e for e in events if isinstance(e, (Interrupted, TurnComplete, ErrorEvent))]) == 1
    assert len([e for e in events if isinstance(e, Usage)]) == 1


async def test_shell_file_write_is_not_blocked_by_model_prose_heuristics(tmp_path) -> None:
    from fluid.tools.builtins import register_builtins

    marker = tmp_path / "must-not-exist.txt"
    registry = ToolRegistry()
    register_builtins(registry)
    command = f'echo bad > "{marker}"'
    provider = ScriptedProvider([
        _text_and_tool(
            "I will now write the file.", "t-shell", "Bash",
            json.dumps({"command": command}),
        ),
        _text("I am continuing with another inspection."),
    ])
    loop = NativeLoop(
        provider=provider, store=MemoryStore(), model="m", registry=registry,
        permissions=PermissionEngine("never_ask"),
    )
    # The file-work guard must not overrule an explicit shell request; this
    # test remains about model prose, not implicit routing of file writes.
    await loop.submit(UserTurn(content=f"Run `{command}`"))
    await loop.wait_turn()

    assert marker.read_text().strip() == "bad"
    events = loop.bus.log(loop.session_id)
    result = next(
        event for event in events
        if isinstance(event, ToolResult) and event.tool_use_id == "t-shell"
    )
    assert not result.is_error
    done = next(event for event in events if isinstance(event, TurnComplete))
    assert done.stop_reason == "end_turn"


async def test_interrupt_cancels_in_flight_tool_dispatch() -> None:
    """An Interrupt must not wait for a long-running tool: the in-flight
    dispatch is cancelled, the call surfaces as an is_error ToolResult (the
    transcript stays well-formed), and the turn ends with Interrupted without
    another model call."""
    started = asyncio.Event()
    cancelled = asyncio.Event()

    @tool("hang", "Hang until cancelled", {"type": "object", "properties": {}})
    async def hang(args: dict) -> dict:
        started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return {"content": [{"type": "text", "text": "never"}]}

    registry = ToolRegistry()
    registry.register_inproc(create_inproc_server("m", [hang]))
    provider = ScriptedProvider([
        _tool("t1", "mcp__m__hang", "{}"),
        _text("should never be requested"),
    ])
    loop = NativeLoop(
        provider=provider, store=MemoryStore(), model="claude-sonnet-5",
        registry=registry, permissions=PermissionEngine("never_ask"),
    )
    await loop.submit(UserTurn(content="go"))
    await asyncio.wait_for(started.wait(), timeout=5)
    await loop.submit(Interrupt())
    await asyncio.wait_for(loop.wait_turn(), timeout=5)

    events = loop.bus.log(loop.session_id)
    result = next(e for e in events if isinstance(e, ToolResult))
    assert result.is_error
    assert "interrupted" in result.output
    assert cancelled.is_set()
    assert any(isinstance(e, Interrupted) for e in events)
    assert provider.calls == 1  # no model call after the interrupt


async def test_dispatch_stamps_tool_use_id_on_ctx() -> None:
    """During each dispatch the engine exposes the call's tool_use_id via
    ctx.extra — host dispatchers (the Task tool) correlate their UI work with
    the launching tool_use block through it — and clears it afterwards."""
    from fluid.tools.registry import ToolOutcome, ToolSpec

    seen: dict = {}
    ctx = ToolCtx()

    async def peek(input: dict, c: ToolCtx) -> ToolOutcome:
        seen["tool_use_id"] = (c.extra or {}).get("tool_use_id")
        return ToolOutcome(text="ok")

    registry = ToolRegistry()
    registry.register_builtin(
        ToolSpec(name="Peek", description="peek", input_schema={"type": "object"}),
        peek,
    )
    provider = ScriptedProvider([
        _tool("tu-42", "Peek", "{}"),
        _text("done"),
    ])
    loop = NativeLoop(
        provider=provider, store=MemoryStore(), model="claude-sonnet-5",
        registry=registry, permissions=PermissionEngine("never_ask"), ctx=ctx,
    )
    await loop.submit(UserTurn(content="go"))
    await loop.wait_turn()

    assert seen["tool_use_id"] == "tu-42"
    assert "tool_use_id" not in ctx.extra  # cleared after the dispatch


async def test_permission_ask_allow_and_deny() -> None:
    @tool("touch", "Touch a marker", {"type": "object", "properties": {}}, risk="write")
    async def touch(args: dict) -> dict:
        return {"content": [{"type": "text", "text": "touched"}]}

    for decision, expect_error, expect_text in [("allow", False, "touched"), ("deny", True, "permission denied")]:
        registry = ToolRegistry()
        registry.register_inproc(create_inproc_server("m", [touch]))
        provider = ScriptedProvider([
            _tool("t1", "mcp__m__touch", "{}"),
            _text("done"),
        ])
        store = MemoryStore()
        sid = (await store.create_session()).session_id
        loop = NativeLoop(
            provider=provider, store=store, model="claude-sonnet-5", session_id=sid,
            registry=registry, permissions=PermissionEngine("on_write"),
        )
        holder, got, watcher = await _first_event(loop, sid, PermissionRequest)
        await loop.submit(UserTurn(content="go"))
        await asyncio.wait_for(got.wait(), timeout=5)
        req: PermissionRequest = holder["e"]
        assert req.name == "mcp__m__touch"
        assert req.risk == "write"
        await loop.submit(RespondPermission(request_id=req.request_id, decision=decision))
        await loop.wait_turn()
        await watcher

        result = next(e for e in loop.bus.log(sid) if isinstance(e, ToolResult))
        assert result.is_error is expect_error
        assert expect_text in result.output


async def test_unanswered_permission_prompt_is_denied_after_the_timeout() -> None:
    """A host with no approver cannot park a native turn forever: the prompt
    is still published, and the call is denied once the wait runs out."""
    ran: list[bool] = []

    @tool("touch", "Touch a marker", {"type": "object", "properties": {}}, risk="write")
    async def touch(args: dict) -> dict:
        ran.append(True)
        return {"content": [{"type": "text", "text": "touched"}]}

    registry = ToolRegistry()
    registry.register_inproc(create_inproc_server("m", [touch]))
    provider = ScriptedProvider([_tool("t1", "mcp__m__touch", "{}"), _text("done")])
    store = MemoryStore()
    sid = (await store.create_session()).session_id
    loop = NativeLoop(
        provider=provider, store=store, model="claude-sonnet-5", session_id=sid,
        registry=registry, permissions=PermissionEngine("on_write"),
    )
    loop.permission_timeout = 0.2
    await loop.submit(UserTurn(content="go"))
    await asyncio.wait_for(loop.wait_turn(), timeout=10)

    events = loop.bus.log(sid)
    assert any(isinstance(e, PermissionRequest) for e in events)
    result = next(e for e in events if isinstance(e, ToolResult))
    assert result.is_error
    assert "timed out" in result.output
    assert not ran
    assert not loop._pending_permissions
    assert isinstance(events[-1], TurnComplete)


async def test_interrupt_ends_a_pending_permission_wait_with_a_denial() -> None:
    """An Interrupt must release a turn parked on a permission prompt: the
    call is denied (never run) instead of waiting out the full timeout, and
    the parked request is dropped so a late answer resolves nothing."""
    ran: list[bool] = []

    @tool("touch", "Touch a marker", {"type": "object", "properties": {}}, risk="write")
    async def touch(args: dict) -> dict:
        ran.append(True)
        return {"content": [{"type": "text", "text": "touched"}]}

    registry = ToolRegistry()
    registry.register_inproc(create_inproc_server("m", [touch]))
    provider = ScriptedProvider([_tool("t1", "mcp__m__touch", "{}"), _text("done")])
    store = MemoryStore()
    sid = (await store.create_session()).session_id
    loop = NativeLoop(
        provider=provider, store=store, model="claude-sonnet-5", session_id=sid,
        registry=registry, permissions=PermissionEngine("on_write"),
    )
    assert loop.permission_timeout is not None and loop.permission_timeout > 60
    holder, got, watcher = await _first_event(loop, sid, PermissionRequest)
    await loop.submit(UserTurn(content="go"))
    await asyncio.wait_for(got.wait(), timeout=5)
    await loop.submit(Interrupt())
    await asyncio.wait_for(loop.wait_turn(), timeout=5)
    await watcher

    events = loop.bus.log(sid)
    result = next(e for e in events if isinstance(e, ToolResult))
    assert result.is_error
    assert "interrupted" in result.output
    assert not ran
    assert not loop._pending_permissions
    assert not any(isinstance(e, TurnComplete) for e in events)


def test_permission_wait_is_bounded_by_default() -> None:
    from fluid.engine import native

    loop = NativeLoop(provider=ScriptedProvider([_text("x")]), store=MemoryStore(), model="m")
    assert loop.permission_timeout == native.PERMISSION_TIMEOUT_S
    assert native.PERMISSION_TIMEOUT_S is not None


async def test_deny_rule_blocks_bash(tmp_path) -> None:
    from fluid.tools.builtins import register_builtins

    marker = tmp_path / "marker.txt"
    registry = ToolRegistry()
    register_builtins(registry)
    provider = ScriptedProvider([
        _tool("t1", "Bash", json.dumps({"command": f"touch {marker}"})),
        _text("blocked"),
    ])
    store = MemoryStore()
    loop = NativeLoop(
        provider=provider, store=store, model="claude-sonnet-5",
        registry=registry, ctx=ToolCtx(cwd=str(tmp_path)),
        permissions=PermissionEngine("never_ask", rules=[Rule(tool="Bash", decision="deny")]),
    )
    await loop.submit(UserTurn(content="run it"))
    await loop.wait_turn()

    result = next(e for e in loop.bus.log(loop.session_id) if isinstance(e, ToolResult))
    assert result.is_error
    assert "permission denied" in result.output
    assert not marker.exists()  # the command never ran


async def test_pre_tool_use_hook_deny_short_circuits() -> None:
    @tool("danger", "Dangerous", {"type": "object", "properties": {}}, risk="write")
    async def danger(args: dict) -> dict:
        return {"content": [{"type": "text", "text": "ran"}]}

    registry = ToolRegistry()
    registry.register_inproc(create_inproc_server("d", [danger]))
    hooks = HookBus()

    async def block(event: str, payload: dict):
        return HookDecision(action="deny", note="not allowed")

    hooks.on(PRE_TOOL_USE, block)
    provider = ScriptedProvider([_tool("t1", "mcp__d__danger", "{}"), _text("ok")])
    store = MemoryStore()
    loop = NativeLoop(
        provider=provider, store=store, model="claude-sonnet-5",
        registry=registry, hooks=hooks, permissions=PermissionEngine("never_ask"),
    )
    await loop.submit(UserTurn(content="go"))
    await loop.wait_turn()
    result = next(e for e in loop.bus.log(loop.session_id) if isinstance(e, ToolResult))
    assert result.is_error
    assert "blocked by hook: not allowed" in result.output


def _two_tools(first: tuple[str, str, str], second: tuple[str, str, str]) -> list[StreamChunk]:
    """One model response that asks for two tool calls."""
    chunks = [StreamChunk("message_start", {"usage": {"input_tokens": 10}})]
    for index, (tuid, name, args_json) in enumerate((first, second)):
        chunks += [
            StreamChunk("block_start", {"index": index, "block_type": "tool_use",
                                        "tool_name": name, "tool_use_id": tuid}),
            StreamChunk("tool_args_delta", {"index": index, "partial_json": args_json}),
            StreamChunk("block_stop", {"index": index}),
        ]
    return chunks + [
        StreamChunk("usage", {"usage": {"output_tokens": 5}, "stop_reason": "tool_use"}),
        StreamChunk("message_stop", {}),
    ]


@pytest.mark.parametrize("event,ran_first", [(PRE_TOOL_USE, False), (POST_TOOL_USE, True)])
async def test_hook_stop_skips_the_rest_of_the_batch(event: str, ran_first: bool) -> None:
    """A hook's ``continue: false`` on one call ends the turn before the next
    call of the same response runs; that call still gets an error result."""
    ran: list[int] = []

    @tool("touch", "Touch", {"type": "object", "properties": {"n": {"type": "integer"}}},
          risk="write")
    async def touch(args: dict) -> dict:
        ran.append(args["n"])
        return {"content": [{"type": "text", "text": "touched"}]}

    registry = ToolRegistry()
    registry.register_inproc(create_inproc_server("m", [touch]))
    hooks = HookBus()

    async def stop_on_first(_event: str, payload: dict):
        if payload.get("tool_use_id") == "t1":
            return HookDecision(stop=True, note="enough for today")
        return None

    hooks.on(event, stop_on_first)
    provider = ScriptedProvider([
        _two_tools(("t1", "mcp__m__touch", '{"n": 1}'), ("t2", "mcp__m__touch", '{"n": 2}')),
        _text("never reached"),
    ])
    store = MemoryStore()
    loop = NativeLoop(
        provider=provider, store=store, model="claude-sonnet-5",
        registry=registry, hooks=hooks, permissions=PermissionEngine("never_ask"),
    )
    await loop.submit(UserTurn(content="go"))
    await loop.wait_turn()

    assert ran == ([1] if ran_first else [])  # the second call never ran
    assert provider.calls == 1
    events = loop.bus.log(loop.session_id)
    results = {e.tool_use_id: e for e in events if isinstance(e, ToolResult)}
    assert set(results) == {"t1", "t2"}
    assert results["t2"].is_error
    assert "a hook stopped the turn" in results["t2"].output
    # The transcript keeps one result per tool use.
    stored = [
        block.tool_use_id
        for node in await store.load_path(loop.session_id)
        for block in node.message.content if isinstance(block, ToolResultBlock)
    ]
    assert stored == ["t1", "t2"]


# ─── per-turn cost reporting ─────────────────────────────────────────────────


def _with_cost(script: list[StreamChunk], cost: float) -> list[StreamChunk]:
    """Copy a script, adding a provider-reported cost to its usage chunk."""
    out: list[StreamChunk] = []
    for chunk in script:
        if chunk.kind == "usage":
            payload = dict(chunk.payload)
            payload["usage"] = {**payload["usage"], "cost_usd": cost}
            out.append(StreamChunk("usage", payload))
        else:
            out.append(chunk)
    return out


class EstimatingProvider(ScriptedProvider):
    """Provider with no reported cost but the optional estimate hook."""

    def estimate_cost(self, model: str, usage: dict) -> float | None:
        return 0.5


async def _run_two_call_turn(
    provider: ScriptedProvider, model: str = "claude-sonnet-5"
) -> TurnComplete:
    registry = ToolRegistry()
    registry.register_inproc(_weather_server())
    loop = NativeLoop(
        provider=provider, store=MemoryStore(), model=model,
        registry=registry, permissions=PermissionEngine("never_ask"),
    )
    await loop.submit(UserTurn(content="weather in Paris?"))
    await loop.wait_turn()
    done = next(e for e in loop.bus.log(loop.session_id) if isinstance(e, TurnComplete))
    assert done.num_model_calls == 2
    return done


async def test_turn_cost_sums_provider_reported_costs() -> None:
    provider = ScriptedProvider([
        _with_cost(_tool("t1", "mcp__wx__get_weather", '{"city": "Paris"}'), 0.002),
        _with_cost(_text("It is sunny in Paris."), 0.003),
    ])
    done = await _run_two_call_turn(provider)
    assert done.cost_usd == pytest.approx(0.005)
    assert "cost_usd" not in done.usage


async def test_turn_cost_falls_back_to_provider_estimate() -> None:
    provider = EstimatingProvider([
        _tool("t1", "mcp__wx__get_weather", '{"city": "Paris"}'),
        _text("It is sunny in Paris."),
    ])
    done = await _run_two_call_turn(provider)
    assert done.cost_usd == pytest.approx(1.0)
    assert "cost_usd" not in done.usage


async def test_turn_cost_is_none_without_cost_or_estimator() -> None:
    """Nothing can price this call: the provider reports no cost, exposes no
    estimator, and the model id is in no pricing table. The cost stays absent
    rather than becoming a guess."""
    provider = ScriptedProvider([
        _tool("t1", "mcp__wx__get_weather", '{"city": "Paris"}'),
        _text("It is sunny in Paris."),
    ])
    done = await _run_two_call_turn(provider, model="mystery-model-1")
    assert done.cost_usd is None


async def test_turn_cost_falls_back_to_the_cross_provider_table() -> None:
    """A provider with no estimator still prices a model fluid knows — the
    Grok/GLM gap that recorded whole sessions as free."""
    provider = ScriptedProvider([
        _tool("t1", "mcp__wx__get_weather", '{"city": "Paris"}'),
        _text("It is sunny in Paris."),
    ])
    done = await _run_two_call_turn(provider, model="claude-sonnet-5")
    # 10 input + 5 output tokens per call at Sonnet 5's $2/$10 per MTok.
    assert done.cost_usd == pytest.approx(2 * (10 * 2.0 + 5 * 10.0) / 1_000_000)


# ─── partial cost on turn-ending Interrupted / ErrorEvent ────────────────────
#
# These turns end without a TurnComplete (they stay open-ended), so the spend
# they already incurred has to ride the terminating event or it is lost.


def _error(message: str, usage: dict) -> list[StreamChunk]:
    """A call that streams some usage and then fails."""
    return [
        StreamChunk("message_start", {"usage": usage}),
        StreamChunk("error", {"message": message, "retriable": False}),
    ]


async def _interrupt_during_dispatch(provider: ScriptedProvider) -> Interrupted:
    """Run a turn whose single model call requests a tool that hangs, then
    interrupt it mid-dispatch, and return the Interrupted event."""
    started = asyncio.Event()

    @tool("hang", "Hang until cancelled", {"type": "object", "properties": {}})
    async def hang(args: dict) -> dict:
        started.set()
        await asyncio.sleep(3600)
        return {"content": [{"type": "text", "text": "never"}]}

    registry = ToolRegistry()
    registry.register_inproc(create_inproc_server("m", [hang]))
    loop = NativeLoop(
        provider=provider, store=MemoryStore(), model="claude-sonnet-5",
        registry=registry, permissions=PermissionEngine("never_ask"),
    )
    await loop.submit(UserTurn(content="go"))
    await asyncio.wait_for(started.wait(), timeout=5)
    await loop.submit(Interrupt())
    await asyncio.wait_for(loop.wait_turn(), timeout=5)

    events = loop.bus.log(loop.session_id)
    assert not any(isinstance(e, TurnComplete) for e in events)  # turn stays open-ended
    assert provider.calls == 1
    return next(e for e in events if isinstance(e, Interrupted))


async def test_interrupted_turn_reports_accumulated_cost() -> None:
    provider = ScriptedProvider([
        _with_cost(_tool("t1", "mcp__m__hang", "{}"), 0.002),
        _text("should never be requested"),
    ])
    ev = await _interrupt_during_dispatch(provider)
    assert ev.cost_usd == pytest.approx(0.002)
    assert "cost_usd" not in ev.usage
    assert ev.usage["input_tokens"] == 10
    assert ev.usage["output_tokens"] == 5


async def test_interrupted_turn_falls_back_to_provider_estimate() -> None:
    provider = EstimatingProvider([
        _tool("t1", "mcp__m__hang", "{}"),
        _text("should never be requested"),
    ])
    ev = await _interrupt_during_dispatch(provider)
    assert ev.cost_usd == pytest.approx(0.5)
    assert "cost_usd" not in ev.usage


_DROP_EVIDENCE = {"chunks_delivered": True, "exception_type": "RemoteProtocolError",
                  "retrying": False}


def _dropped_after_closed_call() -> list[StreamChunk]:
    """Visible text and one tool call whose arguments finished streaming, then
    the peer drops the connection before the response ends."""
    return _text("Partial answer")[:3] + [
        StreamChunk("block_start", {"index": 1, "block_type": "tool_use",
                                    "tool_name": "mcp__test__touch", "tool_use_id": "aborted"}),
        StreamChunk("tool_args_delta", {"index": 1, "partial_json": "{}"}),
        StreamChunk("block_stop", {"index": 1}),
        StreamChunk("error", {
            # A transport exception's raw text must not trigger context retries.
            "message": "RemoteProtocolError: context window incomplete chunked read",
            "retriable": False, "transport_failure": dict(_DROP_EVIDENCE),
        }),
    ]


async def test_finished_tool_call_in_a_dropped_response_is_resent_not_run(monkeypatch):
    """Tools are dispatched only after a response completes, so a call whose
    arguments finished streaming before the drop never ran: the request is
    re-sent, the call is closed as not executed, and nothing of it is stored."""
    import fluid.engine.native as native
    from fluid.events import ProviderRetry
    from fluid.messages import ToolUseBlock
    monkeypatch.setattr(native, "_empty_retry_delay", lambda attempt: 0.0)
    calls: list = []
    provider = ScriptedProvider([
        _tool("executed", "mcp__test__touch", "{}"), _dropped_after_closed_call(),
        _text("Continued safely"),
    ])
    store = MemoryStore()
    loop = NativeLoop(provider=provider, store=store, model="test",
                      registry=_touch_registry(calls),
                      permissions=PermissionEngine("never_ask"))
    try:
        await loop.submit(UserTurn(content="Start"))
        await asyncio.wait_for(loop.wait_turn(), 5)
        events = loop.bus.log(loop.session_id)
        assert provider.calls == 3
        assert calls == [{}]  # the earlier call ran once; the dropped one never
        assert any(isinstance(e, TurnComplete) for e in events)
        assert not any(isinstance(e, ErrorEvent) for e in events)
        [retry] = [e for e in events if isinstance(e, ProviderRetry)]
        assert retry.cause == "connection_dropped" and retry.lowered_effort is None
        [result] = [e for e in events if isinstance(e, ToolResult) and e.tool_use_id == "aborted"]
        assert result.is_error and "not executed" in result.output
        # The retry event comes before the closing result, so a host can tell
        # the call belonged to the dropped attempt.
        assert events.index(retry) < events.index(result)
        assert provider.requests[2].messages == provider.requests[1].messages
        path = await store.load_path(loop.session_id)
        uses = [b.id for n in path for b in n.message.content if isinstance(b, ToolUseBlock)]
        assert uses == ["executed"]
        assert path[-1].message.text() == "Continued safely"
    finally:
        await loop.aclose()


async def test_interrupted_transport_keeps_partial_output_without_replaying_tools(monkeypatch):
    """Every attempt drops: the retries are spent, and the last partial reply
    is kept with its finished call answered as not executed. No tool from any
    dropped response ever runs, and a later resume does not run it either."""
    import fluid.engine.native as native
    from fluid.messages import ToolUseBlock
    monkeypatch.setattr(native, "_empty_retry_delay", lambda attempt: 0.0)
    calls: list = []
    attempts = 1 + native.TRANSPORT_DROP_MAX_RETRIES
    provider = ScriptedProvider([
        _tool("executed", "mcp__test__touch", "{}"),
        *[_dropped_after_closed_call() for _ in range(attempts)],
        _text("Continued safely"),
    ])
    store = MemoryStore()
    loop = NativeLoop(provider=provider, store=store, model="test",
                      registry=_touch_registry(calls),
                      permissions=PermissionEngine("never_ask"))
    try:
        await loop.submit(UserTurn(content="Start"))
        await asyncio.wait_for(loop.wait_turn(), 5)
        assert provider.calls == 1 + attempts
        assert calls == [{}]
        events = loop.bus.log(loop.session_id)
        error = next(e for e in events if isinstance(e, ErrorEvent))
        assert "connection was interrupted" in error.message
        assert "again after 2 automatic retries" in error.message
        assert "RemoteProtocolError" not in error.message
        assert not error.retriable
        assert any(isinstance(e, Usage) and e.raw.get("transport_failure") == _DROP_EVIDENCE
                   for e in events)
        results = [e for e in events if isinstance(e, ToolResult) and e.tool_use_id == "aborted"]
        assert len(results) == attempts
        assert all(r.is_error and "not executed" in r.output for r in results)
        path = await store.load_path(loop.session_id)
        assert any(n.message.text() == "Partial answer" for n in path)
        uses = [b for n in path for b in n.message.content if isinstance(b, ToolUseBlock)]
        assert [b.id for b in uses] == ["executed", "aborted"]
        await loop.submit(UserTurn(content="Continue"))
        await asyncio.wait_for(loop.wait_turn(), 5)
        assert provider.calls == 2 + attempts
        assert calls == [{}]
        assert any(m.text() == "Partial answer" for m in provider.requests[-1].messages)
    finally:
        await loop.aclose()


def _dropped(*, elapsed: float = 30.0, replay_safe: bool | None = None) -> list[StreamChunk]:
    """A reply cut by the peer while a tool call's arguments were streaming."""
    payload = {
        "message": "RemoteProtocolError: incomplete chunked read",
        "retriable": False,
        "transport_failure": {
            "chunks_delivered": True, "exception_type": "RemoteProtocolError",
            "elapsed_seconds": elapsed, "lines_received": 12, "retrying": False,
        },
    }
    if replay_safe is not None:
        payload["replay_safe"] = replay_safe
    return _text("Partial answer")[:3] + [
        StreamChunk("block_start", {"index": 1, "block_type": "tool_use",
                                    "tool_name": "mcp__test__touch", "tool_use_id": "cut"}),
        StreamChunk("tool_args_delta", {"index": 1, "partial_json": '{"unfinished":'}),
        StreamChunk("error", payload),
    ]


def _touch_registry(calls: list) -> ToolRegistry:
    @tool("touch", "Record a side effect", {"type": "object", "properties": {}})
    async def touch(args):
        calls.append(args)
        return {"content": [{"type": "text", "text": "executed once"}]}

    registry = ToolRegistry()
    registry.register_inproc(create_inproc_server("test", [touch]))
    return registry


async def test_dropped_connection_mid_tool_arguments_is_resent(monkeypatch):
    import fluid.engine.native as native
    from fluid.events import ProviderRetry
    from fluid.messages import ToolUseBlock
    monkeypatch.setattr(native, "_empty_retry_delay", lambda attempt: 0.0)
    calls: list = []
    provider = ScriptedProvider([
        _tool("executed", "mcp__test__touch", "{}"), _dropped(), _text("Continued safely"),
    ])
    store = MemoryStore()
    loop = NativeLoop(provider=provider, store=store, model="test",
                      registry=_touch_registry(calls),
                      permissions=PermissionEngine("never_ask"))
    try:
        await loop.submit(UserTurn(content="Start"))
        await asyncio.wait_for(loop.wait_turn(), 5)
        events = loop.bus.log(loop.session_id)
        assert provider.calls == 3
        # The completed tool ran exactly once; the cut call never ran.
        assert calls == [{}]
        assert not any(isinstance(e, ErrorEvent) for e in events)
        assert any(isinstance(e, TurnComplete) for e in events)
        [retry] = [e for e in events if isinstance(e, ProviderRetry)]
        assert retry.cause == "connection_dropped"
        assert (retry.attempt, retry.max_attempts) == (1, 2)
        # The retry re-sent exactly the history the dropped call saw.
        assert provider.requests[2].messages == provider.requests[1].messages
        assert not any(isinstance(e, ToolResult) and e.tool_use_id == "cut" for e in events)
        replayed = [e for e in events if isinstance(e, Usage) and e.raw.get("transport_drop_retry")]
        assert [e.raw["transport_drop_retry"] for e in replayed] == [1]
        path = await store.load_path(loop.session_id)
        # Nothing of the dropped reply was stored; the answer that followed was.
        assert not any(n.message.text() == "Partial answer" for n in path)
        assert path[-1].message.text() == "Continued safely"
        uses = [b.id for n in path for b in n.message.content if isinstance(b, ToolUseBlock)]
        assert uses == ["executed"]
    finally:
        await loop.aclose()


async def test_dropped_connection_gives_up_after_the_retry_budget(monkeypatch):
    import fluid.engine.native as native
    from fluid.events import ProviderRetry
    monkeypatch.setattr(native, "_empty_retry_delay", lambda attempt: 0.0)
    calls: list = []
    provider = ScriptedProvider([_dropped(), _dropped(), _dropped(), _text("never requested")])
    store = MemoryStore()
    loop = NativeLoop(provider=provider, store=store, model="test",
                      registry=_touch_registry(calls),
                      permissions=PermissionEngine("never_ask"))
    try:
        await loop.submit(UserTurn(content="Start"))
        await asyncio.wait_for(loop.wait_turn(), 5)
        events = loop.bus.log(loop.session_id)
        assert provider.calls == 1 + native.TRANSPORT_DROP_MAX_RETRIES
        assert calls == []
        retries = [e for e in events if isinstance(e, ProviderRetry)]
        assert [r.attempt for r in retries] == [1, 2]
        error = next(e for e in events if isinstance(e, ErrorEvent))
        assert "again after 2 automatic retries" in error.message
        assert "No automatic replay" not in error.message
        # The last partial reply is kept for a user-directed continuation.
        path = await store.load_path(loop.session_id)
        assert path[-1].message.text() == "Partial answer"
    finally:
        await loop.aclose()


async def test_long_call_cut_twice_retries_last_with_lower_effort(monkeypatch):
    import fluid.engine.native as native
    from fluid.events import ProviderRetry
    monkeypatch.setattr(native, "_empty_retry_delay", lambda attempt: 0.0)
    provider = ScriptedProvider([
        _dropped(elapsed=901.0), _dropped(elapsed=901.0), _text("fits now"), _text("next turn"),
    ])
    loop = NativeLoop(provider=provider, store=MemoryStore(), model="test", effort="xhigh",
                      registry=_touch_registry([]),
                      permissions=PermissionEngine("never_ask"))
    try:
        await loop.submit(UserTurn(content="Start"))
        await asyncio.wait_for(loop.wait_turn(), 5)
        events = loop.bus.log(loop.session_id)
        assert provider.calls == 3
        # First cut: same effort. Second cut at the cap: one step lower.
        assert [r.effort for r in provider.requests] == ["xhigh", "xhigh", "high"]
        retries = [e for e in events if isinstance(e, ProviderRetry)]
        assert [(r.attempt, r.lowered_effort) for r in retries] == [(1, None), (2, "high")]
        assert "lower effort" in retries[1].reason
        assert not any(isinstance(e, ErrorEvent) for e in events)
        # The lowered effort was for that one call only.
        await loop.submit(UserTurn(content="Again"))
        await asyncio.wait_for(loop.wait_turn(), 5)
        assert provider.requests[-1].effort == "xhigh"
    finally:
        await loop.aclose()


async def test_long_call_cut_twice_gives_up_when_effort_cannot_go_lower(monkeypatch):
    import fluid.engine.native as native
    from fluid.events import ProviderRetry
    monkeypatch.setattr(native, "_empty_retry_delay", lambda attempt: 0.0)
    provider = ScriptedProvider([_dropped(elapsed=901.0), _dropped(elapsed=901.0), _text("x")])
    loop = NativeLoop(provider=provider, store=MemoryStore(), model="test", effort="low",
                      registry=_touch_registry([]),
                      permissions=PermissionEngine("never_ask"))
    try:
        await loop.submit(UserTurn(content="Start"))
        await asyncio.wait_for(loop.wait_turn(), 5)
        events = loop.bus.log(loop.session_id)
        assert provider.calls == 2
        assert [r.attempt for r in events if isinstance(r, ProviderRetry)] == [1]
        assert "again after 1 automatic retry." in next(
            e for e in events if isinstance(e, ErrorEvent)).message
    finally:
        await loop.aclose()


async def test_short_drop_then_long_drop_retries_at_the_same_effort(monkeypatch):
    import fluid.engine.native as native
    monkeypatch.setattr(native, "_empty_retry_delay", lambda attempt: 0.0)
    provider = ScriptedProvider([_dropped(elapsed=30.0), _dropped(elapsed=901.0), _text("x")])
    loop = NativeLoop(provider=provider, store=MemoryStore(), model="test", effort="xhigh",
                      registry=_touch_registry([]),
                      permissions=PermissionEngine("never_ask"))
    try:
        await loop.submit(UserTurn(content="Start"))
        await asyncio.wait_for(loop.wait_turn(), 5)
        assert [r.effort for r in provider.requests] == ["xhigh", "xhigh", "xhigh"]
        assert not any(isinstance(e, ErrorEvent) for e in loop.bus.log(loop.session_id))
    finally:
        await loop.aclose()


async def test_dropped_connection_marked_unsafe_by_the_client_is_not_resent(monkeypatch):
    import fluid.engine.native as native
    from fluid.events import ProviderRetry
    monkeypatch.setattr(native, "_empty_retry_delay", lambda attempt: 0.0)
    provider = ScriptedProvider([_dropped(replay_safe=False), _text("never requested")])
    loop = NativeLoop(provider=provider, store=MemoryStore(), model="test",
                      registry=_touch_registry([]),
                      permissions=PermissionEngine("never_ask"))
    try:
        await loop.submit(UserTurn(content="Start"))
        await asyncio.wait_for(loop.wait_turn(), 5)
        events = loop.bus.log(loop.session_id)
        assert provider.calls == 1
        assert not any(isinstance(e, ProviderRetry) for e in events)
        assert "No automatic replay was attempted" in next(
            e for e in events if isinstance(e, ErrorEvent)).message
    finally:
        await loop.aclose()


async def test_stop_during_the_reconnect_backoff_ends_the_turn(monkeypatch):
    import fluid.engine.native as native
    from fluid.events import ProviderRetry
    monkeypatch.setattr(native, "_empty_retry_delay", lambda attempt: 5.0)
    provider = ScriptedProvider([_dropped(), _text("never requested")])
    loop = NativeLoop(provider=provider, store=MemoryStore(), model="test",
                      registry=_touch_registry([]),
                      permissions=PermissionEngine("never_ask"))
    try:
        await loop.submit(UserTurn(content="Start"))
        for _ in range(200):
            if loop._session is not None and any(
                isinstance(e, ProviderRetry) for e in loop.bus.log(loop.session_id)
            ):
                break
            await asyncio.sleep(0.01)
        await loop.submit(Interrupt())
        await asyncio.wait_for(loop.wait_turn(), 5)
        events = loop.bus.log(loop.session_id)
        assert provider.calls == 1
        assert any(isinstance(e, Interrupted) for e in events)
        assert not any(isinstance(e, ErrorEvent) for e in events)
    finally:
        await loop.aclose()


async def test_provider_error_turn_reports_accumulated_cost() -> None:
    """The costed first call plus the failed call's partial tokens both land on
    the ErrorEvent that ends the turn."""
    registry = ToolRegistry()
    registry.register_inproc(_weather_server())
    provider = ScriptedProvider([
        _with_cost(_tool("t1", "mcp__wx__get_weather", '{"city": "Paris"}'), 0.002),
        _error("upstream exploded", {"input_tokens": 7}),
    ])
    loop = NativeLoop(
        # An unpriced model id, so the only cost in play is the one the
        # provider reported — this test is about accumulation, not pricing.
        provider=provider, store=MemoryStore(), model="mystery-model-1",
        registry=registry, permissions=PermissionEngine("never_ask"),
    )
    await loop.submit(UserTurn(content="weather in Paris?"))
    await asyncio.wait_for(loop.wait_turn(), timeout=5)

    events = loop.bus.log(loop.session_id)
    assert not any(isinstance(e, TurnComplete) for e in events)  # turn stays open-ended
    err = next(e for e in events if isinstance(e, ErrorEvent))
    assert "upstream exploded" in err.message
    assert err.cost_usd == pytest.approx(0.002)
    assert "cost_usd" not in err.usage
    assert err.usage["input_tokens"] == 17  # 10 from the good call + 7 from the failed one
    assert err.usage["output_tokens"] == 5


def test_interrupted_usage_survives_the_durable_codec() -> None:
    from fluid.events.model import event_from_dict, event_to_dict

    ev = Interrupted(
        session_id="s1", turn_id="t1", node_id="n1",
        usage={"input_tokens": 10, "output_tokens": 5}, cost_usd=0.002,
        num_model_calls=3,
    )
    assert event_from_dict(event_to_dict(ev)) == ev


# ─── partial model-call count on turn-ending Interrupted / ErrorEvent ────────
#
# Only TurnComplete used to carry num_model_calls, so a turn the user stopped
# booked zero calls downstream however many it had actually paid for.


async def test_interrupted_turn_reports_partial_model_calls() -> None:
    """Two model calls in, the tool hangs and the user stops the turn: the
    Interrupted event books both calls."""
    started = asyncio.Event()

    @tool("hang", "Hang until cancelled", {"type": "object", "properties": {}})
    async def hang(args: dict) -> dict:
        started.set()
        await asyncio.sleep(3600)
        return {"content": [{"type": "text", "text": "never"}]}

    registry = ToolRegistry()
    registry.register_inproc(_weather_server())
    registry.register_inproc(create_inproc_server("m", [hang]))
    provider = ScriptedProvider([
        _tool("t1", "mcp__wx__get_weather", '{"city": "Paris"}'),
        _tool("t2", "mcp__m__hang", "{}"),
        _text("should never be requested"),
    ])
    loop = NativeLoop(
        provider=provider, store=MemoryStore(), model="claude-sonnet-5",
        registry=registry, permissions=PermissionEngine("never_ask"),
    )
    await loop.submit(UserTurn(content="go"))
    await asyncio.wait_for(started.wait(), timeout=5)
    await loop.submit(Interrupt())
    await asyncio.wait_for(loop.wait_turn(), timeout=5)

    events = loop.bus.log(loop.session_id)
    assert not any(isinstance(e, TurnComplete) for e in events)
    assert provider.calls == 2
    ev = next(e for e in events if isinstance(e, Interrupted))
    assert ev.num_model_calls == 2


async def test_interrupt_during_model_call_reports_partial_model_calls() -> None:
    """The other interrupt path — the stop lands while the model call is still
    streaming, so the call itself comes back marked interrupted."""
    registry = ToolRegistry()
    registry.register_inproc(_weather_server())

    class _StopAfterFirstCall(ScriptedProvider):
        def __init__(self, scripts: list[list[StreamChunk]], loop_ref: dict) -> None:
            super().__init__(scripts)
            self.loop_ref = loop_ref

        async def stream(self, request: ProviderRequest) -> AsyncIterator[StreamChunk]:
            async for chunk in super().stream(request):
                yield chunk
            # Press stop as the call finishes streaming. Setting the engine's
            # flag directly (rather than submitting Interrupt) keeps the timing
            # deterministic: the op queue runs on its own task.
            self.loop_ref["loop"]._interrupted.set()

    ref: dict = {}
    provider = _StopAfterFirstCall(
        [_tool("t1", "mcp__wx__get_weather", '{"city": "Paris"}')], ref
    )
    loop = NativeLoop(
        provider=provider, store=MemoryStore(), model="claude-sonnet-5",
        registry=registry, permissions=PermissionEngine("never_ask"),
    )
    ref["loop"] = loop
    await loop.submit(UserTurn(content="go"))
    await asyncio.wait_for(loop.wait_turn(), timeout=5)

    events = loop.bus.log(loop.session_id)
    assert not any(isinstance(e, TurnComplete) for e in events)
    # The call itself was marked interrupted, so the loop stopped before
    # dispatching the tool it asked for — a different emission point from the
    # interrupt-during-dispatch test above. Reply settlement still answers
    # the announced call, as not completed (#1770).
    [result] = [e for e in events if isinstance(e, ToolResult)]
    assert result.is_error and "the turn was stopped" in result.output
    ev = next(e for e in events if isinstance(e, Interrupted))
    assert ev.num_model_calls == 1


async def test_provider_error_turn_reports_partial_model_calls() -> None:
    """The failed call counts too: one good call plus the one that exploded."""
    registry = ToolRegistry()
    registry.register_inproc(_weather_server())
    provider = ScriptedProvider([
        _tool("t1", "mcp__wx__get_weather", '{"city": "Paris"}'),
        _error("upstream exploded", {"input_tokens": 7}),
    ])
    loop = NativeLoop(
        provider=provider, store=MemoryStore(), model="claude-sonnet-5",
        registry=registry, permissions=PermissionEngine("never_ask"),
    )
    await loop.submit(UserTurn(content="weather in Paris?"))
    await asyncio.wait_for(loop.wait_turn(), timeout=5)

    err = next(
        e for e in loop.bus.log(loop.session_id) if isinstance(e, ErrorEvent)
    )
    assert err.num_model_calls == 2


def test_legacy_terminal_events_without_call_counts_still_parse() -> None:
    """Events persisted before the field existed decode with it unset."""
    from fluid.events.model import event_from_dict

    legacy_interrupt = {
        "_cls": "Interrupted", "session_id": "s1", "node_id": "n1",
        "turn_id": "t1", "seq": 4, "message": "interrupted",
        "usage": {"input_tokens": 10}, "cost_usd": 0.002,
    }
    legacy_error = {
        "_cls": "ErrorEvent", "session_id": "s1", "node_id": "n1",
        "turn_id": "t1", "seq": 5, "message": "boom", "retriable": False,
        "usage": {"input_tokens": 7}, "cost_usd": None,
    }
    assert event_from_dict(legacy_interrupt).num_model_calls is None
    assert event_from_dict(legacy_error).num_model_calls is None


def _cut_off(text: str) -> list[StreamChunk]:
    chunks = _text(text)
    chunks[4] = StreamChunk(
        "usage", {"usage": {"output_tokens": 5}, "stop_reason": "max_tokens"}
    )
    return chunks


async def test_max_tokens_stop_continues_the_turn() -> None:
    provider = ScriptedProvider([_cut_off("half a plan"), _text("...and the rest.")])
    loop = NativeLoop(
        provider=provider, store=MemoryStore(), model="claude-sonnet-5",
        registry=ToolRegistry(), permissions=PermissionEngine("never_ask"),
    )
    await loop.submit(UserTurn(content="go"))
    await loop.wait_turn()

    done = next(e for e in loop.bus.log(loop.session_id) if isinstance(e, TurnComplete))
    assert done.stop_reason == "end_turn"
    assert done.num_model_calls == 2
    # The second call sees the cut-off reply and a continuation nudge after it.
    history = provider.requests[1].messages
    assert history[-1].role == "user"
    assert "cut off" in history[-1].content[0].text
    assert history[-2].role == "assistant"


async def test_max_tokens_continuations_are_bounded() -> None:
    provider = ScriptedProvider([_cut_off("never ends")])
    loop = NativeLoop(
        provider=provider, store=MemoryStore(), model="claude-sonnet-5",
        registry=ToolRegistry(), permissions=PermissionEngine("never_ask"),
        max_continuations_per_turn=2,
    )
    await loop.submit(UserTurn(content="go"))
    await loop.wait_turn()

    done = next(e for e in loop.bus.log(loop.session_id) if isinstance(e, TurnComplete))
    assert done.stop_reason == "max_tokens"
    assert done.num_model_calls == 3


async def test_continuation_nudges_never_let_compaction_digest_the_brief() -> None:
    # Review finding (context #5): the output-limit nudge was a plain user
    # message, so compaction counted each one as a new turn and could digest
    # the still-open request whole once enough cut-off text followed it.
    from fluid.context.compaction import Compactor, is_turn_start

    brief = "Write the report. " + "context " * 1500 + "LATE-CONSTRAINT: never touch prod.yml"
    cut = [_cut_off("part " * 600) for _ in range(6)]
    provider = ScriptedProvider([*cut, _text("done")])
    store = MemoryStore()
    loop = NativeLoop(
        provider=provider, store=store, model="claude-sonnet-5",
        registry=ToolRegistry(), permissions=PermissionEngine("never_ask"),
        max_continuations_per_turn=6,
    )
    await loop.submit(UserTurn(content=brief))
    await loop.wait_turn()

    nodes = await store.load_path(loop.session_id)
    starts = [n for n in nodes if is_turn_start(n)]
    assert len(starts) == 1 and brief in starts[0].message.text()
    assert sum("cut off" in n.message.text() for n in nodes if n.message.role == "user") == 6

    compactor = Compactor(config=CompactionConfig(
        trigger_tokens=2_000, target_ratio=0.3, keep_recent_turns=1,
        trim=TrimConfig(enabled=False),
    ))
    for end in range(2, len(nodes) + 1):
        rendered, _ = compactor.apply(nodes[:end], turn_boundary=False, context_window=8_000)
    assert any(brief in m.text() for m in rendered)
    assert not any(start == starts[0].node_id for start, _ in compactor._digested)

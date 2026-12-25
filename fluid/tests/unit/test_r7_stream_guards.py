"""Round-7 audit fixes: what a turn survives, and what it stops.

Four failures from one audited production day, each of which ended a turn that
should have kept going or kept a turn going that should have ended:

* a transient Postgres blip refusing one ``ToolArgsDelta`` INSERT killed two
  turns and three workers;
* a degenerate generation streamed 60 KB / 224 KB / 423 KB of pure whitespace
  into a tool call's arguments for up to 14 minutes, until the user pressed
  Stop;
* an ``httpx.AsyncClient`` the host had closed made nine wake-driven turns die
  on a non-retriable ``RuntimeError``;
* turns that died carried ``cost_usd: null`` and turns that were interrupted
  carried ``{}``, so $1.40 of real spend in one session was never billed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from fluid.context import compaction as compaction_module
from fluid.context.cache_probe import CacheProbeConfig
from fluid.context.compaction import CompactionConfig, Compactor, SPAN_DIGEST
from fluid.context.trim import TrimConfig
from fluid.engine import native
from fluid.engine.native import (
    NativeLoop,
    ToolArgStreamGuard,
    _describe_engine_failure,
    _is_transient_error,
)
from fluid.events import (
    CacheMissAlert,
    ErrorEvent,
    Interrupt,
    Interrupted,
    ProviderRetry,
    TextDelta,
    ThinkingDelta,
    ToolArgsDelta,
    ToolResult,
    ToolUse,
    TurnComplete,
    Usage,
    UserTurn,
)
from fluid.messages import Message, Text, ToolUseBlock
from fluid.permissions.engine import PermissionEngine
from fluid.providers._retry import RetryPolicy
from fluid.providers._transport import with_deadline
from fluid.providers.base import ProviderCaps, ProviderRequest, StreamChunk
from fluid.providers.openai_responses.client import OpenAIResponsesClient
from fluid.store.base import MemoryStore, SessionNode
from fluid.tools.registry import ToolCtx, ToolOutcome, ToolRegistry, ToolSpec
from tests.unit.test_arg_elision import _node
from tests.unit.test_m6_seam_wiring import ScriptedProvider as _Scripted

MODEL = "claude-sonnet-5"  # priced by the shared table, so cost is assertable


# ─── scaffolding ─────────────────────────────────────────────────────────────


def _text_call(text: str = "done") -> list[StreamChunk]:
    return [
        StreamChunk("message_start", {"usage": {"input_tokens": 1200}}),
        StreamChunk("block_start", {"index": 0, "block_type": "text"}),
        StreamChunk("text_delta", {"index": 0, "text": text}),
        StreamChunk("block_stop", {"index": 0}),
        StreamChunk(
            "usage",
            {
                "usage": {"input_tokens": 1200, "output_tokens": 40},
                "stop_reason": "end_turn",
            },
        ),
        StreamChunk("message_stop", {}),
    ]


def _tool_call(fragments: list[str], *, name: str = "Write") -> list[StreamChunk]:
    return [
        StreamChunk("message_start", {"usage": {"input_tokens": 1200}}),
        StreamChunk(
            "block_start",
            {
                "index": 0, "block_type": "tool_use",
                "tool_name": name, "tool_use_id": "call_1",
            },
        ),
        *[
            StreamChunk("tool_args_delta", {"index": 0, "partial_json": part})
            for part in fragments
        ],
        StreamChunk("block_stop", {"index": 0}),
        StreamChunk(
            "usage",
            {
                "usage": {"input_tokens": 1200, "output_tokens": 90},
                "stop_reason": "tool_use",
            },
        ),
        StreamChunk("message_stop", {}),
    ]


def _runaway_call(*, closed: bool = True, pad: int = 12_000) -> list[StreamChunk]:
    """A valid payload, then nothing but whitespace, forever.

    ``closed=False`` reproduces session a702a9f8, whose object never got its
    closing brace — the guard has to fire on that too.
    """
    body = '{"file_path":"/a.txt","content":"hello"}' if closed else '{"file_path":"/a.txt'
    return _tool_call([body, *[" " * 500 for _ in range(pad // 500)]])


def _write_registry() -> ToolRegistry:
    async def _wrote(input: dict, _ctx: ToolCtx) -> ToolOutcome:
        return ToolOutcome(text=f"wrote {len(input.get('content', ''))} bytes")

    registry = ToolRegistry()
    registry.register_builtin(
        ToolSpec(
            name="Write", description="Write a file.",
            input_schema={"type": "object", "properties": {}}, source="builtin",
        ),
        _wrote,
    )
    return registry


class _RefusingStore(MemoryStore):
    """A store that refuses to persist events of the given classes."""

    def __init__(self, *refuse: type, error: type[Exception] = RuntimeError) -> None:
        super().__init__()
        self._refuse = refuse
        self._error = error
        self.refused = 0

    async def append_event(self, session_id: str, event: Any) -> None:
        if isinstance(event, self._refuse):
            self.refused += 1
            raise self._error("connection to server failed: Address already in use")
        await super().append_event(session_id, event)


class _OperationalError(Exception):
    """Stands in for psycopg2/sqlite3 ``OperationalError`` (matched by name)."""


async def _run(loop: NativeLoop, prompt: str = "go") -> list[Any]:
    await loop.submit(UserTurn(content=prompt))
    await asyncio.wait_for(loop.wait_turn(), timeout=10)
    return loop.bus.log(loop.session_id)


# ─── a store failure must not kill a turn ────────────────────────────────────


async def test_a_refused_delta_insert_lets_the_turn_finish() -> None:
    """One throwaway ToolArgsDelta row is not worth a turn: it is fully
    reconstructible from the assistant message the turn goes on to store."""
    store = _RefusingStore(ToolArgsDelta, TextDelta, ThinkingDelta)
    provider = _Scripted([
        _tool_call(['{"file_path":"/a.txt","content":"hi"}']),
        _text_call(),
    ])
    loop = NativeLoop(
        provider=provider, store=store, model=MODEL,
        registry=_write_registry(), permissions=PermissionEngine("never_ask"),
    )
    try:
        events = await _run(loop)
    finally:
        await loop.aclose()

    assert store.refused > 0
    assert loop.dropped_delta_events == store.refused
    assert not [e for e in events if isinstance(e, ErrorEvent)]
    done = next(e for e in events if isinstance(e, TurnComplete))
    assert done.stop_reason == "end_turn"
    # The tool still ran, and the deltas still reached live clients.
    result = next(e for e in events if isinstance(e, ToolResult))
    assert not result.is_error
    assert [e for e in events if isinstance(e, ToolArgsDelta)]


async def test_a_refused_load_bearing_insert_still_ends_the_turn() -> None:
    """Losing a ToolUse row really does corrupt the record, so it surfaces."""
    store = _RefusingStore(ToolUse)
    provider = _Scripted([_tool_call(['{"file_path":"/a.txt","content":"hi"}'])])
    loop = NativeLoop(
        provider=provider, store=store, model=MODEL,
        registry=_write_registry(), permissions=PermissionEngine("never_ask"),
    )
    try:
        events = await _run(loop)
    finally:
        await loop.aclose()

    error = next(e for e in events if isinstance(e, ErrorEvent))
    assert not any(isinstance(e, TurnComplete) for e in events)
    assert loop.dropped_delta_events == 0
    assert "RuntimeError" in error.message


async def test_a_driver_error_ends_the_turn_as_retriable_and_billed() -> None:
    """The catch-all used to ship ``repr(exc)`` with ``retriable`` at its False
    default and no usage, so a transient DB blip read as a permanent failure
    that cost nothing."""
    store = _RefusingStore(Usage, error=_OperationalError)
    provider = _Scripted([_text_call()])
    loop = NativeLoop(provider=provider, store=store, model=MODEL)
    try:
        events = await _run(loop)
    finally:
        await loop.aclose()

    error = next(e for e in events if isinstance(e, ErrorEvent))
    assert error.retriable is True
    assert "transient" in error.message and "resume" in error.message.lower()
    assert not error.message.startswith("_OperationalError(")
    # The call that completed before the store gave out is still billed.
    assert error.num_model_calls == 1
    assert error.usage["input_tokens"] == 1200
    assert error.cost_usd is not None and error.cost_usd > 0


@pytest.mark.parametrize(
    "exc",
    [
        OSError(10048, "Address already in use"),
        ConnectionResetError(),
        TimeoutError(),
        _OperationalError("connection closed"),
    ],
)
def test_transport_and_driver_failures_are_classified_transient(exc) -> None:
    assert _is_transient_error(exc)


def test_a_bug_in_a_handler_is_not_classified_transient() -> None:
    assert not _is_transient_error(KeyError("tool_use_id"))
    described = _describe_engine_failure(KeyError("x"), transient=False)
    assert "unexpected harness error" in described


def test_a_wrapped_socket_error_is_still_transient() -> None:
    try:
        try:
            raise OSError(10055, "No buffer space available")
        except OSError as cause:
            raise _OperationalError("could not connect") from cause
    except _OperationalError as exc:
        assert _is_transient_error(exc)


# ─── runaway tool-argument streams ───────────────────────────────────────────


async def _run_with_done_item(
    fragments: list[str], done_item: dict,
) -> tuple[list[dict], list[Any]]:
    """Stream a Write call from ``fragments`` and close it with ``done_item``;
    return what the tool was called with and the run's events."""
    script = _tool_call(fragments)
    stop = next(i for i, c in enumerate(script) if c.kind == "block_stop")
    script[stop] = StreamChunk("block_stop", {"index": 0, "block": {
        "type": "function_call", "call_id": "call_1", "name": "Write", **done_item,
    }})
    seen: list[dict] = []

    async def _wrote(input: dict, _ctx: ToolCtx) -> ToolOutcome:
        seen.append(input)
        return ToolOutcome(text="ok")

    registry = ToolRegistry()
    registry.register_builtin(
        ToolSpec(name="Write", description="Write a file.",
                 input_schema={"type": "object", "properties": {}}, source="builtin"),
        _wrote,
    )
    loop = NativeLoop(
        provider=_Scripted([script, _text_call()]), store=MemoryStore(), model=MODEL,
        registry=registry, permissions=PermissionEngine("never_ask"),
    )
    try:
        events = await _run(loop)
    finally:
        await loop.aclose()
    return seen, events


async def test_the_done_items_final_arguments_are_what_runs() -> None:
    """Responses closes a function call with the authoritative arguments.
    When the streamed deltas disagree (a fragment lost on the way), the
    final arguments are dispatched, not the deltas' concatenation."""
    final = '{"file_path":"/a.txt","content":"hello world"}'
    seen, events = await _run_with_done_item(
        ['{"file_path":"/a.txt","content":"hel'], {"arguments": final})

    assert seen == [{"file_path": "/a.txt", "content": "hello world"}]
    use = next(e for e in events if isinstance(e, ToolUse))
    assert use.input == {"file_path": "/a.txt", "content": "hello world"}


async def test_a_done_item_without_arguments_falls_back_to_the_deltas() -> None:
    """Only a done item that lacks the field entirely leaves the streamed
    arguments in charge."""
    seen, _events = await _run_with_done_item(
        ['{"file_path":"/a.txt",', '"content":"streamed"}'], {})

    assert seen == [{"file_path": "/a.txt", "content": "streamed"}]


async def test_a_whitespace_runaway_is_abandoned_and_the_call_retried() -> None:
    provider = _Scripted([_runaway_call(), _text_call("recovered")])
    loop = NativeLoop(
        provider=provider, store=MemoryStore(), model=MODEL,
        registry=_write_registry(), permissions=PermissionEngine("never_ask"),
        tool_arg_guard=ToolArgStreamGuard(stall_bytes=4_000, stall_seconds=None),
    )
    try:
        events = await _run(loop)
    finally:
        await loop.aclose()

    retry = next(e for e in events if isinstance(e, ProviderRetry))
    assert "runaway tool-argument stream" in retry.reason
    assert provider.calls == 2
    # Nothing was dispatched, and no ToolUse was left without a ToolResult.
    assert not [e for e in events if isinstance(e, ToolUse)]
    done = next(e for e in events if isinstance(e, TurnComplete))
    assert done.stop_reason == "end_turn"
    # The abandoned call was billed rather than recorded as free.
    aborted = next(
        e for e in events
        if isinstance(e, Usage) and e.raw.get("tool_arg_stream_aborted")
    )
    assert aborted.output_tokens > 0
    assert "whitespace" in aborted.raw["tool_arg_stream_aborted"]
    assert aborted.raw["partial_usage_reason"] == "argument_guard"


async def test_an_unclosed_object_padded_with_whitespace_also_trips() -> None:
    """Session a702a9f8 closed its string and then padded forever without ever
    emitting the closing brace, so "the JSON is complete" cannot be the test."""
    provider = _Scripted([_runaway_call(closed=False), _text_call("recovered")])
    loop = NativeLoop(
        provider=provider, store=MemoryStore(), model=MODEL,
        registry=_write_registry(), permissions=PermissionEngine("never_ask"),
        tool_arg_guard=ToolArgStreamGuard(stall_bytes=4_000, stall_seconds=None),
    )
    try:
        events = await _run(loop)
    finally:
        await loop.aclose()

    assert [e for e in events if isinstance(e, ProviderRetry)]
    assert provider.calls == 2


async def test_a_second_runaway_becomes_a_tool_error_the_model_can_act_on() -> None:
    provider = _Scripted([_runaway_call(), _runaway_call(), _text_call("gave up")])
    loop = NativeLoop(
        provider=provider, store=MemoryStore(), model=MODEL,
        registry=_write_registry(), permissions=PermissionEngine("never_ask"),
        tool_arg_guard=ToolArgStreamGuard(stall_bytes=4_000, stall_seconds=None),
    )
    try:
        events = await _run(loop)
    finally:
        await loop.aclose()

    uses = [e for e in events if isinstance(e, ToolUse)]
    results = [e for e in events if isinstance(e, ToolResult)]
    assert len(uses) == len(results) == 1  # every use answered
    assert uses[0].input == {}
    assert results[0].is_error
    assert "was not run" in results[0].output
    assert "reissue the call" in results[0].output
    assert "wrote" not in results[0].output  # the handler never ran
    assert provider.calls == 3
    assert next(e for e in events if isinstance(e, TurnComplete))


async def test_the_total_byte_cap_stops_arguments_that_never_end() -> None:
    """Content that keeps coming is the other runaway shape: no whitespace run
    to watch, just a payload that cannot plausibly still be honest."""
    fragments = ['{"file_path":"/a.txt","content":"'] + ["abcd" * 64] * 40
    provider = _Scripted([_tool_call(fragments), _text_call("recovered")])
    loop = NativeLoop(
        provider=provider, store=MemoryStore(), model=MODEL,
        registry=_write_registry(), permissions=PermissionEngine("never_ask"),
        tool_arg_guard=ToolArgStreamGuard(max_bytes=2_000),
    )
    try:
        events = await _run(loop)
    finally:
        await loop.aclose()

    retry = next(e for e in events if isinstance(e, ProviderRetry))
    assert "runaway" in retry.reason
    aborted = next(
        e for e in events
        if isinstance(e, Usage) and e.raw.get("tool_arg_stream_aborted")
    )
    assert "2000 bytes" in aborted.raw["tool_arg_stream_aborted"]


class _RunawayThenCheck:
    """An endless runaway first, then a call that records whether the first
    stream (standing in for its HTTP response) had been closed by then."""

    name = "anthropic"
    caps = ProviderCaps()

    def __init__(self) -> None:
        self.calls = 0
        self.first_closed = False
        self.closed_before_retry: bool | None = None

    async def stream(self, request: ProviderRequest) -> AsyncIterator[StreamChunk]:
        self.calls += 1
        if self.calls > 1:
            self.closed_before_retry = self.first_closed
            for chunk in _text_call("recovered"):
                yield chunk
            return
        try:
            for chunk in _tool_call(['{"file_path":"/a.txt","content":"'])[:3]:
                yield chunk
            while True:
                yield StreamChunk("tool_args_delta", {"index": 0, "partial_json": "x" * 500})
        finally:
            # Closing an HTTP response awaits the transport.
            await asyncio.sleep(0.05)
            self.first_closed = True


async def test_an_abandoned_stream_is_closed_before_the_retry_starts() -> None:
    """native.md Low: breaking out of the provider stream left its closing
    to the event loop's async-generator finalizer (or garbage collection), so
    the retry could open a second HTTP stream before the first had closed."""
    provider = _RunawayThenCheck()
    loop = NativeLoop(
        provider=provider, store=MemoryStore(), model=MODEL,
        registry=_write_registry(), permissions=PermissionEngine("never_ask"),
        tool_arg_guard=ToolArgStreamGuard(max_bytes=2_000),
    )
    try:
        events = await _run(loop)
    finally:
        await loop.aclose()

    assert [e for e in events if isinstance(e, ProviderRetry)]
    assert provider.calls == 2
    assert provider.closed_before_retry is True


async def test_the_shipped_defaults_catch_the_audited_shape() -> None:
    """bb10c865 streamed ~10.9 KB of tabs and spaces after a complete call and
    ran for 224 s; the default 8 KB whitespace budget ends it."""
    provider = _Scripted([_runaway_call(pad=11_000), _text_call("recovered")])
    loop = NativeLoop(
        provider=provider, store=MemoryStore(), model=MODEL,
        registry=_write_registry(), permissions=PermissionEngine("never_ask"),
    )
    try:
        events = await _run(loop)
    finally:
        await loop.aclose()

    assert loop.tool_arg_guard == ToolArgStreamGuard(
        max_bytes=256 * 1024, stall_bytes=8 * 1024, stall_seconds=20.0
    )
    assert [e for e in events if isinstance(e, ProviderRetry)]
    assert provider.calls == 2


async def test_an_ordinary_call_with_indentation_is_left_alone() -> None:
    """The guard has to be invisible to honest calls: a code payload streams
    plenty of whitespace-only fragments, just never thousands in a row."""
    fragments = ['{"file_path":"/a.py","content":"def f():']
    for i in range(60):
        fragments.extend(["\\n    ", f"line{i}()"])
    fragments.append('"}')
    provider = _Scripted([_tool_call(fragments), _text_call()])
    loop = NativeLoop(
        provider=provider, store=MemoryStore(), model=MODEL,
        registry=_write_registry(), permissions=PermissionEngine("never_ask"),
    )
    try:
        events = await _run(loop)
    finally:
        await loop.aclose()

    assert not [e for e in events if isinstance(e, ProviderRetry)]
    result = next(e for e in events if isinstance(e, ToolResult))
    assert not result.is_error


# ─── arguments that repeat one pattern ───────────────────────────────────────

LOOP_UNIT = "0 0   0 . 0 "


def _split(text: str, size: int = 2) -> list[str]:
    """Token-sized fragments, some of them blank, as the provider sends them."""
    return [text[i:i + size] for i in range(0, len(text), size)]


def _looping_call(units: list[str]) -> list[StreamChunk]:
    return _tool_call(['{"code":"x = ', *_split("".join(units))], name="run_python")


class _Counting(_Scripted):
    """Counts the argument characters the engine read off the stream."""

    read = 0

    async def stream(self, request: ProviderRequest) -> AsyncIterator[StreamChunk]:
        async for chunk in super().stream(request):
            if chunk.kind == "tool_args_delta":
                self.read += len(chunk.payload["partial_json"])
            yield chunk


async def _run_scripts(
    *scripts: list[StreamChunk], guard: ToolArgStreamGuard | None = None,
    store: MemoryStore | None = None,
) -> tuple[_Counting, list[Any]]:
    provider = _Counting(list(scripts))
    loop = NativeLoop(
        provider=provider, store=store or MemoryStore(), model=MODEL,
        registry=_write_registry(), permissions=PermissionEngine("never_ask"),
        tool_arg_guard=guard,
    )
    try:
        return provider, await _run(loop)
    finally:
        await loop.aclose()


@pytest.mark.parametrize(
    "units",
    [
        # The production loop: 77 KB of one 12-character unit.
        [LOOP_UNIT] * 6_400,
        # The same loop with a slightly different unit every 20th time.
        [LOOP_UNIT if i % 20 else "0 0  0 . 0 " for i in range(6_400)],
    ],
    ids=["exact", "drifting"],
)
async def test_a_repeating_unit_is_abandoned_and_the_call_retried(units, caplog) -> None:
    """Every blank run is short, so the whitespace limits never see this: the
    model repeats one unit until the provider cuts the connection."""
    provider, events = await _run_scripts(_looping_call(units), _text_call("recovered"))

    assert [e for e in events if isinstance(e, ProviderRetry)]
    assert provider.calls == 2
    assert next(e for e in events if isinstance(e, TurnComplete)).stop_reason == "end_turn"
    assert provider.read < 11_000  # stopped early, not at the end
    aborted = next(
        e for e in events
        if isinstance(e, Usage) and e.raw.get("tool_arg_stream_aborted")
    )
    assert aborted.output_tokens > 0
    # The cause is named as it is, to the model and in the log.
    explained = aborted.raw["tool_arg_stream_aborted"]
    assert "repeating pattern" in explained
    assert "whitespace" not in explained and "padding" not in explained
    assert "repeating pattern" in caplog.text


async def test_a_second_repeating_call_is_explained_to_the_model() -> None:
    loop_call = _looping_call([LOOP_UNIT] * 2_000)
    provider, events = await _run_scripts(loop_call, loop_call, _text_call("gave up"))

    assert provider.calls == 3
    [result] = [e for e in events if isinstance(e, ToolResult)]
    assert result.is_error and "was not run" in result.output
    assert "repeating pattern" in result.output and "padding" not in result.output


async def test_thinking_before_an_abandoned_call_is_not_shown_as_the_answer() -> None:
    """A reply that is all thinking has its thinking promoted to the answer. An
    abandoned call is no such reply, on the retried attempt or the last one."""
    thought = "private reasoning"
    call = [
        StreamChunk("message_start", {"usage": {"input_tokens": 1200}}),
        StreamChunk("block_start", {"index": 5, "block_type": "thinking"}),
        StreamChunk("thinking_delta", {"index": 5, "text": thought}),
        StreamChunk("block_stop", {"index": 5}),
        *_tool_call(['{"code":"x = ', *[LOOP_UNIT * 50] * 40], name="run_python")[1:],
    ]
    store = MemoryStore()
    provider, events = await _run_scripts(call, call, _text_call("gave up"), store=store)

    assert provider.calls == 3
    assert [e.text for e in events if isinstance(e, ThinkingDelta)] == [thought] * 2
    assert "".join(e.text for e in events if isinstance(e, TextDelta)) == "gave up"
    path = await store.load_path(events[0].session_id)
    assert not [n for n in path if thought in n.message.text()]


@pytest.mark.parametrize("padding", [LOOP_UNIT * 2_000, " " * 24_000], ids=["loop", "blank"])
async def test_an_unfinished_sibling_of_an_abandoned_call_is_not_stored(padding: str) -> None:
    """Two calls stream together and the second runs away. The first never
    finished, so it never ran: stored without a result, it would come back to
    the model as a call whose result was lost."""
    call = [
        *_tool_call(['{"file_path":"/first.txt","content":"hel'])[:3],
        StreamChunk("block_start", {
            "index": 1, "block_type": "tool_use",
            "tool_name": "Write", "tool_use_id": "call_2",
        }),
        *[
            StreamChunk("tool_args_delta", {"index": 1, "partial_json": part})
            for part in ['{"file_path":"/second.txt"', *_split(padding, 25)]
        ],
    ]
    store = MemoryStore()
    provider, events = await _run_scripts(call, call, _text_call("gave up"), store=store)

    assert provider.calls == 3
    [result] = [e for e in events if isinstance(e, ToolResult)]
    assert result.tool_use_id == "call_2" and result.is_error
    path = await store.load_path(events[0].session_id)
    stored = [b.id for n in path for b in n.message.content if isinstance(b, ToolUseBlock)]
    assert stored == ["call_2"]


async def test_a_guard_switched_off_lets_a_repeating_unit_through() -> None:
    off = ToolArgStreamGuard(max_bytes=None, stall_bytes=None, stall_seconds=None)
    provider, events = await _run_scripts(
        _looping_call([LOOP_UNIT] * 2_000), _text_call(), guard=off)

    assert not [e for e in events if isinstance(e, ProviderRetry)]
    assert provider.read > 24_000


@pytest.mark.parametrize(
    "content",
    [
        "\n".join(f"| {i:04d} | pending | pending | pending | pending |" for i in range(1_500)),
        json.dumps([
            {"id": i, "enabled": True, "tags": [], "name": f"row-{i}"} for i in range(1_200)
        ]),
        "\n".join(
            f'    "node_modules/pkg-{i}": {{\n      "version": "1.0.{i % 9}",\n'
            f'      "integrity": "sha512-{hashlib.sha256(str(i).encode()).hexdigest()}",\n'
            '      "license": "MIT"\n    },'
            for i in range(400)
        ),
        "\n".join(
            "[" + ", ".join("1" if (r * 7 + c * 13) % 41 == 0 else "0" for c in range(64)) + "],"
            for r in range(200)
        ),
    ],
    ids=["table", "json-list", "lockfile", "sparse-grid"],
)
async def test_a_large_repetitive_write_is_left_alone(content: str) -> None:
    args = json.dumps({"file_path": "/a.txt", "content": content})
    assert len(args) > 30_000
    _provider, events = await _run_scripts(_tool_call(_split(args, 40)), _text_call())

    assert not [e for e in events if isinstance(e, ProviderRetry)]
    [result] = [e for e in events if isinstance(e, ToolResult)]
    assert not result.is_error
    assert result.output == f"wrote {len(content)} bytes"


async def test_a_repetitive_call_that_is_already_complete_is_run() -> None:
    """Some providers send a call's arguments whole. Nothing is running away
    once the object is complete, however repetitive its content."""
    content = LOOP_UNIT * 2_000
    provider, events = await _run_scripts(
        _tool_call([json.dumps({"file_path": "/a.txt", "content": content})]), _text_call())

    assert provider.calls == 2
    [result] = [e for e in events if isinstance(e, ToolResult)]
    assert result.output == f"wrote {len(content)} bytes" and not result.is_error


# Nested deeper than the JSON decoder can follow: it raises RecursionError, not
# a decode error.
_BRACKETS = '{"items":' + "[" * 32_768


async def test_a_loop_of_opening_brackets_is_abandoned_retried_and_booked() -> None:
    provider, events = await _run_scripts(
        _tool_call([_BRACKETS])[:-3], _text_call("recovered"))

    assert [e for e in events if isinstance(e, ProviderRetry)]
    assert provider.calls == 2
    assert next(e for e in events if isinstance(e, TurnComplete)).stop_reason == "end_turn"
    [aborted] = [
        e for e in events
        if isinstance(e, Usage) and e.raw.get("tool_arg_stream_aborted")
    ]
    assert "repeating pattern" in aborted.raw["tool_arg_stream_aborted"]
    assert aborted.output_tokens > 8_000 and aborted.raw["output_tokens_estimated"] is True


async def test_a_finished_call_too_deep_to_decode_is_a_tool_error() -> None:
    off = ToolArgStreamGuard(max_bytes=None, stall_bytes=None, stall_seconds=None)
    provider, events = await _run_scripts(
        _tool_call([_BRACKETS]), _text_call("recovered"), guard=off)

    assert provider.calls == 2
    [result] = [e for e in events if isinstance(e, ToolResult)]
    assert result.is_error and "not valid JSON" in result.output
    assert next(e for e in events if isinstance(e, TurnComplete)).stop_reason == "end_turn"


async def test_repetition_in_text_and_thinking_is_never_cut() -> None:
    """The guard reads tool arguments only: an answer or a train of thought is
    the model's own, however long or repetitive."""
    body = LOOP_UNIT * 3_000
    script = [
        StreamChunk("message_start", {"usage": {"input_tokens": 1200}}),
        StreamChunk("block_start", {"index": 0, "block_type": "thinking"}),
        *[StreamChunk("thinking_delta", {"index": 0, "text": part}) for part in _split(body, 40)],
        StreamChunk("block_stop", {"index": 0}),
        StreamChunk("block_start", {"index": 1, "block_type": "text"}),
        *[StreamChunk("text_delta", {"index": 1, "text": part}) for part in _split(body, 40)],
        StreamChunk("block_stop", {"index": 1}),
        *_text_call()[-2:],
    ]
    provider, events = await _run_scripts(script)

    assert provider.calls == 1
    assert not [e for e in events if isinstance(e, ProviderRetry)]
    assert "".join(e.text for e in events if isinstance(e, TextDelta)) == body
    assert "".join(e.text for e in events if isinstance(e, ThinkingDelta)) == body


# ─── an abandoned call still costs money ─────────────────────────────────────


_DROPPED = {
    "message": "RemoteProtocolError: incomplete chunked read", "retriable": False,
    "transport_failure": {"chunks_delivered": True, "elapsed_seconds": 898.0},
}
_CUT_SHORT = {
    "message": "stream ended before the provider sent a terminal usage chunk",
    "retriable": False,
}


def _failing_call(error: dict[str, Any]) -> list[StreamChunk]:
    """Arguments still streaming, and no usage reported, when the call fails."""
    return [
        StreamChunk("message_start", {"usage": {}}),
        *_tool_call(_split('{"content":"' + " ".join(map(str, range(2_500))), 50))[1:-3],
        StreamChunk("error", error),
    ]


@pytest.mark.parametrize("error", [_DROPPED, _CUT_SHORT], ids=["dropped", "cut-short"])
async def test_a_dropped_call_is_booked_once_as_an_estimate(error, monkeypatch) -> None:
    """The provider charges for what it generated before the connection went,
    but its usage report never arrives, so the call used to be booked at 0."""
    monkeypatch.setattr(native, "_empty_retry_delay", lambda attempt: 0.0)
    provider, events = await _run_scripts(_failing_call(error), _text_call("recovered"))

    assert provider.calls == 2
    dropped, answered = [e for e in events if isinstance(e, Usage)]
    assert dropped.output_tokens > 2_000 and dropped.input_tokens > 0
    assert dropped.raw["output_tokens_estimated"] is True
    assert dropped.raw["input_tokens_estimated"] is True
    assert dropped.raw["partial_usage_reason"] == "dropped_stream"
    assert (dropped.raw["model_call_index"], answered.raw["model_call_index"]) == (1, 2)
    # The retry is booked at what the provider reported, unflagged.
    assert (answered.input_tokens, answered.output_tokens) == (1200, 40)
    assert "output_tokens_estimated" not in answered.raw
    # Neither lost nor counted twice in the turn's total.
    done = next(e for e in events if isinstance(e, TurnComplete))
    assert done.usage["output_tokens"] == dropped.output_tokens + 40
    assert done.usage["input_tokens"] == dropped.input_tokens + 1200


@pytest.mark.parametrize(
    ("opening", "final", "booked", "estimated"),
    [
        (1, None, None, True),         # only message_start's opening count
        (9_000, None, 9_000, True),    # never below a count already seen
        (1, 3_210, 3_210, False),      # the report came, then the drop
    ],
    ids=["opening-only", "opening-above-estimate", "final-report"],
)
async def test_an_opening_output_count_is_not_the_bill(
    opening, final, booked, estimated, monkeypatch,
) -> None:
    """Anthropic opens a stream with the measured prompt and a token or so of
    output. Only a later usage report says what the output came to."""
    monkeypatch.setattr(native, "_empty_retry_delay", lambda attempt: 0.0)
    call = _failing_call(_DROPPED)
    call[0] = StreamChunk("message_start", {
        "usage": {"input_tokens": 1200, "output_tokens": opening}})
    if final is not None:
        call.insert(-1, StreamChunk("usage", {
            "usage": {"output_tokens": final}, "stop_reason": "tool_use"}))
    _provider, events = await _run_scripts(call, _text_call("recovered"))

    dropped = next(e for e in events if isinstance(e, Usage))
    assert dropped.input_tokens == 1200 and "input_tokens_estimated" not in dropped.raw
    if booked is None:
        assert dropped.output_tokens > 2_000
    else:
        assert dropped.output_tokens == booked
    assert dropped.raw.get("output_tokens_estimated", False) is estimated


async def test_a_call_that_never_recovers_books_every_attempt_once(monkeypatch) -> None:
    monkeypatch.setattr(native, "_empty_retry_delay", lambda attempt: 0.0)
    provider, events = await _run_scripts(*[_failing_call(_CUT_SHORT)] * 4)

    assert provider.calls == 4
    booked = [e.output_tokens for e in events if isinstance(e, Usage)]
    assert len(booked) == 4 and all(booked)
    error = next(e for e in events if isinstance(e, ErrorEvent))
    assert error.usage["output_tokens"] == sum(booked)


async def test_an_estimated_prompt_is_not_read_as_a_cache_miss(monkeypatch) -> None:
    """An estimate has no cache split. Reading its zero cached tokens as a miss
    would raise an alert about the provider's cache for a dropped connection."""
    monkeypatch.setattr(native, "_empty_retry_delay", lambda attempt: 0.0)
    provider = _Scripted([_failing_call(_DROPPED), _failing_call(_DROPPED), _text_call()])
    loop = NativeLoop(
        provider=provider, store=MemoryStore(), model=MODEL,
        registry=_write_registry(), permissions=PermissionEngine("never_ask"),
        cache_probe=CacheProbeConfig(min_input_tokens=100),
    )
    try:
        events = await _run(loop, "long prompt " * 700)
    finally:
        await loop.aclose()

    dropped = [e for e in events if isinstance(e, Usage) and e.raw.get("transport_failure")]
    assert len(dropped) == 2 and all(e.input_tokens > 2_000 for e in dropped)
    assert not [e for e in dropped if "cache_miss" in e.raw]
    assert not [e for e in events if isinstance(e, CacheMissAlert)]


async def test_a_resumed_session_does_not_measure_its_window_from_an_estimate(
    monkeypatch,
) -> None:
    monkeypatch.setattr(native, "_empty_retry_delay", lambda attempt: 0.0)
    store = MemoryStore()
    first = NativeLoop(
        provider=_Scripted([_failing_call(_DROPPED)] * 3), store=store, model=MODEL,
        registry=_write_registry(), permissions=PermissionEngine("never_ask"),
    )
    try:
        events = await _run(first)
        sid = first.session_id
    finally:
        await first.aclose()
    assert [e for e in events if isinstance(e, Usage) and e.input_tokens]

    resumed = NativeLoop(provider=_Scripted([]), store=store, model=MODEL, session_id=sid)
    try:
        nodes = await store.load_path(sid)
        assert await resumed._rehydrate_last_call_usage(sid, nodes) is None
        assert not getattr(resumed, "_p_cold_seed", {})
    finally:
        await resumed.aclose()


class _Hanging:
    """Streams a little, then stops answering — the shape a Stop press meets."""

    name = "anthropic"
    caps = ProviderCaps()

    def __init__(self) -> None:
        self.streaming = asyncio.Event()

    async def stream(self, request: ProviderRequest) -> AsyncIterator[StreamChunk]:
        yield StreamChunk("message_start", {"usage": {}})
        yield StreamChunk("block_start", {"index": 0, "block_type": "text"})
        yield StreamChunk("text_delta", {"index": 0, "text": "x " * 600})
        self.streaming.set()
        await asyncio.Event().wait()  # never returns


async def test_an_interrupt_mid_stream_bills_an_estimate_not_zero() -> None:
    """``_partial_usage`` snapshots totals that are only folded in after a call
    completes, so an interrupt used to report ``usage: {}`` and
    ``cost_usd: 0.0`` for a prompt and an output the provider had charged
    for."""
    provider = _Hanging()
    loop = NativeLoop(provider=provider, store=MemoryStore(), model=MODEL)
    try:
        await loop.submit(UserTurn(content="write a long thing"))
        await asyncio.wait_for(provider.streaming.wait(), timeout=5)
        await loop.submit(Interrupt())
        await asyncio.wait_for(loop.wait_turn(), timeout=10)
        events = loop.bus.log(loop.session_id)
    finally:
        await loop.aclose()

    stopped = next(e for e in events if isinstance(e, Interrupted))
    assert stopped.num_model_calls == 1
    assert stopped.usage["output_tokens"] > 0
    assert stopped.usage["input_tokens"] > 0
    assert stopped.cost_usd is not None and stopped.cost_usd > 0
    billed = next(e for e in events if isinstance(e, Usage))
    assert billed.raw["output_tokens_estimated"] is True
    assert billed.raw["input_tokens_estimated"] is True
    assert billed.raw["partial_usage_reason"] == "stop"


# ─── whole-stream deadline ───────────────────────────────────────────────────


async def test_with_deadline_passes_a_finite_stream_through() -> None:
    async def three() -> AsyncIterator[int]:
        for i in range(3):
            yield i

    assert [i async for i in with_deadline(three(), 5.0)] == [0, 1, 2]
    assert [i async for i in with_deadline(three(), None)] == [0, 1, 2]


# ─── a closed injected client ────────────────────────────────────────────────


SSE_OK = (
    b"event: response.output_text.delta\n"
    b'data: {"type":"response.output_text.delta","item_id":"msg_1","delta":"hi"}\n\n'
    b"event: response.completed\n"
    b'data: {"type":"response.completed","response":{"usage":'
    b'{"input_tokens":10,"output_tokens":2},"output":[]}}\n\n'
)


def _ok_handler(payload: bytes):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=payload, headers={"content-type": "text/event-stream"}
        )

    return handler


@pytest.fixture
def mock_clients(monkeypatch):
    """Make every client the code builds for itself talk to a mock transport."""
    real = httpx.AsyncClient
    built: list[httpx.AsyncClient] = []

    def factory(payload: bytes):
        def build(*_args, **kwargs):
            client = real(
                transport=httpx.MockTransport(_ok_handler(payload)),
                timeout=kwargs.get("timeout"),
            )
            built.append(client)
            return client

        return build

    def install(payload: bytes) -> list[httpx.AsyncClient]:
        monkeypatch.setattr(httpx, "AsyncClient", factory(payload))
        return built

    return install


class _DeadClient:
    """Reports itself open, then raises httpx's closed-client RuntimeError."""

    is_closed = False

    def stream(self, *_args, **_kwargs):
        raise RuntimeError("Cannot send a request, as the client has been closed.")


async def test_a_closed_injected_client_is_replaced_not_fatal(mock_clients) -> None:
    """A host that closes its client between calls (session eviction, pool
    teardown) killed nine wake-driven turns; the client now rebuilds."""
    closed = httpx.AsyncClient(transport=httpx.MockTransport(_ok_handler(SSE_OK)))
    await closed.aclose()
    mock_clients(SSE_OK)

    client = OpenAIResponsesClient(api_key="sk-test", http_client=closed)
    request = ProviderRequest(
        model="gpt-5.6-sol", messages=[Message(role="user", content=[Text("hi")])]
    )
    chunks = [c async for c in client.stream(request)]

    assert any(c.kind == "text_delta" for c in chunks)
    assert not [c for c in chunks if c.kind == "error"]
    assert client._http is None  # the dead client is not consulted again


async def test_a_closed_client_error_mid_send_is_retried(mock_clients) -> None:
    mock_clients(SSE_OK)
    client = OpenAIResponsesClient(
        api_key="sk-test", http_client=_DeadClient(),
        retry=RetryPolicy(max_retries=2, base_delay=0, jitter=0),
    )
    request = ProviderRequest(
        model="gpt-5.6-sol", messages=[Message(role="user", content=[Text("hi")])]
    )
    chunks = [c async for c in client.stream(request)]

    assert not [c for c in chunks if c.kind == "error"]
    assert any(c.kind == "text_delta" for c in chunks)


async def test_an_unretriable_closed_client_is_reported_as_retriable() -> None:
    """With no retry budget the failure still has to be labelled honestly: the
    turn is not doomed, its transport is."""
    client = OpenAIResponsesClient(
        api_key="sk-test", http_client=_DeadClient(),
        retry=RetryPolicy(max_retries=0, max_transport_retries=0),
    )
    request = ProviderRequest(
        model="gpt-5.6-sol", messages=[Message(role="user", content=[Text("hi")])]
    )
    chunks = [c async for c in client.stream(request)]

    assert len(chunks) == 1
    assert chunks[0].kind == "error"
    assert chunks[0].payload["retriable"] is True
    assert "has been closed" in chunks[0].payload["message"]


# ─── compaction that reclaims nothing ────────────────────────────────────────


def _history(turns: int) -> list[SessionNode]:
    nodes: list[SessionNode] = []
    for t in range(turns):
        # Make the full batch worthwhile under the optional 5% reclaim floor;
        # these cases isolate whether each epoch fold itself frees tokens.
        nodes.extend([
            _node(f"u{t}", "user", [Text(f"topic-{t} " + "pad " * 500)]),
            _node(f"a{t}", "assistant", [Text(f"answer-{t} " + "pad " * 500)]),
        ])
    return nodes


def _cfg(**kw) -> CompactionConfig:
    base: dict[str, Any] = dict(
        trigger_tokens=1_000, target_ratio=0.5, keep_recent_turns=2,
        trim=TrimConfig(trigger_tokens=1_000, keep_recent_tool_results=2,
                        min_result_chars=500),
        max_resident_span_digests=3, epoch_fold_spans=3,
    )
    base.update(kw)
    return CompactionConfig(**base)


def test_a_tier3_fold_that_frees_nothing_is_rolled_back(monkeypatch) -> None:
    """Two tier-3 escalations in one audited session reported
    ``reclaimed_chars=0`` — a cache break and a compaction event bought
    nothing."""
    monkeypatch.setattr(
        compaction_module,
        "render_epoch_stub",
        lambda spans, config, host_turns=None: Message(
            role="user", content=[Text("stub " * 4_000)]),
    )
    nodes = _history(12)
    compactor = Compactor(config=_cfg())
    _rendered, promos = compactor.apply(nodes)

    assert not [p for p in promos if p.tier == 3]
    # The digests the fold would have consumed are still digests, so the next
    # batch can try again once folding would actually help.
    assert SPAN_DIGEST in compactor._digested.values()
    assert not compactor._epoch_by_start


def test_a_tier3_fold_that_frees_tokens_is_kept() -> None:
    nodes = _history(12)
    compactor = Compactor(config=_cfg())
    _rendered, promos = compactor.apply(nodes)
    folds = [p for p in promos if p.tier == 3]

    assert folds and all(p.reclaimed_chars > 0 for p in folds)


def test_an_overflow_rung_that_frees_nothing_falls_through(monkeypatch) -> None:
    """Same rule on the overflow ladder: a rung that changed the view's shape
    without shrinking it must not be reported as progress the retry does not
    have."""
    monkeypatch.setattr(
        compaction_module,
        "render_epoch_stub",
        lambda spans, config, host_turns=None: Message(
            role="user", content=[Text("stub " * 4_000)]),
    )
    nodes = _history(12)
    compactor = Compactor(config=_cfg())
    compactor.apply(nodes)  # get some digests resident
    promos = compactor.escalate(nodes, context_window=None)

    assert all(p.reclaimed_chars > 0 for p in promos)
    assert not [p for p in promos if p.tier == 3]

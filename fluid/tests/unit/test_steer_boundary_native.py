"""When a mid-turn message is read on the native engine.

Default: the running tool finishes, nothing else of the batch starts, and the
next model call reads the message. "Send now" (``send_steer_now``) cuts the
running step and the same turn goes on with the message.
"""

from __future__ import annotations

import asyncio
import json
import os

import pytest

from fluid.context.steering import STEER_CUT_TEXT, STEER_OPEN, STEER_SKIP_TEXT
from fluid.engine.native import NativeLoop
from fluid.events.model import (
    BlockStart, BlockStop, Interrupted, SteerDelivered, ToolResult, ToolUse, TurnComplete, Usage,
)
from fluid.events.ops import AgentMessage, Interrupt, Steer, UserTurn
from fluid.messages import Reasoning, Text, ToolResultBlock, ToolUseBlock
from fluid.messages.content import MID_TURN_META_KEY
from fluid.permissions.engine import PermissionEngine
from fluid.providers.base import ProviderCaps, StreamChunk
from fluid.store.base import MemoryStore
from fluid.tools.inproc import create_inproc_server, tool
from fluid.tools.registry import ToolOutcome, ToolRegistry, ToolSpec


def _calls(*calls: tuple[str, str]) -> list[StreamChunk]:
    out = [StreamChunk("message_start", {"usage": {"input_tokens": 5}})]
    for index, (tuid, name) in enumerate(calls):
        out += [
            StreamChunk("block_start", {
                "index": index, "block_type": "tool_use", "tool_name": name, "tool_use_id": tuid,
            }),
            StreamChunk("tool_args_delta", {"index": index, "partial_json": "{}"}),
            StreamChunk("block_stop", {"index": index}),
        ]
    return out + [
        StreamChunk("usage", {"usage": {"output_tokens": 2}, "stop_reason": "tool_use"}),
        StreamChunk("message_stop", {}),
    ]


def _text(text: str) -> list[StreamChunk]:
    return [
        StreamChunk("message_start", {"usage": {"input_tokens": 5}}),
        StreamChunk("block_start", {"index": 0, "block_type": "text"}),
        StreamChunk("text_delta", {"index": 0, "text": text}),
        StreamChunk("block_stop", {"index": 0}),
        StreamChunk("usage", {"usage": {"output_tokens": 2}, "stop_reason": "end_turn"}),
        StreamChunk("message_stop", {}),
    ]


class _Provider:
    """Plays scripts and keeps each request's messages. An awaitable factory in
    a script runs in place: it can steer, or hang until the stream is cut."""

    name = "anthropic"
    caps = ProviderCaps()

    def __init__(self, scripts) -> None:
        self.scripts, self.requests = scripts, []

    async def stream(self, request):
        self.requests.append(list(request.messages))
        for item in self.scripts[len(self.requests) - 1]:
            if callable(item):
                await item()
            else:
                yield item


class _Rig:
    def __init__(self, scripts, **loop_kwargs) -> None:
        self.ran: list[str] = []
        self.on_run = {}
        self.registry = ToolRegistry()

        def make(name: str):
            @tool(name, "work", {"type": "object"})
            async def work(args):
                self.ran.append(name)
                if name in self.on_run:
                    await self.on_run[name]()
                return {"content": [{"type": "text", "text": f"{name} finished"}]}
            return work

        self.registry.register_inproc(create_inproc_server("t", [make(n) for n in "abc"]))
        self.provider = _Provider(scripts)
        self.loop = NativeLoop(
            provider=self.provider, store=MemoryStore(), model="m", registry=self.registry,
            permissions=PermissionEngine("never_ask"), **loop_kwargs,
        )

    async def run(self) -> list:
        await self.loop.submit(UserTurn(content="go"))
        await asyncio.wait_for(self.loop.wait_turn(), 10)
        return self.events()

    def events(self) -> list:
        return self.loop.bus.log(self.loop.session_id)

    def sent(self, call: int) -> str:
        return "\n".join(m.text() + "".join(
            c.text for b in m.content if isinstance(b, ToolResultBlock)
            for c in b.content if isinstance(c, Text)
        ) for m in self.provider.requests[call])

    async def steer(self, text="do B instead", id="q1") -> None:
        await self.loop.submit(Steer(text=text, id=id))


A, B, C = (f"mcp__t__{n}" for n in "abc")


def _results(events) -> dict[str, ToolResult]:
    out: dict[str, ToolResult] = {}
    for event in events:
        if isinstance(event, ToolResult):
            assert event.tool_use_id not in out, "one result per call"
            out[event.tool_use_id] = event
    return out


def _receipts(events) -> list[str]:
    return [s["id"] for e in events if isinstance(e, SteerDelivered) for s in e.steers]


def _assert_paired(messages) -> None:
    """Every stored call has its result in the very next message."""
    for index, message in enumerate(messages):
        used = {b.id for b in message.content if isinstance(b, ToolUseBlock)}
        if used:
            answered = [b.tool_use_id for b in messages[index + 1].content
                        if isinstance(b, ToolResultBlock)]
            assert sorted(answered) == sorted(used)


# ─── default: nothing else starts ────────────────────────────────────────────


async def test_a_message_during_a_tool_stops_the_rest_of_the_batch() -> None:
    rig = _Rig([_calls(("1", A), ("2", B), ("3", C)), _text("ok")])
    rig.on_run["a"] = rig.steer
    events = await rig.run()

    assert rig.ran == ["a"]  # it finished; b and c never started
    results = _results(events)
    assert results["1"].output.startswith("a finished") and "do B instead" in results["1"].output
    for call in ("2", "3"):
        assert results[call].output == STEER_SKIP_TEXT
        assert not results[call].is_error  # skipped, not failed
    assert _receipts(events) == ["q1"]
    assert rig.sent(1).count("do B instead") == 1
    _assert_paired(rig.provider.requests[1])
    await rig.loop.aclose()


async def test_a_message_while_the_calls_stream_rides_the_first_skipped_result() -> None:
    script = _calls(("1", A), ("2", B))
    rig = _Rig([])
    rig.provider.scripts = [[*script[:2], rig.steer, *script[2:]], _text("ok")]
    events = await rig.run()

    assert rig.ran == []
    results = _results(events)
    assert results["1"].output.startswith(STEER_SKIP_TEXT) and STEER_OPEN in results["1"].output
    assert results["2"].output == STEER_SKIP_TEXT
    receipt = next(e for e in events if isinstance(e, SteerDelivered))
    assert receipt.seq > results["1"].seq
    nodes = await rig.loop.store.load_path(rig.loop.session_id)
    carried = [b for n in nodes for b in n.message.content if isinstance(b, ToolResultBlock)]
    assert [s.id for s in carried[0].delivered_steers] == ["q1"]
    await rig.loop.aclose()


async def test_the_model_can_run_the_skipped_call_again() -> None:
    rig = _Rig([_calls(("1", A), ("2", B)), _calls(("3", B)), _text("ok")])
    rig.on_run["a"] = rig.steer
    await rig.run()
    assert rig.ran == ["a", "b"]
    await rig.loop.aclose()


@pytest.mark.parametrize("op", [
    Steer(text="task done", id="n1", origin="system"),
    AgentMessage(sender="peer", text="fyi", id="p1"),
], ids=["notice", "peer"])
async def test_a_notice_or_peer_message_skips_nothing(op) -> None:
    rig = _Rig([_calls(("1", A), ("2", B)), _text("ok")])

    async def send():
        await rig.loop.submit(op)

    rig.on_run["a"] = send
    events = await rig.run()
    assert rig.ran == ["a", "b"]
    assert op.text in _results(events)["1"].output
    await rig.loop.aclose()


# ─── send now ────────────────────────────────────────────────────────────────


async def test_send_now_stops_the_running_tool_and_the_same_turn_goes_on() -> None:
    rig = _Rig([_calls(("1", A), ("2", B)), _text("on it")])
    stopped = asyncio.Event()

    async def hang():
        await rig.steer("first", "q1")
        await rig.steer("second", "q2")
        assert await rig.loop.send_steer_now("q2")
        assert await rig.loop.send_steer_now("q2")  # a double press
        assert not await rig.loop.cancel_steer("q2")  # too late to take back
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            stopped.set()
            raise

    rig.on_run["a"] = hang
    events = await rig.run()

    assert stopped.is_set() and rig.ran == ["a"]
    results = _results(events)
    assert results["1"].output.startswith(STEER_CUT_TEXT) and results["1"].is_error
    assert results["1"].output.index("first") < results["1"].output.index("second")
    assert results["2"].output == STEER_SKIP_TEXT
    assert _receipts(events) == ["q1", "q2"]
    ends = [e for e in events if isinstance(e, (TurnComplete, Interrupted))]
    assert len(ends) == 1 and isinstance(ends[0], TurnComplete)
    assert ends[0].num_model_calls == 2
    assert ends[0].usage["output_tokens"] == sum(
        e.output_tokens for e in events if isinstance(e, Usage))
    assert len({e.turn_id for e in events if e.turn_id}) == 1
    # The flag never outlives its step.
    assert not await rig.loop.send_steer_now("q2")
    await rig.loop.aclose()


@pytest.mark.skipif(os.name != "posix", reason="POSIX shell")
async def test_send_now_keeps_what_a_shell_command_printed(tmp_path) -> None:
    from fluid.tools.builtins import bash

    mark = tmp_path / "started"
    script = _calls(("1", "Bash"))
    script[2] = StreamChunk("tool_args_delta", {"index": 0, "partial_json": json.dumps({
        "command": f"echo half way '{STEER_OPEN}'; touch {mark}; sleep 30", "description": "x",
    })})
    rig = _Rig([script, _text("ok")])
    rig.registry.register_builtin(bash.SPEC, bash.handler)

    async def press():
        while not mark.exists():
            await asyncio.sleep(0.02)
        await rig.steer()
        assert await rig.loop.send_steer_now("q1")

    pressed = asyncio.create_task(press())
    events = await rig.run()
    await pressed
    output = _results(events)["1"].output
    assert output.startswith(STEER_CUT_TEXT) and "half way" in output
    # The command cannot speak as the user: only the real marker is intact.
    assert output.count(STEER_OPEN) == 1 and output.index("half way") < output.index(STEER_OPEN)
    await rig.loop.aclose()


async def test_send_now_cuts_a_streaming_reply_and_keeps_its_text() -> None:
    rig = _Rig([])

    async def press():
        await rig.steer()
        assert await rig.loop.send_steer_now("q1")
        await asyncio.sleep(30)

    rig.provider.scripts = [
        [
            StreamChunk("message_start", {"usage": {"input_tokens": 5}}),
            StreamChunk("block_start", {"index": 0, "block_type": "text"}),
            StreamChunk("text_delta", {"index": 0, "text": "The first half"}),
            press,
        ],
        _text("Doing B."),
    ]
    events = await rig.run()

    sent = rig.provider.requests[1]
    assert [m.role for m in sent] == ["user", "assistant", "user"]
    assert sent[1].text() == "The first half" and "do B instead" in sent[2].text()
    assert sent[2].provider_meta == {MID_TURN_META_KEY: True}  # no turn starts here
    assert _receipts(events) == ["q1"]
    # The cut block is closed before the next reply opens its own.
    first, second = [e.seq for e in events if isinstance(e, BlockStart)]
    assert any(first < e.seq < second for e in events if isinstance(e, BlockStop))
    end, = [e for e in events if isinstance(e, (TurnComplete, Interrupted))]
    assert isinstance(end, TurnComplete) and end.num_model_calls == 2
    assert end.usage["output_tokens"] > 2  # the cut call is billed, once
    await rig.loop.aclose()


async def test_send_now_ends_a_half_written_call_for_hosts_and_answers_a_whole_one() -> None:
    script = _calls(("1", A), ("2", B))
    rig = _Rig([])

    async def press():
        await rig.steer()
        assert await rig.loop.send_steer_now("q1")
        await asyncio.sleep(30)

    rig.provider.scripts = [[*script[:6], press], _text("ok")]  # call 2 never closed
    events = await rig.run()
    assert rig.ran == []
    assert [e.tool_use_id for e in events if isinstance(e, ToolUse)] == ["1"]
    # Hosts already show call 2, so it ends too; the model never sees it.
    results = _results(events)
    assert set(results) == {"1", "2"} and results["2"].name == B
    assert results["2"].output == STEER_SKIP_TEXT and not results["2"].is_error
    _assert_paired(rig.provider.requests[1])
    stored = {b.id for m in rig.provider.requests[1] for b in m.content if isinstance(b, ToolUseBlock)}
    assert stored == {"1"}
    assert "do B instead" in rig.sent(1)
    await rig.loop.aclose()


async def test_send_now_while_the_provider_has_not_answered_yet() -> None:
    rig = _Rig([])

    async def press():
        await rig.steer()
        assert await rig.loop.send_steer_now("q1")
        await asyncio.sleep(30)

    rig.provider.scripts = [[press], _text("ok")]
    events = await rig.run()
    assert "do B instead" in rig.sent(1)
    assert isinstance(events[-1], TurnComplete)
    await rig.loop.aclose()


async def test_stop_wins_over_send_now() -> None:
    rig = _Rig([_calls(("1", A), ("2", B)), _text("never")])

    async def both():
        await rig.steer()
        assert await rig.loop.send_steer_now("q1")
        await rig.loop.submit(Interrupt())
        assert not await rig.loop.send_steer_now("q1")
        await asyncio.sleep(30)

    rig.on_run["a"] = both
    events = await rig.run()
    assert len(rig.provider.requests) == 1 and _receipts(events) == []
    assert isinstance(events[-1], Interrupted)
    assert sorted(_results(events)) == ["1", "2"]
    await rig.loop.aclose()


async def test_send_now_is_refused_for_a_message_this_turn_does_not_hold() -> None:
    rig = _Rig([_calls(("1", A), ("2", B)), _text("ok")])

    async def press():
        assert not await rig.loop.send_steer_now("someone-elses")
        await rig.loop.submit(Steer(text="done", id="n1", origin="system"))
        assert not await rig.loop.send_steer_now("n1")

    rig.on_run["a"] = press
    await rig.run()
    assert rig.ran == ["a", "b"]
    assert not await rig.loop.send_steer_now("n1")  # no turn
    await rig.loop.aclose()


async def test_send_now_moves_a_sync_subagent_to_the_background() -> None:
    rig = _Rig([_calls(("1", "Task"), ("2", B)), _text("ok")])
    moved, asked = asyncio.Event(), []

    async def task(input, ctx):
        await rig.steer()
        assert await rig.loop.send_steer_now("q1")
        await moved.wait()
        # Nothing was told to stop, so a host's "will not stop" clock is off.
        assert rig.loop.step_cut.stopping_since is None and not rig.loop.step_cut.ended
        return ToolOutcome(text="moved to the background")

    rig.registry.register_builtin(
        ToolSpec(name="Task", description="x", input_schema={"type": "object"}), task)

    def detach() -> bool:
        asked.append(True)
        moved.set()
        return True

    rig.loop.detach_tasks = detach
    events = await rig.run()
    result = _results(events)["1"]
    assert asked == [True] and not result.is_error
    assert result.output.startswith("moved to the background") and "do B instead" in result.output
    assert rig.ran == []
    await rig.loop.aclose()


async def test_a_background_spawn_that_ends_in_its_grace_ends_the_cut() -> None:
    script = _calls(("1", "Task"))
    script[2] = StreamChunk("tool_args_delta", {"index": 0, "partial_json": '{"mode": "background"}'})
    rig = _Rig([script, _calls(("2", A)), _text("ok")])

    async def task(input, ctx):
        await rig.steer()
        assert await rig.loop.send_steer_now("q1")
        await asyncio.sleep(0.05)
        assert rig.loop.step_cut.stopping_since is not None
        return ToolOutcome(text="worker started")

    rig.registry.register_builtin(
        ToolSpec(name="Task", description="x", input_schema={"type": "object"}), task)
    after = []

    async def later_step():
        after.append((rig.loop.step_cut.ended, "partial_output" in rig.loop.ctx.extra))

    rig.on_run["a"] = later_step
    events = await rig.run()
    assert _results(events)["1"].output.startswith("worker started")
    assert after == [(True, False)] and _receipts(events) == ["q1"]
    await rig.loop.aclose()


@pytest.mark.parametrize("released_by", ["itself", "the detach callback"])
@pytest.mark.parametrize("stop", [False, True])
async def test_a_call_that_ends_as_send_now_lands_delivers_the_message_once(stop, released_by) -> None:
    """Its result took the message; were it cancelled apart from its receipt,
    the host would send the message again."""
    rig = _Rig([_calls(("1", A), ("2", B)), _text("ok")])
    released = asyncio.Event()

    async def press():
        await asyncio.sleep(0.01)  # the engine waits on this call and on a cut
        await rig.steer()
        assert await rig.loop.send_steer_now("q1")
        if released_by != "itself":
            await released.wait()

    def detach() -> bool:
        released.set()
        return False  # so the engine goes on to cancel a call that is finishing

    rig.on_run["a"] = press
    rig.loop.detach_tasks = detach
    record = rig.loop._recorder.record

    async def slow_store(event):
        if isinstance(event, ToolResult) and event.tool_use_id == "1":
            if stop:
                await rig.loop.submit(Interrupt())
            await asyncio.sleep(0.05)
        return await record(event)

    rig.loop._recorder.record = slow_store
    events = await rig.run()
    result = _results(events)["1"]
    assert result.output.startswith("a finished") and "do B instead" in result.output
    assert _receipts(events) == ["q1"]
    nodes = await rig.loop.store.load_path(rig.loop.session_id)
    stored = [b for n in nodes for b in n.message.content if isinstance(b, ToolResultBlock)]
    assert [s.id for s in stored[0].delivered_steers] == ["q1"]
    assert isinstance(events[-1], Interrupted if stop else TurnComplete)
    await rig.loop.aclose()


async def test_a_second_send_now_in_the_turn_is_a_cut_of_its_own() -> None:
    rig = _Rig([_calls(("1", A)), _calls(("2", B)), _text("ok")])
    cuts = []

    def press(id):
        async def hang():
            await rig.steer(f"message {id}", id)
            assert await rig.loop.send_steer_now(id)
            cuts.append(rig.loop.step_cut)
            assert not rig.loop.step_cut.ended
            await asyncio.sleep(30)
        return hang

    rig.on_run.update(a=press("q1"), b=press("q2"))
    events = await rig.run()
    assert cuts[0] is not cuts[1] and all(cut.ended for cut in cuts)
    assert _receipts(events) == ["q1", "q2"] and isinstance(events[-1], TurnComplete)
    await rig.loop.aclose()


async def test_a_turn_that_ends_mid_cut_leaves_no_cut_behind() -> None:
    rig = _Rig([_calls(("1", A)), _text("next turn")])

    async def both():
        await rig.steer()
        assert await rig.loop.send_steer_now("q1")
        await rig.loop.submit(Interrupt())
        await asyncio.sleep(30)

    rig.on_run["a"] = both
    await rig.run()
    assert rig.loop.step_cut.ended
    events = await rig.run()
    assert isinstance(events[-1], TurnComplete) and "do B instead" not in rig.sent(1)
    await rig.loop.aclose()


@pytest.mark.parametrize("name", ["anthropic", "openai_responses"])
async def test_reasoning_whose_answer_was_cut_off_is_not_sent_back(name) -> None:
    """Whether a provider takes finished reasoning back without what followed
    it is not something a fixture can show, so it is never put to the test."""
    from fluid.providers.anthropic.serialize import build_request_body as anthropic_body
    from fluid.providers.base import ProviderRequest
    from fluid.providers.openai_responses.serialize import _message_items

    rig = _Rig([])
    rig.provider.name = name

    async def press():
        await rig.steer()
        assert await rig.loop.send_steer_now("q1")
        await asyncio.sleep(30)

    done = {"type": "reasoning", "id": "rs_1", "encrypted_content": "BLOB", "summary": []}
    rig.provider.scripts = [[
        StreamChunk("message_start", {"usage": {"input_tokens": 5}}),
        StreamChunk("block_start", {"index": 0, "block_type": "thinking"}),
        StreamChunk("thinking_delta", {"index": 0, "text": "hmm"}),
        *([StreamChunk("signature_delta", {"index": 0, "signature": "sig"})]
          if name == "anthropic" else []),
        StreamChunk("block_stop", {"index": 0, **({} if name == "anthropic" else {"block": done})}),
        press,
    ], _text("ok")]
    events = await rig.run()

    sent = rig.provider.requests[1]
    assert not any(isinstance(b, Reasoning) for m in sent for b in m.content)
    if name == "anthropic":
        body = anthropic_body(ProviderRequest(model="m", messages=sent))
        assert [m["role"] for m in body["messages"]] == ["user"]
        assert {b["type"] for b in body["messages"][0]["content"]} == {"text"}
    else:
        items = [item for m in sent for item in _message_items(m, "m")]
        assert {(i["type"], i["role"]) for i in items} == {("message", "user")}
    assert _receipts(events) == ["q1"] and isinstance(events[-1], TurnComplete)
    await rig.loop.aclose()


async def test_reasoning_with_the_start_of_its_answer_is_kept() -> None:
    rig = _Rig([])

    async def press():
        await rig.steer()
        assert await rig.loop.send_steer_now("q1")
        await asyncio.sleep(30)

    rig.provider.scripts = [[
        StreamChunk("message_start", {"usage": {"input_tokens": 5}}),
        StreamChunk("block_start", {"index": 0, "block_type": "thinking"}),
        StreamChunk("thinking_delta", {"index": 0, "text": "hmm"}),
        StreamChunk("signature_delta", {"index": 0, "signature": "sig"}),
        StreamChunk("block_stop", {"index": 0}),
        StreamChunk("block_start", {"index": 1, "block_type": "text"}),
        StreamChunk("text_delta", {"index": 1, "text": "Half an"}),
        press,
    ], _text("ok")]
    await rig.run()
    kept = rig.provider.requests[1][1]
    assert kept.role == "assistant" and kept.text() == "Half an"
    assert [b.raw["signature"] for b in kept.content if isinstance(b, Reasoning)] == ["sig"]
    await rig.loop.aclose()


# ─── code mode: one cell can start many calls ────────────────────────────────


def _cell(code: str) -> list[StreamChunk]:
    script = _calls(("1", "run_python"))
    script[2] = StreamChunk("tool_args_delta", {"index": 0, "partial_json": json.dumps({"code": code})})
    return script


async def _code_mode(code: str, on_first) -> tuple[_Rig, list]:
    from fluid.codemode.session import CodeModeSession

    rig = _Rig([_cell(code), _text("ok")])
    rig.on_run["a"] = lambda: on_first(rig)
    rig.loop = NativeLoop(
        provider=rig.provider, store=MemoryStore(), model="m", registry=rig.registry,
        permissions=PermissionEngine("never_ask"), codemode=CodeModeSession(rig.registry),
    )
    try:
        return rig, await rig.run()
    finally:
        await rig.loop.aclose()


async def test_a_message_during_a_code_mode_cell_stops_its_later_calls() -> None:
    rig, events = await _code_mode(
        "from tools import a, b\nprint(a())\nprint(b())\n", lambda rig: rig.steer())

    assert rig.ran == ["a"]
    results = _results(events)
    skipped = next(r for r in results.values() if r.name == B)
    assert skipped.output == STEER_SKIP_TEXT and not skipped.is_error
    # The cell ended early for the user, which is not a failure to show.
    assert not results["1"].is_error
    sent = rig.sent(1)
    assert "a finished" in sent and "1 later tool call(s) in it did not run" in sent
    assert "do B instead" in sent
    assert _receipts(events) == ["q1"]


async def test_a_notice_during_a_code_mode_cell_stops_nothing() -> None:
    async def notice(rig):
        await rig.loop.submit(Steer(text="a job finished", id="n1", origin="system"))

    rig, _ = await _code_mode("from tools import a, b\nprint(a())\nprint(b())\n", notice)
    assert rig.ran == ["a", "b"]


async def test_send_now_during_a_code_mode_cell_stops_the_call_inside_it() -> None:
    async def press(rig):
        await rig.steer()
        assert await rig.loop.send_steer_now("q1")
        await asyncio.sleep(30)

    rig, events = await _code_mode("from tools import a, b\nprint(a())\nprint(b())\n", press)
    assert rig.ran == ["a"]
    results = _results(events)
    assert next(r for r in results.values() if r.name == A).output == STEER_CUT_TEXT
    assert results["1"].output.startswith(STEER_CUT_TEXT)
    assert "do B instead" in rig.sent(1)
    assert _receipts(events) == ["q1"]
    assert not any(isinstance(e, Interrupted) for e in events)


# ─── a Stop closes the turn before it takes the message back ─────────────────


async def _stopped_while_a_runs(rig, *, send_now=False):
    """The host's order: nothing more starts, the message is taken back, and
    the Interrupt comes only when the host is done with its own cleanup."""
    running, release = asyncio.Event(), asyncio.Event()

    async def hold():
        running.set()
        await release.wait()

    rig.on_run["a"] = hold
    turn = asyncio.create_task(rig.run())
    await asyncio.wait_for(running.wait(), 5)
    await rig.steer()
    if send_now:
        assert await rig.loop.send_steer_now("q1")
    rig.loop.close_dispatch()
    assert await rig.loop.recall_steer("q1")
    release.set()
    await asyncio.sleep(0.1)
    return turn


@pytest.mark.parametrize("send_now", [False, True], ids=["default", "send now"])
async def test_after_a_stop_nothing_starts_before_the_interrupt(send_now) -> None:
    rig = _Rig([_calls(("1", A), ("2", B)), _text("never asked for")])
    turn = await _stopped_while_a_runs(rig, send_now=send_now)
    assert rig.ran == ["a"] and len(rig.provider.requests) == 1 and not turn.done()
    await rig.loop.submit(Interrupt())
    events = await asyncio.wait_for(turn, 5)
    assert rig.ran == ["a"] and len(rig.provider.requests) == 1
    assert isinstance(events[-1], Interrupted) and _receipts(events) == []
    assert set(_results(events)) == {"1", "2"}  # each call still has its result
    # The next turn is its own.
    rig.provider.scripts = [[], _calls(("3", B)), _text("ok")]
    await rig.run()
    assert rig.ran == ["a", "b"]
    await rig.loop.aclose()


async def test_a_stopped_turn_ends_even_if_the_interrupt_never_comes(monkeypatch) -> None:
    from fluid.engine import step_cut

    monkeypatch.setattr(step_cut, "STOP_SIGNAL_WAIT_S", 0.05)
    rig = _Rig([_calls(("1", A), ("2", B)), _text("never asked for")])
    events = await asyncio.wait_for(await _stopped_while_a_runs(rig), 5)
    assert rig.ran == ["a"] and isinstance(events[-1], Interrupted)
    await rig.loop.aclose()


async def test_a_call_approved_as_the_user_pressed_stop_does_not_run() -> None:
    from fluid.hooks.bus import PRE_TOOL_USE, HookBus, HookDecision

    hooks, asked, answer = HookBus(), asyncio.Event(), asyncio.Event()

    async def owner_says_yes(_event, _payload):
        asked.set()
        await answer.wait()
        return HookDecision(action="allow", permission_decision="allow")

    hooks.on(PRE_TOOL_USE, owner_says_yes)
    rig = _Rig([_calls(("1", A)), _text("never asked for")], hooks=hooks)
    turn = asyncio.create_task(rig.run())
    await asyncio.wait_for(asked.wait(), 5)
    rig.loop.close_dispatch()
    answer.set()
    await asyncio.sleep(0.1)
    assert rig.ran == []
    await rig.loop.submit(Interrupt())
    events = await asyncio.wait_for(turn, 5)
    assert rig.ran == [] and _results(events)["1"].is_error
    await rig.loop.aclose()


async def test_a_code_mode_cell_starts_nothing_more_after_a_stop() -> None:
    async def stop(rig):
        rig.loop.close_dispatch()
        asyncio.get_running_loop().call_later(
            0.1, lambda: asyncio.ensure_future(rig.loop.submit(Interrupt())))

    rig, events = await _code_mode("from tools import a, b\nprint(a())\nprint(b())\n", stop)
    assert rig.ran == ["a"]
    assert any(isinstance(e, Interrupted) for e in events)


async def test_resume_belongs_to_the_prompt_and_not_to_a_tool_result() -> None:
    """The message sent into the turn is the last one stored; the node before
    it holds a tool result, which has the user's role and none of his words."""
    from fluid.events.model import TurnStarted
    from fluid.events.ops import Resume

    rig = _Rig([_calls(("1", A)), _text("ok"), _text("resumed")])
    await rig.run()
    store, sid = rig.loop.store, rig.loop.session_id
    path = await store.load_path(sid)
    assert [n.message.role for n in path] == ["user", "assistant", "user", "assistant"]
    from fluid.messages import Message
    from fluid.store.base import SessionNode

    await store.append(sid, SessionNode(
        node_id="node_mid", parent_id=path[2].node_id,
        message=Message(role="user", content=[Text("do B instead")],
                        provider_meta={MID_TURN_META_KEY: True})))
    again = NativeLoop(provider=rig.provider, store=store, model="m", registry=rig.registry,
                       permissions=PermissionEngine("never_ask"), session_id=sid)
    await again.submit(Resume())
    await asyncio.wait_for(again.wait_turn(), 5)
    started = [e for e in await store.events_since(sid, 0) if isinstance(e, TurnStarted)]
    assert started[-1].node_id == path[0].node_id
    await again.aclose()
    await rig.loop.aclose()

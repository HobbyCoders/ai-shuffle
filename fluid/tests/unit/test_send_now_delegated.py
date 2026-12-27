"""\"Send now\" on the Claude Code engine, where the stock CLI cannot show it:
whose policy decision may be cut short, and a cut that waits for a compaction.

What the real CLI does with all of it is in test_steer_boundary_stock_cli.py.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from fluid.context.steering import STEER_SKIP_TEXT
from fluid.engine import delegated
from fluid.engine.delegated import _CompactionTxn
from fluid.engine.delegated_proto import PermissionBridge
from fluid.events import (
    BlockStart, RespondPermission, SteerDelivered, TextDelta, ToolResult, TurnComplete,
)
from fluid.events.model import Interrupted
from fluid.events.ops import Interrupt, Steer
from fluid.hooks.bus import POST_TOOL_USE, HookBus
from fluid.messages.content import ToolResultBlock

from tests.unit.test_delegated_scripted_cli import Scripted
from tests.unit.test_deny_carries_steer import _armed_loop, _pre_tool_use as _request


def _hook(event: str, call: str, **extra):
    return replace(_request(call, **extra),
                   callback_id=f"{delegated._HOOK_CALLBACK_PREFIX}{event}")


def _pre_tool_use(call: str, **extra):
    return _hook("PreToolUse", call, **extra)


async def _loop(*waiting: Steer):
    loop, mapper = _armed_loop(list(waiting))
    await loop._ensure_session()
    loop._proc = SimpleNamespace(returncode=None, pid=0)
    loop.interrupts, loop.answers = 0, []

    async def interrupt():
        loop.interrupts += 1

    async def write(frame):
        loop.answers.append(frame["response"].get("response"))

    loop._send_interrupt, loop._write_frame = interrupt, write
    return loop, mapper


STEER = Steer(text="do B instead", id="q1")


def _denial(output: dict) -> str | None:
    hook = output.get("hookSpecificOutput") or {}
    return hook.get("permissionDecisionReason") if hook.get("permissionDecision") == "deny" else None


def _context(output: dict) -> str:
    return (output.get("hookSpecificOutput") or {}).get("additionalContext") or ""


# ─── whose decision "Send now" may end ───────────────────────────────────────


@pytest.mark.parametrize("extra", [{"agent_id": "agent_1"}, {}], ids=["named", "no agent_id"])
async def test_send_now_never_ends_a_subagent_calls_policy_decision(extra) -> None:
    """An older CLI names no subagent, so an id the main thread never announced
    is not its call. Its owner still decides, and a no still stops it."""
    loop, mapper = await _loop()
    asked, answer = asyncio.Event(), asyncio.Event()

    async def policy(_input, _call):
        asked.set()
        await answer.wait()
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": "the owner said no"}}

    loop._cli_pre_tool_use = policy
    call = asyncio.create_task(
        loop._answer_hook_request(_pre_tool_use("toolu_sub", **extra), mapper=mapper))
    await asyncio.wait_for(asked.wait(), 5)
    loop._pending_peers.append(STEER)
    assert await loop.send_steer_now("q1")
    await asyncio.sleep(0)
    assert not call.done() and loop.answers == []
    answer.set()
    await asyncio.wait_for(call, 5)
    assert [_denial(a) for a in loop.answers] == ["the owner said no"]
    assert [op.id for op in loop._pending_peers] == ["q1"]  # not the subagent's to carry
    loop._end_cut()


async def test_a_main_thread_decision_ended_by_send_now_is_a_deny() -> None:
    loop, mapper = await _loop()
    asked = asyncio.Event()

    async def policy(_input, _call):
        asked.set()
        await asyncio.sleep(30)

    loop._cli_pre_tool_use = policy
    call = asyncio.create_task(
        loop._answer_hook_request(_pre_tool_use("toolu_main"), mapper=mapper))
    await asyncio.wait_for(asked.wait(), 5)
    loop._pending_peers.append(STEER)
    assert await loop.send_steer_now("q1")
    await asyncio.wait_for(call, 5)
    [answer] = loop.answers
    assert _denial(answer) == STEER_SKIP_TEXT and "do B instead" in _context(answer)
    assert loop.interrupts == 0 and loop.step_cut.ended
    receipts = [e for e in loop.bus.log(loop.session_id) if isinstance(e, SteerDelivered)]
    assert [s["id"] for r in receipts for s in r.steers] == ["q1"]


async def test_a_decision_ended_by_send_now_is_a_deny_even_if_the_message_is_gone() -> None:
    """No path may turn an unfinished decision into an empty answer: the CLI
    reads that as "no opinion" and runs the call."""
    loop, mapper = await _loop()
    asked = asyncio.Event()

    async def policy(_input, _call):
        asked.set()
        await asyncio.sleep(30)

    loop._cli_pre_tool_use = policy
    call = asyncio.create_task(
        loop._answer_hook_request(_pre_tool_use("toolu_main"), mapper=mapper))
    await asyncio.wait_for(asked.wait(), 5)
    loop._pending_peers.append(STEER)
    assert await loop.send_steer_now("q1")
    loop._interrupted.set()  # Stop lands before the reader wakes
    await asyncio.wait_for(call, 5)
    assert [_denial(a) for a in loop.answers] == [STEER_SKIP_TEXT]


# ─── two calls at once: the one that ends last carries it ─────────────────────


async def _two_running():
    loop, mapper = await _loop()
    for call in ("toolu_main", "toolu_other"):
        mapper.main_tool_use_ids.add(call)
        loop._main_tools_open.add(call)
        await loop._answer_hook_request(_pre_tool_use(call), mapper=mapper)
    loop._pending_peers.append(STEER)
    loop.answers.clear()
    return loop, mapper


def _receipts(loop) -> list[str]:
    return [s["id"] for e in loop.bus.log(loop.session_id)
            if isinstance(e, SteerDelivered) for s in e.steers]


async def test_a_message_stays_until_the_last_running_call_ends() -> None:
    loop, mapper = await _two_running()
    await loop._answer_hook_request(_hook("PostToolUse", "toolu_main"), mapper=mapper)
    assert "do B instead" not in str(loop.answers) and _receipts(loop) == []
    # "Send now" is still there to press, and ends the call that runs on.
    assert [op.id for op in loop._pending_peers] == ["q1"]
    await loop._answer_hook_request(_hook("PostToolUseFailure", "toolu_other"), mapper=mapper)
    assert "do B instead" in str(loop.answers[1]) and _receipts(loop) == ["q1"]


def _batch_end(*calls: str, **extra):
    return replace(_hook("PostToolBatch", "hook-1"), tool_use_id="hook-1", input={
        "tool_calls": [{"tool_name": "Bash", "tool_use_id": call} for call in calls], **extra})


async def test_a_message_held_for_a_call_that_is_then_denied_goes_with_the_batch() -> None:
    loop, mapper = await _two_running()
    await loop._answer_hook_request(_hook("PostToolUse", "toolu_main"), mapper=mapper)
    loop._interrupted.clear()
    asked = asyncio.create_task(loop._handle_permission(PermissionBridge(
        cli_request_id="r1", fluid_request_id="p1", tool_name="Bash", input={},
        tool_use_id="toolu_other"), mapper=mapper))
    async with asyncio.timeout(5):
        while "p1" not in loop._pending_permissions:
            await asyncio.sleep(0)
    await loop.submit(RespondPermission(request_id="p1", decision="deny", message="No."))
    await asyncio.wait_for(asked, 5)
    assert loop.answers[-1]["message"] == "No." and _receipts(loop) == []
    # A subagent's batch, or one the host denied nothing in, is not its end.
    await loop._answer_hook_request(_batch_end("toolu_other", agent_id="a1"), mapper=mapper)
    await loop._answer_hook_request(_batch_end("toolu_sub"), mapper=mapper)
    assert loop.answers[-2:] == [{}, {}] and _receipts(loop) == []
    await loop._answer_hook_request(_batch_end("toolu_main", "toolu_other"), mapper=mapper)
    assert "do B instead" in _context(loop.answers[-1]) and _receipts(loop) == ["q1"]
    await loop._answer_hook_request(_batch_end("toolu_main", "toolu_other"), mapper=mapper)
    assert loop.answers[-1] == {}


async def test_the_end_of_a_batch_with_every_result_stored_leaves_the_message_waiting() -> None:
    """No stored result can record it any more, so it is not handed over there:
    the next call, or its own turn, has it."""
    loop, mapper = await _two_running()
    await loop._answer_hook_request(_hook("PostToolUse", "toolu_main"), mapper=mapper)
    for call in ("toolu_main", "toolu_other"):
        await loop._stdin_lane_frame({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": call}]}}, None)
    await loop._answer_hook_request(_batch_end("toolu_main", "toolu_other"), mapper=mapper)
    assert loop.answers[-1] == {} and _receipts(loop) == []
    assert [op.id for op in loop._pending_peers] == ["q1"]
    mapper.main_tool_use_ids.add("toolu_next")
    await loop._answer_hook_request(_pre_tool_use("toolu_next"), mapper=mapper)
    assert "do B instead" in _context(loop.answers[-1]) and _receipts(loop) == ["q1"]


def _call_hook(event: str, call: str, **extra) -> dict:
    return {"op": "hook", "event": event, "input": {
        "tool_name": "Bash", "tool_input": {}, "tool_use_id": call, **extra}}


def _batch_step(**extra) -> dict:
    return {"op": "hook", "event": "PostToolBatch", "input": {"tool_calls": [
        {"tool_name": "Bash", "tool_use_id": call, **extra} for call in ("toolu_a", "toolu_b")]}}


# A finishes while B runs, so A's result is stored before B's.
_BESIDE = [
    *({"op": "tool_use", "id": call, "name": "Bash", "msg_id": "m1"} for call in ("toolu_a", "toolu_b")),
    _call_hook("PreToolUse", "toolu_a"), _call_hook("PreToolUse", "toolu_b"),
    _call_hook("PostToolUse", "toolu_a"), {"op": "tool_result", "tool_use_id": "toolu_a"},
]
_B_ENDS = [_call_hook("PostToolUse", "toolu_b"), {"op": "tool_result", "tool_use_id": "toolu_b"}]
_ANSWER = [{"op": "text", "text": "Doing B"}, {"op": "result"}]


async def _written_during_the_first(run, *texts: str) -> None:
    """The user writes while A's own PostToolUse hook runs."""
    async def write(_event, payload):
        if payload["tool_use_id"] == "toolu_a":
            for number, text in enumerate(texts, 1):
                await run.loop.submit(Steer(text=text, id=f"q{number}"))

    run.loop.hooks.on(POST_TOOL_USE, write)


@pytest.mark.parametrize("texts, end", [
    (["x" * 5000, "y" * 5000], _B_ENDS),
    (["do B instead"], _B_ENDS[1:]),
    (["do B instead"], [_B_ENDS[1], _call_hook("PreToolUse", "toolu_sub", agent_id="agent_1"), {
        "op": "frame", "frame": {"type": "assistant", "parent_tool_use_id": "toolu_task", "message": {
            "id": "msg_sub", "role": "assistant", "model": "claude-fake", "usage": {"input_tokens": 3},
            "content": [{"type": "text", "text": "still looking"}]}}}]),
], ids=["two answers", "B has no hook", "a subagent works on"])
async def test_what_the_end_of_a_batch_carries_is_stored_with_its_last_result(
    tmp_path, texts, end,
) -> None:
    run = Scripted(tmp_path, {"turns": [[*_BESIDE, *end, _batch_step(), *_ANSWER]]},
                   hooks=HookBus(), permission_mode="bypassPermissions")
    await _written_during_the_first(run, *texts)
    try:
        events = await run.turn("go")
        assert isinstance(events[-1], TurnComplete)
        sent = [s for e in events if isinstance(e, SteerDelivered) for s in e.steers]
        ids = [f"q{n}" for n in range(1, len(texts) + 1)]
        assert [(s["id"], s["tool_use_id"]) for s in sent] == [(i, "toolu_b") for i in ids]
        nodes = await run.store.load_path(run.sid)
        assert {b.tool_use_id: [s.id for s in b.delivered_steers] for n in nodes
                for b in n.message.content if isinstance(b, ToolResultBlock)} == {
                    "toolu_a": [], "toolu_b": ids}
        assert [n.parent_id for n in nodes[1:]] == [n.node_id for n in nodes[:-1]]
        assert nodes[-1].message.text() == "Doing B"
    finally:
        await run.aclose()


async def test_the_end_of_a_batch_with_many_images_does_not_end_the_turn(tmp_path) -> None:
    """The CLI repeats every result on that one line."""
    big = _batch_step(tool_response="x" * (delegated.STREAM_LINE_LIMIT * 5 // 8))
    run = Scripted(tmp_path, {"turns": [[*_BESIDE, *_B_ENDS[1:], big, *_ANSWER]]},
                   hooks=HookBus(), permission_mode="bypassPermissions")
    await _written_during_the_first(run, "do B instead")
    try:
        events = await run.turn("go")
        assert isinstance(events[-1], TurnComplete), events[-1]
        assert "do B instead" in _context(run.records("hook")[-1]["answer"])
    finally:
        await run.aclose()


async def test_the_end_of_a_batch_after_a_stop_carries_nothing() -> None:
    loop, mapper = await _two_running()
    await loop._answer_hook_request(_hook("PostToolUse", "toolu_main"), mapper=mapper)
    loop._interrupted.set()
    await loop._answer_hook_request(_batch_end("toolu_main", "toolu_other"), mapper=mapper)
    assert loop.answers[-1] == {} and _receipts(loop) == []


async def test_a_call_that_ends_with_no_hook_leaves_the_message_to_the_next_boundary() -> None:
    loop, mapper = await _two_running()
    await loop._answer_hook_request(_hook("PostToolUse", "toolu_main"), mapper=mapper)
    await loop._stdin_lane_frame({"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "toolu_other", "is_error": True}]}}, None)
    mapper.main_tool_use_ids.add("toolu_next")
    await loop._answer_hook_request(_pre_tool_use("toolu_next"), mapper=mapper)
    assert _denial(loop.answers[-1]) == STEER_SKIP_TEXT
    assert "do B instead" in _context(loop.answers[-1]) and _receipts(loop) == ["q1"]


async def test_send_now_on_an_undecided_call_also_ends_the_one_running_beside_it() -> None:
    loop, mapper = await _loop()
    mapper.main_tool_use_ids.add("toolu_other")
    await loop._answer_hook_request(_pre_tool_use("toolu_other"), mapper=mapper)
    asked = asyncio.Event()

    async def policy(_input, _call):
        asked.set()
        await asyncio.sleep(30)

    loop._cli_pre_tool_use = policy
    call = asyncio.create_task(
        loop._answer_hook_request(_pre_tool_use("toolu_main"), mapper=mapper))
    await asyncio.wait_for(asked.wait(), 5)
    loop._pending_peers.append(STEER)
    assert await loop.send_steer_now("q1")
    await asyncio.wait_for(call, 5)
    assert loop.interrupts == 1 and _denial(loop.answers[-1]) == STEER_SKIP_TEXT
    # The frame that continues the turn carries it.
    assert [op.id for op in loop._pending_peers] == ["q1"] and _receipts(loop) == []
    loop._end_cut()


async def test_a_cut_marks_the_main_threads_open_calls_as_dropped_and_tells_the_host() -> None:
    """The app's tools run outside the CLI, which gives up on them unheard."""
    loop, mapper = await _loop(STEER)

    async def announce(call, parent=None):
        await loop._stdin_lane_frame({"type": "assistant", "parent_tool_use_id": parent, "message": {
            "content": [{"type": "tool_use", "id": call}]}}, SimpleNamespace(opened_call=None))

    seen = []

    async def told():
        seen.append((loop.interrupts, loop.call_dropped("toolu_main")))

    loop.on_calls_dropped = told
    await announce("toolu_main")
    await announce("toolu_sub", parent="toolu_task")
    assert await loop.send_steer_now("q1")
    assert seen == [(1, True)]
    await announce("toolu_late")  # printed before the interrupt reached the CLI
    assert loop.call_dropped("toolu_late") and not loop.call_dropped("toolu_sub")
    loop._end_cut()
    await announce("toolu_next")
    assert not loop.call_dropped("toolu_next") and loop.call_dropped("toolu_main")


# ─── a message that does not fit the answer ──────────────────────────────────


@pytest.mark.parametrize("sizes", [(5000, 5000), (12_000,)], ids=["behind another", "alone"])
async def test_send_now_on_a_message_with_no_room_hands_nothing_over_yet(sizes) -> None:
    """An earlier message alone would end the cut without the one it is for, and
    of one too long by itself the model reads a preview. No interrupt inside a
    hook either: that ends an older CLI. What follows is in
    test_stock_cli_send_now_on_a_message_with_no_room_still_sends_it."""
    waiting = [Steer(text="x" * size, id=f"q{n}") for n, size in enumerate(sizes, 1)]
    loop, mapper = await _loop()
    asked = asyncio.Event()

    async def policy(_input, _call):
        asked.set()
        await asyncio.sleep(30)

    loop._cli_pre_tool_use = policy
    call = asyncio.create_task(
        loop._answer_hook_request(_pre_tool_use("toolu_main"), mapper=mapper))
    await asyncio.wait_for(asked.wait(), 5)
    loop._pending_peers += waiting
    assert await loop.send_steer_now(waiting[-1].id)
    await asyncio.wait_for(call, 5)
    assert _denial(loop.answers[-1]) == STEER_SKIP_TEXT and _context(loop.answers[-1]) == ""
    assert loop.interrupts == 0 and not loop.step_cut.ended and _receipts(loop) == []
    assert loop._pending_peers == waiting
    assert loop.step_cut.stopping_since is None  # nothing was told to stop yet
    loop._end_cut()


async def test_send_now_on_a_message_that_fits_needs_no_interrupt() -> None:
    loop, mapper = await _loop(Steer(text="x" * 5000, id="q1"), Steer(text="y" * 5000, id="q2"))
    loop._parked_permission = bridge = PermissionBridge(
        cli_request_id="r1", fluid_request_id="p1", tool_name="Bash", input={}, tool_use_id="toolu_main")
    loop._arm_permission(bridge)
    assert await loop.send_steer_now("q1")
    await loop._answer_hook_request(_pre_tool_use("toolu_main"), mapper=mapper)
    assert loop.interrupts == 0 and loop.step_cut.ended and _receipts(loop) == ["q1"]


# ─── handed over and receipted as one ────────────────────────────────────────


@pytest.mark.parametrize("slow", ["the pipe", "the store"])
async def test_a_turn_cancelled_as_the_cli_takes_a_message_still_receipts_it(
    monkeypatch, slow,
) -> None:
    """However long the receipt takes to store, once the CLI has the text. A
    Stop asking meanwhile hears back when the log can be read."""
    loop, mapper = await _loop(STEER)
    taken, write, receipt = asyncio.Event(), loop._write_frame, loop._receipt_boundary

    async def slow_write(frame):
        await write(frame)
        taken.set()
        if slow == "the pipe":
            await asyncio.sleep(0.05)  # it drains after the CLI has the text

    async def slow_receipt(*args, **kwargs):
        await asyncio.sleep(0.05)
        await receipt(*args, **kwargs)

    loop._write_frame = slow_write
    if slow == "the store":
        monkeypatch.setattr(delegated, "_HAND_OVER_GRACE_S", 0.01)
        loop._receipt_boundary = slow_receipt
    call = asyncio.create_task(
        loop._answer_hook_request(_hook("PostToolUse", "toolu_main"), mapper=mapper))
    await asyncio.wait_for(taken.wait(), 5)
    recall = asyncio.create_task(loop.recall_steer("q1"))
    recall.add_done_callback(lambda _: known.append(_receipts(loop)))
    known: list = []
    await asyncio.sleep(0)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert "do B instead" in str(loop.answers) and _receipts(loop) == ["q1"]
    assert await recall is False and known == [["q1"]]


async def test_a_stop_takes_back_a_message_the_cli_never_got() -> None:
    loop, _mapper = await _loop(STEER)
    assert await loop.send_steer_now("q1")
    assert not await loop.cancel_steer("q1")  # the × is too late: it is being sent
    assert await loop.recall_steer("q1") and not await loop.recall_steer("q1")
    loop._end_cut()


# ─── a compaction finishes first ─────────────────────────────────────────────


def _announced(loop) -> None:
    loop._main_compacting = True


def _answered_without_a_status(loop) -> None:
    """The mod answered an automatic compaction: this CLI prints no opening
    status, so only the open answer says it runs."""
    loop._open_compaction(_CompactionTxn(
        compaction_id="cmp_1", handles=("row",), rows=[], checkpoint=None))


def _over(loop) -> None:
    loop._main_compacting = False
    loop._open_txns.clear()


@pytest.mark.parametrize("compact", [_announced, _answered_without_a_status])
@pytest.mark.parametrize("stop", [False, True])
async def test_send_now_waits_for_the_main_compaction(monkeypatch, compact, stop) -> None:
    monkeypatch.setattr(delegated, "_COMPACTION_POLL_S", 0.01)
    loop, _mapper = await _loop(STEER)
    compact(loop)
    assert await loop.send_steer_now("q1")
    assert await loop.send_steer_now("q1")  # a double press waits with the first
    await asyncio.sleep(0.05)
    cut = loop.step_cut
    assert loop.interrupts == 0 and cut.stopping_since is None and not cut.ended
    if stop:
        loop._interrupted.set()
    _over(loop)
    await asyncio.sleep(0.05)
    assert loop.interrupts == (0 if stop else 1)
    assert (cut.stopping_since is None) is stop
    loop._end_cut()


async def test_a_turn_that_ends_during_the_wait_cuts_nothing_later(monkeypatch) -> None:
    monkeypatch.setattr(delegated, "_COMPACTION_POLL_S", 0.01)
    loop, _mapper = await _loop(STEER)
    _announced(loop)
    assert await loop.send_steer_now("q1")
    loop._end_cut()  # what the end of a turn does
    _over(loop)
    await asyncio.sleep(0.05)
    assert loop.interrupts == 0 and loop.step_cut.ended


# ─── a Stop just after it ────────────────────────────────────────────────────


def _cut_turn(*steps) -> list[dict]:
    """The CLI finishes well just as the interrupt reaches it."""
    return [*steps, {"op": "wait_interrupt"}, {
        "op": "result", "cost": 0.004, "num_turns": 1,
        "usage": {"input_tokens": 9, "output_tokens": 3,
                  "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}]


async def _send_now_on(run, wanted):
    async def on_event(event):
        if isinstance(event, wanted) and run.loop.step_cut is None:
            run.loop._pending_peers.append(STEER)
            assert await run.loop.send_steer_now("q1")
    return on_event


async def test_a_stop_that_beats_the_continuation_ends_the_turn_with_its_bill(tmp_path) -> None:
    run = Scripted(tmp_path, {"turns": [_cut_turn({"op": "stream_text", "text": "Done", "chunks": 2})]},
                   partial=True)
    go_on = run.loop._continue_after_cut

    async def stopped_first(*args):
        await run.loop.submit(Interrupt())
        return await go_on(*args)

    run.loop._continue_after_cut = stopped_first
    try:
        events = await run.turn("go", on_event=await _send_now_on(run, TextDelta))
        assert isinstance(events[-1], Interrupted)
        assert events[-1].cost_usd == pytest.approx(0.004)
        assert events[-1].usage["output_tokens"] == 3 and events[-1].num_model_calls == 1
        assert not [e for e in events if isinstance(e, SteerDelivered)]
    finally:
        await run.aclose()


# ─── a call that never ran teaches nothing ───────────────────────────────────


async def test_a_skipped_read_is_no_use_of_the_skill(monkeypatch) -> None:
    from fluid.tools.builtins import skill

    used = []
    monkeypatch.setattr(skill, "note_skill_file_read", lambda path, *_: used.append(path))
    loop, mapper = await _loop(STEER)
    mapper.tool_inputs = {c: {"file_path": f"/s/{c}/SKILL.md"} for c in ("toolu_main", "toolu_ran")}
    assert await loop.send_steer_now("q1")
    frame = {"message": {"content": [{
        "type": "tool_result", "tool_use_id": "toolu_main", "is_error": True,
        "content": delegated._CLI_CUT_TEXTS[0]}]}}
    loop._as_skipped(frame)
    [block] = frame["message"]["content"]
    assert block["content"] == STEER_SKIP_TEXT and block["is_error"] is False
    for call in ("toolu_main", "toolu_ran"):
        loop._note_skill_read(ToolResult(
            session_id="s", tool_use_id=call, name="Read", output=block["content"]), mapper)
    await asyncio.gather(*loop._skill_read_tasks)
    assert used == ["/s/toolu_ran/SKILL.md"]
    loop._end_cut()


async def test_a_half_written_call_stays_out_of_the_tool_journal(tmp_path) -> None:
    recorded = []
    journal = SimpleNamespace(
        begin_turn=lambda: None, record_event=lambda *_: None,
        record_tool=lambda name, *_: recorded.append(name), drain=lambda *_a, **_k: None)

    def stream(event):
        return {"op": "frame", "frame": {"type": "stream_event", "parent_tool_use_id": None, "event": event}}

    half = [
        stream({"type": "message_start", "message": {
            "id": "msg_1", "role": "assistant", "model": "claude-fake", "content": [],
            "usage": {"input_tokens": 9, "output_tokens": 1}}}),
        stream({"type": "content_block_start", "index": 0, "content_block": {
            "type": "tool_use", "id": "toolu_half", "name": "Write", "input": {}}}),
        stream({"type": "content_block_delta", "index": 0, "delta": {
            "type": "input_json_delta", "partial_json": "{\"file_path\": \"/x"}}),
    ]
    run = Scripted(tmp_path, {"turns": [
        _cut_turn(*half), [{"op": "text", "text": "Doing B"}, {"op": "result"}]]}, partial=True)
    run.loop._journal = journal
    try:
        events = await run.turn("go", on_event=await _send_now_on(run, BlockStart))
        assert [e.output for e in events if isinstance(e, ToolResult)] == [STEER_SKIP_TEXT]
        assert isinstance(events[-1], TurnComplete) and recorded == []
    finally:
        run.loop._journal = None
        await run.aclose()

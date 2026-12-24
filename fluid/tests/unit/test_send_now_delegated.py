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
from fluid.events import RespondPermission, SteerDelivered
from fluid.events.ops import Steer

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
    assert _denial(answer).startswith(STEER_SKIP_TEXT) and "do B instead" in _denial(answer)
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


async def test_a_message_held_for_a_call_that_is_then_denied_goes_on_that_denial() -> None:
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
    assert loop.answers[-1]["message"].startswith("No.")
    assert "do B instead" in loop.answers[-1]["message"] and _receipts(loop) == ["q1"]


async def test_a_call_that_ends_with_no_hook_leaves_the_message_to_the_next_boundary() -> None:
    loop, mapper = await _two_running()
    await loop._answer_hook_request(_hook("PostToolUse", "toolu_main"), mapper=mapper)
    await loop._stdin_lane_frame({"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "toolu_other", "is_error": True}]}}, None)
    mapper.main_tool_use_ids.add("toolu_next")
    await loop._answer_hook_request(_pre_tool_use("toolu_next"), mapper=mapper)
    assert _denial(loop.answers[-1]).startswith(STEER_SKIP_TEXT)
    assert "do B instead" in _denial(loop.answers[-1]) and _receipts(loop) == ["q1"]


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

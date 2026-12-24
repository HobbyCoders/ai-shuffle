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
from fluid.events import SteerDelivered
from fluid.events.ops import Steer

from tests.unit.test_deny_carries_steer import _armed_loop, _pre_tool_use as _request


def _pre_tool_use(call: str, **extra):
    return replace(_request(call, **extra),
                   callback_id=f"{delegated._HOOK_CALLBACK_PREFIX}PreToolUse")


async def _loop(*waiting: Steer):
    loop, mapper = _armed_loop(list(waiting))
    await loop._ensure_session()
    loop._proc = SimpleNamespace(returncode=None, pid=0)
    loop.interrupts, loop.answers = 0, []

    async def interrupt():
        loop.interrupts += 1

    async def write(frame):
        loop.answers.append(frame["response"]["response"])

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

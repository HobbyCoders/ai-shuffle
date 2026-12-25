"""A mid-turn message, "Send now" and Stop in a step that waits for its screen.

After a computer action the last result is held back until the settled screen
is on it (test_step_view.py). The user's message rides that same result.
"""

from __future__ import annotations

import asyncio

import pytest

from fluid.codemode.session import CodeModeSession
from fluid.context.steering import STEER_CUT_TEXT, STEER_SKIP_TEXT
from fluid.engine.native import NativeLoop
from fluid.events.model import Interrupted, SteerDelivered, ToolResult, TurnComplete
from fluid.events.ops import Interrupt, UserTurn
from fluid.messages import Image, Text, ToolResultBlock
from fluid.tools.registry import ToolImage, ToolOutcome, ToolSpec, current_step_view
from tests.unit.test_bundled_bridge_images import PNG_B64
from tests.unit.test_codemode import _run_python
from tests.unit.test_steer_boundary_native import (
    A, B, C, _assert_paired, _calls, _receipts, _results, _Rig, _text,
)


class _Screen:
    """The desktop a call acts on. ``during`` runs while the screen settles."""

    def __init__(self, rig, during=None) -> None:
        self.rig, self.during = rig, during
        self.taken, self.dropped = 0, 0

    async def act(self) -> None:
        current_step_view.get().capture = self.capture

    async def capture(self) -> ToolOutcome:
        self.taken += 1
        try:
            if self.during is not None:
                await self.during()
        except asyncio.CancelledError:
            self.dropped += 1
            raise
        return ToolOutcome(text="shot-7", images=(ToolImage(media_type="image/png", data=PNG_B64),))


def _blocks(messages) -> dict[str, ToolResultBlock]:
    return {b.tool_use_id: b for m in messages for b in m.content if isinstance(b, ToolResultBlock)}


def _said(block) -> str:
    return "".join(c.text for c in block.content if isinstance(c, Text))


async def _copies(rig, call: str) -> list[tuple[str, int]]:
    """(text, images) of ``call``'s result everywhere it exists: the model's
    request, the live event, the event log and the stored transcript."""
    live = _results(rig.events())[call]
    logged = _results(await rig.loop.store.events_since(rig.loop.session_id, 0))[call]
    nodes = await rig.loop.store.load_path(rig.loop.session_id)
    blocks = [_blocks(rig.provider.requests[1])[call]] if len(rig.provider.requests) > 1 else []
    blocks.append(_blocks([n.message for n in nodes])[call])
    return [(_said(b), sum(isinstance(c, Image) for c in b.content)) for b in blocks] + [
        (e.output, len(e.images)) for e in (live, logged)]


def _order(events) -> list[str]:
    return [e.tool_use_id if isinstance(e, ToolResult) else "receipt"
            for e in events if isinstance(e, (ToolResult, SteerDelivered))]


async def test_the_screen_and_the_message_go_on_the_action_that_ran() -> None:
    rig = _Rig([_calls(("1", A), ("2", B), ("3", C)), _text("ok")])
    screen = _Screen(rig)

    async def act():
        await screen.act()
        await rig.steer()

    rig.on_run["a"] = act
    events = await rig.run()

    assert rig.ran == ["a"] and screen.taken == 1
    assert _order(events) == ["1", "receipt", "2", "3"]  # published before the skipped ones
    for text, images in await _copies(rig, "1"):
        assert text.count("do B instead") == 1 and text.count("shot-7") == 1 and images == 1
        assert text.index("a finished") < text.index("do B instead") < text.index("shot-7")
    for call in ("2", "3"):
        assert set(await _copies(rig, call)) == {(STEER_SKIP_TEXT, 0)}
    assert _receipts(events) == ["q1"]
    _assert_paired(rig.provider.requests[1])
    await rig.loop.aclose()


async def test_a_message_that_comes_while_the_screen_settles_starts_nothing() -> None:
    """The first action's message stops the batch; a second one, sent while the
    screen settles, rides the first skipped call."""
    rig = _Rig([_calls(("1", A), ("2", B), ("3", C)), _text("ok")])
    screen = _Screen(rig, during=lambda: rig.steer("and C too", "q2"))

    async def act():
        await screen.act()
        await rig.steer()

    rig.on_run["a"] = act
    events = await rig.run()
    assert rig.ran == ["a"] and screen.taken == 1
    assert _receipts(events) == ["q1", "q2"]
    assert "and C too" in _results(events)["2"].output and "shot-7" in _results(events)["1"].output
    await rig.loop.aclose()


async def test_a_message_that_comes_while_the_result_is_written_loses_no_screen() -> None:
    """The action's result is on its way out when the user writes: the next call
    does not start, and the model still gets the screen, on the action."""
    rig = _Rig([_calls(("1", A), ("2", B)), _text("ok")])
    screen = _Screen(rig)
    rig.on_run["a"] = screen.act
    record = rig.loop._recorder.record

    async def slow(event):
        if isinstance(event, ToolResult) and event.tool_use_id == "1":
            await rig.steer()
        return await record(event)

    rig.loop._recorder.record = slow
    events = await rig.run()

    assert rig.ran == ["a"] and screen.taken == 1
    sent = _blocks(rig.provider.requests[1])
    assert "shot-7" in _said(sent["1"]) and any(isinstance(c, Image) for c in sent["1"].content)
    assert _said(sent["2"]).startswith(STEER_SKIP_TEXT) and "do B instead" in _said(sent["2"])
    assert "shot-7" not in _said(sent["2"])
    assert _receipts(events) == ["q1"]
    await rig.loop.aclose()


@pytest.mark.parametrize("handed_over", [True, False], ids=["on-the-result", "still-waiting"])
@pytest.mark.parametrize("calls", [1, 2])
async def test_send_now_does_not_wait_for_the_screen(handed_over, calls) -> None:
    rig = _Rig([_calls(("1", A), ("2", B))[:4 if calls == 1 else 7] + _calls()[1:], _text("ok")])

    async def press():
        if not handed_over:
            await rig.steer()
        # False: the result has the message already, so there is no step to cut.
        assert await rig.loop.send_steer_now("q1") is not handed_over
        await asyncio.sleep(30)

    screen = _Screen(rig, during=press)

    async def act():
        await screen.act()
        if handed_over:
            await rig.steer()

    rig.on_run["b" if calls == 2 and not handed_over else "a"] = act
    events = await asyncio.wait_for(rig.run(), 3)

    assert (screen.taken, screen.dropped) == (1, 1)
    results = _results(events)  # one result per call
    assert len(results) == calls and not any(r.is_error or r.images for r in results.values())
    assert rig.sent(1).count("do B instead") == 1 and _receipts(events) == ["q1"]
    assert not rig.loop._cut.is_set()
    assert rig.loop.step_cut is None or rig.loop.step_cut.ended  # nothing left for the watchdog
    ends = [e for e in events if isinstance(e, (TurnComplete, Interrupted))]
    assert len(ends) == 1 and isinstance(ends[0], TurnComplete) and len(rig.provider.requests) == 2
    _assert_paired(rig.provider.requests[1])
    await rig.loop.aclose()


async def test_send_now_that_cuts_an_action_takes_no_screen() -> None:
    """An earlier action's screen is not put on the call that was cut."""
    rig = _Rig([_calls(("1", A), ("2", B), ("3", C)), _text("ok")])
    screen = _Screen(rig)
    rig.on_run["a"] = screen.act

    async def hang():
        await rig.steer()
        assert await rig.loop.send_steer_now("q1")
        await asyncio.sleep(30)

    rig.on_run["b"] = hang
    events = await asyncio.wait_for(rig.run(), 3)
    results = _results(events)
    assert screen.taken == 0 and _order(events) == ["1", "2", "receipt", "3"]
    assert results["1"].output == "a finished" and results["2"].output.startswith(STEER_CUT_TEXT)
    assert results["3"].output == STEER_SKIP_TEXT
    await rig.loop.aclose()


@pytest.mark.parametrize("interrupted", [True, False])
async def test_a_stop_finds_the_receipt_of_a_message_on_a_held_back_result(interrupted) -> None:
    """``recall_steer``'s "no" means the log has the receipt, there and then."""
    rig = _Rig([_calls(("1", A)), _text("ok")])
    settling, go_on = asyncio.Event(), asyncio.Event()

    async def settle():
        settling.set()
        await go_on.wait()

    screen = _Screen(rig, during=settle)

    async def act():
        await screen.act()
        await rig.steer()

    rig.on_run["a"] = act
    await rig.loop.submit(UserTurn(content="go"))
    await asyncio.wait_for(settling.wait(), 5)
    assert _receipts(rig.events()) == []
    if interrupted:
        await rig.loop.submit(Interrupt())
    assert not await rig.loop.recall_steer("q1")
    assert _receipts(rig.events()) == ["q1"]
    if not interrupted:
        go_on.set()  # this Stop was not for this turn: it goes on, screen and all
    await asyncio.wait_for(rig.loop.wait_turn(), 3)

    events = rig.events()
    assert _receipts(events) == ["q1"] and "do B instead" in _results(events)["1"].output
    ends = [type(e) for e in events if isinstance(e, (TurnComplete, Interrupted))]
    assert ends == [Interrupted if interrupted else TurnComplete]
    nodes = await rig.loop.store.load_path(rig.loop.session_id)
    stored = _said(_blocks([n.message for n in nodes])["1"])
    assert stored.count("do B instead") == 1 and ("shot-7" in stored) is not interrupted
    await rig.loop.aclose()


@pytest.mark.parametrize("when", ["settling", "writing"])
async def test_a_cancelled_turn_still_writes_the_held_back_result_and_receipt(when) -> None:
    rig = _Rig([_calls(("1", A)), _text("never")])
    reached, release = asyncio.Event(), asyncio.Event()

    async def settle():
        if when == "settling":
            reached.set()
            await asyncio.sleep(30)

    screen = _Screen(rig, during=settle)
    record = rig.loop._recorder.record

    async def slow(event):
        if when == "writing" and isinstance(event, ToolResult):
            reached.set()
            await release.wait()
        return await record(event)

    rig.loop._recorder.record = slow

    async def act():
        await screen.act()
        await rig.steer()

    rig.on_run["a"] = act
    await rig.loop.submit(UserTurn(content="go"))
    await asyncio.wait_for(reached.wait(), 5)
    closing = asyncio.create_task(rig.loop.aclose())
    await asyncio.sleep(0.05)
    release.set()
    await asyncio.wait_for(closing, 5)

    events = rig.events()
    assert _order(events) == ["1", "receipt"] and _receipts(events) == ["q1"]
    for text, images in await _copies(rig, "1"):
        assert text.startswith("a finished") and text.count("do B instead") == 1
        assert images == (when == "writing")


@pytest.mark.parametrize("send_now", [False, True])
async def test_a_code_mode_cell_keeps_its_message_and_screen(send_now) -> None:
    """The action the user wrote during finishes, the cell's later ones are
    refused, and the message and the screen go on the cell's own result. A Send
    now while the screen settles drops the screen only."""
    rig = _Rig([_run_python("from tools.act import act\nfor i in range(3): act()"), _text("ok")])

    async def press():
        if send_now:
            await rig.loop.send_steer_now("q1")
            await asyncio.sleep(30)

    screen, acted = _Screen(rig, during=press), []

    async def act(args, ctx):
        await screen.act()
        acted.append(1)
        if len(acted) == 1:
            await rig.steer()
        return ToolOutcome(text="ok")

    rig.registry.register_builtin(
        ToolSpec(name="act", description="Act.", source="inproc",
                 input_schema={"type": "object", "properties": {}}), act)
    rig.loop = NativeLoop(provider=rig.provider, store=rig.loop.store, model="m", registry=rig.registry,
                          codemode=CodeModeSession(rig.registry), permissions=rig.loop.permissions)
    events = await asyncio.wait_for(rig.run(), 20)
    [outer] = [e for e in events if isinstance(e, ToolResult) and e.name == "run_python"]
    assert len(acted) == 1 and screen.taken == 1 and screen.dropped == send_now
    assert outer.output.count("do B instead") == 1 and _receipts(events) == ["q1"]
    assert ("shot-7" in outer.output, len(outer.images)) == ((False, 0) if send_now else (True, 1))
    await rig.loop.aclose()

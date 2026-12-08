"""A code-mode native chat's close tracks the learner's drain like a JSON-mode one.

Before, ``CodeModeSession.aclose`` awaited the session reflection untracked, so
a close that outlived the host's five-second deadline while only reflection was
left logged ``engine.aclose() timed out`` as a fault, and app shutdown waited
for each chat's reflection in turn instead of under one budget.
"""

from __future__ import annotations

import asyncio
import logging

import pytest
from fluid.codemode import journal
from fluid.codemode.session import CodeModeSession
from fluid.engine.native import NativeLoop
from fluid.store.base import MemoryStore
from fluid.tools.registry import ToolRegistry

from app.core.provider.harness_adapter import HarnessAdapter


class _SlowSynthesizer:
    """A learner whose drain (the reflection call) waits until released."""

    def __init__(self, order: list[str]) -> None:
        self.order = order
        self.release = asyncio.Event()
        self.cancelled = False

    async def drain(self) -> None:
        self.order.append("drain started")
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        self.order.append("drain finished")


class _Kernel:
    def __init__(self, order: list[str]) -> None:
        self.order = order

    async def stop(self) -> None:
        self.order.append("kernel stopped")


def _code_mode_loop(order: list[str]) -> tuple[NativeLoop, _SlowSynthesizer]:
    loop = NativeLoop(provider=None, store=MemoryStore(), model="m", registry=ToolRegistry())
    synth = _SlowSynthesizer(order)
    loop._codemode = CodeModeSession(ToolRegistry(), synthesizer=synth)
    loop._codemode._kernel = _Kernel(order)
    return loop, synth


@pytest.mark.asyncio
async def test_a_close_left_only_with_reflection_is_not_reported_as_a_timeout(caplog):
    order: list[str] = []
    loop, synth = _code_mode_loop(order)
    adapter = HarnessAdapter()
    adapter._engine = loop

    with caplog.at_level(logging.INFO, logger="app.core.provider.harness_adapter"):
        await adapter.disconnect_transport(grace_period=0.2)

    messages = [r.getMessage() for r in caplog.records]
    assert any("reflection is still finishing in the background" in m for m in messages)
    assert not any("timed out" in m for m in messages)
    assert order == ["drain started"]

    # The deadline ended only the wait: the close still finishes, in order.
    synth.release.set()
    await asyncio.wait_for(asyncio.shield(loop._close_task), 2)
    assert order == ["drain started", "drain finished", "kernel stopped"]
    assert not synth.cancelled and loop._codemode._kernel is None


@pytest.mark.asyncio
async def test_shutdown_waits_for_code_mode_reflection_once_not_per_chat():
    order: list[str] = []
    loop, synth = _code_mode_loop(order)

    with journal.deferred_drain_waits():
        await asyncio.wait_for(loop.aclose(), 2)
    # The close stopped the kernel without waiting; reflection is still owed.
    assert "kernel stopped" in order and "drain finished" not in order

    async def release_soon() -> None:
        await asyncio.sleep(0.05)
        synth.release.set()

    releaser = asyncio.create_task(release_soon())
    assert await journal.finish_drains(budget=2) == 0
    await releaser
    assert order[-1] == "drain finished" and not synth.cancelled


@pytest.mark.asyncio
async def test_shutdown_cutting_off_a_waiting_close_still_stops_the_kernel(monkeypatch):
    """An eviction's close already waiting on reflection when shutdown's drain
    budget runs out: the cutoff cancels the drain, and the close still tears
    down the kernel and the bus."""
    order: list[str] = []
    loop, synth = _code_mode_loop(order)
    bus_close = loop.bus.close

    async def noted_bus_close() -> None:
        order.append("bus closed")
        await bus_close()

    monkeypatch.setattr(loop.bus, "close", noted_bus_close)

    closing = asyncio.create_task(loop.aclose())
    for _ in range(100):
        await asyncio.sleep(0.01)
        if journal.close_waiting_on_drain(loop._codemode.learner_drain):
            break
    assert journal.close_waiting_on_drain(loop._codemode.learner_drain)

    assert await journal.finish_drains(budget=0.2) == 1
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(closing, 2)
    assert synth.cancelled
    assert order == ["drain started", "kernel stopped", "bus closed"]
    assert loop._codemode._kernel is None

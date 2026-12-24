"""How a running turn is cut short: "Send now" ends one step, a Stop the turn."""

from __future__ import annotations

import asyncio
import time
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

# How long a turn whose Stop was pressed waits for the Interrupt itself.
STOP_SIGNAL_WAIT_S = 5.0


@dataclass(eq=False)
class StepCut:
    """A cut, from the press until the message is handed over or the turn ends.

    An engine keeps its latest one as ``step_cut``. A host holds on to the very
    object it was given, so it can never mistake a later cut for this one.
    """

    # When the step was told to stop (``time.monotonic``). None while the cut
    # waits for something that finishes by itself: a compaction, or a
    # synchronous Task on its way to the background.
    stopping_since: float | None = None
    # Delegated engine: the CLI was asked to end its turn, so the ``result``
    # that follows ends the step and not this turn.
    interrupt_sent: bool = False
    ended: bool = False

    def stopping(self) -> None:
        if self.stopping_since is None:
            self.stopping_since = time.monotonic()


def live_cut(engine: object) -> StepCut | None:
    """The cut ``engine`` is carrying out right now, if any."""
    cut = getattr(engine, "step_cut", None)
    return cut if isinstance(cut, StepCut) and not cut.ended else None


async def stop_comes_first(engine: Any) -> bool:
    """Whether a Stop ends the turn here, before its next step starts.

    A host records a Stop before it sends the Interrupt, and says so at once
    (``close_dispatch``). What runs then goes on until the Interrupt; the turn
    waits for it here, so nothing else starts and the log has the Stop ahead of
    the turn's end. An Interrupt that never comes ends the turn all the same.
    """
    if getattr(engine, "stop_pressed", False) and not engine._interrupted.is_set():
        with suppress(TimeoutError):
            await asyncio.wait_for(engine._interrupted.wait(), STOP_SIGNAL_WAIT_S)
        engine._interrupted.set()
    return bool(engine._interrupted.is_set())

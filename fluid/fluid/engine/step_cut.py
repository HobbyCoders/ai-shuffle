"""One "Send now": the running step ends early so the user's message is read."""

from __future__ import annotations

import time
from dataclasses import dataclass, field


@dataclass(eq=False)
class StepCut:
    """A cut, from the press until the message is handed over or the turn ends.

    An engine keeps its latest one as ``step_cut``. A host holds on to the very
    object it was given, so it can never mistake a later cut for this one.
    """

    # When the step was told to stop (``time.monotonic``). None while the cut
    # waits for something that finishes by itself: a compaction, a synchronous
    # Task on its way to the background, or the next model call (``outgrown``).
    stopping_since: float | None = None
    # Delegated engine: the CLI was asked to end its turn, so the ``result``
    # that follows ends the step and not this turn.
    interrupt_sent: bool = False
    ended: bool = False
    # Delegated engine: the ids of the messages the user pressed it on, and
    # whether one of them did not fit the answer that could have carried it.
    wanted: set[str] = field(default_factory=set)
    outgrown: bool = False

    def stopping(self) -> None:
        if self.stopping_since is None:
            self.stopping_since = time.monotonic()


def live_cut(engine: object) -> StepCut | None:
    """The cut ``engine`` is carrying out right now, if any."""
    cut = getattr(engine, "step_cut", None)
    return cut if isinstance(cut, StepCut) and not cut.ended else None

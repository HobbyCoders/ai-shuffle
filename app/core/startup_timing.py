"""Local monotonic agent-startup spans; never a cross-worker delivery clock.

One record per reached stage, correlated by session/turn, without prompt content.
An absent stage is not success (refusal, disconnect and failure can end early).
"""
from __future__ import annotations

import contextlib
import contextvars
import logging
import time
from collections.abc import Callable, Iterator

logger = logging.getLogger(__name__)

# Blocking work the options build waits on, summed per kind on the build's own
# thread: repository-lock waits, Git subprocesses, database-pool waits. Set
# only inside ``metered_work``; everywhere else ``record_work`` is a no-op.
_work_meter: contextvars.ContextVar[dict[str, float] | None] = contextvars.ContextVar(
    "startup_work_meter", default=None)


@contextlib.contextmanager
def metered_work() -> Iterator[dict[str, float]]:
    """Sum ``record_work`` calls made inside this block on this thread, in ms."""
    meter: dict[str, float] = {}
    token = _work_meter.set(meter)
    try:
        yield meter
    finally:
        _work_meter.reset(token)


def record_work(kind: str, seconds: float) -> None:
    """Add one ``kind`` wait to the active meter: ``<kind>`` ms and ``<kind>_n``."""
    meter = _work_meter.get()
    if meter is not None:
        meter[kind] = meter.get(kind, 0.0) + seconds * 1000
        meter[kind + "_n"] = meter.get(kind + "_n", 0.0) + 1


class TurnStartupTiming:
    def __init__(self, session_id: str, turn_id: str | None = None,
                 *, clock: Callable[[], float] | None = None):
        # Python 3.12 on Windows uses a 15.6 ms GetTickCount64 clock for
        # monotonic(); perf_counter stays monotonic and uses high-resolution QPC.
        self._clock = clock or time.perf_counter
        self._start = self._previous = self._clock()
        self._session_id = session_id
        self._turn_id = turn_id

    def mark(self, stage: str) -> None:
        now = self._clock()
        logger.info(
            "perf.agent_startup session=%s turn=%s stage=%s elapsed_ms=%.3f stage_ms=%.3f",
            self._session_id, self._turn_id, stage,
            (now - self._start) * 1000, (now - self._previous) * 1000,
        )
        self._previous = now

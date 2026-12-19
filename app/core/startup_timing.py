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
from datetime import datetime, timezone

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


def queue_parts(turn: dict | None, *, now: datetime | None = None) -> dict[str, float]:
    """A turn row's wait before its query generator ran, in ms.

    ``admit`` is ``created_at`` to ``started_at`` (submit to scheduler claim),
    ``dispatch`` is ``started_at`` to ``now`` (claim to generator entry). Wall
    clock against the row's timestamps, so only meaningful for a row written
    on this machine; a missing or unreadable timestamp gives no entry.
    """
    if not isinstance(turn, dict):
        return {}
    now = now or datetime.now(timezone.utc)

    def stamp(value: object) -> datetime | None:
        if isinstance(value, str):
            try:
                value = datetime.fromisoformat(value)
            except ValueError:
                return None
        if not isinstance(value, datetime):
            return None
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)

    created, started = stamp(turn.get("created_at")), stamp(turn.get("started_at"))
    parts: dict[str, float] = {}
    if created and started:
        parts["admit"] = (started - created).total_seconds() * 1000
    if started:
        parts["dispatch"] = (now - started).total_seconds() * 1000
    return parts


class StepTimer:
    """Named consecutive steps of one setup call, in ms (``steps``); measurement only."""

    def __init__(self, clock: Callable[[], float] | None = None):
        self._clock = clock or time.perf_counter
        self._previous = self._clock()
        self.steps: dict[str, float] = {}

    def step(self, name: str) -> None:
        now = self._clock()
        self.steps[name] = self.steps.get(name, 0.0) + (now - self._previous) * 1000
        self._previous = now


class TurnStartupTiming:
    def __init__(self, session_id: str, turn_id: str | None = None,
                 *, clock: Callable[[], float] | None = None):
        # Python 3.12 on Windows uses a 15.6 ms GetTickCount64 clock for
        # monotonic(); perf_counter stays monotonic and uses high-resolution QPC.
        self._clock = clock or time.perf_counter
        self._start = self._previous = self._part_previous = self._clock()
        self._session_id = session_id
        self._turn_id = turn_id
        self._parts: dict[str, float] = {}
        self._details: dict[str, dict[str, float]] = {}

    def detail(self, name: str, values: dict[str, float]) -> None:
        """Attach ``values`` (ms) to the next ``mark`` as ``<name>_parts=k:v,...``."""
        if values:
            self._details[name] = dict(values)

    def part(self, name: str) -> None:
        """End the named step inside the current stage; ``mark`` logs the steps."""
        now = self._clock()
        self._parts[name] = self._parts.get(name, 0.0) + (now - self._part_previous) * 1000
        self._part_previous = now

    def mark(self, stage: str) -> None:
        now = self._clock()
        parts = "".join(
            (" parts=", ",".join(f"{name}:{ms:.1f}" for name, ms in self._parts.items()))
        ) if self._parts else ""
        for name, values in self._details.items():
            parts += f" {name}_parts=" + ",".join(f"{key}:{ms:.1f}" for key, ms in values.items())
        logger.info(
            "perf.agent_startup session=%s turn=%s stage=%s elapsed_ms=%.3f stage_ms=%.3f%s",
            self._session_id, self._turn_id, stage,
            (now - self._start) * 1000, (now - self._previous) * 1000, parts,
        )
        self._previous = self._part_previous = now
        self._parts = {}
        self._details = {}

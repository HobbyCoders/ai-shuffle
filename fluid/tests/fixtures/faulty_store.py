"""A JSONL session store that can refuse, half-commit or hang chosen writes.

The store contract tests run every execution path (native, delegated, ACP)
against it. A fault sits at the store's method boundary, so the store's own
cache and its file always agree; what can disagree is what the engine believes
and announced against what was saved:

- ``refuse``: the call raises before anything changes (a write the store
  turned down: a lost writer lease, a constraint, a full disk caught early).
- ``commit_then_raise``: the write lands, then the call raises, so the caller
  cannot tell whether it was saved (a lost connection after COMMIT).
- ``hang``: the call blocks before writing until the test releases it.

Arm faults with :meth:`FaultyStore.arm`. Each fault fires ``times`` times on
calls whose method matches and whose ``match`` accepts the call's arguments
(everything after ``session_id``), then lets later calls through.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fluid.events.model import Event
from fluid.store.base import SessionNode
from fluid.store.jsonl import JsonlStore

MODES = ("refuse", "commit_then_raise", "hang")
METHODS = ("append", "set_head", "set_cli_session_id", "append_event")


class StoreWriteRefused(RuntimeError):
    """The fault store turned a write down before it changed anything."""


class StoreWriteUnknown(RuntimeError):
    """The fault store saved a write, then failed the call."""


@dataclass
class Fault:
    method: str
    mode: str
    match: Callable[..., bool] = lambda *_args: True
    times: int = 1
    fired: int = 0
    reached: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)

    def __post_init__(self) -> None:
        if self.method not in METHODS:
            raise ValueError(f"unknown store method {self.method!r}")
        if self.mode not in MODES:
            raise ValueError(f"unknown fault mode {self.mode!r}")

    async def before(self) -> None:
        if self.mode == "refuse":
            raise StoreWriteRefused(f"{self.method} refused by the fault store")
        if self.mode == "hang":
            self.reached.set()
            await self.release.wait()

    def after(self) -> None:
        if self.mode == "commit_then_raise":
            raise StoreWriteUnknown(f"{self.method} saved, then failed")


class FaultyStore(JsonlStore):
    """``JsonlStore`` with armable write faults; reads are never faulted."""

    def __init__(self, directory: str | Path, **kw: Any) -> None:
        super().__init__(directory, **kw)
        self.faults: list[Fault] = []

    def arm(self, method: str, mode: str, *, match: Callable[..., bool] | None = None,
            times: int = 1) -> Fault:
        fault = Fault(method, mode, match or (lambda *_args: True), times)
        self.faults.append(fault)
        return fault

    def release_all(self) -> None:
        for fault in self.faults:
            fault.release.set()

    def _take(self, method: str, *args: Any) -> Fault | None:
        for fault in self.faults:
            if fault.method == method and fault.fired < fault.times and fault.match(*args):
                fault.fired += 1
                return fault
        return None

    async def append(self, session_id: str, node: SessionNode) -> None:
        fault = self._take("append", node)
        if fault is not None:
            await fault.before()
        await super().append(session_id, node)
        if fault is not None:
            fault.after()

    async def set_head(self, session_id: str, node_id: str | None) -> None:
        fault = self._take("set_head", node_id)
        if fault is not None:
            await fault.before()
        await super().set_head(session_id, node_id)
        if fault is not None:
            fault.after()

    async def set_cli_session_id(self, session_id: str, cli_session_id: str | None) -> None:
        fault = self._take("set_cli_session_id", cli_session_id)
        if fault is not None:
            await fault.before()
        await super().set_cli_session_id(session_id, cli_session_id)
        if fault is not None:
            fault.after()

    async def append_event(self, session_id: str, event: Event) -> None:
        fault = self._take("append_event", event)
        if fault is not None:
            await fault.before()
        await super().append_event(session_id, event)
        if fault is not None:
            fault.after()

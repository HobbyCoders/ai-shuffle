"""One store contract, run against every execution path.

Fluid saves a session through three engines: the native loop, the delegated
Claude Code loop and the ACP (Antigravity) loop. Each is driven here through a
real turn on :class:`tests.fixtures.faulty_store.FaultyStore`, a JSONL store
that can refuse a write, save it and then fail the call, or hang it. Whatever
the store does, three pairs must agree once the engine has settled:

- **head**: the node the engine builds its next turn on (live), the head the
  store last wrote (saved) and the head a fresh store reads back (reopened);
- **resume handle** (delegated and ACP only): the CLI conversation the engine
  continues next (live: the running CLI's own conversation while it can still
  take a turn, else the handle it would resume) and the one a restarted engine
  reads back (saved);
- **lifecycle**: the turn starts, ends, errors and interrupts the engine
  announced on its bus and the ones a reopened store replays, with exactly one
  end per turn.

While a write hangs, nothing the store has not saved may already have been
announced, and while a resume handle's write hangs no turn end may be saved.

Every case also checks that its fault fired and that the turn finished, so a
case cannot pass by not exercising the fault. Every pair is evaluated before
the case is judged, so a failure names every pair it broke. The engines hold
these pairs by saving through :class:`fluid.engine.recorder.SessionRecorder`.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from fluid.engine.native import NativeLoop
from fluid.events import UserTurn
from fluid.events.bus import EventBus
from fluid.events.model import ErrorEvent, Interrupted, TurnComplete, TurnStarted
from fluid.permissions.engine import PermissionEngine
from fluid.store.jsonl import JsonlStore
from fluid.tools.registry import ToolRegistry

from tests.fixtures.faulty_store import FaultyStore
from tests.unit.test_store_durability import _OneReply

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
FAKE_CLAUDE = str(FIXTURES / "fake_claude.py")
FAKE_ACP = str(FIXTURES / "fake_acp_agent.py")
LIFECYCLE_EVENTS = (TurnStarted, TurnComplete, ErrorEvent, Interrupted)
TERMINAL = (TurnComplete, ErrorEvent, Interrupted)
# The host turns every ErrorEvent into a turn result, so it counts as an end.
END_KINDS = tuple(kind.__name__ for kind in TERMINAL)
LEGS = ("native", "delegated", "acp")
SID = "ses_contract"


def _native(store: FaultyStore, bus: EventBus, tmp_path: Path) -> Any:
    return NativeLoop(provider=_OneReply(), store=store, model="claude-sonnet-5",
                      registry=ToolRegistry(), permissions=PermissionEngine("never_ask"),
                      session_id=SID, bus=bus)


def _delegated(store: FaultyStore, bus: EventBus, tmp_path: Path) -> Any:
    from fluid.engine.delegated import DelegatedLoop

    return DelegatedLoop(store=store, model="claude-fake", claude_cmd=[sys.executable, FAKE_CLAUDE],
                         session_id=SID, bus=bus, cwd=str(tmp_path),
                         env={"FAKE_CLAUDE_SCENARIO": "a"})


def _acp(store: FaultyStore, bus: EventBus, tmp_path: Path) -> Any:
    from fluid.engine.acp.antigravity import AntigravitySpec
    from fluid.engine.acp.loop import AcpLoop

    spec = AntigravitySpec.build(sys.executable, auth_mode="oauth-personal",
                                 home=str(tmp_path / "home"))
    spec.argv = [sys.executable, "-I", FAKE_ACP]  # stands in for ``agy acp``
    assert spec.env is not None
    spec.env.update({"FAKE_ACP_LOG": str(tmp_path / "agent.log"),
                     "FAKE_ACP_STATE": str(tmp_path), "FAKE_ACP_SIGNED_IN": "1"})
    return AcpLoop(store=store, spec=spec, bus=bus, session_id=SID, cwd=str(tmp_path))


BUILD: dict[str, Callable[[FaultyStore, EventBus, Path], Any]] = {
    "native": _native, "delegated": _delegated, "acp": _acp,
}
# The prompt each path's fake answers with one short streamed reply.
PROMPT = {"native": "hello", "delegated": "hello", "acp": "stream"}


# The pairs a case can break. ANNOUNCED_UNSAVED and END_BEFORE_HANDLE are
# looked at while a write hangs; the rest once the turn has settled.
HEAD = "head"  # live, saved and reopened heads are not one node
HANDLE = "resume handle"  # the conversation continued is not the one a restart resumes
LIFECYCLE = "lifecycle"  # announced lifecycle events differ from the stored ones
ONE_END = "one end"  # the turn did not end exactly once
ANNOUNCED_UNSAVED = "announced unsaved"  # out on the bus while its write still hangs
END_BEFORE_HANDLE = "end before handle"  # a turn end saved while its handle's write hangs


@dataclass
class Leg:
    name: str
    loop: Any
    bus: EventBus
    store: FaultyStore
    directory: Path
    waiters: list[asyncio.Future[Any]] = field(default_factory=list)
    broken: dict[str, str] = field(default_factory=dict)

    def check(self, ok: bool, pair: str, message: str) -> None:
        """Record a broken pair; the case is judged once every pair is seen."""
        if not ok:
            self.broken.setdefault(pair, message)

    def verdict(self) -> None:
        detail = "; ".join(f"{pair}: {message}" for pair, message in self.broken.items())
        assert not self.broken, f"broken pairs {sorted(self.broken)}: {detail}"

    async def submit(self) -> None:
        await self.loop.submit(UserTurn(content=PROMPT[self.name]))

    async def settle(self, timeout: float = 30, *, must_finish: bool = True) -> None:
        """Wait for the turn without cancelling it; fail if it never finishes.

        A timeout must not cancel: an engine may shield its terminal write, so
        cancelling a turn stuck on a hung write would wait on that write. A
        turn whose store failed may also end by raising out of its task; the
        contract is judged on what the engine announced and saved, not on how
        its task ended. ``must_finish=False`` is for a look while a write is
        still hung, when a turn blocked on it is right not to finish.
        """
        waiter = asyncio.ensure_future(self.loop.wait_turn())
        self.waiters.append(waiter)
        await asyncio.wait({waiter}, timeout=timeout)
        if not waiter.done():
            if must_finish:
                pytest.fail(f"the {self.name} turn had not finished after {timeout}s")
            return
        if not waiter.cancelled():
            waiter.exception()  # retrieved: the outcome is judged by the pairs

    def live_handle(self) -> str | None:
        """The CLI conversation the engine continues on its next turn.

        A delegated CLI that can still take a turn carries on its own
        conversation (the one it reported) whatever the loop recorded; only a
        fresh CLI resumes ``cli_session_id``.
        """
        loop = self.loop
        if self.name == "delegated" and loop._proc_usable() and loop._surface_cli_session_id:
            return loop._surface_cli_session_id
        return loop.cli_session_id

    def announced(self) -> list[tuple[str, int]]:
        return [(type(e).__name__, e.seq) for e in self.bus.log(SID)
                if isinstance(e, LIFECYCLE_EVENTS)]

    async def stored(self) -> list[tuple[str, int]]:
        reopened = JsonlStore(self.directory)
        try:
            return [(type(e).__name__, e.seq) for e in await reopened.events_since(SID, 0)
                    if isinstance(e, LIFECYCLE_EVENTS)]
        finally:
            reopened.close()

    async def reopened_meta(self) -> Any:
        reopened = JsonlStore(self.directory)
        try:
            return await reopened.get_session(SID)
        finally:
            reopened.close()

    async def terminal_announced(self, timeout: float) -> bool:
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            if any(isinstance(e, TERMINAL) for e in self.bus.log(SID)):
                return True
            await asyncio.sleep(0.02)
        return False

    async def assert_pairs(self) -> None:
        """The three pairs every path must hold once its turn has settled.

        ``saved`` is the store instance the engine writes through; ``reopened``
        is a fresh store on the same files, as a restarted engine sees them.
        """
        live = self.loop._session
        saved = await self.store.get_session(SID)
        reopened = await self.reopened_meta()
        assert live is not None and saved is not None, "the engine never opened its session"
        assert reopened is not None, "the session was never saved"
        self.check((live.head_node_id, saved.head_node_id) == (reopened.head_node_id,) * 2,
                   HEAD, f"live {live.head_node_id}, saved {saved.head_node_id}, "
                         f"reopened {reopened.head_node_id}")
        if self.name != "native":  # the native loop has no CLI conversation to resume
            self.check(self.live_handle() == reopened.cli_session_id, HANDLE,
                       f"live {self.live_handle()}, saved {reopened.cli_session_id}")
        stored = await self.stored()
        announced = self.announced()
        self.check(announced == stored, LIFECYCLE, f"announced {announced}, stored {stored}")
        ends = [kind for kind, _ in stored if kind in END_KINDS]
        self.check(len(ends) == 1, ONE_END, f"the turn ended {ends}")

    def assert_faults_fired(self) -> None:
        unfired = [(f.method, f.mode) for f in self.store.faults if not f.fired]
        assert not unfired, f"armed faults never fired, so the case tested nothing: {unfired}"


@contextlib.asynccontextmanager
async def _leg(name: str, tmp_path: Path):
    store = FaultyStore(tmp_path / "store")
    bus = EventBus()
    leg = Leg(name, BUILD[name](store, bus, tmp_path), bus, store, tmp_path / "store")
    try:
        yield leg
    finally:
        store.release_all()  # never leave a hung write behind the close
        with contextlib.suppress(Exception):
            await asyncio.wait_for(leg.loop.aclose(), 30)
        for waiter in leg.waiters:
            waiter.cancel()
        await asyncio.gather(*leg.waiters, return_exceptions=True)
        store.close()


async def _run(name: str, tmp_path: Path, arm: Callable[[FaultyStore], Any]) -> None:
    async with _leg(name, tmp_path) as leg:
        arm(leg.store)
        await leg.submit()
        await leg.settle()
        leg.assert_faults_fired()
        await leg.assert_pairs()
        leg.verdict()


def _is(*kinds: type) -> Callable[[Any], bool]:
    return lambda event: isinstance(event, kinds)


def _role(role: str) -> Callable[[Any], bool]:
    return lambda node: node.message.role == role


HANDLE_LEGS = ("delegated", "acp")  # the paths that resume a CLI conversation


# ─── Healthy store: the baseline every fault case is measured against ────────


@pytest.mark.parametrize("leg", LEGS)
async def test_a_healthy_store_holds_every_pair(tmp_path, leg) -> None:
    async with _leg(leg, tmp_path) as run:
        await run.submit()
        await run.settle()
        await run.assert_pairs()
        run.verdict()
        stored = [kind for kind, _ in await run.stored()]
        assert stored == ["TurnStarted", "TurnComplete"]


# ─── Lifecycle writes (#1769) ────────────────────────────────────────────────
# A lifecycle event is saved before it is announced: one the store refuses is
# never shown, and the turn still ends once, on an ErrorEvent both sides hold.


@pytest.mark.parametrize("leg", LEGS)
async def test_a_refused_turn_start(tmp_path, leg) -> None:
    await _run(leg, tmp_path, lambda store: store.arm("append_event", "refuse",
                                                      match=_is(TurnStarted)))


@pytest.mark.parametrize("leg", LEGS)
async def test_a_refused_turn_end(tmp_path, leg) -> None:
    await _run(leg, tmp_path, lambda store: store.arm("append_event", "refuse",
                                                      match=_is(TurnComplete)))


# A write that raised is read back before it is judged: a TurnComplete the
# store holds ends the turn, with no ErrorEvent after it.
@pytest.mark.parametrize("leg", LEGS)
async def test_a_turn_end_saved_then_failed(tmp_path, leg) -> None:
    await _run(leg, tmp_path, lambda store: store.arm("append_event", "commit_then_raise",
                                                      match=_is(TurnComplete)))


@pytest.mark.parametrize("leg", LEGS)
async def test_a_hung_turn_end_is_not_announced_before_it_is_saved(tmp_path, leg) -> None:
    await _hang(leg, tmp_path, "append_event", _is(TurnComplete))


# ─── Message writes ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("leg", LEGS)
async def test_a_refused_user_message(tmp_path, leg) -> None:
    await _run(leg, tmp_path, lambda store: store.arm("append", "refuse", match=_role("user")))


# The delegated CLI's conversation is saved as it reports it, so a turn that
# fails afterwards still leaves a restart on the conversation the CLI carried.
@pytest.mark.parametrize("leg", LEGS)
async def test_a_refused_reply(tmp_path, leg) -> None:
    await _run(leg, tmp_path,
               lambda store: store.arm("append", "refuse", match=_role("assistant")))


@pytest.mark.parametrize("leg", LEGS)
async def test_a_reply_saved_then_failed(tmp_path, leg) -> None:
    await _run(leg, tmp_path,
               lambda store: store.arm("append", "commit_then_raise", match=_role("assistant")))


@pytest.mark.parametrize("leg", LEGS)
async def test_a_hung_reply_announces_nothing_unsaved(tmp_path, leg) -> None:
    await _hang(leg, tmp_path, "append", _role("assistant"))


# ─── Resume handle writes (#1776) ────────────────────────────────────────────
# A handle the store does not hold is never the one continued: the delegated
# CLI finishes its turn and is then replaced by one that resumes the saved
# handle; the ACP loop fails the setup and adopts nothing.


@pytest.mark.parametrize("leg", HANDLE_LEGS)
async def test_a_refused_resume_handle(tmp_path, leg) -> None:
    await _run(leg, tmp_path, lambda store: store.arm("set_cli_session_id", "refuse"))


@pytest.mark.parametrize("leg", HANDLE_LEGS)
async def test_a_resume_handle_saved_then_failed(tmp_path, leg) -> None:
    await _run(leg, tmp_path,
               lambda store: store.arm("set_cli_session_id", "commit_then_raise"))


@pytest.mark.parametrize("leg", HANDLE_LEGS)
async def test_a_turn_end_is_not_saved_ahead_of_its_resume_handle(tmp_path, leg) -> None:
    await _hang(leg, tmp_path, "set_cli_session_id", None)


async def _hang(name: str, tmp_path: Path, method: str,
                match: Callable[..., bool] | None) -> None:
    """Hang one write; while it hangs, record what is already out, then let it land.

    What is seen while the write hangs is only recorded: the write is then
    released and the turn must still finish and hold every pair before the case
    is judged, so a mismatch seen in flight cannot hide a turn that never ends.
    """
    async with _leg(name, tmp_path) as run:
        fault = run.store.arm(method, "hang", match=match)
        # Some paths write from inside ``submit`` (session setup), so it runs
        # beside the hung write rather than in front of it.
        submitting = asyncio.create_task(run.submit())
        await asyncio.wait_for(fault.reached.wait(), 30)
        await run.terminal_announced(timeout=2)  # time to announce whatever it will
        if any(kind in END_KINDS for kind, _ in await run.stored()):
            # The turn is not blocked on the write: let it finish its bookkeeping.
            await run.settle(timeout=10, must_finish=False)
        # Nothing the store has not saved may be out already...
        announced, stored = run.announced(), await run.stored()
        run.check(announced == stored, ANNOUNCED_UNSAVED,
                  f"while a write hangs, announced {announced}, stored {stored}")
        # ...and no turn may end on disk while its resume handle is not there.
        if method == "set_cli_session_id":
            stored_ends = [kind for kind, _ in stored if kind in END_KINDS]
            run.check(not stored_ends, END_BEFORE_HANDLE,
                      f"turn end {stored_ends} saved while the resume handle write hangs")
        fault.release.set()
        await asyncio.wait_for(submitting, 30)
        await run.settle()
        run.assert_faults_fired()
        await run.assert_pairs()
        run.verdict()

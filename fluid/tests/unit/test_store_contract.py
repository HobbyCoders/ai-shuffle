"""One store contract, run against every execution path.

Fluid saves a session through three engines: the native loop, the delegated
Claude Code loop and the ACP (Antigravity) loop. Each is driven here through a
real turn on :class:`tests.fixtures.faulty_store.FaultyStore`, a JSONL store
that can refuse a write, save it and then fail the call, or hang it. Whatever
the store does, three pairs must agree once the engine has settled:

- **head**: the node the engine builds its next turn on (live), the head the
  store last wrote (saved) and the head a fresh store reads back (reopened);
- **resume handle** (delegated and ACP only): the CLI conversation the engine
  resumes next (live) and the one a restarted engine reads back (saved);
- **lifecycle**: the turn starts, ends, errors and interrupts the engine
  announced on its bus and the ones a reopened store replays.

While a write hangs, nothing the store has not saved may already have been
announced, and a turn's end may not be saved ahead of the handle it ran on.

Cases a path fails today are marked ``xfail(strict=True)`` with the defect they
show: they are known defects, not intended behaviour, and the strict mark makes
the fix remove the mark.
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
LIFECYCLE = (TurnStarted, TurnComplete, ErrorEvent, Interrupted)
TERMINAL = (TurnComplete, ErrorEvent, Interrupted)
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


@dataclass
class Leg:
    name: str
    loop: Any
    bus: EventBus
    store: FaultyStore
    directory: Path
    waiters: list[asyncio.Future[Any]] = field(default_factory=list)

    async def submit(self) -> None:
        await self.loop.submit(UserTurn(content=PROMPT[self.name]))

    async def settle(self, timeout: float = 30) -> None:
        """Wait for the turn without cancelling it.

        A timeout must not cancel: an engine may shield its terminal write, so
        cancelling a turn stuck on a hung write would wait on that write. A
        turn whose store failed may also end by raising out of its task; the
        contract is judged on what the engine announced and saved, not on how
        its task ended.
        """
        waiter = asyncio.ensure_future(self.loop.wait_turn())
        self.waiters.append(waiter)
        await asyncio.wait({waiter}, timeout=timeout)
        if waiter.done() and not waiter.cancelled():
            waiter.exception()  # retrieved: the outcome is judged by the pairs

    def announced(self) -> list[tuple[str, int]]:
        return [(type(e).__name__, e.seq) for e in self.bus.log(SID) if isinstance(e, LIFECYCLE)]

    async def stored(self) -> list[tuple[str, int]]:
        reopened = JsonlStore(self.directory)
        try:
            return [(type(e).__name__, e.seq) for e in await reopened.events_since(SID, 0)
                    if isinstance(e, LIFECYCLE)]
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
        assert (live.head_node_id, saved.head_node_id) == (reopened.head_node_id,) * 2, (
            f"head: live {live.head_node_id}, saved {saved.head_node_id}, "
            f"reopened {reopened.head_node_id}")
        if self.name != "native":  # the native loop has no CLI conversation to resume
            assert self.loop.cli_session_id == reopened.cli_session_id, (
                f"resume handle: live {self.loop.cli_session_id}, "
                f"saved {reopened.cli_session_id}")
        stored = await self.stored()
        assert self.announced() == stored, "announced lifecycle != stored lifecycle"
        ends = [kind for kind, _ in stored if kind in ("TurnComplete", "ErrorEvent", "Interrupted")]
        assert len(ends) == 1, f"the turn must end exactly once; it ended {ends}"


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
        await leg.assert_pairs()


def _is(*kinds: type) -> Callable[[Any], bool]:
    return lambda event: isinstance(event, kinds)


def _role(role: str) -> Callable[[Any], bool]:
    return lambda node: node.message.role == role


def _xfail(reason: str) -> Any:
    return pytest.mark.xfail(strict=True, reason=reason)


def _cases(table: dict[str, Any]) -> list[Any]:
    """``{leg: None | mark}`` as parametrize ids, keeping legs in LEGS order."""
    return [pytest.param(name, marks=table[name], id=name) if table[name] is not None
            else pytest.param(name, id=name) for name in LEGS if name in table]


# ─── Healthy store: the baseline every fault case is measured against ────────


@pytest.mark.parametrize("leg", _cases(dict.fromkeys(LEGS)))
async def test_a_healthy_store_holds_every_pair(tmp_path, leg) -> None:
    async with _leg(leg, tmp_path) as run:
        await run.submit()
        await run.settle()
        await run.assert_pairs()
        stored = [kind for kind, _ in await run.stored()]
        assert stored == ["TurnStarted", "TurnComplete"]


# ─── Lifecycle writes (#1769) ────────────────────────────────────────────────

ANNOUNCED_FIRST = (
    "#1769: {kind} is announced on the bus before it is saved, so a refused save "
    "leaves the live chat with an event a reopened session never replays")


@pytest.mark.parametrize("leg", _cases({
    "native": _xfail(ANNOUNCED_FIRST.format(kind="TurnStarted")
                     + "; the native turn then ends with no terminal event at all"),
    "delegated": _xfail(ANNOUNCED_FIRST.format(kind="TurnStarted")),
    "acp": _xfail(ANNOUNCED_FIRST.format(kind="TurnStarted")),
}))
async def test_a_refused_turn_start(tmp_path, leg) -> None:
    await _run(leg, tmp_path, lambda store: store.arm("append_event", "refuse",
                                                      match=_is(TurnStarted)))


@pytest.mark.parametrize("leg", _cases(dict.fromkeys(
    LEGS, _xfail(ANNOUNCED_FIRST.format(kind="TurnComplete")))))
async def test_a_refused_turn_end(tmp_path, leg) -> None:
    await _run(leg, tmp_path, lambda store: store.arm("append_event", "refuse",
                                                      match=_is(TurnComplete)))


@pytest.mark.parametrize("leg", _cases(dict.fromkeys(LEGS, _xfail(
    "#1769: a TurnComplete the store saved but whose call then failed is followed by "
    "an ErrorEvent, so the turn ends twice, live and on replay"))))
async def test_a_turn_end_saved_then_failed(tmp_path, leg) -> None:
    await _run(leg, tmp_path, lambda store: store.arm("append_event", "commit_then_raise",
                                                      match=_is(TurnComplete)))


@pytest.mark.parametrize("leg", _cases(dict.fromkeys(LEGS, _xfail(
    "#1769: TurnComplete reaches the bus while its save is still pending; a crash "
    "then loses an end the live chat already showed"))))
async def test_a_hung_turn_end_is_not_announced_before_it_is_saved(tmp_path, leg) -> None:
    await _hang(leg, tmp_path, "append_event", _is(TurnComplete))


# ─── Message writes ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("leg", _cases({
    "native": _xfail("native announces TurnStarted before the user message is saved, "
                     "and a refused save ends the turn with no terminal event at all"),
    "delegated": None, "acp": None,
}))
async def test_a_refused_user_message(tmp_path, leg) -> None:
    await _run(leg, tmp_path, lambda store: store.arm("append", "refuse", match=_role("user")))


@pytest.mark.parametrize("leg", _cases(dict.fromkeys(LEGS)))
async def test_a_refused_reply(tmp_path, leg) -> None:
    await _run(leg, tmp_path, lambda store: store.arm("append", "refuse",
                                                      match=_role("assistant")))


@pytest.mark.parametrize("leg", _cases(dict.fromkeys(LEGS)))
async def test_a_reply_saved_then_failed(tmp_path, leg) -> None:
    await _run(leg, tmp_path, lambda store: store.arm("append", "commit_then_raise",
                                                      match=_role("assistant")))


@pytest.mark.parametrize("leg", _cases(dict.fromkeys(LEGS)))
async def test_a_hung_reply_announces_nothing_unsaved(tmp_path, leg) -> None:
    await _hang(leg, tmp_path, "append", _role("assistant"))


# ─── Resume handle writes (#1776) ────────────────────────────────────────────

HANDLE_LEGS = ("delegated", "acp")


@pytest.mark.parametrize("leg", _cases({
    "delegated": _xfail("#1776: the delegated loop resumes a handle the store refused; the "
                        "background save logs the refusal at debug level only"),
    "acp": _xfail("#1776: the ACP loop adopts the new handle first and hides the refused "
                  "save behind suppress(Exception)"),
}))
async def test_a_refused_resume_handle(tmp_path, leg) -> None:
    await _run(leg, tmp_path, lambda store: store.arm("set_cli_session_id", "refuse"))


@pytest.mark.parametrize("leg", _cases(dict.fromkeys(HANDLE_LEGS)))
async def test_a_resume_handle_saved_then_failed(tmp_path, leg) -> None:
    await _run(leg, tmp_path, lambda store: store.arm("set_cli_session_id", "commit_then_raise"))


@pytest.mark.parametrize("leg", _cases({
    "delegated": _xfail("#1776: the delegated loop saves the turn's end first and its new "
                        "resume handle afterwards, in the background; a crash between them "
                        "resumes the conversation from before the turn"),
    "acp": None,
}))
async def test_a_turn_end_is_not_saved_ahead_of_its_resume_handle(tmp_path, leg) -> None:
    await _hang(leg, tmp_path, "set_cli_session_id", None)


async def _hang(name: str, tmp_path: Path, method: str, match: Callable[..., bool] | None) -> None:
    """Hang one write; while it hangs, check what is already out, then let it land."""
    async with _leg(name, tmp_path) as run:
        fault = run.store.arm(method, "hang", match=match)
        # Some paths write from inside ``submit`` (session setup), so it runs
        # beside the hung write rather than in front of it.
        submitting = asyncio.create_task(run.submit())
        await asyncio.wait_for(fault.reached.wait(), 30)
        await run.terminal_announced(timeout=2)  # time to announce whatever it will
        if any(kind in ("TurnComplete", "ErrorEvent", "Interrupted")
               for kind, _ in await run.stored()):
            # The turn is not blocked on the write: let it finish its bookkeeping.
            await run.settle(timeout=10)
        # Nothing the store has not saved may be out already...
        assert run.announced() == await run.stored(), (
            "announced lifecycle != stored lifecycle while a write hangs")
        # ...and a turn's end may not be saved ahead of the handle it ran on.
        if name != "native" and any(kind in ("TurnComplete", "ErrorEvent", "Interrupted")
                                    for kind, _ in await run.stored()):
            reopened = await run.reopened_meta()
            assert run.loop.cli_session_id == reopened.cli_session_id, (
                f"turn end saved while its resume handle {run.loop.cli_session_id} is not "
                f"(saved: {reopened.cli_session_id})")
        fault.release.set()
        await asyncio.wait_for(submitting, 30)
        await run.settle()
        await run.assert_pairs()

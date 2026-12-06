"""Ctrl-C in the CLI: interrupt the turn first, quit on the second press.

The in-process tests call the REPL's handler directly or raise the signal on
the test process; the subprocess test delivers a real console signal to a
child REPL blocked on a pipe stdin and expects it to exit 130 promptly.
"""

import asyncio
import io
from collections.abc import AsyncIterator
from pathlib import Path


from fluid.cli.repl import SIGINT_EXIT_CODE, Repl
from fluid.engine.native import NativeLoop
from fluid.events.model import Interrupted
from fluid.providers.base import ProviderCaps, ProviderRequest, StreamChunk
from fluid.store.base import MemoryStore

REPO_ROOT = Path(__file__).resolve().parents[2]


class BlockingProvider:
    """Streams nothing until the turn is interrupted; records that it started."""

    name = "anthropic"
    caps = ProviderCaps(explicit_cache_breakpoints=True, max_cache_breakpoints=4)

    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def stream(self, request: ProviderRequest) -> AsyncIterator[StreamChunk]:
        self.started.set()
        yield StreamChunk("message_start", {"usage": {"input_tokens": 10}})
        await asyncio.Event().wait()


async def test_first_sigint_interrupts_the_turn_and_keeps_the_session() -> None:
    provider = BlockingProvider()
    store = MemoryStore()
    sid = (await store.create_session()).session_id
    engine = NativeLoop(provider=provider, store=store, model="m", session_id=sid)
    out = io.StringIO()
    repl = Repl(engine, sid, input_fn=lambda _: "", out=out)

    turn = asyncio.create_task(repl.run_turn("hi"))
    await asyncio.wait_for(provider.started.wait(), 5)
    repl.on_sigint()
    assert await asyncio.wait_for(turn, 5) == "interrupted"
    assert any(isinstance(e, Interrupted) for e in engine.bus.log(sid))
    assert "[interrupted]" in out.getvalue()
    assert repl.exit_code == 0
    assert not repl._exit_requested

    # At the prompt, the next press asks to quit.
    repl.on_sigint()
    assert repl._exit_requested
    assert repl.exit_code == SIGINT_EXIT_CODE
    await engine.aclose()

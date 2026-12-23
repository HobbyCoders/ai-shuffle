"""Starting a turn looks up its worker without holding the event loop."""
import asyncio
import threading

import pytest

from app.core import placement, session_runtime
from app.db import database


@pytest.mark.asyncio
async def test_a_slow_placement_lookup_leaves_the_loop_free(monkeypatch):
    looked_up, release = threading.Event(), threading.Event()

    def slow(row):
        looked_up.set()
        release.wait(5)
        raise RuntimeError("stop here")  # the turn then goes on to claim its run

    monkeypatch.setattr(placement, "resolve_placement", slow)
    monkeypatch.setattr(database, "get_session", lambda sid: {"id": sid, "instance_id": "other"})
    monkeypatch.setattr(session_runtime.turns_db, "wake_cancelled_by_stop", lambda turn: False)
    runtime = session_runtime.SessionRuntime({"id": "t", "session_id": "s", "payload": {}, "kind": "user"})
    turn = asyncio.create_task(runtime.execute())
    try:
        assert await asyncio.wait_for(asyncio.to_thread(looked_up.wait, 5), 6)
        ticks = 0
        for _ in range(5):
            await asyncio.sleep(0.01)
            ticks += 1
        assert ticks == 5 and not turn.done()
    finally:
        turn.cancel()
        release.set()
        await asyncio.gather(turn, return_exceptions=True)

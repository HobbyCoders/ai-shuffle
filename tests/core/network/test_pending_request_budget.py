"""Context reload, request budget and lock regressions for pending recovery."""
import logging

import pytest

from app.db import database, network as store
from app.network import catalog, engine, session_active
from tests.core.network.harness import converge, join
from tests.core.network.test_pending_apply_budget import (  # noqa: F401
    backlog, pending_chunk_delay, pending_semantics_clock, pg_workers, private_cluster,
)
from tests.core.network.test_pending_retry_backoff import stalled_heads, warnings


@pytest.mark.parametrize("use_postgres", [False, True], ids=["shim", "postgres"])
def test_routine_context_reload_preserves_backoff_and_fifth_ready_head(request, use_postgres, monkeypatch, caplog):
    factory = request.getfixturevalue("pg_workers" if use_postgres else "workers")
    worker, blocked, attempts, now = stalled_heads(factory, monkeypatch)
    caplog.set_level(logging.WARNING, logger=engine.__name__)
    with worker.active():
        first = engine.resume_pending()
        assert first.retry == 4 and first._pending_more
        previous = engine.require_context()
        snapshot = engine.load_context(publish=False)
        assert snapshot is not previous and engine.cached_context() is previous
        now[0] = 5
        refreshed = engine.load_context()
        assert refreshed is not previous
        assert refreshed._pending_retries is previous._pending_retries
        second = engine.resume_pending()
        assert second.applied == 1 and second.retry == 0
        assert attempts[4:] == ["good"] and len(warnings(caplog)) == 4
        assert not second._pending_more
        for when, delay in [(30, 60), (90, 120)]:
            now[0] = when
            engine.load_context()
            assert engine.resume_pending().retry == 4
            assert all(retry.delay == delay for retry in engine.require_context()._pending_retries.values())


async def test_duplicate_settle_is_not_refused_for_a_rejected_successor(workers, monkeypatch):
    a, b = workers("sender"), workers("receiver")
    with a.active():
        engine.create_network("Settle")
        database.create_session(session_id="chat", profile_id="default", title="Chat")
        catalog.publish_owned()
    join(a, b)
    converge([a, b])
    with a.active():
        row, _ = session_active._write("chat", False, local=True)
        signed = row["_settled_membership"]
    with b.active():
        assert engine.apply_batch([signed]).rejected == 0
        with store.get_db() as conn:
            # A malformed successor must not change the result of the valid
            # duplicate settle. Actual signed settle production is above.
            store.stash_pending(conn.cursor(), {**signed, "origin_seq": signed["origin_seq"] + 1,
                                                "signature": "invalid"})
        drained = []
        real_drain = engine._apply_pending_chunk

        def drain(*args):
            drained.append(True)
            return real_drain(*args)

        monkeypatch.setattr(engine, "_apply_pending_chunk", drain)
        result = await session_active.handle_dismiss({"session_id": "chat", "is_active": False,
                                                      "settled_membership": signed}, a.device_id)
        assert "dismissed" in result and not drained
        assert engine.resume_pending().rejected == 1

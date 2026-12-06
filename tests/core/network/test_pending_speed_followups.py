"""Speed follow-ups for bounded pending recovery and bulk integration."""
from types import SimpleNamespace

import pytest

from app.network import engine
from tests.core.network.harness import join
from tests.core.network.test_pending_apply_budget import pending_semantics_clock  # noqa: F401


def test_empty_probes_do_not_spend_request_budget(monkeypatch, pending_semantics_clock):
    streams = [(f"origin{i}", 1) for i in range(6)]
    calls, wakes = [], []

    def one(data, ctx, result):
        result._pending_drains.update(streams)

    def chunk(origin, incarnation, ctx, result):
        calls.append(origin)
        if origin == "origin5":
            result.applied += 1
            return True
        return False

    monkeypatch.setattr(engine, "_apply_one", one)
    monkeypatch.setattr(engine, "_apply_pending_chunk", chunk)
    monkeypatch.setattr(engine, "_pending_kick", lambda: wakes.append(True))
    ctx = SimpleNamespace(device_id="me", identity=SimpleNamespace(incarnation=1))
    result = engine.apply_batch([{"collection": "x", "op": "upsert"}], ctx=ctx)
    assert calls == [origin for origin, _ in streams]
    assert result.applied == 1
    assert not result._pending_more and not wakes


@pytest.mark.parametrize("change", ["keyring", "member", "identity"])
def test_context_invalidation_wakes_pending_after_publish(workers, monkeypatch, change):
    a, b = workers("sender"), workers("receiver")
    with a.active():
        engine.create_network("Wake")
    join(a, b)
    wakes = []
    with b.active():
        previous = engine.require_context()
        previous._pending_retries[(a.device_id, 1)] = engine._PendingRetry(1, 600, 999999999)
        if change == "keyring":
            previous.keyring = {}
        elif change == "member":
            previous.members = {}
        else:
            previous.network_id = "previous-network"
        monkeypatch.setattr(engine, "_pending_kick", lambda: wakes.append(engine.cached_context()))
        # Snapshot reads must not invalidate published retries or emit wakes.
        engine.load_context(publish=False)
        assert not wakes and previous._pending_retries
        refreshed = engine.load_context()
        assert wakes == [refreshed] and not refreshed._pending_retries
        engine.load_context()
        assert len(wakes) == 1

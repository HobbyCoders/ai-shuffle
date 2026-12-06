"""Request drain deadlines yield only between chunks; background finishes safely."""
from types import SimpleNamespace


from app.network import engine
from tests.core.network.test_pending_apply_budget import backlog, pg_workers, private_cluster  # noqa: F401


def test_expired_budget_preserves_unvisited_streams(monkeypatch):
    streams = [(f"origin{i}", 1) for i in range(6)]
    now, visited, wakes = [0.0], [], []

    def one(data, ctx, result):
        result._pending_drains.update(streams)

    def chunk(origin, incarnation, ctx, result):
        visited.append(origin)
        result.applied += 1
        now[0] += 0.25
        return True

    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(engine, "_apply_one", one)
    monkeypatch.setattr(engine, "_apply_pending_chunk", chunk)
    monkeypatch.setattr(engine, "_pending_kick", lambda: wakes.append(True))
    ctx = SimpleNamespace(device_id="me", identity=SimpleNamespace(incarnation=1))
    result = engine.apply_batch([{"collection": "x", "op": "upsert"}], ctx=ctx)
    assert visited == ["origin0"]
    assert result.applied == 1 and result._pending_more and wakes == [True]

"""Regression ratchets for issue #264; no real DB, CLI, or worker access."""
import asyncio

import pytest

from app.core.event_gateway import EventGateway
from app.core.git_cache import _GitResultCache


@pytest.fixture
def gateway(monkeypatch):
    result = EventGateway()
    monkeypatch.setattr(result, "_ensure_listener", lambda: None)
    return result


def test_git_cache_bounded_without_periodic_monitor():
    cache = _GitResultCache()
    for i in range(2000):
        cache.put(f"status:{i}", {"untracked": [str(i) + "x" * 20000]})
    assert len(cache._data) <= 256
    assert cache._data.current_bytes <= 8 * 1024 * 1024


def test_git_expiry_releases_payload(monkeypatch):
    import app.core.git_cache as module
    now = [100.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    cache = _GitResultCache()
    cache.put("status:old", {"untracked": ["large"]})
    now[0] += 3
    assert cache.get("status:old", 2) is None
    assert len(cache._data) == 0


def test_git_cache_invalidation_and_falsy_values(monkeypatch):
    import app.core.git_cache as module
    now = [100.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    cache = _GitResultCache()
    cache.put("status:a", False)
    cache.put("status:b", [])
    cache.put("branch:c", "main")
    assert cache.get("status:a", 2) is False
    assert cache.get("status:b", 2) == []
    cache.invalidate_prefix("status:")
    assert cache.memory_stats()["git_cache_entries"] == 1
    now[0] += 301
    assert cache.purge_expired() == 1
    assert len(cache._data) == 0


async def test_retention_metrics_are_observe_only(gateway, monkeypatch):
    from app.core import event_gateway, resource_monitor
    monkeypatch.setattr(event_gateway, "_gateway", gateway)
    queue = gateway.subscribe("sensitive-session-id")
    gateway._dispatch("sensitive-session-id", 20)
    metrics = resource_monitor._retention_metrics()
    assert metrics["event_gateway_pending_ticks"] == 1
    assert metrics["event_gateway_subscribers"] == 1
    assert "sensitive-session-id" not in repr(metrics)
    assert "store_parse_cache_estimated_bytes" in metrics
    await asyncio.sleep(0)
    assert queue.get_nowait() == 20  # observation did not drain the queue
    gateway.unsubscribe("sensitive-session-id", queue)

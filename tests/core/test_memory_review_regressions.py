"""Review regressions for cache usefulness and best-effort counters."""



async def test_collect_metrics_tolerates_unexpected_retention_failure(monkeypatch):
    from app.core import resource_monitor
    def broken():
        raise RuntimeError("counter unavailable")
    monkeypatch.setattr(resource_monitor, "_retention_metrics", broken)
    assert isinstance(await resource_monitor._collect_metrics(), dict)

"""Real turn/store/adapter/pool-eviction lab; no live app or provider access.

Run with pytest -s for tracemalloc and gc ownership evidence. Store/engine
handles are weak: only the adapter and actual lifecycle code may retain them.
"""
import gc
import weakref

import pytest

from app.core.provider import harness_adapter as ha
from app.core.session_pool import SessionPool, SessionState


@pytest.mark.asyncio
async def test_resource_monitor_counts_storeless_adapters_outside_the_pool(monkeypatch):
    """The #2082 leak: a finished turn's adapter, disconnected (no store) and
    out of the pool, stayed alive. The stored-only count read 0 throughout."""
    from app.core import resource_monitor, session_pool
    monkeypatch.setattr(ha.HarnessAdapter, "_instances", weakref.WeakSet())
    pooled, leaked = ha.HarnessAdapter(), ha.HarnessAdapter()
    await leaked.disconnect_transport()
    assert leaked._store is None
    pool = SessionPool(max_size=1)
    pool.put("pooled", SessionState(adapter=pooled, is_connected=True))
    monkeypatch.setattr(session_pool, "_session_pool", pool)
    metrics = await resource_monitor._collect_metrics()
    assert metrics["harness_adapters"] == 2
    assert metrics["harness_adapters_outside_pool"] == 1
    assert metrics["harness_stored_adapters_outside_pool"] == 0
    del leaked
    gc.collect()
    assert (await resource_monitor._collect_metrics())["harness_adapters_outside_pool"] == 0

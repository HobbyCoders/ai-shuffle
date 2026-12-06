"""Lifecycle shutdown shares the query stop deadline and reports unfinished saving (#1305).

The slow step is real: a turn execution whose terminal write blocks a thread,
or a task-persistence flush that blocks a thread, both released by the test.
The route, ``stop_running_sessions`` and ``shutdown_services`` are the real
code; only the stop request itself and external teardown collaborators are
stand-ins.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.api import internal
from app.core import desktop_lifecycle, memory_sync, query_shutdown, session_runtime, startup

BUDGET = 1.0  # Stands in for the 10 s desktop SIGTERM budget.
SETTLE = 2.5  # Stands in for SHUTDOWN_SETTLE_SECONDS (25 s): longer than the budget.


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.delenv("SHUFFLE_SUPERVISOR_STOP_SECONDS", raising=False)
    monkeypatch.setattr(query_shutdown, "_closing_loop", None)
    monkeypatch.setattr(query_shutdown, "_turns", set())
    monkeypatch.setattr(query_shutdown, "_retired", set())
    monkeypatch.setattr(query_shutdown, "configured_stop_budget", lambda environ=None: BUDGET)
    monkeypatch.setattr(desktop_lifecycle, "SHUTDOWN_SETTLE_SECONDS", SETTLE)
    monkeypatch.setattr(desktop_lifecycle, "active_session_ids",
                        lambda: set(session_runtime.active_executions().values()))
    monkeypatch.setattr(internal, "require_desktop", lambda request: None)
    monkeypatch.setattr(internal, "_shutdown_task", None)
    startup.is_shutting_down = False
    session_runtime._executions.clear()
    memory_sync.reset_state()
    yield
    startup.is_shutting_down = False
    session_runtime._executions.clear()
    memory_sync.reset_state()


async def test_pre_stop_reports_an_unfinished_memory_publication(monkeypatch, tmp_path):
    monkeypatch.setattr("app.core.task_persistence.flush", AsyncMock())
    monkeypatch.setattr(memory_sync, "settings", SimpleNamespace(
        agent_memory_sync=True, effective_instance_id="test", effective_data_dir=tmp_path))
    assert memory_sync._queue_publication("project", str(tmp_path), "native")
    with pytest.raises(RuntimeError, match="memory publication"):
        await internal.desktop_stop_sessions(SimpleNamespace())


async def test_idle_pre_stop_still_acknowledges_a_clean_stop(monkeypatch):
    monkeypatch.setattr("app.core.task_persistence.flush", AsyncMock())
    # A default drain inside the stop deadline, so a capture without grace=0 would show.
    monkeypatch.setattr(query_shutdown, "configured_grace_seconds", lambda environ=None: 0.8)
    assert await internal.desktop_stop_sessions(SimpleNamespace()) == {"stopped": True}
    # Pre-stop retires request reads at once (grace=0), not after the default
    # finite-request drain. Measured from the moment the stop captured its
    # deadline (stop_deadline = now + BUDGET - 0.1), not from before the call:
    # a scheduling or GC pause in a long CI worker must not read as a drain.
    stop_began = query_shutdown._stop_deadline - BUDGET + 0.1
    assert query_shutdown._retire_at == pytest.approx(stop_began, abs=1e-6)

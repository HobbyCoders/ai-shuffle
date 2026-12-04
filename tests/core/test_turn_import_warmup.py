"""The first turn after a start no longer pays for importing the tool servers:
the app imports them on a worker thread shortly after startup."""

import asyncio
import importlib
import inspect
import sys

import pytest

from app.core import query_options


def test_every_warm_module_exists_and_is_what_the_build_imports():
    """A renamed module would make the warm-up a silent no-op, so each name
    must import and must also appear in the options build that uses it."""
    source = inspect.getsource(query_options)
    for name in query_options.TURN_WARM_MODULES:
        importlib.import_module(name)
        assert f"from {name} import" in source, name


def test_warm_turn_imports_loads_the_modules(monkeypatch):
    for name in query_options.TURN_WARM_MODULES:
        monkeypatch.delitem(sys.modules, name, raising=False)
    query_options.warm_turn_imports()
    for name in query_options.TURN_WARM_MODULES:
        assert name in sys.modules, name


def test_warm_turn_imports_survives_a_failing_import(monkeypatch):
    imported = []

    def fake_import(name):
        imported.append(name)
        if name == query_options.TURN_WARM_MODULES[0]:
            raise ImportError("boom")

    monkeypatch.setattr(importlib, "import_module", fake_import)
    query_options.warm_turn_imports()
    assert imported == list(query_options.TURN_WARM_MODULES)


@pytest.mark.asyncio
async def test_warm_up_waits_then_runs_off_the_event_loop(monkeypatch):
    import threading

    loop_thread = threading.get_ident()
    ran_on = []
    monkeypatch.setattr(query_options, "warm_turn_imports", lambda: ran_on.append(threading.get_ident()))

    task = asyncio.create_task(query_options.warm_turn_imports_after_start(delay_seconds=0.2))
    await asyncio.sleep(0.05)
    assert ran_on == []  # still inside the delay: startup is left alone
    await task
    assert len(ran_on) == 1 and ran_on[0] != loop_thread


@pytest.mark.asyncio
async def test_shutdown_during_the_delay_cancels_cleanly(monkeypatch):
    ran = []
    monkeypatch.setattr(query_options, "warm_turn_imports", lambda: ran.append(1))
    task = asyncio.create_task(query_options.warm_turn_imports_after_start())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ran == []


def test_lifespan_starts_the_warm_up():
    from app import main

    source = inspect.getsource(main)
    assert "warm_turn_imports_after_start()" in source

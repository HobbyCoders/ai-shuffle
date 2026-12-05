"""The first turn after a start no longer pays for importing the tool servers:
the app imports them on a worker thread shortly after startup."""

import asyncio
import importlib
import importlib.util
import inspect

import pytest

from app.core import query_options


# The modules whose first import was measured in the first turn's options build.
MEASURED = {
    "app.mcp.ai_tools_sdk",
    "app.mcp.builtin_tools",
    "app.mcp.app_config_sdk",
    "app.mcp.vault_sdk",
}


def test_every_warm_module_exists_and_is_what_the_build_imports():
    """A renamed module would make the warm-up a silent no-op, and a dropped
    one would put its cold import back on the first turn."""
    assert set(query_options.TURN_WARM_MODULES) == MEASURED
    source = inspect.getsource(query_options)
    for name in query_options.TURN_WARM_MODULES:
        assert importlib.util.find_spec(name) is not None, name
        assert f"from {name} import" in source, name


def test_warm_turn_imports_imports_every_module_past_a_failure(monkeypatch):
    # import_module is faked: re-importing the real modules here would leave
    # second copies behind for later tests that patch them.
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

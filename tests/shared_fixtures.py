"""Pytest fixtures copied across several test files, kept in one place.

A plain module, not a conftest: a test file opts in by importing the fixtures
it wants, e.g. ``from tests.shared_fixtures import pin_runner  # noqa: F401``.
An imported ``autouse`` fixture applies to every test in the importing file.
"""
import asyncio

import pytest

from app.core.config import settings

# The install id ``pin_runner`` gives this process.
LOCAL_ME = "local-me"


def seed_session(session_id, **kwargs):
    """Explicit setup for a real session; never intercept an event writer.

    Setup helpers may share a chat, so preserve a row already created by the
    test. Callers must invoke this before the operation under test, not to
    recover a missing row after deletion.
    """
    from app.db import sessions

    row = sessions.get_session(session_id)
    if row is not None:
        return row
    kwargs.setdefault("profile_id", None)
    return sessions.create_session(session_id=session_id, **kwargs)


def own_generation_tasks():
    """The fal job tasks of the running test. The app keeps them in one set per
    process, so one another test left behind belongs to a loop that is gone."""
    from app.core import generation_jobs

    return [task for task in generation_jobs._tasks if task.get_loop() is asyncio.get_running_loop()]


async def end_generation_jobs():
    """For a fixture's teardown: end what the test's fal jobs still do, and forget them."""
    from app.core import generation_jobs as jobs

    while own := own_generation_tasks():
        for task in own:
            task.cancel()
        await asyncio.gather(*own, return_exceptions=True)
        await asyncio.sleep(0)  # gather does not yield for finished tasks, and they leave the set in a callback
    for state in (jobs._tasks, jobs._showing, jobs._buying, jobs._following, jobs._waiting, jobs._look_now, jobs._submitting,
                  jobs._held_back, jobs._unwanted, jobs._left):
        state.clear()


@pytest.fixture(autouse=True)
def pin_runner(monkeypatch):
    """Pin ``settings.effective_instance_id`` to ``LOCAL_ME``."""
    monkeypatch.setattr(
        type(settings), "effective_instance_id", property(lambda self: LOCAL_ME)
    )


@pytest.fixture(autouse=True)
def reset_backfill_memo():
    """Drop history_backfill's per-process memo before and after each test."""
    from app.core import history_backfill

    history_backfill._reset_memo()
    yield
    history_backfill._reset_memo()


@pytest.fixture(autouse=True)
def clean_task_registry():
    """Keep the global task_registry isolated per test."""
    from app.core.task_registry import task_registry

    task_registry.reset_all()
    yield
    task_registry.reset_all()


@pytest.fixture(autouse=True)
def foreign_keys_off(test_db):
    """Run on the shared conftest DB with foreign keys off: the importing
    tests seed rows without their FK parents."""
    test_db.execute("PRAGMA foreign_keys = OFF")

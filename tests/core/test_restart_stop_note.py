"""A task the server's shutdown stopped is named once in its parent's next turn.

A graceful shutdown stops every background task and wakes nobody (a wake
per parked chat would cost a model turn on every restart and app update), so
before this the parent never learned its task had ended and went on waiting
for it. The task's own ``background_tasks`` row now owes one note; the
parent's next turn carries it, whatever started that turn, and later turns do
not. A task the user stopped owes nothing.
"""
from __future__ import annotations

import pytest

from app.core.task_registry import SERVER_SHUTDOWN_REASON, SERVER_SHUTDOWN_SUMMARY
from app.db import background_tasks, database
from tests.core import test_native_scripted_provider_app as native_fixture
from tests.core.test_native_scripted_provider_app import (  # noqa: F401 — fixtures
    Messages,
    NativeRun,
    _isolated_home,
    _resume,
    fps,
)

provider = native_fixture.provider
NOTE = "The app restarted and stopped these background tasks"


@pytest.fixture
def chat(mock_db):
    database.create_profile("agent", "Agent", None, {"model": "sonnet"})
    database.create_session("parked-chat", "agent")
    return "parked-chat"


def _task(session_id, task_id, status, *, reason=None, summary=None, title="npm run build"):
    """The snapshot ``task_registry`` persists, as its persistence queue writes it."""
    background_tasks.upsert_background_task({
        "task_id": task_id, "session_id": session_id, "kind": "shell",
        "title": title, "status": status, "reason": reason, "summary": summary,
        "terminal_notified": status != "running",
        "started_at": "2026-12-04T10:00:00+00:00", "updated_at": "2026-12-04T10:05:00+00:00",
    })


def _stopped_by_shutdown(session_id, task_id, **kw):
    _task(session_id, task_id, "running", **kw)
    _task(session_id, task_id, "killed", reason=SERVER_SHUTDOWN_REASON,
          summary=SERVER_SHUTDOWN_SUMMARY, **kw)


def _user_text(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    return "".join(block.get("text", "") for block in content or [] if isinstance(block, dict))


@pytest.mark.asyncio
async def test_the_next_turn_names_a_shutdown_stopped_task_once(monkeypatch, tmp_path, provider, chat):
    _stopped_by_shutdown(chat, "build-1")
    # A Stop the user pressed stays silent.
    _task(chat, "user-1", "running", title="flaky-suite-run")
    _task(chat, "user-1", "killed", reason="user_stopped", summary="Stopped by the user.",
          title="flaky-suite-run")

    provider.script(Messages.text("one"), Messages.text("two"))
    async with NativeRun(monkeypatch, tmp_path, provider) as run:
        run.options.extra["app_session_id"] = chat
        await run.turn("is the build done?")
        # The persistence queue may write the same terminal snapshot again.
        _task(chat, "build-1", "killed", reason=SERVER_SHUTDOWN_REASON, summary=SERVER_SHUTDOWN_SUMMARY)
        await run.turn("and now?")

    first, second = (_user_text(r.body["messages"][-1]) for r in provider.requests)
    assert first.startswith("is the build done?")
    assert NOTE in first
    assert "npm run build (shell, id build-1)" in first
    assert "id user-1" not in first and "flaky-suite-run" not in first
    assert NOTE not in second
    assert background_tasks.owed_restart_notes(chat) == []


@pytest.mark.asyncio
async def test_a_turn_that_never_reached_the_model_leaves_the_note_owed(
    monkeypatch, tmp_path, provider, chat
):
    """Accepting the turn is not delivery: a request the provider refused
    (or a CLI that never started) must not use the note up."""
    _stopped_by_shutdown(chat, "build-1")
    provider.script(*[fps.error_reply(529, "Overloaded") for _ in range(3)], Messages.text("ok"))
    async with NativeRun(monkeypatch, tmp_path, provider) as run:
        run.options.extra["app_session_id"] = chat
        failed = await run.turn("is the build done?")
        assert failed[-1].is_error
        assert [r["task_id"] for r in background_tasks.owed_restart_notes(chat)] == ["build-1"]
        await run.turn("try again")

    assert NOTE in _user_text(provider.requests[-1].body["messages"][-1])
    assert background_tasks.owed_restart_notes(chat) == []


@pytest.mark.asyncio
async def test_a_retry_after_the_restart_carries_the_note(monkeypatch, tmp_path, provider, chat):
    """A turn failed before the restart; the update stopped a task; the
    user's Retry replays the saved request and must still learn of it."""
    provider.script(*[fps.error_reply(529, "Overloaded") for _ in range(3)], Messages.text("ok"))
    async with NativeRun(monkeypatch, tmp_path, provider) as run:
        run.options.extra["app_session_id"] = chat
        failed = await run.turn("start the build")
        assert failed[-1].is_error
        _stopped_by_shutdown(chat, "build-1")
        await _resume(run)

    assert NOTE in str(provider.requests[-1].body["messages"])
    assert NOTE not in str(provider.requests[0].body["messages"])
    assert background_tasks.owed_restart_notes(chat) == []


@pytest.mark.asyncio
async def test_a_retry_of_a_refused_turn_does_not_repeat_the_note(
    monkeypatch, tmp_path, provider, chat
):
    """The refused turn stored the note in its user message; the Retry
    replays it and must not append a second copy."""
    _stopped_by_shutdown(chat, "build-1")
    provider.script(*[fps.error_reply(529, "Overloaded") for _ in range(3)], Messages.text("ok"))
    async with NativeRun(monkeypatch, tmp_path, provider) as run:
        run.options.extra["app_session_id"] = chat
        failed = await run.turn("is the build done?")
        assert failed[-1].is_error
        await _resume(run)

    assert str(provider.requests[-1].body["messages"]).count(NOTE) == 1
    assert background_tasks.owed_restart_notes(chat) == []


@pytest.mark.asyncio
async def test_a_retry_of_a_refused_oversized_prompt_still_carries_the_note(
    monkeypatch, tmp_path, provider, chat
):
    """An oversized prompt renders as a preview stub, which drops the note
    stored at its end; the Retry must send the note again."""
    _stopped_by_shutdown(chat, "build-1")
    provider.script(*[fps.error_reply(529, "Overloaded") for _ in range(3)], Messages.text("ok"))
    async with NativeRun(monkeypatch, tmp_path, provider) as run:
        run.options.extra["app_session_id"] = chat
        failed = await run.turn("build log:\n" + "x" * 26_000)
        assert failed[-1].is_error
        await _resume(run)

    sent = str(provider.requests[-1].body["messages"])
    assert "large user attachment" in sent
    assert NOTE in sent
    assert background_tasks.owed_restart_notes(chat) == []


def test_every_owed_task_is_named_at_once(chat):
    for n in range(64):
        _stopped_by_shutdown(chat, f"worker-{n}")
    assert len(background_tasks.owed_restart_notes(chat)) == 64


def test_only_a_shutdown_stop_owes_the_note_and_a_resumed_task_drops_it(chat):
    _stopped_by_shutdown(chat, "worker-1")
    _task(chat, "done-1", "running")
    _task(chat, "done-1", "completed", summary="ok")
    _task(chat, "user-1", "running")
    _task(chat, "user-1", "killed", reason="user_stopped")
    assert [row["task_id"] for row in background_tasks.owed_restart_notes(chat)] == ["worker-1"]

    # A worker resumed after the restart is running again: no note is owed,
    # and none comes back when it finishes.
    _task(chat, "worker-1", "running")
    assert background_tasks.owed_restart_notes(chat) == []
    _task(chat, "worker-1", "completed", summary="finished after all")
    assert background_tasks.owed_restart_notes(chat) == []
    # A terminal row rewritten (the persistence queue repeats snapshots) keeps
    # its answer either way.
    _task(chat, "user-1", "killed", reason=SERVER_SHUTDOWN_REASON)
    assert background_tasks.owed_restart_notes(chat) == []

    # A task first written already stopped (its running snapshot coalesced away).
    _task(chat, "late-1", "killed", reason=SERVER_SHUTDOWN_REASON)
    assert [row["task_id"] for row in background_tasks.owed_restart_notes(chat)] == ["late-1"]
    background_tasks.clear_restart_notes(chat, ["late-1"])
    assert background_tasks.owed_restart_notes(chat) == []

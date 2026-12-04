"""The background lifecycle against a failing store (#1769, #1812).

A task counts as finished only once the store holds its ending: one the store
turns down keeps the task pending, in memory as in the log, and is saved
again, never twice. A failed read of the lifecycle log is tried again a
bounded number of times instead of being taken as read.
"""

from __future__ import annotations

import asyncio
import time

import pytest

import fluid.engine.background as background_mod
from fluid.events import (
    BackgroundTaskFinished,
    SessionParked,
    SessionWoken,
    SubagentEvent,
    UserTurn,
)
from fluid.tools.registry import BackgroundTaskReceipt
from tests.fixtures.faulty_store import FaultyStore
from tests.unit.test_background_rehydrate import SID, _emitted, _loop, _rehydrate, _store_with, _sub
from tests.unit.test_tool_loop import ScriptedProvider, _text


def _ending(task_id: str, kind: str = "finished"):
    def match(event) -> bool:
        return (isinstance(event, SubagentEvent) and event.task_id == task_id
                and event.kind == kind)
    return match


async def _stored(store, task_id: str) -> list[SubagentEvent]:
    return [e for e in await store.events_since(SID, 0)
            if isinstance(e, SubagentEvent) and e.task_id == task_id]


async def _until(predicate, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.005)


@pytest.fixture
def quick_retry(monkeypatch):
    monkeypatch.setattr(background_mod, "_BACKGROUND_STORE_RETRY_BASE_SECONDS", 0.01)


async def _started(tmp_path, task_id: str = "job", **loop_kw):
    store = FaultyStore(tmp_path)
    await store.create_session(SID)
    loop = _loop(store, **loop_kw)
    await loop._background_task_started(BackgroundTaskReceipt(task_id=task_id))
    return store, loop


# ─── a task's ending (#1769) ─────────────────────────────────────────────────


async def test_a_refused_ending_keeps_the_task_pending_until_it_is_saved(
    tmp_path, quick_retry,
) -> None:
    provider = ScriptedProvider([_text("picked it up")])
    store, loop = await _started(tmp_path, provider=provider)
    fault = store.arm("append_event", "refuse", match=_ending("job"))

    # The host's submission does not fail: the engine owns the retry.
    await loop.submit(BackgroundTaskFinished(task_id="job", summary="the result", wake=True))

    assert fault.fired == 1
    assert "job" in loop._background_pending
    assert "job" not in loop._background_terminal
    assert loop._background_completions == {}
    assert [e.kind for e in _emitted(loop, "job")] == ["started"]
    assert [e.kind for e in await _stored(store, "job")] == ["started"]

    # The timer saves it, and only then is the parent woken with the result.
    await _until(lambda: "job" in loop._background_terminal)
    await loop.wait_turn()

    assert "job" not in loop._background_pending
    assert loop._background_unsaved == {}
    assert [e.kind for e in _emitted(loop, "job")] == ["started", "finished"]
    assert [e.kind for e in await _stored(store, "job")] == ["started", "finished"]
    woken = [e for e in loop.bus.log(SID) if isinstance(e, SessionWoken)]
    assert [w.task_ids for w in woken] == [("job",)]
    assert any("the result" in r.messages[-1].text() for r in provider.requests)
    await loop.aclose()


async def test_a_turn_ending_while_the_ending_is_unsaved_parks_on_the_task(tmp_path) -> None:
    provider = ScriptedProvider([_text("still waiting")])
    store, loop = await _started(tmp_path, provider=provider)
    store.arm("append_event", "refuse", match=_ending("job"), times=99)
    await loop.submit(BackgroundTaskFinished(task_id="job", wake=False))

    await loop.submit(UserTurn(content="status?"))
    await loop.wait_turn()

    # Memory says what the log says: the task is still running.
    parked = [e for e in loop.bus.log(SID) if isinstance(e, SessionParked)]
    assert [p.pending_task_ids for p in parked] == [("job",)]
    await loop.aclose()


async def test_an_ending_held_past_its_retries_is_saved_by_the_next_step(
    tmp_path, quick_retry,
) -> None:
    store, loop = await _started(tmp_path)
    fault = store.arm("append_event", "refuse", match=_ending("job"),
                      times=background_mod._BACKGROUND_STORE_MAX_ATTEMPTS)

    await loop.submit(BackgroundTaskFinished(task_id="job", wake=False))
    await _until(lambda: fault.fired == background_mod._BACKGROUND_STORE_MAX_ATTEMPTS)
    await _until(lambda: loop._background_store_retry is None and (
        loop._background_store_retry_task is None or loop._background_store_retry_task.done()))

    # Out of timer tries, still held and still pending.
    assert loop._background_unsaved["job"].attempts == background_mod._BACKGROUND_STORE_MAX_ATTEMPTS
    assert "job" in loop._background_pending

    # Any later lifecycle step tries again.
    await loop._background_task_started(BackgroundTaskReceipt(task_id="other"))

    assert "job" in loop._background_terminal and "job" not in loop._background_pending
    assert loop._background_unsaved == {}
    assert [e.kind for e in await _stored(store, "job")] == ["started", "finished"]
    await loop.aclose()


class _Unreadable:
    """Make ``store.events_since`` fail while ``down`` is set: a write that
    raised can then not be read back, so the recorder judges it UNKNOWN."""

    def __init__(self, store, monkeypatch) -> None:
        self.down = True
        real = store.events_since

        async def events_since(session_id, seq):
            if self.down:
                raise RuntimeError("store unreachable")
            return await real(session_id, seq)

        monkeypatch.setattr(store, "events_since", events_since)


# These two drive each try by hand; the timer (0.5 s) never fires in time.


async def test_an_unknown_ending_is_read_back_and_never_stored_twice(
    tmp_path, monkeypatch,
) -> None:
    provider = ScriptedProvider([_text("picked it up")])
    store, loop = await _started(tmp_path, provider=provider)
    # The store saves the ending, then fails the call, and cannot be read back.
    store.arm("append_event", "commit_then_raise", match=_ending("job"))
    reads = _Unreadable(store, monkeypatch)

    await loop.submit(BackgroundTaskFinished(task_id="job", summary="42", wake=True))

    held = loop._background_unsaved["job"]
    assert held.unknown_seq is not None
    assert "job" in loop._background_pending
    assert loop._background_completions == {}

    # Unreadable still: the next try reads back again rather than rewriting.
    await _rehydrate(loop)
    assert loop._background_unsaved["job"].unknown_seq == held.unknown_seq
    assert loop._background_unsaved["job"].attempts == 2
    assert "job" in loop._background_pending

    reads.down = False
    await _rehydrate(loop)
    await loop.wait_turn()

    assert [e.kind for e in await _stored(store, "job")] == ["started", "finished"]
    assert "job" in loop._background_terminal and "job" not in loop._background_pending
    assert loop._background_unsaved == {}
    # Owed and delivered once, as for an ending saved at the first try.
    woken = [e for e in loop.bus.log(SID) if isinstance(e, SessionWoken)]
    assert [w.task_ids for w in woken] == [("job",)]
    assert any("42" in r.messages[-1].text() for r in provider.requests)
    await loop.aclose()


async def test_an_unknown_ending_the_store_lacks_is_written_again(
    tmp_path, monkeypatch,
) -> None:
    store, loop = await _started(tmp_path)
    store.arm("append_event", "refuse", match=_ending("job"))
    reads = _Unreadable(store, monkeypatch)
    await loop.submit(BackgroundTaskFinished(task_id="job", wake=False))
    assert loop._background_unsaved["job"].unknown_seq is not None

    reads.down = False
    await _rehydrate(loop)

    assert "job" in loop._background_terminal
    assert [e.kind for e in await _stored(store, "job")] == ["started", "finished"]
    assert [e.kind for e in _emitted(loop, "job")] == ["started", "finished"]
    await loop.aclose()


async def test_a_refused_early_completion_is_still_held_for_the_receipt(tmp_path) -> None:
    store = FaultyStore(tmp_path)
    await store.create_session(SID)
    loop = _loop(store)
    store.arm("append_event", "refuse", match=_ending("job", "completion_pending"))

    await loop.submit(BackgroundTaskFinished(task_id="job", status="failed", wake=False))
    assert "job" in loop._background_early

    await loop._background_task_started(BackgroundTaskReceipt(task_id="job"))

    assert "job" in loop._background_terminal and "job" not in loop._background_pending
    assert [e.kind for e in await _stored(store, "job")] == ["started", "failed"]
    await loop.aclose()


async def test_close_cancels_the_store_retry_and_survives_a_refused_park(tmp_path) -> None:
    store, loop = await _started(tmp_path)
    store.arm("append_event", "refuse", match=_ending("job"))
    store.arm("append_event", "refuse", match=lambda e: isinstance(e, SessionParked))
    await loop.submit(BackgroundTaskFinished(task_id="job", wake=False))
    retry = loop._background_store_retry
    assert retry is not None

    await loop.aclose()

    assert retry.cancelled() and loop._background_store_retry is None
    assert not [e for e in loop.bus.log(SID) if isinstance(e, SessionParked)]
    # Closed: nothing schedules another try.
    loop._schedule_background_store_retry(1)
    assert loop._background_store_retry is None


# ─── reading the log (#1812) ─────────────────────────────────────────────────


def _failing_reads(monkeypatch, failures: int) -> list[int]:
    reads: list[int] = []
    real = background_mod.iter_events_of_class

    def flaky(*args, **kwargs):
        reads.append(1)
        if len(reads) <= failures:
            raise RuntimeError("store unreachable")
        return real(*args, **kwargs)

    monkeypatch.setattr(background_mod, "iter_events_of_class", flaky)
    return reads


async def test_a_failed_read_is_tried_again_and_delivers_the_owed_wake(
    monkeypatch, quick_retry,
) -> None:
    store = await _store_with(
        _sub("owed", "started"),
        _sub("owed", "finished", summary="the result", wake=True),
    )
    provider = ScriptedProvider([_text("picked it up")])
    loop = _loop(store, provider=provider)
    reads = _failing_reads(monkeypatch, failures=1)

    await _rehydrate(loop)
    assert loop._background_rehydrated is False
    assert loop._background_completions == {}

    # No step comes; the timer reads it again and wakes the parent.
    await _until(lambda: any(isinstance(e, SessionWoken) for e in loop.bus.log(SID)))
    await loop.wait_turn()

    assert len(reads) == 2 and loop._background_rehydrated is True
    woken = [e for e in loop.bus.log(SID) if isinstance(e, SessionWoken)]
    assert [w.task_ids for w in woken] == [("owed",)]
    assert any("the result" in r.messages[-1].text() for r in provider.requests)
    await loop.aclose()


async def test_the_next_step_reads_again_and_merges_with_memory(monkeypatch) -> None:
    store = await _store_with(_sub("old", "started"))
    loop = _loop(store)
    reads = _failing_reads(monkeypatch, failures=1)

    # A task starts while the log cannot be read.
    await loop._background_task_started(BackgroundTaskReceipt(task_id="new"))
    assert set(loop._background_pending) == {"new"}

    await _rehydrate(loop)

    assert len(reads) == 2
    assert set(loop._background_pending) == {"old", "new"}
    await loop.aclose()


async def test_reads_stop_after_the_bounded_tries(monkeypatch) -> None:
    loop = _loop(await _store_with(_sub("old", "started")))
    reads = _failing_reads(monkeypatch, failures=99)

    for _ in range(background_mod._BACKGROUND_STORE_MAX_ATTEMPTS + 2):
        await _rehydrate(loop)

    assert len(reads) == background_mod._BACKGROUND_STORE_MAX_ATTEMPTS
    assert loop._background_rehydrated is True
    # Memory carries on.
    await loop._background_task_started(BackgroundTaskReceipt(task_id="t1"))
    assert "t1" in loop._background_pending
    await loop.aclose()


async def test_a_read_tried_again_keeps_the_guard_of_a_held_early_completion(
    monkeypatch,
) -> None:
    # An early completion arrives while the log cannot be read: its row is
    # saved and its op, with the host's incarnation guard, held. The host
    # then restarts the task under the same id, so that result is stale.
    # The read the new receipt brings must keep the held op, not rebuild an
    # unguarded one from the row that would retire the new run.
    store = await _store_with()
    loop = _loop(store)
    _failing_reads(monkeypatch, failures=1)
    current = True
    await loop.submit(BackgroundTaskFinished(
        task_id="mon", summary="old result", wake=False, is_current=lambda: current))
    assert "mon" in loop._background_early
    assert [e.kind for e in await _stored(store, "mon")] == ["completion_pending"]

    current = False
    await loop._background_task_started(BackgroundTaskReceipt(task_id="mon"))

    assert "mon" in loop._background_pending and "mon" not in loop._background_terminal
    assert [e.kind for e in await _stored(store, "mon")] == ["completion_pending", "started"]
    await loop.aclose()


async def test_a_retry_due_while_the_last_pass_runs_is_run_after_it(
    tmp_path, monkeypatch, quick_retry,
) -> None:
    # The timer's read recovers two completions; the store refuses both
    # endings. Saving them again in the same pass, a is refused once more
    # and b's write is slow: a's next try comes due meanwhile, and runs once
    # the pass ends, with no lifecycle step to prompt it.
    store = await _store_with(
        _sub("a", "started"), _sub("a", "completion_pending", status="finished", wake=False),
        _sub("b", "started"), _sub("b", "completion_pending", status="finished", wake=False),
        store=FaultyStore(tmp_path),
    )
    loop = _loop(store)
    _failing_reads(monkeypatch, failures=1)
    refused = store.arm("append_event", "refuse", match=_ending("a"), times=2)
    store.arm("append_event", "refuse", match=_ending("b"))
    slow = store.arm("append_event", "hang", match=_ending("b"))

    await _rehydrate(loop)
    await asyncio.wait_for(slow.reached.wait(), timeout=2)
    assert refused.fired == 2 and loop._background_unsaved["a"].attempts == 2
    await asyncio.sleep(0.1)  # a's next try comes due meanwhile
    store.release_all()

    await _until(lambda: "a" in loop._background_terminal)
    assert "b" in loop._background_terminal
    assert [e.kind for e in await _stored(store, "a")] == [
        "started", "completion_pending", "finished"]
    await loop.aclose()

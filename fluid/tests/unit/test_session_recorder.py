"""The session recorder: save, then announce, with one policy per event type.

``test_store_contract`` drives the recorder through all three engines; these
cases pin its own rules against a store that refuses, fails after saving,
fails to read back, or hangs.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest
from fluid.engine.recorder import (
    EventNotSaved,
    Outcome,
    Policy,
    SessionRecorder,
    policy_for,
)
from fluid.events.bus import EventBus
from fluid.events.model import (
    ErrorEvent,
    Interrupted,
    ProviderAlive,
    TextDelta,
    ThinkingDelta,
    ThinkingProgress,
    ToolArgsDelta,
    TurnComplete,
    TurnStarted,
)

from tests.fixtures.faulty_store import FaultyStore


@pytest.fixture
async def rig(tmp_path):
    store = FaultyStore(tmp_path)
    sid = (await store.create_session()).session_id
    owner = SimpleNamespace(bus=EventBus(), store=store)
    dropped: list = []
    recorder = SessionRecorder(owner, on_dropped=lambda event, exc: dropped.append(event))
    yield SimpleNamespace(store=store, sid=sid, bus=owner.bus, owner=owner,
                          recorder=recorder, dropped=dropped)
    store.release_all()


def _started(sid: str) -> TurnStarted:
    return TurnStarted(session_id=sid, turn_id="t1", model="m", provider="p")


def _complete(sid: str) -> TurnComplete:
    return TurnComplete(session_id=sid, turn_id="t1", stop_reason="end_turn", num_model_calls=1)


async def _stored(rig) -> list[tuple[str, int]]:
    return [(type(e).__name__, e.seq) for e in await rig.store.events_since(rig.sid, 0)]


def _announced(rig) -> list[tuple[str, int]]:
    return [(type(e).__name__, e.seq) for e in rig.bus.log(rig.sid)]


def test_every_event_type_has_one_policy() -> None:
    for delta in (TextDelta, ThinkingDelta, ToolArgsDelta, ProviderAlive):
        assert policy_for(delta) is Policy.REBUILDABLE
    assert policy_for(ThinkingProgress) is Policy.LIVE
    assert policy_for(ErrorEvent) is Policy.LAST_WORD
    assert policy_for(Interrupted) is Policy.LAST_WORD
    assert policy_for(TurnStarted) is Policy.MUST_SAVE
    assert policy_for(TurnComplete) is Policy.MUST_SAVE


async def test_a_healthy_store_saves_then_announces_under_one_seq(rig) -> None:
    order: list[str] = []
    real = rig.store.append_event

    async def spy(session_id, event):
        order.append(f"save {event.seq} announced={len(rig.bus.log(rig.sid))}")
        await real(session_id, event)

    rig.store.append_event = spy
    first = await rig.recorder.record(_started(rig.sid))
    second = await rig.recorder.record(_complete(rig.sid))
    assert (first.seq, second.seq) == (1, 2)
    assert order == ["save 1 announced=0", "save 2 announced=1"]
    assert _announced(rig) == await _stored(rig) == [("TurnStarted", 1), ("TurnComplete", 2)]


async def test_a_refused_event_is_not_announced_and_its_seq_is_reused(rig) -> None:
    rig.store.arm("append_event", "refuse")
    written = await rig.recorder.write(_started(rig.sid))
    assert (written.outcome, written.announced) == (Outcome.REFUSED, False)
    assert _announced(rig) == []
    with pytest.raises(EventNotSaved) as raised:
        rig.store.arm("append_event", "refuse")
        await rig.recorder.record(_started(rig.sid))
    assert raised.value.written.outcome is Outcome.REFUSED
    after = await rig.recorder.record(_complete(rig.sid))
    assert after.seq == 1
    assert _announced(rig) == await _stored(rig) == [("TurnComplete", 1)]


async def test_a_write_that_saved_then_failed_is_read_back_as_committed(rig) -> None:
    rig.store.arm("append_event", "commit_then_raise")
    written = await rig.recorder.write(_complete(rig.sid))
    assert (written.outcome, written.announced) == (Outcome.COMMITTED, True)
    assert written.error is not None
    assert _announced(rig) == await _stored(rig) == [("TurnComplete", 1)]


async def test_an_unknown_write_retires_its_seq(rig, monkeypatch) -> None:
    rig.store.arm("append_event", "commit_then_raise")

    async def unreadable(session_id, seq):
        raise OSError("read back failed")

    monkeypatch.setattr(rig.store, "events_since", unreadable)
    written = await rig.recorder.write(_started(rig.sid))
    assert (written.outcome, written.announced) == (Outcome.UNKNOWN, False)
    monkeypatch.undo()
    # The store may hold seq 1 (here it does): the next event never takes it.
    after = await rig.recorder.record(_complete(rig.sid))
    assert after.seq == 2
    assert await _stored(rig) == [("TurnStarted", 1), ("TurnComplete", 2)]
    assert _announced(rig) == [("TurnComplete", 2)]


async def test_a_cancel_while_reading_back_retires_its_seq(rig, monkeypatch) -> None:
    """Cancelled after the write raised, while judging whether it landed: the
    store may hold that seq, so no later event is numbered the same."""
    rig.store.arm("append_event", "commit_then_raise")
    reading = asyncio.Event()

    async def stalls(session_id, seq):
        reading.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(rig.store, "events_since", stalls)
    task = asyncio.create_task(rig.recorder.record(_started(rig.sid)))
    await asyncio.wait_for(reading.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    monkeypatch.undo()
    assert (await rig.recorder.record(_complete(rig.sid))).seq == 2
    assert await _stored(rig) == [("TurnStarted", 1), ("TurnComplete", 2)]
    assert _announced(rig) == [("TurnComplete", 2)]


async def test_an_unknown_turn_complete_keeps_its_fallback_ending_out_of_the_store(
    rig, monkeypatch, caplog,
) -> None:
    """The store may already hold the turn's TurnComplete: the error ending
    the engine falls back to is announced, and never stored as a second
    ending of the same turn."""
    rig.store.arm("append_event", "commit_then_raise")

    async def unreadable(session_id, seq):
        raise OSError("read back failed")

    monkeypatch.setattr(rig.store, "events_since", unreadable)
    with pytest.raises(EventNotSaved) as raised:
        await rig.recorder.record(_complete(rig.sid))
    assert raised.value.written.outcome is Outcome.UNKNOWN
    monkeypatch.undo()
    with caplog.at_level(logging.WARNING, logger="fluid.engine.recorder"):
        fallback = await rig.recorder.write(
            ErrorEvent(session_id=rig.sid, turn_id="t1", message="could not end the turn"))
    assert (fallback.outcome, fallback.announced) == (None, True)
    assert "may already be stored" in caplog.text
    # Another turn's ending is saved as usual.
    other = await rig.recorder.write(ErrorEvent(session_id=rig.sid, turn_id="t2", message="x"))
    assert other.outcome is Outcome.COMMITTED
    assert await _stored(rig) == [("TurnComplete", 1), ("ErrorEvent", 3)]
    assert _announced(rig) == [("ErrorEvent", 2), ("ErrorEvent", 3)]


async def test_an_unknown_turn_complete_lets_a_recovered_store_save_its_fallback_ending(
    rig, monkeypatch,
) -> None:
    """The TurnComplete was refused but reading it back failed, so it was
    unknown. When the store answers again by the time the fallback ending
    comes, it says the completion is absent: the fallback is saved, so the
    reopened chat still has an ending for that turn."""
    rig.store.arm("append_event", "refuse")
    reads = {"left": 1}
    real = rig.store.events_since

    async def fails_once(session_id, seq):
        if reads["left"]:
            reads["left"] -= 1
            raise OSError("read back failed")
        return await real(session_id, seq)

    monkeypatch.setattr(rig.store, "events_since", fails_once)
    with pytest.raises(EventNotSaved) as raised:
        await rig.recorder.record(_complete(rig.sid))
    assert raised.value.written.outcome is Outcome.UNKNOWN
    fallback = await rig.recorder.write(
        ErrorEvent(session_id=rig.sid, turn_id="t1", message="could not end the turn"))
    assert (fallback.outcome, fallback.announced) == (Outcome.COMMITTED, True)
    assert _announced(rig) == await _stored(rig) == [("ErrorEvent", 2)]


async def test_a_fallback_ending_is_not_saved_while_the_store_still_cannot_say(
    rig, monkeypatch,
) -> None:
    rig.store.arm("append_event", "refuse")

    async def unreadable(session_id, seq):
        raise OSError("read back failed")

    monkeypatch.setattr(rig.store, "events_since", unreadable)
    with pytest.raises(EventNotSaved):
        await rig.recorder.record(_complete(rig.sid))
    fallback = await rig.recorder.write(
        ErrorEvent(session_id=rig.sid, turn_id="t1", message="could not end the turn"))
    assert (fallback.outcome, fallback.announced) == (None, True)
    monkeypatch.undo()
    assert await _stored(rig) == []


def _fsync_fails_once(monkeypatch):
    from fluid.store import jsonl

    real_fsync = jsonl.os.fsync
    calls = {"n": 0}

    def fails_once(fd):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("fsync failed")
        real_fsync(fd)

    monkeypatch.setattr(jsonl.os, "fsync", fails_once)


async def test_a_jsonl_line_written_whose_fsync_failed_is_judged_unknown(
    tmp_path, monkeypatch,
) -> None:
    """With fsync on, the whole line can reach the file and fsync then fail.
    It may not survive a crash, so it is not called saved (nor announced);
    a reopened store reads it, so it is not called refused either: its seq is
    never given to the next event, and the store's cache holds what the file
    does."""
    from fluid.store import jsonl

    store = jsonl.JsonlStore(tmp_path, fsync=True)
    sid = (await store.create_session()).session_id
    bus = EventBus()
    recorder = SessionRecorder(SimpleNamespace(bus=bus, store=store))
    _fsync_fails_once(monkeypatch)
    written = await recorder.write(_complete(sid))
    assert (written.outcome, written.announced) == (Outcome.UNKNOWN, False)
    assert written.error is not None
    assert (await recorder.record(_started(sid))).seq == 2
    assert [(type(e).__name__, e.seq) for e in bus.log(sid)] == [("TurnStarted", 2)]
    live = [(type(e).__name__, e.seq) for e in await store.events_since(sid, 0)]
    store.close()
    reopened = jsonl.JsonlStore(tmp_path)
    assert [(type(e).__name__, e.seq) for e in await reopened.events_since(sid, 0)] == live == [
        ("TurnComplete", 1), ("TurnStarted", 2)]
    reopened.close()


async def test_a_jsonl_handle_whose_fsync_failed_is_judged_unknown(tmp_path, monkeypatch) -> None:
    from fluid.store import jsonl

    store = jsonl.JsonlStore(tmp_path, fsync=True)
    sid = (await store.create_session()).session_id
    recorder = SessionRecorder(SimpleNamespace(bus=EventBus(), store=store))
    _fsync_fails_once(monkeypatch)
    assert await recorder.save_handle(sid, "cli-1") is Outcome.UNKNOWN
    assert (await store.get_session(sid)).cli_session_id == "cli-1"
    store.close()
    reopened = jsonl.JsonlStore(tmp_path)
    assert (await reopened.get_session(sid)).cli_session_id == "cli-1"
    reopened.close()


async def test_a_last_word_is_announced_even_when_refused(rig, caplog) -> None:
    rig.store.arm("append_event", "refuse")
    with caplog.at_level(logging.WARNING, logger="fluid.engine.recorder"):
        event = await rig.recorder.record(ErrorEvent(session_id=rig.sid, message="boom"))
    assert event.seq == 1
    assert _announced(rig) == [("ErrorEvent", 1)]
    assert await _stored(rig) == []
    assert "announcing it anyway" in caplog.text


async def test_a_refused_delta_is_announced_and_costs_nothing(rig) -> None:
    rig.store.arm("append_event", "refuse")
    written = await rig.recorder.write(TextDelta(session_id=rig.sid, index=0, text="hi"))
    assert (written.outcome, written.announced) == (Outcome.UNKNOWN, True)
    assert [type(e).__name__ for e in rig.dropped] == ["TextDelta"]
    assert _announced(rig) == [("TextDelta", 1)]
    # Announced deltas keep their numbers: the next event follows them.
    assert (await rig.recorder.record(_complete(rig.sid))).seq == 2


async def test_a_live_only_event_is_never_numbered_or_saved(rig) -> None:
    written = await rig.recorder.write(ThinkingProgress(session_id=rig.sid, estimated_tokens=5))
    assert (written.outcome, written.announced) == (None, True)
    assert _announced(rig) == []
    assert await _stored(rig) == []


async def test_a_cancelled_save_retires_its_seq_and_announces_nothing(rig) -> None:
    fault = rig.store.arm("append_event", "hang")
    task = asyncio.create_task(rig.recorder.record(_started(rig.sid)))
    await asyncio.wait_for(fault.reached.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _announced(rig) == []
    assert (await rig.recorder.record(_complete(rig.sid))).seq == 2


@pytest.mark.parametrize("replayable", [False, True], ids=["live-only", "store-replay"])
async def test_a_live_subscriber_steps_over_a_retired_seq(rig, replayable) -> None:
    """A retired seq is never published: a subscriber, with or without a
    store to replay from, goes straight on to the next event."""
    if replayable:
        rig.bus.set_replay_source(rig.store.events_since)
    seen: list[tuple[str, int]] = []

    async def watch() -> None:
        async for event in rig.bus.subscribe(rig.sid):
            seen.append((type(event).__name__, event.seq))
            if isinstance(event, TurnComplete):
                return

    watcher = asyncio.create_task(watch())
    await asyncio.sleep(0)
    fault = rig.store.arm("append_event", "hang")
    task = asyncio.create_task(rig.recorder.record(_started(rig.sid)))
    await asyncio.wait_for(fault.reached.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await rig.recorder.record(_complete(rig.sid))
    # Well inside the replay grace period: nothing waited on seq 1.
    await asyncio.wait_for(watcher, 0.4)
    assert seen == [("TurnComplete", 2)]


async def test_other_publishers_wait_for_a_save_in_flight(rig) -> None:
    """The seq a recorder saved under is the seq it publishes: a publisher on
    another task waits for the save instead of taking that number."""
    fault = rig.store.arm("append_event", "hang")
    saving = asyncio.create_task(rig.recorder.record(_started(rig.sid)))
    await asyncio.wait_for(fault.reached.wait(), 5)
    other = asyncio.create_task(rig.bus.publish(TextDelta(session_id=rig.sid, index=0, text="x")))
    await asyncio.sleep(0.05)
    assert not other.done() and _announced(rig) == []
    fault.release.set()
    started, delta = await asyncio.wait_for(asyncio.gather(saving, other), 5)
    assert (started.seq, delta.seq) == (1, 2)
    assert _announced(rig) == [("TurnStarted", 1), ("TextDelta", 2)]
    assert await _stored(rig) == [("TurnStarted", 1)]


async def test_a_live_only_event_does_not_wait_for_a_save_in_flight(rig) -> None:
    fault = rig.store.arm("append_event", "hang")
    saving = asyncio.create_task(rig.recorder.record(_started(rig.sid)))
    await asyncio.wait_for(fault.reached.wait(), 5)
    await asyncio.wait_for(
        rig.bus.publish(ThinkingProgress(session_id=rig.sid, estimated_tokens=1)), 1)
    fault.release.set()
    await saving


async def test_a_recorder_follows_a_replaced_bus(rig) -> None:
    rig.owner.bus = EventBus()
    await rig.recorder.record(_started(rig.sid))
    assert rig.bus.log(rig.sid) == []
    assert [type(e).__name__ for e in rig.owner.bus.log(rig.sid)] == ["TurnStarted"]


# ─── Resume handle ───────────────────────────────────────────────────────────


async def test_a_saved_handle_is_committed(rig) -> None:
    assert await rig.recorder.save_handle(rig.sid, "conv-1") is Outcome.COMMITTED
    assert (await rig.store.get_session(rig.sid)).cli_session_id == "conv-1"


async def test_a_refused_handle_is_refused(rig, caplog) -> None:
    rig.store.arm("set_cli_session_id", "refuse")
    with caplog.at_level(logging.WARNING, logger="fluid.engine.recorder"):
        assert await rig.recorder.save_handle(rig.sid, "conv-1") is Outcome.REFUSED
    assert (await rig.store.get_session(rig.sid)).cli_session_id is None
    assert "did not save the resume handle" in caplog.text


async def test_a_handle_saved_then_failed_is_read_back_as_committed(rig) -> None:
    rig.store.arm("set_cli_session_id", "commit_then_raise")
    assert await rig.recorder.save_handle(rig.sid, "conv-1") is Outcome.COMMITTED


async def test_a_handle_that_cannot_be_read_back_is_unknown(rig, monkeypatch) -> None:
    rig.store.arm("set_cli_session_id", "commit_then_raise")

    async def unreadable(session_id):
        raise OSError("read back failed")

    monkeypatch.setattr(rig.store, "get_session", unreadable)
    assert await rig.recorder.save_handle(rig.sid, "conv-1") is Outcome.UNKNOWN


async def test_a_handle_write_that_raised_is_judged_by_storage_not_a_cache(rig) -> None:
    """A store whose cache took the new handle before its write failed (the
    database rolled back) reports what storage holds; the cache is not proof."""
    cache = {"handle": None}

    async def caches_then_fails(session_id, handle):
        cache["handle"] = handle
        raise OSError("update rolled back")

    async def cached_meta(session_id):
        return SimpleNamespace(cli_session_id=cache["handle"])

    async def from_storage(session_id):
        return None

    rig.owner.store = SimpleNamespace(set_cli_session_id=caches_then_fails,
                                      get_session=cached_meta,
                                      stored_cli_session_id=from_storage)
    assert await rig.recorder.save_handle(rig.sid, "conv-1") is Outcome.REFUSED
    assert await rig.recorder.stored_handle(rig.sid) is None


async def test_a_store_without_a_handle_setter_refuses_and_says_so_once(rig, caplog) -> None:
    rig.owner.store = SimpleNamespace()
    with caplog.at_level(logging.WARNING, logger="fluid.engine.recorder"):
        assert await rig.recorder.save_handle(rig.sid, "conv-1") is Outcome.REFUSED
        assert await rig.recorder.save_handle(rig.sid, "conv-2") is Outcome.REFUSED
    assert caplog.text.count("cannot save a resume handle") == 1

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


async def test_a_store_without_a_handle_setter_refuses_and_says_so_once(rig, caplog) -> None:
    rig.owner.store = SimpleNamespace()
    with caplog.at_level(logging.WARNING, logger="fluid.engine.recorder"):
        assert await rig.recorder.save_handle(rig.sid, "conv-1") is Outcome.REFUSED
        assert await rig.recorder.save_handle(rig.sid, "conv-2") is Outcome.REFUSED
    assert caplog.text.count("cannot save a resume handle") == 1

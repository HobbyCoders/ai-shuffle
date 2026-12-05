"""Exercise the workers fixture's real asyncio.run wrapper and persistence writer."""
import asyncio
from threading import Event

import pytest

from app.core import task_persistence
from app.db import background_tasks, database


def _enqueue(task_id):
    task_persistence.enqueue_task_snapshot("caller", task_id, {
        "session_id": "caller", "task_id": task_id, "kind": "agent",
        "status": "running", "title": task_id, "started_at": 1.0,
        "updated_at": 1.0,
    })


def _assert_released():
    assert task_persistence.pending_count() == 0
    assert task_persistence._consumer is None
    assert task_persistence._wakeup is None
    assert task_persistence._drain_lock is None


@pytest.mark.parametrize("writer_state", ["unstarted", "queued", "inflight"])
def test_owner_loop_drains_and_releases_writer(workers, monkeypatch, writer_state):
    owner = workers("owner")
    entered, release = Event(), Event()
    write_cancellations = []
    real_upsert = background_tasks.upsert_background_tasks

    def controlled_upsert(snapshots):
        # Controlled IO scheduling only: the real consumer/flush/lock/reset and
        # actual SQLite-shim commit remain in use, including the popped batch.
        inflight = any(row["task_id"] == "inflight" for row in snapshots)
        if inflight:
            entered.set()
            assert release.wait(5), "owner cleanup did not release the in-flight write"
        real_upsert(snapshots)
        if inflight:
            write_cancellations.append(consumer.cancelling())

    monkeypatch.setattr(background_tasks, "upsert_background_tasks", controlled_upsert)

    async def scenario():
        nonlocal consumer
        if writer_state == "unstarted":
            assert task_persistence._consumer is None
            assert task_persistence.pending_count() == 1
            return
        _enqueue("inflight" if writer_state == "inflight" else "queued")
        consumer = task_persistence._consumer
        assert consumer.get_loop() is asyncio.get_running_loop()
        if writer_state == "inflight":
            assert await asyncio.to_thread(entered.wait, 5), "consumer did not start writing"
            assert task_persistence.pending_count() == 0  # batch already popped
            assert task_persistence._drain_lock.locked()
            _enqueue("queued")
            # Release only after this coroutine returns to the fixture's finally.
            asyncio.get_running_loop().call_soon(release.set)

    consumer = None
    with owner.active():
        database.create_session(session_id="caller", profile_id="default", title="Owner")
        if writer_state == "unstarted":
            _enqueue("queued")  # no running loop: flush must still commit this
        try:
            asyncio.run(scenario())
        finally:
            release.set()
        ids = ("inflight", "queued") if writer_state == "inflight" else ("queued",)
        for task_id in ids:
            assert background_tasks.get_background_task(task_id, "caller")["status"] == "running"
    if consumer is not None:
        assert consumer.done() and consumer.cancelled()
    if writer_state == "inflight":
        assert write_cancellations == [0]  # reset/cancel happened AFTER the commit
    _assert_released()

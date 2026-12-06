"""Idle scan pacing, wake coalescing, and the post-commit wake producer."""
import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.network import engine, transport


class ScanClock:
    """Drive the real loop through virtual waits, without wall-clock sleeps."""

    def __init__(self, monkeypatch, passes):
        self.now = 0.0
        self.passes = passes
        self.scans = []
        self.actions = []
        monkeypatch.setattr(transport, "_scan_wake", None)
        monkeypatch.setattr(transport, "_dirty_collections", set())
        monkeypatch.setattr(transport, "_dirty_sessions", set())
        monkeypatch.setattr(transport, "_full_scan_requested", False)
        monkeypatch.setattr(transport, "_owner_candidates", set())
        monkeypatch.setattr(transport, "_owner_collections", set())
        monkeypatch.setattr(transport, "time", SimpleNamespace(monotonic=lambda: self.now))
        monkeypatch.setattr(transport, "_loop", SimpleNamespace(
            call_soon_threadsafe=lambda callback: callback()))
        monkeypatch.setattr(transport, "asyncio", SimpleNamespace(
            Event=asyncio.Event, CancelledError=asyncio.CancelledError,
            TimeoutError=asyncio.TimeoutError, sleep=self.sleep,
            wait_for=self.wait_for, to_thread=self.to_thread))

    async def to_thread(self, fn, **kwargs):
        if len(self.scans) == self.passes:
            raise asyncio.CancelledError
        self.scans.append(self.now)
        return fn(**kwargs)

    def advance(self, until, *, interrupt=False):
        while self.actions and self.actions[0][0] <= until:
            self.now, action = self.actions.pop(0)
            action()
            if interrupt and transport._scan_wake.is_set():
                return
        self.now = until

    async def sleep(self, seconds):
        self.advance(self.now + seconds)

    async def wait_for(self, coro, *, timeout):
        coro.close()
        self.advance(self.now + timeout, interrupt=True)
        if not transport._scan_wake.is_set():
            raise asyncio.TimeoutError

    async def run(self):
        with pytest.raises(asyncio.CancelledError):
            await transport.scan_loop()


@pytest.mark.parametrize("collection", ["unknown", "membership", "plugins_desired"])
async def test_unhandled_writes_request_full_reconciliation(monkeypatch, collection):
    clock = ScanClock(monkeypatch, passes=2)
    scan = Mock(return_value=0)
    monkeypatch.setattr(engine, "scan_all", scan)
    clock.actions = [(1, lambda: transport.request_scan(["agents"])),
                     (1.025, lambda: transport.request_scan([collection]))]
    await clock.run()
    assert [call.kwargs for call in scan.call_args_list] == [{}, {}]


@pytest.mark.parametrize("collection", ["agents", "sessions", "memory"])
async def test_failed_targeted_scan_retries_full_reconciliation(monkeypatch, collection):
    clock = ScanClock(monkeypatch, passes=3)
    scan = Mock(side_effect=[0, RuntimeError("failed targeted read"), 0])
    monkeypatch.setattr(engine, "scan_all", scan)
    clock.actions = [(1, lambda: transport.request_scan([collection]))]
    await clock.run()
    assert scan.call_args_list[1].kwargs["collections"] == {collection}
    assert scan.call_args_list[2].kwargs == {}


# ---------------------------------------------------------------------------
# Per-session dirty tracking
# ---------------------------------------------------------------------------

def _catalog_names():
    from app.network import policy
    return list(policy.CATALOG_COLLECTIONS)


async def test_session_ids_coalesce_and_writes_during_a_pass_stay_queued(monkeypatch):
    clock = ScanClock(monkeypatch, passes=4)
    calls = []

    def scan(**kwargs):
        calls.append(kwargs)
        if len(calls) == 2:
            # This write lands after the pass took its snapshot.
            transport.request_scan(_catalog_names(), session_ids=["late"])
        return 0

    monkeypatch.setattr(engine, "scan_all", scan)
    clock.actions = [(1, lambda: transport.request_scan(_catalog_names(), session_ids=["b"])),
                     (1.025, lambda: transport.request_scan(_catalog_names(), session_ids=["a", "b"]))]
    await clock.run()
    catalog = set(_catalog_names())
    assert calls == [
        {},
        {"collections": catalog, "include_catalog": True, "strict": True, "session_ids": ["a", "b"]},
        {"collections": catalog, "include_catalog": True, "strict": True, "session_ids": ["late"]},
        {},
    ]


def _seed_session(sid, *, parent=None):
    """An owned session with one event, one tag and one prompt."""
    from app.db import database
    from app.db import network as store
    from app.db import session_events as events_db
    database.create_session(session_id=sid, profile_id="default", project_id=None, title=sid,
                            parent_session_id=parent)
    events_db.append_events(sid, [{"type": "message.user",
                                   "payload": {"type": "message.user", "content": "hello " + sid}}])
    with store.get_db() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO tags(id,name) VALUES (%s,%s)", (sid, sid))
        cur.execute("INSERT INTO session_tags(session_id,tag_id) VALUES (%s,%s)", (sid, sid))
        cur.execute("INSERT INTO pending_interactions(id,session_id,kind,payload) VALUES (%s,%s,%s,%s)",
                    ("p-" + sid, sid, "question", '{"question":"test"}'))


def _record(collection, record_id):
    from app.db import network as store
    with store.get_db() as conn:
        return store.get_record(conn.cursor(), collection, record_id)


def _records(sid):
    """Session, runtime, tag and prompt records of one seeded session."""
    return {collection: _record(collection, record_id) for collection, record_id in (
        ("sessions", sid), ("session_runtime", sid),
        ("session_tags", f"{sid}|{sid}"), ("pending_interactions", "p-" + sid))}


def _narrow_pass(worker, session_ids):
    queries = []
    worker.raw.set_trace_callback(queries.append)
    try:
        count = engine.scan_all(collections=set(_catalog_names()), include_catalog=True, strict=True,
                                session_ids=session_ids)
    finally:
        worker.raw.set_trace_callback(None)
    return count, queries


def test_narrow_catalog_pass_reads_and_publishes_only_dirty_sessions(workers):
    worker = workers("narrow-catalog")
    with worker.active():
        engine.create_network("Narrow catalog")
        for sid in ("dirty", "other"):
            _seed_session(sid)
        engine.scan_all(strict=True)
        before = {sid: _records(sid) for sid in ("dirty", "other")}
        # Unhooked edits to both sessions; only "dirty" is named by the wake.
        for sid in ("dirty", "other"):
            worker.sql("UPDATE sessions SET title = 'Edited' WHERE id = ?", (sid,))
            worker.sql("UPDATE pending_interactions SET state = 'answered' WHERE id = ?", ("p-" + sid,))
            worker.sql("DELETE FROM session_tags WHERE session_id = ?", (sid,))
        worker.sql("INSERT INTO session_tags(session_id,tag_id) VALUES ('dirty','other')")
        count, queries = _narrow_pass(worker, ["dirty"])
        # Session row, prompt, runtime (its question was answered), the new
        # tag, and the removed tag's retraction.
        assert count == 5
        after = {sid: _records(sid) for sid in ("dirty", "other")}
        assert after["other"] == before["other"]
        assert after["dirty"].pop("session_tags")["deleted"]
        assert all(after["dirty"][name]["content_hash"] != before["dirty"][name]["content_hash"]
                   for name in after["dirty"])
        assert not _record("session_tags", "dirty|other")["deleted"]
        # The trace shows bound values: nothing about "other" was read, and no
        # catalog record set was loaded whole.
        assert queries and not [sql for sql in queries if "other" in sql and "dirty" not in sql]
        assert not [sql for sql in queries if "FROM sync_records WHERE collection =" in sql
                    and " AND " not in sql]

        # The periodic whole pass still finds the external edits to "other".
        engine.scan_all(strict=True)
        final = _records("other")
        assert final.pop("session_tags")["deleted"]
        assert all(final[name]["content_hash"] != before["other"][name]["content_hash"] for name in final)


def test_narrow_tag_retraction_does_not_match_similar_ids(workers):
    worker = workers("narrow-like")
    with worker.active():
        engine.create_network("Narrow wildcard ids")
        for sid in ("a_b", "axb", "a%b"):
            _seed_session(sid)
        engine.scan_all(strict=True)
        worker.sql("DELETE FROM session_tags")
        _narrow_pass(worker, ["a_b"])
        assert _record("session_tags", "a_b|a_b")["deleted"]
        assert not _record("session_tags", "axb|axb")["deleted"]
        assert not _record("session_tags", "a%b|a%b")["deleted"]


def test_deleted_dirty_session_is_retracted_like_a_whole_pass(workers):
    from app.db import database
    from app.network import catalog

    worker = workers("narrow-delete")
    with worker.active():
        engine.create_network("Narrow deletion")
        _seed_session("gone")
        _seed_session("fork", parent="gone")
        _seed_session("kept")
        engine.scan_all(strict=True)
        fork_before, kept_before = _records("fork"), _records("kept")
        database.delete_session("gone")
        _narrow_pass(worker, ["gone"])
        assert all(record["deleted"] for record in _records("gone").values())
        # Deleting a session unlinks its forks; that row change is published too.
        fork = _records("fork")
        assert fork.pop("sessions")["content_hash"] != fork_before.pop("sessions")["content_hash"]
        assert fork == fork_before
        assert _records("kept") == kept_before
        assert catalog.publish_owned() == 0


def test_narrow_passes_converge_between_two_workers(workers):
    from app.db import database
    from tests.core.network.harness import converge, join

    a, b = workers("narrow-a"), workers("narrow-b")
    with a.active():
        engine.create_network("Narrow convergence")
    join(a, b)
    for worker, sids in ((a, ("a-live", "a-gone")), (b, ("b-peer",))):
        with worker.active():
            for sid in sids:
                _seed_session(sid)
            engine.scan_all(strict=True)
    converge([a, b])
    with a.active():
        database.update_session("a-live", title="Renamed on A")
        a.sql("INSERT INTO session_tags(session_id,tag_id) VALUES ('a-live','a-gone')")
        _narrow_pass(a, ["a-live"])
        database.delete_session("a-gone")
        _narrow_pass(a, ["a-gone"])
        # A peer's session named by a local wake is left to its owner.
        peer_before = _records("b-peer")
        assert peer_before["sessions"]["origin_device_id"] == b.device_id
        _narrow_pass(a, ["b-peer"])
        assert _records("b-peer") == peer_before
    converge([a, b])
    with b.active():
        assert database.get_session("a-live")["title"] == "Renamed on A"
        assert database.get_session("a-gone") is None
        assert database.get_session("b-peer") is not None
        tags = b.sql("SELECT tag_id FROM session_tags WHERE session_id = 'a-live' ORDER BY tag_id")
        assert [row["tag_id"] for row in tags] == ["a-gone", "a-live"]
        assert _record("pending_interactions", "p-a-gone")["deleted"]
        assert not _record("pending_interactions", "p-b-peer")["deleted"]
        assert not _record("sessions", "b-peer")["deleted"]

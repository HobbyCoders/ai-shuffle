"""A run of chat records in one transaction ends exactly as one operation at a time does."""
import json
import random
import sqlite3
from types import SimpleNamespace

import pytest

from app.db import database, session_events
from app.db import network as store
from app.network import catalog, engine
from tests.core.network.harness import converge, join
from tests.core.network.test_bulk_differential import _wire
from tests.core.network.test_pending_apply_budget import pg_workers as pg_workers
from tests.core.network.test_pending_apply_budget import private_cluster as private_cluster

# Everything an apply writes, without when it wrote it.
TABLES = {
    "sessions": "id", "session_events": "session_id, seq", "network_session_runtime": "session_id",
    "network_session_active": "session_id", "session_event_counters": "session_id",
    "network_catalog_cursors": "session_id", "sync_records": "collection, record_id",
    "sync_ops": "ingest_id", "sync_watermarks": "origin_device_id, incarnation",
    "sync_pending": "origin_device_id, incarnation, seq", "sync_conflicts": "collection, record_id, losing_clock",
}


def _dump(worker, origin, base):
    found = {}
    with worker.active():
        for table, order in TABLES.items():
            rows = worker.sql(f"SELECT * FROM {table} ORDER BY {order}")
            for row in rows:
                row.pop("local_revision_epoch", None)  # random on each worker
                if table.startswith("sync_") or table == "network_catalog_cursors":
                    for name in ("updated_at", "created_at", "received_at", "applied_at"):
                        row.pop(name, None)
                if table == "sync_conflicts":
                    row.pop("id", None)
            # This worker's own publications (its presence) are its own, and
            # so is how it joined. The log's order is compared, not its ids.
            found[table] = [
                row for row in rows if row.get("origin_device_id", origin) == origin
                and not (table == "sync_ops" and (row.pop("ingest_id", None) is None or row["seq"] <= base))
                and row.get("collection") != "membership"]
    return json.loads(json.dumps(found, default=str))


def _network(request, use_postgres, names=("bulk", "single")):
    factory = request.getfixturevalue("pg_workers" if use_postgres else "workers")
    owner = factory("owner")
    others = [factory(name) for name in names]
    with owner.active():
        engine.create_network("Runs")
    for other in others:
        join(owner, other)
    with owner.active():
        for number in range(3):
            database.create_session(session_id=f"chat{number}", profile_id="default", title="Chat")
        catalog.publish_owned()
    converge([owner, *others])
    return owner, others


def _work(owner, seed, steps=70):
    """What a worker's chats leave in its log, in some order."""
    rng, made = random.Random(seed), 3
    with owner.active():
        for step in range(steps):
            sid = f"chat{rng.randrange(made)}"
            what = rng.choice(["turn"] * 5 + ["title", "runtime", "settle", "new", "deltas", "compact", "fields"])
            if what == "new":
                database.create_session(session_id=f"chat{made}", profile_id="default", title="New")
                made += 1
            elif what == "turn":
                session_events.append_events(sid, [
                    {"type": "message.user", "payload": {"content": f"s{step} m{i}"}}
                    for i in range(rng.randrange(1, 9))])
                database.update_session(sid, turn_increment=1)
            elif what == "title":
                database.update_session(sid, title=f"Title {step}")
            elif what == "runtime":
                mark = "?" if _shim(owner) else "%s"
                owner.sql(f"UPDATE network_session_runtime SET state = {mark} WHERE session_id = {mark}",
                          (rng.choice(["running", "waiting", "idle"]), sid))
            elif what == "settle":
                database.set_session_active(sid, bool(rng.randrange(2)))
            elif what == "fields":
                value = rng.choice(["2026-01-01T00:00:00Z", None])
                mark = "?" if _shim(owner) else "%s"
                owner.sql(f"UPDATE sessions SET google_data_at = {mark} WHERE id = {mark}", (value, sid))
                database.update_session(sid, title=f"Fields {step}")
            elif what == "deltas":
                session_events.append_events(sid, [
                    {"type": "assistant.text_delta", "turn_id": f"t{step}", "payload": {"text": f"d{i}"}}
                    for i in range(6)])
            else:
                session_events.compact_session_deltas(sid, keep_tail_events=0)
            if rng.random() < .8:
                catalog.hydrate(sid)
                catalog.publish_owned()
        for number in range(made):
            catalog.hydrate(f"chat{number}")
        catalog.publish_owned()


def _turns(owner):
    """Three busy chats: a few events, then the chat's new row, sixty times."""
    with owner.active():
        for step in range(60):
            sid = f"chat{step % 3}"
            session_events.append_events(sid, [
                {"type": "message.user", "payload": {"content": f"{step} {i}"}} for i in range(5)])
            database.update_session(sid, title=f"Title {step}")
            catalog.publish_owned(session_ids=[sid])


def _shim(worker):
    return isinstance(worker.raw, sqlite3.Connection)


def _backlog(owner, worker):
    with worker.active():
        marks = store.local_watermarks()
    with owner.active():
        return store.ops_since(marks, limit=100000, exclude_origin=worker.device_id)


def _deliver(worker, monkeypatch, wire, *, single=False, size=500):
    total = engine.ApplyResult()
    with worker.active(), monkeypatch.context() as patch:
        if single:
            patch.setattr(engine, "_apply_chat_run", lambda *a, **k: False)
            patch.setattr(engine, "_apply_chunk", lambda *a, **k: False)
        for start in range(0, len(wire), size):
            part = engine.apply_batch(wire[start:start + size])
            engine._merge_result(total, part)
            while part._pending_more:
                part = engine.resume_pending()
                engine._merge_result(total, part)
    return dict(applied=total.applied, lost=total.lost, rejected=total.rejected, duplicate=total.duplicate,
                retry=total.retry, pending=total.pending, touched=list(map(list, total.touched)))


def _same(left, right, ops, *, whole=True):
    where = ops[0]["origin_device_id"], ops[0]["origin_seq"] - 1
    clocks = []
    for worker in (left, right):
        with worker.active():
            clocks.append(worker.sql("SELECT clock FROM network_state")[0]["clock"])
    # Short of the whole backlog, any grouped apply has seen the clocks of the
    # operations it holds back; one by one has not.
    assert clocks[0] == clocks[1] or not whole
    left, right = _dump(left, *where), _dump(right, *where)
    for table in TABLES:
        assert left[table] == right[table], table


@pytest.fixture
def runs(monkeypatch):
    seen, real = [], engine._apply_chat_run

    def spy(chunk, ctx, result):
        done = real(chunk, ctx, result)
        seen.append((len(chunk), done))
        return done

    monkeypatch.setattr(engine, "_apply_chat_run", spy)
    return seen


@pytest.mark.parametrize("spoil", ["clean", "forged", "hole", "replayed", "unordered"])
@pytest.mark.parametrize("seed", range(4))
@pytest.mark.parametrize("use_postgres", [False, True], ids=["shim", "pg"])
def test_any_chat_backlog_ends_as_one_operation_at_a_time(request, monkeypatch, runs, seed, spoil, use_postgres):
    owner, (bulk, single) = _network(request, use_postgres)
    _work(owner, seed)
    ops = _backlog(owner, bulk)
    wire = _wire(ops, spoil, owner)
    runs.clear()
    size = 40 + 37 * seed  # where the wire is cut must not matter either
    assert _deliver(bulk, monkeypatch, wire, size=size) == _deliver(single, monkeypatch, wire, single=True, size=size)
    _same(bulk, single, ops, whole=spoil not in ("forged", "hole"))
    if spoil == "clean":
        assert runs and all(done for _count, done in runs), runs
    # The rest, or all of it again, after an interruption.
    assert _deliver(bulk, monkeypatch, ops, size=size) == _deliver(single, monkeypatch, ops, single=True, size=size)
    _same(bulk, single, ops)


def test_a_day_of_turns_costs_one_transaction_a_batch(request, monkeypatch, runs):
    owner, (away,) = _network(request, True, names=("away",))
    _turns(owner)
    ops = _backlog(owner, away)
    runs.clear()
    written, opened = [], []
    real, transaction = engine._materialize_op, engine.get_db

    def materialize(cursor, coll, record_id, *args, **kwargs):
        written.append((coll.name, record_id))
        return real(cursor, coll, record_id, *args, **kwargs)

    def get_db(*args, **kwargs):
        opened.append(1)
        return transaction(*args, **kwargs)

    monkeypatch.setattr(engine, "_materialize_op", materialize)
    monkeypatch.setattr(engine, "get_db", get_db)
    wakes = []
    monkeypatch.setattr(session_events, "_send_wakes", wakes.append)
    result = _deliver(away, monkeypatch, ops)
    assert [sorted(sent) for sent in wakes] == [["chat0", "chat1", "chat2"]]
    assert result["applied"] == len(ops) >= 360
    assert runs == [(len(ops) - 1, True)]  # the first row stays with whatever came before it
    assert len(opened) <= 4, opened  # it was one for each run of events and each row between them
    assert sorted(rid for name, rid in written if name == "sessions") == ["chat0", "chat0", "chat1", "chat2"]
    with away.active():
        assert [row["title"] for row in away.sql("SELECT title FROM sessions ORDER BY id")] == [
            "Title 57", "Title 58", "Title 59"]


@pytest.mark.parametrize("use_postgres", [False, True], ids=["shim", "pg"])
def test_a_failure_in_the_run_leaves_nothing_behind(request, monkeypatch, runs, use_postgres):
    owner, (bulk, single) = _network(request, use_postgres)
    _turns(owner)
    ops = _backlog(owner, bulk)
    _deliver(bulk, monkeypatch, ops[:1])  # the row ahead of the first event
    runs.clear()
    where = owner.device_id, 0
    before = _dump(bulk, *where)
    failed, real = [], engine._materialize_op
    runs.clear()

    def fail_late(cursor, coll, record_id, *args, **kwargs):
        if record_id == "chat2":  # its last version, after everything else landed
            failed.append(1)
            raise RuntimeError("connection lost")
        return real(cursor, coll, record_id, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(engine, "_materialize_op", fail_late)
        patch.setattr(engine, "_apply_run", lambda *a, **k: None)
        with bulk.active():
            engine.apply_batch(ops)
    assert failed and runs == [(len(ops) - 1, False)]
    if use_postgres:  # the shim does not roll back
        assert _dump(bulk, *where) == before
        _deliver(bulk, monkeypatch, ops)
        _deliver(single, monkeypatch, ops, single=True)
        _same(bulk, single, ops, whole=False)


@pytest.mark.parametrize("use_postgres", [False, True], ids=["shim", "pg"])
def test_a_chat_that_moved_away_and_back_keeps_its_owners_last_word(request, monkeypatch, runs, use_postgres):
    owner, (bulk, single) = _network(request, use_postgres)
    mark = "?" if _shim(owner) else "%s"
    with owner.active():
        session_events.append_events("chat0", [{"type": "message.user", "payload": {"content": "start"}}])
        catalog.publish_owned()
        for columns in ({"owner_device_id": single.device_id}, {"owner_device_id": owner.device_id},
                        {"permission_mode": "plan", "title": "Back home"}):
            for name, value in columns.items():
                owner.sql(f"UPDATE sessions SET {name} = {mark} WHERE id = 'chat0'", (value,))
            with store.get_db() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM sessions WHERE id = 'chat0'")
                engine.record(cursor, "sessions", "chat0", dict(cursor.fetchone()))
        session_events.append_events("chat0", [{"type": "message.user", "payload": {"content": "end"}}])
        catalog.publish_owned()
    ops = _backlog(owner, bulk)
    runs.clear()
    assert _deliver(bulk, monkeypatch, ops) == _deliver(single, monkeypatch, ops, single=True)
    _same(bulk, single, ops)
    assert runs and runs[0][1]
    with bulk.active():
        assert bulk.sql("SELECT permission_mode FROM sessions WHERE id = 'chat0'")[0]["permission_mode"] == "plan"


def test_records_beside_a_run_keep_their_chunk(monkeypatch):
    """Which records share a chunk decides the clock an unsigned local edit gets."""
    def record(collection, origin="dev_a"):
        return {"collection": collection, "op": "upsert", "origin_device_id": origin, "origin_incarnation": 1}

    event, row, tag = record("session_events"), record("sessions"), record("tags")
    wire = [tag, row, event, row, event, row, row, tag, tag, event, event]
    taken = []
    monkeypatch.setattr(engine, "_own_ahead_proof", lambda items, ctx: False)
    monkeypatch.setattr(engine, "_apply_run", lambda run, ctx, result, size: taken.append(list(run)))
    monkeypatch.setattr(engine, "_apply_chat_run", lambda run, ctx, result: taken.append(tuple(run)) or True)
    engine._apply_batch(wire, ctx=SimpleNamespace(device_id="dev_b"))
    assert taken == [[tag, row], (event, row, event), [row, row, tag, tag], [event, event]]


def test_events_applied_one_by_one_wake_their_readers_once(request, monkeypatch):
    owner, (away,) = _network(request, True, names=("away",))
    _turns(owner)
    ops = _backlog(owner, away)
    wakes = []
    monkeypatch.setattr(session_events, "_send_wakes", wakes.append)
    monkeypatch.setattr(engine, "_apply_chat_run", lambda *a, **k: False)
    monkeypatch.setattr(engine, "_apply_event_append", lambda *a, **k: False)
    events = [op for op in ops if op["collection"] == "session_events"][:5]
    with away.active():
        engine.apply_batch(ops[:ops.index(events[-1]) + 1])
    assert len(wakes) == 1 and wakes[0] == {"chat0": (5, True)}, wakes


def test_wakes_asked_for_together_are_sent_as_one(monkeypatch):
    sent = []
    monkeypatch.setattr(session_events, "_send_wakes", lambda wakes: sent.append(dict(wakes)))
    with session_events.one_wake():
        session_events.send_wake("a", 3, recheck_log=True)
        session_events.send_wake("a", 7)
        session_events.send_wake("b", 1)
        assert sent == []
    session_events.send_wake("c", 2)
    assert sent == [{"a": (7, True), "b": (1, False)}, {"c": (2, False)}]


def _version(row, *, collection="sessions", origin="dev_a"):
    env = SimpleNamespace(collection=collection, record_id="chat", origin_device_id=origin)
    return engine._PreparedEvent(env, b"", {"id": "chat", "owner_device_id": origin, **row}, "")


@pytest.mark.parametrize("older, newer, replaced", [
    ({"title": "a"}, {"title": "b"}, True),
    ({"title": "a", "work_started_at": "now"}, {"title": "a", "work_started_at": None}, True),
    ({"google_data_at": "now"}, {"google_data_at": "now"}, True),
    ({"google_data_at": "now"}, {"google_data_at": None}, False),
    ({"api_user_id": "key"}, {"api_user_id": None}, False),
    ({"api_user_id": "key"}, {"api_user_id": "other"}, False),
    ({"permission_mode": "plan"}, {}, False),
    ({"owner_device_id": "dev_b"}, {}, False),
    ({}, {"owner_device_id": "dev_b"}, False),
])
def test_only_a_version_that_leaves_no_trace_is_replaced(older, newer, replaced):
    assert engine._superseded_versions([_version(older), _version(newer)]) == ({0} if replaced else set())

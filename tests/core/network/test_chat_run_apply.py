"""A run of chat records in one transaction ends exactly as one operation at a time does."""
import json
import random
import sqlite3
from itertools import groupby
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
    marks = _backlog_marks(worker)
    with owner.active():
        return store.ops_since(marks, limit=100000, exclude_origin=worker.device_id)


def _backlog_marks(worker):
    with worker.active():
        return store.local_watermarks()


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
    assert runs == [(len(ops), True)]
    assert len(opened) <= 4, opened  # it was one for each run of events and each row between them
    assert sorted(rid for name, rid in written if name == "sessions") == ["chat0", "chat1", "chat2"]
    with away.active():
        assert [row["title"] for row in away.sql("SELECT title FROM sessions ORDER BY id")] == [
            "Title 57", "Title 58", "Title 59"]


@pytest.mark.parametrize("use_postgres", [False, True], ids=["shim", "pg"])
def test_a_failure_in_the_run_leaves_nothing_behind(request, monkeypatch, runs, use_postgres):
    owner, (bulk, single) = _network(request, use_postgres)
    _turns(owner)
    ops = _backlog(owner, bulk)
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
    assert failed and runs == [(len(ops), False)]
    if use_postgres:  # the shim does not roll back
        assert _dump(bulk, *where) == before
        _deliver(bulk, monkeypatch, ops)
        _deliver(single, monkeypatch, ops, single=True)
        _same(bulk, single, ops)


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


@pytest.mark.parametrize("seed", range(20))
def test_a_run_takes_whole_chunks_and_leaves_every_other_cut_alone(monkeypatch, seed):
    """Which records share a chunk decides the clock an unsigned local edit gets."""
    rng, wire = random.Random(seed), []
    while len(wire) < 1500:
        name = rng.choice(["session_events"] * 4 + ["sessions", "session_runtime", "tags"])
        origin = rng.choice(["dev_a"] * 9 + ["dev_c"])
        wire += [{"collection": name, "op": "upsert", "origin_device_id": origin, "origin_incarnation": 1,
                  "at": len(wire) + index} for index in range(rng.choice([1] * 9 + [2, 5, 5, 300]))]
    monkeypatch.setattr(engine, "_own_ahead_proof", lambda items, ctx: False)
    ctx = SimpleNamespace(device_id="dev_b")

    def cuts(take):
        chunks, pieces = [], []

        def ordinary(run, _ctx, _result, *, size):
            chunks.extend([data["at"] for data in run[at:at + size]] for at in range(0, len(run), size))

        def chat_run(run, _ctx, _result):
            if take():
                pieces.append([data["at"] for data in run])
                chunks.append(pieces[-1])
                assert len({data["origin_device_id"] for data in run}) == 1
                assert not any(data["collection"] == "tags" for data in run)
                return True
            return False

        with monkeypatch.context() as patch:
            patch.setattr(engine, "_apply_run", ordinary)
            patch.setattr(engine, "_apply_chat_run", chat_run)
            engine._apply_batch(wire, ctx=ctx)
        assert [at for chunk in chunks for at in chunk] == list(range(len(wire)))
        return chunks, pieces

    expected = []
    for events, group in groupby(wire, key=lambda data: data["collection"] == "session_events"):
        run, size = [data["at"] for data in group], engine.EVENT_APPLY_CHUNK if events else engine.APPLY_CHUNK
        expected += [run[at:at + size] for at in range(0, len(run), size)]
    assert cuts(lambda: False)[0] == expected  # nothing taken: the cuts of before
    chunks, pieces = cuts(lambda: rng.random() < .6)
    assert pieces and all(len(piece) <= engine.CHAT_RUN_CHUNK for piece in pieces)
    ends = {chunk[-1] for chunk in expected}
    assert {chunk[-1] for chunk in chunks} <= ends
    assert [chunk for chunk in chunks if chunk not in pieces] == [
        chunk for chunk in expected if not any(piece[0] <= chunk[0] <= piece[-1] for piece in pieces)]


def test_a_local_edit_wins_as_before_when_two_workers_events_meet(request, monkeypatch, runs):
    """A relay's event that must wait shares a chunk with the next worker's.

    That chunk's clock is what this worker's own unsigned rename is signed after.
    """
    owner, (relay, bulk, grouped) = _network(request, True, names=("relay", "bulk", "grouped"))
    with relay.active():
        database.create_session(session_id="relayed", profile_id="default", title="Relayed")
        catalog.publish_owned()
    with owner.active():
        database.create_tag("shared", "Before")
        engine.scan_all()
    converge([owner, relay, bulk, grouped])
    base = {worker.device_id: _backlog_marks(worker) for worker in (bulk, grouped)}
    assert base[bulk.device_id] == base[grouped.device_id]

    with owner.active():
        for text in ("one", "two"):
            session_events.append_events("chat0", [{"type": "message.user", "payload": {"content": text}}])
            if text == "one":
                database.update_session("chat0", title="Between")
            catalog.publish_owned(session_ids=["chat0"])
        database.create_tag("late", "Late")
        engine.scan_all()
        database.update_tag("shared", name="Theirs")
        engine.scan_all()
    converge([owner, relay])
    with relay.active():
        relay.sql("INSERT INTO session_tags(session_id, tag_id) VALUES ('relayed', 'late')")
        catalog.publish_owned()
        session_events.append_events("relayed", [{"type": "message.user", "payload": {"content": "waits"}}])
        catalog.publish_owned()
        ops = store.ops_since(base[bulk.device_id], limit=1000)
    theirs = [op for op in ops if op["origin_device_id"] == relay.device_id
              and op["collection"] in ("session_tags", "session_events")]
    ours = [op for op in ops if op["origin_device_id"] == owner.device_id]
    first = next(at for at, op in enumerate(ours) if op["collection"] == "session_events")
    before, ours = ours[:first], ours[first:]
    wire = theirs + ours
    assert [op["collection"] for op in theirs] == ["session_tags", "session_events"], ops
    assert theirs[-1]["clock"] > ours[-1]["clock"]

    kept = []
    for worker in (bulk, grouped):
        with worker.active(), monkeypatch.context() as patch:
            if worker is grouped:
                patch.setattr(engine, "_chat_stream", lambda data: None)
            engine.apply_batch(before)
            database.update_tag("shared", name="Mine")  # not signed yet
            runs.clear()
            engine.apply_batch(wire)
            assert bool(runs) == (worker is bulk)
            kept.append((worker.sql("SELECT name FROM tags WHERE id = 'shared'")[0]["name"],
                         worker.sql("SELECT clock FROM network_state")[0]["clock"]))
    assert kept[0] == kept[1] and kept[0][0] == "Mine"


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

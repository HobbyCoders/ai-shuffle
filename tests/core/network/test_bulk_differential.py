"""Differential: buffered bulk append vs forced per-op on identical producer envelopes."""
import json

import pytest

from app.db import database, network as store, session_events
from app.network import catalog, engine
from app.network.envelope import Envelope
from tests.core.network.harness import converge, join
from tests.core.network.test_pending_apply_budget import pg_workers, private_cluster  # noqa: F401


def produce(a):
    with a.active():
        database.create_session(session_id="chat", profile_id="default", title="Chat")
        catalog.publish_owned()


def grow(a, scenario, *, rounds=5, events_per_round=40):
    with a.active():
        if scenario == "pure":
            session_events.append_events("chat", [
                {"type": "message.user", "payload": {"content": f"m{i}"}} for i in range(193)])
            catalog.hydrate("chat")
        elif scenario == "mixed":
            for round_ in range(rounds):
                session_events.append_events("chat", [
                    {"type": "message.user", "payload": {"content": f"r{round_} m{i}"}} for i in range(events_per_round)])
                catalog.hydrate("chat")
                database.update_session("chat", title=f"Title {round_}", turn_increment=1)
                catalog.publish_owned()
        elif scenario == "compact":
            session_events.append_events("chat", [
                {"type": "assistant.text_delta", "turn_id": "t1", "payload": {"text": f"d{i}"}}
                for i in range(100)])
            catalog.hydrate("chat")
            session_events.compact_session_deltas("chat", keep_tail_events=0)
            catalog.publish_owned()
            catalog.hydrate("chat")
            session_events.append_events("chat", [
                {"type": "message.user", "payload": {"content": f"after {i}"}} for i in range(80)])
            catalog.hydrate("chat")


def state(w, origin, base):
    import sqlite3
    q = (lambda sql, *args: w.sql(sql.replace('%s', '?'), *args)) if isinstance(w.raw, sqlite3.Connection) else w.sql
    with w.active():
        out = {
            "events": q("SELECT * FROM session_events WHERE session_id='chat' ORDER BY seq"),
            "records": q("SELECT collection, record_id, clock, origin_device_id, content_hash, deleted, order_seq "
                             "FROM sync_records WHERE origin_device_id=%s AND collection IN ('session_events','sessions') ORDER BY collection, record_id", (origin,)),
            "ops": q("SELECT origin_device_id, incarnation, seq, collection, record_id, op, clock, lane "
                         "FROM sync_ops WHERE origin_device_id=%s AND seq>%s ORDER BY seq", (origin, base)),
            "marks": q("SELECT origin_device_id, incarnation, last_seq FROM sync_watermarks "
                           "WHERE origin_device_id=%s", (origin,)),
            "pending": w.sql("SELECT COUNT(*) AS n FROM sync_pending")[0]["n"],
            "counters": w.sql("SELECT * FROM session_event_counters WHERE session_id='chat'"),
            "session": w.sql("SELECT title, turn_count FROM sessions WHERE id='chat'"),
        }
        with store.get_db() as conn:
            out["catalog_cursor"] = store.catalog_cursor(conn.cursor(), "chat")
    return json.loads(json.dumps(out, default=str))


@pytest.mark.parametrize("scenario", ["pure", "mixed", "compact"])
@pytest.mark.parametrize("use_postgres", [False, True], ids=["shim", "pg"])
def test_bulk_matches_per_op(request, monkeypatch, scenario, use_postgres):
    factory = request.getfixturevalue("pg_workers" if use_postgres else "workers")
    a, bulk, perop = factory("publisher"), factory("bulk"), factory("perop")
    with a.active():
        engine.create_network("Diff")
    join(a, bulk)
    join(a, perop)
    produce(a)
    converge([a, bulk, perop])
    with bulk.active():
        marks = store.local_watermarks()
    with perop.active():
        assert store.local_watermarks() == marks
    grow(a, scenario)
    with a.active():
        ops = store.ops_since(marks, limit=100000, exclude_origin=bulk.device_id)
    kinds = sorted({(o["collection"], o["op"]) for o in ops})
    print("SCENARIO", scenario, len(ops), kinds)

    appended = []
    real = engine._apply_event_append

    def spy(cursor, chunk, *args, **kwargs):
        ok = real(cursor, chunk, *args, **kwargs)
        if kwargs.get("_from_pending"):
            appended.append((len(chunk), ok))
        return ok

    results = {}
    for w, force_per_op in ((bulk, False), (perop, True)):
        with w.active(), monkeypatch.context() as patch:
            patch.setattr(engine, "_apply_event_append", spy)
            if force_per_op:
                patch.setattr(engine, "_append_pending", lambda *a_, **k_: None)
            first = engine.apply_batch(ops[1:])
            r = engine.apply_batch(ops[:1])
            # The request has a four-chunk budget; mixed/compacted runs can
            # require more chunks even with fewer than 256 envelopes.
            part = r
            for _ in range(len(ops)):
                if not part._pending_more:
                    break
                part = engine.resume_pending()
                engine._merge_result(r, part)
            assert not part._pending_more
            assert r.applied + r.lost == len(ops)
            results[w.name] = dict(pending=first.pending, applied=r.applied, dup=r.duplicate, lost=r.lost,
                                   rejected=r.rejected, retry=r.retry, touched=sorted(map(list, r.touched)))
            with store.get_db() as conn:
                results[w.name]["clock_after"] = store.bump_clock(conn.cursor()) > max(int(o["clock"]) for o in ops)
    if scenario in ("pure", "mixed"):
        assert any(ok for _count, ok in appended), "buffered bulk append was never used"
    assert results["bulk"] == results["perop"], (results["bulk"], results["perop"])
    base = min(int(o['origin_seq']) for o in ops) - 1
    sb, sp = state(bulk, a.device_id, base), state(perop, a.device_id, base)
    for key in sb:
        assert sb[key] == sp[key], key
    # Replay is idempotent on both.
    for w in (bulk, perop):
        with w.active():
            assert engine.apply_batch(ops).duplicate == len(ops)

def _wire(ops, scenario, a):
    """The delivered batch: in order, or with one envelope or stretch spoiled."""
    wire = list(ops)
    middle = len(wire) // 2
    if scenario == "forged":
        wire[middle] = {**wire[middle], "signature": "bad"}
    elif scenario == "unknown_key":
        env = Envelope.from_dict(wire[middle])
        env.key_version += 100
        wire[middle] = env.sign(a.identity.signing_private).to_dict()
    elif scenario == "hole":
        del wire[middle]
    elif scenario == "replayed":
        wire = wire[:middle] + wire
    elif scenario == "unordered":
        wire[middle], wire[middle + 1] = wire[middle + 1], wire[middle]
    return wire


@pytest.mark.parametrize("scenario", ["clean", "forged", "unknown_key", "hole", "replayed", "unordered"])
@pytest.mark.parametrize("shape", ["pure", "mixed", "compact"])
@pytest.mark.parametrize("use_postgres", [False, True], ids=["shim", "pg"])
def test_wire_batches_match_one_transaction_per_op(request, monkeypatch, shape, scenario, use_postgres):
    """Larger event chunks, prepared before the lock, change nothing but the speed."""
    factory = request.getfixturevalue("pg_workers" if use_postgres else "workers")
    a, bulk, perop = factory("publisher"), factory("bulk"), factory("perop")
    with a.active():
        engine.create_network("Diff")
    join(a, bulk)
    join(a, perop)
    produce(a)
    converge([a, bulk, perop])
    with bulk.active():
        marks = store.local_watermarks()
    if shape == "pure":  # more events than one bulk transaction takes
        with a.active():
            session_events.append_events("chat", [
                {"type": "message.user", "payload": {"content": f"m{i}"}}
                for i in range(engine.EVENT_APPLY_CHUNK + 40)])
            catalog.hydrate("chat")
    else:
        grow(a, shape, rounds=4, events_per_round=12)
    with a.active():
        ops = store.ops_since(marks, limit=100000, exclude_origin=bulk.device_id)
    wire = _wire(ops, scenario, a)
    commits, refused, per_op, results = [], [], [], {}
    chunked, reserve = engine._apply_chunk, engine._lock_deleted_connectors

    def counted(chunk, *args, **kwargs):
        done = chunked(chunk, *args, **kwargs)
        (commits if done else refused).append(len(chunk))
        return done

    def reserved(cursor, chunk):  # only the per-op path of a chunk takes these locks
        per_op.append(len(chunk))
        return reserve(cursor, chunk)

    for w, single in ((bulk, False), (perop, True)):
        with w.active(), monkeypatch.context() as patch:
            patch.setattr(engine, "_apply_chunk", (lambda *a_, **k_: False) if single else counted)
            if single:
                patch.setattr(engine, "_apply_chat_run", lambda *a_, **k_: False)
            else:
                patch.setattr(engine, "_lock_deleted_connectors", reserved)
            result = engine.apply_batch(wire)
            while result._pending_more:
                part = engine.resume_pending()
                result._pending_more = part._pending_more
                engine._merge_result(result, part)
            results[w.name] = dict(applied=result.applied, lost=result.lost, rejected=result.rejected,
                                   duplicate=result.duplicate, retry=result.retry, pending=result.pending,
                                   touched=sorted(map(list, result.touched)))
    assert results["bulk"] == results["perop"]
    base = min(int(op["origin_seq"]) for op in ops) - 1
    left, right = state(bulk, a.device_id, base), state(perop, a.device_id, base)
    for key in left:
        assert left[key] == right[key], key
    if scenario == "clean":
        assert results["bulk"]["applied"] + results["bulk"]["lost"] == len(ops)
        if shape == "pure" and use_postgres:
            assert max(commits) >= engine.EVENT_APPLY_CHUNK, commits
    if scenario == "unordered" and shape == "pure":
        # Never that many through the slower per-op path in one transaction.
        assert set(refused) <= {engine.EVENT_APPLY_CHUNK} and max(per_op, default=0) <= engine.APPLY_CHUNK

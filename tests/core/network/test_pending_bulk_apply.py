"""Query-shape profile for real producer-to-buffered transcript catch-up."""

import pytest

from app.db import network as store
from app.network import engine
from tests.core.network.test_pending_apply_budget import (  # noqa: F401
    backlog, measured_apply, pending_chunk_delay, pending_semantics_clock,
    pg_workers, private_cluster,
)


pytestmark = pytest.mark.usefixtures("pending_semantics_clock")


@pytest.mark.parametrize("corruption", ["signature", "network", "key", "counter"])
def test_buffer_phase_invalid_envelope_keeps_valid_rows_and_existing_outcomes(workers, corruption):
    from app.network.envelope import Envelope

    a, b, ops = backlog(workers, 193, buffer=False)
    bad = Envelope.from_dict(ops[70])
    if corruption == "signature":
        bad.signature = "bad"
    else:
        if corruption == "network":
            bad.network_id = "another-network"
        elif corruption == "key":
            bad.key_version += 100
        else:
            bad.origin_seq = 0
        bad.sign(a.identity.signing_private)
    wire = list(ops[1:])
    wire[69] = bad.to_dict()
    with b.active():
        result = engine.apply_batch(wire)
        assert result.pending == len(wire) - 1
        assert result.retry == int(corruption == "key")
        assert result.rejected == int(corruption != "key")
        assert result.applied == 0 and not result.touched
        with store.get_db() as conn:
            cur = conn.cursor()
            assert store.count_pending(cur, a.device_id, 1) == len(wire) - 1
            assert store.get_watermark(cur, a.device_id, 1) == ops[0]["origin_seq"] - 1


@pytest.mark.parametrize("budget,limit,accepted", [("cap", 80, 80), ("window", 80, 79)])
def test_buffer_phase_preserves_partial_acceptance_at_stream_limits(workers, monkeypatch, budget, limit, accepted):
    a, b, ops = backlog(workers, 193, buffer=False)
    monkeypatch.setattr(engine, "PENDING_CAP_PER_STREAM" if budget == "cap" else "PENDING_WINDOW", limit)
    with b.active():
        result = engine.apply_batch(ops[1:])
        assert result.pending == accepted and result.rejected == len(ops) - 1 - accepted
        assert result.retry == 0
        with store.get_db() as conn:
            assert store.count_pending(conn.cursor(), a.device_id, 1) == accepted
        if budget == "cap":
            # Legacy semantics refuse even buffered duplicates once at the cap.
            replay = engine.apply_batch(ops[1:])
            assert replay.rejected == len(ops) - 1 and replay.pending == 0


@pytest.mark.parametrize("refusal", ["revoked", "stale"])
def test_buffer_phase_refuses_revoked_and_stale_streams(workers, refusal):
    from dataclasses import replace
    from app.network import membership

    a, b, ops = backlog(workers, 193, buffer=False)
    with b.active():
        if refusal == "revoked":
            ctx = engine.require_context()
            ctx.members[a.device_id] = replace(ctx.member(a.device_id), status=membership.STATUS_REVOKED,
                last_seq_accepted=ops[0]["origin_seq"] - 1, last_incarnation_accepted=1)
        else:
            with store.get_db() as conn:
                store.set_watermark(conn.cursor(), a.device_id, 2, 0)
        result = engine.apply_batch(ops[1:])
        assert result.rejected == len(ops) - 1 and result.pending == result.retry == 0
        with store.get_db() as conn:
            assert store.count_pending(conn.cursor(), a.device_id, 1) == 0


@pytest.mark.parametrize("use_postgres,failure", [(False, "runtime"), (True, "sql")])
def test_buffer_phase_failed_bulk_insert_rolls_back_before_per_row_fallback(
        request, use_postgres, failure, monkeypatch):
    factory = request.getfixturevalue("pg_workers" if use_postgres else "workers")
    a, b, ops = backlog(factory, 193, buffer=False)
    real_stash = store.stash_pending_batch
    attempts = []

    def failed_stash(cursor, envelopes):
        real_stash(cursor, envelopes)
        attempts.append(len(envelopes))
        if failure == "sql":
            cursor.execute("SELECT 1/0")
        raise RuntimeError("buffer insert failed after writing rows")

    monkeypatch.setattr(store, "stash_pending_batch", failed_stash)
    with b.active():
        result = engine.apply_batch(ops[1:])
        # The whole run first, then the pieces the per-op path may take.
        assert attempts == [len(ops) - 1] + [engine.APPLY_CHUNK] * 3
        assert result.pending == len(ops) - 1 and result.retry == result.rejected == 0
        with store.get_db() as conn:
            cur = conn.cursor()
            assert store.count_pending(cur, a.device_id, 1) == len(ops) - 1
            assert store.get_watermark(cur, a.device_id, 1) == ops[0]["origin_seq"] - 1


@pytest.mark.parametrize("use_postgres,failure", [(False, "runtime"), (True, "runtime"), (True, "sql")])
def test_failed_bulk_insert_rolls_back_before_per_op_fallback(request, use_postgres, failure, monkeypatch):
    factory = request.getfixturevalue("pg_workers" if use_postgres else "workers")
    a, b, ops = backlog(factory, 193)
    real_insert = store.insert_event_batch
    attempts = []

    def failing_insert(cursor, coll, rows, *args):
        real_insert(cursor, coll, rows, *args)
        attempts.append(len(rows))
        if failure == "sql":
            cursor.execute("SELECT 1/0")
        raise RuntimeError("bulk insert failed after writing all three tables")

    with b.active():
        with monkeypatch.context() as patch:
            patch.setattr(store, "insert_event_batch", failing_insert)
            result = part = engine.apply_batch(ops[:1])
            # Per-op fallback can exhaust the request's elapsed-time budget.
            # Keep the injected failure active during background continuation.
            for _ in range(len(ops)):
                if not part._pending_more:
                    break
                part = engine.resume_pending()
                engine._merge_result(result, part)
            assert not part._pending_more
        assert attempts == [engine.APPLY_CHUNK] * 3
        assert result.applied == len(ops) and result.retry == result.rejected == 0
        assert len(result.touched) == len(ops)
        assert engine.apply_batch(ops).duplicate == len(ops)
        assert b.sql("SELECT COUNT(*) AS n FROM session_events WHERE session_id='chat'")[0]["n"] == len(ops)
        with store.get_db() as conn:
            cur = conn.cursor()
            assert store.count_pending(cur, a.device_id, 1) == 0
            assert store.get_watermark(cur, a.device_id, 1) == ops[-1]["origin_seq"]


@pytest.mark.parametrize("use_postgres", [False, True], ids=["shim", "postgres"])
def test_buffered_prefix_stops_at_real_hole_and_resumes(request, use_postgres):
    factory = request.getfixturevalue("pg_workers" if use_postgres else "workers")
    a, b, ops = backlog(factory, 193, withhold=(90,))
    with b.active():
        first = engine.apply_batch(ops[:1])
        assert first.applied == 90 and first.retry == 0
        with store.get_db() as conn:
            cur = conn.cursor()
            assert store.get_watermark(cur, a.device_id, 1) == ops[89]["origin_seq"]
            assert store.count_pending(cur, a.device_id, 1) == len(ops) - 91
        tail = engine.apply_batch(ops[90:91])
        assert tail.applied == len(ops) - 90 and tail.retry == 0
        assert engine.apply_batch(ops).duplicate == len(ops)
        assert not store.pending_holes()
        assert b.sql("SELECT COUNT(*) AS n FROM session_events WHERE session_id='chat'")[0]["n"] == len(ops)


@pytest.mark.parametrize("use_postgres", [False, True], ids=["shim", "postgres"])
def test_buffered_append_preserves_existing_newer_tombstone(request, use_postgres):
    factory = request.getfixturevalue("pg_workers" if use_postgres else "workers")
    a, b, ops = backlog(factory, 193)
    target = ops[80]
    with b.active():
        with store.get_db() as conn:
            # Model a legacy/recovered sync record that predates this pending
            # stream. Real producer envelopes must not bypass its LWW tombstone.
            store.put_record(conn.cursor(), "session_events", target["record_id"],
                             clock=target["clock"] + 1000, origin_device_id=b.device_id,
                             content_hash="", deleted=True)
        result = engine.apply_batch(ops[:1])
        assert result.applied == len(ops) - 1 and result.lost == 1
        assert result.retry == result.rejected == 0
        with store.get_db() as conn:
            cur = conn.cursor()
            record = store.get_record(cur, "session_events", target["record_id"])
            assert record["deleted"] and record["clock"] == target["clock"] + 1000
            assert store.get_watermark(cur, a.device_id, 1) == ops[-1]["origin_seq"]
            assert store.count_pending(cur, a.device_id, 1) == 0
        assert b.sql("SELECT COUNT(*) AS n FROM session_events WHERE session_id='chat'")[0]["n"] == len(ops) - 1

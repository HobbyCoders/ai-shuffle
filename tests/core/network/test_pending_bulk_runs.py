"""Mixed pending runs share the bounded transaction without losing correctness."""

import pytest

from app.db import network as store
from app.network import engine
from tests.core.network.harness import converge, join
from tests.core.network.test_bulk_differential import grow, produce, state
from tests.core.network.test_pending_apply_budget import (  # noqa: F401
    measured_apply, pending_chunk_delay, pending_semantics_clock, pg_workers, private_cluster,
)


pytestmark = pytest.mark.usefixtures("pending_semantics_clock")


def alternating(factory):
    a, bulk, perop = factory("publisher"), factory("bulk"), factory("perop")
    with a.active():
        engine.create_network("Alternating runs")
    join(a, bulk)
    join(a, perop)
    produce(a)
    converge([a, bulk, perop])
    with bulk.active():
        marks = store.local_watermarks()
    grow(a, "mixed", rounds=60, events_per_round=1)
    with a.active():
        ops = store.ops_since(marks, limit=1000, exclude_origin=bulk.device_id)
    assert len(ops) == 120
    assert [op["collection"] for op in ops] == ["session_events", "sessions"] * 60
    return a, bulk, perop, ops


@pytest.mark.parametrize("use_postgres", [False, True], ids=["shim", "postgres"])
@pytest.mark.parametrize("failure", ["transient_metadata", "bulk_after_metadata"])
@pytest.mark.parametrize("pending_chunk_delay", [0.0, 0.3], ids=["fast", "slow"], indirect=True)
def test_mixed_window_failure_preserves_predecessors(
        request, monkeypatch, use_postgres, failure, pending_chunk_delay):
    factory = request.getfixturevalue("pg_workers" if use_postgres else "workers")
    a, receiver, _perop, ops = alternating(factory)
    real_apply, real_insert = engine._apply_next, store.insert_event_batch
    target = ops[31]["origin_seq"]  # metadata after several successfully bulked event runs
    failures = []

    def apply(cursor, ctx, env, member, result):
        if env.origin_seq == target:
            failures.append(True)
            raise engine.TransientApplyError("metadata dependency")
        return real_apply(cursor, ctx, env, member, result)

    def insert(cursor, coll, rows, envelopes, hashes, *superseded):
        real_insert(cursor, coll, rows, envelopes, hashes, *superseded)
        # Fail after a metadata run and an event write in the same transaction.
        if envelopes[0]["origin_seq"] == ops[2]["origin_seq"]:
            failures.append(True)
            raise RuntimeError("bulk failed after metadata")

    with receiver.active():
        assert engine.apply_batch(ops[1:]).pending == len(ops) - 1
        with monkeypatch.context() as patch:
            if failure == "transient_metadata":
                patch.setattr(engine, "_apply_next", apply)
            else:
                patch.setattr(store, "insert_event_batch", insert)
            result = engine.apply_batch(ops[:1])
        assert failures
        if failure == "transient_metadata":
            assert result.applied == 31 and result.retry == 1 and result.rejected == 0
            with store.get_db() as conn:
                assert store.get_watermark(conn.cursor(), a.device_id, 1) == ops[30]["origin_seq"]
                assert store.count_pending(conn.cursor(), a.device_id, 1) == len(ops) - 31
            assert engine.apply_batch(ops[31:32]).applied == len(ops) - 31
        else:
            assert result.applied == len(ops) and result.retry == result.rejected == 0
        assert engine.apply_batch(ops).duplicate == len(ops)
    # Compare mirrors, not raw producer storage: the shim serializes the
    # producer's JSON with whitespace while both apply paths canonicalize it.
    with _perop.active():
        assert engine.apply_batch(ops).applied == len(ops)
    expected, actual = state(_perop, a.device_id, ops[0]["origin_seq"] - 1), state(
        receiver, a.device_id, ops[0]["origin_seq"] - 1)
    assert actual == expected
    assert actual["pending"] == 0

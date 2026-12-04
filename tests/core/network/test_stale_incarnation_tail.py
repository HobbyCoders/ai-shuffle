"""A peer stops resending an origin's earlier-incarnation tail the receiver can never apply.

A restarts its stream (a backup restore moves it to incarnation 2) after its
last incarnation-1 ops reached C but not B. Once B holds incarnation 2, B
refuses that tail as "stale incarnation" for good, and its watermark for the
old stream stays where it was. C served each stream past the watermark B
advertises, so it sent the same tail on every pull and every push.
"""
from app.db import network as store
from app.network import engine, identity as identity_mod
from tests.core.network.harness import converge, exchange, join, set_owner_pref


def _three_with_stale_tail(workers):
    a, b, c = workers("a"), workers("b"), workers("c")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    join(a, c)
    converge([a, b, c])
    for n in range(3):
        set_owner_pref(a, "tail_%d" % n, n)
    exchange(a, c)  # the incarnation-1 tail reaches C only
    with a.active():
        identity_mod.bump_incarnation()
        engine.load_context()
    set_owner_pref(a, "after_restore", "new")
    # The restore lost the tail on A, so B receives only the new stream.
    with b.active():
        marks = store.local_watermarks()
    with a.active():
        fresh = [op for op in store.ops_since(marks, exclude_origin=b.device_id) if op["origin_incarnation"] == 2]
    assert fresh
    with b.active():
        assert engine.apply_batch(fresh).applied == len(fresh)
        marks = store.local_watermarks()
    assert int(marks[a.device_id]["2"]) >= 1
    assert int(marks[a.device_id].get("1", 0)) < max(int(s) for s in _c_marks(c)[a.device_id].values())
    return a, b, c


def _c_marks(c):
    with c.active():
        return store.local_watermarks()


def _a_inc1_ops(ops, a):
    return [op for op in ops if op["origin_device_id"] == a.device_id and op["origin_incarnation"] == 1]


def test_pull_does_not_resend_a_superseded_incarnation(workers):
    a, b, c = _three_with_stale_tail(workers)
    with b.active():
        marks = store.local_watermarks()
    with c.active():
        ops, _, snapshot = store.exchange_batch(marks, exclude_origin=b.device_id)
    assert not snapshot
    # B could never apply these: it refuses an older incarnation for good.
    assert not _a_inc1_ops(ops, a)
    for _ in range(2):
        result = exchange(c, b)
        assert result.rejected == 0, result.reasons


def test_push_does_not_resend_a_superseded_incarnation(workers):
    a, b, c = _three_with_stale_tail(workers)
    with b.active():
        theirs = store.local_watermarks()  # what B advertises in its exchange reply
    with c.active():
        outbound, _, _ = store.exchange_batch(theirs, exclude_origin=b.device_id)
    assert not _a_inc1_ops(outbound, a)


def test_a_malformed_advertised_incarnation_is_ignored(workers):
    a, b, c = _three_with_stale_tail(workers)
    with b.active():
        marks = store.local_watermarks()
    marks[a.device_id] = {**marks[a.device_id], "x": 9, "-3": 1, "²": 4, True: 1}
    with c.active():
        ops = store.ops_since(marks, exclude_origin=b.device_id)
    assert not _a_inc1_ops(ops, a)


def _receiver_without_new_incarnation(workers):
    a, b, c = workers("a"), workers("b"), workers("c")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    join(a, c)
    converge([a, b, c])
    set_owner_pref(a, "tail", 1)
    exchange(a, c)
    with a.active():
        identity_mod.bump_incarnation()
        engine.load_context()
    set_owner_pref(a, "after_restore", "new")
    return a, b, c


def test_a_receiver_without_the_new_incarnation_still_gets_the_tail(workers):
    a, b, c = _receiver_without_new_incarnation(workers)
    # B has not seen incarnation 2 yet, so the incarnation-1 tail still applies there.
    with b.active():
        marks = store.local_watermarks()
    with c.active():
        ops, _, _ = store.exchange_batch(marks, exclude_origin=b.device_id)
    assert _a_inc1_ops(ops, a)
    result = exchange(c, b)
    assert result.applied >= 1 and result.rejected == 0, result.reasons


def test_a_non_canonical_incarnation_key_does_not_hide_the_tail(workers):
    a, b, c = _receiver_without_new_incarnation(workers)
    with b.active():
        marks = store.local_watermarks()
    # The seq lookup ignores "02", so it must not count as incarnation 2 either.
    marks[a.device_id] = {**marks.get(a.device_id, {}), "02": 1, "²": 1}
    with c.active():
        ops = store.ops_since(marks, exclude_origin=b.device_id)
    assert _a_inc1_ops(ops, a)

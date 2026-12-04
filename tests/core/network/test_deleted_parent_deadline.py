"""#1720: an op whose parent the peer deleted must not block its stream forever.

Worker B assigns a shared row to an agent while worker A deletes that agent.
On A, B's op names a parent A holds a tombstone for. Agent ids are reused, so
the op first waits for a re-creation that may still be on its way; once
``engine.DELETED_PARENT_WAIT_S`` has passed it is kept as a conflict and the
rest of B's stream applies.
"""
import time
from types import SimpleNamespace

import pytest

from app.db import database, profiles, subagents, templates
from app.db import network as store
from app.network import engine
from tests.core.network.harness import converge, exchange, join
from tests.core.network.test_pending_apply_budget import pg_workers, private_cluster  # noqa: F401


class _Later:
    """The ``time`` module, with ``monotonic`` moved ``seconds`` ahead."""

    def __init__(self, seconds):
        self.seconds = seconds

    def __getattr__(self, name):
        return getattr(time, name)

    def monotonic(self):
        return time.monotonic() + self.seconds


def _pair(factory):
    a, b = factory("a"), factory("b")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    with a.active():
        database.create_profile(profile_id="parent", name="Agent", description=None, config={})
        templates.create_template("child", "Child", "do it")
        engine.scan_all()
    converge([a, b])
    return a, b


def _assign_template():
    templates.update_template("child", profile_id="parent")
    return "templates", "child"


def _add_rule():
    return "permission_rules", subagents.add_permission_rule("parent", "Bash", "ls *", "allow")["id"]


def _stream_head(origin):
    with origin.active(), database.get_db() as conn:
        return store.own_watermark(conn.cursor(), origin.device_id, origin.identity.incarnation)


def _held(holder, origin):
    with holder.active(), database.get_db() as conn:
        cursor = conn.cursor()
        return (store.get_watermark(cursor, origin.device_id, origin.identity.incarnation),
                store.count_pending(cursor, origin.device_id, origin.identity.incarnation))


@pytest.mark.parametrize("backend", ["shim", "postgres"])
@pytest.mark.parametrize("child", [_assign_template, _add_rule], ids=["set-null", "cascade"])
def test_an_op_on_a_deleted_parent_becomes_a_conflict_after_the_wait(request, monkeypatch, backend, child):
    a, b = _pair(request.getfixturevalue("pg_workers" if backend == "postgres" else "workers"))
    with b.active():
        collection, record_id = child()
        engine.scan_all()
        database.create_tag("after", "after")  # a later op in B's stream
        engine.scan_all()
    with a.active():
        profiles.delete_profile("parent")
        engine.scan_all()
    exchange(a, b)

    # Within the wait: the op waits (a re-created agent may still arrive) and
    # holds back the rest of B's stream, as before.
    for _ in range(2):
        result = exchange(b, a)
        assert result.retry == 1 and result.reasons == ["Referenced record has not arrived yet"], result.as_dict()
    with a.active():
        assert database.get_tag("after") is None
        assert store.list_conflicts() == []

    # The wait is over: kept as a conflict, and B's stream moves on.
    monkeypatch.setattr(engine, "time", _Later(engine.DELETED_PARENT_WAIT_S))
    result = exchange(b, a)
    assert result.retry == 0 and result.rejected == 1, result.as_dict()
    assert result.reasons == ["parent deleted: agents/parent"]
    with a.active():
        assert database.get_tag("after") is not None
        conflicts = [c for c in store.list_conflicts() if c["collection"] == collection]
    kept = [(c["record_id"], c["losing_record"]["profile_id"]) for c in conflicts
            if c["losing_device_id"] == b.device_id]
    assert kept == [(record_id, "parent")]
    if backend == "postgres":
        # The refused write rolls back to its savepoint. The SQLite shim has
        # none, so a loser the refused write recorded first stays there.
        assert len(conflicts) == 1, conflicts
    assert _held(a, b) == (_stream_head(b), 0)

    converge([a, b])
    for worker in (a, b):
        assert worker.sql("SELECT COUNT(*) AS n FROM agents WHERE id = 'parent'")[0]["n"] == 0, worker.name
        assert worker.sql("SELECT profile_id FROM templates WHERE id = 'child'") == [{"profile_id": None}], worker.name
        assert worker.sql("SELECT COUNT(*) AS n FROM permission_rules")[0]["n"] == 0, worker.name
    assert _held(a, b) == (_stream_head(b), 0)
    assert _held(b, a) == (_stream_head(a), 0)


def test_a_rolled_back_rejection_keeps_its_expired_wait(pg_workers, monkeypatch):
    """The next op's wait must not restart the head's: the rejection can roll back."""
    a, b = _pair(pg_workers)
    with b.active():
        _assign_template()
        engine.scan_all()
        _add_rule()  # B's next op names the deleted agent too
        engine.scan_all()
        database.create_tag("after", "after")
        engine.scan_all()
    with a.active():
        profiles.delete_profile("parent")
        engine.scan_all()
    exchange(a, b)

    def blocked(result):
        return {op["seq"] for op in result.as_dict()["blocked"]}

    head = blocked(exchange(b, a))
    assert len(head) == 1

    # The transaction that rejects the head is undone once and redone, as
    # _BatchClears does when a projected FK clear did not commit.
    verify = engine._BatchClears.verify
    undone = []

    def roll_back_once(self, part):
        if part.rejected and not undone:
            undone.append(part.rejected)
            raise engine._UnappliedProjection(self.ignored)
        verify(self, part)

    monkeypatch.setattr(engine._BatchClears, "verify", roll_back_once)
    monkeypatch.setattr(engine, "time", _Later(engine.DELETED_PARENT_WAIT_S))
    result = exchange(b, a)
    assert undone == [1]
    # The head is kept as a conflict; only the next op waits now.
    assert result.rejected == 1 and blocked(result) == {min(head) + 1}, result.as_dict()
    assert "parent deleted: agents/parent" in result.reasons
    with a.active():
        assert database.get_tag("after") is None

    monkeypatch.setattr(engine, "time", _Later(2 * engine.DELETED_PARENT_WAIT_S))
    result = exchange(b, a)
    assert result.rejected == 1 and result.retry == 0, result.as_dict()
    with a.active():
        assert database.get_tag("after") is not None
    assert _held(a, b) == (_stream_head(b), 0)


def test_a_parent_that_arrives_within_the_wait_still_applies_the_op(workers):
    """The wait keeps the re-creation case: the op applies once its agent exists again."""
    a, b = _pair(workers)
    with b.active():
        templates.update_template("child", profile_id="parent")
        engine.scan_all()
    with a.active():
        profiles.delete_profile("parent")
        engine.scan_all()
    assert exchange(b, a).retry == 1
    with a.active():
        database.create_profile(profile_id="parent", name="Agent again", description=None, config={})
        engine.scan_all()
    result = exchange(b, a)
    assert result.retry == result.rejected == 0, result.as_dict()
    assert a.sql("SELECT profile_id FROM templates WHERE id = 'child'") == [{"profile_id": "parent"}]
    with a.active():
        assert not any(c["losing_device_id"] == b.device_id for c in store.list_conflicts())
    assert _held(a, b) == (_stream_head(b), 0)


def test_the_wait_belongs_to_one_stream_head_in_one_network(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(engine, "_parent_waits", {})
    ctx = SimpleNamespace(network_id="net-1", device_id="dev-a")
    head = SimpleNamespace(origin_device_id="dev-b", origin_incarnation=1, origin_seq=7)
    assert not engine._parent_wait_over(ctx, head)
    # The sender is offline for hours while other streams wait and move on:
    # its head's wait is not forgotten.
    now[0] += 3 * 3600
    other = SimpleNamespace(origin_device_id="dev-c", origin_incarnation=1, origin_seq=3)
    assert not engine._parent_wait_over(ctx, other)
    assert engine._parent_wait_over(ctx, head)
    # The same stream position after re-pairing into a fresh network waits anew.
    assert not engine._parent_wait_over(SimpleNamespace(network_id="net-2", device_id="dev-a"), head)
    # So does the stream's next blocked op, without forgetting the head's: the
    # transaction that rejected the head may still roll back.
    def op(seq):
        return SimpleNamespace(origin_device_id="dev-b", origin_incarnation=1, origin_seq=seq)

    assert not engine._parent_wait_over(ctx, op(8))
    assert engine._parent_wait_over(ctx, head)
    # A whole chunk later the head is past any rollback, and its entry goes.
    assert not engine._parent_wait_over(ctx, op(8 + engine.APPLY_CHUNK))
    assert set(engine._parent_waits[("net-1", "dev-a", "dev-b", 1)]) == {8, 8 + engine.APPLY_CHUNK}

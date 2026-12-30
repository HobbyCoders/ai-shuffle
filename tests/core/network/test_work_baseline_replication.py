"""The chat timer's baseline rides the owner's session row to paired workers.

An owner on an older build moves ``work_ms`` on without it. Its row must clear
a baseline the mirror holds, or the timer there counts from an old message.
"""
import dataclasses

from app.db import database, turns
from app.network import engine, policy
from tests.core.network.harness import converge, exchange, join
from tests.core.network.test_control import _new_session

_CURRENT = policy.collection("sessions")
OLD = dataclasses.replace(
    _CURRENT, fields=tuple(f for f in _CURRENT.fields if f != "work_baseline_ms"),
    late_fields=tuple(f for f in _CURRENT.late_fields if f != "work_baseline_ms"),
    local_fields=(*_CURRENT.local_fields, "work_baseline_ms"))


def _baseline(worker):
    with worker.active():
        return database.get_session("s1")["work_baseline_ms"]


def test_the_baseline_reaches_the_mirror_and_an_older_owner_clears_it(workers, monkeypatch):
    a, b = workers("owner"), workers("mirror")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    _new_session(a, "s1", "Long chat")
    converge([a, b])
    assert _baseline(b) is None

    with a.active():
        assert turns.start_turn(turns.enqueue_turn("s1", "user", prompt="go")["id"])
        engine.scan_all()
    converge([a, b])
    assert _baseline(b) == 0

    monkeypatch.setitem(policy.COLLECTIONS, "sessions", OLD)
    with a.active():
        database.update_session("s1", title="Renamed by an older owner")
        engine.scan_all()
    monkeypatch.setitem(policy.COLLECTIONS, "sessions", _CURRENT)
    result = exchange(a, b)
    assert not result.rejected and not result.retry
    with b.active():
        assert database.get_session("s1")["title"] == "Renamed by an older owner"
    assert _baseline(b) is None

"""Pending agent actions on disposable PostgreSQL: races, locks and an upgrade (#2261 A1)."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from uuid import uuid4

import pytest
from pytest import MonkeyPatch

from tests.db.postgres_harness import pg_schema as pg_schema, requires_real_pg

pytestmark = requires_real_pg

MAIL = {"to": "dana@example.com", "subject": "Re: License key", "body": "Hi Dana"}


def _agent() -> str:
    from tests.db.test_assistant_postgres import live_agent

    return live_agent("actions-pg-" + uuid4().hex)


def _row(agent_id: str, key: str, **extra: Any) -> dict[str, Any]:
    from app.core import agent_actions

    return {"agent_id": agent_id, "idem_key": key, "kind": "mail.send", "provider": "fake_mail",
            "payload": MAIL, "payload_hash": agent_actions.payload_hash(MAIL), "summary": "Reply to Dana",
            "why": None, "handles": [], "rule": "ask", "status": "waiting", **extra}


def _race(*calls: Any) -> list[Any]:
    """Run blocking calls at the same time; each result or the exception it raised."""
    def guarded(call: Any) -> Any:
        try:
            return call()
        except Exception as exc:  # noqa: BLE001 - the race's loser is part of the result
            return exc

    with ThreadPoolExecutor(len(calls)) as pool:
        return list(pool.map(guarded, calls))


def test_the_same_idempotency_key_at_once_saves_one_row_and_codes_stay_unique() -> None:
    from app.db import agent_actions as store

    agent_id = _agent()
    results = _race(*[lambda: store.insert(_row(agent_id, "turn-1:tool-1")) for _ in range(6)])
    assert sum(created for _row_, created in results) == 1
    assert len({row["id"] for row, _created in results}) == 1
    many = _race(*[lambda n=n: store.insert(_row(agent_id, f"key-{n}")) for n in range(12)])
    codes = [row["code"] for row, _created in many] + [results[0][0]["code"]]
    assert len(set(codes)) == 13


def test_two_decisions_at_once_decide_once() -> None:
    from app.core import agent_actions
    from app.db import agent_actions as store

    agent_id = _agent()
    row, _ = store.insert(_row(agent_id, "k"))
    digest = row["payload_hash"]
    results = _race(
        lambda: agent_actions._apply(row["id"], "approve", "app", digest, "phone", "r-1", None, False),
        lambda: agent_actions._apply(row["id"], "skip", "chat_app", digest, "chat", "r-2", None, False),
    )
    winners = [result for result in results if isinstance(result, tuple)]
    losers = [result for result in results if isinstance(result, Exception)]
    assert len(winners) == 1 and winners[0][1] is False
    assert len(losers) == 1 and isinstance(losers[0], agent_actions.AlreadyDecided)
    assert store.get(row["id"])["decision"] == winners[0][0]["decision"]
    # The same approval twice at once: one applies, the other is told it already did.
    other, _ = store.insert(_row(agent_id, "k2"))
    twice = _race(*[lambda rid=rid: agent_actions._apply(other["id"], "approve", "app", digest, None, rid,
                                                         None, False)
                    for rid in ("a", "b")])
    assert sorted(already for _r, already in twice) == [False, True]


def test_two_claims_at_once_give_one_token() -> None:
    from app.db import agent_actions as store
    from app.db.base import get_db

    agent_id = _agent()
    row, _ = store.insert(_row(agent_id, "k"))
    with get_db() as conn:
        conn.cursor().execute("UPDATE agent_actions SET status='approved',decision='approve' WHERE id=%s",
                              (row["id"],))
    tokens = [uuid4().hex for _ in range(5)]
    claimed = _race(*[lambda token=token: store.claim(row["id"], token) for token in tokens])
    assert claimed.count(True) == 1
    winner = tokens[claimed.index(True)]
    assert store.get(row["id"])["attempt_token"] == winner
    assert not store.finish(row["id"], tokens[(claimed.index(True) + 1) % 5], "done")
    assert store.finish(row["id"], winner, "done", result={"message_id": "m"})
    assert store.get(row["id"])["status"] == "done"


def test_a_crashed_claim_is_probed_once_and_never_sent_twice(monkeypatch: MonkeyPatch) -> None:
    from datetime import datetime, timedelta, timezone

    from app.core import agent_actions, owner_agent
    from app.db import agent_actions as store
    from app.db.base import get_db

    class Probe:
        sent: list[str] = []

        async def probe(self, action: dict[str, Any]) -> str:
            return "unknown"

        async def execute(self, action: dict[str, Any], token: str) -> dict[str, Any]:
            self.sent.append(action["id"])
            return {}

    agent_id = _agent()
    row, _ = store.insert(_row(agent_id, "k"))
    with get_db() as conn:
        conn.cursor().execute("UPDATE agent_actions SET status='approved',decision='approve' WHERE id=%s",
                              (row["id"],))
    assert store.claim(row["id"], "dead-process")
    with get_db() as conn:
        conn.cursor().execute("UPDATE agent_actions SET claimed_at=%s WHERE id=%s",
                              (datetime.now(timezone.utc) - agent_actions.RECOVERY_GRACE - timedelta(minutes=1),
                               row["id"]))
    probe = Probe()
    monkeypatch.setattr(agent_actions, "EXECUTORS", {("mail.send", "fake_mail"): probe})
    monkeypatch.setattr(owner_agent, "local_active", lambda: {"id": agent_id})
    monkeypatch.setattr(owner_agent, "publish", lambda: None)
    asyncio.run(agent_actions.run_once())
    asyncio.run(agent_actions.run_once())
    assert store.get(row["id"])["status"] == "unsure" and probe.sent == []


def test_retire_cancels_actions_in_its_one_transaction(monkeypatch: MonkeyPatch) -> None:
    from app.db import agent_actions as store
    from app.db import owner_agents

    agent_id = _agent()
    row, _ = store.insert(_row(agent_id, "k"))
    real = store.cancel_open_in

    def fail(cursor: Any, aid: str) -> int:
        real(cursor, aid)
        raise RuntimeError("connection lost")

    monkeypatch.setattr(store, "cancel_open_in", fail)
    with pytest.raises(RuntimeError):
        owner_agents.retire(agent_id, "retired")
    assert owner_agents.get(agent_id)["set_aside_at"] is None
    assert store.get(row["id"])["status"] == "waiting"
    monkeypatch.setattr(store, "cancel_open_in", real)
    done = owner_agents.retire(agent_id, "retired")
    assert done["cancelled"] == 1 and store.get(row["id"])["status"] == "cancelled"


def test_an_insert_racing_a_retire_never_leaves_a_waiting_row(monkeypatch: MonkeyPatch) -> None:
    """The retire holds the agent row while it cancels; an insert then waits and is refused."""
    import time

    from app.db import agent_actions as store
    from app.db import owner_agents

    agent_id = _agent()
    real = store.cancel_open_in

    def slow(cursor: Any, aid: str) -> int:
        cancelled = real(cursor, aid)
        time.sleep(0.6)  # Still inside the retire's transaction.
        return cancelled

    monkeypatch.setattr(store, "cancel_open_in", slow)

    def late_insert() -> Any:
        time.sleep(0.2)
        return store.insert(_row(agent_id, "during-retire"))

    retired, inserted = _race(lambda: owner_agents.retire(agent_id, "retired"), late_insert)
    assert retired["cancelled"] == 0
    assert isinstance(inserted, ValueError) and "does not exist" in str(inserted)
    assert store.list_for_agent(agent_id) == []


def _unsure_row(agent_id: str, key: str) -> dict[str, Any]:
    from app.db import agent_actions as store
    from app.db.base import get_db

    row, _ = store.insert(_row(agent_id, key))
    with get_db() as conn:
        conn.cursor().execute(
            "UPDATE agent_actions SET status='unsure',decision='approve',decided_via='app',decided_at=NOW(),"
            "attempt_token='dead',attempts=1,claimed_at=NOW() WHERE id=%s", (row["id"],))
    # The row as an unsure card draws it (attempts 1), not as inserted: a Send
    # again names the count its card showed, and a stale count is refused.
    return store.get(row["id"])


def test_settle_unsure_writes_only_an_unsure_row() -> None:
    from app.db import agent_actions as store
    from app.db.base import get_db

    agent_id = _agent()
    row = _unsure_row(agent_id, "k")
    with get_db() as conn:
        store.settle_unsure(conn, row["id"], status="approved", decision="send_again", via="app", by=None,
                            request_id="tap-1", result=None, error=None)
    settled = store.get(row["id"])
    assert (settled["status"], settled["attempt_token"], settled["claimed_at"]) == ("approved", None, None)
    assert settled["decided_request_id"] == "tap-1" and settled["attempts"] == 1
    with get_db() as conn:  # No longer unsure: a second write changes nothing.
        store.settle_unsure(conn, row["id"], status="skipped", decision="dismiss", via="app", by=None,
                            request_id="tap-2", result={"owner": "did_not_go"}, error=None)
    assert store.get(row["id"])["status"] == "approved"


@pytest.mark.parametrize("rival", ["dismiss", "send_again"])
def test_two_settlements_of_one_unsure_row_at_once_send_at_most_once(
    monkeypatch: MonkeyPatch, rival: str,
) -> None:
    from app.core import agent_actions, owner_agent
    from app.db import agent_actions as store

    import threading
    import time

    agent_id = _agent()
    row = _unsure_row(agent_id, "k")
    digest = row["payload_hash"]
    # Both transactions really overlap: they start together, and the first to
    # settle holds its transaction open while the other reaches the row.
    start = threading.Barrier(2)
    real = store.settle_unsure

    def held(*args: Any, **kwargs: Any) -> None:
        real(*args, **kwargs)
        time.sleep(0.5)  # Still inside that settlement's transaction.

    monkeypatch.setattr(store, "settle_unsure", held)

    def settle(decision: str, by: str, tap: str) -> Any:
        start.wait()
        shown = row["attempts"] if decision == "send_again" else None
        return agent_actions._apply(row["id"], decision, "app", digest, by, tap, None, False, shown)

    results = _race(lambda: settle("send_again", "phone", "tap-1"), lambda: settle(rival, "laptop", "tap-2"))
    applied = [result for result in results if isinstance(result, tuple) and result[1] is False]
    assert len(applied) == 1  # Exactly one settlement wins.
    for result in results:
        if isinstance(result, Exception):
            assert isinstance(result, agent_actions.AlreadyDecided)
        elif result[1] is True:
            assert result[0]["decision"] == "send_again"  # The other tap of the same button.

    class Mail:
        sent: list[str] = []

        async def execute(self, action: dict[str, Any], token: str) -> dict[str, Any]:
            self.sent.append(action["id"])
            return {}

        async def probe(self, action: dict[str, Any]) -> str:
            return "unknown"

    mail = Mail()
    monkeypatch.setattr(agent_actions, "EXECUTORS", {("mail.send", "fake_mail"): mail})
    monkeypatch.setattr(owner_agent, "local_active", lambda: {"id": agent_id})
    monkeypatch.setattr(owner_agent, "publish", lambda: None)
    asyncio.run(agent_actions.run_once())
    asyncio.run(agent_actions.run_once())
    final = store.get(row["id"])
    if final["decision"] == "send_again":
        assert final["status"] == "done" and mail.sent == [row["id"]]
    else:
        assert final["status"] == "skipped" and mail.sent == []


def test_an_existing_database_gains_the_tables_on_upgrade() -> None:
    from app.db import base, database

    with base.get_db() as conn:
        c = conn.cursor()
        c.execute("DROP TABLE IF EXISTS agent_actions, agent_action_rules")
        c.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY)")
        c.execute("DELETE FROM schema_version")
        c.execute("INSERT INTO schema_version (version) VALUES (%s)", (database.SCHEMA_VERSION,))
        # Stamped by the build before this one: the column pass runs once more.
        database._set_marker(c, database.MIGRATIONS_FINGERPRINT_KEY, "an-older-build")
    database.init_database()
    with base.get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT to_regclass('agent_actions') AS a, to_regclass('agent_action_rules') AS r")
        found = c.fetchone()
        assert found["a"] and found["r"]
        c.execute("SELECT indexname FROM pg_indexes WHERE tablename='agent_actions'")
        assert "idx_agent_actions_idem" in {row["indexname"] for row in c.fetchall()}
        assert database._get_marker(c, database.MIGRATIONS_FINGERPRINT_KEY) == database.migrations_fingerprint()

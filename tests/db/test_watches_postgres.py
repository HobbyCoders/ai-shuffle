"""Watch cursor, budget, leases and populated upgrade on disposable PostgreSQL."""

from __future__ import annotations
from typing import Any
from pytest import MonkeyPatch
from concurrent.futures import ThreadPoolExecutor
import pytest

from tests.db.test_bounded_maintenance_postgres import cluster, pg  # noqa: F401


@pytest.fixture
def watchpg(pg: Any, monkeypatch: MonkeyPatch) -> Any:
    from app.db import watches as store, watch_migration

    # Production helpers intentionally inspect public. This fixture gives each
    # test a private search_path; use identical real catalog queries there.
    def table_exists(c: Any, table: Any) -> Any:
        c.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema=current_schema()"
            " AND table_name=%s",
            (table,),
        )
        return c.fetchone() is not None

    monkeypatch.setattr(watch_migration, "table_exists", table_exists)
    return pg


def test_real_watch_transactions_and_reopen(watchpg: Any, monkeypatch: MonkeyPatch) -> None:
    from app.db import watches as store

    sql, _, _, _, _, connect = watchpg
    monkeypatch.setattr(store, "get_db", lambda: connect(False))
    sql("CREATE TABLE agents(id TEXT PRIMARY KEY)")
    sql("CREATE TABLE sessions(id TEXT PRIMARY KEY)")
    sql("INSERT INTO agents VALUES ('default')")
    with connect(False) as conn:
        store.create_schema(conn.cursor())
        store.create_schema(conn.cursor())  # Reopening must be idempotent in a private search_path.
    wid = store.create(
        owner="admin",
        creating_session_id=None,
        worker_id="worker",
        agent_id="default",
        description="Reminder",
        source={"kind": "schedule", "interval_seconds": 60},
        filter={},
        action="alert",
        permissions={"tools": [], "read_only": True},
        daily_budget_usd=1,
    )
    watch = store.get(wid)
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert (
            sum(pool.map(lambda _: store.checkpoint(watch, [("one", {})], {"next": 1}), range(8)))
            == 1
        )
    assert store.get(wid)["cursor"] == {"next": 1}
    event = store.events(wid)[0]
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(lambda _: store.reserve(wid, event["id"], 1), range(8))) == 1
    assert store.claim_delivery(event["id"], "first")
    assert not store.claim_delivery(event["id"], "second")
    store.release_delivery(event["id"], "first")
    assert store.claim_delivery(event["id"], "second")
    store.settle(event["id"], 0.9)
    store.append_events(store.get(wid), [("two", {})])
    # The row's own legacy budget ($1, $0.90 spent) no longer pauses it: only
    # the owner's spending limits, asked before this call, hold money.
    assert store.reserve(wid, store.events(wid, ("pending",))[0]["id"], 0.25)
    assert store.get(wid)["status"] == "active"

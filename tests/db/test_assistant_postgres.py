"""Watch transactions and restart contracts on disposable PostgreSQL."""

from __future__ import annotations
from pytest import MonkeyPatch
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4
from tests.db.postgres_harness import pg_schema, requires_real_pg  # noqa: F401

pytestmark = requires_real_pg


def live_agent(identity: str) -> str:
    """A live owner agent, written as creation writes one: a claim, then its
    conversation. Its own owner, so it never meets another test's agent."""
    from app.db import base, owner_agents

    row = owner_agents.claim(profile_id="agent", home_device_id=identity, owner="owner-" + identity)
    with base.get_db() as conn:
        assert owner_agents.finish_claim(row["id"], "chat-" + identity, "agent", conn)
    return row["id"]


def test_real_postgres_atomic_cursor_budget_and_restart(monkeypatch: MonkeyPatch) -> None:
    from app.core.config import settings
    from app.db import base, watches as store

    identity = "watch-pg-" + uuid4().hex
    monkeypatch.setattr(settings, "instance_id", identity)
    wid = store.create(
        owner="admin",
        creating_session_id=None,
        worker_id=identity,
        agent_id="default",
        description="Watch",
        source={"kind": "schedule", "interval_seconds": 60},
        filter={},
        action="alert",
        permissions={"tools": [], "read_only": True},
        daily_budget_usd=1,
    )
    watch = store.get(wid)
    with ThreadPoolExecutor(max_workers=4) as executor:
        writes = list(
            executor.map(lambda _: store.checkpoint(watch, [("one", {})], {"next": 1}), range(8))
        )
    assert sum(writes) == 1
    event = store.events(wid)[0]
    with ThreadPoolExecutor(max_workers=4) as executor:
        admissions = list(executor.map(lambda _: store.reserve(wid, event["id"], 1), range(8)))
    assert sum(admissions) == 1
    base.close_pool()
    base.init_pool(min_conn=1, max_conn=6)
    assert store.get(wid)["cursor"] == {"next": 1}
    assert len(store.events(wid)) == 1


def _duties(identity: str, agent_id: str) -> list[tuple[str, str]]:
    """Two duties of one agent, each with one pending event."""
    from app.db import agent_duties, base, watches as store

    pairs = []
    for name in ("inbox", "pull requests"):
        wid = store.create(
            owner="admin", creating_session_id=None, worker_id=identity, agent_id="default",
            description=name, source={"kind": "schedule", "interval_seconds": 60}, filter={},
            action="work", permissions={"capabilities": [], "read_only": False},
            daily_budget_usd=0.5,
        )
        with base.get_db() as conn:
            agent_duties.create(conn, wid, dict(
                agent_id=agent_id, instruction="Check", model="haiku", per_run_cap_usd=0.5,
            ))
        store.checkpoint(store.get(wid), [("one", {})], {"next": 1})
        pairs.append((wid, store.events(wid)[0]["id"]))
    return pairs


def test_two_duties_admitted_together_both_run_and_count_once_each_in_the_owners_limit(
    monkeypatch: MonkeyPatch,
) -> None:
    """No agent cap or duty budget of its own (their legacy columns say $0.50
    here): two duties of one agent reserving at the same moment, each on its
    own connection, are both admitted, and the owner's one limit counts each
    reservation once."""
    from datetime import datetime, timezone

    from app.core import spending_limits
    from app.core.config import settings
    from app.db import watches as store

    identity = "duty-pg-" + uuid4().hex
    agent_id = live_agent(identity)
    monkeypatch.setattr(settings, "instance_id", identity)
    monkeypatch.setattr(spending_limits, "assistant_id", lambda: identity)
    pairs = _duties(identity, agent_id)
    day = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda pair: store.reserve(*pair, 1.0), pairs))
    assert results == [True, True]
    assert all(store.get(wid)["status"] == "active" for wid, _ in pairs)
    assert store.agent_spent(agent_id, day) == 2.0
    assert spending_limits.status()["spent_today_usd"] == 2.0


def test_a_renewal_after_midnight_counts_on_the_day_it_runs_on_real_postgres(
    monkeypatch: MonkeyPatch,
) -> None:
    """A run admitted before midnight renews while another duty of the same
    agent reserves: both go ahead (no agent cap), the renewal restamps
    ``admitted_at``, and the owner's limit counts each hold once."""
    from datetime import datetime, timedelta, timezone

    from app.core import spending_limits
    from app.core.config import settings
    from app.db import base, watches as store

    identity = "duty-pg-" + uuid4().hex
    agent_id = live_agent(identity)
    monkeypatch.setattr(settings, "instance_id", identity)
    monkeypatch.setattr(spending_limits, "assistant_id", lambda: identity)
    (first, held), second = _duties(identity, agent_id)
    day = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    assert store.reserve(first, held, 1.0)
    assert store.claim_delivery(held, "lease")
    with base.get_db() as conn:
        conn.cursor().execute(
            "UPDATE watch_events SET admitted_at=%s,deadline_at=%s WHERE id=%s",
            (day - timedelta(hours=1), day - timedelta(minutes=50), held),
        )
    # Still in flight after midnight: it counts before anything renews it.
    assert spending_limits.status()["spent_today_usd"] == 1.0
    with ThreadPoolExecutor(max_workers=2) as executor:
        renewed = executor.submit(store.renew_admission, held, "lease", 600, readmit=True)
        other = executor.submit(store.reserve, *second, 1.0)
        renewed, other = renewed.result(timeout=20), other.result(timeout=20)
    assert other is True and renewed["status"] == "admitted"
    assert store.at(renewed["admitted_at"]) >= day
    assert spending_limits.status()["spent_today_usd"] == 2.0

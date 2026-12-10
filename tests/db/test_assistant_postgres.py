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


def test_two_duties_racing_for_the_agents_daily_cap_cannot_both_pass(
    monkeypatch: MonkeyPatch,
) -> None:
    """Two duties of one agent reserve at the same moment, each on its own
    connection and watch row: only one fits under the agent's cap (#2261)."""
    import threading
    from datetime import datetime, timezone

    from app.core.config import settings
    from app.db import agent_duties, base, watches as store

    identity = "duty-pg-" + uuid4().hex
    agent_id = live_agent(identity)
    monkeypatch.setattr(settings, "instance_id", identity)
    pairs = []
    for name in ("inbox", "pull requests"):
        wid = store.create(
            owner="admin", creating_session_id=None, worker_id=identity, agent_id="default",
            description=name, source={"kind": "schedule", "interval_seconds": 60}, filter={},
            action="work", permissions={"capabilities": [], "read_only": False},
            daily_budget_usd=5,
        )
        with base.get_db() as conn:
            agent_duties.create(conn, wid, dict(
                agent_id=agent_id, instruction="Check", model="haiku", per_run_cap_usd=0.5,
            ))
        store.checkpoint(store.get(wid), [("one", {})], {"next": 1})
        pairs.append((wid, store.events(wid)[0]["id"]))

    # Both transactions are past their watch-row update before either reads the
    # agent's spend; then each reads and waits for the other (or, while the
    # agent lock holds one back, for a second) before it writes. Without the
    # lock both read $0 and both are admitted.
    arrived, read = threading.Barrier(2), threading.Barrier(2)
    real_lock, real_spent = store._agent_lock, store._agent_spent

    def lock(c, aid):
        arrived.wait(timeout=10)
        real_lock(c, aid)

    def spent(*args, **kwargs):
        total = real_spent(*args, **kwargs)
        try:
            read.wait(timeout=1)
        except threading.BrokenBarrierError:
            pass
        return total

    monkeypatch.setattr(store, "_agent_lock", lock)
    monkeypatch.setattr(store, "_agent_spent", spent)
    day = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)

    def reserve(pair):
        try:
            return store.reserve(*pair, 0.5, agent=(agent_id, 0.75, day))
        except store.AgentCapReached:
            return "held"

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(reserve, pairs))
    assert sorted(map(str, results)) == ["True", "held"]
    assert store.agent_spent(agent_id, day) == 0.5


def test_a_renewal_and_a_reservation_racing_for_the_agents_cap_on_real_postgres(
    monkeypatch: MonkeyPatch,
) -> None:
    """A run admitted before midnight renews while another duty of the same
    agent reserves: the renewal holds the agent lock (watch, agent, event, the
    order ``reserve`` takes), the in-flight run counts for the other duty, the
    renewal restamps ``admitted_at``, and the owner's limit sees the hold."""
    from datetime import datetime, timedelta, timezone

    from app.core import spending_limits
    from app.core.config import settings
    from app.db import agent_duties, base, watches as store

    identity = "duty-pg-" + uuid4().hex
    agent_id = live_agent(identity)
    monkeypatch.setattr(settings, "instance_id", identity)
    monkeypatch.setattr(spending_limits, "assistant_id", lambda: identity)
    pairs = []
    for name in ("inbox", "pull requests"):
        wid = store.create(
            owner="admin", creating_session_id=None, worker_id=identity, agent_id="default",
            description=name, source={"kind": "schedule", "interval_seconds": 60}, filter={},
            action="work", permissions={"capabilities": [], "read_only": False},
            daily_budget_usd=5,
        )
        with base.get_db() as conn:
            agent_duties.create(conn, wid, dict(
                agent_id=agent_id, instruction="Check", model="haiku", per_run_cap_usd=0.5,
            ))
        store.checkpoint(store.get(wid), [("one", {})], {"next": 1})
        pairs.append((wid, store.events(wid)[0]["id"]))
    (first, held), second = pairs
    day = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    assert store.reserve(first, held, 0.5, agent=(agent_id, 0.5, day))
    assert store.claim_delivery(held, "lease")
    with base.get_db() as conn:
        conn.cursor().execute(
            "UPDATE watch_events SET admitted_at=%s,deadline_at=%s WHERE id=%s",
            (day - timedelta(hours=1), day - timedelta(minutes=50), held),
        )
    # Still in flight after midnight: it counts for the agent's cap and the
    # owner's limit before anything renews it.
    assert store.agent_spent(agent_id, day) == 0.5
    assert spending_limits.status()["spent_today_usd"] == 0.5

    def renew():
        return store.renew_admission(held, "lease", 600, (agent_id, 0.5, day))

    def reserve():
        try:
            return store.reserve(*second, 0.5, agent=(agent_id, 0.5, day))
        except store.AgentCapReached:
            return "held"

    with ThreadPoolExecutor(max_workers=2) as executor:
        renewed, other = executor.submit(renew), executor.submit(reserve)
        renewed, other = renewed.result(timeout=20), other.result(timeout=20)
    assert other == "held" and renewed["status"] == "admitted"
    assert store.at(renewed["admitted_at"]) >= day
    assert store.agent_spent(agent_id, day) == 0.5

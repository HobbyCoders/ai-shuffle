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


def test_each_attempts_source_survives_many_wakes_and_an_owner_resume_on_real_postgres(
    monkeypatch: MonkeyPatch,
) -> None:
    """21 automated attempts of one parked turn, then the owner's message
    resumes it in place: every attempt's own source is read back from real
    PostgreSQL, none dropped and none taken from the row's latest source."""
    from app.core import session_runtime, spending_limits
    from app.core.config import settings
    from app.db import base, database, runs, turns

    identity = "attempts-pg-" + uuid4().hex
    monkeypatch.setattr(settings, "instance_id", identity)
    sid, profile = "chat-" + uuid4().hex, "profile-" + uuid4().hex
    database.create_profile(profile, "Attempts", None, {})
    database.create_session(sid, profile, mode="chat", is_active=True, target_instance_id=identity)

    def lease(n: int) -> str:
        with base.get_db() as conn:
            conn.cursor().execute("UPDATE runs SET lease_expires_at=NOW() - INTERVAL '5 minutes'"
                                  " WHERE session_id=%s AND state='active'", (sid,))
        return runs.claim_run(sid, f"runner-{n}", 60)["id"]

    first = turns.enqueue_turn(sid, "agent_message", prompt="work", profile_id=profile)
    current = turns.start_turn(first["id"], run_id=lease(0))
    started = [current["run_id"]]
    for n in range(1, 21):
        assert turns.park_turn(current["id"], ["monitor"])
        wake = turns.enqueue_turn(sid, "unpark", prompt="next", profile_id=profile)
        current = turns.start_turn(wake["id"], run_id=lease(n),
                                   can_resume=session_runtime.SessionRuntime._can_resume_parked)
        assert current["id"] == first["id"]
        started.append(current["run_id"])
    assert turns.park_turn(current["id"], ["monitor"])
    owner = turns.enqueue_turn(sid, "user", prompt="me", profile_id=profile, person_entered=True)
    resumed = turns.start_turn(owner["id"], run_id=lease(21),
                               can_resume=session_runtime.SessionRuntime._can_resume_parked)
    assert resumed["id"] == first["id"] and resumed["source"] == "user"
    with base.get_db() as conn:
        records = spending_limits._attempt_records(conn.cursor(), [first["id"]])
    assert len(records) == 22
    for run in started:
        assert not spending_limits._attempt_person(resumed["source"], resumed["payload"],
                                                   records[(first["id"], run)])
    assert spending_limits._attempt_person(resumed["source"], resumed["payload"],
                                           records[(first["id"], resumed["run_id"])])


def test_a_delete_committing_mid_settlement_leaves_one_figure_on_real_postgres(
    monkeypatch: MonkeyPatch,
) -> None:
    """A duty run's turn booked $0.60 and ended. While its settlement reads
    the run's bookings and then what a delete kept, the run's session is
    deleted on another connection and commits in between (a real delete:
    its bookings unlinked, $0.60 kept). The settlement reads one snapshot:
    $0.60, before and after the delete, never the booking and the kept copy
    together ($1.20)."""
    from app.core import spending_limits
    from app.core.config import settings
    from app.core.query_persistence import usage_settlement_key
    from app.db import analytics, base, database, mobile_tool_identity, runs, turns
    from app.db import watches as store

    mobile_tool_identity.init_schema()  # As startup does; a delete reads it.
    identity = "settle-pg-" + uuid4().hex
    agent_id = live_agent(identity)
    monkeypatch.setattr(settings, "instance_id", identity)
    monkeypatch.setattr(spending_limits, "assistant_id", lambda: identity)
    [(wid, eid), _] = _duties(identity, agent_id)
    sid, profile = "duty-run-" + uuid4().hex, "profile-" + uuid4().hex
    database.create_profile(profile, "Duty", None, {})
    database.create_session(sid, profile, mode="chat", is_active=True, target_instance_id=identity)
    assert store.reserve(wid, eid, 1.0)
    with base.get_db() as conn:
        conn.cursor().execute("UPDATE watch_events SET status='running',session_id=%s WHERE id=%s",
                              (sid, eid))
    turn = turns.enqueue_turn(sid, "watch", prompt="duty", profile_id=profile, command_id=eid)
    turn = turns.start_turn(turn["id"], run_id=runs.claim_run(sid, "runner", 60)["id"])
    assert analytics.settle_turn_usage(sid, usage_settlement_key(sid, turn), cost_usd=0.6,
                                       turn_increment=1)
    turns.settle_turn(turn["id"], "completed")
    assert spending_limits.run_cost(sid, 1.0, ran=True) == 0.6

    read_calls = spending_limits._in_flight
    deleted = []

    def delete_between(*args, **kwargs):
        # The settlement has read the run's bookings; the delete commits now.
        if not deleted:
            with ThreadPoolExecutor(max_workers=1) as executor:
                deleted.append(executor.submit(database.delete_session, sid).result(timeout=20))
        return read_calls(*args, **kwargs)

    monkeypatch.setattr(spending_limits, "_in_flight", delete_between)
    assert spending_limits.run_cost(sid, 1.0, ran=True) == 0.6
    assert deleted and database.get_session(sid) is None
    monkeypatch.setattr(spending_limits, "_in_flight", read_calls)
    with base.get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT SUM(cost_usd) AS kept FROM assistant_limit_carry WHERE session_id=%s",
                       (sid,))
        assert float(cursor.fetchone()["kept"]) == 0.6
    assert spending_limits.run_cost(sid, 1.0, ran=True) == 0.6


def test_a_finish_closing_a_run_and_its_release_or_renewal_never_both_win_on_real_postgres(
    monkeypatch: MonkeyPatch,
) -> None:
    """A finish closing an admitted run (``decide_cost``) races, on its own
    connection, a release of that admission and a renewal of it. Against a
    release exactly one wins: closed at its figure and no longer admitted,
    or released with no figure (and then nothing is posted). A renewal never
    reopens a closed run: it ends running at the figure, never admitted."""
    from app.core import spending_limits
    from app.core.config import settings
    from app.db import watches as store

    identity = "close-pg-" + uuid4().hex
    agent_id = live_agent(identity)
    monkeypatch.setattr(settings, "instance_id", identity)
    monkeypatch.setattr(spending_limits, "assistant_id", lambda: identity)
    [(wid, first), _] = _duties(identity, agent_id)
    store.update_event(first, status="cancelled")

    def admitted(n: int) -> str:
        store.checkpoint(store.get(wid), [(f"slot-{n}", {})], {"next": n + 2})
        [eid] = [e["id"] for e in store.events(wid, ("pending",))]
        assert store.reserve(wid, eid, 1.0, max_per_hour=100) and store.claim_delivery(eid, "lease")
        return eid

    released_wins = closed_wins = 0
    with ThreadPoolExecutor(max_workers=2) as executor:
        for n in range(12):
            eid = admitted(n)
            close = executor.submit(store.decide_cost, eid, 0.6)
            release = executor.submit(store.release_admission, eid, "pending")
            decided, released = close.result(timeout=20), release.result(timeout=20)
            assert (decided is not None) != released
            row = next(e for e in store.events(wid) if e["id"] == eid)
            if released:
                released_wins += 1
                assert (row["status"], row["cost_usd"]) == ("pending", None)
                assert store.decide_cost(eid, 0.6) is None
                store.update_event(eid, status="cancelled")
            else:
                closed_wins += 1
                assert (row["status"], row["cost_usd"]) == ("running", 0.6)
                assert store.finish_work(eid, 0.6, None) is False
        for n in range(12, 18):
            eid = admitted(n)
            close = executor.submit(store.decide_cost, eid, 0.6)
            renew = executor.submit(store.renew_admission, eid, "lease", 600, readmit=True)
            assert close.result(timeout=20) == 0.6
            renew.result(timeout=20)
            row = next(e for e in store.events(wid) if e["id"] == eid)
            assert (row["status"], row["cost_usd"]) == ("running", 0.6)
            assert store.renew_admission(eid, "lease") is None
            assert not store.release_admission(eid, "pending")
            assert store.finish_work(eid, 0.6, None) is False
    assert released_wins + closed_wins == 12


def test_coordinated_spend_kept_without_the_device_id_counts_once_it_is_back_on_real_postgres(
    monkeypatch: MonkeyPatch,
) -> None:
    """R8 S1/S2 on real PostgreSQL: a coordinator chat ($0.60 booked) and its
    Task worker ($0.80 booked), both this device's, deleted while the device
    id cannot be read. The delete commits; once the id is back the owner's
    limit counts both, once, the worker is still a job, and its later spend
    counts. A different device id read back counts neither."""
    from app.core import orchestration_limits, spending_limits
    from app.core.config import settings
    from app.core.query_persistence import usage_settlement_key
    from app.db import analytics, base, database, mobile_tool_identity, runs, turns
    from app.network import identity, runners

    mobile_tool_identity.init_schema()
    identity_id = "deferred-pg-" + uuid4().hex
    monkeypatch.setattr(settings, "instance_id", identity_id)
    monkeypatch.setattr(spending_limits, "assistant_id", lambda: identity_id)
    state = {"readable": True, "device": "dev-owner"}

    def self_device_id():
        if not state["readable"]:
            raise identity.IdentityError("Device identity is missing.")
        return state["device"]

    monkeypatch.setattr(runners, "self_device_id", self_device_id)
    profile = "profile-" + uuid4().hex
    database.create_profile(profile, "Coordinator", None, {})
    sid, worker = "chat-" + uuid4().hex, "worker-" + uuid4().hex
    database.create_session(sid, profile, mode="chat", is_active=True, target_instance_id=identity_id)
    database.create_session(worker, profile, title="Worker", parent_session_id=sid, is_worker=True,
                            hidden=True, target_instance_id=identity_id)
    with base.get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET owner_device_id='dev-owner' WHERE id IN (%s,%s)",
                              (sid, worker))
    assert orchestration_limits.role(sid) == "coordinator" and orchestration_limits.role(worker) == "job"

    def booked(session_id, cost):
        with base.get_db() as conn:  # The previous run's lease has lapsed, as on a later pass.
            conn.cursor().execute("UPDATE runs SET lease_expires_at=NOW() - INTERVAL '5 minutes'"
                                  " WHERE session_id=%s AND state='active'", (session_id,))
        turn = turns.enqueue_turn(session_id, "agent_message", prompt="work", profile_id=profile)
        turn = turns.start_turn(turn["id"], run_id=runs.claim_run(session_id, "runner-" + uuid4().hex, 60)["id"])
        assert analytics.settle_turn_usage(session_id, usage_settlement_key(session_id, turn), cost_usd=cost,
                                           turn_increment=1)
        turns.settle_turn(turn["id"], "completed")

    booked(sid, 0.6)
    booked(worker, 0.8)
    assert spending_limits.status()["spent_today_usd"] == 1.4
    state["readable"] = False
    assert database.delete_session(sid)
    state["readable"] = True
    assert database.get_session(sid) is None
    assert spending_limits.status()["spent_today_usd"] == 1.4
    assert orchestration_limits.role(worker) == "job"
    booked(worker, 0.2)
    assert spending_limits.status()["spent_today_usd"] == 1.6
    state["device"] = "dev-new"
    assert spending_limits.status()["spent_today_usd"] == 0.0


def test_the_pending_attribution_columns_upgrade_an_old_schema_in_place_on_real_postgres() -> None:
    """An install from before the deferred attribution: its kept rows and job
    marks have no pending columns. The schema pass adds them (twice is the
    same as once), keeps every row, and every old row still counts."""
    from app.core import spending_limits
    from app.db import base
    from app.db.spending_limits import create_schema

    namespace = "old_" + uuid4().hex[:12]
    with base.get_db() as conn:
        cursor = conn.cursor()
        try:
            cursor.execute(f"CREATE SCHEMA {namespace}")
            cursor.execute(f"SET LOCAL search_path TO {namespace}")
            cursor.execute("""CREATE TABLE assistant_limit_carry (
                key TEXT PRIMARY KEY, assistant_id TEXT NOT NULL, session_id TEXT NOT NULL,
                cost_usd DOUBLE PRECISION NOT NULL, booked_at TIMESTAMPTZ NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
            cursor.execute("""CREATE TABLE assistant_job_marks (
                session_id TEXT PRIMARY KEY, assistant_id TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
            cursor.execute("INSERT INTO assistant_limit_carry (key, assistant_id, session_id, cost_usd, booked_at)"
                           " VALUES ('old-1','me','s-old',0.7,NOW())")
            cursor.execute("INSERT INTO assistant_job_marks (session_id, assistant_id) VALUES ('child-old','me')")
            create_schema(cursor)
            create_schema(cursor)
            cursor.execute("SELECT key, cost_usd, pending_owner_device, pending_if_ours FROM assistant_limit_carry")
            rows = cursor.fetchall()
            assert [(r["key"], r["cost_usd"], r["pending_owner_device"], r["pending_if_ours"]) for r in rows] == [
                ("old-1", 0.7, None, True)]
            assert spending_limits._carry_counts(rows) == rows
            cursor.execute("SELECT session_id, pending_owner_device FROM assistant_job_marks")
            assert [(r["session_id"], r["pending_owner_device"]) for r in cursor.fetchall()] == [("child-old", None)]
        finally:
            conn.rollback()


def test_a_fingerprint_driven_boot_upgrades_an_old_install_on_real_postgres(monkeypatch: MonkeyPatch) -> None:
    """R9 S5 on real PostgreSQL, through the normal startup path. A database
    the previous build left: no pending columns, a kept row and a job mark,
    and that build's migration fingerprint (this build's sources with
    ``spending_limits.py`` as it was). ``init_database()`` must see a new
    fingerprint, run the column pass, keep both rows and their meaning, and
    stamp this build; a second boot changes nothing."""
    from app.core import spending_limits as accounting
    from app.db import base, database
    from tests.db.test_spending_limits_upgrade import previous_build_fingerprint

    identity_id = "upgrade-pg-" + uuid4().hex
    monkeypatch.setattr(accounting, "assistant_id", lambda: identity_id)
    database.init_database()
    old = previous_build_fingerprint(monkeypatch)
    assert old != database.migrations_fingerprint()
    mark = "child-" + uuid4().hex

    def columns(table):
        with base.get_db() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT column_name FROM information_schema.columns WHERE table_name=%s", (table,))
            return {row["column_name"] for row in cursor.fetchall()}

    with base.get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("ALTER TABLE assistant_limit_carry DROP COLUMN pending_owner_device")
        cursor.execute("ALTER TABLE assistant_limit_carry DROP COLUMN pending_if_ours")
        cursor.execute("ALTER TABLE assistant_job_marks DROP COLUMN pending_owner_device")
        cursor.execute("INSERT INTO assistant_limit_carry (key, assistant_id, session_id, cost_usd, booked_at)"
                       " VALUES (%s,%s,'s-old',0.7,NOW())", ("old-" + identity_id, identity_id))
        cursor.execute("INSERT INTO assistant_job_marks (session_id, assistant_id) VALUES (%s,'me')", (mark,))
        database._set_marker(cursor, database.MIGRATIONS_FINGERPRINT_KEY, old)
    assert "pending_owner_device" not in columns("assistant_limit_carry")

    database.init_database()  # The upgrade boot.

    assert {"pending_owner_device", "pending_if_ours"} <= columns("assistant_limit_carry")
    assert "pending_owner_device" in columns("assistant_job_marks")
    with base.get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT cost_usd, pending_owner_device, pending_if_ours FROM assistant_limit_carry"
                       " WHERE assistant_id=%s", (identity_id,))
        assert [(r["cost_usd"], r["pending_owner_device"], r["pending_if_ours"]) for r in cursor.fetchall()] == [
            (0.7, None, True)]
        cursor.execute("SELECT pending_owner_device FROM assistant_job_marks WHERE session_id=%s", (mark,))
        assert cursor.fetchone()["pending_owner_device"] is None
        assert accounting._carried(cursor, accounting._EPOCH) == 0.7
        assert database._get_marker(cursor, database.MIGRATIONS_FINGERPRINT_KEY) == database.migrations_fingerprint()
    database.init_database()  # A second boot is safe and changes nothing.
    with base.get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) AS n FROM assistant_limit_carry WHERE assistant_id=%s", (identity_id,))
        assert cursor.fetchone()["n"] == 1

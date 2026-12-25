"""The hand-off's checkout guard against real concurrent claims.

A move holds every other chat that uses its folder. These races are settled by
PostgreSQL's row locks and unique index, which the SQLite shim cannot show.
"""
from concurrent.futures import ThreadPoolExecutor
import os
import threading
import time
from uuid import uuid4

import psycopg2
from psycopg2.extras import RealDictCursor
import pytest

from app.core.config import settings
from app.db import base, checkouts, database, projects_v2, runs, turns
from app.network import handoff
from tests.db.postgres_harness import pg_schema, requires_real_pg  # noqa: F401
from tests.git_repo_helpers import hermetic_git_env, init_repo

pytestmark = requires_real_pg
BUSY = "Another session is working in this checkout"


@pytest.fixture
def folder(tmp_path, monkeypatch):
    """A project folder with one moving chat and three idle ones, ids in lock order."""
    hermetic_git_env(monkeypatch, tmp_path)
    repo = init_repo(tmp_path / "repo", branch="main")
    key = uuid4().hex
    project = projects_v2.upsert_project(f"git:example/{key}", name="repo")
    checkouts.upsert_checkout(project["id"], settings.effective_instance_id, str(repo))
    others = [f"{key}-{n}" for n in range(3)]
    moving = f"{key}-moving"
    for sid in (*others, moving):
        add_session(sid, project)
    yield {"path": str(repo), "project": project, "moving": database.get_session(moving), "others": others}
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM runs WHERE session_id LIKE %s", (key + "%",))
        cur.execute("DELETE FROM sessions WHERE id LIKE %s", (key + "%",))


def add_session(sid, project):
    with base.get_db() as conn:
        conn.cursor().execute("INSERT INTO sessions(id,title,project_v2_id) VALUES (%s,'x',%s)", (sid, project["id"]))


def hold(folder, held, holder="one"):
    handoff._hold_checkout(folder["moving"], folder["project"], folder["path"], None, handoff.HOLD + holder, held)


def owners(folder):
    return {sid: run["runner_id"] for sid in folder["others"] if (run := runs.get_active_run(sid))}


def pause_claims(monkeypatch, thread_name, sid):
    """Stop ``thread_name`` inside its open transaction, right after it claimed ``sid``."""
    reached, resume, pids = threading.Event(), threading.Event(), []

    class Cursor(RealDictCursor):
        def execute(self, sql, params=None):
            result = super().execute(sql, params)
            if (threading.current_thread().name.startswith(thread_name) and sql.startswith("INSERT INTO runs")
                    and params[1] == sid and not reached.is_set()):
                pids.append(self.connection.get_backend_pid())
                reached.set()
                assert resume.wait(20), "test never resumed the claim"
            return result

    original = base._PgDictConnection.cursor
    monkeypatch.setattr(base._PgDictConnection, "cursor",
                        lambda conn, *args, **kwargs: original(conn, *args, **{**kwargs, "cursor_factory": Cursor}))
    return reached, resume, pids


def wait_until_blocked_by(pid, pending):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        with base.get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT 1 FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))", (pid,))
            if cur.fetchone():
                return
        assert not pending.done(), pending.result()
        time.sleep(0.01)
    pytest.fail("the second claim never waited for the first")


def wait_until_lapsed(run_id):
    lapsed = False
    while not lapsed:
        time.sleep(0.05)
        with base.get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT lease_expires_at < NOW() AS lapsed FROM runs WHERE id=%s", (run_id,))
            lapsed = cur.fetchone()["lapsed"]


def test_all_users_are_held_in_one_commit_and_given_back_in_one(folder, monkeypatch):
    commits = []
    commit = base._PgDictConnection.commit

    def counted(conn):
        cur = conn.cursor()
        cur.execute("SELECT pg_current_xact_id_if_assigned() AS wrote")
        if cur.fetchone()["wrote"]:
            commits.append(1)
        return commit(conn)

    monkeypatch.setattr(base._PgDictConnection, "commit", counted)
    held = {}
    hold(folder, held)
    assert set(held) == set(folder["others"]) and len(commits) == 1
    assert owners(folder) == dict.fromkeys(folder["others"], handoff.HOLD + "one")
    handoff._release(held)
    assert owners(folder) == {} and held == {} and len(commits) == 2


def test_a_claim_that_fails_halfway_leaves_nothing_held(folder):
    first, middle, last = folder["others"]
    lapsed = runs.claim_run(first, "gone", -1)
    turn = runs.claim_run(last, "worker", 60)
    held = {}
    with pytest.raises(ValueError, match=BUSY):
        hold(folder, held)
    assert held == {}
    assert runs.get_active_run(middle) is None
    assert runs.get_active_run(first)["id"] == lapsed["id"]
    assert runs.get_active_run(last)["id"] == turn["id"]


@pytest.mark.parametrize("known_user", [True, False], ids=["in-the-scan", "created-after-the-scan"])
def test_a_turn_that_starts_while_the_scan_runs_never_shares_the_folder(folder, monkeypatch, known_user):
    """Admission as SessionRuntime does it: claim the lease, then ask ``admission_held``."""
    reservation = runs.claim_run(folder["moving"]["id"], handoff.HANDOFF + "target", 60)
    sid = folder["others"][1] if known_user else folder["others"][0] + "-late"
    scan, started = handoff._checkout_users, []

    def scan_then_turn(*args):
        found = scan(*args)
        if not started:
            if not known_user:
                add_session(sid, folder["project"])
            started.append(runs.claim_run(sid, "worker", 60))
        return found

    monkeypatch.setattr(handoff, "_checkout_users", scan_then_turn)
    held = {}
    with pytest.raises(ValueError, match=BUSY):
        hold(folder, held)
    handoff._release(held)
    # The move refused, and the turn also sees the reservation and stays queued.
    assert owners(folder) == ({sid: "worker"} if known_user else {})
    assert runs.get_active_run(sid)["id"] == started[0]["id"]
    assert handoff.admission_held(sid)
    runs.release_run(reservation["id"], reservation["fence_token"])
    assert not handoff.admission_held(sid)


def test_a_turn_that_starts_while_the_holds_are_placed_waits_and_is_refused(folder, monkeypatch):
    reached, resume, pids = pause_claims(monkeypatch, "mover", folder["others"][0])
    held = {}
    with ThreadPoolExecutor(1, thread_name_prefix="mover") as mover, ThreadPoolExecutor(1) as turn:
        moving = mover.submit(hold, folder, held)
        try:
            assert reached.wait(10)
            claim = turn.submit(runs.claim_run, folder["others"][0], "worker", 60)
            wait_until_blocked_by(pids[0], claim)
        finally:
            resume.set()
        moving.result(10)
        assert claim.result(10) is None
    assert set(held) == set(folder["others"])


@pytest.mark.parametrize("lapsed", [False, True], ids=["free", "all-leases-lapsed"])
def test_two_moves_over_the_same_chats_do_not_deadlock(folder, monkeypatch, lapsed):
    """The second waits at the first shared chat; exactly one of them holds them all."""
    first, middle, last = folder["others"]
    if lapsed:
        for sid in folder["others"]:
            runs.claim_run(sid, "gone", -1)
    reached, resume, pids = pause_claims(monkeypatch, "one", middle)
    with ThreadPoolExecutor(1, thread_name_prefix="one") as one, \
            ThreadPoolExecutor(1, thread_name_prefix="two") as two:
        winner = one.submit(runs.claim_runs, [last, middle, first], handoff.HOLD + "one", 60)
        try:
            assert reached.wait(10)
            loser = two.submit(runs.claim_runs, [last, first], handoff.HOLD + "two", 60)
            wait_until_blocked_by(pids[0], loser)
        finally:
            resume.set()
        assert set(winner.result(10)) == set(folder["others"])
        assert loser.result(10) is None
    assert owners(folder) == dict.fromkeys(folder["others"], handoff.HOLD + "one")


def test_a_lease_that_lapses_between_two_moves_does_not_deadlock_them(folder, monkeypatch):
    """The first move began while the lease was live, the second after it lapsed.

    Reaping every lapsed lease before claiming any chat would let the second
    hold the lapsed run while it waits for the first, which then needs that run.
    """
    first, middle, _last = folder["others"]
    lapsing = runs.claim_run(middle, "gone", 3)
    reached, resume, pids = pause_claims(monkeypatch, "one", first)
    with ThreadPoolExecutor(1, thread_name_prefix="one") as one, \
            ThreadPoolExecutor(1, thread_name_prefix="two") as two:
        early = one.submit(runs.claim_runs, [first, middle], handoff.HOLD + "one", 60)
        try:
            assert reached.wait(10)
            wait_until_lapsed(lapsing["id"])
            late = two.submit(runs.claim_runs, [first, middle], handoff.HOLD + "two", 60)
            wait_until_blocked_by(pids[0], late)
        finally:
            resume.set()
        assert early.result(10) is None
        assert late.result(10)[middle]["fence_token"] == lapsing["fence_token"] + 1
    assert owners(folder) == dict.fromkeys([first, middle], handoff.HOLD + "two")


def test_many_overlapping_moves_each_get_all_or_nothing(folder):
    a, b, c = folder["others"]
    sets = [[a, b], [b, c], [c, a], [c, b, a]]
    with ThreadPoolExecutor(4) as pool:
        for number in range(40):
            for sid in (a, b, c)[number % 4:]:
                runs.claim_run(sid, "gone", -1)  # Some leases lapsed, some chats free.
            start = threading.Barrier(4)

            def claim(index):
                start.wait(10)
                return runs.claim_runs(sets[index], f"{handoff.HOLD}{number}-{index}", 60)

            results = list(pool.map(claim, range(4)))
            # Any two of these sets share a chat.
            assert sum(result is not None for result in results) == 1, results
            active = owners(folder)
            for index, result in enumerate(results):
                mine = [sid for sid, owner in active.items() if owner == f"{handoff.HOLD}{number}-{index}"]
                assert sorted(mine) == sorted(result or {})
            for result in results:
                runs.release_runs((result or {}).values())
            with base.get_db() as conn:
                conn.cursor().execute("DELETE FROM runs WHERE session_id = ANY(%s)", ([a, b, c],))


def test_a_lapsed_hold_gives_way_to_a_turn_and_to_another_move(folder):
    abandoned = {}
    hold(folder, abandoned, "crashed")
    with base.get_db() as conn:
        conn.cursor().execute("UPDATE runs SET lease_expires_at = NOW() - INTERVAL '1 second' "
                              "WHERE runner_id = %s", (handoff.HOLD + "crashed",))
    turn = runs.claim_run(folder["others"][0], "worker", 60)
    assert turn["fence_token"] == 2
    runs.release_run(turn["id"], turn["fence_token"])
    held = {}
    hold(folder, held, "next")
    assert [held[sid]["fence_token"] for sid in folder["others"]] == [3, 2, 2]
    # The crashed move comes back: it can neither renew nor release its successor's holds.
    for run in abandoned.values():
        assert not runs.renew_run(run["id"], run["runner_id"], run["fence_token"], 60)
    handoff._release(abandoned)
    assert set(owners(folder).values()) == {handoff.HOLD + "next"}


def test_a_lost_commit_answer_does_not_leave_chats_blocked(folder, monkeypatch):
    claim = runs.claim_runs

    def lost(*args):
        claim(*args)
        raise ConnectionError("server closed the connection")

    monkeypatch.setattr(runs, "claim_runs", lost)
    held = {}
    with pytest.raises(ConnectionError):
        hold(folder, held)
    assert held == {} and owners(folder) == {}


def drop_connections(pid=None):
    """End one server process, or all of the pool's as a restart does, and wait until they are gone."""
    admin = psycopg2.connect(os.environ["TEST_POSTGRES_DSN"])
    try:
        with admin.cursor() as cur:
            cur.execute("SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity WHERE pid <> pg_backend_pid() "
                        "AND datname = current_database() AND (%s::int IS NULL OR pid = %s)", (pid, pid))
            gone = cur.fetchall()
        assert gone and all(row[0] for row in gone)
    finally:
        admin.close()


def test_a_connection_lost_between_two_releases_blocks_no_chat(folder, monkeypatch):
    held, calls, release = {}, [], runs._release
    hold(folder, held)
    first, middle, last = folder["others"]
    with base.get_db() as conn:  # The last hold lapsed, and a turn took its place.
        conn.cursor().execute("UPDATE runs SET lease_expires_at = NOW() - INTERVAL '1 second' WHERE id = %s",
                              (held[last]["id"],))
    turn = runs.claim_run(last, "worker", 60)

    def dropped_after_the_first(cursor, run_id, fence_token):
        calls.append(run_id)
        if len(calls) == 2:
            drop_connections(cursor.connection.get_backend_pid())
        return release(cursor, run_id, fence_token)

    monkeypatch.setattr(runs, "_release", dropped_after_the_first)
    ids = [held[sid]["id"] for sid in folder["others"]]
    handoff._release(held)
    assert held == {} and owners(folder) == {last: "worker"}
    assert runs.get_active_run(last)["id"] == turn["id"]
    assert calls[:2] == ids[:2] and calls[2:] == ids  # Together, then each on its own.


def test_a_database_restart_blocks_no_chat(folder):
    """Every idle pooled connection is dead, and each fails one release first."""
    held = {}
    hold(folder, held)
    idle = min(4, base.pool_stats()["max"])
    assert idle > 2, "too few connections to need more than one retry"
    meet = threading.Barrier(idle)

    def use_a_connection(_index):
        with base.get_db() as conn:
            conn.cursor().execute("SELECT 1")
            meet.wait(10)

    with ThreadPoolExecutor(idle) as pool:
        list(pool.map(use_a_connection, range(idle)))
    assert base.pool_stats()["idle"] >= idle
    drop_connections()
    handoff._release(held)
    assert owners(folder) == {}


def test_holds_that_cannot_be_released_do_not_replace_the_outcome_of_the_move(folder, monkeypatch, caplog):
    held = {}
    hold(folder, held)
    monkeypatch.setattr(handoff, "RELEASE_RETRY_SECONDS", 0.3)
    with monkeypatch.context() as broken:
        broken.setattr(runs, "_release", lambda *_args: 1 / 0)
        handoff._release(held)
    assert "Could not release 3 hold(s)" in caplog.text
    assert set(owners(folder)) == set(folder["others"])


def test_the_lapsed_lease_sweep_does_not_deadlock_with_a_move(folder, monkeypatch):
    """The sweep meets the later chat first on disk, the move takes the earlier one first."""
    first, middle, _last = folder["others"]
    for sid in (middle, first):
        runs.claim_run(sid, "gone", -1)
    reached, resume, pids = pause_claims(monkeypatch, "one", first)
    with ThreadPoolExecutor(1, thread_name_prefix="one") as one, ThreadPoolExecutor(1) as sweeper:
        move = one.submit(runs.claim_runs, [first, middle], handoff.HOLD + "one", 60)
        try:
            assert reached.wait(10)
            sweep = sweeper.submit(turns.reap_expired)
            wait_until_blocked_by(pids[0], sweep)
        finally:
            resume.set()
        assert set(move.result(10)) == {first, middle}
        sweep.result(10)
    assert owners(folder) == dict.fromkeys([first, middle], handoff.HOLD + "one")

"""Unit tests for app/db/runs.py — fenced, leased session ownership."""


from app.db import runs

def test_delayed_owner_can_renew_before_any_takeover(mock_db):
    r = runs.claim_run("delayed-owner", "runnerA", -1)
    assert runs.renew_run(r["id"], "runnerA", r["fence_token"], 60)
    assert runs.claim_run("delayed-owner", "runnerB", 60) is None


def test_reaper_fences_expired_owner_before_requeue(mock_db):
    from app.db import turns

    r = runs.claim_run("reaped-owner", "runnerA", -1)
    t = turns.enqueue_turn("reaped-owner", "user", prompt="hello")
    assert turns.start_turn(t["id"], run_id=r["id"])
    assert [row["id"] for row in turns.reap_expired()] == [t["id"]]
    assert not runs.renew_run(r["id"], "runnerA", r["fence_token"], 60)
    assert turns.get_turn(t["id"])["state"] == "queued"
    next_run = runs.claim_run("reaped-owner", "runnerB", 60)
    assert next_run["fence_token"] == r["fence_token"] + 1


def test_claim_after_lease_expiry_succeeds_and_old_renew_fails(mock_db):
    # Negative ttl means the lease is already expired on insert — deterministic
    # without freezegun.
    r1 = runs.claim_run("s1", "runnerA", -1)
    assert r1["fence_token"] == 1
    r2 = runs.claim_run("s1", "runnerB", 60)
    assert r2 is not None
    assert r2["fence_token"] == 2
    # The reaped run can no longer renew (not active + lease lapsed).
    assert runs.renew_run(r1["id"], "runnerA", r1["fence_token"], 60) is False


def test_renew_wrong_token_or_runner_fails(mock_db):
    r = runs.claim_run("s1", "runnerA", 60)
    assert runs.renew_run(r["id"], "runnerA", r["fence_token"] + 1, 60) is False
    assert runs.renew_run(r["id"], "someone-else", r["fence_token"], 60) is False
    # Correct token + runner renews.
    assert runs.renew_run(r["id"], "runnerA", r["fence_token"], 60) is True


def test_release_then_reclaim_increments_fence_token(mock_db):
    r1 = runs.claim_run("s1", "runnerA", 60)
    assert runs.release_run(r1["id"], r1["fence_token"]) is True
    # Releasing a non-active run is a no-op.
    assert runs.release_run(r1["id"], r1["fence_token"]) is False
    r2 = runs.claim_run("s1", "runnerB", 60)
    assert r2["fence_token"] == r1["fence_token"] + 1


def test_claiming_several_sessions_follows_the_rules_of_one_claim(mock_db):
    lapsed = runs.claim_run("b", "gone", -1)
    released = runs.claim_run("c", "gone", 60)
    runs.release_run(released["id"], released["fence_token"])

    claimed = runs.claim_runs(["c", "a", "b", "a"], "mover", 60)

    assert {sid: run["fence_token"] for sid, run in claimed.items()} == {"a": 1, "b": 2, "c": 2}
    for sid, run in claimed.items():
        assert runs.get_active_run(sid)["id"] == run["id"]
        assert run["runner_id"] == "mover" and run["state"] == "active"
        assert runs.claim_run(sid, "turn", 60) is None
    # The reaped owner is fenced off, exactly as after a single claim.
    assert not runs.renew_run(lapsed["id"], "gone", lapsed["fence_token"], 60)
    runs.release_runs(claimed.values())
    assert all(runs.get_active_run(sid) is None for sid in claimed)
    assert runs.claim_run("b", "turn", 60)["fence_token"] == 3


def test_one_live_owner_refuses_every_claim(mock_db):
    lapsed = runs.claim_run("a", "gone", -1)
    live = runs.claim_run("c", "turn", 60)
    assert runs.claim_runs(["a", "b", "c", "d"], "mover", 60) is None
    assert runs.get_active_run("c")["id"] == live["id"]
    assert runs.get_active_run("b") is None and runs.get_active_run("d") is None
    # Not even the lapsed lease was reaped: its delayed owner may still renew.
    assert runs.renew_run(lapsed["id"], "gone", lapsed["fence_token"], 60)


def test_releasing_several_runs_spares_a_successor(mock_db):
    old = runs.claim_run("a", "mover", -1)
    successor = runs.claim_run("a", "turn", 60)
    runs.release_runs([old])
    assert runs.get_active_run("a")["id"] == successor["id"]
    assert runs.claim_runs([], "mover", 60) == {}
    runs.release_runs([])


def test_activity_summary_attributes_leased_work_without_identities(mock_db):
    from app.db import turns

    assert runs.activity_summary("local") == {
        "scope": "shared_database",
        "local_active_runs": 0, "other_active_runs": 0, "other_active_runners": 0,
        "local_live_turns": 0, "other_live_turns": 0, "stale_live_turns": 0,
        "local_running_background_tasks": 0, "other_running_background_tasks": 0,
        "unattributed_running_background_tasks": 0,
    }
    mine = runs.claim_run("s-local", "local", 60)
    theirs = runs.claim_run("s-a", "sibling", 60)
    runs.claim_run("s-b", "sibling", 60)
    runs.claim_run("s-c", "cluster-peer", 60)
    lapsed = runs.claim_run("s-dead", "crashed-peer", -1)  # lease already expired
    for session, run in (("s-local", mine), ("s-a", theirs), ("s-dead", lapsed)):
        turn = turns.enqueue_turn(session, "user", prompt="never-collect-this-prompt")
        assert turns.start_turn(turn["id"], run_id=run["id"])
    mock_db.executemany(
        "INSERT INTO background_tasks (task_id, session_id, instance_id, status) VALUES (?, ?, ?, ?)",
        [("t1", "s-local", "local", "running"), ("t2", "s-a", "sibling", "running"),
         ("t3", "s-b", "sibling", "completed"), ("t4", "s-c", None, "running")],
    )
    mock_db.commit()

    summary = runs.activity_summary("local")

    assert summary == {
        "scope": "shared_database",
        "local_active_runs": 1, "other_active_runs": 3, "other_active_runners": 2,
        "local_live_turns": 1, "other_live_turns": 1,
        # The crashed peer's turn is still "running" but its lease lapsed.
        "stale_live_turns": 1,
        "local_running_background_tasks": 1, "other_running_background_tasks": 1,
        "unattributed_running_background_tasks": 1,
    }
    rendered = repr(summary)
    for secret in ("never-collect-this-prompt", "sibling", "cluster-peer", "s-local", mine["id"]):
        assert secret not in rendered

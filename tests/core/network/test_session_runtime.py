"""Owner runtime state survives replication without copying executable work."""
from unittest.mock import patch

import pytest

from app.api.sessions_helpers import _annotate_cluster_fields
from app.db import database, runs, interactions, background_tasks
from app.network import engine, catalog, session_runtime
from tests.core.network.harness import join, converge


def test_owner_runtime_transitions_and_project_label_on_mirror(workers):
    a, b = workers("runtime-owner"), workers("runtime-viewer")
    with a.active():
        engine.create_network("Runtime")
    join(a, b)
    with a.active():
        from app.db.projects_v2 import upsert_project
        project = upsert_project(origin="https://github.com/example/runtime.git", name="Shared project")
        database.create_session(session_id="remote-runtime", profile_id="default", project_id=None,
                                title="Remote work", project_v2_id=project["id"], is_active=True)
        engine.scan_all()
    converge([a, b])

    def assert_state(expected):
        with a.active():
            catalog.publish_owned()
            assert session_runtime.publish_owned(engine.context()) == 0  # quiet states do not churn
        converge([a, b])
        with b.active():
            rows = [dict(database.get_session("remote-runtime"))]
            with patch.object(database, "get_installs_map", return_value={
                a.device_id: {"device_name": "Owner", "online": True, "approved": True},
            }):
                _annotate_cluster_fields(rows)
            assert rows[0]["project_id"] is None
            assert rows[0]["project_name"] == "Shared project"
            assert rows[0]["remote_runtime_state"] == expected
            assert rows[0]["is_remote"]
            assert not b.sql("SELECT * FROM runs")
            assert not b.sql("SELECT * FROM turns")
            assert not b.sql("SELECT * FROM background_tasks")
            assert engine.scan_all() == 0  # a viewer cannot republish owner state

    assert_state("idle")
    with a.active():
        run = runs.claim_run("remote-runtime", "test-owner", 600)
    assert_state("working")
    with a.active():
        question = interactions.create_interaction("remote-runtime", "question", {}, None)
    assert_state("question")
    with a.active():
        permission = interactions.create_interaction("remote-runtime", "permission", {}, None)
    assert_state("permission")
    with a.active():
        interactions.answer_interaction(permission["id"], {})
        interactions.answer_interaction(question["id"], {})
        runs.release_run(run["id"], run["fence_token"])
        background_tasks.upsert_background_task({"task_id": "monitor", "session_id": "remote-runtime",
                                                 "status": "running", "kind": "shell"})
    # The turn ended on a running shell: parked, not working, even before (or
    # without) the durable marker.
    assert_state("parked")
    with a.active():
        database.set_session_parked_task_kind("remote-runtime", "shell")
    assert_state("parked")
    with a.active():
        database.set_session_parked_task_kind("remote-runtime", None)
        background_tasks.upsert_background_task({"task_id": "monitor", "session_id": "remote-runtime",
                                                 "status": "completed", "kind": "shell"})
    assert_state("idle")
    with b.active():
        rows = [dict(database.get_session("remote-runtime"))]
        with patch.object(database, "get_installs_map", return_value={}):
            _annotate_cluster_fields(rows)
        assert rows[0]["remote_runtime_state"] == "offline"
        # Online old owners and summaries from a different owner are unknown,
        # not evidence of completion.
        b.sql("UPDATE network_session_runtime SET owner_device_id = 'old-owner'")
        with patch.object(database, "get_installs_map", return_value={
            a.device_id: {"device_name": "Owner", "online": True},
        }):
            _annotate_cluster_fields(rows)
        assert rows[0]["remote_runtime_state"] == "unknown"
    with a.active():
        database.delete_session("remote-runtime")
        session_runtime.prune_owned()  # the separate expiry task retracts orphans
        catalog.publish_owned()
        assert not session_runtime.for_sessions(["remote-runtime"])
    converge([a, b])
    with b.active():
        assert not session_runtime.for_sessions(["remote-runtime"])


@pytest.mark.parametrize("mode, expected", [("queued", "working"), ("blocked_setup", "working"),
                                             ("expired_run", "idle"), ("terminal_task", "idle"),
                                             ("running_task", "parked"), ("running_task_and_turn", "working"),
                                             ("armed_wake", "parked"), ("held_wake", "idle"),
                                             ("notice_wake", "idle"), ("stopped_wake", "idle")])
def test_runtime_uses_live_owner_work_not_terminal_history(workers, mode, expected):
    a = workers("runtime-cases")
    with a.active():
        engine.create_network("Cases")
        database.create_session(session_id="case", profile_id="default", title="Case")
        if mode in {"queued", "blocked_setup"}:
            from app.db import turns
            turn = turns.enqueue_turn("case", "user", prompt="Hello")
            if mode == "blocked_setup":
                a.sql("UPDATE turns SET state = 'blocked_setup' WHERE id = ?", (turn["id"],))
        elif mode == "expired_run":
            runs.claim_run("case", "expired-owner", -1)
        elif mode.endswith("_wake"):
            # A scheduled wakeup is work the chat waits on; a held note (no
            # timer), a removed agent's notice and a wake a Stop retired are not.
            import time
            from app.core.wakeup_service import NEVER_FIRE_AT
            from app.db import wakeups
            wakeups.create_wakeup(
                id="wake", session_id="case", prompt="Check the build",
                fire_at=NEVER_FIRE_AT if mode == "held_wake" else time.time() + 600,
                source="profile_cancelled" if mode == "notice_wake" else "schedule_wakeup",
                stop_seq=0)
            if mode == "stopped_wake":
                a.sql("INSERT INTO session_stops (session_id, stop_seq) VALUES ('case', 1)")
        elif mode == "terminal_task":
            background_tasks.upsert_background_task({"task_id": "done", "session_id": "case",
                                                     "kind": "shell", "status": "completed"})
        else:
            background_tasks.upsert_background_task({"task_id": "shell", "session_id": "case",
                                                     "kind": "shell", "status": "running"})
            if mode == "running_task_and_turn":
                runs.claim_run("case", "live-owner", 600)
        catalog.publish_owned()
        assert session_runtime.for_sessions(["case"])["case"]["state"] == expected


def test_a_failed_latest_turn_reaches_the_mirror_as_a_failure_on_an_idle_owner(workers):
    from app.db import turns

    a, b = workers("failed-owner"), workers("failed-viewer")
    with a.active():
        engine.create_network("Runtime")
    join(a, b)
    with a.active():
        from app.db.projects_v2 import upsert_project
        project = upsert_project(origin="https://github.com/example/failed.git", name="Failed")
        database.create_session(session_id="remote-failed", profile_id="default", project_id=None,
                                title="Remote failure", project_v2_id=project["id"], is_active=True)
        turn = turns.enqueue_turn("remote-failed", "user", prompt="go")
        turns.start_turn(turn["id"])
        turns.settle_turn(turn["id"], "aborted", "error", error="HTTP 400")
        catalog.publish_owned()
        engine.scan_all()
    converge([a, b])

    def seen_on_the_mirror():
        with b.active():
            rows = [dict(database.get_session("remote-failed"))]
            with patch.object(database, "get_installs_map", return_value={
                a.device_id: {"device_name": "Owner", "online": True, "approved": True},
            }):
                _annotate_cluster_fields(rows)
            return rows[0]

    assert seen_on_the_mirror()["remote_runtime_state"] == "idle"
    assert seen_on_the_mirror()["last_turn_failed"] is True

    with a.active():
        turn = turns.enqueue_turn("remote-failed", "user", prompt="again")
        turns.start_turn(turn["id"])
        turns.settle_turn(turn["id"], "completed")
        catalog.publish_owned()
    converge([a, b])
    assert seen_on_the_mirror()["remote_runtime_state"] == "idle"
    assert not seen_on_the_mirror().get("last_turn_failed")


def test_the_owners_idle_summary_overrides_a_failure_kept_on_the_mirror(workers):
    """A chat moved away leaves its failed turn behind on the worker it left."""
    from app.db import turns

    a, b = workers("clearing-owner"), workers("clearing-viewer")
    with a.active():
        engine.create_network("Runtime")
    join(a, b)
    with a.active():
        from app.db.projects_v2 import upsert_project
        project = upsert_project(origin="https://github.com/example/clearing.git", name="Clearing")
        database.create_session(session_id="moved-away", profile_id="default", project_id=None,
                                title="Moved away", project_v2_id=project["id"], is_active=True)
        catalog.publish_owned()
        engine.scan_all()
    converge([a, b])
    with b.active():
        turn = turns.enqueue_turn("moved-away", "user", prompt="ran here before the move")
        turns.start_turn(turn["id"])
        turns.settle_turn(turn["id"], "aborted", "error", error="HTTP 400")
        assert turns.sessions_with_failed_latest_turn(["moved-away"]) == {"moved-away"}
        rows = [dict(database.get_session("moved-away"))]
        rows[0]["last_turn_failed"] = True  # what the list's own read of the turns says
        with patch.object(database, "get_installs_map", return_value={
            a.device_id: {"device_name": "Owner", "online": True, "approved": True},
        }):
            _annotate_cluster_fields(rows)
    assert rows[0]["remote_runtime_state"] == "idle"
    assert rows[0]["last_turn_failed"] is False


def test_a_mirror_learns_when_a_waiting_chat_wakes_and_forgets_it_after(workers):
    import time
    from datetime import datetime, timezone

    from app.db import wakeups

    a, b = workers("wake-owner"), workers("wake-viewer")
    with a.active():
        engine.create_network("Wakes")
    join(a, b)
    with a.active():
        database.create_session(session_id="waits", profile_id="default", title="Waits", is_active=True)

    def on_mirror():
        with a.active():
            catalog.publish_owned()
            assert session_runtime.publish_owned(engine.context()) == 0  # quiet states do not churn
        converge([a, b])
        with b.active():
            rows = [dict(database.get_session("waits"))]
            with patch.object(database, "get_installs_map", return_value={
                a.device_id: {"device_name": "Owner", "online": True, "approved": True},
            }):
                _annotate_cluster_fields(rows)
            return rows[0]["remote_runtime_state"], rows[0]["next_wake_at"]

    def iso(at):
        return datetime.fromtimestamp(at, timezone.utc).isoformat()

    first = float(int(time.time()) + 600)
    with a.active():
        wakeups.create_wakeup(id="wake", session_id="waits", prompt="Check", fire_at=first, source="schedule_wakeup")
    assert on_mirror() == ("parked", iso(first))
    # Moved without a change of state: the new time still travels.
    a.sql("UPDATE pending_wakeups SET fire_at = ? WHERE id = 'wake'", (first + 60,))
    assert on_mirror() == ("parked", iso(first + 60))
    # Work that runs now outranks the wake, and the time is taken back.
    with a.active():
        background_tasks.upsert_background_task({"task_id": "shell", "session_id": "waits",
                                                 "kind": "shell", "status": "running"})
    assert on_mirror() == ("parked", None)
    a.sql("DELETE FROM background_tasks")
    a.sql("DELETE FROM pending_wakeups")
    assert on_mirror() == ("idle", None)


def test_a_summary_without_a_wake_is_the_record_an_older_worker_signs():
    from app.network import policy

    coll = policy.COLLECTIONS["session_runtime"]
    row = {"session_id": "s", "owner_device_id": "d", "state": "idle", "updated_at": "t"}
    assert coll.serialize_hook({**row, "next_wake_at": None}) == row
    assert engine.content_hash(coll, row) == engine.content_hash(coll, {**row, "next_wake_at": None})
    # And a record from one clears a time kept here.
    assert coll.materialize_hook(dict(row))["next_wake_at"] is None

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.core import application_updates as updates
from app.core import update_workers as fleet
from app.core import desktop_lifecycle
from app.core import provider_updates
from app.core.desktop_lifecycle import active_session_ids as real_active_session_ids


A, B = "a" * 40, "b" * 40
# A peer that has an update downloaded; an install is sent to no other kind.
STAGED = {"supported": True, "allow_updates": True, "phase": "ready", "version": B[:12], "running_version": A}


@pytest.fixture
def setup(monkeypatch, tmp_path):
    monkeypatch.setattr(fleet.progress, "_path", lambda: tmp_path / "progress.json")
    values = {}
    monkeypatch.setattr(updates.database, "get_system_setting", lambda key: values.get(key))
    monkeypatch.delenv("SHUFFLE_CONTAINER_UPDATES", raising=False)
    monkeypatch.delenv("SHUFFLE_UPDATE_POLICY_FILE", raising=False)
    monkeypatch.setattr(updates, "_desktop_seen", 0)
    monkeypatch.setattr(updates, "_desktop_request", None)
    monkeypatch.setattr(updates, "_desktop_followup", None)
    monkeypatch.setattr(fleet, "_stop_result", None)
    # asyncio.run creates a new loop per scenario; contended locks retain theirs.
    monkeypatch.setattr(fleet, "_dispatch_lock", asyncio.Lock())
    monkeypatch.setattr(desktop_lifecycle, "active_session_ids", lambda: [])
    fleet._receipts.clear()
    fleet._peer_status.clear()
    # Refusals and discovery times are module state: one test's must not hold another's restart.
    fleet._refusals.clear()
    fleet._discovery.clear()
    monkeypatch.setattr(fleet, "_refusals_at", 0.0)
    rows = [{"device_id": "self", "device_name": "Local", "is_self": True, "online": True},
            {"device_id": "peer", "device_name": "Peer", "is_self": False, "online": True},
            {"device_id": "offline", "device_name": "Offline", "is_self": False, "online": False}]
    monkeypatch.setattr(fleet.runners, "directory", lambda: {"self_device_id": "self", "runners": rows})
    remote = AsyncMock(return_value={"accepted": True, "reason": "Request queued"})
    monkeypatch.setattr(fleet.control, "call", remote)
    monkeypatch.setattr(provider_updates, "_last", [])
    monkeypatch.setattr(provider_updates, "_reading", None)
    updates.desktop_exchange({"phase": "ready"})
    return values, remote


def test_all_scope_targets_online_once_and_local_last(setup, monkeypatch):
    values, remote = setup
    values[updates.ALL_KEY] = "true"
    async def sent(*args, **kwargs):
        assert updates._desktop_request is None  # requester must remain up through fanout
        assert args[0] == "peer" and args[1] == "application-update"
        if args[2]["operation"] == "status":
            return dict(STAGED)
        assert args[2]["expires_at"] > time.time()
        return {"accepted": True, "reason": "Request queued"}
    remote.side_effect = sent
    result = asyncio.run(fleet.dispatch("install"))
    assert result["scope"] == "all"
    assert [r["device_id"] for r in result["results"]] == ["peer", "self"]  # nothing is sent to offline workers
    assert updates._desktop_request["action"] == "install"
    # The install guard's fresh reading, the staged target, then the action.
    assert remote.await_count == 3


@pytest.mark.parametrize("action", ["check", "download", "install", "cancel"])
def test_current_scope_never_calls_peers_even_when_updating_all_workers(setup, action):
    values, remote = setup
    values[updates.ALL_KEY] = "true"
    result = asyncio.run(fleet.dispatch(action, scope="current"))
    assert result["scope"] == "current"
    assert [r["device_id"] for r in result["results"]] == ["self"]
    remote.assert_not_called()
    if action == "install":
        assert updates._desktop_request["action"] == "install"


def test_disabled_busy_and_unavailable_do_not_receive_commands(setup, monkeypatch):
    values, _ = setup
    values[updates.KEY] = "false"
    assert not fleet.local_action("install", "disabled")["accepted"]
    values.clear()
    monkeypatch.setattr(desktop_lifecycle, "active_session_ids", lambda: ["running"])
    assert "Busy" in fleet.local_action("install", "busy")["reason"]
    monkeypatch.setattr(updates, "_desktop_seen", time.monotonic() - 30)
    assert not fleet.local_action("install", "offline")["accepted"]
    assert updates._desktop_request is None


def test_all_scope_respects_individual_refusals_without_aborting_others(setup):
    values, remote = setup
    values[updates.ALL_KEY] = "true"
    remote.return_value = {**STAGED, "accepted": False, "reason": "Updates disabled"}
    result = asyncio.run(fleet.dispatch("install"))
    assert not result["results"][0]["accepted"]
    assert result["results"][-1]["accepted"]


def test_expired_native_requests_and_retries_are_not_replayed(setup, monkeypatch):
    first = fleet.local_action("install", "same-id")
    assert first["accepted"]
    assert updates.desktop_exchange({"phase": "ready"})["action"] == "install"
    assert fleet.local_action("install", "same-id") == first
    assert updates._desktop_request is None
    updates.enqueue("install")
    updates._desktop_request["expires_at"] = 0
    assert updates.desktop_exchange({"phase": "ready"}) == {}


def test_peer_boundary_rechecks_membership_expiry_and_target_policy(setup, monkeypatch):
    values, _ = setup
    member = SimpleNamespace(kind="worker", status="active")
    monkeypatch.setattr(fleet.engine, "context", lambda: SimpleNamespace(member=lambda _: member))
    body = {"operation": "action", "action": "install", "request_id": "one", "expires_at": time.time() + 10}
    values[updates.KEY] = "false"
    assert not asyncio.run(fleet.peer_action(body, "peer"))["accepted"]
    body["expires_at"] = 0
    with pytest.raises(ValueError, match="expired"):
        asyncio.run(fleet.peer_action(body, "peer"))
    member.kind = "hub"
    with pytest.raises(PermissionError):
        asyncio.run(fleet.peer_action({"operation": "status"}, "hub"))


def test_installer_worker_revision_reaches_deploy_status_with_no_shell_revision(setup, monkeypatch, tmp_path):
    from app.core import deploy_status, file_logging

    _, remote = setup
    monkeypatch.delenv("SHUFFLE_SOURCE_REVISION", raising=False)
    monkeypatch.delenv("GIT_SHA", raising=False)
    server = tmp_path / "resources" / "worker" / "server"
    server.mkdir(parents=True)
    monkeypatch.setattr(file_logging, "_APP_ROOT", server)
    revision = "04d9a0cfb83b43031dd3565930455afa3049b7a5"
    (server.parent / "build-source.json").write_text(json.dumps({
        "version": "0.9.1", "sourceCommit": revision, "buildUrl": "https://example.com/build",
    }))
    # useInstallers has no source manager, so the desktop shell reports null.
    updates.desktop_exchange({"phase": "idle", "running_version": None})
    member = SimpleNamespace(kind="worker", status="active")
    monkeypatch.setattr(fleet.engine, "context", lambda: SimpleNamespace(member=lambda _: member))

    async def sent(device_id, kind, body, **kwargs):
        assert device_id == "peer" and kind == "application-update"
        response = await fleet.peer_action(body, "self")
        assert response["running_version"] is None
        assert response["revision"] == revision
        return response

    remote.side_effect = sent
    row = asyncio.run(deploy_status._peer_row({"device_id": "peer", "online": True}))

    assert row["revision"] == revision
    assert row["app_version"] == fleet._build()["app_version"]
    assert row["reason"] is None
    remote.assert_awaited_once()


def test_peer_cannot_replace_target_identity_in_receipts(setup):
    values, remote = setup
    values[updates.ALL_KEY] = "true"
    remote.return_value = {**STAGED, "device_id": "self", "device_name": "spoofed", "accepted": True, "reason": "Request queued"}
    result = asyncio.run(fleet.dispatch("install"))
    assert result["results"][0]["device_id"] == "peer"
    assert result["results"][0]["device_name"] == "Peer"


async def test_cold_poll_does_not_wait_for_a_peer_or_cancel_its_read(setup):
    values, remote = setup
    values[updates.ALL_KEY] = "true"
    finish = asyncio.Event()

    async def slow(*args, **kwargs):
        await finish.wait()
        return {"supported": True, "phase": "available", "version": B[:12]}

    remote.side_effect = slow
    try:
        pending = await asyncio.wait_for(fleet.snapshot(), timeout=5)
        assert pending["workers"][1]["phase"] == "unknown"
        assert not pending["plan"]["ready"]
    finally:
        finish.set()
    assert (await fleet.snapshot())["workers"][1]["phase"] == "available"
    assert remote.await_count == 1


def test_all_snapshot_handles_partial_failures_without_aborting(setup):
    values, remote = setup
    values[updates.ALL_KEY] = "true"
    remote.side_effect = RuntimeError("private endpoint detail must not escape")
    result = asyncio.run(fleet.snapshot())
    assert len(result["workers"]) == 3
    assert result["workers"][0]["supported"]
    assert "unavailable" in result["workers"][1]["reason"]
    # An online worker that cannot be read is unknown, not excluded (#1623).
    assert result["workers"][1]["phase"] == "unknown"
    assert result["workers"][2]["reason"] == "Offline; not queued"
    assert result["workers"][2]["phase"] == "unsupported"
    assert "private endpoint" not in str(result)

def test_peer_that_answers_with_a_refusal_is_excluded_not_unknown(setup):
    # #1623: a peer that answers 4xx (e.g. an older build without the update
    # endpoint) will never stage, so it must not hold restart as "unknown".
    values, remote = setup
    values[updates.ALL_KEY] = "true"
    remote.side_effect = fleet.control.ControlRefused("Unknown control action")
    result = asyncio.run(fleet.snapshot())
    peer = result["workers"][1]
    assert peer["phase"] == "unsupported" and not peer["supported"]
    assert peer["reason"] == "Worker declined application updates; not included"


def test_completed_install_stops_reading_its_cohort(setup):
    # The reported loop: a finished all-worker install kept the peer polled every 2 s.
    values, remote = setup
    remote.return_value = {"supported": True, "version": B[:12], "running_version": A}
    fleet.progress.begin("done", [{"device_id": "peer", "device_name": "Peer"},
                                  {"device_id": "self", "device_name": "Local"}])
    fleet.progress.record("done", "peer", result={"accepted": False, "reason": "A newer runtime release is required"})
    fleet.progress.record("done", "self", result={"accepted": True, "version": B[:12]})
    updates.desktop_exchange({"phase": "idle", "running_version": B})
    assert asyncio.run(fleet.snapshot())["operation"]["phase"] == "complete"
    remote.reset_mock()
    for _ in range(3):
        state = asyncio.run(fleet.snapshot())
        assert state["operation"]["phase"] == "complete"
        assert [w["device_id"] for w in state["workers"]] == ["self"]
    remote.assert_not_called()


def test_completion_is_stamped_once_so_the_ui_can_tell_news_from_history(setup, monkeypatch):
    # #1623: a fresh browser replayed an old completion while a newer update was staged.
    fleet.progress.begin("done", [{"device_id": "self", "device_name": "Local"}])
    fleet.progress.record("done", "self", target_version=B[:12], result={"accepted": True})
    updates.desktop_exchange({"phase": "idle", "running_version": B})
    monkeypatch.setattr(fleet.progress.time, "time", lambda: 1_000.0)
    first = asyncio.run(fleet.snapshot())
    assert first["operation"]["phase"] == "complete"
    assert first["operation"]["completed_at"] == 1_000.0
    assert fleet.progress.load()["completed_at"] == 1_000.0
    monkeypatch.setattr(fleet.progress.time, "time", lambda: 5_000.0)
    later = asyncio.run(fleet.snapshot())
    assert later["operation"]["completed_at"] == 1_000.0
    assert later["server_time"] > later["operation"]["completed_at"]


def test_an_action_discards_cached_peer_readings(setup):
    values, remote = setup
    values[updates.ALL_KEY] = "true"
    remote.return_value = {"supported": True, "phase": "available", "version": B[:12]}
    async def scenario():
        await fleet.snapshot()
        await fleet.dispatch("download")
        remote.return_value = {"supported": True, "phase": "downloading", "percent": 5}
        state = await fleet.snapshot()
        assert state["workers"][1]["phase"] == "downloading"
    asyncio.run(scenario())


def test_install_survives_restart_and_waits_for_every_included_worker(setup, monkeypatch):
    values, remote = setup
    values[updates.ALL_KEY] = "true"
    peer_state = {"supported": True, "allow_updates": True, "phase": "ready", "version": B[:12], "running_version": A}
    async def call(_device, _kind, body, **kwargs):
        if body["operation"] == "status":
            return dict(peer_state)
        # The target and cohort must already be durable when the command leaves.
        saved = fleet.progress.load()
        assert next(w for w in saved["workers"] if w["device_id"] == "peer")["target_version"] == B[:12]
        return {"accepted": True, "reason": "Request queued", "version": B[:12]}
    remote.side_effect = call
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A})
    result = asyncio.run(fleet.dispatch("install"))
    assert result["results"][-1]["accepted"]
    saved = fleet.progress.load()
    assert {w["device_id"] for w in saved["workers"]} == {"self", "peer"}  # not offline workers
    assert updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A})["action"] == "install"
    # Recreate volatile backend/launcher state; only the disk receipt survives.
    fleet._receipts.clear()
    monkeypatch.setattr(updates, "_desktop_seen", 0)
    state = asyncio.run(fleet.snapshot())
    assert state["operation"]["id"] == saved["id"]
    assert state["operation"]["phase"] == "waiting"
    updates.desktop_exchange({"phase": "idle", "running_version": B})
    values[updates.ALL_KEY] = "false"  # a policy/scope change must not shrink the cohort
    state = asyncio.run(fleet.snapshot())
    assert state["operation"]["phase"] == "waiting"
    assert [w["status"] for w in state["operation"]["workers"]] == ["waiting", "verified"]
    peer_state.update(phase="idle", running_version=B, version=None)
    state = asyncio.run(fleet.snapshot())
    assert state["operation"]["phase"] == "complete"
    assert all(w["status"] == "verified" for w in state["operation"]["workers"])
    # Completion is terminal, even if a worker later disconnects.
    remote.side_effect = RuntimeError("offline")
    assert asyncio.run(fleet.snapshot())["operation"]["phase"] == "complete"


def test_missing_worker_and_stale_available_version_cannot_complete(setup, monkeypatch):
    values, remote = setup
    values[updates.ALL_KEY] = "true"
    remote.return_value = {**STAGED, "accepted": True}
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A})
    asyncio.run(fleet.dispatch("install"))
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": B})
    monkeypatch.setattr(fleet.runners, "directory", lambda: {"self_device_id": "self", "runners": []})
    state = asyncio.run(fleet.snapshot())
    assert state["operation"]["phase"] == "waiting"
    assert state["operation"]["workers"][0]["status"] == "waiting"
    for action in ("install", "check", "download"):
        with pytest.raises(ValueError, match="previous update"):
            asyncio.run(fleet.dispatch(action))


def test_lost_action_reply_remains_unconfirmed_not_skipped(setup):
    values, remote = setup
    values[updates.ALL_KEY] = "true"
    async def call(_device, _kind, body, **kwargs):
        if body["operation"] == "status":
            return dict(STAGED)
        raise TimeoutError("reply lost after command delivery")
    remote.side_effect = call
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A})
    asyncio.run(fleet.dispatch("install"))
    updates.desktop_exchange({"phase": "idle", "running_version": B})
    result = asyncio.run(fleet.snapshot())["operation"]
    assert result["phase"] == "waiting"
    assert result["workers"][0]["accepted"] is None
    assert result["workers"][0]["status"] == "waiting"


def test_startup_timeout_and_launcher_errors_never_celebrate(setup, monkeypatch):
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A})
    asyncio.run(fleet.dispatch("install"))
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A, "error": "Restart failed"})
    assert asyncio.run(fleet.snapshot())["operation"]["phase"] == "error"
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A})
    saved = fleet.progress.load()
    monkeypatch.setattr(fleet.progress.time, "time", lambda: saved["started_at"] + fleet.progress.STARTUP_TIMEOUT + 1)
    result = asyncio.run(fleet.snapshot())["operation"]
    assert result["phase"] == "error"
    assert "Startup not confirmed" in result["workers"][0]["message"]


C = "c" * 40


def test_install_replaced_by_another_version_finishes_without_error_or_celebration(setup, monkeypatch):
    # The restart into B failed; the owner then ran an installer that put C on.
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A})
    asyncio.run(fleet.dispatch("install"))
    assert fleet.progress.load()["workers"][0]["from_version"] == A
    saved = fleet.progress.load()
    monkeypatch.setattr(fleet.progress.time, "time", lambda: saved["started_at"] + fleet.progress.STARTUP_TIMEOUT + 1)
    updates.desktop_exchange({"phase": "idle", "running_version": C})
    result = asyncio.run(fleet.snapshot())["operation"]
    assert result["phase"] == "complete"
    assert result["workers"][0]["status"] == "replaced"
    assert "completed_at" not in result  # nothing this install made to celebrate
    assert fleet.progress.load()["phase"] == "complete"


def test_a_failed_install_gives_way_to_a_newer_staged_update(setup, monkeypatch):
    # The restart into B was never confirmed; the worker has since staged C.
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A})
    asyncio.run(fleet.dispatch("install"))
    saved = fleet.progress.load()
    monkeypatch.setattr(fleet.progress.time, "time", lambda: saved["started_at"] + fleet.progress.STARTUP_TIMEOUT + 1)
    updates.desktop_exchange({"phase": "ready", "version": C[:12], "running_version": A})
    snapshot = asyncio.run(fleet.snapshot())
    assert snapshot["operation"]["phase"] == "complete"
    assert snapshot["operation"]["workers"][0]["message"] == f"Update {C[:12]} replaces this one"
    assert "completed_at" not in snapshot["operation"]
    assert fleet.progress.load()["phase"] == "complete"  # settled for good, never an error again


def test_a_newer_offer_does_not_end_an_install_still_starting(setup, monkeypatch):
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A})
    asyncio.run(fleet.dispatch("install"))
    updates.desktop_exchange({"phase": "available", "version": C[:12], "running_version": A})
    assert asyncio.run(fleet.snapshot())["operation"]["phase"] == "waiting"


def test_a_legacy_failed_install_settles_once_the_worker_moved_on(setup, monkeypatch):
    # Saved without from_version, as installs before it were: a failed start and
    # a worker that moved on look alike until it has been a day.
    saved = {"id": "old", "started_at": time.time(), "phase": "waiting", "workers": [
        {"device_id": "self", "device_name": "Local", "target_version": B[:12], "accepted": True, "reason": ""}]}
    updates.atomic_json(fleet.progress._path(), saved)
    updates.desktop_exchange({"phase": "idle", "running_version": C})
    monkeypatch.setattr(fleet.progress.time, "time", lambda: saved["started_at"] + fleet.progress.STARTUP_TIMEOUT + 1)
    assert asyncio.run(fleet.snapshot())["operation"]["phase"] == "error"
    monkeypatch.setattr(fleet.progress.time, "time", lambda: saved["started_at"] + fleet.progress.LEGACY_SETTLE)
    assert asyncio.run(fleet.snapshot())["operation"]["phase"] == "complete"
    # A current record whose starting version was never learned keeps its error:
    # that may be a failed start.
    fleet.progress.begin("new", [{"device_id": "self", "device_name": "Local"}])
    fleet.progress.record("new", "self", target_version=B[:12], result={"accepted": True})
    fresh = fleet.progress.load()
    assert fresh["workers"][0]["from_version"] is None
    monkeypatch.setattr(fleet.progress.time, "time", lambda: fresh["started_at"] + fleet.progress.LEGACY_SETTLE)
    assert asyncio.run(fleet.snapshot())["operation"]["phase"] == "error"
    # A worker still on its target is verified, never "moved on"; one on the
    # version a recorded install started from keeps the error.
    assert not fleet.progress.moved_on({"online": True, "supported": True, "running_version": C},
                                       {"target_version": B[:12], "from_version": C}, fleet.progress.LEGACY_SETTLE)


def test_container_reports_running_code_not_staged_status(setup, monkeypatch, tmp_path):
    import json
    monkeypatch.setenv("SHUFFLE_CONTAINER_UPDATES", str(tmp_path))
    monkeypatch.setenv("GIT_SHA", A)
    (tmp_path / "status.json").write_text(json.dumps({"phase": "ready", "version": B, "running_version": B}))
    state = updates.status()
    assert state["running_version"] == A
    assert state["version"] == B


def test_rejected_duplicate_install_recovers_after_both_workers_reach_target(setup):
    values, remote = setup
    values[updates.ALL_KEY] = "true"
    # The peer checked its feed after the desktop found B and found nothing, so
    # the install guard counts it out rather than sending it a download.
    peer_state = {"supported": True, "allow_updates": True, "phase": "idle",
                  "version": B[:12], "running_version": A, "checked_at": time.time()}

    async def call(_device, _kind, body, **kwargs):
        if body["operation"] == "status":
            return dict(peer_state)
        return {"accepted": False, "reason": "No staged update; current version left running",
                "version": B[:12]}

    remote.side_effect = call
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A})
    updates.enqueue("install")
    queued = dict(updates._desktop_request)
    result = asyncio.run(fleet.dispatch("install"))
    assert not any(row["accepted"] for row in result["results"])
    assert result["results"][-1]["reason"] == "An update request is already queued"
    assert updates._desktop_request == queued  # Never enqueue another restart.
    assert asyncio.run(fleet.snapshot())["operation"] is None  # nobody took it: the answers say so, there is no restart to follow
    # An older worker revision kept it as a failed install, which recovers.
    fleet.progress.atomic_json(fleet.progress._path(), {
        "id": "old", "started_at": time.time(), "phase": "error", "workers": [
            {"device_id": device, "device_name": device, "target_version": B[:12], "from_version": A, "accepted": False,
             "reason": "Refused", "status": "skipped", "message": "Refused"} for device in ("peer", "self")]})
    assert asyncio.run(fleet.snapshot())["operation"]["phase"] == "error"

    assert updates.desktop_exchange({"phase": "idle", "running_version": B})["action"] == "install"
    peer_state["running_version"] = B
    recovered = asyncio.run(fleet.snapshot())["operation"]
    assert recovered["phase"] == "complete"
    assert all(row["status"] == "verified" for row in recovered["workers"])
    assert all(row["accepted"] is False for row in recovered["workers"])
    assert fleet.progress.load() == recovered
    assert updates._desktop_request is None


@pytest.mark.parametrize("change", [
    {"online": False}, {"supported": False}, {"running_version": A},
    {"running_version": None}, {"running_version": "b"},
])
def test_declined_install_without_live_matching_revision_stays_unconfirmed(setup, change):
    fleet.progress.begin("declined", [{"device_id": "self", "device_name": "Local"}])
    fleet.progress.record("declined", "self", target_version=B[:12],
                          result={"accepted": False, "reason": "Updates disabled"})
    live = {"device_id": "self", "online": True, "supported": True,
            "running_version": B, **change}
    operation = fleet.progress.observe(fleet.progress.load(), [live])
    assert operation["phase"] == "error"
    assert operation["workers"][0]["status"] == "skipped"
    assert updates._desktop_request is None


# #1623 live test: a container peer that had not run its daily check sat in
# "idle" and refused the fanned-out download, so it was never updated.
@pytest.fixture
def container(setup, monkeypatch, tmp_path):
    root = tmp_path / "updater"
    root.mkdir()
    monkeypatch.setenv("SHUFFLE_CONTAINER_UPDATES", str(root))
    def status(phase, **fields):
        (root / "status.json").write_text(json.dumps({"phase": phase, **fields}))
    return root, status


@pytest.mark.parametrize("phase", ["idle", "error", "available"])
def test_download_reaches_a_container_that_has_not_found_the_update(container, phase):
    root, status = container
    status(phase, message="Application update is running." if phase == "idle" else None)
    result = fleet.local_action("download", "peer:" + phase)
    assert result["accepted"], result
    assert result["reason"] == ("Checking for an update to download" if phase == "idle" else "Request queued")
    assert json.loads((root / "request.json").read_text())["action"] == "download"
    assert updates.status()["request_pending"] is True


@pytest.mark.parametrize("phase,reason", [
    ("checking", "An update is already in progress"),
    ("downloading", "An update is already in progress"),
    ("image-required", "A newer runtime release is required"),
    ("ready", "Already staged; ready to restart"),
])
def test_download_is_still_refused_while_the_container_is_busy_or_blocked(container, phase, reason):
    root, status = container
    status(phase)
    result = fleet.local_action("download", "peer:" + phase)
    assert (result["accepted"], result["reason"]) == (False, reason)
    assert not (root / "request.json").exists()
    assert updates.status()["request_pending"] is False


def test_install_still_needs_a_staged_update_and_no_live_sessions(container, monkeypatch):
    root, status = container
    status("idle")
    assert fleet.local_action("install", "peer:idle")["reason"] == "No staged update; current version left running"
    status("ready")
    monkeypatch.setattr(desktop_lifecycle, "active_session_ids", lambda: ["running"])
    assert "Busy" in fleet.local_action("install", "peer:busy")["reason"]
    assert not (root / "request.json").exists()


def _never_checked_peer(remote, peer):
    """A container peer on A that has not read its feed since the desktop found B."""
    actions = []

    async def call(_device, _kind, body, **kwargs):
        if body["operation"] == "status":
            return dict(peer)
        actions.append(body["action"])
        if body["action"] == "download":
            peer["phase"] = "checking"
        if body["action"] == "install":
            peer["phase"] = "idle"
        return {"accepted": True, "reason": "Request queued"}

    remote.side_effect = call
    return actions


def test_never_checked_peer_is_downloaded_before_anything_installs(setup):
    # #1623: the desktop staged B while ServerWorker sat idle on A with no check since
    # container start. Restart was offered and ServerWorker was never asked to download.
    values, remote = setup
    values[updates.ALL_KEY] = "true"
    peer = {"supported": True, "allow_updates": True, "phase": "idle", "version": None,
            "running_version": A, "checked_at": time.time() - 3600}
    actions = _never_checked_peer(remote, peer)
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A,
                              "checkedAt": "2099-01-01T00:00:00Z"})

    async def scenario():
        state = await fleet.snapshot(fresh=True)
        rows = {row["device_id"]: row for row in state["workers"]}
        assert rows["peer"]["role"] == "available"
        assert rows["peer"]["label"] == fleet.NOT_CHECKED
        assert rows["self"]["role"] == "staged"
        assert state["plan"]["action"] == "download" and not state["plan"]["ready"]
        # An install click while the peer is behind downloads on the peer only.
        held = await fleet.dispatch("install")
        assert held["sent"] == "download" and "nothing was installed" in held["held"]
        assert [row["device_id"] for row in held["results"]] == ["peer"]
        assert actions[-1] == "download"
        assert "install" not in actions and updates._desktop_request is None
        assert fleet.progress.load() is None  # no install was begun
        state = await fleet.snapshot(fresh=True)
        assert state["plan"]["preparing"] and not state["plan"]["ready"]
        # The peer stages B: now, and only now, install fans out to both.
        peer.update(phase="ready", version=B[:12], checked_at=time.time())
        state = await fleet.snapshot(fresh=True)
        assert state["plan"]["ready"] and state["plan"]["action"] == "install"
        done = await fleet.dispatch("install")
        assert done["sent"] == "install"
        assert [row["device_id"] for row in done["results"]] == ["peer", "self"]
        assert actions[-1] == "install"
        assert updates._desktop_request["action"] == "install"
    asyncio.run(scenario())


@pytest.mark.parametrize("change,role", [
    ({"checked_at": None}, "available"),                 # never reported a check
    ({"checked_at": 10.0}, "available"),                 # checked before the desktop found B
    ({"checked_at": 4_000_000_000.0}, "excluded"),       # checked after and found nothing
    ({"running_version": B}, "excluded"),                # already runs the offered build
    ({"channel": "stable"}, "excluded"),                 # a different channel
])
def test_not_checked_rule(change, role):
    offers = [{"version": B[:12], "channel": "edge", "checked_at": 1_000.0}]
    row = {"device_id": "peer", "device_name": "Peer", "is_self": False, "online": True, "supported": True,
           "allow_updates": True, "phase": "idle", "version": None, "running_version": A, "channel": "edge",
           "checked_at": 1.0, **change}
    assert fleet.classify(row, True, offers)["role"] == role
    assert fleet.classify(row, True, [])["role"] == "excluded"


@pytest.mark.parametrize("version", [A[:12], B[:12], None])
def test_image_required_is_never_up_to_date(version):
    # #1901: the container updater writes the RUNNING revision as the
    # version of an image-required status; it must not read as current.
    row = {"device_id": "self", "is_self": True, "online": True, "supported": True, "allow_updates": True,
           "phase": "image-required", "message": "A new Docker image is required for this update.",
           "version": version, "running_version": A}
    assert fleet.classify(row, True) == {"role": "excluded",
                                         "label": "A new Docker image is required for this update."}
    assert fleet.classify({**row, "message": None}, False)["label"] == "Needs a new Docker image; not included"


def test_refusals_hold_restart_until_a_later_install_completes(setup):
    values, remote = setup
    values[updates.ALL_KEY] = "true"
    peer = {"supported": True, "allow_updates": True, "phase": "available", "version": B[:12],
            "running_version": A, "checked_at": time.time()}

    async def call(_device, _kind, body, **kwargs):
        if body["operation"] == "status":
            return dict(peer)
        return {"accepted": False, "reason": "Busy with active sessions; retry when finished"}

    remote.side_effect = call
    updates.desktop_exchange({"phase": "available", "version": B[:12], "running_version": A})

    async def scenario():
        await fleet.dispatch("download")
        assert fleet._refusals["peer"] == "Busy with active sessions; retry when finished"
        peer["phase"] = "idle"
        state = await fleet.snapshot(fresh=True)
        row = next(row for row in state["workers"] if row["device_id"] == "peer")
        assert row["role"] == "unknown" and row["label"].startswith("Refused: Busy")
        assert state["refusals"] == fleet._refusals
    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["checking", "downloading", None])
def test_a_download_refused_mid_check_never_hides_the_update_found(
        setup: tuple, phase: str | None) -> None:
    """#519: a peer that was checking refuses a download; the update it then finds must show."""
    values, remote = setup
    values[updates.ALL_KEY] = "true"
    peer = {"supported": True, "allow_updates": True, "phase": "checking", "version": None,
            "running_version": A, "checked_at": time.time()}

    async def call(_device: str, _kind: str, body: dict, **kwargs: object) -> dict:
        if body["operation"] == "status":
            return dict(peer)
        refusal = {"accepted": False, "reason": fleet.IN_PROGRESS_REASON}
        # None: an older peer that does not say its phase; the reason alone tells.
        return {**refusal, "phase": phase} if phase else refusal

    remote.side_effect = call
    updates.desktop_exchange({"phase": "available", "version": B[:12], "running_version": A})

    async def scenario() -> None:
        result = await fleet.dispatch("download")
        refused = [row for row in result["results"] if row["accepted"] is False]
        assert "peer" in [row["device_id"] for row in refused]
        assert "peer" not in fleet._refusals
        peer.update(phase="available", version=B[:12])
        state = await fleet.snapshot(fresh=True)
        row = next(row for row in state["workers"] if row["device_id"] == "peer")
        assert row["role"] == "available" and not row["label"].startswith("Refused")
    asyncio.run(scenario())


def test_container_status_reports_when_the_feed_was_checked(setup, monkeypatch, tmp_path):
    import json
    import os
    monkeypatch.setenv("SHUFFLE_CONTAINER_UPDATES", str(tmp_path))
    (tmp_path / "status.json").write_text(json.dumps({"phase": "idle", "checked_at": 1234.5}))
    assert updates.status()["checked_at"] == 1234.5
    # Older supervisors do not say; an idle file's time stands in.
    (tmp_path / "status.json").write_text(json.dumps({"phase": "idle"}))
    os.utime(tmp_path / "status.json", (99.0, 99.0))
    assert updates.status()["checked_at"] == 99.0
    (tmp_path / "status.json").write_text(json.dumps({"phase": "downloading"}))
    assert updates.status()["checked_at"] is None


# #1818: a restart refused because work is running says why, names the work,
# and can wait for it or stop it first.
BUSY = [{"session_id": "s1", "title": "Fix login", "tasks": ["Run tests"]}]


@pytest.fixture
def busy(setup, monkeypatch):
    running = ["s1"]
    monkeypatch.setattr(desktop_lifecycle, "active_session_ids", lambda: list(running))
    monkeypatch.setattr(desktop_lifecycle, "busy_work", lambda: BUSY if running else [])
    monkeypatch.setattr(fleet, "DEFER_POLL_SECONDS", 0.01)
    monkeypatch.setattr(fleet, "_deferred", None)
    return running


def test_waiting_turn_timestamp_is_wire_safe(setup, monkeypatch):
    from datetime import datetime, timezone
    started = datetime.now(timezone.utc)
    monkeypatch.setattr(desktop_lifecycle, "busy_work", lambda: [{"session_id": "s", "title": "Live turn"}])
    monkeypatch.setattr("app.core.session_runtime.active_executions", lambda: {"run": "s"})
    monkeypatch.setattr("app.core.session_runtime.get_live_runtime", lambda sid: SimpleNamespace(turn={"started_at": started}))
    row = fleet.waiting_status({"phase": "ready", "version": B[:12]})
    assert row["blocked_by"][0]["since"] == started.isoformat()
    json.dumps(row)  # authenticated peer transport is JSON, not FastAPI's encoder


@pytest.mark.parametrize("running,stopped,liveness", [(True, False, "live"), (False, True, "stale"), (False, False, "unknown")])
def test_waiting_blocker_reports_real_registry_shell_liveness(setup, monkeypatch, running, stopped, liveness):
    from app.core.task_registry import TaskRegistry

    registry = TaskRegistry()
    monkeypatch.setattr("app.core.task_registry.task_registry", registry)
    monkeypatch.setattr(desktop_lifecycle, "active_session_ids", registry.active_session_ids)
    monkeypatch.setattr(updates.database, "get_session", lambda sid: {"title": "Build application"})
    monkeypatch.setattr("app.mcp.builtin_tools.is_background_shell_running", lambda tid: running)
    registry.start_task("s", "shell", "shell", "Run build")
    if stopped:
        registry.mark_user_stopped("s")
    state = fleet.waiting_status({"phase": "ready", "version": B[:12]})
    blocker = state["blocked_by"][0]
    assert blocker["kind"] == "shell" and blocker["live"] is running
    assert blocker["liveness"] == liveness
    assert blocker["since"] == registry.get_task("s", "shell")["startedAt"]
    registry.complete_task("s", "shell", "killed", reason="user_stop")
    assert fleet.waiting_status({"phase": "ready", "version": B[:12]})["blocked_by"] == []


@pytest.mark.parametrize("mode,expected", [("when_idle", "waiting_for_idle"), ("stop", "stopping")])
def test_waiting_contract_tracks_owner_choice_and_expiry(busy, monkeypatch, mode, expected):
    async def hold(*args):
        await asyncio.Event().wait()

    monkeypatch.setattr(fleet, "_stop_then_restart", hold)
    async def scenario():
        result = fleet.local_action("install", "contract-choice", mode)
        assert result["install_state"] == expected
        row = (await fleet.snapshot())["workers"][0]
        assert row["install_state"] == expected
        assert bool(row["restart_expires_at"]) is (mode == "when_idle")
        if fleet._deferred:
            task = fleet._deferred["task"]
            fleet._cancel_deferred()
            await asyncio.gather(task, return_exceptions=True)
        for task in list(fleet._stop_tasks):
            task.cancel()
        await asyncio.gather(*fleet._stop_tasks, return_exceptions=True)
    asyncio.run(scenario())


@pytest.mark.parametrize("transport", ["desktop", "container"])
@pytest.mark.parametrize("action,expected", [("check", "ready"), ("install", "queued")])
def test_queued_check_is_not_reported_as_a_restart(setup, action, expected, transport, monkeypatch, tmp_path):
    if transport == "container":
        root = tmp_path / "control"
        root.mkdir()
        monkeypatch.setenv("SHUFFLE_CONTAINER_UPDATES", str(root))
        (root / "status.json").write_text(json.dumps({"phase": "ready", "version": B[:12]}))
    else:
        updates.desktop_exchange({"phase": "ready", "version": B[:12]})
    assert fleet.local_action(action, "queue-kind")["accepted"]
    assert asyncio.run(fleet.snapshot())["workers"][0]["install_state"] == expected


def test_error_after_send_is_not_mislabeled_as_not_sent(setup, monkeypatch):
    monkeypatch.setattr(fleet, "_send", AsyncMock(side_effect=ValueError("delivery already attempted")))
    with pytest.raises(ValueError, match="delivery already attempted"):
        asyncio.run(fleet.dispatch("install", "stop"))


@pytest.mark.parametrize("mode", ["stop", "when_idle"])
def test_presend_stop_refusal_names_workers_and_mode(setup, monkeypatch, caplog, mode):
    values, remote = setup
    values[updates.ALL_KEY] = "true"
    monkeypatch.setattr(fleet.progress, "load", lambda **_: {"phase": "waiting"})
    monkeypatch.setattr(fleet, "snapshot", AsyncMock(return_value={"operation": {"phase": "waiting"}}))
    with caplog.at_level("INFO"):
        result = asyncio.run(fleet.dispatch("install", mode))
    assert result["sent"] is None
    assert {row["device_name"] for row in result["results"]} >= {"Current worker", "Peer"}
    assert all(row["request_state"] == "not_sent" and row["reason"] == "Waiting on workers to finish the previous update"
               for row in result["results"])
    assert "mode=" + mode in caplog.text and "scope=all" in caplog.text
    remote.assert_not_called()
    assert updates._desktop_request is None


def test_waiting_contract_keeps_staged_identity_beside_new_offer(setup):
    updates.desktop_exchange({"phase": "available", "version": "c" * 12, "staged_version": B})
    row = asyncio.run(fleet.snapshot())["workers"][0]
    assert row["version"] == "c" * 12 and row["staged_version"] == B
    assert row["install_state"] == "unavailable" and row["wait_reason"] == "newer_offer"
    result = fleet.local_action("install", "staged-older-offer")
    assert not result["accepted"] and "previous download is retained" in result["reason"]


def test_refused_restart_names_the_running_work_and_leaves_no_failed_install(busy):
    result = asyncio.run(fleet.dispatch("install"))
    row = result["results"][-1]
    assert row["accepted"] is False
    assert row["reason"] == "Busy with running work: Fix login"
    assert row["busy"] == BUSY
    assert updates._desktop_request is None
    # Nothing restarted, so there is no install whose startup "could not be confirmed".
    assert fleet.progress.load() is None
    assert asyncio.run(fleet.snapshot())["operation"] is None


def test_stop_then_restart_reaps_real_adapterless_registry_ghost(setup, monkeypatch, mock_db):
    from types import SimpleNamespace
    from app.core.task_registry import TaskRegistry

    registry = TaskRegistry()
    monkeypatch.setattr("app.core.task_registry.task_registry", registry)
    monkeypatch.setattr("app.core.session_pool.get_session_pool", lambda: SimpleNamespace(peek=lambda sid: None))
    monkeypatch.setattr(desktop_lifecycle, "active_session_ids", real_active_session_ids)
    registry.start_task("ghost-s", "ghost-task", "agent", "Finished task")
    original_enqueue = updates.enqueue

    def enqueue(action):
        assert real_active_session_ids() == set(), "never queue past a live or stale busy entry"
        original_enqueue(action)

    monkeypatch.setattr(updates, "enqueue", enqueue)
    async def scenario():
        assert real_active_session_ids() == {"ghost-s"}
        result = await fleet.dispatch("install", "stop")
        assert result["results"][-1]["accepted"]
        await asyncio.wait_for(asyncio.gather(*fleet._stop_tasks), timeout=5)
        assert real_active_session_ids() == set()

    asyncio.run(scenario())
    assert registry.get_task("ghost-s", "ghost-task")["status"] == "killed"
    assert updates._desktop_request["action"] == "install"


def test_stop_then_restart_force_stops_a_turn_that_never_unwinds(setup, monkeypatch, mock_db):
    """The owner's report: a stopped Task child's execution never unwound, its
    Stop was a no-op, and every restart was refused until the container was
    restarted. Now the leftover is forced and the update goes ahead, saying so."""
    from app.core import session_runtime
    title = "442 score 6 first route initial"
    monkeypatch.setattr(desktop_lifecycle, "active_session_ids", real_active_session_ids)
    monkeypatch.setattr(desktop_lifecycle, "busy_work", lambda: [{"session_id": "child", "title": title, "tasks": []}])
    monkeypatch.setattr(desktop_lifecycle, "stop_session_work", AsyncMock())  # the swallowed Stop
    monkeypatch.setattr(fleet, "STOP_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(fleet, "FORCE_STOP_GRACE_SECONDS", 0.05)

    async def scenario():
        release, pumps = asyncio.Event(), []

        async def stuck():
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    continue

        task = asyncio.ensure_future(stuck())
        session_runtime._executions[task] = "child"
        from app.db import runs, turns
        turn = turns.enqueue_turn("child", "provider_agent", prompt="score")
        run = runs.claim_run("child", "local", 60)
        turns.start_turn(turn["id"], run["id"], "local")
        session_runtime._execution_runtimes[task] = SimpleNamespace(
            session_id="child", turn_id=turn["id"], _run_id=run["id"],
            _cancel_pump=lambda: pumps.append(True))
        try:
            refused = (await fleet.dispatch("install"))["results"][-1]
            assert refused["accepted"] is False and title in refused["reason"]
            queued = (await fleet.dispatch("install", "stop"))["results"][-1]
            assert queued["reason"] == "Stopping running work, then restarting"
            await asyncio.wait_for(asyncio.gather(*fleet._stop_tasks), 5)
            assert pumps and real_active_session_ids() == set()
            settled = turns.get_turn(turn["id"])
            assert (settled["state"], settled["stop_reason"]) == ("aborted", "worker_update")
            assert updates._desktop_request["action"] == "install"
            assert fleet._stop_result["accepted"] is True
            assert fleet._stop_result["forced"] == [title]
            assert f"force-stopped work that did not stop within 0.05s: {title}" in fleet._stop_result["reason"]
        finally:
            release.set()
            await task
            for registry in (session_runtime._executions, session_runtime._execution_runtimes,
                             session_runtime._ended_executions):
                registry.pop(task, None)

    asyncio.run(scenario())


def test_stop_then_restart_retains_named_refusal_when_stop_fails(busy, monkeypatch, caplog):
    updates.desktop_exchange({"phase": "ready", "version": B[:12]})
    monkeypatch.setattr(desktop_lifecycle, "stop_session_work", AsyncMock(side_effect=RuntimeError("stop failed")))
    monkeypatch.setattr(fleet, "STOP_WAIT_SECONDS", 0)
    async def scenario():
        await fleet.dispatch("install", "stop")
        await asyncio.gather(*fleet._stop_tasks)
    with caplog.at_level("INFO"):
        asyncio.run(scenario())
    assert updates._desktop_request is None
    assert "could not stop s1 before restarting" in caplog.text
    assert "Busy with running work: Fix login" in caplog.text
    snapshot = asyncio.run(fleet.snapshot())
    assert snapshot["refusals"]["self"] == "Busy with running work: Fix login"
    row = snapshot["workers"][0]
    assert row["wait_reason"] == "still_busy_after_stop"
    assert row["stop_result"]["accepted"] is False
    assert snapshot["operation"]["phase"] == "error"
    worker = snapshot["operation"]["workers"][0]
    assert worker["status"] == "skipped" and worker["message"] == "Busy with running work: Fix login"
    assert snapshot["operation"]["outcome"] == "refused"
    assert snapshot["operation"]["refused_workers"] == [{"device_id": "self", "device_name": "Current worker",
                                                         "reason": "Busy with running work: Fix login"}]


def test_all_worker_stop_reports_partial_completion_when_requester_stays_behind(busy, setup, monkeypatch):
    values, remote = setup
    values[updates.ALL_KEY] = "true"
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": "a" * 12})
    monkeypatch.setattr(desktop_lifecycle, "stop_session_work", AsyncMock(side_effect=RuntimeError("stop failed")))
    monkeypatch.setattr(fleet, "STOP_WAIT_SECONDS", 0)
    peer_running = "a" * 12

    async def sent(device_id, kind, body, **kwargs):
        if body["operation"] == "status":
            return {"supported": True, "allow_updates": True, "phase": "ready", "version": B[:12],
                    "running_version": peer_running}
        return {"accepted": True, "reason": "Request queued"}
    remote.side_effect = sent

    async def scenario():
        nonlocal peer_running
        await fleet.dispatch("install", "stop")
        await asyncio.gather(*fleet._stop_tasks)
        peer_running = B[:12]
        result = await fleet.snapshot(fresh=True)
        assert result["operation"]["phase"] == "complete"  # compatible legacy transport phase
        assert result["operation"]["outcome"] == "partial"
        assert result["operation"]["refused_workers"] == [{"device_id": "self", "device_name": "Current worker",
                                                          "reason": "Busy with running work: Fix login"}]
        assert updates._desktop_request is None
    asyncio.run(scenario())


def test_late_stop_refusal_cannot_change_a_newer_install(busy, monkeypatch):
    async def stop(*args, **kwargs):
        fleet.progress.begin("newer-operation", [{"device_id": "self", "device_name": "Current worker"}])
    monkeypatch.setattr(desktop_lifecycle, "stop_session_work", stop)
    monkeypatch.setattr(fleet, "STOP_WAIT_SECONDS", 0)
    async def scenario():
        await fleet.dispatch("install", "stop")
        await asyncio.gather(*fleet._stop_tasks)
    asyncio.run(scenario())
    operation = fleet.progress.load()
    assert operation["id"] == "newer-operation" and [row["accepted"] for row in operation["workers"]] == [None]
    assert "self" not in fleet._refusals


@pytest.mark.parametrize("current_request", [True, False])
def test_peer_stop_outcome_settles_requester_progress(busy, setup, monkeypatch, current_request):
    # Drive the peer producer, then consume its authenticated status as the
    # requester. No manually seeded stop_result can hide a broken producer.
    member = SimpleNamespace(kind="worker", status="active")
    monkeypatch.setattr(fleet.engine, "context", lambda: SimpleNamespace(member=lambda _: member))
    monkeypatch.setattr(desktop_lifecycle, "stop_session_work", AsyncMock(side_effect=RuntimeError("stop failed")))
    monkeypatch.setattr(fleet, "STOP_WAIT_SECONDS", 0)
    _, remote = setup

    async def scenario():
        response = await fleet.peer_action({"operation": "action", "action": "install", "mode": "stop",
                                           "request_id": "wire-id", "expires_at": time.time() + 10}, "self")
        assert response["accepted"]
        await asyncio.gather(*fleet._stop_tasks)
        peer_status = await fleet.peer_action({"operation": "status"}, "self")
        request_id = "wire-id" if current_request else "newer-id"
        fleet.progress.begin(request_id, [{"device_id": "peer", "device_name": "Peer"}])
        fleet.progress.record(request_id, "peer", target_version="b" * 12, result={"accepted": True})
        remote.return_value = peer_status
        result = await fleet.snapshot(fresh=True)
        worker = result["operation"]["workers"][0]
        if current_request:
            assert result["operation"]["phase"] == "error"
            assert worker["status"] == "skipped"
            assert worker["message"] == "Busy with running work: Fix login"
            assert fleet.progress.load()["workers"][0]["accepted"] is False
        else:
            assert result["operation"]["phase"] == "waiting"
            assert worker["accepted"] is True
    asyncio.run(scenario())


# The launcher's own recovery messages (desktop/src/main/source-updates.ts and
# installed-entry.ts): only the latest installer finishes these updates.
NO_BUILD = ("No healthy source build is available. Install the latest AI Shuffle installer to recover. "
            "Previous files and data have been retained.")
NO_RESTORE_POINT = ("Could not record the application start: No verified database restore point exists. "
                    "Install the latest desktop launcher before starting this update.")
FAILED_START = ("This revision failed to start. Check again after a newer update. "
                "Previous files and data have been retained.")
MAY_HAVE_MIGRATED = ("The database may have been migrated, but the update state cannot prove which code "
                     "last used it. Install the latest AI Shuffle installer to recover.")
MIGRATED_NEWER_BUILD = ("The database may have been migrated. Install a verified newer build to recover; "
                        "cancelling cannot run older code.")
LINUX_ENTRY = "Install the latest AI Shuffle installer to run this update safely."
LINUX_ELECTRON = ("AI Shuffle 1.2.0 needs Electron 44.2.1; this Linux install has 44.2.0. "
                  "Install the latest AI Shuffle installer from hobbycoders.com to preserve the Linux Electron sandbox. "
                  "Your files and data have been kept. No update was downloaded.")
# InstallerRequiredError (source-updates.ts, #97): refused before any download.
LAUNCHER_START = ("AI Shuffle 1.1.0 needs a newer desktop launcher than this install has (launcher 3; it needs 4). "
                  "Install the latest AI Shuffle installer from hobbycoders.com to update. "
                  "Your files and data have been kept. No update was downloaded.")


@pytest.mark.parametrize("phase,error,kept", [
    ("error", NO_BUILD, True),
    ("ready", NO_RESTORE_POINT, True),
    # The database may have changed: never say the data is untouched.
    ("error", MAY_HAVE_MIGRATED, False),
    ("error", MIGRATED_NEWER_BUILD, False),
    ("error", LINUX_ENTRY, False),
    ("error", LINUX_ELECTRON, True),
    ("error", LAUNCHER_START, True),
    # A desktop that cannot update itself; nothing was attempted, so nothing is claimed.
    ("unsupported", None, False),
])
def test_desktop_states_only_an_installer_fixes_name_it(phase, error, kept):
    row = {"kind": "desktop", "online": True, "phase": phase, "error": error}
    assert fleet.remedy(row) == {"remedy": "installer", "data_kept": kept}


@pytest.mark.parametrize("installer_newer,remedy", [
    # The hub's installer is a newer release than the one running: it can move this desktop on.
    (True, {"remedy": "installer", "data_kept": True}),
    # The same release (or older): its link would reinstall what already runs, a dead end.
    (False, {"remedy": None, "data_kept": False}),
    # Unknown, or a desktop too old to say: the refusal itself says to check again after a newer update.
    (None, {"remedy": None, "data_kept": False}),
])
def test_a_failed_first_start_offers_the_installer_only_when_it_is_newer(installer_newer, remedy):
    row = {"kind": "desktop", "online": True, "phase": "error", "error": FAILED_START}
    if installer_newer is not None:
        row["installer_newer"] = installer_newer
    assert fleet.remedy(row) == remedy


def test_an_install_put_back_ends_its_wait_at_once_and_a_retry_is_accepted(setup, monkeypatch):
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A})
    asyncio.run(fleet.dispatch("install"))
    # Back on A, offering B again because its first start did not finish: no need to wait out the window.
    updates.desktop_exchange({"phase": "available", "version": B[:12], "running_version": A, "retry_start": True,
                              "message": "The last attempt to start this update did not finish."})
    snapshot = asyncio.run(fleet.snapshot())
    assert snapshot["operation"]["phase"] == "error"
    assert "did not finish starting" in snapshot["operation"]["workers"][0]["message"]
    assert snapshot["workers"][0]["label"] == "The last attempt to start this update did not finish."
    result = asyncio.run(fleet.dispatch("download"))
    assert result["results"][0]["accepted"] is True
    # The same offer without the flag (a desktop still on its way out) keeps waiting.
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A})
    asyncio.run(fleet.dispatch("install"))
    updates.desktop_exchange({"phase": "available", "version": B[:12], "running_version": A})
    assert asyncio.run(fleet.snapshot())["operation"]["phase"] == "waiting"


@pytest.mark.parametrize("row", [
    # An ordinary failure the in-app updater can retry.
    {"kind": "desktop", "phase": "error", "error": "Source archive checksum or size mismatch"},
    {"kind": "desktop", "phase": "ready", "error": "Busy with active sessions; retry when finished."},
    {"kind": "desktop", "phase": "available", "version": "abc"},
    # A newer release's installer notice accompanies an installable staged build,
    # in its notes, not message/error: the worker itself needs no installer.
    {"kind": "desktop", "phase": "ready", "notes": LINUX_ELECTRON},
    {"kind": "desktop", "phase": "ready", "notes": LAUNCHER_START},
    # Containers get a newer image, not an installer (imageHint in the web UI).
    {"phase": "error", "error": "An application update failed first boot. Install a newer image; "
                                "older code cannot safely run over this database. Files retained."},
    {"phase": "unsupported"},
    # An offline desktop's last words are not its current state.
    {"kind": "desktop", "online": False, "phase": "error", "error": NO_BUILD},
])
def test_other_states_need_no_installer(row):
    assert fleet.remedy(row) == {"remedy": None, "data_kept": False}


def test_snapshot_reports_a_recommended_installer_for_this_desktop_and_a_peer(setup, monkeypatch):
    values, remote = setup
    values[updates.ALL_KEY] = "true"
    monkeypatch.setattr(updates, "_desktop_seen", 0)
    updates.desktop_exchange({"phase": "idle", "version": None, "installer_recommended": True})
    remote.return_value = {"supported": True, "allow_updates": True, "kind": "desktop", "phase": "idle",
                           "installer_recommended": True}
    workers = asyncio.run(fleet.snapshot())["workers"]
    assert [w["installer_recommended"] for w in workers][:2] == [True, True]
    assert [w["remedy"] for w in workers][:2] == [None, None]


def test_snapshot_reports_the_installer_remedy_for_this_desktop_and_a_peer(setup, monkeypatch):
    values, remote = setup
    values[updates.ALL_KEY] = "true"
    monkeypatch.setattr(updates, "_desktop_seen", 0)
    updates.desktop_exchange({"phase": "error", "version": None, "error": NO_BUILD})
    remote.return_value = {"supported": True, "allow_updates": True, "kind": "desktop", "phase": "error",
                           "error": MAY_HAVE_MIGRATED}
    workers = asyncio.run(fleet.snapshot())["workers"]
    assert [(w["remedy"], w["data_kept"]) for w in workers] == [
        ("installer", True), ("installer", False), (None, False)]


# Clicking update on one worker shows the same update on the others.
@pytest.fixture
def pair(setup, monkeypatch, tmp_path):
    """This process as "self" (B), and "peer" (A), whose record lives beside it.

    Only the wire is stood in for: what A shares and what B keeps are the real
    producer and consumer, each on its own file.
    """
    values, remote = setup
    values[updates.ALL_KEY] = "true"
    member = SimpleNamespace(kind="worker", status="active")
    monkeypatch.setattr(fleet.engine, "context", lambda: SimpleNamespace(member=lambda _: member))
    shown = []
    from app.core.global_events import global_events
    monkeypatch.setattr(global_events, "resources_changed", lambda *names, user_type="admin", **_: shown.append((names, user_type)))
    own = fleet.progress._path

    def on_a(act):
        monkeypatch.setattr(fleet.progress, "_path", lambda: tmp_path / "a.json")
        try:
            return act()
        finally:
            monkeypatch.setattr(fleet.progress, "_path", own)

    def begin(name="op"):
        fleet.progress.begin(name, [{"device_id": "self", "device_name": "Local"},
                                    {"device_id": "peer", "device_name": "Current worker"}], all_workers=True)
        for device in ("self", "peer"):
            fleet.progress.record(name, device, target_version=B[:12], from_version=A)
    a_state = {"supported": True, "allow_updates": True, "phase": "ready", "version": B[:12], "running_version": A}

    async def call(_device, _kind, body, **_kwargs):
        if body["operation"] == "status":
            return {**a_state, "shared_install": on_a(fleet.progress.shared), "cleared_installs": on_a(fleet.progress.cleared)}
        return {"accepted": True, "reason": "Request queued"}
    remote.side_effect = call
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A})
    return SimpleNamespace(on_a=on_a, begin=begin, a_state=a_state, shown=shown, remote=remote, values=values)


def _share(pair):
    return pair.on_a(fleet.progress.shared)


def _install_from_a(pair, name="op"):
    pair.on_a(lambda: pair.begin(name))
    return {"operation": "action", "action": "install", "request_id": name, "expires_at": time.time() + 10,
            "install": _share(pair)}


def test_an_install_started_on_a_peer_shows_here_and_finishes_here(pair, monkeypatch):
    async def scenario():
        assert (await fleet.peer_action(_install_from_a(pair), "peer"))["accepted"]
        assert (("updates",), "admin") in pair.shown
        state = await fleet.snapshot(fresh=True)
        assert state["operation"]["id"] == "op" and state["operation"]["outcome"] == "waiting"
        # Named as this worker knows them, not as the sender does.
        assert [w["device_name"] for w in state["operation"]["workers"]] == ["Current worker", "Peer"]
        # A second click here cannot start over it.
        with pytest.raises(ValueError, match="previous update"):
            await fleet.dispatch("install")
        # This worker restarts first, while the other is still away.
        monkeypatch.setattr(fleet, "_peer_status", {})
        answer = pair.remote.side_effect
        pair.remote.side_effect = RuntimeError("restarting")
        updates.desktop_exchange({"phase": "idle", "running_version": B})
        state = await fleet.snapshot(fresh=True)
        assert [w["status"] for w in state["operation"]["workers"]] == ["verified", "waiting"]
        pair.remote.side_effect = answer
        pair.a_state.update(phase="idle", version=None, running_version=B)
        state = await fleet.snapshot(fresh=True)
        assert state["operation"]["outcome"] == "complete" and state["operation"]["completed_at"]
    asyncio.run(scenario())


def test_a_changed_worker_brings_its_install_and_takes_it_back(pair):
    async def scenario():
        pair.on_a(pair.begin)
        assert (await fleet.peer_action({"operation": "changed", "install": _share(pair)}, "peer"))["accepted"]
        await asyncio.gather(*fleet._change_tasks)
        assert (("updates",), "admin") in pair.shown
        # Read anew before the screens were told, never the old phase.
        assert fleet._peer_status["peer"]["value"]["phase"] == "ready"
        assert "shared_install" not in fleet._peer_status["peer"]["value"]
        assert (await fleet.snapshot())["operation"]["outcome"] == "waiting"
        # Every worker was busy, so nothing restarts anywhere.
        pair.on_a(lambda: fleet.progress.discard("op"))
        await fleet.peer_action({"operation": "changed", "install": _share(pair)}, "peer")
        assert (await fleet.snapshot())["operation"] is None
        await asyncio.gather(*fleet._change_tasks)
    asyncio.run(scenario())


def test_one_poll_is_enough_to_find_an_install_started_elsewhere(pair):
    # The announcement was missed: the ordinary status read repairs it.
    pair.on_a(pair.begin)
    assert asyncio.run(fleet.snapshot(fresh=True))["operation"]["outcome"] == "waiting"


def test_an_all_worker_request_tells_peers_and_a_solo_one_does_not(pair):
    def told():
        return [call.args[2] for call in pair.remote.await_args_list if call.args[2]["operation"] == "changed"]

    async def scenario(scope):
        await fleet.dispatch("install", scope=scope)
        await asyncio.gather(*fleet._change_tasks)
    asyncio.run(scenario("current"))
    assert told() == [] and (("updates",), "admin") in pair.shown
    assert fleet.progress.shared() is None  # nobody else's install
    fleet.progress.discard(fleet.progress.load()["id"])
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A})
    asyncio.run(scenario(None))
    sent = next(call.args[2] for call in pair.remote.await_args_list if call.args[2].get("action") == "install")
    assert "install" not in sent  # nobody restarts yet: the others are told once each has answered
    assert sent["request_id"] == told()[0]["install"]["id"]
    accepted = {row["device_id"]: row["accepted"] for row in told()[0]["install"]["workers"]}
    assert accepted == {"self": True, "peer": True}


@pytest.mark.parametrize("behind", ["self", "peer"])
def test_an_update_only_one_worker_needs_still_shows_on_the_others(pair, behind):
    """Asked on the peer (A). The worker that is current waits for the other one and is no part of the update."""
    current = {"phase": "idle", "version": B[:12], "running_version": B}
    if behind == "peer":
        updates.desktop_exchange(current)
    else:
        pair.a_state.update(current)

    def begin():
        fleet.progress.begin("op", [{"device_id": behind, "device_name": "Behind"}], all_workers=True)
        fleet.progress.record("op", behind, target_version=B[:12], from_version=A, result={"accepted": True})
    pair.on_a(begin)

    async def scenario():
        await fleet.peer_action({"operation": "changed", "install": _share(pair)}, "peer")
        await asyncio.gather(*fleet._change_tasks)
        state = await fleet.snapshot(fresh=True)
        name = "Current worker" if behind == "self" else "Peer"
        assert state["operation"]["outcome"] == "waiting" and state["plan"]["waiting"]
        assert [w["device_name"] for w in state["operation"]["workers"]] == [name]
        roles = {row["device_id"]: row["role"] for row in state["workers"]}
        assert roles["self" if behind == "peer" else "peer"] == "excluded"
        with pytest.raises(ValueError, match="previous update"):
            await fleet.dispatch("install")
        if behind == "self":
            updates.desktop_exchange(current)
        else:
            pair.a_state.update(current)
        assert (await fleet.snapshot(fresh=True))["operation"]["outcome"] == "complete"
    asyncio.run(scenario())


def test_an_all_worker_request_for_one_worker_shares_that_install(pair):
    pair.a_state.update(phase="idle", version=B[:12], running_version=B)

    async def scenario():
        await fleet.dispatch("install")
        await asyncio.gather(*fleet._change_tasks)
    asyncio.run(scenario())
    bodies = [call.args[2] for call in pair.remote.await_args_list]
    assert not [body for body in bodies if body["operation"] == "action"]  # the current worker is asked for nothing
    install = next(body["install"] for body in bodies if body["operation"] == "changed")
    assert [row["device_id"] for row in install["workers"]] == ["self"]


def test_moving_past_a_failed_install_here_clears_it_everywhere(pair):
    async def scenario():
        await fleet.peer_action(_install_from_a(pair), "peer")
        pair.a_state.update(phase="idle", running_version=B)  # the other one is done
        updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A, "error": "Restart failed"})
        assert (await fleet.snapshot(fresh=True))["operation"]["outcome"] == "failed"
        await fleet.dispatch("check")
        await asyncio.gather(*fleet._change_tasks)
        assert {"operation": "changed", "discarded": "op"} in [call.args[2] for call in pair.remote.await_args_list]
        # The other worker has not heard yet and still reports it.
        assert (await fleet.snapshot(fresh=True))["operation"] is None
    asyncio.run(scenario())
    fleet.progress._path().unlink()

    async def heard():
        fleet.progress.begin("op", [{"device_id": "self", "device_name": "Local"}, {"device_id": "peer", "device_name": "Peer"}])
        await fleet.peer_action({"operation": "changed", "discarded": "op"}, "peer")
        assert fleet.progress.load() is None
        await asyncio.gather(*fleet._change_tasks)
    asyncio.run(heard())


def test_a_copy_correlates_each_workers_stop_with_the_worker_that_asked(pair):
    async def scenario():
        await fleet.peer_action(_install_from_a(pair), "peer")
        # A asked itself with the plain id; this worker was asked as "peer:op".
        pair.a_state["stop_result"] = {"request_id": "op", "accepted": False, "reason": "Busy with running work: Fix login"}
        for _ in range(2):  # and A's own record, not settled yet, does not undo it
            state = await fleet.snapshot(fresh=True)
            assert state["operation"]["refused_workers"] == [
                {"device_id": "peer", "device_name": "Peer", "reason": "Busy with running work: Fix login"}]
    asyncio.run(scenario())


def _as_before_entries(offered):
    """What a worker on a version from before there were entries sends."""
    return {**offered, "workers": [{key: value for key, value in row.items() if key not in ("install", "number", "age", "completed_age")}
                                   for row in offered["workers"]]}


def test_which_install_of_an_older_version_a_worker_follows(pair):
    now = time.time()
    names = {"self": "Current worker", "peer": "Peer"}
    pair.on_a(pair.begin)
    offered = _as_before_entries(_share(pair))

    def follow(**change):
        fleet.progress.follow("peer", {**offered, **change}, names, asked_at=now)
        return (fleet.progress.load() or {}).get("id")
    assert follow(age=fleet.progress.STARTUP_TIMEOUT) is None  # history
    assert follow(complete=True) is None
    assert follow(workers="x") is None  # malformed
    assert follow(age=float("nan")) is None
    assert follow() == "op"
    assert follow(id="older", age=300) == "op"
    # An answer asked for before the install was known here says nothing about it.
    fleet.progress.follow("peer", None, {}, asked_at=now - 60)
    fleet.progress.follow("third", None, {}, asked_at=time.time() + 1)
    assert fleet.progress.load()["id"] == "op"
    # Passed on, so that a worker that missed it hears of it from any other.
    assert [row["device_id"] for row in fleet.progress.shared()["workers"]] == ["self", "peer"]
    fleet.progress.follow("peer", None, {}, asked_at=time.time() + 1)
    assert fleet.progress.load() is None
    # This worker's own newer install is not replaced by a peer's older one.
    pair.begin("mine")
    assert follow(age=5) == "mine"


def test_installs_begun_in_the_same_moment_do_not_replace_each_other(pair):
    """Two scheduled restarts whose work ended together, each recorded by the worker that restarts."""
    names = {"self": "Current worker", "peer": "Peer"}

    def begin(name, device):
        fleet.progress.begin(name, [{"device_id": device, "device_name": "Current worker", "target_version": B[:12], "from_version": A}],
                             all_workers=True)
    begin("mine", "self")
    pair.on_a(lambda: begin("theirs", "peer"))
    mine, theirs = fleet.progress.shared(), _share(pair)

    def hear():
        pair.on_a(lambda: fleet.progress.follow("self", mine, names, asked_at=time.time(), cleared=[], me="peer"))
        fleet.progress.follow("peer", theirs, names, asked_at=time.time(), cleared=[], me="self")
    hear()
    for value in (fleet.progress.load(), pair.on_a(fleet.progress.load), fleet.progress.shared(), _share(pair)):
        assert {row["device_id"]: row["install"] for row in value["workers"]} == {"self": "mine", "peer": "theirs"}
    done = {"online": True, "supported": True, "running_version": B}
    first = fleet.progress.observe(fleet.progress.load(), [{"device_id": "self", **done}])
    assert (first["outcome"], {row["device_id"]: row["status"] for row in first["workers"]}) == ("waiting", {"self": "verified", "peer": "waiting"})
    second = fleet.progress.observe(fleet.progress.load(), [{"device_id": device, **done} for device in names])
    assert (second["id"], second["outcome"]) == (first["id"], "complete")  # one name, so celebrated once
    hear()  # the peer has not settled yet and still reports its own
    assert fleet.progress.load() == second


def test_a_later_install_elsewhere_does_not_end_the_wait_for_an_earlier_one(pair):
    """This worker watches two peers: "peer" updates a slow third one, then "fourth" begins on its own."""
    def hear(origin, name, *devices, age=0, **row):
        fleet.progress.follow(origin, {"id": name, "age": age, "workers": [
            {"device_id": d, "device_name": d, "install": name, "number": 1, "age": age, "target_version": B[:12], "from_version": A,
             "accepted": True, **row} for d in devices]}, {}, asked_at=time.time(), cleared=[])

    def show(*done):
        live = [{"device_id": d, "online": True, "supported": True, "running_version": B} for d in done]
        return {row["device_id"]: row["status"] for row in fleet.progress.observe(fleet.progress.load(), live)["workers"]}
    hear("peer", "first", "third", age=60)
    hear("fourth", "second", "fourth")
    assert show("fourth") == {"third": "waiting", "fourth": "verified"}
    # Each is judged from its own beginning.
    hear("peer", "late", "fifth", age=fleet.progress.STARTUP_TIMEOUT + 1)
    assert show() == {"third": "waiting", "fourth": "verified", "fifth": "error"}
    fleet.progress.prune({"third"})
    assert [row["device_id"] for row in fleet.progress.load()["workers"]] == ["third"]


def test_two_requests_for_the_same_workers_are_celebrated_once(pair):
    """"Update and restart" pressed on two workers at once: both ask both, and each worker keeps what it was asked last."""
    versions = {"target_version": B[:12], "from_version": A}
    rows = [{"device_id": device, "device_name": device, **versions} for device in ("self", "peer")]
    fleet.progress.begin("mine", rows, all_workers=True)

    def on_peer():
        fleet.progress.begin("mine", rows[1:], all_workers=True)
        fleet.progress.begin("theirs", rows, all_workers=True)
    pair.on_a(on_peer)
    fleet.progress.observe(fleet.progress.load(), [{**row, "online": True, "supported": True, "running_version": B} for row in rows])
    done = fleet.progress.load()
    assert done["phase"] == "complete"
    pair.on_a(lambda: fleet.progress.observe(fleet.progress.load(), [
        {**row, "online": True, "supported": True, "running_version": B} for row in rows]))
    fleet.progress.follow("peer", _share(pair), {}, asked_at=time.time(), cleared=[], me="self")
    later = fleet.progress.load()
    assert (later["id"], later["phase"]) == (done["id"], "complete")
    assert {row["device_id"]: row["install"] for row in later["workers"]} == {"self": "mine", "peer": "theirs"}


def _main_wrote(case):
    """Files and messages of the update code before there were entries, as that code wrote them on two workers: "peer"
    was asked, and "self" was sent the install and restarted. ``provisional``: "peer" had entries already, and its own
    restart was only planned. Times are seconds from now."""
    def at_now(value):
        if isinstance(value, dict):
            return {key: time.time() + item if key.endswith("_at") else at_now(item) for key, item in value.items()}
        return [at_now(item) for item in value] if isinstance(value, list) else value
    return at_now(json.loads((Path(__file__).parent / "fixtures/update_progress_main.json").read_text())[case])


@pytest.fixture
def upgraded(pair, monkeypatch):
    """This worker runs its new version, and only it is opened. ``peer`` says what the other one, the one asked, is doing."""
    def save(value):
        fleet.progress.atomic_json(fleet.progress._path(), value)

    def peer(file=None, *, sends=None, runs=B):
        """Upgraded too, with ``file`` from before; or not yet, and then it ``sends`` what it always did."""
        pair.a_state.update({"phase": "idle", "version": None, "running_version": B} if runs == B else
                            {"phase": "ready", "version": B[:12], "running_version": A})
        if file:
            pair.on_a(lambda: save(file))
            return
        answer = {**pair.a_state, "shared_install": sends}
        pair.remote.side_effect = lambda _device, _kind, body, **_: answer if body["operation"] == "status" else {"accepted": True}

    async def poll():
        monkeypatch.setattr(fleet, "_peer_status", {})
        return _statuses((await fleet.snapshot(fresh=True))["operation"])
    updates.desktop_exchange({"phase": "idle", "running_version": B})
    return SimpleNamespace(save=save, peer=peer, poll=lambda: asyncio.run(poll()), pair=pair)


@pytest.mark.parametrize("file", ["asker_file", "asker_file_settled"])
@pytest.mark.parametrize("case", ["immediate", "scheduled"])
def test_two_workers_upgraded_together_agree_when_only_the_asked_one_is_opened(upgraded, case, file):
    wrote = _main_wrote(case)
    upgraded.save(wrote["asked_file"])
    upgraded.peer(wrote[file])
    assert upgraded.poll() == ("complete", {"self": "verified", "peer": "verified"})


def test_a_worker_upgraded_first_waits_only_for_what_really_restarts(upgraded):
    """The one that was asked still runs the earlier version: its own restart waits for its work, or was cancelled."""
    wrote = _main_wrote("scheduled")
    upgraded.save(wrote["asked_file"])
    upgraded.peer(sends=wrote["asker_sends"], runs=A)
    assert upgraded.poll() == ("complete", {"self": "verified"})
    upgraded.peer(sends=wrote["asker_sends_settled"], runs=A)
    assert upgraded.poll() == ("complete", {"self": "verified"})


@pytest.mark.parametrize("case", ["immediate", "scheduled"])
def test_an_install_the_one_that_was_asked_no_longer_has_is_not_waited_for(upgraded, case):
    """It settled, or was moved past, while this worker restarted."""
    wrote = _main_wrote(case)
    for sends in (None, wrote["asker_sends_settled"]):
        upgraded.save(wrote["asked_file"])
        upgraded.peer(sends=sends, runs=A)
        assert upgraded.poll() is None


def test_a_restart_that_was_only_planned_is_not_brought_back_by_an_upgraded_worker(upgraded):
    upgraded.save(_main_wrote("provisional")["asked_file"])
    upgraded.pair.a_state.update(phase="ready", version=B[:12], running_version=A)

    def restarted():
        fleet.progress.begin("op", [{"device_id": "self", "device_name": "Local", "target_version": B[:12], "from_version": A}],
                             all_workers=True)
    upgraded.pair.on_a(restarted)
    assert upgraded.poll() == ("complete", {"self": "verified"})
    told = [call.args[2] for call in upgraded.pair.remote.await_args_list]
    assert not any(row["device_id"] == "peer" for body in told for row in (body.get("install") or {"workers": ()})["workers"])


def test_what_was_heard_before_an_upgrade_gives_way_to_what_the_upgraded_worker_knows(upgraded):
    """This one hears of the install from the earlier version, then the other one is upgraded and has seen the end."""
    wrote, names = _main_wrote("immediate"), {"self": "Current worker", "peer": "Peer"}
    fleet.progress.follow("peer", wrote["asker_sends"], names, asked_at=time.time(), me="self")
    assert {row.get("status") for row in fleet.progress.load()["workers"]} == {None}
    upgraded.peer(wrote["asker_file_settled"])
    fleet.progress.follow("peer", _share(upgraded.pair), names, asked_at=time.time(), cleared=[], me="self")
    assert {row["device_id"]: row["status"] for row in fleet.progress.load()["workers"]} == {"self": "verified", "peer": "verified"}


@pytest.mark.parametrize("action", ["snapshot", "check"])
def test_a_worker_removed_and_paired_again_brings_nothing_back(pair, monkeypatch, action):
    """The only other worker. Its answer to the last restart was lost, so that one was never confirmed."""
    listing = fleet.runners.directory()
    everyone, alone = [[row for row in listing["runners"] if row["device_id"] in ids] for ids in (("self", "peer"), ("self",))]

    def paired(rows):
        monkeypatch.setattr(fleet, "_peer_status", {})
        monkeypatch.setattr(fleet.runners, "directory", lambda: {**listing, "runners": rows})
    paired(everyone)
    pair.remote.side_effect = RuntimeError("no answer")
    fleet.progress.begin("lost", [{"device_id": "peer", "device_name": "Peer", "target_version": B[:12], "from_version": A}], all_workers=True)
    assert _statuses(asyncio.run(fleet.snapshot(fresh=True))["operation"]) == ("waiting", {"peer": "waiting"})
    paired(alone)
    asyncio.run(fleet.snapshot() if action == "snapshot" else fleet.dispatch("check"))
    paired(everyone)
    assert asyncio.run(fleet.snapshot(fresh=True))["operation"] is None
    assert fleet.progress.shared() is None


def test_the_same_update_installed_again_later_is_news_again(pair):
    """Put back on the earlier version and updated once more, asked for here and heard of from the other worker."""
    row = {"device_id": "peer", "device_name": "Peer", "target_version": B[:12], "from_version": A}

    def verified():
        return fleet.progress.observe(fleet.progress.load(), [{**row, "online": True, "supported": True, "running_version": B}])

    def install(name):
        fleet.progress.begin(name, [row], all_workers=True)
        return verified()["id"]
    assert [pair.on_a(lambda: install(name)) for name in ("first", "second")] == ["first", "second"]
    install("before")
    fleet.progress.follow("peer", _share(pair), {}, asked_at=time.time(), cleared=[], me="self")
    assert fleet.progress.load()["id"] == "before"  # begun before this worker saw its own finish: the same one
    pair.on_a(lambda: install("third"))
    fleet.progress.follow("peer", _share(pair), {}, asked_at=time.time(), cleared=[], me="self")
    assert fleet.progress.load()["id"] == "third"


def _statuses(operation):
    return operation and (operation["outcome"], {row["device_id"]: row["status"] for row in operation["workers"]})


@pytest.mark.parametrize("action", ["check", "download"])
def test_moving_past_a_failed_restart_still_waits_for_another_one(pair, monkeypatch, action):
    """This worker's restart failed. The other one, whose own began later, is still away."""
    for name, device in (("first", "self"), ("second", "peer")):
        fleet.progress.begin(name, [{"device_id": device, "device_name": device}], all_workers=True)
        fleet.progress.record(name, device, target_version=B[:12], from_version=A, result={"accepted": True})
    answer, pair.remote.side_effect = pair.remote.side_effect, RuntimeError("restarting")
    updates.desktop_exchange({"phase": "available", "version": B[:12], "running_version": A, "error": "Restart failed"})

    async def seen():
        monkeypatch.setattr(fleet, "_peer_status", {})
        return _statuses((await fleet.snapshot(fresh=True))["operation"])

    async def scenario():
        assert await seen() == ("failed", {"self": "error", "peer": "waiting"})
        await fleet.dispatch(action)
        await asyncio.gather(*fleet._change_tasks)
        assert await seen() == ("waiting", {"peer": "waiting"})
        late = time.time() + fleet.progress.STARTUP_TIMEOUT + 1
        with monkeypatch.context() as clock:
            clock.setattr(fleet.progress.time, "time", lambda: late)
            assert await seen() == ("failed", {"peer": "error"})  # never lost
        pair.remote.side_effect = answer
        pair.a_state.update(phase="idle", version=None, running_version=B)
        assert await seen() == ("complete", {"peer": "verified"})
    asyncio.run(scenario())


def test_a_worker_left_out_of_a_settled_install_is_followed_once_it_starts(pair):
    """The other worker was busy, so its restart began a few seconds after this one had finished its own."""
    def press():
        pair.begin("press")
        fleet.progress.record("press", "self", result={"accepted": True})
        fleet.progress.record("press", "peer", result={"accepted": False, "reason": "Busy"})
    pair.on_a(press)
    names, back = {"self": "Current worker", "peer": "Peer"}, {"device_id": "self", "online": True, "supported": True, "running_version": B}

    def hear():
        fleet.progress.follow("peer", _share(pair), names, asked_at=time.time())
        return _statuses(fleet.progress.observe(fleet.progress.load(), [back]))
    assert hear() == ("partial", {"self": "verified", "peer": "skipped"})

    def start():
        fleet.progress.begin("later", [{"device_id": "peer", "device_name": "Current worker"}], all_workers=True)
        fleet.progress.record("later", "peer", target_version=B[:12], from_version=A)
    settled = fleet.progress.load()["id"]
    pair.on_a(start)
    outcome, statuses = hear()
    assert outcome == "waiting" and statuses["peer"] == "waiting"
    assert fleet.progress.load()["id"] != settled  # so its end is news of its own


def test_a_worker_that_missed_every_announcement_catches_up_from_one_status(pair, monkeypatch):
    """Asked with the other worker, which only starts, returns and settles while this one is away."""
    def press():
        fleet.progress.begin("press", [{"device_id": "self", "device_name": "Local"}, {"device_id": "peer", "device_name": "Current worker"}],
                             all_workers=True)
        fleet.progress.record("press", "self", target_version=B[:12], from_version=A)
    pair.on_a(press)
    body = {"operation": "action", "action": "install", "request_id": "press", "expires_at": time.time() + 10, "install": _share(pair)}

    def finish():
        fleet.progress.record("press", "self", result={"accepted": True})
        fleet.progress.record("press", "peer", target_version=B[:12], from_version=A, result={"accepted": False, "reason": "Later"})
        fleet.progress.begin("later", [{"device_id": "peer", "device_name": "Current worker"}], all_workers=True)
        fleet.progress.record("later", "peer", target_version=B[:12], from_version=A)
        fleet.progress.observe(fleet.progress.load(), [
            {"device_id": device, "online": True, "supported": True, "running_version": B} for device in ("self", "peer")])

    async def scenario():
        assert (await fleet.peer_action(body, "peer"))["accepted"]
        pair.on_a(finish)
        updates.desktop_exchange({"phase": "idle", "running_version": B})
        pair.a_state.update(phase="idle", version=None, running_version=B)
        monkeypatch.setattr(fleet, "_peer_status", {})
        assert _statuses((await fleet.snapshot(fresh=True))["operation"]) == ("complete", {"self": "verified", "peer": "verified"})
    asyncio.run(scenario())


def test_a_removed_worker_is_neither_shown_nor_passed_on(pair, monkeypatch):
    rows = [{"device_id": device, "device_name": device, "target_version": B[:12], "from_version": A} for device in ("gone", "offline")]
    fleet.progress.begin("op", rows, all_workers=True)
    offered = fleet.progress.shared()

    async def seen():
        state = await fleet.snapshot(fresh=True)
        told = await fleet.peer_action({"operation": "status"}, "peer")
        return [None if value is None else [row["device_id"] for row in value["workers"]] for value in (state["operation"], told["shared_install"])]
    assert asyncio.run(seen()) == [["offline"], ["offline"]]  # that one is still a worker of this account
    # Told of it again by a worker that has not noticed yet.
    asyncio.run(fleet.peer_action({"operation": "changed", "install": offered, "cleared": [
        {"device_id": "gone", "install": "older", "number": 0}]}, "peer"))
    assert asyncio.run(seen()) == [["offline"], ["offline"]]
    assert set(fleet.progress._entries()) == {"offline"}
    # A directory that does not even list this worker is no evidence that anyone was removed.
    monkeypatch.setattr(fleet.runners, "directory", lambda: {"self_device_id": "self", "runners": []})
    assert asyncio.run(fleet.snapshot())["operation"]["phase"] == "waiting"


@pytest.mark.parametrize("lost", ["missing", "unreadable"])
@pytest.mark.parametrize("known", ["waiting", "verified", "cleared"])
def test_a_worker_whose_record_was_lost_is_followed_again(pair, known, lost):
    """The other worker still knows an older restart of this one, under a higher number."""
    def remember():
        for name in ("one", "two", "three"):
            fleet.progress.begin(name, [{"device_id": "self", "device_name": "Local", "target_version": A, "from_version": C}], all_workers=True)
        if known == "verified":
            fleet.progress.observe(fleet.progress.load(), [{"device_id": "self", "online": True, "supported": True, "running_version": A}])
        elif known == "cleared":
            fleet.progress.discard("three")
    pair.on_a(remember)
    if lost == "unreadable":
        fleet.progress._path().write_text("{\"workers\": [{")
    fleet.progress.begin("next", [{"device_id": "self", "device_name": "Current worker", "target_version": B[:12], "from_version": A}],
                         all_workers=True)
    names = {"self": "Local", "peer": "Current worker"}

    async def scenario():
        asked = pair.on_a(lambda: {"operation": "status", "install": fleet.progress.shared(), "cleared": fleet.progress.cleared()})
        answer = await fleet.peer_action(asked, "peer")
        pair.on_a(lambda: fleet.progress.follow("self", answer["shared_install"], names, asked_at=time.time(),
                                                cleared=answer["cleared_installs"], me="peer"))
    asyncio.run(scenario())
    for value in (fleet.progress.load(), pair.on_a(fleet.progress.load)):
        assert [(row["install"], row["number"], row.get("status")) for row in value["workers"]] == [("next", 4, None)]


def _told(on, begin=(), done=(), refused=(), clear=()):
    """One thing that happens on a worker, and what it then tells the others."""
    for name, device in begin:
        on.begin(name, [{"device_id": device, "device_name": device, "target_version": B[:12], "from_version": A}], all_workers=True)
    for name, device in refused:
        on.record(name, device, result={"accepted": False, "reason": "Busy"})
    if done:
        on.observe(on.load(), [{"device_id": device, "online": True, "supported": True, "running_version": B} for device in done])
    if clear:
        on.discard(workers=[{"device_id": device, "install": name} for name, device in clear])
    return on.shared(), on.cleared()


@pytest.mark.parametrize("me", ["a", "b", "c"])
def test_what_a_worker_knows_does_not_depend_on_the_order_it_heard_it_in(monkeypatch, me):
    import copy
    import itertools
    stores, progress = {"a": {}, "b": {}, "c": {}}, fleet.progress
    monkeypatch.setattr(progress, "_entries", lambda: copy.deepcopy(stores[on]))
    monkeypatch.setattr(progress, "_save", lambda entries: stores.__setitem__(on, copy.deepcopy(entries)))
    events = []
    for on, change in (
        ("a", {"begin": [("p1", "a"), ("p1", "b")]}),                 # pressed on a, for both
        ("a", {"refused": [("p1", "a")]}),                             # its own stop failed
        ("b", {"begin": [("p1", "b")], "done": ["b"]}),                # b is back
        ("a", {"clear": [("p1", "a")], "begin": [("p2", "a")]}),       # a starts after all
        ("b", {"clear": [("p1", "b")], "begin": [("p3", "b")]}),       # and b takes another update
        ("a", {"done": ["a"]}),
    ):
        events.append((on, *_told(progress, **change)))
    own = {key: copy.deepcopy(value) for key, value in stores[me].items() if key == me}
    names = {device: device for device in stores}

    def end(heard):
        stores[me] = copy.deepcopy(own)
        for origin, install, cleared in heard:
            if origin != me:
                progress.follow(origin, install, names, asked_at=time.time(), cleared=cleared, me=me)
        return {device: (row["install"], row.get("status")) for device, row in stores[me].items()}
    on = me
    expected = {"a": ("p2", "verified"), "b": ("p3", None)}
    latest = [next(event for event in reversed(events) if event[0] == origin) for origin in ("a", "b")]
    for order in itertools.permutations(events):
        assert end(order) == expected
        assert end([*order, *order[:3]]) == expected                   # some of it twice
        for dropped in range(len(order)):                              # some of it never, until the next status read
            assert end([*order[:dropped], *order[dropped + 2:], *latest]) == expected


def test_a_worker_that_updates_alone_follows_no_install(pair):
    pair.values[updates.ALL_KEY] = "false"
    asyncio.run(fleet.peer_action(_install_from_a(pair), "peer"))
    assert fleet.progress.load() is None
    # Turned off after it followed one: the copy neither shows nor holds this worker's own update.
    pair.values[updates.ALL_KEY] = "true"
    asyncio.run(fleet.peer_action({"operation": "changed", "install": _share(pair)}, "peer"))
    assert fleet.progress.load()["origin"] == "peer"
    pair.values[updates.ALL_KEY] = "false"
    assert asyncio.run(fleet.snapshot())["operation"] is None
    assert asyncio.run(fleet.dispatch("check"))["scope"] == "current"


def test_an_install_found_while_asking_for_one_is_not_started_again(pair, monkeypatch):
    rows = fleet.runners.directory()["runners"]
    away = {"device_id": "third", "device_name": "Third", "is_self": False, "online": False}
    monkeypatch.setattr(fleet.runners, "directory", lambda: {"self_device_id": "self", "runners": [*rows, away]})

    def begin():
        pair.begin()
        saved = fleet.progress.load()
        saved["workers"].append({**saved["workers"][0], "device_id": "third", "device_name": "Third"})
        fleet.progress.atomic_json(fleet.progress._path(), saved)
    pair.on_a(begin)
    with pytest.raises(ValueError, match="previous update"):
        asyncio.run(fleet.dispatch("install"))
    assert fleet.progress.load()["id"] == "op"
    assert not [c for c in pair.remote.await_args_list if c.args[2]["operation"] == "action"]


def test_a_slow_worker_is_shown_once_it_answers(pair, monkeypatch):
    monkeypatch.setattr(fleet, "CHANGE_READ_SECONDS", 0.01)
    answer = pair.remote.side_effect
    seen = []

    async def scenario():
        gate = asyncio.Event()

        async def slow(*args, **kwargs):
            await gate.wait()
            return await answer(*args, **kwargs)
        pair.remote.side_effect = slow
        shown = asyncio.ensure_future(fleet._show_change())
        while not pair.shown:
            await asyncio.sleep(0.01)
        seen.append(fleet._peer_status["peer"]["value"])
        pair.shown.clear()
        gate.set()
        await shown
        seen.append(fleet._peer_status["peer"]["value"]["phase"])
    asyncio.run(scenario())
    assert seen == [None, "ready"] and (("updates",), "admin") in pair.shown


def test_the_record_is_read_and_removed_as_the_account_that_wrote_it(pair, monkeypatch):
    # Docker agent isolation: atomic_json leaves a private file of the service account.
    from contextlib import contextmanager
    from pathlib import Path
    inside = []

    @contextmanager
    def service_files():
        inside.append(True)
        try:
            yield
        finally:
            inside.pop()
    pair.begin()
    monkeypatch.setattr(fleet.progress, "service_files", service_files)
    for name in ("read_text", "unlink"):
        real = getattr(Path, name)

        def guarded(path, *args, _real=real, **kwargs):
            if path == fleet.progress._path() and not inside:
                raise PermissionError(path)
            return _real(path, *args, **kwargs)
        monkeypatch.setattr(Path, name, guarded)
    assert fleet.progress.load()["id"] == "op"
    fleet.progress.discard("op")
    assert fleet.progress.load() is None


@pytest.mark.parametrize("asker", ["told", "away", "too late"])
def test_a_scheduled_restart_of_another_worker_is_followed_to_its_end(pair, monkeypatch, asker):
    """Seen from the worker it was asked on, which may itself restart meanwhile. The peer
    is behind and busy; how it records and shares its start is in test_update_targeting.py."""
    updates.desktop_exchange({"phase": "idle", "running_version": B, "checkedAt": "2099-01-01T00:00:00Z"})
    answer = pair.remote.side_effect

    async def scheduling(device, kind, body, **kwargs):
        if body.get("mode") == "when_idle":
            pair.a_state.update(deferred=True, install_state="waiting_for_idle")
            return {"accepted": True, "deferred": True, "busy": [{"session_id": "s", "title": "Fix login"}], "reason": "Restarts when running work finishes"}
        return await answer(device, kind, body, **kwargs)
    pair.remote.side_effect = scheduling

    async def seen():
        state = await fleet.snapshot(fresh=True)
        return (state["operation"] or {}).get("outcome"), next(w["label"] for w in state["workers"] if w["device_id"] == "peer")

    async def scenario():
        assert (await fleet.dispatch("install", "when_idle"))["results"][0]["deferred"]
        await asyncio.gather(*fleet._change_tasks)
        assert await seen() == (None, "Restarts when work finishes")  # nothing to verify yet

        def start():
            fleet.progress.begin("start", [{"device_id": "peer", "device_name": "Current worker"}], all_workers=True)
            fleet.progress.record("start", "peer", target_version=B[:12], from_version=A)
        pair.on_a(start)
        pair.a_state.update(deferred=False, install_state="queued")
        if asker == "told":
            await fleet.peer_action({"operation": "changed", "install": _share(pair)}, "peer")
            await asyncio.gather(*fleet._change_tasks)
        else:  # it was restarting, and knows nothing but what the peer's status says
            monkeypatch.setattr(fleet, "_peer_status", {})
        if asker != "too late":
            assert (await seen())[0] == "waiting"
            with pytest.raises(ValueError, match="previous update"):
                await fleet.dispatch("install")
            pair.remote.side_effect = RuntimeError("restarting")
            assert (await seen())[0] == "waiting"
            pair.remote.side_effect = scheduling
        pair.a_state.update(phase="idle", version=None, running_version=B, install_state="idle", checked_at=4_000_000_000.0)
        pair.on_a(lambda: fleet.progress.observe(fleet.progress.load(), [{"device_id": "peer", "online": True, **pair.a_state}]))
        # Also when it finished before it could be seen: nothing is left waiting.
        assert await seen() == ("complete", "Already up to date")
    asyncio.run(scenario())

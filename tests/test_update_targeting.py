"""An update reaches only the workers that need it, and brings the providers along."""
import asyncio
import time
from types import SimpleNamespace

import pytest

from app.core import claude_cli_install, cli_update_check, desktop_lifecycle, provider_updates
from app.core import update_workers as fleet
from tests.test_update_workers import A, B, STAGED, setup as setup, updates

CURRENT = {"supported": True, "allow_updates": True, "phase": "idle", "version": B[:12], "running_version": B,
           "checked_at": 4_000_000_000.0}
WORK = [{"session_id": "s1", "title": "Fix login", "kind": "turn", "live": True}]


def peer_sends(remote, state, reply=None):
    """Answer status reads with ``state`` and record every action sent to the peer."""
    sent = []

    async def call(_device, _kind, body, **kwargs):
        if body["operation"] == "status":
            return dict(state)
        sent.append(body["action"])
        return dict(reply or {"accepted": True, "reason": "Request queued"})
    remote.side_effect = call
    return sent


@pytest.fixture
def all_workers(setup):
    values, remote = setup
    values[updates.ALL_KEY] = "true"
    return values, remote


@pytest.mark.parametrize("mode", [None, "stop", "when_idle"])
def test_an_up_to_date_busy_peer_is_never_sent_the_restart(all_workers, mode):
    """The owner's report: the one outdated worker restarted, and the button then
    offered to stop the work running on a worker that was already current."""
    _, remote = all_workers
    # What a peer on an older version answers: nothing to install, and its work.
    sent = peer_sends(remote, {**CURRENT, "install_state": "idle", "blocked_by": WORK},
                      {"accepted": False, "reason": "No staged update; current version left running", "blocked_by": WORK})
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A})
    result = asyncio.run(fleet.dispatch("install", mode))
    assert [row["device_id"] for row in result["results"]] == ["self"]
    assert sent == [] and fleet._refusals == {}
    assert [row["device_id"] for row in fleet.progress.load()["workers"]] == ["self"]
    state = asyncio.run(fleet.snapshot())
    peer = next(row for row in state["workers"] if row["device_id"] == "peer")
    assert peer["role"] == "excluded" and peer["blocked_by"] == []


def test_only_the_outdated_worker_downloads(all_workers):
    _, remote = all_workers
    sent = peer_sends(remote, CURRENT)
    updates.desktop_exchange({"phase": "available", "version": B[:12], "running_version": A})
    result = asyncio.run(fleet.dispatch("download"))
    assert [row["device_id"] for row in result["results"]] == ["self"] and sent == []


def test_this_worker_stays_up_while_it_updates_another(all_workers, monkeypatch):
    _, remote = all_workers
    sent = peer_sends(remote, STAGED)
    updates.desktop_exchange({"phase": "idle", "running_version": B, "checkedAt": "2099-01-01T00:00:00Z"})
    monkeypatch.setattr(desktop_lifecycle, "active_session_ids", lambda: ["s1"])
    monkeypatch.setattr(desktop_lifecycle, "busy_work", lambda: [{"session_id": "s1", "title": "Fix login", "tasks": []}])
    result = asyncio.run(fleet.dispatch("install"))
    assert [row["device_id"] for row in result["results"]] == ["peer"] and sent == ["install"]
    assert updates._desktop_request is None
    own = asyncio.run(fleet.snapshot())["workers"][0]
    assert own["label"] == "Already up to date" and own["blocked_by"] == []


def test_a_download_with_no_known_update_still_asks_every_worker(all_workers):
    _, remote = all_workers
    sent = peer_sends(remote, CURRENT)
    updates.desktop_exchange({"phase": "idle", "running_version": B})
    result = asyncio.run(fleet.dispatch("download"))
    assert {row["device_id"] for row in result["results"]} == {"self", "peer"} and sent == ["download"]


def test_a_busy_worker_with_nothing_staged_reports_no_blockers(setup, monkeypatch):
    monkeypatch.setattr(desktop_lifecycle, "active_session_ids", lambda: ["s1"])
    monkeypatch.setattr(desktop_lifecycle, "busy_work", lambda: [{"session_id": "s1", "title": "Fix login", "tasks": []}])
    for state in ({"phase": "idle", "running_version": B}, {"phase": "ready", "version": B[:12], "running_version": B}):
        updates.desktop_exchange(state)
        row = asyncio.run(fleet.snapshot())["workers"][0]
        assert (row["install_state"], row["blocked_by"]) == ("idle", [])
        result = asyncio.run(fleet._local_action("install", state["phase"]))
        assert result["accepted"] is False and not result["blocked_by"] and "busy" not in result


def test_an_action_does_not_make_a_slow_peer_unavailable(all_workers):
    _, remote = all_workers

    async def scenario():
        peer_sends(remote, {**STAGED, "phase": "available"})
        updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A})
        assert (await fleet.dispatch("download"))["results"][0]["accepted"]
        hold = asyncio.Event()

        async def slow(*args, **kwargs):
            await hold.wait()
            return {**STAGED, "phase": "downloading"}
        remote.side_effect = slow
        row = (await fleet.snapshot())["workers"][1]
        assert (row["role"], row["label"]) == ("preparing", "Request queued; waiting for the updater")
        hold.set()
        assert (await fleet.snapshot())["workers"][1]["phase"] == "downloading"
    asyncio.run(scenario())


# ---- providers -----------------------------------------------------------

@pytest.fixture
def claude(setup, monkeypatch):
    """Claude Code 2.1.3 installed here with 2.1.9 published; ``started`` records jobs."""
    cli = SimpleNamespace(installed=True, cli_version="2.1.3", binary_path=None)
    started = []
    monkeypatch.setattr(cli_update_check, "_found", {})
    monkeypatch.setattr(provider_updates, "_refused", {})
    monkeypatch.setattr("app.core.claude_cli_status.get_status", lambda *a, **k: cli)
    monkeypatch.setattr(claude_cli_install, "_job", None)
    monkeypatch.setattr(claude_cli_install, "owned", lambda: True)

    def start(kind):
        started.append(kind)
        claude_cli_install._job = {"kind": kind, "state": "running", "started_at": "", "finished_at": None, "message": None}
    monkeypatch.setattr(claude_cli_install, "start", start)
    assert cli_update_check.record("claude", "2.1.3", "2.1.9")
    return SimpleNamespace(cli=cli, started=started)


def finish(state, message):
    claude_cli_install._job.update(state=state, message=message,
                                   finished_at=__import__("datetime").datetime.now().astimezone().isoformat())


def test_a_provider_update_runs_from_the_same_action_and_reports_its_end(claude):
    updates.desktop_exchange({"phase": "idle", "running_version": B})
    state = asyncio.run(fleet.snapshot())
    assert state["workers"][0]["providers"] == [{
        "provider": "claude", "name": "Claude Code", "state": "available", "installed_version": "2.1.3",
        "latest_version": "2.1.9", "message": None}]
    assert state["plan"]["action"] == "download"
    result = asyncio.run(fleet.dispatch("download"))
    assert claude.started == ["update"] and result["results"][0]["accepted"]
    assert updates._desktop_request is None  # the app itself is current: not asked to download
    assert asyncio.run(fleet.snapshot())["workers"][0]["providers"][0]["state"] == "updating"
    finish("failed", "Network down")
    failed = asyncio.run(fleet.snapshot())["workers"][0]["providers"][0]
    assert (failed["state"], failed["message"]) == ("failed", "Network down")
    asyncio.run(fleet.dispatch("download"))  # the same click tries again
    assert claude.started == ["update", "update"]
    cli_update_check.forget("claude")
    finish("succeeded", "Claude Code updated from 2.1.3 to 2.1.9.")
    assert asyncio.run(fleet.snapshot())["workers"][0]["providers"][0]["state"] == "updated"
    assert fleet._refusals == {}


def test_a_restart_waits_for_this_workers_own_provider_update(claude):
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A})
    plan = asyncio.run(fleet.snapshot())["plan"]
    assert (plan["ready"], plan["action"]) == (False, "download")
    assert plan["held"] == "Restart waits for Claude Code on Current worker."
    asyncio.run(fleet.dispatch("download"))
    assert claude.started == ["update"] and updates._desktop_request is None  # the staged app is left alone
    assert not asyncio.run(fleet.snapshot())["plan"]["ready"]
    finish("failed", "Network down")
    assert asyncio.run(fleet.snapshot())["plan"]["ready"]  # a failed one never holds the app back


def test_a_provider_update_elsewhere_goes_along_and_holds_nothing(claude, all_workers):
    _, remote = all_workers
    item = {"provider": "antigravity", "installed_version": "1.5.7", "latest_version": "1.5.13", "state": "available"}
    sent = peer_sends(remote, {**CURRENT, "providers": [item, {"provider": "unknown", "state": "available"}, "junk"]})
    cli_update_check.forget("claude")
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A})
    state = asyncio.run(fleet.snapshot(fresh=True))
    peer = next(row for row in state["workers"] if row["device_id"] == "peer")
    assert [row["name"] for row in peer["providers"]] == ["Antigravity"]
    assert state["plan"]["ready"]
    result = asyncio.run(fleet.dispatch("install"))
    assert [row["device_id"] for row in result["results"]] == ["self"]
    assert sent == ["update-providers"]


def test_a_refused_provider_update_is_not_an_app_refusal(claude, all_workers):
    _, remote = all_workers
    item = {"provider": "claude", "installed_version": "1", "latest_version": "2", "state": "available"}
    peer_sends(remote, {**CURRENT, "providers": [item]}, {"accepted": False, "reason": "Claude Code: busy"})
    updates.desktop_exchange({"phase": "available", "version": B[:12], "running_version": A})
    asyncio.run(fleet.dispatch("download"))
    assert "peer" not in fleet._refusals
    peer = next(r for r in asyncio.run(fleet.snapshot(fresh=True))["workers"] if r["device_id"] == "peer")
    assert peer["role"] == "excluded"


def test_provider_updates_work_while_app_updates_are_off(claude, setup):
    values, _ = setup
    values[updates.KEY] = "false"
    result = asyncio.run(fleet.dispatch("download"))
    assert result["results"][0]["accepted"] and claude.started == ["update"]
    assert updates._desktop_request is None
    with pytest.raises(ValueError, match="disabled"):
        asyncio.run(fleet.dispatch("install"))


def test_a_start_that_is_refused_says_why_and_a_new_check_clears_it(claude, monkeypatch):
    def busy(kind):
        raise ValueError("Try again in a few minutes.")
    monkeypatch.setattr(claude_cli_install, "start", busy)
    updates.desktop_exchange({"phase": "idle", "running_version": B})
    assert asyncio.run(fleet.dispatch("download"))["results"][0]["accepted"] is False
    row = asyncio.run(provider_updates.status())[0]
    assert (row["state"], row["message"]) == ("failed", "Try again in a few minutes.")
    time.sleep(0.01)
    cli_update_check.record("claude", "2.1.3", "2.1.9")
    assert asyncio.run(provider_updates.status())[0]["state"] == "available"


def test_peers_see_neither_job_messages_nor_an_install_ai_shuffle_does_not_own(claude, monkeypatch):
    claude_cli_install._job = {"kind": "update", "state": "running"}
    finish("failed", "/home/someone/private failed")
    shared = asyncio.run(provider_updates.status(for_peer=True))
    assert shared[0]["state"] == "failed" and "private" not in str(shared)
    monkeypatch.setattr(claude_cli_install, "owned", lambda: False)
    assert asyncio.run(provider_updates.status(for_peer=True)) == []
    assert asyncio.run(provider_updates.start(for_peer=True))["accepted"] is False
    assert claude.started == []


def test_a_slow_cli_probe_never_delays_the_update_status(claude, monkeypatch):
    monkeypatch.setattr(provider_updates, "STATUS_WAIT_SECONDS", 0.05)

    async def scenario():
        release = asyncio.Event()

        async def slow():
            await release.wait()
            return []
        monkeypatch.setattr(provider_updates, "found", slow)
        assert await asyncio.wait_for(provider_updates.status(), 2) == []
        release.set()
        await provider_updates._reading
    asyncio.run(scenario())


def test_check_for_updates_also_asks_the_vendors(setup, monkeypatch):
    asked = []
    monkeypatch.setattr(claude_cli_install, "check_on_startup", lambda cli: cli.installed and asked.append("claude"))
    monkeypatch.setattr("app.core.antigravity.check_on_startup", lambda: asked.append("antigravity"))
    monkeypatch.setattr("app.core.claude_cli_status.get_status", lambda force=False: SimpleNamespace(installed=force))

    async def scenario():
        await fleet.dispatch("check")
        await provider_updates._checking
    asyncio.run(scenario())
    assert asked == ["claude", "antigravity"]

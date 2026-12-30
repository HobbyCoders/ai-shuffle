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

@pytest.mark.parametrize("state, seconds", [("updating", fleet.PEER_STATUS_BUSY_TTL), ("available", fleet.PEER_STATUS_TTL)])
def test_a_peer_updating_a_provider_is_read_again_soon(all_workers, state, seconds):
    _, remote = all_workers
    row = {"provider": "claude", "installed_version": "2.1.3", "latest_version": "2.1.9", "state": state, "message": None}

    async def scenario():
        peer_sends(remote, {**CURRENT, "providers": [row]})
        await fleet.snapshot(fresh=True)
        peer_sends(remote, {**CURRENT, "providers": [{**row, "state": "updated"}]})
        for age, told in ((seconds - 1, state), (seconds + 1, "updated")):
            fleet._peer_status["peer"]["at"] = time.monotonic() - age
            await fleet.snapshot()
            await asyncio.sleep(0.01)  # the refresh lands behind the reply
            assert fleet._peer_status["peer"]["value"]["providers"][0]["state"] == told
    asyncio.run(scenario())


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


# ---- what a container reports ---------------------------------------------

def container(phase="idle", **extra):
    """docker/application_updates.py names the running revision in ``version`` until a check finds another."""
    return {"supported": True, "allow_updates": True, "phase": phase, "version": A[:12], "running_version": A,
            "channel": "nightly", "checked_at": 100.0, **extra}


# The last one read the feed after the other worker did, then its download failed.
@pytest.mark.parametrize("state", [container(), container("error", error="Update check failed"),
                                   container("error", error="Build failed", checked_at=4_000_000_000.0)])
def test_a_container_that_has_not_seen_the_update_is_not_left_out(all_workers, state):
    _, remote = all_workers
    sent = peer_sends(remote, state)
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A, "channel": "nightly",
                              "checkedAt": "2026-01-01T00:00:00Z"})
    seen = asyncio.run(fleet.snapshot(fresh=True))
    assert seen["workers"][1]["role"] == "available" and seen["plan"]["ready"] is False
    asyncio.run(fleet.dispatch("download"))
    assert sent[-1] == "download"  # an idle one was also asked to check by itself


def test_a_container_that_read_the_feed_since_is_current(all_workers):
    _, remote = all_workers
    peer_sends(remote, container(checked_at=4_000_000_000.0))
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A, "channel": "nightly",
                              "checkedAt": "2026-01-01T00:00:00Z"})
    assert asyncio.run(fleet.snapshot(fresh=True))["workers"][1]["role"] == "excluded"


def test_a_failed_container_update_says_so_instead_of_up_to_date(setup, monkeypatch):
    monkeypatch.setattr(updates, "status", lambda: {**container("error", error="Build failed", checked_at=4_000_000_000.0),
                                                    "update_all_workers": False})
    row = asyncio.run(fleet.snapshot())["workers"][0]
    assert (row["role"], row["label"]) == ("unknown", "Build failed")


def test_a_restart_with_nothing_staged_here_is_refused_and_never_verified(setup, monkeypatch):
    monkeypatch.setattr(updates, "status", lambda: container())
    result = asyncio.run(fleet.dispatch("install", scope="current"))
    assert result["results"][0]["accepted"] is False
    assert fleet.progress.load() is None


# ---- a restart against a running provider job -------------------------------

@pytest.mark.parametrize("mode", [None, "stop"])
def test_the_restarting_worker_itself_refuses_while_a_provider_installs(claude, monkeypatch, mode):
    """Whoever asks, also an older worker whose plan knows nothing of providers."""
    stopped = []
    monkeypatch.setattr(fleet, "_stop_then_restart", lambda *a: stopped.append(a))
    monkeypatch.setattr(desktop_lifecycle, "active_session_ids", lambda: ["s1"])
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A})
    claude_cli_install.start("update")
    result = asyncio.run(fleet._local_action("install", "r1", mode))
    assert result["accepted"] is False and "Claude Code is still updating" in result["reason"]
    assert stopped == [] and updates._desktop_request is None


def test_a_scheduled_restart_waits_for_the_provider_job_too(claude, monkeypatch):
    monkeypatch.setattr(fleet, "DEFER_POLL_SECONDS", 0.01)

    async def idle():
        return []
    monkeypatch.setattr(desktop_lifecycle, "reconciled_active_session_ids", idle)
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A})
    claude_cli_install.start("update")

    async def scenario():
        assert (await fleet._local_action("install", "r2", "when_idle"))["deferred"]
        task = fleet._deferred["task"]
        await asyncio.sleep(0.1)
        assert updates._desktop_request is None and not task.done()
        finish("failed", "Network down")  # a failed one holds nothing back
        await asyncio.wait_for(task, 2)
        assert updates._desktop_request["action"] == "install"
    asyncio.run(scenario())


# ---- provider answers that arrive late ---------------------------------------

def test_a_slow_reading_reaches_the_next_status(claude, monkeypatch):
    monkeypatch.setattr(provider_updates, "STATUS_WAIT_SECONDS", 0.02)
    real = provider_updates.found

    async def scenario():
        async def slow():
            await asyncio.sleep(0.1)
            return await real()
        monkeypatch.setattr(provider_updates, "found", slow)
        assert await provider_updates.status() == []
        await asyncio.sleep(0.3)
        assert [row["state"] for row in await provider_updates.status()] == ["available"]
    asyncio.run(scenario())


def test_a_vendor_that_has_not_answered_is_still_checking(setup, monkeypatch):
    monkeypatch.setattr(cli_update_check, "_asking", {})
    seen = []

    def latest():
        seen.append(provider_updates.checking())
        raise OSError("offline")
    monkeypatch.setattr(claude_cli_install, "latest_release", latest)
    cli_update_check.begin("claude")
    assert asyncio.run(fleet.snapshot())["workers"][0]["providers_checking"] is True
    claude_cli_install._check("2.1.3")
    assert seen == [True] and asyncio.run(provider_updates.report()) == {"providers": [], "providers_checking": False}
    cli_update_check.begin("claude")
    monkeypatch.setitem(cli_update_check._asking, "claude", 0.0)  # a lost check never holds the answer
    assert provider_updates.checking() is False


def test_a_found_update_is_still_checking_until_a_reading_has_it(claude, monkeypatch):
    """The vendor answered, but the installed version is still being read."""
    monkeypatch.setattr(provider_updates, "STATUS_WAIT_SECONDS", 0.02)
    monkeypatch.setattr(provider_updates, "_read_answers", cli_update_check.answers())
    real = provider_updates.found

    async def scenario():
        async def slow():
            await asyncio.sleep(0.1)
            return await real()
        monkeypatch.setattr(provider_updates, "found", slow)
        cli_update_check.begin("claude")
        cli_update_check.end("claude")
        assert await provider_updates.report() == {"providers": [], "providers_checking": True}
        await asyncio.sleep(0.3)
        after = await provider_updates.report()  # as slow again, but this answer is known now
        assert [row["state"] for row in after["providers"]] == ["available"] and after["providers_checking"] is False
        await provider_updates._reading
    asyncio.run(scenario())


def test_the_provider_only_action_never_touches_the_app_update(claude):
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A})
    claude_cli_install._job = {"kind": "update", "state": "running"}
    finish("failed", "Network down")
    result = asyncio.run(fleet.dispatch("update-providers"))
    assert result["sent"] == "update-providers" and claude.started == ["update"]
    assert updates._desktop_request is None
    claude_cli_install._job = None
    cli_update_check.forget("claude")
    with pytest.raises(fleet.UpdateNotSent, match="No provider update"):
        asyncio.run(fleet.dispatch("update-providers"))

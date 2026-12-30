"""An update reaches only the workers that need it, and brings the providers along."""
import asyncio
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.internal import DesktopUpdateState
from app.api.settings_updates import UpdateAction, application_update_action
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

def desktop(channel, **state):
    """What the desktop shell reports (desktop/src/main/updater.ts): the channel is inside ``channel_config``."""
    config = {"channel": channel, "source": "file", "editable": True}
    return DesktopUpdateState(**state, channel_config=config).model_dump()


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
    updates.desktop_exchange(desktop("nightly", phase="ready", version=B[:12], running_version=A, checkedAt="2026-01-01T00:00:00Z"))
    seen = asyncio.run(fleet.snapshot(fresh=True))
    assert seen["workers"][1]["role"] == "available" and seen["plan"]["ready"] is False
    asyncio.run(fleet.dispatch("download"))
    assert sent[-1] == "download"  # an idle one was also asked to check by itself


def test_a_container_that_read_the_feed_since_is_current(all_workers):
    _, remote = all_workers
    peer_sends(remote, container(checked_at=4_000_000_000.0))
    updates.desktop_exchange(desktop("nightly", phase="ready", version=B[:12], running_version=A, checkedAt="2026-01-01T00:00:00Z"))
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


# ---- a press acts on what the person was shown --------------------------------

CLAUDE = {"provider": "claude", "installed_version": "2.1.3", "latest_version": "2.1.9", "state": "available"}


def press(action, mode=None, *, app=(), providers=()):
    """What the button and the phone send: the action and the workers the person was shown."""
    body = {"action": action, "targets": {"app": list(app), "providers": list(providers)}}
    return asyncio.run(application_update_action(UpdateAction(**body, **({"mode": mode} if mode else {}))))


def test_a_provider_press_downloads_no_app_update_when_its_offer_is_gone(all_workers):
    _, remote = all_workers
    sent = peer_sends(remote, CURRENT)  # updated itself since the button was drawn
    updates.desktop_exchange({"phase": "idle", "running_version": B})
    for action in ("update-providers", "download"):
        result = press(action, providers=["peer"])
        assert result["changed"] and result["request_state"] == "not_sent" and result["results"] == []
    assert sent == [] and updates._desktop_request is None


def test_a_provider_press_leaves_a_worker_whose_check_failed_alone(all_workers):
    _, remote = all_workers
    sent = peer_sends(remote, {**CURRENT, "providers": [CLAUDE]})
    updates.desktop_exchange({"phase": "error", "running_version": B, "error": "Update check failed"})
    result = press("download", providers=["peer"])
    assert [row["device_id"] for row in result["results"]] == ["peer"] and sent == ["update-providers"]
    assert updates._desktop_request is None


@pytest.mark.parametrize("mode", [None, "stop", "when_idle"])
@pytest.mark.parametrize("joined", [STAGED, {**STAGED, "phase": "available"}])
def test_a_worker_that_joined_since_is_neither_stopped_restarted_nor_updated(all_workers, mode, joined):
    _, remote = all_workers
    sent = peer_sends(remote, {**joined, "providers": [CLAUDE]})
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A})
    result = press("install", mode, app=["self"])
    assert result["changed"] and result["reason"] == "The workers changed. Nothing was sent."
    assert sent == [] and updates._desktop_request is None and fleet._deferred is None
    assert fleet.progress.load() is None and fleet._refusals == {}
    if joined is STAGED:
        updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A})
        peer_sends(remote, STAGED)
        named = press("install", mode, app=["self", "peer"])  # shown now, so it goes ahead
        assert {row["device_id"] for row in named["results"]} == {"self", "peer"}


def test_a_restart_updates_only_the_providers_that_were_shown(all_workers):
    _, remote = all_workers
    sent = peer_sends(remote, {**CURRENT, "providers": [CLAUDE]})
    for shown, reached in (([], []), (["peer"], ["update-providers"])):
        updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A})
        assert press("install", app=["self"], providers=shown)["results"][0]["accepted"]
        assert sent == reached
        fleet.progress.discard(fleet.progress.load()["id"])


def test_a_named_worker_that_is_gone_or_done_does_not_hold_the_others(all_workers):
    _, remote = all_workers
    sent = peer_sends(remote, CURRENT)
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A})
    assert [row["device_id"] for row in press("install", app=["self", "peer", "offline"])["results"]] == ["self"]
    assert sent == []


def test_a_download_reaches_only_the_workers_that_were_shown(all_workers):
    _, remote = all_workers
    sent = peer_sends(remote, {**STAGED, "phase": "available"})
    updates.desktop_exchange({"phase": "available", "version": B[:12], "running_version": A})
    assert [row["device_id"] for row in press("download", app=["self"])["results"]] == ["self"]
    assert sent == []


def test_one_worker_alone_is_bound_too(setup):
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A})
    assert press("install", app=["other"])["changed"] and updates._desktop_request is None
    assert press("install", app=["self"])["results"][0]["accepted"]


@pytest.mark.parametrize("action", ["cancel", "check"])
def test_an_action_that_goes_to_every_worker_refuses_a_bound_it_would_not_keep(all_workers, action):
    _, remote = all_workers
    sent = peer_sends(remote, STAGED)
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A})
    with pytest.raises(HTTPException) as refused:
        press(action, app=["self"])
    assert refused.value.status_code == 409 and action in refused.value.detail
    assert sent == [] and updates._desktop_request is None
    asyncio.run(fleet.dispatch(action))  # a plain one still reaches everyone
    assert sent == [action]


@pytest.mark.parametrize("mode", [None, "stop", "when_idle"])
def test_a_restart_none_of_the_named_workers_needs_any_more_shows_the_new_list(all_workers, mode):
    _, remote = all_workers
    sent = peer_sends(remote, CURRENT)
    updates.desktop_exchange({"phase": "idle", "running_version": B, "checkedAt": "2099-01-01T00:00:00Z"})
    result = press("install", mode, app=["self", "peer"])
    assert result["changed"] and result["results"] == [] and sent == []


# ---- the channel a desktop reports ----------------------------------------------

@pytest.mark.parametrize("channel, role", [("nightly", "excluded"), ("stable", "available")])
@pytest.mark.parametrize("desktop_is", ["here", "peer", "older peer"])
def test_a_desktops_update_counts_only_for_workers_on_its_channel(all_workers, monkeypatch, desktop_is, channel, role):
    """The desktop follows stable and found an update; ``channel`` is the container's."""
    _, remote = all_workers
    found = desktop("stable", phase="available", version=B[:12], running_version=A, checkedAt="2026-01-01T00:00:00Z")
    behind = container(channel=channel)
    if desktop_is == "here":
        peer_sends(remote, behind)
        updates.desktop_exchange(found)
        row = 1
    else:
        updates.desktop_exchange(found)
        state = updates.status()
        if desktop_is == "older peer":
            state.pop("channel", None)  # it relays only what its shell said
        peer_sends(remote, state)
        monkeypatch.setattr(updates, "status", lambda: {**behind, "update_all_workers": True})
        row = 0
    assert asyncio.run(fleet.snapshot(fresh=True))["workers"][row]["role"] == role


# ---- a restart that waited for work to end -----------------------------------------

@pytest.fixture
def waiting(all_workers, monkeypatch):
    """Work runs here until ``work.clear()``; ``told`` is what the other worker hears."""
    _, remote = all_workers
    work, told = ["s1"], []
    monkeypatch.setattr(fleet, "DEFER_POLL_SECONDS", 0.01)
    monkeypatch.setattr(fleet, "_deferred", None)
    monkeypatch.setattr(fleet.engine, "context", lambda: SimpleNamespace(
        member=lambda _: SimpleNamespace(kind="worker", status="active")))

    async def busy():
        return list(work)
    monkeypatch.setattr(desktop_lifecycle, "active_session_ids", lambda: list(work))
    monkeypatch.setattr(desktop_lifecycle, "reconciled_active_session_ids", busy)
    monkeypatch.setattr(desktop_lifecycle, "busy_work", lambda: [{"session_id": s, "title": "Fix login", "tasks": []} for s in work])

    async def call(_device, _kind, body, **_):
        if body["operation"] == "changed":
            told.append((body, updates._desktop_request))
        return dict(CURRENT) if body["operation"] == "status" else {"accepted": True, "reason": "Noted"}
    remote.side_effect = call
    updates.desktop_exchange({"phase": "ready", "version": B[:12], "running_version": A})
    return SimpleNamespace(work=work, told=told, remote=remote)


def scheduled_by_peer():
    return fleet.peer_action({"operation": "action", "action": "install", "mode": "when_idle", "request_id": "op",
                              "expires_at": time.time() + 10}, "peer")


def test_a_scheduled_restart_is_shared_once_it_starts(waiting):
    async def scenario():
        assert (await scheduled_by_peer())["deferred"]
        task = fleet._deferred["task"]
        await asyncio.sleep(0.05)
        assert fleet.progress.load() is None and waiting.told == []  # nothing to verify while it waits
        waiting.work.clear()
        await asyncio.wait_for(task, 2)
        await asyncio.gather(*fleet._change_tasks)
        body, queued = waiting.told[0]
        assert queued is None  # they know before this worker can go away
        install = body["install"]
        assert [(row["device_id"], row["target_version"], row["from_version"]) for row in install["workers"]] == [("self", B[:12], A)]
        assert updates._desktop_request["action"] == "install"
        assert (await fleet.snapshot())["operation"]["outcome"] == "waiting"
        updates.desktop_exchange({"phase": "idle", "running_version": B})
        assert (await fleet.snapshot())["operation"]["outcome"] == "complete"
        return install
    install = asyncio.run(scenario())
    # The worker that asked, also when it was away while it was told: the status it reads next has it.
    fleet.progress._path().unlink()
    fleet.progress.follow("peer", {**install, "age": 5}, {}, asked_at=time.time())
    assert fleet.progress.load()["origin"] == "peer"


@pytest.mark.parametrize("when", ["waiting", "telling"])
def test_a_scheduled_restart_that_is_cancelled_leaves_nothing_to_wait_for(waiting, when):
    async def scenario():
        await scheduled_by_peer()
        task = fleet._deferred["task"]
        if when == "telling":
            hold, telling = asyncio.Event(), asyncio.Event()
            answer = waiting.remote.side_effect

            async def slow(device, kind, body, **kwargs):
                if body["operation"] == "changed" and body.get("install"):
                    telling.set()
                    await hold.wait()
                return await answer(device, kind, body, **kwargs)
            waiting.remote.side_effect = slow
            waiting.work.clear()
            await asyncio.wait_for(telling.wait(), 2)
        assert fleet.local_action("cancel", "stop-it")["accepted"]
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.gather(*fleet._change_tasks)
        assert fleet.progress.load() is None and updates._desktop_request is None
        assert [list(body) for body, _ in waiting.told] == ([] if when == "waiting" else [["operation", "discarded"]])
    asyncio.run(scenario())


def test_work_that_starts_at_the_last_moment_keeps_the_restart_waiting(waiting):
    async def scenario():
        await scheduled_by_peer()
        task = fleet._deferred["task"]
        answer = waiting.remote.side_effect

        async def call(device, kind, body, **kwargs):
            if body["operation"] == "changed" and body.get("install") and not waiting.told:
                waiting.work.append("s2")
            return await answer(device, kind, body, **kwargs)
        waiting.remote.side_effect = call
        waiting.work.clear()
        async with asyncio.timeout(10):
            while len(waiting.told) < 2:  # it started, and took that back
                await asyncio.sleep(0.01)
        await asyncio.gather(*fleet._change_tasks)
        assert not task.done() and updates._desktop_request is None and fleet.progress.load() is None
        assert waiting.told[1][0]["discarded"] == waiting.told[0][0]["install"]["id"]
        waiting.work.clear()
        await asyncio.wait_for(task, 2)
        assert updates._desktop_request["action"] == "install" and fleet.progress.load()["phase"] == "waiting"
    asyncio.run(scenario())


def test_a_scheduled_restart_asked_of_this_worker_alone_is_nobody_elses(waiting):
    async def scenario():
        await fleet.dispatch("install", "when_idle", "current")
        task = fleet._deferred["task"]
        waiting.work.clear()
        await asyncio.wait_for(task, 2)
        await asyncio.gather(*fleet._change_tasks)
        assert waiting.told == [] and fleet.progress.load()["phase"] == "waiting"
    asyncio.run(scenario())


def test_a_scheduled_restart_that_begins_by_itself_keeps_a_failure_nobody_has_seen(waiting, monkeypatch):
    def restart(name, device):
        fleet.progress.begin(name, [{"device_id": device, "device_name": device, "target_version": B[:12], "from_version": A}], all_workers=True)
    live = {"online": True, "supported": True}

    async def scenario():
        for device in ("done", "peer", "self"):
            restart("earlier", device)
        fleet.progress.observe(fleet.progress.load(), [{"device_id": "done", **live, "running_version": B}])
        await scheduled_by_peer()
        task = fleet._deferred["task"]
        waiting.work.clear()
        await asyncio.wait_for(task, 2)
        await asyncio.gather(*fleet._change_tasks)
        seen = fleet.progress.observe(fleet.progress.load(), [{"device_id": "peer", **live, "running_version": A, "error": "Restart failed"}])
        assert {row["device_id"]: row["status"] for row in seen["workers"]} == {"self": "waiting", "peer": "error"}
        assert next(row for row in seen["workers"] if row["device_id"] == "self")["install"] != "earlier"
    asyncio.run(scenario())


@pytest.mark.parametrize("ends", ["returns", "never starts"])
def test_a_scheduled_restart_does_not_end_the_wait_for_a_worker_still_starting(waiting, monkeypatch, ends):
    """Both are staged and asked to restart when idle. The peer is idle and slow to start; this worker's work ends meanwhile."""
    peer = dict(STAGED)
    answer = waiting.remote.side_effect

    async def call(device, kind, body, **kwargs):
        if body["operation"] == "status":
            if peer.get("away"):
                raise RuntimeError("restarting")
            return dict(peer)
        return await answer(device, kind, body, **kwargs)
    waiting.remote.side_effect = call

    async def seen():
        monkeypatch.setattr(fleet, "_peer_status", {})
        operation = (await fleet.snapshot(fresh=True))["operation"]
        return operation["outcome"], {row["device_id"]: row["status"] for row in operation["workers"]}

    async def scenario():
        assert {r["device_id"]: bool(r.get("deferred")) for r in (await fleet.dispatch("install", "when_idle"))["results"]} == {
            "self": True, "peer": False}
        peer["away"] = True
        task = fleet._deferred["task"]
        waiting.work.clear()
        await asyncio.wait_for(task, 2)
        updates.desktop_exchange({"phase": "idle", "running_version": B})  # this worker is back first
        assert await seen() == ("waiting", {"self": "verified", "peer": "waiting"})
        shared = {row["device_id"] for row in fleet.progress.shared()["workers"]}
        assert shared == {"self", "peer"}  # and so say the other workers
        if ends == "returns":
            peer.update(CURRENT, away=False)
            assert await seen() == ("complete", {"self": "verified", "peer": "verified"})
            assert (await seen())[0] == "complete"
        else:
            late = time.time() + fleet.progress.STARTUP_TIMEOUT + 1
            monkeypatch.setattr(fleet.progress.time, "time", lambda: late)
            assert await seen() == ("failed", {"self": "verified", "peer": "error"})
    asyncio.run(scenario())


def test_a_worker_updated_after_the_install_settled_is_no_longer_said_to_be_left_behind(tmp_path, monkeypatch):
    """The copy on a worker that came back can settle before it hears that the one it was told waits for its work is done too."""
    monkeypatch.setattr(fleet.progress.settings, "data_dir", tmp_path)
    fleet.progress.begin("both", [{"device_id": device, "device_name": device} for device in ("a", "b")], all_workers=True)
    for device, accepted in (("a", False), ("b", True)):
        fleet.progress.record("both", device, target_version=B, from_version=A, result={"accepted": accepted})

    def outcome(a, **more):
        rows = [{"device_id": device, "online": True, "supported": True, "running_version": running, **more}
                for device, running in (("a", a), ("b", B))]
        return fleet.progress.observe(fleet.progress.load(), rows)["outcome"]
    assert outcome(A) == outcome(A) == "partial"
    assert outcome(B) == "complete"
    assert outcome(B, online=False) == "complete"  # and stays so


@pytest.mark.parametrize("broken", ["directory", "record"])
def test_a_scheduled_restart_goes_ahead_when_it_cannot_be_shown(waiting, monkeypatch, broken):
    def fail(*_args, **_kwargs):
        raise OSError("unavailable")

    async def scenario():
        await scheduled_by_peer()
        task = fleet._deferred["task"]
        monkeypatch.setattr(*((fleet.runners, "directory") if broken == "directory" else (fleet.progress, "begin")), fail)
        waiting.work.clear()
        await asyncio.wait_for(task, 2)
        assert updates._desktop_request["action"] == "install"
    asyncio.run(scenario())

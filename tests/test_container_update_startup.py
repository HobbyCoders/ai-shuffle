"""HTTP-ready update commands must not wait for the supervisor's first successful health probe."""

import sys

import pytest

if sys.platform == "win32":
    pytest.skip('The container runtime runs only inside the Linux image (fcntl, pwd)', allow_module_level=True)
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.core import application_updates as producer
from docker import application_updates as consumer
from docker import container_runtime as runtime
from tests.test_update_candidate_harness import Clock
from tests.test_application_updates import A, B, FakeDatabase, feed


def test_actual_producer_and_consumer_install_before_first_readiness_probe(tmp_path, monkeypatch):
    clock = Clock()
    for module in (producer, consumer, runtime):
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(producer, "allowed", lambda: True)
    monkeypatch.setattr(producer, "control_root", lambda: tmp_path)
    updater = consumer.ContainerUpdates(tmp_path, {"revision": "a" * 40}, b"unused",
                                        lambda: True, lambda _: {})
    updater.state = {"pending": "b" * 40}
    updater.next_check = float("inf")
    monkeypatch.setattr(updater, "tick", updater.service)
    producer.enqueue("install")  # Real fixed-action, bounded-expiry writer.
    assert updater.request_path.exists()
    stop = SimpleNamespace(is_set=lambda: clock.now >= 12, wait=clock.sleep)
    monkeypatch.setattr(runtime, "STOP", stop)
    monitor = runtime.ReadinessMonitor("http://unused/health/ready", probe=lambda _: False)
    restarted = []
    app = SimpleNamespace(poll=lambda: None)

    def restart(current):
        assert current is app
        restarted.append(clock.now)
        clock.now = 12
        return app

    runtime.watch(app, SimpleNamespace(process=None), None, monitor=monitor,
                  updates=updater, restart=restart)
    assert restarted and restarted[0] < producer.CONTAINER_REQUEST_SECONDS
    assert restarted[0] < runtime.READY_PROBE_INTERVAL
    assert not updater.request_path.exists()


@pytest.mark.parametrize("action", ["check", "download"])
def test_explicit_check_and_download_are_consumed_before_first_probe(tmp_path, monkeypatch, action):
    clock = Clock()
    for module in (producer, consumer, runtime):
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(producer, "allowed", lambda: True)
    monkeypatch.setattr(producer, "control_root", lambda: tmp_path)
    updater = consumer.ContainerUpdates(tmp_path, {"revision": "a" * 40}, b"unused",
                                        lambda: True, lambda _: {})
    check = Mock()
    monkeypatch.setattr(updater, "check", check)
    monkeypatch.setattr(updater, "tick", updater.service)
    producer.enqueue(action)
    monkeypatch.setattr(runtime, "STOP", SimpleNamespace(is_set=lambda: clock.now >= 3, wait=clock.sleep))
    monitor = runtime.ReadinessMonitor("http://unused/health/ready", probe=lambda _: False)
    runtime.watch(SimpleNamespace(poll=lambda: None), SimpleNamespace(process=None), None,
                  monitor=monitor, updates=updater)
    check.assert_called_once_with(download=action == "download")
    assert not updater.request_path.exists()
    assert not monitor.confirmed
    assert not updater.install_requested.is_set()


@pytest.mark.parametrize("refusal", ["expired", "policy"])
def test_startup_does_not_accept_expired_or_disabled_install(tmp_path, monkeypatch, refusal):
    clock = Clock()
    for module in (producer, consumer, runtime):
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(producer, "allowed", lambda: True)
    monkeypatch.setattr(producer, "control_root", lambda: tmp_path)
    updater = consumer.ContainerUpdates(tmp_path, {"revision": "a" * 40}, b"unused",
                                        lambda: refusal != "policy", lambda _: {})
    updater.state = {"pending": "b" * 40}
    check = Mock()
    monkeypatch.setattr(updater, "check", check)
    monkeypatch.setattr(updater, "tick", updater.service)
    producer.enqueue("install")
    if refusal == "expired":
        request = json.loads(updater.request_path.read_text())
        request["expires_at"] = clock.time() - 1
        updater.request_path.write_text(json.dumps(request))
    restart = Mock()
    monkeypatch.setattr(runtime, "STOP", SimpleNamespace(is_set=lambda: clock.now >= 12, wait=clock.sleep))
    monitor = runtime.ReadinessMonitor("http://unused/health/ready", probe=lambda _: False)
    runtime.watch(SimpleNamespace(poll=lambda: None), SimpleNamespace(process=None), None,
                  monitor=monitor, updates=updater, restart=restart)
    restart.assert_not_called()
    check.assert_not_called()
    assert not updater.request_path.exists()
    assert not updater.install_requested.is_set()
    assert updater.state["pending"] == "b" * 40
    assert updater.image["revision"] == "a" * 40
    assert updater.running is None


def test_repeat_install_before_first_successful_probe_preserves_snapshot(feed, monkeypatch):
    updater, publish, *_ = feed
    publish()
    updater.database = FakeDatabase()
    updater.check(download=True)
    updater.launch({}, activate=True)
    updater.activating()
    snapshot = updater.state["snapshot"]
    updater.database.databases["ai_shuffle"] = "migrated by B"
    clock = Clock()
    for module in (producer, consumer, runtime):
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(producer, "allowed", lambda: True)
    monkeypatch.setattr(producer, "control_root", lambda: updater.root)
    monkeypatch.setattr(updater, "tick", updater.service)
    # B's HTTP API is ready, but the supervisor has not resolved its first boot.
    producer.enqueue("install")
    monkeypatch.setattr(runtime, "STOP", SimpleNamespace(is_set=lambda: clock.now >= 12, wait=clock.sleep))
    monkeypatch.setattr(runtime, "stop_group", Mock())
    monkeypatch.setattr(runtime, "start_app", Mock(return_value=SimpleNamespace(poll=lambda: None)))
    monkeypatch.setattr(updater, "lifecycle", lambda action: {"active_sessions": 0, "stopped": True})
    monitor = runtime.ReadinessMonitor("http://unused/health/ready", probe=lambda _: False)
    current = SimpleNamespace(poll=lambda: None)
    runtime.watch(current, SimpleNamespace(process=None), None, monitor=monitor,
                  updates=updater, restart=lambda app: runtime.restart_into_update(app, updater, {}))
    assert updater.state["booting"] == B
    assert updater.state["snapshot"] == snapshot
    assert updater.database.databases[snapshot] == "before"
    assert [call for call in updater.database.calls if call[0] == "snapshot"] == [("snapshot", snapshot)]
    runtime.stop_group.assert_not_called()
    runtime.start_app.assert_not_called()
    assert not updater.request_path.exists()
    assert not updater.install_requested.is_set()
    updater.failed()
    assert updater.database.databases["ai_shuffle"] == "before"
    assert updater.running is None


def test_command_only_pass_does_not_start_due_automatic_check(tmp_path, monkeypatch):
    updater = consumer.ContainerUpdates(tmp_path, {"revision": "a" * 40}, b"unused",
                                        lambda: True, lambda _: {})
    check = Mock()
    monkeypatch.setattr(updater, "check", check)
    updater.next_check = 0
    updater.service(requested_only=True)
    check.assert_not_called()
    assert updater.next_check == 0
    updater.service()  # Existing periodic behavior is unchanged after readiness.
    check.assert_called_once_with(download=False)


class Install:
    """A real updater installs B through the real watch loop, on simulated time.

    Times are seconds since B's process started; B answers ready from second 5."""

    def __init__(self, feed, monkeypatch, *, crash_at=None, unready=(), pause_at=None, stop_at=400):
        self.updater, publish, *_ = feed
        publish()
        self.database = self.updater.database = FakeDatabase()
        self.updater.check(download=True)
        self.clock, self.crash_at, self.unready, self.pause_at = Clock(), crash_at, unready, pause_at
        self.stop_at, self.b_started, self.starts, self.confirmed_at = stop_at, None, [], None
        for module in (producer, consumer, runtime):
            monkeypatch.setattr(module, "time", self.clock)
        monkeypatch.setattr(self.updater, "tick", lambda requested_only=False: None)
        monkeypatch.setattr(self.updater, "lifecycle", lambda action: {"active_sessions": 0, "stopped": True})
        monkeypatch.setattr(runtime, "stop_group", lambda process, timeout: None)
        monkeypatch.setattr(runtime, "capture_freeze", lambda process: None)
        monkeypatch.setattr(runtime, "start_app", self.start)
        monkeypatch.setattr(runtime, "STOP", SimpleNamespace(is_set=self.stopped, wait=self.wait))
        monitor_type = runtime.ReadinessMonitor
        monkeypatch.setattr(runtime, "ReadinessMonitor", lambda url, **kwargs: monitor_type(
            url, probe=lambda _: self.ready(), live_probe=lambda _: True, **kwargs))
        self.updater.install_requested.set()
        self.code = runtime.watch(SimpleNamespace(poll=lambda: None), SimpleNamespace(process=None), None,
                                  runtime.ReadinessMonitor("http://unused/health/ready"), self.updater,
                                  restart=lambda app: runtime.restart_into_update(app, self.updater, {}),
                                  relaunch=lambda app: runtime.start_current(app, self.updater, {}))

    @property
    def elapsed(self):
        return -1 if self.b_started is None else self.clock.now - self.b_started

    def start(self, command, cwd, env, root):
        version = B if cwd else "previous"
        self.starts.append(version)
        crash_at = None
        if version == B and self.b_started is None:
            self.b_started, crash_at = self.clock.now, self.crash_at
            self.database.databases["ai_shuffle"] = "migrated by B"
        return SimpleNamespace(poll=lambda: 1 if crash_at is not None and self.elapsed >= crash_at else None)

    def ready(self):
        if self.b_started is None or len(self.starts) > 1:
            return True
        return self.elapsed >= 5 and not any(start <= self.elapsed < end for start, end in self.unready)

    def wait(self, seconds):
        self.clock.sleep(seconds)
        if self.pause_at is not None and self.elapsed >= self.pause_at:
            self.pause_at = None
            self.clock.sleep(3600)  # as after `docker pause`: B did not run meanwhile
            self.b_started += 3600
        if self.confirmed_at is None and self.updater.state.get("active") == B:
            self.confirmed_at = self.elapsed

    def stopped(self):
        assert self.b_started is not None or self.clock.now < 60, "the install was refused"
        return self.elapsed >= self.stop_at

    def assert_rolled_back(self):
        assert self.starts == [B, "previous"] and self.confirmed_at is None
        assert self.database.databases == {"ai_shuffle": "before"}
        assert self.updater.state == {"failed": [B]}


@pytest.mark.parametrize("after_ready", [0.5, 5, 25, 29])
def test_an_update_that_crashes_within_30s_of_ready_is_rolled_back(feed, monkeypatch, after_ready):
    Install(feed, monkeypatch, crash_at=5 + after_ready).assert_rolled_back()


def test_an_update_is_confirmed_after_30s_of_ready_and_then_only_restarted(feed, monkeypatch):
    install = Install(feed, monkeypatch, crash_at=60)
    assert 35 <= install.confirmed_at < 45, "30 s of ready answers, counted from the first at 5 s"
    assert install.starts == [B, B], "restarted, not rolled back"
    assert install.database.databases == {"ai_shuffle": "migrated by B"}, "the copy is deleted once confirmed"
    assert install.updater.state == {"active": B}


def test_a_failed_probe_starts_the_30s_again(feed, monkeypatch, capsys):
    install = Install(feed, monkeypatch, unready=[(30, 33)])
    assert 63 <= install.confirmed_at < 75 and install.starts == [B]
    assert "stopped answering within its first 30s" in capsys.readouterr().err


def test_an_update_that_stops_answering_before_it_is_confirmed_is_rolled_back(feed, monkeypatch):
    # The limit of any start that is not ready: 15 minutes, as for an update that never answered.
    Install(feed, monkeypatch, unready=[(15, 10**6)], stop_at=2000).assert_rolled_back()


@pytest.mark.parametrize("crashes", [False, True])
def test_a_pause_during_the_hold_does_not_confirm_early(feed, monkeypatch, crashes):
    # An hour passes for the supervisor, none for the app, 10 s after its first ready answer.
    install = Install(feed, monkeypatch, pause_at=15, crash_at=30 if crashes else None)
    if crashes:
        install.assert_rolled_back()
    else:
        assert 34 <= install.confirmed_at < 45 and install.starts == [B]


def test_a_container_restart_during_the_hold_puts_the_copy_back(feed, monkeypatch):
    install = Install(feed, monkeypatch, stop_at=20)
    snapshot = "ai_shuffle_rollback_" + B[:12]
    assert install.confirmed_at is None and install.starts == [B]
    assert install.database.databases == {"ai_shuffle": "migrated by B", snapshot: "before"}, "the copy is kept"
    updater = install.updater
    restarted = consumer.ContainerUpdates(updater.root, updater.image, updater.public_key, lambda: False, lambda _: {},
                                          database=install.database)
    assert restarted.state == {"failed": [B]} and restarted.launch({})[1] is None, "the previous version runs"
    assert install.database.databases == {"ai_shuffle": "before"}


HOLD = "AI_SHUFFLE_TEST_ONLY_UPDATE_HOLD_SECONDS"


def test_the_short_hold_is_for_the_updater_check_only(feed, monkeypatch, capsys):
    monkeypatch.setenv(HOLD, "3")
    install = Install(feed, monkeypatch)
    assert 8 <= install.confirmed_at < 11
    assert f"WARNING: {HOLD} is set" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["", "soon", "nan", "-1", "30", "900", "inf"])
def test_an_invalid_hold_keeps_the_30s(monkeypatch, capsys, value):
    monkeypatch.setenv(HOLD, value)
    assert runtime.update_hold() == 30.0
    assert "WARNING: ignoring" in capsys.readouterr().err


def test_a_normal_install_waits_30s(monkeypatch, capsys):
    monkeypatch.delenv(HOLD, raising=False)
    assert runtime.update_hold() == runtime.UPDATE_HOLD_SECONDS == 30.0
    assert capsys.readouterr().err == ""
    # Nothing that builds, starts or documents an install names the setting.
    root = Path(__file__).resolve().parents[1]
    tracked = subprocess.run(["git", "grep", "-l", HOLD], cwd=root, capture_output=True, text=True, check=True).stdout
    assert set(tracked.split()) <= {"docker/container_runtime.py", "scripts/ci/env_allowlist.json",
                                    "scripts/verify_container_postgres.py", "tests/test_container_update_startup.py"}
    # Only the pull request's updater lane asks the check for it; release images are checked with the real wait.
    flag = "--test-only-update-hold"
    users = subprocess.run(["git", "grep", "-l", "-e", flag, "--", ".github", "scripts", "Makefile"], cwd=root,
                           capture_output=True, text=True, check=True).stdout
    assert set(users.split()) == {".github/workflows/container-postgres.yml", "scripts/verify_container_postgres.py"}
    workflow = (root / ".github/workflows/container-postgres.yml").read_text()
    assert workflow.count(flag) == 1 and "${{ matrix.lane == 'updater' && '--test-only-update-hold 3' || '' }}" in workflow

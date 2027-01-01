"""The dev loop's SIGKILL guardian and its CI journey driver (scripts/devloop/)."""
from __future__ import annotations

import sys

import pytest

if sys.platform == "win32":
    pytest.skip('The devloop is Linux/macOS only: it relies on os.getuid, O_NOFOLLOW, fcntl and SIGHUP', allow_module_level=True)

import json
import os
import signal
import subprocess
import sys
import time

import pytest

from scripts.devloop import guardian


def _wait_for(predicate, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def _sleeper(**kwargs) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], **kwargs)


def _kill(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.kill()
    process.wait(10)


@pytest.fixture
def instance(tmp_path):
    """A launcher stand-in with an app process group, a status file and scratch."""
    launcher = _sleeper()
    app = _sleeper(start_new_session=True)
    _wait_for(lambda: guardian.identity(launcher.pid) and guardian.identity(app.pid))
    status_dir = tmp_path / "status"
    status_dir.mkdir(mode=0o700)
    status = status_dir / "dev.json"
    scratch = tmp_path / "ai-shuffle-preview-test"
    (scratch / "data").mkdir(parents=True)
    (scratch / guardian.SCRATCH_MARKER).write_text(json.dumps(
        {"version": 1, "pid": launcher.pid, "start": guardian.identity(launcher.pid),
         "uid": os.getuid()}))
    status.write_text(json.dumps({
        "pid": launcher.pid, "pid_identity": guardian.identity(launcher.pid), "state": "ready",
        "app": {"pid": app.pid, "pid_identity": guardian.identity(app.pid)}}))
    yield launcher, app, status, scratch
    _kill(launcher)
    _kill(app)


@pytest.mark.parametrize("deleting", [False, True])
def test_a_sigkilled_launcher_is_cleaned_up_after(instance, deleting):
    launcher, app, status, scratch = instance
    start = guardian.identity(launcher.pid)
    launcher.send_signal(signal.SIGKILL)
    launcher.wait(10)
    (scratch / "data" / "read-only").mkdir()
    (scratch / "data" / "read-only" / "file").touch()
    (scratch / "data" / "read-only").chmod(0o500)
    if deleting:  # killed in the middle of its own clean-up
        scratch.rename(guardian.removal_name(scratch))
    done = guardian.watch(status, scratch, launcher.pid, start, poll=0.05)
    _wait_for(lambda: app.poll() is not None)  # the app's group was SIGKILLed
    assert app.returncode == -signal.SIGKILL
    assert not status.exists() and not list(scratch.parent.glob(scratch.name + "*"))
    assert any("removed owned scratch" in line for line in done)
    assert any("killed app" in line for line in done)
    log = status.with_name("dev.json.guardian.log").read_text()
    assert f"launcher {launcher.pid} died before its teardown" in log


def test_a_newer_status_and_someone_elses_scratch_are_left_alone(instance):
    launcher, app, status, scratch = instance
    start = guardian.identity(launcher.pid)
    newer = {"pid": os.getpid(), "pid_identity": guardian.identity(os.getpid())}
    status.write_text(json.dumps(newer))
    receipt = json.loads((scratch / guardian.SCRATCH_MARKER).read_text())
    (scratch / guardian.SCRATCH_MARKER).write_text(json.dumps({**receipt, "start": "1"}))
    _kill(launcher)
    assert guardian.watch(status, scratch, launcher.pid, start, poll=0.05) == []
    assert json.loads(status.read_text()) == newer and scratch.exists()
    assert app.poll() is None  # recorded only in a status it does not own


def test_a_reused_app_pid_is_never_killed(instance):
    launcher, app, status, scratch = instance
    start = guardian.identity(launcher.pid)
    data = json.loads(status.read_text())
    data["app"]["pid_identity"] = "1"  # another process now has that pid
    status.write_text(json.dumps(data))
    _kill(launcher)
    guardian.watch(status, scratch, launcher.pid, start, poll=0.05)
    assert app.poll() is None and not status.exists()


def test_the_guardian_waits_while_the_launcher_lives(instance):
    launcher, app, status, scratch = instance
    assert guardian.watch(status, scratch, launcher.pid, guardian.identity(launcher.pid),
                          poll=0.05, lifetime=0.3) == []
    assert status.exists() and scratch.exists() and app.poll() is None


# ─── CI journey driver ─────────────────────────────────────────────────────

"""One app process per data directory (#2050), across real processes."""
from __future__ import annotations

import errno
import json
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.core import instance_lock


ROOT = Path(__file__).resolve().parents[2]

# Holds the lock, says so on stdout, optionally starts a long-lived child that
# outlives it, then sleeps until killed or for argv[3] seconds.
HOLDER = r"""
import subprocess, sys, time
from app.core import instance_lock
instance_lock.acquire(sys.argv[1], wait=0)
if sys.argv[2] == "child":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], close_fds=False)
    print(child.pid, flush=True)
else:
    print("-", flush=True)
time.sleep(float(sys.argv[3]))
"""

# The second process: exactly what app.main's __main__ block does.
CONTENDER = r"""
import logging, sys
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
from app.core import instance_lock
instance_lock.acquire_or_exit(sys.argv[1], wait=float(sys.argv[2]))
print("ACQUIRED", flush=True)
"""


def _env():
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env.pop(instance_lock.WAIT_ENV, None)
    return env


def _holder(data_dir: Path, *, child=False, seconds=60.0):
    process = subprocess.Popen([sys.executable, "-c", HOLDER, str(data_dir), "child" if child else "-", str(seconds)],
                               cwd=ROOT, env=_env(), stdout=subprocess.PIPE, text=True)
    line = process.stdout.readline().strip()
    assert line, "holder did not take the lock"
    return process, (int(line) if child else None)


def _contend(data_dir: Path, wait: float, timeout=30):
    return subprocess.run([sys.executable, "-c", CONTENDER, str(data_dir), str(wait)], cwd=ROOT, env=_env(),
                          capture_output=True, text=True, timeout=timeout)


def _stop(process):
    if process.poll() is None:
        process.kill()
    process.wait(timeout=10)


def test_second_process_refuses_with_named_holder(tmp_path):
    holder, _ = _holder(tmp_path)
    try:
        started = time.monotonic()
        result = _contend(tmp_path, wait=0.5)
        elapsed = time.monotonic() - started
    finally:
        _stop(holder)
    assert result.returncode == instance_lock.EXIT_CODE, result
    assert "ACQUIRED" not in result.stdout
    assert str(tmp_path) in result.stderr
    assert f"pid {holder.pid}" in result.stderr
    assert "is not starting" in result.stderr
    assert elapsed < 15


def test_lock_of_a_killed_process_is_not_stale(tmp_path):
    holder, _ = _holder(tmp_path)
    if os.name == "nt":
        holder.kill()
    else:
        holder.send_signal(signal.SIGKILL)
    holder.wait(timeout=10)
    # The dead holder's record is still in the file; only the OS lock counts.
    assert json.loads((tmp_path / instance_lock.LOCK_NAME).read_text())["pid"] == holder.pid
    result = _contend(tmp_path, wait=5)
    assert result.returncode == 0, result
    assert "ACQUIRED" in result.stdout


def test_restart_waits_for_the_previous_process_to_exit(tmp_path):
    # The old process is still shutting down when the new one starts.
    holder, _ = _holder(tmp_path, seconds=2)
    try:
        result = _contend(tmp_path, wait=30)
    finally:
        _stop(holder)
    assert result.returncode == 0, result
    assert "ACQUIRED" in result.stdout
    assert "waiting up to 30 s" in result.stderr
    assert f"pid {holder.pid}" in result.stderr


def test_surviving_child_process_does_not_keep_the_lock(tmp_path):
    holder, child_pid = _holder(tmp_path, child=True)
    try:
        holder.kill()
        holder.wait(timeout=10)
        result = _contend(tmp_path, wait=5)
    finally:
        try:
            os.kill(child_pid, signal.SIGTERM)
        except OSError:
            pass
    assert result.returncode == 0, result
    assert "ACQUIRED" in result.stdout


def test_holder_record_names_this_process(tmp_path, monkeypatch):
    monkeypatch.setattr(instance_lock, "_held", {})
    fd = instance_lock.acquire(tmp_path / "data", wait=0)
    try:
        assert fd is not None
        record = json.loads((tmp_path / "data" / instance_lock.LOCK_NAME).read_text())
        assert record["pid"] == os.getpid()
        # Re-entrant within one process: the second call returns the same lock.
        assert instance_lock.acquire(tmp_path / "data", wait=0) == fd
    finally:
        os.close(fd)


def test_filesystem_without_locks_starts_anyway(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(instance_lock, "_held", {})

    def unsupported(fd):
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(instance_lock, "_try_lock", unsupported)
    with caplog.at_level(logging.WARNING, logger=instance_lock.__name__):
        assert instance_lock.acquire(tmp_path, wait=0) is None
    assert "starting without the single-instance check" in caplog.text


@pytest.mark.parametrize("raw, expected", [(None, instance_lock.DEFAULT_WAIT_SECONDS), ("5", 5.0),
                                           ("-1", 0.0), ("soon", instance_lock.DEFAULT_WAIT_SECONDS),
                                           ("inf", instance_lock.DEFAULT_WAIT_SECONDS),
                                           ("nan", instance_lock.DEFAULT_WAIT_SECONDS)])
def test_wait_seconds_from_environment(raw, expected):
    env = {} if raw is None else {instance_lock.WAIT_ENV: raw}
    assert instance_lock.wait_seconds(env) == expected

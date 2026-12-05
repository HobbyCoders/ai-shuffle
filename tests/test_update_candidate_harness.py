"""Harness unit regressions with synthetic proc/CDP and mocked Docker.

No candidate builds, container operations or live service probes run here.
"""
import json
import sys
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from scripts import source_archive
from scripts import verify_container_postgres as harness
from scripts.verify_container_postgres import Check


@pytest.fixture
def candidate(tmp_path, monkeypatch):
    build = Mock()
    monkeypatch.setattr(source_archive, "build", build)
    monkeypatch.setattr(harness.subprocess, "run", Mock(return_value=SimpleNamespace(stdout="a" * 40)))
    check = Check("candidate-only", tmp_path)
    # Keep real launch/volume methods so assertions cover the Docker commands,
    # not just arguments to a mocked launch helper. Never contact a daemon.
    check.docker = Mock(return_value=SimpleNamespace(stdout=b"0", stderr=b"", returncode=0))
    check.ready = Mock()
    check.state = Mock(return_value={"Running": False, "ExitCode": 0, "OOMKilled": False})
    check.stop = Mock(wraps=check.stop)  # real stop/wait/zero-exit contract, mocked daemon only
    check.system_id = Mock(return_value="same-cluster")
    check.sql = Mock(side_effect=["", "retained", "retained"])
    check.passed = Mock()
    return check, build


def mounts(command):
    return [command[index + 1] for index, value in enumerate(command) if value == "--mount"]


def test_fixture_stays_out_of_packaged_image_and_source_update():
    ignore = (harness.ROOT / ".dockerignore").read_text().splitlines()
    assert "scripts/ci/" in ignore
    dockerfile = (harness.ROOT / "Dockerfile").read_text()
    assert "COPY --chown=root:root scripts/ ./scripts/" in dockerfile
    assert "updater_candidate_fixture" not in dockerfile
    assert not any(path == "scripts" or path.startswith("scripts/") for path in source_archive.RUNTIME_PATHS)


class Clock:
    def __init__(self):
        self.now = 0.0

    def time(self):
        return 1000 + self.now

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now = round(self.now + seconds, 3)


def write_json(path, value):
    # Like the producer, publish via replacement so each generation is distinct.
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value))
    temporary.replace(path)


@pytest.mark.parametrize("row,allowed", [(None, True), (("true",), True), (("false",), False)])
def test_diagnostics_capture_actual_files_and_read_only_policy(tmp_path, monkeypatch, capsys, row, allowed):
    import psycopg2
    from app.core.config import settings
    from scripts.ci import updater_candidate_fixture as fixture
    monkeypatch.setattr(fixture, "ROOT", tmp_path)
    census = {"browser": []}  # diagnostic unit input, not an ownership proof
    monkeypatch.setattr(fixture, "lifecycle_processes", Mock(return_value=census))
    monkeypatch.setattr(fixture, "browser_ready", Mock(return_value=False))
    write_json(tmp_path / "state.json", {"pending": "a" * 40, "active": None, "private": "must-not-copy"})
    write_json(tmp_path / "request.json", {"action": "install", "expires_at": 1000})
    write_json(tmp_path / "status.json", {"phase": "ready", "updater": {"revision": "b" * 40}})
    (tmp_path / "handover.json").write_text("x" * 16385)
    monkeypatch.setattr(type(settings), "get_database_connection", lambda _: {"host": "synthetic", "password": "must-not-copy"})
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = row
    connect = Mock(return_value=connection)
    monkeypatch.setattr(psycopg2, "connect", connect)
    fixture.diagnose()
    output = capsys.readouterr().out
    report = json.loads(output)
    assert report["files"]["state.json"] == {"pending": "a" * 40, "active": None}
    assert report["files"]["request.json"]["action"] == "install"
    assert report["files"]["status.json"]["updater"]["revision"] == "b" * 40
    assert report["files"]["handover.json"] == {"unavailable": "ValueError"}
    assert report["files"]["ci-fixture.json"] == {"unavailable": "FileNotFoundError"}
    assert report["policy"] == {"allow_updates": allowed}
    assert report["processes"] == census
    assert report["browser_cdp_ready"] is False
    assert "must-not-copy" not in output
    assert connect.call_args.kwargs["connect_timeout"] == 5
    assert "default_transaction_read_only=on" in connect.call_args.kwargs["options"]
    cursor.execute.assert_called_once_with("SELECT value FROM system_settings WHERE key = %s", ("allow_updates",))
    connection.close.assert_called_once()


def test_policy_diagnostic_failure_reports_only_exception_type(tmp_path, monkeypatch, capsys):
    import psycopg2
    from app.core.config import settings
    from scripts.ci import updater_candidate_fixture as fixture
    monkeypatch.setattr(fixture, "ROOT", tmp_path)
    monkeypatch.setattr(fixture, "lifecycle_processes", Mock(return_value={}))
    monkeypatch.setattr(fixture, "browser_ready", Mock(return_value=False))
    monkeypatch.setattr(type(settings), "get_database_connection", lambda _: {})
    monkeypatch.setattr(psycopg2, "connect", Mock(side_effect=RuntimeError("must-not-copy connection details")))
    fixture.diagnose()
    output = capsys.readouterr().out
    assert json.loads(output)["policy"] == {"unavailable": "RuntimeError"}
    assert "must-not-copy" not in output


def process_fixture(root, revision, *, restarted=False, browser_title=True):
    directory = root / "versions" / revision
    resident = directory / "source/docker/container_runtime.py" if restarted else "/app/docker/container_runtime.py"
    argv = {
        # Entrypoint forwards empty argv; only source handover supplies "run".
        "10": ([str(directory / "venv/bin/python"), str(resident), "run"] if restarted else
               ["/usr/local/bin/python3", "-I", "-B", "-u", str(resident)]),
        "11": [str(directory / "venv/bin/python"), "-m", "app.main"],
        "12": ["postgres", "-D", "/data/postgres/data"],
        "13": ["/bin/bash", "/tmp/private/chrome-supervisor.sh"],
        "14": ["/usr/lib/chromium/chromium", "--ozone-platform=headless", "--remote-debugging-port=9221",
               "--user-data-dir=/tmp/synthetic-profile"],
        "15": ["postgres: checkpointer"],
        **{str(pid): ["/usr/lib/chromium/chromium", f"--type={kind}", "--user-data-dir=/tmp/synthetic-profile"]
           for pid, kind in enumerate(("renderer", "zygote", "gpu-process", "utility"), 16)},
    }
    if browser_title:
        # Read-only /proc evidence: the resident Debian Chromium root AND its
        # children expose one space-joined title, not the launcher's NUL argv.
        # Earlier fixtures used only the launch vector and missed both facts:
        # basename(title) is not chromium, and child --type= is inside title.
        for pid in ("14", "16", "17", "18", "19"):
            argv[pid] = [" ".join(argv[pid])]
    proc = root / "proc"
    for pid, args in argv.items():
        process = proc / pid
        process.mkdir(parents=True)
        (process / "cmdline").write_bytes(b"\0".join(arg.encode() for arg in args) + b"\0")
    return proc


@pytest.mark.parametrize("failure", [
    "old-resident", "booting", "trial", "image-app", "image-supervisor", "browser-unready",
    *[f"{fault}-{role}" for fault in ("missing", "duplicate")
      for role in ("supervisor", "application", "postgres", "browser_supervisor", "browser")],
    "missing-browser-unready", "duplicate-browser-unready",
])
def test_restart_proof_rejects_stale_unhealthy_or_duplicate_owners(tmp_path, monkeypatch, failure):
    from scripts.ci import updater_candidate_fixture as fixture
    revision, image = "b" * 40, "a" * 40
    monkeypatch.setattr(fixture, "ROOT", tmp_path)
    monkeypatch.setattr(fixture, "time", Clock())
    monkeypatch.setattr(fixture, "browser_ready", Mock(return_value=not failure.endswith("unready")))
    proc = process_fixture(tmp_path, revision, restarted=True)
    census = fixture.lifecycle_processes(proc)
    if failure.startswith(("missing-", "duplicate-")):
        role = failure.split("-")[1]
        cmdline = proc / str(census[role][0]["pid"]) / "cmdline"
        if failure.startswith("missing-"):
            cmdline.unlink()  # only this test's synthetic proc file
        else:
            (proc / "20").mkdir()
            (proc / "20/cmdline").write_bytes(cmdline.read_bytes())
    elif failure == "image-app":
        (proc / "11/cmdline").write_bytes(b"/usr/local/bin/python3\0-m\0app.main\0")
    elif failure == "image-supervisor":
        (proc / "10/cmdline").write_bytes(b"/usr/local/bin/python3\0/app/docker/container_runtime.py\0run\0")
    read_processes = fixture.lifecycle_processes
    monkeypatch.setattr(fixture, "lifecycle_processes", lambda: read_processes(proc))
    write_json(tmp_path / "ci-fixture.json", {"revision": revision, "image_revision": image})
    write_json(tmp_path / "ci-request.json", {"action": "install", "expires_at": 1000})
    write_json(tmp_path / "state.json", {"active": revision, **({"booting": revision} if failure == "booting" else {})})
    write_json(tmp_path / "status.json", {
        "updater": {"revision": image if failure == "old-resident" else revision},
        "diagnostics": {"revision": revision, "stages": [{"stage": "tools_build", "outcome": "hit"}]},
    })
    if failure == "trial":
        write_json(tmp_path / "handover.json", {"revision": revision})
    expected_error = TimeoutError if failure in (
        "old-resident", "booting", "trial", "browser-unready", "missing-browser-unready",
    ) else AssertionError
    with pytest.raises(expected_error):
        fixture.wait_for("restarted")


def test_fixture_refuses_legacy_direct_refresh_without_writing_requests(tmp_path, monkeypatch):
    from scripts.ci import updater_candidate_fixture as fixture
    monkeypatch.setattr(fixture, "ROOT", tmp_path)
    monkeypatch.setenv("AI_SHUFFLE_UPDATER_FIXTURE", "1")
    monkeypatch.setenv("DATA_DIR", "/data")
    monkeypatch.setattr(sys, "argv", ["fixture", "refresh-updater"])
    with pytest.raises(SystemExit, match="Unknown fixture action"):
        fixture.main()
    with pytest.raises(SystemExit, match="Unknown fixture action"):
        fixture.submit_request("refresh-updater")
    assert not (tmp_path / "request.json").exists()


def test_fixture_refuses_to_run_outside_disposable_candidate(monkeypatch):
    from scripts.ci import updater_candidate_fixture as fixture
    monkeypatch.delenv("AI_SHUFFLE_UPDATER_FIXTURE", raising=False)
    monkeypatch.setenv("DATA_DIR", "/not-the-fixture")
    with pytest.raises(SystemExit, match="disposable"):
        fixture.main()

"""Partition invariants, actual xdist collection and workflow security contracts."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

from scripts.ci import backend_shards as bs

ROOT = Path(__file__).resolve().parents[2]
# Tests that start nested two-worker pytest runs. The policy step runs
# tests/scripts with four workers and --timeout=120; with nested workers on the
# same four CPUs, eight runs took 100s on a passing run and over 120s on a
# failing one. Each nested run keeps its own 60s hang guard.
NESTED_XDIST_TIMEOUT = 300


@pytest.mark.timeout(NESTED_XDIST_TIMEOUT)
def test_failed_tests_leave_a_receipt_naming_them_and_other_faults_leave_none(tmp_path):
    # A complete run whose only fault is failed tests keeps its evidence, for
    # scripts/ci/backend_shard_run.py's one rerun; a collection error does not.
    fixture = tmp_path / "test_fixture.py"
    fixture.write_text("import pytest\n@pytest.mark.parametrize('value', range(12))\n"
                       "def test_value(value):\n    assert value != 3\n")
    manifest = tmp_path / "durations.json"
    nodes = [f"test_fixture.py::test_value[{i}]" for i in range(12)]
    manifest.write_text(json.dumps({"format": bs.MANIFEST_FORMAT, "durations": {}}))
    weights = bs.manifest_weights(nodes, {"format": bs.MANIFEST_FORMAT, "durations": {}})
    shards = bs.partition(nodes, weights, bs.SHARD_COUNT)
    index = next(i for i, shard in enumerate(shards, 1) if "test_fixture.py::test_value[3]" in shard)
    env = {**os.environ, "PYTHONPATH": str(ROOT), "GITHUB_SHA": "integration-head"}

    def run(output, target=fixture):
        return subprocess.run([
            sys.executable, "-m", "pytest", str(target), "--rootdir", str(tmp_path),
            "--confcutdir", str(tmp_path), "-o", "addopts=", "-p", "scripts.ci.backend_shards", "-n", "2",
            "--backend-shard", str(index), "--backend-durations", str(manifest),
            "--backend-results", str(output), "-q"],
            cwd=tmp_path, env=env, text=True, capture_output=True, timeout=60)

    result = run(tmp_path / "failed")
    assert result.returncode == 1, result.stdout + result.stderr
    receipt = json.loads((tmp_path / "failed" / "receipt.json").read_text())
    assert receipt["failed"] == ["test_fixture.py::test_value[3]"]
    assert receipt["count"] == len(shards[index - 1]) and receipt["workers"] == 2
    assert "rerun_passed" not in receipt
    # A collection error elsewhere: both workers agree on the smaller
    # collection and pytest still exits TESTS_FAILED, but there is no receipt.
    (tmp_path / "test_broken.py").write_text("import not_a_module_anywhere\n\ndef test_x():\n    pass\n")
    result = run(tmp_path / "partial", tmp_path)
    assert result.returncode == 1, result.stdout + result.stderr
    assert not (tmp_path / "partial" / "receipt.json").exists()
    (tmp_path / "test_broken.py").unlink()
    fixture.write_text("def test_x(:\n")
    result = run(tmp_path / "broken")
    # Nothing collects, so each worker fails inside the partition. xdist can
    # end that run as an internal error or as a failed run (both were seen):
    # it is never a pass, and it never leaves a receipt.
    assert result.returncode != 0, result.stdout + result.stderr
    assert not (tmp_path / "broken" / "receipt.json").exists()


def workflow():
    return yaml.load((ROOT / ".github/workflows/ci-backend.yml").read_text(), Loader=yaml.BaseLoader)


def pytest_calls(job, step_name, part):
    """The pytest arguments of each call ``step_name`` makes for one matrix part, pytest stubbed out."""
    step = next(s for s in workflow()["jobs"][job]["steps"] if s.get("name") == step_name)
    stub = 'python() { printf "%s\\n" "$@" >> "$CALLS"; printf "%s\\n" "--end--" >> "$CALLS"; }\n'
    with tempfile.TemporaryDirectory() as scratch:
        calls = Path(scratch) / "calls"
        calls.touch()
        # On Windows a bare `bash` is System32's WSL launcher; use Git's own bash,
        # as test_ci_parallel_gates.py does, and give it a POSIX path.
        bash = str(Path(os.environ["ProgramFiles"]) / "Git/usr/bin/bash.exe") if os.name == "nt" else "bash"
        subprocess.run([bash, "-e", "-c", stub + step["run"]], cwd=ROOT, check=True,
                       env={**os.environ, "PART": part, "CALLS": calls.as_posix()})
        text = calls.read_text()
    return [call.split("\n") for call in text.split("\n--end--\n") if call.strip()]


@pytest.mark.parametrize("field,value", [("conclusion", "failure"), ("headBranch", "feature"), ("event", "pull_request"), ("workflowName", "Other")])
def test_refresh_rejects_untrusted_or_failed_runs(monkeypatch, tmp_path, field, value):
    run = {"conclusion": "success", "headBranch": "main", "event": "workflow_dispatch", "workflowName": "CI Backend"}
    run[field] = value
    monkeypatch.setattr(bs.subprocess, "check_output", lambda *a, **k: json.dumps(run).encode())
    with pytest.raises(ValueError, match="successful main"):
        bs.refresh("123", tmp_path / "new", tmp_path / "manifest.json")


@pytest.mark.parametrize("workflow,event", [("CI", "schedule"), ("CI", "push"), ("CI Backend", "workflow_dispatch")])
def test_refresh_accepts_main_runs_of_the_calling_ci_workflow(monkeypatch, tmp_path, workflow, event):
    # ci.yml calls CI Backend, so main's full runs report the workflow as "CI".
    run = {"conclusion": "success", "headBranch": "main", "event": event, "workflowName": workflow}
    monkeypatch.setattr(bs.subprocess, "check_output", lambda *a, **k: json.dumps(run).encode())
    (tmp_path / "cached.json").write_text("untrusted")
    # Past the run check, the next refusal is the scratch directory's.
    with pytest.raises(ValueError, match="directory must be empty"):
        bs.refresh("123", tmp_path, tmp_path / "manifest.json")


def test_main_refresh_refuses_existing_cache_authority(monkeypatch, tmp_path):
    run = {"conclusion": "success", "headBranch": "main", "event": "workflow_dispatch", "workflowName": "CI Backend"}
    monkeypatch.setattr(bs.subprocess, "check_output", lambda *a, **k: json.dumps(run).encode())
    (tmp_path / "cached.json").write_text("untrusted")
    with pytest.raises(ValueError, match="directory must be empty"):
        bs.refresh("123", tmp_path, tmp_path / "manifest.json")

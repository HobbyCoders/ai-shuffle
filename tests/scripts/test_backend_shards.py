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
from scripts.ci import backend_gate as gate
from scripts.ci.backend_gate import REQUIRED_JOBS, SHARD_WORKERS, check_gate

ROOT = Path(__file__).resolve().parents[2]
# Tests that start nested two-worker pytest runs. The policy step runs
# tests/scripts with four workers and --timeout=120; with nested workers on the
# same four CPUs, eight runs took 100s on a passing run and over 120s on a
# failing one. Each nested run keeps its own 60s hang guard.
NESTED_XDIST_TIMEOUT = 300


def shard_fixture(tmp_path, files=10):
    """``files`` test files of two tests each; test_f3.py::test_value[1] fails."""
    for index in range(files):
        (tmp_path / f"test_f{index}.py").write_text(
            "import pytest\n@pytest.mark.parametrize('value', range(2))\n"
            f"def test_value(value):\n    assert ({index}, value) != (3, 1)\n")
    manifest = tmp_path / "durations.json"
    manifest.write_text(json.dumps({"format": bs.MANIFEST_FORMAT, "files": {}}))
    names = [f"test_f{index}.py" for index in range(files)]
    return manifest, bs.partition(names, bs.manifest_weights(names, json.loads(manifest.read_text())))


def run_shard(tmp_path, manifest, index, output, *targets, workers=2):
    env = {**os.environ, "PYTHONPATH": str(ROOT), "GITHUB_SHA": "integration-head"}
    return subprocess.run([
        sys.executable, "-m", "pytest", *(targets or [str(tmp_path)]), "--rootdir", str(tmp_path),
        "--confcutdir", str(tmp_path), "-o", "addopts=", "-p", "scripts.ci.backend_shards", "-n", str(workers),
        "--backend-shard", str(index), "--backend-durations", str(manifest),
        "--backend-results", str(output), "-q", "-p", "no:cacheprovider"],
        cwd=tmp_path, env=env, text=True, capture_output=True, timeout=60)


@pytest.mark.timeout(NESTED_XDIST_TIMEOUT)
def test_failed_tests_leave_a_receipt_naming_them_and_other_faults_leave_none(tmp_path):
    # A complete run whose only fault is failed tests keeps its evidence, for
    # scripts/ci/backend_shard_run.py's one rerun; a collection error does not.
    # Sixteen equal files make two per shard, so test_f3.py has a partner.
    manifest, shards = shard_fixture(tmp_path, files=16)
    index = next(i for i, shard in enumerate(shards, 1) if "test_f3.py" in shard)
    partner = next(file for file in shards[index - 1] if file != "test_f3.py")
    result = run_shard(tmp_path, manifest, index, tmp_path / "failed")
    assert result.returncode == 1, result.stdout + result.stderr
    receipt = json.loads((tmp_path / "failed" / "receipt.json").read_text())
    assert receipt["failed"] == ["test_f3.py::test_value[1]"]
    # Only this shard's files were collected, and the receipt says which.
    assert receipt["files"] == shards[index - 1] == sorted(["test_f3.py", partner])
    assert receipt["count"] == 4 and receipt["workers"] == 2 and receipt["total"] == 16
    assert receipt["modules"] == bs.digest(receipt["files"]) and "rerun_passed" not in receipt
    # A collection error in the other file of this shard: test_f3.py still
    # collects and runs, both workers agree on the smaller collection and
    # pytest still exits TESTS_FAILED, but there is no receipt.
    (tmp_path / partner).write_text("import not_a_module_anywhere\n\ndef test_x():\n    pass\n")
    result = run_shard(tmp_path, manifest, index, tmp_path / "partial")
    assert result.returncode == 1, result.stdout + result.stderr
    assert not (tmp_path / "partial" / "receipt.json").exists()
    # Nothing collects: each worker fails inside the shard plugin. xdist can
    # end that run as an internal error or as a failed run (both were seen):
    # it is never a pass, and it never leaves a receipt.
    (tmp_path / "test_f3.py").write_text("def test_x(:\n")
    result = run_shard(tmp_path, manifest, index, tmp_path / "broken")
    assert result.returncode != 0, result.stdout + result.stderr
    assert not (tmp_path / "broken" / "receipt.json").exists()


@pytest.mark.timeout(NESTED_XDIST_TIMEOUT)
def test_every_file_runs_in_exactly_one_shard_and_the_gate_proves_it(tmp_path):
    # A new file the manifest does not know and a file with no test at all
    # each still run in exactly one shard.
    manifest, _ = shard_fixture(tmp_path, files=9)
    (tmp_path / "test_new.py").write_text("def test_new():\n    pass\n")
    (tmp_path / "test_nothing.py").write_text("VALUE = 1\n")
    (tmp_path / "test_f3.py").write_text("def test_value():\n    pass\n")
    receipts, ran = [], []
    for index in range(1, bs.SHARD_COUNT + 1):
        result = run_shard(tmp_path, manifest, index, tmp_path / f"shard-{index}")
        assert result.returncode == 0, result.stdout + result.stderr
        receipt = json.loads((tmp_path / f"shard-{index}" / "receipt.json").read_text())
        receipts.append(receipt)
        ran.extend(json.loads((tmp_path / f"shard-{index}" / "durations.json").read_text()))
    files = sorted(file for receipt in receipts for file in receipt["files"])
    assert files == sorted(["test_new.py", "test_nothing.py", *(f"test_f{i}.py" for i in range(9))])
    assert sorted(ran) == sorted({*(f"test_f{i}.py::test_value[{v}]" for i in range(9) if i != 3 for v in (0, 1)),
                                  "test_f3.py::test_value", "test_new.py::test_new"})
    # The gate takes these receipts (with CI's worker count) against the
    # tree's own file list and refuses any set that leaves a file out.
    needs = {name: {"result": "success"} for name in REQUIRED_JOBS}
    full = [{**receipt, "workers": SHARD_WORKERS} for receipt in receipts]
    tree = gate.relative_names(gate.test_files([tmp_path]), tmp_path)
    assert tree == files and check_gate(needs, full, "integration-head", expected=tree) is True
    gap = [dict(receipt) for receipt in full]
    gap[0]["files"] = gap[0]["files"][1:]
    gap[0]["modules"] = bs.digest(gap[0]["files"])
    with pytest.raises(ValueError):
        check_gate(needs, gap, "integration-head", expected=tree)
    # Shards that all agreed on a smaller universe (every one of them missed
    # the same file) are still short of what the commit holds.
    with pytest.raises(ValueError, match="did not run the tested commit's test files"):
        check_gate(needs, full, "integration-head", expected=sorted([*tree, "test_unseen.py"]))


@pytest.mark.timeout(NESTED_XDIST_TIMEOUT)
def test_a_shard_of_only_test_less_files_passes_with_an_empty_receipt(tmp_path):
    (tmp_path / "test_nothing.py").write_text("VALUE = 1\n")
    (tmp_path / "test_skipped.py").write_text("import pytest\npytest.skip('elsewhere', allow_module_level=True)\n")
    manifest = tmp_path / "durations.json"
    manifest.write_text(json.dumps({"format": bs.MANIFEST_FORMAT, "files": {}}))
    env = {**os.environ, "PYTHONPATH": str(ROOT), "GITHUB_SHA": "integration-head"}
    result = subprocess.run([
        sys.executable, "-m", "pytest", str(tmp_path), "--rootdir", str(tmp_path), "--confcutdir", str(tmp_path),
        "-o", "addopts=", "-p", "scripts.ci.backend_shards", "-n", "2", "--backend-shard", "1",
        "--backend-shard-count", "1", "--backend-selection", "files-0123456789abcdef",
        "--backend-durations", str(manifest), "--backend-results", str(tmp_path / "out"), "-q"],
        cwd=tmp_path, env=env, text=True, capture_output=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    receipt = json.loads((tmp_path / "out" / "receipt.json").read_text())
    assert receipt["files"] == ["test_nothing.py", "test_skipped.py"] and receipt["count"] == 0


def test_test_files_are_the_files_pytest_collects(tmp_path):
    # The shards expand their targets themselves, so the expansion must be
    # pytest's own: test_*.py below directories, pytest's default
    # norecursedirs skipped, --ignore'd paths and whole-file --deselects left
    # out, and a file named on the command line collected whatever its name.
    tree = {"a/test_one.py", "a/helper.py", "a/deep/test_two.py", "a/build/test_built.py",
            "a/.hidden/test_hidden.py", "a/node_modules/test_npm.py", "a/skip/test_ignored.py",
            "a/test_ignored_file.py", "a/test_deselected.py", "b/test_three.py", "check_named.py"}
    for name in tree:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("def test_it():\n    pass\n")
    targets = [tmp_path / "a", tmp_path / "b", tmp_path / "check_named.py"]
    ignored = [tmp_path / "a/skip", tmp_path / "a/test_ignored_file.py"]
    deselected = [tmp_path / "a/test_deselected.py"]
    ours = {path.relative_to(tmp_path).as_posix() for path in bs.test_files(targets, ignored, deselected)}
    result = subprocess.run([
        sys.executable, "-m", "pytest", "--collect-only", "-q", "-o", "addopts=", "-p", "no:cacheprovider",
        "--rootdir", str(tmp_path), "--confcutdir", str(tmp_path), *map(str, targets),
        *(f"--ignore={path}" for path in ignored), "--deselect=a/test_deselected.py"],
        cwd=tmp_path, text=True, capture_output=True, timeout=60)
    collected = {line.split("::", 1)[0] for line in result.stdout.splitlines() if "::" in line}
    assert ours == collected == {"a/test_one.py", "a/deep/test_two.py", "b/test_three.py", "check_named.py"}


def test_ignore_never_drops_a_target_as_pytest_never_does(tmp_path):
    # pytest applies --ignore only to what it meets while walking: a file or
    # directory named on the command line, and the directories above one, are
    # collected even when ignored. Dropping them would run fewer tests.
    # (Targets never overlap here: pytest folds a file into a directory
    # target holding it, and CI names directories or files, not both.)
    tree = {"c/test_kept.py", "f/test_named_ignored.py", "f/test_other.py", "d/test_walked.py",
            "d/inner/test_inner.py", "e/sub/test_below.py", "e/test_e.py"}
    for name in tree:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("def test_it():\n    pass\n")
    targets = [tmp_path / "c", tmp_path / "f/test_named_ignored.py", tmp_path / "d", tmp_path / "e/sub"]
    ignored = [tmp_path / "f/test_named_ignored.py", tmp_path / "f", tmp_path / "d", tmp_path / "e"]
    ours = {path.relative_to(tmp_path).as_posix() for path in bs.test_files(targets, ignored)}
    result = subprocess.run([
        sys.executable, "-m", "pytest", "--collect-only", "-q", "-o", "addopts=", "-p", "no:cacheprovider",
        "--rootdir", str(tmp_path), "--confcutdir", str(tmp_path), *map(str, targets),
        *(f"--ignore={path}" for path in ignored)],
        cwd=tmp_path, text=True, capture_output=True, timeout=60)
    collected = {line.split("::", 1)[0] for line in result.stdout.splitlines() if "::" in line}
    assert ours == collected, (ours, collected, result.stdout[-2000:])
    assert ours == {"c/test_kept.py", "f/test_named_ignored.py", "d/test_walked.py", "d/inner/test_inner.py",
                    "e/sub/test_below.py"}


def test_no_collection_rule_the_shards_do_not_mirror():
    # backend_gate.test_files mirrors pytest's defaults; a new rule would
    # make it disagree with pytest about which files a target holds.
    import configparser
    ini = configparser.ConfigParser()
    ini.read(ROOT / "pytest.ini")
    options = dict(ini["pytest"])
    assert options.get("python_files") == gate.PYTHON_FILES
    assert not {"norecursedirs", "collect_imported_tests"} & options.keys()
    for conftest in (ROOT / "tests").rglob("conftest.py"):
        text = conftest.read_text(encoding="utf-8")
        assert not any(rule in text for rule in ("collect_ignore", "pytest_ignore_collect", "pytest_collect_file",
                                                 "pytest_collect_directory")), conftest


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

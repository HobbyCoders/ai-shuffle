"""scripts/ci/backend_shard_run.py: a Linux backend shard reruns its failed tests once.

The end-to-end cases run a real shard (scripts.ci.backend_shards) with the
gate's worker count, SHARD_WORKERS, on a generated suite outside the
repository test tree, through the same local_ci.run retry the hosted Windows
parts use. Their receipts must pass backend_gate.check_gate.
"""
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "ci"))
import backend_shard_run  # noqa: E402  pyright: ignore[reportMissingImports]
import local_ci  # noqa: E402  pyright: ignore[reportMissingImports]
import windows_parts  # noqa: E402  pyright: ignore[reportMissingImports]
from scripts.ci import backend_shards as bs  # noqa: E402
from scripts.ci.backend_gate import REQUIRED_JOBS, SHARD_WORKERS, check_gate  # noqa: E402

FLAKY_NODE = "test_fixture.py::test_value[3]"
# Each case starts nested runs with SHARD_WORKERS xdist workers, beside the
# policy step's own four (see test_backend_shards.NESTED_XDIST_TIMEOUT).
NESTED_XDIST_TIMEOUT = 300
# test_value[3] kills its xdist worker the first time it runs.
CRASH_ONCE = ("    if value == 3 and not MARKER.exists():\n"
              "        MARKER.write_text('crashed')\n"
              "        import os; os._exit(1)\n")


@pytest.fixture
def shard(tmp_path, monkeypatch):
    """The shard holding test_fixture.py (12 tests) of a suite of ten test files."""
    monkeypatch.setenv(local_ci.RETRY_FAILED_ENV, "1")
    monkeypatch.setattr(local_ci, "FLAKY", [])
    monkeypatch.setattr(local_ci, "RERUN_PASSED", [])
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    monkeypatch.setenv("GITHUB_SHA", "integration-head")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    # Node ids are reported relative to the suite's rootdir, as CI's are to the checkout.
    monkeypatch.setattr(windows_parts, "ROOT", tmp_path.resolve())
    # Shards hold whole files: nine more, so each of the eight shards has one.
    names = ["test_fixture.py", *(f"test_pad{i}.py" for i in range(9))]
    for name in names[1:]:
        (tmp_path / name).write_text("def test_pad():\n    pass\n")
    manifest = {"format": bs.MANIFEST_FORMAT, "files": {}}
    (tmp_path / "durations.json").write_text(json.dumps(manifest))
    shards = bs.partition(names, bs.manifest_weights(names, manifest), bs.SHARD_COUNT)
    index = next(i for i, files in enumerate(shards, 1) if "test_fixture.py" in files)
    results = tmp_path / "results"

    def run(body: str, *extra: str) -> int:
        fixture = tmp_path / "test_fixture.py"
        fixture.write_text("from pathlib import Path\nimport pytest\n"
                           f"MARKER = Path({str(tmp_path / 'ran-once')!r})\n"
                           "@pytest.mark.parametrize('value', range(12))\n"
                           f"def test_value(value):\n{body}")
        return backend_shard_run.main([
            "--results", str(results), "--",
            sys.executable, "-m", "pytest", str(tmp_path), "--rootdir", str(tmp_path),
            "--confcutdir", str(tmp_path), "-o", "addopts=", "-q", "-p", "no:cacheprovider",
            "-n", str(SHARD_WORKERS), "-p", "scripts.ci.backend_shards", "--backend-shard", str(index),
            "--backend-durations", str(tmp_path / "durations.json"), "--backend-results", str(results),
            *extra])

    return run, results, shards


def gate(receipt, shards):
    """backend_gate.check_gate on this shard's real receipt plus clean copies for the other shards."""
    others = [{**receipt, "shard": i, "files": files, "modules": bs.digest(files), "count": len(files),
               "failed": [], "rerun_passed": [], "crashed": [], "worker_crashes": 0}
              for i, files in enumerate(shards, 1) if i != receipt["shard"]]
    return check_gate({job: {"result": "success"} for job in REQUIRED_JOBS}, [receipt, *others], "integration-head",
                      expected=sorted(file for files in shards for file in files))


@pytest.mark.timeout(NESTED_XDIST_TIMEOUT)
def test_a_crashed_worker_whose_test_passes_a_clean_rerun_passes_the_gate(shard):
    run, results, shards = shard
    assert run(CRASH_ONCE + "    assert True\n") == 0
    receipt = json.loads((results / "receipt.json").read_text())
    assert receipt["failed"] == receipt["crashed"] == receipt["rerun_passed"] == [FLAKY_NODE]
    # The crashed worker's replacement reported the partition in its place.
    assert receipt["worker_crashes"] == 1 and receipt["workers"] == SHARD_WORKERS
    assert gate(receipt, shards) is True


@pytest.mark.timeout(NESTED_XDIST_TIMEOUT)
def test_a_crashed_test_that_fails_or_skips_its_rerun_fails_the_shard_and_the_gate(shard, tmp_path):
    run, results, shards = shard
    # The rerun is serial, so a second crash takes down the rerun's pytest itself.
    for second_run in ("    import os; os._exit(1)\n", "    pytest.skip('not clean')\n"):
        (tmp_path / "ran-once").unlink(missing_ok=True)
        (results / "receipt.json").unlink(missing_ok=True)
        local_ci.FLAKY.clear()
        local_ci.RERUN_PASSED.clear()
        assert run(CRASH_ONCE + "    if value == 3:\n    " + second_run) == 1
        receipt = json.loads((results / "receipt.json").read_text())
        assert receipt["crashed"] == [FLAKY_NODE] and "rerun_passed" not in receipt
        with pytest.raises(ValueError, match="without a passing rerun"):
            gate(receipt, shards)


@pytest.mark.timeout(NESTED_XDIST_TIMEOUT)
def test_a_worker_crash_xdist_cannot_pin_to_a_test_leaves_no_receipt(shard, tmp_path):
    run, results, _ = shard
    # One worker dies after its last test, with nothing pending: xdist names no test.
    (tmp_path / "conftest.py").write_text(
        "import os\nimport pytest\n"
        f"MARK = {str(tmp_path / 'worker-died')!r}\n"
        "@pytest.hookimpl(tryfirst=True)\n"
        "def pytest_sessionfinish(session):\n"
        "    if hasattr(session.config, 'workerinput'):\n"
        "        try:\n"
        "            os.close(os.open(MARK, os.O_CREAT | os.O_EXCL))\n"
        "        except FileExistsError:\n"
        "            return\n"
        "        os._exit(1)\n")
    assert run("    assert True\n") == 1
    assert (tmp_path / "worker-died").exists()
    assert not (results / "receipt.json").exists()


def test_a_rerun_is_recorded_only_for_exactly_the_receipts_failed_tests(tmp_path):
    receipt = tmp_path / "receipt.json"
    a, b, c = "tests/a.py::test_a", "tests/b.py::test_b", "tests/c.py::test_c"
    with pytest.raises(ValueError, match="no shard receipt"):
        backend_shard_run.mark_rerun(receipt, [a], [a])
    receipt.write_text(json.dumps({"shard": 1, "failed": [a, b]}))
    for rerun, passed in (([a], [a]), ([a, b, c], [a, b, c]), ([a, b], [a]), ([a, b], [a, b, c])):
        with pytest.raises(ValueError):
            backend_shard_run.mark_rerun(receipt, rerun, passed)
    assert "rerun_passed" not in json.loads(receipt.read_text())
    backend_shard_run.mark_rerun(receipt, [b, a, a], [a, b])
    assert json.loads(receipt.read_text())["rerun_passed"] == [a, b]

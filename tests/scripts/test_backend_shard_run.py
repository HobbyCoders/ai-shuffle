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
from scripts.ci.backend_gate import SHARD_WORKERS  # noqa: E402

FLAKY_NODE = "test_fixture.py::test_value[3]"


@pytest.fixture
def shard(tmp_path, monkeypatch):
    """One shard of a 12-test suite, the one holding test_value[3]."""
    monkeypatch.setenv(local_ci.RETRY_FAILED_ENV, "1")
    monkeypatch.setattr(local_ci, "FLAKY", [])
    monkeypatch.setattr(local_ci, "RERUN_PASSED", [])
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    monkeypatch.setenv("GITHUB_SHA", "integration-head")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    # Node ids are reported relative to the suite's rootdir, as CI's are to the checkout.
    monkeypatch.setattr(windows_parts, "ROOT", tmp_path.resolve())
    nodes = [f"test_fixture.py::test_value[{i}]" for i in range(12)]
    manifest = {"format": bs.MANIFEST_FORMAT, "durations": {}}
    (tmp_path / "durations.json").write_text(json.dumps(manifest))
    shards = bs.partition(nodes, bs.manifest_weights(nodes, manifest), bs.SHARD_COUNT)
    index = next(i for i, nodes in enumerate(shards, 1) if FLAKY_NODE in nodes)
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

    return run, results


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

"""Every backend dependency and every chosen shard's receipt is mandatory; only a PR may choose fewer."""
from pathlib import Path

import pytest
from scripts.ci.backend_gate import SHARD_WORKERS, check_gate

ROOT = Path(__file__).resolve().parents[2]


JOBS = ("backend-select", "backend-shard", "backend-contracts", "backend-security", "backend-postgres")
SELECTED = "files-0123456789abcdef"


def healthy_gate(shards=8, selection="all"):
    needs = {name: {"result": "success"} for name in JOBS}
    receipts = [{"shard": i, "head": "head", "count": 2, "total": 2 * shards, "shards": shards,
                 "selection": selection, "collection": "collection", "partition": "partition", "workers": SHARD_WORKERS}
                for i in range(1, shards + 1)]
    return needs, receipts


@pytest.mark.parametrize("job", JOBS)
@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped", "", None])
def test_fault_injected_gate_blocks_unsuccessful_jobs(job, result):
    needs, receipts = healthy_gate()
    needs[job]["result"] = result
    with pytest.raises(ValueError):
        check_gate(needs, receipts, "head")


@pytest.mark.parametrize("fault", ["missing-job", "missing-shard", "duplicate-shard", "empty-shard", "wrong-head", "wrong-total", "wrong-collection", "wrong-partition", "missing-worker", "old-two-workers", "extra-job", "wrong-shard-count", "no-shard-count", "wrong-selection", "no-selection"])
def test_fault_injected_gate_blocks_incomplete_evidence(fault):
    needs, receipts = healthy_gate()
    if fault == "missing-job":
        del needs["backend-shard"]
    elif fault == "missing-shard":
        receipts.pop()
    elif fault == "duplicate-shard":
        receipts[0]["shard"] = 2
    elif fault == "extra-job":
        needs["changes"] = {"result": "success", "outputs": {"full_backend": "false"}}
    else:
        key, value = {"empty-shard": ("count", 0), "wrong-head": ("head", "other"),
                      "wrong-total": ("total", 9), "wrong-collection": ("collection", "other"),
                      "wrong-partition": ("partition", "other"), "missing-worker": ("workers", SHARD_WORKERS - 1), "old-two-workers": ("workers", 2),
                      "wrong-shard-count": ("shards", 4), "no-shard-count": ("shards", None),
                      "wrong-selection": ("selection", SELECTED), "no-selection": ("selection", None)}[fault]
        receipts[0][key] = value
    with pytest.raises(ValueError):
        check_gate(needs, receipts, "head")


CRASH = {"failed": ["t.py::a", "t.py::b"], "rerun_passed": ["t.py::b", "t.py::a"],
         "crashed": ["t.py::a"], "worker_crashes": 1}


def test_a_worker_crash_whose_named_test_passed_its_rerun_passes():
    needs, receipts = healthy_gate()
    receipts[0].update(CRASH)
    assert check_gate(needs, receipts, "head") is True


@pytest.mark.parametrize("change", [
    {"crashed": [], "worker_crashes": 1},  # a crash xdist named no test for
    {"worker_crashes": 2},  # two crashes, one named test
    {"worker_crashes": 0},
    {"worker_crashes": None},
    {"worker_crashes": "1"},
    {"worker_crashes": True},
    {"crashed": "t.py::a"},
    {"crashed": [["t.py::a"]]},
    {"crashed": ["t.py::c"]},  # the crashed test is not among the failed tests
    {"crashed": ["t.py::a", "t.py::a"], "worker_crashes": 2},
    {"rerun_passed": []},  # no rerun recorded
    {"rerun_passed": ["t.py::b"]},  # the rerun did not cover the crashed test
], ids=lambda change: repr(change))
def test_a_worker_crash_without_a_named_test_that_passed_its_rerun_fails(change):
    needs, receipts = healthy_gate()
    receipts[0].update({**CRASH, **change})
    with pytest.raises(ValueError):
        check_gate(needs, receipts, "head")


def test_skip_approval_cannot_bypass_gate():
    needs, _ = healthy_gate()
    for job in ("backend-shard", "backend-contracts"):
        needs[job]["result"] = "skipped"
    needs["changes"] = {"result": "success", "outputs": {"full_backend": "false"}}
    with pytest.raises(ValueError):
        check_gate(needs, [], "head")


@pytest.mark.parametrize("event", ["push", "schedule", "workflow_dispatch", ""])
def test_only_a_pull_request_may_run_part_of_the_suite(event):
    needs, receipts = healthy_gate(3, SELECTED)
    with pytest.raises(ValueError, match="only a pull request"):
        check_gate(needs, receipts, "head", [1, 2, 3], event, SELECTED)
    needs, receipts = healthy_gate(8, SELECTED)
    with pytest.raises(ValueError, match="only a pull request"):
        check_gate(needs, receipts, "head", list(range(1, 9)), event, SELECTED)
    needs["backend-shard"]["result"] = "skipped"
    with pytest.raises(ValueError, match="only a pull request"):
        check_gate(needs, [], "head", [], event, "none")
    needs, receipts = healthy_gate()
    assert check_gate(needs, receipts, "head", None, event) is True


@pytest.mark.parametrize("shards, selection", [
    ([1, 3], SELECTED), ([0, 1], SELECTED), (list(range(1, 10)), SELECTED), ("[1]", SELECTED),
    ([1, 2], "all"), ([], "all"), ([1], "none"), ([], SELECTED), ([1], ""), ([1], "everything"), ([1], None),
])
def test_a_choice_that_does_not_fit_together_fails(shards, selection):
    needs, receipts = healthy_gate(1, selection)
    with pytest.raises(ValueError):
        check_gate(needs, receipts, "head", shards, "pull_request", selection)

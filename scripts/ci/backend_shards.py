"""Duration-balanced pytest collection plugin; timing data never selects coverage.

Every xdist worker partitions the *actual* unsharded collection, proves exact
coverage, and reports the same partition digest. Only the controller writes
receipts/timings: after a clean run, or after a complete run whose only fault is
failed tests, which the receipt lists under ``failed``. A worker that crashed
while running a test xdist names fails that test (also listed under ``crashed``,
with the ``worker_crashes`` count); a crash without a named test leaves no
receipt. Such a receipt counts only
once scripts/ci/backend_shard_run.py has rerun exactly those tests and they
passed (``rerun_passed``, checked by backend_gate.py). No PR cache is read. A
versioned manifest is a scheduling hint only; unknown nodes cost at least ten
seconds (or the observed maximum).
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess

import pytest

from scripts.ci.backend_gate import REQUIRED_JOBS, SHARD_COUNT, check_gate

MANIFEST = Path(__file__).resolve().parents[2] / "tests/backend-durations.json"
MANIFEST_FORMAT = "sha256-nodeid-v1"


def validate_durations(durations):
    if any(not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v) or v < 0
           for v in durations.values()):
        raise ValueError("invalid duration")


def node_hash(node):
    return hashlib.sha256(node.encode("utf-8")).hexdigest()


def hashed_durations(durations):
    # Parametrized node IDs can contain synthetic secret-scanner fixtures. Do
    # not republish those strings in versioned scheduling data.
    validate_durations(durations)
    hashed = {node_hash(node): seconds for node, seconds in durations.items()}
    if len(hashed) != len(durations):
        raise ValueError("duration node hash collision")
    return hashed


def manifest_weights(nodeids, manifest):
    if manifest.get("format") != MANIFEST_FORMAT:
        raise ValueError("unsupported duration manifest format")
    durations = manifest["durations"]
    if any(not isinstance(key, str) or len(key) != 64 or
           any(char not in "0123456789abcdef" for char in key) for key in durations):
        raise ValueError("invalid duration node hash")
    validate_durations(durations)
    unknown = max(10.0, max(durations.values(), default=0))
    return {node: durations.get(node_hash(node), unknown) for node in nodeids}


def partition(nodeids, durations, count=4):
    if count < 1 or len(nodeids) < count or len(set(nodeids)) != len(nodeids):
        raise ValueError("duplicate collection or insufficient tests for nonempty shards")
    validate_durations(durations)
    unknown = max(10.0, max(durations.values(), default=0))
    ordered = sorted(nodeids, key=lambda node: (-durations.get(node, unknown), node))
    shards, loads = [[] for _ in range(count)], [0.0] * count
    for node in ordered:
        index = min(range(count), key=lambda i: (loads[i], i))
        shards[index].append(node)
        loads[index] += max(0.001, durations.get(node, unknown))
    shards = [sorted(shard) for shard in shards]
    validate_partition(nodeids, shards, count)
    return shards


def validate_partition(nodeids, shards, count=4):
    union = [node for shard in shards for node in shard]
    if (len(shards) != count or any(not shard for shard in shards)
            or len(set(union)) != len(union) or Counter(union) != Counter(nodeids)
            or len(set(nodeids)) != len(nodeids)):
        raise ValueError("partition must equal the complete collection exactly once, with no empty shard")


def digest(nodes):
    return hashlib.sha256(json.dumps(nodes, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


def pytest_addoption(parser):
    group = parser.getgroup("backend-shards")
    group.addoption("--backend-shard", type=int, choices=range(1, SHARD_COUNT + 1))
    # A pull request's selected run (scripts/ci/backend_test_map.py ci-select)
    # splits the chosen files into fewer shards; a full run uses all of them.
    group.addoption("--backend-shard-count", type=int, choices=range(1, SHARD_COUNT + 1), default=SHARD_COUNT)
    group.addoption("--backend-selection", default="all")
    group.addoption("--backend-durations", default=str(MANIFEST))
    group.addoption("--backend-results", default="backend-results")


def pytest_configure(config):
    shard = config.getoption("backend_shard")
    if shard:
        if shard > config.getoption("backend_shard_count"):
            raise pytest.UsageError("--backend-shard is beyond --backend-shard-count")
        config.pluginmanager.register(ShardRun(config), "backend-shard-run")


class ShardRun:
    def __init__(self, config):
        self.config = config
        self.evidence = None
        self.workers = []  # the partition evidence of each worker that finished cleanly
        self.worker_crashes = 0
        self.crashed = []  # the test xdist names for each worker crash
        self.durations = {}
        self.failed = set()
        self.collection_failed = False

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, session, config, items):
        nodes = [item.nodeid for item in items]
        manifest = json.loads(Path(config.getoption("backend_durations")).read_text())
        count = config.getoption("backend_shard_count")
        shards = partition(nodes, manifest_weights(nodes, manifest), count)
        index = config.getoption("backend_shard") - 1
        selected = set(shards[index])
        self.evidence = {
            "shard": index + 1, "collection": digest(sorted(nodes)),
            "partition": digest(shards), "selected": digest(sorted(selected)),
            "count": len(selected), "total": len(nodes),
            "head": os.environ.get("GITHUB_SHA", "local"),
            "shards": count, "selection": config.getoption("backend_selection"),
        }
        kept, removed = [], []
        for item in items:
            (kept if item.nodeid in selected else removed).append(item)
        items[:] = kept
        config.hook.pytest_deselected(items=removed)
        print(f"Partition invariant: {len(nodes)} nodes, shard sizes {[len(s) for s in shards]}, "
              f"exact union, no duplicates, no empty shard; digest {self.evidence['partition']}")

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node, error):
        if error:
            # xdist replaces a crashed worker; the replacement reports its own evidence.
            self.worker_crashes += 1
        else:
            self.workers.append(node.workeroutput.get("backend_partition"))

    @pytest.hookimpl(optionalhook=True)
    def pytest_handlecrashitem(self, crashitem):
        # xdist reports the test a worker was running when it crashed as failed.
        self.crashed.append(crashitem)

    def pytest_collectreport(self, report):
        # Under xdist the controller receives each worker's failed collection.
        if report.failed:
            self.collection_failed = True

    def pytest_runtest_logreport(self, report):
        self.durations[report.nodeid] = self.durations.get(report.nodeid, 0.0) + report.duration
        if report.failed:
            self.failed.add(report.nodeid)

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session, exitstatus):
        if hasattr(self.config, "workerinput"):
            self.config.workeroutput["backend_partition"] = self.evidence
            return
        # Failed tests still leave complete evidence, for the one rerun to
        # finish; any other fault (collection, interruption) leaves none. A
        # collection error shrinks every worker's collection alike, and a
        # targeted rerun never imports the broken module.
        if self.collection_failed or not (
                exitstatus == 0 or (exitstatus == pytest.ExitCode.TESTS_FAILED and self.failed)):
            return
        # A worker crash counts as a failed test only when xdist named the test
        # it was running, once; a crash it cannot pin to a test leaves no receipt.
        if (self.worker_crashes != len(self.crashed) or len(set(self.crashed)) != len(self.crashed)
                or not set(self.crashed) <= self.failed):
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
            print(f"{self.worker_crashes} shard worker crash(es), but the crashed tests named "
                  f"and failed are {sorted(set(self.crashed) & self.failed)}")
            return
        # Every worker the run asked for (-n; CI's is backend_gate.SHARD_WORKERS,
        # which the gate checks on the receipt) must finish cleanly and report the
        # same partition; a crashed worker's replacement counts in its place.
        expected = self.config.getoption("numprocesses", None)
        if (not isinstance(expected, int) or expected < 2 or len(self.workers) != expected
                or any(not evidence for evidence in self.workers)
                or any(evidence != self.workers[0] for evidence in self.workers)):
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
            print(f"Missing/disagreeing shard worker evidence; expected exactly {expected} workers")
            return
        evidence = {**self.workers[0], "workers": len(self.workers), "failed": sorted(self.failed),
                    "crashed": sorted(self.crashed), "worker_crashes": self.worker_crashes}
        if (len(self.durations) != evidence["count"]
                or digest(sorted(self.durations)) != evidence["selected"]):
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
            print("Executed node IDs do not equal this shard's selected collection")
            return
        output = Path(self.config.getoption("backend_results"))
        output.mkdir(parents=True, exist_ok=True)
        (output / "receipt.json").write_text(json.dumps(evidence, indent=2) + "\n")
        (output / "durations.json").write_text(json.dumps(self.durations, sort_keys=True, indent=2) + "\n")
        print(f"Partition evidence: {json.dumps(evidence, sort_keys=True)}")


def refresh(run_id, directory, output):
    """Explicit maintainer refresh from a successful hosted main run, never a cache."""
    run = json.loads(subprocess.check_output([
        "gh", "run", "view", run_id, "--repo", "HobbyCoders/ai-shuffle", "--json",
        "conclusion,headBranch,headSha,workflowName,url,event"]))
    # ci.yml calls CI Backend, so a run on main now reports itself as "CI";
    # its daily schedule tests everything too. A pull request never qualifies.
    if (run["conclusion"] != "success" or run["headBranch"] != "main"
            or run["workflowName"] not in {"CI", "CI Backend"}
            or run["event"] not in {"push", "schedule", "workflow_dispatch"}):
        raise ValueError("duration refresh requires a successful main CI Backend run")
    # Download afresh: do not accept caller-supplied timing/cache authority.
    if directory.exists() and any(directory.iterdir()):
        raise ValueError("duration download directory must be empty")
    subprocess.run(["gh", "run", "download", run_id, "--repo", "HobbyCoders/ai-shuffle",
                    "--pattern", "backend-shard-*-a*", "--dir", str(directory)], check=True)
    from scripts.ci.shard_evidence import select_evidence
    selected = directory / "selected"
    select_evidence(directory, selected, "backend-shard", SHARD_COUNT)
    receipts, durations = [], {}
    for receipt in sorted(selected.glob("**/receipt.json")):
        receipts.append(json.loads(receipt.read_text()))
        timings = json.loads(receipt.with_name("durations.json").read_text())
        evidence = receipts[-1]
        if len(timings) != evidence["count"] or digest(sorted(timings)) != evidence["selected"]:
            raise ValueError("timings do not match executed shard nodes")
        if durations.keys() & timings.keys():
            raise ValueError("duplicate timing nodes")
        durations.update(timings)
    needs = {name: {"result": "success"} for name in REQUIRED_JOBS}
    check_gate(needs, receipts, run["headSha"])
    if (len(durations) != sum(r["count"] for r in receipts)
            or digest(sorted(durations)) != receipts[0]["collection"]):
        raise ValueError("timings do not cover collection")
    partition(list(durations), durations, SHARD_COUNT)
    output.write_text(json.dumps({"format": MANIFEST_FORMAT, "source": run,
                                  "durations": hashed_durations(durations)}, sort_keys=True, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--refresh", required=True, help="Successful main workflow run ID")
    parser.add_argument("--download-dir", type=Path, required=True, help="New empty scratch directory")
    parser.add_argument("--output", type=Path, default=MANIFEST)
    args = parser.parse_args()
    refresh(args.refresh, args.download_dir, args.output)

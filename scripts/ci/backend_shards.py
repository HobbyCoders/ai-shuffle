"""Duration-balanced test-file shards; timing data never selects coverage.

A shard collects only its own test files. Before anything is collected, every
process of a shard (the xdist controller and each worker, which re-read the
same command line) expands the command's targets into the complete list of
test files the unsharded run would collect, applying its ``--ignore`` and
whole-file ``--deselect`` options the way pytest does, splits that list into
the shard count by recorded seconds per file, and narrows pytest's arguments
to its own part. The split is deterministic, so every process reaches the same
one. Each worker then proves it collected exactly those files, every one
without error (a file with no tests still counts as collected), and reports
the same evidence. Only the controller writes receipts/timings: after a clean
run, or after a complete run whose only fault is failed tests, which the
receipt lists under ``failed``. A worker that crashed while running a test
xdist names fails that test (also listed under ``crashed``, with the
``worker_crashes`` count); a crash without a named test leaves no receipt.
Such a receipt counts only once scripts/ci/backend_shard_run.py has rerun
exactly those tests and they passed (``rerun_passed``, checked by
backend_gate.py). backend_gate.py proves the receipts' files are the complete
list exactly once. No PR cache is read. The versioned manifest of seconds per
file is a scheduling hint only; a file it does not know costs ten seconds.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from fnmatch import fnmatch
import json
import math
import os
from pathlib import Path
import subprocess

import pytest

from scripts.ci.backend_gate import REQUIRED_JOBS, SHARD_COUNT, check_gate, digest

MANIFEST = Path(__file__).resolve().parents[2] / "tests/backend-durations.json"
MANIFEST_FORMAT = "test-file-seconds-v1"
# What a file the manifest does not know (new, renamed) is scheduled as.
UNKNOWN_FILE_SECONDS = 10.0
# pytest's own defaults for python_files and norecursedirs; pytest.ini sets
# neither norecursedirs nor any other collection rule, and
# tests/scripts/test_backend_shards.py fails if that changes.
PYTHON_FILES = "test_*.py"
NORECURSE = ("*.egg", ".*", "_darcs", "build", "CVS", "dist", "node_modules", "venv", "{arch}", "__pycache__")


def validate_durations(durations):
    if any(not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v) or v < 0
           for v in durations.values()):
        raise ValueError("invalid duration")


def manifest_weights(files, manifest):
    """Seconds per test file from the manifest; files it does not know get the default."""
    if manifest.get("format") != MANIFEST_FORMAT:
        raise ValueError("unsupported duration manifest format")
    seconds = manifest["files"]
    if any(not isinstance(key, str) or "::" in key for key in seconds):
        raise ValueError("invalid duration manifest file name")
    validate_durations(seconds)
    return {file: seconds.get(file, UNKNOWN_FILE_SECONDS) for file in files}


def test_files(targets, ignored=(), deselected=()):
    """The test files pytest collects for ``targets`` (absolute paths), in order.

    As pytest does: a directory contributes every ``test_*.py`` below it,
    skipping the default ``norecursedirs``; a file given by name is collected
    whatever its name. ``--ignore`` drops a file or prunes a directory met
    while walking whose path equals an ignored path, but never a target or a
    directory above one. ``deselected`` files are left out whole.
    """
    targets = [Path(target) for target in targets]
    ignored = {Path(path) for path in ignored}
    deselected = {Path(path) for path in deselected}
    above = {parent for target in targets for parent in target.parents}
    found = []
    for target in targets:
        if not target.is_dir():
            # A missing file stays in: pytest then fails on it, never skips it.
            found.append(target)
            continue
        for directory, subdirectories, names in os.walk(target):
            here = Path(directory)
            subdirectories[:] = sorted(
                name for name in subdirectories
                if here / name in targets or here / name in above
                or (here / name not in ignored and not any(fnmatch(name, pattern) for pattern in NORECURSE)))
            found.extend(here / name for name in sorted(names)
                         if fnmatch(name, PYTHON_FILES) and (here / name not in ignored or here / name in targets))
    return [path for path in dict.fromkeys(found) if path not in deselected]


def partition(files, weights, count=SHARD_COUNT):
    """Split ``files`` into ``count`` non-empty parts, the heaviest file first onto the lightest part."""
    if count < 1 or len(files) < count or len(set(files)) != len(files):
        raise ValueError("duplicate test files or fewer test files than shards")
    validate_durations(weights)
    ordered = sorted(files, key=lambda file: (-weights.get(file, UNKNOWN_FILE_SECONDS), file))
    shards, loads = [[] for _ in range(count)], [0.0] * count
    for file in ordered:
        index = min(range(count), key=lambda i: (loads[i], i))
        shards[index].append(file)
        loads[index] += max(0.001, weights.get(file, UNKNOWN_FILE_SECONDS))
    shards = [sorted(shard) for shard in shards]
    validate_partition(files, shards, count)
    return shards


def validate_partition(files, shards, count=SHARD_COUNT):
    union = [file for shard in shards for file in shard]
    if (len(shards) != count or any(not shard for shard in shards)
            or len(set(union)) != len(union) or sorted(union) != sorted(files)
            or len(set(files)) != len(files)):
        raise ValueError("partition must equal the complete file list exactly once, with no empty shard")


def pytest_addoption(parser):
    group = parser.getgroup("backend-shards")
    group.addoption("--backend-shard", type=int, choices=range(1, SHARD_COUNT + 1))
    # A pull request's selected run (scripts/ci/backend_test_map.py ci-select)
    # splits the chosen files into fewer shards; a full run uses all of them.
    group.addoption("--backend-shard-count", type=int, choices=range(1, SHARD_COUNT + 1), default=SHARD_COUNT)
    group.addoption("--backend-selection", default="all")
    group.addoption("--backend-durations", default=str(MANIFEST))
    group.addoption("--backend-results", default="backend-results")


def plan(config):
    """(complete file list, partition, this shard's files), rootdir-relative POSIX paths."""
    if config.getoption("ignore_glob", None):
        raise pytest.UsageError("backend shards do not support --ignore-glob")
    if any("::" in arg for arg in config.args):
        raise pytest.UsageError("backend shards take test files and directories, not test IDs")
    here, root = Path(config.invocation_params.dir), Path(config.rootpath)
    ignored = [(here / path).resolve() for path in config.getoption("ignore") or ()]
    # --deselect takes rootdir-relative test IDs; a whole file's ID leaves the file out.
    deselected = [(root / item).resolve() for item in config.getoption("deselect") or () if "::" not in item]
    files = test_files([(here / arg).resolve() for arg in config.args], ignored, deselected)
    names = []
    for file in files:
        try:
            names.append(file.relative_to(root).as_posix())
        except ValueError:
            raise pytest.UsageError(f"{file} is outside the rootdir") from None
    names = sorted(names)
    manifest = json.loads(Path(config.getoption("backend_durations")).read_text())
    count = config.getoption("backend_shard_count")
    try:
        shards = partition(names, manifest_weights(names, manifest), count)
    except ValueError as error:
        raise pytest.UsageError(str(error)) from None
    return names, shards, shards[config.getoption("backend_shard") - 1]


@pytest.hookimpl(trylast=True)
def pytest_configure(config):
    shard = config.getoption("backend_shard")
    if shard:
        if shard > config.getoption("backend_shard_count"):
            raise pytest.UsageError("--backend-shard is beyond --backend-shard-count")
        files, shards, own = plan(config)
        # Collect only this shard's files: the rest is never imported here.
        root = Path(config.rootpath)
        config.args[:] = [str(root / file) for file in own]
        config.pluginmanager.register(ShardRun(config, files, shards, own), "backend-shard-run")


class ShardRun:
    def __init__(self, config, files, shards, own):
        self.config = config
        self.files, self.shards, self.own = files, shards, own
        self.modules = set()  # files this process collected without error
        self.evidence = None
        self.workers = []  # the evidence of each worker that finished cleanly
        self.worker_crashes = 0
        self.crashed = []  # the test xdist names for each worker crash
        self.durations = {}
        self.failed = set()
        self.collection_failed = False
        print(f"Backend shard {config.getoption('backend_shard')}/{len(shards)}: {len(own)} of {len(files)} "
              f"test files, shard sizes {[len(s) for s in shards]}, digest {digest(shards)}", flush=True)

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, session, config, items):
        if self.collection_failed:
            return  # pytest reports the error; no evidence, so no receipt
        nodes = [item.nodeid for item in items]
        own = set(self.own)
        # Exactly this shard's files were collected, every one without error,
        # and nothing else: a file that did not collect leaves no receipt.
        if self.modules != own or any(node.split("::", 1)[0] not in own for node in nodes):
            missing, extra = sorted(own - self.modules), sorted(self.modules - own)
            raise pytest.UsageError(f"shard collection differs from its files: missing {missing[:5]}, "
                                    f"extra {extra[:5]}")
        self.evidence = {
            "shard": config.getoption("backend_shard"), "shards": len(self.shards),
            "selection": config.getoption("backend_selection"),
            "head": os.environ.get("GITHUB_SHA", "local"),
            "universe": digest(self.files), "total": len(self.files), "partition": digest(self.shards),
            "files": self.own, "modules": digest(sorted(self.modules)),
            "collection": digest(sorted(nodes)), "selected": digest(sorted(nodes)), "count": len(nodes),
        }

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
        # Under xdist the controller receives each worker's failed collection;
        # the collecting process sees every module's report.
        if report.failed:
            self.collection_failed = True
        elif ("::" not in report.nodeid and report.nodeid.endswith(".py")
              and not report.nodeid.endswith("__init__.py")):
            self.modules.add(report.nodeid)

    def pytest_runtest_logreport(self, report):
        self.durations[report.nodeid] = self.durations.get(report.nodeid, 0.0) + report.duration
        if report.failed:
            self.failed.add(report.nodeid)

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session, exitstatus):
        if hasattr(self.config, "workerinput"):
            self.config.workeroutput["backend_partition"] = self.evidence
            return
        # Every file of this shard collected and none holds a test (a shard of
        # a pull request's few files can be only skipped modules): complete.
        empty = (exitstatus == pytest.ExitCode.NO_TESTS_COLLECTED and self.workers
                 and all(evidence and evidence["count"] == 0 for evidence in self.workers))
        # Failed tests still leave complete evidence, for the one rerun to
        # finish; any other fault (collection, interruption) leaves none.
        if self.collection_failed or not (
                exitstatus == 0 or empty or (exitstatus == pytest.ExitCode.TESTS_FAILED and self.failed)):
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
        # same evidence; a crashed worker's replacement counts in its place.
        expected = self.config.getoption("numprocesses", None)
        if (not isinstance(expected, int) or expected < 2 or len(self.workers) != expected
                or any(not evidence for evidence in self.workers)
                or any(evidence != self.workers[0] for evidence in self.workers)):
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
            print(f"Missing/disagreeing shard worker evidence; expected exactly {expected} workers")
            return
        evidence = {**self.workers[0], "workers": len(self.workers), "failed": sorted(self.failed),
                    "crashed": sorted(self.crashed), "worker_crashes": self.worker_crashes}
        if (evidence["files"] != self.own or evidence["universe"] != digest(self.files)
                or evidence["partition"] != digest(self.shards)):
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
            print("Shard workers chose different test files than this controller")
            return
        if (len(self.durations) != evidence["count"]
                or (self.durations and digest(sorted(self.durations)) != evidence["selected"])):
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
            print("Executed node IDs do not equal this shard's collection")
            return
        if empty:
            session.exitstatus = pytest.ExitCode.OK
        output = Path(self.config.getoption("backend_results"))
        output.mkdir(parents=True, exist_ok=True)
        (output / "receipt.json").write_text(json.dumps(evidence, indent=2) + "\n")
        (output / "durations.json").write_text(json.dumps(self.durations, sort_keys=True, indent=2) + "\n")
        print(f"Partition evidence: {json.dumps({k: v for k, v in evidence.items() if k != 'files'}, sort_keys=True)}")


def file_seconds(durations, files):
    """Recorded seconds per test file: every file of the run, zero for one without tests."""
    seconds = defaultdict(float, dict.fromkeys(files, 0.0))
    for node, value in durations.items():
        seconds[node.split("::", 1)[0]] += value
    return {file: round(value, 3) for file, value in sorted(seconds.items())}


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
        if (len(timings) != evidence["count"] or (timings and digest(sorted(timings)) != evidence["selected"])
                or any(node.split("::", 1)[0] not in evidence["files"] for node in timings)):
            raise ValueError("timings do not match executed shard nodes")
        if durations.keys() & timings.keys():
            raise ValueError("duplicate timing nodes")
        durations.update(timings)
    needs = {name: {"result": "success"} for name in REQUIRED_JOBS}
    # Proves the receipts' files are the run's complete file list, exactly once.
    check_gate(needs, receipts, run["headSha"])
    validate_durations(durations)
    files = sorted(file for receipt in receipts for file in receipt["files"])
    seconds = file_seconds(durations, files)
    partition(files, seconds, SHARD_COUNT)
    output.write_text(json.dumps({"format": MANIFEST_FORMAT, "source": run, "files": seconds},
                                 sort_keys=True, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--refresh", required=True, help="Successful main workflow run ID")
    parser.add_argument("--download-dir", type=Path, required=True, help="New empty scratch directory")
    parser.add_argument("--output", type=Path, default=MANIFEST)
    args = parser.parse_args()
    refresh(args.refresh, args.download_dir, args.output)

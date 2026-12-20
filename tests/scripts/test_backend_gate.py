"""Every backend dependency and every chosen shard's receipt is mandatory; only a PR may choose fewer.

The gate lists a full run's test files itself and recomputes a selection's
digest: receipts that agree with each other on too few files still fail.
"""

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts.ci import backend_gate as gate
from scripts.ci.backend_gate import SHARD_WORKERS, check_gate, digest, selection_digest
from scripts.ci.backend_test_map import in_shards, shard_plan


ROOT = Path(__file__).resolve().parents[2]
JOBS = ("backend-select", "backend-shard", "backend-contracts", "backend-security", "backend-postgres")
SELECTED = "files-0123456789abcdef"
EXPECTED = sorted(f"tests/test_{i}{part}.py" for i in range(1, 9) for part in "ab")


def receipts_for(files, selection):
    universe = sorted(file for part in files.values() for file in part)
    return [{"shard": i, "head": "head", "count": len(files[i]), "total": len(universe), "shards": len(files),
             "selection": selection, "universe": digest(universe), "partition": "partition",
             "files": files[i], "modules": digest(files[i]), "workers": SHARD_WORKERS}
            for i in sorted(files)]


def healthy_gate(shards=8, selection="all"):
    needs = {name: {"result": "success"} for name in JOBS}
    files = {i: [f"tests/test_{i}a.py", f"tests/test_{i}b.py"] for i in range(1, shards + 1)}
    if selection == "selected":
        selection = selection_digest([file for part in files.values() for file in part])
    return needs, receipts_for(files, selection)


@pytest.mark.parametrize("job", JOBS)
@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped", "", None])
def test_fault_injected_gate_blocks_unsuccessful_jobs(job, result):
    needs, receipts = healthy_gate()
    needs[job]["result"] = result
    with pytest.raises(ValueError):
        check_gate(needs, receipts, "head", expected=EXPECTED)


@pytest.mark.parametrize("fault", ["missing-job", "missing-shard", "duplicate-shard", "no-tests-anywhere", "negative-count", "wrong-head", "wrong-total", "wrong-universe", "wrong-partition",
                                   "no-files", "file-twice", "file-left-out", "file-not-collected", "unsorted-files", "missing-worker", "old-two-workers", "extra-job", "wrong-shard-count", "no-shard-count", "wrong-selection", "no-selection"])
def test_fault_injected_gate_blocks_incomplete_evidence(fault):
    needs, receipts = healthy_gate()
    if fault == "missing-job":
        del needs["backend-shard"]
    elif fault == "missing-shard":
        receipts.pop()
    elif fault == "duplicate-shard":
        receipts[0]["shard"] = 2
    elif fault == "no-tests-anywhere":
        for receipt in receipts:
            receipt["count"] = 0
    elif fault == "file-twice":
        # Shard 2 also ran shard 1's file instead of one of its own.
        receipts[1]["files"] = sorted([receipts[0]["files"][0], receipts[1]["files"][1]])
        receipts[1]["modules"] = digest(receipts[1]["files"])
    elif fault == "file-left-out":
        receipts[0]["files"] = receipts[0]["files"][:1]
        receipts[0]["modules"] = digest(receipts[0]["files"])
    elif fault == "file-not-collected":
        receipts[0]["modules"] = digest(receipts[0]["files"][:1])
    elif fault == "unsorted-files":
        receipts[0]["files"] = receipts[0]["files"][::-1]
        receipts[0]["modules"] = digest(receipts[0]["files"])
    elif fault == "extra-job":
        needs["changes"] = {"result": "success", "outputs": {"full_backend": "false"}}
    else:
        key, value = {"negative-count": ("count", -1), "wrong-head": ("head", "other"), "no-files": ("files", []),
                      "wrong-total": ("total", 9), "wrong-universe": ("universe", "other"),
                      "wrong-partition": ("partition", "other"), "missing-worker": ("workers", SHARD_WORKERS - 1), "old-two-workers": ("workers", 2),
                      "wrong-shard-count": ("shards", 4), "no-shard-count": ("shards", None),
                      "wrong-selection": ("selection", SELECTED), "no-selection": ("selection", None)}[fault]
        receipts[0][key] = value
    with pytest.raises(ValueError):
        check_gate(needs, receipts, "head", expected=EXPECTED)


def test_a_shard_whose_files_hold_no_test_passes_when_the_others_ran_tests():
    # A pull request's few files can leave a shard only module-level skips.
    needs, receipts = healthy_gate()
    receipts[0]["count"] = 0
    assert check_gate(needs, receipts, "head", expected=EXPECTED) is True


CRASH = {"failed": ["t.py::a", "t.py::b"], "rerun_passed": ["t.py::b", "t.py::a"],
         "crashed": ["t.py::a"], "worker_crashes": 1}


def test_a_worker_crash_whose_named_test_passed_its_rerun_passes():
    needs, receipts = healthy_gate()
    receipts[0].update(CRASH)
    assert check_gate(needs, receipts, "head", expected=EXPECTED) is True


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
        check_gate(needs, receipts, "head", expected=EXPECTED)


def test_skip_approval_cannot_bypass_gate():
    needs, _ = healthy_gate()
    for job in ("backend-shard", "backend-contracts"):
        needs[job]["result"] = "skipped"
    needs["changes"] = {"result": "success", "outputs": {"full_backend": "false"}}
    with pytest.raises(ValueError):
        check_gate(needs, [], "head", expected=EXPECTED)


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
    assert check_gate(needs, receipts, "head", None, event, expected=EXPECTED) is True


@pytest.mark.parametrize("shards, selection", [
    ([1, 3], SELECTED), ([0, 1], SELECTED), (list(range(1, 10)), SELECTED), ("[1]", SELECTED),
    ([1, 2], "all"), ([], "all"), ([1], "none"), ([], SELECTED), ([1], ""), ([1], "everything"), ([1], None),
])
def test_a_choice_that_does_not_fit_together_fails(shards, selection):
    needs, receipts = healthy_gate(1, selection)
    with pytest.raises(ValueError):
        check_gate(needs, receipts, "head", shards, "pull_request", selection)


def test_a_full_run_without_the_commits_own_file_list_fails():
    needs, receipts = healthy_gate()
    with pytest.raises(ValueError, match="test file list"):
        check_gate(needs, receipts, "head")


def test_shards_that_all_omit_the_same_file_fail_a_full_run():
    # Every receipt agrees with every other on a universe one file short:
    # only the gate's own list of the commit's files shows the gap.
    needs, receipts = healthy_gate()
    with pytest.raises(ValueError, match=r"missing \['tests/test_omitted.py'\]"):
        check_gate(needs, receipts, "head", expected=sorted([*EXPECTED, "tests/test_omitted.py"]))
    with pytest.raises(ValueError, match=r"unexpected \['tests/test_8b.py'\]"):
        check_gate(needs, receipts, "head", expected=EXPECTED[:-1])


def test_a_selection_passes_only_with_the_files_it_chose():
    needs, receipts = healthy_gate(3, "selected")
    selection = receipts[0]["selection"]
    assert check_gate(needs, receipts, "head", [1, 2, 3], "pull_request", selection) is False
    # Three shards invoked with one chosen file fewer agree with each other,
    # but their files no longer give the digest backend-select announced.
    files = {r["shard"]: r["files"] for r in receipts}
    files[3] = files[3][:1]
    short = receipts_for(files, selection)
    with pytest.raises(ValueError, match="selection chose"):
        check_gate(needs, short, "head", [1, 2, 3], "pull_request", selection)


def test_the_selection_digest_is_the_choosers():
    tests = ["tests/core/test_b.py", "tests/api/test_a.py", "tests/test_c.py"]
    plan = shard_plan(tests, None)
    assert plan["selection"] == selection_digest(tests) == selection_digest(sorted(tests))


def shard_step_run():
    jobs = yaml.load((ROOT / ".github/workflows/ci-backend.yml").read_text(), Loader=yaml.BaseLoader)["jobs"]
    return next(s for s in jobs["backend-shard"]["steps"] if s.get("name") == "Run fast test subset")["run"]


def shard_step_rules(run=None):
    """(targets, --ignore paths, --deselect paths) of a full run's shard step in ci-backend.yml.

    Fails on what it cannot account for: a second or appended assignment of
    the targets, ``--ignore``/``--deselect`` with their value as a separate
    argument (or any other spelling, such as ``--ignore-glob``), and a
    ``--deselect`` of a single test rather than a whole file.
    """
    words = shlex.split((shard_step_run() if run is None else run).replace("\\\n", " "), comments=True)
    assignments = [i for i, word in enumerate(words) if re.match(r"targets(\[[^]]*\])?\+?=", word)]
    assert len(assignments) == 1, f"the step assigns its targets {len(assignments)} times"
    start = assignments[0]
    assert words[start].startswith("targets=("), f"unexpected targets assignment {words[start]!r}"
    end = next(i for i in range(start, len(words)) if words[i].endswith(")"))
    targets = [word.removeprefix("targets=(").removesuffix(")") for word in words[start:end + 1]]
    for word in words:
        if word.startswith(("--ignore", "--deselect")):
            assert word.startswith(("--ignore=", "--deselect=")), f"option the guard cannot read: {word!r}"
    ignored = [w.removeprefix("--ignore=") for w in words if w.startswith("--ignore=")]
    deselected = [w.removeprefix("--deselect=") for w in words if w.startswith("--deselect=")]
    assert not [path for path in deselected if "::" in path], f"a --deselect of a single test: {deselected}"
    return targets, ignored, deselected


def test_the_gate_lists_files_by_the_shard_steps_own_rules():
    targets, ignored, deselected = shard_step_rules()
    assert targets == [*gate.FULL_TARGETS, gate.TOP_LEVEL_TARGETS]
    assert sorted(ignored) == sorted(gate.IGNORED)
    assert sorted(deselected) == sorted(gate.DESELECTED)


@pytest.mark.parametrize("old, new", [
    # A second assignment, after the first.
    ("\nelse\n", "\n  targets=(tests/api)\nelse\n"),
    # An appended target.
    ("\nelse\n", "\n  targets+=(tests/scripts)\nelse\n"),
    ("\nelse\n", "\n  targets[9]=tests/scripts\nelse\n"),
    # An option whose value is a separate argument.
    ("--ignore=tests/scripts ", "--ignore tests/scripts "),
    ("--deselect=tests/test_buyer_docs.py ", "--deselect tests/test_buyer_docs.py "),
    ("--ignore=tests/scripts ", "--ignore-glob=tests/scripts/* "),
    # A single test deselected, not a whole file.
    ("--deselect=tests/test_buyer_docs.py ", "--deselect=tests/test_buyer_docs.py::test_x "),
], ids=["second-assignment", "appended", "indexed", "ignore-separate", "deselect-separate", "ignore-glob",
        "deselect-one-test"])
def test_the_step_guard_fails_on_what_it_cannot_account_for(old, new):
    run = shard_step_run()
    assert run.count(old) == 1, old
    with pytest.raises(AssertionError):
        shard_step_rules(run.replace(old, new))


def chooser_files(root):
    """The in_shards files of the working tree at ``root``, by a walk of its own (not the gate's)."""
    names = (path.relative_to(root).as_posix() for path in (Path(root) / "tests").rglob("*.py"))
    return sorted(name for name in names if in_shards(name))


@pytest.mark.parametrize("change", ["checkout", "untracked", "deleted"])
def test_the_file_list_is_what_the_chooser_may_select(tmp_path, change):
    # A pull request selects among in_shards files; every one is in a full
    # run's list and the list holds nothing else. Both read the working
    # tree, so an uncommitted new or deleted test file changes both alike.
    if change == "checkout":
        root = ROOT
    else:
        root = tmp_path
        commit_tree(root, ["tests/core/test_a.py", "tests/core/test_b.py", "tests/api/test_c.py",
                           "tests/scripts/test_policy.py", "tests/test_top.py", "tests/test_buyer_docs.py"])
        if change == "untracked":
            (root / "tests/core/test_new.py").write_text("def test_new():\n    pass\n")
        else:
            (root / "tests/core/test_b.py").unlink()
    assert gate.inventory(root) == chooser_files(root)
    if change == "untracked":
        assert "tests/core/test_new.py" in gate.inventory(root)
    elif change == "deleted":
        assert "tests/core/test_b.py" not in gate.inventory(root)


def commit_tree(root, files):
    # Every target directory exists in a real checkout; a missing one stays
    # listed as a path (pytest fails on it), so give each a non-test file.
    for name in [*files, *(f"{target}/helper.py" for target in gate.FULL_TARGETS)]:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("def test_it():\n    pass\n")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "--no-gpg-sign", "-m", "tree"]):
        subprocess.run(["git", *args], cwd=root, env=env, check=True)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, text=True, capture_output=True,
                          check=True).stdout.strip()


TREE = ["tests/core/test_a.py", "tests/core/helper.py", "tests/core/test_docs_content.py",
        "tests/core/test_container_runtime.py", "tests/scripts/test_policy.py", "tests/api/sub/test_b.py",
        "tests/test_top.py", "tests/test_buyer_docs.py", "tests/test_scan_blocking_db.py", "tests/other/test_x.py"]


def test_checkout_inventory_applies_the_rules_at_the_tested_commit(tmp_path):
    head = commit_tree(tmp_path, TREE)
    assert gate.checkout_inventory(head, tmp_path) == ["tests/api/sub/test_b.py", "tests/core/test_a.py",
                                                       "tests/test_top.py"]
    with pytest.raises(ValueError, match="not the tested commit"):
        gate.checkout_inventory("0" * 40, tmp_path)
    (tmp_path / "tests/core/test_new.py").write_text("def test_new():\n    pass\n")
    with pytest.raises(ValueError, match="untracked"):
        gate.checkout_inventory(head, tmp_path)


def test_a_checkout_that_is_not_a_repository_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    with pytest.raises(ValueError, match="own checkout"):
        gate.checkout_inventory("head", tmp_path)


@pytest.mark.skipif(os.name == "nt", reason="directory symlinks need privileges on Windows")
def test_a_directory_symlink_under_a_target_fails_the_list(tmp_path):
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere/test_far.py").write_text("def test_far():\n    pass\n")
    (tmp_path / "tests/core").mkdir(parents=True)
    (tmp_path / "tests/core/linked").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    with pytest.raises(ValueError, match="directory symlink"):
        gate.inventory(tmp_path)


def test_an_unreadable_directory_fails_the_list(tmp_path, monkeypatch):
    (tmp_path / "tests/core/locked").mkdir(parents=True)
    scandir = os.scandir

    def refuse(path="."):
        if Path(path).name == "locked":
            raise PermissionError(13, "Permission denied", str(path))
        return scandir(path)

    monkeypatch.setattr(os, "scandir", refuse)
    with pytest.raises(ValueError, match="cannot list .*locked"):
        gate.inventory(tmp_path)


def write_receipts(directory, receipts):
    for receipt in receipts:
        path = directory / f"backend-shard-{receipt['shard']}" / "backend-results" / "receipt.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(receipt))


def run_main(monkeypatch, root, *args, **env):
    monkeypatch.setattr(gate, "ROOT", root)
    monkeypatch.setattr(sys, "argv", ["backend_gate.py", *args])
    for name in ("BACKEND_SHARDS", "BACKEND_SELECTION", "GITHUB_OUTPUT"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    gate.main()


@pytest.mark.parametrize("files_only", [True, False])
def test_the_gate_command_proves_the_checkouts_files(tmp_path, monkeypatch, files_only):
    # The command itself, as backend-map and the gate jobs run it: from its
    # own checkout of the tested commit, against receipts on disk.
    root = tmp_path / "checkout"
    root.mkdir()
    names = [f"tests/core/test_{i}.py" for i in range(9)]
    head = commit_tree(root, names)
    files = {i: [name] for i, name in enumerate(names[:8], 1)}
    files[8].append(names[8])
    args = ["--head", head, *(["--files-only"] if files_only else [])]
    env = {} if files_only else {"BACKEND_NEEDS": json.dumps({name: {"result": "success"} for name in JOBS})}
    for label in ("good", "short"):
        receipts = receipts_for(files, "all")
        for receipt in receipts:
            receipt["head"] = head
        write_receipts(tmp_path / label, receipts)
        if label == "good":
            run_main(monkeypatch, root, "--receipts", str(tmp_path / label), *args, **env)
            # Now every shard agrees on a universe that leaves test_8.py out.
            files[8] = files[8][:1]
        else:
            with pytest.raises(ValueError, match="test_8.py"):
                run_main(monkeypatch, root, "--receipts", str(tmp_path / label), *args, **env)


def test_backend_map_checks_the_inventory_before_it_merges():
    jobs = yaml.load((ROOT / ".github/workflows/ci-backend.yml").read_text(), Loader=yaml.BaseLoader)["jobs"]
    merge = next(s for s in jobs["backend-map"]["steps"] if s.get("name") == "Merge the backend test map")
    run = merge["run"]
    check = 'python scripts/ci/backend_gate.py --files-only --receipts shards --head "$HEAD_SHA"'
    assert run.index("--destination shards ") < run.index(check) < run.index("backend_test_map.py merge")
    assert merge["env"]["HEAD_SHA"] == "${{ github.sha }}"

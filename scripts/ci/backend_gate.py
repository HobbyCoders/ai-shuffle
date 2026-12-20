"""Require complete successful backend coverage of what the run had to test.

A push to main, the daily run and a manual run test everything: every one of
the eight shards, each receipt saying the selection was ``all``. A pull request
tests the files ``scripts/ci/backend_test_map.py ci-select`` chose for it, in
the shards it chose (none when no test in the shards can reach the change);
main runs everything after the merge. Either way every chosen shard must leave
one consistent receipt, and every other backend job must succeed.

    BACKEND_NEEDS=... BACKEND_SHARDS='[1, 2]' BACKEND_SELECTION=files-... \
        python scripts/ci/backend_gate.py --head SHA [--event NAME]

Without BACKEND_SHARDS and BACKEND_SELECTION the run must have tested everything.

The gate never takes the shards' word for what "everything" is. For a full
run it lists the test files itself, from its own checkout, which must be the
tested commit with an unmodified tests/ tree, using the shard step's own rules
(FULL_TARGETS, IGNORED and DESELECTED below; tests/scripts/test_backend_gate.py
fails if ci-backend.yml's step says otherwise), and the receipts' files must be
exactly that list, each once. For a pull request's selection it recomputes the
chooser's ``files-`` digest over the receipts' files. backend-map, which does not
wait for this gate, runs the same full-run check (``--files-only``) before it
publishes a map.

Prints ``full=true`` when the run tested everything (the only run whose pass
can be recorded for later runs to skip backend on), else ``full=false``.
"""
import argparse
from fnmatch import fnmatch
import hashlib
import json
import os
from pathlib import Path
import subprocess


SHARD_COUNT = 8
# xdist workers per shard (ci-backend.yml's -n): one per vCPU of ubuntu-24.04.
SHARD_WORKERS = 4
FULL = list(range(1, SHARD_COUNT + 1))
REQUIRED_JOBS = frozenset({"backend-select", "backend-shard", "backend-contracts", "backend-security",
                           "backend-postgres"})
ROOT = Path(__file__).resolve().parents[2]
# What a full run's shard step passes pytest (.github/workflows/ci-backend.yml,
# "Run fast test subset"): these directories, then tests/test_*.py as the
# shell expands it, with these --ignore and whole-file --deselect options.
FULL_TARGETS = ("tests/api", "tests/core", "tests/db", "tests/middleware", "tests/contract",
                "tests/performance", "tests/mcp", "tests/services", "tests/unit")
TOP_LEVEL_TARGETS = "tests/test_*.py"
IGNORED = ("tests/scripts", "tests/core/test_docs_content.py", "tests/core/test_container_runtime.py",
           "tests/core/test_container_image_contract.py")
DESELECTED = ("tests/test_buyer_docs.py", "tests/test_scan_blocking_db.py")
# pytest's own defaults for python_files and norecursedirs; pytest.ini sets
# neither norecursedirs nor any other collection rule, and
# tests/scripts/test_backend_shards.py fails if that changes.
PYTHON_FILES = "test_*.py"
NORECURSE = ("*.egg", ".*", "_darcs", "build", "CVS", "dist", "node_modules", "venv", "{arch}", "__pycache__")


def digest(items):
    return hashlib.sha256(json.dumps(items, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


def selection_digest(files):
    """The selection scripts/ci/backend_test_map.py ci-select names for these test files."""
    return "files-" + hashlib.sha256("\n".join(sorted(files)).encode("utf-8")).hexdigest()[:16]


def test_files(targets, ignored=(), deselected=()):
    """The test files pytest collects for ``targets`` (absolute paths), in order.

    As pytest does: a directory contributes every ``test_*.py`` below it,
    skipping the default ``norecursedirs``; a file given by name is collected
    whatever its name. ``--ignore`` drops a file or prunes a directory met
    while walking whose path equals an ignored path, but never a target or a
    directory above one. ``deselected`` files are left out whole. A directory
    that cannot be read, a directory symlink (pytest would follow it) or a
    test file that is not a regular file raises ValueError: the list is never
    shorter than what pytest would collect.
    """
    targets = [Path(target) for target in targets]
    ignored = {Path(path) for path in ignored}
    deselected = {Path(path) for path in deselected}
    above = {parent for target in targets for parent in target.parents}

    def unreadable(error):
        raise ValueError(f"cannot list {error.filename}: {error.strerror}")

    found = []
    for target in targets:
        if not target.is_dir():
            # A missing file stays in: pytest then fails on it, never skips it.
            found.append(target)
            continue
        for directory, subdirectories, names in os.walk(target, onerror=unreadable):
            here = Path(directory)
            kept = sorted(
                name for name in subdirectories
                if here / name in targets or here / name in above
                or (here / name not in ignored and not any(fnmatch(name, pattern) for pattern in NORECURSE)))
            for name in kept:
                if (here / name).is_symlink():
                    raise ValueError(f"{here / name} is a directory symlink; backend shards do not follow one")
            subdirectories[:] = kept
            for name in sorted(names):
                if fnmatch(name, PYTHON_FILES) and (here / name not in ignored or here / name in targets):
                    if (here / name).is_symlink() or not (here / name).is_file():
                        raise ValueError(f"{here / name} is not a regular test file")
                    found.append(here / name)
    return [path for path in dict.fromkeys(found) if path not in deselected]


def relative_names(files, root):
    """Sorted rootdir-relative POSIX names; a file outside ``root`` raises ValueError."""
    names = []
    for file in files:
        try:
            names.append(Path(file).relative_to(root).as_posix())
        except ValueError:
            raise ValueError(f"{file} is outside the rootdir") from None
    return sorted(names)


def inventory(root=None):
    """Every test file a full run's shards must run, from the tree at ``root`` (this checkout)."""
    root = Path(ROOT if root is None else root)
    targets = [root / target for target in FULL_TARGETS] + sorted(root.glob(TOP_LEVEL_TARGETS))
    return relative_names(test_files(targets, [root / path for path in IGNORED],
                                     [root / path for path in DESELECTED]), root)


def checkout_inventory(head, root=None):
    """``inventory`` of this checkout, which must be ``head`` with tests/ exactly as committed."""
    root = Path(ROOT if root is None else root)
    def git(*args):
        return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout
    try:
        actual, changed = git("rev-parse", "HEAD").strip(), git("status", "--porcelain", "--", "tests")
    except (OSError, subprocess.CalledProcessError) as error:
        raise ValueError(f"cannot read the gate's own checkout: {error}") from None
    if actual != head:
        raise ValueError(f"the gate's checkout is {actual}, not the tested commit {head}")
    if changed:
        raise ValueError("the gate's checkout has changed or untracked files under tests/")
    return inventory(root)


def check_gate(needs, receipts, head, shards=None, event="push", selection="all", expected=None):
    """Raise ValueError unless the run's backend coverage is complete. Return True for a full run.

    ``shards`` and ``selection`` are what the select job chose; None and
    ``all`` mean a full run. Every receipt must name that same selection.
    ``expected`` is a full run's file list (``checkout_inventory``); a full run
    without one fails.
    """
    shards = FULL if shards is None else shards
    if not isinstance(shards, list) or shards != list(range(1, len(shards) + 1)) or len(shards) > SHARD_COUNT:
        raise ValueError("the chosen backend shards are not 1..n")
    fits = {"all": shards == FULL, "none": shards == []}.get(
        selection, isinstance(selection, str) and selection.startswith("files-") and bool(shards))
    if not fits:
        raise ValueError(f"backend selection {selection!r} does not fit shards {shards}")
    full = selection == "all"
    if event != "pull_request" and not full:
        raise ValueError("only a pull request may run part of the backend suite")
    if set(needs) != REQUIRED_JOBS:
        raise ValueError("required backend job missing or unexpected")
    others = REQUIRED_JOBS - {"backend-shard"}
    if any(needs[job].get("result") != "success" for job in others):
        raise ValueError("required backend job failed, cancelled, missing or skipped")
    if not shards:
        # No test in the shards can reach the change: the shard job is skipped and leaves nothing.
        if needs["backend-shard"].get("result") != "skipped" or receipts:
            raise ValueError("no backend shard was chosen, yet one ran or left a receipt")
        return False
    if needs["backend-shard"].get("result") != "success":
        raise ValueError("required backend job failed, cancelled, missing or skipped")
    if full and expected is None:
        raise ValueError("a full run needs the tested commit's test file list")
    check_receipts(receipts, head, shards, selection, expected)
    return full


def check_receipts(receipts, head, shards, selection, expected):
    """Raise ValueError unless the receipts prove ``shards`` ran ``selection`` completely.

    A full run's files must equal ``expected``; a selection's files must give
    its own digest. ``expected=None`` on a full run checks only that the
    receipts agree with each other: the duration refresh's scheduling hint,
    never the gate.
    """
    if len(receipts) != len(shards) or {r.get("shard") for r in receipts} != set(shards):
        raise ValueError("missing/duplicate shard receipt")
    # Each shard collected only its own test files (scripts/ci/backend_shards.py).
    # Together they must be the run's complete file list, each file once, and
    # every shard must have collected all of its files.
    files = [file for r in receipts for file in (r.get("files") if isinstance(r.get("files"), list) else [None])]
    if (any(r["head"] != head or type(r.get("count")) is not int or r["count"] < 0
            or r["workers"] != SHARD_WORKERS for r in receipts)
            or any(r.get("shards") != len(shards) or r.get("selection") != selection for r in receipts)
            or len({r["universe"] for r in receipts}) != 1
            or len({r["partition"] for r in receipts}) != 1
            or len({r["total"] for r in receipts}) != 1
            or any(not r["files"] or r["files"] != sorted(r["files"]) or r["modules"] != digest(r["files"])
                   for r in receipts)
            or not all(isinstance(file, str) for file in files) or len(set(files)) != len(files)
            or len(files) != receipts[0]["total"] or digest(sorted(files)) != receipts[0]["universe"]
            or sum(r["count"] for r in receipts) <= 0):
        raise ValueError("inconsistent partition receipts")
    if selection == "all":
        if expected is not None and sorted(files) != sorted(expected):
            missing, extra = sorted(set(expected) - set(files)), sorted(set(files) - set(expected))
            raise ValueError(f"the shards did not run the tested commit's test files: missing {missing[:5]}, "
                             f"unexpected {extra[:5]}")
    elif selection_digest(files) != selection:
        raise ValueError("the shards' files are not the files this pull request's selection chose")
    # A shard whose tests failed counts only when exactly those tests passed
    # their one rerun (scripts/ci/backend_shard_run.py marks the receipt).
    # A crashed worker counts only when each crash named the test it was
    # running and that test is one of the failed tests that passed the rerun.
    for r in receipts:
        failed, passed = r.get("failed", []), r.get("rerun_passed", [])
        if not isinstance(failed, list) or not isinstance(passed, list) or sorted(failed) != sorted(passed):
            raise ValueError(f"backend shard {r['shard']} has failed tests without a passing rerun")
        crashed, crashes = r.get("crashed", []), r.get("worker_crashes", 0)
        if (not isinstance(crashed, list) or not all(isinstance(test, str) for test in crashed)
                or type(crashes) is not int or crashes != len(crashed) or len(set(crashed)) != len(crashed)
                or not set(crashed) <= set(failed)):
            raise ValueError(f"backend shard {r['shard']} has a worker crash without a named test that passed its rerun")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--head", required=True)
    parser.add_argument("--receipts", default="shard-results")
    parser.add_argument("--event", default=os.environ.get("GITHUB_EVENT_NAME", ""))
    parser.add_argument("--files-only", action="store_true",
                        help="Check only that a full run's receipts ran every test file (backend-map)")
    args = parser.parse_args()
    receipts = [json.loads(p.read_text()) for p in Path(args.receipts).glob("**/receipt.json")]
    if args.files_only:
        check_receipts(receipts, args.head, FULL, "all", checkout_inventory(args.head))
        print(f"Backend shards ran every test file of {args.head}")
        return
    shards = json.loads(os.environ.get("BACKEND_SHARDS") or "null")
    # Unset means a full run; set but empty (the choice could not be read) fits no shards.
    selection = os.environ.get("BACKEND_SELECTION", "all")
    expected = checkout_inventory(args.head) if selection == "all" else None
    full = check_gate(json.loads(os.environ["BACKEND_NEEDS"]), receipts, args.head, shards, args.event,
                      selection, expected)
    print("Backend tests: all required coverage succeeded"
          + ("" if full else " (the tests this pull request can reach; main runs every test)"))
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(f"full={'true' if full else 'false'}\n")


if __name__ == "__main__":
    main()

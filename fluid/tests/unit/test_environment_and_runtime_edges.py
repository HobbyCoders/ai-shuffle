"""Environment/runtime-fact gathering edges: git state rendering without a
real repository, degraded subprocesses and receipt failures."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from fluid.context import environment as env
from fluid.context import runtime_facts as runtime


def _fake_git(monkeypatch, answers: dict[tuple[str, ...], str | None]) -> None:
    monkeypatch.setattr(env, "_run_git", lambda cwd, *args: answers.get(args))


_TREE = ("rev-parse", "--is-inside-work-tree")
_STATUS = ("status", "--porcelain=2", "--branch")
_LOG = ("log", "--oneline", "-5")


def test_git_context_upstream_ahead_behind_and_counts(monkeypatch) -> None:
    _fake_git(monkeypatch, {
        _TREE: "true",
        _STATUS: "\n".join([
            "# branch.oid abc",
            "# branch.head main",
            "# branch.upstream origin/main",
            "# branch.ab +2 -1",
            "1 M. N... 100644 100644 100644 a b f1",
            "1 .M N... 100644 100644 100644 a b f2",
            "2 R. N... 100644 100644 100644 a b R100 new\told",
            "u UU N... 100644 100644 100644 100644 a b c f3",
            "? f4",
        ]),
        _LOG: "abc first",
    })
    ctx = env.git_context("/repo")
    assert "Current branch: main → origin/main (ahead 2, behind 1)" in ctx
    assert "Working tree: 2 staged, 1 modified, 1 untracked, 1 conflicted" in ctx
    assert ctx.endswith("Recent commits:\nabc first")


def test_git_context_in_sync_upstream_has_no_ahead_behind(monkeypatch) -> None:
    _fake_git(monkeypatch, {
        _TREE: "true",
        _STATUS: "# branch.head dev\n# branch.upstream origin/dev\n# branch.ab +0 -0",
    })
    ctx = env.git_context("/repo")
    assert "Current branch: dev → origin/dev\n" in ctx + "\n"
    assert "ahead" not in ctx and "Working tree: clean" in ctx


def test_git_context_detached_and_fallback_branch(monkeypatch) -> None:
    _fake_git(monkeypatch, {_TREE: "true", _STATUS: "# branch.head (detached)"})
    assert "Current branch: (detached HEAD)" in env.git_context("/repo")

    # Status failed entirely: the branch comes from rev-parse, no tree line.
    _fake_git(monkeypatch, {_TREE: "true", ("rev-parse", "--abbrev-ref", "HEAD"): "topic"})
    assert env.git_context("/repo") == "Current branch: topic"

    # Nothing gatherable at all inside a work tree → no section.
    _fake_git(monkeypatch, {_TREE: "true"})
    assert env.git_context("/repo") is None


def test_run_git_degrades_on_missing_binary_timeout_and_failure(monkeypatch, tmp_path) -> None:
    def missing(*_a, **_k):
        raise FileNotFoundError("git")

    monkeypatch.setattr(env.subprocess, "run", missing)
    assert env._run_git(str(tmp_path), "status") is None

    def slow(*_a, **_k):
        raise subprocess.TimeoutExpired("git", 3)

    monkeypatch.setattr(env.subprocess, "run", slow)
    assert env._run_git(str(tmp_path), "status") is None

    monkeypatch.setattr(
        env.subprocess, "run",
        lambda *_a, **_k: subprocess.CompletedProcess([], 128, stdout="", stderr="no"),
    )
    assert env._run_git(str(tmp_path), "status") is None
    assert env.is_git_work_tree(str(tmp_path)) is False


def test_os_version_darwin_and_failure(monkeypatch) -> None:
    monkeypatch.setattr(env.sys, "platform", "darwin")
    monkeypatch.setattr(env._platform, "mac_ver", lambda: ("14.5", ("", "", ""), "arm64"))
    assert env._os_version() == "macOS 14.5"

    def broken():
        raise OSError("no uname")

    monkeypatch.setattr(env._platform, "mac_ver", broken)
    monkeypatch.setattr(env._platform, "system", lambda: "Darwin")
    assert env._os_version() == "Darwin"


def test_project_facts_tolerates_bad_package_json_and_reads_makefile(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text("[1, 2]")  # valid JSON, not an object
    (tmp_path / "yarn.lock").write_text("")
    (tmp_path / "Makefile").write_text("test:\n\techo\nlint :\n\techo\n")
    (tmp_path / "uv.lock").write_text("")
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "run_tests.sh").write_text("#!/bin/sh\n")
    facts = env.project_facts(str(tmp_path))
    assert "Project manifests: package.json, Makefile (uv/yarn)" in facts
    assert "scripts/run_tests.sh; uv run pytest; make test; make lint" in facts


@pytest.mark.parametrize("package_json", [
    '{"scripts": true}',
    '{"scripts": ["test", "lint"]}',
    '{"scripts": 5}',
    '{"scripts": "test lint"}',
    '{"scripts": {"test": 5, "lint": null, "build": {"nested": [1]}}}',
    '[1, 2]',
    '"just a string"',
    'null',
    "[" * 200_000,  # under the size cap, deep enough to exhaust the decoder's recursion
    '{not json',
])
def test_malformed_package_json_never_raises_out_of_the_environment_probe(
    tmp_path: Path, package_json: str,
) -> None:
    """#1763: one malformed manifest dropped the whole compiled prompt."""
    (tmp_path / "package.json").write_text(package_json)
    (tmp_path / "Makefile").write_text("test:\n\techo\n")
    facts = env.project_facts(str(tmp_path))
    # The rest of the probe still reports what it could read.
    assert "Project manifests: package.json, Makefile" in facts
    assert "make test" in facts
    # Only a scripts object names npm scripts; a list or string is not one.
    if '"scripts": {' not in package_json:
        assert "npm run" not in facts
    block = env.environment_block(str(tmp_path), include_volatile=False)
    assert "Project manifests: package.json" in block


def test_read_small_skips_oversize_and_unreadable(tmp_path: Path, monkeypatch) -> None:
    big = tmp_path / "big"
    big.write_bytes(b"x" * (env._MAX_FACT_FILE_BYTES + 1))
    assert env._read_small(big) == ""

    target = tmp_path / "t"
    target.write_text("ok")

    def denied(self, *a, **k):
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "read_text", denied)
    assert env._read_small(target) == ""


# ─── runtime facts ───────────────────────────────────────────────────────────


def test_receipt_path_degrades_when_git_is_unavailable(tmp_path, monkeypatch) -> None:
    def missing(*_a, **_k):
        raise FileNotFoundError("git")

    monkeypatch.setattr(runtime.subprocess, "run", missing)
    assert runtime._receipt_path(tmp_path) is None
    runtime.record_provisioning(str(tmp_path), {"linked": [1]})  # never raises
    assert runtime._provisioning_fact(tmp_path) is None


def test_record_provisioning_cleans_temp_file_when_replace_fails(tmp_path, monkeypatch) -> None:
    receipt = tmp_path / "receipt.json"
    monkeypatch.setattr(runtime, "_receipt_path", lambda root: receipt)

    def fail_replace(src, dst):
        raise OSError("read-only")

    monkeypatch.setattr(runtime.os, "replace", fail_replace)
    runtime.record_provisioning(str(tmp_path), {"linked": ["a", "b"]})
    assert not receipt.exists()
    assert list(tmp_path.glob(".fluid-runtime-*.tmp")) == []


@pytest.mark.parametrize("payload", [
    {"version": 2, "counts": {k: 0 for k in runtime._KEYS}},
    {"version": 1, "counts": {**{k: 0 for k in runtime._KEYS}, "linked": 10_001}},
    {"version": 1, "counts": {**{k: 0 for k in runtime._KEYS}, "linked": True}},
    {"version": 1},
    ["not", "an", "object"],
])
def test_provisioning_fact_rejects_malformed_receipts(tmp_path, monkeypatch, payload) -> None:
    receipt = tmp_path / "receipt.json"
    receipt.write_text(json.dumps(payload))
    monkeypatch.setattr(runtime, "_receipt_path", lambda root: receipt)
    assert runtime._provisioning_fact(tmp_path) is None


def test_runtime_facts_node_modules_states_and_frontend_assets(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(runtime, "_provisioning_fact", lambda root: None)
    for i in range(10):
        pkg = tmp_path / f"pkg{i}"
        pkg.mkdir()
        (pkg / "package.json").write_text("{}")
    (tmp_path / "pkg0" / "node_modules").mkdir()
    (tmp_path / "pkg1" / "node_modules" / "left-pad").mkdir(parents=True)
    (tmp_path / "app").mkdir()
    (tmp_path / "frontend").mkdir()
    (tmp_path / "frontend" / "package.json").write_text("{}")
    note = runtime.runtime_facts(str(tmp_path))
    assert 'Node dependencies "pkg0": EMPTY' in note
    assert 'Node dependencies "pkg1": present (not validated)' in note
    assert "Additional package directories omitted" in note
    assert "Built frontend app/static: MISSING" in note

    (tmp_path / "app" / "static").mkdir()
    assert "INCOMPLETE; index.html missing" in runtime.runtime_facts(str(tmp_path))
    (tmp_path / "app" / "static" / "index.html").write_text("<html>")
    assert "present (build identity unverified)" in runtime.runtime_facts(str(tmp_path))


def test_runtime_facts_survives_find_spec_errors_and_unlistable_root(tmp_path, monkeypatch) -> None:
    def bad_spec(name):
        raise ValueError("broken meta path")

    monkeypatch.setattr(runtime.importlib.util, "find_spec", bad_spec)
    monkeypatch.setattr(runtime, "_provisioning_fact", lambda root: None)
    missing = tmp_path / "nope"
    note = runtime.runtime_facts(str(missing))
    assert "pytest in worker Python: not found" in note
    assert "Dependency presence could not be inspected." in note

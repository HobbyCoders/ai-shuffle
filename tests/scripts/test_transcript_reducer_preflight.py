"""scripts/ci/transcript_reducer_preflight.py: stale reducer artifacts fail before CI setup.

Each case runs the real command against a small self-consistent bundle,
manifest and canonical source in a temporary folder laid out as the
repository is. The real tree is checked by the workflow steps themselves, so
a stale checked-in reducer never also fails this policy suite.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REBUILD = "cd frontend && npm run transcript:build"
SOURCE = "app/core/harness_reminders.py"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def bundle(tmp_path: Path) -> Path:
    """A bundle whose manifest matches its reducer and its one LF source."""
    directory = tmp_path / "app/core/transcript_views"
    directory.mkdir(parents=True)
    reducer = b"module.exports = {};\n"
    source = b"VALUE = 1\nOTHER = 2\n"
    (directory / "reducer.cjs").write_bytes(reducer)
    (tmp_path / SOURCE).write_bytes(source)
    (directory / "manifest.json").write_text(json.dumps({
        "version": 1, "fingerprint": "fixture", "bundle_sha256": sha256(reducer),
        "minimum_node_major": 22, "canonical_sources": {SOURCE: sha256(source)},
    }), encoding="utf-8")
    return directory


def preflight(directory: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "scripts.ci.transcript_reducer_preflight", "--directory", str(directory)],
        check=False, cwd=ROOT, capture_output=True, text=True, timeout=60)


def test_matching_artifacts_pass(tmp_path):
    result = preflight(bundle(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert REBUILD not in result.stdout + result.stderr


def test_crlf_checkout_of_the_same_sources_passes(tmp_path):
    directory = bundle(tmp_path)
    source = tmp_path / SOURCE
    source.write_bytes(source.read_bytes().replace(b"\n", b"\r\n"))
    result = preflight(directory)
    assert result.returncode == 0, result.stdout + result.stderr


def test_changed_source_without_rebuild_fails_with_the_rebuild_command(tmp_path):
    directory = bundle(tmp_path)
    source = tmp_path / SOURCE
    source.write_bytes(source.read_bytes() + b"# edited\n")
    result = preflight(directory)
    assert result.returncode != 0
    assert "preprocessor_changed" in result.stdout
    assert REBUILD in result.stdout


def test_changed_bundle_fails_with_the_rebuild_command(tmp_path):
    directory = bundle(tmp_path)
    (directory / "reducer.cjs").write_text("changed", encoding="utf-8")
    result = preflight(directory)
    assert result.returncode != 0
    assert "bundle_changed" in result.stdout
    assert REBUILD in result.stdout

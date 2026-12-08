"""scripts/ci/transcript_reducer_preflight.py: stale reducer artifacts fail before CI setup.

Each case runs the real command against a temporary copy of the checked-in
bundle, manifest and canonical sources, laid out as the repository is.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BUNDLE = ROOT / "app/core/transcript_views"
REBUILD = "cd frontend && npm run transcript:build"


def copy_bundle(tmp_path: Path) -> Path:
    directory = tmp_path / "app/core/transcript_views"
    directory.mkdir(parents=True)
    for name in ("reducer.cjs", "manifest.json"):
        shutil.copyfile(BUNDLE / name, directory / name)
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    for relative in manifest["canonical_sources"]:
        destination = tmp_path / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes((ROOT / relative).read_bytes())
    return directory


def preflight(directory: Path | None = None) -> subprocess.CompletedProcess[str]:
    where = [] if directory is None else ["--directory", str(directory)]
    return subprocess.run(
        [sys.executable, "-m", "scripts.ci.transcript_reducer_preflight", *where],
        check=False, cwd=ROOT, capture_output=True, text=True, timeout=60)


def test_matching_artifacts_pass(tmp_path):
    result = preflight(copy_bundle(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert REBUILD not in result.stdout + result.stderr


def test_crlf_checkout_of_the_same_sources_passes(tmp_path):
    directory = copy_bundle(tmp_path)
    source = tmp_path / "app/core/harness_reminders.py"
    text = source.read_bytes().replace(b"\r\n", b"\n")
    source.write_bytes(text.replace(b"\n", b"\r\n"))
    result = preflight(directory)
    assert result.returncode == 0, result.stdout + result.stderr


def test_changed_source_without_rebuild_fails_with_the_rebuild_command(tmp_path):
    directory = copy_bundle(tmp_path)
    source = tmp_path / "app/core/harness_reminders.py"
    source.write_text(source.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    result = preflight(directory)
    assert result.returncode != 0
    assert "preprocessor_changed" in result.stdout
    assert REBUILD in result.stdout


def test_changed_bundle_fails_with_the_rebuild_command(tmp_path):
    directory = copy_bundle(tmp_path)
    (directory / "reducer.cjs").write_text("changed", encoding="utf-8")
    result = preflight(directory)
    assert result.returncode != 0
    assert "bundle_changed" in result.stdout
    assert REBUILD in result.stdout


def test_checked_in_artifacts_pass():
    result = preflight()
    assert result.returncode == 0, result.stdout + result.stderr

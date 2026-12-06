"""Offline tests for the bench's trace parsers, report metrics and task grading."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.harness_h2h import tasks as T


def test_workspace_guard_refuses_real_folders(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    out = tmp_path / "out"
    for bad in (T.REPO_ROOT, T.REPO_ROOT / "scripts", Path("/"), Path.home(), repo, tmp_path, out / "ws"):
        with pytest.raises(T.UnsafeWorkspace):
            T.check_workspace(bad, (repo, out))
    T.check_workspace(tmp_path / "ws", (repo, out))
    # A non-empty folder the bench did not create is never emptied.
    record = out / T.OWNER_RECORD
    stranger = tmp_path / "stranger"
    stranger.mkdir()
    (stranger / "keep.txt").write_text("mine")
    with pytest.raises(T.UnsafeWorkspace):
        T.clear_dir(stranger, owner_record=record)
    assert (stranger / "keep.txt").exists()
    ws = tmp_path / "ws"
    T.clear_dir(ws, owner_record=record)
    (ws / "junk").write_text("x")
    # An agent wiping every untracked file (git clean -fdx) leaves the proof intact.
    T.clear_dir(ws, owner_record=record)
    assert list(ws.iterdir()) == []
    assert json.loads(record.read_text())["workspaces"] == [str(ws.resolve())]
    with pytest.raises(T.UnsafeWorkspace):  # the record may not sit in the workspace
        T.clear_dir(ws, owner_record=ws / "own.json")

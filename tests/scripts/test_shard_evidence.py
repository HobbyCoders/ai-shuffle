"""Shard evidence selection pairs a shard's artifacts from one attempt."""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("shard_evidence", ROOT / "scripts/ci/shard_evidence.py")
se = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(se)


def artifacts(root: Path, prefix: str, attempts: dict[int, list[int]]) -> Path:
    for shard, numbers in attempts.items():
        for attempt in numbers:
            (root / f"{prefix}-{shard}-a{attempt}").mkdir(parents=True)
    return root


def test_older_records_are_refused_beside_a_newer_receipt(tmp_path):
    # Attempt 1 lost a worker (partial records); attempt 2 passed cleanly but
    # its records upload failed, so shard 2's newest records are attempt 1's.
    shards = artifacts(tmp_path / "shard-attempts", "backend-shard", {1: [1, 2], 2: [1, 2]})
    hits = artifacts(tmp_path / "hit-attempts", "backend-map-hits", {1: [1, 2], 2: [1]})
    recorded = tmp_path / "shard-attempts.json"
    se.select_evidence(shards, tmp_path / "shards", "backend-shard", 2, attempts_out=recorded)
    with pytest.raises(ValueError, match="differ"):
        se.select_evidence(hits, tmp_path / "hits", "backend-map-hits", 2, require_attempts=recorded)


def test_records_from_the_receipts_attempts_are_accepted(tmp_path):
    shards = artifacts(tmp_path / "shard-attempts", "backend-shard", {1: [1], 2: [1, 2]})
    hits = artifacts(tmp_path / "hit-attempts", "backend-map-hits", {1: [1], 2: [1, 2]})
    recorded = tmp_path / "shard-attempts.json"
    se.select_evidence(shards, tmp_path / "shards", "backend-shard", 2, attempts_out=recorded)
    se.select_evidence(hits, tmp_path / "hits", "backend-map-hits", 2, require_attempts=recorded)
    assert sorted(path.name for path in (tmp_path / "hits").iterdir()) == ["backend-map-hits-1", "backend-map-hits-2"]

"""Portable audit skill discovery and offline accounting regression controls."""
from copy import deepcopy
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / ".fluid/skills/session-harness-audit"
# Maintainer skills are per-checkout and intentionally absent from the public
# repository. Keep these optional regressions runnable where the skill exists;
# generic discovery/loading coverage lives in core/test_repo_skills.py.
if not (SKILL / "scripts/metrics.py").is_file():
    pytest.skip("optional maintainer audit skill is not installed", allow_module_level=True)

spec = importlib.util.spec_from_file_location("audit_metrics", SKILL / "scripts/metrics.py")
metrics = importlib.util.module_from_spec(spec)
spec.loader.exec_module(metrics)


def call(identifier="c1", **kw):
    row = dict(call_id=identifier, provider="synthetic", model="model", engine="native",
               input_semantics="exclusive", input_tokens=100, cache_read_tokens=200,
               cache_creation_tokens=0, output_tokens=25, context_limit_tokens=1000)
    return {**row, **kw}


def snapshot(*calls, **kw):
    return {"schema_version": 1, "sessions": [dict(key="s1", cohort="primary",
                                                      calls=list(calls), **kw)]}


def primary(data):
    return metrics.analyze(data)["cohorts"]["primary"]


def test_cli_does_not_overwrite_inputs_or_evidence(tmp_path, capsys):
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(snapshot(call())), encoding="utf-8")
    original = path.read_bytes()
    with pytest.raises(SystemExit):
        metrics.main([str(path), "--output", str(path)])
    assert path.read_bytes() == original
    output = tmp_path / "metrics.json"
    assert metrics.main([str(path), "--baseline", str(path), "--output", str(output)]) == 0
    document = json.loads(output.read_text())
    assert document["comparison"]["matched_groups"][0]["cache_fraction_delta"] == 0
    with pytest.raises(SystemExit):
        metrics.main([str(path), "--output", str(output)])
    assert document == json.loads(output.read_text())


def test_no_arbitrary_source_metadata_echoed_or_input_mutated():
    data = snapshot(call())
    data["private_user_text"] = "PRIVATE_SENTINEL"
    data["sessions"][0]["calls"][0]["prompt"] = "PRIVATE_SENTINEL"
    before = deepcopy(data)
    result = metrics.analyze(data)
    assert "PRIVATE_SENTINEL" not in json.dumps(result)
    assert data == before

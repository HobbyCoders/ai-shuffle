"""Keep hosted main's proof in parity with every local full-suite stage."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("main_suite", ROOT / "scripts/ci/main_suite.py")
suite = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(suite)
import local_ci


def workflow(name="ci.yml"):
    return yaml.load((ROOT / ".github/workflows" / name).read_text(), Loader=yaml.BaseLoader)


def test_every_local_full_stage_has_an_explicit_hosted_mapping():
    assert set(suite.PARITY) == {stage.name for stage in local_ci.SUITES}
    assert {stage for stage, job in suite.PARITY.items() if job is None} == {"android-app"}
    assert set(suite.PARITY.values()) - {None} <= set(suite.REQUIRED)
    # The SDK stage was explicitly not covered in the owner Linux attest. It
    # remains the separate unsigned Android workflow, never claimed as a pass.
    assert local_ci.android_unavailable.__name__ == "android_unavailable"


def test_main_suite_has_no_test_secrets_or_paid_runners():
    for name in ["ci.yml", "ci-artifact-policy.yml"]:
        config = workflow(name)
        assert "secrets" not in (ROOT / ".github/workflows" / name).read_text()
        for name, job in config["jobs"].items():
            assert "environment" not in job
            if name == suite.LOOKUP:
                assert job["continue-on-error"] == "true"
            else:
                assert "continue-on-error" not in job
            if "uses" not in job:
                assert job["runs-on"] == "ubuntu-24.04"


def main_gate():
    spec = importlib.util.spec_from_file_location("main_gate", ROOT / "scripts/ci/main_gate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_gate_alone_may_cancel_the_run_and_checks_the_receipts_the_skipped_verdicts_checked():
    jobs = workflow()["jobs"]
    gate = jobs["ci"]
    assert gate["permissions"] == {"contents": "read", "actions": "write", "issues": "write"}
    assert [name for name, job in jobs.items() if job.get("permissions", {}).get("actions") == "write"] == ["ci"]
    # android.yml holds the owner's publishing job, which asks for write access; a
    # caller must allow what a called job asks for. It runs from no event of ci.yml.
    assert [name for name, job in jobs.items() if job.get("permissions", {}).get("contents") == "write"] == ["android"]
    publish = workflow("android.yml")["jobs"]["publish"]
    assert publish["permissions"] == {"contents": "write"}
    assert "inputs.publish_download" in publish["if"] and "github.actor_id == '76577322'" in publish["if"]
    assert "github.event_name == 'pull_request'" not in publish["if"] and "'schedule'" not in publish["if"]
    assert "(github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v'))" in publish["if"]
    # It holds its runner for the whole run, which is longer than any job.
    assert int(gate["timeout-minutes"]) >= 150
    assert gate["runs-on"] == "ubuntu-24.04"
    module = main_gate()
    assert module.GATE == gate["name"] == "CI"
    steps = gate["steps"]
    # The same receipt checks as the called workflows' own verdict jobs.
    backend = workflow("ci-backend.yml")["jobs"]["backend"]["steps"]
    windows = workflow("windows-suite.yml")["jobs"]["desktop-gate"]["steps"]
    commands = "\n".join(step.get("run", "") for step in steps)
    for step in backend + windows:
        for line in step.get("run", "").splitlines():
            if "shard_evidence.py" in line or "backend_gate.py" in line or "--desktop-evidence" in line:
                assert line.strip() in commands
    downloads = [step["with"]["pattern"] for step in steps if step.get("uses", "").startswith("actions/download-artifact")]
    assert downloads == [step["with"]["pattern"] for step in backend + windows
                         if step.get("uses", "").startswith("actions/download-artifact")]
    for step in steps:
        if step.get("uses", "").startswith("actions/download-artifact") or "shard_evidence" in step.get("run", ""):
            # Also after another area failed, so this area's pass can still be recorded.
            # A pull request whose backend change no shard test reaches has no receipts to download.
            assert step["if"] in ("${{ !cancelled() && steps.verdict.outputs.backend == 'true' }}",
                                  "${{ !cancelled() && steps.verdict.outputs.backend == 'true'"
                                  " && steps.verdict.outputs.backend-shards != '[]' }}",
                                  "${{ !cancelled() && steps.verdict.outputs.windows == 'true' }}")


def full(found=None):
    results = {name: {"result": "success"} for name in suite.REQUIRED}
    results[suite.LOOKUP] = {"result": "success", "outputs": dict(found or {})}
    return results


def test_complete_main_suite_aggregate_accepts():
    suite.aggregate(full())


def test_aggregate_accepts_a_skip_only_for_an_area_the_lookup_proved():
    for area in suite.PROVABLE:
        results = full({area: "true"})
        results[area]["result"] = "skipped"
        suite.aggregate(results)
        for found in ({}, {area: "false"}, {area: ""}, {"javascript-checks": "true"}):
            results = full(found)
            results[area]["result"] = "skipped"
            with pytest.raises(ValueError):
                suite.aggregate(results)
        # A lookup that failed has no outputs and proves nothing.
        results = full()
        results[area]["result"] = "skipped"
        results[suite.LOOKUP] = {"result": "failure", "outputs": {}}
        with pytest.raises(ValueError):
            suite.aggregate(results)
    for area in set(suite.REQUIRED) - set(suite.PROVABLE):
        results = full({area: "true"})
        results[area]["result"] = "skipped"
        with pytest.raises(ValueError):
            suite.aggregate(results)
    results = full()
    del results[suite.LOOKUP]
    with pytest.raises(ValueError):
        suite.aggregate(results)


def test_aggregate_accepts_the_main_only_jobs_skipped_on_a_pull_request_only():
    assert suite.MAIN_ONLY == ("update-reach",)
    for name in suite.MAIN_ONLY:
        results = full()
        results[name]["result"] = "skipped"
        suite.aggregate(results, "pull_request")
        for event in ("push", "schedule", "workflow_dispatch", ""):
            with pytest.raises(ValueError):
                suite.aggregate(results, event)
        results[name]["result"] = "failure"
        with pytest.raises(ValueError):
            suite.aggregate(results, "pull_request")
    # Nothing else may be skipped on a pull request without a recorded pass.
    for name in set(suite.REQUIRED) - set(suite.MAIN_ONLY):
        results = full()
        results[name]["result"] = "skipped"
        with pytest.raises(ValueError):
            suite.aggregate(results, "pull_request")


@pytest.mark.parametrize("name", suite.REQUIRED)
@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped", None])
def test_missing_or_incomplete_parity_dependency_fails_aggregate(name, result):
    results = full()
    if result is None:
        del results[name]
    else:
        results[name]["result"] = result
    with pytest.raises(ValueError):
        suite.aggregate(results)

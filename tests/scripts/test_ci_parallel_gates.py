"""Fail-closed gates and lossless JavaScript/native/browser partitions."""
from collections import Counter
import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]


def workflow(name):
    import yaml
    return yaml.load((ROOT / ".github/workflows" / name).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def test_gates_fail_closed_for_failed_cancelled_skipped_and_missing_branches():
    for filename, job in [("ci-frontend.yml", "javascript"),
                          ("ci-browser-workspace.yml", "browser-workspace"),
                          ("windows-suite.yml", "desktop-gate")]:
        gate = workflow(filename)["jobs"][job]
        assert "always()" in gate["if"]
        step = gate["steps"][0]
        command = step["run"].split("<<'JS'\n", 1)[1].rsplit("\nJS", 1)[0]
        expected = gate["needs"]
        success = {name: {"result": "success"} for name in expected}
        def run(results):
            return subprocess.run(["node", "--input-type=module", "-e", command],
                                  env={**os.environ, "RESULTS": json.dumps(results)},
                                  capture_output=True).returncode
        assert run(success) == 0
        for name in expected:
            for result in ["failure", "cancelled", "skipped", None]:
                broken = dict(success)
                if result is None:
                    del broken[name]
                else:
                    broken[name] = {"result": result}
                assert run(broken) != 0, (filename, name, result)


def test_javascript_gate_accepts_skipped_journeys_only_for_a_successful_empty_selection():
    gate = workflow("ci-frontend.yml")["jobs"]["javascript"]
    command = gate["steps"][0]["run"].split("<<'JS'\n", 1)[1].rsplit("\nJS", 1)[0]

    def passes(plan_result, shards, journeys):
        results = {name: {"result": "success"} for name in gate["needs"]}
        results["journey-plan"] = {"result": plan_result, "outputs": {"only": "", "shards": shards}}
        results["journeys"] = {"result": journeys}
        return subprocess.run(["node", "--input-type=module", "-e", command],
                              env={**os.environ, "RESULTS": json.dumps(results)},
                              capture_output=True).returncode == 0

    assert passes("success", "[]", "skipped")
    assert passes("success", "[1,2]", "success")
    # Journeys that should have run, a selection that failed, and an empty
    # selection whose journeys did not skip are all red.
    assert not passes("success", "[1,2]", "skipped")
    assert not passes("success", "", "skipped")
    assert not passes("failure", "[]", "skipped")
    assert not passes("skipped", "[]", "skipped")
    assert not passes("success", "[]", "failure")
    assert not passes("success", "[]", "cancelled")


def desktop_evidence(directory):
    paths = [directory / f"windows-desktop-{i}" for i in range(1, 4)]
    expected = Counter(path.relative_to(ROOT / "desktop").as_posix()
                       for path in (ROOT / "desktop/test").rglob("*.test.mjs"))
    assert expected, "empty collection"
    union = Counter()
    totals = []
    for path in paths:
        actual = Counter(json.loads((path / "inventory.json").read_text()))
        assert actual, "missing or empty shard"
        text = (path / "desktop.tap").read_text(encoding="utf-8")
        assert re.search(r"^# fail 0$", text, re.M), "failing shard"
        totals.append(int(re.search(r"^# tests (\d+)$", text, re.M)[1]))
        union.update(actual)
    assert union == expected, f"missing: {expected - union}; extra: {union - expected}"
    message = (f"Desktop shard union: {len(expected)} real executed files, exactly once; "
               f"{totals} = {sum(totals)} runtime tests (including nested cases).\n")
    print(message)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
            summary.write(message)


if __name__ == "__main__":
    assert sys.argv[1] == "--desktop-evidence"
    desktop_evidence(Path(sys.argv[2]))

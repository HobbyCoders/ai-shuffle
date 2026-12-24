"""The CI gate judges the run from its start, so its verdict never queues."""
import copy
import http.client
import importlib.util
import io
import json
import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace
import urllib.error

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("main_gate", ROOT / "scripts/ci/main_gate.py")
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)
PLAN = gate.Plan()
ci_plan = gate.ci_plan
FIXTURE = json.loads((ROOT / "tests/scripts/fixtures/main_suite_jobs.json").read_text())["jobs"]
ALL_PROVEN = ("backend", "fluid", "windows", "browser-workspace", "container", "identity", "desktop-source",
              "javascript-checks")
SELF = {"id": 999, "name": "CI", "status": "in_progress", "conclusion": None}
# The journey shards of the fixture run, in shard order (the count changes with the workflow).
SHARDS = sorted((job["name"] for job in FIXTURE if job["name"].startswith("javascript / UI journeys (")),
                key=lambda name: int(name.split("(")[1].split("/")[0]))
JOURNEYS_TEMPLATE = next(slot.full for slot in PLAN.slots if slot.key == "journeys")
PHONE_TEMPLATE = next(slot.full for slot in PLAN.slots if slot.key == "phone-journeys")
PHONE_STEP = gate.SELECTED[("javascript", "phone-journeys")][2]


def lookup(**found):
    return {"result": "success", "outputs": dict(found)}


def listing():
    return copy.deepcopy(FIXTURE)


def named(jobs, name):
    return next(job for job in jobs if job["name"] == name)


def skip_area(jobs, area):
    """What GitHub lists for a called workflow the lookup skipped: one job, named after the call."""
    kept = [job for job in jobs if not job["name"].startswith(f"{area} / ")]
    return kept + [{"id": 900 + len(kept), "name": area, "status": "completed", "conclusion": "skipped"}]


def selection(jobs, shards, step=gate.SELECTED[("javascript", "journeys")][2], phone=...):
    """Set what the journey selection job names as its choice (None: no such step).

    ``phone`` sets the phone app's choice the same way; left out, it stays as listed.
    """
    plan = named(jobs, "javascript / Select UI journeys")
    kept = [item for item in plan["steps"] if item["name"].startswith(PHONE_STEP)]
    plan["steps"] = [{"name": "Select the journeys and their shards", "status": "completed",
                      "conclusion": "success"}]
    if shards is not None:
        plan["steps"].append({"name": step + json.dumps(shards), "status": "completed", "conclusion": "success"})
    if phone is not ...:
        kept = [] if phone is None else [{"name": PHONE_STEP + json.dumps(phone), "status": "completed",
                                          "conclusion": "success"}]
    plan["steps"].extend(kept)
    return jobs


def journey_step(jobs):
    """The step naming the desktop journeys' choice."""
    prefix = gate.SELECTED[("javascript", "journeys")][2]
    return next(item for item in named(jobs, "javascript / Select UI journeys")["steps"]
                if item["name"].startswith(prefix))


def workflow(name):
    return yaml.load((ROOT / ".github/workflows" / name).read_text(), Loader=yaml.BaseLoader)


# --- What the gate expects ---------------------------------------------------

def test_a_green_run_with_all_required_jobs_passes():
    jobs = listing() + [SELF]
    assert gate.missing(PLAN, gate.judged(PLAN, jobs)) == []
    # Every listed job of the real run belongs to exactly one job definition.
    for job in gate.judged(PLAN, jobs):
        assert PLAN.slot_of(job["name"]) is not None, job["name"]
    evidence = gate.verdict(PLAN, jobs, lookup())
    assert evidence["backend"] == evidence["windows"] == "true"
    assert json.loads(evidence["backend-needs"]) == {
        name: {"result": "success"} for name in
        ("backend-select", "backend-shard", "backend-contracts", "backend-security", "backend-postgres")}
    assert json.loads(evidence["backend-shards"]) == list(range(1, 9))
    assert evidence["backend-selection"] == "all"


def test_a_job_github_has_not_created_yet_is_waited_for():
    jobs = [job for job in listing() if "UI journeys (" not in job["name"]]
    assert gate.missing(PLAN, jobs) == SHARDS
    # The whole called workflow not listed yet (its call waits on the lookup).
    jobs = [job for job in listing() if not job["name"].startswith("fluid / ")]
    assert "fluid / fluid unit tests" in gate.missing(PLAN, jobs)


# --- Verdict rules -----------------------------------------------------------

@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out", "startup_failure", None])
def test_any_required_job_that_did_not_pass_fails_the_verdict(conclusion):
    for name in ("backend / backend-shard 3", SHARDS[2], "update-reach",
                 "windows / Selected tests on Windows", "desktop / Typecheck and unit tests"):
        jobs = listing()
        named(jobs, name)["conclusion"] = conclusion
        with pytest.raises(ValueError):
            gate.verdict(PLAN, jobs, lookup())


def test_advisory_jobs_never_decide():
    jobs = listing()
    named(jobs, "source-ui / build")["conclusion"] = "failure"
    named(jobs, "Plan what this run has to check")["conclusion"] = "failure"
    gate.verdict(PLAN, jobs, {"result": "failure", "outputs": {}})


def test_a_proven_skip_passes_and_an_unproven_skip_fails():
    for area in ("backend", "fluid", "windows", "browser-workspace", "container", "identity", "desktop-source"):
        jobs = skip_area(listing(), area)
        evidence = gate.verdict(PLAN, jobs, lookup(**{area: "true"}))
        if area in ("backend", "windows"):
            assert evidence[area] == "false"  # nothing ran, so no receipts to check
        for found in ({"result": "success", "outputs": {area: "false"}},
                      {"result": "success", "outputs": {}},
                      {"result": "failure", "outputs": {}},
                      {"result": "success", "outputs": {"javascript-checks": "true"}}):
            with pytest.raises(ValueError):
                gate.verdict(PLAN, jobs, found)
    # An area main never skips cannot be skipped by any lookup answer.
    for area in ("javascript", "policy", "desktop"):
        with pytest.raises(ValueError):
            gate.verdict(PLAN, skip_area(listing(), area), lookup(**{a: "true" for a in ALL_PROVEN}))
    for area in ("android-and-docs", "supply-chain", "update-reach"):
        jobs = listing()
        named(jobs, area)["conclusion"] = "skipped"
        with pytest.raises(ValueError):
            gate.verdict(PLAN, jobs, lookup(**{a: "true" for a in ALL_PROVEN}))


def javascript_checks():
    return [job for job in listing() if job["name"].startswith("javascript / ")
            and PLAN.slot_of(job["name"]).key in ("frontend", "contracts", "build", "typechecks", "mobile",
                                                  "tools", "browser-mcp", "visual")]


def test_javascript_checks_skip_only_on_their_record():
    jobs = listing()
    for job in javascript_checks():
        named(jobs, job["name"])["conclusion"] = "skipped"
    gate.verdict(PLAN, jobs, lookup(**{"javascript-checks": "true"}))
    with pytest.raises(ValueError):
        gate.verdict(PLAN, jobs, lookup())
    # One check skipped without its record.
    jobs = listing()
    named(jobs, "javascript / Mobile tests")["conclusion"] = "skipped"
    with pytest.raises(ValueError):
        gate.verdict(PLAN, jobs, lookup())
    # With the record the checks must not have run at all.
    with pytest.raises(ValueError):
        gate.verdict(PLAN, listing(), lookup(**{"javascript-checks": "true"}))


def test_inner_rules_match_the_pull_request_verdict_jobs():
    # ci-frontend.yml's own rule, branch by branch.
    expected = workflow("ci-frontend.yml")["jobs"]["javascript"]["needs"]
    ok = {name: {"result": "success"} for name in expected}
    gate.check_javascript(ok, expected, False)
    for name in expected:
        for result in ("failure", "cancelled", "skipped", None):
            broken = dict(ok)
            if result is None:
                del broken[name]
            else:
                broken[name] = {"result": result}
            if name in ("journeys", "phone-journeys") and result == "skipped":
                gate.check_javascript(broken, expected, False)
                continue
            with pytest.raises(ValueError):
                gate.check_javascript(broken, expected, False)
    for area in ("browser-workspace", "windows"):
        key = gate.CALLER_GATED[area]
        needs = workflow(workflow("ci.yml")["jobs"][area]["uses"].rsplit("/", 1)[1])["jobs"][key]["needs"]
        good = {name: {"result": "success"} for name in needs}
        gate.check_every_branch(area, good, needs)
        for name in needs:
            for result in ("failure", "cancelled", "skipped"):
                with pytest.raises(ValueError):
                    gate.check_every_branch(area, {**good, name: {"result": result}}, needs)
            with pytest.raises(ValueError):
                gate.check_every_branch(area, {k: v for k, v in good.items() if k != name}, needs)


# --- Watching the run --------------------------------------------------------

class Run:
    """A fake Actions API: each GET returns the next listing (the last one repeats)."""

    def __init__(self, *listings, errors=0, error=None):
        self.listings, self.errors, self.calls, self.slept = list(listings), errors, [], []
        self.error = error or urllib.error.URLError("unreachable")

    def __call__(self, method, path, token):
        self.calls.append((method, path))
        if method == "POST":
            return {}
        if self.errors:
            self.errors -= 1
            raise self.error
        jobs = self.listings.pop(0) if len(self.listings) > 1 else self.listings[0]
        return {"total_count": len(jobs), "jobs": jobs}

    def sleep(self, seconds):
        self.slept.append(seconds)

    @property
    def cancelled(self):
        return ("POST", "/repos/o/r/actions/runs/7/cancel") in self.calls


def watch(run, clock=None, summary=None):
    out = io.StringIO()
    ticks = iter(range(0, 10**6, gate.POLL_SECONDS))
    jobs = gate.watch(PLAN, "o/r", 7, 2, "t", call=run, sleep=run.sleep, out=out,
                      clock=clock or (lambda: next(ticks)), summary_path=summary)
    return jobs, out.getvalue()


def running():
    jobs = listing()
    for job in jobs:
        if "UI journeys (" in job["name"]:
            job.update(status="in_progress", conclusion=None)
    return jobs + [SELF]


def test_a_required_job_that_fails_after_the_gate_started_cancels_the_run(tmp_path):
    late = running()
    named(late, SHARDS[2]).update(status="completed", conclusion="failure")
    run = Run(running(), late)
    summary = tmp_path / "summary.md"
    with pytest.raises(SystemExit) as stopped:
        watch(run, summary=str(summary))
    assert stopped.value.code == 1
    assert run.cancelled
    assert SHARDS[2] in summary.read_text()


def test_a_cancelled_run_is_never_green():
    cancelled = running()
    for job in cancelled:
        if job["status"] != "completed" and job["name"] != "CI":
            job.update(status="completed", conclusion="cancelled")
    run = Run(running(), cancelled)
    with pytest.raises(SystemExit):
        watch(run)
    # Even a listing that somehow reached the verdict fails on a cancelled job.
    with pytest.raises(ValueError):
        gate.verdict(PLAN, cancelled, lookup())


def test_the_gate_never_judges_or_cancels_for_its_own_job():
    done = listing() + [{**SELF, "status": "completed", "conclusion": "failure"}]
    run = Run(done)
    jobs, _ = watch(run)
    assert not run.cancelled and all(job["name"] != "CI" for job in jobs)


def test_advisory_failures_do_not_cancel():
    done = listing() + [SELF]
    named(done, "source-ui / build")["conclusion"] = "failure"
    run = Run(done)
    watch(run)
    assert not run.cancelled


def test_a_late_matrix_is_waited_for_then_judged():
    early = [job for job in listing() if "UI journeys (" not in job["name"]] + [SELF]
    run = Run(early, early, early, running(), listing() + [SELF])
    watch(run)
    assert run.slept.count(gate.POLL_SECONDS) >= 3


def test_an_expected_job_that_never_appears_fails_instead_of_hanging():
    early = [job for job in listing() if "UI journeys (" not in job["name"]] + [SELF]
    run = Run(early)
    out = io.StringIO()
    ticks = iter(range(0, 10**6, gate.POLL_SECONDS))
    with pytest.raises(SystemExit):
        gate.watch(PLAN, "o/r", 7, 1, "t", call=run, sleep=run.sleep, out=out, clock=lambda: next(ticks))
    assert "UI journeys" in out.getvalue() and not run.cancelled


# What a read of GitHub's API raised on real runs, or can: no answer, a timeout,
# a reset connection, a body cut short, a body that is not the JSON expected.
UNREADABLE = [
    urllib.error.URLError("unreachable"),
    TimeoutError("timed out"),
    ConnectionResetError("reset"),
    http.client.IncompleteRead(b"", 225289),
    http.client.RemoteDisconnected("closed without response"),
    json.JSONDecodeError("cut short", "{", 1),
]


@pytest.mark.parametrize("error", UNREADABLE, ids=lambda error: type(error).__name__)
def test_an_unreadable_run_is_not_proven(error):
    run = Run(listing(), errors=gate.MAX_FAILED_READS, error=error)
    with pytest.raises(SystemExit):
        watch(run)
    # A few failed reads are retried.
    run = Run(listing() + [SELF], errors=3, error=error)
    jobs, out = watch(run)
    assert jobs and out.count("could not read the run's jobs") == 3


def test_main_writes_the_evidence_flags(tmp_path):
    output = tmp_path / "output"
    run = Run(listing() + [SELF])
    environ = {"RESULTS": json.dumps({gate.LOOKUP: lookup()}), "GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ID": "7",
               "GITHUB_RUN_ATTEMPT": "1", "GH_TOKEN": "t", "GITHUB_OUTPUT": str(output)}
    assert gate.main(environ, call=run, sleep=run.sleep, out=io.StringIO()) == 0
    lines = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert lines["backend"] == lines["windows"] == "true"
    assert json.loads(lines["backend-needs"])["backend-shard"] == {"result": "success"}
    # An unproven skip fails the run. The areas that did finish still have their
    # receipts checked, so their pass can be recorded.
    output.unlink()
    run = Run(skip_area(listing(), "fluid") + [SELF])
    assert gate.main(environ, call=run, sleep=run.sleep, out=io.StringIO()) == 1
    lines = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert lines["backend"] == lines["windows"] == "true"
    assert not [key for key in lines if key.startswith("pass-")]


# --- Recording what passed -----------------------------------------------------

RECORDS = {area: f"pass-{area}-{'a' * 40}" for area in ci_plan.AREAS}


def planned(**found):
    return lookup(records=json.dumps(RECORDS), **found)


def test_a_green_run_names_a_record_for_every_area_it_ran():
    assert gate.passes(PLAN, listing() + [SELF], planned()) == RECORDS
    # An area the plan skipped ran nothing: its record already exists.
    jobs = skip_area(listing(), "fluid") + [SELF]
    found = gate.passes(PLAN, jobs, planned(fluid="true"))
    assert found == {area: record for area, record in RECORDS.items() if area != "fluid"}
    # Without the plan's names nothing can be recorded.
    assert gate.passes(PLAN, listing(), lookup()) == {}
    assert gate.passes(PLAN, listing(), lookup(records="not json")) == {}
    assert gate.passes(PLAN, listing(), lookup(records="[]")) == {}
    assert gate.passes(PLAN, listing(), {"result": "failure"}) == {}


@pytest.mark.parametrize(("name", "lost"), [
    ("backend / backend-shard 3", {"backend"}),
    ("backend / backend-security (policy)", {"backend"}),
    ("backend / backend-postgres (indexing)", {"backend"}),
    ("fluid / fluid unit tests", {"fluid"}),
    ("windows / Windows desktop shard (2/4)", {"windows"}),
    ("javascript / Frontend and mobile production build", {"javascript-checks"}),
    ("javascript / Frontend tests (3/4)", {"javascript-checks"}),
    ("android / Build and test Android app", {"android"}),
    ("android / Android emulator verification (API 34, 3/4)", {"android"}),
    ("android-minified / Minified releaseSmoke (API 36)", {"android-minified"}),
    # Not part of any record: these have no files of their own.
    ("update-reach", set()), ("supply-chain", set()),
])
@pytest.mark.parametrize("state", [("completed", "failure"), ("completed", "cancelled"), ("in_progress", None)])
def test_an_area_is_recorded_on_its_own_whatever_another_area_did(name, lost, state):
    jobs = listing() + [SELF]
    named(jobs, name)["status"], named(jobs, name)["conclusion"] = state
    assert gate.passes(PLAN, jobs, planned()) == {area: record for area, record in RECORDS.items() if area not in lost}


def test_a_failed_journey_does_not_lose_the_record_of_the_other_javascript_checks():
    """The journeys keep their own record (scripts/ci/proven.py)."""
    jobs = listing() + [SELF]
    named(jobs, SHARDS[3])["conclusion"] = "failure"
    assert gate.passes(PLAN, jobs, planned()) == RECORDS
    # Still running, the JavaScript workflow is not finished: nothing of it is recorded yet.
    named(jobs, SHARDS[3])["status"], named(jobs, SHARDS[3])["conclusion"] = "in_progress", None
    assert gate.passes(PLAN, jobs, planned()) == {
        area: record for area, record in RECORDS.items() if area != "javascript-checks"}


def test_an_area_with_a_job_not_listed_yet_is_not_recorded():
    """A job waiting on another is listed only once that one finished."""
    for name, area in (("android / Android emulator verification (API 34, 1/4)", "android"),
                       ("fluid / delegated tool-output contract (2.1.308)", "fluid"),
                       ("windows / Windows desktop", "windows"),
                       ("javascript / JavaScript package checks", "javascript-checks")):
        jobs = [job for job in listing() if job["name"] != name]
        assert area not in gate.passes(PLAN, jobs, planned())
    # A whole area whose call has not started lists nothing.
    jobs = [job for job in listing() if not job["name"].startswith("container / ")]
    assert "container" not in gate.passes(PLAN, jobs, planned())


def test_the_emulator_its_own_workflow_lets_fail_does_not_lose_the_record():
    parts = {f"android / Android emulator verification (API 36, {part}/4)" for part in range(1, 5)}
    advisory = "android / Android emulator verification (API 36, 2/4)"
    assert gate.TOLERATED == parts | {MAP_JOB}
    matrix = workflow("android.yml")["jobs"]["android-ui"]["strategy"]["matrix"]["include"]
    assert [item["api"] for item in matrix if item["advisory"] == "true"] == ["36"] * 4
    # Every part is listed under its own name, and the gate waits for each.
    assert {f"android / Android emulator verification ({item['leg']})" for item in matrix} <= {
        job["name"] for job in listing()}
    assert gate.missing(PLAN, [job for job in listing() if job["name"] != advisory]) == [advisory]
    assert workflow("android.yml")["jobs"]["android-ui"]["continue-on-error"] == "${{ matrix.advisory }}"
    jobs = listing() + [SELF]
    named(jobs, advisory)["conclusion"] = "failure"
    assert gate.passes(PLAN, jobs, planned()) == RECORDS
    gate.verdict(PLAN, jobs, planned())
    # Still running, it holds both back.
    named(jobs, advisory)["status"], named(jobs, advisory)["conclusion"] = "in_progress", None
    assert "android" not in gate.passes(PLAN, jobs, planned())
    with pytest.raises(ValueError):
        gate.verdict(PLAN, jobs, planned())


MAP_JOB = "backend / backend-map"


def test_a_failed_backend_test_map_save_fails_nothing_and_loses_no_record():
    # Losing the map only makes the next pull requests run every test.
    jobs = listing() + [SELF]
    assert workflow("ci-backend.yml")["jobs"]["backend-map"]["continue-on-error"] == "true"
    named(jobs, MAP_JOB)["conclusion"] = "failure"
    assert gate.passes(PLAN, jobs, planned()) == RECORDS
    gate.verdict(PLAN, jobs, planned())
    # Still running, the gate waits for it.
    named(jobs, MAP_JOB)["status"], named(jobs, MAP_JOB)["conclusion"] = "in_progress", None
    with pytest.raises(ValueError):
        gate.verdict(PLAN, jobs, planned())


def test_the_javascript_checks_are_recorded_only_when_every_one_of_them_ran_and_passed():
    jobs = listing() + [SELF]
    for job in jobs:
        if job["name"].startswith("javascript / ") and "UI journeys" not in job["name"] \
                and job["name"] not in ("javascript / Select UI journeys", "javascript / JavaScript package checks",
                                        "javascript / record-journeys"):
            job["conclusion"] = "skipped"
    assert "javascript-checks" not in gate.passes(PLAN, jobs, planned())


def test_main_names_the_records_only_for_this_repositorys_own_runs(tmp_path):
    output = tmp_path / "output"
    environ = {"RESULTS": json.dumps({gate.LOOKUP: planned()}), "GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ID": "7",
               "GITHUB_RUN_ATTEMPT": "1", "GH_TOKEN": "t", "GITHUB_OUTPUT": str(output),
               "GITHUB_EVENT_NAME": "pull_request", "RECORD": "true"}

    def written(jobs, **changes):
        output.write_text("")
        run = Run(jobs)
        code = gate.main({**environ, **changes}, call=run, sleep=run.sleep, out=io.StringIO())
        lines = dict(line.split("=", 1) for line in output.read_text().splitlines())
        return code, {key[5:]: value for key, value in lines.items() if key.startswith("pass-")}, run

    # update-reach runs on main only.
    green = [job if job["name"] != "update-reach" else {**job, "conclusion": "skipped"} for job in listing()] + [SELF]
    assert written(green)[:2] == (0, RECORDS)
    # A fork's pull request records nothing: its records would never count.
    assert written(green, RECORD="false")[:2] == (0, {})
    # A pull request's run is watched to its end after a failure: every failure
    # shows in one round and the areas that passed are recorded.
    red = copy.deepcopy(green)
    named(red, "fluid / fluid unit tests")["conclusion"] = "failure"
    code, found, run = written(red)
    assert code == 1 and not run.cancelled
    assert found == {area: record for area, record in RECORDS.items() if area != "fluid"}
    # On main the first failure still stops the run; what had finished is recorded.
    with pytest.raises(SystemExit):
        written(red, GITHUB_EVENT_NAME="push")
    lines = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert lines["pass-backend"] == RECORDS["backend"] and "pass-fluid" not in lines


# --- Every matrix member ------------------------------------------------------


def test_a_partial_journey_matrix_is_waited_for_and_a_late_failing_member_is_read():
    # Only the first shard listed, seen twice: not complete, so the gate keeps reading.
    first = [job for job in listing() if job["name"] not in SHARDS[1:]] + [SELF]
    assert gate.missing(PLAN, first) == SHARDS[1:]
    late = listing() + [SELF]
    named(late, SHARDS[2])["conclusion"] = "failure"
    run = Run(first, first, late)
    with pytest.raises(SystemExit):
        watch(run)
    assert run.cancelled
    with pytest.raises(ValueError):
        gate.verdict(PLAN, first, lookup())


def test_the_selection_decides_which_journey_shards_are_expected():
    chosen = [int(name.split("(")[1].split("/")[0]) for name in (SHARDS[1], SHARDS[2])]
    jobs = selection([job for job in listing() if job["name"] not in SHARDS or job["name"] in (SHARDS[1], SHARDS[2])],
                     chosen)
    assert gate.missing(PLAN, jobs) == []
    gate.verdict(PLAN, jobs, lookup())
    # One chosen shard absent: missing.
    jobs = [job for job in jobs if job["name"] != SHARDS[2]]
    assert gate.missing(PLAN, jobs) == [SHARDS[2]]


@pytest.mark.parametrize("change", ["no step", "not json", "not a list", "two steps", "selection failed",
                                    "selection running"])
def test_an_unreadable_selection_is_never_complete(change):
    jobs = listing()
    if change == "no step":
        selection(jobs, None)
    elif change == "not json":
        journey_step(jobs)["name"] += "]"
    elif change == "not a list":
        selection(jobs, {"1": 1})
    elif change == "two steps":
        named(jobs, "javascript / Select UI journeys")["steps"].append(dict(journey_step(jobs)))
    elif change == "selection failed":
        named(jobs, "javascript / Select UI journeys")["conclusion"] = "failure"
    else:
        named(jobs, "javascript / Select UI journeys").update(status="in_progress", conclusion=None)
    assert f"{JOURNEYS_TEMPLATE} (its selection is not readable yet)" in gate.missing(PLAN, jobs)
    with pytest.raises(ValueError):
        gate.verdict(PLAN, jobs, lookup())
    if change in ("no step", "not json", "not a list", "two steps"):
        # Every job finished and the choice still cannot be read: fail, do not hang.
        run = Run(jobs + [SELF])
        with pytest.raises(SystemExit):
            watch(run)
        assert not run.cancelled


def test_a_matrix_the_gate_cannot_read_fails_the_plan(tmp_path):
    source = ROOT / ".github/workflows"
    for case, old, new in (
            ("computed", "inputs.main_suite == true) && '[\"windows-latest\"]'",
             "inputs.main_suite == true) && '[\"windows-latest\", \"ubuntu-24.04\"]'"),
            ("two keys", "chrome-mode: [external, panel-demand, direct-page-demand]",
             "chrome-mode: [external, panel-demand, direct-page-demand]\n        size: [small, large]")):
        target = tmp_path / case
        target.mkdir()
        for path in source.glob("*.yml"):
            (target / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        changed = [path for path in target.glob("*.yml") if old in path.read_text(encoding="utf-8")]
        assert len(changed) == 1, case
        changed[0].write_text(changed[0].read_text(encoding="utf-8").replace(old, new), encoding="utf-8")
        with pytest.raises(ValueError):
            gate.Plan(target)


# --- Re-runs ------------------------------------------------------------------

def copied(jobs):
    """A re-run attempt lists each job it does not run again as a completed copy with a new id."""
    return [{**job, "id": job["id"] + 10_000} for job in jobs]


def test_a_rerun_of_only_the_gate_judges_the_copied_jobs():
    attempt = copied(listing()) + [SELF]
    run = Run(attempt)
    jobs, _ = watch(run)
    assert all("/attempts/2/jobs" in path for method, path in run.calls)
    assert run.slept == [gate.CONFIRM_SECONDS] and not run.cancelled
    gate.verdict(PLAN, jobs, lookup())


def test_a_rerun_of_failed_jobs_waits_for_them_and_what_they_start():
    rest = [job for job in copied(listing()) if job["name"] not in ("backend / backend-shard 2", "backend / Backend tests")]
    shard = {"id": 50, "name": "backend / backend-shard 2", "status": "queued", "conclusion": None}
    record = {"id": 51, "name": "backend / Backend tests", "status": "completed", "conclusion": "skipped"}
    queued = rest + [shard, SELF]
    passed = rest + [{**shard, "status": "completed", "conclusion": "success"}, SELF]
    run = Run(queued, passed, passed + [record])
    jobs, _ = watch(run)
    # Not done while the shard ran, nor once it passed but the job after it was not listed yet.
    assert run.slept == [gate.POLL_SECONDS, gate.POLL_SECONDS, gate.CONFIRM_SECONDS]
    gate.verdict(PLAN, jobs, lookup())
    # The re-run shard failing again stops the run, whatever the first attempt said.
    again = rest + [{**shard, "status": "completed", "conclusion": "failure"}, SELF]
    run = Run(queued, again)
    with pytest.raises(SystemExit):
        watch(run)
    assert run.cancelled


# --- Listing and reporting ----------------------------------------------------

def test_a_failure_on_the_second_page_is_read():
    jobs = listing() + [{"id": 5000 + n, "name": f"desktop / Typecheck and unit tests", "status": "completed",
                         "conclusion": "success"} for n in range(60)] + [SELF]
    named(jobs, "update-reach")["conclusion"] = "failure"
    jobs.append(jobs.pop(jobs.index(named(jobs, "update-reach"))))
    assert len(jobs) > 100

    calls = []

    def paged(method, path, token):
        calls.append((method, path))
        if method == "POST":
            return {}
        page = int(path.rsplit("page=", 1)[1])
        return {"total_count": len(jobs), "jobs": jobs[(page - 1) * 100:page * 100]}

    assert len(gate.jobs_of("o/r", 7, 1, "t", paged)) == len(jobs)
    with pytest.raises(SystemExit):
        gate.watch(PLAN, "o/r", 7, 1, "t", call=paged, sleep=lambda s: None, out=io.StringIO(),
                   clock=lambda: 0)
    assert ("POST", "/repos/o/r/actions/runs/7/cancel") in calls
    assert any(path.endswith("page=2") for method, path in calls)


def test_reporting_waits_for_cancelled_shards_to_upload():
    # A shard fails; another is still running its upload of a recovered case.
    failing = running()
    named(failing, SHARDS[2]).update(status="completed", conclusion="failure")
    uploading = copy.deepcopy(failing)
    for job in uploading:
        if job["status"] != "completed" and job["name"] != "CI":
            job.update(status="completed", conclusion="cancelled")
    run = Run(failing, failing, uploading)
    out = io.StringIO()
    ticks = iter(range(0, 10**6, gate.POLL_SECONDS))
    environ = {"RESULTS": "{}", "GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ID": "7", "GITHUB_RUN_ATTEMPT": "1",
               "GH_TOKEN": "t"}
    assert gate.main(environ, call=run, sleep=run.sleep, out=out, argv=["settle"], clock=lambda: next(ticks)) == 0
    # Read until the uploading shard stopped, never cancelling anything itself.
    assert len([call for call in run.calls if call[0] == "GET"]) == 3 and not run.cancelled
    # It gives up (with a warning) rather than holding the job forever.
    run = Run(failing)
    ticks = iter(range(0, 10**6, gate.POLL_SECONDS))
    assert not gate.settle(PLAN, "o/r", 7, 1, "t", run, run.sleep, lambda: next(ticks), out)
    assert 0 < len(run.slept) <= gate.SETTLE_SECONDS // gate.POLL_SECONDS
    assert "had not stopped" in out.getvalue()


# --- The backend tests a pull request chose ----------------------------------------

BACKEND_SHARD_TEMPLATE = next(slot.full for slot in PLAN.slots if slot.key == "backend-shard")
BACKEND_SHARDS = [f"backend / backend-shard {shard}" for shard in range(1, 9)]


def backend_choice(jobs, shards, selection):
    """Set what backend-select names as its choice (None: no such step)."""
    select = named(jobs, "backend / backend-select")
    select["steps"] = [step for step in select["steps"] if not step["name"].startswith(("Selected", "Backend test"))]
    done = {"status": "completed", "conclusion": "success"}
    if shards is not None:
        select["steps"].append({"name": gate.SELECTED[("backend", "backend-shard")][2] + json.dumps(shards), **done})
    if selection is not None:
        select["steps"].append({"name": gate.BACKEND_SELECTION + selection, **done})
    return jobs


def test_the_backend_choice_decides_which_shards_are_expected():
    jobs = backend_choice([job for job in listing() if job["name"] not in BACKEND_SHARDS[2:]], [1, 2], "files-abc")
    assert gate.missing(PLAN, jobs) == []
    evidence = gate.verdict(PLAN, jobs + [SELF], lookup())
    assert evidence["backend"] == "true"
    assert json.loads(evidence["backend-shards"]) == [1, 2] and evidence["backend-selection"] == "files-abc"
    jobs = [job for job in jobs if job["name"] != BACKEND_SHARDS[1]]
    assert gate.missing(PLAN, jobs) == [BACKEND_SHARDS[1]]


def test_backend_shards_skip_only_when_the_choice_was_none():
    jobs = [job for job in listing() if job["name"] not in BACKEND_SHARDS]
    jobs.append({"id": 801, "name": BACKEND_SHARD_TEMPLATE, "status": "completed", "conclusion": "skipped"})
    evidence = gate.verdict(PLAN, backend_choice(jobs, [], "none") + [SELF], lookup())
    assert json.loads(evidence["backend-shards"]) == [] and evidence["backend-selection"] == "none"
    # The same skip after a choice of shards, or with no readable choice, fails.
    for shards in ([1], list(range(1, 9)), None):
        with pytest.raises(ValueError):
            gate.verdict(PLAN, backend_choice(copy.deepcopy(jobs), shards, "none") + [SELF], lookup())
    named(jobs, "backend / backend-select")["conclusion"] = "skipped"
    with pytest.raises(ValueError):
        gate.verdict(PLAN, jobs + [SELF], lookup())


def test_only_a_run_of_every_backend_test_records_a_backend_pass():
    assert "backend" in gate.passes(PLAN, listing() + [SELF], planned())
    for shards, selection in (([1, 2], "files-abc"), (list(range(1, 9)), "files-abc"), (list(range(1, 9)), None)):
        jobs = backend_choice([job for job in listing() if job["name"] not in BACKEND_SHARDS[len(shards):]],
                              shards, selection)
        assert "backend" not in gate.passes(PLAN, jobs + [SELF], planned()), (shards, selection)
        assert "fluid" in gate.passes(PLAN, jobs + [SELF], planned())
    jobs = [job for job in listing() if job["name"] not in BACKEND_SHARDS]
    jobs.append({"id": 801, "name": BACKEND_SHARD_TEMPLATE, "status": "completed", "conclusion": "skipped"})
    assert "backend" not in gate.passes(PLAN, backend_choice(jobs, [], "none") + [SELF], planned())


# --- Reading faster at the end, within GitHub's hourly limit -------------------------

def left_running(count):
    jobs = listing() + [SELF]
    for job in [job for job in jobs if "UI journeys (" in job["name"] or "backend-shard" in job["name"]][:count]:
        job.update(status="in_progress", conclusion=None)
    return jobs


def quota(monkeypatch, remaining, reset):
    """GitHub said ``remaining`` requests are left and the limit resets in ``reset`` seconds."""
    monkeypatch.setitem(gate.QUOTA, "remaining", remaining)
    monkeypatch.setitem(gate.QUOTA, "reset", None if reset is None else 10_000 + reset)
    monkeypatch.setattr(gate, "time", SimpleNamespace(time=lambda: 10_000))


@pytest.mark.parametrize(("count", "remaining", "reset", "seconds"), [
    (4, 1000, 60, gate.POLL_SECONDS), (3, 1000, 60, gate.LAST_POLL_SECONDS), (1, 1000, 3600, gate.LAST_POLL_SECONDS),
    # Five gates at 20 s need 900 requests an hour, and one more each: kept until the limit resets.
    (1, 905, 3600, gate.LAST_POLL_SECONDS), (1, 904, 3600, gate.POLL_SECONDS),
    (1, 500, 3600, gate.POLL_SECONDS), (1, 500, 1800, gate.LAST_POLL_SECONDS),
    (1, 0, 60, gate.POLL_SECONDS), (1, 5, -5, gate.LAST_POLL_SECONDS),
    (1, None, 60, gate.POLL_SECONDS), (1, 1000, None, gate.POLL_SECONDS)])
def test_the_last_jobs_are_read_more_often_while_requests_are_left(monkeypatch, count, remaining, reset, seconds):
    quota(monkeypatch, remaining, reset)
    run = Run(left_running(count), listing() + [SELF])
    watch(run)
    assert run.slept == [seconds, gate.CONFIRM_SECONDS]


@pytest.mark.parametrize("gates", [1, 2, 3, 5])
def test_gates_that_overlap_for_an_hour_never_use_up_the_limit(monkeypatch, gates):
    jobs = gate.judged(PLAN, left_running(1))
    now, remaining, due, fast = 0, 1000, [0] * gates, 0
    while now < 3600:
        for index in range(gates):
            if due[index] <= now:
                remaining -= 1
                quota(monkeypatch, remaining, 3600 - now)
                wait = gate.pause(PLAN, jobs)
                fast += wait == gate.LAST_POLL_SECONDS
                due[index] = now + wait
        now += 1
    assert remaining >= 0 and fast > 0
    if gates == 1:
        assert fast == 720, "one run alone always reads fast"


def test_jobs_not_listed_yet_count_as_left(monkeypatch):
    quota(monkeypatch, 1000, 60)
    early = [job for job in listing() if job["name"] not in SHARDS[:4]]
    assert gate.pause(PLAN, gate.judged(PLAN, early)) == gate.POLL_SECONDS
    assert gate.pause(PLAN, []) == gate.POLL_SECONDS


def test_the_limit_is_read_from_each_answer(monkeypatch):
    quota(monkeypatch, None, None)

    class Answer(io.BytesIO):
        headers = {"X-RateLimit-Remaining": "742", "X-RateLimit-Reset": "1798152029"}

    assert gate.request("GET", "/x", "t", urlopen=lambda call, timeout: Answer(b'{"a": 1}')) == {"a": 1}
    assert gate.QUOTA == {"remaining": 742, "reset": 1798152029}
    Answer.headers = {}
    gate.request("GET", "/x", "t", urlopen=lambda call, timeout: Answer(b""))
    assert gate.QUOTA == {"remaining": None, "reset": None}


# --- Uploading the records in one step (scripts/ci/record_passes.cjs) ------------------

UPLOADER = """
const fs = require('fs');
const own = Object.fromEntries(Object.entries(process.env).filter(([key]) => key.startsWith('INPUT_')));
fs.writeFileSync(`${process.env.SEEN}/${own.INPUT_NAME}`, JSON.stringify(own));
// Leaves only once every upload has started: proves that they run together.
const until = Date.now() + 20000;
(function wait() {
  if (fs.readdirSync(process.env.SEEN).length >= Number(process.env.EXPECT)) process.exit(own.INPUT_NAME === process.env.FAIL ? 1 : 0);
  if (Date.now() > until) process.exit(3);
  setTimeout(wait, 20);
})();
"""


def record(tmp_path, expect, **env):
    seen = tmp_path / "seen"
    seen.mkdir()
    (tmp_path / "uploader.js").write_text(UPLOADER)
    code = ("const lost = []; require(process.argv[1])({ program: process.argv[2], "
            "core: { info() {}, setFailed: (message) => lost.push(message) } })"
            ".then(() => console.log(JSON.stringify(lost)))")
    done = subprocess.run(["node", "-e", code, str(ROOT / "scripts/ci/record_passes.cjs"), str(tmp_path / "uploader.js")],
                          env={"PATH": os.environ["PATH"], "SEEN": str(seen), "EXPECT": str(expect),
                               "INPUT_GITHUB-TOKEN": "synthetic", **env},
                          capture_output=True, text=True, timeout=60, check=True)
    return {path.name: json.loads(path.read_text()) for path in seen.iterdir()}, json.loads(done.stdout)


def test_every_record_is_uploaded_at_the_same_time_under_its_own_name(tmp_path):
    outputs = {"backend": "true", "backend-needs": "{}", **{f"pass-{area}": name for area, name in RECORDS.items()}}
    found, lost = record(tmp_path, len(RECORDS), VERDICT=json.dumps(outputs), BACKEND_RECEIPTS="success",
                         WINDOWS_RECEIPTS="success")
    assert set(found) == set(RECORDS.values()) and lost == []
    for inputs in found.values():
        assert inputs["INPUT_PATH"] == "pass.txt" and inputs["INPUT_RETENTION-DAYS"] == "7"
        assert inputs["INPUT_OVERWRITE"] == "true" and "INPUT_GITHUB-TOKEN" not in inputs


@pytest.mark.parametrize("outcome", ["failure", "skipped", ""])
def test_backend_and_windows_are_not_recorded_without_their_receipts(tmp_path, outcome):
    outputs = {f"pass-{area}": RECORDS[area] for area in ("backend", "windows", "fluid")}
    found, _ = record(tmp_path, 1, VERDICT=json.dumps(outputs), BACKEND_RECEIPTS=outcome, WINDOWS_RECEIPTS=outcome)
    assert set(found) == {RECORDS["fluid"]}


def test_a_record_that_could_not_be_uploaded_is_named(tmp_path):
    outputs = {f"pass-{area}": RECORDS[area] for area in ("desktop", "fluid")}
    _, lost = record(tmp_path, 2, VERDICT=json.dumps(outputs), FAIL=RECORDS["fluid"])
    assert len(lost) == 1 and RECORDS["fluid"] in lost[0] and RECORDS["desktop"] not in lost[0]


def test_the_gate_job_records_in_one_step_that_can_never_fail_the_run():
    steps = workflow("ci.yml")["jobs"]["ci"]["steps"]
    names = [step.get("name") for step in steps]
    uploader = steps[names.index("Get the artifact uploader")]
    assert uploader["with"]["repository"] == "actions/upload-artifact" and uploader["continue-on-error"] == "true"
    assert re.fullmatch("[0-9a-f]{40}", uploader["with"]["ref"]), "its program runs in this job: pinned to one commit"
    # Fetched while the other jobs still run, not after them.
    assert names.index("Get the artifact uploader") < names.index("Judge every job as it finishes")
    step = steps[names.index("Record the areas that passed on these files")]
    assert step["continue-on-error"] == "true" and "record_passes.cjs" in step["with"]["script"]
    assert step["env"] == {"VERDICT": "${{ toJSON(steps.verdict.outputs) }}",
                           "BACKEND_RECEIPTS": "${{ steps.backend-receipts.outcome }}",
                           "WINDOWS_RECEIPTS": "${{ steps.windows-receipts.outcome }}"}
    receipts = {step["id"]: step["name"] for step in steps if step.get("id", "").endswith("-receipts")}
    assert receipts == {f"{area}-receipts": name for area, name in ci_plan.RECEIPT_STEPS.items()}

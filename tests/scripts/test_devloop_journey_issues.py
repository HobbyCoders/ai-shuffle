"""Main-only flaky-journey reporting, without a browser, database or public writes."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
import zipfile

import pytest

from scripts.devloop import journey_issues as reporter
from scripts.devloop import journey_retry


RUN = reporter.Run("example/project", 401, "a" * 40)
CASE = reporter.FlakyCase("copy", "copy@phone-slow", "fail", "pass")
METADATA = {
    "id": RUN.id, "event": "push", "head_branch": "main", "name": "CI",
    "path": ".github/workflows/ci.yml", "head_sha": RUN.commit, "created_at": "2026-11-20T10:00:00Z",
    "repository": {"full_name": RUN.repository}, "head_repository": {"full_name": RUN.repository},
}


@pytest.fixture(autouse=True)
def report_every_occurrence(monkeypatch):
    """Matching and deduplication tests report at the first occurrence (no ledger).

    The tests at the end of this file ask for `ledger_threshold` and cover the default.
    """
    monkeypatch.setattr(reporter, "THRESHOLD", 1)


def receipt(case=CASE, status="passed-on-retry"):
    return {"rows": [{"journey": case.journey, "case": case.case, "status": status,
                      "attempts": [{"status": case.first, "detail": "DO NOT PUBLISH: error text",
                                    "log": "logs/private-detail.log"},
                                   {"status": case.retry, "timeline": "DO NOT PUBLISH: evidence path"}]}]}


class FakeGitHub:
    def __init__(self, issues=(), comments=(), labels=("bug",)):
        self.existing = list(issues)
        self.history = list(comments)
        self.available_labels = list(labels)
        self.calls = []
        self.metadata = dict(METADATA)
        self.summaries = [receipt()]

    def issues(self):
        return self.existing.copy()

    def comments(self, number):
        return self.history

    def labels(self):
        return self.available_labels

    def receipts(self, run_id):
        return self.summaries

    def request(self, route, *, method="GET", data=None):
        self.calls.append((route, method, data))
        if route == f"actions/runs/{RUN.id}":
            return self.metadata
        if route == "issues":
            return {"number": 17, "state": "open", "user": {"login": "github-actions[bot]"}, **data}
        return {"body": data.get("body", "")}


def existing(state="open", body=None, *, number=17, login="github-actions[bot]"):
    return {"number": number, "state": state, "body": CASE.marker if body is None else body,
            "title": CASE.title, "user": {"login": login}}


OTHER_CASE_MARKER = reporter.FlakyCase("copy", "copy@desktop-slow", "fail", "pass").marker
DAMAGED_CASE_MARKERS = {
    "closing-deleted": CASE.marker.removesuffix("-->"),
    "hash-truncated": CASE.marker.removesuffix(" -->")[:-1] + " -->",
    "bare-prefix": "<!-- ui-journey-flake:v1:",
    "quoted-prefix": "The original hidden marker began with `<!-- ui-journey-flake:v1:`.",
}


@pytest.mark.parametrize("login", ["github-actions[bot]", "someone-else"])
@pytest.mark.parametrize("exact_title", [False, True])
@pytest.mark.parametrize("body,owns_marker", [
    pytest.param(CASE.marker, True, id="own"),
    pytest.param(OTHER_CASE_MARKER, False, id="other"),
    pytest.param(CASE.marker + "\n" + OTHER_CASE_MARKER, True, id="own-and-other"),
    pytest.param("", None, id="no-marker"),
    pytest.param(None, None, id="null-body"),
    *[pytest.param(body, None, id=name) for name, body in DAMAGED_CASE_MARKERS.items()],
])
def test_case_matching_uses_complete_markers_then_exact_title(body, owns_marker, exact_title, login):
    issue = existing(number=12, login=login)
    issue.update(body=body, title=CASE.title if exact_title else "Renamed issue")
    api = FakeGitHub([issue])
    reporter.report(api, RUN, [receipt()])
    matches = login == "github-actions[bot]" and (exact_title if owns_marker is None else owns_marker)
    route = "issues/12/comments" if matches else "issues"
    assert [(path, method) for path, method, _ in api.calls] == [(route, "POST")]


def test_new_issue_contains_only_structured_fields_and_existing_label():
    api = FakeGitHub()
    reporter.report(api, RUN, [receipt()])
    route, method, data = api.calls[0]
    assert (route, method) == ("issues", "POST")
    assert data["title"] == "Flaky UI journey: copy / copy@phone-slow passed only on retry"
    assert data["labels"] == ["bug"]
    for value in [CASE.marker, reporter.run_marker(CASE, RUN), RUN.commit, RUN.url, "`fail`", "`pass`", CASE.case]:
        assert value in data["body"]
    assert "DO NOT PUBLISH" not in json.dumps(data)
    assert "private-detail" not in json.dumps(data)


@pytest.mark.parametrize("state", ["open", "closed"])
@pytest.mark.parametrize("where", ["body", "comment"])
def test_same_run_dedupes_even_after_closure(state, where):
    issue = existing(state, CASE.marker + (reporter.run_marker(CASE, RUN) if where == "body" else ""))
    api = FakeGitHub([issue], [{"body": reporter.run_marker(CASE, RUN), "user": {"login": "github-actions[bot]"}}]
                     if where == "comment" else [])
    reporter.report(api, RUN, [receipt()])
    assert api.calls == []


@pytest.mark.parametrize("user", [{"login": "someone-else"}, {}, None])
def test_stranger_comment_cannot_suppress_reporting(user):
    comment = {"body": CASE.marker + reporter.run_marker(CASE, RUN), "user": user}
    api = FakeGitHub([existing()], [comment])
    reporter.report(api, RUN, [receipt()])
    assert api.calls[0][0:2] == ("issues/17/comments", "POST")
    assert reporter.decide(CASE, RUN, existing(), [comment]).action == "comment"


@pytest.mark.parametrize("reverse_cases", [False, True])
def test_shared_issue_reports_both_cases_then_deduplicates_rerun(reverse_cases, monkeypatch, capsys):
    other = reporter.FlakyCase("copy", "copy@desktop-slow", "fail", "pass")
    api = FakeGitHub([existing(number=12, body=CASE.marker + "\n" + other.marker)])
    original_request = api.request
    def request(route, *, method="GET", data=None):
        response = original_request(route, method=method, data=data)
        if method == "POST" and route.endswith("/comments"):
            api.history.append({"body": data["body"], "user": {"login": "github-actions[bot]"}})
        return response
    monkeypatch.setattr(api, "request", request)
    cases = [other, CASE] if reverse_cases else [CASE, other]
    reporter.report(api, RUN, [receipt(case) for case in cases])
    assert [(route, method) for route, method, _ in api.calls] == [("issues/12/comments", "POST")] * 2
    for (_, _, data), case in zip(api.calls, cases):
        assert case.marker in data["body"]
        assert f"- Case (including viewport/variant): `{case.case}`" in data["body"]
    api.calls.clear()
    capsys.readouterr()
    reporter.report(api, RUN, [receipt(case) for case in cases])
    assert api.calls == []
    assert capsys.readouterr().out.count('"action": "skip"') == 2


@pytest.mark.parametrize("where", ["body", "comment"])
def test_other_cases_run_marker_cannot_suppress_reporting(where):
    other = reporter.FlakyCase("copy", "copy@desktop-slow", "fail", "pass")
    prior_body = reporter.decide(other, RUN, None, []).body
    issue = existing(body=CASE.marker + ("\n" + prior_body if where == "body" else ""))
    comments = [{"body": prior_body, "user": {"login": "github-actions[bot]"}}] if where == "comment" else []
    api = FakeGitHub([issue], comments)
    reporter.report(api, RUN, [receipt()])
    assert [(route, method) for route, method, _ in api.calls] == [("issues/17/comments", "POST")]
    assert CASE.marker in api.calls[0][2]["body"]
    assert reporter.decide(CASE, RUN, issue, comments).action == "comment"


@pytest.mark.parametrize("before,after,first_target", [
    (("open", "open"), ("closed", "open"), 12),
    (("closed", "open"), ("closed", "closed"), 30),
    (("open", "open"), ("open", "open"), 12),
])
def test_duplicate_bot_issues_dedupe_across_state_changes(before, after, first_target, monkeypatch, capsys):
    issues = [existing(before[0], number=12), existing(before[1], number=30)]
    api = FakeGitHub(issues)
    history = {12: [], 30: []}
    reads = []
    original_request = api.request
    def comments(number):
        reads.append(number)
        return history[number]
    def request(route, *, method="GET", data=None):
        response = original_request(route, method=method, data=data)
        if method == "POST" and route.endswith("/comments"):
            number = int(route.split("/")[1])
            history[number].append({"body": data["body"], "user": {"login": "github-actions[bot]"}})
        return response
    monkeypatch.setattr(api, "comments", comments)
    monkeypatch.setattr(api, "request", request)
    reporter.report(api, RUN, [receipt()])
    assert api.calls[-1][0] == f"issues/{first_target}/comments"
    for issue, state in zip(issues, after):
        issue["state"] = state
    api.calls.clear()
    capsys.readouterr()
    reporter.report(api, RUN, [receipt()])
    assert api.calls == [], "the same run must not comment or reopen a different duplicate"
    assert reads == [12, 30, 12, 30], "every matching issue's history must be read before selecting"
    output = capsys.readouterr().out
    assert '"action": "skip"' in output and "::warning" in output


@pytest.mark.parametrize("other_state", ["open", "closed"])
def test_rerun_reads_title_only_duplicate_history_after_case_marker_removed(other_state, monkeypatch, capsys):
    issues = [existing(number=12), existing(other_state, number=30)]
    api = FakeGitHub(issues)
    history = {12: [], 30: []}
    reads = []
    def comments(number):
        reads.append(number)
        return history[number]
    monkeypatch.setattr(api, "comments", comments)
    reporter.report(api, RUN, [receipt()])
    assert api.calls[-1][0:2] == ("issues/12/comments", "POST")
    history[12].append({"body": api.calls[-1][2]["body"], "user": {"login": "github-actions[bot]"}})
    issues[0]["body"] = "Case marker removed; exact title retained"
    api.calls.clear()
    capsys.readouterr()
    reporter.report(api, RUN, [receipt()])
    assert api.calls == [], "retained title must keep the already-reported duplicate in the match set"
    assert reads == [12, 30, 12, 30]
    output = capsys.readouterr().out
    assert '"action": "skip"' in output and "::warning" in output


def test_duplicate_receipts_and_variants_have_stable_distinct_identities():
    api = FakeGitHub()
    other = reporter.FlakyCase(CASE.journey, "copy@desktop-fast", "fail", "pass")
    reporter.report(api, RUN, [receipt(), receipt(), receipt(other)])
    assert len(api.calls) == 2
    assert CASE.marker != other.marker
    assert CASE.marker == reporter.FlakyCase(CASE.journey, CASE.case, "crashed", "known-bug").marker


@pytest.mark.parametrize("status", ["fail", "crashed", "pass", "known-bug"])
def test_failed_without_accepted_retry_or_clean_first_pass_files_nothing(status):
    api = FakeGitHub()
    reporter.report(api, RUN, [receipt(status=status)])
    assert api.calls == []


@pytest.mark.parametrize("value", [None, {}, {"rows": None}, {"rows": [None]},
    {"rows": [{"status": "passed-on-retry", "journey": "flow", "case": "case@phone-slow"}]},
    receipt(reporter.FlakyCase("copy", "copy@phone-slow", "fail", "fail")),
    receipt(reporter.FlakyCase("copy", "@someone", "fail", "pass")),
    receipt(reporter.FlakyCase("copy\n@someone", "copy@phone-slow", "fail", "pass"))])
def test_malformed_receipt_is_nonfatal_and_never_files(value, capsys):
    api = FakeGitHub()
    reporter.report(api, RUN, [value])
    assert api.calls == []
    assert "::warning" in capsys.readouterr().out


def test_bad_rows_do_not_discard_valid_siblings(capsys):
    good = receipt()["rows"][0]
    invalid = receipt(reporter.FlakyCase("copy", "@someone", "fail", "pass"))["rows"][0]
    data = {"rows": [None, good, invalid, {"status": "passed-on-retry"}]}
    assert reporter.recovered(data) == [CASE]
    output = capsys.readouterr().out
    assert output.count("::warning") == 3
    assert "@someone" not in output
    api = FakeGitHub()
    reporter.report(api, RUN, [data])
    assert api.calls[0][0:2] == ("issues", "POST")


@pytest.mark.parametrize("first,retry", [("crashed", "pass"), ("fail", "known-bug")])
def test_preserves_existing_runner_acceptance_semantics(first, retry):
    case = reporter.FlakyCase("copy", "(whole journey)" if first == "crashed" else CASE.case, first, retry)
    assert reporter.recovered(receipt(case)) == [case]


def test_api_failure_stays_nonfatal_and_does_not_expose_error(monkeypatch, capsys):
    api = FakeGitHub()
    def fail(*args, **kwargs):
        raise RuntimeError("DO NOT PUBLISH: API error details")
    monkeypatch.setattr(api, "request", fail)
    monkeypatch.setattr(reporter, "GitHub", lambda _: api)
    assert reporter.main(["--repository", RUN.repository, "--run-id", str(RUN.id)]) == 0
    output = capsys.readouterr().out
    assert "::warning" in output and "DO NOT PUBLISH" not in output


def test_one_failed_write_does_not_suppress_another_case(monkeypatch, capsys):
    api = FakeGitHub()
    original = api.request
    def fail_one(route, **kwargs):
        if kwargs["data"]["title"].startswith("Flaky UI journey: copy /"):
            raise RuntimeError("API unavailable")
        return original(route, **kwargs)
    monkeypatch.setattr(api, "request", fail_one)
    reporter.report(api, RUN, [receipt(), receipt(reporter.FlakyCase("other", CASE.case, "fail", "pass"))])
    assert len(api.calls) == 1
    assert "::warning" in capsys.readouterr().out


@pytest.mark.parametrize("key,value", [("event", "pull_request"), ("event", "workflow_dispatch"),
    ("head_branch", "topic"), ("name", "CI JavaScript"), ("path", ".github/workflows/ci-frontend.yml"),
    ("head_repository", {"full_name": "other/project"})])
def test_non_main_push_sources_are_rejected(key, value):
    assert reporter.eligible_run(RUN.repository, RUN.id, {**METADATA, key: value}) is None


def test_dry_run_uses_real_decisions_but_never_writes(monkeypatch, capsys):
    api = FakeGitHub([existing("closed")])
    monkeypatch.setattr(reporter, "GitHub", lambda _: api)
    assert reporter.main(["--repository", RUN.repository, "--run-id", str(RUN.id), "--dry-run"]) == 0
    assert [method for _, method, _ in api.calls] == ["GET"]
    assert '"action": "reopen"' in capsys.readouterr().out


def test_local_receipts_cannot_be_used_for_public_writes(tmp_path, monkeypatch, capsys):
    def unexpected_api(_):
        pytest.fail("must not contact GitHub for a writable local-receipt invocation")
    monkeypatch.setattr(reporter, "GitHub", unexpected_api)
    assert reporter.main(["--repository", RUN.repository, "--run-id", str(RUN.id),
                          "--receipts", str(tmp_path)]) == 0
    assert "::warning" in capsys.readouterr().out


def archive(receipt_data=None):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as data:
        if receipt_data is not None:
            data.writestr("summary.json", json.dumps(receipt_data))
        data.writestr("attempt-1/journeys/copy/summary.json", "untrusted nested summary")
        data.writestr("../../not-extracted", "untrusted path")
    return output.getvalue()


def test_artifacts_use_reusable_workflow_names_latest_id_and_only_root_receipt(monkeypatch):
    api = reporter.GitHub(RUN.repository)
    calls = []
    def request(route, **kwargs):
        calls.append((route, kwargs))
        if "artifacts?" in route:
            return [{"artifacts": [{"name": "ui-journeys-1", "id": 1, "expired": False},
                                   {"name": "unrelated", "id": 9}]},
                    {"artifacts": [{"name": "ui-journeys-1", "id": 2, "expired": False}]}]
        assert route == "actions/artifacts/2/zip" and kwargs == {"binary": True}
        return archive(receipt())
    monkeypatch.setattr(api, "request", request)
    assert list(api.receipts(RUN.id)) == [{**receipt(), "shell": ""}]
    assert len(calls) == 2
    assert calls[0][1] == {"pages": True}


def test_phone_app_artifacts_are_read_as_their_own_cases(monkeypatch, tmp_path):
    api = reporter.GitHub(RUN.repository)
    # A desktop receipt cannot claim the phone app; the artifact's name decides.
    claims = {**receipt(), "shell": reporter.PHONE_APP}
    monkeypatch.setattr(api, "request", lambda route, **kwargs:
        [{"artifacts": [{"name": "ui-journeys-1", "id": 1, "expired": False},
                        {"name": "phone-journeys-3", "id": 2, "expired": False}]}]
        if "artifacts?" in route else archive(claims if route.endswith("/1/zip") else receipt()))
    desktop, phone = list(api.receipts(RUN.id))
    assert (desktop["shell"], phone["shell"]) == ("", reporter.PHONE_APP)
    (web,), (app,) = reporter.recovered(desktop), reporter.recovered(phone)
    # The same case id in the web UI and in the phone app: two cases, counted apart.
    assert (web.journey, web.case) == (app.journey, app.case) and web.marker != app.marker
    assert web == CASE and "phone app" in app.title and "phone app" not in web.title
    api = FakeGitHub()
    reporter.report(api, RUN, [desktop, phone])
    bodies = [data["body"] for route, method, data in api.calls if route == "issues"]
    assert len(bodies) == 2 and sum("Shell: the phone app" in body for body in bodies) == 1
    for name in ("ui-journeys-1", "phone-journeys-2"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "summary.json").write_text(json.dumps(receipt()))
    assert sorted(item["shell"] for item in reporter.local_receipts(tmp_path)) == ["", reporter.PHONE_APP]


def test_gh_transport_is_bounded_paginated_and_uses_json_stdin_not_shell(monkeypatch):
    calls = []
    def command(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout=b'[[{"body":"old"}], [{"body":"new"}]]')
    monkeypatch.setattr(reporter.subprocess, "run", command)
    api = reporter.GitHub(RUN.repository)
    assert api.comments(17) == [{"body": "old"}, {"body": "new"}]
    assert calls[0][0][-2:] == ["--paginate", "--slurp"]
    assert calls[0][1]["timeout"] == 45 and "shell" not in calls[0][1]
    api.request("issues", method="POST", data={"body": "$(not a shell command)"})
    assert json.loads(calls[-1][1]["input"]) == {"body": "$(not a shell command)"}
    assert calls[-1][0][-2:] == ["--input", "-"]


@pytest.mark.parametrize("crash_first", [False, True])
def test_existing_producer_writes_consumable_recovered_receipt(crash_first, tmp_path, monkeypatch, capsys):
    """Drive exact-case AND whole-file retry_failed -> write_receipt -> recovered."""
    first = [{"name": "copy.journey.mjs", "code": 1, "seconds": 1, "log": "logs/copy.log",
              "cases": None if crash_first else [{"id": CASE.case, "status": "fail", "detail": "first error"}],
              "error": "first attempt crashed"}]
    weights = tmp_path / "weights.json"
    weights.write_text(json.dumps({"seconds": {"copy.journey.mjs": 1}}))
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    def retry_command(argv, env, log, timeout):
        path = Path(env["JOURNEY_OUT"]) / "copy"
        path.mkdir(parents=True)
        (path / "summary.json").write_text(json.dumps({"journey": "copy", "cases": [
            {"id": CASE.case, "status": "pass", "ok": True}]}))
        return 0, 1.0
    monkeypatch.setattr(journey_retry.time, "monotonic", lambda: 1.0)
    data = journey_retry.retry_failed(first, tmp_path, {}, retry_command, directory=tmp_path,
        timeout=60, started=0, alive=lambda: True, weights_path=weights)
    journey_retry.write_receipt(tmp_path, data)
    assert "::warning title=UI journey passed on retry::" in capsys.readouterr().out
    expected = reporter.FlakyCase("copy", "(whole journey)" if crash_first else CASE.case,
                                 "crashed" if crash_first else "fail", "pass")
    assert reporter.recovered(json.loads((tmp_path / "summary.json").read_text())) == [expected]


def test_all_real_journey_case_ids_are_reportable(tmp_path):
    """--list plans actual cases without Playwright, an app, or a data directory."""
    root = Path(__file__).resolve().parents[2]
    journeys = sorted((root / "frontend/tests/journeys").glob("*.journey.mjs"))
    assert journeys
    for path in journeys:
        result = subprocess.run(["node", str(path), "--list"], cwd=root,
            env={**os.environ, "JOURNEY_ONLY": "", "DEVLOOP_STATUS": str(tmp_path / "must-not-read-status.json")},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10, check=True)
        ids = result.stdout.splitlines()
        assert ids, path.name
        journey = path.name.removesuffix(".journey.mjs")
        data = {"rows": [{"journey": journey, "case": id, "status": "passed-on-retry",
                          "attempts": [{"status": "fail"}, {"status": "pass"}]} for id in ids]}
        assert [case.case for case in reporter.recovered(data)] == ids, path.name


# --- Occurrence threshold: one retry is recorded in the ledger, not reported ---

DEFAULT_THRESHOLD = reporter.THRESHOLD
NOW = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)
BOT = {"login": "github-actions[bot]"}
LEDGER = 900


@pytest.fixture
def ledger_threshold(monkeypatch, report_every_occurrence):
    assert DEFAULT_THRESHOLD == 3 and reporter.WINDOW_DAYS == 14
    monkeypatch.setattr(reporter, "THRESHOLD", DEFAULT_THRESHOLD)


def stamp(days_ago):
    return (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def seen(run_id, days_ago=1, case=CASE, user=BOT):
    """A ledger comment recording `case` in an earlier main run."""
    run = reporter.Run(RUN.repository, run_id, RUN.commit)
    return {"body": reporter.ledger_comment(run, [case]), "created_at": stamp(days_ago), "user": user}


class LedgerGitHub(FakeGitHub):
    def __init__(self, issues=(), ledger=(), *, has_ledger=True, **kwargs):
        ledger_issue = {"number": LEDGER, "state": "closed", "title": reporter.LEDGER_TITLE,
                        "body": reporter.LEDGER_BODY, "user": BOT}
        super().__init__([*issues, *([ledger_issue] if has_ledger else [])], **kwargs)
        self.ledger = list(ledger)
        self.since = []

    def comments(self, number, since=""):
        if number in {LEDGER, LEDGER + 1}:
            self.since.append(since)
            return [entry for entry in self.ledger if not entry["created_at"] or entry["created_at"] >= since]
        return self.history

    def request(self, route, *, method="GET", data=None):
        response = super().request(route, method=method, data=data)
        if route == "issues" and data["title"] == reporter.LEDGER_TITLE:
            response["number"] = LEDGER + 1
        return response

    def writes(self):
        return [(route, method) for route, method, _ in self.calls]


RECORD = (f"issues/{LEDGER}/comments", "POST")


def test_first_occurrences_are_recorded_and_the_third_run_opens_the_issue(ledger_threshold):
    api = LedgerGitHub()
    reporter.report(api, RUN, [receipt()], now=NOW)
    assert api.writes() == [RECORD]
    body = api.calls[0][2]["body"]
    assert reporter.run_marker(CASE, RUN) in body and RUN.url in body and CASE.case in body
    assert CASE.marker not in body, "a ledger comment must not look like a case issue"
    assert "DO NOT PUBLISH" not in body and "private-detail" not in body
    assert api.since == [stamp(reporter.WINDOW_DAYS)]

    api = LedgerGitHub(ledger=[seen(399)])
    reporter.report(api, RUN, [receipt()], now=NOW)
    assert api.writes() == [RECORD]

    api = LedgerGitHub(ledger=[seen(398, 13), seen(399)])
    reporter.report(api, RUN, [receipt()], now=NOW)
    assert api.writes() == [RECORD, ("issues", "POST")]
    assert api.calls[1][2]["title"] == CASE.title
    assert reporter.run_marker(CASE, RUN) in api.calls[1][2]["body"]


@pytest.mark.parametrize("ledger", [
    pytest.param([seen(398, 15), seen(399, 15)], id="outside-the-window"),
    pytest.param([seen(398, user={"login": "someone-else"}), seen(399, user=None)], id="not-the-bot"),
    pytest.param([seen(399), seen(399)], id="same-run-twice"),
    pytest.param([seen(398, case=reporter.FlakyCase("copy", "copy@desktop-slow", "fail", "pass")),
                  seen(399)], id="another-case"),
    pytest.param([{**seen(398), "created_at": None}, seen(399)], id="undated"),
])
def test_only_the_bots_own_recent_distinct_runs_of_the_case_count(ledger, ledger_threshold):
    api = LedgerGitHub(ledger=ledger)
    reporter.report(api, RUN, [receipt()], now=NOW)
    assert api.writes() == [RECORD]


@pytest.mark.parametrize("closed_days_ago,reopens", [(1, False), (5, True)])
def test_closed_issue_reopens_only_after_enough_runs_since_it_was_closed(closed_days_ago, reopens, ledger_threshold):
    issue = {**existing("closed"), "closed_at": stamp(closed_days_ago)}
    api = LedgerGitHub([issue], [seen(398, 3), seen(399, 2)])
    reporter.report(api, RUN, [receipt()], now=NOW)
    expected = [RECORD, ("issues/17", "PATCH"), ("issues/17/comments", "POST")] if reopens else [RECORD]
    assert api.writes() == expected
    if reopens:
        assert "came back" in api.calls[-1][2]["body"]


def test_rerun_finishes_a_report_whose_issue_write_failed(ledger_threshold):
    api = LedgerGitHub(ledger=[seen(398), seen(399), seen(RUN.id, 0)])
    reporter.report(api, RUN, [receipt()], now=NOW)
    assert api.writes() == [("issues", "POST")]


@pytest.mark.parametrize("stranger", [False, True])
def test_missing_ledger_is_created_closed_and_used(stranger, ledger_threshold):
    forged = {"number": 5, "state": "open", "title": reporter.LEDGER_TITLE, "body": reporter.LEDGER_BODY,
              "user": {"login": "someone-else"}}
    api = LedgerGitHub([forged] if stranger else [], has_ledger=False)
    reporter.report(api, RUN, [receipt()], now=NOW)
    assert api.writes() == [("issues", "POST"), (f"issues/{LEDGER + 1}", "PATCH"),
                            (f"issues/{LEDGER + 1}/comments", "POST")]
    assert reporter.LEDGER_MARKER in api.calls[0][2]["body"] and api.calls[0][2]["labels"] == []
    assert api.calls[1][2] == {"state": "closed", "state_reason": "not_planned"}


def test_ledger_comments_are_chunked_and_read_since_the_window(ledger_threshold, monkeypatch):
    cases = [reporter.FlakyCase("copy", f"case-{index}@phone-slow", "fail", "pass")
             for index in range(reporter.LEDGER_CHUNK * 2 + 1)]
    api = LedgerGitHub()
    reporter.report(api, RUN, [receipt(case) for case in cases], now=NOW)
    assert api.writes() == [RECORD] * 3
    recorded = "".join(data["body"] for _, _, data in api.calls)
    assert all(recorded.count(reporter.run_marker(case, RUN)) == 1 for case in cases)

    routes = []
    transport = reporter.GitHub(RUN.repository)
    monkeypatch.setattr(transport, "request", lambda route, **kwargs: routes.append(route) or [[]])
    transport.comments(LEDGER, since=stamp(14))
    transport.comments(17)
    assert routes == [f"issues/{LEDGER}/comments?per_page=100&since={stamp(14)}", "issues/17/comments?per_page=100"]

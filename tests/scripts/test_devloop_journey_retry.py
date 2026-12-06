"""The CI entry point, with real summary files but no browser/database required."""
from __future__ import annotations

import sys

import pytest

if sys.platform == "win32":
    pytest.skip('The devloop is Linux/macOS only: it relies on os.getuid, O_NOFOLLOW, fcntl and SIGHUP', allow_module_level=True)

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.devloop import ci


def case(id="copy@desktop-fast", status="fail", error="first error"):
    return {"id": id, "status": status, "ok": status != "fail", "ms": 11_170,
            "error": error if status == "fail" else None, "anomalies": [],
            "knownBug": "known bug #123" if status == "known-bug" else None}


@pytest.fixture
def driver(tmp_path, monkeypatch):
    calls, instances = [], []
    out = tmp_path / "out"
    summary = tmp_path / "job.md"
    outputs = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    # CI must clear this inherited developer filter, not run a partial shard.
    monkeypatch.setenv("JOURNEY_ONLY", "a developer's substring")
    files = ["flow.journey.mjs", "other.journey.mjs"]
    monkeypatch.setattr(ci, "plan", lambda _, only=None, parts=None: [files if only is None else only, [], [], []])
    weights = tmp_path / "weights.json"
    weights.write_text(json.dumps({"seconds": {name: 10 for name in files}}))
    monkeypatch.setattr(ci, "WEIGHTS", weights)

    class Instance:
        def __init__(self, out, ttl, *, fake_antigravity):
            instances.append(self)
            self.fake_antigravity = fake_antigravity
            self.status = tmp_path / "status.json"
            self.stopped = False

        def wait_ready(self, timeout):
            return None

        def alive(self):
            return True

        def down(self):
            self.stopped = True

    monkeypatch.setattr(ci, "DevInstance", Instance)

    real_command = ci.run_command

    def run(first, second=None, *, opt=True, only=None, real_retry=False, command_timeout=None, parts=None,
            shard="1/4", phone=None):
        def command(argv, env, log, timeout):
            assert not instances[0].stopped  # same live instance on both attempts
            attempt = 2 if "attempt-2" in str(log) else 1
            name = Path(argv[1]).name
            selected = [a.removeprefix("--case=") for a in argv[2:]]
            calls.append((attempt, name, selected, timeout, env.copy()))
            if attempt == 2 and real_retry:
                return real_command([sys.executable, *argv[1:]], env, log, timeout)
            responses = first if attempt == 1 else second
            rows = responses.get(name, [case("untouched@phone-slow", "pass")])
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text(f"attempt {attempt} process error\n")
            if rows is None:  # process died before writing a summary
                return 2, 1.0
            journey = name.removesuffix(".journey.mjs")
            directory = Path(env["JOURNEY_OUT"]) / journey
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "summary.json").write_text(json.dumps({
                "journey": journey, "cases": rows, "finishedAt": "2026-11-02T00:00:00Z"}))
            for row in rows:
                verdict = "KNOWN BUG #123" if row["status"] == "known-bug" else row["status"].upper()
                (directory / f"{row['id']}.txt").write_text(
                    f"# {row['id']}  {verdict}  (11170ms)\n"
                    f"attempt {attempt}: {row['error'] or row['status']}\n")
            return (1 if any(not r["ok"] for r in rows) else 0), 11.17

        monkeypatch.setattr(ci, "run_command", command)
        argv = ["journeys", "--shard", shard, "--out", str(out)]
        if opt:
            argv.append("--retry-failures")
        if only is not None:
            argv.extend(["--only", only])
        if command_timeout is not None:
            argv.extend(["--journey-timeout", str(command_timeout)])
        if parts is not None:
            argv.extend(["--parts", json.dumps(parts)])
        if phone is not None:
            argv.extend(["--phone", json.dumps(phone)])
        code = ci.main(argv)
        return code

    return run, calls, out, summary, outputs, instances


# The matrix job's assignment: flow.journey.mjs split in two. This shard runs
# part 1. Its ids came from the plan job, in whatever order: the shard never
# re-lists or re-slices them.
PARTS = {"flow.journey.mjs#1/2": ["c@phone-slow", "a@desktop-fast"], "flow.journey.mjs#2/2": ["b@desktop-fast"]}
MINE = PARTS["flow.journey.mjs#1/2"]


def test_warning_escapes_workflow_commands(driver, capsys):
    run, *_ = driver
    id = "copy%\n::error::injected@desktop-fast"
    assert run({"flow.journey.mjs": [case(id)]},
               {"flow.journey.mjs": [case(id, "pass")]}) == 0
    warnings = [s for s in capsys.readouterr().out.splitlines() if s.startswith("::warning")]
    assert len(warnings) == 1 and "copy%25%0A::error::injected" in warnings[0]


@pytest.mark.parametrize("budget_source", ["earlier-retry", "shard-cutoff", "command-timeout"])
def test_account_switch_retry_skips_before_provisioning(driver, monkeypatch, budget_source):
    from scripts.devloop import journey_retry as retry

    run, calls, out, summary, outputs, _ = driver
    name = "claude-account-switch.journey.mjs"
    earlier = "other.journey.mjs"
    files = [earlier, name] if budget_source == "earlier-retry" else [name]
    monkeypatch.setattr(ci, "plan", lambda _: [files, [], [], []])
    phase_start = 1318.5 if budget_source == "shard-cutoff" else 0
    clock = iter([0, phase_start, phase_start, 178.5] if budget_source == "earlier-retry"
                 else [0, phase_start])
    monkeypatch.setattr(retry, "time", SimpleNamespace(monotonic=lambda: next(clock, phase_start)))
    assert run({name: [case(error="original account failure")], earlier: [case()]},
               {name: [case(status="pass")], earlier: [case(status="pass")]},
               command_timeout=1.5 if budget_source == "command-timeout" else None) == 1
    assert not any(attempt == 2 and file == name for attempt, file, *_ in calls)
    receipt = json.loads((out / "summary.json").read_text())
    row = next(row for row in receipt["rows"] if row["journey"] == "claude-account-switch")
    assert row["status"] == "fail" and len(row["attempts"]) == 1
    assert "1.5s available" in row["retry_skipped"]
    assert row["retry_skipped"] in summary.read_text()
    assert "original account failure" in summary.read_text()
    assert receipt["retried"] == (1 if budget_source == "earlier-retry" else 0)
    assert outputs.exists() == (budget_source == "earlier-retry")

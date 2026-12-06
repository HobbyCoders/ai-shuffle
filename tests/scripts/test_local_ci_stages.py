"""Full gate checkpoints preserve coverage and never attest a partial pass."""
import argparse
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import local_ci as ci
import local_ci_stages as stages


@pytest.fixture
def gate(tmp_path, monkeypatch):
    monkeypatch.delenv("LOCAL_CI_CONTAINER_PG", raising=False)
    monkeypatch.delenv("LOCAL_CI_CONTAINER_PRESSURE", raising=False)
    calls = []
    monkeypatch.setattr(ci, "ROOT", tmp_path)
    monkeypatch.setattr(ci, "records_path", lambda: tmp_path / "git/passes.json")
    monkeypatch.setattr(ci, "clean_checkout", lambda: True)
    monkeypatch.setattr(ci, "git", lambda *a: "revision")
    monkeypatch.setattr(ci, "tree_of", lambda *a: "tree")
    monkeypatch.setattr(ci, "resolve_base", lambda **kw: "public/main")
    monkeypatch.setattr(ci, "fetch_base", lambda *a, **kw: None)
    monkeypatch.setattr(ci, "attest_update_reach", lambda *a: calls.append("reach"))
    monkeypatch.setattr(ci, "attest", lambda state, *a: calls.append(state))
    monkeypatch.setattr(ci, "security_check", lambda *a, **kw: calls.append("security"))
    monkeypatch.setattr(ci, "backend", lambda ctx: calls.append(("backend", ctx.backend_selected)))
    monkeypatch.setattr(ci, "run_suites", lambda mode, only, python: (calls.append(only[0]) or (only, [], [])))
    monkeypatch.setattr(ci, "save_record", lambda *a: calls.append("record"))
    monkeypatch.setattr(ci, "run", lambda argv, **kw: calls.append(("command", argv)))
    monkeypatch.setattr(ci, "MAP_PATH", tmp_path / "map.json.gz")
    monkeypatch.setattr(ci, "SUITES", [ci.Suite("backend", [], ci.backend, ""),
                                      ci.Suite("fluid", [], lambda ctx: None, "")])
    monkeypatch.setattr(stages, "BACKEND_BATCH_SIZE", 1)
    tests = tmp_path / "tests/core"
    tests.mkdir(parents=True)
    for name in ["a", "b"]:
        (tests / f"test_{name}.py").write_text("def test_ok(): pass")
    return calls, argparse.Namespace(attest=True, strict_audit=False, restart=False, budget=0)


def step(args):
    return stages.run_step(ci, args, sys.executable, "revision")


def test_full_gate_only_records_and_attests_after_every_stage(gate):
    calls, args = gate
    for _ in range(4):  # security, two backend batches, fluid
        assert step(args) == 0
        assert "success" not in calls and "record" not in calls
    assert step(args) == 0
    assert calls.count("success") == calls.count("record") == 1
    assert ("backend", ["tests/core/test_b.py"]) in calls
    assert ("backend", ["tests/core/test_a.py"]) in calls
    assert "fluid" in calls
    before = list(calls)
    assert step(args) == 0
    assert calls.count("success") == 1
    # The update-reach recheck runs in local_ci.attest_preflight, before this.
    assert calls[len(before):] == []


@pytest.mark.parametrize("optin", ["LOCAL_CI_CONTAINER_PG", "LOCAL_CI_CONTAINER_PRESSURE"])
@pytest.mark.parametrize("initially_enabled", [False, True])
def test_completed_gate_does_not_reuse_different_container_optins(gate, monkeypatch, optin, initially_enabled):
    calls, args = gate
    if initially_enabled:
        monkeypatch.setenv(optin, "1")
    for _ in range(5):
        assert step(args) == 0
    assert stages.completed(ci, args, sys.executable, "revision")

    if initially_enabled:
        monkeypatch.delenv(optin)
    else:
        monkeypatch.setenv(optin, "1")
    assert not stages.completed(ci, args, sys.executable, "revision")
    before = len(calls)
    assert step(args) == 0
    assert calls[before:] == ["pending", "security"]
    state = json.loads(ci.records_path().with_name("full-stages.json").read_text())
    assert state["completed"] == ["security"]


def test_failed_stage_retries_without_replaying_successes(gate, monkeypatch):
    calls, args = gate
    step(args)
    def fail(ctx):
        raise ci.Failure("test failed")
    monkeypatch.setattr(ci, "backend", fail)
    with pytest.raises(ci.Failure, match="test failed"):
        step(args)
    state = json.loads(ci.records_path().with_name("full-stages.json").read_text())
    assert state["completed"] == ["security"]
    assert "failure" in calls and "success" not in calls
    monkeypatch.setattr(ci, "backend", lambda ctx: calls.append("retried"))
    step(args)
    assert calls.count("security") == 1
    assert calls.count("retried") == 1


@pytest.mark.parametrize("changed", ["revision", "tree", "workers", "audit", "python", "restart", "plan"])
def test_changed_identity_starts_new_receipts(gate, monkeypatch, changed):
    calls, args = gate
    step(args)
    old = json.loads(ci.records_path().with_name("full-stages.json").read_text())
    python = sys.executable
    revision = "revision"
    if changed == "revision":
        revision = "new-revision"
        monkeypatch.setattr(ci, "git", lambda *a: revision)
    elif changed == "tree":
        monkeypatch.setattr(ci, "tree_of", lambda *a: "new-tree")
    elif changed == "workers":
        monkeypatch.setattr(ci, "WORKERS", "2" if ci.WORKERS == "1" else "1")
    elif changed == "audit":
        args.strict_audit = True
    elif changed == "python":
        python = "/different/python"
    elif changed == "restart":
        args.restart = True
    elif changed == "plan":
        monkeypatch.setattr(stages, "BACKEND_BATCH_SIZE", 2)
    stages.run_step(ci, args, python, revision)
    state = json.loads(ci.records_path().with_name("full-stages.json").read_text())
    assert state["completed"] == ["security"]
    assert state["hits"] != old["hits"]
    assert calls.count("security") == 2


def test_mid_stage_edit_cannot_get_receipt(gate, monkeypatch):
    calls, args = gate
    monkeypatch.setattr(ci, "security_check", lambda *a: monkeypatch.setattr(ci, "clean_checkout", lambda: False))
    with pytest.raises(ci.Failure, match="Checkout changed"):
        step(args)
    state = json.loads(ci.records_path().with_name("full-stages.json").read_text())
    assert state["completed"] == []
    assert "success" not in calls


def test_backend_batches_cover_exact_original_files():
    batches = stages.backend_batches(ci)
    files = [f for batch in batches for f in batch]
    expected = {p.relative_to(ci.ROOT).as_posix() for d in ci.FAST_SUBSET
                for p in (ci.ROOT / d).rglob("test_*.py")}
    expected.update(p.relative_to(ci.ROOT).as_posix() for p in (ci.ROOT / "tests").glob("test_*.py"))
    expected.difference_update([*ci.FAST_SUBSET_EXCLUDED, "tests/test_scan_blocking_db.py"])
    assert set(files) == expected
    assert len(files) == len(set(files))
    assert all(len(batch) <= stages.BACKEND_BATCH_SIZE for batch in batches)


@pytest.fixture
def clock(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(stages, "_clock", lambda: now[0])
    return now


def _timed(calls, clock, name, seconds):
    def fake(*args, **kwargs):
        clock[0] += seconds
        calls.append(name if name != "backend" else ("backend", args[0].backend_selected))
        return None
    return fake


def test_full_attest_accepts_a_completed_stage_set(gate, monkeypatch):
    calls, args = gate
    args.attest, args.budget = False, 40
    step(args)
    ran = len(calls)
    monkeypatch.setattr(ci, "attest_preflight", lambda revision, **kw: calls.append("preflight"))
    monkeypatch.setattr(ci, "python_preflight", lambda python: None)
    monkeypatch.setattr(ci, "choose_python", lambda: sys.executable)
    assert ci.main(["full", "--attest"]) == 0
    assert calls[ran:] == ["preflight", "success"]


def test_full_attest_without_completed_stages_runs_the_suites(gate, monkeypatch):
    calls, _ = gate
    monkeypatch.setattr(ci, "attest_preflight", lambda revision, **kw: calls.append("preflight"))
    monkeypatch.setattr(ci, "python_preflight", lambda python: None)
    monkeypatch.setattr(ci, "choose_python", lambda: sys.executable)
    monkeypatch.setattr(ci, "run_suites", lambda mode, only, python: (calls.append(("suites", mode)) or ([], [], [])))
    assert ci.main(["full", "--attest"]) == 0
    assert calls[:3] == ["preflight", "pending", "security"]
    assert ("suites", "full") in calls and calls[-1] == "success"


# --- budgets shorter than a stage: shards, deadlines and interruptions -------

MINUTE = 60.0


class Simulated:
    """A fake machine: suites cost simulated seconds and stop at the stage deadline."""

    def __init__(self, monkeypatch, tmp_path, calls, fluid_costs, desktop=12 * MINUTE, batch=10 * MINUTE):
        self.calls, self.now, self.tmp_path = calls, [0.0], tmp_path
        self.fluid_costs = fluid_costs
        self.fluid_ran: list[str] = []
        monkeypatch.setattr(stages, "_clock", lambda: self.now[0])
        monkeypatch.setattr(stages, "_wall", lambda: 1_000_000 + self.now[0])
        unit = tmp_path / "fluid/tests/unit"
        unit.mkdir(parents=True)
        for name in fluid_costs:
            (tmp_path / name).write_text("def test_ok(): pass")
        monkeypatch.setattr(ci, "security_check", lambda *a, **kw: self.spend("security", 1 * MINUTE))
        monkeypatch.setattr(ci, "backend", lambda ctx: self.spend(("backend", ctx.backend_selected), batch))
        monkeypatch.setattr(ci, "run_suites", lambda mode, only, python: (
            self.spend(only[0], desktop) or (only, [], [])))
        monkeypatch.setattr(ci, "SUITES", [ci.Suite("backend", [], ci.backend, ""),
                                          ci.Suite("fluid", [], self.fluid, ""),
                                          ci.Suite("desktop", [], lambda ctx: None, "")])

    def spend(self, what, seconds):
        left = stages.remaining()
        if left is not None and seconds > left:
            self.now[0] += max(left, 0)
            raise ci.OutOfTime("simulated deadline")
        self.now[0] += seconds
        self.calls.append(what)

    def fluid(self, ctx):
        files = ctx.backend_selected or sorted(self.fluid_costs)
        self.spend(("fluid", tuple(files)), sum(self.fluid_costs[f] for f in files))
        self.fluid_ran.extend(files)

    def drive(self, args, capsys, limit=12):
        """Repeat the documented command until COMPLETE, as a Monitor-driven session would."""
        outputs = []
        for _ in range(limit):
            began = self.now[0]
            assert step(args) == 0
            assert self.now[0] - began <= args.budget * MINUTE  # never past one budget
            outputs.append(capsys.readouterr().out)
            if "COMPLETE" in outputs[-1]:
                return outputs
        raise AssertionError("the staged gate did not finish: " + "\n".join(outputs))


def _fluid(costs_in_minutes):
    return {f"fluid/tests/unit/test_f{i:02}.py": minutes * MINUTE for i, minutes in enumerate(costs_in_minutes)}


def _state():
    return json.loads(ci.records_path().with_name("full-stages.json").read_text())


def _times():
    return json.loads((ci.MAP_PATH.parent / "full-stage-times.json").read_text())


class Killed(BaseException):
    """An uncatchable stop (SIGKILL, TerminateProcess): no handler or finally runs."""


def test_attest_refuses_receipts_that_do_not_cover_the_tree(gate, monkeypatch, tmp_path, capsys):
    calls, args = gate
    args.attest, args.budget = False, 40
    sim = Simulated(monkeypatch, tmp_path, calls, _fluid([5] * 4))
    (ci.MAP_PATH.parent / "full-stage-times.json").write_text(json.dumps({"fluid": 3600}))
    sim.drive(args, capsys)
    path = ci.records_path().with_name("full-stages.json")
    state = _state()
    state["shards"]["fluid"][0]["files"].pop()  # a test file no receipt covers
    path.write_text(json.dumps(state))
    args.attest = True
    with pytest.raises(ci.Failure, match="do not cover its 4 test files exactly once"):
        step(args)
    assert "success" not in calls

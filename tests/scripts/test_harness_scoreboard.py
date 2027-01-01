"""The scoreboard's rules: equal arms, neutral task choice, honest verdicts."""
import copy
import json
import os
import subprocess
import sys

import pytest

from scripts.harness_scoreboard import bugs, bundle, report

CONFIG = bundle.load_config()
ARMS = [a["id"] for a in CONFIG["arm"]]


def _row(task, arm, solved, *, cost=0.01, seconds=60.0, valid=True):
    return {"task": task, "arm": arm, "solved": solved, "valid": valid, "cost": cost, "seconds": seconds,
            "input_tokens": 1000, "cached_tokens": 500, "output_tokens": 100, "error": None, "trial": "t"}


def test_every_arm_runs_the_same_model_at_the_same_effort():
    agents = bundle.agent_configs(CONFIG)
    assert {(a["model_name"], a["kwargs"]["reasoning_effort"]) for a in agents.values()} == {
        (CONFIG["model"]["id"], CONFIG["model"]["effort"])}
    assert len({json.dumps(a, sort_keys=True) for a in agents.values()}) == len(ARMS)


def test_prices_match_the_ones_fluid_uses():
    from fluid.providers.pricing import resolve_price

    price = resolve_price(CONFIG["model"]["id"].split("/")[-1])
    assert (CONFIG["model"]["input"], CONFIG["model"]["cached_input"], CONFIG["model"]["output"]) == (
        price.input, price.cached_input, price.output)


def test_bug_reports_do_not_point_at_the_fix():
    for bug in bugs.load():
        assert bug["fix"][:7] not in bug["report"] and "#" not in bug["report"], bug["id"]
        assert bug["tests"] and all(t.startswith("tests/") for t in bug["tests"])


def test_the_task_image_cannot_swap_the_fluid_under_test():
    assert "ENV PYTHONPATH" not in bugs.DOCKERFILE and "'/app\\n/app/fluid\\n'" in bugs.DOCKERFILE


def test_the_pilot_job_holds_every_arm_and_task_once():
    tasks = bundle.pilot_tasks(CONFIG)
    assert tasks == bundle.pilot_tasks(CONFIG)
    job = bundle.job_config(CONFIG, tasks, 1)
    assert len(job["agents"]) == len(ARMS)
    assert [t["path"] for t in job["tasks"]] == [f"tasks/{b['id']}" for b in bugs.load()]
    [public] = job["datasets"]
    # Harbor matches nothing without the prefix.
    assert len(public["task_names"]) == CONFIG["public"]["pilot_tasks"]
    assert all(name.startswith("terminal-bench/") for name in public["task_names"])


def test_the_full_run_takes_tasks_that_separate_and_ignores_who_solved_them():
    config = copy.deepcopy(CONFIG)
    config["run"]["full_tasks"] = 2
    results = {"all": 4, "none": 0, "half": 2, "one": 1, "broken": 2}
    rows = [_row(task, arm, i < wins) for task, wins in results.items() for i, arm in enumerate(ARMS)]
    rows[-1]["valid"] = False
    mirrored = [{**r, "arm": ARMS[-1 - ARMS.index(r["arm"])]} for r in rows]
    chosen = bundle.full_tasks(config, rows)
    assert chosen["public"] == ["half", "one"]
    assert bundle.full_tasks(config, mirrored) == chosen


def _trial(tmp_path, name, agent, *, reward=1.0, output=100, valid=True):
    folder = tmp_path / name
    folder.mkdir()
    folder.joinpath("result.json").write_text(json.dumps({
        "trial_name": name, "task_name": "terminal-bench/fix-git", "config": {"agent": agent}, "reward_valid": valid,
        "agent_result": {"n_input_tokens": 1_000_000, "n_cache_tokens": 400_000, "n_output_tokens": output},
        "verifier_result": {"rewards": {"reward": reward}}, "exception_info": None,
        "agent_execution": {"started_at": "2027-01-01T00:00:00Z", "finished_at": "2027-01-01T00:01:30Z"}}))


def test_rows_are_priced_from_tokens_and_a_silent_model_is_a_broken_run(tmp_path):
    agents = bundle.agent_configs(CONFIG)
    _trial(tmp_path, "a", agents["fluid-code"])
    _trial(tmp_path, "b", agents["fluid-tools"], output=0, reward=0.0)
    _trial(tmp_path, "c", agents["codex"], valid=False)
    a, b, c = report.read_rows(tmp_path, CONFIG)
    price = CONFIG["model"]
    assert (a["arm"], a["task"], a["solved"], a["valid"], a["seconds"]) == ("fluid-code", "fix-git", True, True, 90)
    assert a["cost"] == pytest.approx(0.6 * price["input"] + 0.4 * price["cached_input"] + 1e-4 * price["output"])
    assert (b["arm"], b["valid"], c["valid"]) == ("fluid-tools", False, False)


def test_a_trial_from_other_settings_is_refused(tmp_path):
    agent = copy.deepcopy(bundle.agent_configs(CONFIG)["codex"])
    agent["kwargs"]["reasoning_effort"] = "high"
    _trial(tmp_path, "a", agent)
    with pytest.raises(ValueError, match="no arm"):
        report.read_rows(tmp_path, CONFIG)


def test_verdicts_need_an_interval_that_excludes_no_change():
    rows = []
    for i in range(20):
        rows += [_row(f"t{i}", "codex", i % 2 == 0, cost=0.02), _row(f"t{i}", "pi", True, cost=0.01),
                 _row(f"t{i}", "fluid-tools", (i + (i == 3)) % 2 == 0, cost=0.02)]
    pi = report.compare(rows, "pi", "codex", 1)
    assert pi["solve_rate"]["change"] == pytest.approx(0.5) and pi["solve_rate"]["verdict"] == "better"
    assert pi["cost_per_solved"]["change"] == pytest.approx(0.25) and pi["cost_per_solved"]["verdict"] == "better"
    assert pi["seconds_per_task"]["verdict"] == "no clear difference"
    back = report.compare(rows, "codex", "pi", 1)
    assert (back["solve_rate"]["verdict"], back["cost_per_solved"]["verdict"]) == ("worse", "worse")
    assert report.compare(rows, "fluid-tools", "codex", 1)["solve_rate"]["verdict"] == "no clear difference"
    assert report.compare(rows, "fluid-code", "codex", 1) is None


def test_broken_runs_are_shown_and_left_out_of_the_score():
    rows = [_row("t1", "codex", True), _row("t2", "codex", False, valid=False), _row("t1", "pi", False)]
    summary = report.summarize(rows, CONFIG, 12)
    codex, pi = summary["arms"][:2]
    assert (codex["broken"], codex["solve_rate"], pi["solve_rate"], pi["cost_per_solved"]) == (1, 1, 0, None)
    about = {"config": CONFIG, "stage": "pilot", "fluid_commit": "a" * 40}
    text = report.markdown(summary, about)
    assert "3 of 12 trials" in text and "1/2 |" in text


def test_a_harness_that_often_solves_nothing_is_not_called_cheaper():
    """Resamples without a solved task have no finite cost per solved task."""
    rows = [row for i in range(30) for row in (
        _row(f"t{i}", "pi", i < 3, cost=0.001), _row(f"t{i}", "codex", True, cost=0.04))]
    cost = report.compare(rows, "pi", "codex", 1)["cost_per_solved"]
    assert cost["ci95"][1] is None and cost["verdict"] == "no clear difference"
    json.dumps(cost, allow_nan=False)


def test_no_cost_verdict_against_an_arm_that_solved_nothing():
    rows = [row for i in range(5) for row in (_row(f"t{i}", "pi", True), _row(f"t{i}", "codex", False))]
    for arm, other in (("pi", "codex"), ("codex", "pi")):
        assert report.compare(rows, arm, other, 1)["cost_per_solved"] == {
            "change": None, "ci95": None, "verdict": "no clear difference"}


def test_the_full_run_needs_a_finished_pilot_with_the_same_settings():
    config = copy.deepcopy(CONFIG)
    tasks = bundle.pilot_tasks(config)
    about = {"stage": "pilot", "config": config, "attempts": 1, "tasks": tasks}
    rows = [_row(task, arm, True) for names in tasks.values() for task in names for arm in ARMS]
    bundle.check_pilot(config, about, rows)
    with pytest.raises(ValueError, match="list of tasks changed"):
        bundle.check_pilot(config, {**about, "tasks": {**tasks, "bugs": [*tasks["bugs"][1:], "renamed"]}}, rows)
    with pytest.raises(ValueError, match=f"{len(rows) - 1} of {len(rows)}"):
        bundle.check_pilot(config, about, rows[1:])
    with pytest.raises(ValueError, match="not a pilot"):
        bundle.check_pilot(config, {**about, "stage": "full"}, rows)
    changed = copy.deepcopy(config)
    changed["model"]["effort"] = "high"
    with pytest.raises(ValueError, match="settings changed"):
        bundle.check_pilot(changed, about, rows)
    with pytest.raises(ValueError, match="broken run"):
        bundle.full_tasks(config, [{**r, "valid": False} for r in rows])


@pytest.mark.skipif(os.name == "nt", reason="the verifier and the launcher run on Linux")
@pytest.mark.parametrize("command, reward", [("true", "1"), ("false", "0"), ("sh -c 'kill -9 $$'", None)])
def test_the_verifier_writes_a_reward_only_when_the_tests_ran(tmp_path, command, reward):
    (tmp_path / "tests").mkdir()
    subprocess.run(["tar", "-cf", tmp_path / "tests/tests.tar", "-T", "/dev/null"], check=True)
    (tmp_path / "app").mkdir()
    script = bugs.TEST_SH.replace("{command}", command)
    for name in ("/app", "/tests/tests.tar", "/logs"):
        script = script.replace(f" {name}", f" {tmp_path}{name}")
    got = tmp_path / "logs/verifier/reward.txt"
    subprocess.run(["bash", "-c", script], check=False, capture_output=True)
    assert (got.read_text().strip() if got.exists() else None) == reward
    got.unlink(missing_ok=True)
    (tmp_path / "tests/tests.tar").unlink()
    assert subprocess.run(["bash", "-c", script], check=False, capture_output=True).returncode
    assert not got.exists()


@pytest.mark.skipif(os.name == "nt", reason="the verifier and the launcher run on Linux")
def test_the_launcher_passes_only_the_key_and_its_own_settings(tmp_path):
    (tmp_path / "fluid-0-py3-none-any.whl").touch()
    (tmp_path / "run.sh").write_text(bundle.RUN_SH)
    (tmp_path / "keys").write_text('ANTHROPIC_API_KEY=other\nOPENAI_API_KEY="sk-test"\r\n')
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/harbor").write_text("#!/bin/sh\necho \"$@\"; env\n")
    (tmp_path / "bin/harbor").chmod(0o755)
    env = {"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "FLUID_CODE_MODE": "1", "CODEX_FORCE_AUTH_JSON": "1",
           "OPENAI_BASE_URL": "http://elsewhere", "ANTHROPIC_API_KEY": "shell"}
    out = subprocess.run(["bash", "run.sh", "keys"], check=True, capture_output=True, text=True, cwd=tmp_path, env=env)
    lines = out.stdout.splitlines()
    assert lines[0] == "run -c job.json --yes" and "OPENAI_API_KEY=sk-test" in lines and "FLUID_MAX_CALLS=0" in lines
    names = {line.split("=")[0] for line in lines[1:]}
    (tmp_path / ".env.local").write_text("CODEX_FORCE_AUTH_JSON=1")  # Harbor would load it
    refused = subprocess.run(["bash", "run.sh", "keys"], check=False, capture_output=True, text=True, cwd=tmp_path, env=env)
    assert refused.returncode == 2 and not refused.stdout
    assert not names & {"FLUID_CODE_MODE", "CODEX_FORCE_AUTH_JSON", "OPENAI_BASE_URL", "ANTHROPIC_API_KEY"}


@pytest.fixture
def harbor_agents(monkeypatch):
    """The real Harbor, which is not part of the test environment (pip install harbor==0.28.0)."""
    pytest.importorskip("harbor")
    monkeypatch.syspath_prepend(str(bugs.ROOT / "fluid"))
    for name in [n for n in sys.modules if n.split(".")[0] == "benchmarks"]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    from benchmarks.harbor import scoreboard_agents

    return scoreboard_agents


def test_harbor_accepts_every_arm(harbor_agents, tmp_path):
    from harbor.agents.factory import AgentFactory
    from harbor.models.job.config import JobConfig
    from harbor.trial.network_policy import inference_endpoint_host

    job = JobConfig.model_validate(bundle.job_config(CONFIG, bundle.pilot_tasks(CONFIG), 1))
    flags = {}
    for arm, agent in zip(ARMS, job.agents, strict=True):
        AgentFactory.run_preflight(agent)
        built = AgentFactory.create_agent_from_config(agent, logs_dir=tmp_path / arm)
        flags[arm] = built.build_cli_flags()
        # Without this a task that blocks the internet blocks the model too.
        assert inference_endpoint_host(built.model_connection.inference_base_url) == "api.openai.com", arm
        dumped = json.loads(agent.model_dump_json())
        assert report._arm_of(dumped, bundle.agent_configs(CONFIG)) == arm
    assert all("medium" in f for f in flags.values()), flags
    assert ("--code-mode" in flags["fluid-tools"], "--code-mode" in flags["fluid-code"]) == (False, True)
    assert not any("--continual" in f for f in flags.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("manager, node", [("apt-get", False), ("apk", True)])
async def test_every_arm_gets_the_same_system_packages(harbor_agents, tmp_path, manager, node):
    from types import SimpleNamespace

    class Machine:
        def __init__(self):
            self.installs = []

        async def exec(self, command, **_):
            if "printf" in command and "apt-get dnf" in command:
                return SimpleNamespace(return_code=0, stdout=manager, stderr="")
            if f"{manager} " in command:
                self.installs.append(command)
            return SimpleNamespace(return_code=int(command.startswith("command -v")), stdout="", stderr="")

    got = {}
    for name, needs in (("Codex", ("curl", "bash", "nodejs", "npm", "ripgrep")), ("Pi", ("curl",)), ("Fluid", ())):
        agent = getattr(harbor_agents, f"Scoreboard{name}")(logs_dir=tmp_path / name, model_name=CONFIG["model"]["id"])
        machine = Machine()
        await agent.ensure_system_dependencies(machine, needs)
        got[name] = machine.installs
    assert got["Codex"] and got["Codex"] == got["Pi"] == got["Fluid"]
    assert ("npm" in got["Codex"][0]) is node


@pytest.mark.parametrize("error, outage", [
    ("The provider sent nothing before the connection failed (3 attempts). No reply was received.", True),
    ('{"error": {"message": "The server had an error", "type": "server_error"}}', True),
    ("<html><head><title>502 Bad Gateway</title></head><body>cloudflare</body></html>", True),
    ("the provider refused the request with HTTP 429: the account is out of credit or quota", True),
    ("the turn stopped on an unexpected harness error (ValueError: lstat: embedded null character in path).", False),
])
def test_only_an_error_the_harness_reports_is_an_outage(harbor_agents, tmp_path, error, outage):
    from types import SimpleNamespace

    from harbor.agents.installed.base import NonZeroAgentExitCodeError
    from harbor.models.trial.error_policy import policy_for

    def judge(agent, command, text):
        found = agent._classify_exec_error(command, SimpleNamespace(return_code=1, stdout=text, stderr=""))
        assert isinstance(found, NonZeroAgentExitCodeError)
        return not policy_for(type(found).__name__).has_valid_reward

    noise = "curl: (7) Connection refused, HTTP 503\n"
    fluid = harbor_agents.ScoreboardFluid(logs_dir=tmp_path, model_name=CONFIG["model"]["id"])
    assert judge(fluid, "fluid run x", f"{noise}\n[error] {error}\n") is outage
    assert judge(fluid, "fluid run x", noise) is False
    codex = harbor_agents.ScoreboardCodex(logs_dir=tmp_path, model_name=CONFIG["model"]["id"])
    tool = json.dumps({"type": "item.completed", "item": {"aggregated_output": noise}})
    failed = json.dumps({"type": "turn.failed", "error": {"message": error}})
    retried = json.dumps({"type": "error", "message": "Reconnecting: unexpected status 503"})
    assert judge(codex, "codex exec x", f"{tool}\n{retried}\n{failed}\n") is outage
    assert judge(codex, "codex exec x", tool) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("message, raised", [
    ({"role": "assistant", "stopReason": "error", "errorMessage": "503 Service Unavailable"}, "ApiInternalServerError"),
    ({"role": "assistant", "stopReason": "error", "errorMessage": "tool schema is invalid"}, None),
    ({"role": "assistant", "stopReason": "stop", "content": "503 Service Unavailable"}, None),
])
async def test_pi_exits_cleanly_after_an_outage_and_is_still_caught(harbor_agents, tmp_path, monkeypatch, message, raised):
    from types import SimpleNamespace

    async def ran(*args):
        return None

    async def last_message(*args, **kwargs):
        return SimpleNamespace(stdout=json.dumps({"type": "message_end", "message": message}) + "\n")

    monkeypatch.setattr(harbor_agents.Pi, "run", ran)
    pi = harbor_agents.ScoreboardPi(logs_dir=tmp_path, model_name=CONFIG["model"]["id"])
    monkeypatch.setattr(pi, "exec_as_agent", last_message)
    got = None
    try:
        await pi.run("x", None, None)
    except Exception as exc:  # noqa: BLE001
        got = type(exc).__name__
    assert got == raised

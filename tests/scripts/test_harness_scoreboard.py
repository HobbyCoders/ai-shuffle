"""The scoreboard's rules: equal arms, neutral task choice, honest verdicts."""
import copy
import json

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

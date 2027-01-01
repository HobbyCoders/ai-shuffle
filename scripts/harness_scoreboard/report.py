"""Turn a finished Harbor job into the scoreboard."""
from __future__ import annotations

import json
import math
import random
import statistics
from datetime import datetime
from pathlib import Path

from scripts.harness_scoreboard.bundle import agent_configs

RESAMPLES = 10_000


def _arm_of(agent: dict, agents: dict[str, dict]) -> str:
    def key(a: dict) -> tuple:
        kwargs = {k: v for k, v in (a.get("kwargs") or {}).items() if v is not None}
        return a.get("import_path") or a.get("name"), a.get("model_name"), json.dumps(kwargs, sort_keys=True)

    matches = [arm for arm, config in agents.items() if key(config) == key(agent)]
    if len(matches) != 1:
        raise ValueError(f"a trial belongs to no arm of this scoreboard: {key(agent)}")
    return matches[0]


def _seconds(timing: dict | None) -> float | None:
    if not timing or not timing.get("started_at") or not timing.get("finished_at"):
        return None
    start, end = (datetime.fromisoformat(timing[k]) for k in ("started_at", "finished_at"))
    return (end - start).total_seconds()


def read_rows(job: Path, config: dict) -> list[dict]:
    """One row per trial."""
    agents, price = agent_configs(config), config["model"]
    rows = []
    for path in sorted(job.glob("*/result.json")):
        trial = json.loads(path.read_text(encoding="utf-8"))
        used = trial.get("agent_result") or {}
        prompt, cached, output = (used.get(k) for k in ("n_input_tokens", "n_cache_tokens", "n_output_tokens"))
        rewards = (trial.get("verifier_result") or {}).get("rewards") or {}
        error = (trial.get("exception_info") or {}).get("exception_type")
        cost = None
        if prompt is not None and output is not None:
            cached = cached or 0
            cost = ((prompt - cached) * price["input"] + cached * price["cached_input"]
                    + output * price["output"]) / 1e6
        rows.append({
            "trial": trial["trial_name"],
            "task": trial["task_name"].split("/")[-1],
            "arm": _arm_of(trial["config"]["agent"], agents),
            # A trial counts only if it was graded and the model answered at
            # least once. Anything else is a broken run, not a wrong answer.
            # The same rule holds for every arm.
            "valid": bool(trial.get("reward_valid")) and bool(output),
            "solved": bool(rewards) and all(v >= 1 for v in rewards.values()),
            "error": error,
            "seconds": _seconds(trial.get("agent_execution")),
            "input_tokens": prompt, "cached_tokens": cached, "output_tokens": output, "cost": cost,
        })
    return rows


def _by_task(rows: list[dict], arm: str) -> dict[str, list[dict]]:
    tasks: dict[str, list[dict]] = {}
    for row in rows:
        if row["arm"] == arm and row["valid"]:
            tasks.setdefault(row["task"], []).append(row)
    return tasks


def _mean(rows: list[dict], field: str) -> float:
    return statistics.mean(r[field] or 0 for r in rows)


def _score(tasks: dict[str, list[dict]], names: list[str]) -> dict[str, float | None]:
    """Every task weighs the same, however many of its trials were valid."""
    solved = statistics.mean(_mean(tasks[t], "solved") for t in names)
    cost = statistics.mean(_mean(tasks[t], "cost") for t in names)
    return {"solve_rate": solved, "cost_per_task": cost,
            "cost_per_solved": cost / solved if solved else None,
            "seconds_per_task": statistics.mean(_mean(tasks[t], "seconds") for t in names)}


def _ratio(x: float | None, y: float | None) -> float | None:
    """x / y, where None stands for the unbounded cost of solving nothing."""
    if x is None:
        return None if y is None else math.inf
    if y is None:
        return 0.0
    return x / y if y else None


def _interval(samples: list[float]) -> list[float] | None:
    if len(samples) < RESAMPLES:  # some resamples had nothing to compare
        return None
    samples.sort()
    return [samples[int(len(samples) * 0.025)], samples[int(len(samples) * 0.975) - 1]]


def compare(rows: list[dict], arm: str, baseline: str, seed: int) -> dict | None:
    """``arm`` against ``baseline`` on the tasks both finished.

    Whole tasks are resampled: attempts at one task are not independent."""
    a, b = _by_task(rows, arm), _by_task(rows, baseline)
    names = sorted(a.keys() & b.keys())
    if not names:
        return None
    rng = random.Random(seed)
    # A difference for the solve rate, a ratio for cost and time.
    samples: dict[str, list[float]] = {"solve_rate": [], "cost_per_solved": [], "seconds_per_task": []}
    for _ in range(RESAMPLES):
        pick = rng.choices(names, k=len(names))
        x, y = _score(a, pick), _score(b, pick)
        samples["solve_rate"].append(x["solve_rate"] - y["solve_rate"])
        for field in ("cost_per_solved", "seconds_per_task"):
            ratio = _ratio(x[field], y[field])
            if ratio is not None:
                samples[field].append(ratio)
    x, y = _score(a, names), _score(b, names)
    result = {"arm": arm, "baseline": baseline, "tasks": len(names)}
    for field, values in samples.items():
        if field == "solve_rate":
            change, none = x[field] - y[field], 0
        else:
            change, none = _ratio(x[field], y[field]), 1
        ci = _interval(values)
        if not change and field != "solve_rate" or change == math.inf:
            change = ci = None  # an arm that solved nothing at all has no cost to compare
        verdict = "no clear difference"
        if ci and (ci[0] > none or ci[1] < none):
            # More solved is better; more cost or time is worse.
            verdict = "better" if (ci[0] > none) == (field == "solve_rate") else "worse"
        # JSON has no infinity: an open upper end is null.
        bounds = ci and [None if math.isinf(v) else v for v in ci]
        result[field] = {"change": change, "ci95": bounds, "verdict": verdict}
    return result


def summarize(rows: list[dict], config: dict, planned: int | None = None) -> dict:
    arms = config["arm"]
    [baseline] = [a["id"] for a in arms if a.get("baseline")]
    ours = {r["task"] for r in rows} - set(config["public"]["pool"])
    out: dict = {"planned_trials": planned, "trials": len(rows), "arms": [], "comparisons": []}
    for arm in arms:
        mine = [r for r in rows if r["arm"] == arm["id"]]
        tasks = _by_task(rows, arm["id"])
        entry = {"id": arm["id"], "label": arm["label"], "trials": len(mine),
                 "broken": sum(not r["valid"] for r in mine), "tasks": len(tasks)}
        if tasks:
            entry.update(_score(tasks, sorted(tasks)))
            valid = [r for rs in tasks.values() for r in rs]
            prompt = sum(r["input_tokens"] or 0 for r in valid)
            entry["cached_share"] = sum(r["cached_tokens"] or 0 for r in valid) / prompt if prompt else None
            for name, group in (("bugs", ours), ("public", set(tasks) - ours)):
                found = [r for r in valid if r["task"] in group]
                entry[f"solved_{name}"] = [sum(r["solved"] for r in found), len(found)]
        out["arms"].append(entry)
        if arm["id"] != baseline:
            comparison = compare(rows, arm["id"], baseline, config["run"]["seed"])
            if comparison:
                out["comparisons"].append(comparison)
    return out


def markdown(summary: dict, about: dict) -> str:
    def show(value, pattern, unit=""):
        return "-" if value is None else unit + format(value, pattern)

    labels = {a["id"]: a["label"] for a in summary["arms"]}
    model = about["config"]["model"]
    lines = [
        f"# Harness scoreboard: {model['id'].split('/')[-1]}, {model['effort']} effort", "",
        (f"{about['stage'].capitalize()} run, Fluid at `{about['fluid_commit'][:10]}`, "
        f"{summary['trials']} of {summary['planned_trials'] or '?'} trials finished."), "",
        ("| Harness | Solved | Our bugs | Public tasks | Cost per solved task | Minutes per task "
        "| Input from cache | Broken runs |"),
        "|---|---|---|---|---|---|---|---|",
    ]
    for arm in summary["arms"]:
        counts = ["/".join(map(str, arm[k])) if k in arm else "-" for k in ("solved_bugs", "solved_public")]
        minutes = arm["seconds_per_task"] / 60 if "seconds_per_task" in arm else None
        lines.append(" | ".join([
            f"| {arm['label']}", show(arm.get("solve_rate"), ".0%"), *counts,
            show(arm.get("cost_per_solved"), ".4f", "$"), show(minutes, ".1f"), show(arm.get("cached_share"), ".0%"), f"{arm['broken']}/{arm['trials']} |"]))
    lines += ["", ("Cost is computed from the tokens each harness reports, with one price table. Cache writes are "
              "priced as plain input for all. Codex reports the tokens of its subagents and Fluid does not, so a "
              "Fluid run that used subagents cost more than shown.")]
    lines += ["", "95% intervals. Only a difference whose interval excludes \"no change\" counts.", "",
              "| Compared with the baseline | Solve rate | Cost per solved task | Time per task |",
              "|---|---|---|---|"]
    for c in summary["comparisons"]:
        cells = []
        for field in ("solve_rate", "cost_per_solved", "seconds_per_task"):
            got = c[field]
            if got["change"] is None or got["ci95"] is None:
                cells.append("not enough data")
                continue
            low, high = got["ci95"]
            top = "no limit" if high is None else f"{high:.2f}"
            if field == "solve_rate":
                cells.append(f"{got['change'] * 100:+.0f} points ({low * 100:+.0f} to {high * 100:+.0f}): {got['verdict']}")
            else:
                cells.append(f"{got['change']:.2f}x ({low:.2f} to {top}): {got['verdict']}")
        lines.append(f"| {labels[c['arm']]} vs {labels[c['baseline']]}, {c['tasks']} tasks | " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"

"""Write a folder that holds everything one scoreboard run needs.

The folder is copied to the Docker host. It carries the tasks, the Harbor job,
the Fluid wheel and the adapters, so a run does not depend on a checkout.
"""
from __future__ import annotations

import json
import random
import shutil
import subprocess
import tomllib
from pathlib import Path

from scripts.harness_scoreboard import bugs

ROOT = bugs.ROOT
CONFIG = Path(__file__).with_name("config.toml")

# The key file may hold other keys; only the OpenAI key is read from it. Any
# setting in the caller's shell that could change a harness or its account is
# dropped first. Harbor itself passes the key on the command line of
# ``docker compose exec``, so other users of the host can see it while a trial
# runs: use a host only you use, and a key made for this.
RUN_SH = """\
#!/bin/bash
# Usage: ./run.sh <key file>   (a file with a line OPENAI_API_KEY=...)
set -euo pipefail
key_file=$(realpath "$1")
cd "$(dirname "$0")"
# Harbor loads this file by itself, after the clean-up below.
[ ! -e .env.local ] || { echo "remove .env.local from the run folder first" >&2; exit 2; }
for name in $(compgen -e); do
  case $name in FLUID_*|CODEX_*|OPENAI_*|PI_*|ANTHROPIC_*) unset "$name" ;; esac
done
OPENAI_API_KEY=$(sed -n 's/^OPENAI_API_KEY=//p' "$key_file" | tr -d '\\r"' | tail -n 1)
[ -n "$OPENAI_API_KEY" ] || { echo "no OPENAI_API_KEY line in the key file" >&2; exit 2; }
export OPENAI_API_KEY PYTHONPATH=. FLUID_WHEEL="$PWD/$(ls fluid-*.whl)"
# The other harnesses have no limit on model calls, so Fluid gets none either.
export FLUID_MAX_CALLS=0
if [ -f jobs/scoreboard/config.json ]; then exec harbor job resume -p jobs/scoreboard; fi
exec harbor run -c job.json --yes
"""


def load_config(path: Path = CONFIG) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def agent_configs(config: dict) -> dict[str, dict]:
    """Arm id -> Harbor agent config. Model and effort are the same for all."""
    model = config["model"]
    agents = {}
    for arm in config["arm"]:
        agent = {k: arm[k] for k in ("name", "import_path") if k in arm}
        agent["model_name"] = model["id"]
        agent["kwargs"] = {"reasoning_effort": model["effort"], **arm.get("kwargs", {})}
        agents[arm["id"]] = agent
    return agents


def pilot_tasks(config: dict) -> dict[str, list[str]]:
    public = sorted(config["public"]["pool"])
    random.Random(config["run"]["seed"]).shuffle(public)
    return {"bugs": [b["id"] for b in bugs.load()],
            "public": sorted(public[:config["public"]["pilot_tasks"]])}


def check_pilot(config: dict, about: dict, rows: list[dict]) -> None:
    """Refuse to pick tasks from anything but a finished pilot with today's settings."""
    if about["stage"] != "pilot":
        raise ValueError(f"this is a {about['stage']} run, not a pilot")
    if about["config"] != config:
        raise ValueError("the scoreboard's settings changed since this pilot; run a new pilot")
    if about["tasks"] != pilot_tasks(config) or about["attempts"] != config["run"]["pilot_attempts"]:
        raise ValueError("the list of tasks changed since this pilot; run a new pilot")
    planned = sorted((t, a["id"]) for names in about["tasks"].values() for t in names for a in config["arm"])
    if sorted((r["task"], r["arm"]) for r in rows) != sorted(planned * about["attempts"]):
        raise ValueError(f"the pilot has {len(rows)} of {len(planned) * about['attempts']} trials; finish it first")


def full_tasks(config: dict, rows: list[dict]) -> dict[str, list[str]]:
    """The pilot tasks that tell harnesses apart best.

    A task every arm solves, or none does, carries no information. Tasks are
    ranked by how close the share of solved pilot trials is to one half. Which
    arm solved them is not looked at, and the pilot trials are not reused."""
    solved: dict[str, list[bool]] = {}
    broken = {r["task"] for r in rows if not r["valid"]}
    for row in rows:
        solved.setdefault(row["task"], []).append(row["solved"])
    names = sorted(set(solved) - broken)
    random.Random(config["run"]["seed"]).shuffle(names)
    names.sort(key=lambda t: abs(sum(solved[t]) / len(solved[t]) - 0.5))
    chosen = set(names[:config["run"]["full_tasks"]])
    if not chosen:
        raise ValueError("every pilot task has a broken run; fix the cause and run a new pilot")
    ours = {b["id"] for b in bugs.load()}
    return {"bugs": sorted(chosen & ours), "public": sorted(chosen - ours)}


def job_config(config: dict, tasks: dict[str, list[str]], attempts: int) -> dict:
    run = config["run"]
    public = config["public"]["dataset"]
    job = {
        "schema_version": 2,
        "job_name": "scoreboard",
        "jobs_dir": "jobs",
        "n_samples": attempts,
        "n_concurrent_trials": run["concurrent"],
        "agent_setup_timeout_multiplier": run["agent_setup_timeout_multiplier"],
        "retry": {"max_retries": run["max_retries"]},
        "agents": list(agent_configs(config).values()),
        "tasks": [{"path": f"tasks/{name}"} for name in tasks["bugs"]],
        "datasets": [],
    }
    if tasks["public"]:
        prefix = public.split("/")[0]
        job["datasets"] = [{"name": public, "task_names": [f"{prefix}/{t}" for t in tasks["public"]]}]
    return job


def write(out: Path, wheel: Path, tasks: dict[str, list[str]], attempts: int, stage: str) -> dict:
    if out.exists():
        raise FileExistsError(f"{out} exists; a run folder is never reused")
    config = load_config()
    adapters = out / "benchmarks/harbor"
    adapters.mkdir(parents=True)
    for folder in ("benchmarks", "benchmarks/harbor"):
        for source in (ROOT / "fluid" / folder).glob("*.py"):
            shutil.copy(source, out / folder)
    shutil.copy(wheel, out)
    for folder in bugs.build(out / "tasks"):
        if folder.name not in tasks["bugs"]:
            shutil.rmtree(folder)
    (out / "job.json").write_text(json.dumps(job_config(config, tasks, attempts), indent=2), encoding="utf-8")
    run = out / "run.sh"
    run.write_text(RUN_SH, encoding="utf-8")
    run.chmod(0o755)
    commit = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], check=True,
                            capture_output=True, text=True).stdout.strip()
    about = {"stage": stage, "fluid_commit": commit, "wheel": wheel.name, "attempts": attempts,
             "tasks": tasks, "config": config}
    (out / "about.json").write_text(json.dumps(about, indent=2), encoding="utf-8")
    return about

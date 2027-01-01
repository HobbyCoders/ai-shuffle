"""python -m scripts.harness_scoreboard --help"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from scripts.harness_scoreboard import bugs, bundle, report


def _planned(about: dict) -> int:
    return sum(map(len, about["tasks"].values())) * about["attempts"] * len(about["config"]["arm"])


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.harness_scoreboard", description="Compare agent harnesses.")
    commands = parser.add_subparsers(dest="command", required=True)
    sub = commands.add_parser("check-bugs", help="run the hidden tests on the old and the fixed code")
    sub.add_argument("ids", nargs="*")
    sub = commands.add_parser("pilot", help="write the run folder for the pilot")
    sub.add_argument("out", type=Path)
    sub.add_argument("--wheel", type=Path, required=True)
    sub = commands.add_parser("full", help="write the run folder for the full run, from a finished pilot folder")
    sub.add_argument("out", type=Path)
    sub.add_argument("--wheel", type=Path, required=True)
    sub.add_argument("--pilot", type=Path, required=True)
    sub = commands.add_parser("report", help="score a run folder; also writes report.md and report.json into it")
    sub.add_argument("run", type=Path)
    args = parser.parse_args()

    if args.command == "check-bugs":
        known = {b["id"]: b for b in bugs.load()}
        good = True
        for name in args.ids or known:
            got = bugs.check(known[name])
            usable = got == {"before": False, "after": True}
            good &= usable
            print("ok " if usable else "BAD", name, got, flush=True)
        return 0 if good else 1

    config = bundle.load_config()
    if args.command == "report":
        about = json.loads((args.run / "about.json").read_text(encoding="utf-8"))
        rows = report.read_rows(args.run / "jobs/scoreboard", about["config"])
        if not rows:
            print("no finished trials", file=sys.stderr)
            return 1
        summary = report.summarize(rows, about["config"], _planned(about))
        text = report.markdown(summary, about)
        (args.run / "report.md").write_text(text, encoding="utf-8")
        (args.run / "report.json").write_text(json.dumps({"about": about, "summary": summary, "rows": rows}, indent=2),
                                              encoding="utf-8")
        print(text)
        return 0

    if args.command == "pilot":
        tasks, attempts = bundle.pilot_tasks(config), config["run"]["pilot_attempts"]
    else:
        about = json.loads((args.pilot / "about.json").read_text(encoding="utf-8"))
        rows = report.read_rows(args.pilot / "jobs/scoreboard", about["config"])
        if len(rows) < _planned(about):
            parser.error(f"the pilot has {len(rows)} of {_planned(about)} trials; finish it first")
        tasks, attempts = bundle.full_tasks(config, rows), config["run"]["full_attempts"]
    about = bundle.write(args.out, args.wheel, tasks, attempts, args.command)
    print(f"{args.out}: {len(tasks['bugs'])} of our bugs, {len(tasks['public'])} public tasks, {_planned(about)} trials")
    return 0


if __name__ == "__main__":
    sys.exit(main())

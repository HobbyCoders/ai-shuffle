# Harness scoreboard

Compares Fluid with other agent harnesses on the same model, effort and tasks,
so a difference comes from the harness. The settings are in
[`config.toml`](../../scripts/harness_scoreboard/config.toml).

| Arm | What it is |
|---|---|
| Codex | the baseline |
| Pi | a small, minimal harness |
| Fluid, plain tools | `fluid run` |
| Fluid, code mode | `fluid run --code-mode` |

## Tasks

- **Our bugs** ([`bugs.toml`](../../scripts/harness_scoreboard/bugs.toml)):
  the repository one commit before a real fix, a report of the symptom, and the
  fix's own tests, which the agent never sees. While the agent works it can
  reach only the model, so it cannot look the fix up. Bugs fixed inside
  `fluid/fluid` are not used: the Fluid arms install a current Fluid wheel,
  which would hold the answer.
- **Public tasks**: easy and medium Terminal-Bench 2.0 tasks. Their solutions
  are public and these tasks keep internet access, the same for every arm.

## Rules

- A trial counts when it was graded and the model answered at least once. An
  outage or a container that failed to start is a *broken run*: retried, shown,
  never scored as a wrong answer. Outages are told from wrong answers by the
  last error the harness itself reports, with the same patterns for every arm
  ([`scoreboard_agents.py`](../../fluid/benchmarks/harbor/scoreboard_agents.py)).
- Cost is computed from each harness's token counts with one price table.
  Cache writes cost 25% more on this model and Harbor does not report them, so
  they are priced as plain input for every arm. Tokens of Fluid's own
  subagents are not reported either.
- Every task weighs the same. Differences get a 95% interval from resampling
  whole tasks. Only an interval that excludes "no change" is called better or
  worse.
- The pilot runs every task once per arm. The full run takes the tasks whose
  solved share in the pilot is closest to half, without looking at which arm
  solved them, and runs each of them three times. Pilot trials are not reused.
  The full run's solve rates therefore describe tasks chosen to separate
  harnesses, not Terminal-Bench as a whole.

## Run it

Needs a Docker host with [Harbor](https://harborframework.com) 0.28. Every run
spends API credit. Use a host only you use and a key made for this, with a
spending limit: Harbor passes the key on a command line, where other users of
the host can see it, and the harnesses under test can read it.

```sh
uv build ./fluid                                       # the Fluid under test
python -m scripts.harness_scoreboard pilot /tmp/pilot --wheel fluid/dist/<wheel>
# copy /tmp/pilot to the Docker host, then there:
./run.sh <file with an OPENAI_API_KEY= line>           # run again to resume
# copy the folder back
python -m scripts.harness_scoreboard report /tmp/pilot
python -m scripts.harness_scoreboard full /tmp/full --wheel <wheel> --pilot /tmp/pilot
```

Check the setup without a model first: `harbor run -p tasks -a oracle` in the
run folder applies each real fix and must solve every one of our bugs.

To add a bug, add it to `bugs.toml` and run
`python -m scripts.harness_scoreboard check-bugs <id>`. It must fail before the
fix and pass after it. The report has to state every behaviour the hidden tests
check.

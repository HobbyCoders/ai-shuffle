# Benchmarking fluid vs Claude Code on Terminal-Bench 2.0

[Terminal-Bench 2.0](https://www.tbench.ai/docs/run-terminal-bench-2-0) scores
agent harnesses (model + scaffold as a pair) on 89 real terminal tasks, each in
its own Docker container. [Harbor](https://harborframework.com) is its official
runner and ships a first-party Claude Code agent — so the comparison is: same
dataset, same model, Harbor's `claude-code` agent vs this repo's
`FluidAgent` adapter ([fluid_agent.py](fluid_agent.py)).

Fairness notes:

- Both sides call the same Anthropic model with the same API key. fluid uses
  its **native** Anthropic backend here — never the `delegated_claude` backend,
  which would just be Claude Code wearing a fluid hat.
- `fluid run --approval-policy never_ask` mirrors
  `claude -p --dangerously-skip-permissions`: fully autonomous, no prompts.
- Every agent starts from the same machine. The adapter asks Harbor for the
  union of the system packages Harbor's own `codex` and `claude-code`
  installers request: curl, bash, nodejs, npm, ripgrep and procps, plus
  ca-certificates and coreutils for itself. fluid is Python and does not use
  Node, but on Debian and Ubuntu task images `nodejs` and `npm` pull in a C
  toolchain (gcc, make), python3 and xz-utils, and the other agents' models
  find those on PATH. Leaving them out would hand fluid a barer machine than
  the agents it is compared with. On some hosts this makes fluid's setup take
  about 10 minutes; if setup times out, add
  `--agent-setup-timeout-multiplier 3` (or higher).
- The run is untrusted on purpose: the container holds a provider credential,
  so fluid does not load the task directory's project config or instruction
  files (a project config can change where requests are sent).
- Resolve rate is only half the story. fluid's pitch is efficiency, so compare
  tokens, cost per solved task, and cache hit rate too — the adapter reports
  all of these into Harbor's results (see below).

## Prerequisites

- Docker running (Docker Desktop with WSL2 on Windows).
- [uv](https://docs.astral.sh/uv/) installed.
- Harbor 0.25 or newer: `uv tool install harbor` (the adapter was last checked
  against 0.28.0; older releases keep the model connection class elsewhere and
  fail on import).
- `ANTHROPIC_API_KEY` set in the environment (or a subscription login, see
  [Running on subscriptions](#running-on-subscriptions)).

Two Harbor flags are easy to mix up: `-l N` limits the run to N tasks, while
`-k N` runs every selected task N times. A smoke run wants `-l`.

## 1. Build the fluid wheel

The adapter uploads a locally built wheel into each task container (so runs
benchmark your working tree, not a published package):

```bash
uv build
```

This produces `dist/fluid-*.whl`; the adapter picks the newest automatically
(override with `FLUID_WHEEL=/path/to/wheel`).

## 2. Smoke-test the setup

Oracle run (no model, verifies Docker + dataset):

```bash
harbor run -d terminal-bench/terminal-bench-2 -a oracle -l 5
```

fluid on 5 tasks with a cheap model (run from the repo root — `PYTHONPATH=.`
lets Harbor import the adapter):

```bash
PYTHONPATH=. harbor run -d terminal-bench/terminal-bench-2 -a benchmarks.harbor.fluid_agent:FluidAgent -m anthropic/claude-haiku-4-5 -l 5
```

PowerShell equivalent: `$env:PYTHONPATH = "."` first, then the same
`harbor run` command.

## 3. The paired comparison

Same model, same task set, both agents. Terminal-Bench runs are noisy — do 3–5
trials per side and compare means; single-run deltas under ~5 points mean
nothing.

```bash
PYTHONPATH=. harbor run -d terminal-bench/terminal-bench-2 -a benchmarks.harbor.fluid_agent:FluidAgent -m anthropic/claude-sonnet-5
```

```bash
harbor run -d terminal-bench/terminal-bench-2 -a claude-code -m anthropic/claude-sonnet-5
```

### Running through OpenRouter instead

Both sides can route through OpenRouter (set `OPENROUTER_API_KEY` instead of
`ANTHROPIC_API_KEY`):

- **fluid**: just use the OpenRouter model slug —
  `-m openrouter/anthropic/claude-haiku-4.5`. Harbor resolves
  `OPENROUTER_API_KEY` from the prefix and passes it through to fluid's
  native `openrouter` backend.
- **claude-code**: use OpenRouter's Anthropic-compatible endpoint:
  `--agent-env ANTHROPIC_BASE_URL=https://openrouter.ai/api`
  `--agent-env ANTHROPIC_AUTH_TOKEN=$OPENROUTER_API_KEY` with the model slug
  as Claude Code sees it (see the
  [OpenRouter Claude Code guide](https://openrouter.ai/docs/cookbook/coding-agents/claude-code-integration)).

**Caching note:** fluid's OpenRouter leg places `cache_control` breakpoints
(system tail + newest history block) for `anthropic/…` models, so both sides
cache through OpenRouter. Placement granularity still differs slightly from
the direct Anthropic API (chat/completions has no tool-defs cache slot), so
for the tightest efficiency comparison the direct Anthropic API remains the
reference run.

### Running on subscriptions

Each agent can bill to a subscription instead of an API key. The pairings
that compare harnesses fairly are:

- **fluid vs codex on a ChatGPT subscription** (same OpenAI model, both
  billed to one ChatGPT plan).
- **claude-code on a Claude Pro/Max subscription** vs fluid on the same
  Claude model **with an API key or OpenRouter**. Fluid has no native Claude
  subscription route: its only one is the `delegated_claude` backend, which
  runs Claude Code itself, so it would compare Claude Code with Claude Code.

#### fluid on a ChatGPT subscription

Create a sign-in **made only for the benchmark**, by device code (open the
printed link, enter the code):

```bash
fluid login chatgpt --token-file ~/bench/fluid-chatgpt.json
```

Never point the benchmark at AI Shuffle's own ChatGPT login, at Codex CLI's
`~/.codex/auth.json`, or at a file another machine also uses. The refresh
token rotates on every refresh, and two copies that both refresh kill the
login with `refresh_token_reused`.

Then run with `FLUID_CODEX_AUTH_JSON_PATH` (or `FLUID_CODEX_FORCE_AUTH_JSON=1`
to use the default `~/.config/fluid/codex_auth.json`) and an `openai/` model:

```bash
FLUID_CODEX_AUTH_JSON_PATH=~/bench/fluid-chatgpt.json PYTHONPATH=. harbor run -d terminal-bench/terminal-bench-2 -a benchmarks.harbor.fluid_agent:FluidAgent -m openai/gpt-6-luna -l 5
```

No `OPENAI_API_KEY` is needed or forwarded, even when the job's agent env
(`--agent-env`) sets one; fluid runs its `chatgpt` provider
against the ChatGPT Codex endpoint. How the login is kept safe across
parallel trials:

- Only the Harbor process on your machine refreshes the login, under fluid's
  file lock, so parallel trials share one rotation.
- Each task container gets an **access-only copy** (no refresh token),
  readable only by the agent user. It never refreshes, so it cannot rotate or
  kill the login; once it expires the run fails with `access_token_expired`.
- A trial starts only when the access token has at least 45 minutes left
  (`FLUID_CODEX_MIN_TOKEN_MINUTES` changes this); otherwise the host refreshes
  first. ChatGPT access tokens currently last about an hour, so a trial that
  outlasts its token fails partway with `access_token_expired`. That is the
  price of never giving a container a refresh token.

`cost_usd` on this leg is fluid's API-price estimate (flagged
`cost_from_table` in the usage JSONL), not money spent; it is absent, never
zero, when fluid has no price for the model. Token counts are reported as
usual.

#### codex on a ChatGPT subscription

Harbor's codex agent uploads a Codex CLI login (`codex login`) into each
container:

```bash
CODEX_AUTH_JSON_PATH=~/.codex/auth.json harbor run -d terminal-bench/terminal-bench-2 -a codex -m openai/gpt-6-luna -l 5
```

(`CODEX_FORCE_AUTH_JSON=1` uses `~/.codex/auth.json`.) Harbor copies the
whole login, refresh token included, into every container, so use a Codex
login of its own for the benchmark too, separate from fluid's.

#### claude-code on a Pro/Max subscription

Harbor's claude-code agent can bill the Claude Code leg to a subscription
instead of the API. Generate a long-lived OAuth token once with
`claude setup-token` (interactive browser login), then:

```bash
CLAUDE_FORCE_OAUTH=1 CLAUDE_CODE_OAUTH_TOKEN=<token> harbor run -d terminal-bench/terminal-bench-2 -a claude-code -m anthropic/claude-haiku-4-5
```

Subscription-leg caveats:

- **Usage limits, not invoices.** A full 89-task trial can exhaust a Pro
  plan's 5-hour usage window mid-run; Max plans have more headroom. Add
  `--max-retries 3` so rate-limit stalls retry instead of failing the trial.
- **Wall-clock skew.** Rate-limit waits inflate the subscription leg's task
  times — don't compare wall clock across legs in this configuration.
- **Cost skew.** `cost_usd` on the subscription leg is Claude Code's estimate
  of what the tokens *would* cost on the API, not money spent. Compare token
  counts and resolve rate; treat cross-leg cost as indicative only.

Useful variants:

- Single task: `--include-task-name "<task-name>"`
- fluid with code-as-actions: add `--agent-kwarg code_mode=true`
  (and `--agent-kwarg continual=true` for the continual harness). Running
  fluid with and without `code_mode` is its own interesting ablation.
- Retry transient API failures: `--max-retries 3`
- Pin reasoning effort on every side with the same kwarg:
  `--agent-kwarg reasoning_effort=high` works for fluid, `codex` and
  `claude-code` alike (fluid passes it as `fluid run --effort`; Codex as
  `-c model_reasoning_effort=`; Claude Code as `--effort`). Without it each
  harness sends no effort setting and the provider's default applies. Claude
  models take `low` to `max`, and Claude Haiku 4.5 takes no effort setting
  at all, so fluid sends none for it.

## 4. Reading results

Harbor prints a job directory at the end of each run. Per trial it stores the
task verdict plus the agent context the adapter fills in:
`n_input_tokens` / `n_cache_tokens` / `n_output_tokens`, `cost_usd`, and
`metadata.cache_hit_rate` / `metadata.num_model_calls` / `metadata.stop_reason`.
The adapter passes `fluid run --usage-jsonl /logs/agent/fluid-usage.jsonl` and
reads that file from the trial's logs. For each turn, the adapter uses terminal
token totals when available and falls back to per-call counts for fields the
terminal did not report or if the run ended without a terminal record. It sums
terminal model-call counts and costs once per turn, adds each background
checkpoint's counters, call and available cost separately, and takes the last
stop reason. The file records new accounting events through engine close.

The file contains normalized engine counters. Some provider normalizers, for
example OpenRouter Chat Completions, OpenAI Responses, and Gemini, can turn a
missing provider counter into zero. A counter absent from the engine event
stays unset. The JSONL preserves `input_tokens_estimated`,
`output_tokens_estimated`, `usage_estimated`, and `cost_from_table` when the
event sets them; Harbor ignores these flags when aggregating. A missing file
does not fall back to transcript parsing. Rebuild older wheels before running
this adapter.

CLI-hosted subagents run in separate sessions, so their tokens, costs, and
calls are not included in the parent's figures. With `continual=true`, the
learner's separate provider calls, tokens, and costs are also excluded, so
cost per solved task does not include the cost of learning. A killed run keeps
flushed token records but has no terminal cost or call count for its unfinished
turn.

`<job>/…/logs/agent/fluid.txt` still contains the console transcript for
inspection. Tool text in the transcript does not count as usage or status.
The default Harbor setup does not protect the metrics file from tool writes:
Fluid and its Bash tool run as the same user by default. Treat these metrics
as transcript-isolated, not tamper-resistant.

Compare per side:

- **resolve rate** (Harbor's headline number)
- **cost per solved task** and total tokens
- **cache hit rate** (fluid's first-class metric)
- **model calls per task** (compare with and without code mode)

`n_input_tokens` includes uncached input, cache reads and cache creation;
`n_cache_tokens` counts only cache reads. `cache_hit_rate` divides cache reads
by the full prompt total. `cost_usd` is the cost reported by the engine when
available, not inferred from the transcript.

## Cost warning

Full Terminal-Bench 2.0 with a Sonnet-class model costs roughly $50–150+ per
trial. Iterate on Haiku with `-l 5`/`-l 10` until everything is green, then
commit to full paired trials. Do not use `-k` for this: `-k 5` runs all 89
tasks five times each.

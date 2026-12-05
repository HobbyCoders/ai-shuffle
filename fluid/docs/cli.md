# CLI reference

`fluid` is the standalone command-line host: an interactive REPL, a one-shot
runner, a session lister, config inspection, settings import, and the
anchor/evolution commands. Everything here is
wired in `fluid/cli/__main__.py`; the REPL and its slash commands live in
`fluid/cli/repl.py`.

```
fluid [--version] <command> [options]

fluid chat [common options] [--tui]
fluid run  [common options] "<prompt>"
fluid sessions [--store DIR] [--limit N]
fluid config [common options]
fluid trust [--cwd DIR] [--remove | --list]
fluid anchors {list,add,rm,run,harvest} [common options] ...
fluid evolve  {propose,run,pending,parked,log} [common options] ...
fluid import-settings [--source claude|codex] [--source-home DIR]
                      [--destination-home DIR] [--select ID] [--apply]
```

`--version` prints `fluid <version>` and exits.

## Subcommands

### `fluid chat`

Starts a session and reads prompts from stdin until `/exit` or EOF. Prints
`fluid chat — session <id> (/help, /exit)` on stderr so the id is easy to copy
for a later `--resume`. Add `--tui` for the Textual interface (needs the `tui`
extra); the TUI handles `/exit`, `/quit`, and answers `/help`, `/context`,
`/usage`, `/tools`, `/skills`, `/model`, `/questions` and `/answer` in place,
and submits everything else as a turn.

### `fluid run "<prompt>"`

Runs one turn, streams it to stdout, and exits. If the turn started a
background worker (a `Task` in background mode, or `Monitor`), `run` keeps
streaming through the park and wake cycle and only exits once no worker is in
flight. See [background-tasks.md](background-tasks.md).

`--usage-jsonl PATH` writes UTF-8 JSON Lines to a separate file, replacing any
existing file at that path. Console output is unchanged. The file captures
parent-session accounting through engine close. `usage` records carry normalized
engine counters and a turn ID; `status` records carry the turn ID, stop reason,
terminal token totals in `usage`, model-call count and available cost.

Counters absent from engine events are omitted. Some provider normalizers,
for example OpenRouter Chat Completions, OpenAI Responses, and Gemini, can
fill missing counters with zero before the CLI receives them. The file includes
`input_tokens_estimated`, `output_tokens_estimated`, `usage_estimated`, and
`cost_from_table` when the engine event sets them. `cost_from_table` marks a
list-price estimate rather than a confirmed charge.
Harbor ignores these flags when aggregating. Background checkpoint records set
`outside_turn_totals` to `true` and carry their own call count and available
cost. If the process is killed, the file may contain only per-call records or
end with a partial line.

`--effort LEVEL` sets the model's reasoning effort for the run: one of `none`,
`minimal`, `low`, `medium`, `high`, `xhigh` or `max`. OpenAI-style models get
it as `reasoning.effort`. Claude models get it as `output_config.effort`
(`low` to `max`; `none` and `minimal` are OpenAI levels Claude rejects),
lowered to the nearest level the model accepts, and models that take no
effort setting (Claude Haiku 4.5, for one) get none. Without the flag no
effort is sent and the model uses its default. Subagents of the run inherit it.

Permission prompts in `run` depend on where it is running:

- stdin and stdout are both a terminal: you get the same `[y/N/a=always]`
  prompt as the REPL.
- either is piped or redirected: the call is denied, and the model receives a
  message saying the run is non-interactive and that it can be unblocked with
  `--approval-policy never_ask` or a permission rule in `.fluid/config.toml`
  (a project's own config file counts only once the project is trusted).

Questions the model asks with `AskUser` follow the same split. When stdin or
stdout is piped or redirected, nobody can answer, so nothing is posted. The
call returns at once telling the model that no user is attached and that it
should go on with its own best judgment (its recommended option where it gave
one) and state what it assumed. Its prompt and the tool's description say the
same and do not promise an answer. Subagents of the run behave the same way.

### `fluid sessions`

Lists persisted sessions from the JSONL store, newest activity first, as a
table: session id, created, last active, node count, `provider/model` of the
most recent turn, and the first user message. `--limit N` keeps the newest N
rows. `--store DIR` points at a different store directory.

### `fluid config`

Prints the fully resolved configuration as JSON after every layer (defaults,
system, user, project, environment, flags) has been applied. Useful for
checking which provider block and model a run will actually use. See
[configuration.md](configuration.md). For a project you have not trusted it
prints the config without the project layer and says so on stderr; it never
asks.

### `fluid trust`

Records that you trust the project in the current directory (or `--cwd DIR`),
so fluid loads the project's own config, hooks, MCP servers, settings,
instruction files, skills, agents and commands. Until a project is trusted
none of those load: see
[Project trust](configuration.md#project-trust).

| Form | Effect |
|---|---|
| `fluid trust` | Trusts the project: the git repository root, or the directory itself outside a checkout. Prints the folder it recorded. |
| `fluid trust --remove` | Takes the trust back. The next session there leaves the project's files out again. |
| `fluid trust --list` | Prints every trusted folder, one per line. |

The record is `~/.fluid/trusted_projects.json`. `fluid chat` and `fluid run`
ask the same question the first time they start in a project, when stdin and
stdout are both a terminal; piped or redirected, they do not ask, leave the
project's files out and say so on stderr. Run in the home directory the
command exits 1: the home directory is never a project.

### `fluid anchors`

Manages the anchor set: replayable tasks the evolution gate checks for
regressions. Anchors live in `anchors.json` in the skills root.

| Action | What it does |
|---|---|
| `list` | Shows each anchor with its baseline, prompt, checks and last result. |
| `add "<prompt>"` | Adds one anchor. `--title`, `--expect REGEX`, `--forbid REGEX`, `--tool NAME`, `--check-file PATH[:REGEX]` (the last four repeatable), `--tools a,b` to override the replay tool surface, `--anchor-model` to pin the replay model. |
| `rm <id>` | Removes an anchor. |
| `run [id]` | Replays anchors (or one) against the live model and records baselines. Exits 1 if any fails. |
| `harvest` | Drafts candidates from recent project sessions (`--limit N`, default 10) and asks before saving each; `--yes` accepts every valid draft. |

### `fluid evolve`

Guarded harness evolution. A proposed per-model guidance edit
(`~/.fluid/guidance/<stem>.md`) commits only if it passes validity,
improvement and retention (the anchor replays) in the commit gate; otherwise
it is parked with reasons.

| Action | What it does |
|---|---|
| `propose --stem S` | Proposes content from `--file` or `--content`, with `--why`, a motivating case (`--motivation-prompt`, `--motivation-expect`, `--motivation-tool`) or `--no-motivation`, `--budget N`, `--allow-no-anchors`. Exits 1 when parked. |
| `run` | Evaluates synthesizer-queued proposals through the gate (live replays). `--budget`, `--allow-no-anchors`. Exits 1 if any was parked. |
| `pending` | Lists synthesizer-drafted proposals awaiting the gate. |
| `parked` | Lists proposals the gate refused, with reasons. |
| `log` | Lists committed evolutions. |

### `fluid import-settings`

Previews (and with `--apply`, copies) portable Claude Code and Codex content
into `~/.fluid`. Nothing is overwritten, credential-bearing MCP values become
`${VAR}` placeholders you fill in, and provider runtime settings are never
enabled. `import-claude` and
`import-codex` are aliases that preselect one source.

| Flag | Meaning |
|---|---|
| `--source claude\|codex` | Which provider home to inspect. Repeat for both; the default is both. |
| `--source-home DIR` | Home directory holding the provider settings (default: your home). |
| `--destination-home DIR` | Home directory that receives `.fluid` content (default: your home). |
| `--select ID` | Apply only this preview item. Repeatable. |
| `--apply` | Copy the selected ready items. Without it the command only prints the preview. |

## Common options

`chat`, `run`, `config`, and every `anchors` and `evolve` action share these
flags (`--resume`/`--continue` only matter to `chat` and `run`). Flags are the
highest-precedence config layer, so they beat `FLUID_*` environment variables
and every config file.

| Flag | Config key it sets | Meaning |
|---|---|---|
| `--cwd DIR` | `cwd` | Working directory for config and instruction discovery, and for the environment block in the prompt. |
| `--provider NAME` | `default_provider` | A provider block name from config (`anthropic`, `openai`, `openrouter`, `local`, `claude`, or your own). |
| `--model NAME` | `model_override` | Model id for this run. It beats both `default_model` and the selected provider block's own `model` line. `FLUID_MODEL` is the environment equivalent. |
| `--store DIR` | (store path, not config) | JSONL session store directory. Default `$XDG_DATA_HOME/fluid/sessions`, or `~/.local/share/fluid/sessions`. |
| `--code-mode` | `code_mode = true` | Expose tools through the guarded Python subprocess kernel (`run_python`) instead of one call at a time. |
| `--continual` | `continual = true` and `code_mode = true` | Journal kernel cells and synthesize reusable skills in the background. Implies code mode. |
| `--skills-dir DIR` | `skills_dir` | Root for persistent skills (default `~/.fluid/skills`). |
| `--approval-policy never_ask\|on_write\|always_ask` | `permission.approval_policy` | When the harness asks before running a tool. See Permissions below. |
| `--resume SESSION_ID` | — | Continue an existing session from the store. The engine rehydrates the deferred tool catalog, compaction state, and any recorded background tasks on the first turn. |
| `--continue` | — | Same as `--resume` with the most recently active session in the store. |
| `--trust-project` | — | Load this project's own files for this run without recording trust. For scripts and CI that run in a checkout they control. See [Project trust](configuration.md#project-trust). |

`--resume` with an unknown id, or `--continue` on an empty store, prints
`fluid: no such session: ...` on stderr and exits 2.

## REPL slash commands

Anything starting with `/` is handled by the REPL instead of being sent to the
model.

| Command | What it does |
|---|---|
| `/help` | Lists the commands below and reminds you how to resume the session later. |
| `/context`, `/usage` | Prompt size against the context window: total tokens and percentage, one row per category (base prompt, instructions, tools, messages, and so on, with deferred tools marked as not in the prompt), free space, the last call's cache hit rate with read/write/input counts, and compaction stats when any compaction has run. |
| `/tools` | Every registered tool, one per line, with `loaded` or `deferred` and its risk level. |
| `/skills` | Every discovered `SKILL.md`: name, scope (global or project), and description. |
| `/tasks` | Background workers known to the CLI host: task id, kind (`task` or `monitor`), status, description. |
| `/cancel <task_id>` | Kills a running worker (the whole process tree for `Monitor`). Reports `cancelled <id>` or `no running task <id>`. |
| `/model [name]` | Shows the current model, or switches to `name` for the rest of the session. |
| `/questions` | Lists questions the model asked that are still waiting for an answer. |
| `/answer <request_id> <text>` | Answers a pending question. |
| `/fork <node_id>` | Forks the session at a node; later turns grow from the fork. |
| `/rewind <node_id>` | Moves the session head back to a node. |
| `/exit`, `/quit` | Leaves the REPL. Ctrl-D does the same. |

Ctrl-C during a turn interrupts it; a second Ctrl-C within 2 seconds, or
Ctrl-C at the prompt, quits with exit code 130.

Any other `/name` is looked up as a user-defined command: a
`~/.fluid/commands/<name>.md` or `.agents/commands/<name>.md` file, rendered
with `$ARGUMENTS`, `$1`, `$2`, inline `` !`command` `` output, and `@file`
contents, then submitted as a turn. An unknown name prints
`unknown command: /name (try /help)`.

While a background worker runs, the prompt comes back immediately. Worker
events (`started`, `finished`, `failed`, `cancelled`, session parked and
woken) and the wake turn that delivers results are rendered as they arrive.
A worker that finishes while the model is mid-reply has its note held until
the turn ends.

## Permission prompts

The harness classifies every tool call as `safe`, `write`, or `destructive`
and combines that with the approval policy:

| Policy | Behaviour |
|---|---|
| `never_ask` | Run everything without asking. |
| `on_write` (default) | Ask before `write` and `destructive` calls; run `safe` calls. |
| `always_ask` | Ask before every call. |

`Bash` is statically a `write` tool, but a command the classifier can prove is
read-only (`git status`, `ls`, `grep ... | head`, `git log --oneline -5`, and
similar: no redirection, no substitution, no program outside the allowlist) is
treated as `safe` and runs without a prompt under `on_write`. The allowlist is
in `fluid/tools/builtins/bash_risk.py`.

When a prompt appears it looks like

```
  [permission] Bash (risk=write) {'command': 'uv run pytest'}
  allow Bash? [y/N/a=always]
```

| Answer | Effect |
|---|---|
| `y`, `yes` | Allow this one call. |
| `a`, `always` | Allow this tool for the rest of the session. For `Bash` the allow is scoped to the programs the command runs: answering `a` to `uv run pytest` covers later `uv` commands, not `rm`. A configured `[[permission.rules]]` entry still wins over a session allow. |
| anything else, or Enter | Deny. The model is told the user denied it at the prompt and should not retry the same action through another tool. |

A prompt nobody answers within 15 minutes is denied, on both engine legs, so a
turn cannot stay parked on it forever.

Three identical calls in a row force one extra prompt regardless of policy, to
break retry loops; under `never_ask`, where nobody may be watching, the call is
denied with an explanation instead. Denials from a configured rule, from the prompt, and from a
non-interactive run each carry a different message so the model knows whether
to ask, stop, or suggest a config change.

Child agents started through `Task` inherit the parent's policy and rules; in
the REPL their prompts come to the same `[y/N/a=always]` line.

## Output format

The REPL and `run` write the same stream: assistant text inline, thinking
under a `[thinking]` marker (dimmed on a terminal), `[tool] Name {...}` and
`[tool] output` lines, `[tool!]` for a failed call, `[hook] ...` for hook
denials and warnings, `[usage] in=... out=... cache_read=... cache_write=...
hit_rate=...` per model call, and `[done] stop=<reason> calls=<n> cost=$<usd>`
when the turn ends. Console output is forced to UTF-8 on Windows.

## Exit codes

| Code | When |
|---|---|
| `0` | `chat` ended normally; `run`'s turn completed (including a user-denied permission). |
| `1` | `run`'s turn ended with an engine error (`[error] ...`); `--tui` without the `tui` extra; `anchors run` had a failing anchor; `evolve propose`/`evolve run` parked a proposal. |
| `2` | Bad arguments (argparse); `--resume`/`--continue` named a session that does not exist; the session is locked by another process; `anchors rm`/`anchors run` named an unknown anchor; `anchors add` rejected the anchor; `evolve propose --file` could not be read. |
| `130` | Ctrl-C ended `chat` or `run`. |

## Environment variables the CLI reads directly

Config-level `FLUID_*` variables are listed in
[configuration.md](configuration.md). These are read outside the config
loader:

- `FLUID_SHELL` — path to the shell the `Bash` and `Monitor` tools run through
  on Windows. Without it, fluid looks for Git Bash in `%ProgramFiles%\Git`,
  `%ProgramFiles(x86)%\Git`, `%LOCALAPPDATA%\Programs\Git`, and on `PATH`
  (skipping the WSL launcher in `System32`), and falls back to `cmd.exe`. On
  POSIX, `$SHELL` is used when it names an existing bash, zsh or ksh;
  otherwise bash is used when it is installed (on `PATH`, `/bin/bash` or
  `/usr/bin/bash`), and without bash an existing Bourne-style `$SHELL` or
  `/bin/sh`. The prompt's environment block names the shell that was picked.
- `FLUID_TRACE_REQUESTS=<dir>` — write every outbound model request body to
  `<dir>/<utc-timestamp>-<n>-<provider>.json` before it is sent. Diffing two
  consecutive files shows exactly where a prompt prefix changed, which is the
  usual cause of a missed cache.
- `XDG_DATA_HOME` — base for the default session store.
- `FLUID_STORE_FSYNC=1` — the JSONL session store fsyncs after every record
  instead of relying on the OS to flush.
- `FLUID_CHILD_ENV_PASSTHROUGH` — comma-separated variable names that still
  reach `Bash` commands and the delegated `claude` child even though they look
  like host secrets (`*_TOKEN`, `*_SECRET`, database settings and similar are
  dropped from what children inherit by default).
- `FLUID_CHILD_ENV_UNSET` — set in an environment a caller hands to a child
  (never the host's own): comma-separated names to drop from what that child
  inherits. The marker itself never reaches the child.
- `FLUID_RESPONSES_ROUTING_ARM` — experimental routing identity for the
  OpenAI Responses client on the Codex backend. `A` (default) sends only the
  body's `prompt_cache_key`; `B` adds the Codex identity headers; `C` is `B`
  plus the `x-codex-turn-state` replay; `D` is `B` plus a turn-start prewarm
  hook, which only logs over HTTP. Unknown values fall back to `A`.
- `CODEX_APP_SERVER_LOGIN_CLIENT_ID` — overrides the OAuth client id used by
  `fluid.providers.openai_responses.codex_oauth`.

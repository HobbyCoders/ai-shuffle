# Configuration reference

fluid reads TOML config files, two optional JSON files, `FLUID_*` environment
variables, and command-line flags, merges them in a fixed order, and builds one
resolved configuration from the result. `fluid config` prints that result as
JSON. The loader is `fluid/config/loader.py`; the typed model it produces is
`fluid/config/model.py`.

## Layers and precedence

Lowest to highest. Each layer deep-merges over the previous one: tables merge
key by key, scalars and lists replace, with one exception noted below.

1. Built-in defaults (`BUILTIN_DEFAULTS` in the loader; listed in full below).
2. `permissions.defaultMode` from the settings.json stack (see below), as an
   approval policy. It sits under every file so a config file, environment
   variable, or flag that names a policy still wins.
3. System: `/etc/fluid/config.toml`, or `%ProgramData%\fluid\config.toml` on
   Windows, if present.
4. User: `~/.fluid/mcp.json`, then `~/.fluid/hooks.json`, then
   `~/.fluid/config.toml`.
5. Project, only for a [trusted project](#project-trust): for each project
   directory, outer first: `<dir>/.fluid/mcp.json`, then
   `<dir>/.fluid/hooks.json`, then `<dir>/.fluid/config.toml` or, if that is
   absent, `<dir>/fluid.toml`.
6. Environment: the `FLUID_*` variables below.
7. Command-line flags (`--provider`, `--model`, `--code-mode`, `--continual`,
   `--skills-dir`, `--approval-policy`, `--cwd`).

Within a scope the TOML file loads after the JSON files, and each `mcp.<name>`
entry is replaced whole rather than merged key by key, so a native `[mcp.x]`
table beats a same-named server from `mcp.json` outright (none of the JSON
entry's `env` or `args` survive).

The exception: `hooks` is additive. Lists from every layer are concatenated,
user hooks first, then project hooks, each in file order. Every other list
(`tools.allowed`, `permission.rules`, ...) is replaced by the higher layer.

The project directories are the ones the settings stack reads: inside a git
checkout, every directory from the repository root down to the directory
fluid was started in (or `--cwd`), so a session started in a subdirectory sees
the same project config, MCP servers, and hooks as one started at the root,
and a nearer directory's values win. Outside a git checkout only the start
directory counts. The home directory is never a project directory, even when
the start directory sits under it.

### Project trust

The project layer loads only for a project you have trusted. Until then the
`fluid` CLI treats everything the project itself supplies as absent:

- its config files (`.fluid/config.toml`, `fluid.toml`), so it cannot set the
  approval policy, turn off `protect_sensitive_files`, add permission rules,
  hooks or MCP servers, or choose a provider or model;
- its `.fluid/mcp.json`, `.fluid/hooks.json`, `.fluid/settings.json` and
  `.fluid/settings.local.json`;
- its instruction files, skills, agents, slash commands, and the plugins its
  settings enable;
- its `.git`: git runs the programs `.git/config` names (filters, diff
  drivers) even for `git status`, so fluid runs no git of its own there, the
  prompt has no git lines, and each git command the agent runs asks first.

In terms of the keys below, `setting_sources` is reduced to what is left
without `project` and `local`, whichever layer named them: a user config,
`FLUID_SETTING_SOURCES` or a flag chooses which scopes load, but none of them
is the trust answer. System, user, environment and flag layers load as usual.

The project is the git repository root, or the start directory outside a
checkout, and a checkout nested inside a trusted folder is its own project:
in a trusted project a git command aimed at such a checkout (or any other
one, by the Bash call's `cwd` or `git -C`) still asks first, and reading a
file in it adds none of its instruction files.
Outside a checkout the `fluid` CLI searches the start directory alone for
instruction files, commands, skills and agents, not the folders above it.
The Claude provider is held to the same bound with Claude Code's own
settings, which needs Claude Code 2.1.239 or newer; an older one is not
started ([security.md](security.md) has the limits).
Trust is recorded by real path in `~/.fluid/trusted_projects.json`, never
inside the project, by one of:

- answering yes when `fluid chat` or `fluid run` asks. They ask once per
  project, and only when stdin and stdout are both a terminal;
- `fluid trust` (see [cli.md](cli.md)), which also works in scripts;
- `--trust-project`, which loads the project for that one run and records
  nothing.

Without a terminal nothing is asked: the project's files are left out and two
lines on stderr say so. Trust is for the folder, not for its contents at the
time, so files that arrive later (a `git pull`, a branch switch) load without
a new question. The rule is the same on Linux, macOS and Windows. A recorded
path is compared as text: a folder that is moved or renamed is asked about
again, and where the file system keeps the spelling you typed (macOS) a path
spelled with different case is too.

This is the standalone CLI's rule. A harness embedder that builds its config
with `load_config` gets the same default and can pass `project_trusted`.

## Top-level keys

| Key | Default | Meaning |
|---|---|---|
| `default_provider` | `"anthropic"` | Name of the provider block to use when `--provider` is not given. |
| `default_model` | `"claude-sonnet-5"` | Model id used when the selected provider block has no `model` of its own. `FLUID_DEFAULT_MODEL` sets this key; a provider's `model` line takes precedence over it. |
| `model_override` | `null` | Highest-precedence model choice: beats a provider's `model` line. Set by `--model` or `FLUID_MODEL`; not normally written in a file. |
| `code_mode` | `false` | Expose tools through the guarded Python subprocess kernel (`run_python`) instead of as individual tool calls. Adds the code-mode addendum to the CLI prompt. |
| `continual` | `false` | Journal the session and synthesize reusable skills in the background. Under `code_mode` the journal records executed cells; without it, a per-tool-call journal is kept, so plain JSON sessions learn too. `--continual` turns this and `code_mode` on together. |
| `continual_model` | none | Pin skill synthesis to one model id regardless of the session's model. |
| `continual_provider` | none | A native provider name whose client runs the synthesis passes. Unset, the session's provider does. The `claude` provider has no native client, so without this it keeps the journal and serves Recall and Remember but never synthesizes. |
| `learner_daily_calls` | none (automatic) | Model calls the background learner may make per UTC day, per store. Unset, a host that says the learner's provider bills a flat-rate subscription gets 200 and everything else 48 (`continual.learner_budget`). Clamped to 4–1,000; the calls kept for consolidation (2 of 48) and the pacing (the gap between passes shortens in proportion above 48) follow the budget. |
| `skills_dir` | none (`~/.fluid/skills`) | Root directory for persistent code-mode skills. |
| `cwd` | `"."` | Working directory for config discovery, instruction files, tools, and the prompt's environment block. |
| `max_tokens` | none | Maximum output tokens per model call. Unset, each request gets the model's own output maximum. |
| `max_model_calls` | `200` | Maximum model calls in one turn before the turn stops with `max_calls`. Set it to `0` for no ceiling at all, leaving the provider the only authority on when a turn ends. |
| `context_window` | none | The model's context window in tokens. Unset, fluid looks the model id up in a built-in table (`fluid/providers/windows.py`): Claude models from the 4.6 generation on 1M, earlier Claude models 200K, any Claude id carrying `[1m]` 1M; `gpt-5*` 400K, `gpt-4.1*` 1,047,576, `gpt-4o*` 128K, `o1`/`o3`/`o4` 200K. An OpenRouter vendor prefix (`anthropic/…`) is stripped before the lookup. A local or unknown model stays unknown: `/context` then shows no percentage or free space and the compaction trigger falls back to the flat `trigger_tokens`. A value here, or `FLUID_CONTEXT_WINDOW`, always wins over the table. |
| `cache_key` | none | Prompt-cache affinity key sent as OpenAI Responses `prompt_cache_key` / OpenRouter `session_id`. Unset, fluid sends the session id, which is right until a conversation is resumed onto a **new** fluid session — that repartitions the provider cache exactly when the prefix is longest and most expensive to re-send. A host with its own durable conversation id sets it here; it must be stable for the life of the conversation and distinct per conversation. |
| `system` | none | Your own base system prompt. When set it replaces the shipped default (`fluid/cli/prompt.py`) entirely; the instruction stack, skills index, and environment block are still appended after it. |
| `base_prompt` | `true` | `false` runs the CLI with no base prompt at all (only instruction files, skills, agents, and the environment block). Ignored when `system` is set. |
| `identity` | none | Inline identity text — durable voice/persona injected as the base prompt's first block. Replaces only the identity block; the operating contract below it always applies (use `system` to replace everything). |
| `identity_file` | `true` | When `identity` is unset, `~/.fluid/IDENTITY.md` fills the identity slot (screened and capped). `false` ignores the file. `FLUID_IDENTITY_FILE` overrides. |
| `model_guidance` | `"auto"` | Model-family guidance blocks (act-don't-narrate; execution discipline). `auto` matches the shipped family tables (Claude-family models get none); `true` always injects both; `false` never; a list of model-id substrings replaces the tables. `FLUID_MODEL_GUIDANCE` overrides (comma-separated list allowed). |
| `setting_sources` | `["user", "project", "local"]` | Which filesystem scopes feed context and settings discovery — the Agent SDK's vocabulary. `user` is the `~/.fluid` tree (global `AGENTS.md`, skills, agents, commands, plugins, `settings.json`, `mcp.json`, `hooks.json`); `project` is the git-root→cwd walk (`AGENTS.md` files, `.fluid`/`.agents` trees, project `mcp.json`/`hooks.json`); `local` is `.fluid/settings.local.json`. An empty list runs filesystem-isolated. `config.toml` layers are never gated — they are harness configuration, and where this key itself can live. `FLUID_SETTING_SOURCES` overrides (comma list; empty = none). |

### `[permission]`

| Key | Default | Meaning |
|---|---|---|
| `approval_policy` | `"on_write"` | `never_ask` runs everything; `on_write` asks before `write` and `destructive` tool calls; `always_ask` asks before every call. Read-only `Bash` commands count as safe under `on_write` (see [cli.md](cli.md#permission-prompts)). |
| `rules` | `[]` | Explicit per-tool decisions, evaluated in order with the last match winning. A matching rule overrides the policy and any session-scoped "allow always". |
| `protect_sensitive_files` | `true` | Default ask-before-touching rules for credential files (`.env`, key files, `.netrc`, …), prepended before your rules so yours override. Skipped under `never_ask`. See [security.md](security.md). |

Each `[[permission.rules]]` entry:

| Key | Required | Meaning |
|---|---|---|
| `tool` | yes | Glob over the tool name: `Bash`, `mcp__*`, `*`. |
| `decision` | no (`"ask"`) | `allow`, `deny`, or `ask`. |
| `input_globs` | no | Table of input field to glob, matched against the stringified value. Every listed field must match. On `Bash` and `Monitor`, a `deny` or `ask` rule on `cwd` also matches other spellings of the same folder (relative, through a link); an `allow` rule matches only what the call wrote. |

```toml
[permission]
approval_policy = "on_write"

[[permission.rules]]
tool = "Bash"
decision = "allow"
input_globs = { command = "uv run pytest*" }

[[permission.rules]]
tool = "Bash"
decision = "deny"
input_globs = { command = "*rm -rf*" }

[[permission.rules]]
tool = "mcp__chrome-devtools__*"
decision = "allow"
```

### `[instruction_files]`

Toggles for the instruction stack (`AGENTS.md` files, skills, agents, user
commands). All default to `true`.

| Key | Meaning |
|---|---|
| `enabled` | Master switch. `false` disables every discovery below. |
| `global` | `~/.fluid/AGENTS.md`. |
| `project` | Root `AGENTS.md` / `AGENTS.local.md` / `AGENT.md` / `AGENTS.override.md`, plus `.fluid/` and `.agents/`. See [Instruction files](#instruction-files). |
| `skills` | `SKILL.md` discovery under `~/.fluid/skills` and each project dir's `.fluid/skills` / `.agents/skills`. |
| `commands` | User slash commands under `~/.fluid/commands` and each project dir's `.fluid/commands` / `.agents/commands`. |
| `nested` | `AGENTS.md` files in subdirectories, surfaced when a tool touches that directory. |
| `plugins` | Enabled plugins from `~/.fluid/plugins` (see below) contribute skills, commands, agents, and MCP servers, namespaced `<plugin>:<name>`. |

The long spellings `discover_global`, `discover_project`, `discover_skills`,
`discover_commands`, `discover_nested`, `discover_plugins` are accepted too.
On top of these toggles, `setting_sources` decides which scopes are read at
all: dropping `"user"` removes the global tree and plugins, dropping
`"project"` removes the project walk.

### Instruction files

Each project directory (the walk from the git root down to the cwd, else the
filesystem root) contributes, in this order: `AGENTS.md`, `AGENTS.local.md`,
`AGENT.md`, `.fluid/AGENTS.md`, `.fluid/AGENTS.local.md`, `.agents/AGENTS.md`.
The global `~/.fluid/AGENTS.md` and `~/.fluid/{skills,agents,commands}` roots
are excluded from project/nested discovery by resolved path: they load only
in the user scope. Other home-level files (including `.fluid/AGENTS.local.md`,
which is not global) and ancestors above home still participate in the walk.
The `fluid` CLI is narrower outside a git checkout: there the walk is the
start directory alone, the folder the [trust answer](#project-trust) is for,
so an `AGENTS.md` in a folder above it does not load. Put the project in a
git repository to get a walk from its root.
`AGENTS.local.md` is the gitignored personal file that layers after the shared
one, the role `CLAUDE.local.md` has in Claude Code; the settings import maps
`CLAUDE.local.md` to it. `AGENTS.override.md` is the Codex convention and does
the opposite: when present it takes `AGENTS.md`'s place in that directory
(`.fluid/AGENTS.override.md` does the same for `.fluid/AGENTS.md`); the local
file still layers after it.

Each instruction file is capped at 24,000 characters (8,000 for a nested
file); past that, the head and tail are kept and a marker names the file so
the rest can be read on demand. Reading is bounded too: at most four bytes
per character of that cap are read from a file (its start and its end, with
a note naming the file between them, so the final rules of a huge file still
arrive; `@` tokens in that kept end stay literal, never imported), and its
`@` imports share one budget of the same size, counted in bytes read, so a
huge file or many repeated imports cost no more. An import
cut this way ends with a note naming it, and imports past the budget keep
their literal `@path`. Skill discovery reads at most 64 KiB of each
`SKILL.md` for its frontmatter; a skill whose frontmatter does not close
within that is left out of the model's skills index with a warning, and the
`Skill` tool still loads it by name. Codex applies a 32 KiB budget to the whole
chain instead, so a chain that fits fluid can exceed Codex's limit.

Skills (`<dir>/.fluid/skills/<name>/SKILL.md`, `<dir>/.agents/skills/...`,
`~/.fluid/skills/...`) and user commands (`<dir>/.fluid/commands/*.md`,
`<dir>/.agents/commands/*.md`, `~/.fluid/commands/*.md`) are one entry per
name: a project entry beats a global one, the directory nearest the cwd beats
an outer one, and within a directory `.fluid` beats `.agents`. Plugin entries
are namespaced `<plugin>:<name>` and never shadow a native one.

The `# Available skills` index lists each skill's name and description; the
header tells the model to load a skill before a task it covers. When the index
lists a plugin skill, one more line follows the header: plugin skills
(`<plugin>:<name>`) are opt-in, used only when the user asks for one or the
task is mainly that skill's job, not because one step (a README, a commit
message) touches its topic. A catalog without plugin skills does not carry the
line. A skill whose frontmatter sets `disable-model-invocation: true` (Claude
Code's field) is left out of the index entirely; the `Skill` tool still loads
it when asked for by name. AI Shuffle's code-mode and Claude CLI legs render
the same note and honor the same field.

### settings.json and plugins

fluid also reads a Claude-Code-schema `settings.json` stack from its own paths
(`fluid/context/settings_stack.py`): `~/.fluid/settings.json` (user), each
project dir's `.fluid/settings.json` (project), and `.fluid/settings.local.json`
(local), merged lowest-to-highest. Provider homes (`~/.claude`, `~/.codex`) are
never read at runtime — the explicit settings import copies from them,
non-destructively. Consumed keys:

| Key | Effect |
|---|---|
| `permissions.allow` / `ask` / `deny` | `Tool(pattern)` entries become permission rules, evaluated before the `[[permission.rules]]` from `config.toml`, so under last-match-wins a TOML rule outranks a settings rule of the same shape and `deny` outranks `ask` outranks `allow` within the settings. A pattern narrows only `Bash` (command), `Read`, `Write` and `Edit` (file path); for any other tool a patterned `ask`/`deny` covers the whole tool and a patterned `allow` is skipped with a warning. |
| `permissions.defaultMode` | Sets `permission.approval_policy` unless a config file, `FLUID_APPROVAL_POLICY`, or `--approval-policy` does: `default` → `on_write`, `acceptEdits` → `on_write` plus allow rules for `Edit`, `Write`, `MultiEdit`, `NotebookEdit` that cover the project's own files only (see [security.md](security.md); a settings `deny` still wins), `bypassPermissions` → `never_ask`. Any other value is ignored with a warning. |
| `env` | Layered over the process environment for the `Bash` builtin's child processes and for each MCP stdio server's spawn (under the server's own `env`). `os.environ` itself is never changed. The same map feeds `${VAR}` expansion in `mcp.json`. |
| `enabledPlugins` | Which plugins under `~/.fluid/plugins` load (below). |
| `enabledMcpjsonServers` | When non-empty, only the named servers load from a project `.fluid/mcp.json`; user `mcp.json` and TOML servers are unaffected. |
| `disabledMcpServers` | Removed from the final server map, whatever their source (config, `mcp.json`, plugin). |

`hooks` is not read from `settings.json`; put the same block in `hooks.json`
(below). `model`, `outputStyle`, and UI keys are ignored.

Plugins use the Claude Code package layout under `~/.fluid/plugins`
(`cache/<marketplace>/<plugin>/<version>` or `marketplaces/...`), enabled via
the settings stack's `enabledPlugins` map. Their skills and agents enter the
system prompt deferred — name + description only; bodies load on demand via
the `Skill` tool or at Task dispatch. The settings import can copy an enabled
Claude plugin (and its enablement entry) straight into these paths.

### `[tools]`

| Key | Default | Meaning |
|---|---|---|
| `allowed` | unset (every tool) | A list makes the tool surface exactly that set. An empty list means no tools. Exact names or fnmatch patterns. |
| `disallowed` | `[]` | Subtracted after `allowed`, so a deny wins. |

```toml
[tools]
disallowed = ["Write", "mcp__chrome-devtools__*"]
```

#### Spill files

Long tool output is cut before it reaches the model, but the cut part stays
recoverable. When Bash, Grep or Glob output passes 12,000 characters, a
code-mode cell's stdout passes 8,000, or a SessionSearch or HistorySearch
listing passes 8,000, the output is written to
`<harness scratch>/tool-output/<tool>-<hash>.txt` (the per-session folder the
"# Harness scratch" reminder names, cleared with it). The model sees the head,
the tail and one marker line giving the cut line range, the character count
and the file path, so it can Read a window or Grep the file instead of
re-running the command. Bash keeps a third of the budget for the head and two
thirds for the tail, where errors and exit summaries sit. If the file cannot
be written, the output is cut to head and tail without a path.

The file holds exactly the text the inline head and tail were cut from, and
the marker never claims more. Bash keeps its first and last 512 KiB in memory
while a command runs and writes the file once, after the ANSI stripping the
inline text gets. It says "full output" only when nothing was dropped; past
1 MiB the marker says "captured output" and how many bytes in the middle were
not captured. A command that times out returns the timeout advice followed by
its output up to the timeout, cut and spilled the same way. A cancelled turn
writes no file. A cell's stdout reaches the host held to 2 MiB (head and
tail), and over that the pointer line says how many chars in the middle were
not kept. The marker is the same for the same output (the file is named by
its content), so a repeated result does not disturb the prompt cache.

Other caps page instead of spilling: WebFetch returns up to 16,000 characters
per call (`offset` for the next page), HistoryExpand 8,000 by default (16,000
at most), SessionView 8,000 (`text_offset` for the next page), and the bundled
TaskList keeps its finished-task entries under 8,000 characters, naming the
rest by id for TaskGet. Running tasks are always listed.

Each session counts how often its output spilled and how often the agent
came back for a spill file in `<harness state root>/spill-stats/<session>.json`
(`spilled`, `read_back` by producing tool and `read_back_by` by reading tool,
each a name-to-count map), and logs each read-back. Only a call's explicit
path counts, after resolving it (`..` and symlinks followed): a Read, Grep or
Glob whose path is a spill file of this session counts once for the tool named
in the file name, and one aimed at the folder itself counts once as
`unattributed`. Output text and shell commands are not scanned. Caps whose
spills are read
back often are cutting too much.

### `[context]`

Knobs for tool-result trimming and the compaction ladder
(`fluid/context/compaction.py`, `fluid/context/trim.py`).

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | `false` disables both trimming and compaction. |
| `trim_only` | `false` | `true` runs tier 1 alone: old tool results become recoverable placeholders, but no turn is ever folded into a digest and no epoch stub is ever written. Ignored when `enabled = false`. |
| `trigger_tokens` | `120000` | Floor for the prompt size at which trimming and compaction start; also the whole trigger when the model's context window is unknown. |
| `trigger_window_ratio` | `0.6` | Fraction of a **known** context window (`context_window`) the prompt may reach before the ladder arms. The effective trigger is `min(max(trigger_tokens, window × trigger_window_ratio), window − headroom_tokens − output reserve)`, so a 200k model keeps the historical 120k trigger while a 1M model gets ~600k instead of compacting at 12% usage. Set `0` to pin the fixed trigger. |
| `headroom_tokens` | `16000` | Reserve kept free below the trigger. |
| `target_ratio` | `0.7` | Compaction aims to bring the prompt down to this fraction of the trigger. |
| `keep_recent_turns` | `3` | Legacy turn-count protection (unknown window or token recency disabled). With a known window the token budget replaces this count; the in-flight turn is never folded whole by guarded compaction. |
| `image_trigger_ratio` | `1.0` | Fraction of the arming threshold at which delivered images are consumed (swapped for a placeholder, sibling text kept). `1.0` is the same trigger as the other rungs; lower reclaims image bytes earlier; `0` holds them until overflow recovery. Image consumption only ever happens on the first model call of a turn — a rewrite between two calls of one turn breaks a prefix the provider cached seconds earlier. |
| `max_resident_span_digests` | `20` | Span digests kept in the prompt before they fold into an epoch stub. |
| `epoch_fold_spans` | `10` | How many span digests fold into one epoch stub. |
| `intake_stub_chars` | `25000` | User text blocks longer than this render as a stub (preview + `HistoryExpand` pointer) from the very first request. |
| `tool_result_stub_chars` | `50000` | Non-error tool results longer than this render as a stub immediately — a single monster result can never overflow the window before the batch trigger fires. Errors are never stubbed. |
| `keep_recent_tool_results` | `5` | Most recent tool results that are never trimmed. |
| `min_result_chars` | `2000` | Results shorter than this are left alone by the trimmer. |
| `elide_old_args` | `false` | `true` renders the input of an old tool call whose result is already trimmed as a small JSON summary instead of the full arguments. |
| `user_turn_text_cap` | `2000` | Characters of a real user's turn-start request a digest keeps (render version 2 and later). Wake and harness notices keep the shorter built-in cap. |
| `below_threshold_skips_retry` | `true` | A decision below the trigger, or a batch that reclaimed nothing, does not arm the retry watermark, so the first call that really crosses the trigger compacts at once. `false` restores the old arming. |
| `image_rung_in_batch` | `true` | Image consumption runs inside the size batch, so a due batch is not split into two rebuilds when images alone pull the prompt under the trigger. `false` restores the old early return. |
| `deep_target_window_ratio` | `0.15` | Automatic full-ladder batches and manual Compact now aim for this fraction of the **user-selected session limit**, not the model maximum (400k → ≤60k; 256k → ≤38.4k), or the `target_ratio` target when lower. `0` keeps the trigger-relative target. Irreducible overhead may prevent reaching it; reported sizes are actual calibrated estimates, never the target substituted as an outcome. |
| `hard_window_ratio` | `0.75` | With `hard_margin_tokens`, sets the hard ceiling: the lower of this fraction of the window and the window-protection limit minus the margin. Above it a batch must land at or under the trigger. `0` turns the hard zone off. |
| `hard_margin_tokens` | `32000` | Distance kept between the hard ceiling and the window-protection limit, sized for the largest single-call jump seen in production. |
| `shortfall_watermark` | `true` | A batch that still leaves the prompt above its target makes later mid-turn calls wait until that much more is reclaimable, so one shallow batch is not followed by another a few calls later. The hard zone and window protection ignore it. |
| `recency_tail_tokens` | `8000` | With a known window, the newest history up to this many tokens (or `recency_tail_window_ratio` of the window, whichever is smaller) stays verbatim. `0` restores the turn and result counts. |
| `recency_tail_window_ratio` | `0.02` | Window fraction that caps the verbatim recency tail. |
| `recency_tail_calls` | `2` | The newest model calls protected by the normal recency tail. If completed-turn recency prevents the deep target, older completed turns can be folded too; newest in-flight work stays intact. |
| `turn_budget_window_ratio` | `0.2` | When the turn in flight holds more than this fraction of the window and the prompt is past `turn_budget_floor_ratio`, the guarded rung trims that turn's results older than the recency tail. `0` turns the rung off. |
| `turn_budget_floor_ratio` | `0.45` | Window fraction the prompt must reach before the turn-budget rung may run. |
| `window_floor_waiver_ratio` | `0.9` | At or above this fraction of the window, a batch commits whenever it frees `window_floor_waiver_tokens` or more, instead of needing the usual 5% reclaim. `0` keeps the 5% floor everywhere. |
| `window_floor_waiver_tokens` | `2000` | Smallest reclaim that commits near the window. |
| `wake_aware_turns` | `true` | Turns started by an unpark, a wakeup or a peer message do not count toward `keep_recent_turns`, so a run of wakes cannot push a real user turn out of the protected set. |
| `cache_schedule` | `true` | When the engine reports the cache state, rewrites are priced against it: below the opportunistic floor nothing is built, under the trigger a batch commits only on a cold cache, and over the trigger a warm rewrite waits until deferring costs as much as rebuilding. The hard zone and window protection always commit. |
| `opportunistic_floor_window_ratio` | `0.45` | Window fraction below which the cache-priced schedule never builds a batch. |
| `summary_enabled` | `false` | Opt-in model-written checkpoint tier, independent of mechanical tiers 1–3. AI Shuffle enables it for native sessions. An already persisted checkpoint still renders when this switch is off. |
| `summary_trigger_window_ratio` | `0.10` | Build after a turn when compacted residue exceeds this fraction of the known window. Unknown window disables automatic builds, not manual compaction. |
| `summary_max_output_tokens` | `4000` | Output budget of the checkpoint side call; also the fallback output allowance in `compaction.projectedAfterCompactTokens`. |
| `summary_input_cap_tokens` | `120000` | Maximum chars/4 input estimate. Beyond it, retain the previous checkpoint and newest rendered material. |
| `summary_model` | none | Override the session model for the no-tools side call, using the same provider. |
| `sweep_mode` | `"shadow"` | The turn-boundary sweep of old tool results and already-seen images. `"off"` plans nothing, `"shadow"` logs what it would reclaim without changing the prompt, `"on"` commits it. |
| `sweep_keep_tokens` | `20000` | Cap for the newest earlier-turn results left by a sweep; with a known limit the allowance is the smaller of this cap and **1%** of the limit. |
| `sweep_pin_tokens` | `16000` | Cap for next-turn `HistoryExpand` result pins, newest first; with a known limit the allowance is the smaller of this cap and **0.5%** of the limit. |
| `sweep_min_reclaim_tokens` | `2000` | Smallest reclaim for which a sweep commits on its own on a cold cache. |
| `render_version` | current (`2`) | Renderer version new compaction decisions use. Stored decisions keep the version they were made under, so changing this never re-renders an old session. `1` is the original renderer. |
| `steer_receipt_chars` | `1000` | From render version 2, a harness notice at least this long renders, once compacted, as a short receipt with a `HistoryExpand` ref. User and peer messages stay verbatim. |
| `steer_receipt_preview_chars` | `300` | Characters of the notice that the receipt quotes. |
| `intent_pin_tokens` | `4000` | Cap for epoch stubs' verbatim user-request pins; new folds use the smaller of this cap and **0.5%** of the known limit. Each fold persists its budget so a later limit change cannot rewrite a cached checkpoint. |

Checkpoints use a guided layout for requests, constraints, decisions, exact
identifiers, completed/pending work, errors and open questions. The engine builds
one in the background and applies it only at a cold turn boundary or a due
compaction batch. Manual Compact now can wait for a build after the guarded
mechanical ladder. An automatic batch also waits if compacted residue still
exceeds the 15% target and no suitable checkpoint is ready. Failed, empty or truncated
builds are dropped; the ladder still works. Summary text is persisted with the
tier-4 event, re-rendered without another model call, and ignored off its original
path. Original nodes stay available for recall. Side-call usage/cost is recorded
separately with `auxiliary_source="checkpoint_summary"` and no context snapshot.
The projected post-compact size is a calibrated estimate, not a promise about a
future model's output or billing.

The target includes system instructions, tools and retained in-flight work.
These can exceed 15% by themselves, especially on small windows: a 12k static
prefix already exceeds a 32k window's 4.8k target. Compaction then folds all
eligible completed work and uses a checkpoint if it saves more; it does not
truncate safety instructions, memory pins or newest in-flight work to claim a
win. The Context Compacted row reports the resulting size even above target.
Trigger thresholds and cache pricing are unchanged; successful 15% batches sit
well below the 45% opportunistic floor and 60% normal trigger. Existing retry
watermarks still hold shallow/unreachable batches until more is reclaimable.

A trimmed result is replaced by a placeholder that states how many characters
were removed, quotes the first 160 characters of the original, and carries a
`node_...` ref that `HistoryExpand` or `HistorySearch` can recover. When those
two builtins are off the session's surface (a `tools.allowed` list without
them, or an embedding host that never wired recall), the placeholders, digests
and stubs say instead that the content is not recoverable in this session and
name the way back that exists: re-running the tool, or asking the user.

An **image** result gets a different placeholder, because recall is a text path
and cannot put an image back: it says so outright and names the re-Read path
from the result's own `[image: <path>, …]` caption. Images are consumed once —
a later assistant node is the evidence one model call already saw them — and
that trim now reports itself as a `ContextCompaction` event with
`reason="image_consumed"`, so an image leaving the context is visible in the
transcript instead of silent. `HistoryExpand` on a node that carried an image
says the same thing rather than returning the caption alone.

`trim_only = true` is the embedding contract for host apps that want the
context saving without the model ever reading a machine summary of its own
history. In library terms it is
`CompactionConfig(enabled=False, trim=TrimConfig(enabled=True))`, and it means
exactly: tier-1 trim runs on its own trigger, oversize payloads still render as
stubs (a stateless size policy, not a tier), tiers 2 and 3 never run — not on
the trigger, not on an overflow escalation, and not from promotion decisions
rehydrated from an earlier session. The stored tree keeps full fidelity either
way.

### Memory

There is no `[memory]` table and no model-curated memory file. Declarative
memory belongs to the continual learner (`continual = true`): its synthesizer
distills remembered facts from session journals into
`<skills_dir>/memories.json` alongside the skills, and each session's prompt
carries a frozen `# Memory` snapshot of that list. Every entry is screened for
prompt-injection patterns and credentials. Episodic recall is the session
store: `SessionSearch` lists and searches past sessions, `SessionView` opens
one.

The store holds three tiers, each with its own live cap. A save is never
refused for lack of room: when a tier is full, its least useful entry moves to
the searchable archive. Usefulness is the entry's last activity (an update or
a `Recall` hit) plus seven days of credit for each recall, up to ten.

| Tier | Written by | Lifetime | Live cap |
|---|---|---|---|
| user | `Remember` with `user_requested: true` (the user asked, or corrected a fact) | Permanent. Only the user can change it. Consolidation can't retire it. | 256 (archive keeps up to 256 more) |
| agent | `Remember` without `user_requested` | 120 days from the last recall or re-save. Consolidation can merge or retire it. | 120 |
| learned | Synthesizer, from session journals | 90 days from the last recall | 40 |

A non-user fact that names a branch or worktree, such as `fix/foo` or
`.fluid/worktrees/foo`, lives 14 days. The non-user archive keeps up to 200
entries and trims learned facts first. Consolidation runs every two days. Each
pass reviews one section of the store, and the next pass starts where it left
off. Synthesis can't spend the last two daily inference calls, so
consolidation keeps a share of the budget.

Every memory has one style: its full text (up to 2,000 characters) and a
`when` line of up to 140 characters that names the situation in which a future
agent should load it, such as "When choosing a model for a subagent". It is not
a summary. `Remember` requires `when` on a new save; a correction keeps the old
line unless it passes a new one. Facts without one (older stores, learned facts)
are listed by their first sentence instead. That line is derived when the
snapshot is built and is never stored.

Memory health reports how many facts still have no written line. New saves
set their triggers when they are saved; nothing backfills old facts.

The `# Memory` snapshot has two parts:

- **ALWAYS memories.** These are user facts saved with `always: true` because
  the user asked for the rule in every chat. They come first, in full, under a
  heading that says they were saved at the owner's request. An agent can't set
  `always` on its own. The ALWAYS memories one session can see (global plus
  that project's) share 3,000 characters. A save past that is refused, and the
  refusal lists the current ones by ID and `when` line, so the agent can ask
  the user which to drop.
- **The index.** Every other fact in scope gets one line, `- [id rN; source]
  <when line>`, ordered by match with the task, then the current project, then
  usefulness. The lines share 10,000 characters, and the rest are counted on
  one line. The model fetches the full text with `Recall(ids=[...])` (live or
  archived, by local or replica ID) before relying on a fact. Keyword `Recall`
  also searches `when` lines.

When the user changes how the agent should work, the agent recalls the memory
on that topic and corrects it (`memory_id` plus `expected_revision`) rather than
adding another dated rule. `key` is an optional stable slot. A new save under a
taken key is refused with the existing ID and revision, so one retry updates
it. `Remember` with `replaces: [ids]` archives the older facts on the same
topic. It does not delete them: their text and history stay, `Recall` shows
them as superseded, and forgetting the replacement brings them back. Only a
user-requested save can replace a user fact, and only in a compatible scope
(the same scope, or a global save over a project fact). A new user or agent
save also lists up to three similar facts in its receipt, so the agent can
fold them in with `replaces`. Nothing changes until it does.

Stores written before the tiers existed are migrated in place. An old
protected entry stays a user fact if its key or text shows that it records the
user (for example `profile.*` or `The user prefers…`). Any other old protected
entry becomes an agent fact. It gets at least 30 days of grace, or 7 days if it
names a branch or worktree.

### `[[hooks]]`

Shell commands run on lifecycle events: around tool calls, at turn and session
boundaries, before compaction, when a subagent stops, and on notifications. Full
contract (stdin payload, exit codes, `updated_input`) in [hooks.md](hooks.md).

| Key | Required | Default | Meaning |
|---|---|---|---|
| `event` | yes | | `PreToolUse`, `PostToolUse`, `TurnStart`, `TurnEnd`, `SessionStart`, `SessionEnd`, `PreCompact`, `SubagentStop`, or `Notification`. Claude Code's `UserPromptSubmit` and `Stop` are accepted as `TurnStart` and `TurnEnd`. |
| `command` | yes | | Shell string, run through the same shell as the `Bash` tool with `cwd` as its working directory. |
| `matcher` | no | every tool | Tool-name filter for tool events: a glob, or a regex when it contains `^`, `|`, or `(`. |
| `timeout` | no | `60` | Seconds before the hook is killed and treated as allow. |

```toml
[[hooks]]
event = "PostToolUse"
matcher = "Edit|Write"
command = "ruff format --quiet ."
```

`~/.fluid/hooks.json` and each project directory's `.fluid/hooks.json` accept
the Claude Code `settings.json` hooks shape; `UserPromptSubmit` maps to
`TurnStart` and `Stop` to `TurnEnd`. The settings import copies the `hooks`
block of `~/.claude/settings.json` and a project's `.claude/settings.json` /
`.claude/settings.local.json` into these files (merging per event when the
file exists).

### `[providers.<name>]`

Every provider block has the same keys; `kind` decides which client is built.

| Key | Default | Meaning |
|---|---|---|
| `kind` | `"anthropic"` | `anthropic`, `openai_responses`, `openrouter`, `local`, or `delegated_claude`. |
| `model` | `""` | Model id for this provider. Empty falls back to `default_model`. |
| `base_url` | none | Override the endpoint. Required for `local`. |
| `api_key_env` | none | Environment variable holding the API key. The Anthropic, OpenAI, and OpenRouter clients also fall back to `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, and `OPENROUTER_API_KEY` respectively. |
| `tool_style` | `"native"` | `text` switches to the `<tool_call>` text protocol for models without reliable native tool calling. See [local-models.md](local-models.md). |
| `stream_deadline` | `900` (seconds) | Wall clock for one whole model call. The HTTP timeout is per read, so a provider that keeps emitting bytes — a degenerate generation, an upstream streaming padding — resets it forever; this bounds the call itself and surfaces as a retriable error. `0` disables it. |
| `first_byte_timeout` | `60` (seconds; off for `local`) | Every native kind. How long a call may wait for its first byte (the response headers, then the first SSE event) before it is abandoned. Headers that never arrive are retried like a read timeout (on the transport-retry budget, which is 0 for `openrouter` by default); a `200` followed by silence is not re-sent by the client (`anthropic` reports it as a transport failure; `openrouter`, `local` and `openai_responses` as a truncated stream, which the engine retries as an empty response). The chat/completions kinds also keep a fixed 30 s wait for the first data event after the headers. Raise it for a gateway that sends nothing until the upstream model's first token; `0` disables it. |
| `pre_content_heartbeat_budget` | `90` (seconds) | `openai_responses` only. How long an accepted response may send nothing but its own `response.created` and heartbeats (no reasoning item, no output) before the client closes it and re-sends the request, on the same retry budget as a retriable in-stream error. Each such re-send, and each one after a retriable error before content, is published as a `ProviderRetry` event. `0` disables it. |
| `extra` | `{}` | Request-body fields merged into every request. Honoured by `local` (llama.cpp `cache_prompt`, samplers, Ollama `options`). |

The built-in blocks:

```toml
[providers.anthropic]
kind = "anthropic"
model = "claude-sonnet-5"
api_key_env = "ANTHROPIC_API_KEY"

[providers.openai]
kind = "openai_responses"
model = "gpt-5-codex"        # placeholder; Codex model ids depend on the account
api_key_env = "OPENAI_API_KEY"

[providers.openrouter]
kind = "openrouter"
model = "openai/gpt-5-mini"
api_key_env = "OPENROUTER_API_KEY"

[providers.local]
kind = "local"
base_url = "http://127.0.0.1:8080"

[providers.claude]
kind = "delegated_claude"
model = "claude-sonnet-5"
```

`delegated_claude` runs the official `claude` CLI as a subprocess and uses its
login; `api_key_env` and `base_url` do not apply. The `openai_responses` client
can also authenticate with Codex/ChatGPT subscription OAuth when an embedding
host hands it an auth object; the CLI config path uses the API key.

Because the child CLI resolves its own tool surface — from its settings files,
its MCP config, and the tool flags Fluid passes it — the delegated engine does
not know what that child can call until the CLI says so. It says so in the
`init` frame it writes at the start of every turn. Fluid reads the announced
`tools` and `mcp_servers` from that frame, keeps them on the loop as
`cli_tools` and `cli_mcp_servers` (both `None` until an `init` frame carries a
tool list), and publishes them on the event stream as a `DelegatedSurface`
event with the same two tuples. The event also records what the CLI said about
itself (`cli_version`, `permission_mode`, `model`, `api_key_source`), its own
session id (`cli_session_id`), and the environment Fluid forced on it
(`child_env_overrides`). It fires once per turn and is purely informational:
nothing in the turn depends on it, and it never reaches the model. Subscribers
use it to show, log, or check the tools the child actually has and which CLI
build served the session.

What the child CLI is given, and what it is not:

- The system prompt is Fluid's, compiled for that leg: the native-only
  builtins (`HistoryExpand`, `HistorySearch`, `ToolSearch`) are left out, since the bundled bridge cannot serve them,
  and the prompt tells the model that Fluid's tools appear under the
  `mcp__fluid_bundled__` prefix. `code_mode` is ignored on this leg, with a
  note on stderr: the CLI runs its own tool loop and has no `run_python`.
- MCP servers come only from the config Fluid writes: the bundled bridge plus
  every `[mcp.<name>]` entry (rewritten into the CLI's `.mcp.json` shape).
  The CLI is started with `--strict-mcp-config`, so servers named in its own
  settings files are not connected.
- The bundled bridge is `alwaysLoad`, but a host can keep individual tools
  behind the CLI's ToolSearch with `bridge_deferred` (a predicate over
  registry names): those tools are listed with `_meta`
  `anthropic/alwaysLoad: false`, which Claude Code 2.1.285 and newer honours
  per tool. The CLI then shows them by name only and loads a schema when the
  model searches for it; names and calls are unchanged. An older CLI ignores
  the key and loads every tool. AI Shuffle loads only
  `DELEGATED_LOADED_TOOLS` (`app/core/provider/fluid_tool_bridge.py`), which
  took the CLI's "MCP tools" row from 30k to 12k tokens;
  `AI_SHUFFLE_PERF_BRIDGE_DEFER=0` on the worker loads everything again for
  sessions started afterwards. A direct call to a deferred tool fails until
  its schema is loaded, so when a tool AI Shuffle's own prompt text names is
  deferred (a bridged tool outside that set, or the browser server's), the
  delegated prompt adds one line: if a named tool is not in the model's tool
  list but ToolSearch is, load it with ToolSearch `select:<its full mcp__
  name>`. The prompt names each app tool by that exact callable name
  (`mcp__fluid_bundled__mcp__builtins__Task`, `mcp__fluid_bundled__Plan`),
  never as a suffix to compose. When the
  CLI's ToolSearch is off, every tool is listed and no ToolSearch is, so the
  line asks for nothing.
- The `--resume` handle is kept per session. A handle the CLI rejects (its
  own store was pruned, or the id came from another machine) is dropped, the
  CLI restarted without it, and the turn replayed once into a fresh CLI
  conversation; the new handle is what gets stored.
- A result the CLI marks as failed ends the turn with an error, not a
  completion. The one exception is `error_max_turns`, a stop reason.
- After the CLI compacts the main conversation (automatically, also in the
  middle of a turn, or on `/compact`), its `SessionStart` hook with source
  `compact` puts the session ledger back and then, when the host passes a
  `compact_context` (an async callable returning a list of
  `fluid.engine.compact_restore.RestorationSection`, text, or `None`, as AI
  Shuffle does with its per-turn memory, working record, Away mode, scratch,
  date and branch note), that note. A mid-turn compaction folds the user
  message that carried the note into the summary, so without this the model
  works without it until the next user message. The provider gets 5 seconds;
  one that fails, overruns or returns nothing is logged and skipped, and the
  hook answers as before. Its sections share a 24,000-character bound: each
  has its own optional bound, they claim room in `priority` order and keep
  their given order in the note, and a section that does not fit whole is
  cut (only when marked `cuttable`, and only if at least 1,000 characters of
  it fit) or left out. Plain text is one cuttable section. Each section's
  outcome (`delivered`, `cut`, `omitted`) is logged, kept in the loop's
  `last_restoration` and stored as a `compaction_restoration`
  `DelegatedDiagnostic`; a section's `on_delivered` runs only when it went out
  whole, and a note that was cut or left something out is not credited, so
  the next turn puts the context back as after no put-back at all. The CLI fires the same hook for a
  subagent's compaction, with nothing in the payload to say so (2.1.289); the
  loop tells the main thread's apart by the `system/status` `compacting` frame
  the CLI writes first, and a subagent gets the ledger but not the note. No
  mod is needed.
- After each CLI start, the first context-usage report that names a window
  (`maxTokens`, with `autocompactSource`) is compared with the window the
  spawn pinned through `CLAUDE_CODE_AUTO_COMPACT_WINDOW`, or with no pin with
  `compaction_window`. A user's own `~/.claude/settings.json` env block can
  override the pin inside the CLI. A difference is logged and stored once per
  pair as a `context_window_mismatch` `DelegatedDiagnostic` (AI Shuffle shows
  a pinned one on the session); the turn is not refused. When the CLI's
  window is the smaller one, `compaction_window` follows it from then on.
- The CLI's `compact_boundary` frame becomes a `ContextCompaction` event
  (reason `cli_auto_compact`, `cli_manual_compact` or `cli_compact`, with its
  token counts) only for the main conversation, told apart by the same
  `compacting` status frame; a subagent's boundary is not reported. A
  boundary the CLI writes between turns is not discarded with the other stale
  frames: it is published and stored at once, and a host reading events from
  its last cursor gets it with the next turn.
- `continual = true` journals the turn and every tool result the CLI reports,
  and serves `Recall` and `Remember` over the bridge. Synthesis passes need a
  native provider, named with `continual_provider`.
- An `allow_always` answer to a permission prompt is remembered for the
  session (scoped the way the native engine scopes it), and the CLI's own
  `permission_suggestions` are echoed back so it stops asking too.
- The system prompt text rides a file (`--append-system-prompt-file`, or
  `--system-prompt-file` for a replacing prompt) in the session's temp
  directory, not the command line, which Windows caps at 32,767 characters.
  Only a CLI known to be older than 2.1.0 gets the text inline.
- Every spawn passes `--allow-dangerously-skip-permissions`, so a session
  started in another mode can switch to `bypassPermissions` later. It does not
  turn Bypass on. The flag is left off when the CLI would run as root outside
  a sandbox (POSIX uid 0 with neither `IS_SANDBOX=1` nor
  `CLAUDE_CODE_BUBBLEWRAP` in the child env), because the CLI exits on it
  there; such a session cannot switch to Bypass later.
- The child always runs with `CLAUDE_CODE_THRIFTY_SONIC=0` (turns off the
  CLI's "do your work through Bash" steer in bypass and auto modes) and
  `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`, in its process env and again in
  the `env` block of `--settings`, so neither the host env nor a user, project
  or local settings file can change them. A managed policy settings file is
  applied after `--settings` and still can. After each CLI process's first turn, Fluid checks the CLI's
  transcript for a bash-first steer it attached anyway; a hit is logged as a
  warning and stored as a `DelegatedDiagnostic` event.
- On Claude Code 2.1.287 and newer the child also loads AI Shuffle's Claude
  Code mod (`fluid/engine/claude_mod`), a plugin of function hooks, which is
  Claude Code's documented "mods" format, passed with `--plugin-dir`. It leaves
  the bash-first steer (the `auto_mode` reminder) out of what the model reads,
  and when the CLI has trimmed the Bash tool description it adds a line
  pointing file reads, searches and edits back to Read, Grep, Glob, Edit and
  Write. The CLI writes type files into any folder it loads a mod from, so
  each session loads a copy in its temp directory, removed when the session
  closes. An older CLI, or one whose version is unknown, gets no flag, and
  `FLUID_CLAUDE_MOD=false` turns the mod off. The override above stays on
  either way: with it, 2.1.287 sends the same request with or without the mod,
  and the mod takes over if a later CLI ignores the variable. A CLI that
  cannot load the mod still runs the turn; the init frame's plugin list says
  whether it loaded, and a steer the transcript check finds says whether the
  mod kept it from the model. `--setting-sources` does not affect the mod.
- `FLUID_BASH_FILE_GUARD` defaults to on. Set it to `false`, `0`, `off`, `no`
  or the empty string to disable the Bash file-work routing guard on both legs
  (restart the session's CLI process after changing its environment). The
  delegated CLI also accepts it in a settings `env` block. The mod's
  `tool.call` hook runs before execution even in `bypassPermissions`; native
  JSON dispatch and code-mode host calls use the same Python gate. A recognized
  single plain file command is refused only when its matching tool can express
  it: Read for one-file cat/head/sed line windows and `tail -n +N`; Grep for
  non-recursive explicit-file searches with line-number/extended-regex options;
  Write for unexpanded text echo/printf redirects or a cat heredoc; Edit for
  literal substitutions in one nonglob file. All `find`, `ls`, `rg` (which may
  recurse implicitly) and recursive grep calls pass: Grep/Glob prune paths
  these shell programs can search. Appends (`>>`), tail-from-end, byte reads,
  grep invert/context/count/files-only modes, regex/glob edits, file copies,
  shell-expanded text and escaped writes always pass. Bare `/proc`, `/sys`, `/dev` and their descendants pass too.
  Deferred tools are not loaded by this check. One leading `cd path &&` is
  recognized; pipelines, substitutions, compound scripts, unknown options,
  command-output filtering and uncertain syntax pass unchanged.
  Native checks the replacement tool's path-scoped PermissionEngine rules;
  if it would be denied, Bash is not refused (its own permissions still apply).
  The CLI documents `tool.list()` as tools the model can call now, but the
  guard does not assume it filters `--disallowedTools`: a non-executing
  `tool.check` must also confirm allow/ask for the replacement path. Denied,
  missing or failed introspection passes the original call. Queries are not
  agent-scoped, so delegated subagent calls also pass unchanged.
  An exact command literal in the latest real user request is exempt (even an
  ambiguous example); intervening task/peer/system notices cannot grant or
  erase it. A refusal includes a short pipeline fallback; it is retry guidance,
  not a turn-ending error or a security boundary. Older CLIs without the mod
  have no delegated guard.
- With the mod loaded and a `plan_usage_sink` (an async callable taking a
  `PlanUsageReport`, as AI Shuffle passes), the mod also reports plan usage.
  On `session.measure`, which the CLI fires after each main-thread turn and
  when a rate-limit window moves a whole point, it posts each window's kind,
  share used and reset time, and nothing else, to `POST /claude-mod/usage` on
  the session's bridge socket: at once when a window moved, otherwise at most
  once a minute, without holding the turn. That route takes its own
  per-session token (it cannot call a tool, and the bridge token cannot post
  to it), loopback peers only, and caps body size, header size and read time;
  `fluid/engine/claude_mod_usage.py` is the report contract and bounds every
  value. The CLI's env carries `FLUID_CLAUDE_MOD_URL`,
  `FLUID_CLAUDE_MOD_SOCKET` (on a Unix socket) and `FLUID_CLAUDE_MOD_TOKEN`
  only in that case; the mod reads them once at session start and unsets
  them, so the commands the model runs do not inherit them. Off a
  subscription the CLI measures no windows and nothing is posted.
- With the mod loaded, every compaction of the main conversation (`/compact`,
  automatic, plugin-started or precomputed) adds one fixed line to what the
  CLI's summarizer is told, after any text typed after `/compact`: "AI Shuffle
  puts its own reminders back after this summary: saved memory, the
  environment note, Away mode and the session ledger. Do not restate them.
  Quote the user's most recent request word for word, and keep open
  questions, decisions and promised follow-ups." It has no setting of its own;
  `FLUID_CLAUDE_MOD=false` turns it off with the rest of the mod. The CLI sends
  these instructions in the summarizer request's last message, after the
  conversation it reuses as a cached prefix, so the line changes no cached
  prefix, and it is the same bytes every time. A subagent's compaction is left
  alone, the mod never vetoes or answers a compaction itself, and the CLI's
  result passes through unchanged. The settings `PreCompact` hook (and so a
  `PreCompact` subscriber on the HookBus) sees the line in
  `custom_instructions`.
- With `claude_mod_compaction` on (the default), the mod's `session.compact`
  hook posts the main conversation's rows and the trigger to
  `POST /claude-mod/compact`, and Fluid compacts them mechanically against the
  stored path (`fluid/engine/claude_mod_compaction.py`), sized by
  `compaction_window`: no summarizer call. The newest request a person wrote,
  and what they typed since, stays whole while only host-started turns follow
  it (`TurnStarted.source` and `.automatic`, never the text). When keeping it leaves
  too little to save, the request folds to its opening and a ref, and a skill
  body kept through host turns may leave, before the compaction is refused. Fluid's own digest, epoch, note
  and stand-in rows name the stored ranges they cover and fold again next
  time. Claude Code's own rows (skill and command text, attachments, hook
  context) stay verbatim for the newest user request and the newest earlier
  request that has any (host-started turns such as `[auto-resume]` do not
  count as requests); older ones leave
  context with their whole text stored as a `ContextArchived` event, which
  `HistoryExpand` and `HistorySearch` read. An archived row's ref is a hash of
  its text, so a row dropped again after an answer the CLI never applied is
  not archived twice, and the recall handle reads only archive events newer
  than the last it saw. Rows with blocks Fluid cannot
  rebuild (images, `ToolSearch` results) are kept or left out whole, never
  rebuilt. When nothing more can be reclaimed the route answers a skip: a
  manual compaction is then left as it is (as on any bridge error), and only
  an automatic one falls back to the CLI's summarizer. Each run of that
  summarizer logs why: Fluid's own refusal text, which holds counts and never
  content, or the type of any other error. Each answer with rows
  carries a transaction id (`compaction_id`, `cmp_…`). The CLI's boundary
  names the last message before the compaction (`logical_parent_uuid`, CLI
  2.1.312), and the posted rows carry those message uuids as handles, so the
  boundary is matched to the answer that ended with (or else held) that
  message, however late it is read or however close two compactions were; a
  CLI that names no parent takes the newest open answer. The matched
  `ContextCompaction` and the `CompactionCheckpoint` written for it (rows that
  stand for the stored path through one node) carry the same id, and a
  re-seed on another worker starts from a checkpoint only together with the
  boundary of its id, at that boundary's place (checkpoints stored without an
  id keep their own place). A boundary with Claude Code's own summary, one
  that names no open answer, and an answer only ready after the mod's 60 s
  wait get no checkpoint. After a compaction the CLI prints the conversation it now
  holds as ordinary frames; the leg recognises them (recorded tool ids and
  uuids, the rows it answered with) and stores none of them again.
- A `tool_policy` that raises (or returns an awaitable that raises) denies the
  call.

A working OpenRouter setup, end to end:

```toml
# ~/.fluid/config.toml
default_provider = "openrouter"

[providers.openrouter]
kind = "openrouter"
model = "anthropic/claude-sonnet-4.5"
api_key_env = "OPENROUTER_API_KEY"
```

```sh
export OPENROUTER_API_KEY=sk-or-...
fluid chat
# or, without touching default_provider:
fluid chat --provider openrouter
```

`--model` (or `FLUID_MODEL`) overrides the block's `model` for one run without
editing the file.

Adding a second block of the same kind is just a new name:

```toml
[providers.fast]
kind = "openrouter"
model = "openai/gpt-5-mini"
api_key_env = "OPENROUTER_API_KEY"
```

Then `fluid run --provider fast "..."`.

A ChatGPT subscription works through the built-in `chatgpt` provider (an
`openai_responses` block with `auth_mode = "chatgpt"`). It needs no API key:
sign in once by device code, then select it.

```sh
fluid login chatgpt            # saves ~/.config/fluid/codex_auth.json (0600)
fluid run --provider chatgpt --model gpt-6-luna "..."
```

`token_file = "<path>"` on the block (or `fluid login chatgpt --token-file
<path>`) uses another login file. Fluid refreshes the login itself under a
file lock. Never give two machines or programs copies of one file: the
refresh token rotates, and a second copy that refreshes ends the login with
`refresh_token_reused`. A file whose `refresh_token` is empty is used as is
and never refreshed.

### `[mcp.<name>]`

MCP servers connected at session start. Their tools appear as
`mcp__<name>__<tool>`.

| Key | Meaning |
|---|---|
| `transport` | `stdio` (default when `command` is set) or `http` (`streamable_http` is accepted; default when `url` is set). |
| `command`, `args`, `env`, `cwd` | stdio: the server process to spawn. |
| `url` | http: the server endpoint. |
| `headers` | http: a table of request headers sent with every call (an `Authorization` bearer token, say). |
| `connect_timeout` | Seconds allowed for the transport to open and the handshake to finish (default 30). A server that misses it is reported as a non-fatal error and the session runs without it. |
| `call_timeout` | Seconds allowed for one tool call, and for any other request to the server (default 60). A call that misses it returns an error result to the model; the connection stays up. The engine's registry adds its own 75 s ceiling around every MCP and in-process call so a wedged transport can never hold a turn. |
| `trust_annotations` | `true` lets a tool's own `readOnlyHint` count: the tool runs without a prompt under `on_write`. Off by default, since the hint is the server's word about itself; a `destructiveHint` always counts. |
| `shutdown_timeout` | Seconds to wait for the server to stop at session end before it is abandoned (default 5). |

```toml
[mcp.filesystem]
command = "npx"
args = ["-y", "@modelcontextprotocol/server-filesystem", "."]
call_timeout = 30

[mcp.remote]
transport = "http"
url = "https://example.com/mcp"
headers = { Authorization = "Bearer ..." }
```

`~/.fluid/mcp.json` and each project directory's `.fluid/mcp.json` accept the
same servers in Claude Code's JSON shape, with or without the
`{"mcpServers": {...}}` envelope: `type: "http"` becomes the streamable HTTP
transport, `type: "sse"` is skipped with a warning (fluid has no SSE
transport), and an entry with `disabled: true` or `enabled: false` is left
out. `${VAR}` tokens anywhere in an entry expand from the process environment
overlaid with the settings stack's `env` (an unset variable expands to the
empty string), and `${CLAUDE_PROJECT_DIR}` expands to the cwd — so the
`${SERVER_KEY}` placeholders the settings import writes in place of
credentials resolve once the variable is set. MCP support needs the `mcp`
extra (`uv sync --extra mcp`), which installs `mcp>=2.0`.

## Environment variables

Config overrides, applied as layer 6 (`env_overrides` in the loader):

| Variable | Sets |
|---|---|
| `FLUID_DEFAULT_PROVIDER` | `default_provider` |
| `FLUID_DEFAULT_MODEL` | `default_model` |
| `FLUID_MODEL` | `model_override` (beats a provider's `model` line) |
| `FLUID_CWD` | `cwd` |
| `FLUID_CODE_MODE` | `code_mode` (`1`, `true`, `yes`, `on` are true) |
| `FLUID_BASE_PROMPT` | `base_prompt` (same boolean spellings) |
| `FLUID_IDENTITY_FILE` | `identity_file` (same boolean spellings) |
| `FLUID_MODEL_GUIDANCE` | `model_guidance` (`auto`/`true`/`false`, or a comma-separated substring list) |
| `FLUID_SKILLS_DIR` | `skills_dir` |
| `FLUID_SETTING_SOURCES` | `setting_sources` (comma list of `user`/`project`/`local`; empty = none) |
| `FLUID_CONTINUAL` | `continual` |
| `FLUID_CONTINUAL_MODEL` | `continual_model` |
| `FLUID_CONTINUAL_PROVIDER` | `continual_provider` |
| `FLUID_MAX_TOKENS` | `max_tokens` (ignored if not an integer) |
| `FLUID_MAX_CALLS` | `max_model_calls` (ignored if not an integer) |
| `FLUID_CONTEXT_WINDOW` | `context_window` (ignored if not an integer) |
| `FLUID_APPROVAL_POLICY` | `permission.approval_policy` |
| `FLUID_CONTEXT_ENABLED` | `context.enabled` |
| `FLUID_CONTEXT_TRIGGER_TOKENS` | `context.trigger_tokens` |
| `FLUID_CONTEXT_TRIGGER_WINDOW_RATIO` | `context.trigger_window_ratio` (ignored if not a float) |
| `FLUID_CONTEXT_HEADROOM_TOKENS` | `context.headroom_tokens` |

Read outside the config loader:

| Variable | Effect |
|---|---|
| `FLUID_SHELL` | Windows only: path to the shell for `Bash`, `Monitor`, and hook commands. Otherwise fluid finds Git Bash itself and falls back to `cmd.exe`. |
| `FLUID_CHILD_NICE` | CPU priority of commands run through `Bash`, read on each call. On POSIX the command's process group (the shell and everything it forks) runs this many nice steps below fluid's own process, capped at 19; on Windows any positive value starts the shell with `BELOW_NORMAL_PRIORITY_CLASS`, which its children inherit. The commands still get idle CPU; only contention with fluid's process is affected. Default `10`; `0` turns it off; a value outside 0..19 or not an integer means the default. A command can still raise its own priority if it has the privilege to (for example under `sudo`). |
| `FLUID_TRACE_REQUESTS` | Directory that receives a JSON dump of every outbound model request. Unset means no tracing. |
| `FLUID_CLAUDE_MOD` | `delegated_claude` only: whether the child CLI loads AI Shuffle's Claude Code mod (see the provider section). Unset means on; otherwise `1`, `true`, `yes`, `on` are on and anything else is off. |
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `OPENROUTER_API_KEY` | Default key sources for the matching provider kinds, and the defaults for `api_key_env`. |
| `XDG_DATA_HOME` | Base for the default session store (`<base>/fluid/sessions`). |

## Code mode details

With `code_mode = true` the model gets a `run_python` tool and a persistent,
subprocess kernel, without an OS sandbox. Every cell is write-class: Ask and
Accept Edits prompt before execution; Bypass approves it. The import/audit/I/O
guards are defence in depth, not a security boundary. Tool calls still pass
through their own host permission gates. Tools are importable in every spelling: `from tools import
Glob`, `import tools; tools.Glob(...)`, `import tools.Glob`, and `from
tools.Glob import Glob`. Standard-library imports are limited to a pure-helper
allowlist (`DEFAULT_ALLOWLIST` in `fluid/codemode/vfs.py`): `json`, `re`,
`math`, `statistics`, `itertools`, `functools`, `collections`, `datetime`,
`textwrap`, `pathlib`, `csv`, `io`, `base64`, `hashlib`, `random`, `string`,
`typing`, `dataclasses`, `decimal`, `fractions`, `enum`, `operator`, `heapq`,
`bisect`, `uuid`, `shlex`, `fnmatch`, `difflib`, `copy`, `pprint`,
`unicodedata`, `html`, `ipaddress`, `struct`, `zlib`, `time`, and
`__future__`. In-process guards deny `open()` and network access; files go
through the permission-gated tools. A failing cell returns a traceback trimmed to the
cell's own frames.

Three things keep a cell's output honest:

- **Result handles.** A tool result over 8 KB (`KernelConfig.ref_threshold`)
  comes back as a `ResultRef` — a `str` subclass whose `repr` is a preview, so
  the payload stays in the kernel and the model slices it there. Every ref is
  filed in the namespace's `_refs` registry under a short id its `repr` prints
  (`<ResultRef #7: 55123 bytes; …>`), so a handle the cell forgot to assign is
  recovered with `_refs[7]` instead of re-running the tool. The registry keeps
  the 50 most recent refs; the previous cell's displayed value stays bound to
  `_`, Python-REPL style. Both survive across cells. A kernel restart rebuilds
  the registry from the refs the checkpoint restored — a ref that was only ever
  reachable through `_refs` does not come back.
- **Fair-share stdout.** A cell's stdout is capped at 8000 chars
  (`KernelConfig.stdout_cap`). The budget is divided across the cell's prints
  rather than kept from the front, so the summary a model prints *last* still
  arrives, and a print cut to a share of 400 chars or more keeps its own tail
  as well as its head. The closing notice names the totals, the budget, the
  heaviest drops, and the `_refs` handles still holding this cell's full tool
  results, so the recovery is a slice rather than a re-run
  (`…[stdout truncated: kept 8000 of 139201 chars across 13 prints — one
  cell's stdout budget is 8,000 chars; heaviest drops: print 11 (-48200),
  print 12 (-31005). This cell's full tool output is held in the kernel:
  _refs[4] (55,123 bytes) — slice it instead of re-running the tools or
  re-printing.]`). When the shares get too thin to show a readable piece of
  every print (a loop printing hundreds of lines), the cell instead shows its
  first and last lines whole with one `…[N lines cut, M chars]…` marker between
  them. A cut cell's whole stdout is also written to a spill file
  (see "Spill files" below) and the result names it. When the part left out has
  a line that looks like a failure, the result says so and gives the number of
  the first such line in the file; what Bash had already cut before the cell
  received it is not covered. The cap is stated in
  `run_python`'s own description.
- **Committed-call manifest.** A tool error aborts the whole cell, so a cell
  that edited three files before failing would otherwise show only a traceback.
  The result appends the calls that already ran, in order, with their targets
  and outcomes, and says plainly that completed Edits and Writes are already on
  disk and must not be re-issued.

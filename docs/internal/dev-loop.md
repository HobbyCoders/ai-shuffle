# Dev loop: a private, live-reloading copy of your branch

One command gives you a running copy of the checkout you are in: its own
throwaway PostgreSQL and data, realistic seed data, a free deterministic fake
AI, Vite hot reload for the UI, and an app restart on every Python change.
Use it to exercise a change in the real app before you push. Private one-worker
instances **pause after about five idle minutes and wake automatically on use**:
app, Vite/esbuild and PostgreSQL stop cleanly, while their data, ports, access
link and TTL stay. Only the small launcher (including the fake services and
paused-port holders) and guardian remain. Reloading a paused page waits for
readiness and redirects back to the same URL; `python -m scripts.devloop wake`
explicitly wakes it too. `status` never wakes an instance. An existing tab may
need a reload after a pause, and connections made during startup may retry.
The first Send after a pause wakes the copy and reloads the page; the draft is
preserved, so **press Send again**. It is not automatically sent twice.

Prefer `--no-vite` when you do not need hot reload: it serves the stamped build
and saves about **0.5 GB per instance**. Use `--no-pause` for stable measurement
runs such as `--seed long` and for long manual sessions. Journeys, live turns,
voice, in-flight requests and meaningful client frames are protected; purely
local typing or scrolling is not observable and does not extend the idle timer.
CI (`--ci`, including `scripts/devloop/ci.py`) and
`--workers 2` **never pause**, regardless of this flag: paired workers need
continuous presence and sync, and CI needs stable journey timing.

The throwaway PostgreSQL **does not wait for the disk**: `initdb --no-sync`, and
`fsync`, `synchronous_commit` and `full_page_writes` off. Creating the schema
otherwise takes most of the start on a slow disk. The data survives a pause and
wake, and an app restart, because PostgreSQL still stops cleanly. A PostgreSQL
crash can lose the last commits, and a machine crash can corrupt the data, so use
`--durable-db` for a crash test too. Writes also look faster than on a real
worker: **add `--durable-db` to `up` when you time writes, commits or startup**
(works with `--workers 2` and `--ci`; `status` shows it as `durable_db`). Branch
previews (`python -m app.preview_run`) are fast too. `scripts.perf.sync_bench` and
the startup rig keep the flushes by themselves. Installed and production
databases always keep PostgreSQL's durable defaults.

Disposable previews, dev loops (both workers), profiling copies and private test
clusters use `dynamic_shared_memory_type=mmap`, including during `initdb` and
retained-data wakeups. The separate desktop source-preview launcher also opts in
on Linux/macOS; Windows keeps its native dynamic shared-memory implementation.
Their dynamic shared memory is backed by files in their
own PostgreSQL data directory, not the container's shared `/dev/shm`, so a forced
stop or guardian cleanup cannot strand `PostgreSQL.*` files there. Normal stops
still use PostgreSQL's bounded fast shutdown. Python supervisor startup warns when `/dev/shm` is
at least 90% full, but never deletes shared-memory files: other instances may
still need them. Installed/production PostgreSQL defaults are unchanged.

Idle is not “no network traffic”: an explicit method/path allowlist covers
observed auth, sidebar, git-status, watch-list, preference and model-capability
refreshes plus chat/sync/HMR reconnects and the selected chat's read-only event feed. Unknown traffic counts as work. While paused, those background
requests receive 503 without waking; other requests trigger wake and receive
a same-URL 307 when both backend and Vite are ready. Holders never forward
traffic and are absent while awake: normal listeners, peer identity, preview
authentication, HTTP bodies, SSE and WebSockets remain unchanged.

With pausing enabled only, `scripts.devloop.child` runs the normal `app.main`
`__main__` startup with an ASGI activity observer, a short pause admission gate,
and a **five-second Uvicorn graceful-shutdown timeout** after the pause gate
confirms no finite request remains. The normal app ends passive event
subscriptions immediately and allows 6.5 seconds by default for finite requests
and active query streams. The Python container supervisor passes its unchanged
30-second stop budget through `SHUFFLE_SUPERVISOR_STOP_SECONDS`; that makes the
finite drain 23.5 seconds and the query-settlement reserve 4.5 seconds, keeping
its 15% share of the supplied budget and leaving two seconds for lifespan. Missing, invalid or outside-10-to-30-second budget
metadata retains the safe default. At the drain deadline only raw query engine
reads are retired, allowing interrupted queries to save terminal turns and
publish memory before lifespan teardown. The dev-only timeout remains a
fallback after admission is closed, not permission to cancel request-owned work.

**Known limit:** the shortest normal stop budget is 10 seconds, lifespan
`stop_running_sessions` can take 25 seconds, and adapter disconnect can take
5 seconds, so a slow database write or stalled disconnect can exceed the
reserve. This is not worst-case cancellation-safe settlement. An idle full-app
shutdown measured 0.282 seconds and the delayed real-query check settled/exited
in 6.856 seconds. On the ten-second budget, a controlled two-second
memory-publication tail exceeds the 1.5-second reserve: terminal history is
persisted and lifespan reached, but the HTTP request fails and replication is
unpublished. Already-written local legacy memory files remain durable, and the
interrupted push stays queued on local disk: the next start publishes it
(last-write-wins; local files are never overwritten), as does the next
qualifying native/project turn. This requires sync to be enabled and the
original files still present. The separate durable `Remember` fact store is not
this legacy replication tail; already-issued `run_sync` writes may finish after
awaiter cancellation. Docker's larger reserve lets the controlled two-second
tail finish within its 30 seconds. Session stops in the lifespan share the same absolute
stop deadline, and both the lifespan and the pre-stop route report unfinished
saving instead of a clean stop
([#1305](https://github.com/HobbyCoders/ai-shuffle/issues/1305)); launcher
budgets are unchanged. Forced disposable dev-loop teardown still has its separate
four-second budget; it is not the normal app's graceful-stop guarantee.

It tracks unknown
HTTP requests, non-heartbeat client frames and voice/unknown sockets without
buffering or changing requests. A private process-identified receipt is written
at most twice per second; missing/stale/unreadable evidence keeps it awake.
The fake-provider log and source edits count as activity. A journey pins the
whole lease using its process identity, even during long waits. Durable active
runs, running/interrupting/draining turns, background tasks and queued/running
git operations prevent pausing. A failed busy check keeps it awake. No live
app or database is consulted. CI and `--no-pause` retain `python -m app.main`
without the observer or the dev-only timeout.

Before SIGTERM, the child atomically closes admission only if no finite request
or new foreground activity appeared since the idle decision. The launcher then
rechecks durable busy work. Late HTTP requests receive 503 with `Retry-After`;
late client frames get an explicit “message NOT sent” error and a retryable
WebSocket close, rather than reaching a shutting-down app. In that narrow
admission-window race, the current chat client can clear the error and optimistic
text on reconnect without restoring the draft: the message is not delivered and
must be retyped. This is distinct from an already-paused tab's preserved draft.
Use `--no-pause` to avoid that test-copy-only limit. A failed proof aborts
the pause. An uncommitted close reopens after five seconds; after the final busy
proof the child atomically commits that cycle's still-unexpired close before
SIGTERM. A committed gate never reopens, even if the launcher stalls; launcher
death triggers guardian cleanup. A surviving committed child in `pause-failed`
continues refusing traffic until `down` or TTL. An internally scheduled turn
starting after the last SQL proof remains
a narrow race; use `--no-pause` for workloads requiring uninterrupted scheduling.
A lost shutdown-commit acknowledgement also fails closed as `pause-failed`,
never as a supposedly ready child that might still refuse traffic.
The complete clean pause has a **30-second deadline**. A
failed or timed-out stop publishes `pause-failed`, retains the data and any
surviving processes until `down` or TTL, and disables wake/restart rather than
risking a second cluster. `status --wait` and `wake` fail immediately in that
state; inspect the reported `pause_error` before stopping the instance. The
normal pause never escalates to SIGKILL; final teardown retains its existing
bounded cleanup policy.

```bash
python -m scripts.devloop up                                          # local browser
python -m scripts.devloop up --host 0.0.0.0 --browser-host 172.17.0.2  # remote agent browser
```

Linux only (it reuses the `app.preview_run` lease). Run it under a Monitor
task and never daemonize it. When it is ready it prints one access link: open
it **once** in the browser and stay on that port. It also prints the path of a
status JSON (default `$XDG_RUNTIME_DIR/ai-shuffle-devloop/<checkout hash>.json`,
or `$TMPDIR/ai-shuffle-devloop-<uid>/` without `XDG_RUNTIME_DIR`; never in the
repo) that tools and journey tests read. Its directory must be yours and
private (0700): `up` refuses a directory another user could reach or swap,
and `down`/`status` refuse a status file you do not own, so pass `--status` only
inside a private directory:

| Field | What it is |
| --- | --- |
| `state` | `starting`, `pairing` (two workers), `ready`, `restarting`, `pausing`, `paused`, `waking`, `pause-failed`, `app-exited` or `stopping` |
| `pause` | Whether automatic pausing is enabled and its idle deadline in seconds |
| `durable_db` | Whether `--durable-db` kept PostgreSQL's disk flushes on |
| `pid`, `pid_identity` | The launcher and its start time (a reused pid is not the launcher) |
| `mode` | `dev`, or `ci` for `--ci` |
| `access_link`, `urls.ui` | The link to open; the UI (Vite, or the stamped build) origin |
| `urls.preview_listener` | The app's guarded listener (Vite proxies `/api` to it) |
| `app.pid`, `app.starts`, `app.last_ready_seconds` | The current app process, restart count and its last start time |
| `postgres`, `vite`, `guardian` | Those processes (pid and start time), for the guardian's cleanup |
| `fake_ai.url`, `fake_ai.request_log` | The fake AI and its JSONL log of every model request |
| `data_dir`, `workspace_dir`, `expires_at` | Throwaway data, the seeded projects, the TTL deadline |
| `seed` | What was seeded (ids of the provider, agent, projects, remotes and chats) or the seed error |

`python -m scripts.devloop status` prints it (exit 0 while the launcher
runs); `status --wait SECONDS` waits until the instance is `ready` and exits 1
if it stops, its app exits, a clean pause fails or the time runs out. `python -m scripts.devloop
down` stops the instance. A status file whose launcher is gone (same pid and
start time no longer running, an unreaped zombie included) is **stale**:
`status` and `down` say so and remove it, and the journey runner refuses a
status whose pid is gone.

UI journeys (`frontend/tests/journeys/*.journey.mjs`) read that status file,
drive the instance in Chromium and fail on any flight-recorder anomaly; see
`frontend/tests/journeys/README.md`.

## Two real workers on one Linux machine

```bash
python -m scripts.devloop up --workers 2 --host 0.0.0.0 --browser-host 172.17.0.2
python -m scripts.devloop status --wait 180
python -m scripts.devloop down
```

For the owner to open both from another device on the LAN, pin the ports
inside a published range and use the host's LAN address (see "Opening a
branch copy from a phone" below): `--port 18080 --vite-port 18081` pins
worker A, and worker B takes the next pair, `18082`/`18083`.

Run `up` under Monitor, just like the one-worker mode. **Dev worker A** has
its own PostgreSQL, data directory, home and workspace, with the normal
**Dev sandbox** / **Dev other** projects and chats. **Dev worker B** has a
second private PostgreSQL, data directory, home and workspace, and an **empty
seed**: no local projects or chats. Enrollment then brings A's shared records
across through the real network sync; it does not copy A's project directories
into B's workspace. This is the starting state for testing “set up this
project on another worker.” Two-worker mode requires the default seed (not
`--seed long` or `--seed none`).

The launcher creates a network on A, mints a single-use `network:join` grant,
and asks B to enroll through the app's normal API. Possession of that code is
the app's approval path. Both enrollment and peer sync use **protected
loopback listeners**, not the local-owner or preview listeners. Each worker
explicitly advertises its own protected URL, and enrollment sends its real
instance id. The launcher's setup requests to each local-owner listener use
the existing per-launch desktop-listener credential; no Origin header is
fabricated and no CSRF or peer authentication checks are disabled. No live
worker, account, identity key, credential file or database is used.

Wait for the `PAIRED` line / `state: ready`: readiness requires **both**
`GET /api/v1/network/status` and `GET /api/v1/cluster/installs` on **each**
worker to list the other as active, approved and **online**, in the same fully
bootstrapped network. Then open each printed access link once. Both UIs are
reachable at `--browser-host`; on A, **Settings → Devices** shows A as ready
and B as online. The preview cookie remains read-only for ownership,
credentials and network settings. The Devices page's cloud-device
confirmations request may return 403 because it requires a worker-authenticated
owner, not a preview cookie; that does not indicate an offline peer.

Both projects' `file://` bare remotes live in the pair's shared scratch
`remotes/`, **outside both workspaces**, readable by either worker. B can
clone those URLs without GitHub or real Git credentials: setting a project
up on another worker clones the project's own recorded remote, which may be a
local path outside the workspace (typed clone URLs in the Git panel still may
not). On a dev instance the preview cookie may add projects and set them up,
cancel or remove them on the other worker (Projects → Workers), and it may
create or update an agent (the Agents page's autosave); other owner-only
changes stay refused. The two apps run as
the same OS user: this exercises real pairing, encrypted sync, cross-worker
API calls and separate project installations, not host isolation or Unix
permissions between different users.

The status JSON adds:

| Field | Meaning in `--workers 2` mode |
| --- | --- |
| `worker_count`, `workers` | `2`, and both workers' names, access links, URLs, seeds, directories and app/PostgreSQL/Vite process identities |
| `network` | Network id and each worker's observed approved/online peer, or `null` while starting/restarting |
| `remotes_dir` | Shared bare repositories, outside either workspace |
| Top-level `access_link`, `urls`, `app`, `postgres`, `seed`, `data_dir`, `workspace_dir` | A's existing fields, so journey tools still target A |
| `state` | Adds `pairing`; `ready` means both apps and the initial mutual-online check are ready |

`--port` / `--vite-port` select A's ports; B's ports are allocated separately.
Each app gets its own Vite proxy in dev mode. A Python save restarts **both
apps**, keeps both databases/identities/access cookies, and rechecks mutual
presence before returning to `ready`. A source error can be fixed and saved
without tearing the pair down. The TTL, parent loss, stop signals and `down`
end **both** leases; the SIGKILL guardian also covers both apps, Vites,
PostgreSQL clusters and private socket directories. Either supervisor ending
ends the pair. Do not stop only one app by hand; use `down` for the pair.

For a fault test on a disposable pair (not `--ci`), use that worker's
`workers[i].peer_fixture_dir` from `status`. There is no HTTP switch. After
pairing, write `{"action":"hydrate","status":200,"body":"truncated"}` to
`reply.json` there (write a temporary file, then rename it). Only a successful
protected peer POST for that action has its reply replaced, **after** normal
authentication and execution; `reply-sent` marks that it happened. Remove
`reply.json` to restore normal replies. To delay the challenge instead, create
`hold-auth`; `auth-held` marks an arrival. Remove the switch to release it
(each request waits at most 30 seconds). Clear old receipt files before a run.

Touch `restart` in **the sending worker's** fixture directory to request one
normal SIGTERM/lifespan restart. The supervisor consumes the marker, keeps its
database and leaves the other worker running. Wait for the selected app PID
to change and mutual `ready` again; `down` still tears down the whole pair.

This cannot simulate a second physical machine, Windows, distinct OS users,
WAN latency or partitions, account/tunnel registration, real GitHub access or
real AI providers. Those still need the live smoke. `--workers 1` (the default)
keeps the original single-worker behavior.

## Live reload

* **UI**: Vite dev (`frontend/`, HMR). Saving a `.svelte`/`.ts` file updates the
  open page in place.
* **Backend**: saving a `.py` file under `app/` or `fluid/` (not their tests)
  restarts only the app process after a 1.6 s debounce. PostgreSQL, the data
  and the access cookie survive, and the open page reconnects on its own (about
  5-10 s). If the app crashes on start (say, a syntax error), the
  loop logs it and waits for your next save; the access link is printed by
  whichever start first gets ready.
* Saves made while a start that has not yet been ready runs are held until
  it is ready (that start runs the seed, and a restart would cut it off), then
  applied as one restart. A start that crashed (or hangs past 3 minutes) lets
  the next save restart it, but the start that save triggers is held again: if
  the very first start crashed before seeding, the fixed start seeds, and a
  second save during it waits. After the first ready start, saves restart at once.
* `--no-vite` serves the stamped build instead (`(cd frontend && npm run
  build:cached) && python -m app.preview stamp` first).

### Repeated UI builds: `npm run build:cached`

`npm run build` compiles every Svelte component twice for the web UI and twice
for the phone UI, which is most of its time. `npm run build:cached` makes the same
files but keeps the compiled components, so a repeated build only compiles what
changed. `SHUFFLE_SKIP_MOBILE_UI=1` works with both.

* **It cannot serve an outdated component.** An entry is found by a hash of the
  component's full source before and after preprocessing, its path in the
  repository, every compiler option, npm's record of the installed packages, the
  compiler's own files and the cache's format version. A changed input is another
  entry. A damaged entry, an option that is a function, or a compiler `rootDir`
  other than the checkout means compiling.
* **Where it is:** `ui-compile-cache` in the clone's Git folder (`git rev-parse
  --git-common-dir`), shared by all its worktrees and never part of a build, a
  package or a Docker context. Outside a Git clone everything is compiled.
  Entries unused for 14 days go after each cached build, and the longest unused
  ones beyond 512 MB. Deleting the folder is always safe.
* **Releases and CI never use it.** They run `npm run build`, which does not load
  the cache at all, and `build:cached` itself compiles everything when `CI` is
  set. Keep it that way: use `build:cached` only for a build you look at yourself,
  and `npm run build` for `--ci`, journeys and measurements.

The code is `frontend/scripts/compile-cache.mjs`; its log line says how many
components came from the cache.

## Performance fixture (`--seed long`)

Use `python -m scripts.devloop up --seed long --no-vite --durable-db` for repeatable
performance measurements: a 1,480-turn / 104,630-event rich long transcript and
two small switch targets instead of the default projects/calls fixture.
The display-only provider makes no model requests. Status includes session ids,
event/byte counts and seed time. See [perf.md](perf.md) for the production build,
real phone shell, journeys, counters and SQL/byte ratchets.

## What is seeded (`--seed default`; `--seed none` skips it)

* Owner setup done; the agent browser's preview cookie is the owner.
* Model provider **Fake AI (dev)** (custom, OpenAI dialect, dummy key, model
  `fake-ai` discovered through the normal Refresh-models path) and the
  **Dev agent** using it. The Dev agent is the composer's default for the
  owner (the `composer.profile` preference, written by the seed through the
  app's own preference storage, since the preview cookie may not write
  preferences) and each seeded project's default agent, so a new chat runs on
  the fake AI without a click.
* Projects **Dev sandbox** (a real git repo: commits on `main`, branch
  `feature/second`) and **Dev other**, under the instance's workspace. Each
  has an `origin` remote: a local bare repository (`file://`, under the
  scratch directory's `remotes/`, never in the workspace) with every branch
  pushed and tracked, so Fetch, Pull and ahead/behind work offline. The seed
  records each repository the way the Git panel's first poll does, so the
  project's shared row carries the remote's identity from the start.
* The seed's own ids (chats, turns, tool calls) are fixed (UUIDv5 from a
  constant namespace and a counter), so every instance seeds the same ids; the
  branch session's id and the access session's come from the app.
* Chats: a 280-row transcript with tool cards, code blocks and errors; one whose
  last turn ends on an unfinished tool call; a branch session checked out under
  `.fluid/worktrees/feature-second`; a cleared chat; one in Dev other; and one
  with no project.
* Voice calls on, funded by **Fake voice (dev, GPT Live)** (OpenAI) or **Fake
  voice (dev, Grok)** (xAI), per `up --voice-engine gpt-live|grok`. Both rows
  carry a dummy key and list no chat models; calls on them reach only the
  fake voice provider (below).

Seeding runs inside the app at startup through the app's own functions, at
most once per data directory. It refuses to run unless the data directory
carries the launcher's `.branch-preview` marker, so it can never touch a real
install. A seed that failed, or was cut off by a stop, is never re-run on top
of what it already wrote: later starts report it as the `seed` error (`partial
seed from an interrupted start`); run `down` then `up` for a fresh instance.

## The fake AI

It is chosen by the request alone, so it behaves the same after restarts:

* Plain messages get a short streamed echo of what you wrote.
* `[script:NAME]` anywhere in your message plays `scripts/devloop/scenarios/NAME.json`:
  `default`, `long`, `slow`, `tool-bash`, `tool-multi`, `tool-background-stream`, `error-500`,
  `rate-limit-429`, `cut`, `ask-question` and `ask-questions` (below), `trailing-question` (a
  reply whose text ends in a question, with no question card), and
  for voice calls `voice-reply` (a three-paragraph reply) and `voice-wait`
  (an update, a background job and a wait; the job's output tags its wake
  turn `voice-wait-done`). Unknown names reply with the list.
* `[script:tool-background-long]` starts the same `Monitor` shell under a reply
  taller than the screen, then waits on a 60-second foreground `Bash`: the
  turn stays open with still content and the running-task row under it, for
  Stop with a running task (#1147). Same project and access needs as below.
* `[script:tool-background-heavy]` is the same open, idle turn behind a log
  reply larger than the transcript's mounted-content budget, so the turn's own
  prompt is no longer mounted. For queued bubbles over the running-task row.
* `[script:tool-background-stream]` starts a real session-owned `Monitor` shell
  (`sleep 120`, no inline wait), then streams a reply at six words per second
  while the task remains in `/live`'s `activeTasks` and the running-tasks list.
  Use a native **Dev agent** chat attached to a project (for example the seeded
  **Cleared chat**) so shell tools are available. In Ask mode, approve the
  `run_python` and `Monitor` requests, then switch away while both the task and
  reply are active. Stop the disposable test session afterwards to reap the shell, then settle it;
  otherwise it exits after two minutes. The usual tag options can stretch the
  stream further.
* `[script:thinking-turn]` thinks, runs a command, thinks at length, runs
  another, thinks for a moment and answers (about 30 seconds). For the pill's
  "Thinking" and the live thought it opens. Same project and access needs.
* `[script:ask-question]` asks one question in the question tray (`AskUser`,
  two options) and ends its turn; `[script:ask-questions]` asks two in one
  request. The app queues the answer as a user message (`Answer to your
  question:` …), which the fake AI treats as the next round of the scenario
  that asked, not a new prompt: the reply quotes what it received, `User
  skipped this question.` for a skip. Native (Dev agent) chats only: the fake
  `claude` CLI does not play `AskUserQuestion`. `question-tray.journey.mjs`
  plays both.
* `[script:action-run]` is for an owner-agent duty's background run (#2261):
  put the tag in the duty's instructions. The run calls `PrepareAction` twice
  (a `mail.reply` and a `money.pay`, a never-kind stored as handed), then
  `DutyOutcome` with a post, so the post in the agent's conversation carries
  the prepared actions. A worker with no mail executor refuses the reply.
* `[script:vault-request]` asks for Vault access to an SSH machine
  (`RequestChatAccess`) and waits on the Vault card. Use a native **Dev
  agent** chat attached to a project and approve the `run_python` request.
  The Vault is hidden from preview grants, so open the instance as the
  loopback owner (`up --no-vite`, then `http://localhost:<app.local_port>/`
  from the status JSON). Decline the card; never type real credentials.
* `[script:guardrail-refusal]` plays a provider safety-check block on
  `fake-ai`: Anthropic `stop_reason: "refusal"` with `stop_details`
  (category `cyber`), a `content_filter` stop on chat completions, and
  `incomplete: content_filter` on Responses. The chat pauses on a **Safety
  check** prompt offering `fake-ai-safe` (the dev loop lists both models on the
  Fake AI row). Continue retries this turn on `fake-ai-safe`, which answers;
  Stop ends the turn with a "Blocked by … safety check" note. The next turn is
  back on `fake-ai`. Native (Dev agent) chats only.
  `[script:guardrail-refusal-partial]` streams part of a reply before the
  block. It needs the Anthropic dialect (set the Fake AI row's dialect to
  Anthropic): chat-completions and Responses filters only block before any
  output. The declined text must leave the chat on Continue, Stop and reload.
* `[script:guardrail-reroute]` answers while reporting `fake-ai-safe` as the
  model that served it (a silent reroute): the model pill shows the served
  model and the chat gets one `model_rerouted` note. Any scenario can do the
  same with the tag option `served_model=ID`, e.g.
  `[script:default served_model=other-ai]`.
* Options ride in the tag: `[script:slow tps=2 latency_ms=1500]`.

A scenario is a list of `steps`. The step played is the number of tool rounds
the request already carries after your message, so step 1 can call a tool and
step 2 (whose request contains the tool result) can answer:

```json
{"steps": [
  {"text": "I'll run it.", "tool_calls": [{"name": "Bash", "input": {"command": "echo hi"}}]},
  {"text": "Done."}
]}
```

A step has `text` (with `{summary}`, `{round}`, `{scenarios}` and `{answer}`,
the latest question-tray answer, filled in),
optional `tool_calls`, or `error` (`{"status": 429, "message": "...",
"retry_after": "1"}`); `cut_after_chars` drops the stream mid-reply.
A step's own `tps` paces just that step, over the tag's and the scenario's.
`cost_usd` reports that step's cost as the streamed chat-completions
`usage.cost`, which the app books as the provider's cost (to reach a spending
cap on the fake).
`served_model` names the model the reply reports; `refusal`
(`{"category", "explanation", "recommended_model", "refuse_models"}`) declines
a request for one of `refuse_models` (default `["fake-ai"]`, `"*"` for all)
and answers any other model with the step's `text`. `recommended_model` is
sent only when set, as Anthropic only sends it to a request that asked for
fallbacks. See `docs/internal/guardrail-contract.md`. Top-level
`tps` and `latency_ms` set its pace. When the request offers the tool directly
it is called directly; when the engine runs in code mode (only `run_python`
offered, the native default) the calls go into one Python cell, the way a real
model would do it. New scenario files are picked up without a restart.

Timing: `up --tps N --latency-ms N` stretch every reply; a scenario's own
values and then the tag override them. The fake AI also runs alone:
`python -m scripts.devloop.fake_ai --port N [--scenarios DIR] [--log PATH]`.
It answers `GET /v1/models` and streaming `/v1/chat/completions`,
`/v1/messages` and `/v1/responses`. The native-leg tests use the same wire
code (`scripts/devloop/fake_wire.py`).

## Voice calls: the fake voice provider

`up` also starts a fake realtime voice provider
(`scripts/devloop/fake_voice.py`) and names it to the app in
`SHUFFLE_DEV_FAKE_VOICE_URL`. A call placed from the UI then runs the app's
real call code end to end: the call button and dock, the browser microphone
over the call's audio socket, the server's transport (`VoiceStream` for GPT
Live, `GrokVoiceStream` for Grok), the bridge, and the hand-off to the chat
agent on the fake AI. Only the provider's address changes
(`app/core/voice_endpoints.py`), so it is free and deterministic.

It plays a voice model that does exactly what the app asks: it greets when
told to, says every note the app sends for speech in the chat agent's own
words (once, with the text it was asked to tell), and says nothing for quiet
context. The caller's side comes from a scenario in
`scripts/devloop/voice_scenarios/`, chosen by `[voice:NAME]` in a chat message
before the call (options ride in the tag: `[voice:relay reply_delay_ms=800]`):

| Scenario | What happens |
| --- | --- |
| `default` | No caller script. Type into the call to hand the agent a request. |
| `relay` | The caller asks; the voice hands off with a short ack; the agent's three-paragraph reply (`[script:voice-reply]`) must be said once, in full. |
| `wait-update` | The agent starts a background job, writes an update and waits (`[script:voice-wait]`); the update is said, then the result. |
| `busy` | Placed while the chat answers: that reply is said when it lands, then a new request is relayed. |
| `inactivity` | The provider ends its session for inactivity (once per chat line). |
| `renew` | The provider ends its session as expired while the agent works; the app reconnects. |
| `error` | The provider reports an error mid-call (once per chat line). |
| `drop` | The provider connection is cut without a close. |
| `long-work` | The agent works about 15 s (`[script:voice-long]`): its progress sentence is said once as a short line, the voice calls `check_work` while the work runs (Grok only), then the short result is said. |
| `long-work-quiet` | As `long-work`, but the caller says "just tell me when it's done" after the handoff: no progress line, only the result. |
| `check-idle` | Grok only. With nothing running, the voice answers a new request with `check_work` instead of a handoff; the app takes that call as the handoff, the fake says "Checking on that now." and the reply (`[script:voice-reply]`) is said once. |
| `status-after-small-talk` | Small talk the voice answers itself, then "Is it done yet?" handed off with nothing running: the app answers from its state ("Nothing is running. ..."), and no chat turn starts. |
| `status-twice` | Two status questions in a row, each handed off at idle: each gets its own answer from the app's state, and no chat turn starts. |
| `mute-mixed` | On `long-work`: "just tell me when it's done", then "Keep me posted, skip the updates and reboot the server" (a work request, not a mute): the progress line is said once, then the result. |
| `stop` | On the same long work, the caller says "Stop." while the command runs: the app ends the work at once, one confirmation is said and no result follows. |
| `mute-work-request` | On `long-work`: "Skip the updates and reboot the server" is a work request, not a mute: the progress line is said once, then the result. |

Steps (one key each): `wait_audio_ms` (wait for that much speech-level
microphone audio, so a script never runs ahead of a real microphone),
`wait_ms`, `wait_speech` (wait until N notes were said), `caller` (the
caller's words, as the provider's transcript events), `handoff` (with `ack`,
the voice's own words), `check_work` (Grok: the voice calls its read-only
status tool; the app's output is said, or, when the app took the call as the
handoff, a short "Checking on that now."), `say`, `error`, `close` (a reason:
`inactive`, `expired`), `drop`. Options: `word_ms`, `start_delay_ms`, `reply_delay_ms`
(slow provider), `step_timeout_ms`. A session that resumes a call (its history
carries the app's renewal note) plays `default`, so a reconnect never replays
the script. New scenario files are picked up without a restart.

Everything it saw and said is logged as JSON lines: the status file's
`fake_voice.log` (`speech`, `note`, `handoff`, `check_work`, `tool_output`,
`caller`, `audio`, sessions; a Grok note sent as a `user` item carries
`role` and `app_note`, and a `user` item without the app's lead is logged as
`unlabelled_user_item`, since a real model would take it for the caller), also `GET <fake_voice.control>log?since=N`. `GET …/scenarios` lists the
scenarios; `GET …/arm?scenario=NAME` makes the next new session without a tag
play NAME (for a client that cannot type a tag first). The fake also answers
the gated engines' access checks: 200 for GPT-Live-1.2 (so Settings offers it
and its extra voices) and 404 for GPT-Live-1.1. It runs alone too:
`python -m scripts.devloop.fake_voice --port N [--host 0.0.0.0] [--log PATH]`.

**GPT-Live-1.2 with live video** (`up --voice-engine gpt-live-1.2`): where
aiortc is installed, the fake also runs a WebRTC answerer on a second loopback
port (`scripts/devloop/fake_voice_rtc.py`, status `fake_voice.rtc_url`, named
to the app in `SHUFFLE_DEV_FAKE_VOICE_RTC_URL`). The app's
`LiveRtcVoiceStream` posts its offer there as it would to the Live API; audio
goes both ways on media tracks, the same scenarios play over the `oai-events`
channel, and the camera or screen frames the browser sends over the audio
socket arrive as H.264. The log gets `session.start` with `transport`,
`audio_format` (must be false) and `video_offered`, `video.track`, and one
`video.frame` entry per changed picture with its size and an 8x8 average-hash
`fingerprint`; `GET …/video` sums each session's frames. No picture is kept or
logged. A `session.start` or audio append on the channel is logged as
`rtc.unexpected_event`. A dev instance without the answerer keeps the plain
socket and never posts to the real API.

The fake is used only on a dev instance: the URL must be a bare loopback
`ws://host:port` and the data directory must carry the launcher's
`.branch-preview` marker (as for the seed). On that instance, and only there,
the preview cookie may place calls (`attach`, `audio`, `hangup` on
`/api/v1/voice/sessions/<id>/`); everywhere else calls stay owner-only.
`tests/core/test_voice_endpoints.py` proves a normal config cannot reach it.

The journeys place calls with Chromium's fake media
(`frontend/tests/journeys/lib/voice.mjs`): a looped tone with pauses as the
microphone (constant sound with no words would trip the app's
"provider stopped hearing" check), no permission prompt.

### From a phone or an Android emulator

The app always talks to the fake over loopback; a phone or emulator only
needs the app itself. Start the instance on an address the device reaches and
open the printed access link there:

```sh
python -m scripts.devloop up --host 0.0.0.0 --browser-host <worker-IP> \
    --fake-voice-host 0.0.0.0
```

An Android emulator on the same machine reaches the host as `10.0.2.2`
(`--browser-host 10.0.2.2`); on another machine use that machine's LAN IP.
(The emulator path has not been run yet: the first locked-phone test is
expected to confirm these addresses.)
`--fake-voice-host 0.0.0.0` also opens the fake's log and scenario controls
(`/fake/log`, `/fake/arm`) on the LAN, so a test driving the device from
elsewhere can arm a scenario (the native app cannot type a `[voice:…]` tag
before a call on a fresh chat) and read what the voice was asked to say. The
status file's `fake_voice.control` then names the browser-facing address. A
plain-HTTP LAN page is not a secure context, so a browser there gets no
microphone; the native app is not affected.

### The real provider: `scripts/voice_probe.py`

The fake says every note it gets, so it cannot show what a real voice model
does with one. `python -m scripts.voice_probe` opens a real xAI realtime
session in text-only mode (no microphone, `turn_detection` null) and plays a
short scripted handoff in each delivery shape: the reply as a `system` item,
as a `user` app note (what ships), as the handoff's function output, and as
`response.instructions`, plus whether a quiet `system` item is seen on a later
turn and whether the model answers while a function call is still open. It
uses the shipped `LIVE_INSTRUCTIONS`, `HANDOFF_TOOL` and note texts, and
prints for each shape any `error` event, the items the provider acknowledged,
the response status, audio length and the spoken transcript. It is a paid
call: the bearer comes only from `VOICE_PROBE_XAI_BEARER`, which it never
prints. `--shapes old,user` picks shapes; `--fake` runs it against the fake
provider for free. On a real call the app log's `Voice trace` lines (note
kind, bytes, wire shape, then transcript characters, audio ms and
interruption for the response, and provider error codes; never text) show
how much of a reply was said.

## Claude Code chats: the fake `claude` CLI (`--claude-cli fake`, the default)

The Fake AI only drives the native harness. Claude Code chats run the `claude`
CLI instead, so `up` writes a fake one into the instance's scratch directory
(`fake-claude-bin/claude`, which runs `scripts/devloop/fake_claude/cli.py`) and
puts it first on the app's PATH. Only the instance's PATH changes. Any other
PATH directory that holds a `claude` (`~/.local/bin`, an npm prefix) is
replaced by a mirror of its other programs, so a missing shim shows "Claude
Code is not installed" and the real CLI is never reached. The seed then adds
the **Dev (Claude Code)** agent and the **Claude Code CLI (seeded)** chat, but
only if the `claude` the app resolves is the fake. The fake reports a sign-in
for `fake-claude@devloop.invalid`. It holds no credential, opens no network
connection other than the app's own loopback compaction bridge, and refuses
`auth login`, `update` and everything except `--version`, `auth status` and
`-p` runs. `--claude-cli none` leaves PATH alone and seeds no Claude Code agent.

To stretch CLI startup (not just its first token), launch with
`DEVLOOP_CLAUDE_STARTUP_MS=3000 python -m scripts.devloop up`. The fake waits
before emitting its init/session-id frame; auth and version probes are not
delayed. The default is zero. This composes with scenario `latency_ms` and
with `--no-vite` to exercise the built frontend.

To give the fake a Claude plan, launch with
`DEVLOOP_CLAUDE_PLAN=ultra python -m scripts.devloop up` (or `max`, `pro`).
`auth status --text` then prints the real CLI's `Login method: Claude Ultra
account` line, so the app reads the tier through its normal status probe. The
JSON form reports `max` for Ultra, as the real CLI does. Unset (the default),
the fake prints JSON only and reports the placeholder plan `fake`.

It speaks stream-json like Claude Code 2.1. It calls the hooks the app
registers and obeys a PreToolUse deny. It asks `can_use_tool` unless the mode,
`--allowed-tools` or a read-only tool allows the call, and removes
`--disallowed-tools` from its tool list. It really connects the app's MCP
bridge from `--mcp-config` and keeps a transcript under the instance's
`CLAUDE_CONFIG_DIR`, so `--resume` works and an unknown id exits 1. Scenarios
use the fake AI's format and the same `[script:NAME]` tag. The CLI's own
scenarios in `scripts/devloop/fake_claude/scenarios/` come first, then the
fake AI's:

| Tag | What it exercises |
| --- | --- |
| (none) / `default` | a streamed echo |
| `tool-bash` | one Bash call with a permission prompt (the output is scripted; nothing runs) |
| `tool-mcp` | a real `ListAgents` call through the app's MCP bridge |
| `long-result` | a 60,000-character MCP result, replaced by Claude Code's `<persisted-output>` stub |
| `bulk-read` | a 45,000-character Read result (no prompt), to grow the context quickly |
| `compact` | automatic compaction mid-turn, then the answer |
| `compact-after-tool` | a big Read, then automatic compaction before the model call that reads its result |
| `message-then-compact` | a tool that takes 2.5 s (type a message meanwhile: it rides that result), then automatic compaction at once; a summarizer standing in keeps no rows |
| `message-then-summarize` | the same, with no answer from the mod: Claude Code's summarizer runs and keeps no rows |
| `compact-then-tools` | automatic compaction first, then four tool calls in the same turn, for a restoration note that goes out in parts |
| `compact-twice` | one turn that works, compacts automatically, works, compacts again and works on, holding its last tool for 20 s so the live work fold can be checked (the `compaction-live` journey) |
| `/compact` | manual compaction: the app's compaction route, then the boundary and the conversation replayed as fresh frames (#679) |
| `action-skip` | in the agent's conversation, the whole message `skip 4821` (no tag: a typed decision must be exactly that, so the scenario's `prompts` list picks it): `DecideAction` skips #4821 with no permission card (#2261). It passes only on a message the install owner typed: a turn sent through the agent browser's preview link is refused, by design |
| `action-approve` | the whole message `approve 4823` (no tag): `DecideAction` approves #4823 with no permission card, on an Ask-first profile too; #4823's card must have been posted before the message |
| `action-approve-two` | the whole message `send 4821, 4822` (no tag): `DecideAction` approve for each code, with no permission card |
| `action-prepare-pay` | the whole message `pay the plumber` (no tag): `PrepareAction` `money.pay`, stored as a hand-off; its card is drawn in the conversation at once, in quiet hours too, with no permission prompt before it |
| `action-prepare-mail` | the whole message `reply to Dana` (no tag): `PrepareAction` `mail.reply`; with no Gmail connection the refusal comes straight back, with no permission prompt first |
| `action-confused` | `Ok, don't send 4821 yet`, `send 4821? no, not yet` or `send 4821 4822` (no tag; codes need a comma or "and" between them): the model calls `DecideAction` approve 4821 anyway; refused with the exact-form sentence, which the agent relays |
| `action-injected` | `what is waiting?` (no tag) or any message tagged with it: `DecideAction` lists what is waiting, then tries to skip #4822 because a card's text says so: refused, because the owner's message is not `skip 4822` |

Every compaction plays a replay fixture from `scripts/devloop/fake_claude/compaction/`
(`<trigger>-<outcome>.json`: `auto` or `manual`; `fluid`, `summarizer` or
`skip`, picked by the app's answer). Each fixture lists the frames, hooks
and transcript entries in the real CLI's order. They were derived from
Claude Code 2.1.312 and real transcripts; see
[claude-code-compaction-protocol.md](claude-code-compaction-protocol.md). A
new CLI that prints compaction differently changes a fixture, not the fake's
code.
| `exit-error` | the process exits 1 with stderr mid-turn; the next message resumes |
| `fast-multi` | three model calls in one turn, so Fast mode can be toggled between requests |
| `error-500`, `long`, `slow`, ... | the fake AI's scenarios, played by the CLI |

Fast mode follows Claude Code 2.1.316: `--settings` and `apply_flag_settings`
change the setting at once, and a turn reads it once when it starts, so a
mid-turn toggle reaches the next turn. Every assistant record reports
`usage.speed`, and the result reports `fast_mode_state` and
`fast_mode_disabled_reason`. Tag options play the other outcomes:
`speed=null`, `speed=missing`, `fast_refused=REASON` and `fast_cooldown=1`, for
example `[script:fast-multi fast_refused=free]`. `refuse_first=CATEGORY` declines the
turn's first request on the safety check; the request re-sent after Continue
runs standard, which is the one way a Claude Code turn comes out partly Fast.
`served_model=claude-opus-5` makes the replies name that model, as Claude Code names
the version an alias (`opus`) runs.
`plan_usage=five_hour:3,seven_day:24` (percent used) posts those plan windows to
the app after the turn, as AI Shuffle's Claude Code mod does.

A step may add `"result": "..."`, `"result_chars": N` or `"delay_ms": N` to a tool
call, `"compact": true` (with `"summarizer": true` for no answer from the mod, and
`"summarizer_keep": N`, the rows Claude Code's summarizer keeps beside its summary), or `"exit": {"code": 1, "stderr": "..."}`. An MCP call
without `result` really runs on the bridge. Every run is logged with its argv,
the names of its environment variables (never their values), hooks, tools,
compactions and each model call's context size in `fake-claude.jsonl` in the
scratch directory; `fake-claude-context/<session id>.txt` beside it holds what each
CLI session's newest model call could read (per session: the app's other `claude`
runs, such as the memory learner's, use the same fake). Hook context is an attachment on the row before it, kept through
a compaction only with that row, and over 10,000 characters a 2 KB preview, as in
Claude Code 2.1.316. What it cannot
model: a real model's choices; built-in tools (Bash, Read and the rest) do not
run; the Claude Code summarizer is a canned summary (sized like a real one,
keeping the newest rows as the CLI does); and there is no
subscription usage, rate limit or real context accounting. The instance's
own `HOME/.local/bin/claude`, which app startup puts first on PATH and the
app's installer writes to, is also linked to the fake. The app therefore sees
Claude Code as installed, and nothing in the instance can come before the fake.

## fal.ai: the fake queue (`--fake-fal`)

`up --fake-fal` runs a fake fal.ai (`scripts/devloop/fake_fal.py`): catalog,
prices, estimates, the job queue, finished files and text replies. The app's real Node worker and the
real fal client use it through a `node` shim on the instance's own PATH, which
sends every fal address to the fake and refuses any other host. A dummy fal key
is stored if there is none, so nothing can reach or pay the real fal.ai. With
`--workers 2` each worker gets its own fake, like two fal accounts.

The status file's `fake_fal` names its URL and log. `POST <url>/_fake/jobs`
with `{"seconds": 400, "outcome": "ok", "times": 1}` sets how long the next job
takes and how it ends (`fail`, `submit-504` and `submit-drop` are the
failures; `"lost_files": 2` makes the first two downloads answer 503, `"answer_after": 30`
holds the submit's answer that long after the job is queued), `POST <url>/_fake/outage` with `{"seconds": 30}` makes the queue
answer 503, and `GET <url>/_fake/state` lists every submission, so a test can
check that a job was paid for once. The fake AI's default script answers the
wake of a finished job by fetching it with `getGeneration`.

## Google Antigravity: the fake `agy` (`--fake-antigravity`)

`up --fake-antigravity` sets the instance's `AI_SHUFFLE_ANTIGRAVITY_BIN` to a
shim (`fake-agy-bin/agy`) that runs fluid's scripted ACP agent,
`fluid/tests/fixtures/fake_acp_agent.py`. Settings then reports Antigravity
installed, and every provider screen works without a Google account:
- a Gemini API key row takes any key;
- personal sign-in prints a fake `accounts.google.com` link and accepts any
  code;
- a chat message containing "tool" runs a tool call with a permission prompt;
- `agymcp Glob {"pattern": "*"}` calls a bundled tool the way agy 1.5.9 does
  (titled `Run mcp_fluid_bundled_Glob`, with a permission request); refused,
  it ends the turn with no reply, as agy does (`agyquiet` ends it without
  failing its calls first; `agyid` asks permission by the call's id alone;
  `agyalways` and `agycancelled` offer only "Always allow", the second then
  stopping with `cancelled`; `agyhold` waits for the session to be cancelled);
- `/usage` answers with a quota reply.

The agent's message log is `fake-agy.jsonl` in the scratch directory. Without
the flag, nothing named `agy` is on the app's PATH, so Settings shows "Not
installed". Do not press Install on a dev instance: it downloads Google's real
release.

## The Browser panel (`--browser-cdp-port`)

A branch copy has no browser, so its Browser panel shows "Browser isn't
running". To work on the panel (the live view, Design mode), start a throwaway
Chromium with its own profile and DevTools port, then name that port:

```sh
HOME=<scratch dir> CHROME_CDP_PORT=9331 bash docker/start-chrome.sh
python -m scripts.devloop up --browser-cdp-port 9331
```

`start-chrome.sh` assumes the container image's paths. Where they differ, also
set `CHROME_EXECUTABLE` (the Chromium binary), `BROWSER_EGRESS_ENTRY` (a built
`browser-mcp/dist/egress-launch.js`) and `AIS_APP_ROOT` (this checkout).

The copy attaches to whatever listens on that port. The worker's default port
is refused, and so is `CHROME_CDP_PORT` when it is set in your shell, but the
loop cannot tell whose browser a port belongs to. Name only the port of the
Chromium you just started, never one a real chat is using. Stop that Chromium
yourself when you tear the copy down.

## Ports and teardown

Every port is picked free at random (or `--port` / `--vite-port`); 8000 and
8001 are always refused. The app's local listener stays on loopback; only
the guarded preview listener and Vite bind to `--host`.

### Opening a branch copy from a phone (worker in a Docker container)

A worker in a bridge-networked container publishes only its own port, so a
phone on the LAN cannot reach a random dev port. Publish a small fixed range
on the container once, for example `-p 18080-18089:18080-18089` in the
container's extra parameters (recreating the container restarts the worker,
so do it only when nothing is running in it). Then pin the instance to that
range and use the host's LAN address:

```sh
python -m scripts.devloop up --host 0.0.0.0 --browser-host <host-LAN-IP> \
    --port 18080 --vite-port 18081
```

Open the printed access link once on the phone (it points at the Vite port
and sets the preview cookie); the rest of the visit stays on that port. A
second instance at the same time takes the next pair (`18082`/`18083`). The
guarded port answers 403 without the cookie, which is expected. This is for
judging a UI change by hand on a real phone; it is plain HTTP, so the page
gets no microphone (see the voice section above).

### Teardown

Ctrl-C, SIGTERM,
SIGHUP (the terminal or the Monitor's pty went away), `down`, the TTL
(`--ttl-seconds`, default 1 h, at most 4 h) and loss of the parent process all
stop the app, PostgreSQL, Vite, the fake AI and the fake voice provider and
delete the data. A stop
first rewrites the status as `stopping`, before the slow teardown, so nothing
reads a dying instance as ready.

Stopping the Monitor task (TaskStop, or the stop button) SIGTERMs the task's
process group and about a second later SIGKILLs every process under it,
`up` included, long before the app and PostgreSQL are down; a SIGKILL runs no
cleanup. So `up` first starts a **guardian** (`scripts/devloop/guardian.py`):
a detached process (its own session, reparented away from the task) that
waits for the launcher to be gone, then kills what it recorded (app, Vite and
PostgreSQL, each only while its pid still has the recorded start time),
removes the status file if it still names the dead launcher, and removes the
scratch directory and PostgreSQL's socket directory. It writes one line to
`<status>.guardian.log` when it had to do that; after a normal teardown it
finds nothing and exits.

## CI mode and the journey driver

`python -m scripts.devloop up --ci` (or `DEVLOOP_CI=1`) is the
non-interactive form: loopback only, no Vite (it serves this checkout's
stamped production build, checked before anything starts: `(cd frontend &&
SHUFFLE_SKIP_MOBILE_UI=1 npm run build) && python -m app.preview stamp`), no
file watching or restarts, the default seed and an instant fake AI. Once
ready it prints one line, `DEVLOOP_READY {"status": ..., "ui": ..., "pid":
..., "seconds": ...}`; an instance that cannot be used (the app exits before
ready, no access link, a failed seed) prints `DEVLOOP_FAILED {..., "error":
...}`, tears down and exits 1.

`python -m scripts.devloop.ci journeys [--shard I/N] [--only NAMES] [--out DIR] [--build]`
is what CI runs: it starts `up --ci` as its own child (so the instance's
parent lease is the driver), waits for the ready line and `status`, runs the
journeys, then `down`. It adds `--fake-antigravity` when this shard runs
`antigravity-usage`. An unfiltered, single-shard run uses
`frontend/tests/journeys/run-all.mjs` if present; enable the same fixture for
hand runs of that aggregate that include `antigravity-usage`. A run with
`--only` executes just the selected files, even with one shard. With N shards
it splits the journey files by measured
hosted runtime from `scripts/devloop/journey_weights.json` when the current
`--list` case count matches the recorded inventory. Unmeasured files or changed
case counts automatically use a conservative case-count estimate (the global
median per case, and at least the old runtime scaled up for case growth).
Historical rows remain unchanged; feature PRs do not need a pre-merge measurement.
On a pull request, `matrix` splits a selected file estimated above about 2.5
minutes into parts (`name.journey.mjs#k/n`: every n-th case from case k) when
that shortens the longest shard and each part gets its own shard, and prints
each part's case ids as `parts=`; `plan`/`journeys --parts` run exactly those.
Without `--parts` (main, local runs) every file runs whole.
`python -m scripts.devloop.ci plan --shards N` prints the JSON split, with
estimated minutes in stderr and `$GITHUB_STEP_SUMMARY`. Refresh the medians
with `python -m scripts.devloop.ci refresh-weights RUN_ID [RUN_ID ...] [--out PATH]`
using recent green `ci.yml` runs on main, from a checkout of their revision;
files a run lacks, measured with other cases, or measured before their journey
code, the shared runtime, `ci.py` or the journeys workflow changed keep their entries ([measurement details](../ci/pr-checks.md#ui-journeys)).
It runs each file of its shard, all of them even after a failure. `--build` builds
and stamps the UI first when the stamp is missing or stale. It writes
`devloop.log`, `logs/<journey>.log` and the per-case timelines (and contact
sheets) under `--out`, prints the failing timelines, appends a summary to
`$GITHUB_STEP_SUMMARY`, and exits 1 if anything failed. Run it locally the
same way (PostgreSQL 16 binaries on `PATH`, Chromium via `CHROMIUM_PATH`).
See [PR checks](../ci/pr-checks.md#ui-journeys-and-visual-regression).

## Safety rules

* Never point it at, or run it beside, the live worker's data, database or
  ports; it never reads them, and it inherits no `DATA_DIR`, `DATABASE_URL`, key
  or DSN (the app's environment is PATH/LANG/LD_LIBRARY_PATH plus its own
  settings; two-worker mode also generates a private desktop-listener token and
  an explicit protected-loopback `CLUSTER_ADVERTISE_URL` for each app).
* Never copy a `.env` into the checkout.
* The preview cookie cannot change auth, credentials, settings or providers,
  so seed what you need instead of clicking it into Settings.

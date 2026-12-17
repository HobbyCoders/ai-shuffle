<!--
title: Subagents
description: Let an agent hand work to other agents, in the background or on another worker
order: 4
-->

# Subagents

An agent can hand parts of a job to other agents, called subagents. A subagent works on its own task, in the background, and reports back to the chat that started it. This lets one chat run several pieces of work at once.

Subagents are ordinary [agents](/docs/features/profiles). There is nothing separate to set up. An agent's **Subagents** section decides which other agents it may call: all of them, only the ones you select, or none.

## Using subagents

Ask in plain words, for example "have a reviewer check this change while you write the tests". The agent starts the subagents it needs.

- Each subagent shows a card in the chat with its progress. **Open transcript** shows everything it did, and you can message it from there.
- The chat's background tasks list shows what is running. You can stop any subagent from there.
- When a subagent finishes, the chat that started it gets its report and carries on.
- An agent can also wait for a subagent's report before it carries on, but only for a limited time (15 minutes by default). A subagent still working then keeps running in the background and reports back the same way.
- Approval prompts from a subagent appear in the chat that started it.

A subagent working on code gets its own copy of the project on its own branch, so it never edits the files you are working on. Its commits come back for you or the main agent to review.

## When a worker is busy

When database pressure persists, new turns (including Task, Swarm and StartSession
work) stay **Queued** instead of claiming a run lease. The subagent's card and its
row in the running tasks list also say **Queued**. Already-running turns and lease
renewals are independent. Starts resume automatically, one at a time, when pressure
clears. Stop or removing a queued message cancels it; a stopped queued subagent
reads **Stopped** and is not started again. Accepted work is not discarded on queue
overflow.
Remote work is admitted on the worker that executes it, not the sending worker.

The defaults hold starts after 2 seconds of pressure: 85% ordinary-pool usage,
pool/event-write waiters, long-held transactions, or recent mean DB hold/acquisition
latency of at least 0.5 seconds. Recovery needs 3 seconds below 75% of that usage
threshold with no waiters or slow operations, then spaces starts by 0.5 seconds.
The worker polls counters every 0.25 seconds, without querying the database.
At most 128 starts wait in memory (FIFO, one per session). Overflow or a 300-second
admission wait leaves the durable turn queued and schedules another attempt after
5 seconds; retried overflow joins the tail. Existing hard job/synchronous wait
limits still apply. The provider first-frame watchdog starts counting only after
a turn leaves the queue. One snapshot checks for any queued work and no live turn,
so a newer removed message cannot hide an older waiting start. Queue reads and
status notices race idle completion and the watchdog budget; unavailable or overdue
observations do not suspend the watchdog or exempt a live provider.

Administrators can tune `DB_START_UTILIZATION` (0.85),
`DB_START_LATENCY_SECONDS` (0.5), `DB_START_SUSTAIN_SECONDS` (2),
`DB_START_RECOVERY_SECONDS` (3), `DB_START_INTERVAL_SECONDS` (0.5),
`DB_START_POLL_SECONDS` (0.25), `DB_START_MAX_WAITERS` (128), and
`DB_START_WAIT_SECONDS` (300), then restart the candidate worker. These do not
increase pool capacity or allow starts to borrow lease-reserved connections.

An old checkout keeps holding new turns for as long as it could be doing database
work, however long that takes: the 30-second statement limit bounds each statement,
not the whole transaction. Once a checkout passes 60 seconds the worker asks
PostgreSQL about it from a short-lived separate process and logs a warning naming the
thread and the backend's state. The worker stops waiting for that process after 5
seconds and kills it; one it lost track of while starting it ends itself within 7
seconds. The checkout stops counting only if its backend has exited or has run nothing
for 60 seconds. Exiting is final; an idle answer lasts 30 seconds unless a newer one
renews it. If the worker cannot get an answer for any reason, including that process
failing to start or a malformed reply, the checkout counts again and it normally asks
again 15 seconds after giving up, which can take up to 7 seconds. The child uses
private temporary files, not pipes; the worker reads the reply from a memory mapping,
so no abandoned reader can close a later connection and there is no stuck-reader cap.
One background owner starts, polls, kills and reaps the child, including on shutdown.
If starting a process stalls, the caller still returns within that bound and removes
the files. Until that owner finishes, or a process that survives being killed ends,
no second child starts and those checkouts keep counting.
Once it stops counting, new turns can start again and its slot still counts toward
utilization. VACUUM, ANALYZE and online history index builds are declared maintenance
and never count this way, though slow database latency still holds new turns.

## Checkout setup and review commits

Local coding workers receive a receipt with their actual base commit, an existing Python interpreter (the project's `.venv`/`venv`, otherwise the worker interpreter), and ready-to-run `Monitor` inputs for `npm ci` in each checkout-local package folder with a lockfile. SvelteKit packages also run `npx svelte-kit sync`. Dependencies and credentials are never copied or linked. An interpreter's presence is not proof that every test dependency is installed; do not install packages into the parent's environment.

For automatic setup, the project owner can opt in once in that repository's **local Git config**:

```sh
git config --local fluid.workerSetupCommand 'python -m venv .venv && .venv/bin/python -m pip install -r requirements.txt'
```

Use the project's documented provisioning command instead where appropriate (including its development requirements). The example uses POSIX paths; on Windows use the project's shell-compatible setup command and `.venv/Scripts/python.exe`. `fluid.workerPython` may record an absolute existing interpreter path for the receipt. These settings are local to the repository, not accepted from tracked files or the task brief. `fluid.workerSetupCommand` is trusted local config: setting it authorizes running the command and the install hooks of the chosen commit (including an explicit review commit) in future local worker checkouts. Enable it only for trusted code. Remove the opt-in with `git config --local --unset fluid.workerSetupCommand`.

Setup runs in that worker's own checkout as a tracked Monitor task with a ten-minute maximum, not a minutes-long dispatch wait. The receipt says whether setup is configured. Setup starts only after the initial assignment and its full restrictions are saved; find its task ID in TaskList or the completion/failure Monitor wake. Failed or cancelled initial submission does not start setup. Wait for completion before using the environment or starting another install. Automatic setup is skipped when the agent's shell tools are restricted. Delegated worker sessions with Bash also receive Monitor and its task-management tools unless explicitly blocked; non-worker sessions and file-read-only agents keep their existing tools. Tool availability does not pre-approve shell commands.

For a local review of a different commit, the delegating agent can supply Task's `base_commit`: a full commit SHA. When the caller's repository does not have that commit yet (typically a pull-request head pushed from elsewhere), the host fetches it from origin once, with a 30-second limit; if origin does not have it either, or the fetch cannot run (no origin remote, failed credentials, no network), the Task is refused with an error that names the SHA and says which case it was, and nothing starts. The host validates it and checks the resulting checkout SHA before launching. It never guesses a SHA from prose. Without it, the host briefly fetches the default origin branch; a successful fetch is reused for ten seconds across worktrees of the same repository. A caller that is only behind forks from that fresh tip; a caller with unique commits keeps its committed HEAD, with the distance behind origin noted in the receipt. A failed or timed-out fetch keeps the caller's HEAD and is noted too. New chat branches also fetch their base first, keeping the cached default branch when offline. Fetches stop interactive credential prompts and kill helper processes on timeout, including on Windows. Git older than 2.29 uses compatible fetch flags (which may update `FETCH_HEAD`), with a one-time compatibility warning. Remote workers supporting this policy make the same decision with their own fetch; older peers retain caller-HEAD behavior. The explicit override is not supported with a remote `worker` request.

## Choosing the model

A subagent runs on the model set in its agent's **Models** section. If that is empty, it uses your subagent default. The first time an agent starts a subagent with no default set, AI Shuffle asks **Which model should subagents use?** Your answer becomes the default, which you can change on the **Agents** page.

## Models the user asks for

You can ask for a specific model, for example "run the reviewer on a faster model". The agent then starts that subagent on the model you named.

For native Claude models, request the family name, such as **Opus** or **Sonnet**. It selects the runtime's current version, not a fixed release. An old model ID or version-qualified request does not authorize a silent switch to the current family: the agent must get your agreement. Plain corrections such as "go with Opus" can replace an earlier version request; a narrative mention or an opinion question cannot. "Use Opus not Sonnet" still asks for Opus, not Sonnet.

You can also save standing model routing as a memory, for example "Remember: reviews on Sonnet, backend coding on GPT 6.1 Sol, never Fable". The agent sees these memories next to your subagent default and picks a model per job, and AI Shuffle accepts a model such a memory names without asking you again in each chat. Only memories saved at your request count, not facts an agent saved or learned on its own. A model named only as something to avoid ("never", "not", "instead of", "is poor at") does not count. Correcting or forgetting the memory takes effect at the next start. Each start's receipt names the memory that allowed it. Ask for the rule to apply in every chat and the agent saves it to always load in full. Other memories are listed by when they apply, and the agent reads one in full when it is relevant.

An agent cannot switch to a model on its own. If it wants a model you did not name or save in a memory, AI Shuffle asks you first, in every permission mode. A yes covers that model for the rest of the chat. Unknown model names are refused with a list of the models you can use, and nothing falls back to another model.

If reading the chat's model requests fails or exceeds its five-second search budget, AI Shuffle asks again even if you saved routing memory or approved an earlier start. This prevents an unseen newer request from being overridden. A yes after an incomplete search covers only that start, not later attempts whose history cannot be checked.

## After a restart

Background subagents stop when AI Shuffle restarts. On the next start, the chat that started them gets a note listing what was interrupted. You can ask the agent to continue an interrupted subagent, and it picks up from where it stopped.

## Running a subagent on another worker

When your account has more than one worker in its [worker network](/docs/features/worker-network), a subagent can run on another worker. Ask for it in plain words, for example "run this on my desktop". The subagent still belongs to the chat that started it: it reports back there, and you can message it and stop it from there.

### What it needs

- Both workers online and on the current release.
- Normally, the project checked out on both workers from the same Git remote, with push/fetch access. A no-project owner conversation can also name a project checked out only on the target (remote Task protocol 7 or newer).
- A sign-in on that worker for the subagent's AI provider.
- An agent saved in the app. Agents from files or plugins run only on their own worker.
- A chat you own. Chats started with an API key cannot use other workers.

### What to expect

- The subagent uses that worker's own sign-ins and keys. Nothing is copied over.
- It starts from your last commit. Uncommitted changes are not copied.
- It never gets more permission than the chat that started it.
- When it finishes, its branch is pushed to your Git remote and fetched on your worker. Your own working files are not touched.
- Approval prompts appear in the chat that started it, labelled with the worker's name. Questions and Vault requests are not passed on. They are listed in its report instead.
- If the other worker goes quiet for 30 minutes, the chat gets a notice. A late report still arrives if the worker comes back.

## Agents working together

Besides subagents, agents can coordinate with your other open chats:

- find your other active chats, including on your other workers;
- send a message to another chat;
- start a new, separate chat with a short brief.

A message from another chat is never treated as your instruction, and cannot approve anything. Each chain of work is limited to 32 new chats and 256 actions until you send a new message. After a chat moves to another worker, a chain it began on the old worker continues on the new one under a new limit there, shared by every report of that chain. A request sent before the move is not recognised as a repeat after it. One direct reply to each incoming request does not use the action budget, even if the request is still queued. Replies do not earn another free reply, so acknowledgement loops still run into the action limit. Stop, settlement and ownership checks always apply.

### Working without a project

An owner conversation without a project is a normal session. It has the same tools as a project session (shell, file edits, the Python kernel, subagents, app and web tools, and resources you grant through the access card), and its permission mode governs them exactly as in a project session, Accept Edits included. It runs in the `no-project` folder of your workspace, which can't be added as a project. Files you attach are kept in the workspace's `chat-uploads` folder and stay readable without an extra prompt. Its commands and file tools reach the rest of the machine as a project session's do. Subagents and Swarm tasks it starts without `project=` work in that same folder, as subagents of a folder that is not a Git repository use its main folder. Pass `project=` to give a subagent its own checkout of a registered project, or start a session in the project. Conversations without a project that an API key, another user or the agent browser's preview link sends, and unattended ones such as watch investigations, keep the read-only coordination surface: they can read registered project folders with Read, Glob and Grep, but cannot edit worker files, run a shell or Python kernel, or write skills or plugins, and their code-capable subagents must name a project and receive their own checkout there. App configuration writes from those conversations still ask for your approval. A message the agent browser's preview link sends to one of your own conversations without a project also runs on the read-only surface, and so do the turns that follow it until you send the next message; the preview link can't send to a conversation another worker runs. This covers any browser that opened a preview link, including your own, until that link's cookie expires. When a named project is checked out only on the target, Task fetches that worker's own configured upstream/default branch and creates a fresh isolated checkout without switching or changing its main checkout's tracking. An explicit source `branch` wins. If fetching fails, it uses the local source-branch tip and says so in the report. Older peers require an update; no silent local fallback occurs. Read-only remote Tasks from a read-only no-project conversation also require protocol 7 to request the chat ceiling explicitly; older senders keep their previous worker mode. StartSession on another worker from a read-only no-project conversation must also name a project. When the calling worker has a checkout, committed-branch transfer is unchanged.

Chats started by an owner conversation report back automatically. While one is still working, it is listed in the starting chat's running tasks under Agents, with a chat icon: open it from there or stop it. If the starting conversation is settled, it stays settled: the report remains on the child chat and you receive a notification instead. Approval prompts can be answered in the starting conversation while it is open; only your own reply there counts. Each request shows once there, as a card where it was asked. It keeps its place, shows whether it was authorized, declined or expired, and a repeat of an earlier request is marked as asked again. Your yes or no answers the oldest request still waiting. When it directly unblocks the waiting step, the reply and its outcome stay in the transcript but do not start an extra model turn after that work finishes. Only a plain yes or no answers it: any other message goes to the agent straight away as an ordinary message, and the request stays open. If the conversation itself was waiting on that request, the waiting step is marked not run yet; a later yes lets the agent run exactly that step once without asking again, and a later no or an expired request is reported to the agent. If it was settled or deleted, prompts use the normal approval path. The daily spending limit covers unattended no-project coordination and the work it starts; set it in **Settings → Usage → Spending**, together with the time limit per job. Turns you type yourself are not counted or refused by these job limits. The job time limit applies to each session or subagent such a conversation starts, not to the conversation itself. Independent project work started from a project conversation is unchanged. Subagents, Swarm tasks and started chats begin in the starting chat's current permission mode, on this worker or another one, also when that chat has no project: a chat in Bypass starts them in Bypass, one in Auto in Auto, and one in Ask in Ask. They never start above a limit the starting chat runs under, and the receiving worker can lower a remote subagent's mode further. Paid generation, spending limits and new Vault access still ask. Report-back does not grant Bypass. A started chat whose approvals go to its starting conversation does not stop to ask you questions: each question gets its recommended answer, and the assumptions are listed in its report. Conversations run subagents here unless they name a worker. Remote StartSession requires the destination to advertise separate report-back permissions; older workers refuse with an update message. Existing code-mode conversations keep their code tools during this first step.

## Durable watches

Gmail watches read history through the installed connector package, keeping OAuth and SDK
state in its isolated process. Update the Gmail package to the bundled watch-capable release
before using watches. The saved `historyId` and page token advance only when matching events
are committed; idle and nonmatching polls use no model. If Gmail expires a history ID, the
watch reads at most one page of 100 recent messages in the configured labels (including read
mail). A durable bell notification reports the missing history interval and any truncated
snapshot before the watch resumes. This is bounded recovery, not a guarantee that all mail
from the expired interval can be reconstructed. Other API failures do not reset the bookmark.

When the always-on agent writes a Gmail reply through your Google sign-in, it saves a draft in your Gmail and asks you with a card showing the whole draft as Gmail holds it; approving sends that draft once. A draft the card can't show in full (formatting, attachments, extra headers, or a From line other than your address with a plain name) is refused with a sentence telling you to send it from Gmail. If your Google display name has letters outside plain English letters, digits and common punctuation, the agent cannot send drafts yet; send them from Gmail.

Ask an owner chat to watch Gmail, Slack, Discord, Telegram, GitHub issues/PRs/CI, session states (stuck, waiting on you, finished), usage/credit thresholds, a plain interval schedule, or a daily time such as "every day at 7:00 AM". A daily time is kept in the time zone your chats use (your time zone setting, or your browser's zone while that setting is Local; UTC when neither is known), or in a zone you name, and stays at the same clock time across daylight-saving changes; a worker that was off over several of those times fires once when it is back. A plain interval schedule does the same: however many intervals were missed, it fires once for the latest and then keeps its own timing. A CI watch can match the branch and the run's conclusion, so "when CI fails on main" fires only for failed runs on main. A filter the source's events could never match, such as a word filter on a schedule, is refused. Messaging watches name an explicit channel/chat ID within the connector's allowlist. Slack reads channel history with a saved page/high-water cursor; Discord reads oldest-first message history after a saved message ID. Both require the bot's history permissions. Telegram polls a durable journal populated by the existing bot receiver. It commits each update to the journal before acknowledging the next one, retrying persistence failures instead of silently dropping messages. Chat execution then runs in a bounded, tracked background task, leaving the receiver free for approval buttons and other chats; stopping the connector cancels those tasks. If chat capacity is full, it replies with a busy notice while preserving the journaled observation. Journal writes and cursor reads are serialized per connector to prevent concurrent commits from skipping messages: the Bot API exposes no chat-history API, so messages that Telegram never delivered to the receiver (including updates expired during downtime) cannot be recovered. Telegram's journal uses the bounded retention and fenced transfer rules below. Installed first-party Slack, Discord and Telegram connector packages must be updated to the bundled watch-capable release before creating watches; older packages fail explicitly. Stop their connections before updating the package, then reconnect.

The permission prompt's headline says in plain words when the watch fires, what happens then, what it may read and the worker it runs on, for example "Every day at 7:00 AM New York time, tell you about it. It may only read the event. It runs on Home server. What it spends counts toward your spending limit in Settings > Usage."; approving it there authorizes the watch. The headline is written by the app from what the watch really checks, with every filter value spelled out, and it is never cut short. A connector is named as the worker that runs it knows it, with a short id added when two connectors there share a name. The agent's own words come after it, as a note such as "The agent calls this "the morning brief"." A watch, a duty and a task have no budget, per-run cap or time limit of their own: your daily spending limit and per-job time limit in **Settings > Usage** are the only ones for all background work, and with them off nothing stops that work for money or time. A watch that an earlier version paused only because its own daily budget ran out, or after three runs in a row that its per-run cap, its ten-minute run limit or your spending limit stopped, starts again by itself once your spending limit allows work. A watch you paused, or one paused for any other reason (including three failures where any one was not such a stop), stays paused. A schedule that was held, by your spending limit or by such a pause, fires once for what it missed rather than once per missed slot. Spend still counts after a restart cuts off a run, and after you clear or delete a background chat. A worker on an older release, where each watch still has its own budget, cannot create, replace or move a watch to or from this one: update it first. Only a surface that shows that whole headline can approve the watch: its own prompt on the desktop or the phone. Allow All skips a queued watch and leaves it for its own prompt, a voice call never approves one (it tells you the watch is waiting, and its prompt comes up when the call ends), and a linked chat app tells you to review it in the app. No permission mode or saved rule approves a watch. To change a watch, ask for the new version: the prompt starts with "Replace an existing watch with this:", names the old watch at the end, and the old watch stops only after you approve; if you decline, nothing changes. The replacement runs on the same worker as the old watch, which stops the old one and starts the new one in one step. New watches alert you; watches created earlier with a short investigation keep working as before. Placement prefers an available worker advertising `always_on`, then an available Linux server. You can override `worker_id` when creating a watch. `PUT /api/v1/watches/preference` with `{"worker_id":"<network worker ID>"}` designates your preferred worker; `null` clears it. This preference and display-only watch metadata sync across your worker network. An unavailable designated worker fails explicitly without silently falling back to a sleeping desktop. Connectors and grants must already belong to the executing worker; credentials are never moved by watch placement.

Workers publish `desktop` from the desktop launcher's markers, not from their OS or an
attached display. Electron desktop installs (including Linux) default to `always_on: false`;
container and headless server installs default to `true`. A sleeping Linux desktop is not
an automatic watch target. On the intended worker, authenticated
`GET /api/v1/settings/worker-availability` shows `worker_id`, `desktop`, effective `always_on`
and `always_on_override`. Owner-only `PUT /api/v1/settings/worker-availability` with
`{"always_on":true}` or `{"always_on":false}` overrides that worker; `{"always_on":null}`
restores its detected default. Overrides sync as per-worker settings, not a fleet-wide
default, and are advertised on the next presence refresh. An explicit `false` excludes
that worker from automatic placement, even if it runs Linux; you can still choose it
explicitly. In the app, **Settings → Devices → This worker → Always on** sets the same
override for the worker you are connected to, and **Use default** clears it.

Use `CreateWatch` with `move_watch_id` and `worker_id`, or owner-only `PATCH /api/v1/watches/{id}` with `worker_id`, to move a watch. Moving freezes the old executor before transferring the saved cursor, pending events and dedupe/accounting history. In-flight deliveries must finish first. Once export commits, a failed or ambiguous network transfer stays fenced; retry the same move, never resume the old executor. Prerequisite rejections before export do not fence the receivers. Transfers over 10,000 events or 3 MiB fail explicitly. Pause/Stop and listing route to the executing worker; synced rows remain display-only and never create a second executor.

A chat's running-tasks panel lists the watches that chat created, so the always-on agent's duties appear only in the agent's conversation. A watch whose creating chat was deleted is listed in every chat instead, with a button to open the chat it reports to, so it can still be paused or stopped. In the panel, each watch names the worker it runs on, with **Always on**, **Server** or **May sleep**, and whether that worker is online. A worker that publishes `always_on` reads **Always on** or **May sleep** from that value alone, whatever its OS; **Server** marks an older Linux worker that publishes no `always_on` and is not marked as a desktop. With a second worker, **Move** lists the other workers; an offline one is shown but cannot be picked. While a move runs, the row says so and Pause, Stop and Move wait. A refused move shows the reason with **Try again**. A move with no answer reads **not confirmed**, never as moved, and offers **Retry move**. If the list then shows the watch on its new worker, the panel asks that worker to confirm the move, so the old worker records that it finished. That confirmation never moves the watch itself: if a newer move has taken it elsewhere, it is refused and the note clears. It reads **Moved** only when the confirmation comes back. A watch left fenced reads **Move unfinished** on every device until you retry it. A watch whose worker is offline shows its last synced state, and its controls wait until that worker is back. The **New watches** control in the Watches heading sets or clears the preferred worker. It appears with the chat's Watches group, so a chat with no watches of its own shows none. It stays available with no watches at all: the list keeps a Watches entry while a worker is chosen and no watch is live, and the full list offers it whenever you have a second worker. It names the worker automatic placement would pick, and says plainly when the chosen worker is offline.

The app polls with plain code and saves bookmarks; it does not run a model while nothing matches. A live creating chat receives a real read-only turn, including when its watch executes on another worker. Authenticated peer delivery retains the same event command across retries and restarts; the creating worker rechecks the executor's current grant, deadline and budget before unattended work. Receipts are not executable watch leases. If the creating worker is offline, chat delivery waits durably rather than running against its mirror, while the bell retains bounded event details without waiting for inference. After the creator is settled, an alert uses a tool-free cheap-model summary and a linked notification; an investigation starts a short no-project chat and notifies you without reactivating the creator. The event's durable bell notification is shared with your network workers using an idempotent outbox, including offline peers after reconnect. Pending notifications and dedupe/accounting history survive watch transfers. Notifications stay in the bell even when no device supports push. Push transport is best-effort, not an exactly-once delivery guarantee.

Ask “what are you watching?”, “pause that watch”, or “stop it” to list and control watches. Stop is permanent. Settling the creating chat does not stop its watches. Daily admission caps include in-flight reservations; actual reported costs are recorded after execution, so these are not provider-side billing caps. Floods, repeated failures and end dates pause watches with a reason. Read-only scope is enforced even in Bypass; requests for more access are left as questions for you in the resulting chat.
### Telegram journal retention and moves

Each connector retains at most 1,000 received journal entries (at most 16,000 bytes each).
Entries are removed only after every active or paused watch cursor has passed them. If a
cursor would hold the journal above that limit, that watch is explicitly paused with
“Telegram journal retention exceeded; create a new watch to opt in again”. Its old cursor
cannot be resumed or silently rebased; a new watch requires a fresh confirmation. Message-ID
high-water marks contain no message text and prevent compacted Telegram replays from creating
new observations. Unwatched content is discarded immediately; hourly maintenance also cleans
old/idle journals. Deleting a connector removes its journal content and high-water marks,
invalidates pending transfer snapshots, expires its watches and keeps only a content-free
receive fence against late callbacks.

Before moving a Telegram watch, stop and disable the connection on **both** workers. Provision
the same connector ID and bot credential independently on the destination, with the watched
chat allowlisted and its original agent grant available there. Credentials are never copied.
The connector must have no other active/paused non-expired watches: moving one bot receiver
cannot silently strand another watch. Do not run two `getUpdates` consumers for the same bot.

Prerequisite checks do not fence either receiver. A rejected destination leaves the source
restartable and allows choosing another target. Export commits the source fence with its
snapshot; only then does import fence the destination. The move exports the unread chat tail with
the cursor, pending events and dedupe history, and rebases that tail to destination sequence
numbers in a single import transaction. Only after import commits does the destination enable
and start its receiver. The old receiver stays fenced across restarts and ambiguous network
failures. Retry the same move after acknowledgement loss; do not re-enable the source or
start a second consumer as recovery. Completed transfer snapshots discard their message
content. Messages Telegram never delivered, including expired updates during downtime,
cannot be reconstructed: Telegram has no chat-history API.

### Working record and fresh coordinating chats

AI Shuffle keeps an owner working record outside any one conversation: goals, decisions, pending items, what needs you, and finished reports. Ask the agent to add a decision or pending item, list the record (short previews a page at a time), read one item in full, or resolve an item using **WorkingRecord**. An open report means finished but not yet acknowledged in the record; simply reading a summary does not acknowledge it, and this is separate from the notification bell's read state. Records and acknowledgements follow your owner account across paired workers. The first list page includes a bounded live-session preview; if some sessions do not fit, it reports how many were omitted and points to **ListSessions** (`scope="all", state="all"`; follow its `next_offset`). If session sharing is off, list on the worker that owns the chat. WorkingRecord's `next_offset` pages durable items, not live sessions. Remote session state is the last known snapshot and can be stale while a worker is offline.

A fresh conversation without a project receives a compact summary (at most 3,200 UTF-8 bytes) plus live session state. You can settle the old coordinator and ask a new one “what's going on?”. Child report-backs still enter the record without waking a settled starter. A genuine or richer report replaces an earlier provisional report without reopening an acknowledged item. Acknowledgements sync as separate durable receipts, so acknowledging on one worker while a report arrives on another preserves both the acknowledgement and the real result.

A long no-project owner coordinator stays the same conversation. Like any chat it compacts before it reaches its context limit, including in the middle of a long autonomous turn, and everything compaction trims stays recoverable with HistoryExpand and HistorySearch. It is never replaced by a new chat at a context threshold. (Chats an earlier version replaced keep their link to the successor, and a successor still counts the job time its predecessors used.) **HandOffSession** moves a conversation between workers.

## A subagent's chat

A subagent's chat is for reading and for messaging the subagent. It has no Git controls of its own. An approved Vault grant is also usable by that session's Task descendants on the same worker, with the same permissions and expiry. Revocation ends access for all of them. A subagent's own confirmation mode still applies; it does not borrow its parent's Bypass. StartSession chats, ordinary forks and unrelated chats do not inherit grants, and grants never cross to another worker. When a subagent needs separate Vault access, the card appears in the main chat on its worker, marked **Asked by subagent**; a remote child without a local main chat follows Away handling instead.

## Organizing chats

When you ask, an agent can settle chats (move them out of Active) or bring them back. It never deletes a conversation. Settling dismisses pending owner-facing prompts without stopping unrelated Monitor jobs or subagents. Archive is retired: old archived chats are ordinary Settled history, not read-only, and opening them never starts work. Send explicitly to continue with a fresh turn. The old ArchiveSession tool is a non-discoverable SettleSession alias for older contexts; it is not needed for cleanup. Disposable tests are hidden at creation and must explicitly Stop their own unfinished work before settling.

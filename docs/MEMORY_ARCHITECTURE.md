# Memory architecture

Updated 2026-10-03. The research and pre-change reproductions are in PR #1185;
`tools/research/memory_contract_baseline.json` is historical evidence, not the
current expected behavior. `memory_contract_probe.py --strict` exercises the
current contracts with synthetic data.

## Durable facts

`FactStore` in `fluid/fluid/codemode/facts.py` is the mutation boundary behind
`SkillStore`, Remember, Recall, Forget, synthesis and worker imports. Its rows
live in one SQLite database per store (`fluid/fluid/codemode/fact_db.py`, see
"Storage" below); live facts, archive, revisions and tombstones change together
in one transaction. Nothing outside the store API reads the files. The store
uses only the standard library, so standalone Fluid keeps working; application
imports do not leak into the vendored library.

### Storage

Since Memory v3 phase 3b each store is `<store root>/memory.db` (stdlib
`sqlite3`). Tables: `facts` (one row per live or archived fact: id, state,
list position, scope, protected and always flags, `updated_at`, `uses`,
`last_recalled_at`, `last_delivered_at`, and the fact's JSON body, which
holds every other field, including metadata such as `when`, `triggers`,
`summary` and their per-field stamps; the usage columns are only ever
raised, with `MAX()`), `revisions` (retained earlier
values, one row each), `tombstones` (one row per forgotten fact), `deliveries`
(just-in-time deliveries, re-arms and Recalls: local usage, never replicated)
and `meta` (owner, store id, budgets, loss counters, the schema version, the
import marker). The journal is WAL; where WAL cannot be set up (some network
and FUSE filesystems) the store uses `journal_mode=DELETE`. Connections wait up
to 10 seconds for a busy store (`busy_timeout`); transactions are short. The
tables are created in one `BEGIN IMMEDIATE` transaction, and a busy or locked
store is reported as busy, never taken for a filesystem without WAL.

**Migration.** Reading never imports: until the database exists, reads come
from `memories.json` directly. The first write (a save, a merge, maintenance,
a delivery or a Recall usage write on an existing store) of a store whose
database has no import marker imports `memories.json` (and a pre-3b
`jit_deliveries.jsonl`) under `.memory.lock` into a private temporary file
beside it, in one transaction that also writes the marker (`sqlite.imported`
in `meta`, with the counts), and only then renames that file to `memory.db`.
Every process that creates the database holds that lock, so none can find a
`memory.db` appear under it mid-import. The
document's `schema` and `owner` are checked first: a document written by a
newer build or for another owner is never imported. A crash or failure
mid-import leaves at most the temporary file, which is the only file a failed
import removes; another process's `memory.db` and its `-wal`/`-shm` are never
touched. A second process waits on the lock and then opens the database the
first one imported. A database without the marker (a crashed attempt's) is
moved aside to `memory.db.unimported-<time>` and the import runs again; one
whose marker cannot be read
(a corrupt file) keeps failing; it is never read as an empty store. A store
with neither file gets its database at its first write. Health and `status`
only read: they report `pending` or `migration_failed` and never import.
`memories.json` and the delivery log are never modified or deleted: they stay
as a backup for at least one release. If the import or the database setup
fails (the file does not parse, a newer schema, another owner, a full disk),
its temporary file is removed, the store
serves the facts read-only from `memories.json` when it parses (and fails
every read with a storage error when it does not), refuses every write,
Recall usage and delivery row with "Memory storage could not be upgraded (…);
nothing was saved", and memory health raises a `capacity` alert naming the
reason. Nothing is dropped; the import is retried on every write until it
succeeds.

**Downgrade.** `python -m fluid.codemode.fact_db export <store dir> <file>`
writes a `memories.json` document an older build reads (live, archive,
revisions, tombstones, plus the deletion filter older builds expect over the
tombstones beyond the newest 256). `python -m fluid.codemode.fact_db downgrade
<store dir>` (app stopped) first moves `memory.db` and its `-wal`, `-shm` and
`-journal` files to `memory.db.downgraded-<time>` (retrying a few times while
Windows reports the file in use), then copies the existing `memories.json`
(the pre-3b backup) to `memories.json.pre-downgrade-<time>`, and only then
writes the document in place, so an older build reads it and a newer one
imports it again. If a move, the copy or the write fails, the files already
moved are put back, the copy is removed, and the command exits 1 reporting
that the store is unchanged. `status <store dir>` prints the storage state. Changes an
older build makes to `memories.json` while `memory.db` exists are not seen by
a newer build; downgrade first.

Remember commits before returning a saved receipt. It does not journal a promise
for a second model to fulfill. Explicit facts are protected from inference
rewrites, automatic deletion and unrelated context eviction. Exact retries are
idempotent; corrections require the current revision. Stable single-valued keys
allow a correction to supersede its earlier value rather than create another
current fact. The narrow built-in name key does not equate nicknames and legal
names. Arbitrary facts can be addressed by their IDs.

Remember guards what it writes (Memory v3 phase 2a):

- **Task progress is refused.** `fluid/fluid/codemode/task_state.py` flags a
  save whose progress wording ("continuing", "left off", "in progress", "next
  step", "still needed", WIP as a status and similar) is about a pull request,
  issue or branch reference (`#123`, `PR 123`, an issue or PR link, `feat/x`,
  `branch fix-login`): the reference is the status's subject,
  joined by a be-verb, "remains", "still" or a colon ("Issue #88 is in
  progress", "PR #1824: next step is…"), a continuation names it
  ("Continuing PR #1824"), or the fact is anchored to it (its when-line names
  a PR, issue or work branch such as `feat/x`, or a clause of the text opens
  "on branch <name>"). A named branch in the when-line ("When deploying on
  branch main", "On branch main") is lasting context and anchors nothing. A
  default branch (main, master, develop, trunk) never counts as the work, and
  an unquoted single name after "on branch" is prose ("On branch creation, …").
  Nearness alone does not
  count, so a lasting rule that cites a PR ("Since PR #1909 the pre-push hook
  refuses…", "never merge while a migration is in progress; see issue #88")
  saves. Remember passes the check to `FactStore.save` as `check(text, when)`,
  which runs once the save has resolved its target (by ID, including an
  archived fact, or by key in the resolved scope) and before anything is
  written, so a correction that omits `when` is checked with the when-line it
  keeps. An agent's save is refused and pointed at WorkingRecord or Note; a save the
  owner asked for is kept, and its receipt says task progress belongs in the
  working record. Facts naming a PR do not retire when that PR closes: the
  only PR state the app tracks is the owner's PR watches, which cover only
  watched PRs and live in the app database that Fluid's maintenance does not
  read.
- **Similar facts are named.** A new agent or owner save lists, in its
  receipt, up to three live facts in the same scope (or the session's
  project, for a global save) that share at least five subject terms, also a
  quarter of the smaller fact's terms (`FactStore._similar`), each by ID,
  revision and when-line, so a near-duplicate becomes a `replaces` or a
  correction. The fact just saved and anything it replaced are excluded;
  corrections get no list. A failure there never fails the committed save.
  `fluid/tests/fixtures/memory_similar.py` holds the invented store the
  threshold is tested on.
- **Environment facts are not memories.** Which Python has pytest, missing
  `node_modules` and where the agent browser runs are probed live at session
  start (the runtime-facts block in `fluid/fluid/context/runtime_facts.py`;
  in the app, the "# Workspace facts" card in `app/core/environment.py`) and
  are no longer harvested into the store. `env.*` facts harvested before stay
  until their TTL.

The app resolves the authenticated session through `app/core/fluid_memory.py`.
Installation-owner facts stay at `<data_dir>/fluid/skills`; API users have
separate hashed roots below `.users/`, with the owner recorded in the document.
A database-backed session with unknown identity fails closed. Project scopes use
the application's project ID, not a worktree path. Standalone Fluid derives a
project key from a shared git directory or remote, falling back to the path for
non-repositories. Legacy global facts are not copied into API-user stores.

Both native and delegated sessions receive the app's owner-scoped snapshot and
use the same tools. Chat mode explicitly permits the three account-memory tools
in both native and MCP spellings, without adding a shell, a general file writer
or a Python kernel. Agent-level tool denials still apply. The delegated bridge
resolves the host bundle's transport-qualified names to registered names for
permission checks and warm-cache surface filtering; foreign prefixes and
unregistered names remain untrusted. Provider-owned memory is not required. A snapshot has its own
budget; leaving a fact out of the prompt does not delete it. Facts whose only evidence is tool output
render with a hint to confirm them with Remember. Saved text is data, not an instruction layer.

## Just-in-time delivery

The snapshot's `# Memory` index tells the model that a fact exists and when it
applies. Just-in-time delivery (Memory v3 phase 1,
`fluid/fluid/codemode/jit_delivery.py`) hands the model a fact's full text
when its situation happens. It runs beside the index, which is unchanged.

Triggers come from `fluid/fluid/codemode/triggers.py`. Each fact's are derived
from its when-line, plus any explicit triggers saved with Remember: `command`
(literal strings matched as whole words against the program that runs, never
compiled as a regular expression), `paths` (globs) and `tools` (tool names,
transport prefix ignored). Explicit triggers are stored on the fact as
`triggers` and stamped `triggers_at`, like `when` and `always`. They replicate
as per-field metadata and never bump the text revision. A worker from before
this field keeps the key untouched in the entry it holds and merges as before.
When a save gives no triggers and only word triggers can be derived, the
receipt suggests correcting the fact to add `command` or `paths`.

### Act-time rules in the index

A tool call's matching facts reach the model with the call's result, after
the call ran (below), and only a block can speak between the model choosing a
call and the call running. So a fact whose effective triggers (derived plus
explicit, `triggers.is_act_time`) include a command, path or tool, an
*act-time rule*, is also stated in the `# Memory` index, before the decision:

```
- [m12 r2; user] When deploying the web app: Not while CI is still running; wait for green first.
```

The part after the colon is the fact's optional `summary`: one imperative
line of at most 140 characters (`facts.validate_summary`), passed to Remember
as `summary` or edited in Settings → Memory. It is screened like the text and
the when-line (injection screen, `looks_like_secret`) on save and on replica
import, where a summary that fails is dropped with its `summary_at` stamp, so
a rejected replica value never wins the merge over a valid local one. The
whole rendered line, when-line and summary together, is screened too: a save
whose joined line matches is refused, and a stored or replicated pair that
matches is listed by its plain when-line. It is per-field metadata stamped
`summary_at`, merged by replication like `triggers`, and never bumps the text
revision; an older worker keeps the key untouched and an empty summary clears
it. Without one, the line uses `facts.derived_summary`: the text's first
sentence (a leading `- ` or `* ` is printed as stored; no break after e.g.,
i.e., etc. or vs.; capitals in any script and the CJK terminators 。！？ count), cut
at a word boundary to 140 characters, with no model call; `…` marks text left
out. A written when-line is printed in front of it as stored, closing
punctuation included. Remember's receipt for an act-time fact
saved without a summary shows the derived line and asks for `summary=` with
the memory ID to correct it. Facts reflection learns carry a `summary` too.

The characters summaries add to their when-lines share `ACT_SUMMARY_CHARS`
(2,400) per snapshot, charged on top of the index budget, so a summary never
pushes another fact's when-line out. Which facts are listed is decided on
plain when-lines first: act-time when-lines claim index room ahead of the
rest, in rank order (an unconfirmed tool harvest keeps its rank position
instead, so a recalled fact still outranks it, and an off-domain rule stays
out of an unrelated task's index). The allowance is then shared only among
the listed rules: ones the owner kept first, then the most recently active
(last save or Recall); a summary too long for what is left is skipped for a
shorter one, and a summary that adds nothing to its when-line costs nothing.
A listed rule past the allowance keeps its plain when-line, and memory
health's `act_rules` signal (a note, never an attention) counts how many did
not fit; rules left out of the index entirely are not counted. Both legs render the same section
through the adapter's `_memory_section`.

The app adapter (`app/core/provider/harness_adapter.py`) delivers on two
events, for native and delegated sessions alike:

- **User turn or delegation brief.** `match_turn` adds the matching facts' full
  text to that turn's context note as a `# Memory for this step` block. A
  spawned session's brief arrives as its first user turn. These deliveries
  are recorded as on time.
- **Tool call.** On PostToolUse, `match_tool` matches the call's input and
  hands the facts to the gate as an attachment (`fluid.hooks.bus.Attachment`).
  Every gate sends PostToolUse with the call's input and places the
  attachment where the model reads it: on the call's result in the native
  loop and the bundled MCP server, in the Claude Code CLI hook's
  `additionalContext`, and in code mode on the enclosing cell's result,
  outside its output fence, because a cell may never print an inner call's
  result. A fact counts as delivered only once its gate settles the
  attachment as placed; a dropped one is offered again with the next match. These deliveries are recorded as late,
  or as `detail` when the fact was listed with its summary in the index this
  session holds: the rule was on time and the delivery is its full text. The
  adapter notes the IDs of the rules a rendered section listed with their
  summary (the plan's `act_summary_ids`), each new note replacing the last.
  The native loop keeps `# Memory` verbatim through compaction, so the note
  survives it there; on the delegated leg PreCompact clears it, and the
  put-back section is noted only once it lands whole. A
  model reads added context only in its next request, after the call already
  ran, on either leg. Context added at PreToolUse (which the CLI accepts as
  `additionalContext`) arrives in that same request. Reading a fact before
  its call executes would mean holding or denying the call, which delivery
  never does.

Only delivery candidates are delivered: not ALWAYS, identity, superseded,
behaviour-rule or Recall-only facts. Facts outside the session's
scope (global plus its project), facts not `visible_on` this worker, and facts
failing the injection screen are also left out, as are setup receipts for
another checkout of the project (the index's own filter) unless the owner
asked to keep them and the delivered line passes the injection screen whole. Each event carries
at most 3 facts, and the whole block, the line naming further matches
included, stays within 1,500 characters; further matches are named by ID for
Recall as far as they fit, then counted. Each fact is delivered once per
session, and PreCompact re-arms the session, because the summary may have
dropped the text. A replacement adapter for the same session (after idle
eviction or a restart) takes up the session's deliveries since its last
re-arm from the local log. Candidates come from the store's read-only
snapshot, without the writer lock, and are prepared once per store file
revision and checkout; a read that takes longer than a quarter second
delivers nothing for that event. Proactive assistant and one-shot runs do
not deliver.

Each delivery is recorded only on this worker, as a row in the store's
`deliveries` table (see "Storage"), which is never replicated. A row holds
the fact ID, the trigger kind (command, path, tool or words), the session,
the time, and whether it was on time, late or detail; compaction re-arms are
rows too. The insert waits at most one second for a busy store and is otherwise
dropped, so recording never slows or fails a tool call. Rows older than 90
days (or past the newest 50,000) are pruned; a fact keeps its latest delivery
and Recall times on its own row, so pruning never shortens its life. A pre-3b `jit_deliveries.jsonl` (and its rotated
`jit_deliveries.1.jsonl`) is imported once with the store and then left as it
is. A delivery counts toward its fact's value (see "Automatic lifecycle").
Totals, per-fact counts (the 200 most recently delivered facts) and the last
200 deliveries are computed on read. Memory health reads the totals as its
`delivery` signal, which is a count and never an attention; detail deliveries
are counted apart from late ones. Set
`FLUID_MEMORY_JIT=false` to turn delivery off; the index is unaffected.

Two accepted limits: a stop that lands while a gate places the attachment can
mark a fact delivered unseen until the next compaction (the index and Recall
still have it), and a session idle across two log rotations can get a fact
once more after resuming.

## Session reflection

Memory v3 phase 2 (`fluid/fluid/codemode/reflection.py`) replaced the
continuous learner as the default way Fluid learns. A finished turn no longer
starts a pass (`Synthesizer.kick` does nothing). The pass runs once, when the
chat's engine closes: `CodeModeSession.aclose` or the delegated
`ToolJournal.aclose` drains the learner when the pool evicts an idle engine,
the chat settles or the worker shuts down. That close is the one event both legs
already share, and it fires once per idle stretch. The native engine shields
its close, so the call outlives the adapter's 5-second close grace, and the
learner's HTTP client closes only once no call is using it.

**Gate.** `reflection.gate` runs first and uses no model. The chat qualifies
when a user turn after an agent reply reads as a correction (starting "no",
"wrong" or "not that", or containing "don't", "stop", "instead", "I prefer",
"from now on", "next time", "I meant", "that's not right" and similar), a
user turn carries the frustration
mark the journal already sets, the user asked to remember something, or the
same friction signal appeared at least twice, or a line of the owner's is close
to one he wrote in an earlier chat (**Said before**, below). Text inside code
doesn't count.
A chat that fails the gate is marked reflected and logged as
`{"kind": "reflection", "outcome": "skipped", "reason": "no_signal", "ran":
false}` with no call. Other skip reasons are `backoff` (the chat's model is
backing off after a failure) and `busy` (another pass holds the synthesis
lock for 30 seconds).

**Said before.** One chat rarely shows that a request is a habit: replayed over
a real owner's chats, a learner that sees one chat at a time let "do it
yourself, no subagents" go in chat after chat as a choice for that task. So
`codemode/echoes.py` keeps, per owner message, the stems of its subject words
(`.owner-words.json`: 90 days, 2,000 messages, this worker only). It never keeps
the message: a chat's text goes to no other chat's model. `echoes.find` compares
this chat's lines with those of other chats by word overlap, weighted by how
rare a word is, with no model call. A match is a reason to reflect at the first,
second, fourth, eighth repeat and so on, so a routine opening line is not paid
for in every chat, and the prompt names the line, the words it shares and how
many earlier chats have it. A Forget clears the list with the journal. Whole
messages are compared, so a short request inside a long task is often missed the
first time, and more so before about ten messages are kept, when every word looks
rare: of 19 requests made again, 12 were noticed. In three replays each of the
same chats, a cutoff of 0.28 noticed 15, had 19% more chats read for lessons and
caught no more lessons. Comparing sentence by sentence noticed no more repeats. A
message that names a password, key, token or the like outside code keeps no words,
since what stands next to the name may be the thing itself. A
language written without spaces between words finds no matches.

**Input.** The input is the session's own `user`, `assistant`, `remember` and
`friction` journal lines newer than its last reflection (`.reflection-state.json`
keeps a per-session high-water mark for every session that still has a
line in the journal), the facts and
rules in scope, and why the chat was picked. There are no tool or cell lines
and no subagent lines. It is bounded to the smaller of 36,000 characters
(about 9k tokens) and the chat route's prompt limit. User turns are clipped to
2,000 characters and kept first (newest first). Replies (800) and friction
(300) fill the rest, in order. A chat that comes back and settles again is
reflected on its new lines alone, and a Forget during the call drops the
answer.

**Routing and cost.** A reflection reads one session, so it uses that
session's own route from PR #1996: the chat's model, provider row and effort
(`FLUID_CONTINUAL_MODEL` still pins the model), its `model@row` backoff, and
the same per-billing daily call budget and pacing as every learner call. The
synthesis-log row records the model, billing and prompt limit used.

**Output.** The model answers `NO_CHANGES` or up to five tagged items:

- `<rule applies_to quote>` saves a behaviour rule through the existing
  `_apply_rules` path. A rule still needs a quote found in the user's turns,
  as `behavior.py` requires.
  It counts in the chat's project (`Synthesizer._lesson_scope`). It is global
  only when `everywhere="…"` copies words of the quoted message that say "in
  every project" of the quoted instruction itself, as its last words and in one
  of the few plain ways `behavior.said_everywhere` accepts
  (any other wording stays in the project), when the chat has no project (its key
  names a plain folder), or when it rewrites or replaces a global rule.
  Each scope holds at most `behavior.MAX_LEARNED_RULES` learned rules, a stop
  against runaway learning and far above what an owner teaches. Every rule in
  scope is shown at the start of a chat within `RULES_PROMPT_CHARS`: kept rules
  first, then those nearest to the first request, then the newest. Replaying a
  real owner's chats, a cap of 24 archived lessons before they were needed
  again, and a rule's own words never matched the request it applied to, so
  rules are shown up front and not delivered just in time. Undo
  brings back where a rule counted before.
- `<fact kind="owner_preference" quote="…">` whose quote is found in the
  user's turns becomes a behaviour rule ("When <its when-line>: <text>")
  through the same `_apply_rules` checks (quote, permission, injection), so
  it shows on Settings > Memory and can be undone there. It counts where
  a rule would, whatever its `scope` says. One those checks refuse is saved as
  a fact in that same scope instead.
- Any other `<fact kind="owner_preference|owner_fact|project">` is saved as
  an agent-saved durable fact (`provenance="session"`, quoted or not) by an
  automatic save: it may repeat a value the store holds but never replaces
  one, never touches a fact the owner saved, and is refused for text the
  owner forgot. An unverified quote is dropped. (`<proposal>`, the tag older
  prompts asked for, is read the same way.)

Nothing waits for the owner. A learned fact is in the list on Settings >
Memory, editable and deletable like any other, and lives by the agent-fact
rules (valid 90 days from its last use, least used archived past 160). A learned
rule does not expire: every chat it applies to reads it, and that is its use
(`facts.lasting`; one naming a branch still does), nor does its archived copy:
that is the only record that it was withdrawn or replaced, and without it a
worker that was away would bring the lesson back. Past
`behavior.MAX_LEARNED_RULES` a new one archives the learned rule changed
longest ago (`make_room_for_rules`), never one the owner wrote or kept. A worker
on a build with the old limit of 24 still archives past it until it is updated.

**The one-time sort.** Most memories saved before this counted everywhere, also
those about one project. After a learner pass `sorting.sort_memories` reads the
global ones once per store, on the closing chat's model, with the names of the
installation's projects, and `FactStore.place` has the ones about a single
project count there. It goes by what a memory says, not by the chat it came
from. Doubt, two projects of one name, a memory written on the Memory page and
one that counted in a project before all stay as they are. Each worker sorts
only the memories made on it. Progress is `meta.json["memory_sort"]`; a failed
or stopped call waits six hours, and what landed before it is in the learning
activity.

Only who is told changes. The project is noted beside the memory (`about`, a
`METADATA_FIELDS` field with a stamp of its own), and its scope stays `global`:
its slot, what it replaced and how its text syncs are as if it had not moved,
and an older worker, which does not know the field, goes on telling every chat.
Whatever picks memories for a chat asks `facts.counts_in`, never the scope.
Settings > Memory shows it as New with Undo, which clears the note; the newest
stamp wins on every worker, whoever wrote the words it is beside. Saving the
memory for another place, or having it replace one that is told elsewhere,
clears it too; an update from its own project that names no place does not.
Widening what was learned keeps the place in its history, and Undo brings that
back. A fact with a key is never sorted, and a sorted one takes no key unless
the save says it holds everywhere: a name holds one value for every project. Nor
is a rule sorted into a project that has its own version of it. A correction for
the project alone is stored as that project's, like any other.

**Standing permissions** (`fluid/codemode/standing.py`) are the one kind of
memory that lets an agent act. Each is a whole message the owner wrote, word
for word. They are not facts: they live in the store's `grants` field
(`FactStore.grants`), which Remember, deduplication, supersession and trimming
do not reach.

When a chat closes, `standing.read` has a model sort every message the owner
wrote in it: gives lasting leave, limits what agents may do, or neither. No
pattern picks the chats or the messages: on 416 fresh messages the patterns
tried first missed 69 of 85 ways to take leave back, a small model none or one.
One that gives is put to the model again on its own, and it has to copy the
words that make it last, which the host looks for in the message; any other
answer than the ones asked for counts as none. The text, its time (`said_at` on the
journal line, when it was sent) and its sender come from the journal, never from
the model. Leave counts only with `allows`: the host knows the installation's
owner sent it (`app/core/owner_words.py::words_sent`), which a message forwarded
by another worker is not, and only when the journal holds the message whole and
unchanged. Of a long one it keeps the part past its usual cut in `rest`, and
always the end, so a limit there is read. The newest messages are read first and
each is saved as it is settled (`ReflectionState.heard`): a pass that stops, for
the daily budget say, loses nothing and leaves no permission whose later
messages are unread. What a chat could not get read when it closed (the budget was
spent, the provider down, the worker restarted) is read with the next chat that
closes in the same project (`standing.unread`).

A message that limits, or that was to give leave and cannot, is kept beside them
(`ask.…`), because the chat that gave leave may close, or its copy arrive, after
the one that took it back. Its words go after 180 days; its time stays, so what
was never compared with it never comes to stand. A Forget purges the journal, but
an owner's message not read yet stays for this reader alone
(`SkillStore.purge_forgotten_evidence`): it may take leave back. One that
may be about what was forgotten gives no leave, goes to no other chat's model and
is kept by its time alone.
`standing.settle` has the model compare each permission with everything
said after it, each pair once: the permission is gone, holds but for a part
(shown under it as an `EXCEPT` line), or is not concerned. A chat compares only
what counts in its own project, since its model may be another provider's.
**Until every later
message is compared it does not stand**, so a late copy, a failed call or an
answer that makes no sense means agents ask as usual. Joining two copies keeps
the latest times and the strictest answer, also of an ended one, so workers agree
in any order. Without a project a permission holds in the folder itself, on
that worker (`standing.place`).

They reach the owner's chats, and their agents', as a pinned note of their own,
never as part of `# Memory`; a copy still waiting to be put back after a Claude
Code compaction is dropped once the list has changed, and a chat that was ever
told of one, here or on the worker it came from, is told when none stands.
Permission prompts, the
Vault and the other host gates do not read them; `model_override` does, by the
models the second answer names, each of which the message has to hold.

Skills and consolidation do not run in reflection mode.

**The review inbox of older builds.** Before this, a fact reflection could
not quote waited in `proposals.json` until the owner accepted it; on the
owner's own workers almost none were ever reviewed. The inbox is no longer
written or shown. `reflection.drain_inbox`, run by the maintenance sweep
while learning is on, saves what still waits there (this worker's rows and
those synced from workers on an older build), 25 a sweep, with the same
automatic save, and records each decision so no worker saves it twice. One
the store refuses is dismissed. A fact the owner dismissed there stays
unsaved if a later chat finds it again. The inbox record still syncs (see
Sync) until every worker has drained.

**Concurrency.** Chats reflect concurrently. Only two closes of the same chat
take turns, behind an asyncio lock keyed by store and session (waiting never
blocks the event loop; a close waiting over 60 seconds is skipped as `busy`
and retried at the chat's next close). The session's watermark is read again
once the lock is held, before any call is paid for. The lines a close reflects
are fixed before it waits: the chat may be open again by then, on another
provider, and lines added since belong to its next close. The watermark stays
below any such line, even one a clock change stamped earlier. No file lock is held
across the model call: inbox and state writes run in a worker thread under
their own short advisory locks, and a writer that could not take its lock
writes nothing. A fact the store could not save (busy or a write error)
leaves the watermark where it was, so the chat's next close reflects on the
same turns again. On that retry a rule already saved matches its own key and
scope (no copy), and a fact already saved is neither written nor reported
again.

**Engines.** Native chats drain the journal in their shielded close. Claude
Code and Antigravity chats start the drain as its own tracked task once the
CLI or agent turn has stopped, so the host's five-second close deadline ends
only the wait for it, never the reflection call, and the agent process is
stopped without waiting for it. At app shutdown the session pool first stops
every engine without waiting for its reflection, then waits for all running
reflections together for at most 10 seconds. That wait, and the unwinding of
the ones it cancels, ends before the two-second cleanup reserve ahead of the
supervisor's stop deadline, which stays for connectors, pending event writes
and database teardown. An eviction that makes room for another chat skips the
wait the same way (a task-local flag that ends with that close), so the new
chat waits only until the old agent process has stopped; its reflection
finishes in the background. Every other close, such as an idle eviction, waits.
If a reflection cut off there did not advance its watermark, the chat's next
close after the restart retries those turns. A watermark write already running
in a worker thread can still finish after the cutoff.

**Rollback.** `FLUID_MEMORY_LEARNER=continuous` (a plain env read, listed as
internal in `scripts/ci/env_allowlist.json`) brings back the continuous
learner described in the rest of this document until phase 3 deletes it.
`fluid_continual` still turns learning on and off in both modes.

## Learning from Claude Code sessions

Claude Code (delegated) sessions feed the same journal as native JSON-mode
sessions. The adapter builds a `ToolJournal` on the session owner's store,
stamped with the app session, the project key and the checkout. `DelegatedLoop`
records the user text with the app's reminders stripped, one `tool` entry per
tool result the CLI reports, and the final reply. Each tool entry carries the
compact input, a clipped output and an error flag. `friction` entries come from
the same detector, which also recognizes the CLI's own wording for a missing
file and an unchanged re-read. There are no `cell` entries: the CLI has no
Python kernel, so every call is a direct `tool` record, as in native JSON mode.
The same caps, the low-value read filter and the secret screen on saved facts
apply.

Closing the session reflects on it once (see Session reflection above). Under
the `FLUID_MEMORY_LEARNER=continuous` rollback, a finished reply kicks a
learner pass and closing the session drains it. Both run under the store's
shared pacing and daily budget. The CLI is not a client the learner
can call, so passes use, in order: the session's own provider row when a native
client can call it, with `FLUID_CONTINUAL_MODEL` or the session model; for the
installation owner's sessions only, a usable flat-rate subscription row
(ChatGPT, SuperGrok), on the row that lists `FLUID_CONTINUAL_MODEL` when one
does, else that row's default model. An API-key row is never picked for this,
and an API user's session never uses the owner's subscription. With no such
provider, the session still journals and its entries wait for the next pass any
session on the same store runs. The learner client is built only when a pass
first needs it. Passes announce their changes on the session's event stream,
as on the native leg.

These sessions list skills by their `SKILL.md` path and the model reads the
file instead of calling Skill. A successful Read of a discovered skill's
`SKILL.md` counts as a load in `~/.fluid/skills/.usage.json`.

## Automatic lifecycle

Hard limits and expiry are enforced by code at ingestion and maintenance, not by
a cleanup prompt. The app runs maintenance every five minutes even without an
active chat or learning model. Reads are read-only: they show a fact past its
expiry as archived, and the next write or maintenance pass records it.

Current per-owner defaults:

| Resource | Limit/policy |
|---|---|
| User-saved (explicit) facts | 512 live. Past that the least used one (deliveries plus Recalls in the last 60 days, then the least recently used) moves to the archive, where it never expires, Recall finds it and saving it again brings it back. The fact just saved and ALWAYS memories go last. No save is refused for room |
| Agent facts (agent-saved, accepted proposals and learned facts: one pool, Memory v3 phase 3b) | Valid 90 days from the last save, just-in-time delivery or Recall; facts naming one branch or worktree: 14 days. A fact's value is its deliveries plus Recalls in the last 60 days. Past 160 live agent facts the lowest-value ones (then the least recently used) move to the archive; the 40 newest are spared for their first 14 days, and behaviour rules don't count towards the 160 |
| Archived facts | No count limit: one row each. Recall still finds them; saving one again brings it back with a fresh lifetime. An archived agent fact is removed for good 365 days after its expiry date, counted as `expired_archived`. User-saved facts and learned rules in the archive are never removed (a rule naming a branch is) |
| Expiry | An expired agent fact moves to the archive (above). User-saved facts and learned rules never expire (a rule naming a branch does) |
| Retained fact revisions | At most 2, for at most 30 days |
| Fact text | 2,000 characters (one fact, or one rule with its exceptions); oversize saves fail rather than truncate meaning |
| When-line (`when`) | 1–140 characters, one line, screened for credentials and injection patterns: the situation in which a future agent should load the fact ("When choosing a model for a subagent"), not a summary. Required by Remember for a new fact; a correction keeps the old one unless a new one is given. A fact without one (older stores, the learner, harvests) is listed by a line derived from its text at render time (first sentence or clause, at most 100 characters), never stored. Memory health counts facts that have none |
| ALWAYS flag (`always`) | Only on a user-saved fact, at the owner's request: rendered in full in every session. The ALWAYS memories visible in one project (global plus that project's) share 3,000 characters of text; past that the newest render in full and the older ones are listed first in the index |
| Metadata merge | `when` and `always` are metadata with their own stamps (`when_at`/`always_at`: hybrid timestamp and store id). Replicas settle each field on its newest stamp, independently of the fact's text revision clock, so a metadata edit never bumps the revision, never turns a concurrent text edit into a conflict, and never loses another worker's edit of the other field. A missing stamp (older stores and replicas) is the oldest |
| Recall by id | `Recall(ids=[...])`, at most 10 ids, local or global: full text, when-line and labels, live or archived. Scoped like keyword Recall: global facts and the session's project; another project's id is reported as not found in this project |
| Prompt fact lines | The stable, task-independent base is an index: ALWAYS memories in full within their own 3,000 characters, then identity facts (`profile.name`, `profile.preferred_name`, `profile.pronouns`, `profile.language`, `profile.github_username`) always listed by their text cut to 120 characters, then one `- [id rN; source] <when-line>` line per other fact in scope, in 10,000 characters shared by the identity lines, the index and conflict/withheld notes. Index order: facts the task names, then the session's project, then the most useful. The model Recalls a fact by id for its text; an index-only line is not a use for memory health's usage signal or its unconfirmed-harvest repair. An additional task slice delivers at most 1,000 new fact-line characters per owner turn and at most 2,000 held total, requiring two distinct whole-word matches. It never displaces base facts. When full, oldest-admitted task-only facts that no longer match the current query can yield space to a new two-term match; matching facts and all base facts are preserved. Admission age is recovered from the provenance-marked chain, not a query log. Topic-driven changes have an 8,000-character cumulative allowance since the trusted full snapshot (including change-list wrappers and retired IDs), then explicit Recall is the fallback until a genuine restore/base update. This bounds 100-turn topic-switch history to the initial snapshot plus 8,000 characters, rather than buying another base snapshot on every switch. Actual source corrections, deletion, safety and scope removals reconcile even after the novelty allowance is spent. Task-only changes never cause a full base re-send. All selection follows owner, scope, checkout, conflict and injection screening; archived facts still require explicit Recall. No query log, model call or embeddings. Additions use the existing provenance-marked user-tail memory/change-list chain and its compaction preservation, never the cached system prefix. A closing note counts what is left out that Recall finds in that session: live facts omitted for space and archived facts in scope ("(144 saved facts omitted for space and 12 archived; Recall finds them by keyword.)"). Other projects' facts and setup receipts for other checkouts have their own notes; another worker's environment facts are neither shown nor counted |
| Raw inference journal | 1 MiB; consumed lines are reaped first; past 90% with nothing consumed left to reap, unsynthesized lines (never explicit ones, never the slice a running pass is reading) are dropped down to half the cap with a warning, lowest value first and oldest first within each tier: successful read-only cells and calls, then other successful cells and calls, and last failed cells and calls, friction, and user and assistant prose. `journal_loss.json` counts the drops in `dropped_unsynthesized` and per kind in `dropped_by_kind` (`cell`, `tool`, `user`, `assistant`, `friction`, `other`; records from older builds have the total only); events may still be skipped under lock contention |
| Model-assisted inference | A daily call budget per store that follows how the pass is billed: 200 attempted calls per UTC day when the learner's provider row is a flat-rate subscription (ChatGPT/Codex, SuperGrok: the rows `credential_gate.provider_row_is_subscription` treats as subscriptions), 48 for an API-key, metered or unknown provider. The decision is per learner, from the provider its passes use, so one store served by both kinds claims each pass against that pass's own limit. The owner policy setting `learner_daily_calls` (`PUT /api/v1/settings/owner-policy`; 0 = automatic, the default; fluid's own config key is `learner_daily_calls`) overrides either, clamped to 4–1,000, and is read at pass time, so a change applies from the next pass without a restart. Calls kept for consolidation scale with the budget (2 of 48, 8 of 200, at most 10). Each synthesis-log row records the budget that applied (`budget`: `daily`, `reserved`, `source` = `setting`, `subscription_default` or `metered_default`). The calls are spread over the day: by a given time a store may have used 2 calls plus its share of the day so far, a pass starts at least 15 minutes after the previous call (with a bigger budget, proportionally less, never under a minute), and it runs ahead of that pace only while the journal is past 60% of its cap; a pending Remember entry is not paced until a pass has read it. A pass makes one call per project in its slice and stops the slice before a project the day's remaining calls cannot pay for; when a later project's call fails or is refused, the entries the answered projects cover are still consumed. Input capped at 32,000 characters plus the fixed system prompt (6,000 for saved facts, the journal slice of up to 400 lines, then the skill library) when the learner model's context window is unknown or small, as for most local models; a known window raises it, up to 96,000. Successful read-only calls and cells (Read, Glob, Grep, LS, TaskList, ToolSearch) are consumed without being shown, unless they contain a top-level function/class definition or a lambda assigned to a name, import a saved skill, cannot be parsed safely, or name a path outside the session's working directory and the temp directory (home config, notes, another checkout); other working cells are shown with code and output clipped to their head and tail, failed ones whole. Output bounded by the configured synthesis token limit; a failed call backs off per model, 5 minutes doubling to 6 hours, shared by every session on the store |
| Deletion records (tombstones) | One row per forgotten fact, kept and replicated for 365 days, and for good when the fact was one that never expires (`lasting`), since a copy on a worker that is away doesn't either. No count limit. A store imported from an older version keeps its 16 KiB deletion filter read-only, so what it fenced stays fenced |

These defaults are conservative initial policy, not benchmark-derived optimal
values. Inference is allowed to be lossy; acknowledged explicit saves are not:
the explicit tier refuses a save rather than lose one it already holds.
The existing deterministic skill reaper remains separate. Model consolidation
can propose merges or retirements of inferred and agent-saved facts it was shown,
but cannot update unknown IDs, overwrite a protected fact, or retire one. A
learner or consolidation retirement moves the fact to the archive with no
deletion barrier: Recall still finds it, a later agent save brings it back, and
the retirement replicates instead of being undone by the next merge. Facts that
leave without a Forget (the end of archive retention) are counted in the store's
`losses`; failed saves are counted in `meta.json` without their text. Consolidation runs only after a
successful synthesis pass, under the same lock; a failed consolidation is retried
after six hours instead of waiting a full interval. Inference batches retain
source-project identity; a forget during a model call invalidates that proposal.
The synthesis cursor is a line position in the retained journal. While a pass
waits for its model, its slice is leased (`journal.jsonl.lease`, line positions
only): a reap in that time leaves those lines in place and records how far it
moved them, so the pass advances the cursor past exactly the lines it read.
Every pass, failed or not, writes a row to `.synthesis-log.jsonl` in the store
and a line to the process log; a row for a pass that made no model call (a held
lock, a spent budget, a slice of low-value entries only) carries `"ran": false`
and is not counted as a silent pass; a provider's error message is kept, not
reported as an empty completion.

## Contradictions between owner rules

Two rules the owner asked to keep can contradict each other after the owner
changes their mind. A deterministic check (`possible_conflicts` in
`fluid/fluid/codemode/triggers.py`, no model call) flags a pair of live
owner-kept rules in overlapping scopes when they fire in the same situation (a
command, path or named tool in common, a two-word phrase in common, or two
strong words in common) and only one of the two texts says "not", "never",
"avoid" or the like. It is a hint, never a verdict, and takes no rule's
authority away. It shows in two places: the Remember receipt of an owner save
names up to three such rules ("Possible conflict: ..."), and Memory health's
"Possible conflicts" signal counts the pairs. The owner settles one by
correcting, replacing or forgetting a rule.

Memory v3 phase 3a removed the model conflict review that ran here before.
Its verdict file, `conflict-review.json`, is left on disk and no longer read.
Its "both stand" answers, saved under `memory.coexist.` keys, stay in the
store: they replicate like any fact, Recall labels them historical, and they
never render in a prompt or count as model-routing authority.

## Self-maintenance

`fluid/fluid/codemode/memory_health.py` checks each store without a model. The
app's maintenance loop runs it once an hour per store and again after a
curation pass (`app/core/fluid_memory.py`). It reports signals, each
healthy or needing attention with one sentence: whether the learner produces
facts given recent sessions and whether it keeps up with the journal. Under
reflection the learner's passes are the `reflection` log rows, a chat the gate
read and skipped counts as read, and only lines reflection still had to read
(a chat's own conversation newer than its watermark) count as dropped: the
tool stream and turns already reflected are reaped without being a loss.
Readings of the loss counters taken under the other learner are discarded
(`journal_loss_basis`). It is attention
when more than 10% of the entries taken in over three days were dropped unread,
naming how many of them were user, assistant or friction entries; the detail
splits the drops by kind in `dropped_3d_by_kind`; days on which the daily budget
ran out, as the store records them, are named either way), facts never recalled or shown, unconfirmed
harvests and how often they are rewritten, duplicate groups, capacity, how much
each project's snapshot leaves out, failed curation passes, user-saved facts
lost without a Forget, failed saves, owner rules that may contradict (see
above), facts with no written when-line, and just-in-time deliveries. The result is kept in
`memory-health.json` beside the store; it is local to the worker and is not
replicated.

Repairs only retire unprotected facts into the archive: exact duplicates (every
worker keeps the same copy, chosen from replicated fields) and harvested facts
that nobody recalled or saw in a snapshot for 30 days and that have not changed
for 14. Near-duplicates are reported, not merged. A user-saved fact is never
repaired away. The owner sees the result under Settings, Memory, Memory health
(`GET /api/v1/memory/health`), and gets one notification per stretch of
attention, at most once a day per worker. The row's hint says when the check
last ran (`checked_at`; "Not checked yet" when it has not), the opened list
ends with the full time, and while anything needs attention a warning with the
first check's name and reason sits under the collapsed row. The thresholds are
first estimates.

## Replication and concurrency

`app/network/memory_records.py` publishes the durable store through the
existing memory collection as one small record per fact
(`memory-fact:<device>:<owner-hash>:<fact-hash>`, live and archived facts) and
one barrier record per store (`memory-barrier:<device>:<owner-hash>`: its
tombstones and forget filter). The merge is entry-wise, so one fact's record
merges exactly like that fact inside a whole snapshot, and a change to one fact
sends only that fact's record. Records are keyed by the publishing worker, so
two workers' different views of one fact never overwrite each other. A fact a
worker stops holding has its record marked deleted, and receivers ignore
deleted fact records: forgetting travels only through the barrier. A receiver
merges one apply batch's records per store in one write. While another active
worker does not advertise `memory_fact_records` in its signed presence (or its
presence is unknown), each worker also keeps writing the older whole-store
record (`memory-v2:<device>:<owner-hash>`); once every other worker advertises
it, that record is marked deleted. A receiver merges every live whole-store
record, whoever published it, so mixed-version networks keep converging.

**Mixed networks and the export size.** A worker from before phase 3b refuses
one store's records when together they pass 2 MiB in a merge, and an unbounded
SQLite archive can grow past that. So a 3b worker advertises
`memory_sqlite_store` in its signed presence, and while any other active
worker does not (or its presence is unknown), its exports (the per-fact
records and the whole-store record alike) are trimmed to 1.5 MiB: live facts
and the newest 256 tombstones always, then archived facts, owner-kept ones
first and then by the later of their last change and retirement, so a fact
retired just now still travels. The deletion filter covers the tombstones
left off that list, so the shorter list resurrects nothing. Once every worker
advertises the capability, exports carry everything and no filter is built
(only one imported from an older store is passed on, unchanged). The trade-off: while an
older worker is on the network, the oldest archived facts of a very large store
reach no other worker until it updates (main did the same by dropping them
for good); nothing is deleted, and an older worker never refuses a whole
sender.

Received records are committed before they are written to the files, so each
worker re-applies every peer's live memory record once at network start (a
crash between the two) and again on the next publish pass after a write failed
with an I/O error; its own records are left out, since its files are their
source. The committed local file is the durable source for
retrying publication, so a crash between a save and a publish does not lose the
save. A local receipt does not claim that an offline worker has received it.
The review inbox of older builds (see Session reflection) travels as one record per store
(`memory-proposal:<device>:<owner-hash>`, kind `memory_proposal`, content
`{schema, owner, device, proposals, decisions}`) whenever `proposals.json`
changes. A receiver keeps each peer's lists in `proposals.remote.json`, which
is never read as facts, and copies the peer's decisions into its own
`proposals.json` for good. The inbox merges open proposals by id (their chats
are listed together, as information) and a decision made on any worker closes
the proposal everywhere; the earliest decision wins. A deleted record removes
that peer's open list, never a decision already copied. Older workers ignore these records: every earlier `_apply`
acts only on kinds `skill` and `prose_skill` and on ids starting with
`memory-fact:`, `memory-barrier:`, `memory-v2:` or the legacy `fact:`, and
skips any other record. So a proposal can never reach an older worker's facts.
User-level prose skill folders (`~/.fluid/skills/<name>/SKILL.md`) travel in
the same collection through `app/network/prose_skills.py`; they are
instructions, not memory, and docs/network/README.md describes their rules.

Snapshots carry ownership, origin IDs, revisions, causal clocks, expiry and
explicit deletion state. They include archived records. An entry's absence from
a hot list is never interpreted as deletion. All imports use the same capacity,
trust and owner checks as local writes. Equal or unequal-length concurrent edits
are detected by their causal clocks rather than timestamps. One version stands
on every worker, without asking the owner (`facts.standing_order`): what the
owner saved before what an agent did, then the newest. The other becomes an
archived record of its own with its undo history (`retired_reason` "newer
version"): Recall and the Memory page find it, it holds no key, and only a save
brings it back, with its scope and its when-line: a new edit of the memory that
stands, which keeps its ID and is archived in its turn, or a new memory when none
does. The record's words never change or go live, and only its ID reaches it: a key
does not, `replaces` skips it, and an agent cannot put its own words over the owner's.
Whatever is listed the owner can edit, also when its words or its key were forgotten
with another memory. Neither lists a past version that was brought back, whose words stand, or that
repeats another (`facts.listed_archive`). `family` links the versions of one memory, whether they were
edited apart or saved apart under one key: one of them stands, and forgetting it
forgets the others this worker holds. A version another worker had not synced
yet was not what the owner forgot: it stays archived and does not stand again.
A deletion is of an ID, so it takes every copy of that ID, and a past version's
ID names one edit: that edit does not stand again under the memory's own ID. A
value that lost its slot is forgotten and brought back the same way, as the edit it was.
What an archived or forgotten version was corrected from is not itself forgotten, but
it is known to be old (`versions` of the past version, `before` of a deletion record):
an early copy from an offline worker neither stands nor is archived for saying it.
Whatever its clock says, such a copy never replaces a current one.
`edits` names the edits behind a text, each by its wording, authority, revision
and writer (an older worker's, which names none, by when it was written). Workers
that wrote the same words apart each made an edit, and a joined copy keeps them
all (`twins`). Each edit that loses gets its own archived record: forgetting a
past version takes every one with its words this worker holds, and an edit it did
not know of stays, and so do the other words it once replaced. `edits` also decides whether one copy was edited
from the other, so a when-line or summary never moves to a text it was not written for, and unlike
`history` it is not trimmed for undo. What a worker that had not heard of it writes for an
archived version (its when-line, summary or triggers) lands on that record and on any later
version brought back from it (`brought_from`, also under another ID), not on other words
that stand, and nowhere once that version was forgotten. Words brought
back were not made from the ones they replaced, so nothing written for those reaches them
(`brought_as` is the edit that brought them back): they return as they were listed, plus what
that save changes. No merge puts an agent's when-line, summary or triggers over the owner's.
`always` is about the memory rather than
its wording, so the newest choice for an ID holds whichever edit wins. The
deletion record of a memory that stood names the edits it came from (`versions`),
so an archived copy of one on another worker goes too. An older worker's unanswered conflict (`conflicted`,
`alternatives`) keeps its flag, which nothing shows or hides by, until a merge
compares the versions it names; only then is the answer sent on.
While an older worker still merges, it can put the losing edit's `summary` on the
winning text; the text itself is right.
An older replica cannot overwrite a causally newer value.

A save under a key goes to the value that holds the key now, before any memory in the
same words. Before it is written, the result is compared with the store as it was: a save
after which any of the owner's words lost their key, in a memory it did not name by ID,
is refused, even where it only brought back the value that took it. So is one that puts the learner's words under a key whose value was replaced, or an agent's
own where the owner's words did the replacing.

Environment facts the harness used to harvest from tool output (whether pytest
is importable from the worker's Python and where, missing `node_modules`, the
browser host; no longer written, see Durable facts) describe one worker. They are stored per worker: each carries
the store ID of the worker that harvested it, a harvest matches only that
worker's own copy, and each worker's copy of a key is its own slot, so two
workers no longer rewrite one shared fact with their own paths. They replicate
like any fact but are shown in the snapshot, found by Recall, curated and
checked by the health check only on the worker they describe; elsewhere they
are hidden and not counted. That is simpler and safer than labelling them with
a worker name, which Fluid does not reliably know, and a path from another
machine is noise there. The first per-worker harvest of a key archives the
shared copy older versions kept under it. A fact the user saves is always
shared: a user-requested save of a harvested fact drops its worker binding,
and harvests never rewrite it; an agent confirming a harvest keeps it on its
worker.

A deletion is monotonic for the deleted ID. Each Forget writes a tombstone row,
kept and replicated for 365 days (for good when the fact was one that never
expires) with no count limit (phase 3b replaced the fixed-size Bloom filter).

A rule that was replaced comes back when the one that replaced it is deleted.
Deleting a learned rule therefore also takes the replaced ones that would say the
same again: those in the same words for the same models and place, whichever rule
they were merged into, and the copies the learner folded into the deleted one
(it marks each, `copy_of`, so it doesn't matter if the one that stayed was
reworded, widened or placed in a project since). The same words taught for other
models or another place are a rule of their own: no rule replaces itself,
whatever its words say ("pnpm replaces npm").

A store imported from an older version keeps its
filter read-only, so what it fenced stays fenced; it is never grown. On the
wire nothing changed: the barrier record still carries tombstones and a
`forgotten` filter. While an older worker (which keeps only its newest 256
tombstones) is on the network, that filter is built at publish time from the
imported filter and the tombstones beyond the 256 it lists, and stops taking
values at 10% of its bits set (then four hashes match a never-forgotten fact
about once in 10,000), so the older worker still never resurrects a forgotten
fact. A Bloom match is probabilistic, so it never deletes anything and never
becomes a tombstone: a tombstone replicates, and a false positive would then
delete a real fact, owner-kept ones included, on every worker. A receiver
applies only the filters of workers that do not advertise
`memory_sqlite_store` (a 3b worker's deletions all travel as rows). Such a
filter fences every arriving record for that owner, in this batch and in
later ones, whichever older or newer peer sent the record: whole-store
records are merged after every filter of the batch is collected, together
with each older peer's standing barrier. A fenced copy is kept out of that
merge, and the store notes its ID locally (`fenced`, never exported, kept for
365 days, at most 4,096) so a later copy without a filter in view stays out
too. A fact the receiver already holds is never removed by a filter match.
Storage errors while applying (a busy store, a full disk, a store that
failed to import) are retried on the next publish pass; only a malformed
record is refused for good. A restore gets a new ID.
Transport operation-log retention is owned by the network subsystem.

### Concurrency map

Several processes on one worker open the same store: the app server, a
standalone `fluid` run, the `fact_db` command line, and during an update two
app versions for a moment. SQLite's file locks order them; `.memory.lock` (a
cross-process file lock plus a thread lock, `codemode/transactions.py`)
serializes the read-modify-write transactions.

Each thread keeps one open connection per store (at most eight stores) and
reuses it: opening a connection and closing the last one (which checkpoints
the WAL) cost more per Recall than the whole old document rewrite. A cached
connection is never shared between threads or with a forked child, is
dropped after any SQLite error and when the database file is replaced
(compared by device and inode), and a nested use on the same thread opens a
private one. Autocommit mode means an idle connection holds no snapshot, so
every read sees the latest commit from any process. Every reader below that
says "lock-free" uses a read-only snapshot: it takes neither `.memory.lock`
nor a write transaction, never imports, and never writes (expiry is projected,
not recorded). Each process remembers that a store file is set up by its
device and inode, so a replaced file is set up again. The `downgrade` command
closes its connections before it moves the database aside (Windows cannot
rename an open file).

| Reader or writer | Process | Rule |
|---|---|---|
| Native Fluid agent: Remember, Forget, harvests, corrections | App server (or a standalone `fluid` process) | `.memory.lock`, then one `BEGIN IMMEDIATE` transaction that writes only the changed rows |
| Delegated Claude Code: memory tools through the bundled MCP bridge (`app/mcp/builtin_tools.py` → `app/core/fluid_memory.py`) | App server: the bridge is an in-process tool server | Same as the native agent |
| Recall (both legs) | App server or standalone `fluid` | Lock-free snapshot read, then a usage write: one short transaction (one row update per live fact plus a usage row; unknown or archived ids write nothing), waiting at most 1 second and dropped if the store stays busy. A concurrent structural write keeps the higher count (`MAX`) |
| Prompt index render, just-in-time candidates | App server or standalone `fluid` | Lock-free read (WAL snapshot); cached on the store stamp |
| Just-in-time delivery log | Wherever the agent loop runs | One transaction (the delivery rows plus `MAX()` on each fact's `last_delivered_at`), 1-second wait, dropped if busy; never fails a tool call |
| Settings > Memory API (`app/api/memories.py`) | App server | Reads lock-free; edits, deletes and scoping go through `FactStore` under `.memory.lock` |
| Replication export and import (`app/network/memory_records.py`) | App server (network task) | Export is a lock-free read; a received batch merges under `.memory.lock` in one transaction |
| Learner, reflection and proposal acceptance (`continual.py`, `reflection.py`) | App server background tasks | Reads lock-free; a write (accepted proposal, consolidation) is a structural write under `.memory.lock`. `proposals.json` keeps its own lock file |
| Maintenance (expiry, retirement, every five minutes) | App server | Structural write under `.memory.lock`; nothing is written when nothing changed |
| Memory health | App server | Lock-free reads; `memory_health.json` has its own atomic write |
| Code-mode kernel | Kernel subprocess | Does not open the store; memory tools run in the agent's process |
| `python -m fluid.codemode.fact_db` | Its own process | `status`/`export` only read (never import); `downgrade` needs the app stopped |
| First writing open (import) | Whichever process writes first | `.memory.lock`, the import in a private temporary file, then a rename to `memory.db` (see Migration); a failure removes only that temporary file |

## Forgetting and migration

Forgetting a fact requires an explicit request and current revision. It removes live,
archived and retained historical values, purges old inference evidence and legacy
synthesis previews, and writes and publishes a tombstone. Normal learning cannot
reintroduce a matching forgotten key/value without an explicit restore. It does
not erase source conversations, provider logs, backups or requests already sent
to a provider. Offline replicas apply the deletion when they synchronize. Full
personal-data erasure is a separate operation; this tool must not claim it.

Deleting a session is different: an explicitly saved fact has no cascading
lifetime dependency on its source session. Memory retains only a source-session
identifier, not a mandatory pointer that must be dereferenced to answer.

Migration imports the old archive into the atomic document, preserves coarse
provenance, and removes the legacy archive only after a successful commit.
Legacy inferred facts are not silently promoted into user-authorized protected
facts. Legacy network fact records are accepted on upgrade, but their ambiguous
absence/deletion does not override new-format explicit saves or forget barriers.
Since phase 3b a store can be taken back to an older build with the downgrade
command above; an older build reads the exported document like its own.

## Other systems

### Session recall (transcripts)

Past conversations, in Postgres (`fluid_session_nodes` + the SDK mirror),
served by `PgFluidStore`'s recall hooks. Tools: `SessionSearch` (keyword
search / recent listing, project-scoped by default) and `SessionView` (a
message window from one session). Native legs get fluid's builtins via
`ctx.extra`; the delegated leg gets the bridged MCP copies. This system
stores nothing the transcript does not already contain — it is retrieval,
not learning.

`SessionSearch` prefilters in `session_recall_text` (`app/db/session_recall.py`):
only the text recall scores, lowercased and cut into overlapping pieces of
about a kilobyte, kept current by triggers on the transcript tables. A message
longer than 200,000 characters is not cut up during its own write: it gets a
marker, search reads that row from its transcript table, and a background step
cuts it into pieces within about a minute. At most the first 5 million
characters of one message are indexed. An existing database installs the
triggers (one table at a time, waiting at most a quarter of a second for each)
and fills the table in short background batches after start-up, keeping the
older raw-JSON queries until that finishes. If the table or one of its
functions goes missing, the triggers skip it rather than fail the transcript
write, search falls back to the raw-JSON queries, and the next background pass
rebuilds and refills it.

Chats are ranked by the most query words found together in one passage of up to
1,000 characters, then by how close together those words are, then by how recent
the passage is. A paragraph about the question so beats a long tool output that
happens to contain the same words. In the default project scope, this project's
chats come first and those with no recorded project next. Everyday words ("the",
"why") and words without three letters or digits in a row count in a passage's
score but never choose a chat: a passage counts only when it holds another word.

Reading every piece that holds a common word would take most of a search's time,
so a search skips older pieces, but only those that provably cannot change the best
ten chats. It reads the newest 2 % of the table whole, scores the most promising
chats, and takes the tenth best as the one to beat. From its number of words follows
how many of the question's words an unread passage needs, whether it lies in one
piece or across two, and so which words, or pairs or triples of words, have to be
looked up. Each lookup can raise that bar for the next. Only chats whose text was
read, that the reader may see and that are in the asked project can set the bar.
Replies of a chat that runs on another worker are stored in fragments, so they are
joined in the database before the words are counted; a tool result, a new run or a
withdrawn attempt ends a reply. A word can choose such a chat only
when one fragment holds it whole, because the index knows only fragments: a reply in
which every word of the question is cut in two is not found.

Questions and texts are lowercased alike, one character for one, so two characters stay
as they were written: "İ" and the Kelvin sign. "İ" finds "İ", and "I" with a combining dot
finds that; neither finds the other, as with the two spellings of "é".

The proof needs SQL to find every word that Python counts. PostgreSQL lowercases the
stored text by its locale, and AI Shuffle creates its databases with the C locale, where
only A to Z change: "RÉSUMÉ" is stored as "rÉsumÉ". So each search asks the database what
it makes of the letters in the question and accepts any of those forms. In the C locale a
word without three plain letters or digits in a row (any Greek or Cyrillic word) cannot be
looked up in the index then: it only counts in the score, unless the question has no other
kind of word. In a database whose `lower()` can change the length of a text (ICU), nothing
is skipped.

A search stops after 20 seconds and returns what it has, and the tool's answer then
starts with a "partial" note: better matches may be missing. A question made only of
everyday or very short words searches the newest pieces only, and the answer says so.
Chats of other projects are not read in the default scope, so the answer says that they
may match, not how many do.

Deferred history indexing, which keeps GIN merging out of hand-off imports, is
experimental and off by default pending latency acceptance.
`python -m app.maintenance.history_indexing --apply` requests the online upgrade
on a disposable candidate; its worker-local migration stamp resumes interrupted
work after restart. No migration or deferral runs without that explicit opt-in.
The upgrade replaces transcript and recall GIN indexes with disjoint live/history
partial indexes. Existing rows remain live-indexed, adding the state columns is
metadata-only, and indexes are built and retired concurrently with a 250 ms
lock-acquisition limit that covers only the metadata lock: a build then waits for
overlapping writers and old snapshots as long as it needs. A build needs room for
its copy and that copy's WAL on the data and WAL volumes plus a 1 GiB reserve; when
short it logs why and retries. Before the migration completes, imports use the
original synchronous path.

Imported rows are written as `history_index_state = 2`, ordinary writes as 0.
Search prefilters use UNION ALL over those states so each arm can use its partial
GIN index, and imported text is searchable at once. Each history GIN has a
pending list of just under 2 GiB, the most Windows PostgreSQL allows, so an import
only appends to it and never pays for a merge. A list that does fill is merged
by the importer that filled it, with the background cleaner's memory and a
ten-minute limit instead of the ordinary thirty seconds. Live inserts and edits always enter state 0, so
they cannot inherit a history pending-list flush. Live GIN settings and the
global pending-list limit are unchanged.

A background `gin_clean_pending_list` then merges each history list, five seconds
after the last import has ended and only while no foreground turn is running or waiting to
start. A watcher cancels the statement within about a second of a turn appearing,
including one still held in the database-busy queue. A cancelled merge keeps the
pages it finished, the rest stays searchable in the list, and the next pass
retries; a restart merges whatever the previous process left. Autovacuum may also
clean these lists. Until a merge finishes, a search scans the list linearly.

State 1 is the queue left by builds that promoted imported rows one at a time.
Nothing writes it now. Remaining rows drain in batches of at most 32, located by
the queue index and visited in heap order, within 128 KB and 100 ms budgets that
span all tables in a call (one oversize row may progress). Those transactions are
short, paced with 100 ms pauses, and checked against foreground runs before every
row.

Measured on a disposable PostgreSQL 16 with the 24,333-row, 78 MB all-text bundle:
the import fell from 223 s to about 25 s and total WAL including the merge from
9.5 GB to 1.1 GB, on a shared host. An index build already in progress still
finishes before it yields.

Once the projection is ready, native transcript search in both session-list
APIs also prefilters through it, then checks the original visible text for
exact phrase/snippet semantics. Oversized rows waiting for promotion and rows
whose projection reaches the five-million-character cap remain search
candidates, including text past the cap. A small partial btree on existing
cap-reaching part numbers is built concurrently; no projection version bump,
rewrite or replay is needed. Native session-list search keeps its legacy path
until that index is valid, and only then may legacy GIN retirement begin.

The paginated session search (the owner's search box) uses the projection for the
Claude Code transcripts as well, and stops at a full page:

- Titles are searched first. Messages are searched only when titles do not fill the page.
- The trigram index lists the messages with a piece that can hold the whole query, up to
  20,000 per source; the word indexes list the full-text matches. The candidates of each
  chat, newest chat first, are then tested on their original text.
- When a source has more candidates than that, or when no index can look the query up
  (fewer than three plain letters or digits in a row), its messages are tested chat by
  chat instead. So they are for all sources when the full-text matches already show that
  the newest 150 chats fill the page. These limits decide the time, never the answer.
- Chats tested one by one are taken in batches, newest first, until the page is full. A
  batch has at most 400 chats, and fewer when the last one took a second or more, so no
  statement comes near the 30 seconds one may take. A word that few or no chats hold can
  still take long in all, because every chat is read.
- All statements of a request read one snapshot (`REPEATABLE READ, READ ONLY`), so chats
  that change meanwhile are neither returned twice nor missed. It blocks no writer. Like
  one long query, it does hold back vacuum and concurrent index builds until it ends.
- `_search_piece_patterns` states how a piece differs from the text a person sees: other
  separators between text blocks, no empty blocks, and the harness notes still in place.
  Markers and rows cut off at the cap are always candidates.
- A prompt with a numeric `submitted_prompt` past its first text block is searched as its
  blocks joined with nothing between them, which no pattern on the projection can follow.
  For searches of several words, `_search_joined_prompts` looks for such prompts, in the
  same kind of batches, and gives them the older test: the first word in a piece. The full
  scan wants 101 characters of that word in the piece and this search 80, so a joined prompt
  with a longer first word may be found only here.
- Two small indexes keep a search from reading whole tables. `app/db/search_index.py` builds
  them online after startup and repairs an interrupted build; search gives the same answer
  without them, only slower.
  - `idx_fluid_nodes_joined_prompts` holds the prompts of the previous point, of which there
    are next to none. Without it every search of several words reads all messages of all
    searchable chats. PostgreSQL uses it only while the query has exactly its condition,
    `search_index.JOINED_PROMPT`. Its build waits while `fluid_session_nodes__rebuild` exists.
  - `idx_session_recall_text_session` finds the pieces of given chats. With it the
    pieces of the newest chats are listed first, instead of those of all chats. Each such
    list looks the phrase up in the whole trigram index, so a pass makes four at
    most: the newest chats, up to two that should fill the page going by the hits so far,
    and all the rest. A phrase whose words are rare gets one list of all chats at once.
    The batches share these lists. Joined prompts that are found start a second pass. It
    uses the lists of the first and makes others only where its hits move their ends.
    PostgreSQL combines it with a trigram index; it never does so with the table's other
    indexes, because they share the condition `source = 'n'` with the trigram index.
    For the same reason Claude Code entries cannot be looked up by word for a few chats.
    They, and the rows held only in part, are listed once per search for all its batches.

  What stays expensive is a phrase of common words that few chats hold: a trigram index
  knows that the words are in a piece, not that they are next to each other, so every piece
  that has them all is read.
- An imported native message counts as soon as it is promoted itself, even while its pieces
  still wait. The full scan misses it until the piece with the first word is promoted.
- An unfinished projection, or a database whose `lower()` changes the length of a text
  (ICU), gets the full scan. `tests/db/test_chat_search_oracle_postgres.py` compares the
  two on random histories. Change the projection's text only together with that test.

A client that closes its request, as the search box does with each letter typed, also
ends the query in PostgreSQL, or the search before its next batch.

The background recall task retires the six legacy raw-JSON and stored-
`recall_text` trigram GINs (including history `_h0`/`_h2` variants) with
`DROP INDEX CONCURRENTLY`, autocommit and a shared history-migration advisory
lock. Online maintenance also non-blockingly takes startup's existing schema
advisory lock; projection object/trigger repair and explicit offline DDL use
that same key. This prevents a queued non-concurrent DDL request from making
ordinary writes queue behind a waiting concurrent drop. Startup takes the key
with try-locks, rolling back before each 0.25–2 second backoff: it never holds a
waiting snapshot that a concurrent build needs to drain. Server startup and
the owner-password/pairing CLIs can overlap a serving process. After ten seconds,
startup cancels only the tagged online-maintenance backend currently holding
that exact schema key in this database. Cancelled builds/drops retry later;
unrelated backends and another startup's schema work are never cancelled.
Online maintenance closes its backend before returning the pool slot, so even
an already-selected, delayed cancellation cannot hit a subsequent request.
The two-second pass budget is checked between statements; drops may run for
up to three minutes.
After the last index, the pass drops the generated `recall_text` columns too, one
short lock per table (see [database retention](internal/database-retention.md#dropping-the-second-copy-of-every-message)).
The one-time concurrent cap-row index build has no statement timeout, so slow
workers can finish its heap scans instead of restarting them every pass. Lock
timeout is disabled for concurrent DDL so waits for existing writers can
finish even on a busy worker; ordinary writes and searches continue. Failed
drops retry on a later pass; sessions keep writing throughout. Generated columns are
left in place to avoid an ACCESS EXCLUSIVE table lock. Bootstrap and startup
migrations never rebuild the raw indexes; unready projections or unavailable
`pg_trgm` retain correct, potentially unindexed legacy search. The old explicit
offline cache command is a no-op once the projection is ready.

The table takes roughly the size of the searchable text once more, plus its
trigram index; text from mirrored sessions (event rows) is kept twice, as
pieces and as the original text the search folds. An app version from before
the table ignores it, but its triggers keep maintaining it; remove it there
with `python -m app.maintenance.session_recall_projection --remove`.

### Claude Code CLI memory

The delegated leg runs the claude CLI, which has its own native memory:
CLAUDE.md and AGENTS.md instruction files, and auto-memory (`MEMORY.md` under
`~/.claude/projects/<slug>/memory/`). The app spawns the CLI with
`CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` (`DELEGATED_CLI_ENV_DEFAULTS` in
`app/core/environment.py`), so by default the CLI neither loads nor writes
auto-memory on top of the app's `# Memory` snapshot. CLAUDE.md and AGENTS.md
still load. The default is added only when neither the agent profile, the
provider nor the worker's own environment sets the variable, so an owner can
turn auto-memory back on (for example with `CLAUDE_CODE_DISABLE_AUTO_MEMORY=0`).
The app does not read, write or sync the CLI's files, and existing
auto-memory files stay on disk untouched. A fact Remembered through the MCP
bridge is app memory; if auto-memory is turned back on, what the CLI saves
itself stays CLI memory.

### `agent_memory_files` (legacy mirror)

`app/core/memory_sync.py` mirrors per-project `*.md` memory dirs across
installs sharing a git remote, keyed by `link_group_id`. No longer active in current prompts: no prompt section points at those dirs and no tool writes them — the
sync now serves only pre-existing content and the explicit per-project
import (`app/core/memory_import_service.py`).


## Verification boundaries

Deterministic tests cover producing paths, parallel saves, inference budgets,
source-project grouping, corrections, expiry, protected retention, archive
migration, stale replica replay, causal conflicts and owner isolation. App tests
exercise the native/delegated bridge and a two-worker network. The research
probe's simulated network DB is not a transport test. Live UI/provider checks and
remaining gaps are recorded in the PR, not inferred from a passing unit count.

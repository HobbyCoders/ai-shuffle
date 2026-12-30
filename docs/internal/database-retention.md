# Database retention without deleting chats

No chat age limit or size cap is imposed. A database containing every chat will
still grow with new conversation content. The goal is to stop retaining
reconstructible streaming fragments and obsolete transport copies indefinitely,
not to pretend that keeping unlimited history uses constant space.

## Online maintenance

`app/db/fluid_events.py` keeps the existing seven-day **session idle** rule and
class allowlist (`ToolArgsDelta`, `TextDelta`, `ThinkingDelta`, `ProviderAlive`).
It dates sessions first, then walks at most 5,000 existing primary-key entries
per transaction, including nonmatching entries. Each delete has that same bounded
sequence range and rechecks idleness. No new index or startup migration is needed.
If a range's delete fails after its selection completed (a held row lock or a
spent statement budget), that range is rolled back and skipped, and the same
session continues after it; each pass restarts every session from its beginning,
so skipped rows are retried next pass without a stored cursor. A failed selection,
or three failed ranges in a row, stops that session for the pass, which bounds a
fully blocked session to about three statement timeouts. Any session with a
failed range is logged, other sessions continue, and maintenance receives an
explicit error with the committed row count; the next pass retries it. A supplied
cursor retains the caller's transaction and error/rollback ownership. Stop requests
are checked between ranges. All other event classes remain.

A Fluid session with no `sessions` row is dated by the `ts` of its newest event
and follows the same rule, rechecked by "no newer event" in each delete. One whose
newest 50 events carry no `ts`, or whose history a hand-off is still staging, is
left alone.

The same walk also compacts the `context_usage` snapshot of those idle
sessions' `Usage` rows to the usage-bar form, exactly
`compact_context_usage(snapshot)` from `app/core/transcript_replay.py` (the form
the app log's `turn.usage` already stores): the totals, `model`, `measured`,
`isAutoCompactEnabled` and the category rows' `name`/`tokens`/`color`/`isDeferred`.
The breakdown detail (`gridRows`, `mcpTools`, `skills`, `messageBreakdown`,
`systemTools`, ...) that made up most of each row is dropped. Token counters,
`raw`, ids, `ts`, `seq` and every other key are kept byte-for-byte, so the
accounting backfill is unaffected; no `Usage` row is deleted. One `UPDATE` per
range runs in the range's transaction after its delete, with the same idle
recheck, so a failed range rolls back whole and is retried next pass. It matches
only snapshots that compaction would change (an object with a key outside the
compact keys, or a category object with a key outside the category keys);
compacted, null or missing snapshots are never rewritten again. Readers of an
idle session's old `Usage` rows need only `model` (native resume) and the
counters/`raw`; the context panel builds its breakdown live, and a resumed
session's subscriber starts at the log head instead of replaying old rows.
Maintenance reports the rewritten row count as `compacted_fluid_usage_snapshots`
beside `cleaned_fluid_delta_events`. The dropped detail is not recoverable from
the database afterwards; restore an offline backup if it is ever needed.

Normal maintenance uses plain `VACUUM (SKIP_LOCKED, TRUNCATE FALSE, PARALLEL 0)`;
non-streaming passes also request `ANALYZE`. The legacy `skip_vacuum=True`
streaming hint now selects the lighter mode instead of disabling reclamation.
Disabling tail truncation avoids its exclusive table lock. This is never
`VACUUM FULL`: ordinary reads/writes can continue, busy relation locks are skipped,
and reclaimed pages are reusable **inside the existing files**. Autovacuum still
matters, and these options do not promise zero I/O or zero index-lock contention.
Session SQL budgets and pooled autocommit state are restored on success/failure.

## Packed events

What pruning keeps is still most of the table: on a busy worker, about 80% of its
bytes belonged to chats idle for more than seven days. After pruning and Usage
compaction, the same walk therefore packs an idle chat's remaining rows into
compressed blocks. No event is dropped or changed.

**Storage.** `fluid_session_event_blocks` holds one block per row: `session_id`,
`first_seq`, `last_seq`, `row_count`, the event `classes` in it (so a filtered
read skips blocks without opening them), `codec`, `checksum` and `data`. A block
is about 1 MiB of the exact `event::text` of its rows with their `seq`, compressed
with the standard library's `lzma`. The column is `STORAGE EXTERNAL`, so
PostgreSQL does not try to compress it again. A remainder under 64 KiB stays as
rows.

**One owner.** `app/db/fluid_event_store.py` has every statement on both tables,
and `tests/db/test_fluid_event_store_guard.py` fails when other code names one in
SQL. A reader that saw only the rows would look like lost chat history. Each read
is a single statement over both tables, so it cannot fall between the two halves
of a packing step. Reading never unpacks into the table: a resumed chat adds rows
after its blocks, and the next `seq` counts the blocks. A block that fails its
checksum (it covers the range, the count and the classes too) raises
`DamagedBlockError`, and no caller may then answer from another copy of the
transcript: export, `/live`, fork and the history backfill report the error, and
the full data export lists the chat as a problem without files for it. The block
format, the paced steps, the gate and the disk check are in `app/db/event_blocks.py`,
which knows nothing about this table.

**One step** reads the rows of one block in a short transaction, bounded by bytes
(at most one row goes over). It then compresses them, decodes the block again and
compares, holding no database connection. A second transaction takes the chat's
lock, checks again that the chat is idle, deletes the rows, compares what was
deleted with the block, and stores it. A mismatch rolls back and logs an error;
the rows stay as they were. A step is skipped when the chat has an active run or
a waiting turn, or when a writer holds its `fluid_sessions` row. A chat that wakes
up between the last check and the commit loses nothing: its new events follow the
block.
After each step the packer rests as long as the step took, and one pass packs for
at most 30 minutes. A process killed between steps leaves a chat that is partly
packed and reads the same.

**Other operations.** A hand-off sends plain rows, so the receiver may run any
version. A fork copies the events as rows. A rewind moves the chat's head and
leaves its log alone, as before. Deleting a chat deletes its blocks.
Packing, unpacking, scrubbing and deleting take the same advisory lock per chat
(`fluid_event_store.lock`), so a delete cannot miss rows an unpack puts back.
`fluid_event_store.rewrite` applies a scrub function to rows and blocks, writing
an affected block again; nothing in the app calls it by itself.

**When it starts.** An update whose first start fails starts the previous version
again over the same database, and a version from before this feature cannot read
blocks. Packing therefore waits until versions that can have run for 24 hours on
this worker. Only running time counts. It is recorded every ten minutes in the
`system_settings` row `migration:fluid_event_blocks`, which never syncs to other
workers, so a worker that is on for a few hours a day gets there too. More than
20 minutes between two records counts for nothing: the machine slept. Until then
maintenance reports `packed_fluid_events: waiting (N of 24 healthy hours)`; after
that, the sessions, blocks and rows packed in the pass, their bytes before and
after, and the sessions that failed. `app/db/compatibility.json` is at level 2, so
an update from an older version takes a copy of the database first.

**Going back to an older version on purpose.** First run, with the installed
worker's interpreter:

```
python -m app.maintenance.fluid_event_blocks --unpack
```

It checks the free disk space, turns packing off on this worker and restores every
row. It can run while the worker runs, and can be run again if interrupted.
`--allow-packing` turns packing on again, after another 24 healthy hours counted
from that moment.

**Space.** Packing frees pages inside the files of `fluid_session_events`, which
PostgreSQL reuses. The files themselves shrink only when the table is rebuilt.

**Measured** on a disposable PostgreSQL 16 with synthetic chats whose tool calls
and results are excerpts of this repository's source: 219,518 events in 81 chats.
Table sizes include indexes and are after a rebuild.

| Measurement | Rows | Packed |
| --- | --- | --- |
| Both tables | 165.0 MB | 34.9 MB (4.7 times smaller) |
| Full replay of a 48,715-event, 40 MB chat | 2,016 ms | 2,394 ms |
| Its tool calls and results | 495 ms | 542 ms |
| Its steering messages | 289 ms | 463 ms |
| Its host-started turns | 49 ms | 247 ms |
| Its checkpoints | 45 ms | 0.4 ms |
| Whether it was ever compacted | 31 ms | 0.4 ms |
| Its last `seq` | 0.4 ms | 0.6 ms |

Packing took 64 s without rests and 154 s with them; the process grew by about
50 MB. Restoring all rows took 13 to 23 s. The machine was busy with other work,
and commits waited for its disk.

## Packed display events

`session_events`, the display log every reader of a chat uses, can be stored the
same way. **Nothing in the app packs it yet**: the readers, the writers and the
pack and unpack functions are in place first, so that every version that can meet
a packed chat understands one.

**Storage.** `session_event_blocks` holds, per block: the chat, the first and last
`seq`, the event types in it, the rows (`lzma`, every column), a sorted 8-byte hash
of each event id, where the messages that search shows end, and each event's sync
version. A
version is the origin device and clock of the event's `sync_records` row; "never
published" is stored as such. The content hash is kept only where it differs from
the one the event itself gives. The rows and everything read beside them are under
one checksum and the versions under another.

**A damaged block** raises `DamagedBlockError`. A reader of one chat passes it on or
says that the chat cannot be read (a worker's report does), so damage never looks
like an empty log. Work on many chats (search, spending, sidebar states, watches,
publishing and sending transcripts) leaves that chat out, logs it once per process
(`leave_out`) and goes on. Deleting and clearing work whatever a block is like. A
clear whose versions are lost retracts every event of the block, and with the
events lost too every `seq` between the chat's ends.

A worker never records a change as received that it did not store. When an
operation or a transcript reply for a mirrored chat meets a damaged block, the
transaction that moves the watermark, or takes the chat off the first copy's list,
also puts the chat on `network_transcript_repairs`. The owner's whole log then
replaces the mirrored one, damaged blocks included
(`transcripts.install_owner_log`), with a backoff per chat of 1 minute to 1 hour
for as long as the owner cannot be reached. Until then this worker sends that chat
to nobody. A chat that runs on this worker has no better copy elsewhere, so it is
never on the list; a change to it that cannot be stored becomes a conflict. A
whole state copy in format 1 fails instead, on either side, and adopts nothing.

Clearing such a chat takes it off the list: the owner's log would bring the
conversation back.

Known limit: while the *owner's* copy of a chat is damaged, a worker taking its
first copy keeps that chat on the copy's list. Other chats still arrive and sync,
but until the list is empty that worker serves no copies and runs no queued
reinstall, as with a source that cannot be reached.

**Event ids** are unique among the rows and within one chat's blocks, not across the
blocks of all chats. Every id the app makes comes from the chat, or from a record
that belongs to one chat, so only a malformed copy can repeat one in a second chat.
Both chats then keep their event. Unpacking the block that holds the older one fails
with `EventIdTaken`, which names both chats, until one of them is deleted;
`unpack_all` goes on with the other blocks.

**One owner.** `app/db/session_event_store.py` reads and writes the blocks and
merges them with the rows. `tests/db/test_session_event_store_guard.py` lists every
other file with SQL on the table, SQL with the table name in a variable included,
and why each stays right for a packed chat. Reading never unpacks.

**What always stays a row**: a chat's first event, its first event that counts as
history, and its last event. Queue cancellations and artifact references do not
count (`NOT_HISTORY`, the same list that decides whether a log still takes a
backfill). The log's epoch, that decision and `MAX(seq)` are therefore right
without opening a block, and the counter is never below a packed `seq`.

**One step** compresses and verifies with no connection held. Then, under the
chat's counter row (C in `app/db/session_locks.py`), one transaction checks that
the chat is still idle, deletes the rows, compares them with the block, stores it
and deletes the live `sync_records` rows. Tombstones stay, and a `sync_records` row
always overrides the version in a block. A chat is skipped while it has a pending
backfill or repair or an active run, or while it is not known which worker owns it. A
`sync_ops` row holds its range back only while the event it carries still exists.

**Rewriting an old event** (redaction, repair, search promotion, fitting a merged
delta run, a hand-off import) first calls `make_writable`, which puts the whole
blocks concerned back as rows with their versions. A trigger on `session_events`
refuses any other write into a packed range, with an SQLSTATE of its own (`SE001`).
Only a block whose range is damaged can make it refuse a change from another
worker, so receiving treats that like any other damaged block. Deleting a whole
chat with blocks passes the trigger.

**Sync.** `app.db.network` (`get_record`, `records_for_ids`) answers for the version
of any event, packed or not. Peers get ordinary events and never a block, so they
may run any version. Leaving a network locks the blocks table before it clears the
versions in both places, so no packing or unpacking can carry one across.

**Search.** The text in `session_recall_text` stays when its row is packed, and a
rebuild of that table reads the blocks. A batch that a packing step overtook is done
again.

Measured on PostgreSQL 16 with synthetic chats (65,468 published events, tool
output and text cut from this repository's files, sizes after `VACUUM FULL`):

| | Rows | Packed |
| --- | ---: | ---: |
| `session_events`, `sync_records` and blocks, with indexes | 62.5 MB | 10.3 MB |
| Read all of a 5,026-event chat, 500 at a time | 237 ms | 333 ms |
| Read all of a 60,030-event chat, 500 at a time | 3.1 s | 3.4 s |
| `GET /sessions/{id}` transcript of a mirrored chat: 812 events | 23 ms | 42 ms |
| the same, 5,012 events | 63 ms | 207 ms |
| the same, 60,004 events | 0.45 s | 2.1 s |
| 500 versions with content hashes | 8 ms | 40 ms |
| 500 versions without | 6 ms | 5 ms |
| A backfill reply (2 MB) for a peer | 253 ms | 242 ms |
| A whole state copy, format 1 | 5.8 s | 23.8 s |

Packing the 60,030-event chat took 43 s with the pauses between blocks, and
unpacking it 8.5 s. The machine was busy with other tests, so differences under
about 30% mean nothing. The transcript route is slower for a packed mirrored chat
because its SQL window declines one and the whole log is folded, as for a chat
with a rewind. A state copy page decodes the versions of the whole chat, so its
extra cost grows with the length of the longest chats.

The guard trigger adds 0.02 ms to an append of one event and about 0.006 ms per
event to a larger one, with or without blocks in the chat.

An install without a single block pays about 0.1 ms per read, and per append with
ids of its own, for one look into the empty blocks table. Against the version before
packed display events (median of eight alternating runs) an append of 200 events
took 3.5% longer and opening a 5,000-event chat 4 to 5%, 2 ms.

## Measured reproduction

Disposable PostgreSQL 16, 16,000,000 event rows, 100 sessions (90 recently active,
10 idle), 70% argument deltas and 30% required results, 120-character payloads:

| Measurement | Before | After |
| --- | --- | --- |
| Pruning | Old first 5,000-row delete: 12.55 s, 14,407,142 input rows examined | Entire 1,120,000 eligible deltas: 8.89 s |
| Required `ToolResult` rows | 4,800,000 | 4,800,000 |
| Total surviving rows | 16,000,000 | 14,880,000 |
| Relation bytes, including indexes | 3,954,802,688 before plain vacuum | 3,954,892,800 after plain vacuum (not a shrink) |
| Exact heap free space after plain vacuum (`pgstattuple`) | 278,840,900; dead tuple bytes 0 | After FULL: 42,290,956; dead tuple bytes 0 |
| Offline FULL | 3,954,892,800 bytes | 3,677,200,384 bytes, 16.84 s, saving 277,692,416 bytes |

These timings are not a production forecast: the disposable cluster has fsync off,
small synthetic rows, no competing traffic and different TOAST/index proportions.
The first attempt to FULL with an ordinary 30-second SQL deadline was cancelled;
the successful offline run explicitly removed that deadline. Startup never does so
for compaction. The cancellation did not lose any rows.

A private running devloop also produced two turns through the browser using its
scripted provider and the real engine/recorder. After aging only that disposable
session, pruning removed 32 transient events. Hashes of all 11 required Fluid
events, four canonical nodes and 14 app events stayed identical. Reloading the
chat still displayed the reply, and a third turn completed after pruning. This
is not a real-provider, multi-worker or fork/rewind/search parity test; those unchanged readers were inspected, not all
exercised. No live database rows were changed.

## What is genuinely duplicated, and what is not

Content-free, read-only field samples on 2026-11-09 (decimal GB; block samples are
not exact counts or reclaim forecasts):

- `sync_ops`: 19.63 GB; 0.1% transcript sample: 3,688 envelopes / 8,728,084 bytes.
  Every sampled envelope had a version record, 3,586 had the exact event, 102
  lacked it, and 66 missing-event envelopes were over 30 days old. This is real
  transport duplication, but not every missing materialization is safe to delete.
- `fluid_session_events`: 14.05 GB, about 16 million rows. In a 0.5% sample,
  54,881 `ToolArgsDelta` rows averaged 304 bytes; 6,917 `TextDelta` rows 216 bytes;
  2,352 `Usage` rows 3,451 bytes; 3,429 `ToolResult` rows 6,365 bytes.
- `fluid_session_nodes`: 8.88 GB. Nodes are model-context/resume/rewind authority,
  not an interchangeable copy of the app event log. Code-mode tool calls/results
  can exist only in the Fluid log and must stay there.
- `session_events`: 7.70 GB. In a 1% sample, 5,769 `turn.usage` rows averaged
  2,823 bytes, 19,085 input-delta rows 146 bytes, and 10,675 progress rows 788 bytes.
  App events drive chat rendering, fork grouping and worker transcript backfill.
- Usage is mostly context snapshots, not just token counters. Fluid snapshots
  averaged 14,860 decoded JSONB bytes in the sample, versus 1,137 for `raw`.
  A separate capped historical app-usage sample found 84 of 150 rows carried an
  **exactly identical** snapshot at both `context_usage` and
  `usage.context_usage`. That capped sample averaged 7,443 stored bytes / 45,925
  JSON-text bytes and is not representative of all usage rows. Recent sampled
  rows already lack the nested copy: existing recorder slimming is working.

`Usage` also backs accounting recovery. Dropping it, nodes, or all app events
because another table has similar text would remove distinct functionality.
`subagent.progress` still has chat/tool-step reducers: old rows are not all
replaceable status snapshots. Input deltas are redundant only with a matching
later final `tool.use`; interrupted arguments must remain. App retention currently
merges only consecutive assistant text/thinking runs, not tool input or progress.
Canonical replay already suppresses superseded tool inputs and coalesces text
progress, but doing the same on disk requires sync/cursor/rollback handling.

Follow-ups with measurements and parity requirements:
[#1327](https://github.com/HobbyCoders/ai-shuffle/issues/1327) (usage/input/progress)
and [#1328](https://github.com/HobbyCoders/ai-shuffle/issues/1328) (proven compacted
sync fragments). The idle Fluid `Usage` snapshot compaction described under
"Online maintenance" is the first #1327 step: it touches only the worker-local
`fluid_session_events` table, never an app usage payload, sync version/hash, or
visible chat row.
Existing delta pruning is unchanged in scope; restore an offline backup to recover
transient fragments if operational rollback requires those too.

## Is the sync log bounded?

The normal row path is bounded by #1277's peer/frontier policy, **not** by settled
or archived state. A settled event still ages out of `sync_ops` if its canonical
row/version exists and all other pins permit it. Every signed stream keeps its
head. Recent peers inside the default 30-day contact grace can pin at zero when
no authenticated frontier is held. The short one-hour floor also requires every
active worker member's acknowledgement; unacknowledged operations keep the legacy
30-day age even for a peer past contact grace. Older peers recover through the
existing state-copy and transcript-backfill paths. No wire/schema change here.

The field sample had one peer inside the contact grace and another outside it.
It cannot prove a time-series plateau or reveal process-local authenticated
frontiers. Existing missing-event envelopes are a known exception: exact-row
retention cannot remove them, even after 30 days. The 66 sampled older examples
suggest roughly 66,000 such rows but do not prove why each row is missing.
Do not describe the entire table as steady until #1328 is solved and successive
maintenance counts/bytes are measured. See [sync-log-retention.md](sync-log-retention.md).

## One-time physical shrink: operator-controlled, app stopped

**Design/runbook, not an automatic startup action. Owner approval is required
before any real database is compacted. No live database was compacted for this
change.** PostgreSQL's file rewrite is transactional per relation and keeps all
logical rows, but takes `ACCESS EXCLUSIVE`, temporarily needs a second relation
copy and can generate substantial WAL. Cancelling it rolls that relation back;
earlier completed relations stay compacted.

1. Deploy the retention repair and let normal maintenance run. Record row counts,
   database/table/index/TOAST sizes and exact candidate bytes before scheduling
   downtime. Do not change retention ages or membership to manufacture savings.
2. Stop the app **and its restart/readiness supervisor** cleanly; disable automatic
   restart for the maintenance window. Never issue FULL through the serving pool,
   an app startup hook or a readiness-limited startup migration.
3. Use the installed runtime's database-only maintenance lifecycle (the same
   `Database` owner used by offline `dump`/`restore`) under the correct OS identity
   and PostgreSQL major version. It must acquire `postgres/lifecycle.lock`
   nonblocking and refuse an existing server. Open only the retained cluster
   (`purpose='dump'` refuses to initialize a missing one), never another data root.
   The app must not start. Use its private admin socket; never print descriptors,
   put passwords on a command line, or copy an environment file.
4. Before changing anything, create a new custom-format logical archive with the
   existing offline `dump --file <new-backup-file>` path. It refuses overwrites and
   uses private permissions. Verify `pg_restore --list`, and rehearse restoration
   into a separate empty disposable cluster, including row counts and a chat,
   tool result, fork/resume/search and worker-history read. Also retain a clean
   cold filesystem backup of the complete original data root for exact rollback.
   Abort on timeout or insufficient backup space; the source is unchanged.
5. Inspect `pg_stat_activity` and refuse every other client, prepared transaction
   or replication slot that could pin cleanup. Isolate app access for the whole
   rewrite (private socket / stopped restart supervisor). A database-only executor
   should temporarily refuse new app connections, then restore that setting even
   on failure; never kill sessions to force admission.
6. For actual free/dead bytes, use `pgstattuple` on the offline cluster's heaps,
   TOAST relations and indexes (install the extension **only in this approved
   offline window**, if needed). `n_dead_tup` is an estimate of dead tuples, not
   free bytes; after VACUUM it can be zero while gigabytes remain reusable. The
   live read-only audit could not get an exact dead-space number because neither
   `pgstattuple` nor free-space inspection was installed. Do not call the gap
   between sampled payload sizes and relation size exact bloat.
7. Confirm filesystem free space **after backup** is at least the largest chosen
   total relation size plus 20%/1 GB headroom, plus separately budgeted WAL and
   concurrent filesystem needs. On the measured database, `sync_ops` alone was
   19.63 GB: reserve at least about 24 GB for that rewrite, excluding backup/WAL.
   Sequential table rewrites reuse headroom; do not compact all tables in one
   giant transaction. Fail closed if the volume, backup or WAL budget is unknown.
8. From an autocommit admin connection, set `lock_timeout='5s'` and an explicit
   offline-only statement deadline sized to the approved maintenance window
   (or zero under a separately bounded operator process). Run **one** at a time:

   ```sql
   VACUUM (FULL, ANALYZE) sync_ops;
   VACUUM (FULL, ANALYZE) fluid_session_events;
   VACUUM (FULL, ANALYZE) session_events;
   ```

   Choose only tables justified by the exact measurements. FULL rebuilds their
   indexes too; do not add a redundant REINDEX. Never rewrite required nodes just
   because their files are large. No retention deletes are part of these SQLs.
9. Record each table's before/after bytes, elapsed time and unchanged logical row
   counts. Recheck final free space, restore connection admission, stop PostgreSQL
   cleanly through its owner, release the lifecycle lock, then restart normally.
   Check readiness, old chat/tool detail, Stats, fork/rewind/resume/search and peer
   handoff. Keep the backups until those checks and subsequent maintenance pass.
   If interrupted, inspect which table completed and resume only the remaining
   work. If forced termination left connection admission disabled, restore it
   from the private admin maintenance connection before restarting the app.

**Time/savings budget:** the synthetic 3.95 GB relation rewrote in 16.84 seconds
and saved 264.83 MiB after pruning 7% of all rows. This validates the distinction
between reusable free pages and returned file space; it is not the field savings
percentage. The field `sync_ops` envelope sample extrapolates to about 8.73 GB
inside 19.63 GB total files, but headers/indexes/TOAST, sampling variance and live
updates make the difference only a planning clue, not a promised 10.9 GB saving.
Plan an initial **30–60 minute app outage**, plus backup/restore rehearsal outside
that outage where possible, and allow a longer window on slow disks. Use measured
clone throughput and exact free-space scans to approve the final duration and
savings. Disk space is returned only after each successful rewrite; any final
production estimate remains pending those measurements.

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

Normal maintenance uses plain `VACUUM (SKIP_LOCKED, TRUNCATE FALSE, PARALLEL 0)`, one
table after the other, small ones first; a separate `ANALYZE` runs before it. Only when
that failed, as it does for all tables when one stays locked, do non-streaming passes also
request `ANALYZE` here. The legacy `skip_vacuum=True`
streaming hint now selects the lighter mode instead of disabling reclamation.
Disabling tail truncation avoids its exclusive table lock. This is never
`VACUUM FULL`: ordinary reads/writes can continue, busy relation locks are skipped,
and reclaimed pages are reusable **inside the existing files**. Autovacuum still
matters, and these options do not promise zero I/O or zero index-lock contention.
Session SQL budgets and pooled autocommit state are restored on success/failure.
Both rest between their reads (`vacuum_cost_delay`, `app/db/sql_timeouts.py`), so that
they do not fill the file cache faster than it is given back. `VACUUM` reads 70-120 MB/s then, and
changes at most 16 MB/s. They ask the system to start writing what
they wrote soon, every 256 kB (`backend_flush_after`, where the system can do that), as the cache
can let go of a page only when it is on the disk; so do retention and packing. Autovacuum runs in
processes of its own, which take their settings from the database: the app stores this one there at
start (`ALTER DATABASE ... SET`), and opens its own connections with 0. That is a request:
some pages are written later all the same. Each table has an hour at most, so one with a lot to clean, as after the
first packing passes, does not keep the others from their turn. That is a limit and no promise: a
table that needs longer is stopped there, and the next pass tries again. Meanwhile an index
build on that table waits for a later pass, and the table rebuild for the end; reads and writes
go on. When the app stops, no further table is begun; the statement in progress ends when the
connections are closed.
When enough of a table is free space, the same maintenance pass then gives it back
to the disk; see [Giving free space back to the disk](#giving-free-space-back-to-the-disk).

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
after, and the sessions that failed. Level 2 of `app/db/compatibility.json` is this
change, so an update from an older version takes a copy of the database first.

**Going back to an older version on purpose.** First run, with the installed
worker's interpreter:

```
python -m app.maintenance.fluid_event_blocks --unpack
```

It checks the free disk space, turns packing off on this worker and restores every
row, of this log and of the [display log](#packed-display-events). It can run while
the worker runs, and can be run again if interrupted.
`--allow-packing` turns packing on again, after another 24 healthy hours counted
from that moment.

**Space.** Packing frees pages inside the files of `fluid_session_events`, which
PostgreSQL reuses. The files themselves shrink when the table is
[rebuilt](#giving-free-space-back-to-the-disk), later in the same maintenance pass or
in a following one. Packing and rebuilding can run at the same time.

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

`session_events`, the display log every reader of a chat uses, is stored the same
way once a chat has been idle for more than seven days.

**The pass.** `app/db/session_event_packing.py` runs in every database maintenance,
after the merging of streamed text and before `VACUUM` and the table rebuild. It
goes round the idle chats by id for at most 30 minutes, with the same rests as
above, and ends after the block in progress when the app stops. A pass that was cut
off stores the last chat it finished (`migration:session_event_packing_position` in
`system_settings`), and the next one goes on behind it, so chats late in the order
get their turn. A chat that fails, or has a damaged block, is counted and logged,
the others go on, and the next pass tries it again.

**Finding work.** Almost every packed chat keeps a few rows (see "What always stays a
row"; also a remainder under 64 KiB), so rows alone do not say whether there is work.
`session_event_pack_marks` has one small row per chat the packer is done with: the
chat's counter at that time. A chat is looked at only while its counter differs, so a
pass with nothing to do reads `sessions`, the counters and the marks, and neither
`session_events` nor `sync_records`. Whoever adds an old event without moving the
counter calls `forget_mark` (an event mirrored beneath the counter, a hand-off
import, `scripts/network_migrate.py`), and so does every unpack. When a retained
`sync_ops` row holds events back, the mark has the highest of them (`waits_for`), and
the chat waits until that operation is gone, or for 7 days (`HELD_DAYS`): retention
keeps the last operation of every stream, and the ones before it may be gone by then.
A chat in use gets no mark. A mark that is lost costs one more look at that chat;
nothing else depends on it. A chat that is held back is read 400 rows at a time, so a
stop or the end of the 30 minutes ends that look too.

**When it starts.** After 24 healthy hours of its own, counted like those of the
fluid log but in `migration:session_event_blocks`: the versions that read these
blocks came later, so the other count says nothing about them. Maintenance reports
`packed_session_events`, with the same content as `packed_fluid_events`.

The database compatibility level stays at 3. Level 2 is packed fluid events, and the
versions of level 2 do not all read `session_event_blocks`. Level 3 came with the
table rebuild, after the readers of this section, so every version of level 3 reads
these blocks. An update from a lower level takes a copy of the database first, which
is what a failed first start goes back to. An update from level 3 needs none: the
version it goes back to reads whatever was packed. Both updaters copy whenever the
two levels differ or one is unknown (`docker/application_updates.py`,
`desktop/src/main/source-updates.ts`).

**Going back** is the one command above. `--unpack` checks the free disk space for
both logs together, turns both packers off and restores the rows and sync versions of
both. `--allow-packing` turns both on. It names a chat with a block that cannot be
put back, restores all other blocks and ends with exit code 1: do not go back to an
older version then, since it would show that chat without those events. For a damaged
block nothing more can be done here; for `EventIdTaken` (below), delete one of the two
chats and run it again.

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
backfill or repair or an active run, or while it is not known which worker owns it.

**Operations need rows.** Operation retention (`prune_transcript_ops`) drops a
`sync_ops` row only while its event is a row in `session_events`, or the next row is
the merged delta it became part of. Packed too early, the event would keep its
operation for good. So:

- A `sync_ops` row holds back the event it carries, and the merged row whose
  `merged_from_seq` reaches down to it. An operation whose event is gone without such
  a row holds nothing back.
- Whoever stores an operation for a packed event puts the block back as rows in the
  same transaction: publishing (`catalog._publish_session_events`, after a change of
  network), and an incoming operation, also one that changes nothing here. Retention
  then drops the operations as usual and the packer packs the chat again.
- Publishing a chat unused for more than a day (`sessions.updated_at`, which the
  packer goes by) takes the network state and the chat's counter, reads what it
  publishes only then, and holds both until it commits. So neither the packer nor a
  clear can come between the read and the operations. Without events past the cursor
  it takes no lock and writes nothing. One commit covers at most 200 events or 1 MB of
  payload (at least one event), found before the locks, because incoming sync waits for
  the network state; unpacking the blocks in that range comes on top. A chat in use is
  published without the counter, up to 200 events at a time, unless a block has to be
  unpacked first; then the locks are taken and everything is read again.
- What a clear left on the network is retracted first, 200 events per transaction. Each
  holds the network state but not the counter: all of it takes as long as the old
  transcript was, and meanwhile a reply must be able to write (counter) and a message to
  reach a settled chat (network state). Each transaction checks that the cursor is still
  missing. Whoever publishes the new events needs the network state too, so they come
  after the tombstones. The cursor is set only with the new events, so a stop anywhere in
  between leaves the chat for the next pass. Retracting is not charged to the budget for
  new events.
- The list of old events is read when a look for new events finds no cursor, in that same
  transaction. For a chat in use (with no block to unpack), or one without new events, that
  is without a lock; for a chat unused for a day that has new events, both locks are
  already held. The transaction then ends without publishing, and each part is checked
  again by key under the network state. After the last part the look is repeated, list included: new events are
  published once nothing is left on it but what cannot be retracted.
- Every one of these transactions checks, once it holds the network state, that the worker
  is still in the network the pass began with and can sign for it
  (`engine.lock_to_publish`). It cannot after leaving, while the outbox is held, or
  between another worker's revocation and a new key. Then the transaction commits nothing
  and the pass ends: the cursor stays where it is, and the next pass goes on from there.
  Only an event refused although the worker can sign is passed over.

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

A first pass over 5,000 idle chats with 1,462,060 events, started through `POST
/api/v1/system/db-maintenance` on a dev instance with PostgreSQL 16 and synthetic
chats, the table rebuild included:

| | |
| --- | --- |
| The whole maintenance run | 11.4 minutes, 17 s of it the rebuild |
| Packed | 1,325,087 events of 3,614 chats in 3,864 blocks |
| `session_events` and blocks, with indexes | 1,150 MB → 448 MB |
| The database | 1,555 MB → 1,097 MB; `sync_records` keeps its freed pages until a rebuild of it is worth it |
| Memory of the worker | 190 MB before, about 265 MB during, 280 MB at most |
| A pass with nothing to do, on its own | 0.08 s, no page of `session_events` or `sync_records` |

The other chats were shorter than one block. The longest transaction of one block took
0.42 s in a run without other load. A reply streaming in the same worker, one event
every 0.2 s, paused for 0.28 s at most while the packer ran and for 0.35 s at most
without it.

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

## Dropping the second copy of every message

Older workers could store `message::text` again in a generated `recall_text` column
on `fluid_session_nodes`, `session_store_entries` and `session_events`. The search
projection (`session_recall_text`) replaced it. Once `session_recall.ready()` holds
and the legacy search indexes are gone, `app/db/recall_index_retirement.py` drops the
column from one table at a time. That only changes the catalog, so it is quick. It
does not ask for the lock while a transaction older than a second uses the table,
because everyone else would then wait behind the request; it tries again a minute
later. An ordinary autovacuum gives way to the request, one that prevents transaction
ID wraparound does not, and only the second is waited for.

A search that still uses the stored text takes a shared lock on the three tables and
checks again before it names the column. With an unfinished projection the column
stays, and a worker that never had it does nothing. The manual command
`app.maintenance.session_recall_cache` adds nothing on a worker whose projection is
ready.

## Giving free space back to the disk

`app/db/table_rebuild.py` runs at the end of every database maintenance pass (30
seconds after a start, then every four hours, and from `POST
/api/v1/system/db-maintenance`). It replaces a table by a compact copy while the app
keeps working. There is no `VACUUM FULL` and nothing for an operator to do. Locking
steps aim to hold writers for only a few seconds, and on a slow disk a reply can stall for
some seconds (measured under "Disk load" below).

**When.** Only for the tables in `TABLES`: `fluid_session_nodes`,
`fluid_session_events`, `session_events`, `sync_ops` and `sync_records`. It estimates
the live bytes from the existing columns in at most 4,000 sampled pages, and rebuilds
when at least 512 MB **and** a quarter of heap plus TOAST would come back. At most one
table per pass, the one that returns the most. The outcome and the earliest next
attempt per table are in `system_settings` under `migration:table_rebuild_v1`: 7 days
after a rebuild, 30 days when it returned less than that limit (the estimate is wrong
for this table), a day after a failure. A stop or a crash starts the table over next time,
so each one in a row makes that table wait longer: an hour, a day, 3 days, then 7. A
rebuild that ends by itself is no interruption, even if its clean-up has to wait. Tables
interrupted less often go first. A computer that is on for 40 minutes a day thus neither
copies the same rows every day nor keeps the smaller tables from their turn. A finished
rebuild resets the count (`interrupted` in that setting).

**When not.** It skips a table, with one log line that says why, when the data and WAL
volumes do not have room for the copy, its log and the temporary files of the largest
index sort plus a reserve, when PostgreSQL is not this worker's own managed database,
while a prepared (two-phase) transaction exists, or when the table has something the
rebuild would not reproduce exactly (a foreign key, view, generated column, row
security, a statistics target on a table or index column, a write grant to another role,
a grant made by another role, and so on; the app creates none of these).

The disk check is repeated for what is still to be written during every wait (at most
every ten seconds), before each index and before the `VACUUM`. The long statements are
watched every two seconds and cancelled when the reserve is reached.

**How.**

1. In one short transaction: an empty copy of the table (the shadow) with its primary
   key, a log for deleted keys, and a row trigger on the original. From here every
   write reaches both tables in the writer's own transaction.
2. Existing rows are copied from the highest primary key down, at most 2,000 rows or 8 MB
   at a time. In `fluid_session_events` and `sync_ops` new rows get higher keys than the old
   ones of the same chat or log, so they land where the copy has been, and the trigger has
   mirrored them; on the way up, one busy chat could keep the copy in the same place for
   ever. (The ids in `fluid_session_nodes` and `session_events` are random, so new rows land
   anywhere.) Within a batch the rows are written
   upwards, so reading a chat afterwards is as fast. After each batch the rebuild waits
   until the disk has it, so a turn's commit never has to. Then it rests ten times as long
   as the disk needed for that (a minute at most), and longer while turns wait for the
   database. Its connection also hands written pages to the disk at once
   (`backend_flush_after`, Linux only) instead of letting them pile up in the system's
   cache. See "Disk load" below. A row the trigger already wrote is newer and wins.
3. A delete can commit while the batch that read its row has not; the batch then brings
   the row back. The trigger logged the key, so once every transaction from the time of
   the copy has ended, logged keys the original no longer has are removed from the
   shadow. That holds off writers, because one of them may be inserting the same key
   again, so it is done in steps of about 0.2 s, however many rows were deleted. A delete
   that starts after the copy sees every copied row and takes it out of the shadow
   itself. The keys to remove are therefore all in the log by then, and emptying the log
   afterwards loses nothing.
4. The other indexes are built with `CREATE INDEX CONCURRENTLY` from the original's own
   definitions, then `VACUUM (ANALYZE)` at a fifth of autovacuum's pace. One index build or
   `VACUUM` cannot rest once it has started, whatever the disk does. Each therefore starts
   only when a flush takes less than half a second (or after waiting ten minutes for that).
5. Both tables are compared: every key and the stored bytes of every column, one key
   range per statement, also from the top down. There are no gaps between the ranges; the
   first has no upper end and the last no lower one. A statement sees one snapshot, and in
   any snapshot the tables are equal, because the trigger writes in the writer's own
   transaction. A write after its range was
   compared is the trigger's work, as every write is until the swap. No transaction stays
   open between two ranges, so the rests keep no `VACUUM` in the database from cleaning.
   Any difference ends the rebuild with an error in the log.
6. In one short transaction (2 s lock timeout, tried again for up to 30 minutes): keep
   autovacuum off the two helper tables, so writers never wait for it, then lock
   the original, check that its columns, indexes, constraints and triggers are what they
   were at the start and that it still has the same files and mirror trigger, apply the
   last deletes, move the sequence, drop the original, rename the copy, and restore
   names, triggers, grants and comments. The transaction
   commits only if the complete definition then equals the one from the start.

**How long writers wait.** A writer gives up five seconds after it began to wait. Every
step that locks the original (adding the trigger, removing keys, the swap) therefore has
2.5 seconds for all its statements together, counted from asking for the lock. A step that
needs more is rolled back and tried again, at most three times. The rest of the five
seconds is for the commit, which PostgreSQL does not let anyone cancel: it waits for the
disk. So each step first flushes the log and starts only when that took less than half a
second. Clean-up has to work on a slow disk too, so it waits for no quick one: it drops the
trigger in a transaction of its own whose commit does not wait for the disk
(`synchronous_commit = off`), and the shadow, which no writer uses then, in the next one. A
crash in between can bring the trigger back, together with the shadow, and the next start
removes both. Should a commit still meet a slow disk, node and event appends are sent again after
a lock timeout (`_LOCK_RETRY_DELAYS_SECONDS` in `fluid_pg_store.py`, the recorder has the
same), which cannot store anything twice because the refused transaction was rolled back.

The daily index cleanup of `sync_records` (`app/db/sync_record_index.py`) holds the
schema lock and a table lock for as long as its `VACUUM` takes. The short steps do not
queue behind it; they try again every second until it is done.

An index or column that is added, removed or still being built meanwhile ends the
rebuild, and the original stays. So does everything that changes rows without firing the
trigger: `TRUNCATE`, `VACUUM FULL`, `CLUSTER`, a rewriting `ALTER TABLE`, or switching
the trigger off, even for a moment. A session that turns ordinary triggers off for
itself (`session_replication_role`, as some restores do) is still mirrored. The first
reading of the table's files is taken in the transaction that creates the trigger, so there
is no gap before it. A transaction that
keeps a snapshot from before the copy for more than 30 minutes ends the rebuild too: it
would not see the copied rows.

**Interruptions.** Until step 6 commits, the original is the only table anyone reads,
so a crash or stop at any moment loses nothing. What is left behind (the trigger, the
shadow, the log and a function, all named `<table>__rebuild...`) is removed at the next
start before migrations run, or by the next maintenance pass. An advisory lock allows
one rebuild at a time and protects a running one from another process's cleanup. The
schema lock that a start needs is held only during the short steps, never for the copy.
The copy is not resumed: after a restart the table starts over.

**Other maintenance waits.** The rebuild is the last part of a maintenance pass, and the
next pass is due four hours after this one ends. Retention and packing work on a scale of
days, so some hours of delay lose nothing. This is deliberate; a separate schedule would
add more risk than it removes.

**Where to look.** The maintenance log line and the endpoint's answer carry
`table_rebuild`: the table, `result` (`nothing to do`, `rebuilt`, `skipped`, `kept the
original`, `stopped`, `failed`, `already running`, `waiting to remove an unfinished
rebuild`, `disabled`), `reason`, bytes before, after and returned, rows, seconds and
`longest_lock_ms`: the longest try of a step that locks the table, clean-up included, from
asking for the lock until the old files are deleted, so writers wait less than that. A pass
that rebuilds a large table takes minutes, on a slow or busy disk hours, and so does the
endpoint's answer then.
`AI_SHUFFLE_PERF_TABLE_REBUILD=0` starts no new rebuild; it does not stop the clean-up
at a start.

**Adding a table.** Add it to `TABLES` and to `tests/db/test_table_rebuild_postgres.py`,
then run `python scripts/ci/database_compatibility.py --pin`. The table needs a primary
key and must not be the target of a foreign key. Code that regularly runs `TRUNCATE` on it
loses nothing, but each one ends a rebuild that is under way.

**Disk load.** Every commit of the app waits until PostgreSQL's log is on the disk, and the
log is one queue: whoever fills the disk makes every turn wait. The rebuild therefore paces
itself by the time a flush takes. These measurements are from an app under test (a reply
streaming in the browser, disk flushes on, a disk shared with other heavy work); a probe
beside it flushed a small file of its own, without PostgreSQL. No app connection waited for
a table lock in any run. The rebuilt table was `fluid_session_nodes`.

| 12.5 minutes, one after the other | Rebuild running | No rebuild |
| --- | --- | --- |
| Longest pause of the reply | 3.6 s | 15.3 s |
| Small commits: median / p95 / p99 | 25 / 178 / 548 ms | 28 / 261 / 1,861 ms |
| Slowest commit | 3.5 s | 15.2 s |
| Slowest flush of the probe beside it | 3.4 s | 14.9 s |

A later run went the other way: the reply stopped for 9.3 s in a rebuild of 3.5 minutes,
while the probe's own flush took 8.5 s, and for 3.4 s at most in the 10 minutes after it.
So the disk causes such pauses without a rebuild too, but these runs do not rule out that a
rebuild adds to them. The longest lock of that run, with its commit, was 1.9 s. An earlier version
that rested only as long as a batch took did add to them: the reply once stopped for 22.7 s
while the pages it had written were on their way to the disk. One copy that switched its pace
at random every 25 seconds shows the difference:

| Small commits | No copy | Rest as long as the batch took | Rest by the flush |
| --- | --- | --- | --- |
| Median / p95 | 25 / 222 ms | 54 / 554 ms | 28 / 288 ms |
| Copied in about 100 s | - | 596 MB | 120 MB |

That rebuild took 12.4 minutes for 258,010 rows, 1,788 MB before and 803 MB after. A table of
many gigabytes takes hours on a disk that slow. A stop or an update in between starts it over.

**Correctness under load** was measured on disposable PostgreSQL 16 databases with the managed
worker's settings and four clients inserting, updating and deleting in the table all the
time, before the pacing above; no write failed.

| Measurement | `fluid_session_nodes`, disk flushes on | `fluid_session_events`, disk flushes off |
| --- | --- | --- |
| Why there was free space | dropped `recall_text` | half of the rows deleted |
| Rows | 300,805 | 3,502,287 |
| Size before → after, with indexes | 2,421 MB → 1,320 MB | 2,794 MB → 1,427 MB |
| Longest wait seen for a table lock | none seen | 52 ms |

These are not forecasts for another disk.

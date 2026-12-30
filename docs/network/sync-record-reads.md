# What the recurring sync reads touch

The scanner compares the whole catalog at least once a minute, and a running
turn wakes a narrow pass up to every two seconds. What these passes read stays
in PostgreSQL's and the kernel's page cache all day, so it is what a worker's
memory settles at. Two tables grow with every transcript event: `sync_records`
(one row per event, against some ten thousands for every other collection) and
`session_events`. No recurring read may walk either one.

- **Whole collections** (`app/db/network.py`, `records_for_collection`) come from
  `idx_sync_records_catalog`, a partial covering index without the
  `session_events` rows. `app/db/sync_record_index.py` builds it online after
  startup. Every query is correct without it, only slower. Reading another
  column there costs one table page per record again: add it to the index first.
- **Unpublished events** (`app/network/catalog.py`, `_maybe_unpublished`) are
  looked for only where `session_event_counters.next_seq` is past the published
  cursor. This needs every writer of `session_events` to raise the counter in the
  same transaction to at least the highest `seq` it inserts. An old import may
  have left some behind, so the first whole pass of each app start lists those
  (`_find_lagging_counters`, a read only) and their logs are always looked at.
  Until that read has succeeded, every log is.
- **Failed chats** (`app/db/turns.py`, `sessions_with_failed_latest_turn`) ranks
  only the turns of chats that have an aborted turn, an error or a failed baseline.
- **Status counts** (`count_records`) leave `session_events` out, as does the
  manifest of the older `GET /network/peer/snapshot`; no peer uses that count.
- **Conflict expiry** finds due conflicts through `idx_sync_conflicts_expires`,
  built in the same online pass.

An index entry needs its table page until VACUUM marks that page all-visible.
Database maintenance vacuums every four hours. PostgreSQL leaves pages with a
dead row unmarked until they reach 2% of the table, so `sync_record_index`
also cleans up at a fixed 4,000 pages, at most once a day.

## Measurement

Synthetic PostgreSQL 16 database, `shared_buffers` 128 MB: 12,410 sessions,
38,565 turns and 66,922 catalog records scattered among the event records.
"Distinct" is the number of different pages one full pass, one narrow pass, the
backlog check and conflict expiry touch together.

| | 2.4M event records | 9.7M event records |
| --- | ---: | ---: |
| Distinct pages per cycle, before | 61,172 (478 MB) | 72,848 (569 MB) |
| Distinct pages per cycle, after | 14,718 (115 MB) | 14,411 (113 MB) |
| First cycle of an app start, after | 27,471 (215 MB) | 28,369 (222 MB) |
| Status count, before → after | 262 → 13 ms | 2,297 → 13 ms |

The first cycle lists the lagging counters: one look at each session's end of the
`session_events` index, which every cycle used to take.

Block *hits* do not fall as far as distinct pages: an index-only scan looks up
the same few visibility-map pages again and again.

Under a write load it holds too. Sixty simulated days (each 29,000 events, 7,000
catalog updates on about 40 chats, and maintenance every four hours) let the
table grow by 20%. Reading eight collections just before a VACUUM fetched at
most 3,440 table pages (27 MB), and the last weeks looked like the first. The
fixed cleanup ran seven times.

`tests/core/network/test_sync_record_reads_postgres.py` checks each read against
the query it replaced, and fails when a whole quiet cycle reads more of the two
large tables after they grow.

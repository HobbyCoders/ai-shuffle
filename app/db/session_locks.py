"""Shared row-lock order for operations mixing run fences, events and admission.

ONE order for every transaction that touches more than one of these locks.
Take them top to bottom; skip the ones a transaction does not need, never go
back up. PostgreSQL resolves a cycle by aborting one side (DeadlockDetected).

  1. G   multi-session gate     ``lock_multi_session_mutation`` (advisory)
  2. N   ``network_state`` row  ``store.lock_state`` / ``observe_clock``;
                                ``engine.record`` also writes it (clock bump)
  3. X   hand-off header creation of one chat (``lock_handoff_creation``,
         advisory, by key): serializes a new header against a delete's scan
  4. W   ``handoff_wakes`` rows of one chat, by token
  5. H   hand-off headers of one chat, by token (``lock_handoff_history``),
         then the active hold runs of those tokens, by run id
  6. R   ``runs`` of the chat(s), by (session id, run id)
  7. C   ``session_event_counters``, by session id
  8. S   ``sessions`` rows, by session id
  9.     everything else: turns, events, admission rows, mirrors, FK children.
         Among them, a transcript's lock (``fluid_event_store.lock``, advisory,
         by engine session id) comes before its ``fluid_*`` rows. Nobody waits
         for one of 1 to 8 while holding it: packing and unpacking take none,
         the hand-off discard has its H and S already, and the start-up
         removal of the old assistant's chats runs before the app serves.

Who takes what (keep this table and the code in step):

  - local delete (``sessions.delete_session``): G, X, H, then R/C/S of the
    sorted family; for a task's chat (#2261) then the owner agent's row, its
    ``task_handoffs`` row and the task's row (``task_runs.charge_deleted``,
    level 9, the order every task-budget write takes them). Those writes
    take no session lock after them, except ``task_handoff.bind``, whose S
    is the chat it is creating, which no delete can see yet. The delete's FK
    cascade deletes the staged hand-off rows, so H must
    be held before S: reaching H through the cascade after S deadlocks
    (#1215). H locks only headers that exist, so X keeps a new header from
    committing between the scan and the cascade. The owner's deletion fact
    (``network_session_deletions``, #1308) is written last, under S; its
    tombstone is published after commit in its own N transaction.
  - project delete (``project_removal.remove_projects``, then
    ``projects.delete_project``): each chat of the project through
    ``delete_session(matches=...)``, one transaction per chat, then the
    project row alone (its ``ON DELETE SET NULL`` touches only S of a chat
    created meanwhile, holding nothing else). Membership is re-checked under
    S: a chat moved to another project or worker is skipped, and no cleanup
    outside the transaction runs before that check.
  - header creation (``handoff.install_history``): X, then the INSERT, in its
    own short transaction (one statement: the lock is a materialized CTE). Behind a delete it waits, then fails on the
    session FK: a deleted chat gets no staging.
  - bulk membership / settlement: G, N, then R/C/S of the sorted sessions.
  - incoming sync: N first. A session tombstone takes X then H (whole batch,
    sorted, before any counter), then S, the chat's runtime rows (never R or
    C) and the DELETE (``engine.materialize``,
    ``_delete_mirrored_session_runtime``). A session upsert takes S (``FOR UPDATE``)
    before it reads the owner's deletion fact, so a delete still running is
    waited for and its fact seen (#1308).
    Mirror events reserve C (``engine._lock_mirror_event_counters``). A run
    of several chats' records in one transaction (``engine._apply_chat_run``)
    takes G before N: it holds the C of the chats with events while it takes
    the S of others.
  - publishing a chat's events (``catalog._publish_session_events``): N alone
    for a chat in use. N then C, in the order of incoming sync, for a chat
    unused for a day, which could be packed or have been cleared meanwhile:
    what is published is read under both. Without news it takes neither. Also
    N then C for a chat in use that still has a block to unpack; it then reads
    again from the start. What a clear left on the network is retracted before,
    in transactions of their own under N alone, ``EVENT_CHUNK`` records each:
    all of it lasts as long as the transcript was, the recorder waits for C,
    and a send to a settled chat waits for N. Each of these takes N through
    ``engine.lock_to_publish`` (N again, where it is already held).
  - hand-off publication / acceptance / finalize: W, H (+ hold runs), C, S.
    Staging cleanup (``handoff._discard_history``): H (+ hold runs), S.
    None of them creates a header, so none needs X. Chunk rows are written
    under an existing header token; a chunk INSERT behind a delete waits on
    the session FK and fails, holding nothing else. No header is scanned
    after S: supersession retires only the tokens H returned (a header made
    after that scan belongs to a newer import, whose cleanup holds it while
    waiting for S). The accepted token's own header is in that scan: the
    receive flow installs it and commits before acceptance can start.
  - transcript reinstall (``transcripts.install_owner_log``): N, then R, C, S
    (``lock_session_runtime``), and reads the owner only after S, where it
    also looks again for its queue entry: a clear (R, C, S) removes that.
  - delta compaction (``session_events._compact_session_deltas``): C alone,
    ``SKIP LOCKED``, before it reads the rows it rewrites. Held to commit; a
    session whose counter is busy waits for the next maintenance pass.
  - packing old events into ``session_event_blocks``
    (``session_event_store.move_into_block``): C alone, ``SKIP LOCKED``, then
    the block, its rows and their ``sync_records``, all level 9. Unpacking
    (``make_writable``): C, which its caller holds already, then the same.
    Leaving a network (``engine.leave_network``): N, then the blocks table
    (``EXCLUSIVE``, level 9), which waits for every packing or unpacking in
    progress, then ``sync_records``; so whoever has touched a block must not
    ask for N any more. The
    one writer that comes without C is a session tombstone
    (``_delete_mirrored_session_runtime``), so ``session_event_store.delete``
    locks blocks, then rows, then blocks again: it waits for a packing or
    unpacking in progress and removes what that left.
  - source commit (``handoff._commit``): N, then its lease and hold runs in
    one sorted lock (``lock_handoff_holds``), then S. Its retry of an already
    transferred move and the cleanup after a refused commit lock only the
    hold runs, sorted, before releasing them.
  - source cancel (``handoff.finish`` phase "cancel"): the lease and hold runs
    in one sorted lock, then the release. Locking the moving chat's lease
    first and a parent's hold run later deadlocks a family delete.
  - checkout guard (``handoff._hold_checkout``): R of the other chats in the
    folder, all in one transaction (``runs.claim_runs``), each chat's expired
    run and new claim before the next chat, by session id. ``release_runs``
    gives them back in the same order. Neither takes any other lock here.
  - expired-lease sweep (``turns.reap_expired``): every lapsed R, by session
    id, before the turns it resolves.
  - export failure: the moving chat's lease and its holds through
    ``runs.release_runs``; if that fails, ``runs.release_run``, one run per
    transaction.
  - begin's abandoned-attempt cleanup: ``runs.release_run``, one run per
    transaction, or ``_discard_history`` (H, holds, S).
  - single-session append, turn admission, park repair: R, C, S
    (``lock_session_runtime``); never G.

A hand-off publication holds H (and C) for the whole history import. A local
delete of that chat therefore waits behind it while holding G; that bounded
wait is the price of one acyclic order (a delete taking H before G formed a
G -> N -> H -> G cycle with bulk membership and incoming sync deletion).

Every statement that deletes chats or hand-off headers, directly or through
a foreign key (audit these when adding one; a new path must join the table):

  - ``DELETE FROM sessions``: ``delete_session`` and ``engine.materialize``
    (above); ``database._retire_assistant_home``, a one-time startup
    migration for retired assistant conversations, which have no UI or API
    and so can never start a hand-off: no header exists for its cascade to
    reach. ``delete_project`` no longer deletes chats itself.
  - ``ON DELETE CASCADE`` children of ``sessions``: hand-off headers and
    chunks, plus session-keyed rows that take no lock in this table.
    ``sessions`` has no cascading parent: projects, agents, API users and
    worktrees are ``ON DELETE SET NULL``; nothing references the headers.
  - header deletes: ``handoff._delete_history`` (under H) and publication's
    own token (under H). Retention and purge jobs never delete chats or
    headers (their ``sessions`` batches are UPDATEs), and leaving a network
    deletes only the dependency-free sync and membership tables and
    clears the sync versions in ``session_event_blocks``.
"""
import threading
import zlib
from typing import Any, Iterable

# Stable 64-bit namespace (ASCII "ASmultiS"), separate from schema/device locks.
_MULTI_SESSION_LOCK_KEY = 4707226386630469971

# High 32 bits of step X's per-chat advisory keys (ASCII "ASHh"); the low 32
# bits are the chat id's CRC-32. Disjoint from G and from hashtext() keys.
_HANDOFF_CREATION_LOCK_NAMESPACE = 0x41534868

# Runner id prefix of a hand-off's run-slot reservation (``handoff.HOLD``).
HANDOFF_HOLD_PREFIX = "handoff-hold:"


def lock_multi_session_mutation(cursor: Any) -> None:
    """First blocking lock (G) for a short, synchronous multi-session transaction.

    Family discovery is repeated after this gate: sorting an earlier snapshot
    misses a newly inserted child and can still reverse parent/child order.
    Never span provider/network calls or other awaits with this transaction.
    Ordinary append, turn admission and single-session repair MUST NOT use it.
    PostgreSQL is the only runtime DB; the serialized unit-test shim treats
    advisory transaction locks as no-ops, like the existing schema/slot locks.
    Nothing may be locked before it (see the module's lock-order table).
    """
    cursor.execute("SELECT pg_advisory_xact_lock(%s)", (_MULTI_SESSION_LOCK_KEY,))


def lock_handoff_history(cursor: Any, session_id: str) -> list:
    """Lock a chat's hand-off headers (H) in token order, then their hold runs.

    Taken after G/N/X/W and before R/C/S (module table). Deletion and
    incoming session tombstones take it (after X) because their FK cascade
    deletes the staged rows; publication, acceptance and finalize because they later take C/S
    and release the hold runs. A header covers its token's chunk rows:
    nothing locks a chunk without it. Returns the locked tokens.
    """
    cursor.execute(
        "SELECT token FROM handoff_history_chunks WHERE session_id = %s "
        "AND table_name = '' AND batch_no = 0 ORDER BY token FOR UPDATE",
        (session_id,),
    )
    tokens = [row["token"] for row in cursor.fetchall()]
    lock_handoff_holds(cursor, tokens)
    return tokens


def handoff_creation_key(session_id: str) -> int:
    """Advisory key of one chat's step X lock (``lock_handoff_creation``)."""
    return (_HANDOFF_CREATION_LOCK_NAMESPACE << 32) | zlib.crc32(str(session_id).encode())


def lock_handoff_creation(cursor: Any, session_ids: Iterable[str]) -> None:
    """Serialize hand-off header creation with a delete's header scan (X).

    ``lock_handoff_history`` can lock only headers that already exist. Without
    X, ``install_history`` could commit a header after a delete scanned none;
    a cleanup then held that header and waited for the delete's run/session
    locks while the delete's FK cascade waited for the header (#1215, review
    S6). Header creation and every scan that a cascade follows take X first.
    Keys are taken in ascending order in ONE statement (left to right); a CRC
    collision only makes two chats share a key. Transaction-scoped.
    """
    keys = sorted({handoff_creation_key(sid) for sid in session_ids})
    if not keys:
        return
    cursor.execute("SELECT " + ", ".join(["pg_advisory_xact_lock(%s)"] * len(keys)), tuple(keys))


def lock_handoff_holds(cursor: Any, tokens: Iterable[str], *, run_ids: Iterable[str] = ()) -> None:
    """Lock the active hold runs of these hand-off tokens (part of step H).

    Acceptance and cleanup release them after taking C/S. Locking them only
    then reverses R -> C -> S against a writer that holds the run (#1215).
    Hold runs belong to other chats, so they are taken in (session, id)
    order, the order ``lock_session_runtimes`` uses for a family. ``run_ids``
    joins extra runs (the source commit's lease) into that same sorted lock.
    No statement when there is nothing to lock.
    """
    holders = sorted({HANDOFF_HOLD_PREFIX + str(token) for token in tokens})
    extra = sorted({str(run_id) for run_id in run_ids})
    if not holders and not extra:
        return
    clauses, params = [], []
    if holders:
        clauses.append(f"(runner_id IN ({', '.join(["%s"] * len(holders))}) AND state = 'active')")
        params.extend(holders)
    if extra:
        clauses.append(f"id IN ({', '.join(["%s"] * len(extra))})")
        params.extend(extra)
    cursor.execute(
        f"SELECT id FROM runs WHERE {' OR '.join(clauses)} ORDER BY session_id, id FOR UPDATE",
        tuple(params),
    )
    cursor.fetchall()


def lock_session_runtime(cursor: Any, session_id: str):
    """Lock run -> event counter -> session, before dependent/turn rows.

    Use this BEFORE taking admission/turn locks if the transaction can append
    events or expire a run. It matches fenced append and deletion; taking just
    admission first reverses the recorder's counter order. Return the locked
    session row (or None when deletion won). The caller owns the transaction.
    """
    cursor.execute(
        "SELECT id FROM runs WHERE session_id = %s ORDER BY id FOR UPDATE",
        (session_id,),
    )
    cursor.fetchall()
    cursor.execute(
        "INSERT INTO session_event_counters (session_id, next_seq) "
        "SELECT id, 0 FROM sessions WHERE id = %s "
        "ON CONFLICT (session_id) DO UPDATE "
        "SET next_seq = session_event_counters.next_seq",
        (session_id,),
    )
    cursor.execute("SELECT * FROM sessions WHERE id = %s FOR UPDATE", (session_id,))
    row = cursor.fetchone()
    if row is None:
        # With no run row to wait on, the INSERT's snapshot can predate a
        # delete whose counter lock it then waits behind. A no-op settlement
        # must not commit the counter that INSERT recreated after deletion.
        cursor.execute("DELETE FROM session_event_counters WHERE session_id = %s", (session_id,))
    return row


def lock_session_runtimes(cursor: Any, session_ids):
    """Take every requested runtime prefix in stable session-ID order."""
    return {sid: lock_session_runtime(cursor, sid) for sid in sorted(set(session_ids))}


# Chats deleted in this process, or seen deleted under a mirror reservation
# (#1222). A mirror op that arrives after the delete must store nothing, but
# an absent session row alone can also mean "not arrived yet". Deletion marks
# the chat while it holds the chat's counter; a reservation that finds the row
# again forgets the mark, so a rolled-back delete never hides a live chat.
# Only a cache: the reservation falls back to sync_records (durable, survives
# eviction and restart), so losing a mark costs one lookup, never correctness.
_deleted_lock = threading.Lock()
_DELETED: dict[str, None] = {}
_DELETED_MAX = 1024


def mark_sessions_deleted(session_ids: Iterable[str]) -> None:
    with _deleted_lock:
        for sid in session_ids:
            _DELETED.pop(sid, None)
            _DELETED[sid] = None
        while len(_DELETED) > _DELETED_MAX:
            _DELETED.pop(next(iter(_DELETED)))


def deleted_sessions(candidates: Iterable[str], *, present: Iterable[str] = ()) -> set:
    """Forget marks of chats found present, then return the marked candidates."""
    with _deleted_lock:
        for sid in present:
            _DELETED.pop(sid, None)
        return {sid for sid in candidates if sid in _DELETED}

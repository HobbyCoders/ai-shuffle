"""
Postgres tables for Claude-format transcript entries and their folded summaries.

Rows are written by the lazy JSONL backfill
(:func:`lazy_backfill_session_from_jsonl`, called on a store miss from the
history read path), and read for session history, export, rewind and deletion.
Native fluid sessions persist separately (``app.core.provider.fluid_pg_store``).

Tables
------
``session_store_entries``
    Append-only log of transcript entries. ``subpath IS NULL`` means main
    transcript; non-NULL is a subagent transcript (e.g. ``"subagents/agent-1"``).
    Per-session order is by the ``BIGSERIAL`` ``id`` column.

``session_store_summaries``
    Folded ``SessionSummaryEntry`` sidecar, one row per
    (project_key, session_id), plus a ``folded_through_id`` watermark naming
    the highest ``session_store_entries.id`` already folded into ``data``.
    Updated by :func:`_fold_summary_sync` under a per-session
    ``SELECT ... FOR UPDATE``.

Blocking I/O
------------
psycopg2 is synchronous, so the async entry points dispatch every DB operation
to a worker thread via ``asyncio.to_thread``.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from contextlib import nullcontext
from typing import Any

from app.core.cli_sessions import (
    SessionKey,
    SessionListSubkeysKey,
    SessionStoreEntry,
    SessionSummaryEntry,
)
from app.core.cli_sessions import fold_session_summary
from psycopg2.extras import Json

from app.db.base import get_db, transaction

logger = logging.getLogger(__name__)


def _subpath_of(key: SessionKey | SessionListSubkeysKey) -> str | None:
    """Return the subpath field or ``None`` for main transcripts.

    Empty string is treated as invalid per the Protocol contract but we
    normalize defensively to ``None`` rather than raising so a misconfigured
    caller does not crash the subprocess.
    """
    sp = key.get("subpath") if isinstance(key, dict) else None  # type: ignore[arg-type]
    if sp is None or sp == "":
        return None
    return sp


# Postgres ``text``/``json``/``jsonb`` cannot store U+0000 (NUL) or lone UTF-16
# surrogates (U+D800–U+DFFF): an INSERT carrying either fails with
# "unsupported Unicode escape sequence: <0x00> cannot be converted to text" and
# aborts the whole transaction. Transcript entries occasionally contain
# these — e.g. a tool result that echoed a binary or UTF-16-encoded file — and
# ``psycopg2.extras.Json`` serializes them verbatim, so the INSERT would fail.
# JSON itself permits these code points, so the on-disk JSONL transcript is
# unaffected; we sanitize only at the Postgres boundary. uuids (and every other
# id field) never contain these code points, so uuid lookups are unaffected.
_PG_ILLEGAL_RE = re.compile("[\x00\ud800-\udfff]")


def _scrub_pg_illegal(value: Any) -> Any:
    """Recursively replace Postgres-illegal code points (NUL, lone surrogates)
    in every string within ``value`` with U+FFFD, returning a cleaned copy.

    Dicts, lists and tuples are walked. Dict keys are scrubbed too (a NUL in
    a key would break the INSERT just the same). Non-string scalars pass
    through untouched. A string with no illegal code points is reused as is,
    so the hot path stays cheap; containers are always rebuilt.
    """
    if isinstance(value, str):
        if _PG_ILLEGAL_RE.search(value) is None:
            return value
        return _PG_ILLEGAL_RE.sub("�", value)
    if isinstance(value, dict):
        return {_scrub_pg_illegal(k): _scrub_pg_illegal(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub_pg_illegal(v) for v in value]
    # Event fields are often tuples (``CompactionCheckpoint.rows``); Json
    # writes them as arrays, so they need the same walk.
    if isinstance(value, tuple):
        return tuple(_scrub_pg_illegal(v) for v in value)
    return value


# ---------------------------------------------------------------------------
# Synchronous DB primitives — each one owns its own connection/transaction.
# ---------------------------------------------------------------------------


def _fold_summary_sync(cur, project_key: str, session_id: str) -> bool:
    """Fold every not-yet-folded main-transcript entry into the summary sidecar.

    Reads the row ``FOR UPDATE`` (serializing concurrent folders), then folds
    the entries with ``id > folded_through_id`` and advances the watermark to
    the last one.

    Deliberately does NOT create the summary row: the row is a tombstone meaning
    "this session WAS store-recorded" (see :func:`_has_summary_by_session_id_sync`)
    and recreating it here would resurrect a session that was just deleted or
    rewound to empty. The backfill creates it before folding.

    Entries are matched by ``session_id`` alone, like every other read in this
    module — the stored ``project_key`` is the on-disk folder name and diverges
    from any cwd-derived key. Returns True when the summary was rewritten.
    """
    cur.execute(
        "SELECT data, mtime_ms, folded_through_id FROM session_store_summaries "
        "WHERE project_key = %s AND session_id = %s FOR UPDATE",
        (project_key, session_id),
    )
    row = cur.fetchone()
    if row is None:
        return False

    prev_data = row["data"] if row["data"] else {}
    prev_mtime = row["mtime_ms"] or 0
    watermark = int(row["folded_through_id"] or 0)

    cur.execute(
        "SELECT id, entry FROM session_store_entries "
        "WHERE session_id = %s AND subpath IS NULL AND id > %s "
        "ORDER BY id ASC",
        (session_id, watermark),
    )
    rows = cur.fetchall() or []
    if not rows:
        return False

    entries = [r["entry"] for r in rows]
    last_id = int(rows[-1]["id"])

    # A first fold (row just created, nothing folded yet) passes prev=None so
    # the fold seeds created_at / is_sidechain from the first entry.
    if prev_data or prev_mtime:
        prev_summary: SessionSummaryEntry | None = {
            "session_id": session_id,
            "mtime": int(prev_mtime),
            "data": dict(prev_data),
        }
    else:
        prev_summary = None

    key: SessionKey = {"project_key": project_key, "session_id": session_id}
    folded = fold_session_summary(prev_summary, key, entries)

    # mtime_ms is generated Postgres-side, on the same clock as created_at.
    cur.execute(
        "UPDATE session_store_summaries "
        "SET data = %s, "
        "    mtime_ms = (EXTRACT(EPOCH FROM NOW()) * 1000)::BIGINT, "
        "    folded_through_id = %s "
        "WHERE project_key = %s AND session_id = %s",
        (
            Json(_scrub_pg_illegal(folded["data"])),
            last_id,
            project_key,
            session_id,
        ),
    )
    return True


def _count_entries_sync(key: SessionKey, _conn=None) -> int:
    """Return how many rows already exist for ``key`` (incl. its subpath).

    Used by the backfill's idempotency pre-check: ``session_store_entries`` has
    a ``BIGSERIAL`` primary key and **no** unique constraint on
    ``(project_key, session_id, subpath)``, so a plain re-INSERT would duplicate
    rows. There is no ``ON CONFLICT`` target to lean on. The backfill therefore
    skips any (project_key, session_id, subpath) that already has rows — the
    on-disk JSONL transcript is the complete, append-only history, so "any rows
    present" means "already backfilled (or live-mirrored)".

    ``_conn``: optional open connection (the app's ``transaction()`` idiom) so
    the lazy backfill's in-lock re-check runs on the SAME connection that holds
    the advisory xact lock.
    """
    project_key = key["project_key"]
    session_id = key["session_id"]
    subpath = _subpath_of(key)

    with (nullcontext(_conn) if _conn is not None else get_db()) as conn:
        cur = conn.cursor()
        if subpath is None:
            cur.execute(
                "SELECT COUNT(*) AS n FROM session_store_entries "
                "WHERE project_key = %s AND session_id = %s AND subpath IS NULL",
                (project_key, session_id),
            )
        else:
            cur.execute(
                "SELECT COUNT(*) AS n FROM session_store_entries "
                "WHERE project_key = %s AND session_id = %s AND subpath = %s",
                (project_key, session_id, subpath),
            )
        row = cur.fetchone()
    return int(row["n"]) if row else 0


def _backfill_entries_sync(
    key: SessionKey,
    entries: list[SessionStoreEntry],
    batch_size: int = 500,
    _conn=None,
) -> int:
    """Insert ``entries`` for ``key``, batched, and update the summary sidecar
    for main transcripts.

    Returns the number of rows written.

    Caller is responsible for the idempotency pre-check (see
    :func:`_count_entries_sync`) — this function unconditionally inserts.
    Insertion order is preserved by the ``BIGSERIAL id``, because rows are
    inserted in list order within one transaction.

    ``_conn``: optional open connection (the app's ``transaction()`` idiom).
    The lazy backfill passes the connection holding its advisory xact lock so
    the count re-check and the inserts share one serialized transaction.
    """
    if not entries:
        return 0

    project_key = key["project_key"]
    session_id = key["session_id"]
    subpath = _subpath_of(key)

    written = 0
    with (nullcontext(_conn) if _conn is not None else get_db()) as conn:
        cur = conn.cursor()
        # Batched inserts keep a single session's (possibly large) transcript
        # from building one giant executemany / huge transaction snapshot.
        for start in range(0, len(entries), batch_size):
            chunk = entries[start : start + batch_size]
            cur.executemany(
                "INSERT INTO session_store_entries "
                "(project_key, session_id, subpath, entry) "
                "VALUES (%s, %s, %s, %s)",
                [
                    (project_key, session_id, subpath, Json(_scrub_pg_illegal(dict(e))))
                    for e in chunk
                ],
            )
            written += len(chunk)

        # Subagent transcripts MUST NOT touch the main session's summary.
        if subpath is not None:
            return written

        # Fold the whole transcript into the summary sidecar in one shot. The
        # fold reads the rows back from this same transaction
        # (id > folded_through_id, so exactly what was just inserted), seeds
        # created_at / is_sidechain from the first entry, and stamps mtime_ms
        # Postgres-side.
        cur.execute(
            "INSERT INTO session_store_summaries "
            "(project_key, session_id, data, mtime_ms, folded_through_id) "
            "VALUES (%s, %s, %s, 0, 0) "
            "ON CONFLICT (project_key, session_id) DO NOTHING",
            (project_key, session_id, Json({})),
        )
        _fold_summary_sync(cur, project_key, session_id)

    return written


def _load_entries_by_session_id_sync(
    session_id: str, subpath: str | None = None
) -> list[SessionStoreEntry]:
    """Return the raw ``entry`` dicts for ``session_id`` (+``subpath``), id ASC.

    Matched by ``session_id`` (and ``subpath``) ALONE — the ``project_key``
    predicate is deliberately dropped. The ``project_key`` stored at write time
    is the on-disk folder name, but the SDK's read helpers derive a project key
    via ``_sanitize_path(realpath(cwd))`` that DIVERGES from it (Windows drives,
    ``/workspace`` vs worktree paths, symlinks). SDK session UUIDs are globally
    unique (a live DB check confirmed 0 sessions span multiple project_keys),
    so matching on ``session_id`` alone is both correct and the only way to make
    resume work regardless of which (possibly-wrong) project_key the caller
    reconstructs.
    """
    with get_db() as conn:
        cur = conn.cursor()
        if subpath is None:
            cur.execute(
                "SELECT entry FROM session_store_entries "
                "WHERE session_id = %s AND subpath IS NULL "
                "ORDER BY id ASC",
                (session_id,),
            )
        else:
            cur.execute(
                "SELECT entry FROM session_store_entries "
                "WHERE session_id = %s AND subpath = %s "
                "ORDER BY id ASC",
                (session_id, subpath),
            )
        rows = cur.fetchall()

    # psycopg2 JSONB returns dicts already; SDK contract is deep-equal not
    # byte-equal so no round-trip normalization is required.
    return [row["entry"] for row in rows]


# ---------------------------------------------------------------------------
# Windowed transcript reads (store-side pagination)
# ---------------------------------------------------------------------------

#: Entries loaded on EACH side of a requested window purely so that entries
#: which merge across the boundary still merge the way a full parse merges
#: them. A ``tool_result`` entry attaches itself to the ``tool_use`` message of
#: an EARLIER entry; without a prefix of context the transform cannot find that
#: message and emits a free-standing ``tool_result`` card the full parse never
#: produces. The mirror case (a ``tool_use`` at the newest edge of an OLDER page
#: whose result lands in the next page) is why the context is symmetric.
#:
#: Two hundred entries is far more than the 1–3 that separate a tool_use from
#: its result in practice, and it is a constant — it does not grow with the
#: transcript, which is the entire point of windowing.
_WINDOW_MERGE_CONTEXT_ENTRIES = 200


def _count_entries_by_session_id_sync(
    session_id: str, subpath: str | None = None, _conn=None
) -> tuple[int, int]:
    """``(count, max_id)`` for ``session_id`` (+``subpath``), matched by id alone.

    The ``subpath IS NULL`` case is what :func:`_store_version_by_session_id_sync`
    computes; this generalises it to subagent transcripts and takes an optional
    open connection so a windowed read can count and page inside ONE connection.
    ``max_id`` is 0 for an empty transcript.
    """
    with (nullcontext(_conn) if _conn is not None else get_db()) as conn:
        cur = conn.cursor()
        if subpath is None:
            cur.execute(
                "SELECT COUNT(*) AS n, MAX(id) AS max_id FROM session_store_entries "
                "WHERE session_id = %s AND subpath IS NULL",
                (session_id,),
            )
        else:
            cur.execute(
                "SELECT COUNT(*) AS n, MAX(id) AS max_id FROM session_store_entries "
                "WHERE session_id = %s AND subpath = %s",
                (session_id, subpath),
            )
        row = cur.fetchone()
    if not row:
        return (0, 0)
    return (int(row["n"]), int(row["max_id"]) if row["max_id"] is not None else 0)


def _load_entries_window_by_session_id_sync(
    session_id: str,
    subpath: str | None = None,
    *,
    limit: int,
    before_seq: int | None = None,
    context: int | None = None,
) -> dict:
    """Read ONE window of a transcript instead of the whole thing.

    This is the store half of transcript pagination. Until it existed, every
    session open read and transformed the ENTIRE transcript and the API layer
    then sliced a window off the end — so a long session paid a full table read,
    a full parse and a full transform to display its newest 2000 messages.

    The window is expressed in ENTRY SEQUENCE space: ``seq`` is a row's 0-based
    position within this session's ``(session_id, subpath)`` log ordered by
    ``id ASC``. The log is append-only, so a position is a stable cursor — the
    same property the API's message-space cursor relies on.

    Newest-window-first, walking backwards: with ``before_seq=None`` the NEWEST
    ``limit`` entries are returned (what opening a session wants), and the
    returned ``window_start`` is the cursor for the next, older page.

    Args:
        session_id: SDK session UUID. Matched ALONE — no ``project_key``
            predicate, for the reason spelled out in
            :func:`_load_entries_by_session_id_sync`.
        subpath: ``None`` for the main transcript, else an exact subpath.
        limit: Maximum entries in the window (>= 1).
        before_seq: Keyset cursor — return the window ENDING before this entry
            seq. ``None`` means "from the newest end". Clamped into range, so a
            stale cursor from before a rewind degrades to a valid window rather
            than to an error.
        context: Entries to load either side of the window for boundary-correct
            merging (default :data:`_WINDOW_MERGE_CONTEXT_ENTRIES`). These are
            RETURNED — the parse layer transforms them and then drops the
            messages they produced; it needs them to reproduce the merges a full
            parse performs.

    Returns:
        A dict with ``entries`` (raw ``entry`` dicts, id ASC, INCLUDING the
        context on both sides), ``total`` (entries in the whole transcript),
        ``start`` (seq of ``entries[0]``), ``window_start`` and ``window_end``
        (the half-open seq range of the window proper).

    Consistency: the count and the page run on ONE connection, and the page is
    pinned with ``id <= max_id`` from the count. A concurrent append therefore
    cannot shift the offset out from under the read and silently drop the newest
    entry — the classic symptom of paginating an append-only log with a bare
    ``OFFSET``. A concurrent REWIND (a DELETE) can still shift it; that already
    invalidates every cached parse of this session, and the read simply returns
    a window of the post-rewind transcript.
    """
    page_limit = max(1, int(limit))
    ctx = _WINDOW_MERGE_CONTEXT_ENTRIES if context is None else max(0, int(context))

    with get_db() as conn:
        total, max_id = _count_entries_by_session_id_sync(session_id, subpath, conn)
        if total <= 0:
            return {
                "entries": [],
                "total": 0,
                "start": 0,
                "window_start": 0,
                "window_end": 0,
            }

        # Clamp the cursor: anything not a usable int means "from the newest
        # end", matching the API layer's leniency about a garbage ?before_seq=.
        if isinstance(before_seq, bool) or not isinstance(before_seq, int):
            end = total
        else:
            end = max(0, min(before_seq, total))
        window_start = max(0, end - page_limit)

        load_start = max(0, window_start - ctx)
        load_end = min(total, end + ctx)
        count = load_end - load_start
        if count <= 0:
            return {
                "entries": [],
                "total": total,
                "start": load_start,
                "window_start": window_start,
                "window_end": end,
            }

        # Read from the NEWEST end (id DESC) so the common "newest page" case
        # has OFFSET 0 and Postgres walks exactly the rows it returns. Only the
        # returned rows have their (frequently TOASTed) ``entry`` JSONB
        # detoasted, transferred and built into Python dicts — which is where
        # the whole-transcript cost used to be.
        offset = total - load_end
        cur = conn.cursor()
        if subpath is None:
            cur.execute(
                "SELECT entry FROM session_store_entries "
                "WHERE session_id = %s AND subpath IS NULL AND id <= %s "
                "ORDER BY id DESC "
                "LIMIT %s OFFSET %s",
                (session_id, max_id, count, offset),
            )
        else:
            cur.execute(
                "SELECT entry FROM session_store_entries "
                "WHERE session_id = %s AND subpath = %s AND id <= %s "
                "ORDER BY id DESC "
                "LIMIT %s OFFSET %s",
                (session_id, subpath, max_id, count, offset),
            )
        rows = cur.fetchall()

    # id DESC on the wire, oldest-first to the caller (the transform's contract).
    entries = [row["entry"] for row in reversed(rows)]
    return {
        "entries": entries,
        "total": total,
        "start": load_start,
        "window_start": window_start,
        "window_end": end,
    }


def _store_version_by_session_id_sync(session_id: str, _conn=None) -> tuple[int, int]:
    """Return a cheap ``(count, max_id)`` version stamp for ``session_id``'s main
    transcript (``subpath IS NULL``), matched by ``session_id`` ALONE.

    One indexed row. Used to validate ``_store_parse_cache`` entries on read:
    the append-only ``session_store_entries`` log means the pair
    ``(COUNT(*), MAX(id))`` changes on ANY insert (count grows, max_id grows) and
    on ANY delete such as a rewind (count shrinks). A rewind on one install
    DELETEs shared rows; other installs holding a cache stamped with the
    pre-rewind ``(count, max_id)`` will see the mismatch and drop the stale entry
    instead of serving the pre-rewind transcript verbatim (the cross-install
    "rewind still broken" symptom).

    ``max_id`` is 0 when the session has no rows (``MAX(id)`` is NULL). Matched by
    ``session_id`` alone for the same reason as
    :func:`_load_entries_by_session_id_sync` — the stored ``project_key`` diverges
    from any cwd-derived key.

    ``_conn``: optional open connection (the app's ``transaction()`` idiom) so
    the lazy backfill's in-lock re-check runs on the SAME connection that holds
    the advisory xact lock.
    """
    with (nullcontext(_conn) if _conn is not None else get_db()) as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT COUNT(*) AS n, MAX(id) AS max_id FROM session_store_entries "
            "WHERE session_id = %s AND subpath IS NULL",
            (session_id,),
        )
        row = cur.fetchone()
    if not row:
        return (0, 0)
    return (int(row["n"]), int(row["max_id"]) if row["max_id"] is not None else 0)


def _has_summary_by_session_id_sync(session_id: str) -> bool:
    """True when a ``session_store_summaries`` row exists for ``session_id``.

    The summary row is created on the FIRST store append/backfill and survives
    rewind truncation (which deletes only entries), so it acts as a tombstone:
    "this session WAS store-recorded". The lazy backfill uses it to distinguish
    a never-backfilled pre-cutover session (no row → safe to backfill) from a
    session whose transcript was deliberately emptied, e.g. rewound to the
    start (row present → a stale on-disk JSONL must NOT resurrect it).
    """
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT 1 AS present FROM session_store_summaries "
            "WHERE session_id = %s LIMIT 1",
            (session_id,),
        )
        return cur.fetchone() is not None


# A main JSONL modified more recently than this is treated as live: during a
# session's first turn the CLI is still writing the transcript locally while
# the eager store flush is in flight, and backfilling that window would insert
# the same entries the flush is about to append (no unique constraint exists
# to dedupe them). Pre-cutover transcripts are days old, so the window costs
# nothing real.
_LAZY_BACKFILL_MIN_JSONL_AGE_S = 60.0


def _lazy_backfill_from_jsonl_sync(
    sdk_session_id: str, working_dir: str = "/workspace"
) -> int:
    """Backfill a session's store transcript from its local JSONL on a miss.

    A session whose transcript was never copied into the store has ZERO store
    rows, so reads render empty and resume seeds a blank context. This
    self-heals the store one session at a time, at read/resume time, from the
    session's local JSONL.

    Guards (cheapest first — this sits on read paths):
      1. any main-transcript store rows → already recorded, skip;
      2. a summaries row → session WAS store-recorded (tombstone; e.g. rewound
         to empty) — do not resurrect from a stale JSONL;
      3. no local JSONL / no entries → nothing to heal (the caller's legacy-DB
         read fallback covers cross-install sessions);
      4. JSONL modified < ``_LAZY_BACKFILL_MIN_JSONL_AGE_S`` ago → live first
         turn, skip (see the constant);
      5. a ``pg_advisory_xact_lock`` on ``hashtext(session_id)`` plus a
         SESSION-WIDE in-lock count re-check serializes concurrent
         backfillers — the table has NO unique constraint, so exclusion is
         the only dedupe (and installs derive different project_keys, so the
         re-check must ignore the key).

    Returns rows written (0 = nothing to do). Raises on DB errors — use
    :func:`lazy_backfill_session_from_jsonl` from read paths.
    """
    count, _ = _store_version_by_session_id_sync(sdk_session_id)
    if count:
        return 0
    if _has_summary_by_session_id_sync(sdk_session_id):
        return 0

    from app.core.jsonl_parser import (
        get_agent_jsonl_paths,
        get_session_jsonl_path,
        parse_jsonl_file,
    )

    jsonl_path = get_session_jsonl_path(sdk_session_id, working_dir)
    if jsonl_path is None:
        return 0
    if time.time() - jsonl_path.stat().st_mtime < _LAZY_BACKFILL_MIN_JSONL_AGE_S:
        return 0
    entries = list(parse_jsonl_file(jsonl_path))
    if not entries:
        return 0

    # Same project_key convention as the bulk backfill script: the on-disk
    # folder name (NOT a cwd-derived key, which diverges — see
    # _load_entries_by_session_id_sync).
    project_key = jsonl_path.parent.name
    main_key: SessionKey = {"project_key": project_key, "session_id": sdk_session_id}

    # Read every file before taking a pool slot and the advisory lock. Slow
    # disks / large subagent transcripts must not hold either resource.
    agents = [
        (agent_id, list(parse_jsonl_file(agent_path)))
        for agent_id, agent_path in get_agent_jsonl_paths(
            sdk_session_id, working_dir
        ).items()
    ]
    written = 0
    with transaction() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))", (sdk_session_id,)
        )
        # The in-lock re-check must be SESSION-WIDE (session_id alone, like
        # the pre-lock guard), not keyed on this install's project_key: two
        # installs derive different project_keys for the same session, so a
        # per-key recheck would let the second backfiller insert the whole
        # transcript again under its own key — and reads merge by session_id,
        # serving a doubled history.
        in_lock_count, _ = _store_version_by_session_id_sync(
            sdk_session_id, _conn=conn
        )
        if in_lock_count == 0:
            written += _backfill_entries_sync(main_key, entries, _conn=conn)
            for agent_id, sub_entries in agents:
                if not sub_entries:
                    continue
                sub_key: SessionKey = {
                    "project_key": project_key,
                    "session_id": sdk_session_id,
                    "subpath": f"subagents/agent-{agent_id}",
                }
                if _count_entries_sync(sub_key, _conn=conn) == 0:
                    written += _backfill_entries_sync(
                        sub_key, sub_entries, _conn=conn
                    )
    return written


def lazy_backfill_session_from_jsonl(
    sdk_session_id: str, working_dir: str = "/workspace"
) -> int:
    """Read-path wrapper around :func:`_lazy_backfill_from_jsonl_sync`.

    Never raises: a failed heal must degrade to "store still empty" (the
    caller then falls back to the legacy DB or serves what it has), not break
    the read. Returns rows written.
    """
    try:
        written = _lazy_backfill_from_jsonl_sync(sdk_session_id, working_dir)
    except Exception:
        logger.exception(
            "Lazy store backfill failed for session %s", sdk_session_id
        )
        return 0
    if written:
        logger.info(
            "Lazily backfilled %d store entries for session %s from local JSONL",
            written,
            sdk_session_id,
        )
    return written


def _delete_session_data_by_session_id_sync(session_id: str) -> int:
    """Delete EVERY store row for ``session_id``: all transcript entries (main
    + every subagent subpath) and the summary sidecar, matched by
    ``session_id`` ALONE — the stored ``project_key`` is the on-disk folder
    name and cannot be reconstructed by the app (see
    :func:`_load_entries_by_session_id_sync`). Returns rows removed.

    Used by the session-delete endpoint's background cleanup: ``sessions`` has
    NO foreign key into the store tables, so without this every deleted
    session leaked its full transcript forever.
    """
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM session_store_entries WHERE session_id = %s",
            (session_id,),
        )
        removed = cur.rowcount or 0
        cur.execute(
            "DELETE FROM session_store_summaries WHERE session_id = %s",
            (session_id,),
        )
        removed += cur.rowcount or 0
    return removed


async def delete_session_data_by_session_id(session_id: str) -> int:
    """Async wrapper around :func:`_delete_session_data_by_session_id_sync`."""
    return await asyncio.to_thread(
        _delete_session_data_by_session_id_sync, session_id
    )


class RewindTargetNotFound(Exception):
    """Raised when a rewind target uuid is absent from the session store."""


def _truncate_main_transcript_to_keep_count_sync(
    session_id: str, keep_count: int, *, reset_session_id: str | None = None,
) -> int:
    """Delete main-transcript (``subpath IS NULL``) rows beyond the first
    ``keep_count``, ordered by ``id ASC``. Returns the number of rows deleted.

    ``keep_count <= 0`` removes every main-transcript row. The boundary is
    resolved by ``id`` (the per-session order column) so deletion is exact even
    though ``id`` values are not contiguous. Subagent transcripts
    (``subpath IS NOT NULL``) are intentionally left untouched: a truncated turn
    no longer references them, so they are inert, and mapping each subagent
    transcript back to the turn that spawned it is not worth the risk here.

    The summary ``data`` is left exactly as the pre-rewind behaviour left it (it
    is advisory metadata, and the watermark only ever moves forward — BIGSERIAL
    never reissues an id, so entries appended after a rewind are still strictly
    above it and cannot be skipped).
    """
    from app.db import turns as turns_db

    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id FROM session_store_entries "
            "WHERE session_id = %s AND subpath IS NULL ORDER BY id ASC",
            (session_id,),
        )
        ids = [row["id"] for row in cur.fetchall()]
        total = len(ids)
        removed = 0
        if keep_count <= 0:
            cur.execute(
                "DELETE FROM session_store_entries "
                "WHERE session_id = %s AND subpath IS NULL",
                (session_id,),
            )
            removed = cur.rowcount or 0
        elif keep_count < total:
            cur.execute(
                "DELETE FROM session_store_entries "
                "WHERE session_id = %s AND subpath IS NULL AND id > %s",
                (session_id, ids[keep_count - 1]),
            )
            removed = cur.rowcount or 0
        if reset_session_id:
            # The cut and "that failure no longer applies" land together or not at all.
            turns_db.mark_conversation_reset(reset_session_id, cursor=cur)
        return removed


def _truncate_session_store_to_checkpoint_sync(
    sdk_session_id: str,
    target_uuid: str,
    include_response: bool,
    target_role: str,
    reset_session_id: str | None = None,
) -> int:
    """Truncate the stored main transcript at a rewind checkpoint.

    Loads the session's main-transcript entries, resolves the keep-count with
    the shared :func:`app.core.jsonl_rewind.compute_rewind_keep_count` helper
    (so the store cuts at the exact same point as the JSONL), and deletes the
    rows after it. Returns the number of rows removed.

    Raises :class:`RewindTargetNotFound` when there are no entries for the
    session or ``target_uuid`` is not present.
    """
    entries = _load_entries_by_session_id_sync(sdk_session_id, None)
    if not entries:
        raise RewindTargetNotFound(
            f"No session store entries for session {sdk_session_id}"
        )

    # Lazy import keeps the module import graph one-directional (jsonl_rewind
    # already imports app.core.* freely; importing it at module top here would
    # risk a future cycle).
    from app.core.jsonl_rewind import compute_rewind_keep_count

    keep_count, slice_error = compute_rewind_keep_count(
        entries, target_uuid, include_response, target_role
    )
    if slice_error is not None or keep_count is None:
        raise RewindTargetNotFound(slice_error or "Rewind target could not be resolved")

    return _truncate_main_transcript_to_keep_count_sync(
        sdk_session_id, keep_count, reset_session_id=reset_session_id,
    )


async def truncate_session_store_to_checkpoint(
    sdk_session_id: str,
    target_uuid: str,
    include_response: bool,
    target_role: str,
    reset_session_id: str | None = None,
) -> int:
    """Async wrapper around :func:`_truncate_session_store_to_checkpoint_sync`.

    Used by the rewind endpoint to make the Postgres session store — the source
    of truth the UI reads in ``postgres_only`` mode — actually reflect the
    rewind. Without this the store keeps the truncated messages and they
    reappear on the next reload.
    """
    return await asyncio.to_thread(
        _truncate_session_store_to_checkpoint_sync,
        sdk_session_id,
        target_uuid,
        include_response,
        target_role,
        reset_session_id,
    )


async def main_transcript_is_empty(session_id: str) -> bool:
    """True when ``session_id`` has no main-transcript rows in the store.

    Used by the rewind endpoint to detect a full rewind (store truncated to
    nothing): with the store empty, the read path falls back to legacy
    ``session_messages`` rows, so any leftovers there must be purged too.
    Reuses the indexed ``(count, max_id)`` version query.
    """
    count, _ = await asyncio.to_thread(_store_version_by_session_id_sync, session_id)
    return count == 0


__all__ = [
    "RewindTargetNotFound",
    "truncate_session_store_to_checkpoint",
]

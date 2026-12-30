"""Retention for the fluid event log (``fluid_session_events``).

The log is append-only and the engine persists every bus event to it
unfiltered, so streaming deltas dominate it by volume. Left alone the table becomes the
largest thing in the database. It has no timestamp column; maintenance dates
sessions first, then walks bounded ranges of the existing (session_id, seq)
primary key, including nonmatching rows so sparse deltas cannot cause a full scan.

Only PURE STREAMING DELTAS are prunable, plus ``ProviderAlive`` and ``ToolStarted``,
content-free signals that only matter while their model or tool call is running. A delta
carries an incremental fragment of something the record already holds in
completed form:

* ``ToolArgsDelta`` fragments are superseded by the ``ToolUse`` row carrying the
  finished arguments — fluid's own docstring says consumers "never depend on
  them for the call's actual arguments";
* ``TextDelta`` and ``ThinkingDelta`` fragments are superseded by the assistant
  message stored in ``fluid_session_nodes``.

Everything else in the log is evidence and is retained:

* ``Usage`` backs the accounting backfill (scripts/backfill_usage_from_events.py),
  which has no other source once a session's rows are gone. Its accounting
  fields (token counters, ``raw``, ``node_id``, ``turn_id``, ``ts``, ``seq``)
  are kept byte-for-byte. Only its ``context_usage`` snapshot, the per-call
  context breakdown that is most of the row, is compacted for idle sessions
  to the usage-bar form (``compact_context_usage``, the same form the app log's
  ``turn.usage`` already stores). Nothing reads the dropped breakdown detail
  from an idle session's old rows: a resumed engine reads ``model`` from the
  snapshot, and the context panel builds its breakdown live;
* ``ToolUse`` and ``ToolResult`` are the ONLY record of a code-mode session's
  in-kernel tool calls — those never reach the node tree at all;
* ``ContextCompaction`` is what lets a restart replay a byte-identical view;
* ``TurnComplete`` is the turn count the backfill reads.

``BlockStart`` / ``BlockStop`` are deliberately kept too. They are the framing
around the deltas rather than deltas themselves, and dropping structure to save
rows that are already gone buys nothing.

Pruning and compaction are bounded to sessions idle longer than the retention
window, so a live or recently active session's replay is never touched. Both
run in the same walk: each bounded key range is pruned and compacted in one
short transaction (``maintain_fluid_event_log``).

What is kept is then packed: the same walk moves an idle session's remaining
rows into compressed blocks, one block per transaction. Nothing is dropped by
that, and every reader gets the same rows back. ``app.db.fluid_event_store``
owns both tables and every statement on them; this module only decides which
sessions, in which order, and for how long.
"""

import logging
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import Any, Iterator, Optional, Tuple

from app.core.transcript_replay import _COMPACT_CATEGORY_KEYS, _COMPACT_CONTEXT_KEYS
from app.db import fluid_event_store as store, retention
from app.db.base import table_exists
from app.db.event_blocks import Pace, Packed, pack_log
from app.db.retention import BATCH_SIZE, set_timeout

logger = logging.getLogger(__name__)

# Event classes safe to delete: each is a pure incremental fragment of
# something the record keeps in completed form. See the module docstring for
# why nothing else qualifies. Matched against the ``_cls`` discriminator that
# fluid.events.model.event_to_dict writes into every persisted event.
PRUNABLE_EVENT_CLASSES: Tuple[str, ...] = (
    "ToolArgsDelta",
    "TextDelta",
    "ThinkingDelta",
    # Not a fragment of anything: a content-free "the provider accepted the
    # call and is streaming" signal, which is evidence of nothing once the
    # call's Usage row exists.
    "ProviderAlive",
    # Content-free too: when a call began, superseded by its ToolResult row.
    "ToolStarted",
)

# A session whose range DELETE fails skips that range and continues; this many
# failures in a row stop it for the pass, so a session where every statement
# times out costs a few statement timeouts, not one per range.
MAX_CONSECUTIVE_FAILED_RANGES = 3


def prune_fluid_delta_events(
    older_than_days: int = 7,
    *,
    cursor: Optional[Any] = None,
    stop=None,
) -> int:
    """Delete reconstructible streaming deltas for long-idle sessions.

    ``older_than_days`` is the idle window; 0 or negative disables the pass and
    returns 0 without touching the database. A session's age comes from
    ``sessions.updated_at``, which a streaming session bumps constantly — so an
    active session can never fall inside the cutoff. A fluid session with no
    ``sessions`` row is aged by its newest event's own time; one whose events
    carry no time is left alone, since there is nothing to age it by.

    Pass ``cursor`` to retain a caller's transaction; otherwise each bounded
    batch commits and releases its connection (including the maintenance job).
    Without a cursor, a range whose DELETE fails after its SELECT is skipped for
    this pass; any failure still ends in a RuntimeError with the committed count.

    Returns the number of rows deleted.
    """
    return _walk_idle_sessions(older_than_days, cursor=cursor, stop=stop,
                               maintain=False)["pruned"]


def maintain_fluid_event_log(
    older_than_days: int = 7,
    *,
    cursor: Optional[Any] = None,
    stop=None,
) -> dict[str, Any]:
    """Prune deltas, compact Usage snapshots and pack what is left of long-idle
    sessions, in one walk.

    The same idle rule, window, ranges, timeouts, stop handling and failure
    recovery as :func:`prune_fluid_delta_events`; each range's DELETE and
    Usage-snapshot UPDATE share one short transaction, so a failed range is
    rolled back whole (its rows stay fully old) and retried next pass. The
    UPDATE runs only on PostgreSQL cursors: the test shim cannot evaluate it.

    Packing starts once this worker may pack (``store.gate``), never inside a
    caller's transaction, and stops for the pass when its time is up. A block
    that fails is rolled back, logged and counted; it does not fail the walk.

    Returns ``{"pruned": deleted rows, "compacted": rewritten Usage rows}``,
    plus ``"packed"`` with this pass's counts when packing is on.
    """
    return _walk_idle_sessions(older_than_days, cursor=cursor, stop=stop,
                               maintain=True)


def _packing_allowed() -> bool:
    with retention.get_db() as conn:
        cur = conn.cursor()
        if not table_exists(cur, "system_settings"):
            return False
        return store.gate.open(cur)


def record_running_time(*, stop=None) -> None:
    """Count this worker's time towards the start of packing (``store.gate``).
    Called every minute; writes every ten."""
    if store.gate.due() and not (stop is not None and stop.is_set()):
        with retention.get_db() as conn:
            store.gate.tick(conn.cursor())


def packing_status() -> str:
    """Why nothing was packed, for the maintenance result."""
    with retention.get_db() as conn:
        return store.gate.describe(conn.cursor())


def _idle_sessions(cutoff: datetime, *, cursor, stop) -> Iterator[store.Idle]:
    """Every idle log: those with a ``sessions`` row first, then the others."""
    def stopped() -> bool:
        return stop is not None and stop.is_set()

    after = None
    while not stopped():
        with nullcontext(None) if cursor is not None else retention.get_db() as conn:
            cur = cursor if cursor is not None else conn.cursor()
            set_timeout(cur)
            boundary = " AND sdk_session_id > %s" if after is not None else ""
            params = (cutoff.isoformat(), after) if after is not None else (cutoff.isoformat(),)
            cur.execute(
                "SELECT DISTINCT sdk_session_id FROM sessions "
                "WHERE sdk_session_id IS NOT NULL AND updated_at < %s"
                + boundary + " ORDER BY sdk_session_id LIMIT %s",
                (*params, BATCH_SIZE),
            )
            sessions = [row["sdk_session_id"] for row in cur.fetchall()]
        for after in sessions:
            yield store.Idle(after, cutoff.isoformat())
        if len(sessions) < BATCH_SIZE:
            break

    after = ""
    while after is not None and not stopped():
        with nullcontext(None) if cursor is not None else retention.get_db() as conn:
            cur = cursor if cursor is not None else conn.cursor()
            set_timeout(cur)
            idle, after = store.undated_idle(cur, cutoff, after, BATCH_SIZE)
        yield from idle


def _walk_idle_sessions(older_than_days, *, cursor, stop, maintain) -> dict[str, Any]:
    counts: dict[str, Any] = {"pruned": 0, "compacted": 0}
    if older_than_days <= 0:
        logger.debug(
            "fluid_events: retention disabled (older_than_days=%s)", older_than_days
        )
        return counts

    pace = None
    if maintain and cursor is None and not (stop is not None and stop.is_set()) and _packing_allowed():
        pace = Pace(stop)
        counts["packed"] = {"sessions": 0, "blocks": 0, "rows": 0, "bytes_before": 0,
                            "bytes_after": 0, "failed": 0}
    cutoff = datetime.now(timezone.utc) - timedelta(days=older_than_days)
    failures = 0
    for idle in _idle_sessions(cutoff, cursor=cursor, stop=stop):
        after_seq = None
        session_failed = False
        consecutive_failed = 0
        while stop is None or not stop.is_set():
            # Set only once this attempt's SELECT completes; never carried over.
            high = None
            full = False
            try:
                with nullcontext(None) if cursor is not None else retention.get_db() as conn:
                    cur = cursor if cursor is not None else conn.cursor()
                    set_timeout(cur)
                    # Bound EXAMINED rows, not just matching rows. The old
                    # global class/idle filter could scan millions of retained
                    # events to find the next 5,000 deltas (or none at all).
                    keys = store.next_range(cur, idle.session_id, after_seq, BATCH_SIZE)
                    if not keys:
                        break
                    high = keys[-1]
                    full = len(keys) >= BATCH_SIZE
                    pruned = store.prune(cur, idle, keys[0], high, PRUNABLE_EVENT_CLASSES)
                    compacted = 0
                    if maintain:
                        compacted = store.compact_usage(
                            cur, idle, keys[0], high, _COMPACT_CONTEXT_KEYS, _COMPACT_CATEGORY_KEYS)
                counts["pruned"] += pruned
                counts["compacted"] += compacted
                consecutive_failed = 0
                after_seq = high
                if not full:
                    break
            except Exception:
                if cursor is not None:
                    raise  # The caller owns rollback of its transaction.
                # get_db has rolled this range back and released its connection.
                session_failed = True
                consecutive_failed += 1
                if high is not None and full and consecutive_failed < MAX_CONSECUTIVE_FAILED_RANGES:
                    # The range is known: leave it for the next pass (which
                    # restarts the session) and try the rest of this session now.
                    logger.exception("fluid_events: retention failed for one range; "
                                     "skipping to the next range, the next pass retries it")
                    after_seq = high
                    continue
                # No completed SELECT (no safe high key), the last range, or
                # too many failures in a row: stop this session for this pass.
                logger.exception("fluid_events: retention failed for one session; "
                                 "committed batches survive and other sessions will continue")
                break
        if session_failed:
            failures += 1
        elif pace is not None:
            # Only after its deltas are gone: a block is never opened to prune it.
            pack_log(idle.session_id, partial(_pack_step, idle), pace, counts["packed"])
    total, compacted = counts["pruned"], counts["compacted"]
    if packed := counts.get("packed"):
        if packed["blocks"] or packed["failed"]:
            logger.info(
                "fluid_events: packed %s rows of %s idle sessions into %s blocks, %.1f MB to %.1f MB%s",
                packed["rows"], packed["sessions"], packed["blocks"], packed["bytes_before"] / 1e6,
                packed["bytes_after"] / 1e6, f"; {packed['failed']} sessions failed" if packed["failed"] else "",
            )
    if failures:
        if maintain:
            raise RuntimeError(f"fluid event retention failed for {failures} session(s); "
                               f"pruned {total} rows and compacted {compacted} Usage snapshots "
                               "in committed batches; will retry next pass")
        raise RuntimeError(f"fluid delta pruning failed for {failures} session(s); "
                           f"pruned {total} rows in committed batches; will retry next pass")

    if total:
        logger.info(
            "fluid_events: pruned %s streaming-delta rows from sessions idle "
            "more than %s days",
            total,
            older_than_days,
        )
    if compacted:
        logger.info(
            "fluid_events: compacted %s Usage context snapshots from sessions idle "
            "more than %s days",
            compacted,
            older_than_days,
        )
    return counts


def _pack_step(idle: store.Idle) -> Optional[Packed]:
    """One block. Compressing it holds no connection, so the chat can change
    meanwhile; the second transaction checks that it did not."""
    with retention.get_db() as conn:
        cur = conn.cursor()
        set_timeout(cur)
        rows = store.next_rows(cur, idle)
    if rows is None:
        return None
    block = store.make_block(idle, rows)
    with retention.get_db() as conn:
        cur = conn.cursor()
        set_timeout(cur)
        return store.move_into_block(cur, idle, rows, block)

"""Server-Sent Events tail for the per-session event log (v2 core).

``GET /api/v1/sessions/{session_id}/events`` streams the append-only event log
(``app.db.session_events``) as SSE. It backfills from ``from_seq`` then tails
live, waking on gateway notifies (``app.core.event_gateway``) and falling back
to reading rows from its own cursor (``_tail_from_db``) on the keepalive timer,
so delivery never depends on LISTEN/NOTIFY being healthy.

Ordering is gap-free: the session's shared tail reader is subscribed *before*
backfill, so no event can slip between the backfill snapshot and the live tail,
and every frame is emitted in strictly increasing ``seq`` order (``cursor``
dedupes).

Live delivery is shared per session, not per client (:class:`_SessionTail`):
ONE reader per session does one read and one serialization per append batch and
fans the resulting frame text out to every subscriber. A client only emits a pushed batch when it continues exactly
where that client left off; anything else (a dropped batch, a late attach, a
degraded reader) falls back to reading from its own cursor, so the
"``seq > from_seq`` is gap- and duplicate-free" contract holds by construction.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import logging
import time
from typing import (
    Any,
    AsyncGenerator,
    AsyncIterator,
    Dict,
    Iterable,
    List,
    NamedTuple,
    Optional,
    Set,
    Tuple,
    Union,
)

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from starlette.requests import ClientDisconnect

from app.api.auth import require_auth
from app.api.sessions_helpers import require_transcript_session
from app.api.sse_utils import PassiveEventResponse, is_client_disconnect
from app.core.event_gateway import LOG_RECHECK, get_gateway
from app.core.history_backfill import ensure_backfilled
from app.core.mobile_tool_identity import request_principal
from app.core.transcript_replay import (
    _BACKFILL_CHUNK_BYTES as _BACKFILL_CHUNK_BYTES,
)
from app.core.transcript_replay import (
    _COALESCE_PROGRESS_ENV as _COALESCE_PROGRESS_ENV,
)
from app.core.transcript_replay import (
    _COALESCE_TYPES as _COALESCE_TYPES,
)
from app.core.transcript_replay import (
    _PROGRESS_STEP_KINDS as _PROGRESS_STEP_KINDS,
)
from app.core.transcript_replay import (
    _SLIM_USAGE_ENV as _SLIM_USAGE_ENV,
)
from app.core.transcript_replay import (
    _SUBAGENT_PROGRESS as _SUBAGENT_PROGRESS,
)
from app.core.transcript_replay import (
    _TOOL_INPUT_DELTA as _TOOL_INPUT_DELTA,
)
from app.core.transcript_replay import (
    _coalesce_deltas as _coalesce_deltas,
)
from app.core.transcript_replay import (
    _coalesce_progress as _coalesce_progress,
)
from app.core.transcript_replay import (
    _delta_field as _delta_field,
)
from app.core.transcript_replay import (
    merged_row_crosses_cursor,
)
from app.core.transcript_replay import (
    reader_epoch,
)
from app.core.transcript_replay import (
    _delta_key as _delta_key,
)
from app.core.transcript_replay import (
    _flush_pending as _flush_pending,
)
from app.core.transcript_replay import (
    _flush_pending_progress as _flush_pending_progress,
)
from app.core.transcript_replay import (
    _merged_progress_row as _merged_progress_row,
)
from app.core.transcript_replay import (
    _merged_row as _merged_row,
)
from app.core.transcript_replay import (
    _open_run as _open_run,
)
from app.core.transcript_replay import (
    _perf_switch_on as _perf_switch_on,
)
from app.core.transcript_replay import (
    _progress_text as _progress_text,
)
from app.core.transcript_replay import (
    _superseded_tool_input as _superseded_tool_input,
)
from app.core.transcript_replay import (
    _wire as _wire,
)
from app.db.session_events import (
    EMPTY_LOG_EPOCH,
    can_backfill_events,
    get_compaction_events_before,
    get_events,
    get_launches_before,
    get_log_check,
    get_reader_epoch,
    get_rewrite_token,
    get_max_seq,
    get_tail_window_start,
    get_tool_use_seqs,
    get_user_seq_for_turn,
    has_event_at,
)
from app.static_assets import accepts_gzip

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/sessions", tags=["Sessions"])

# Keepalive / poll cadence. Monkeypatched small in tests.
KEEPALIVE_SECONDS = 15.0

# Correctness re-sync cadence for a client whose live delivery is healthy (the
# gateway LISTEN connection is up AND this session's shared reader is running).
# The keepalive tick then costs a comment, not a DB read; the moment either
# health signal drops, every tick reconciles again.
LIVE_RESYNC_SECONDS = 120.0

# Per-client push queue depth. Frames are shared strings (one serialization,
# many references), so the real bound is on how far a slow client may lag before
# we stop buffering for it. Overflow is SAFE, not lossy: dropped batches leave a
# discontinuity the client detects and repairs with a read from its own cursor.
_TAIL_QUEUE_MAXSIZE = 64

_PAGE = 500

# The most turns one page of older history may ask for (``earlier_page``).
MAX_PAGE_TURNS = 120

# Streaming deltas are coalesced during backfill. A finished turn's
# assistant.thinking_delta / assistant.text_delta rows are the same text the
# client would concatenate anyway, so replaying them one frame at a time only
# costs bandwidth and repaints. Consecutive rows of the same delta type within
# one turn/run are merged into a single frame carrying the joined text. History
# is never dropped: every event still reaches the client, and the live tail
# (step 2) keeps streaming per-frame so typing still animates.
# Pure canonical helpers above are also used by the credential-free CPU child.


def _sdk_session_id(session_id: str) -> Optional[str]:
    """Return the app session's Fluid transcript id, if it has one."""
    try:
        from app.db import sessions as sessions_db

        row = sessions_db.get_session(session_id)
        sdk = (row or {}).get("sdk_session_id")
        return str(sdk) if sdk else None
    except Exception:
        logger.debug("sdk_session_id lookup failed for %s", session_id, exc_info=True)
        return None


def _compacted_replay_start(session_id: str) -> tuple[int, int, int]:
    """Return ``(first_kept_seq, elided_events, tier)`` or ``(0, 0, 0)``.

    Only a persisted, active-path, contiguous Fluid compacted prefix qualifies.
    Any mismatch between Fluid turns and app events fails closed to a full
    replay; sessions without compaction are never arbitrarily truncated.
    """
    sdk_session_id = _sdk_session_id(session_id)
    if not sdk_session_id:
        return 0, 0, 0
    try:
        from app.core.provider.fluid_transcript import (
            latest_compaction_boundary,
            looks_like_fluid_session_id,
        )

        if not looks_like_fluid_session_id(sdk_session_id):
            return 0, 0, 0
        boundary = latest_compaction_boundary(sdk_session_id)
        if boundary is None:
            return 0, 0, 0
        covered_turns = int(boundary.get("turns") or 0)
        retained_turn_id = boundary.get("first_retained_turn_id")
        if covered_turns <= 0 or not isinstance(retained_turn_id, str):
            return 0, 0, 0
        # Fluid TurnStarted persists the exact node -> durable turn-id bridge.
        # The app query selects that turn's FIRST message.user, so mid-turn steers
        # cannot become a replay boundary. Rewound/legacy logs fail closed.
        first_kept = get_user_seq_for_turn(session_id, retained_turn_id)
        if first_kept is None:
            return 0, 0, 0
        return first_kept, first_kept - 1, int(boundary.get("tier") or 0)
    except Exception:
        logger.debug(
            "compacted replay lookup failed for %s", session_id, exc_info=True
        )
        return 0, 0, 0


def _boundary_frame(
    session_id: str, first_kept_seq: int, elided_events: int, tier: int
) -> str:
    """Synthetic compaction marker; deliberately has no SSE ``id:`` line."""
    data = json.dumps(
        {
            "id": f"elided-{session_id}-{first_kept_seq}",
            "session_id": session_id,
            "type": "system.compaction_boundary",
            "subtype": "compact_boundary",
            "data": {
                "trigger": "compacted",
                "tier": tier,
                "elidedEvents": elided_events,
            },
            "seq": first_kept_seq - 1,
            "created_at": None,
        },
        default=str,
    )
    return f"event: system.compaction_boundary\ndata: {data}\n\n"


_TAIL_OPEN_ENV = "AI_SHUFFLE_PERF_TAIL_OPEN"


def _window_start_frame(session_id: str, start_seq: int) -> str:
    """Names the first seq of a load that starts at the newest turns.

    Everything before it was left out, not lost: a ``full`` load sends it.
    ``launches`` are the chats and agents started in that part, for the lists
    that must be complete (``get_launches_before``). No SSE ``id:``, so the
    reconnect cursor only moves on stored events.
    """
    launches = [_wire(row) for row in get_launches_before(session_id, start_seq)]
    data = json.dumps({"seq": start_seq, "launches": launches}, default=str)
    return f"event: window_start\ndata: {data}\n\n"


def _frame(row: Dict[str, Any]) -> str:
    wire = _wire(row)
    data = json.dumps(wire, default=str)
    return f"id: {row['seq']}\nevent: {row['event_type']}\ndata: {data}\n\n"


def _caught_up_frame(seq: int, epoch: str) -> str:
    data = json.dumps({"seq": seq, "epoch": epoch})
    return f"event: caught_up\ndata: {data}\n\n"


#: So many rows at once are not live typing but a backlog (another worker's
#: chat after an absence). An open chat then shows them in one step: they go
#: out between this frame and the next ``caught_up``.
_BULK_ROWS = 50
_CATCHING_UP_FRAME = "event: catching_up\ndata: {}\n\n"


def _reset_frame(reason: str, epoch: str) -> str:
    data = json.dumps({"reason": reason, "epoch": epoch})
    return f"event: reset\ndata: {data}\n\n"


# ---------------------------------------------------------------------------
# Shared per-session tail reader
#
# One reader per session, not per client: it holds the session's ONLY gateway
# subscription, turns each notify tick into a single ``get_events`` read plus a
# single ``_frame`` serialization pass, and publishes the resulting text to
# every attached client.
#
# Safety of the pushed path — a batch is emitted by a client ONLY when
# ``batch.prev_seq`` equals that client's own cursor, i.e. the batch starts
# exactly where the client stopped. Rows inside a batch come from one
# ``get_events`` call in ``seq ASC`` order, and the reader advances its cursor
# to the last row it published, so consecutive batches chain end-to-end. Any
# other case — a batch dropped by queue overflow, a client that attached
# mid-flight, a reader that died — leaves ``prev_seq != cursor``, and the client
# repairs it by reading from its own cursor instead of trusting the push. A
# pushed row can therefore never arrive out of order, be skipped, or be
# duplicated: when in doubt we read.
# ---------------------------------------------------------------------------


class _TailBatch(NamedTuple):
    """One published batch: the cursor it continues from and its frames."""

    prev_seq: int
    last_seq: int
    frames: Tuple[Tuple[int, str], ...]
    epoch: Optional[str] = None
    # The reader goes on at once with another batch.
    more: bool = False


# Pushed into the reader's gateway queue to force a read pass (cursor seeding).
_KICK = object()


class _TailLogCheck(NamedTuple):
    epoch: str
    # Set when the reader's cursor row is gone under an unchanged epoch: a
    # mirror replaced the held fragments of a merged run (#1278). Every
    # client reloads instead of being sent the merged row after them.
    reset: Optional[str] = None


class _TailSubscriber:
    """One connected SSE client's slot on a session's shared reader."""

    __slots__ = ("queue",)

    def __init__(self) -> None:
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=_TAIL_QUEUE_MAXSIZE)


class _SessionTail:
    """The shared reader for one session. Created with its first client."""

    def __init__(self, session_id: str, loop: asyncio.AbstractEventLoop) -> None:
        self.session_id = session_id
        self.loop = loop
        self.closed = False
        # True only while the reader task is actually running; a client that
        # sees False keeps reconciling on every keepalive tick.
        self.alive = False
        self._subs: Set[_TailSubscriber] = set()
        # Cursor of the last row published. ``None`` until seeded (see _seed).
        self._cursor: Optional[int] = None
        self._hint: Optional[int] = None
        self._epoch: Optional[str] = None
        self._needs_log_check = False
        self._gateway = get_gateway()
        self._queue = self._gateway.subscribe(session_id)
        self._task = loop.create_task(self._run())
        # Fire-and-forget: teardown cancels it, and a destroy-pending warning on
        # loop shutdown would be pure noise.
        self._task._log_destroy_pending = False  # type: ignore[attr-defined]

    # -- subscriber bookkeeping ------------------------------------------
    def attach(self) -> _TailSubscriber:
        sub = _TailSubscriber()
        self._subs.add(sub)
        return sub

    def detach(self, sub: _TailSubscriber) -> None:
        self._subs.discard(sub)
        if not self._subs:
            self.close()

    def close(self) -> None:
        """Drop the gateway subscription and stop the reader (idempotent).

        The unsubscribe is SYNCHRONOUS — the last client's teardown must leave
        no gateway registration behind even if the cancelled task has not been
        scheduled yet.
        """
        if self.closed:
            return
        self.closed = True
        self.alive = False
        if _tails.get(self.session_id) is self:
            _tails.pop(self.session_id, None)
        try:
            self._gateway.unsubscribe(self.session_id, self._queue)
        except Exception:  # noqa: BLE001 — teardown must never raise
            logger.debug(
                "SSE tail unsubscribe failed for %s", self.session_id, exc_info=True
            )
        try:
            self._task.cancel()
        except RuntimeError:
            pass  # the reader's loop is already closed — nothing left to stop

    def note_cursor(self, cursor: int, epoch: Optional[str] = None) -> None:
        """Seed the reader from a client that just finished its backfill.

        The reader must not start at the CURRENT tail: an event appended between
        that client's last backfill page and the reader's first pass would then
        never be pushed. It must not blindly trust the client either
        (``from_seq`` is caller-supplied). It therefore starts at
        ``min(hint, get_max_seq)`` — never above the real tail, never above what
        a connected client has already been sent.
        """
        if self._cursor is not None or self.closed:
            return
        self._hint = cursor if self._hint is None else min(self._hint, cursor)
        if self._epoch is None:
            self._epoch = epoch
        self._kick()

    def _kick(self) -> None:
        try:
            self._queue.put_nowait(_KICK)
        except Exception:  # noqa: BLE001
            logger.debug("SSE tail kick failed for %s", self.session_id, exc_info=True)

    # -- reader ------------------------------------------------------------
    async def _run(self) -> None:
        self.alive = True
        try:
            while True:
                item = await self._queue.get()
                force, max_seq, recheck_log = self._drain_ticks(item)
                self._needs_log_check = self._needs_log_check or recheck_log
                if self._cursor is None:
                    if self._hint is None or not await self._seed():
                        continue
                if self._needs_log_check:
                    # Keep hints received while the first client's backfill was
                    # still running; it has not seeded our cursor/epoch yet.
                    self._needs_log_check = False
                    current_epoch, present = await asyncio.to_thread(
                        get_log_check, self.session_id, self._cursor)
                    if not (self._epoch == EMPTY_LOG_EPOCH and self._cursor == 0):
                        # Known prefixes must invalidate, even before seeding.
                        # An empty log stays provisional: this probe can race
                        # replacement before the first batch is actually read.
                        gone = (current_epoch == self._epoch and self._cursor > 0
                                and not present)
                        self._publish(_TailLogCheck(current_epoch, "cursor" if gone else None))
                        if current_epoch != self._epoch or gone:
                            self.close()
                            return
                elif not force and max_seq <= self._cursor:
                    # A bare/local duplicate wake is still free of DB probes.
                    continue
                await self._read_and_publish()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — a reader bug must not wedge clients
            logger.warning(
                "SSE tail reader failed for %s — clients fall back to polling",
                self.session_id, exc_info=True,
            )
        finally:
            self.alive = False
            # Wake every client so it reconciles from the database immediately
            # rather than waiting out a keepalive interval.
            self._publish(None)

    def _drain_ticks(self, item: Any) -> Tuple[bool, int, bool]:
        """Collapse ticks without losing a mirrored-log identity check."""
        recheck_log = item is LOG_RECHECK
        force = item is _KICK or recheck_log
        max_seq = 0 if force else int(item)
        while True:
            try:
                nxt = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if nxt is _KICK or nxt is LOG_RECHECK:
                force = True
                recheck_log = recheck_log or nxt is LOG_RECHECK
            else:
                max_seq = max(max_seq, int(nxt))
        return force, max_seq, recheck_log

    async def _seed(self) -> bool:
        try:
            db_max = await asyncio.to_thread(get_max_seq, self.session_id)
        except Exception:  # noqa: BLE001 — retry on the next tick
            logger.debug(
                "SSE tail seed read failed for %s", self.session_id, exc_info=True
            )
            return False
        self._cursor = min(int(self._hint or 0), int(db_max))
        return True

    async def _read_and_publish(self) -> None:
        """ONE read + ONE serialization per batch, fanned out to every client."""
        more = False
        while True:
            cursor = int(self._cursor or 0)
            # Before the rows: a rewrite between the reads then costs a reload,
            # where the other order would name the old log as rewritten.
            token = await asyncio.to_thread(get_rewrite_token, self.session_id) if cursor == 0 else None
            rows = await asyncio.to_thread(get_events, self.session_id, cursor, _PAGE)
            if not rows:
                if more:  # a full page was the last one after all
                    self._publish(_TailBatch(cursor, cursor, (), self._epoch))
                return
            if merged_row_crosses_cursor(rows, cursor):
                # Same read as the rows below: a merge that landed after the
                # last check still cannot be sent on top of its own fragments.
                self.reset_clients(self._epoch or EMPTY_LOG_EPOCH)
                return
            frames = tuple(
                (row["seq"], _frame(row)) for row in rows if row["seq"] > cursor
            )
            if not frames:
                return
            if cursor == 0:
                # The prefix batch itself establishes identity, never a probe
                # from before or after this read.
                self._epoch = reader_epoch(str(rows[0]["id"]), token)
            self._cursor = frames[-1][0]
            more = len(rows) >= _PAGE
            self._publish(_TailBatch(cursor, frames[-1][0], frames, self._epoch, more))
            if not more:
                return

    def reset_clients(self, epoch: str) -> None:
        """The rows behind every client's cursor changed: all of them reload."""
        self._publish(_TailLogCheck(epoch, "cursor"))
        self.close()

    def _publish(self, batch: Optional[Union[_TailBatch, _TailLogCheck]]) -> None:
        for sub in list(self._subs):
            try:
                sub.queue.put_nowait(batch)
            except asyncio.QueueFull:
                # Safe by construction: the drop breaks batch continuity, and
                # the client repairs that with a read from its own cursor.
                logger.debug(
                    "SSE tail subscriber lagging on %s — dropped a batch",
                    self.session_id,
                )


# session_id -> the live reader for it. Only ever touched from the event loop.
_tails: Dict[str, _SessionTail] = {}


def _acquire_tail(session_id: str) -> _SessionTail:
    """Return this session's reader, creating it for the first client."""
    loop = asyncio.get_running_loop()
    tail = _tails.get(session_id)
    if tail is not None and (tail.closed or tail.loop is not loop):
        # A reader left behind by another (or a finished) event loop — e.g.
        # between tests. Release its gateway registration and start fresh.
        tail.close()
        tail = None
    if tail is None:
        tail = _SessionTail(session_id, loop)
        _tails[session_id] = tail
    return tail


def _push_delivery_healthy(tail: _SessionTail) -> bool:
    """True when live delivery can be trusted without a per-tick DB read."""
    try:
        return tail.alive and not tail.closed and get_gateway().is_connected()
    except Exception:  # noqa: BLE001
        return False


class _CursorCrossed(Exception):
    """A merged row just read restates text this client was already sent."""


async def _replay_from(
    session_id: str, from_seq: int, until: Optional[int] = None
) -> AsyncIterator[Tuple[int, str]]:
    """Yield ``(seq, frame)`` for the backfill, coalescing streaming deltas."""
    async for row in _replay_rows(session_id, from_seq, until):
        yield row["seq"], _frame(row)


async def _replay_rows(
    session_id: str, from_seq: int, until: Optional[int] = None
) -> AsyncIterator[Dict[str, Any]]:
    """The backfill's rows past ``from_seq``, and before ``until`` when given."""
    pending: List[Optional[Dict[str, Any]]] = [None]
    coalesce_progress = _perf_switch_on(_COALESCE_PROGRESS_ENV)
    progress_pending: List[Optional[Dict[str, Any]]] = [None]

    def _rows(rows: Iterable[Dict[str, Any]]) -> Iterable[Dict[str, Any]]:
        return _coalesce_progress(rows, progress_pending) if coalesce_progress else rows

    # Looked up once, at the first tool.input_delta, from just before it: a
    # log without tool-argument deltas never pays for the lookup.
    tool_uses: Optional[Dict[Tuple[Any, str], int]] = None
    page_from = from_seq
    while True:
        page = await asyncio.to_thread(get_events, session_id, page_from, _PAGE)
        if merged_row_crosses_cursor(page, page_from):
            raise _CursorCrossed
        more = len(page) == _PAGE
        if until is not None and page and page[-1]["seq"] >= until:
            page = [row for row in page if row["seq"] < until]
            more = False
        if tool_uses is None:
            first_delta = next(
                (r["seq"] for r in page if r.get("event_type") == _TOOL_INPUT_DELTA),
                None,
            )
            if first_delta is not None:
                try:
                    tool_uses = await asyncio.to_thread(
                        get_tool_use_seqs, session_id, first_delta - 1
                    )
                except Exception:  # noqa: BLE001 — replay every delta instead
                    logger.debug(
                        "tool.use lookup failed for %s", session_id, exc_info=True
                    )
                    tool_uses = {}
        for row in _rows(_coalesce_deltas(page, pending, tool_uses)):
            yield row
        if page:
            page_from = page[-1]["seq"]
        if not more:
            break
    for row in _rows(_flush_pending(pending)):
        yield row
    for row in _flush_pending_progress(progress_pending):
        yield row


async def _tail_from_db(
    session_id: str, from_seq: int
) -> AsyncIterator[Tuple[int, str, str]]:
    """Yield ``(seq, frame, row_id)`` past ``from_seq`` — the read path.

    The correctness fallback for the pushed path (and the whole delivery path
    while the gateway is down). Deliberately NOT coalesced: the live tail
    streams per-frame so typing animates.
    """
    cursor = from_seq
    while True:
        page = await asyncio.to_thread(get_events, session_id, cursor, _PAGE)
        if not page:
            return
        if merged_row_crosses_cursor(page, cursor):
            raise _CursorCrossed
        for row in page:
            if row["seq"] > cursor:
                yield row["seq"], _frame(row), str(row["id"])
                cursor = row["seq"]
        if len(page) < _PAGE:
            return


def _resume_check(
    session_id: str, from_seq: int, epoch: Optional[str]
) -> Tuple[str, Optional[str]]:
    """Return ``(current_epoch, reset_reason)`` for connect or reconciliation.

    A resume (``from_seq > 0``) that names the epoch it was served from is
    reset when that log is gone (``"epoch"``: cleared or rewritten), or when
    the row at its cursor no longer exists (``"cursor"``: delta compaction
    merged the run the cursor sat inside, so resuming would repeat text).
    Without an epoch the caller is an older client and is served as before.
    """
    current = get_reader_epoch(session_id)
    if from_seq > 0 and epoch:
        if epoch != current:
            return current, "epoch"
        if not has_event_at(session_id, from_seq):
            return current, "cursor"
    return current, None


async def event_stream(
    session_id: str, from_seq: int = 0, epoch: Optional[str] = None,
    tail_only: bool = False, full: bool = False,
):
    """Yield SSE frames for a session: backfill from ``from_seq``, then tail.

    Module-level (rather than a closure in the endpoint) so tests can consume
    the stream directly — ASGI test transports buffer the whole response and
    cannot read a never-ending SSE body incrementally.

    ``epoch`` is the log epoch the client's cursor came from (the last
    ``caught_up``). When it no longer matches, the stream opens with
    ``event: reset`` and continues as a fresh ``from_seq=0`` load.

    ``tail_only`` lets a fresh load of a long chat start at its newest turns.
    The stream then opens with ``event: window_start``. Everything after that
    is the ordinary feed from there to the end of the log, so the client's
    fold of it is one fold. When no turn is a safe start, every event is sent:
    a compaction never leaves out what the window decided to include. A resume
    ignores the option.

    ``full`` asks a fresh load for every stored event: no window, and no
    compacted prefix left out either.
    """
    # Attach to the session's shared reader FIRST so no event can fall between
    # the backfill snapshot and the live tail.
    tail = _acquire_tail(session_id)
    sub = tail.attach()
    start_time = time.monotonic()
    cursor = from_seq
    logger.info(
        "SSE feed connected: session=%s from_seq=%s", session_id, from_seq
    )
    try:
        # 0. Log epoch. Read BEFORE the backfill, so a clear that lands while
        #    it runs leaves caught_up with the old epoch and the next resume
        #    is reset rather than trusted.
        log_epoch, reset_reason = await asyncio.to_thread(
            _resume_check, session_id, from_seq, epoch
        )
        if reset_reason:
            yield _reset_frame(reset_reason, log_epoch)
            logger.info(
                "SSE feed reset: session=%s from_seq=%s reason=%s",
                session_id, from_seq, reset_reason,
            )
            from_seq = cursor = 0

        # Historical resumes may have no terminal task frame, even though the
        # durable registry says killed. Repair before replay/caught_up so reload
        # cannot resurrect them. Also covers reconnects with cached stale rows.
        from app.core.task_replay import reconcile_task_replay

        await reconcile_task_replay(session_id)

        # Replay stats for the fresh-load log line below.
        frames_sent = 0
        bytes_sent = 0
        elided = 0

        # 1. A fresh load starts after the latest SAFE compacted prefix.  A
        #    reconnect keeps its own cursor and must never apply fresh-load
        #    elision.  The synthetic marker has no SSE id, so reconnect state is
        #    still advanced only by real persisted events.
        if cursor == 0 and not full:
            # A newest-turns load is decided once, by what is safe to show alone.
            # A compaction must not move that start later: the turns it would
            # drop can own running work, and its cut can fall inside a turn. No
            # safe start means the whole log.
            by_window = tail_only and _perf_switch_on(_TAIL_OPEN_ENV)
            first_kept, elided_events, tier = (0, 0, 0) if by_window else await asyncio.to_thread(
                _compacted_replay_start, session_id
            )
            window_start = await asyncio.to_thread(
                get_tail_window_start, session_id
            ) if by_window else None
            if window_start is not None:
                yield await asyncio.to_thread(
                    _window_start_frame, session_id, window_start
                )
                cursor = window_start - 1
            elif first_kept > 0:
                # Compaction rewrites the model's view, not its audit trail.
                # Replay durable cards in sequence before the synthetic prefix
                # marker; never move old rows to new seqs or duplicate them in
                # the retained tail. Reconnects still use their ordinary cursor.
                audit_rows = await asyncio.to_thread(
                    get_compaction_events_before, session_id, first_kept
                )
                for row in audit_rows:
                    frame = _frame(row)
                    yield frame
                    frames_sent += 1
                    bytes_sent += len(frame)
                frame = _boundary_frame(
                    session_id, first_kept, elided_events, tier
                )
                yield frame
                frames_sent += 1
                bytes_sent += len(frame)
                elided = elided_events
                cursor = first_kept - 1

        # Consecutive historical streaming deltas remain coalesced into one
        # frame per run (see ``_replay_from``).
        async for seq, frame in _replay_from(session_id, cursor):
            yield frame
            cursor = seq
            frames_sent += 1
            bytes_sent += len(frame)

        # 1a. Cancellation is durable but has no transcript row. A cancellation-
        #     only log still needs legacy history, including on a reconnect that
        #     has already seen that prefix. Probe only event types, not history;
        #     the backfill writer rechecks under the counter lock. New history
        #     appends AFTER the current cursor, so normal replay serves it once.
        if await asyncio.to_thread(can_backfill_events, session_id, allow_empty=from_seq == 0):
            await ensure_backfilled(session_id)
            async for seq, frame in _replay_from(session_id, cursor):
                yield frame
                cursor = seq
                frames_sent += 1
                bytes_sent += len(frame)

        # Seed the shared reader from this client's post-backfill cursor, so the
        # very next append is pushed rather than waited for.
        if log_epoch == EMPTY_LOG_EPOCH and cursor > 0:
            # The log was empty when we looked and has rows now (a first turn,
            # or the legacy seed above). Every row sent belongs to the new log,
            # so name it; otherwise the next resume would be reset for nothing.
            log_epoch = await asyncio.to_thread(get_reader_epoch, session_id)
        tail.note_cursor(cursor, log_epoch)

        # 1b. Catch-up sentinel: mark the history/live boundary so the client can
        #     paint the whole backfilled transcript in ONE batch instead of
        #     repainting per backfilled frame. Carries no ``id:`` line, so it does
        #     not advance the reconnect cursor (``lastSeq``); it re-arms per connect
        #     (a near-empty reconnect backfill just folds once). ``epoch`` names
        #     the log the client's cursor now belongs to.
        if from_seq == 0:
            # Logged before the yield: a client that disconnects on caught_up
            # would otherwise skip it.
            logger.info(
                "SSE feed replay: session=%s frames=%d bytes=%d elided=%d "
                "caught_up_ms=%.0f",
                session_id, frames_sent, bytes_sent, elided,
                (time.monotonic() - start_time) * 1000,
            )
        yield _caught_up_frame(cursor, log_epoch)

        # 2. Live tail. Steady state is a pushed batch from the session's shared
        #    reader — no DB work per client. Everything else (a discontinuity, a
        #    degraded reader, a dead gateway, the periodic re-sync) reconciles by
        #    reading from this client's own cursor.
        resync_at = time.monotonic() + LIVE_RESYNC_SECONDS
        bulk = False  # between ``catching_up`` and its ``caught_up``
        while True:
            timed_out = False
            item: Any = None
            try:
                item = await asyncio.wait_for(
                    sub.queue.get(), timeout=KEEPALIVE_SECONDS
                )
            except asyncio.TimeoutError:
                timed_out = True

            reconcile = False
            if isinstance(item, _TailLogCheck):
                if log_epoch == EMPTY_LOG_EPOCH and cursor == 0:
                    # No prefix to invalidate yet. Only actual row delivery
                    # can choose this empty stream's identity.
                    continue
                if item.epoch != log_epoch:
                    # The shared reader may have probed the log before this
                    # client's own read moved it to a newer one. Only the
                    # database decides: a stale probe never resets a current
                    # client, and the reader's close still rejoins it.
                    checked_epoch, reset = await asyncio.to_thread(
                        _resume_check, session_id, cursor, log_epoch
                    )
                    if reset or checked_epoch != log_epoch:
                        yield _reset_frame(reset or "epoch", checked_epoch)
                        return
                    continue
                if item.reset:
                    yield _reset_frame(item.reset, item.epoch)
                    return
                continue
            if isinstance(item, _TailBatch):
                if item.prev_seq == 0 and item.epoch:
                    if log_epoch == EMPTY_LOG_EPOCH and cursor == 0:
                        log_epoch = item.epoch
                    elif item.epoch != log_epoch:
                        yield _reset_frame("epoch", item.epoch)
                        return
                if item.prev_seq == cursor:
                    # Continues exactly where we stopped: emit as-is.
                    if not bulk and len(item.frames) >= _BULK_ROWS:
                        bulk = True
                        yield _CATCHING_UP_FRAME
                    if bulk:
                        if item.frames:
                            yield "".join(frame for _, frame in item.frames)
                            cursor = item.last_seq
                        if not item.more:
                            bulk = False
                            yield _caught_up_frame(cursor, log_epoch)
                    else:
                        for seq, frame in item.frames:
                            yield frame
                            cursor = seq
                elif item.last_seq > cursor:
                    # Discontinuity (dropped batch / late attach): never guess.
                    reconcile = True
                # else: wholly-seen batch — drop it.
            elif not timed_out:
                # ``None`` marker: the shared reader stopped.
                reconcile = True

            now = time.monotonic()
            if timed_out:
                reconcile = bulk or now >= resync_at or not _push_delivery_healthy(tail)
            elif now >= resync_at:
                reconcile = True

            if not reconcile:
                if timed_out:
                    yield ": keepalive\n\n"
                continue

            # The shared reader closed under us: its log was replaced (a clear,
            # a mirror rewrite) while this client was already on the new log,
            # so the epoch check had nothing to reset here. Staying on a dead
            # reader would leave only the keepalive poll, so move to a fresh
            # one first, attached BEFORE the read below like on connect, and
            # seed it from this client's cursor after.
            rejoined = False
            if tail.closed:
                tail.detach(sub)
                tail = _acquire_tail(session_id)
                sub = tail.attach()
                rejoined = True

            # Correctness fallback if a mirror replacement's NOTIFY was lost,
            # or a slow consumer dropped its identity marker. Never reconcile
            # from an old cursor into a different log, even if the new head grew.
            checked_epoch, reset = await asyncio.to_thread(
                _resume_check, session_id, cursor, log_epoch
            )
            if reset:
                yield _reset_frame(reset, checked_epoch)
                return
            if log_epoch != EMPTY_LOG_EPOCH:
                log_epoch = checked_epoch
            wrote = False
            if not bulk and await asyncio.to_thread(get_max_seq, session_id) - cursor >= _BULK_ROWS:
                bulk = True
                yield _CATCHING_UP_FRAME
            async for seq, frame, row_id in _tail_from_db(session_id, cursor):
                if log_epoch == EMPTY_LOG_EPOCH and cursor == 0:
                    log_epoch = row_id
                yield frame
                cursor = seq
                wrote = True
            if bulk:
                bulk = False
                yield _caught_up_frame(cursor, log_epoch)
            if rejoined:
                tail.note_cursor(cursor, log_epoch)
            resync_at = time.monotonic() + LIVE_RESYNC_SECONDS
            if timed_out and not wrote:
                yield ": keepalive\n\n"
    except _CursorCrossed:
        # The resume/replay half of the reader's check: the client reloads.
        yield _reset_frame("cursor", log_epoch)
    except (asyncio.CancelledError, ClientDisconnect, BaseExceptionGroup) as exc:
        # A normal SSE client disconnect must end the stream cleanly, NOT bubble
        # a cancellation out of the generator where it collapses into an anyio
        # ExceptionGroup and surfaces as an unhandled 500 through the
        # BaseHTTPMiddleware stack. Anything that is not a pure
        # disconnect/cancellation is re-raised unchanged.
        if not is_client_disconnect(exc):
            raise
        logger.debug(
            "SSE event stream closed (client disconnect) for session %s", session_id
        )
    finally:
        logger.info(
            "SSE feed disconnected: session=%s last_seq=%s duration=%.1fs",
            session_id,
            cursor,
            time.monotonic() - start_time,
        )
        tail.detach(sub)


async def _batch_backfill(frames: AsyncGenerator[str, None]) -> AsyncIterator[str]:
    """Join backfill frames into large chunks; pass the live tail through.

    Frames are buffered until the ``caught_up`` sentinel (sent with them) or
    about ``_BACKFILL_CHUNK_BYTES``, whichever comes first. From caught_up on,
    each chunk goes out as-is so live typing still animates frame by frame.
    A ``reset`` goes out on its own at once: the client drops the connection
    and restarts the moment it sees one, so the fresh load behind it would
    only delay that.
    """
    buf: List[str] = []
    size = 0
    live = False
    try:
        async for chunk in frames:
            if live:
                yield chunk
                continue
            buf.append(chunk)
            size += len(chunk)
            live = chunk.startswith("event: caught_up")
            if live or size >= _BACKFILL_CHUNK_BYTES or chunk.startswith("event: reset"):
                yield "".join(buf)
                buf = []
                size = 0
        # The inner stream only ends when the client has gone, so anything
        # still buffered has nobody to go to.
    finally:
        await frames.aclose()


@router.get("/{session_id}/events")
async def stream_session_events(
    request: Request,
    session_id: str,
    from_seq: int = 0,
    epoch: Optional[str] = None,
    tail: bool = False,
    full: bool = False,
    token: str = Depends(require_auth),
):
    """Stream the session event log as SSE, backfilling from ``from_seq``.

    ``epoch`` is the log epoch from the client's last ``caught_up``; a resume
    whose epoch is stale gets ``event: reset`` and a full reload.
    ``tail=1`` opens a long chat at its newest turns, ``full=1`` sends every
    event even when the chat was compacted (``event_stream``).
    """
    await require_transcript_session(request, session_id)
    from app.network import transcripts
    # Opened before its transcript arrived on a worker that just joined a
    # network: copy it next. Its events stream in as they are applied.
    await asyncio.to_thread(transcripts.prioritise, session_id)
    headers = {
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
    }
    if from_seq == 0:
        # A first load can drop before its caught_up. Naming the log here lets
        # that resume be checked like any other. A log rewritten before the
        # first row is read costs one extra reload, never a missed reset.
        named = await asyncio.to_thread(get_reader_epoch, session_id)
        if named.isascii():
            headers["X-Log-Epoch"] = named
    return PassiveEventResponse(
        _batch_backfill(event_stream(session_id, from_seq, epoch, tail, full)),
        media_type="text/event-stream",
        headers=headers,
        principal=await asyncio.to_thread(request_principal, request),
    )


async def earlier_page(
    session_id: str, before: int, turns: Optional[int] = None
) -> Dict[str, Any]:
    """The stored events of the turns in front of event ``before``.

    A chat opened at its newest turns (``window_start``) reads backwards with
    this, one page at a time. ``start`` is the first seq the reader then holds,
    or ``None`` once nothing older is left, and ``launches`` are the chats and
    agents started before it. The events are exactly those a ``full`` replay
    sends for the same range.
    """
    epoch = await asyncio.to_thread(get_reader_epoch, session_id)
    start = await asyncio.to_thread(get_tail_window_start, session_id, before, turns)
    launches = await asyncio.to_thread(get_launches_before, session_id, start) if start else []
    rows = [row async for row in _replay_rows(session_id, (start or 1) - 1, before)]
    # A log replaced while it was read would be a mix of two.
    if await asyncio.to_thread(get_reader_epoch, session_id) != epoch:
        raise _CursorCrossed
    return {
        "start": start,
        "epoch": epoch,
        "launches": [_wire(row) for row in launches],
        "events": [_wire(row) for row in rows],
    }


def _encode_page(page: Dict[str, Any], gzipped: bool) -> bytes:
    body = json.dumps(page, default=str).encode()
    return gzip.compress(body, 4) if gzipped else body


@router.get("/{session_id}/events/earlier")
async def read_earlier_events(
    request: Request,
    session_id: str,
    before: int = Query(ge=1),
    turns: Optional[int] = Query(None, ge=1, le=MAX_PAGE_TURNS),
    token: str = Depends(require_auth),
):
    """One page of a long chat's older turns, read backwards from ``before``."""
    await require_transcript_session(request, session_id)
    try:
        page = await earlier_page(session_id, before, turns)
    except _CursorCrossed:
        raise HTTPException(409, "The conversation was replaced while it was read") from None
    gzipped = accepts_gzip(request.headers.get("accept-encoding", ""))
    return Response(
        await asyncio.to_thread(_encode_page, page, gzipped),
        media_type="application/json",
        headers={"Cache-Control": "no-store", "Vary": "Accept-Encoding",
                 **({"Content-Encoding": "gzip"} if gzipped else {})},
    )

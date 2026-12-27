"""Peer delivery over the worker API, and the loops that drive it.

The sync loop keeps one ``PeerLink`` per active member with a known
endpoint. Each pass, for every reachable peer:

    1. get (or reuse) a device token with a signed challenge
    2. ``exchange``: send our watermarks, receive what we lack, learn theirs
    3. push what the peer lacks from our log (any origin, forwarded verbatim)

A pass runs immediately after a local write (``engine.kick``), so two workers
on a LAN converge within a couple of seconds. When nothing happens the wait
grows from ``SYNC_IDLE_SECONDS`` to ``SYNC_IDLE_MAX_SECONDS``. The scanner publishes rows domain code changed
without calling ``engine.record`` itself.

Restore-from-backup detection: when a peer's watermark for our current
incarnation is ahead of our own log, our sequence went backwards. The device
moves to a new incarnation and starts a fresh stream.
"""
from __future__ import annotations

import asyncio
import contextvars
import functools
import json
import logging
import os
import random
import threading
import time
from contextlib import nullcontext
from typing import Any, Awaitable, Callable, ContextManager, Dict, Iterable, List, Mapping, NamedTuple, Optional, Sequence

import httpx
import psycopg2

from app.core.config import settings
from app.db import network as store
from app.network import catalog, catch_up as catch_up_mod, engine, identity as identity_mod, lan, membership, policy
from app.network import tokens, transcripts
from app.network.crypto import CryptoError
from app.network.endpoints import dial_endpoints, known_endpoints, peer_endpoints, validate_endpoints
from app.network.envelope import Envelope

logger = logging.getLogger(__name__)

SYNC_IDLE_SECONDS = 10.0
# Each quiet pass doubles the wait up to this; any activity or wake resets it.
# It stays well inside ONLINE_WINDOW_SECONDS so connected peers still read as online.
SYNC_IDLE_MAX_SECONDS = 40.0
SYNC_ACTIVE_SECONDS = 1.0
# A peer that does not answer is retried after an exponentially growing,
# jittered wait (half fixed, half random) of at most this long. A success,
# a change of its addresses or of the membership ends the wait.
PEER_BACKOFF_BASE_SECONDS = 2.0
PEER_BACKOFF_MAX_SECONDS = 900.0
SCAN_INTERVAL_SECONDS = 2.0
# An urgent wake interrupts the idle rest, then collects a fixed window of
# writes. Later writes never extend it; even continuous wakes leave some rest.
SCAN_WAKE_DEBOUNCE_SECONDS = 0.1
# While a transcript backlog remains, the scanner rests as long as the pass
# took (at least this long, at most SCAN_INTERVAL_SECONDS): about half its
# time publishing instead of a third, and never back to back (#1978).
SCAN_BACKLOG_REST_SECONDS = 0.5
SCAN_IDLE_MAX_SECONDS = 60.0
# Past this many dirty sessions in one burst, a catalog wake reconciles the
# whole catalog instead of listing ids.
SCAN_DIRTY_SESSIONS_MAX = 128
PRESENCE_INTERVAL_SECONDS = 300.0
ONLINE_WINDOW_SECONDS = 90
BATCH_LIMIT = 500
REQUEST_TIMEOUT = 15.0
STATE_REQUEST_TIMEOUT = 120.0  # Older inviters still capture inside the request.
STATE_PREPARE_SECONDS = 30 * 60.0
STATE_POLL_SECONDS = 1.0
STATE_POLL_MAX_SECONDS = 10.0
# A regular pass keeps pulling full batches for this long before it pushes.
SYNC_PULL_SECONDS = 3.0
# And pushes full batches for this long. A longer push ends there and the next
# pass, which follows at once, continues it (``PeerLink._push_resume``): the
# peer's pull, its contact time and its fresh watermarks get a turn in between
# instead of waiting behind a backlog that takes minutes to deliver.
SYNC_PUSH_SECONDS = 5.0
# Peers sync side by side, so a slow or unreachable one does not delay the
# rest (``sync_pass``). This is how long the sync loop waits for the passes it
# started. One that takes longer carries on in the background while the loop
# serves the other peers; it wakes the loop when it has something to follow up.
SYNC_PASS_WAIT_SECONDS = 1.0
# A batch this worker handed a peer on that peer's own pull counts as on its
# way for this long. Our push skips it, and stands down while the peer is
# still draining a backlog: a returning peer otherwise got, and applied, all
# of it twice. A peer that does not pull again in this time is pushed to.
PEER_PULL_SECONDS = 5.0
# A peer this far behind (``catch_up.wanted``) fetches what changed instead of
# being sent every operation. A push waits this long for it to ask, then
# delivers the same answers itself (``PeerLink._deliver_catch_up``): a peer that
# we reach but that cannot reach us has no other way.
CATCH_UP_PUSH_WAIT_SECONDS = 3.0
# Ask again after a catch-up failed: this long, doubling up to the limit. After
# this many failures in a row a gap in the log takes the full state copy.
CATCH_UP_RETRY_SECONDS = 5.0
CATCH_UP_RETRY_MAX_SECONDS = 60.0
CATCH_UP_ATTEMPTS = 3
# Catch-ups in one pass; whatever is still missing then goes by operations.
CATCH_UP_PER_PASS = 3
# A connection that ended before the answer, unlike a refused or slow one.
DROPPED_ERRORS = (httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError)
# A link's last sync pass (``PeerLink.last_pass``) and how long each outcome
# keeps counting for ``caught_up_since_start``: a connected peer is passed at
# least every SYNC_IDLE_MAX_SECONDS, an offline one retried within
# PEER_BACKOFF_MAX_SECONDS.
PASS_CURRENT, PASS_BEHIND, PASS_OFFLINE = "current", "behind", "offline"
PASS_FRESH_SECONDS = {PASS_CURRENT: 120.0, PASS_OFFLINE: PEER_BACKOFF_MAX_SECONDS + 300.0}
# ``caught_up_since_start`` runs every 15 seconds (the snooze sweep). Between
# two calls, a wall-clock gap over RESUME_GAP_SECONDS, or wall time running
# RESUME_DRIFT_SECONDS ahead of awake time (``_awake_seconds``, which stops in a
# suspend), means the machine slept: passes started before then no longer
# count. A false alarm (a stalled loop, a clock step) only defers wakes to the
# next pass.
RESUME_GAP_SECONDS = 45.0
RESUME_DRIFT_SECONDS = 5.0
_gate_checked_at: Optional[tuple[float, float]] = None  # (wall, awake)
_resumed_at = 0.0


def _windows_awake_clock():
    """Windows' interrupt time without time spent asleep, or None elsewhere.

    Python's monotonic clock on Windows keeps counting through a suspend;
    ``QueryUnbiasedInterruptTime`` (100 ns units) does not.
    """
    if os.name != "nt":
        return None
    try:
        import ctypes
        query = ctypes.windll.kernel32.QueryUnbiasedInterruptTime
        value = ctypes.c_ulonglong()
        if not query(ctypes.byref(value)):
            return None
    except (AttributeError, OSError):
        return None

    def awake() -> float:
        reading = ctypes.c_ulonglong()
        query(ctypes.byref(reading))
        return reading.value / 1e7
    return awake


_windows_awake = _windows_awake_clock()


def _awake_seconds() -> float:
    """A clock that stops while the machine sleeps (monotonic on Linux and macOS)."""
    return _windows_awake() if _windows_awake is not None else time.monotonic()
# Set for the launch barrier's requests only (a context variable, so the
# background sync loop keeps its own timeouts): a dead address fails fast.
connect_timeout: contextvars.ContextVar[Optional[float]] = contextvars.ContextVar(
    "peer_connect_timeout", default=None)

_wake: Optional[asyncio.Event] = None
_scan_wake: Optional[asyncio.Event] = None
_pending_wake: Optional[asyncio.Event] = None
_scan_requests_lock = threading.Lock()
_dirty_collections: set[str] = set()
# Catalog wakes name their sessions when the hook knows them. ``None`` means
# a catalog wake without ids (or too many): reconcile the whole catalog.
_dirty_sessions: Optional[set[str]] = set()
_full_scan_requested = False
# Sessions named by owner-side write hooks (event appends, prompts, run and
# background-task changes). They may name a mirrored session, so the scanner
# keeps only the ones this device owns before it narrows a catalog pass to
# them; ``None`` means too many to list: reconcile the whole catalog.
_owner_candidates: Optional[set[str]] = set()
_owner_collections: set[str] = set()
_tasks: List[asyncio.Task] = []
_links: Dict[str, "PeerLink"] = {}
_links_generation: Optional[int] = None
_last_contact: Dict[str, float] = {}
# Control/browser callers create short-lived PeerLinks: warning throttling must
# span instances. Expired entries are pruned when a new warning is emitted.
_binding_warning_at: Dict[str, float] = {}
# Authenticated peer frontiers, retained across failed/retried pulls. A failed
# request does not make a known backlog disappear. Only committed watermarks do.
_peer_watermarks: Dict[str, dict] = {}
_peer_watermark_at: Dict[str, float] = {}
# What each frontier above was acknowledged under (:func:`acknowledgement_binding`).
_peer_watermark_binding: Dict[str, dict] = {}
# Sent as ``retention_ack`` in an exchange response. Older workers return the
# generation and incarnation as well, so only this says the responder's frontier
# may release ops early; without it they keep the 30-day age.
RETENTION_ACK = 1
_snapshot_peers: set[str] = set()
_peer_catalog_backlog: Dict[str, bool] = {}
# Only viewed chats request transcript heads. Bound memory and exchange work;
# a poll renews interest, while closed tabs expire without a separate unsubscribe.
# Long enough that going back to a chat opened a few minutes ago still finds
# its head, instead of falling back to owner-wide freshness on every click.
SESSION_WATERMARK_LIMIT = 128
SESSION_WATERMARK_TTL = 600.0
_session_watermark_lock = threading.Lock()
_session_interests: dict[tuple[str, str], float] = {}
_session_watermarks: dict[tuple[str, str], dict] = {}
# How long a sync check for a chat whose head is unknown waits for an exchange
# with its owner (``fetch_session_head``) before it answers with what it has.
SESSION_HEAD_WAIT_SECONDS = 1.5
# The longest a head-only request may hold an owner's link (route, auth and
# the request together). An owner that accepts connections but stops answering
# would otherwise hold it for a full read timeout, and the sync pass, woken to
# try the same owner, waits that out before it reaches the next worker.
SESSION_HEAD_FETCH_SECONDS = 3.0
# One out-of-band exchange per owner at a time, shared by every caller.
_head_fetches: Dict[str, asyncio.Task] = {}
# A chat whose owner sends no head (an older peer, a chat it no longer lists)
# starts at most one such exchange per this window; the sync pass covers it
# meanwhile, so a polling viewer cannot turn into an exchange every poll.
SESSION_HEAD_RETRY_SECONDS = 10.0
_head_fetch_at: Dict[tuple[str, str], float] = {}
# The sync loop's HTTP client, while it runs (bound to ``_loop``).
_sync_client: Optional[httpx.AsyncClient] = None
# Progress of the latest full state copy this worker received (a new worker's
# first copy, or a re-copy a peer asked for). Status and the launch screen
# read it; a first copy can run for many minutes with nothing else to show.
_state_copy: Optional[dict] = None
# A state copy's apply, by publisher, until a caller has taken its result.
_applying: Dict[str, asyncio.Future] = {}
# The peer whose sync pass is receiving a required state copy right now.
# Another peer's pass that is asked for one meanwhile asks again next pass:
# two copies must not be applied over each other, and the first usually
# makes the second unnecessary.
_receiving_state: Optional[str] = None
# One catch-up at a time: the first usually brings what the others would.
_catch_up_lock = asyncio.Lock()
# The peers whose pass left a required state copy to another peer and that
# have not asked since, longest wait first (``_yields_copy``).
_copy_queue: list[str] = []
# Link passes ``sync_pass`` started that have not finished.
_link_passes: set[asyncio.Task] = set()
# The catch-up of missing peer files the sync loop started (``_catch_up_files``).
_file_catch_up: Optional[asyncio.Task] = None
# A local write or a peer's push woke the sync loop (``_kick``), as opposed to
# a link pass that finished late. Passes still running may have read their
# batch before it, so they run once more when they finish.
_kicked = False


def acknowledgement_binding(ctx: engine.NetworkContext, device_id: str, incarnation: Any, generation: Any) -> dict:
    """What a peer's frontier was acknowledged under, for early retention (``store._acknowledged``).

    The peer's own incarnation and membership generation as it reported them
    in this exchange, and its certificate generation here. Anything missing
    or malformed (an older peer, say) leaves the acknowledgement unusable.
    """
    member = ctx.member(device_id)

    def number(value: Any) -> Optional[int]:
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    return {"incarnation": number(incarnation), "generation": number(generation),
            "member_generation": member.generation if member is not None else None}


def note_watermarks(device_id: str, watermarks: dict, *, catalog_backlog: bool = False,
                    binding: Optional[dict] = None) -> None:
    _peer_watermarks[device_id] = {origin: dict(streams) for origin, streams in watermarks.items()}
    _peer_watermark_at[device_id] = time.time()
    _peer_catalog_backlog[device_id] = catalog_backlog
    if binding is not None:
        _peer_watermark_binding[device_id] = binding


class _Served(NamedTuple):
    """What a peer's latest pull took from this worker (``note_served``)."""

    at: float  # monotonic
    draining: bool
    frontier: Dict[str, Dict[str, int]]


_served: Dict[str, _Served] = {}


def note_served(device_id: str, ops: Sequence[Mapping[str, Any]], *, limit: int) -> None:
    """A peer pulled ``ops``. A full batch means it is draining a backlog.

    Short requests (``fetch_heads`` asks for one op and ignores it) say
    nothing about what the peer will apply.
    """
    if limit < BATCH_LIMIT:
        return
    if not ops:
        _served.pop(device_id, None)
        return
    frontier: Dict[str, Dict[str, int]] = {}
    for env in ops:
        bucket = frontier.setdefault(env["origin_device_id"], {})
        key = str(env["origin_incarnation"])
        bucket[key] = max(bucket.get(key, 0), int(env["origin_seq"]))
    _served[device_id] = _Served(time.monotonic(), len(ops) >= limit, frontier)


def _without_gaps(ops: Sequence[dict], theirs: Mapping[str, Mapping[str, Any]]) -> List[dict]:
    """The operations that directly follow what the peer holds, stream by stream."""
    sent: Dict[tuple[str, str], int] = {}
    kept = []
    for env in ops:
        stream = (env["origin_device_id"], str(env["origin_incarnation"]))
        last = sent.get(stream, int((theirs.get(stream[0]) or {}).get(stream[1], 0)))
        if int(env["origin_seq"]) == last + 1:
            sent[stream] = last + 1
            kept.append(env)
    return kept


async def _finish_in_thread(work: Callable[[], None]) -> None:
    """Run ``work`` in a thread to its end, also when this task is cancelled meanwhile.

    The thread cannot be stopped: what it commits must be noted before anyone
    goes on, or another copy starts beside it.
    """
    job = asyncio.ensure_future(asyncio.to_thread(work))
    try:
        await asyncio.shield(job)
    except asyncio.CancelledError:
        await asyncio.wait({job})
        if not job.cancelled() and job.exception() is not None:
            logger.info("A cancelled catch-up step failed: %s", job.exception())
        raise


def note_catch_up(device_id: str, frontier: Mapping[str, Mapping[str, int]]) -> None:
    """A peer fetched everything up to ``frontier`` in one answer (``catch_up.serve``)."""
    _served[device_id] = _Served(time.monotonic(), True,
                                 {origin: dict(streams) for origin, streams in frontier.items()})


async def receive_catch_up(device_id: str, reply: Any) -> dict:
    """One step of a catch-up that a peer delivers here (``catch_up.receive``)."""
    if _catch_up_lock.locked() or _receiving_state is not None:
        raise ValueError("This worker is already receiving a copy")
    result: dict = {}
    async with _catch_up_lock:
        await _finish_in_thread(lambda: result.update(catch_up_mod.receive(device_id, reply)))
    return result


def _recently_served(device_id: str) -> Optional[_Served]:
    served = _served.get(device_id)
    if served is None or time.monotonic() - served.at > PEER_PULL_SECONDS:
        return None
    return served


def state_copy_status() -> Optional[dict]:
    """The latest state copy's progress, or None when none ran in this process.

    ``phase`` is preparing (the peer is capturing), downloading, applying,
    done or failed (``error`` says why; the caller retries).
    """
    return dict(_state_copy) if _state_copy else None


def _copy_begin(device_id: str, ctx: Any) -> None:
    global _state_copy
    try:
        member = ctx.member(device_id)
    except Exception:  # noqa: BLE001
        member = None
    _state_copy = {"peer": device_id, "peer_name": getattr(member, "name", None) or None,
                   "phase": "preparing", "pages_done": 0, "pages_total": 0, "bytes_done": 0,
                   "bytes_total": 0, "resumed_pages": 0, "error": None, "started_at": time.time(),
                   "updated_at": time.time()}


def _copy_signing(publisher: str, held_view: Optional[dict]) -> ContextManager:
    """While the outbox is held, ``held_view`` (the publisher's view of our
    stream, already checked for a rollback) lets a copy's apply sign the local
    changes it replaces if that view would open the hold
    (``peer_view_clears_hold``); the hold itself opens only after it applied."""
    signs = (held_view is not None and engine.outbox_held()
             and peer_view_clears_hold(publisher, held_view, own_exchange=True))
    return engine.signing_while_held() if signs else nullcontext()


def _apply_received(manifest: dict, publisher: str, held_view: Optional[dict] = None) -> tuple[dict, int]:
    """Apply a downloaded copy (``held_view``: see ``_copy_signing``)."""
    from app.network import peer_snapshot

    def applied(done: int, total: int) -> None:
        _copy_progress(apply_done=done, apply_total=total)

    with _copy_signing(publisher, held_view):
        return manifest, peer_snapshot.apply_received(manifest, publisher, on_progress=applied)


def _copy_progress(**fields) -> None:
    global _state_copy
    current = dict(_state_copy or {})
    current.update(fields, updated_at=time.time())
    _state_copy = current


def _prune_session_interests() -> None:
    cutoff = time.monotonic() - SESSION_WATERMARK_TTL
    for key, seen in list(_session_interests.items()):
        if seen < cutoff:
            _session_interests.pop(key, None)
            _session_watermarks.pop(key, None)


def requested_session_watermarks(owner_device_id: str) -> list[str]:
    with _session_watermark_lock:
        _prune_session_interests()
        return [sid for owner, sid in _session_interests if owner == owner_device_id]


def note_session_watermarks(owner_device_id: str, requested: list[str], heads: Any) -> None:
    """Accept only directly authenticated owner heads for logs we requested.

    Missing/old-peer data falls back to owner freshness. Failed exchanges do not
    call this, so a known transcript backlog survives a temporary disconnect.
    Epochs are identities: replace, never max() across a clear.
    """
    with _session_watermark_lock:
        for session_id in requested:
            key = (owner_device_id, session_id)
            if key not in _session_interests:
                continue
            head = heads.get(session_id) if isinstance(heads, dict) else None
            if (isinstance(head, dict) and type(head.get("seq")) is int
                    and head["seq"] >= 0 and isinstance(head.get("epoch"), str) and head["epoch"]
                    and isinstance(head.get("tail_id"), str) and head["tail_id"]):
                _session_watermarks[key] = {"seq": head["seq"], "epoch": head["epoch"],
                                            "tail_id": head["tail_id"]}
            else:
                _session_watermarks.pop(key, None)


def _note_session_interest(owner_device_id: str, session_id: str) -> tuple[bool, Optional[dict]]:
    """Register (or renew) a viewer's interest; returns whether it is new and the known head."""
    key = (owner_device_id, session_id)
    with _session_watermark_lock:
        _prune_session_interests()
        new = key not in _session_interests
        if new and len(_session_interests) >= SESSION_WATERMARK_LIMIT:
            oldest = min(_session_interests, key=_session_interests.get)
            _session_interests.pop(oldest)
            _session_watermarks.pop(oldest, None)
        _session_interests[key] = time.monotonic()
        return new, _session_watermarks.get(key)


def _heads_known(owner_device_id: str) -> bool:
    with _session_watermark_lock:
        return all((owner_device_id, sid) in _session_watermarks
                   for owner, sid in _session_interests if owner == owner_device_id)


async def fetch_session_head(session_id: str, owner_device_id: str | None, *,
                             timeout: float = SESSION_HEAD_WAIT_SECONDS) -> None:
    """Learn a viewed chat's owner head now, not when the sync pass gets there.

    A chat whose head is unknown answers its sync check with owner-wide
    freshness, which says "syncing" whenever the owner has unpublished events
    in any chat. The head otherwise arrives only when the sequential sync pass
    next reaches the owner, so opening another worker's chat showed "Checking
    sync" for seconds even when this copy was already current. This asks the
    owner for its heads directly (``PeerLink.fetch_heads``: one request per
    owner, shared by concurrent callers) and waits until this chat's head is
    known, the request ends, or ``timeout``; the request carries on in the
    background past that, and the caller answers with what is known.
    """
    ctx = engine.context()
    if (ctx is None or ctx.bootstrap_state != engine.BOOTSTRAP_READY or not owner_device_id
            or owner_device_id == ctx.device_id):
        return
    new, head = _note_session_interest(owner_device_id, session_id)
    if new:
        _kick_from_thread()  # the pass pulls what the head shows is missing
    if head is not None:
        return
    link, client = _links.get(owner_device_id), _sync_client
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if (link is None or not link.endpoints or link.backoff_until > time.monotonic()
            or client is None or running is None or running is not _loop):
        return  # unreachable or backing off: the sync loop's own pass covers it
    task = _head_fetches.get(owner_device_id)
    if task is None or task.done():
        now = time.monotonic()
        for stale in [k for k, at in _head_fetch_at.items() if now - at >= SESSION_HEAD_RETRY_SECONDS]:
            del _head_fetch_at[stale]
        if (owner_device_id, session_id) in _head_fetch_at:
            return
        _head_fetch_at[(owner_device_id, session_id)] = now
        task = running.create_task(_fetch_heads(link, client), name=f"network-head-{owner_device_id[:8]}")
        _head_fetches[owner_device_id] = task
    # A pass holding the link may record the head before this request runs.
    deadline = running.time() + timeout
    while not task.done() and _session_head(owner_device_id, session_id) is None:
        remaining = deadline - running.time()
        if remaining <= 0:
            break
        await asyncio.wait({task}, timeout=min(remaining, 0.05))


def _session_head(owner_device_id: str, session_id: str) -> Optional[dict]:
    with _session_watermark_lock:
        return _session_watermarks.get((owner_device_id, session_id))


async def _fetch_heads(link: "PeerLink", client: httpx.AsyncClient) -> None:
    """Background half of ``fetch_session_head``. Failures are the sync loop's
    to count and back off (its pass was woken); this only logs."""
    try:
        await link.fetch_heads(client, engine.require_context())
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - the sync loop owns failure state
        logger.debug("Head fetch from %s failed: %s", link.device_id, exc)


def session_sync_status(session_id: str, owner_device_id: str | None, *,
                        initial_target: dict | None = None) -> dict:
    """Report live freshness and progress to a viewer's fixed opening checkpoint.

    The checkpoint is UI progress, not authorization. Session access is checked
    by the API; it cannot change replication or permit a transcript read.
    """
    from app.db.session_events import get_watermark

    ctx = engine.context()
    if not ctx or not owner_device_id or owner_device_id == ctx.device_id:
        return {"state": "current", "pending_updates": 0, "scope": "session"}
    new, head = _note_session_interest(owner_device_id, session_id)
    if new:
        _kick_from_thread()
    local = get_watermark(session_id, at_seq=head["seq"] if head else None)
    if local is None or head is None:
        return {**owner_sync_status(owner_device_id), "scope": "owner"}
    same_epoch = local["epoch"] == head["epoch"]
    pending = max(0, head["seq"] - local["seq"]) if same_epoch else head["seq"]
    # A clear/reseed replaces low seqs first: the first row can already name
    # the new epoch while MAX(seq) still names an old tail. The publisher emits
    # retractions then replacements in seq order; require the observed final
    # event's identity as evidence that this replacement reached its ceiling.
    # Read that identity together with seq/epoch, even when local appends have
    # since advanced beyond the observed ceiling. No ephemeral progress flag
    # is needed, so this also holds across disconnects and process restarts.
    tail_applied = local["tail_id"] == head["tail_id"]
    if same_epoch and not tail_applied:
        pending = max(1, pending)  # at least one replacement remains; not a message count
    # A viewer pins its first observed head. Do not make opening a busy chat
    # wait for the writer to go quiet. A clear or rewind past that checkpoint
    # starts a new target; the normal live-head proof can also supersede a
    # retracted checkpoint (e.g. a same-epoch tail rewrite).
    target = initial_target or head
    if target["epoch"] != head["epoch"] or target["seq"] > head["seq"]:
        target = head
    initial_local = local if target == head else get_watermark(session_id, at_seq=target["seq"])
    current = same_epoch and tail_applied and not pending
    initial_pending = target["seq"]
    initial_complete = False
    if initial_local is not None:
        initial_same_epoch = initial_local["epoch"] == target["epoch"]
        initial_pending = max(0, target["seq"] - initial_local["seq"]) if initial_same_epoch else target["seq"]
        initial_complete = (initial_same_epoch and not initial_pending
                            and initial_local["tail_id"] == target["tail_id"])
        if initial_same_epoch and not initial_complete:
            initial_pending = max(1, initial_pending)
    return {"state": "current" if current else "syncing",
            "pending_updates": pending, "scope": "session", "seq": local["seq"], "epoch": local["epoch"],
            "owner_seq": head["seq"], "owner_epoch": head["epoch"],
            "initial_target": dict(target), "initial_caught_up": current or initial_complete,
            "initial_pending_updates": 0 if current else initial_pending}


def owner_sync_status(owner_device_id: str | None) -> dict:
    """Conservative owner-wide freshness, not a claim about individual events."""
    ctx = engine.context()
    if not ctx or not owner_device_id or owner_device_id == ctx.device_id:
        return {"state": "current", "pending_updates": 0}
    heads: dict[str, int] = {}
    for watermarks in list(_peer_watermarks.values()):
        for incarnation, seq in watermarks.get(owner_device_id, {}).items():
            heads[str(incarnation)] = max(heads.get(str(incarnation), 0), int(seq))
    local = store.local_watermarks().get(owner_device_id, {})
    pending = sum(max(0, seq - int(local.get(inc, 0))) for inc, seq in heads.items())
    snapshot = owner_device_id in _snapshot_peers or any(
        peer in _snapshot_peers and owner_device_id in marks
        for peer, marks in list(_peer_watermarks.items()))
    if pending or snapshot or _peer_catalog_backlog.get(owner_device_id):
        state = "syncing"
    elif heads:
        state = "current"
    else:
        state = "checking" if owner_device_id in online_devices() else "offline"
    return {"state": state, "pending_updates": pending}

# Peers our own sync pass has tried (reached or not) since the startup outbox
# hold began. A peer's inbound view opens the hold only once every other peer
# we can dial is in here (``release_hold_for_peer_view``).
_tried_since_hold: set[str] = set()
# Our own advertised addresses as of the last sync pass; a change (the
# account tunnel appearing or going away) is announced to peers at once
# instead of at the next presence interval.
_advertised: Optional[List[str]] = None


class PeerError(RuntimeError):
    # No running worker answered: its tunnel said the worker behind it is off
    # (HTTP 530), or, from ``authenticate``, every address failed that way or
    # failed to connect. The snooze wake gate reads this as offline.
    worker_down = False
    # The HTTP status the peer (or a proxy before it) answered with, when the
    # failure was an error response; None for every other failure.
    status: Optional[int] = None
    # The peer's control endpoint said it has no such action: its own 404 with
    # UNKNOWN_CONTROL_ACTION as the JSON detail. A proxy or router 404 is not this.
    unknown_action = False


# The JSON detail of /peer/control's 404 for an action it does not know.
UNKNOWN_CONTROL_ACTION = "Unknown control action"


class PeerTokenRejected(PeerError):
    """The peer rejected authentication before dispatching the action."""


# Failures while opening the connection (DNS, TCP connect, TLS handshake).
# No HTTP request was sent, so the peer saw nothing and the request can be
# tried on another address, even a mutation.
CONNECT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout)
# Cloudflare's answer when a tunnel is up but no connector (the worker) is.
TUNNEL_WORKER_DOWN_STATUS = 530


class PeerConnectFailed(PeerError):
    """No address accepted a connection; no request reached the peer."""


class PeerEndpointNotAdvertised(PeerError):
    """A valid endpoint proof names an address the peer does not advertise."""

    code = tokens.ENDPOINT_NOT_ADVERTISED

    def __init__(self, device_id: str, endpoint: str):
        # Build diagnostics from our own dial target, never remote error text.
        endpoint = tokens.canonical_endpoint(endpoint)[:512]
        super().__init__(
            f"Worker {device_id} refused {endpoint} because it does not advertise that address. "
            "On that worker, add it under Settings → Devices → This worker → Network → "
            "Advertised addresses, or set CLUSTER_ADVERTISE_URL.")


class PeerResponseTooLarge(PeerError):
    """A peer's answer exceeded the size the caller accepts."""


class PeerStateUnavailable(PeerError):
    """The peer cannot hand out a state copy now: it is still receiving its own."""


def _peer_error(status: int, detail: str) -> PeerError:
    message = f"HTTP {status} {detail}".strip()
    if status == 409 and "still receiving" in detail:
        error = PeerStateUnavailable(message)
        error.status = status
        return error
    error = PeerError(message)
    error.worker_down = status == TUNNEL_WORKER_DOWN_STATUS
    error.status = status
    error.unknown_action = status == 404 and detail == UNKNOWN_CONTROL_ACTION
    return error


def _worker_down(exc: BaseException) -> bool:
    """Whether a failure says no running worker answered (see ``PeerError.worker_down``)."""
    return isinstance(exc, (PeerConnectFailed, *CONNECT_ERRORS)) or getattr(exc, "worker_down", False)


class _TransferGone(PeerError):
    """The peer no longer serves a state transfer (it expired or was deleted)."""


# Longest detail kept from a peer's error response. Refusals pass through a
# second worker before reaching the UI, so this must fit a full sentence.
ERROR_DETAIL_LIMIT = 300


class PeerLink:
    """One peer: endpoint candidates, a sealed LAN session or a cached token.

    ``endpoints`` is what ``dial_endpoints`` selects from the addresses the
    peer is known at for device-token requests: its https tunnel alone when
    it advertises one, its plain-http address only when it does not.
    ``lan_endpoints`` are its private LAN addresses, dialed first through a
    sealed session (``lan``) whenever the peer supports one; every failure
    there falls back to ``endpoints`` at once (``open``, ``call``).
    """

    def __init__(self, device_id: str, endpoints: list[str]):
        self.device_id = device_id
        # Member-advertised addresses are dialed: usable http(s) URLs, https only when present.
        self.endpoints = dial_endpoints(endpoints)
        self.lan_endpoints = lan.lan_candidates(endpoints)
        self.lan: lan.ClientSession | None = None
        # Monotonic time before which the LAN is not tried again after it failed.
        self.lan_retry_at = 0.0
        self.lan_last_error: str | None = None
        self.base_url: str | None = None
        self.token: str | None = None
        self.token_expires = 0.0
        self.last_error: str | None = None
        # Machine-readable reason for ``last_error`` when the UI should act on
        # it. Only the endpoint-binding refusal has one; ordinary dial and sync
        # failures (an offline worker, a stall warning) leave it None.
        self.last_error_code: str | None = None
        self.sync_warning: str | None = None
        self._stalled_streams: dict[tuple[str, str], dict] = {}
        self.backoff_until = 0.0
        self.failures = 0
        self._pass_started = 0.0
        # (wall time the pass started, PASS_*) of this link's last sync pass (``caught_up_since_start``).
        self.last_pass: Optional[tuple[float, str]] = None
        # Set once an inbound contact has cut a failure streak's backoff short;
        # cleared by the next successful sync. One early redial per streak.
        self.contact_kick_used = False
        # Batches this link moved in either direction (pulled with ops, or
        # pushed). The launch barrier compares it across its time limit to
        # tell a peer that is still delivering from one that never answered.
        self.batches = 0
        self.syncing = False
        # A required state copy from this peer is pending while our outbox is
        # held; its own exchange opens the hold once it applied.
        self.copying_held = False
        # The catch-up from this peer that a lost connection cut off, the ones
        # that failed in a row, and when to ask again.
        self._catch_up_run: Optional[catch_up_mod.CatchUp] = None
        self._catch_up_failures = 0  # given up in a row, however far each came
        self._catch_up_drops = 0  # connections lost in a row without one more reply
        self._catch_up_retry_at = 0.0
        self._deliver_retry_at = 0.0
        # Since when a push has waited for this peer to fetch a large backlog itself.
        self._push_waits_since: Optional[float] = None
        self._sync_lock = asyncio.Lock()
        # This link's pass while ``sync_pass`` runs it; whether that call
        # still waits for it; and whether a write or a peer's push woke the
        # sync loop meanwhile, so the pass is followed by another.
        self._pass_task: Optional[asyncio.Task] = None
        self._pass_awaited = False
        self._pass_wanted = False
        # Where a push that reached SYNC_PUSH_SECONDS stopped: the peer's
        # watermarks moved past every batch sent. The next pass continues
        # from there, so it sends the same batches in the same order as one
        # long push did, also when the peer holds some of them out of its
        # stream and its own watermark has not moved.
        self._push_resume: Optional[Dict[str, Dict[str, int]]] = None
        self._announced = tuple(self.endpoints)

    def reset_backoff(self) -> None:
        self.failures = 0
        self.backoff_until = 0.0
        self.contact_kick_used = False

    def note_failure(self) -> None:
        """Back off before the next attempt; the first failure of a streak also
        asks the account directory for the peer's current address."""
        self.failures += 1
        self.backoff_until = time.monotonic() + peer_backoff_seconds(self.failures)
        self._push_resume = None  # the next push starts from the peer's own view
        self._leave_copy_queue()  # backing off: no peer yields a state copy to this one
        _retry_after_backoff(self)
        if self.failures == 1:
            try:
                from app.network import hub
                hub.request_directory_refresh()
            except Exception:  # the regular directory poll follows
                logger.debug("Could not request a directory refresh", exc_info=True)

    def _yields_copy(self) -> bool:
        """Whether this regular pass leaves a required state copy to another peer.

        One state copy is received at a time, and the peers take turns in
        the order they started to wait (``_copy_queue``): this pass waits
        while another peer's pass has the copy (``_receiving_state``) or a
        peer has waited longer. A peer that could not serve the copy thus
        queues behind those that waited for it, however many passes their
        exchanges take, and does not keep one that can serve it from doing
        so. A peer leaves the queue when it asks, needs no copy any more,
        fails or is removed; with nobody waiting, a peer that was refused
        asks again every pass.
        """
        _copy_queue[:] = [device_id for device_id in _copy_queue
                          if device_id in _links and _links[device_id].endpoints]
        if _receiving_state in (None, self.device_id) and _copy_queue[:1] in ([], [self.device_id]):
            return False
        if self.device_id not in _copy_queue:
            _copy_queue.append(self.device_id)
        return True

    def _leave_copy_queue(self) -> None:
        if self.device_id in _copy_queue:
            _copy_queue.remove(self.device_id)

    def update_endpoints(self, endpoints: list[str]) -> None:
        """Rebuild the dial list from the peer's current addresses.

        The address answering right now stays a candidate (a peer does not
        always list the address it was reached at, such as the invite address
        against Docker's guessed bridge IP); the rest is what the peer
        announced, or what its stored row and presence record say now, not
        what this link remembered, so an address the peer withdrew stops being
        dialed. ``dial_endpoints`` then applies the https rule to all of them:
        when the peer's tunnel appears, the plain-http connection is dropped
        and the next request authenticates over the tunnel.
        """
        announced = tuple(dial_endpoints(endpoints))
        if announced != self._announced:
            # New addresses may answer where the old ones did not.
            self._announced = announced
            self.reset_backoff()
        candidates = ([self.base_url] if self.base_url else []) + list(endpoints)
        self.endpoints = dial_endpoints(candidates)
        if self.base_url is not None and self.base_url not in self.endpoints:
            self.base_url = None
            self.token = None
        local = lan.lan_candidates(endpoints)
        if local != self.lan_endpoints:
            # A changed LAN address is worth trying at once; a withdrawn one
            # is not dialed again, even through a session already open.
            self.lan_endpoints = local
            self.lan_retry_at = 0.0
            if self.lan is not None and self.lan.base not in local:
                self.lan = None

    @property
    def active_url(self) -> str | None:
        """The address sync traffic goes to right now."""
        return self.lan.base if self.lan is not None else self.base_url

    @property
    def route(self) -> str | None:
        """``lan`` (sealed, direct), ``tunnel`` (https), ``direct`` (plain-http token), or None."""
        if self.lan is not None:
            return "lan"
        if self.base_url is None:
            return None
        return "tunnel" if self.base_url.startswith("https://") else "direct"

    async def open(self, client: httpx.AsyncClient, ctx: engine.NetworkContext) -> None:
        """Make a route ready: a sealed LAN session when one works, else a device token.

        The LAN is tried first when the peer advertises a private address,
        LAN-direct is on here and it did not fail in the last
        ``lan.LAN_REPROBE_SECONDS``. Any failure there is silent and the
        device token path (the tunnel) is used straight away.
        """
        now = time.monotonic()
        if self.lan is not None:
            if self.lan.usable(now) and self.lan.base in self.lan_endpoints:
                return
            self.lan = None
        if self.lan_endpoints and now >= self.lan_retry_at and await self._open_lan(client, ctx):
            return
        await self.authenticate(client, ctx)

    async def _open_lan(self, client: httpx.AsyncClient, ctx: engine.NetworkContext) -> bool:
        if not await asyncio.to_thread(lan.lan_direct_enabled):
            return False
        last: BaseException | None = None
        for base in self.lan_endpoints[:lan.LAN_PROBE_ADDRESSES]:
            try:
                self.lan = await lan.handshake(client, ctx, self.device_id, base,
                                               connect_limit=connect_timeout.get())
            except lan.LanIdentityMismatch as exc:
                logger.warning("LAN address %s of peer %s refused: %s", base, self.device_id, exc)
                last = exc
                continue
            except (lan.LanError, httpx.HTTPError, CryptoError) as exc:
                last = exc
                continue
            self.lan_retry_at = 0.0
            self.lan_last_error = None
            logger.debug("Peer %s reached directly on the LAN at %s", self.device_id, base)
            return True
        self._lan_failed(last)
        return False

    def _lan_failed(self, exc: BaseException | None) -> None:
        """Leave the LAN for the tunnel until the next re-probe (or an address change)."""
        if self.lan is not None:
            logger.info("LAN path to peer %s failed (%s); using the tunnel", self.device_id, exc)
        self.lan = None
        self.lan_retry_at = time.monotonic() + lan.LAN_REPROBE_SECONDS
        self.lan_last_error = f"{type(exc).__name__}: {exc}"[:200] if exc is not None else "unreachable"

    async def _lan_exchange(self, client: httpx.AsyncClient, ctx: engine.NetworkContext, method: str, path: str,
                            *, json_body=None, params=None, timeout: float = REQUEST_TIMEOUT,
                            max_bytes: int = lan.REPLY_MAX_BYTES) -> tuple[int, str, bytes] | None:
        """One call through the LAN session, or None when the tunnel must take it.

        A session the peer no longer knows (it restarted, the membership
        changed) is reopened once on the LAN. Every request sent this way is
        safe to repeat over the tunnel: reads, idempotent op batches, the
        exchange and the state preparation.
        """
        for attempt in range(2):
            if self.lan is None:
                return None
            try:
                return await lan.sealed_call(client, self.lan, method, path, json_body=json_body, params=params,
                                             timeout=timeout, max_bytes=max_bytes,
                                             connect_limit=connect_timeout.get())
            except lan.LanSessionRejected as exc:
                self.lan = None
                if attempt or not await self._open_lan(client, ctx):
                    if self.lan_last_error is None:
                        self._lan_failed(exc)
                    return None
            except lan.LanError as exc:
                self._lan_failed(exc)
                return None
        return None

    async def call(self, client: httpx.AsyncClient, ctx: engine.NetworkContext, method: str, path: str, *,
                   json_body=None, params=None, timeout: float = REQUEST_TIMEOUT) -> Any:
        """A sync request to the peer: through the LAN session when open, else with a device token."""
        if self.lan is not None:
            answer = await self._lan_exchange(client, ctx, method, path, json_body=json_body, params=params,
                                              timeout=timeout)
            if answer is not None:
                status, _type, raw = answer
                return _decode_answer(status, raw)
        await self.authenticate(client, ctx)
        try:
            return await self._request(client, method, path, json_body=json_body, params=params, timeout=timeout)
        except DROPPED_ERRORS:
            # The connection ended without an answer. A peer that wakes from
            # sleep closes the idle connections it held, also one we are
            # waiting on, so this says nothing about its health. Everything
            # sent this way is safe to repeat (``_lan_exchange``): ask once
            # more, on a new connection, before calling the peer unreachable.
            return await self._request(client, method, path, json_body=json_body, params=params, timeout=timeout)

    async def fetch_bytes(self, client: httpx.AsyncClient, ctx: engine.NetworkContext, path: str, *,
                          limit: int, timeout: float = 60.0) -> tuple[int, bytes]:
        """GET a byte body (a snapshot page, a file part) of at most ``limit`` bytes: ``(status, body)``."""
        if self.lan is not None:
            answer = await self._lan_exchange(client, ctx, "GET", path, timeout=timeout, max_bytes=limit)
            if answer is not None:
                status, _type, raw = answer
                if len(raw) > limit:
                    raise PeerResponseTooLarge("Peer answer exceeds the transfer limit")
                return status, (raw if status == 200 else b"")
        await self.authenticate(client, ctx)
        raw = bytearray()
        connect = connect_timeout.get()
        async with client.stream("GET", self.base_url + path, headers={"Authorization": "Bearer " + self.token},
                                 timeout=httpx.Timeout(timeout, connect=min(timeout, connect))
                                 if connect else timeout) as response:
            if response.status_code != 200:
                return response.status_code, b""
            async for piece in response.aiter_bytes():
                raw.extend(piece)
                if len(raw) > limit:
                    raise PeerResponseTooLarge("Peer answer exceeds the transfer limit")
        return 200, bytes(raw)

    async def _request(self, client: httpx.AsyncClient, method: str, path: str, *, json_body=None,
                       params=None, auth: bool = True, timeout: float = REQUEST_TIMEOUT,
                       base: str | None = None) -> Any:
        """One request to the peer, at ``base`` or else the address in use."""
        base = base or self.base_url
        if base is None:
            raise PeerError("no endpoint")
        headers = {"Accept": "application/json"}
        if auth:
            headers["Authorization"] = "Bearer " + (self.token or "")
        seconds = timeout
        connect = connect_timeout.get()
        response = await client.request(method, base + path, json=json_body, params=params,
                                        headers=headers,
                                        timeout=httpx.Timeout(seconds, connect=min(seconds, connect))
                                        if connect else seconds)
        if response.status_code == 401 and auth:
            self.token = None
            raise PeerTokenRejected("token rejected")
        if response.status_code >= 400:
            detail = ""
            try:
                detail = response.json().get("detail", "")
            except Exception:  # noqa: BLE001
                pass
            if (response.status_code == 403 and path == "/api/v1/network/peer/auth/token"
                    and isinstance(detail, dict) and detail.get("code") == tokens.ENDPOINT_NOT_ADVERTISED):
                error = PeerEndpointNotAdvertised(self.device_id, base)
                self.last_error = str(error)
                self.last_error_code = PeerEndpointNotAdvertised.code
                now = time.monotonic()
                last_warning = _binding_warning_at.get(self.device_id)
                if last_warning is None or now - last_warning >= 300:
                    for device_id, warned_at in list(_binding_warning_at.items()):
                        if now - warned_at >= 300:
                            _binding_warning_at.pop(device_id, None)
                    _binding_warning_at[self.device_id] = now
                    logger.warning("%s", error)
                raise error
            raise _peer_error(response.status_code, str(detail)[:ERROR_DETAIL_LIMIT])
        return response.json()

    def routes(self) -> list[str]:
        """The dial addresses in the order to try them.

        The address the last successful authentication used comes first: the
        sync loop re-authenticates there every few minutes and exchanges over
        it every pass, so it is the one known to work.
        """
        first = [self.base_url] if self.base_url and self.base_url in self.endpoints else []
        return first + [e for e in self.endpoints if e not in first]

    async def authenticate(self, client: httpx.AsyncClient, ctx: engine.NetworkContext, *,
                           at: str | None = None) -> None:
        """Get a device token, trying each address in turn.

        With ``at``, authenticate at that address only (and use it from then
        on); a failure there leaves the address and token in use untouched.
        Raises ``PeerConnectFailed`` when no candidate accepted a connection.
        """
        if self.token and self.token_expires - 30 > time.time() and at in (None, self.base_url):
            return
        if at is not None:
            candidates = [at.rstrip("/")]
        else:
            candidates = [self.base_url] if self.base_url else []
            candidates += [e for e in self.endpoints if e != self.base_url]
        last: BaseException | None = None
        binding_refusal: PeerEndpointNotAdvertised | None = None
        connect_only = down_only = True
        for endpoint in candidates:
            endpoint = endpoint.rstrip("/")
            try:
                token, expires = await self._issue_token(client, ctx, endpoint)
            except (httpx.HTTPError, PeerError, KeyError, ValueError, TypeError) as exc:
                last = exc
                if isinstance(exc, PeerEndpointNotAdvertised):
                    binding_refusal = exc
                connect_only = connect_only and isinstance(exc, CONNECT_ERRORS)
                down_only = down_only and _worker_down(exc)
                continue
            self.base_url, self.token, self.token_expires = endpoint, token, expires
            if self.last_error_code == PeerEndpointNotAdvertised.code:
                # The binding refusal is resolved. Any other status (#245's
                # stall warning, the last sync failure) belongs to the sync
                # pass, which replaces it when it finishes.
                self.last_error, self.last_error_code = self.sync_warning, None
            return
        if at is None:
            self.base_url = None
            self.token = None
        if binding_refusal is not None:
            raise binding_refusal
        message = f"{type(last).__name__}: {last}"[:200] if last is not None else "unreachable"
        error = PeerConnectFailed(message) if last is not None and connect_only else PeerError(message)
        error.worker_down = last is not None and down_only
        # Every address this peer has was tried and none has a running worker.
        error.routes_down = error.worker_down and at is None
        raise error from last

    async def _issue_token(self, client: httpx.AsyncClient, ctx: engine.NetworkContext,
                           endpoint: str) -> tuple[str, float]:
        """Challenge-response at ``endpoint``; checks it answers as this peer."""
        challenge = await self._request(client, "POST", "/api/v1/network/peer/auth/challenge",
                                        json_body={"device_id": ctx.device_id}, auth=False, base=endpoint)
        signature = tokens.sign_challenge(ctx.identity.signing_private, challenge["challenge"], self.device_id)
        result = await self._request(client, "POST", "/api/v1/network/peer/auth/token", json_body={
            "device_id": ctx.device_id,
            "challenge": challenge["challenge"],
            "signature": signature,
            **({"endpoint": tokens.canonical_endpoint(endpoint),
                "bound_signature": tokens.sign_bound_challenge(
                    ctx.identity.signing_private, challenge["challenge"], self.device_id, endpoint)}
               if settings.network_token_binding_enabled else {}),
            "incarnation": ctx.identity.incarnation,
            **(await asyncio.to_thread(_description)),
            "version": settings.version,
            "platform": identity_mod.platform_name(),
        }, auth=False, base=endpoint)
        if result.get("device_id") != self.device_id or result.get("network_id") != ctx.network_id:
            raise PeerError("endpoint answered for another device")
        return result["token"], float(result.get("expires_at") or (time.time() + tokens.TOKEN_TTL_SECONDS))

    async def sync_once(self, client: httpx.AsyncClient, ctx: engine.NetworkContext, *, catch_up: bool = False,
                        before_apply: Optional[Callable[[], Awaitable[None]]] = None) -> dict:
        """One pass. ``before_apply`` is awaited once the peer's first answer is in and before any of it is used."""
        async with self._sync_lock:
            self.syncing = catch_up
            # Outcomes are dated from the pass's start, so a pass that spans a
            # suspend predates the resume and does not count (``caught_up_since_start``).
            self._pass_started = time.time()
            prior = self.last_pass
            try:
                return await self._sync_once(client, ctx, catch_up=catch_up, before_apply=before_apply)
            except Exception as exc:
                # Once the peer answered an exchange this pass recorded an
                # outcome (``_sync_once``); a later failure keeps it. Before
                # that, the peer is offline only when every address it has was
                # tried and none has a running worker. One address failing that
                # way (the one a cached token uses) is forgotten, so the next
                # pass tries them all; until then we may be behind. (A LAN
                # address in its re-probe wait is skipped; that wait ends on
                # resume, see ``caught_up_since_start``.)
                if self.last_pass is prior:
                    offline = getattr(exc, "routes_down", False)
                    if not offline and _worker_down(exc):
                        self.base_url = self.token = None
                    self.last_pass = (self._pass_started, PASS_OFFLINE if offline else PASS_BEHIND)
                raise
            finally:
                self.syncing = False

    async def fetch_heads(self, client: httpx.AsyncClient, ctx: engine.NetworkContext) -> bool:
        """One exchange request for the transcript heads viewers asked for, and nothing else.

        It holds the link like ``sync_once`` (one conversation per peer) but
        asks for a single op it then ignores: no ops applied, no state copy, no
        push, no failure or contact bookkeeping. The sync pass does all of
        that. Returns False when every requested head was already known (a
        pass that held the link meanwhile brought them).
        """
        async with self._sync_lock:
            if _heads_known(self.device_id):
                return False
            session_ids = requested_session_watermarks(self.device_id)
            async with asyncio.timeout(SESSION_HEAD_FETCH_SECONDS):  # see SESSION_HEAD_FETCH_SECONDS
                await self.open(client, ctx)
                marks = await asyncio.to_thread(store.local_watermarks)
                exchange = await self.call(client, ctx, "POST", "/api/v1/network/peer/exchange",
                                           json_body=await self._exchange_body(ctx, session_ids, marks, limit=1,
                                                                               flush=False))
            note_session_watermarks(self.device_id, session_ids, exchange.get("session_watermarks"))
            return True

    async def _exchange_body(self, ctx: engine.NetworkContext, session_ids: list[str], marks: dict, *,
                             limit: int, flush: bool) -> dict:
        return {
            "session_ids": session_ids,
            "watermarks": marks, "limit": limit, "incarnation": ctx.identity.incarnation,
            "generation": ctx.generation,
            "flush": flush,
            "catalog_backlog": await asyncio.to_thread(catalog.has_events_backlog, ctx=ctx),
            **(await asyncio.to_thread(_description)), "version": settings.version,
            "platform": identity_mod.platform_name(),
        }

    async def _sync_once(self, client: httpx.AsyncClient, ctx: engine.NetworkContext, *, catch_up: bool,
                         before_apply: Optional[Callable[[], Awaitable[None]]] = None) -> dict:
        """Full exchange with this peer. Returns a small summary."""
        global _receiving_state
        await self.open(client, ctx)
        summary: dict[str, Any] = {"received": 0, "sent": 0}
        target = None
        marks = await asyncio.to_thread(store.local_watermarks)
        pull_deadline = time.monotonic() + SYNC_PULL_SECONDS
        checked_stalls: set[tuple[str, str]] = set()
        catch_ups = 0
        while True:
            session_ids = requested_session_watermarks(self.device_id)
            exchange = await self.call(client, ctx, "POST", "/api/v1/network/peer/exchange",
                                       json_body=await self._exchange_body(ctx, session_ids, marks, limit=BATCH_LIMIT,
                                                                           flush=catch_up and target is None))
            note_session_watermarks(self.device_id, session_ids, exchange.get("session_watermarks"))
            if target is None:
                # The peer answered: until this pass reaches its frontier we
                # are behind it, whatever fails later in the pass.
                self.last_pass = (self._pass_started, PASS_BEHIND)
            theirs = exchange.get("watermarks") or {}
            reported = exchange.get("generation") if exchange.get("retention_ack") == RETENTION_ACK else None
            note_watermarks(self.device_id, theirs, catalog_backlog=bool(exchange.get("catalog_backlog")),
                            binding=acknowledgement_binding(ctx, self.device_id, exchange.get("incarnation"), reported))
            if not exchange.get("snapshot_required"):
                _snapshot_peers.discard(self.device_id)
            if catch_up and target is None and not exchange.get("flushed"):
                raise PeerError("Update this worker to support startup sync")
            if target is None:
                if before_apply is not None:
                    await before_apply()
                # Catch up to a fixed frontier, not a continuously moving writer.
                target = {origin: dict(streams) for origin, streams in theirs.items() if origin != ctx.device_id}
            if await asyncio.to_thread(engine.pass_refused, theirs):
                marks = await asyncio.to_thread(store.local_watermarks)
                continue  # it compared with, and may have answered for, the older position
            deferred = False
            catches_up = exchange.get("catch_up") == catch_up_mod.VERSION
            if catches_up and catch_ups < CATCH_UP_PER_PASS and (
                    exchange.get("snapshot_required") or catch_up_mod.wanted(marks, theirs, ctx.device_id)):
                catch_ups += 1
                ctx, received = await self._catch_up(client, ctx, marks, theirs,
                                                     gap=bool(exchange.get("snapshot_required")))
                if received is not None:
                    summary["received"] += received
                    summary["caught_up"] = True
                    # What arrived since, and what this peer named meanwhile.
                    marks = await asyncio.to_thread(store.local_watermarks)
                    continue
            if not exchange.get("snapshot_required"):
                self._leave_copy_queue()
            elif catches_up and max(self._catch_up_failures, self._catch_up_drops) < CATCH_UP_ATTEMPTS:
                # Not the full copy yet, which fetches every transcript again.
                summary["snapshot_required"] = summary["snapshot_deferred"] = deferred = True
            elif not catch_up and self._yields_copy():
                # Another peer's pass has the copy this time. Keep exchanging
                # operations; ask again next pass.
                summary["snapshot_required"] = summary["snapshot_deferred"] = deferred = True
            else:
                summary["snapshot_required"] = True
                self._leave_copy_queue()
                ctx, held_view = await self._before_copy(client, ctx, theirs)
                _receiving_state = self.device_id
                try:
                    summary["received"] += await self.receive_state(client, ctx, held_view=held_view)
                except PeerStateUnavailable as exc:
                    # The peer is still filling its own copy (its transcripts,
                    # say). Keep exchanging operations; ask again next pass.
                    logger.info("Peer %s cannot hand out a state copy yet: %s", self.device_id, exc)
                    summary["snapshot_deferred"] = deferred = True
                finally:
                    self.copying_held = False
                    if _receiving_state == self.device_id:
                        _receiving_state = None
                ctx = engine.require_context()
            ops = exchange.get("ops") or []
            if ops:
                self.syncing = True
                result = await asyncio.to_thread(engine.apply_batch, ops)
                summary["received"] += result.applied
                summary["apply"] = result.as_dict()
                self.batches += 1
            # A newly admitted peer's certificate may arrive in this exchange.
            # Until membership knows its key, its support statement is not
            # authenticated evidence. Keep syncing to learn the certificate;
            # never pin an unknown identity or reject bootstrap for lacking it.
            if engine.require_context().member(self.device_id) is not None:
                await asyncio.to_thread(tokens.remember_binding_support, self.device_id,
                                        exchange.get("token_binding_proof"))
            # A quiet exchange did not change our frontier. Preserve its cheap
            # path rather than issuing another head query on every idle poll.
            current = (await asyncio.to_thread(store.local_watermarks)
                       if ops or exchange.get("snapshot_required") else marks)
            self._note_stalled_pull(ctx, marks, current, theirs, checked_stalls, summary)
            if not catch_up:
                # A backlog drains in one pass instead of one batch per
                # SYNC_ACTIVE_SECONDS; the time budget keeps the push below
                # from waiting behind a long pull.
                if (len(ops) < BATCH_LIMIT or exchange.get("snapshot_required")
                        or time.monotonic() >= pull_deadline):
                    break
                if current == marks:
                    break  # nothing applied; the same batch would come back
                marks = current
                continue
            if _reached(current, target):
                break
            if current == marks:
                # While the outbox is held, a peer op for a row with an
                # unsigned local change waits (``engine._check_local``). The
                # streams were just compared: open the outbox on that view,
                # as after the pull, and ask for the same batch once more.
                # Not when a required copy was deferred: a scan now could
                # sign a row that copy deletes; the next pass asks again.
                if not engine.outbox_held() or deferred:
                    raise PeerError("Peer sync could not fill missing updates")
                ctx, released = await self._compare_streams(client, ctx, theirs)
                if not released:
                    raise PeerError("Peer sync could not fill missing updates")
                continue
            # This is already the next request's committed frontier. A later
            # local write can safely be advertised on the following exchange.
            marks = current
        # The time budget or a deferred state copy can end the pull short of
        # the frontier the peer named; only a full pull counts as caught up.
        self.last_pass = (self._pass_started, PASS_CURRENT if _reached(current, target) else PASS_BEHIND)
        ctx, _ = await self._compare_streams(client, ctx, theirs)
        # Stored addresses follow the same rule as dialed ones (``endpoints``).
        their_endpoints = exchange.get("endpoints")
        their_endpoints = validate_endpoints(their_endpoints) if isinstance(their_endpoints, list) else []
        capabilities = exchange.get("capabilities")
        await asyncio.to_thread(store.touch_member, self.device_id,
                                capabilities=capabilities if isinstance(capabilities, dict) else {},
                                endpoints=their_endpoints or None, version=exchange.get("version"),
                                incarnation=exchange.get("incarnation"), heartbeat=True)
        if their_endpoints:
            # When the peer's tunnel appeared, the plain-http token is dropped
            # and the push below authenticates over the tunnel (``call``).
            self.update_endpoints(their_endpoints)
        # Push what the peer lacks, in bounded batches, for a bounded time.
        sent_to, self._push_resume = self._push_resume or {}, None
        for origin, streams in sent_to.items():
            bucket = theirs.setdefault(origin, {})
            for key, seq in streams.items():
                bucket[key] = max(int(bucket.get(key, 0)), seq)
        push_deadline = time.monotonic() + SYNC_PUSH_SECONDS
        while True:
            # The peer may be pulling this same backlog. A launch's own pass
            # (``catch_up``) is not repeated, so it always delivers.
            served = None if catch_up else _recently_served(self.device_id)
            if served is not None:
                if _advance(theirs, served.frontier):
                    # Not acknowledged yet: compare again soon, so a pull that
                    # broke off costs the peer a short delay, never an op.
                    summary["unsettled"] = True
                if served.draining:
                    summary["unsettled"] = True
                    break
            outbound, held, snapshot = await asyncio.to_thread(
                store.exchange_batch, theirs, limit=BATCH_LIMIT, exclude_origin=self.device_id)
            if exchange.get("catch_up") == catch_up_mod.VERSION:
                far = catch_up_mod.wanted(theirs, held, self.device_id)
                if far or snapshot:
                    # It lacks what our log no longer has (then there may be no
                    # operation to send at all), or a lot.
                    if not catch_up and self._leaves_push_to_peer():
                        summary["unsettled"] = True
                        if far:
                            break
                    elif time.monotonic() >= self._deliver_retry_at:
                        delivered = await self._deliver_catch_up(client, ctx)
                        if delivered is not None:
                            summary["delivered"] = True
                            if _advance(theirs, delivered):
                                if time.monotonic() < push_deadline:
                                    continue
                                summary["more"] = True  # what changed meanwhile, on the next pass
                                break
                            self._deliver_retry_at = time.monotonic() + CATCH_UP_RETRY_MAX_SECONDS
                else:
                    self._push_waits_since = None  # nothing much is waiting: the next absence waits anew
            if not outbound:
                break
            full = len(outbound) >= BATCH_LIMIT
            if snapshot:
                # The other worker's next pull requests what our log lacks. Send
                # the streams that are complete (our own, say): it may only
                # ever hear from us. Never an incomplete log prefix.
                outbound = _without_gaps(outbound, theirs)
                if not outbound:
                    break
            current = engine.context()
            member = current.member(self.device_id) if current is not None else None
            if current is None or (member is not None and member.status != membership.STATUS_ACTIVE):
                # Revoked, or this worker left the network, while the pass
                # ran (another peer's pass can deliver that now): send no more.
                break
            self.syncing = True
            pushed = await self.call(client, ctx, "POST", "/api/v1/network/peer/ops", json_body={"ops": outbound})
            summary["sent"] += len(outbound)
            self.batches += 1
            if engine.CATCH_UP_RUNS in (pushed.get("reasons") or ()):
                summary["unsettled"] = True  # it is fetching this backlog right now
                break
            if pushed.get("retry") or pushed.get("pending"):
                # The peer kept some ops out of its stream for now; resend soon.
                summary["unsettled"] = True
            for env in outbound:
                key, seq = str(env["origin_incarnation"]), int(env["origin_seq"])
                bucket = theirs.setdefault(env["origin_device_id"], {})
                bucket[key] = max(int(bucket.get(key, 0)), seq)
                sent = sent_to.setdefault(env["origin_device_id"], {})
                sent[key] = max(sent.get(key, 0), seq)
            if not full:
                break
            if pushed.get("rejected", 0) == len(outbound):
                summary["unsettled"] = True  # a full batch was refused; the rest follows on the next pass
                break
            if not catch_up and time.monotonic() >= push_deadline:
                # More to send: the next pass continues after these batches.
                self._push_resume = sent_to
                summary["more"] = True
                break
        if exchange.get("snapshot_required"):
            summary["snapshot_required"] = True
        self.failures = 0
        self.contact_kick_used = False
        self.last_error, self.last_error_code = self.sync_warning, None
        return summary

    async def _before_copy(self, client: httpx.AsyncClient, ctx: engine.NetworkContext,
                           theirs: Dict[str, Dict[str, int]]) -> tuple[engine.NetworkContext, Optional[dict]]:
        """The context and ``held_view`` (``_copy_signing``) to apply a copy with."""
        if not engine.outbox_held():
            return ctx, None
        # The copy may replace a row with an unsigned local change,
        # which waits while the outbox is held (``_check_local``).
        # Check for a rollback first. The hold stays until the copy
        # applied (a scan now could sign a row it deletes); on a
        # checked view its apply signs what it can preserve.
        if await self._check_rollback(client, ctx, theirs):
            ctx = engine.require_context()
        self.copying_held = True
        return ctx, theirs.get(ctx.device_id) or {}

    async def _catch_up(self, client: httpx.AsyncClient, ctx: engine.NetworkContext, marks: dict,
                        theirs: Dict[str, Dict[str, int]], *,
                        gap: bool = False) -> tuple[engine.NetworkContext, Optional[int]]:
        """Fetch what changed past ``marks`` in one go (``app.network.catch_up``).

        Returns the current context and the records applied, or None when the
        peer could not answer or its answer did not apply: the caller goes on
        with the operations, which lose nothing by it.
        """
        global _receiving_state
        if time.monotonic() < self._catch_up_retry_at:
            return ctx, None
        async with _catch_up_lock:
            asked, marks = marks, await asyncio.to_thread(store.local_watermarks)
            if marks != asked and not catch_up_mod.wanted(marks, theirs, ctx.device_id):
                return ctx, 0  # another peer's brought it: compare again
            if _receiving_state is not None:
                return ctx, None
            started = time.monotonic()
            run, self._catch_up_run = self._catch_up_run, None
            if run is None or not run.usable(ctx):
                run = catch_up_mod.CatchUp(self.device_id, marks)
            run.gap = gap
            _receiving_state = self.device_id
            self.syncing, progressed = True, False
            try:
                ctx, held_view = await self._before_copy(client, ctx, theirs)
                while not run.done:
                    reply = await self.call(client, ctx, "POST", catch_up_mod.PATH,
                                            json_body=await asyncio.to_thread(run.request),
                                            timeout=catch_up_mod.REQUEST_TIMEOUT)

                    def apply(reply=reply) -> None:
                        run.apply(reply, signing=_copy_signing(self.device_id, held_view))

                    await _finish_in_thread(apply)
                    self.batches += 1
                    progressed = True
            except catch_up_mod.Restart as exc:
                logger.info("Catch-up from %s: %s", self.device_id, exc)
                return engine.require_context(), run.applied
            except asyncio.CancelledError:
                self._catch_up_run = run  # the launch's time limit, say: the next pass goes on with it
                raise
            except (PeerStateUnavailable, httpx.HTTPError, PeerError, ValueError, KeyError, TypeError,
                    psycopg2.Error, engine.ApplyError) as exc:
                if isinstance(exc, httpx.HTTPError):
                    self._catch_up_run = run
                    self._catch_up_drops = 1 if progressed else self._catch_up_drops + 1
                    if self._catch_up_drops < CATCH_UP_ATTEMPTS:
                        raise  # as for any request of the pass; it is tried again soon
                elif not isinstance(exc, PeerStateUnavailable):
                    self._catch_up_failures += 1  # else it is still filling its own copy: only wait
                self._catch_up_retry_at = time.monotonic() + min(CATCH_UP_RETRY_MAX_SECONDS, CATCH_UP_RETRY_SECONDS
                                                                 * 2 ** min(self._catch_up_failures, 10))
                logger.info("Catch-up from %s did not finish; replaying operations instead: %s", self.device_id,
                            f"{exc}".strip()[:ERROR_DETAIL_LIMIT] or type(exc).__name__)
                return engine.require_context(), None
            finally:
                self.copying_held = False
                if _receiving_state == self.device_id:
                    _receiving_state = None
                await _finish_in_thread(run.pause)
            if await asyncio.to_thread(store.local_watermarks) == marks:
                # It had nothing for us, so the next one would not either.
                self._catch_up_failures += 1
                self._catch_up_retry_at = time.monotonic() + CATCH_UP_RETRY_SECONDS
                return engine.require_context(), None
            self._catch_up_failures, self._catch_up_drops, self._catch_up_retry_at = 0, 0, 0.0
            _snapshot_peers.discard(self.device_id)
            logger.info("Caught up with %s in %.1fs: %d records for %d operations", self.device_id,
                        time.monotonic() - started, run.applied,
                        catch_up_mod.deficit(marks, run.floor, ctx.device_id))
            return engine.require_context(), run.applied

    async def _deliver_catch_up(self, client: httpx.AsyncClient,
                                ctx: engine.NetworkContext) -> Optional[Dict[str, Dict[str, int]]]:
        """Hand the peer the answers it would have fetched (``catch_up.receive``).

        Returns the position it reached, or None when it did not take them:
        the caller sends operations then, and this is not tried for a while.
        """
        reached: Dict[str, Dict[str, int]] = {}
        reply = None
        try:
            while True:
                answer = await self.call(client, ctx, "POST", catch_up_mod.DELIVER_PATH, json_body={"reply": reply},
                                         timeout=catch_up_mod.REQUEST_TIMEOUT)
                request = answer.get("request") if isinstance(answer, dict) else None
                if request is None:
                    if reply is None:
                        raise PeerError("The peer did not start a catch-up")
                    logger.info("Delivered a catch-up to %s", self.device_id)
                    return reached
                reply = await asyncio.to_thread(catch_up_mod.serve, self.device_id, request)
                reached = reply["watermarks"]
                self.batches += 1
        except (httpx.HTTPError, PeerStateUnavailable, PeerError, ValueError, psycopg2.Error, engine.ApplyError) as exc:
            self._deliver_retry_at = time.monotonic() + CATCH_UP_RETRY_MAX_SECONDS
            logger.info("Could not deliver a catch-up to %s; sending operations instead: %s", self.device_id,
                        f"{exc}".strip()[:ERROR_DETAIL_LIMIT] or type(exc).__name__)
            return None

    def _leaves_push_to_peer(self) -> bool:
        """Whether a peer far behind may still fetch the backlog itself (``CATCH_UP_PUSH_WAIT_SECONDS``)."""
        now = time.monotonic()
        if self._push_waits_since is None:
            self._push_waits_since = now
        return now - self._push_waits_since < CATCH_UP_PUSH_WAIT_SECONDS

    async def _compare_streams(self, client: httpx.AsyncClient, ctx: engine.NetworkContext,
                               theirs: Dict[str, Dict[str, int]]) -> tuple[engine.NetworkContext, bool]:
        """Check the peer's view of our stream for a rollback, then open a
        held outbox on it. Returns the current context and whether this call
        opened the outbox."""
        if await self._check_rollback(client, ctx, theirs):
            ctx = engine.require_context()
        # Do not wait for the scanner's next wake or another network pass.
        # Existing catalog cursors survive the hold; publish only their tail.
        released = False
        if engine.outbox_held():
            released = await asyncio.to_thread(release_hold_for_peer_view, self.device_id,
                                               theirs.get(ctx.device_id) or {}, own_exchange=True)
            if released:
                self.syncing = True
                await asyncio.to_thread(catalog.publish_owned)
        return ctx, released

    def _note_stalled_pull(self, ctx, before, current, theirs, checked, summary) -> None:
        """Retain head diagnostics without turning ordinary catch-up into bootstrap.

        Count each unchanged stream once per pass, not once per full batch.
        """
        advertised = {(origin, str(inc)) for origin, streams in theirs.items() for inc in streams}
        for key in list(self._stalled_streams):
            if key not in advertised:
                self._stalled_streams.pop(key, None)
        stalled = {}
        for origin, streams in theirs.items():
            if origin == ctx.device_id:
                continue
            local = current.get(origin, {})
            highest = max((int(inc) for inc in local), default=0)
            for inc, head in streams.items():
                key = (origin, str(inc))
                seq = int(local.get(str(inc), 0))
                if int(inc) < highest or seq >= int(head):
                    self._stalled_streams.pop(key, None)
                    continue
                if seq > int(before.get(origin, {}).get(str(inc), 0)):
                    self._stalled_streams.pop(key, None)
                    continue
                entry = self._stalled_streams.get(key)
                if entry is None or entry["watermark"] != seq:
                    entry = {"origin_device_id": origin, "incarnation": int(inc),
                             "watermark": seq, "head_seq": seq + 1, "passes": 0,
                             "first_seen_at": time.time(), "reason": "missing ordered prefix"}
                for blocked in summary.get("apply", {}).get("blocked", []):
                    if (blocked.get("origin_device_id") == origin
                            and str(blocked.get("incarnation")) == str(inc)
                            and blocked.get("seq") == seq + 1):
                        entry["reason"] = blocked["reason"]
                        break
                if key not in checked:
                    entry["passes"] += 1
                    checked.add(key)
                self._stalled_streams[key] = entry
                stalled[key] = entry
        if not stalled:
            self.sync_warning = None
            return
        (origin, inc), entry = max(stalled.items(), key=lambda item: item[1]["passes"])
        seq, reason = entry["watermark"], entry["reason"]
        warning = f"Sync blocked at {origin}/{inc}/{seq + 1}: {reason}"
        if warning != self.sync_warning:
            logger.warning("%s (peer %s)", warning, self.device_id)
        self.sync_warning = warning
        summary["sync_warning"] = warning
        summary.setdefault("apply", {}).setdefault("reasons", []).append(warning)

    async def receive_state(self, client: httpx.AsyncClient, ctx: engine.NetworkContext,
                            *, on_wait=None, held_view: Optional[dict] = None) -> int:
        """Copy the peer's full state and apply it; progress shows in ``state_copy_status``.

        ``held_view`` is the peer's rollback-checked view of our stream while
        our outbox is held (see ``_apply_received``)."""
        _copy_begin(self.device_id, ctx)
        try:
            applied = await self._receive_state(client, ctx, on_wait=on_wait, held_view=held_view)
        except Exception as exc:
            reason = f"{exc}".strip() or type(exc).__name__
            _copy_progress(phase="failed", error=reason[:ERROR_DETAIL_LIMIT])
            raise
        _copy_progress(phase="done", error=None)
        return applied

    async def _receive_state(self, client: httpx.AsyncClient, ctx: engine.NetworkContext,
                             *, on_wait=None, held_view: Optional[dict] = None) -> int:
        from app.network import peer_snapshot
        _snapshot_peers.add(self.device_id)
        running = _applying.get(self.device_id)
        if running is not None:
            # An earlier attempt was cancelled (the launch barrier's time
            # limit) while its copy was being applied in a thread. Take that
            # result instead of copying again.
            _copy_progress(phase="applying")
            try:
                manifest, applied = await asyncio.shield(running)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — the apply failed; copy again below
                logger.info("Earlier state copy from %s failed to apply; copying again", self.device_id)
            else:
                return self._received_state(manifest, applied)
            finally:
                if running.done() and _applying.get(self.device_id) is running:
                    del _applying[self.device_id]
        saved = await asyncio.to_thread(peer_snapshot.saved_transfer, self.device_id)
        if saved is not None:
            # Resume the saved transfer: the peer serves it until its signed
            # expiry, and a new request would usually start a new capture.
            try:
                return await self._download_state(client, ctx, saved, held_view=held_view)
            except _TransferGone:
                await asyncio.to_thread(peer_snapshot.discard_received, saved["transfer"])
                logger.info("Peer %s no longer serves the saved state copy; requesting a new one", self.device_id)
                _copy_progress(phase="preparing", pages_done=0, pages_total=0, bytes_done=0, bytes_total=0,
                               resumed_pages=0)
        manifest = await self._request_state(client, ctx, on_wait=on_wait)
        await asyncio.to_thread(peer_snapshot.verify_manifest, manifest, self.device_id)
        try:
            return await self._download_state(client, ctx, manifest, held_view=held_view)
        except _TransferGone as exc:
            await asyncio.to_thread(peer_snapshot.discard_received, manifest["transfer"])
            raise PeerError("Peer transfer interrupted; retrying from a verified state") from exc

    async def _request_state(self, client: httpx.AsyncClient, ctx: engine.NetworkContext, *, on_wait=None) -> dict:
        """Ask the peer for a state manifest, polling while it captures one."""
        from app.network import peer_snapshot
        deadline = time.monotonic() + STATE_PREPARE_SECONDS
        delay = STATE_POLL_SECONDS
        try:
            # Bound authentication as well as polling, and reject even a ready
            # manifest if its request outlasts the preparation budget. Downloads
            # have their own per-page limits outside this preparation timeout.
            async with asyncio.timeout(STATE_PREPARE_SECONDS):
                while True:
                    await self.open(client, ctx)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise PeerError("Timed out waiting for peer state capture")
                    # Older inviters ignore the query parameters and return a
                    # format 1 manifest directly. Keep their 120s request
                    # allowance. Format 2 leaves transcripts for later.
                    manifest = await self.call(
                        client, ctx, "POST", "/api/v1/network/peer/state", json_body={},
                        params={"prepare": "true", "format": str(peer_snapshot.FORMAT_DEFERRED)},
                        timeout=min(STATE_REQUEST_TIMEOUT, remaining))
                    if time.monotonic() >= deadline:
                        raise PeerError("Timed out waiting for peer state capture")
                    if manifest.get("status") != "preparing":
                        return manifest
                    if on_wait:
                        on_wait(f"Waiting for peer {self.device_id} to prepare your settings copy")
                    await asyncio.sleep(min(delay, max(0, deadline - time.monotonic())))
                    delay = min(delay * 2, STATE_POLL_MAX_SECONDS)
        except TimeoutError as exc:
            raise PeerError("Timed out waiting for peer state capture") from exc

    async def _download_state(self, client: httpx.AsyncClient, ctx: engine.NetworkContext, manifest: dict,
                              *, held_view: Optional[dict] = None) -> int:
        """Download the pages missing on disk, then apply the whole copy."""
        from app.network import peer_snapshot
        pages = manifest["pages"]
        directory = await asyncio.to_thread(peer_snapshot.begin_received, manifest)
        _copy_progress(phase="downloading", pages_total=len(pages), pages_done=0, bytes_done=0,
                       bytes_total=sum(int(page["bytes"]) for page in pages), resumed_pages=0)
        done_bytes = kept = 0
        for index, expected in enumerate(pages):
            if await asyncio.to_thread(peer_snapshot.has_page, directory, index, expected):
                kept += 1
            else:
                await self.open(client, ctx)
                try:
                    status, raw = await self.fetch_bytes(
                        client, ctx, f"/api/v1/network/peer/state/{manifest['transfer']}/{index}",
                        limit=peer_snapshot.MAX_PAGE, timeout=60)
                except PeerResponseTooLarge as exc:
                    raise PeerError("Peer state page exceeds transfer limit") from exc
                if status in (404, 409, 410):
                    # Expired or deleted on the peer: these pages can never complete.
                    raise _TransferGone("Peer transfer expired")
                if status != 200:
                    raise PeerError("Peer transfer interrupted; retrying from a verified state")
                if len(raw) != expected["bytes"]:
                    raise PeerError("Peer state page was truncated")
                try:
                    await asyncio.to_thread(peer_snapshot.save_page, directory, index, raw, expected)
                except ValueError as exc:
                    raise PeerError("Peer state page did not verify") from exc
            done_bytes += int(expected["bytes"])
            _copy_progress(pages_done=index + 1, bytes_done=done_bytes, resumed_pages=kept)
        _copy_progress(phase="applying")
        # The apply runs on in its thread when this task is cancelled; a
        # later attempt then takes its result (see ``_receive_state``).
        job = asyncio.ensure_future(asyncio.to_thread(_apply_received, manifest, self.device_id, held_view))
        job.add_done_callback(lambda done: done.cancelled() or done.exception())
        _applying[self.device_id] = job
        try:
            _, applied = await asyncio.shield(job)
        finally:
            if job.done() and _applying.get(self.device_id) is job:
                del _applying[self.device_id]
        return self._received_state(manifest, applied)

    def _received_state(self, manifest: dict, applied: int) -> int:
        # A reused snapshot can predate the frontier just advertised by
        # exchange. Adopt only its committed frontier locally, but do not
        # hide a known backlog in owner_sync_status by lowering the peer's
        # observed head. The following exchange tails from local_watermarks;
        # _check_rollback still uses the live exchange's own-stream proof.
        observed = {origin: dict(streams) for origin, streams in manifest["watermarks"].items()}
        for origin, streams in _peer_watermarks.get(self.device_id, {}).items():
            bucket = observed.setdefault(origin, {})
            for incarnation, seq in streams.items():
                bucket[incarnation] = max(int(bucket.get(incarnation, 0)), int(seq))
        note_watermarks(self.device_id, observed,
                        catalog_backlog=_peer_catalog_backlog.get(self.device_id, False))
        _snapshot_peers.discard(self.device_id)
        return applied

    async def _check_rollback(self, client: httpx.AsyncClient, ctx: engine.NetworkContext,
                              theirs: Dict[str, Dict[str, int]]) -> bool:
        """A peer claims to hold more of our current stream than we do.

        The claim alone proves nothing (any member could say it and make us
        discard our unsynced writes). Ask for a retained op past our watermark:
        pruning may have removed both the first missing op and the head. An
        envelope that verifies under our own signing key proves that we were
        restored from a backup. The highest retained one is asked for: its
        clock is the newest this device signed in the lost history that the
        peer holds, and the new stream must sign past it (#1506). An older
        peer answers with the lowest one, still a proof. Returns True after a
        bump.
        """
        mine = theirs.get(ctx.device_id) or {}
        remote = int(mine.get(str(ctx.identity.incarnation), 0) or 0)
        if not remote:
            return False

        def _held() -> int:
            with store.get_db() as conn:
                return store.own_watermark(conn.cursor(), ctx.device_id, ctx.identity.incarnation)

        local = await asyncio.to_thread(_held)
        if remote <= local:
            return False
        try:
            answer = await self.call(client, ctx, "GET",
                                     f"/api/v1/network/peer/ops/{ctx.device_id}/{ctx.identity.incarnation}/{local + 1}",
                                     params={"at_or_after": "true", "highest": "true"})
            env = Envelope.from_dict(answer["op"])
        except (PeerError, httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            logger.warning("Peer %s claims %d ops of our stream (we hold %d) but produced no proof: %s",
                           self.device_id, remote, local, exc)
            return False
        if (env.network_id != ctx.network_id or env.origin_device_id != ctx.device_id
                or env.origin_incarnation != ctx.identity.incarnation or env.origin_seq <= local
                or not env.verify_signature(ctx.identity.signing_public)):
            logger.warning("Peer %s offered an op of our stream that does not verify; claim ignored", self.device_id)
            return False
        recovered = await asyncio.to_thread(
            engine.restored_from_backup, env.origin_seq, env.origin_incarnation,
            evidence_network_id=env.network_id, evidence_device_id=env.origin_device_id,
            evidence_clock=env.clock,
        )
        if (recovered is None or recovered.network_id != env.network_id
                or recovered.device_id != env.origin_device_id
                or recovered.identity.incarnation <= env.origin_incarnation):
            return False
        capabilities = await asyncio.to_thread(_capabilities)
        await asyncio.to_thread(
            engine.publish_presence, capabilities=capabilities, version=settings.version,
        )
        return True


def _decode_answer(status: int, raw: bytes) -> Any:
    """A sealed LAN answer, read like ``PeerLink._request`` reads an HTTP one."""
    if status >= 400:
        detail = ""
        try:
            detail = str(json.loads(raw).get("detail", ""))[:ERROR_DETAIL_LIMIT]
        except Exception:  # noqa: BLE001
            pass
        raise _peer_error(status, detail)
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise PeerError("Peer answer is not JSON") from exc


def _description() -> dict:
    # Both probes can read the database, PATH and the filesystem.
    ctx = engine.context()
    return {"endpoints": engine._own_endpoints(), "capabilities": _capabilities(),
            **({"token_binding_proof": tokens.binding_support_proof(ctx)}
               if ctx and settings.network_token_binding_enabled else {})}


def _capabilities() -> dict:
    from app.network import memory_records
    from app.network.nested_secret_sync import CAPABILITY
    try:
        from app.core.runner_capabilities import detect_capabilities
        capabilities = detect_capabilities()
    except Exception:  # noqa: BLE001
        capabilities = {}
    return {**capabilities, CAPABILITY: 1, memory_records.CAPABILITY: 1,
            memory_records.STORE_CAPABILITY: 1}




# ---------------------------------------------------------------------------
# Peer discovery
# ---------------------------------------------------------------------------

def peer_backoff_seconds(failures: int) -> float:
    """The wait after ``failures`` consecutive failures: 4 s, 8 s, ... up to 15 min.

    Equal jitter: half the exponential step is fixed, the other half random,
    so peers that went offline together do not retry in lockstep.
    """
    step = min(PEER_BACKOFF_MAX_SECONDS, PEER_BACKOFF_BASE_SECONDS * 2 ** min(max(failures, 1), 20))
    return step / 2 + random.random() * step / 2


def _retry_after_backoff(link: PeerLink) -> None:
    """Wake the sync loop when ``link``'s backoff ends (on its event loop).

    Its idle wait can be much longer than an early backoff, and a pass that
    fails late does so while the loop already waits.
    """
    def due() -> None:
        if (_wake is not None and _links.get(link.device_id) is link and link.failures
                and link.backoff_until <= time.monotonic()):
            _wake.set()

    if _wake is not None and _loop is not None and not _loop.is_closed():
        _loop.call_later(max(0.0, link.backoff_until - time.monotonic()), due)


async def _refresh_links(ctx: engine.NetworkContext) -> None:
    def _read():
        return engine.all_presence(), store.list_members(include_revoked=False)

    presence, members = await asyncio.to_thread(_read)
    # Only the database reads leave the loop; links/locks remain loop-owned.
    for row in members:
        device_id = row["device_id"]
        if device_id == ctx.device_id:
            continue
        endpoints = known_endpoints(row, presence.get(device_id))
        link = _links.get(device_id)
        if link is None:
            _links[device_id] = PeerLink(device_id, endpoints)
        else:
            link.update_endpoints(endpoints)
    for device_id in list(_links):
        member = ctx.member(device_id)
        if member is None or member.status != membership.STATUS_ACTIVE:
            _cancel_pass(_links.pop(device_id))


def online_devices() -> Dict[str, float]:
    """Device id -> seconds since last successful contact, for recently seen peers."""
    now = time.monotonic()
    return {d: now - t for d, t in _last_contact.items() if now - t <= ONLINE_WINDOW_SECONDS}


def link_status() -> List[dict]:
    out = []
    for link in _links.values():
        age = None
        if link.device_id in _last_contact:
            age = round(time.monotonic() - _last_contact[link.device_id], 1)
        out.append({"device_id": link.device_id, "base_url": link.active_url, "endpoints": link.endpoints,
                    "lan_endpoints": link.lan_endpoints, "route": link.route,
                    "lan_error": link.lan_last_error if link.lan is None and link.lan_endpoints else None,
                    "last_error": link.last_error, "last_error_code": link.last_error_code,
                    "sync_warning": link.sync_warning,
                    "stalled_streams": list(link._stalled_streams.values()),
                    "seconds_since_contact": age,
                    "online": age is not None and age <= ONLINE_WINDOW_SECONDS, "syncing": link.syncing})
    return out


def route_of(device_id: str) -> Optional[str]:
    """How sync reaches ``device_id`` right now (``PeerLink.route``), None before the first contact."""
    link = _links.get(device_id)
    return link.route if link is not None else None


def drop_lan_sessions() -> None:
    """Stop using LAN sessions to peers now (the owner turned LAN-direct off)."""
    for link in _links.values():
        link.lan = None


def note_contact(device_id: str) -> None:
    """Called when a peer reached us (token, exchange), so liveness is symmetric.

    A peer that reaches us is up: end our backoff towards it (after it
    rebooted, our link would otherwise skip it for up to a minute) and sync
    now. Only a link in backoff kicks, so two healthy peers do not wake each
    other on every exchange. The failure count stays, and the early redial is
    granted once per failure streak: with one-way reachability (the peer can
    dial us, its advertised addresses are dead from here) every inbound call
    would otherwise restart a redial that times out and delays every other
    peer in the serial sync pass.
    """
    now = time.monotonic()
    _last_contact[device_id] = now
    from app.network.handoff import note_source_contact
    note_source_contact(device_id)
    from app.core.project_setup import note_peer_contact
    note_peer_contact(device_id)
    link = _links.get(device_id)
    if link is None or link.contact_kick_used:
        return
    if link.backoff_until > now or link.failures:
        link.backoff_until = 0.0
        link.contact_kick_used = True
        engine.kick()


def forward_pushed(sender: str) -> None:
    """Wake the sync loop for ops a peer pushed only if another peer may lack them.

    The sender exchanged frontiers with us just before pushing, so a pass back
    to it moves nothing: in a two-worker network every remote write used to
    cost the receiver one extra exchange.
    """
    if any(device_id != sender and link.endpoints for device_id, link in _links.items()):
        engine.kick()


# ---------------------------------------------------------------------------
# Loops
# ---------------------------------------------------------------------------

async def _announce_own_endpoints_if_changed() -> None:
    """Publish presence now when this worker's own addresses changed.

    Peers select the tunnel as soon as they learn of it and stop dialing it
    once it is withdrawn; both should not wait for the presence interval.
    The exchange carries the same list on every pass, but only to peers this
    worker reaches; the presence record also reaches peers that reach us.
    """
    global _advertised
    current = await asyncio.to_thread(engine._own_endpoints)
    if _advertised is None:
        _advertised = current
        return
    if current == _advertised:
        return
    _advertised = current
    capabilities = await asyncio.to_thread(_capabilities)
    await asyncio.to_thread(engine.publish_presence, capabilities=capabilities, version=settings.version,
                            endpoints=current)


def _in_pass(link: PeerLink) -> bool:
    return link._pass_task is not None and not link._pass_task.done()


async def _link_pass(link: PeerLink, client: httpx.AsyncClient, ctx: engine.NetworkContext) -> Optional[dict]:
    """One peer's sync pass and its bookkeeping. Returns its summary, or None when it failed."""
    result = None
    try:
        result = await link.sync_once(client, ctx)
        # Both outbound sync and inbound/control traffic must reset the
        # persisted recovery clock, not just the online-presence cache.
        await asyncio.to_thread(note_contact, link.device_id)
        await asyncio.to_thread(store.upsert_peer, link.device_id, base_url=link.active_url, contacted=True,
                                error=link.last_error)
    except (httpx.HTTPError, PeerError) as exc:
        result = None
        if isinstance(exc, PeerEndpointNotAdvertised):
            link.last_error, link.last_error_code = str(exc), exc.code
        else:
            link.last_error, link.last_error_code = f"{type(exc).__name__}: {exc}"[:200], None
        link.note_failure()
        await asyncio.to_thread(store.upsert_peer, link.device_id, error=link.last_error)
        logger.debug("Peer %s unreachable: %s", link.device_id, link.last_error)
    except Exception:  # noqa: BLE001
        result = None
        link.note_failure()
        logger.warning("Sync with %s failed", link.device_id, exc_info=True)
    _tried_since_hold.add(link.device_id)
    return result


def _cancel_pass(link: PeerLink) -> None:
    """Stop the pass of a link that was removed. Callable from any thread."""
    task = link._pass_task
    if task is not None and not task.done():
        loop = task.get_loop()
        if not loop.is_closed():
            loop.call_soon_threadsafe(task.cancel)


def _pass_done(link: PeerLink, task: asyncio.Task) -> None:
    """A link pass ended. One that ``sync_pass`` no longer waits for wakes
    the sync loop when another pass should follow at once."""
    _link_passes.discard(task)
    if link._pass_task is task:
        link._pass_task = None
    if task.cancelled():
        return
    result = None if task.exception() else task.result()
    if link._pass_awaited or _wake is None or _links.get(link.device_id) is not link:
        return
    wanted, link._pass_wanted = link._pass_wanted, False
    if result is None:
        return  # it failed and is backing off
    if wanted or result.get("received") or result.get("unsettled") or result.get("more"):
        _wake.set()


async def sync_pass(client: httpx.AsyncClient) -> dict:
    ctx = engine.context()
    if ctx is None or ctx.bootstrap_state != engine.BOOTSTRAP_READY:
        return {}
    try:
        await _announce_own_endpoints_if_changed()
    except Exception:  # noqa: BLE001 — the presence loop publishes the change later
        logger.debug("Could not announce changed addresses", exc_info=True)
    await _refresh_links(ctx)
    global _links_generation
    if ctx.generation != _links_generation:
        # A member joined or left: every peer is worth trying again.
        _links_generation = ctx.generation
        for link in _links.values():
            link.failures, link.backoff_until, link.contact_kick_used = 0, 0.0, False
    results: Dict[str, Any] = {}
    now = time.monotonic()
    # A peer whose earlier pass is still running keeps that pass.
    links = [link for link in list(_links.values())
             if link.endpoints and link.backoff_until <= now and not _in_pass(link)]
    if engine.outbox_held():
        # Rollback protection: one peer at a time, each compared before the
        # next is dialled (``peer_view_clears_hold`` relies on it).
        for link in links:
            result = await _link_pass(link, client, ctx)
            if result is not None:
                results[link.device_id] = result
    elif links:
        # Side by side: a slow, catching-up or unreachable peer does not
        # delay the others.
        tasks: List[asyncio.Task] = []
        for link in links:
            link._pass_wanted, link._pass_awaited = False, True
            link._pass_task = task = asyncio.create_task(_link_pass(link, client, ctx),
                                                         name=f"network-sync-{link.device_id}")
            _link_passes.add(task)
            task.add_done_callback(functools.partial(_pass_done, link))
            tasks.append(task)
        try:
            await asyncio.wait(tasks, timeout=SYNC_PASS_WAIT_SECONDS)
        except asyncio.CancelledError:
            for task in tasks:
                task.cancel()
            raise
        for link, task in zip(links, tasks):
            if not task.done():
                # It carries on; ``_pass_done`` wakes the loop if it has to.
                link._pass_awaited = False
            elif not task.cancelled() and task.result() is not None:
                results[link.device_id] = task.result()
    if engine.outbox_held() and not any(link.endpoints for link in _links.values()):
        # With no peer to compare, local writes may be published. Reachable
        # peers release via their checked view above; a successful HTTP exchange
        # alone must not release a hold when rollback proof was unavailable.
        engine.hold_outbox(False)
        request_scan()
    return results


def _untried_peer(ctx: engine.NetworkContext, peer_device_id: str) -> bool:
    """Another active member we can dial that our pass has not tried yet.

    Read from the database, not ``_links``: before our first pass the links
    do not exist yet. Such a peer may hold the rollback proof one peer's
    view cannot rule out, and our pass reaches it shortly.
    """
    presence = engine.all_presence()
    for row in store.list_members(include_revoked=False):
        device_id = row["device_id"]
        if device_id in (ctx.device_id, peer_device_id) or device_id in _tried_since_hold:
            continue
        member = ctx.member(device_id)
        if member is None or member.status != membership.STATUS_ACTIVE:
            continue
        if dial_endpoints(peer_endpoints(row, presence.get(device_id))):
            return True
    return False


def _advance(view: Dict[str, Dict[str, int]], frontier: Mapping[str, Mapping[str, int]]) -> bool:
    """Raise ``view`` to ``frontier``. Returns whether any stream moved."""
    moved = False
    for origin, streams in frontier.items():
        bucket = view.setdefault(origin, {})
        for key, seq in streams.items():
            if int(bucket.get(key, 0)) < seq:
                bucket[key] = seq
                moved = True
    return moved


def _reached(current: Dict[str, Dict[str, int]], target: Dict[str, Dict[str, int]]) -> bool:
    """Whether local watermarks ``current`` cover every stream in ``target``.

    A stream from an incarnation older than the newest one we hold for its
    origin (the origin restored from a backup) is never applied, so it does
    not count, as in ``_note_stalled_pull``."""
    for origin, streams in target.items():
        local = current.get(origin, {})
        highest = max((int(inc) for inc in local), default=0)
        for inc, seq in streams.items():
            if int(inc) >= highest and int(local.get(str(inc), 0)) < int(seq):
                return False
    return True


def caught_up_since_start() -> bool:
    """Whether this worker holds what the peers it can reach hold.

    Every active peer we can dial must have had a recent sync pass of ours:
    one that pulled its stream to the frontier it named, or one that could
    not reach it (an offline peer: edits on either side of a partition meet
    by the usual last-writer rule, as before). A pass cut short or failed
    after the peer answered, an old pass, one from before this machine slept
    (``RESUME_GAP_SECONDS``, ``RESUME_DRIFT_SECONDS``), no pass yet, or a first state copy still
    arriving all mean our copy may be hours old. True without a network.
    Automatic work that acts on replicated state (the snooze wake) waits for
    this. Runs in a worker thread (it reads members and presence).
    """
    global _gate_checked_at, _resumed_at
    ctx = engine.context()
    if ctx is None:
        return True
    now, mono = time.time(), _awake_seconds()
    if _gate_checked_at is not None:
        wall_gap = now - _gate_checked_at[0]
        if wall_gap > RESUME_GAP_SECONDS or wall_gap - (mono - _gate_checked_at[1]) > RESUME_DRIFT_SECONDS:
            _resumed_at = now
            # A LAN that failed before the sleep (another network, say) may
            # work now, and a backoff from before the sleep is stale: sync
            # every peer now, on every route, before calling one offline.
            for link in list(_links.values()):
                link.lan_retry_at = 0.0
                link.reset_backoff()
            _kick_from_thread()
    _gate_checked_at = (now, mono)
    if ctx.bootstrap_state != engine.BOOTSTRAP_READY:
        return False
    presence = engine.all_presence()
    for row in store.list_members(include_revoked=False):
        device_id = row["device_id"]
        member = ctx.member(device_id)
        if device_id == ctx.device_id or member is None or member.status != membership.STATUS_ACTIVE:
            continue
        if not dial_endpoints(peer_endpoints(row, presence.get(device_id))):
            continue
        link = _links.get(device_id)
        last = link.last_pass if link is not None else None
        if last is None:
            return False
        at, outcome = last
        if outcome == PASS_BEHIND or at < _resumed_at or now - at > PASS_FRESH_SECONDS[outcome]:
            return False
    return True


def release_hold_for_peer_view(peer_device_id: str, view: Any, *, own_exchange: bool = False) -> bool:
    """Open the outbox on what an authenticated peer that reached us holds of our stream.

    ``view`` is the peer's ``{incarnation: last_seq}`` for this device, the
    same claim ``PeerLink._check_rollback`` reads from an exchange we start.
    With one-way reachability (the peer reaches us, we cannot dial it) our
    own pass never completes, and the hold would otherwise last until we can
    (#1621). A peer that holds nothing of our current or a newer incarnation
    past our own log is evidence that we were not restored from a backup
    behind it. A claim past our log keeps the hold: only an exchange we start
    can fetch the signed op that proves a rollback. Until our own pass has
    tried every other peer we can dial, or while it is comparing streams
    with one, that comparison decides; so does our exchange with this peer
    while it is applying a required state copy (``copying_held``), unless
    ``own_exchange`` says that exchange is the caller. Runs in a worker
    thread. Returns True when this call opened the outbox.
    """
    if not peer_view_clears_hold(peer_device_id, view, own_exchange=own_exchange):
        return False
    if not engine.outbox_held():
        return False
    engine.hold_outbox(False)
    logger.info("Publishing resumed: peer %s holds none of this worker's stream past its own log",
                peer_device_id)
    request_scan()
    return True


def peer_view_clears_hold(peer_device_id: str, view: Any, *, own_exchange: bool = False) -> bool:
    """Whether ``view`` would open a held outbox (``release_hold_for_peer_view``)."""
    if not engine.outbox_held() or not isinstance(view, dict):
        return False
    if any(device_id != peer_device_id and link._sync_lock.locked() for device_id, link in list(_links.items())):
        return False
    # A state copy from this same peer is pending: a release now would let the
    # scanner sign rows that copy deletes. Its own exchange decides after it.
    link = _links.get(peer_device_id)
    if link is not None and link.copying_held and not own_exchange:
        return False
    ctx = engine.context()
    if ctx is None or ctx.bootstrap_state != engine.BOOTSTRAP_READY:
        return False
    if _untried_peer(ctx, peer_device_id):
        return False
    current = ctx.identity.incarnation
    claims: Dict[int, int] = {}
    for incarnation, seq in view.items():
        try:
            incarnation, seq = int(incarnation), int(seq)
        except (TypeError, ValueError):
            return False
        if incarnation >= current and seq > 0:
            claims[incarnation] = seq
    if any(incarnation > current for incarnation in claims):
        return False  # a newer incarnation of ours exists somewhere
    if claims:
        with store.get_db() as conn:
            held = store.own_watermark(conn.cursor(), ctx.device_id, current)
        if claims[current] > held:
            return False
    return True


async def liveness_loop() -> None:
    """Invalidate readers on contact expiry even if sync is blocked or idle.

    Presence/runtime records are not contact evidence. This observes only the
    monotonic contact clock used by the runner directory, without DB reads.
    """
    from app.core.global_events import global_events

    previous: set[str] = set()
    while True:
        current = set(online_devices())
        if current != previous:
            for resource in ("network", "sessions"):
                for kind in ("admin", "api_user", "account", "paired"):
                    global_events.resources_changed(resource, user_type=kind)
            previous = current
        await asyncio.sleep(1.0)


async def sync_loop() -> None:
    global _wake, _sync_client, _file_catch_up
    _wake = asyncio.Event()
    engine.set_kick(_kick_from_thread)
    async with httpx.AsyncClient(follow_redirects=False) as client:
        # Shared with out-of-band head fetches (``fetch_session_head``).
        _sync_client = client
        try:
            await _sync_passes(client)
        finally:
            _sync_client = None
            # Link passes still running use this client: end them, and a file
            # catch-up still running, with the loop.
            passes = list(_link_passes)
            if _file_catch_up is not None:
                passes.append(_file_catch_up)
            for task in passes:
                task.cancel()
            if passes:
                await asyncio.gather(*passes, return_exceptions=True)
            _link_passes.difference_update(passes)
            _file_catch_up = None


async def _catch_up_files() -> bool:
    """Fetch a few missing peer files. True when some arrived while the loop waited.

    One catch-up runs at a time and the loop waits ``SYNC_PASS_WAIT_SECONDS``
    for it, as for a link pass: a holder that stalls on a file does not keep
    the next pass from the other peers. A catch-up that ends later wakes the
    loop when it fetched something, so the next one follows.
    """
    global _file_catch_up
    if _file_catch_up is not None and not _file_catch_up.done():
        return False
    from app.network import blobs
    _file_catch_up = task = asyncio.create_task(blobs.fetch_missing(limit=4), name="network-file-catch-up")
    try:
        await asyncio.wait([task], timeout=SYNC_PASS_WAIT_SECONDS)
    except asyncio.CancelledError:
        task.cancel()
        raise
    if not task.done():
        task.add_done_callback(_files_caught_up)
        return False
    return _files_fetched(task)


def _files_fetched(task: asyncio.Task) -> bool:
    if task.cancelled():
        return False
    if task.exception() is not None:
        logger.debug("Peer file catch-up will retry", exc_info=task.exception())
        return False
    return bool(task.result())


def _files_caught_up(task: asyncio.Task) -> None:
    if _files_fetched(task) and _wake is not None:
        _wake.set()


async def _sync_passes(client: httpx.AsyncClient) -> None:
    global _kicked
    idle = SYNC_IDLE_SECONDS
    while True:
        if _kicked:
            # Something new to deliver. A pass still running may have read
            # its batch already, so it is followed by another (``_pass_done``).
            _kicked = False
            for link in _links.values():
                if _in_pass(link):
                    link._pass_wanted = True
        try:
            results = await sync_pass(client)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.warning("Sync pass failed", exc_info=True)
            results = {}
        # A push that landed completely needs no follow-up exchange: the
        # peer already compared frontiers with us before we pushed.
        busy = any((r.get("received") or r.get("unsettled")) for r in results.values())
        moved = any(r.get("sent") for r in results.values())
        # A push that stopped at its time budget continues at once.
        more = any(r.get("more") for r in results.values())
        busy = await _catch_up_files() or busy
        if busy or moved:
            idle = SYNC_IDLE_SECONDS
        timeout = SYNC_ACTIVE_SECONDS if busy else idle
        if not more:
            try:
                await asyncio.wait_for(_wake.wait(), timeout=timeout)
                idle = SYNC_IDLE_SECONDS  # woken by a write, a peer or a link pass that ended late
            except asyncio.TimeoutError:
                if not busy:
                    idle = min(idle * 2, SYNC_IDLE_MAX_SECONDS)
        _wake.clear()


async def pending_loop() -> None:
    """Resume committed pending heads at startup, even with every peer offline."""
    dirty = False
    next_exchange = 0.0
    while True:
        if _pending_wake is not None:
            _pending_wake.clear()
        progressed = more = False
        try:
            result = await asyncio.to_thread(engine.resume_pending)
            progressed = bool(result.applied or result.lost or result.rejected)
            more = result._pending_more
            dirty = dirty or progressed
            now = time.monotonic()
            if dirty and (not more or now >= next_exchange):
                engine.kick()
                dirty = False
                next_exchange = now + 1.0
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - local catch-up must survive transient DB errors
            logger.warning("Buffered sync catch-up will retry", exc_info=True)
            if dirty:
                # Publish already-committed work even if the next DB pass fails.
                engine.kick()
                dirty = False
                next_exchange = time.monotonic() + 1.0
        if more or _pending_wake is None:
            await asyncio.sleep(0.0 if more else 1.0 if progressed else 30.0)
        else:
            try:
                await asyncio.wait_for(_pending_wake.wait(), timeout=1.0 if progressed else 30.0)
            except asyncio.TimeoutError:
                pass


def _pending_kick_from_thread() -> None:
    loop, wake = _loop, _pending_wake
    if loop is not None and wake is not None:
        try:
            loop.call_soon_threadsafe(wake.set)
        except RuntimeError:
            pass


def _kick() -> None:
    """Wake the sync loop for something new to deliver (on its event loop)."""
    global _kicked
    if _wake is not None:
        _kicked = True
        _wake.set()


def _kick_from_thread() -> None:
    loop = _loop
    if loop is None or _wake is None:
        return
    try:
        loop.call_soon_threadsafe(_kick)
    except RuntimeError:
        pass


def _scan_kick_from_thread() -> None:
    loop = _loop
    if loop is None or _scan_wake is None:
        return
    try:
        loop.call_soon_threadsafe(_scan_wake.set)
    except RuntimeError:
        pass


_loop: Optional[asyncio.AbstractEventLoop] = None


async def scan_loop() -> None:
    """Back off quiet full scans; local writes wake us without a scan per write.

    Unhooked changes (including external file edits) still get a full scan:
    the next pass starts within SCAN_IDLE_MAX_SECONDS of the last completion.
    """
    global _scan_wake, _full_scan_requested, _dirty_sessions, _owner_candidates
    _scan_wake = asyncio.Event()
    delay = SCAN_INTERVAL_SECONDS
    last_full_scan = float("-inf")
    while True:
        # Snapshot before offloading. Writes during the scan remain queued for
        # the next pass, including writes to a collection already visited.
        _scan_wake.clear()
        with _scan_requests_lock:
            dirty = set(_dirty_collections)
            _dirty_collections.clear()
            sessions = None if _dirty_sessions is None else set(_dirty_sessions)
            _dirty_sessions = set()
            full = _full_scan_requested
            _full_scan_requested = False
            candidates = None if _owner_candidates is None else set(_owner_candidates)
            _owner_candidates = set()
            candidate_collections = set(_owner_collections)
            _owner_collections.clear()
        owner_wake = candidates is None or bool(candidates)
        full = full or (not dirty and not owner_wake) or time.monotonic() - last_full_scan >= SCAN_IDLE_MAX_SECONDS
        published = 0
        started = time.monotonic()
        try:
            if full:
                published = await asyncio.to_thread(engine.scan_all)
            elif owner_wake:
                published = await asyncio.to_thread(
                    _owner_wake_pass, dirty=dirty, sessions=sessions, candidates=candidates,
                    candidate_collections=candidate_collections)
            else:
                catalog = bool(dirty.intersection(policy.CATALOG_COLLECTIONS))
                narrow = {"session_ids": sorted(sessions)} if catalog and sessions else {}
                published = await asyncio.to_thread(
                    engine.scan_all, collections=dirty, include_catalog=catalog, strict=True, **narrow)
            if published:
                logger.debug("Published %d changed records", published)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.warning("Scan pass failed", exc_info=True)
            if not full:
                request_scan()  # Retry through full reconciliation after a failed narrow pass.
        if full:
            last_full_scan = time.monotonic()
        delay = (
            SCAN_INTERVAL_SECONDS if published
            else min(delay * 2, SCAN_IDLE_MAX_SECONDS)
        )
        # Targeted writes must not postpone discovery of external edits/deletes.
        delay = min(delay, max(SCAN_INTERVAL_SECONDS,
                               SCAN_IDLE_MAX_SECONDS - (time.monotonic() - last_full_scan)))
        from app.network import catalog
        if catalog.take_events_backlog():
            rest = min(SCAN_INTERVAL_SECONDS,
                       max(SCAN_BACKLOG_REST_SECONDS, time.monotonic() - started))
            await asyncio.sleep(rest)
            continue
        await _scan_rest(delay)
        if _scan_wake.is_set():
            delay = SCAN_INTERVAL_SECONDS


async def _scan_rest(delay: float) -> None:
    """Wait interruptibly, then debounce once, never once per queued write."""
    urgent = os.environ.get("AI_SHUFFLE_PERF_SCAN_WAKE", "").strip().lower() not in (
        "0", "false", "off", "no")
    if not urgent:
        # Short-lived kill switch: preserve the previous two-second floor.
        await asyncio.sleep(SCAN_INTERVAL_SECONDS)
        delay -= SCAN_INTERVAL_SECONDS
    if not _scan_wake.is_set() and delay > 0:
        try:
            await asyncio.wait_for(_scan_wake.wait(), timeout=delay)
        except asyncio.TimeoutError:
            return
    if urgent and _scan_wake.is_set():
        # A fixed window also handles writes made during the pass. Do not clear
        # the event or the dirty sets here: the next pass takes their snapshot.
        await asyncio.sleep(SCAN_WAKE_DEBOUNCE_SECONDS)


def _owner_wake_pass(*, dirty: set, sessions: Optional[set], candidates: Optional[set],
                     candidate_collections: set) -> int:
    """A narrow pass that also covers hooked owner writes (in the scan thread).

    Only sessions this device owns join the narrow catalog pass: a foreign
    id would widen ``catalog.publish_owned`` to the whole catalog.
    """
    from app.network import catalog as catalog_mod
    dirty = set(dirty)
    if candidates is None:
        dirty.update(candidate_collections)
        sessions = None
    else:
        owned = catalog_mod.owned_session_ids(candidates)
        if owned:
            if not dirty.intersection(policy.CATALOG_COLLECTIONS):
                sessions = set()
            dirty.update(candidate_collections)
            if sessions is not None:
                sessions.update(owned)
                if len(sessions) > SCAN_DIRTY_SESSIONS_MAX:
                    sessions = None
    if not dirty:
        return 0  # every named session is a mirror; its owner publishes it
    catalog = bool(dirty.intersection(policy.CATALOG_COLLECTIONS))
    narrow = {"session_ids": sorted(sessions)} if catalog and sessions else {}
    return engine.scan_all(collections=dirty, include_catalog=catalog, strict=True, **narrow)


PRUNE_INTERVAL_SECONDS = 24 * 3600.0
PRUNE_STARTUP_DELAY_SECONDS = 5 * 60.0


async def prune_loop() -> None:
    """Retention must never hold up presence or compete with startup catch-up."""
    stop = threading.Event()
    try:
        await asyncio.sleep(PRUNE_STARTUP_DELAY_SECONDS)
        while True:
            try:
                pruned = 0
                prune_kwargs: Dict[str, Any] = {"stop": stop}
                ctx = engine.context()
                if ctx is not None and ctx.bootstrap_state == engine.BOOTSTRAP_READY:
                    # Protect the same signed heads across both passes, whatever
                    # their collection and whether another origin superseded them.
                    heads = await asyncio.to_thread(store.retention_heads)
                    prune_kwargs["_heads"] = heads
                    # Copy before crossing into the maintenance thread. These are
                    # authenticated observations, never optimistic push counters.
                    observations = {peer: {"seen_at": _peer_watermark_at[peer],
                                           "watermarks": {o: dict(s) for o, s in marks.items()},
                                           "binding": dict(_peer_watermark_binding.get(peer) or {})}
                                    for peer, marks in _peer_watermarks.items() if peer in _peer_watermark_at}
                    pruned += await asyncio.to_thread(store.prune_transcript_ops, ctx.device_id,
                                                     observations, stop=stop, _heads=heads)
                    # Whole-store memory copies: keep the newest per record,
                    # not 30 days of superseded copies (#1167).
                    pruned += await asyncio.to_thread(store.compact_memory_ops, ctx.device_id,
                                                     observations, stop=stop, _heads=heads)
                    # Same for the session catalog and runtime rows each change republishes.
                    pruned += await asyncio.to_thread(store.compact_session_ops, ctx.device_id,
                                                     observations, stop=stop, _heads=heads)
                # Shrink append-only history before the legacy superseded-record
                # scan; otherwise millions of unique event ids can exhaust its
                # statement budget before transcript retention gets a turn.
                pruned += await asyncio.to_thread(store.prune_ops, **prune_kwargs)
                if pruned:
                    logger.info("Pruned %d old sync operations", pruned)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.warning("Sync operation pruning failed", exc_info=True)
            await asyncio.sleep(PRUNE_INTERVAL_SECONDS)
    finally:
        # Cancelling to_thread alone does not stop its worker. Each SQL statement
        # is timeout-bounded; do not let the thread start another batch on stop.
        stop.set()


async def expiry_loop() -> None:
    """Small, frequent retention is independent of heartbeats and daily op pruning."""
    from app.db.async_database import run_maintenance
    from app.network import peer_snapshot

    await asyncio.sleep(PRUNE_STARTUP_DELAY_SECONDS)
    while True:
        try:
            await run_maintenance(store.expire_conflicts)
            await run_maintenance(store.expire_joins)
            from app.network import session_runtime
            await run_maintenance(session_runtime.prune_owned)
            await asyncio.to_thread(peer_snapshot.cleanup)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.warning("Network expiry failed", exc_info=True)
        await asyncio.sleep(PRESENCE_INTERVAL_SECONDS)


async def presence_loop() -> None:
    while True:
        try:
            capabilities = await asyncio.to_thread(_capabilities)
            await asyncio.to_thread(engine.publish_presence, capabilities=capabilities, version=settings.version)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.debug("Presence publish failed", exc_info=True)
        await asyncio.sleep(PRESENCE_INTERVAL_SECONDS)


def request_scan(collections: Optional[List[str]] = None, *,
                 session_ids: Optional[Iterable[str]] = None, owned_only: bool = False) -> None:
    """Coalesce shared/catalog writes; unknown changes reconcile fully.

    ``session_ids`` names the sessions a catalog write touched. Without it,
    the next catalog pass covers every session.

    ``owned_only`` is for post-commit hooks that cannot tell a mirrored
    session from an owned one without a database read (they may run on the
    event loop): the scanner drops the sessions this device does not own,
    and a wake that names none of its own sessions publishes nothing.
    """
    global _full_scan_requested, _dirty_sessions, _owner_candidates
    if owned_only:
        names = [name for name in (collections or ()) if name in policy.CATALOG_COLLECTIONS]
        ids = {sid for sid in (session_ids or ()) if isinstance(sid, str) and sid}
        if not names or not ids:
            return
        with _scan_requests_lock:
            _owner_collections.update(names)
            if _owner_candidates is not None:
                _owner_candidates.update(ids)
                if len(_owner_candidates) > SCAN_DIRTY_SESSIONS_MAX:
                    _owner_candidates = None
        _scan_kick_from_thread()
        return
    with _scan_requests_lock:
        if not collections or any(
                name not in policy.SCANNED_COLLECTIONS and name not in policy.CATALOG_COLLECTIONS
                and name != "memory"
                for name in collections):
            _full_scan_requested = True
        else:
            _dirty_collections.update(collections)
            if any(name in policy.CATALOG_COLLECTIONS for name in collections) and _dirty_sessions is not None:
                ids = {sid for sid in (session_ids or ()) if isinstance(sid, str) and sid}
                _dirty_sessions.update(ids)
                if not ids or len(_dirty_sessions) > SCAN_DIRTY_SESSIONS_MAX:
                    _dirty_sessions = None
    _scan_kick_from_thread()


def start() -> List[asyncio.Task]:
    global _loop, _pending_wake
    _loop = asyncio.get_running_loop()
    _pending_wake = asyncio.Event()
    engine.set_pending_kick(_pending_kick_from_thread)
    # Publish nothing until this device's stream has been compared with a
    # peer or the account feed (or there is nobody to compare with): a
    # worker restored from a backup must move to a new incarnation before it
    # reuses sequence numbers peers already hold under other content.
    engine.hold_outbox(True)
    _tried_since_hold.clear()
    _tasks[:] = [
        asyncio.create_task(sync_loop(), name="network-sync"),
        asyncio.create_task(scan_loop(), name="network-scan"),
        asyncio.create_task(pending_loop(), name="network-pending"),
        asyncio.create_task(presence_loop(), name="network-presence"),
        asyncio.create_task(prune_loop(), name="network-prune"),
        asyncio.create_task(expiry_loop(), name="network-expiry"),
        asyncio.create_task(liveness_loop(), name="network-liveness"),
        asyncio.create_task(transcripts.loop(), name="network-transcripts"),
    ]
    return list(_tasks)


async def stop() -> None:
    global _loop, _pending_wake
    for task in _tasks:
        task.cancel()
    for task in _tasks:
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
    _tasks.clear()
    _loop = None
    _pending_wake = None
    engine.set_pending_kick(None)
    engine.set_kick(None)
    engine.hold_outbox(False)


def forget_peers() -> None:
    """Drop every peer link and contact record (the worker left its network)."""
    global _links_generation, _state_copy, _receiving_state, _kicked
    _state_copy = None
    _receiving_state, _kicked = None, False
    _copy_queue.clear()
    _applying.clear()
    for link in list(_links.values()):
        _cancel_pass(link)
    _links.clear()
    _links_generation = None
    _last_contact.clear()
    _peer_watermarks.clear()
    _peer_watermark_at.clear()
    _peer_watermark_binding.clear()
    _snapshot_peers.clear()
    _peer_catalog_backlog.clear()
    _served.clear()
    with _session_watermark_lock:
        _session_interests.clear()
        _session_watermarks.clear()
    _head_fetches.clear()  # a running fetch finishes on its own; its link is gone
    _head_fetch_at.clear()
    _tried_since_hold.clear()


def reset_for_tests() -> None:
    global _full_scan_requested, _dirty_sessions, _advertised, _owner_candidates, _pending_wake
    global _gate_checked_at, _resumed_at
    _pending_wake = None
    _gate_checked_at, _resumed_at = None, 0.0
    engine.set_pending_kick(None)
    global _file_catch_up
    forget_peers()
    _link_passes.clear()
    _file_catch_up = None
    lan.reset_for_tests()
    _advertised = None
    with _scan_requests_lock:
        _dirty_collections.clear()
        _dirty_sessions = set()
        _full_scan_requested = False
        _owner_candidates = set()
        _owner_collections.clear()

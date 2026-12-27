"""What changed while a worker was away, as it is now, instead of every step.

A worker back after hours used to replay the operation log: every version of
every record and every streamed fragment, a batch at a time, with each batch
redrawing the app. The time grew with everything that had happened. Now a
worker that is far behind (``wanted``) names its position and the peer answers
with the current version of each record that changed past it. A chat that ran
all day is one row, not thousands. The transcripts among them are only named,
and follow in the background from where this worker's copies end, an open chat
first (``app.network.transcripts``).

Why nothing is lost or applied twice
    The rules are those of a state copy (``peer_snapshot``), whose pages this
    reuses. The answer names the peer's watermarks ``W``, read in the same view
    as the list of changed records. Records go through the snapshot rules (last
    writer wins by clock, unsigned local edits are signed first), so a page
    read later than ``W`` or applied twice does no harm. ``W`` is adopted, and
    the transcripts owed are recorded, only in the last page's transaction. The
    sync loop then tails every stream from ``W``.

    A catch-up cut off before that leaves records that are merely newer than
    this worker's position; the next one, or the log, continues from there.

Gaps in the log
    A worker that caught up this way holds no operations for what it skipped,
    and pruning removes old ones anywhere. Such a stream is answered from the
    current records by clock (``store.changed_since``), so a worker away for
    longer than the log reaches does not need the full copy either.

An older peer does not offer this (``catch_up`` in its exchange answer) and is
synced as before.
"""
from __future__ import annotations

import copy as copy_module
import logging
import threading
import time
import uuid
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Any, ContextManager, Dict, List, Optional, Tuple

from app.db import network as store
from app.db.base import get_db
from app.network import crypto, engine, envelope as envelope_mod, keyring, membership, peer_snapshot, policy, transcripts

logger = logging.getLogger(__name__)

#: What an exchange answer offers (``catch_up``) and a reply's ``format``.
VERSION = 1
PATH = "/api/v1/network/peer/catch-up"
#: Behind by this many operations, a worker catches up instead of replaying them.
#: Below one sync batch: replaying even one of mixed records can take seconds.
MIN_OPERATIONS = 250
#: Record bytes (before compression) in one reply, and records per sealed page.
REPLY_BYTES = 4 * 1024 * 1024
PAGE_ITEMS = 500
REQUEST_TIMEOUT = 60.0
#: How long a peer keeps the list of changed records between two replies.
LISTING_SECONDS = 300.0
LISTINGS_MAX = 8


def deficit(marks: Dict[str, Dict[str, int]], theirs: Dict[str, Dict[str, int]], own_device: str) -> int:
    """Operations the holder of ``marks`` lacks of ``theirs``, its own streams aside."""
    missing = 0
    for origin, streams in theirs.items():
        if origin == own_device:
            continue
        held = marks.get(origin) or {}
        newest = max((int(inc) for inc in held), default=0)
        missing += sum(max(0, int(head) - int(held.get(str(inc), 0)))
                       for inc, head in streams.items() if int(inc) >= newest)
    return missing


def wanted(marks: Dict[str, Dict[str, int]], theirs: Dict[str, Dict[str, int]], own_device: str) -> bool:
    return deficit(marks, theirs, own_device) >= MIN_OPERATIONS


# ---------------------------------------------------------------------------
# Serving side
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _Listing:
    """The changed records of one catch-up, between its replies."""

    recipient: str
    network_id: str
    generation: int
    watermarks: Dict[str, Dict[str, int]]
    records: List[Tuple[str, str]]  # (collection, record id), parents first
    created: float


_lock = threading.Lock()
_listings: Dict[str, _Listing] = {}


def reset_for_tests() -> None:
    with _lock:
        _listings.clear()


def _positions(value: Any, what: str) -> Dict[str, Dict[str, int]]:
    """A ``{origin: {incarnation: number}}`` map from a peer, checked."""
    if not isinstance(value, dict) or len(value) > 1000:
        raise ValueError(f"Invalid {what}")
    for origin, streams in value.items():
        if not isinstance(streams, dict) or len(streams) > 1000 or any(
                not str(inc).isdigit() or type(number) is not int or number < 0 for inc, number in streams.items()):
            raise ValueError(f"Invalid {what}")
    return {origin: {str(int(inc)): number for inc, number in streams.items()} for origin, streams in value.items()}


def _changed(cursor, conn, recipient: str, watermarks: dict, clocks: dict, ctx: engine.NetworkContext):
    heads = store.local_watermarks(conn)
    changed, events = store.changed_since(cursor, watermarks, heads=heads, exclude_origin=recipient, clocks=clocks)
    preserved = store.preserved_builtin_ids(_conn=conn)
    if preserved and changed.get("permission_rules"):
        # These agents were kept locally without an operation of their own;
        # a rule that names one needs it (``store.requires_snapshot``).
        changed.setdefault("agents", set()).update(preserved)
    if "system_settings" in changed:
        changed["system_settings"] -= set(policy.RETIRED_SHARED_SETTING_KEYS)
    records = [(coll.name, record_id) for coll in policy.ordered_collections()
               for record_id in sorted(changed.get(coll.name, ()))]
    listing = _Listing(recipient, ctx.network_id, ctx.generation, heads, records, time.monotonic())
    return listing, events


def _chunks(cursor, records: List[Tuple[str, str]], position: int, recipient: str,
            ctx: engine.NetworkContext) -> Tuple[List[dict], int]:
    """Sealed pages from ``position`` on, one collection each, and the position after them."""
    from app.network import nested_secret_sync
    chunks: List[dict] = []
    budget = REPLY_BYTES
    while position < len(records) and budget > 0:
        name = records[position][0]
        coll = policy.collection(name)
        ids = []
        for collection, record_id in records[position:position + PAGE_ITEMS]:
            if collection != name:
                break
            ids.append(record_id)
        rekey = None
        if coll.map_secrets is not None:
            rekey = nested_secret_sync.enabled(cursor) and nested_secret_sync.enabled(cursor, recipient=recipient)
        versions = store.records_for_ids(cursor, name, ids)
        items = []
        for record_id in ids:
            if budget <= 0:
                break
            position += 1
            version = versions.get(record_id)
            if version is None:
                continue
            item = engine.snapshot_item(cursor, coll, version, nested_rekey=rekey)
            if item["deleted"] and not bool(version["deleted"]):
                continue  # no readable row here is not a deletion (``engine._snapshot_page``)
            if item["record"] is not None:
                budget -= len(envelope_mod.record_bytes(item["record"]))
            items.append(item)
        if items:
            chunks.append(engine.seal_snapshot_chunk(name, 0, items, False, ctx=ctx, encoding="zlib"))
    return chunks, position


def serve(recipient: str, body: Any) -> dict:
    """One signed reply: records that changed past the caller's position.

    The first request carries ``watermarks`` and ``clocks``. While ``next`` is
    set, the caller repeats it with the reply's ``token`` and ``position``.
    """
    if not isinstance(body, dict):
        raise ValueError("Body must be an object")
    token, position = body.get("token"), body.get("position", 0)
    if type(position) is not int or position < 0 or not (token is None or isinstance(token, str)):
        raise ValueError("Invalid catch-up request")
    ctx = engine.require_context()
    peer_snapshot._refuse_partial()
    member = ctx.member(recipient)
    if member is None or member.status != membership.STATUS_ACTIVE:
        raise ValueError("Peer is no longer a member")
    listing = None
    if token is not None:
        with _lock:
            listing = _listings.get(token)
        if (listing is None or listing.recipient != recipient or listing.network_id != ctx.network_id
                or listing.generation != ctx.generation or time.monotonic() - listing.created > LISTING_SECONDS):
            raise ValueError("This catch-up expired; start again")
    events: Dict[str, int] = {}
    with get_db() as conn:
        cursor = conn.cursor()
        # The watermarks must describe exactly what the list below was read from.
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        if transcripts.has_backfill(cursor):
            raise ValueError("This worker is still receiving its transcripts")
        if listing is None:
            token, position = uuid.uuid4().hex, 0
            listing, events = _changed(cursor, conn, recipient, _positions(body.get("watermarks"), "watermarks"),
                                       _positions(body.get("clocks") or {}, "clocks"), ctx)
        chunks, after = _chunks(cursor, listing.records, position, recipient, ctx)
    more = after < len(listing.records)
    with _lock:
        now = time.monotonic()
        for key in [k for k, held in _listings.items() if now - held.created > LISTING_SECONDS or k == token]:
            del _listings[key]
        if more:
            while len(_listings) >= LISTINGS_MAX:
                del _listings[min(_listings, key=lambda k: _listings[k].created)]
            _listings[token] = listing
    reply = {"format": VERSION, "network_id": ctx.network_id, "publisher": ctx.device_id, "recipient": recipient,
             "generation": ctx.generation, "token": token, "position": position, "next": after if more else None,
             "total": len(listing.records), "watermarks": listing.watermarks, "chunks": chunks}
    if position == 0:
        reply["keyring"] = keyring.for_recipient(ctx, member.encryption_public)
        reply["transcripts"] = events
    reply["signature"] = crypto.b64u_encode(crypto.sign(ctx.identity.signing_private, crypto.canonical_json(reply)))
    return reply


# ---------------------------------------------------------------------------
# Receiving side
# ---------------------------------------------------------------------------

@dataclass
class CatchUp:
    """One catch-up from ``publisher``, over all its replies."""

    publisher: str
    marks: Dict[str, Dict[str, int]]
    trusted: Optional[engine.NetworkContext] = None
    token: Optional[str] = None
    position: int = 0
    floor: Dict[str, Dict[str, int]] = field(default_factory=dict)
    events: Dict[str, int] = field(default_factory=dict)
    touched: List[Tuple[str, str, str]] = field(default_factory=list)
    applied: int = 0
    queued: int = 0
    done: bool = False

    def request(self) -> dict:
        if self.token is not None:
            return {"token": self.token, "position": self.position}
        return {"watermarks": self.marks, "clocks": store.stream_clocks(self.marks)}

    def _verify(self, reply: Any) -> List[dict]:
        """The reply's opened pages, once it proves to be the publisher's answer to our request."""
        ctx = engine.require_context()
        member = ctx.member(self.publisher)
        if member is None or member.status != membership.STATUS_ACTIVE:
            raise ValueError("Catch-up source is not an active member")
        if not isinstance(reply, dict) or not isinstance(reply.get("chunks"), list):
            raise ValueError("Malformed catch-up reply")
        try:
            signed = crypto.verify(member.signing_public,
                                   crypto.canonical_json({k: v for k, v in reply.items() if k != "signature"}),
                                   crypto.b64u_decode(reply.get("signature") or ""))
        except Exception:  # noqa: BLE001 - anything that does not verify is refused
            signed = False
        if (not signed or reply.get("format") != VERSION or reply.get("network_id") != ctx.network_id
                or reply.get("publisher") != self.publisher or reply.get("recipient") != ctx.device_id):
            raise ValueError("Catch-up reply did not verify")
        after = reply.get("next")
        if (reply.get("position") != self.position or not isinstance(reply.get("token"), str)
                or (self.token is not None and reply["token"] != self.token)
                or not (after is None or (type(after) is int and after > self.position))):
            raise ValueError("Catch-up reply does not answer the request")
        floor = _positions(reply.get("watermarks"), "watermarks")
        if self.trusted is None:
            events = reply.get("transcripts")
            if not isinstance(events, dict) or any(type(seq) is not int or seq < 0 for seq in events.values()):
                raise ValueError("Malformed catch-up reply")
            trusted = copy_module.deepcopy(ctx)
            peer_snapshot.adopt_keys(trusted, reply.get("keyring") or {})
            self.trusted, self.token, self.floor, self.events = trusted, reply["token"], floor, events
        elif floor != self.floor:
            raise ValueError("Catch-up reply does not answer the request")
        bodies = []
        for chunk in reply["chunks"]:
            opened = engine.open_snapshot_chunk(chunk, ctx=self.trusted)
            if opened["device_id"] != self.publisher or opened["collection"] in transcripts.DEFERRED_COLLECTIONS:
                raise ValueError("Malformed catch-up reply")
            bodies.append(opened)
        return bodies

    def apply(self, reply: Any, *, signing: Optional[ContextManager] = None) -> None:
        """Apply one reply in one transaction; the last one also moves this worker's position."""
        first = self.trusted is None
        bodies = self._verify(reply)
        trusted, last = self.trusted, reply["next"] is None
        touched: List[Tuple[str, str, str]] = []
        with signing or nullcontext(), get_db() as conn:
            cursor = conn.cursor()
            state = store.lock_state(cursor)
            current = engine.load_context(conn, publish=False)
            member = current.member(self.publisher) if current is not None else None
            if (state is None or state["network_id"] != trusted.network_id
                    or member is None or member.status != membership.STATUS_ACTIVE):
                raise ValueError("Membership changed during the catch-up")
            if first:
                trusted.members = copy_module.deepcopy(current.members)
                trusted.generation = current.generation
            # Before any page (#1399), as for a state copy.
            engine._lock_deleted_connectors(cursor, [
                {**item, "collection": body["collection"]} for body in bodies
                if body["collection"] == "connectors" for item in body["items"] if item.get("deleted")])
            applied = 0
            for chunk, body in zip(reply["chunks"], bodies):
                applied += engine.apply_snapshot_chunk(chunk, ctx=trusted, _conn=conn, body=body, _touched=touched)
            queued = 0
            if last:
                engine.adopt_watermarks(self.floor, ctx=trusted, _conn=conn)
                queued = transcripts.extend(cursor, publisher=self.publisher, floor=self.floor, changed=self.events,
                                            ctx=trusted)
        # Committed from here on.
        self.touched.extend(touched)
        self.applied += applied
        self.position, self.done, self.queued = reply["next"] or 0, last, queued

    def finish(self) -> None:
        """Tell the app once about everything that was applied, also when a later reply failed."""
        if self.touched:
            ctx = engine.load_context()
            if any(collection in ("membership", "member_names") for collection, _, _ in self.touched):
                engine._ensure_safe_write_key(ctx)
        if self.queued:
            transcripts.after_commit()
        engine._notify(self.touched)

"""What changed while a worker was away, as it is now, instead of every step.

A worker back after hours used to replay the operation log: every version of
every record and every streamed fragment, a batch at a time, with each batch
redrawing the app. The time grew with everything that had happened. Now a
worker that is far behind (``wanted``) names its position and the peer answers
with the current version of each record that changed past it. A chat that ran
all day is one row, not thousands.

The steps
    1. Every changed record except transcript events, in a few replies. The
       app is told once and shows the current state. Memberships wait for
       step 3: they need the operations that say when they were issued.
    2. The transcript events that changed, deletions included, chat by chat:
       the ones on someone's screen first, then the newest.
    3. This worker's position moves to the peer's watermarks ``W``, and the
       signed operations others may ask it for are kept (``stream_evidence``).

Why nothing is lost or applied twice
    ``W`` and the list of what changed are read in one view. Records go
    through the rules of a state copy (last writer wins by clock, unsigned
    local edits are signed first), so one read later than ``W`` or applied
    twice does no harm. The position moves only once everything up to ``W`` is
    here, so this worker never claims, or passes on, what it does not hold. A
    catch-up cut off before that leaves records that are merely newer than the
    position; the next one, or the log, continues from there. Operations past
    ``W`` that arrive meanwhile wait in ``sync_pending``; those up to ``W``
    are left to the catch-up (``engine.skip_streams``). Had some been applied
    all the same, while it was interrupted, it starts over from there.

What a current version does not say
    Operations are refused past the point where their origin was removed from
    the network. A record alone does not name its place in the stream, so one
    of a removed device's that may lie past that point ends the catch-up, and
    the operations decide. Where the log lacks those, it is left out if this
    worker already holds all it accepts (``CatchUp._refuse_removed``).
    An agent deleted and created again under one id travels with its deletion,
    or the grants of the old one would pass on. A worker that holds the new
    agent already, but not yet the deletion's place in the stream, leaves the
    agent out of its own answers until it does (``_ahead``).

Gaps in the log
    A worker that caught up this way holds no operations for what it skipped,
    and pruning removes old ones anywhere. Such a stream is answered from the
    current records by clock (``store.changed_since``), so a worker away for
    longer than the log reaches does not need the full copy either.

A worker that cannot reach the other one
    Then the one ahead delivers the same replies itself (``receive``).

An older peer does not offer this (``catch_up`` in its exchange answer) and is
synced as before.
"""
from __future__ import annotations

import copy as copy_module
import logging
import threading
import time
import uuid
from array import array
from bisect import bisect_right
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
DELIVER_PATH = PATH + "/deliver"
#: Behind by this many operations, a worker catches up instead of replaying them.
#: Below one sync batch: replaying even one of mixed records can take seconds.
MIN_OPERATIONS = 250
#: Record bytes (before compression) in one reply, and records per sealed page.
REPLY_BYTES = 4 * 1024 * 1024
PAGE_ITEMS = 500
#: What a record counts for beyond its content, so a reply of deletions (which
#: carry none) is bounded too: they apply one by one, fresh events in bulk.
RECORD_COST = 2048
EVENT_COST = 512
#: Chats asked for in one request.
REQUEST_SESSIONS = 32
REQUEST_TIMEOUT = 60.0
#: How long after a reply the peer still knows what the catch-up is about.
LISTING_SECONDS = 300.0
LISTINGS_MAX = 8

Marks = Dict[str, Dict[str, int]]


class Restart(ValueError):
    """This worker's position moved during the catch-up; start over from there."""


def deficit(marks: Marks, theirs: Marks, own_device: str) -> int:
    """Operations the holder of ``marks`` lacks of ``theirs``, its own streams aside."""
    missing = 0
    for origin, streams in store.takable_streams(marks, theirs, own_device).items():
        held = marks.get(origin) or {}
        missing += sum(max(0, int(head) - int(held.get(str(inc), 0))) for inc, head in streams.items())
    return missing


def wanted(marks: Marks, theirs: Marks, own_device: str) -> bool:
    return deficit(marks, theirs, own_device) >= MIN_OPERATIONS


# ---------------------------------------------------------------------------
# Serving side
# ---------------------------------------------------------------------------

@dataclass
class _Listing:
    """What one catch-up is about, between its replies."""

    recipient: str
    network_id: str
    generation: int
    watermarks: Marks
    records: List[Tuple[str, str]]  # (collection, record id), what others refer to first
    events: Dict[str, array]  # session id -> changed seqs, newest session first
    recreated: Dict[str, dict]  # agent id -> the deletion before its current version
    used: float


_lock = threading.Lock()
_listings: Dict[str, _Listing] = {}
# Agents created anew that a catch-up brought before this worker's position
# covers their deletion: {own device id: {agent id: that deletion}}.
_ahead: Dict[str, Dict[str, dict]] = {}


def reset_for_tests() -> None:
    with _lock:
        _listings.clear()
        _ahead.clear()
    _delivered.clear()


def _positions(value: Any, what: str) -> Marks:
    """A ``{origin: {incarnation: number}}`` map from a peer, checked."""
    if not isinstance(value, dict) or len(value) > 1000:
        raise ValueError(f"Invalid {what}")
    for streams in value.values():
        if not isinstance(streams, dict) or len(streams) > 1000 or any(
                not str(inc).isdigit() or type(number) is not int or number < 0 for inc, number in streams.items()):
            raise ValueError(f"Invalid {what}")
    return {origin: {str(int(inc)): number for inc, number in streams.items()} for origin, streams in value.items()}


def _in_order(cursor, name: str, ids: List[str]) -> List[str]:
    """``ids`` with each record after the ones of its collection it refers to."""
    if name == "membership":
        # A device issues records only once it holds its own certificate, at a later clock.
        clocks: Dict[str, Tuple[int, str]] = {}
        for start in range(0, len(ids), PAGE_ITEMS):
            for record_id, row in store.records_for_ids(cursor, name, ids[start:start + PAGE_ITEMS]).items():
                clocks[record_id] = (int(row["clock"]), row["origin_device_id"])
        return sorted(ids, key=lambda record_id: (clocks.get(record_id, (0, "")), record_id))
    if name != "sessions":
        return ids
    parents: Dict[str, Optional[str]] = {}
    for start in range(0, len(ids), PAGE_ITEMS):
        part = ids[start:start + PAGE_ITEMS]
        cursor.execute(f"SELECT id, parent_session_id FROM sessions WHERE id IN ({', '.join(['%s'] * len(part))})",
                       tuple(part))
        parents.update((row["id"], row["parent_session_id"]) for row in cursor.fetchall())
    ordered: Dict[str, None] = {}
    for record_id in ids:
        line = []
        while record_id is not None and record_id not in ordered and record_id not in line:
            line.append(record_id)
            parent = parents.get(record_id)
            record_id = parent if parent in parents else None
        ordered.update(dict.fromkeys(reversed(line)))
    return list(ordered)


def _newest_first(cursor, events: Dict[str, array]) -> Dict[str, array]:
    """``events`` by chat, the last used first; without the chats that are deleted here."""
    ids = sorted(events)
    order: List[Tuple[str, str]] = []
    for start in range(0, len(ids), PAGE_ITEMS):
        part = ids[start:start + PAGE_ITEMS]
        cursor.execute(f"SELECT id, updated_at FROM sessions WHERE id IN ({', '.join(['%s'] * len(part))})",
                       tuple(part))
        held = {row["id"]: str(row["updated_at"] or "") for row in cursor.fetchall()}
        absent = [session_id for session_id in part if session_id not in held]
        # As the recipient decides it (``engine._lock_mirror_event_counters``).
        gone = set(store.records_for_ids(cursor, "sessions", absent)) if absent else set()
        gone |= store.deleted_session_ids(cursor, absent)
        order += [(held.get(session_id, ""), session_id) for session_id in part if session_id not in gone]
    return {session_id: events[session_id] for _, session_id in sorted(order, reverse=True)}


def _list_changes(cursor, conn, recipient: str, marks: Marks, clocks: Marks, ctx: engine.NetworkContext) -> _Listing:
    own = store.local_watermarks(conn)
    heads = store.takable_streams(marks, own, recipient)
    changed, events = store.changed_since(cursor, marks, heads=heads, clocks=clocks)
    preserved = store.preserved_builtin_ids(_conn=conn)
    if preserved and changed.get("permission_rules"):
        # These agents were kept locally without an operation of their own;
        # a rule that names one needs it (``store.requires_snapshot``).
        changed.setdefault("agents", set()).update(preserved)
    if "system_settings" in changed:
        changed["system_settings"] -= set(policy.RETIRED_SHARED_SETTING_KEYS)
    with _lock:
        ahead = _ahead.get(ctx.device_id) or {}
        for agent_id, deleted in list(ahead.items()):
            if int((own.get(deleted["origin_device_id"]) or {}).get(deleted["incarnation"], 0)) >= deleted["seq"]:
                del ahead[agent_id]
        if "agents" in changed:
            changed["agents"] -= set(ahead)
    records = [(coll.name, record_id) for coll in policy.ordered_collections()
               for record_id in _in_order(cursor, coll.name, sorted(changed.get(coll.name, ())))]
    return _Listing(recipient, ctx.network_id, ctx.generation, heads, records, _newest_first(cursor, events),
                    store.recreated_agents(cursor, marks, heads=heads), time.monotonic())


def _cost(item: dict, base: int) -> int:
    return base if item["record"] is None else base + len(envelope_mod.record_bytes(item["record"]))


def _record_pages(cursor, listing: _Listing, position: int, ctx: engine.NetworkContext) -> Tuple[List[dict], int]:
    """Sealed pages from ``position`` on, one collection each, and the position after them."""
    from app.network import nested_secret_sync
    records, chunks, budget = listing.records, [], REPLY_BYTES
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
            rekey = (nested_secret_sync.enabled(cursor)
                     and nested_secret_sync.enabled(cursor, recipient=listing.recipient))
        versions = store.records_for_ids(cursor, name, ids)
        items = []
        for record_id in ids:
            if budget <= 0:
                break
            position += 1
            budget -= RECORD_COST
            version = versions.get(record_id)
            if version is None:
                continue
            item = engine.snapshot_item(cursor, coll, version, nested_rekey=rekey)
            if item["deleted"] and not bool(version["deleted"]):
                continue  # no readable row here is not a deletion (``engine._snapshot_page``)
            budget -= _cost(item, 0)
            deleted = listing.recreated.get(record_id) if name == "agents" else None
            if deleted is not None and not item["deleted"] and deleted["clock"] < item["clock"]:
                items.append({"record_id": record_id, "clock": deleted["clock"],
                              "origin_device_id": deleted["origin_device_id"], "deleted": True, "order_seq": None,
                              "record": None})
            items.append(item)
        if items:
            chunks.append(engine.seal_snapshot_chunk(name, 0, items, False, ctx=ctx, encoding="zlib"))
    return chunks, position


def _event_parts(cursor, listing: _Listing, wanted_sessions: Any, ctx: engine.NetworkContext) -> List[dict]:
    """The changed events of the named chats after the given seqs, one sealed page per chat."""
    if not isinstance(wanted_sessions, list) or not 0 < len(wanted_sessions) <= REQUEST_SESSIONS:
        raise ValueError("Ask for 1 to %d sessions" % REQUEST_SESSIONS)
    coll = policy.collection("session_events")
    parts, budget = [], REPLY_BYTES
    for entry in wanted_sessions:
        session_id, after = (entry.get("id"), entry.get("after")) if isinstance(entry, dict) else (None, None)
        if not isinstance(session_id, str) or session_id not in listing.events or type(after) is not int:
            raise ValueError("Invalid catch-up request")
        if budget <= 0:
            break
        seqs, items = listing.events[session_id], []
        position = bisect_right(seqs, after)
        while position < len(seqs) and budget > 0:
            page = list(seqs[position:position + PAGE_ITEMS])
            versions = store.records_for_ids(cursor, coll.name, [f"{session_id}|{seq}" for seq in page])
            cursor.execute(f"SELECT * FROM session_events WHERE session_id = %s AND seq IN "
                           f"({', '.join(['%s'] * len(page))})", (session_id, *page))
            rows = {int(row["seq"]): dict(row) for row in cursor.fetchall()}
            for seq in page:
                if budget <= 0:
                    break
                position += 1
                version, row = versions.get(f"{session_id}|{seq}"), rows.get(seq)
                if version is None or (row is None and not version["deleted"]):
                    continue  # merged into a later event of the list, or not published yet
                item = (engine.snapshot_item(cursor, coll, version) if version["deleted"]
                        else engine.snapshot_item(cursor, coll, version, row=row, row_known=True))
                if item["deleted"] and not version["deleted"]:
                    continue
                budget -= _cost(item, RECORD_COST if item["deleted"] else EVENT_COST)
                items.append(item)
        parts.append({"session_id": session_id, "after": after, "next": seqs[position - 1] if position else after,
                      "more": position < len(seqs),
                      "chunk": engine.seal_snapshot_chunk(coll.name, 0, items, False, ctx=ctx, encoding="zlib")})
    return parts


def serve(recipient: str, body: Any) -> dict:
    """One signed reply about what changed past the caller's position.

    The first request carries ``watermarks`` and ``clocks``. While ``next`` is
    set, the caller goes on with the reply's ``token`` and that ``position``;
    then it asks for the events with ``token`` and ``sessions``.
    """
    if not isinstance(body, dict):
        raise ValueError("Body must be an object")
    token, position, sessions = body.get("token"), body.get("position", 0), body.get("sessions")
    if type(position) is not int or position < 0 or not (token is None or isinstance(token, str)):
        raise ValueError("Invalid catch-up request")
    peer_snapshot._refuse_partial()
    listing = None
    if token is not None:
        with _lock:
            listing = _listings.get(token)
        if listing is None or listing.recipient != recipient or time.monotonic() - listing.used > LISTING_SECONDS:
            raise ValueError("This catch-up expired; start again")
    with get_db() as conn:
        cursor = conn.cursor()
        # The watermarks must describe exactly what the list below was read from.
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        if transcripts.has_backfill(cursor):
            raise ValueError("This worker is still receiving its transcripts")
        ctx = engine.load_context(conn, publish=False)
        member = ctx.member(recipient) if ctx is not None else None
        if member is None or member.status != membership.STATUS_ACTIVE:
            raise ValueError("Peer is no longer a member")
        if listing is not None and (listing.network_id, listing.generation) != (ctx.network_id, ctx.generation):
            raise ValueError("Membership changed during the catch-up; start again")
        reply = {"format": VERSION, "network_id": ctx.network_id, "publisher": ctx.device_id, "recipient": recipient,
                 "generation": ctx.generation}
        if listing is None:
            token, position, sessions = uuid.uuid4().hex, 0, None
            marks = _positions(body.get("watermarks"), "watermarks")
            listing = _list_changes(cursor, conn, recipient, marks, _positions(body.get("clocks") or {}, "clocks"), ctx)
            reply["keyring"] = keyring.for_recipient(ctx, member.encryption_public)
            reply["transcripts"] = [[session_id, len(seqs)] for session_id, seqs in listing.events.items()]
            reply["recreated"] = listing.recreated
            reply["operations"] = store.stream_evidence(cursor, marks, heads=listing.watermarks)
        if sessions is None:
            reply["chunks"], after = _record_pages(cursor, listing, position, ctx)
            reply.update(position=position, next=after if after < len(listing.records) else None)
        else:
            reply["parts"] = _event_parts(cursor, listing, sessions, ctx)
    reply.update(token=token, watermarks=listing.watermarks)
    # Reading took a while. Look again right before handing out keys and
    # content, as ``peer_snapshot.state`` does.
    current = engine.load_context(publish=False)
    member = current.member(recipient) if current is not None else None
    if (member is None or member.status != membership.STATUS_ACTIVE
            or (current.network_id, current.generation) != (ctx.network_id, ctx.generation)):
        raise ValueError("Membership changed during the catch-up; start again")
    with _lock:
        now = listing.used = time.monotonic()
        for key in [key for key, held in _listings.items() if now - held.used > LISTING_SECONDS]:
            del _listings[key]
        while token not in _listings and len(_listings) >= LISTINGS_MAX:
            del _listings[min(_listings, key=lambda key: _listings[key].used)]
        _listings[token] = listing
    reply["signature"] = crypto.b64u_encode(crypto.sign(ctx.identity.signing_private, crypto.canonical_json(reply)))
    return reply


# ---------------------------------------------------------------------------
# Receiving side
# ---------------------------------------------------------------------------

def _on_screen() -> List[str]:
    from app.core.event_gateway import get_gateway
    return get_gateway().subscribed_sessions()


@dataclass
class CatchUp:
    """One catch-up from ``publisher``, over all its replies.

    It survives a lost connection: the next pass goes on with the same object
    (``usable``) and asks for what is still missing.
    """

    publisher: str
    marks: Marks
    gap: bool = False  # the publisher's log lacks some of it, so operations cannot bring it
    trusted: Optional[engine.NetworkContext] = None
    token: Optional[str] = None
    position: Optional[int] = 0  # in the records; None once all of them are here
    floor: Marks = field(default_factory=dict)
    operations: List[dict] = field(default_factory=list)
    events: Dict[str, int] = field(default_factory=dict)  # chats still to fetch -> copied up to
    asked: Dict[str, int] = field(default_factory=dict)
    touched: List[Tuple[str, str, str]] = field(default_factory=list)  # not announced yet
    members: List[Tuple[dict, dict]] = field(default_factory=list)  # membership pages, applied last
    applied: int = 0
    done: bool = False
    used: float = field(default_factory=time.monotonic)

    def usable(self, ctx: engine.NetworkContext) -> bool:
        return (not self.done and self.trusted is not None and self.trusted.network_id == ctx.network_id
                and time.monotonic() - self.used < LISTING_SECONDS - REQUEST_TIMEOUT)

    def request(self) -> dict:
        if self.token is None:
            return {"watermarks": self.marks, "clocks": store.stream_clocks(self.marks)}
        if self.position is not None:
            return {"token": self.token, "position": self.position}
        first = [session_id for session_id in _on_screen() if session_id in self.events]
        chosen = list(dict.fromkeys([*first, *self.events]))[:REQUEST_SESSIONS]
        self.asked = {session_id: self.events[session_id] for session_id in chosen}
        return {"token": self.token, "sessions": [{"id": sid, "after": after} for sid, after in self.asked.items()]}

    def _verify(self, reply: Any) -> None:
        """Check that the reply is the publisher's answer to our request."""
        ctx = engine.require_context()
        member = ctx.member(self.publisher)
        if member is None or member.status != membership.STATUS_ACTIVE:
            raise ValueError("Catch-up source is not an active member")
        if not isinstance(reply, dict):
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
        floor = _positions(reply.get("watermarks"), "watermarks")
        if self.trusted is not None:
            if reply.get("token") != self.token or floor != self.floor:
                raise ValueError("Catch-up reply does not answer the request")
            return
        events, operations = reply.get("transcripts"), reply.get("operations")
        recreated = reply.get("recreated")
        if (not isinstance(reply.get("token"), str) or not isinstance(operations, list) or not isinstance(events, list)
                or not isinstance(recreated, dict)
                or any(not isinstance(at, dict) or not isinstance(at.get("origin_device_id"), str)
                       or not isinstance(at.get("incarnation"), str) or type(at.get("seq")) is not int
                       for at in recreated.values())
                or any(not isinstance(entry, list) or not entry or not isinstance(entry[0], str) for entry in events)):
            raise ValueError("Malformed catch-up reply")
        trusted = copy_module.deepcopy(ctx)
        peer_snapshot.adopt_keys(trusted, reply.get("keyring") or {})
        self.trusted, self.token, self.floor, self.operations = trusted, reply["token"], floor, operations
        self.events = {entry[0]: 0 for entry in events}
        with _lock:
            _ahead.setdefault(trusted.device_id, {}).update(recreated)

    def _open(self, chunk: Any, *, events: bool) -> dict:
        body = engine.open_snapshot_chunk(chunk, ctx=self.trusted)
        if body["device_id"] != self.publisher or (body["collection"] == "session_events") is not events:
            raise ValueError("Malformed catch-up reply")
        return body

    def _lock(self, conn) -> None:
        """Take the state lock and check that the publisher is still in this network."""
        state = store.lock_state(conn.cursor())
        current = engine.load_context(conn, publish=False)
        member = current.member(self.publisher) if current is not None else None
        if (state is None or state["network_id"] != self.trusted.network_id
                or member is None or member.status != membership.STATUS_ACTIVE):
            raise ValueError("Membership changed during the catch-up")
        # Members this worker learned meanwhile.
        self.trusted.members = copy_module.deepcopy(current.members)
        self.trusted.generation = current.generation

    def apply(self, reply: Any, *, signing: Optional[ContextManager] = None) -> None:
        """Apply one reply; the last one also moves this worker's position."""
        self._verify(reply)
        engine.skip_streams(self.trusted.device_id, self.floor)
        with signing or nullcontext():
            if self.position is not None:
                self._apply_records(reply)
            else:
                self._apply_events(reply)
            if self.position is None and not self.events:
                self._adopt()
        self.used = time.monotonic()

    def _apply_records(self, reply: dict) -> None:
        after, chunks = reply.get("next"), reply.get("chunks")
        if (reply.get("position") != self.position or not isinstance(chunks, list)
                or not (after is None or (type(after) is int and after > self.position))):
            raise ValueError("Catch-up reply does not answer the request")
        bodies = [self._open(chunk, events=False) for chunk in chunks]
        members = [(chunk, body) for chunk, body in zip(chunks, bodies) if body["collection"] == "membership"]
        touched: List[Tuple[str, str, str]] = []
        with get_db() as conn:
            self._lock(conn)
            for body in bodies:
                self._refuse_removed(conn.cursor(), body)
            # Before any page (#1399), as for a state copy.
            engine._lock_deleted_connectors(conn.cursor(), [
                {**item, "collection": body["collection"]} for body in bodies
                if body["collection"] == "connectors" for item in body["items"] if item.get("deleted")])
            applied = sum(engine.apply_snapshot_chunk(chunk, ctx=self.trusted, _conn=conn, body=body, _touched=touched)
                          for chunk, body in zip(chunks, bodies) if body["collection"] != "membership")
        # Committed from here on.
        self.touched.extend(touched)
        self.members.extend(members)
        self.applied += applied
        self.position = after
        if after is None:
            self.announce()

    def _apply_events(self, reply: dict) -> None:
        from app.db.session_events import note_log_rewritten
        parts = reply.get("parts")
        if not isinstance(parts, list) or not parts:
            raise ValueError("Catch-up reply does not answer the request")
        coll = policy.collection("session_events")
        for part in parts:
            session_id, last, more = ((part.get("session_id"), part.get("next"), part.get("more"))
                                      if isinstance(part, dict) else (None, None, None))
            after = self.asked.pop(session_id, None) if isinstance(session_id, str) else None
            if (after is None or part.get("after") != after or type(last) is not int or not isinstance(more, bool)
                    or last < after or (more and last == after)):
                raise ValueError("Catch-up reply does not answer the request")
            body = self._open(part.get("chunk") or {}, events=True)
            if any(not str(item.get("record_id", "")).startswith(session_id + "|") for item in body["items"]):
                raise ValueError("Catch-up reply does not answer the request")
            touched: List[Tuple[str, str, str]] = []
            with get_db() as conn:
                self._lock(conn)
                cursor = conn.cursor()
                self._refuse_removed(cursor, body)
                cursor.execute("SELECT 1 FROM sessions WHERE id = %s", (session_id,))
                existed = [session_id] if cursor.fetchone() is not None else []
                cursor.execute("SELECT MAX(seq) AS s FROM session_events WHERE session_id = %s", (session_id,))
                top = int(cursor.fetchone()["s"] or 0)
                applied, touched = engine.apply_snapshot_items(cursor, coll, body["items"], ctx=self.trusted,
                                                               existed=existed, publisher=self.publisher)
                if any(int(record_id.rsplit("|", 1)[1]) < top for _, record_id, _ in touched):
                    # Below what a reader has seen: it reloads, or it would never show this.
                    note_log_rewritten(cursor, session_id)
            self.applied += applied
            if more:
                self.events[session_id] = last
            else:
                del self.events[session_id]
            if touched:
                engine._notify(touched)

    def _adopt(self) -> None:
        """Everything up to the publisher's watermarks is here: say so."""
        touched: List[Tuple[str, str, str]] = []
        with get_db() as conn:
            self._lock(conn)
            cursor = conn.cursor()
            for origin, streams in self.floor.items():
                for incarnation, head in streams.items():
                    held = int((self.marks.get(origin) or {}).get(incarnation, 0))
                    if head > held and store.get_watermark(cursor, origin, int(incarnation)) > held:
                        # While this was interrupted: an older version may have
                        # replaced one of ours (``engine.skip_streams``).
                        raise Restart("Operations arrived during the catch-up; starting over from there")
            for chunk, body in self.members:
                self._refuse_removed(cursor, body)
                self.applied += engine.apply_snapshot_chunk(chunk, ctx=self.trusted, _conn=conn, body=body,
                                                            _touched=touched)
            if self.members:  # whose operations are kept below, and who is judged
                current = engine.load_context(conn, publish=False)
                self.trusted.members = copy_module.deepcopy(current.members)
                self.trusted.generation = current.generation
            admitting = {self._keep_operation(cursor, data) for data in self.operations} - {None}
            engine.adopt_watermarks(self.floor, ctx=self.trusted, _conn=conn)
            # The records came without their place in the stream, so an
            # admission by a device removed before it could not be judged yet.
            for origin in sorted(admitting):
                member = self.trusted.member(origin)
                if (member.status == membership.STATUS_REVOKED and member.last_seq_accepted is not None
                        and member.last_incarnation_accepted is not None):
                    engine._withdraw_late_admissions(cursor, self.trusted, self.trusted.members, member,
                                                     self.trusted.generation)
        self.done = True
        self.touched.extend(touched)
        engine.load_context()
        engine._wake_pending()  # what arrived past the new position

    def _refuse_removed(self, cursor, body: dict) -> None:
        """Stop at a version by a removed device that its operations may not have brought here.

        ``engine._origin_allowed`` refuses those past the point its removal
        names. The publisher may not know of the removal yet. Where it has no
        operations to go on with, such a version is dropped from the page, if
        this worker holds the device's stream up to that point: it is a later one.
        """
        past, settled = set(), set()
        for origin, streams in self.floor.items():
            member = self.trusted.member(origin)
            if member is None or member.status != membership.STATUS_REVOKED:
                continue
            limit = member.last_incarnation_accepted
            if limit is None:
                limit = store.highest_incarnation(cursor, origin)
            if any(member.last_seq_accepted is None or int(inc) > int(limit)
                   or (int(inc) == int(limit) and head > int(member.last_seq_accepted))
                   for inc, head in streams.items()):
                past.add(origin)
                if member.last_seq_accepted is None or int((self.marks.get(origin) or {}).get(str(limit), 0)) >= int(
                        member.last_seq_accepted):
                    settled.add(origin)
        items = [item for item in body["items"] if item["origin_device_id"] in past]
        held = store.records_for_ids(cursor, body["collection"], [item["record_id"] for item in items])
        dropped = set()
        for item in items:
            known = held.get(item["record_id"])
            if known is None or (int(known["clock"]), known["origin_device_id"]) != (
                    int(item["clock"]), item["origin_device_id"]):
                if not self.gap or item["origin_device_id"] not in settled:
                    raise ValueError("A removed worker's changes need their operations")
                dropped.add((item["record_id"], item["origin_device_id"]))
        if dropped:
            body["items"] = [item for item in body["items"]
                             if (item["record_id"], item["origin_device_id"]) not in dropped]

    def _keep_operation(self, cursor, data: Any) -> Optional[str]:
        """Store one signed operation; its origin if it is a membership one new to this worker."""
        try:
            env = envelope_mod.Envelope.from_dict(data)
        except envelope_mod.EnvelopeError:
            return None
        member = self.trusted.member(env.origin_device_id)
        within = int((self.floor.get(env.origin_device_id) or {}).get(str(env.origin_incarnation), 0))
        if (member is None or env.network_id != self.trusted.network_id
                or env.origin_device_id == self.trusted.device_id or not 0 < env.origin_seq <= within
                or not env.verify_signature(member.signing_public)):
            return None
        lane = (engine._lane(policy.collection(env.collection)) if env.collection in policy.COLLECTIONS
                else store.LANE_SETTINGS)
        added = store.insert_op(cursor, env.to_dict(), lane)
        return env.origin_device_id if added and env.collection == "membership" else None

    def pause(self) -> None:
        """The catch-up ends here or was interrupted: operations flow again."""
        if self.trusted is not None:
            engine.skip_streams(self.trusted.device_id, None)
        self.announce()

    def announce(self) -> None:
        """Tell the app once about the records applied so far, also when a later reply failed."""
        touched, self.touched = self.touched, []
        if touched:
            ctx = engine.load_context()
            if any(collection in ("membership", "member_names") for collection, _, _ in touched):
                engine._ensure_safe_write_key(ctx)
            engine._notify(touched)


# Catch-ups another worker is delivering, by its device id.
_delivered: Dict[str, CatchUp] = {}


def receive(publisher: str, reply: Any, *, gap: bool = False) -> dict:
    """One step of a catch-up that ``publisher`` delivers, because this worker cannot dial it.

    Without a ``reply`` it starts one (``gap``: see ``CatchUp``). Returns ``{"request": ...}``, what the
    publisher passes to its own ``serve`` next, or None there once this
    worker holds everything. The caller runs one step at a time.
    """
    ctx = engine.require_context()
    if ctx.bootstrap_state != engine.BOOTSTRAP_READY or engine.outbox_held():
        raise ValueError("This worker cannot take a catch-up now")
    if reply is None:
        run = _delivered[publisher] = CatchUp(publisher, store.local_watermarks(), gap)
        return {"request": run.request()}
    run = _delivered.pop(publisher, None)
    if run is None:
        raise ValueError("This catch-up expired; start again")
    try:
        run.apply(reply)
    finally:
        run.pause()
    if run.done:
        return {"request": None}
    _delivered[publisher] = run
    return {"request": run.request()}

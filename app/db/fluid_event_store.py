"""The only code that reads or writes ``fluid_session_events`` and its blocks.

A chat's event log is in two places. New events are rows of
``fluid_session_events``. Once the chat has been idle for a week, its rows are
packed into compressed blocks of ``fluid_session_event_blocks``
(``app.db.event_blocks`` has the format). Together they are ONE log: the
functions here answer from both, in ``seq`` order, and what comes back from a
block is exactly the row that went in.

Rules for this module, and why nothing else may name either table in SQL
(``tests/db/test_fluid_event_store_guard.py`` checks that):

* A read that saw only the rows would look like lost chat history.
* One statement reads both tables. Two statements could straddle the packer's
  commit and miss the rows it moved, or see them twice.
* Reading never writes. A resumed chat appends rows after its blocks, so the
  next ``seq`` counts blocks too (:func:`last_seq`).
* Blocks of one chat never overlap. A row can still have a ``seq`` inside a
  block's range (an event stored late, into a gap), so reads merge by ``seq``
  and never assume that every row follows every block.
* A damaged block raises ``DamagedBlockError``. No caller gets part of a log,
  and none may answer from another source instead.
* Whoever moves events between the two tables, rewrites them or deletes a log
  holds the chat's :func:`lock`, taken before it touches any row of that log.
  Its statements could otherwise pass each other: a delete would miss the rows
  an unpack puts back.

Every function takes the caller's cursor and stays in its transaction.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
import zlib

import psycopg2.extensions
from psycopg2.extras import Json

from app.db import event_blocks
from app.db.base import table_exists
from app.db.event_blocks import (
    Block, ChatInUse, DamagedBlockError as DamagedBlockError, DecodedBlock, Packed, PackingGate, PackMismatch, Row,
)

ROWS = "fluid_session_events"
BLOCKS = "fluid_session_event_blocks"

#: Permission to pack this log on this worker.
gate = PackingGate("migration:fluid_event_blocks")

_BLOCK_COLUMNS = "first_seq, last_seq, row_count, classes, codec, checksum, data"
# The same columns as typed NULLs, for the rows' half of a UNION.
_NO_BLOCK = ("NULL::bigint AS first_seq, NULL::bigint AS last_seq, NULL::integer AS row_count, "
             "NULL::text AS classes, NULL::text AS codec, NULL::text AS checksum, NULL::bytea AS data")

# High 32 bits of a chat's advisory lock key (ASCII "FEvt"); the low 32 are the
# id's CRC-32. Two chats sharing a key only wait for each other.
_LOCK_NAMESPACE = 0x46457674


def _lock_keys(session_ids: Iterable[str]) -> List[int]:
    return sorted({(_LOCK_NAMESPACE << 32) | zlib.crc32(session_id.encode()) for session_id in session_ids})


def lock(cur: Any, session_ids: Iterable[str]) -> None:
    """Hold these logs until the transaction ends, against packing, unpacking,
    :func:`rewrite` and :func:`delete` in other transactions. A log may have no
    row anywhere to lock instead, so it is an advisory lock.

    Take it before any row of these chats in a ``fluid_*`` table; a delete that
    takes those rows too calls this first (``app/db/session_locks.py``, level 9).
    Storing events does not need it: an append is right either way.
    """
    keys = _lock_keys(session_ids)
    if keys:
        cur.execute("SELECT " + ", ".join(["pg_advisory_xact_lock(%s)"] * len(keys)), tuple(keys))


# ─── Reading ─────────────────────────────────────────────────────────────────

def _rows_where(session_id: str, after: Optional[int], through: Optional[int],
                classes: Optional[Sequence[str]]) -> Tuple[str, List[Any]]:
    sql, params = "session_id = %s", [session_id]
    if after is not None:
        sql, params = sql + " AND seq > %s", [*params, after]
    if through is not None:
        sql, params = sql + " AND seq <= %s", [*params, through]
    if classes is not None:
        sql += " AND event ->> '_cls' IN (" + ", ".join(["%s"] * len(classes)) + ")"
        params += classes
    return sql, params


def _blocks_where(session_id: str, after: Optional[int], through: Optional[int],
                  classes: Optional[Sequence[str]]) -> Tuple[str, List[Any]]:
    """The blocks that can hold a wanted row. ``classes`` only rules blocks
    out: the rows taken from a block are always filtered exactly."""
    sql, params = "session_id = %s", [session_id]
    if after is not None:
        sql, params = sql + " AND last_seq > %s", [*params, after]
    if through is not None:
        sql, params = sql + " AND first_seq <= %s", [*params, through]
    if classes is not None:
        sql += " AND (" + " OR ".join(["classes LIKE %s"] * len(classes)) + ")"
        params += [f"%|{name}|%" for name in classes]
    return sql, params


def _open(session_id: str, row: Dict[str, Any]) -> DecodedBlock:
    return event_blocks.decode(
        codec=row["codec"], checksum=row["checksum"], first_seq=row["first_seq"], last_seq=row["last_seq"],
        row_count=row["row_count"], labels=row["classes"], data=row["data"],
        where=f"The stored history of chat {session_id} (events {row['first_seq']} to {row['last_seq']})")


def _event(value: Any) -> Any:
    """psycopg2 decodes jsonb itself; the SQLite test shim hands back its text."""
    return json.loads(value) if isinstance(value, (str, bytes)) else value


def _text(value: Any) -> Optional[str]:
    """What ``event ->> 'key'`` gives for a decoded string, boolean or integer.
    A number PostgreSQL writes in another form than Python (``1e-07``) differs;
    no caller of :func:`read_fields` asks for one."""
    if value is None or isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _merged(found: Iterable[Tuple[int, bool, Any]]) -> List[Tuple[int, Any]]:
    """``(seq, packed, value)`` triples in seq order. Should a seq ever be in
    both places, the packed one was stored first and wins, as a second insert
    of the same seq has always lost."""
    out: List[Tuple[int, Any]] = []
    for seq, _, value in sorted(found, key=lambda item: (item[0], not item[1])):
        if not out or out[-1][0] != seq:
            out.append((seq, value))
    return out


def read(cur: Any, session_id: str, *, after: Optional[int] = None, through: Optional[int] = None,
         classes: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    """``{"seq", "event"}`` of every event with ``after < seq <= through`` and
    a ``_cls`` in ``classes``, oldest first."""
    if classes is not None and not classes:
        return []
    rows, params = _rows_where(session_id, after, through, classes)
    blocks, block_params = _blocks_where(session_id, after, through, classes)
    cur.execute(
        f"SELECT seq, event, {_NO_BLOCK} FROM {ROWS} WHERE {rows} "
        f"UNION ALL SELECT NULL, NULL, {_BLOCK_COLUMNS} FROM {BLOCKS} WHERE {blocks}",
        (*params, *block_params))
    found: List[Tuple[int, bool, Any]] = []
    for row in cur.fetchall():
        if row["data"] is None:
            found.append((row["seq"], False, _event(row["event"])))
        else:
            found += [(seq, True, json.loads(text)) for seq, _, text in
                      _open(session_id, row).rows(after=after, through=through, labels=classes)]
    return [{"seq": seq, "event": event} for seq, event in _merged(found)]


def read_fields(cur: Any, session_id: str, fields: Sequence[str],
                classes: Sequence[str]) -> List[Dict[str, Any]]:
    """Like :func:`read`, but only ``event ->> field`` for each field (as text,
    or None), so a large tool result does not leave the database for its id."""
    rows, params = _rows_where(session_id, None, None, classes)
    blocks, block_params = _blocks_where(session_id, None, None, classes)
    cur.execute(
        "SELECT seq, " + ", ".join(f"event ->> '{name}' AS f{i}" for i, name in enumerate(fields))
        + f", {_NO_BLOCK} FROM {ROWS} WHERE {rows} UNION ALL SELECT NULL, "
        + "NULL, " * len(fields) + f"{_BLOCK_COLUMNS} FROM {BLOCKS} WHERE {blocks}",
        (*params, *block_params))
    found: List[Tuple[int, bool, Any]] = []
    for row in cur.fetchall():
        if row["data"] is None:
            found.append((row["seq"], False, [row[f"f{i}"] for i in range(len(fields))]))
            continue
        for seq, _, text in _open(session_id, row).rows(labels=classes):
            event = json.loads(text)
            found.append((seq, True, [_text(event.get(name)) for name in fields]))
    return [{"seq": seq, **dict(zip(fields, values))} for seq, values in _merged(found)]


def read_page(cur: Any, session_id: str, *, after: int, through: int, limit: int, max_bytes: int,
              classes: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    """The first events after ``after``: at most ``limit``, and at most
    ``max_bytes`` of JSON text unless the first one alone is larger. Only an
    empty page means there are no more."""
    if classes is not None and not classes:
        return []
    while True:
        rows, params = _rows_where(session_id, after, None, classes)
        blocks, block_params = _blocks_where(session_id, after, through, classes)
        cur.execute(
            # At most one block per page: the oldest that can hold a wanted
            # row. The rows then stop where that block does, so nothing between
            # them is skipped.
            f"WITH packed AS MATERIALIZED (SELECT {_BLOCK_COLUMNS} FROM {BLOCKS} WHERE {blocks} "
            "ORDER BY first_seq LIMIT 1"
            "), stop_at AS MATERIALIZED ("
            "SELECT LEAST(%s, COALESCE((SELECT last_seq FROM packed), %s)) AS seq"
            # Estimate a useful row ceiling from the first event, so large
            # rows do not get repeatedly sized across many byte-limited pages.
            # The running sum still enforces the budget for mixed row sizes.
            "), first_size AS MATERIALIZED ("
            f"SELECT octet_length(CAST(event AS TEXT)) AS bytes FROM {ROWS} "
            f"WHERE {rows} AND seq <= (SELECT seq FROM stop_at) ORDER BY seq LIMIT 1"
            "), candidates AS MATERIALIZED ("
            f"SELECT seq, event FROM {ROWS} WHERE {rows} AND seq <= (SELECT seq FROM stop_at) ORDER BY seq "
            "LIMIT LEAST(%s, COALESCE((SELECT GREATEST(1, %s / bytes) FROM first_size), 1))"
            "), sized AS (SELECT seq, event, octet_length(CAST(event AS TEXT)) AS bytes, "
            "SUM(octet_length(CAST(event AS TEXT))) OVER (ORDER BY seq "
            "ROWS UNBOUNDED PRECEDING) AS page_bytes, "
            "ROW_NUMBER() OVER (ORDER BY seq) AS row_num FROM candidates) "
            f"SELECT seq, event, bytes, {_NO_BLOCK} FROM sized WHERE page_bytes <= %s OR row_num = 1 "
            f"UNION ALL SELECT NULL, NULL, NULL, {_BLOCK_COLUMNS} FROM packed",
            (*block_params, through, through, *params, *params, limit, max_bytes, max_bytes))
        stored = cur.fetchall()
        block = next((row for row in stored if row["data"] is not None), None)
        found = [(row["seq"], False, (row["bytes"], row["event"])) for row in stored if row["data"] is None]
        if block is not None:
            # The rows may have been cut short by the limits, so with rows in
            # the page it ends at the last of them; the next page goes on.
            end = max((seq for seq, _, _ in found), default=through)
            found += [(seq, True, (len(text.encode("utf-8")), text)) for seq, _, text in
                      _open(session_id, block).rows(after=after, through=min(end, through), labels=classes)]
        page: List[Dict[str, Any]] = []
        size = 0
        for seq, (length, event) in _merged(found):
            size += length
            if page and (len(page) >= limit or size > max_bytes):
                break
            page.append({"seq": seq, "event": _event(event)})
        if page or block is None or block["last_seq"] >= through:
            return page
        after = block["last_seq"]  # Nothing wanted up to here after all.


def last_seq(cur: Any, session_id: str) -> Optional[int]:
    """The highest stored seq, or None for a chat without events."""
    cur.execute(
        f"SELECT MAX(seq) AS seq FROM (SELECT MAX(seq) AS seq FROM {ROWS} WHERE session_id = %s "
        f"UNION ALL SELECT MAX(last_seq) FROM {BLOCKS} WHERE session_id = %s) AS both_places",
        (session_id, session_id))
    row = cur.fetchone()
    return None if row is None or row["seq"] is None else int(row["seq"])


def last_seq_of(cur: Any, session_id: str, cls: str) -> Optional[int]:
    """The highest seq of one event class, or None. Opens the newest block
    that holds the class, never the whole log."""
    rows, params = _rows_where(session_id, None, None, [cls])
    blocks, block_params = _blocks_where(session_id, None, None, [cls])
    cur.execute(
        f"SELECT MAX(seq) AS seq, {_NO_BLOCK} FROM {ROWS} WHERE {rows} "
        f"UNION ALL SELECT * FROM (SELECT NULL::bigint AS seq, {_BLOCK_COLUMNS} FROM {BLOCKS} "
        f"WHERE {blocks} ORDER BY first_seq DESC LIMIT 1) AS newest",
        (*params, *block_params))
    newest: List[int] = []
    for row in cur.fetchall():
        if row["data"] is not None:
            newest += [seq for seq, _, _ in _open(session_id, row).rows(labels=[cls])]
        elif row["seq"] is not None:
            newest.append(row["seq"])
    return max(newest, default=None)


def has(cur: Any, session_id: str, cls: str) -> bool:
    """Whether the log holds an event of this class. Opens no block."""
    rows, params = _rows_where(session_id, None, None, [cls])
    blocks, block_params = _blocks_where(session_id, None, None, [cls])
    cur.execute(f"SELECT 1 AS found FROM {ROWS} WHERE {rows} "
                f"UNION ALL SELECT 1 FROM {BLOCKS} WHERE {blocks} LIMIT 1", (*params, *block_params))
    return cur.fetchone() is not None


# ─── Writing ─────────────────────────────────────────────────────────────────

def append(cur: Any, session_id: str, events: Sequence[Tuple[int, Any]]) -> List[int]:
    """Store ``(seq, payload)`` pairs; returns the seqs that were taken already.

    An event whose seq is stored stays as it is, in a row or in a block: a
    replayed tail must not add anything.
    """
    if not events:
        return []
    cur.execute(
        f"INSERT INTO {ROWS} (session_id, seq, event) VALUES "
        + ", ".join(["(%s, %s, %s)"] * len(events))
        + " ON CONFLICT (session_id, seq) DO NOTHING RETURNING seq",
        [value for seq, payload in events for value in (session_id, seq, Json(payload))],
    )
    stored = {row["seq"] for row in cur.fetchall()} if cur.rowcount != len(events) else {seq for seq, _ in events}
    # The table cannot refuse a seq that is in a block. This is a statement of
    # its own, after the insert: an insert that waited for the packer to delete
    # the same seq sees the packer's block only from here on.
    cur.execute(f"SELECT MAX(last_seq) AS seq FROM {BLOCKS} WHERE session_id = %s", (session_id,))
    row = cur.fetchone()
    packed_through = row["seq"] if row else None
    if packed_through is not None:
        low = sorted(seq for seq in stored if seq <= packed_through)
        if low:
            packed = _packed_seqs(cur, session_id, low[0], low[-1]) & set(low)
            for seq in packed:
                cur.execute(f"DELETE FROM {ROWS} WHERE session_id = %s AND seq = %s", (session_id, seq))
            stored -= packed
    return [seq for seq, _ in events if seq not in stored]


def _packed_seqs(cur: Any, session_id: str, low: int, high: int) -> set[int]:
    cur.execute(f"SELECT {_BLOCK_COLUMNS} FROM {BLOCKS} WHERE session_id = %s "
                "AND last_seq >= %s AND first_seq <= %s", (session_id, low, high))
    return {seq for row in cur.fetchall() for seq in _open(session_id, row).seqs}


def import_rows(cur: Any, session_id: str, rows: Sequence[Tuple[int, Any]]) -> None:
    """Bulk-load a moved chat's events as plain rows, under a session id nothing
    else uses yet (``app.network.handoff.install_history`` makes a new one)."""
    from app.db import network

    network._insert_rows(cur, ROWS, ("session_id", "seq", "event"),
                         [(session_id, seq, Json(event)) for seq, event in rows],
                         "ON CONFLICT (session_id, seq) DO NOTHING", batch=200)


def delete(cur: Any, session_ids: Sequence[str]) -> int:
    """Remove whole logs; returns how many events they held."""
    if not session_ids:
        return 0
    marks = ", ".join(["%s"] * len(session_ids))
    lock(cur, session_ids)
    cur.execute(f"DELETE FROM {ROWS} WHERE session_id IN ({marks})", tuple(session_ids))
    removed = cur.rowcount or 0
    cur.execute(f"DELETE FROM {BLOCKS} WHERE session_id IN ({marks}) RETURNING row_count", tuple(session_ids))
    return removed + sum(row["row_count"] for row in cur.fetchall())


def rewrite(cur: Any, session_id: str, change: Callable[[Any], Any]) -> int:
    """Replace each event with ``change(event)`` where that differs, in rows and
    in blocks; returns how many changed. For removing a secret from a stored
    chat, with a function of ``app.core.scrub``: a block with one is written
    again whole. Nothing in the app does this by itself (see that module)."""
    lock(cur, [session_id])
    changed = 0
    cur.execute(f"SELECT seq, event FROM {ROWS} WHERE session_id = %s ORDER BY seq FOR UPDATE", (session_id,))
    for row in cur.fetchall():
        event = _event(row["event"])
        after = change(event)
        if after != event:
            cur.execute(f"UPDATE {ROWS} SET event = %s WHERE session_id = %s AND seq = %s",
                        (Json(after), session_id, row["seq"]))
            changed += 1
    cur.execute(f"SELECT {_BLOCK_COLUMNS} FROM {BLOCKS} WHERE session_id = %s ORDER BY first_seq FOR UPDATE",
                (session_id,))
    for stored in cur.fetchall():
        rows, touched = [], 0
        for row in _open(session_id, stored).rows():
            event = json.loads(row.text)
            after = change(event)
            if after != event:
                # As the database itself would write it, like every other row.
                cur.execute("SELECT CAST(%s::jsonb AS TEXT) AS text", (json.dumps(after),))
                row = row._replace(text=cur.fetchone()["text"])
                touched += 1
            rows.append(row)
        if touched:
            block = event_blocks.encode(rows)
            cur.execute(f"UPDATE {BLOCKS} SET classes = %s, raw_bytes = %s, checksum = %s, data = %s "
                        "WHERE session_id = %s AND first_seq = %s",
                        (block.labels, block.raw_bytes, block.checksum, block.data, session_id, block.first_seq))
            changed += touched
    return changed


# ─── Idle chats ──────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Idle:
    """A chat that has been idle since ``cutoff``, and what proves it.

    Most logs belong to a ``sessions`` row, whose ``updated_at`` a running
    chat bumps constantly. A log without one is dated by its newest event:
    ``newest_seq`` is that event, and a later one means the chat is in use.
    """
    session_id: str
    cutoff: str
    newest_seq: Optional[int] = None

    def proof(self) -> Tuple[str, Dict[str, Any]]:
        """The condition, for the statement that changes something."""
        params = {"session": self.session_id, "cutoff": self.cutoff, "newest": self.newest_seq}
        if self.newest_seq is None:
            return ("EXISTS (SELECT 1 FROM sessions WHERE sdk_session_id = %(session)s "
                    "AND updated_at < %(cutoff)s)", params)
        return ("NOT EXISTS (SELECT 1 FROM sessions WHERE sdk_session_id = %(session)s) "
                f"AND NOT EXISTS (SELECT 1 FROM {ROWS} AS newer WHERE newer.session_id = %(session)s "
                "AND newer.seq > %(newest)s)", params)


# Events stored before they carried a time, and repairs written at start-up,
# have none. The newest event that does is close behind them.
_DATING_ROWS = 50


def undated_idle(cur: Any, cutoff: Any, after: str, limit: int) -> Tuple[List[Idle], Optional[str]]:
    """Idle logs without a ``sessions`` row, and the id to continue after (None
    at the end). ``cutoff`` is a datetime. Walks the ids in the primary key one
    by one, so it reads one entry per chat, not one per event.

    A move writes a chat's history before it has a ``sessions`` row
    (``handoff_history_chunks``); that copy is still being written and is not
    returned. Neither is a log none of whose newest events has a time.
    """
    cur.execute(
        f"WITH RECURSIVE ids AS (SELECT (SELECT MIN(session_id) FROM {ROWS} WHERE session_id > %s) AS session_id "
        f"UNION ALL SELECT (SELECT MIN(e.session_id) FROM {ROWS} e WHERE e.session_id > ids.session_id) "
        "FROM ids WHERE ids.session_id IS NOT NULL) "
        "SELECT session_id FROM ids WHERE session_id IS NOT NULL LIMIT %s", (after, limit))
    ids = [row["session_id"] for row in cur.fetchall()]
    if not ids:
        return [], None
    marks = ", ".join(["%s"] * len(ids))
    cur.execute(f"SELECT DISTINCT sdk_session_id AS id FROM sessions WHERE sdk_session_id IN ({marks})", tuple(ids))
    known = {row["id"] for row in cur.fetchall()}
    if table_exists(cur, "handoff_history_chunks"):
        cur.execute("SELECT DISTINCT sdk_session_id AS id FROM handoff_history_chunks "
                    f"WHERE sdk_session_id IN ({marks})", tuple(ids))
        known |= {row["id"] for row in cur.fetchall()}
    idle = []
    for session_id in ids:
        if session_id in known:
            continue
        cur.execute(f"SELECT seq, event ->> 'ts' AS ts FROM {ROWS} WHERE session_id = %s "
                    "ORDER BY seq DESC LIMIT %s", (session_id, _DATING_ROWS))
        newest = cur.fetchall()
        stamp = next((float(row["ts"]) for row in newest if _is_time(row["ts"])), None)
        if stamp is not None and stamp < cutoff.timestamp():
            idle.append(Idle(session_id, cutoff.isoformat(), newest[0]["seq"]))
    return idle, ids[-1] if len(ids) == limit else None


def _is_time(value: Any) -> bool:
    try:
        return float(value) > 0
    except (TypeError, ValueError):
        return False


def next_range(cur: Any, session_id: str, after: Optional[int], limit: int) -> List[int]:
    """The next ``limit`` seqs stored as rows: one bounded step of retention."""
    boundary = " AND seq > %s" if after is not None else ""
    params = (session_id, after) if after is not None else (session_id,)
    cur.execute(f"SELECT seq FROM {ROWS} WHERE session_id = %s{boundary} ORDER BY seq LIMIT %s", (*params, limit))
    return [row["seq"] for row in cur.fetchall()]


def prune(cur: Any, idle: Idle, low: int, high: int, classes: Sequence[str]) -> int:
    """Delete the rows of ``classes`` from ``low`` to ``high``."""
    proof, params = idle.proof()
    marks = ", ".join(f"%(class{i})s" for i in range(len(classes)))
    cur.execute(
        f"DELETE FROM {ROWS} WHERE session_id = %(session)s AND seq >= %(low)s AND seq <= %(high)s "
        # Recheck idleness in the mutation, not just selection.
        f"AND event ->> '_cls' IN ({marks}) AND {proof}",
        {**params, "low": low, "high": high, **{f"class{i}": name for i, name in enumerate(classes)}})
    return cur.rowcount or 0


# Rewrites one range's idle-session Usage snapshots to exactly
# ``compact_context_usage(snapshot)`` (app/core/transcript_replay.py), keyed by
# its own key tuples so there is one definition of the compact form. The WHERE
# matches only snapshots that compaction would change (an object with a
# top-level key outside the compact keys, or a category object with a key
# outside the category keys), so compacted, null or missing snapshots are never
# rewritten again and a compacted session costs only the range read.
_SNAPSHOT = "event -> 'context_usage'"
_COMPACT_USAGE_SQL = (
    f"UPDATE {ROWS} SET event = jsonb_set(event, '{{context_usage}}', ("
    "SELECT COALESCE(jsonb_object_agg(k, CASE "
    "WHEN k = 'categories' AND jsonb_typeof(v) = 'array' THEN ("
    "SELECT COALESCE(jsonb_agg(CASE WHEN jsonb_typeof(c) = 'object' THEN ("
    "SELECT COALESCE(jsonb_object_agg(ck, cv), '{}'::jsonb) "
    "FROM jsonb_each(c) AS f(ck, cv) WHERE ck = ANY(%(category_keys)s::text[])) "
    "ELSE c END ORDER BY n), '[]'::jsonb) "
    "FROM jsonb_array_elements(v) WITH ORDINALITY AS a(c, n)) "
    "ELSE v END), '{}'::jsonb) "
    f"FROM jsonb_each({_SNAPSHOT}) AS e(k, v) WHERE k = ANY(%(context_keys)s::text[]))) "
    "WHERE session_id = %(session)s AND seq >= %(low)s AND seq <= %(high)s "
    "AND event ->> '_cls' = 'Usage' "
    f"AND jsonb_typeof({_SNAPSHOT}) = 'object' "
    f"AND (({_SNAPSHOT}) - %(context_keys)s::text[] <> '{{}}'::jsonb "
    f"OR (jsonb_typeof({_SNAPSHOT} -> 'categories') = 'array' AND EXISTS ("
    f"SELECT 1 FROM jsonb_array_elements({_SNAPSHOT} -> 'categories') AS g(item) "
    "WHERE jsonb_typeof(item) = 'object' "
    "AND item - %(category_keys)s::text[] <> '{}'::jsonb))) "
)


def compact_usage(cur: Any, idle: Idle, low: int, high: int,
                  context_keys: Sequence[str], category_keys: Sequence[str]) -> int:
    """Compact the Usage snapshots from ``low`` to ``high``. PostgreSQL only:
    the test shim cannot evaluate the statement."""
    if not isinstance(cur, psycopg2.extensions.cursor):
        return 0
    proof, params = idle.proof()
    cur.execute(f"{_COMPACT_USAGE_SQL}AND {proof}", {
        **params, "low": low, "high": high,
        "context_keys": list(context_keys), "category_keys": list(category_keys)})
    return cur.rowcount or 0


# ─── Packing ─────────────────────────────────────────────────────────────────

# Rows asked for by the first query that fills a block, and by any later one.
# The numbers only decide how far PostgreSQL reads ahead; what it sends is
# bounded by bytes.
_FILL_ROWS = (10, 160)


def next_rows(cur: Any, idle: Idle) -> Optional[List[Row]]:
    """The chat's oldest unpacked rows, enough for one block, or None when there
    is nothing to pack. At most one row goes over the block size."""
    if not gate.open(cur) or _in_use(cur, idle):
        return None
    cur.execute(f"SELECT MAX(last_seq) AS seq FROM {BLOCKS} WHERE session_id = %s", (idle.session_id,))
    after = cur.fetchone()["seq"]
    rows: List[Row] = []
    size, (limit, most) = 0, _FILL_ROWS
    while size < event_blocks.BLOCK_BYTES:
        where, params = _rows_where(idle.session_id, rows[-1].seq if rows else after, None, None)
        cur.execute(
            "SELECT seq, cls, text, bytes FROM (SELECT seq, cls, text, octet_length(text) AS bytes, "
            "SUM(octet_length(text)) OVER (ORDER BY seq ROWS UNBOUNDED PRECEDING) AS upto "
            f"FROM (SELECT seq, event ->> '_cls' AS cls, CAST(event AS TEXT) AS text FROM {ROWS} "
            f"WHERE {where} ORDER BY seq LIMIT %s) AS ahead) AS sized WHERE upto - bytes < %s ORDER BY seq",
            (*params, limit, event_blocks.BLOCK_BYTES - size))
        batch = cur.fetchall()
        rows += [Row(row["seq"], row["cls"], row["text"]) for row in batch]
        size += sum(row["bytes"] for row in batch)
        if len(batch) < limit:
            break
        limit = min(limit * 2, most)
    return rows if size >= event_blocks.MIN_BLOCK_BYTES else None


def make_block(idle: Idle, rows: Sequence[Row]) -> Block:
    """The block for ``rows``, checked. Needs no database."""
    return event_blocks.verified(rows, f"chat {idle.session_id}")


def move_into_block(cur: Any, idle: Idle, rows: Sequence[Row], block: Block) -> Packed:
    """Store ``block`` and delete the ``rows`` it holds, in the caller's
    transaction, which must be a later one than read them.

    The rows are deleted only while the chat is still idle, and only if what the
    DELETE removes is exactly what the block holds. Anything else raises, and
    the caller's rollback leaves the rows as they were.
    """
    # The gate before the chat's lock: it is one row for the whole worker, and a
    # start-up migration can hold it while it waits for a chat.
    if not gate.open(cur):
        raise ChatInUse(idle.session_id)
    cur.execute("SELECT pg_try_advisory_xact_lock(%s) AS locked", tuple(_lock_keys([idle.session_id])))
    if not cur.fetchone()["locked"]:
        raise ChatInUse(idle.session_id)
    # A writer holds this row while it stores events. Taking it keeps a new one
    # out for the moment the rows go; one that has it already means "not now".
    cur.execute("SELECT 1 AS held FROM fluid_sessions WHERE session_id = %s", (idle.session_id,))
    if cur.fetchone() is not None:
        cur.execute("SELECT 1 AS held FROM fluid_sessions WHERE session_id = %s FOR UPDATE SKIP LOCKED",
                    (idle.session_id,))
        if cur.fetchone() is None:
            raise ChatInUse(idle.session_id)
    if _in_use(cur, idle):
        raise ChatInUse(idle.session_id)
    stored_size = ("pg_column_size(event)" if isinstance(cur, psycopg2.extensions.cursor)
                   else "octet_length(CAST(event AS TEXT))")
    cur.execute(f"DELETE FROM {ROWS} WHERE session_id = %s AND seq >= %s AND seq <= %s "
                f"RETURNING seq, event ->> '_cls' AS cls, CAST(event AS TEXT) AS text, {stored_size} AS stored",
                (idle.session_id, block.first_seq, block.last_seq))
    removed = cur.fetchall()
    if not removed:  # Packed by another pass, or the chat was deleted.
        raise ChatInUse(idle.session_id)
    if sorted(Row(row["seq"], row["cls"], row["text"]) for row in removed) != list(rows):
        raise PackMismatch(f"chat {idle.session_id}: its events changed while they were packed")
    cur.execute(
        f"INSERT INTO {BLOCKS} (session_id, first_seq, last_seq, row_count, classes, raw_bytes, codec, checksum, data) "
        f"VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING data",
        (idle.session_id, block.first_seq, block.last_seq, block.row_count, block.labels, block.raw_bytes,
         block.codec, block.checksum, block.data))
    if bytes(cur.fetchone()["data"]) != block.data:
        raise PackMismatch(f"chat {idle.session_id}: the block stored is not the block made")
    return Packed(len(rows), sum(row["stored"] for row in removed), len(block.data))


def _in_use(cur: Any, idle: Idle) -> bool:
    proof, params = idle.proof()
    cur.execute(
        f"SELECT 1 AS idle WHERE {proof} AND NOT EXISTS (SELECT 1 FROM sessions s "
        "WHERE s.sdk_session_id = %(session)s AND (s.updated_at >= %(cutoff)s "
        "OR EXISTS (SELECT 1 FROM runs r WHERE r.session_id = s.id AND r.state = 'active' "
        "AND r.lease_expires_at >= NOW()) "
        "OR EXISTS (SELECT 1 FROM turns t WHERE t.session_id = s.id "
        "AND t.state IN ('queued', 'running', 'interrupting', 'draining'))))", params)
    return cur.fetchone() is None


def packed_totals(cur: Any) -> Dict[str, int]:
    cur.execute(f"SELECT COUNT(*) AS blocks, COALESCE(SUM(row_count), 0) AS rows, "
                f"COALESCE(SUM(raw_bytes), 0) AS raw_bytes FROM {BLOCKS}")
    return {key: int(value) for key, value in cur.fetchone().items()}


def installed(cur: Any) -> bool:
    """Whether this database has both tables (a very old one, before its schema pass)."""
    return table_exists(cur, ROWS) and table_exists(cur, BLOCKS)


def block_keys(cur: Any) -> List[Tuple[str, int]]:
    cur.execute(f"SELECT session_id, first_seq FROM {BLOCKS} ORDER BY session_id, first_seq")
    return [(row["session_id"], row["first_seq"]) for row in cur.fetchall()]


def unpack(cur: Any, session_id: str, first_seq: int) -> int:
    """Put one block's rows back and drop it; returns how many rows."""
    lock(cur, [session_id])
    cur.execute(f"SELECT {_BLOCK_COLUMNS} FROM {BLOCKS} WHERE session_id = %s AND first_seq = %s FOR UPDATE",
                (session_id, first_seq))
    stored = cur.fetchone()
    if stored is None:  # The chat was deleted meanwhile.
        return 0
    rows = list(_open(session_id, stored).rows())
    for start in range(0, len(rows), 200):
        part = rows[start:start + 200]
        cur.execute(f"INSERT INTO {ROWS} (session_id, seq, event) VALUES "
                    + ", ".join(["(%s, %s, %s::jsonb)"] * len(part))
                    + " RETURNING seq, event ->> '_cls' AS cls, CAST(event AS TEXT) AS text",
                    [value for row in part for value in (session_id, row.seq, row.text)])
        if sorted(Row(row["seq"], row["cls"], row["text"]) for row in cur.fetchall()) != part:
            raise PackMismatch(f"chat {session_id}: the rows written back differ from their block")
    cur.execute(f"DELETE FROM {BLOCKS} WHERE session_id = %s AND first_seq = %s", (session_id, first_seq))
    return len(rows)

"""The only code that knows where a chat's display log is stored.

A chat's ``session_events`` are in two places. New events are rows of
``session_events``. The old part of a long-idle chat is packed into compressed
blocks of ``session_event_blocks`` (``app.db.event_blocks`` has the format).
Together they are ONE log: the functions here answer from both, in ``seq``
order, and what comes back from a block is exactly the row that went in.

An event's sync version (its live ``sync_records`` row) goes into the block with
it, so the block also answers for that: :func:`records`.

Rules, and why SQL on ``session_events`` outside this module needs an entry in
``tests/db/test_session_event_store_guard.py``:

* A read that saw only the rows would look like lost chat history. It may read
  the rows alone only where the rows that always stay live answer it: a chat's
  first row, its first row whose type is not in :data:`NOT_HISTORY`, and its
  last row (:data:`KEPT`). So the lowest and highest seq, "may this log take a
  backfill" and the log's epoch need no block.
* No live row has a seq inside a block's range. The packer takes every row of
  the range, and a trigger refuses a write into it (:data:`GUARD`). So a block
  and the rows never interleave, and two blocks never overlap.
* Reading never writes. Rewriting, replacing or removing single old events goes
  through :func:`make_writable` first, which puts whole blocks back as rows.
* A ``sync_records`` row, a tombstone included, always overrides the version in
  a block.
* A damaged block raises ``DamagedBlockError``. No caller gets part of a log, or
  takes the error for an empty one. Work on many chats leaves such a chat out,
  says so (:func:`leave_out`) and goes on. Whoever records what it received or
  finished records nothing for that chat, or that it is still owed.
* An id is unique in the rows and within one chat's blocks, not across the
  blocks of all chats. Everything that makes an event id puts the chat in it, or
  something that has only one chat, so only a malformed copy can repeat one
  elsewhere. Then both chats keep their event, and unpacking the block that
  holds the second one fails (:class:`EventIdTaken`) until one of them is gone.
* Whoever moves events between the two places holds the chat's counter row (C in
  ``app/db/session_locks.py``). So does every writer of the log, except the
  tombstone of a mirrored chat: see :func:`delete`.
* Two statements could straddle the packer's commit. The reads take the rows and
  the list of blocks in one statement, and start again if a listed block is gone.

Every function takes the caller's cursor and stays in its transaction.
"""
from __future__ import annotations

from array import array
from bisect import bisect_left
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from operator import itemgetter
import sys
import time
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Set, Tuple
import zlib
from zoneinfo import ZoneInfo

import psycopg2.extensions

from app.db import base, event_blocks
from app.db.event_blocks import (
    ChatInUse, DamagedBlockError, DecodedBlock, Packed, PackingGate, PackMismatch, Row,
)

logger = logging.getLogger(__name__)

ROWS = "session_events"
BLOCKS = "session_event_blocks"
COLLECTION = "session_events"
#: Which chats the packer is done with: see :func:`unfinished`.
MARKS = "session_event_pack_marks"

#: Permission to pack this log on this worker. It counts its own 24 hours: the
#: versions that read this log's blocks are later ones than those of the fluid log.
gate = PackingGate("migration:session_event_blocks")

#: Every column of a row that all databases have.
COLUMNS = ("id", "session_id", "seq", "run_id", "turn_id", "event_type", "payload", "command_id", "created_at")
_STATE = "history_index_state"  # Added online, after the first start (``history_indexing``).

#: Events that carry no conversation: a peer cancelled from the queue, a queued
#: send withdrawn, and the artifact references a mid-session fork starts with. A
#: log of only these still takes a backfill, so the packer leaves the first other
#: event a row: ``session_events.can_backfill_events`` asks the rows alone.
NOT_HISTORY = ("queue.cancelled", "queued_message.withdrawn", "artifact.created")
#: What never leaves the rows, for the docs and the guard's reasons.
KEPT = "the first row, the first row whose type is not in NOT_HISTORY, and the last row"

#: Set to ``on`` in the transaction that packs or unpacks: the guard trigger lets
#: it write, and the search projection keeps the text of the rows that move.
FLAG = "aishuffle.event_pack"
GUARD = "trg_session_events_packed_guard"
#: The SQLSTATE of the guard's refusal, and of nothing else.
REFUSED = "SE001"

_BLOCK_COLUMNS = "first_seq, last_seq, row_count, types, codec, checksum, data, id_hashes, message_marks"
_BATCH = 500
_UTC_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class EventIdTaken(PackMismatch):
    """A block cannot become rows: another chat has an event with an id of its."""


class PackedRangeRefused(PackMismatch):
    """The guard refused a row. Every writer unpacks the block of an event it
    changes, so the range of a block is not what was packed."""


#: Why one block cannot be read or put back. Nothing of it was changed once the
#: caller has rolled back, and no other chat is concerned.
BLOCK_ERRORS = (DamagedBlockError, PackMismatch)


@contextmanager
def refusals_are_block_errors() -> Iterator[None]:
    """The guard's refusal of a statement inside is one of :data:`BLOCK_ERRORS`."""
    try:
        yield
    except psycopg2.Error as exc:
        if exc.pgcode != REFUSED:
            raise
        raise PackedRangeRefused(f"a packed range is damaged: {exc.diag.message_primary}") from exc


_left_out: Set[Tuple[str, str]] = set()


def leave_out(session_id: str, doing: str, exc: BaseException) -> None:
    """Work on many chats goes on without this one: say so, once per process.
    It comes round again every few seconds or minutes."""
    first = (session_id, doing) not in _left_out
    _left_out.add((session_id, doing))
    logger.log(logging.ERROR if first else logging.DEBUG, "%s without chat %s: %s", doing, session_id, exc)


class _BlockGone(Exception):
    """A block listed by an earlier statement was unpacked or deleted meanwhile."""


def _is_pg(cur: Any) -> bool:
    """Whether PostgreSQL answers, not the SQLite test shim. A registered
    mutation (``app.core.resource_sync``) hands over a wrapped cursor, so the
    connection behind it is asked, not the cursor's class."""
    return isinstance(getattr(cur, "connection", None), psycopg2.extensions.connection)


def _marks(values: Sequence[Any]) -> str:
    return ", ".join(["%s"] * len(values))


def table_exists(cur: Any, table: str) -> bool:
    """On this connection's search path, as every statement here finds it
    (``base.table_exists`` looks in ``public`` alone)."""
    if not _is_pg(cur):
        return base.table_exists(cur, table)
    cur.execute("SELECT to_regclass(%s) IS NOT NULL AS found", (table,))
    return bool(cur.fetchone()["found"])


def _has_state(cur: Any) -> bool:
    if not _is_pg(cur):
        return base.column_exists(cur, ROWS, _STATE)
    cur.execute("SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass(%s) AND attname = %s AND NOT attisdropped",
                (ROWS, _STATE))
    return cur.fetchone() is not None


# ─── Schema ──────────────────────────────────────────────────────────────────

def create_schema(cursor: Any) -> None:
    """The blocks table and what protects it. Idempotent: both a new database
    (``create_postgres_schema``) and an existing one (``_run_column_migrations``,
    since a database at SCHEMA_VERSION never replays the first) call it.

    Creating the trigger takes a lock on ``session_events``, so it happens only
    when the trigger is missing.
    """
    cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS {BLOCKS} (
            session_id TEXT NOT NULL,
            first_seq BIGINT NOT NULL,
            last_seq BIGINT NOT NULL,
            row_count INTEGER NOT NULL,
            types TEXT NOT NULL,
            raw_bytes BIGINT NOT NULL,
            codec TEXT NOT NULL,
            checksum TEXT NOT NULL,
            data BYTEA STORAGE EXTERNAL NOT NULL,
            id_hashes BYTEA STORAGE EXTERNAL NOT NULL,
            versions BYTEA STORAGE EXTERNAL,
            message_marks TEXT NOT NULL,
            packed_at TIMESTAMP WITH TIME ZONE NOT NULL,
            PRIMARY KEY (session_id, first_seq)
        )
    """)
    cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS {MARKS} (
            session_id TEXT PRIMARY KEY,
            next_seq BIGINT NOT NULL,
            waits_for BIGINT,
            looked_at TIMESTAMP WITH TIME ZONE
        )
    """)
    if not _is_pg(cursor):
        return
    cursor.execute("SELECT quote_ident(current_schema()) AS s")
    schema = cursor.fetchone()["s"]
    # Names are qualified: a writer with another search_path (pg_restore sets
    # it empty) must be guarded too. The block is looked up by its primary key,
    # backwards from the row's seq, so one probe settles it.
    cursor.execute(f"""
        CREATE OR REPLACE FUNCTION session_events_packed_guard() RETURNS trigger
        LANGUAGE plpgsql AS $fn$
        DECLARE
            held bigint;
        BEGIN
            IF current_setting('{FLAG}', true) = 'on' THEN
                RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
            END IF;
            IF TG_OP <> 'INSERT' THEN
                SELECT last_seq INTO held FROM {schema}.{BLOCKS}
                    WHERE session_id = OLD.session_id AND first_seq <= OLD.seq ORDER BY first_seq DESC LIMIT 1;
                IF held >= OLD.seq THEN
                    RAISE EXCEPTION 'event % of chat % is in a packed range', OLD.seq, OLD.session_id
                        USING ERRCODE = '{REFUSED}';
                END IF;
                IF TG_OP = 'DELETE' THEN
                    RETURN OLD;
                END IF;
                IF NEW.session_id = OLD.session_id AND NEW.seq = OLD.seq THEN
                    RETURN NEW;
                END IF;
            END IF;
            SELECT last_seq INTO held FROM {schema}.{BLOCKS}
                WHERE session_id = NEW.session_id AND first_seq <= NEW.seq ORDER BY first_seq DESC LIMIT 1;
            IF held >= NEW.seq THEN
                RAISE EXCEPTION 'event % of chat % is in a packed range', NEW.seq, NEW.session_id
                    USING ERRCODE = '{REFUSED}';
            END IF;
            RETURN NEW;
        END
        $fn$
    """)
    if not _has_guard(cursor):
        cursor.execute(f"CREATE TRIGGER {GUARD} BEFORE INSERT OR UPDATE OR DELETE ON {ROWS} "
                       "FOR EACH ROW EXECUTE FUNCTION session_events_packed_guard()")
    from app.db import session_recall

    session_recall.keep_text_of_packed_events(cursor)


def _has_guard(cur: Any) -> bool:
    cur.execute("SELECT 1 FROM pg_trigger WHERE tgrelid = to_regclass(%s) AND tgname = %s AND tgenabled <> 'D'",
                (ROWS, GUARD))
    return cur.fetchone() is not None


def ready_to_pack(cur: Any) -> bool:
    """Whether everything that protects a packed range is installed."""
    if not table_exists(cur, BLOCKS):
        return False
    if not _is_pg(cur):
        return True
    from app.db import session_recall

    return _has_guard(cur) and session_recall.keeps_text_of_packed_events(cur)


@contextmanager
def _moving(cur: Any) -> Iterator[None]:
    """The statements inside may write packed ranges. On an error the flag goes
    with the transaction, which the caller must roll back."""
    if not _is_pg(cur):
        yield
        return
    cur.execute("SELECT set_config(%s, 'on', true)", (FLAG,))
    yield
    cur.execute("SELECT set_config(%s, '', true)", (FLAG,))


# ─── A packed row ────────────────────────────────────────────────────────────

def _id_hash(event_id: str) -> bytes:
    return hashlib.sha256(event_id.encode("utf-8")).digest()[:8]


def _beside(session_id: str, id_hashes: bytes, message_marks: str) -> bytes:
    """What a block's checksum covers besides its data (see ``event_blocks``)."""
    return json.dumps([session_id, message_marks]).encode() + id_hashes


def _stamp(value: Any) -> Any:
    """``created_at`` as it is packed: microseconds since 1970, which is all
    PostgreSQL keeps of it. The SQLite test shim has text instead."""
    if not isinstance(value, datetime):
        return value
    return (value - _UTC_EPOCH) // timedelta(microseconds=1)


_zones: Dict[str, Any] = {}


def _time(cur: Any, stamp: Any) -> Any:
    """The value the driver gives for that ``created_at`` on this connection,
    offset included: it is part of what a peer is sent."""
    if not isinstance(stamp, int):
        return stamp
    at = _UTC_EPOCH + timedelta(microseconds=stamp)
    name = cur.connection.get_parameter_status("TimeZone") if _is_pg(cur) else "UTC"
    zone = _zones.get(name)
    if zone is None:
        try:
            zone = ZoneInfo(name)
        except (KeyError, ValueError, OSError):  # a zone only PostgreSQL knows, "<+03>-03"
            zone = False
        _zones[name] = zone
    if zone is False:
        plain = cur.connection.cursor(cursor_factory=psycopg2.extensions.cursor)
        plain.execute("SELECT %s::timestamptz", (at,))
        return plain.fetchone()[0]
    return at.astimezone(timezone(at.astimezone(zone).utcoffset()))


def _text(value: Any) -> Optional[str]:
    """What ``->>`` gives for a decoded string, boolean or integer. PostgreSQL
    may write other numbers differently; no caller asks for one."""
    if value is None or isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


class PackedRow:
    """One event of a block. Its parts are parsed when they are asked for."""

    __slots__ = ("session_id", "seq", "event_type", "_text", "_head", "_payload")

    def __init__(self, session_id: str, row: Row) -> None:
        self.session_id = session_id
        self.seq = row.seq
        self.event_type = row.label
        self._text = row.text
        self._head: Optional[list] = None
        self._payload: Any = _BlockGone  # any value that JSON cannot hold

    @property
    def head(self) -> list:
        """``[id, run_id, turn_id, command_id, created_at, history_index_state]``"""
        if self._head is None:
            self._head = json.loads(self._text[:self._text.index("\n")])
        return self._head

    @property
    def payload_text(self) -> str:
        return self._text[self._text.index("\n") + 1:]

    @property
    def payload(self) -> Any:
        if self._payload is _BlockGone:
            self._payload = json.loads(self.payload_text)
        return self._payload

    def at(self, path: Sequence[str]) -> Optional[str]:
        """``payload -> path[0] ->> path[1]``"""
        value = self.payload
        for key in path:
            value = value.get(key) if isinstance(value, dict) else None
        return _text(value)

    def column(self, cur: Any, name: str) -> Any:
        if name == "payload":
            return self.payload
        if name in ("seq", "session_id", "event_type"):
            return getattr(self, name)
        value = self.head[_HEAD[name]]
        return _time(cur, value) if name == "created_at" else value


_HEAD = {"id": 0, "run_id": 1, "turn_id": 2, "command_id": 3, "created_at": 4, _STATE: 5}


def _packed_row(row: Mapping[str, Any], payload_text: str) -> Row:
    head = json.dumps([row["id"], row["run_id"], row["turn_id"], row["command_id"], _stamp(row["created_at"]),
                       row[_STATE]], ensure_ascii=False, separators=(",", ":"))
    return Row(int(row["seq"]), row["event_type"], head + "\n" + payload_text)


def _open(session_id: str, row: Mapping[str, Any]) -> DecodedBlock:
    return event_blocks.decode(
        codec=row["codec"], checksum=row["checksum"], first_seq=row["first_seq"], last_seq=row["last_seq"],
        row_count=row["row_count"], labels=row["types"], data=row["data"],
        beside=_beside(session_id, bytes(row["id_hashes"]), row["message_marks"]), where=_where(session_id, row))


def _where(session_id: str, row: Mapping[str, Any]) -> str:
    return f"The stored history of chat {session_id} (display events {row['first_seq']} to {row['last_seq']})"


# ─── Reading ─────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Match:
    """A condition on the payload, for the rows as SQL and for a block in Python.
    Both must say the same; ``tests/db/session_event_cases.py`` compares them."""
    sql: str
    params: Tuple[Any, ...]
    test: Callable[[PackedRow], bool]


def payload_is(**wanted: str) -> Match:
    """Each top-level ``payload ->> key`` equals its value."""
    return Match(" AND ".join(f"payload->>'{key}' = %s" for key in wanted), tuple(wanted.values()),
                 lambda row: all(row.at((key,)) == value for key, value in wanted.items()))


def written_since(moment: Any) -> Match:
    def test(row: PackedRow) -> bool:
        stamp, wanted = row.head[_HEAD["created_at"]], moment
        if not isinstance(stamp, int):  # the SQLite test shim has text on both sides
            return stamp >= str(wanted)
        return stamp >= _stamp(datetime.fromisoformat(wanted) if isinstance(wanted, str) else wanted)

    return Match("created_at >= %s", (moment,), test)


@dataclass(frozen=True)
class _Filter:
    after: Optional[int] = None
    through: Optional[int] = None
    types: Optional[Sequence[str]] = None
    turn_id: Optional[str] = None
    seqs: Optional[Set[int]] = None
    match: Optional[Match] = None
    packed_since: Any = None

    def rows(self, session_id: str) -> Tuple[str, List[Any]]:
        sql, params = ["session_id = %s"], [session_id]
        for clause, value in (("seq > %s", self.after), ("seq <= %s", self.through), ("turn_id = %s", self.turn_id)):
            if value is not None:
                sql.append(clause)
                params.append(value)
        for column, values in (("event_type", self.types), ("seq", self.seqs)):
            if values is not None:
                sql.append(f"{column} IN ({_marks(tuple(values))})")
                params += values
        if self.match is not None:
            sql.append(f"({self.match.sql})")
            params += self.match.params
        return " AND ".join(sql), params

    def blocks(self, session_id: str) -> Tuple[str, List[Any]]:
        """The blocks that can hold a wanted row; their rows are always filtered
        exactly, so this may name too many."""
        sql, params = ["session_id = %s"], [session_id]
        low = min(self.seqs) - 1 if self.seqs else self.after
        high = max(self.seqs) if self.seqs else self.through
        if low is not None:
            sql.append("last_seq > %s")
            params.append(low)
        if high is not None:
            sql.append("first_seq <= %s")
            params.append(high)
        if self.packed_since is not None:
            sql.append("packed_at >= %s")
            params.append(self.packed_since)
        if self.types is not None:
            sql.append("(" + " OR ".join(["types LIKE %s ESCAPE '!'"] * len(self.types)) + ")")
            params += [_has_type(name) for name in self.types]
        return " AND ".join(sql), params

    def wants(self, row: PackedRow) -> bool:
        return ((self.seqs is None or row.seq in self.seqs)
                and (self.turn_id is None or row.column(None, "turn_id") == self.turn_id)
                and (self.match is None or self.match.test(row)))


def _like(text: str) -> str:
    """``text`` itself in a pattern with ``ESCAPE '!'``."""
    return text.replace("!", "!!").replace("%", "!%").replace("_", "!_")


def _has_type(name: str) -> str:
    return "%|" + _like(name) + "|%"


def _fetch(cur: Any, sql: str, params: Sequence[Any]) -> List[tuple]:
    """The rows as tuples. A whole transcript is read this way, and the dict
    cursor's writes per column were a third of that time."""
    if _is_pg(cur):
        cur = cur.connection.cursor(cursor_factory=psycopg2.extensions.cursor)
        cur.execute(sql, tuple(params))
        return cur.fetchall()
    cur.execute(sql, tuple(params))
    return [tuple(row.values()) for row in cur.fetchall()]


def _block(cur: Any, session_id: str, first_seq: int, checksum: str) -> DecodedBlock:
    cur.execute(f"SELECT {_BLOCK_COLUMNS} FROM {BLOCKS} WHERE session_id = %s AND first_seq = %s",
                (session_id, first_seq))
    stored = cur.fetchone()
    if stored is None or stored["checksum"] != checksum:
        raise _BlockGone
    return _open(session_id, stored)


def _again(read: Callable[[], Any]) -> Any:
    """``read`` until every block it was told about was still there. A block
    goes only when it is unpacked or its chat deleted, so this ends."""
    while True:
        try:
            return read()
        except _BlockGone:
            continue


def read(cur: Any, session_id: str, columns: Sequence[str] = COLUMNS, *,
         after: Optional[int] = None, through: Optional[int] = None, types: Optional[Sequence[str]] = None,
         turn_id: Optional[str] = None, seqs: Optional[Iterable[int]] = None, match: Optional[Match] = None,
         text: Optional[Mapping[str, Sequence[str]]] = None, size: Optional[str] = None,
         payload_of: Optional[Sequence[str]] = None, packed_since: Any = None,
         limit: Optional[int] = None, newest_first: bool = False,
         opened: Optional[List[int]] = None) -> List[Dict[str, Any]]:
    """A chat's events with ``after < seq <= through``, in seq order.

    ``types``, ``turn_id``, ``seqs`` and ``match`` filter. ``text`` adds
    payload fields by path, as ``->>`` gives them, so a large payload does not
    leave the database for one of its keys; ``size`` adds the length of the
    payload's text in ``"bytes"`` or ``"chars"``. ``payload_of`` leaves
    ``payload`` None for every other type. ``packed_since`` is for a caller that
    wants only events from that moment on: a block packed before it holds none,
    and is left alone. It filters no rows. ``opened`` is filled with the first seq
    of every block that was opened.
    """
    if (types is not None and not types) or (limit is not None and limit <= 0):
        return []
    wanted = set(seqs) if seqs is not None else None
    if wanted is not None and not wanted:
        return []
    text = text or {}
    where = _Filter(after, through, tuple(types) if types is not None else None, turn_id, wanted, match,
                    packed_since)
    names = [*columns, *text, *(["size"] if size else [])]
    payload_types = set(payload_of) if payload_of is not None else None
    select = []
    for name in columns:
        if name == "payload" and payload_types is not None:
            quoted = ", ".join("'" + kind.replace("'", "''") + "'" for kind in sorted(payload_types))
            name = f"CASE WHEN event_type IN ({quoted}) THEN payload END AS payload"
        select.append(name)
    for name, path in text.items():
        select.append("payload" + "".join(f"->'{key}'" for key in path[:-1]) + f"->>'{path[-1]}' AS {name}")
    if size:
        select.append(f"{_SIZES[size]}(CAST(payload AS TEXT)) AS size")
    order = "DESC" if newest_first else "ASC"
    row_sql, row_params = where.rows(session_id)
    block_sql, block_params = where.blocks(session_id)
    sql = (f"SELECT * FROM (SELECT {', '.join(select)}, NULL::bigint AS block_first, NULL::text AS block_checksum, "
           f"seq AS at_seq FROM {ROWS} WHERE {row_sql} ORDER BY seq {order}"
           + (" LIMIT %s" if limit is not None else "") + ") AS live "
           f"UNION ALL SELECT {', '.join(['NULL'] * len(select))}, first_seq, checksum, last_seq "
           f"FROM {BLOCKS} WHERE {block_sql}")
    params = [*row_params, *([limit] if limit is not None else []), *block_params]

    def once() -> List[Dict[str, Any]]:
        # A whole transcript of rows comes through here: as little per row as
        # possible. ``zip`` leaves out the three columns behind the names.
        rows = _fetch(cur, sql, params)
        blocks = sorted([(row[-3], row[-1], row[-2]) for row in rows if row[-2] is not None], reverse=newest_first)
        if opened is not None:
            opened.clear()
        if blocks:
            rows = [row for row in rows if row[-2] is None]
        rows.sort(key=_AT_SEQ, reverse=newest_first)
        live = [dict(zip(names, row)) for row in rows]
        if "payload" in names and not _is_pg(cur):
            for values in live:
                values["payload"] = _json(cur, values["payload"])
        if not blocks:
            return live
        found = [(row[-1], values) for row, values in zip(rows, live)]
        for first, last, checksum in blocks:
            if wanted is not None and not any(first <= seq <= last for seq in wanted):
                continue
            # Rows past the limit are never returned, nor is a block behind them.
            before = sum(1 for at, _ in found if (at > last if newest_first else at < first)) \
                if limit is not None else 0
            if limit is not None and before >= limit:
                break
            packed = _block(cur, session_id, first, checksum).rows(after=after, through=through, labels=where.types)
            if opened is not None:
                opened.append(first)
            for stored in reversed(list(packed)) if newest_first else packed:
                row = PackedRow(session_id, stored)
                if where.wants(row):
                    found.append((row.seq, _values(cur, row, columns, text, size, payload_types)))
                    before += 1
                    if before == limit:
                        break
        found.sort(key=itemgetter(0), reverse=newest_first)
        return [values for _, values in found[:limit]]

    return _again(once)


_AT_SEQ = itemgetter(-1)


def _json(cur: Any, value: Any) -> Any:
    """psycopg2 decodes jsonb itself; the SQLite test shim hands back its text."""
    return value if _is_pg(cur) or not isinstance(value, (str, bytes)) else json.loads(value)


_SIZES = {"bytes": "octet_length", "chars": "length"}


def _values(cur: Any, row: PackedRow, columns: Sequence[str], text: Mapping[str, Sequence[str]],
            size: Optional[str], payload_types: Optional[Set[str]]) -> Dict[str, Any]:
    values = {name: None if name == "payload" and payload_types is not None and row.event_type not in payload_types
              else row.column(cur, name) for name in columns}
    values.update((name, row.at(path)) for name, path in text.items())
    if size:
        values["size"] = len(row.payload_text.encode("utf-8") if size == "bytes" else row.payload_text)
    return values


def read_many(cur: Any, cursors: Mapping[str, int], limit: int) -> List[Dict[str, Any]]:
    """The events of several chats past each one's own seq, by seq and then chat."""
    if not cursors or limit <= 0:
        return []
    past = " OR ".join(["(session_id = %s AND seq > %s)"] * len(cursors))
    params = [value for item in cursors.items() for value in item]
    # One statement, as in ``read``: a chat with a block in reach is read again there.
    rows = _fetch(cur, f"SELECT * FROM (SELECT {', '.join(COLUMNS)}, NULL::text AS packed FROM {ROWS} WHERE {past} "
                       "ORDER BY seq, session_id LIMIT %s) AS live "
                       f"UNION ALL SELECT {', '.join(['NULL'] * len(COLUMNS))}, session_id FROM {BLOCKS} "
                       f"WHERE {past.replace('seq >', 'last_seq >')}", (*params, limit, *params))
    packed = {row[-1] for row in rows if row[-1] is not None}
    found = [dict(zip(COLUMNS, row)) for row in rows if row[-1] is None and row[1] not in packed]
    for row in found:
        row["payload"] = _json(cur, row["payload"])
    for session_id in packed:
        found += read(cur, session_id, after=cursors[session_id], limit=limit)
    return sorted(found, key=lambda row: (row["seq"], row["session_id"]))[:limit]


def packed_events(cur: Any, session_id: str, types: Sequence[str], match: Optional[Match] = None) -> List[PackedRow]:
    """Only the packed events of these types. For a writer that holds the counter
    row and asks the rows itself, with an index this module does not know of."""
    where = _Filter(types=tuple(types), match=match)
    sql, params = where.blocks(session_id)
    cur.execute(f"SELECT {_BLOCK_COLUMNS} FROM {BLOCKS} WHERE {sql} ORDER BY first_seq", tuple(params))
    return [row for stored in cur.fetchall()
            for row in (PackedRow(session_id, event) for event in _open(session_id, stored).rows(labels=where.types))
            if where.wants(row)]


def last(cur: Any, session_id: str, columns: Sequence[str] = COLUMNS, **filters: Any) -> Optional[Dict[str, Any]]:
    """The newest event that :func:`read` finds."""
    return next(iter(read(cur, session_id, columns, limit=1, newest_first=True, **filters)), None)


def rows_of(cur: Any, record_ids: Iterable[str]) -> Dict[str, Dict[str, Any]]:
    """The events with these record ids (``session_id|seq``), by record id."""
    chats: Dict[str, List[int]] = {}
    for record_id in record_ids:
        session_id, _, seq = record_id.rpartition("|")
        if session_id and seq.isdigit():
            chats.setdefault(session_id, []).append(int(seq))
    return {f"{session_id}|{row['seq']}": row for session_id, seqs in chats.items()
            for row in read(cur, session_id, seqs=seqs)}


def has(cur: Any, session_id: str, **filters: Any) -> bool:
    """Whether :func:`read` finds any event. By type alone it opens no block."""
    if set(filters) == {"types"}:
        where = _Filter(types=tuple(filters["types"]))
        rows, params = where.rows(session_id)
        blocks, block_params = where.blocks(session_id)
        cur.execute(f"SELECT 1 AS found WHERE EXISTS (SELECT 1 FROM {ROWS} WHERE {rows}) "
                    f"OR EXISTS (SELECT 1 FROM {BLOCKS} WHERE {blocks})", (*params, *block_params))
        return cur.fetchone() is not None
    return bool(read(cur, session_id, ("seq",), limit=1, **filters))


def chats_with(cur: Any, session_ids: Sequence[str], types: Sequence[str], *, packed_since: Any = None) -> List[str]:
    """Those of the chats that have packed events of these types. For a query
    over many chats: it asks the rows itself, then reads only these. It opens
    no block, and with ``packed_since`` (see :func:`read`) it names hardly any."""
    if not session_ids:
        return []
    sql, params = _Filter(types=tuple(types), packed_since=packed_since).blocks("")
    cur.execute(f"SELECT DISTINCT session_id FROM {BLOCKS} WHERE session_id IN ({_marks(session_ids)}) "
                f"AND {sql.partition(' AND ')[2]}", (*session_ids, *params[1:]))
    return [row["session_id"] for row in cur.fetchall()]


def first_id(cur: Any, session_id: str) -> Optional[str]:
    """The id of the log's lowest row, which always stays a row."""
    cur.execute(f"SELECT id FROM {ROWS} WHERE session_id = %s ORDER BY seq LIMIT 1", (session_id,))
    row = cur.fetchone()
    return str(row["id"]) if row else None


def last_seq(cur: Any, session_id: str) -> int:
    """The highest stored seq, 0 without events. The last row always stays a row."""
    cur.execute(f"SELECT MAX(seq) AS seq FROM {ROWS} WHERE session_id = %s", (session_id,))
    row = cur.fetchone()
    return int(row["seq"]) if row and row["seq"] is not None else 0


def ranges(cur: Any, session_id: str) -> List[Tuple[int, int]]:
    """``(first, last)`` seq of the chat's blocks, in order."""
    cur.execute(f"SELECT first_seq, last_seq FROM {BLOCKS} WHERE session_id = %s ORDER BY first_seq", (session_id,))
    return [(int(row["first_seq"]), int(row["last_seq"])) for row in cur.fetchall()]


def packed_chats(cur: Any, session_ids: Iterable[str]) -> Set[str]:
    """Those of the chats that have a block."""
    ids = list(session_ids)
    found: Set[str] = set()
    for start in range(0, len(ids), _BATCH):
        part = ids[start:start + _BATCH]
        cur.execute(f"SELECT DISTINCT session_id FROM {BLOCKS} WHERE session_id IN ({_marks(part)})", part)
        found.update(row["session_id"] for row in cur.fetchall())
    return found


def in_blocks(cur: Any, session_id: str, seqs: Iterable[int]) -> Set[int]:
    """Those of ``seqs`` inside a packed range, whether or not an event is there."""
    held = ranges(cur, session_id)
    return {seq for seq in seqs if any(first <= seq <= last for first, last in held)} if held else set()


def _with_hash(cur: Any, ids: Sequence[str]) -> Tuple[str, List[Any]]:
    """A condition that leaves out most blocks without these ids. It may let
    one through by chance; the ids inside a block decide."""
    if not _is_pg(cur) or len(ids) > 50:
        return "", []
    return (" AND (" + " OR ".join(["position(%s in id_hashes) > 0"] * len(ids)) + ")",
            [psycopg2.Binary(_id_hash(event_id)) for event_id in ids])


def _events_with_ids(cur: Any, session_id: str, ids: Set[str], first_seq: int, checksum: str) -> List[PackedRow]:
    return [event for event in (PackedRow(session_id, stored) for stored in
                                _block(cur, session_id, first_seq, checksum).rows())
            if event.column(None, "id") in ids]


def _holds_one(id_hashes: Any, hashes: Iterable[bytes]) -> bool:
    raw = bytes(id_hashes)
    if len(raw) % 8:
        return True  # Not what was packed. Opening the block checks it, and says so.
    values = array("Q")
    values.frombytes(raw)
    if sys.byteorder == "little":
        values.byteswap()
    for digest in hashes:
        value = int.from_bytes(digest, "big")
        at = bisect_left(values, value)
        if at < len(values) and values[at] == value:
            return True
    return False


def by_id(cur: Any, session_id: str, ids: Iterable[str], columns: Sequence[str] = COLUMNS) -> List[Dict[str, Any]]:
    """The chat's events with these ids, in seq order. The chat must be known:
    a block's ids can be searched only through its chat."""
    ids = list(dict.fromkeys(ids))
    names = list(dict.fromkeys([*columns, "seq"]))
    found: Dict[int, Dict[str, Any]] = {}

    def once(part: List[str]) -> Dict[int, Dict[str, Any]]:
        hashed, hash_params = _with_hash(cur, part)
        rows = _fetch(cur, f"SELECT {', '.join(names)}, NULL::bigint AS block_first, NULL::text AS block_checksum, "
                           f"NULL::bytea AS hashes FROM {ROWS} WHERE id IN ({_marks(part)}) AND session_id = %s "
                           f"UNION ALL SELECT {', '.join(['NULL'] * len(names))}, first_seq, checksum, id_hashes "
                           f"FROM {BLOCKS} WHERE session_id = %s{hashed}",
                      (*part, session_id, session_id, *hash_params))
        out: Dict[int, Dict[str, Any]] = {}
        hashes = [_id_hash(event_id) for event_id in part]
        for row in rows:
            first, checksum, held = row[-3:]
            if checksum is None:
                values = dict(zip(names, row))
                if "payload" in values:
                    values["payload"] = _json(cur, values["payload"])
                out[int(values["seq"])] = values
            elif _holds_one(held, hashes):
                for event in _events_with_ids(cur, session_id, set(part), first, checksum):
                    out[event.seq] = _values(cur, event, names, {}, None, None)
        return out

    for start in range(0, len(ids), _BATCH):
        found.update(_again(lambda: once(ids[start:start + _BATCH])))
    return [found[seq] for seq in sorted(found)]


def packed_ids(cur: Any, session_id: str, ids: Iterable[str]) -> Dict[str, int]:
    """Those of ``ids`` that are in the chat's blocks, with the ``first_seq`` of
    the block. For a writer that holds the counter row: the primary key cannot
    refuse an id that is only in a block."""
    ids = list(dict.fromkeys(ids))
    found: Dict[str, int] = {}
    for start in range(0, len(ids), _BATCH):
        part = ids[start:start + _BATCH]
        hashed, hash_params = _with_hash(cur, part)
        cur.execute(f"SELECT first_seq, checksum, id_hashes FROM {BLOCKS} WHERE session_id = %s{hashed}",
                    (session_id, *hash_params))
        hashes = [_id_hash(event_id) for event_id in part]
        for row in cur.fetchall():
            if _holds_one(row["id_hashes"], hashes):
                found.update((event.column(None, "id"), int(row["first_seq"])) for event in _events_with_ids(
                    cur, session_id, set(part), row["first_seq"], row["checksum"]))
    return found


# ─── Search ──────────────────────────────────────────────────────────────────
#
# Search reads the text of packed events from its own table, which packing leaves
# as it is (``app.db.session_recall``). What it lacks is where one message ends
# and the next begins: a block's ``message_marks``.

TEXT_TYPES = ("message.user", "message.assistant", "assistant.text_delta")


def _message_marks(session_id: str, rows: Iterable[Row]) -> str:
    """The seqs at which a searched message ends, and, negative, those of text
    that was never sent. The same rules as ``_FOLD_SQL`` in
    ``app.core.provider.fluid_pg_store``, which applies them to the rows."""
    from app.db.session_questions import discards_attempt

    marks = []
    for row in rows:
        kind = row.label
        if kind in ("turn.started", "tool.result"):
            marks.append(row.seq)
        elif kind in TEXT_TYPES or kind == "system.note":
            payload = PackedRow(session_id, row).payload
            payload = payload if isinstance(payload, dict) else {}
            if kind == "system.note":
                if discards_attempt(kind, {**payload, "data": payload["data"] if isinstance(payload.get("data"), dict)
                                           else {}}):
                    marks.append(row.seq)
            elif payload.get("not_sent") is True:
                marks.append(-row.seq)
            elif kind == "message.user":
                marks.append(row.seq)
    return ",".join(map(str, marks))


def packed_text_sql(chat: str) -> str:
    """SQL for what search needs of the packed events of the chat ``chat`` (an SQL
    expression): ``seq, event_type, raw, stamp, ts, ends``. A row that only says
    where a message ends has no other column; text never sent is left out. Only
    while the search projection is complete, which also says that it exists."""
    # Search opens no block, so nothing has checked the marks. A damaged one must
    # not fail the cast, and with it the search of every other chat: without marks
    # its block has no text.
    mark = "-?[0-9]{1,18}"
    blocks = (f"(SELECT first_seq, last_seq, CASE WHEN message_marks ~ '^({mark}(,{mark})*)?$' "
              f"THEN string_to_array(message_marks, ',')::bigint[] END AS marks FROM {BLOCKS} "
              f"WHERE session_id = {chat} OFFSET 0)")
    return (
        f"SELECT t.seq, t.event_type, t.raw, t.stamp, t.ts, FALSE AS ends FROM {blocks} b JOIN session_recall_text t "
        f"ON t.source = 'e' AND t.session_id = {chat} AND t.part = 0 AND t.seq BETWEEN b.first_seq AND b.last_seq "
        "AND NOT (-t.seq = ANY (b.marks)) "
        f"UNION ALL SELECT m, NULL, NULL, NULL, NULL, TRUE FROM {blocks} b CROSS JOIN LATERAL unnest(b.marks) m "
        "WHERE m > 0"
    )


def next_block(cur: Any, session_id: str, seq: int) -> Optional[Tuple[str, int]]:
    """``(session_id, first_seq)`` of the block that a walk over all events, by
    chat and seq, meets next after this position."""
    cur.execute(f"SELECT session_id, first_seq FROM {BLOCKS} WHERE (session_id = %s AND last_seq > %s) "
                "OR session_id > %s ORDER BY session_id, first_seq LIMIT 1", (session_id, seq, session_id))
    row = cur.fetchone()
    return (row["session_id"], int(row["first_seq"])) if row else None


def hold_block(cur: Any, session_id: str, first_seq: int) -> Tuple[int, List[Tuple[PackedRow, str, Any, int]]]:
    """``(last_seq, [(event, id, created_at, history state)])`` of one block's text
    events, which stays a block until the transaction ends. Raises
    ``LockNotAvailable`` while another transaction unpacks or deletes it."""
    cur.execute(f"SELECT {_BLOCK_COLUMNS} FROM {BLOCKS} WHERE session_id = %s AND first_seq = %s FOR SHARE NOWAIT",
                (session_id, first_seq))
    stored = cur.fetchone()
    if stored is None:
        return first_seq - 1, []
    rows = (PackedRow(session_id, row) for row in _open(session_id, stored).rows(labels=TEXT_TYPES))
    return int(stored["last_seq"]), [(row, row.head[0], row.column(cur, "created_at"), row.head[5]) for row in rows]


# ─── Sync versions ───────────────────────────────────────────────────────────

@dataclass
class _Versions:
    """The sync versions of one block, by position. ``who`` is -1 for an event
    that was never published."""
    seqs: List[int]
    origins: List[str]
    who: List[int]
    clocks: List[int]
    #: Only where the stored hash is not the one the row gives.
    hashes: Dict[int, str] = field(default_factory=dict)

    def record(self, session_id: str, at: int) -> Optional[Dict[str, Any]]:
        """The ``sync_records`` row this stands for, without its content hash."""
        if self.who[at] < 0:
            return None
        return {"collection": COLLECTION, "record_id": f"{session_id}|{self.seqs[at]}", "clock": self.clocks[at],
                "origin_device_id": self.origins[self.who[at]], "deleted": False, "order_seq": self.seqs[at],
                "updated_at": None, "quorum_free_hash": None}


def _versions_digest(session_id: str, first_seq: int, last_seq: int, checksum: str, body: bytes) -> bytes:
    return hashlib.sha256(json.dumps([session_id, first_seq, last_seq, checksum]).encode() + body).digest()


def _encode_versions(session_id: str, checksum: str, versions: _Versions) -> Optional[bytes]:
    """The ``versions`` column: a digest, then the versions. A checksum of its
    own, because leaving a network forgets the versions and nothing else
    (:func:`forget_versions`). None when no event was ever published."""
    if not versions.origins:
        return None
    steps, clocks, clock = [], [], 0
    for at, seq in enumerate(versions.seqs):
        steps.append(seq - versions.seqs[at - 1] if at else 0)
        if versions.who[at] >= 0:
            clocks.append(versions.clocks[at] - clock)
            clock = versions.clocks[at]
    # Differences, not values: publishing gives consecutive events consecutive
    # clocks, so nearly all are 1 and compress to nothing.
    body = zlib.compress(json.dumps({"steps": steps, "origins": versions.origins, "who": versions.who,
                                     "clocks": clocks, "hashes": versions.hashes},
                                    separators=(",", ":")).encode(), 9)
    return _versions_digest(session_id, versions.seqs[0], versions.seqs[-1], checksum, body) + body


def _decode_versions(session_id: str, row: Mapping[str, Any]) -> Optional[_Versions]:
    if row["versions"] is None:
        return None
    raw = bytes(row["versions"])
    digest, body = raw[:32], raw[32:]
    where = _where(session_id, row)
    if _versions_digest(session_id, row["first_seq"], row["last_seq"], row["checksum"], body) != digest:
        raise DamagedBlockError(f"{where} is damaged: the checksum of its sync versions does not match")
    try:
        stored = json.loads(zlib.decompress(body))
        seqs, clocks, seq, clock = [], [], int(row["first_seq"]), 0
        steps = iter(stored["clocks"])
        for step, who in zip(stored["steps"], stored["who"], strict=True):
            seq += step
            seqs.append(seq)
            if who >= 0:
                clock += next(steps)
            clocks.append(clock)
        if len(seqs) != row["row_count"] or seqs[-1] != row["last_seq"]:
            raise ValueError("its sync versions do not match its range")
        return _Versions(seqs, stored["origins"], stored["who"], clocks,
                         {int(at): digest for at, digest in stored["hashes"].items()})
    except (zlib.error, ValueError, KeyError, IndexError, TypeError, StopIteration) as exc:
        raise DamagedBlockError(f"{where} is damaged: {type(exc).__name__}: {exc}") from exc


_VERSION_COLUMNS = "first_seq, last_seq, row_count, checksum, versions"


def _content_hash(row: Mapping[str, Any]) -> str:
    """What sync computes for this row, with the time in UTC so that it does not
    depend on the connection. A record hashed otherwise keeps its own hash."""
    from app.network import engine, policy

    coll = policy.collection(COLLECTION)
    return engine.content_hash(coll, engine.serialize_row(coll, row))


def _utc_row(row: PackedRow) -> Dict[str, Any]:
    stamp = row.head[_HEAD["created_at"]]
    values = {name: row.column(None, name) for name in COLUMNS if name != "created_at"}
    return {**values, "created_at": _UTC_EPOCH + timedelta(microseconds=stamp) if isinstance(stamp, int) else stamp}


_RECORD_COLUMNS = ("collection", "record_id", "clock", "origin_device_id", "content_hash", "deleted", "order_seq",
                   "updated_at", "quorum_free_hash")


def records(cur: Any, record_ids: Sequence[str], *, hashes: bool = True) -> Dict[str, Dict[str, Any]]:
    """The sync records of these events (``session_id|seq``), wherever they are.

    This is what every reader of event versions goes through
    (``app.db.network``). Without ``hashes`` a packed record has no
    ``content_hash`` and its event is not decompressed.
    """
    chats: Dict[str, Set[int]] = {}
    for record_id in record_ids:
        session_id, _, seq = record_id.rpartition("|")
        if session_id and seq.isdigit():
            chats.setdefault(session_id, set()).add(int(seq))
    if not record_ids:
        return {}
    blocks = " OR ".join(["(session_id = %s AND last_seq >= %s AND first_seq <= %s)"] * len(chats)) or "1 = 0"
    names = (*_RECORD_COLUMNS, "session_id", "first_seq", "last_seq", "row_count", "checksum", "versions")
    sql = (f"SELECT {', '.join(_RECORD_COLUMNS)}, NULL::text AS session_id, NULL::bigint AS first_seq, "
           "NULL::bigint AS last_seq, NULL::integer AS row_count, NULL::text AS checksum, NULL::bytea AS versions "
           f"FROM sync_records WHERE collection = %s AND record_id IN ({_marks(record_ids)}) "
           f"UNION ALL SELECT {', '.join(['NULL'] * len(_RECORD_COLUMNS))}, session_id, first_seq, last_seq, "
           f"row_count, checksum, versions FROM {BLOCKS} WHERE {blocks}")
    params = [COLLECTION, *record_ids]
    for session_id, seqs in chats.items():
        params += [session_id, min(seqs), max(seqs)]

    def once() -> Dict[str, Dict[str, Any]]:
        live: Dict[str, Dict[str, Any]] = {}
        stored = []
        for row in _fetch(cur, sql, params):
            values = dict(zip(names, row))
            if values["checksum"] is None:
                live[values["record_id"]] = {name: values[name] for name in _RECORD_COLUMNS}
            else:
                stored.append(values)
        found: Dict[str, Dict[str, Any]] = {}
        for block in stored:
            session_id = block["session_id"]
            wanted = {seq for seq in chats[session_id] if f"{session_id}|{seq}" not in live}
            found.update(_block_records(cur, session_id, block, wanted, hashes))
        return {**found, **live}

    return _again(once)


def _block_records(cur: Any, session_id: str, stored: Mapping[str, Any], seqs: Optional[Set[int]],
                   hashes: bool) -> Dict[str, Dict[str, Any]]:
    held = _decode_versions(session_id, stored)
    if held is None:
        return {}
    found = [(at, record) for at, seq in enumerate(held.seqs) if seqs is None or seq in seqs
             if (record := held.record(session_id, at)) is not None]
    if found and hashes:
        rows = list(_block(cur, session_id, stored["first_seq"], stored["checksum"]).rows())
        for at, record in found:
            # An empty hash is a stored one: its event must count as changed.
            record["content_hash"] = held.hashes[at] if at in held.hashes else _content_hash(
                _utc_row(PackedRow(session_id, rows[at])))
    return {record["record_id"]: record for _, record in found}


def packed_records(cur: Any, session_id: str) -> Dict[str, Dict[str, Any]]:
    """Every version held in the chat's blocks, without content hashes. A
    ``sync_records`` row overrides it, and the caller has to look there."""
    cur.execute(f"SELECT {_VERSION_COLUMNS} FROM {BLOCKS} WHERE session_id = %s ORDER BY first_seq", (session_id,))
    found: Dict[str, Dict[str, Any]] = {}
    for stored in cur.fetchall():
        found.update(_block_records(cur, session_id, stored, None, False))
    return found


def versions_after(cur: Any, after: Optional[str], limit: int) -> List[Dict[str, Any]]:
    """The first ``limit`` versions, rows and packed, whose record id follows
    ``after`` in the database's own order: what a state copy pages through.

    Only the database knows that order, so it does the comparing between
    chats. Within a chat the ids differ in their digits alone, which every
    collation orders as text. Several statements: the caller's transaction must
    be REPEATABLE READ, as a state copy's is.
    """
    if limit <= 0:
        return []
    past = " AND record_id > %s" if after is not None else ""
    past_params = (after,) if after is not None else ()
    cur.execute(f"SELECT * FROM sync_records WHERE collection = %s{past} ORDER BY record_id LIMIT %s",
                (COLLECTION, *past_params, limit))
    live = {row["record_id"]: dict(row) for row in cur.fetchall()}
    end = list(live)[-1] if len(live) == limit else None
    packed: Dict[str, Dict[str, Any]] = {}
    chat = None  # the lowest possible id of the last chat looked at
    while True:
        # The next chat whose ids can fall between ``after`` and ``end``.
        where, params = ["session_id || '|99999999999999999999' >= %s"], [after or ""]
        if chat is not None:
            where.append("session_id || '|0' > %s")
            params.append(chat)
        if end is not None:
            where.append("session_id || '|0' <= %s")
            params.append(end)
        cur.execute("SELECT session_id, session_id || '|0' AS low, session_id || '|0' > %s AS past "
                    f"FROM {BLOCKS} WHERE {' AND '.join(where)} ORDER BY session_id || '|0' LIMIT 1",
                    (after or "", *params))
        row = cur.fetchone()
        if row is None:
            break
        chat, session_id = row["low"], row["session_id"]
        own = after is not None and after.rpartition("|")[0] == session_id
        held = {record_id: record for record_id, record in packed_records(cur, session_id).items()
                if not own or record_id > after}
        # Not this chat's own cursor, and yet not all past it: another collation
        # than "C" mixed the ids of two chats.
        ids = sorted(held)[:limit] if own or row["past"] else _in_order(cur, held, after, limit)
        packed.update((record_id, held[record_id]) for record_id in ids)
        if len(live) + len(packed) >= limit:
            end = _in_order(cur, {**packed, **live}, None, limit)[-1]
    merged = {**packed, **live}
    if not packed:
        return list(live.values())
    # No row read above is past the ``limit`` lowest, so none that overrides a
    # block was missed.
    return [merged[record_id] for record_id in _in_order(cur, merged, None, limit)]


def _in_order(cur: Any, record_ids: Iterable[str], after: Optional[str], limit: int) -> List[str]:
    ids = list(record_ids)
    if not _is_pg(cur):
        return sorted(record_id for record_id in ids if after is None or record_id > after)[:limit]
    past = " WHERE id > %s" if after is not None else ""
    cur.execute(f"SELECT id FROM unnest(%s::text[]) AS id{past} ORDER BY id LIMIT %s",
                (ids, *((after,) if after is not None else ()), limit))
    return [row["id"] for row in cur.fetchall()]


def forget_versions(cur: Any) -> None:
    """This worker leaves its network: no event has a version any more, neither
    in ``sync_records`` nor in a block.

    Packing and unpacking move versions between the two. The table lock waits
    for each move in progress (its row lock on a block, or its new block) and
    keeps the next one out until both are empty; readers go on. The caller holds
    network_state, so nobody publishes meanwhile.
    """
    if _is_pg(cur):
        cur.execute(f"LOCK TABLE {BLOCKS} IN EXCLUSIVE MODE")
    cur.execute("DELETE FROM sync_records WHERE collection = %s", (COLLECTION,))
    cur.execute(f"UPDATE {BLOCKS} SET versions = NULL WHERE versions IS NOT NULL")


# ─── Writing ─────────────────────────────────────────────────────────────────

def lock(cur: Any, session_id: str) -> None:
    """Hold the chat's counter row, against the packer and every other writer."""
    cur.execute("SELECT next_seq FROM session_event_counters WHERE session_id = %s FOR UPDATE", (session_id,))
    cur.fetchone()


def make_writable(cur: Any, session_id: str, *, low: Optional[int] = None, high: Optional[int] = None,
                  ids: Sequence[str] = ()) -> int:
    """Put back as rows, with their sync records, the blocks that overlap
    ``low`` to ``high`` or hold one of ``ids``; without any of them, all.
    Returns how many events that were. Call it, holding the counter row, before
    changing old events; it costs one small read when there is no block."""
    held = ranges(cur, session_id)
    if not held:
        return 0
    if low is None and high is None and not ids:
        chosen = {first for first, _ in held}
    else:
        chosen = set()
        if low is not None or high is not None:
            chosen = {first for first, last in held
                      if (low is None or last >= low) and (high is None or first <= high)}
        if ids:
            chosen |= set(packed_ids(cur, session_id, ids).values())
    if not chosen:
        return 0
    lock(cur, session_id)
    return sum(unpack(cur, session_id, first) for first in sorted(chosen))


def make_next_writable(cur: Any, session_id: str, seq: int) -> None:
    """Put back the block that holds event ``seq``, or the first one after it if
    ``seq`` is gone: the row a merged delta became part of. For an operation that
    is kept although its event is not written: retention drops one only while that
    row is a row. Hold the counter row."""
    if ranges(cur, session_id):
        for row in read(cur, session_id, ("seq",), after=seq - 1, limit=1):
            make_writable(cur, session_id, low=row["seq"], high=row["seq"])


def keep_ends_live(cur: Any, session_id: str) -> None:
    """After single rows were removed: make sure the rows of :data:`KEPT` are
    still rows, unpacking the block next to a missing one."""
    while held := ranges(cur, session_id):
        cur.execute(f"SELECT MIN(seq) AS low, MAX(seq) AS high FROM {ROWS} WHERE session_id = %s", (session_id,))
        ends = cur.fetchone()
        cur.execute(f"SELECT MIN(seq) AS seq FROM {ROWS} WHERE session_id = %s "
                    f"AND event_type NOT IN ({_marks(NOT_HISTORY)})", (session_id, *NOT_HISTORY))
        real = cur.fetchone()["seq"]
        if ends["high"] is None or ends["high"] < held[-1][1]:
            unpack(cur, session_id, held[-1][0])
        elif ends["low"] > held[0][0] or real is None or real > held[0][0]:
            unpack(cur, session_id, held[0][0])
        else:
            return


def delete(cur: Any, session_id: str, *, keep_versions: bool) -> int:
    """Remove a chat's whole log; returns how many events it held.

    ``keep_versions``: the events' sync records stay (put back from the blocks),
    as they do when the worker that owns the chat clears or deletes it; it
    retracts the events from them later. A mirror forgets both.

    A mirrored chat's tombstone comes here without the counter lock
    (``app/db/session_locks.py``). So the blocks are locked first: an unpack in
    progress is waited for and a later one finds nothing. Then the rows, which
    waits for a packing in progress, and then the blocks as they are by now.
    """
    cur.execute(f"SELECT first_seq FROM {BLOCKS} WHERE session_id = %s ORDER BY first_seq FOR UPDATE", (session_id,))
    cur.fetchall()
    # Rows in seq order, as compaction takes them (it deletes an earlier delta,
    # then updates the later survivor): a heap-order DELETE could deadlock it.
    cur.execute(f"SELECT seq FROM {ROWS} WHERE session_id = %s ORDER BY seq FOR UPDATE", (session_id,))
    cur.fetchall()
    cur.execute(f"SELECT {_VERSION_COLUMNS} FROM {BLOCKS} WHERE session_id = %s ORDER BY first_seq FOR UPDATE",
                (session_id,))
    blocks = cur.fetchall()
    # Deleting must work whatever a block is like, and one with a damaged range
    # has the guard refuse rows. With the flag the rows' search text stays too:
    # ``forget_events`` below removes it with that of the packed ones.
    with _moving(cur) if blocks else nullcontext():
        cur.execute(f"DELETE FROM {ROWS} WHERE session_id = %s RETURNING seq", (session_id,))
        seqs = [int(row["seq"]) for row in cur.fetchall()]
    removed = len(seqs)
    if blocks:
        for stored in blocks:
            removed += int(stored["row_count"])
            if keep_versions:
                try:
                    held = _decode_versions(session_id, stored)
                except DamagedBlockError as exc:
                    # Whatever may have been published must still be retracted.
                    # The oldest possible version stands for the lost one. With
                    # the events damaged too, every seq between the chat's ends
                    # stands for an event: retracting one that never was harms
                    # nobody.
                    logger.warning("Deleting chat %s: %s", session_id, exc)
                    lost = _event_seqs(cur, session_id, stored)
                    if lost is None:
                        lost = range(max(stored["first_seq"], min(seqs, default=1)),
                                     min(stored["last_seq"], max(seqs, default=0)) + 1)
                    who = [0] * len(lost)
                    held = _Versions(list(lost), [""], who, who)
                if held is not None:
                    # No content hash: its event is gone, and an event that takes
                    # the seq later must count as changed.
                    _put_versions(cur, [{**record, "content_hash": ""} for at in range(len(held.seqs))
                                        if (record := held.record(session_id, at)) is not None])
            else:
                _drop_block_records(cur, session_id, stored)
        cur.execute(f"DELETE FROM {BLOCKS} WHERE session_id = %s", (session_id,))
        from app.db import session_recall

        session_recall.forget_events(cur, session_id)
    forget_mark(cur, session_id)
    if not keep_versions:
        _drop_records(cur, session_id, seqs)
    return removed


def _drop_records(cur: Any, session_id: str, seqs: Sequence[int]) -> None:
    for start in range(0, len(seqs), _BATCH):
        part = seqs[start:start + _BATCH]
        cur.execute(f"DELETE FROM sync_records WHERE collection = %s AND record_id IN ({_marks(part)})",
                    (COLLECTION, *(f"{session_id}|{seq}" for seq in part)))


def _drop_block_records(cur: Any, session_id: str, stored: Mapping[str, Any]) -> None:
    """Forget the records that ``sync_records`` has of one block's events. What
    it has of a seq in the block's range without an event, the tombstone of one
    deleted earlier, is not theirs and stays."""
    seqs = _event_seqs(cur, session_id, stored)
    if seqs is None:
        # Which seqs had an event cannot be known. A live record in the range
        # is of one that was here; a tombstone more than likely is not.
        cur.execute("SELECT record_id FROM sync_records WHERE collection = %s AND NOT deleted "
                    "AND record_id LIKE %s ESCAPE '!'",
                    (COLLECTION, _like(session_id) + "|%"))
        seqs = [seq for row in cur.fetchall() if (seq := int(row["record_id"].rpartition("|")[2]))
                >= stored["first_seq"] and seq <= stored["last_seq"]]
    _drop_records(cur, session_id, seqs)


def _event_seqs(cur: Any, session_id: str, stored: Mapping[str, Any]) -> Optional[List[int]]:
    """The seqs of the events in one block, from its sync versions or the
    events; None when neither can be read."""
    try:
        if (held := _decode_versions(session_id, stored)) is not None:
            return held.seqs
    except DamagedBlockError:
        pass
    try:
        return [row.seq for row in _block(cur, session_id, stored["first_seq"], stored["checksum"]).rows()]
    except DamagedBlockError as exc:
        logger.warning("Deleting chat %s: %s", session_id, exc)
        return None


def drop_damaged(cur: Any, session_id: str) -> None:
    """Delete the chat's blocks that cannot be opened, and their search text.
    Only for a mirrored chat whose owner's whole log takes the place of this one
    in the same transaction. Hold the counter row."""
    from app.db import session_recall

    for first, last in ranges(cur, session_id):
        cur.execute(f"SELECT {_BLOCK_COLUMNS}, versions FROM {BLOCKS} WHERE session_id = %s AND first_seq = %s "
                    "FOR UPDATE", (session_id, first))
        stored = cur.fetchone()
        try:
            _open(session_id, stored)
            _decode_versions(session_id, stored)
        except DamagedBlockError:
            cur.execute(f"DELETE FROM {BLOCKS} WHERE session_id = %s AND first_seq = %s", (session_id, first))
            session_recall.forget_events(cur, session_id, (first, last))


def _put_versions(cur: Any, records: Iterable[Mapping[str, Any]]) -> None:
    """Packed versions as ``sync_records`` rows again; a row there stays."""
    columns = ("collection", "record_id", "clock", "origin_device_id", "content_hash", "deleted", "order_seq",
               "updated_at")
    now = datetime.now(timezone.utc).isoformat()
    values = [[record[name] for name in columns[:-1]] + [now] for record in records]
    for start in range(0, len(values), _BATCH):
        part = values[start:start + _BATCH]
        cur.execute(f"INSERT INTO sync_records ({', '.join(columns)}) VALUES "
                    + ", ".join([f"({_marks(columns)})"] * len(part))
                    + " ON CONFLICT (collection, record_id) DO NOTHING", [value for row in part for value in row])


# ─── Packing ─────────────────────────────────────────────────────────────────
#
# ``app.db.session_event_packing`` decides which chats, in which order and for how
# long. The steps of one block, each its own transaction: ``next_range`` reads,
# ``make_block`` compresses and verifies with no connection held,
# ``move_into_block`` moves. ``pack_chat`` runs them.

@dataclass(frozen=True)
class Range:
    """Consecutive rows that can become one block, and their versions."""
    session_id: str
    rows: Tuple[Row, ...]
    ids: Tuple[str, ...]
    spans: Tuple[Tuple[int, int], ...]
    versions: _Versions


@dataclass(frozen=True)
class NewBlock:
    block: event_blocks.Block
    id_hashes: bytes
    message_marks: str
    versions: Optional[bytes]


_FILL_ROWS = 400


def _in_use(cur: Any, session_id: str, cutoff: str) -> bool:
    """Whether the chat must stay as it is for now. ``cutoff`` is when it must
    have been idle since."""
    from app.core.config import settings

    cur.execute(
        "SELECT s.owner_device_id, s.instance_id FROM sessions s WHERE s.id = %s AND s.updated_at < %s "
        "AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.session_id = s.id AND r.state = 'active') "
        "AND NOT EXISTS (SELECT 1 FROM turns t WHERE t.session_id = s.id "
        "AND t.state IN ('queued', 'running', 'interrupting', 'draining')) "
        # A copy still arriving, a log waiting to be replaced by its owner's, or
        # a move being staged: all of these write old seqs.
        "AND NOT EXISTS (SELECT 1 FROM network_transcript_backfill b WHERE b.session_id = s.id AND NOT b.done) "
        "AND NOT EXISTS (SELECT 1 FROM network_transcript_repairs q WHERE q.session_id = s.id) "
        "AND NOT EXISTS (SELECT 1 FROM handoff_history_chunks h WHERE h.session_id = s.id)",
        (session_id, cutoff))
    row = cur.fetchone()
    if row is None:
        return True
    if not row["owner_device_id"] and (row["instance_id"] or settings.effective_instance_id) \
            != settings.effective_instance_id:
        return True  # Another install's chat, and nobody has said whose.
    if table_exists(cur, "session_recall_text"):
        # A long text whose search pieces are still to be cut from its row.
        cur.execute("SELECT 1 FROM session_recall_text WHERE source = 'e' AND session_id = %s AND part = -1 LIMIT 1",
                    (session_id,))
        if cur.fetchone() is not None:
            return True
    if _has_state(cur):
        cur.execute(f"SELECT 1 FROM {ROWS} WHERE session_id = %s AND {_STATE} = 1 LIMIT 1", (session_id,))
        if cur.fetchone() is not None:
            return True
    return False


def _bounds(cur: Any, session_id: str) -> Optional[Tuple[int, int]]:
    """The seqs strictly between which rows may be packed (:data:`KEPT`)."""
    cur.execute(f"SELECT (SELECT MIN(seq) FROM {ROWS} WHERE session_id = %s "
                f"AND event_type NOT IN ({_marks(NOT_HISTORY)})) AS low, "
                f"(SELECT MAX(seq) FROM {ROWS} WHERE session_id = %s) AS high",
                (session_id, *NOT_HISTORY, session_id))
    row = cur.fetchone()
    return None if row["low"] is None else (int(row["low"]), int(row["high"]))


def _counter_ahead(cur: Any, session_id: str, highest: int) -> bool:
    """An old import can have left a counter behind its log. It must never hand
    out a seq again, least of all one that is only in a block."""
    cur.execute("SELECT next_seq FROM session_event_counters WHERE session_id = %s", (session_id,))
    row = cur.fetchone()
    return row is not None and int(row["next_seq"]) >= highest


def _spans(rows: Iterable[Mapping[str, Any]], previous: int) -> List[Tuple[int, int]]:
    """The seqs each row stands for: its own, and those of the deltas merged into
    it. Their operations are dropped only while the row and its version prove the
    merge, and only the next row after a fragment can
    (``network._merged_into_later_row``). ``previous`` is the row before these."""
    from app.db.session_events import COMPACTABLE_DELTA_TYPES, MERGED_FROM_KEY, _merged_from

    spans = []
    for row in rows:
        seq, first = int(row["seq"]), None
        if row["event_type"] in COMPACTABLE_DELTA_TYPES and MERGED_FROM_KEY in row["body"]:
            first = _merged_from({"seq": seq, "payload": row["body"]})
        spans.append((max(first or seq, previous + 1), seq))
        previous = seq
    return spans


def _awaited(cur: Any, session_id: str, spans: Iterable[Tuple[int, int]]) -> List[int]:
    """The seqs in ``spans`` a retained operation still refers to, in order. Only
    what rows stand for is asked: any other operation without its event holds
    nothing back."""
    seqs = sorted({seq for first, last in spans for seq in range(first, last + 1)})
    found: List[int] = []
    for start in range(0, len(seqs), _BATCH):
        part = seqs[start:start + _BATCH]
        cur.execute(f"SELECT DISTINCT record_id FROM sync_ops WHERE collection = %s AND record_id IN ({_marks(part)})",
                    (COLLECTION, *(f"{session_id}|{seq}" for seq in part)))
        found += [int(row["record_id"].rpartition("|")[2]) for row in cur.fetchall()]
    return sorted(found)


def _stored_columns(cur: Any) -> str:
    state = _STATE if _has_state(cur) else f"0 AS {_STATE}"
    return ", ".join(name for name in COLUMNS if name != "payload") + f", {state}, CAST(payload AS TEXT) AS body"


def next_range(cur: Any, session_id: str, cutoff: str,
               after: int = 0) -> Tuple[Optional[Range], Optional[int], Optional[int]]:
    """``(range, where to go on, highest seq held back)``: the oldest rows past
    ``after`` that are worth a block. Without a place to go on, the chat is in use
    or nothing is left; it is always a row's seq. A row that must stay ends a
    range, and so does an existing block. Rows that a retained operation holds back
    are passed over, one read of them per call, so a caller can stop in between."""
    if not ready_to_pack(cur) or _in_use(cur, session_id, cutoff):
        return None, None, None
    bounds = _bounds(cur, session_id)
    if bounds is None or not _counter_ahead(cur, session_id, bounds[1]):
        return None, None, None
    after = max(after, bounds[0])
    held = ranges(cur, session_id)
    columns = _stored_columns(cur)
    rows: List[Dict[str, Any]] = []
    spans: List[Tuple[int, int]] = []
    size, stop, waits_for = 0, None, None
    before = after  # the row before those collected
    while stop is None and size < event_blocks.BLOCK_BYTES:
        # What the database sends is bounded by bytes: at most one row goes over.
        cur.execute("SELECT * FROM (SELECT ahead.*, SUM(octet_length(body)) OVER (ORDER BY seq "
                    "ROWS UNBOUNDED PRECEDING) - octet_length(body) AS before "
                    f"FROM (SELECT {columns} FROM {ROWS} WHERE session_id = %s AND seq > %s AND seq < %s "
                    "ORDER BY seq LIMIT %s) AS ahead) AS sized WHERE before < %s ORDER BY seq",
                    (session_id, after, bounds[1], _FILL_ROWS, event_blocks.BLOCK_BYTES - size))
        batch = [dict(row) for row in cur.fetchall()]
        if not batch:
            break
        covered = _spans(batch, after)
        awaited = _awaited(cur, session_id, covered)
        waits_for = max(awaited, default=waits_for)
        for row, (first, seq) in zip(batch, covered):
            if rows and any(rows[-1]["seq"] < start < seq for start, _ in held):
                stop = after  # A block lies between: this row begins the next range.
                break
            at = bisect_left(awaited, first)
            if at < len(awaited) and awaited[at] <= seq:
                if rows and size >= event_blocks.MIN_BLOCK_BYTES:
                    stop = seq
                    break
                rows, spans, size = [], [], 0
                before = after = seq
                continue
            rows.append(row)
            spans.append((first, seq))
            size += len(row["body"].encode("utf-8"))
            after = seq
            if size >= event_blocks.BLOCK_BYTES:
                stop = seq
                break
        if awaited and stop is None:
            # What has been collected since the last row held back is read again.
            rows, size, stop = [], 0, before
    if size < event_blocks.MIN_BLOCK_BYTES or not rows:
        return None, stop, waits_for
    return Range(session_id, tuple(_packed_row(row, row["body"]) for row in rows), tuple(row["id"] for row in rows),
                 tuple(spans), _versions_held(cur, session_id, [int(row["seq"]) for row in rows])), stop, waits_for


def _versions_held(cur: Any, session_id: str, seqs: List[int], *, take: bool = False) -> _Versions:
    """The versions of these events in ``sync_records``; ``take`` removes them.

    A record that a block could not give back exactly stays a row, and so
    overrides the block: a tombstone, or a position other than the seq."""
    held: Dict[int, Mapping[str, Any]] = {}
    verb = "DELETE FROM sync_records" if take else "SELECT {} FROM sync_records"
    names = "record_id, clock, origin_device_id, content_hash, order_seq"
    for start in range(0, len(seqs), _BATCH):
        part = seqs[start:start + _BATCH]
        cur.execute(verb.format(names) + f" WHERE collection = %s AND record_id IN ({_marks(part)}) "
                    "AND NOT deleted AND quorum_free_hash IS NULL AND origin_device_id <> '' "
                    "AND record_id = %s || '|' || CAST(order_seq AS TEXT)" + (f" RETURNING {names}" if take else ""),
                    (COLLECTION, *(f"{session_id}|{seq}" for seq in part), session_id))
        held.update((int(row["order_seq"]), row) for row in cur.fetchall())
    origins = sorted({row["origin_device_id"] for row in held.values()})
    index = {origin: at for at, origin in enumerate(origins)}
    clock, who, clocks, hashes = 0, [], [], {}
    for at, seq in enumerate(seqs):
        row = held.get(seq)
        who.append(-1 if row is None else index[row["origin_device_id"]])
        if row is not None:
            clock = int(row["clock"])
            hashes[at] = row["content_hash"]
        clocks.append(clock)
    return _Versions(list(seqs), origins, who, clocks, hashes)


def make_block(found: Range) -> NewBlock:
    """The block for a range, checked. Needs no database."""
    id_hashes = b"".join(sorted(map(_id_hash, found.ids)))
    marks = _message_marks(found.session_id, found.rows)
    beside = _beside(found.session_id, id_hashes, marks)
    where = f"chat {found.session_id}"
    block = event_blocks.verified(found.rows, where, beside)
    unusual = {at: digest for at, digest in found.versions.hashes.items()
               if digest != _content_hash(_utc_row(PackedRow(found.session_id, found.rows[at])))}
    kept = _Versions(found.versions.seqs, found.versions.origins, found.versions.who, found.versions.clocks, unusual)
    encoded = _encode_versions(found.session_id, block.checksum, kept)
    if _decode_versions(found.session_id, {"first_seq": block.first_seq, "last_seq": block.last_seq,
                                           "row_count": block.row_count, "checksum": block.checksum,
                                           "versions": encoded}) != (kept if encoded else None):
        raise PackMismatch(f"{where}: the sync versions do not decode to what was read")
    return NewBlock(block, id_hashes, marks, encoded)


def move_into_block(cur: Any, cutoff: str, found: Range, made: NewBlock) -> Packed:
    """Store the block and delete its rows and their sync records, in the
    caller's transaction, which must be a later one than read them.

    Only while the chat is still idle, and only if what the DELETEs remove is
    exactly what the block holds. Anything else raises, and the caller's
    rollback leaves everything as it was.
    """
    session_id, block = found.session_id, made.block
    cur.execute("SELECT next_seq FROM session_event_counters WHERE session_id = %s FOR UPDATE SKIP LOCKED",
                (session_id,))
    if cur.fetchone() is None or not ready_to_pack(cur) or _in_use(cur, session_id, cutoff):
        raise ChatInUse(session_id)
    bounds = _bounds(cur, session_id)
    if bounds is None or not bounds[0] < block.first_seq <= block.last_seq < bounds[1]:
        raise ChatInUse(session_id)
    seqs = [row.seq for row in found.rows]
    if _awaited(cur, session_id, found.spans) or not _counter_ahead(cur, session_id, bounds[1]):
        raise ChatInUse(session_id)
    with _moving(cur):
        cur.execute(
            f"INSERT INTO {BLOCKS} (session_id, first_seq, last_seq, row_count, types, raw_bytes, codec, checksum, "
            f"data, id_hashes, message_marks, versions, packed_at) VALUES ({_marks(range(13))}) "
            "RETURNING data, id_hashes, versions",
            (session_id, block.first_seq, block.last_seq, block.row_count, block.labels, block.raw_bytes, block.codec,
             block.checksum, block.data, made.id_hashes, made.message_marks, made.versions,
             datetime.now(timezone.utc)))
        stored = cur.fetchone()
        if [None if value is None else bytes(value) for value in
                (stored["data"], stored["id_hashes"], stored["versions"])] != [block.data, made.id_hashes, made.versions]:
            raise PackMismatch(f"chat {session_id}: the block stored is not the block made")
        size = "pg_column_size(payload)" if _is_pg(cur) else "octet_length(CAST(payload AS TEXT))"
        cur.execute(f"DELETE FROM {ROWS} WHERE session_id = %s AND seq >= %s AND seq <= %s "
                    f"RETURNING {_stored_columns(cur)}, {size} AS stored",
                    (session_id, block.first_seq, block.last_seq))
        removed = [dict(row) for row in cur.fetchall()]
    if not removed:  # Packed by another pass, or the chat was deleted.
        raise ChatInUse(session_id)
    if sorted(_packed_row(row, row["body"]) for row in removed) != list(found.rows):
        raise PackMismatch(f"chat {session_id}: its events changed while they were packed")
    if _versions_held(cur, session_id, seqs, take=True) != found.versions:
        raise PackMismatch(f"chat {session_id}: its sync versions changed while they were packed")
    return Packed(len(removed), sum(row["stored"] for row in removed),
                  len(block.data) + len(made.id_hashes) + len(made.versions or b""))


# Most idle chats keep a few rows that are never packed, so rows alone do not say
# whether there is work. A chat the packer is done with has a mark instead, and
# only its counter is compared with that: neither events nor versions are read.
_LOOKING = -1
#: A chat held back by an operation is looked at again after this time even if the
#: operation is still there: the last one of a stream can stay for good, and those
#: that held back other rows may be gone.
HELD_DAYS = 7


def unfinished(cur: Any, cutoff: str, after: str, through: Optional[str], limit: int) -> Tuple[List[str], Optional[str]]:
    """The chats idle since ``cutoff`` with something to look at, by id, and the
    id to continue after (None at the end).

    A chat is left out while its counter is what it was when the packer found
    nothing more in it. Whoever adds an old event without moving the counter, or
    puts a block back, removes the mark (:func:`forget_mark`). A chat whose rows a
    retained operation held back waits until the last of those is gone, or for
    :data:`HELD_DAYS`.
    """
    again = (datetime.now(timezone.utc) - timedelta(days=HELD_DAYS)).isoformat()
    end = " AND c.session_id <= %s" if through is not None else ""
    cur.execute(
        "SELECT c.session_id, "
        "CASE WHEN m.next_seq = c.next_seq AND m.looked_at >= %s THEN m.waits_for END AS waits_for "
        f"FROM session_event_counters c LEFT JOIN {MARKS} m ON m.session_id = c.session_id "
        "JOIN sessions s ON s.id = c.session_id "
        "WHERE (m.next_seq IS NULL OR m.next_seq <> c.next_seq OR m.waits_for IS NOT NULL) "
        f"AND s.updated_at < %s AND c.session_id > %s{end} ORDER BY c.session_id LIMIT %s",
        (again, cutoff, after, *((through,) if through is not None else ()), limit))
    rows = cur.fetchall()
    records = {f"{row['session_id']}|{row['waits_for']}" for row in rows if row["waits_for"] is not None}
    held: Set[str] = set()
    if records:
        cur.execute(f"SELECT DISTINCT record_id FROM sync_ops WHERE collection = %s AND record_id IN ({_marks(records)})",
                    (COLLECTION, *records))
        held = {row["record_id"] for row in cur.fetchall()}
    return ([row["session_id"] for row in rows if f"{row['session_id']}|{row['waits_for']}" not in held],
            rows[-1]["session_id"] if len(rows) == limit else None)


def forget_mark(cur: Any, session_id: str) -> None:
    """The packer must look at this chat again. Hold the counter row, unless the
    chat goes away."""
    cur.execute(f"DELETE FROM {MARKS} WHERE session_id = %s", (session_id,))


def _unhurried(cur: Any) -> None:
    """The commit need not wait for the disk: a lost mark costs one more look."""
    if _is_pg(cur):
        cur.execute("SET LOCAL synchronous_commit = off")


def _begin_look(cur: Any, session_id: str, cutoff: str) -> Optional[int]:
    """The chat's counter, or None while it is in use. The counter row's lock
    decides whether an unpack comes before this look or takes its mark away."""
    _unhurried(cur)
    cur.execute("SELECT next_seq FROM session_event_counters WHERE session_id = %s FOR UPDATE SKIP LOCKED",
                (session_id,))
    row = cur.fetchone()
    if row is None or _in_use(cur, session_id, cutoff):
        return None
    cur.execute(f"INSERT INTO {MARKS} (session_id, next_seq) VALUES (%s, %s) "
                "ON CONFLICT (session_id) DO UPDATE SET next_seq = EXCLUDED.next_seq, waits_for = NULL",
                (session_id, _LOOKING))
    return int(row["next_seq"])


def _finish_look(cur: Any, session_id: str, cutoff: str, next_seq: int, waits_for: Optional[int]) -> None:
    """Nothing more to pack in what the log held when its counter was ``next_seq``.
    Changes nothing when the mark of this look was removed meanwhile."""
    _unhurried(cur)
    if ready_to_pack(cur) and not _in_use(cur, session_id, cutoff):
        cur.execute(f"UPDATE {MARKS} SET next_seq = %s, waits_for = %s, looked_at = %s WHERE session_id = %s",
                    (next_seq, waits_for, datetime.now(timezone.utc).isoformat(), session_id))


def pack_chat(session_id: str, cutoff: str, pace: event_blocks.Pace, packed: Dict[str, int]) -> bool:
    """Pack what can be packed of one chat, idle since ``cutoff``. Adds to the
    counts in ``packed`` (see ``event_blocks.pack_log``). False when the pass
    ended first, or packing was turned off: the chat is to be continued."""
    from app.db.base import get_db
    from app.db.retention import set_timeout

    position = 0
    waits_for: Optional[int] = None
    begun: Optional[int] = None
    ended = False

    @contextmanager
    def transaction() -> Iterator[Any]:
        with get_db() as conn:
            cur = conn.cursor()
            set_timeout(cur)
            yield cur

    def step() -> Optional[Packed]:
        nonlocal position, waits_for, begun, ended
        started = time.monotonic()
        if begun is None:
            with transaction() as cur:
                begun = _begin_look(cur, session_id, cutoff)
            if begun is None:
                ended = True
                return None
        while not pace.over():
            with transaction() as cur:
                found, position_next, highest = next_range(cur, session_id, cutoff, position)
            waits_for = max((seq for seq in (waits_for, highest) if seq is not None), default=None)
            if found is None:
                if position_next is not None:
                    position = position_next
                    continue
                with transaction() as cur:
                    _finish_look(cur, session_id, cutoff, begun, waits_for)
                ended = True
                pace.rest(time.monotonic() - started)
                return None
            made = make_block(found)
            with transaction() as cur:
                # The gate before the chat's counter: it is one row for the whole
                # worker, and holding it makes turning packing off wait for this.
                if not gate.open(cur):
                    return None
                moved = move_into_block(cur, cutoff, found, made)
            position = max(position_next or 0, made.block.last_seq)
            return moved
        return None

    failed = packed["failed"]
    in_use = event_blocks.pack_log(f"the display log of chat {session_id}", step, pace, packed)
    return ended or in_use or packed["failed"] > failed


def unpack(cur: Any, session_id: str, first_seq: int) -> int:
    """Put one block's rows and sync records back and drop it; returns how many
    rows. A ``sync_records`` row written since stays: it overrides the block.
    Raises one of :data:`BLOCK_ERRORS` when it cannot; the caller rolls back."""
    lock(cur, session_id)
    cur.execute(f"SELECT {_BLOCK_COLUMNS}, versions FROM {BLOCKS} WHERE session_id = %s AND first_seq = %s FOR UPDATE",
                (session_id, first_seq))
    stored = cur.fetchone()
    if stored is None:  # The chat was deleted, or another transaction unpacked it.
        return 0
    rows = list(_open(session_id, stored).rows())
    held = _block_records(cur, session_id, stored, None, True)
    with_state = _has_state(cur)
    names = [*(name for name in COLUMNS if name != "payload"), "payload", *([_STATE] if with_state else [])]
    marks = "(" + ", ".join("%s::jsonb" if name == "payload" else "%s" for name in names) + ")"
    returning = _stored_columns(cur)
    with _moving(cur):
        for start in range(0, len(rows), 200):
            part = rows[start:start + 200]
            values: List[Any] = []
            for row in (PackedRow(session_id, row) for row in part):
                stamp = row.head[_HEAD["created_at"]]
                values += [row.head[0], session_id, row.seq, row.head[1], row.head[2], row.event_type, row.head[3],
                           _UTC_EPOCH + timedelta(microseconds=stamp) if isinstance(stamp, int) else stamp,
                           row.payload_text, *([row.head[5]] if with_state else [])]
            cur.execute(f"INSERT INTO {ROWS} ({', '.join(names)}) VALUES {', '.join([marks] * len(part))} "
                        f"ON CONFLICT (id) DO NOTHING RETURNING {returning}", values)
            written = sorted(_packed_row(dict(row), row["body"]) for row in cur.fetchall())
            if len(written) < len(part):
                _refuse_taken_ids(cur, session_id, stored, part, written)
            if written != (part if with_state else [_without_state(row) for row in part]):
                raise PackMismatch(f"chat {session_id}: the rows written back differ from their block")
        _put_versions(cur, held.values())
        cur.execute(f"DELETE FROM {BLOCKS} WHERE session_id = %s AND first_seq = %s", (session_id, first_seq))
    forget_mark(cur, session_id)
    return len(rows)


def _refuse_taken_ids(cur: Any, session_id: str, stored: Mapping[str, Any], part: Sequence[Row],
                      written: Sequence[Row]) -> None:
    done = {row.seq for row in written}
    ids = [PackedRow(session_id, row).head[0] for row in part if row.seq not in done]
    cur.execute(f"SELECT id, session_id, seq FROM {ROWS} WHERE id IN ({_marks(ids)}) ORDER BY id LIMIT 1", ids)
    other = cur.fetchone()
    raise EventIdTaken(
        f"{_where(session_id, stored)} cannot be put back as rows: " + (
            f"its event {other['id']} has the same id as event {other['seq']} of chat {other['session_id']}. "
            "Delete one of the two chats" if other else "an event with one of its ids came and went. Try again"))


def unpack_all(progress: Optional[Callable[[int, int], None]] = None) -> Tuple[int, List[str]]:
    """Put every block back, each in its own transaction: ``(events restored,
    chats with a block that could not be)``. A second run takes up the rest."""
    from app.db.base import get_db

    with get_db() as conn:
        keys = block_keys(conn.cursor())
    restored, failed = 0, []
    for done, (session_id, first_seq) in enumerate(keys, start=1):
        try:
            with get_db() as conn:
                restored += unpack(conn.cursor(), session_id, first_seq)
        except BLOCK_ERRORS as exc:
            logger.error("A block stays packed: %s", exc)
            failed.append(session_id)
        if progress is not None:
            progress(done, len(keys))
    return restored, sorted(set(failed))


def _without_state(row: Row) -> Row:
    head, _, payload = row.text.partition("\n")
    return row._replace(text=json.dumps([*json.loads(head)[:5], 0], ensure_ascii=False, separators=(",", ":"))
                        + "\n" + payload)


def block_keys(cur: Any) -> List[Tuple[str, int]]:
    """``(session_id, first_seq)`` of every block, to unpack them all."""
    cur.execute(f"SELECT session_id, first_seq FROM {BLOCKS} ORDER BY session_id, first_seq")
    return [(row["session_id"], int(row["first_seq"])) for row in cur.fetchall()]


def packed_totals(cur: Any) -> Dict[str, int]:
    cur.execute(f"SELECT COUNT(*) AS blocks, COALESCE(SUM(row_count), 0) AS rows, "
                f"COALESCE(SUM(raw_bytes), 0) AS raw_bytes FROM {BLOCKS}")
    return {key: int(value) for key, value in cur.fetchone().items()}

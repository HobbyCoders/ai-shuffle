"""PgFluidStore — Postgres-backed implementation of fluid's SessionStore protocol.

Persists fluid's branching session node-tree and durable event log in the app's
PostgreSQL database (tables ``fluid_sessions`` / ``fluid_session_nodes`` /
``fluid_session_events``), giving native fluid sessions cross-restart
durability — resume, fork, and event replay all survive a process restart and
work from any app instance sharing the database.

Semantics mirror ``fluid.store.jsonl.JsonlStore`` with write-through mutations.
Native sessions cache the node tree for per-turn prompt building; delegated
CLIs own their context, so their stores keep only metadata and read durable
nodes on demand. Event replay uses a bounded tail cache. PostgreSQL reads and
writes ride ``run_sync`` so the event loop never blocks on the driver.

Event appends are idempotent per (session_id, seq), because fluid's EventBus
can replay a tail after reconnect and the store must not duplicate rows. The
event log's SQL lives in ``app.db.fluid_event_store``: an idle chat's old events
are packed into blocks, and every read and write has to cover both.

Each session has one writer at a time. Cancelling a task does not stop the
thread running its transaction, so a replaced engine's write can still commit
after its successor started. ``claim_session`` therefore bumps
``fluid_sessions.writer_generation``; that row update waits for any write already
in its transaction, and every later write checks its own generation in the same
transaction. A replaced store's writes are dropped without an error, because
its engine has not failed: it is simply no longer the one recording this session.
A store that never claimed (a reader, or a script) writes unchecked.
"""

from __future__ import annotations

import asyncio
import bisect
import collections
import heapq
import itertools
import json
import logging
import math
import re
import time
from contextlib import contextmanager
from datetime import datetime
from typing import Any, AsyncIterator, Dict, Iterable, Iterator, List, Optional

import psycopg2.errors
import psycopg2.extensions
from psycopg2.extras import Json

from app.core import api_user_scope, artifact_access
from app.db import fluid_event_store, session_event_store, session_recall
from app.db.async_database import run_maintenance, run_sync, run_event_write, sync_cancelled
from app.db.base import execute_savepoint, get_db, get_turn_db, get_event_db
from app.db.session_questions import ATTEMPT_NOTES, discards_attempt
from app.db.sql_timeouts import transcript_decode_timeouts

# Same Postgres-illegal code-point scrub the Claude session store applies at its
# own jsonb boundary — see the comment block above ``_PG_ILLEGAL_RE`` there for
# why NUL and lone surrogates have to go before an INSERT sees them.
from app.core.pg_session_store import _scrub_pg_illegal

# A model can paste a live DATABASE_URL (password included) into a code-mode
# cell (see app.core.scrub). Every string on its way into
# these two jsonb columns gets its URL-embedded passwords replaced with ``***``
# first. New rows only — existing rows are untouched by design.
from app.core.scrub import scrub_url_credentials

# Side-effect import: registers AI Shuffle's legacy ``SafetyWarning`` shape
# with fluid's event codec. Must precede any ``event_from_dict`` call, or
# sessions persisted before fluid stopped emitting that event fail to decode.
from app.core.provider import legacy_events as _legacy_events  # noqa: F401

from fluid.events.model import (
    BlockStart,
    BlockStop,
    Event,
    event_from_dict,
    event_to_dict,
)
from fluid.messages import Message
from fluid.messages.content import Text
from fluid.store.base import (
    RECONSTRUCTIBLE_EVENTS,
    SessionMeta,
    SessionNode,
    new_id,
    project_root_for,
)
from fluid.store.base import (
    HARNESS_NOTE_ROLE,
    RecallMessage,
    SessionSearchHit,
    SessionSearchHits,
    SessionSlice,
    SessionSummary,
    message_texts,
    recall_message,
    recall_role,
    same_project,
)

logger = logging.getLogger(__name__)

# Streamed output inside one model call. A write of only these commits without
# waiting for the disk (``base.skip_flush_wait``): the conversation node that
# follows does wait, and makes them durable with it. Not tool calls or Usage: this
# log is the only record of a call made from code mode, and spending limits read it.
_PROGRESS_EVENTS = (*RECONSTRUCTIBLE_EVENTS, BlockStart, BlockStop)


def _as_dict(value: Any) -> Dict[str, Any]:
    """jsonb columns arrive as dicts from psycopg2 but as JSON strings from the
    test shim's SQLite — normalize."""
    return value if isinstance(value, dict) else json.loads(value)


# ─── Sync DB primitives (run under run_sync) ─────────────────────────────────

# Inside the 60s connect budget, so a stuck writer fails the connect cleanly
# rather than leaving this update queued behind a caller that has gone.
_CLAIM_LOCK_TIMEOUT_MS = 15_000

# Waits between re-sends of a node or event append that PostgreSQL refused with a lock
# timeout (55P03). That is the server saying the whole transaction rolled back,
# so a re-send cannot duplicate anything, and each attempt re-checks the writer
# generation. The schedule is the event recorder's: about 43 s with a 5 s
# lock_timeout, longer than the server's 30 s statement limit lets one lock
# holder last. Before this, one ~25 s table lock ended every turn that saved a
# message during it.
_LOCK_RETRY_DELAYS_SECONDS = (0.1, 0.25, 0.5, 1.0, 2.0, 4.0)


class _ClaimAbandoned(Exception):
    """The connect waiting on a claim was cancelled, so the claim must not land."""


def _create_session_sync(meta: SessionMeta) -> int:
    """Create the row and return this store's generation for it.

    Losing a creation race is a takeover like any other, so the row's existing
    writer stops rather than sharing the session.
    """
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO fluid_sessions "
            "(session_id, head_node_id, created_at, cli_session_id, project_root) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (session_id) DO UPDATE "
            "SET writer_generation = fluid_sessions.writer_generation + 1 "
            "RETURNING writer_generation",
            (meta.session_id, meta.head_node_id, meta.created_at,
             meta.cli_session_id, meta.project_root),
        )
        return int(cur.fetchone()["writer_generation"])


def _claim_session_sync(session_id: str, *, stop: Any) -> Optional[int]:
    """Become the session's writer; None when there is no such session yet.

    The update waits out every write that holds the row, so all of the previous
    writer's commits are visible to whatever the caller reads next.
    """
    with get_turn_db() as conn:
        cur = conn.cursor()
        cur.execute(f"SET LOCAL lock_timeout = '{_CLAIM_LOCK_TIMEOUT_MS}ms'")
        cur.execute(
            "UPDATE fluid_sessions SET writer_generation = writer_generation + 1 "
            "WHERE session_id = %s RETURNING writer_generation", (session_id,),
        )
        row = cur.fetchone()
        # A generation nobody will use would lock out a retry that claimed since.
        if stop.is_set():
            raise _ClaimAbandoned(session_id)
    return int(row["writer_generation"]) if row else None


def _load_session_sync(session_id: str, *, include_nodes: bool = True) -> Optional[Dict[str, Any]]:
    """Load metadata, optionally decoding the node tree off-loop."""
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT session_id, head_node_id, created_at, cli_session_id, "
            "project_root, cli_resume_recovery FROM fluid_sessions WHERE session_id = %s",
            (session_id,),
        )
        row = cur.fetchone()
        if row is None:
            return None
        fields = dict(row)
        fields["cli_resume_recovery"] = resume_recovery_from_column(
            fields.get("cli_resume_recovery")
        )
        meta = SessionMeta(**fields)
        if not include_nodes:
            return {"meta": meta, "nodes": {}, "node_sizes": {}}
        transcript_decode_timeouts(cur)
        nodes, sizes = {}, {}
        # A normal cursor buffers the entire raw transcript in libpq, even
        # when Python iterates it. Keep only a small server-cursor batch beside
        # the decoded tree. This whole read/decode already runs off-loop.
        with conn.cursor(name="fluid_resume_nodes") as stream:
            stream.itersize = 32
            stream.execute(
                "SELECT node_id, parent_id, ts, message FROM fluid_session_nodes "
                "WHERE session_id = %s", (session_id,),
            )
            for r in stream:
                node = SessionNode(
                    node_id=r["node_id"], parent_id=r["parent_id"], ts=r["ts"],
                    message=Message.from_dict(_as_dict(r["message"])),
                )
                nodes[node.node_id] = node
                sizes[node.node_id] = len(json.dumps(node.message.to_dict()))
    return {"meta": meta, "nodes": nodes, "node_sizes": sizes}


def _load_ancestors_sync(session_id: str, node_id: str) -> List[tuple]:
    """``(node, cached JSON size)`` for ``node_id`` and every ancestor, root-first.

    The on-demand read for nodes a live store evicted (``PgFluidStore.evict_prefix``):
    indexed ancestry only, decoded off-loop, never the session's other branches.
    Raises KeyError when the chain is not complete back to a root.
    """
    with get_db() as conn:
        cur = conn.cursor()
        _check_ancestry(cur, session_id, node_id)
        cur.execute(_ancestors_sql() + """
            SELECT n.node_id, n.parent_id, n.ts, n.message FROM ancestors a
            JOIN fluid_session_nodes n ON n.node_id = a.node_id AND n.session_id = %s
            ORDER BY a.depth DESC
        """, (session_id, node_id, session_id, session_id))
        rows = cur.fetchall()
    if not rows or rows[0]["parent_id"] is not None or rows[-1]["node_id"] != node_id:
        raise KeyError(node_id)
    out = []
    for r in rows:
        node = SessionNode(node_id=r["node_id"], parent_id=r["parent_id"], ts=r["ts"],
                           message=Message.from_dict(_as_dict(r["message"])))
        out.append((node, len(json.dumps(node.message.to_dict()))))
    return out


def _get_node_sync(session_id: str, node_id: str) -> Optional[SessionNode]:
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT node_id, parent_id, ts, message FROM fluid_session_nodes "
            "WHERE session_id = %s AND node_id = %s", (session_id, node_id),
        )
        row = cur.fetchone()
    return None if row is None else SessionNode(
        node_id=row["node_id"], parent_id=row["parent_id"], ts=row["ts"],
        message=Message.from_dict(_as_dict(row["message"])),
    )


# A delegated CLI owns the transcript. Keep only the host-pinned memory
# projection; never the surrounding owner prompt/tool payload. Overflow is
# conservative: the adapter re-sends a full snapshot on its next turn.
MEMORY_PATH_BYTES = 64 * 1024
# A root→leaf path this long is treated as a parent_id cycle, not a session
# (an ~880-turn session's whole tree is ~17k nodes). The in-memory walks raise
# TranscriptCycleError once a path outgrows the tree it walks; the recursive
# ancestry SQL stops at this depth, and _check_ancestry raises from one
# server-side MAX(depth) row before any caller fetches a message or id row.
MAX_PATH_DEPTH = 1_000_000


class TranscriptCycleError(RuntimeError):
    """A node's parent chain loops back on itself (corrupt or mis-seeded ids)."""

    def __init__(self, session_id: str, node_id: Optional[str]) -> None:
        super().__init__(
            f"fluid session {session_id}: the parent chain from node {node_id} "
            f"loops (a cycle in parent_id); refusing to walk it")
        self.session_id = session_id
        self.node_id = node_id


def _check_ancestry(cur: Any, session_id: str, node_id: Optional[str]) -> None:
    """Raise TranscriptCycleError when ``node_id``'s parent chain does not end.

    Runs the bounded CTE server-side and returns a single row, so a cycle
    costs MAX_PATH_DEPTH id tuples in the database's worktable, never the
    message rows (gigabytes) that a fetch over the same walk would buffer.
    """
    cur.execute(_ancestors_sql() + "SELECT MAX(depth) AS depth FROM ancestors",
                (session_id, node_id, session_id))
    row = cur.fetchone()
    if row is not None and row["depth"] is not None and row["depth"] >= MAX_PATH_DEPTH:
        raise TranscriptCycleError(session_id, node_id)


def _ancestors_sql() -> str:
    """Recursive ancestry of one node, bounded by MAX_PATH_DEPTH.

    The bound is what stops a parent_id cycle: without it the recursive CTE
    never terminates. A row at depth MAX_PATH_DEPTH means the chain did not
    end; callers run :func:`_check_ancestry` first, before fetching rows.
    """
    return f"""WITH RECURSIVE ancestors AS (
    SELECT node_id, parent_id, 0 AS depth FROM fluid_session_nodes
    WHERE session_id = %s AND node_id = %s
    UNION ALL
    SELECT n.node_id, n.parent_id, a.depth + 1 FROM fluid_session_nodes n
    JOIN ancestors a ON n.node_id = a.parent_id
    WHERE n.session_id = %s AND a.depth < {int(MAX_PATH_DEPTH)}
) """


def _memory_projection(nodes: Optional[List[SessionNode]], node: SessionNode) -> Optional[List[SessionNode]]:
    from app.core.memory_reminder import memory_blocks, newest_full_node

    message = node.message
    note = message.pinned_text() if message.role == "user" else ""
    if not note or not memory_blocks(note):
        return nodes
    if newest_full_node([node]):
        nodes = []
    if nodes is None:
        return None
    result = [*nodes, SessionNode(
        node_id=node.node_id, parent_id=node.parent_id, ts=node.ts,
        message=Message(role="user", content=[Text(text=note)], context_pin=(0, len(note))),
    )]
    return result if sum(len(n.message.text().encode("utf-8", "surrogatepass")) for n in result) <= MEMORY_PATH_BYTES else None


def _session_head_sync(session_id: str) -> Optional[str]:
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT head_node_id FROM fluid_sessions WHERE session_id = %s", (session_id,))
        row = cur.fetchone()
    if row is None:
        raise KeyError(session_id)
    return row["head_node_id"]


def _load_memory_path_sync(session_id: str, head: Optional[str]) -> Optional[List[SessionNode]]:
    """Cold/rewound path only: indexed ancestry IDs, memory candidates only.

    No off-path rows or assistant/tool messages are decoded. Walk candidates
    newest-first and stop at the newest provenance-marked full snapshot.
    Linear appends advance the bounded projection without this ancestry read.
    """
    from app.core.memory_reminder import newest_full_node

    if head is None:
        return []
    newest = []
    size = 0
    with get_db() as conn:
        cur = conn.cursor()
        _check_ancestry(cur, session_id, head)
        cur.execute(_ancestors_sql() + """
            SELECT n.node_id, n.parent_id, n.ts, n.message FROM ancestors a
            JOIN fluid_session_nodes n ON n.node_id = a.node_id AND n.session_id = %s
            WHERE n.message ->> 'role' = 'user' AND n.message -> 'context_pin' IS NOT NULL
              AND CAST(n.message AS TEXT) LIKE %s ORDER BY a.depth
        """, (session_id, head, session_id, session_id, '%# Memory%'))
        while (row := cur.fetchone()) is not None:
            node = SessionNode(node_id=row["node_id"], parent_id=row["parent_id"], ts=row["ts"],
                               message=Message.from_dict(_as_dict(row["message"])))
            projected = _memory_projection([], node)
            if projected is None:
                return None
            if not projected:
                continue
            size += len(projected[0].message.text().encode("utf-8"))
            if size > MEMORY_PATH_BYTES:
                return None
            newest.append(projected[0])
            if newest_full_node([node]):
                break
    return list(reversed(newest))


def _initial_task_sync(session_id: str, owner_ids: List[str]) -> str:
    from app.core.memory_reminder import initial_task_query

    if not owner_ids:
        return ""
    head = _session_head_sync(session_id)
    with get_db() as conn:
        cur = conn.cursor()
        _check_ancestry(cur, session_id, head)
        slots = ','.join(['%s'] * len(owner_ids))
        cur.execute(_ancestors_sql() + f"SELECT node_id FROM ancestors WHERE node_id IN ({slots}) "
                    "ORDER BY depth DESC", (session_id, head, session_id, *owner_ids))
        ids = [row["node_id"] for row in cur.fetchall()]
    for node_id in ids:
        node = _get_node_sync(session_id, node_id)
        if node is not None and (query := initial_task_query([node])):
            return query
    return ""


def _load_path_sync(session_id: str, leaf_node_id: Optional[str]) -> List[SessionNode]:
    # Rare delegated history reads (resume/reseed/fork), not the turn hot path.
    # Decode and walk off-loop; never publish this temporary tree to the cache.
    data = _load_session_sync(session_id)
    if data is None:
        raise KeyError(session_id)
    cursor = leaf_node_id or data["meta"].head_node_id
    path = []
    while cursor is not None:
        node = data["nodes"][cursor]
        path.append(node)
        if len(path) > len(data["nodes"]):  # a tree path visits a node once
            raise TranscriptCycleError(session_id, leaf_node_id)
        cursor = node.parent_id
    path.reverse()
    return path


def _events_since_sync(session_id: str, seq: int) -> List[Event]:
    # Compatibility API still returns the complete prefix, but libpq must not
    # retain another full-history JSON result while Python decodes that list.
    # Byte- and row-bounded pages, with connections released between pages.
    # New consumers should use iter_events/events_page instead.
    through = _last_event_seq_sync(session_id)
    events = []
    while seq < through:
        page = _events_page_sync(session_id, seq, through, PgFluidStore.EVENT_CACHE_LIMIT)
        if not page:
            break
        events.extend(page)
        seq = page[-1].seq
    return events


# Serialized JSON budget, not a Python heap limit. A single oversized event
# must still be returned so catch-up always makes progress.
EVENT_PAGE_BYTES = 8 * 1024 * 1024


def _events_page_sync(
    session_id: str, seq: int, through: int, limit: int,
    classes: Optional[tuple[str, ...]] = None,
) -> List[Event]:
    with get_db() as conn:
        rows = fluid_event_store.read_page(
            conn.cursor(), session_id, after=seq, through=through, limit=limit,
            max_bytes=EVENT_PAGE_BYTES, classes=classes)
    return [event_from_dict(r["event"]) for r in rows]


# Upper bound for an open-ended page (``seq`` is a PostgreSQL bigint).
_MAX_SEQ = 2**63 - 1


def _last_event_seq_sync(session_id: str) -> int:
    with get_db() as conn:
        return fluid_event_store.last_seq(conn.cursor(), session_id) or 0


def _writer_generations_sync(session_ids: List[str]) -> Dict[str, int]:
    placeholders = ", ".join(["%s"] * len(session_ids))
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT session_id, writer_generation FROM fluid_sessions "
            f"WHERE session_id IN ({placeholders})",
            tuple(session_ids),
        )
        return {row["session_id"]: int(row["writer_generation"]) for row in cur.fetchall()}


def _owner_check(generation: Optional[int]) -> tuple[str, tuple]:
    """The WHERE clause and parameters limiting an update to the current writer."""
    if generation is None:
        return "", ()
    return " AND writer_generation = %s", (generation,)


def _append_node_sync(
    session_id: str, node: SessionNode, *,
    measure_bytes: bool = True, generation: Optional[int] = None,
) -> Optional[int]:
    """Insert the node and advance the head in one transaction (JsonlStore
    parity: append implies head-move). None when another writer took over: the
    head is updated first so a refused node leaves nothing behind."""
    message = _scrub_pg_illegal(scrub_url_credentials(node.message.to_dict()))
    if node.message.context_pin is not None:
        # The privacy transforms can change lengths before or inside the
        # trusted range. Locate the transformed copy of that exact slice in
        # the transformed content, rather than persisting stale offsets.
        pinned = _scrub_pg_illegal(scrub_url_credentials(node.message.pinned_text()))
        message = Message.from_dict(message).pin_context(pinned).to_dict()
    with get_turn_db() as conn:
        cur = conn.cursor()
        check, params = _owner_check(generation)
        cur.execute(
            f"UPDATE fluid_sessions SET head_node_id = %s WHERE session_id = %s{check}",
            (node.node_id, session_id, *params),
        )
        if generation is not None and cur.rowcount == 0:
            return None
        cur.execute(
            "INSERT INTO fluid_session_nodes "
            "(session_id, node_id, parent_id, ts, message) "
            "VALUES (%s, %s, %s, %s, %s) "
            "ON CONFLICT (session_id, node_id) DO NOTHING",
            (session_id, node.node_id, node.parent_id, node.ts, Json(message)),
        )
    # Count raw cached payload off-loop as well as the SQL serialization. A
    # delegated metadata-only store needs neither the count nor another copy.
    return len(json.dumps(node.message.to_dict())) if measure_bytes else 0


def _set_head_sync(
    session_id: str, node_id: Optional[str], *, generation: Optional[int] = None,
) -> bool:
    check, params = _owner_check(generation)
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            f"UPDATE fluid_sessions SET head_node_id = %s WHERE session_id = %s{check}",
            (node_id, session_id, *params),
        )
        return generation is None or cur.rowcount > 0


def _set_cli_session_id_sync(
    session_id: str, cli_session_id: Optional[str], *, generation: Optional[int] = None,
) -> bool:
    check, params = _owner_check(generation)
    with get_turn_db() as conn:
        cur = conn.cursor()
        cur.execute(
            f"UPDATE fluid_sessions SET cli_session_id = %s WHERE session_id = %s{check}",
            (cli_session_id, session_id, *params),
        )
        return generation is None or cur.rowcount > 0


def resume_recovery_from_column(value: Any) -> Optional[Dict[str, Any]]:
    """``fluid_sessions.cli_resume_recovery`` as a dict; None for NULL or for
    anything that is not a JSON object with a handle."""
    if isinstance(value, (str, bytes)):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if not isinstance(value, dict) or not isinstance(value.get("handle"), str):
        return None
    return value


def _set_cli_resume_recovery_sync(
    session_id: str, recovery: Optional[Dict[str, Any]], *, generation: Optional[int] = None,
) -> bool:
    check, params = _owner_check(generation)
    with get_turn_db() as conn:
        cur = conn.cursor()
        cur.execute(
            f"UPDATE fluid_sessions SET cli_resume_recovery = %s WHERE session_id = %s{check}",
            (json.dumps(recovery) if recovery else None, session_id, *params),
        )
        return generation is None or cur.rowcount > 0


def _append_events_sync(
    session_id: str, events: List[Event], *, generation: Optional[int] = None,
) -> bool:
    """Commit the events; False when another writer took over and none were.

    ``FOR SHARE`` lets the session's event writes run side by side but makes a
    takeover wait for them. A share lock is also re-checked against a takeover
    it waited on, so this cannot see the generation that takeover replaced.
    """
    # One transaction for consecutive reconstructible deltas and their barrier.
    payloads = [(e.seq, _scrub_pg_illegal(scrub_url_credentials(event_to_dict(e))))
                for e in events]
    with get_event_db(progress=all(isinstance(e, _PROGRESS_EVENTS) for e in events)) as conn:
        cur = conn.cursor()
        if generation is not None:
            cur.execute(
                "SELECT 1 FROM fluid_sessions WHERE session_id = %s "
                "AND writer_generation = %s FOR SHARE",
                (session_id, generation),
            )
            if cur.fetchone() is None:
                return False
        # One statement per batch, not per event: a batch is mostly small deltas.
        taken = fluid_event_store.append(cur, session_id, payloads)
        if taken:
            for seq, payload in payloads:
                if seq in taken:
                    logger.warning(
                        "fluid event DROPPED by seq collision: session=%s seq=%s "
                        "type=%s (a row with that seq already exists)",
                        session_id, seq, payload.get("_cls"),
                    )
    return True


# ─── Cross-session search ────────────────────────────────────────────────────
#
# Two arms, because a session's text lives in one of two places depending on
# which leg wrote it: ``fluid_session_nodes`` holds the native node tree this
# store owns, ``session_store_entries`` holds the Claude-format (delegated)
# transcript. Both are swept in one connection and merged into one per-session
# accumulator.
#
# The SQL is only a PREFILTER — cheap ILIKE over the raw JSON to cut the rows
# the Python side has to parse. The substring test in ``_accumulate`` is the
# real match, which also makes ``%``/``_`` inside a user's term harmless: an
# over-wide LIKE just hands us rows that then fail the Python check.

# The prefilter is bounded by SESSIONS, not rows: a common term in thousands
# of newer rows must not push an older session's match out of the window.
_SEARCH_PREFILTER_SESSIONS = 200  # candidate sessions per arm, best match first
_SEARCH_ROWS_PER_SESSION = 20     # matching rows scored per candidate session
_SEARCH_TEXTS_PER_SESSION = 3  # matched texts kept per session (tool trims too)
_SEARCH_SESSION_CAP = 25       # sessions returned (``limit`` is a hint, not a promise)


def _shown(role: str, text: str, terms: Iterable[str] = ()) -> tuple:
    """(role, text) as another chat may read it: without the working record the app
    added to a user's message, which named the owner's private Agent and quoted it
    (#2339). Says so where nothing else, or none of the search ``terms``, is left.
    Scoring still counts the record: skipping it means reading every message with one."""
    from app.core.harness_reminders import strip_working_record

    shown = strip_working_record(text) if role == "user" else text
    if shown == text or (any(t in session_recall.searchable(shown) for t in terms) if terms else shown):
        return role, shown
    return HARNESS_NOTE_ROLE, "(only the working record the app added to this message; not shown)"


def _shown_message(message: RecallMessage) -> RecallMessage:
    message.role, message.text = _shown(message.role, message.text)
    return message


def _sse_entry_texts(entry: Dict[str, Any]) -> List[str]:
    """The Python twin of the ``sse_entry_text`` SQL function (app/db/database.py).

    Same rules, same skips — user/assistant only, no meta and no sidechain rows
    — so a search hit means the same thing whichever arm found it.
    """
    if entry.get("type") not in ("user", "assistant"):
        return []
    if entry.get("isMeta") or entry.get("isSidechain"):
        return []
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [
            str(block["text"])
            for block in content
            if isinstance(block, dict) and block.get("type") == "text" and block.get("text")
        ]
    return []


def _entry_ts(value: Any) -> float:
    """``created_at`` is a datetime under psycopg2 and a string under the shim."""
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _accumulate(
    acc: Dict[str, Dict[str, Any]],
    session_id: str,
    role: str,
    texts: List[str],
    ts: float,
    terms: List[str],
    finding: Optional[List[str]] = None,
    stop=None,
) -> None:
    """Score one row's texts into the per-session accumulator."""
    for text in texts:
        _score_text(acc, session_id, role, text, terms, finding, lambda _start: ts, stop=stop)


def _score_text(acc: Dict[str, Dict[str, Any]], session_id: str, role: str, text: str, terms: List[str],
                finding: Optional[List[str]], when, joins: Iterable[int] = (), stop=None) -> None:
    """Score one text (fluid's contract: score = total term hits, best = most
    terms in one passage, spread = how many characters that passage takes,
    last_ts = newest matched row). The texts kept are the ones with the best
    passages, the newest first among equals.

    ``when(start)`` gives the time of the passage at that character. ``stop()``
    may end the look through one huge text early.
    """
    lowered = session_recall.searchable(text)
    n_hit = sum(1 for t in terms if t in lowered)
    if not n_hit:
        return
    slot = acc.get(session_id)
    kept = slot["texts"] if slot else []  # best first: (terms, -characters, time) of the passage, role, text, time
    found, spread, start = 0, 0, 0
    if len(kept) < _SEARCH_TEXTS_PER_SESSION or n_hit >= kept[-1][0][0]:
        found, spread, start = session_recall.best_passage(lowered, terms, finding, joins, stop)
        if not found:
            return
    elif finding and not any(t in lowered for t in finding):
        return
    if slot is None:
        slot = acc[session_id] = {"score": 0, "last_ts": 0.0, "texts": []}
        kept = slot["texts"]
    ts = when(start)
    slot["score"] += n_hit
    slot["last_ts"] = max(slot["last_ts"], ts)
    if found:
        kept.append(((found, -spread, ts), role, text, ts))
        kept.sort(key=lambda t: t[0], reverse=True)
        del kept[_SEARCH_TEXTS_PER_SESSION:]


def _accumulate_events(acc: Dict[str, Dict[str, Any]], session_id: str, events: List[Dict[str, Any]],
                       terms: List[str], finding: List[str], stop=None) -> None:
    """Score the message these events of a remote chat hold. A word chooses the
    chat only when one event holds it whole: the index knows no other."""
    parts: Dict[int, List[tuple]] = {}
    for message in _fold_events(events, parts):
        starts, sources = zip(*parts.get(id(message)) or [(0, 0)])

        def when(start: int) -> float:
            event = events[sources[bisect.bisect_right(starts, start) - 1]]
            return _event_ts(_as_dict(event["payload"] or {}), event["created_at"])

        _score_text(acc, session_id, message.role, message.text, terms, finding, when, starts[1:], stop)


def _titles_for(cur, session_ids: List[str]) -> Dict[str, str]:
    """Session titles from the app's ``sessions`` table, keyed by recall id.

    ``sessions.sdk_session_id`` holds the store-side id for BOTH legs: the
    fluid ``ses_…`` id on native sessions and the Claude uuid on delegated ones.
    A session another worker runs has no store id here, so it is recalled by
    its app id — one lookup matches either.
    """
    ids = [sid for sid in session_ids if sid]
    if not ids:
        return {}
    placeholders = ", ".join(["%s"] * len(ids))
    cur.execute(
        f"SELECT id, sdk_session_id, title FROM sessions "
        f"WHERE sdk_session_id IN ({placeholders}) OR id IN ({placeholders})",
        ids + ids,
    )
    wanted = set(ids)
    titles: Dict[str, str] = {}
    for row in cur.fetchall():
        if not row.get("title"):
            continue
        for key in (row.get("sdk_session_id"), row.get("id")):
            if key in wanted:
                titles[key] = str(row["title"])
    return titles


def _roots_for(cur, session_ids: List[str]) -> Dict[str, str]:
    """Recorded project roots from ``fluid_sessions``, keyed by session id.

    Only native fluid sessions have a row here; Claude-transcript sessions come back
    absent, which SessionSearch reads as "unknown project" — never excluded.
    """
    ids = [sid for sid in session_ids if sid]
    if not ids:
        return {}
    placeholders = ", ".join(["%s"] * len(ids))
    cur.execute(
        f"SELECT session_id, project_root FROM fluid_sessions "
        f"WHERE session_id IN ({placeholders})",
        ids,
    )
    return {
        row["session_id"]: str(row["project_root"])
        for row in cur.fetchall()
        if row.get("project_root")
    }


# ─── Sessions another worker runs ────────────────────────────────────────────
#
# A chat another worker of the owner's network runs is mirrored here as a
# ``sessions`` row plus its ``session_events``. Ownership chooses the transcript
# for listing, search and recall: a different owner on an enrolled worker reads
# the event mirror under the app id, even when a moved chat retains its old
# local ``sdk_session_id`` and store rows. Local and unowned chats still read
# their store rows; unlinked store ids also keep their local recall.

_EVENT_TEXT_TYPES = ("message.user", "message.assistant", "assistant.text_delta")
_EVENT_VIEW_TYPES = _EVENT_TEXT_TYPES + ("tool.use", "tool.result")
# Rows that hold no words but end a message in ``_fold_events``: a new run, and a
# note that takes back what the model was writing.
_EVENT_BREAK_SQL = ("(event_type = 'turn.started' OR (event_type = 'system.note' "
                    f"AND payload->>'subtype' IN {ATTEMPT_NOTES}))")
# The rows ``_fold_events`` needs for a chat's words, and their payload: a tool call
# or result only parts the text around it, and holds most of a chat's bytes.
_EVENT_WORDS_SQL = f"(event_type IN {_EVENT_VIEW_TYPES} OR {_EVENT_BREAK_SQL})"
_EVENT_WORDS_PAYLOAD = "CASE WHEN event_type IN ('tool.use', 'tool.result') THEN NULL ELSE payload END AS payload"
_WORKER_ID_CHARS = 12


def _my_device_id() -> Optional[str]:
    """This worker's network device id; None when it is not enrolled."""
    try:
        from app.network import ownership

        return ownership.my_device_id()
    except Exception:  # noqa: BLE001 - no network context means no mirrors
        logger.debug("fluid_pg_store: device id unavailable", exc_info=True)
        return None


def _worker_name(device_id: Optional[str]) -> str:
    """The owning worker's name, else a short form of its device id."""
    from app.core.remote_task import worker_display_name

    name = worker_display_name(device_id)
    return name[:_WORKER_ID_CHARS] if name == device_id else name


def _uses_mirror(row: Optional[Dict[str, Any]], me: Optional[str]) -> bool:
    """Ownership, not a leftover local store id, decides the recall source."""
    owner = (row or {}).get("owner_device_id")
    return bool(me and owner and owner != me)


def _remote_sql(alias: str = "") -> str:
    """SQL prefilter for ``_uses_mirror`` (one ``%s``: the enrolled worker)."""
    return f"NULLIF({alias}owner_device_id, '') IS NOT NULL AND {alias}owner_device_id <> %s"


def _in(values: List[str]) -> str:
    return ", ".join(["%s"] * len(values))


def _event_ts(payload: Dict[str, Any], created_at: Any) -> float:
    stamp = payload.get("timestamp")
    return _entry_ts(stamp) if stamp else _entry_ts(created_at)


def _fold_events(rows: List[Dict[str, Any]],
                 parts_of: Optional[Dict[int, List[tuple]]] = None) -> List[RecallMessage]:
    """A session's ``session_events`` (oldest first) as RecallMessages.

    The same shape the store arms give: a user message; an assistant message
    whose text is its streamed deltas (or final text) joined, with one line
    per tool call; then a "user" message holding the tool results, as fluid
    records them. Thinking and everything that is not a message is skipped.

    ``parts_of`` receives, by ``id`` of each message with text, where the text of
    each row starts in it: (character, index in ``rows``).
    """
    from app.core.harness_reminders import strip_harness_reminders, strip_working_record
    from app.db.session_events import _parse_payload

    out: List[RecallMessage] = []
    # Joined at the end: growing one long message piece by piece recopies it.
    pieces: Dict[int, List[str]] = {}
    open_msg: Optional[RecallMessage] = None
    last_delta = False
    for index, row in enumerate(rows):
        etype = row["event_type"]
        payload = _parse_payload(row.get("payload"))
        ts = _event_ts(payload, row.get("created_at"))
        if etype == "message.user":
            if payload.get("not_sent"):  # Stopped before it ran; the model never saw it.
                continue
            text = strip_working_record(strip_harness_reminders(str(payload.get("content") or "")))
            out.append(RecallMessage(role="user", text=text, ts=ts))
            if parts_of is not None:
                parts_of[id(out[-1])] = [(0, index)]
            open_msg, last_delta = None, False
        elif etype == "turn.started" or discards_attempt(etype, payload):
            # What a cut-short attempt wrote stays findable, as the chat still shows
            # it, but as its own message: never joined to the next one's.
            open_msg, last_delta = None, False
        elif etype in ("assistant.text_delta", "message.assistant"):
            delta = etype == "assistant.text_delta"
            if not delta and payload.get("kind", "text") != "text":
                continue
            piece = str(payload.get("text" if delta else "content") or "")
            if not piece:
                continue
            if open_msg is None or open_msg.role != "assistant":
                open_msg = RecallMessage(role="assistant", ts=ts)
                out.append(open_msg)
                last_delta = False
            parts = pieces.setdefault(id(open_msg), [])
            if parts and not (delta and last_delta):
                parts.append("\n")
            if parts_of is not None:
                parts_of.setdefault(id(open_msg), []).append((len(parts), index))
            parts.append(piece)
            last_delta = delta
        elif etype == "tool.use":
            if open_msg is None or open_msg.role != "assistant":
                open_msg = RecallMessage(role="assistant", ts=ts)
                out.append(open_msg)
            try:
                arg = json.dumps(payload.get("input") or {}, ensure_ascii=False)
            except (TypeError, ValueError):
                arg = "…"
            open_msg.tools.append(
                _clip(f"{payload.get('name') or '?'}({arg})", _TOOL_LINE_CAP)
            )
            last_delta = False
        elif etype == "tool.result":
            if open_msg is None or open_msg.role != "user":
                open_msg = RecallMessage(role="user", ts=ts)
                out.append(open_msg)
            marker = "ERROR" if payload.get("is_error") else "->"
            preview = str(payload.get("content_preview") or "") or "(no text)"
            open_msg.tools.append(_clip(f"{marker} {preview}", _TOOL_LINE_CAP))
            last_delta = False
    for message in out:
        if id(message) in pieces:
            parts = pieces[id(message)]
            message.text = "".join(parts)
            if parts_of is not None:
                starts = [0, *itertools.accumulate(map(len, parts))]
                parts_of[id(message)] = [(starts[at], index) for at, index in parts_of[id(message)]]
    return out


# The notes among those rows (``_EVENT_BREAK_SQL``), for a read that also sees
# compressed blocks.
_EVENT_NOTES = session_event_store.Match(
    f"event_type <> 'system.note' OR payload->>'subtype' IN {ATTEMPT_NOTES}", (),
    lambda row: row.event_type != "system.note" or row.at(("subtype",)) in ATTEMPT_NOTES)


def _event_rows(cur, app_id: str, types, payload_of=None) -> List[Dict[str, Any]]:
    return session_event_store.read(cur, app_id, ("event_type", "payload", "created_at"),
                                    types=(*types, "turn.started", "system.note"), match=_EVENT_NOTES,
                                    payload_of=payload_of)


def _event_recall_rows(cur, app_id: str, types=_EVENT_VIEW_TYPES) -> List[RecallMessage]:
    return _fold_events(_event_rows(cur, app_id, types))


def _event_preview_sync(cur, app_id: str) -> tuple:
    """(last assistant text, message count) for a session another worker runs.

    Tool payloads are left out: the fold's message boundaries do not depend
    on them, and they are most of a session's bytes.
    """
    messages = _fold_events(_event_rows(cur, app_id, _EVENT_VIEW_TYPES, (*_EVENT_TEXT_TYPES, "system.note")))
    for message in reversed(messages):
        if message.role == "assistant" and message.text.strip():
            return _clip(message.text, _PREVIEW_CHARS), len(messages)
    return "", len(messages)


def _private_recall_ids(viewer: Optional[str]) -> set[str]:
    """Other chats cannot search or open the owner's Agent by either id."""
    if not viewer:
        return set()  # not a chat's recall tool
    from app.core import owner_agent
    from app.db import sessions

    private = owner_agent.private_conversation_ids()
    for sid, row in sessions.get_sessions_by_ids(list(private)).items():
        sdk = row.get("sdk_session_id")
        if viewer in (sid, sdk):
            private.discard(sid)
        elif sdk:
            private.add(sdk)
    return private


def _exclusion_ids(cur, session_id: Optional[str]) -> List[str]:
    """The calling session under every id recall may know it by."""
    if not session_id:
        return []
    cur.execute(
        "SELECT id, sdk_session_id FROM sessions WHERE id = %s OR sdk_session_id = %s",
        (session_id, session_id),
    )
    ids = {session_id}
    for row in cur.fetchall():
        ids.update(v for v in (row.get("id"), row.get("sdk_session_id")) if v)
    return sorted(ids)


def _hits_sql(column: str, n: int) -> str:
    """How many query terms one row's ``column`` contains (prefilter count)."""
    return " + ".join([f"(CASE WHEN {column} ILIKE %s THEN 1 ELSE 0 END)"] * n)


def _candidate_sessions(
    cur, source: str, source_params: List[Any], column: str, ts: str,
    where: str, where_params: List[Any], patterns: List[str], owner: str = "NULL",
) -> List[Dict[str, Any]]:
    """The arm's best ``_SEARCH_PREFILTER_SESSIONS`` sessions over ``source``:
    most terms in one row first, then the newest match."""
    any_term = " OR ".join([f"{column} ILIKE %s"] * len(patterns))
    cur.execute(
        "SELECT session_id, MAX(h) AS best, MAX(t) AS last, MAX(owner) AS owner FROM ("
        f"SELECT session_id, {ts} AS t, {_hits_sql(column, len(patterns))} AS h, "
        f"{owner} AS owner FROM {source} WHERE {where} AND ({any_term})"
        ") m GROUP BY session_id ORDER BY best DESC, last DESC "
        f"LIMIT {_SEARCH_PREFILTER_SESSIONS}",
        list(patterns) + list(source_params) + list(where_params) + list(patterns),
    )
    return [dict(r) for r in cur.fetchall()]


def _local_search_filter(where: str, me: Optional[str]) -> tuple[str, List[Any], str]:
    """Exclude moved store copies only once their event mirror exists.

    Materialize ownership once per arm, not an ever-growing Python id list
    repeated for each term. The single-column anti-join can hash both app and
    store ids, and runs before the candidate/row limits in either search path.
    """
    if not me:
        return "", [], where
    ctes = (
        "mirrored_sessions AS MATERIALIZED (SELECT s.id, s.sdk_session_id FROM sessions s "
        f"WHERE {_remote_sql('s.')} "
        "AND EXISTS (SELECT 1 FROM session_events e WHERE e.session_id = s.id)), "
        "mirrored_ids AS MATERIALIZED (SELECT id AS mirrored_id FROM mirrored_sessions "
        "UNION SELECT sdk_session_id FROM mirrored_sessions WHERE sdk_session_id IS NOT NULL), "
    )
    # NOT IN over the small materialized id set plans as one hashed subplan
    # probe per row. The equivalent NOT EXISTS became a nested-loop join
    # filter inside each per-term arm (rows x moved ids comparisons), which
    # roughly doubled a broad native search on a large install. Both sides
    # are NOT NULL (session_id columns; ids and non-null sdk ids), so the
    # NULL semantics of NOT IN cannot drop a row NOT EXISTS would keep.
    return ctes, [me], (
        f"{where} AND session_id NOT IN (SELECT mirrored_id FROM mirrored_ids)"
    )


def _top_rows(cur, table: str, column: str, ts: str, where: str, where_params: List[Any],
              select: str, patterns: List[str], me: Optional[str] = None) -> List[Dict[str, Any]]:
    """The strongest ``_SEARCH_ROWS_PER_SESSION`` rows of each of the arm's
    best ``_SEARCH_PREFILTER_SESSIONS`` sessions. Score the stored search text
    first, then fetch JSON only for the capped rows. Break session ties by
    session_id and row ties by the unique row key, independent of scan plan."""
    # Each term's index recheck already establishes one hit. Rechecking all
    # terms again in CASE expressions repeatedly detoasts/scans large rows
    # (including terms whose index did not select the row). UNION ALL retains
    # duplicate patterns and LIKE wildcards exactly as the old hit sum did.
    # Keep only row keys in the materialized CTE, never transcript bytes.
    from app.db.history_indexing import search_table
    search_source = search_table(cur, table)
    ctes, cte_params, where = _local_search_filter(where, me)
    key = "node_id" if table == "fluid_session_nodes" else "id"
    matches = " UNION ALL ".join(
        f"SELECT session_id, {key}, {ts} AS t, 1 AS h FROM {search_source} "
        f"WHERE {where} AND {column} ILIKE %s" for _ in patterns
    )
    if len(patterns) > 1:
        matches = (
            f"SELECT session_id, {key}, t, COUNT(*)::integer AS h FROM ({matches}) terms "
            f"GROUP BY session_id, {key}, t"
        )
    params = [p for pattern in patterns for p in [*where_params, pattern]]
    selected = ", ".join(f"d.{name.strip()}" for name in select.split(","))
    cur.execute(
        f"WITH {ctes}m AS ({matches}), "
        "s AS (SELECT session_id, MAX(h) AS best, MAX(t) AS last FROM m "
        f"GROUP BY session_id ORDER BY best DESC, last DESC, session_id LIMIT {_SEARCH_PREFILTER_SESSIONS}), "
        "r AS (SELECT m.*, ROW_NUMBER() OVER (PARTITION BY m.session_id "
        f"ORDER BY m.h DESC, m.t DESC, m.{key}) AS rn FROM m JOIN s ON s.session_id = m.session_id) "
        f"SELECT {selected} FROM r JOIN {table} d ON d.session_id = r.session_id "
        f"AND d.{key} = r.{key} WHERE rn <= {_SEARCH_ROWS_PER_SESSION} "
        f"ORDER BY r.session_id, r.h DESC, r.t DESC, r.{key}",
        cte_params + params,
    )
    return [dict(r) for r in cur.fetchall()]


# ─── Indexed recall over ``session_recall_text`` ─────────────────────────────
#
# Once app.db.session_recall reports its projection backfilled, every source is
# searched there instead: the lowercased text the Python scorer reads, in small
# inline pieces, so a trigram recheck no longer detoasts whole JSON messages.
# Patterns are escaped, making the prefilter an exact substring test of that text
# (a term longer than the pieces' overlap by its prefix, and one with accented,
# Greek or Cyrillic letters in every way this database may have stored them).
#
# What a search returns first is PROVEN, not guessed. Chats rank by ``_rank_key``:
# this project before the others, the most words in one passage, the fewest
# characters that passage takes, the newest. A passage counts only when it holds a
# word that chooses chats (``_finding_terms``). The search then
#
# 1. reads the newest slice of the table whole, which gives good chats to beat and
#    shows how common each word is;
# 2. looks up older pieces, but only those whose chat could still beat the
#    ``_SEARCH_PROVEN``-th best chat (``_word_groups`` says which those are);
# 3. reads and scores messages, most promising first, until no message left could
#    beat that chat either.
#
# The chat to beat is always a real one: its text was read and scored, this reader
# may see it, and it is in the project asked for. When the time runs out before
# the proof is complete, the answer is marked partial.

# The best chats that are certain; more when more are asked for. The rest of the
# ``_SEARCH_SESSION_CAP`` returned are the best that turned up on the way.
_SEARCH_PROVEN = 10
# Rows looked up in one statement. The next ones may turn out not to be needed.
_SEARCH_LOOKUP_ROWS = 20_000
# What an index lookup costs besides the rows it returns, in rows.
_SEARCH_SCAN_ROWS = 1_500
# Messages read and scored between two looks at the clock and the chat to beat.
_SEARCH_SCORE_ROWS = 100
# Remote chats whose messages are put together in one statement.
_SEARCH_JOIN_CHATS = 200
# Time for a whole indexed search. The first part finds pieces; what is left
# scores them, so a search that runs out of time still has an answer.
_SEARCH_SECONDS = 20.0
_SEARCH_FIND_SECONDS = 14.0

# Words found in most messages. Like one and two letter words, which no trigram
# index can look up, they count in a chat's score but choose no chat: reading every
# row that holds "the" was most of a search's time and told chats apart by nothing.
_COMMON_WORDS = frozenset("""
a about after again all also am an and any are as at back be because been before being but by
came can come could did do does doing done down each even every few first for from get go good
got had has have having he her here him his how i if in into is it its just know last let like
made make many may me more most much must my new no not now of off on one only or other our out
over own please same say see she should show so some such take tell than that the their them
then there these they thing this those through to too two under until up us use used very want
was way we well went were what when where which while who why will with without work would yes
yet you your
""".split())
# A pasted paragraph is looked up by its longest words; every word still scores.
_SEARCH_FIND_TERMS = 12
# Words that only score and are tested in SQL; any beyond count as always there.
_SEARCH_SCORING_TERMS = 12


def _finding_terms(terms: List[str], indexed=lambda _term: True) -> List[str]:
    """The words that choose chats; none when all are common or short. Words the
    index cannot look up do so only when there is no other."""
    words = {t for t in terms
             if t.strip("?!.,;:'\"()") not in _COMMON_WORDS and re.search(r"[^\W_]{3}", t)}
    return sorted(set(filter(indexed, words)) or words, key=lambda t: (-len(t), t))[:_SEARCH_FIND_TERMS]


class _SearchWords:
    """A search's words, and the best a passage could be that holds some of them.

    ``finding`` choose the chats. In a piece's ``hits`` they have the lowest bits,
    then come the words that only score; ``untested`` words have no bit.
    """

    def __init__(self, terms: List[str], forms: Optional[Dict[str, List[str]]] = None, same_length: bool = True):
        self.terms = [t for t in dict.fromkeys(terms) if t]
        tests = {t: session_recall.term_test(t, forms or {}, same_length) for t in self.terms}
        self.finding = _finding_terms(self.terms, lambda t: tests[t][2])
        # Only common or short words: nothing to look up, so they all choose, but
        # among the newest pieces only.
        self.newest_only = not self.finding
        self.finding = self.finding or self.terms[:_SEARCH_FIND_TERMS]
        self.scoring = [t for t in self.terms if t not in self.finding]
        tested = self.finding + self.scoring[:_SEARCH_SCORING_TERMS]
        self.untested = len(self.terms) - len(tested)
        self.tests = [tests[t][0] for t in tested]
        self.patterns = [tests[t][1] for t in tested]
        self.lengths = sorted(map(len, self.terms))

    def shortest(self, words: int) -> int:
        """No passage with this many words takes fewer characters: one of them is
        at least as long as the ``words``-th shortest, even when words overlap."""
        return self.lengths[min(words, len(self.lengths)) - 1]

    def promise(self, hits: int, before: int = 0, after: int = 0) -> tuple:
        """The best (-words, characters) of any passage that touches a piece with
        these ``hits`` and maybe the piece before or after it.

        No passage is longer than a piece, so it never touches three. One that no
        piece holds whole is longer than the pieces' overlap.
        """
        alone = min(len(self.terms), hits.bit_count() + self.untested)
        split = min(len(self.terms), max((hits | before).bit_count(), (hits | after).bit_count()) + self.untested)
        return min((-alone, self.shortest(alone)),
                   (-split, max(self.shortest(split), session_recall.CHUNK_OVERLAP + 1)))

    def needed(self, bucket: int, bar: Optional[tuple], since: Optional[float]) -> tuple:
        """How many finding words an unread passage needs for its chat to beat
        ``bar`` (a ``_rank_key``): when one piece holds it whole, and when it
        spans two. Unread pieces are older than ``since``, when that is given."""
        if bar is None or bucket < bar[0]:
            return 1, 1
        if bucket > bar[0]:
            return len(self.finding) + 1, len(self.finding) + 1
        words, chars, newest = -bar[1], bar[2], -bar[3]

        def need(least: int) -> int:
            tie = least < chars or (least == chars and (since is None or newest <= since))
            # The words that only score may all be there.
            return max(1, words + (not tie) - len(self.scoring))

        return need(self.shortest(words)), need(max(self.shortest(words), session_recall.CHUNK_OVERLAP + 1))


def _word_groups(left: List[int], whole: int, split: int, rows) -> List[tuple]:
    """The cheapest word groups that find every passage which holds ``whole`` of
    the ``left`` words in one piece, or ``split`` of them across two pieces.

    ``rows(group)`` says how many pieces hold all words of a group. Take the ``t``
    most common words out and look up every group of ``n`` others. A piece that no
    group finds then holds at most ``t + n - 1`` words, and two such pieces at most
    ``t + 2 * (n - 1)`` together, so ``t`` may be as large as keeps the first below
    ``whole`` and the second below ``split``.
    """
    rarest = sorted(left, key=lambda i: (rows((i,)), i))
    best: Optional[tuple] = None
    for n in (1, 2, 3):
        t = min(whole - n, split - 1 - 2 * (n - 1))
        if t < 0:
            break
        groups = list(itertools.combinations(sorted(rarest[:max(0, len(left) - t)]), n))
        cost = sum(rows(g) + _SEARCH_SCAN_ROWS * n for g in groups)
        if best is None or cost < best[0]:
            best = cost, groups
    return best[1] if best else []


# A row too long for its write to index has a marker instead of pieces until
# the background cuts it up, normally within a minute. Meanwhile its text is
# read and matched in full from the source table, as legacy recall did:
# newest markers first, up to this many characters per source and search.
_MARKER_CHARS = 4_000_000
_MARKER_TEXT = {
    session_recall.NATIVE: ("(SELECT recall_node_text(d.message) FROM fluid_session_nodes d "
                            "WHERE d.session_id = o.session_id AND d.node_id = o.row_key)"),
    session_recall.ENTRY: ("(SELECT recall_entry_text(d.entry) FROM session_store_entries d "
                           "WHERE d.id = o.row_key::bigint)"),
    session_recall.EVENT: "lower(o.raw)",
}


def _hits_sql_bits(body: str, words: _SearchWords) -> str:
    return " + ".join(f"(CASE WHEN {test.format(body)} THEN {1 << i} ELSE 0 END)" for i, test in enumerate(words.tests))


def _recall_matches(source: str, where: str, where_params: List[Any], words: _SearchWords,
                    table: str = "session_recall_text", *, since: Optional[float] = None,
                    groups: Optional[List[tuple]] = None) -> tuple:
    """SQL (and params) for a source's pieces holding any finding word: session_id,
    row_key, ts, their ``hits`` and those of the pieces before and after.

    With ``groups`` it finds, through the trigram index, the pieces that hold all
    words (by position) of some group; without, it reads everything ``since`` a time.
    """
    hits = _hits_sql_bits("body", words)
    finding = (1 << len(words.finding)) - 1
    narrow, params = "", [*words.patterns, source, *where_params]
    if groups:
        narrow = " AND (" + " OR ".join(
            "(" + " AND ".join(words.tests[i].format("body") for i in group) + ")" for group in groups) + ")"
        params += [words.patterns[i] for group in groups for i in group]
    elif since is not None:
        narrow = " AND ts >= %s"
        params.append(since)

    found = (f"SELECT session_id, row_key, part, ts, length(body) AS chars, {hits} AS hits FROM {table} "
             f"WHERE source = %s AND part >= 0{' AND ' + where if where else ''}{narrow}")
    if not groups:
        # OFFSET 0 keeps the words from being tested a second time in the filter. A
        # lookup needs no filter: its groups hold finding words only.
        found = f"SELECT * FROM ({found} OFFSET 0) f WHERE hits & {finding} <> 0"
    if len(words.patterns) == 1 or source == session_recall.EVENT:
        # Nothing to gain from the pieces next to it; events are joined by chat instead.
        return f"SELECT session_id, row_key, ts, hits, 0, 0 FROM ({found}) p", params

    def neighbour(name: str, part: str) -> str:
        return (f" LEFT JOIN LATERAL (SELECT {_hits_sql_bits('n.body', words)} AS hits FROM {session_recall.TABLE} n WHERE n.source = %s "
                f"AND n.session_id = p.session_id AND n.row_key = p.row_key AND n.part = {part}) {name} ON TRUE")

    # A part that is NULL ends the lookup before the index is read.
    sql = (f"SELECT p.session_id, p.row_key, p.ts, p.hits, COALESCE(a.hits, 0), COALESCE(b.hits, 0) FROM ({found}) p"
           + neighbour("a", "NULLIF(p.part, 0) - 1")
           + neighbour("b", f"CASE WHEN p.chars = {session_recall.CHUNK_CHARS} THEN p.part + 1 END"))
    return sql, [*params, *words.patterns, source, *words.patterns, source]


def _waiting_matches(source: str, where: str, where_params: List[Any], words: _SearchWords, table: str) -> tuple:
    """As ``_recall_matches``, for the rows still waiting to be cut into pieces.
    A row past the character budget comes back with NULL ``hits``: not read."""
    return (
        f"SELECT o.session_id, o.row_key, o.ts, CASE WHEN o.before < {_MARKER_CHARS} THEN "
        f"(SELECT {_hits_sql_bits('x.body', words)} FROM (SELECT {_MARKER_TEXT[source]} AS body OFFSET 0) x) END, 0, 0 "
        "FROM (SELECT session_id, row_key, ts, raw, "
        "SUM(chars) OVER (ORDER BY ts DESC, session_id, row_key) - chars AS before "
        f"FROM {table} WHERE source = %s AND part = {session_recall.PENDING}{' AND ' + where if where else ''}) o",
        [*words.patterns, source, *where_params],
    )


class _SearchClock:
    """Runs a search's statements inside one overall time limit.

    Each statement has its own short transaction: no connection is held while
    Python scores, and one cut off by the limit loses nothing read before it.
    """

    def __init__(self, seconds: float):
        self.deadline = time.monotonic() + seconds
        self.partial = False

    def over(self) -> bool:
        """Whether to stop now, which leaves the search partial."""
        if time.monotonic() >= self.deadline or sync_cancelled():
            self.partial = True
            return True
        return False

    def fetch(self, sql: str, params: List[Any], **settings: str) -> Optional[List[tuple]]:
        """The rows, or None when time ran out."""
        left = self.deadline - time.monotonic()
        if self.over() or left < 0.05:
            self.partial = True
            return None
        # JIT compiles hundreds of functions for these index-driven statements, for no
        # gain. The memory keeps sorts off disk without lowering an operator's setting.
        # Rows not in memory are read many at a time where the platform can (0 on Windows).
        # Parallel workers share a lookup's rows through /dev/shm, which Docker limits to
        # 64 MB: a broad search then failed with "No space left on device".
        settings = {"statement_timeout": f"{int(left * 1000)}ms", "jit": "off",
                    "max_parallel_workers_per_gather": "0", **settings}
        try:
            with get_db() as conn:
                # Plain tuples: a broad search reads tens of thousands of small rows.
                cur = conn.cursor(cursor_factory=psycopg2.extensions.cursor)
                cur.execute(
                    "SELECT set_config(k, v, true) FROM unnest(%s::text[], %s::text[]) s(k, v) UNION ALL "
                    "SELECT set_config('work_mem', '16MB', true) "
                    "WHERE pg_size_bytes(current_setting('work_mem')) < 16777216 UNION ALL "
                    "SELECT set_config('effective_io_concurrency', '200', true) "
                    "WHERE current_setting('effective_io_concurrency')::int BETWEEN 1 AND 199",
                    (list(settings), list(settings.values())))
                cur.execute(sql, params)
                rows = cur.fetchall()
                # COMMIT is a statement too. Cut off, it would leave the pool a
                # connection that psycopg2 takes for clean and PostgreSQL has aborted.
                cur.execute("SET LOCAL statement_timeout = DEFAULT")
                return rows
        except psycopg2.errors.QueryCanceled as exc:
            if "statement timeout" not in str(exc):
                raise
            self.partial = True
            return None


class _OutOfTime(Exception):
    """Time ran out inside a text whose result would only have been an extra."""


# Where a chat stands in the project asked for, best first; all alike without one.
_HERE, _UNKNOWN_PROJECT, _ELSEWHERE = 0, 1, 2


def _rank_key(bucket: int, slot: Dict[str, Any], session_id: str) -> tuple:
    """Sorts chats best first. The total of all matches is not part of it: it
    would take reading every message with one of the words."""
    (words, chars, ts), *_ = slot["texts"][0]
    return bucket, -words, -chars, -ts, session_id


class _FoundChats:
    """The chats scored so far, and which one a new chat has to beat: none, so that
    every match is read, where a piece does not have the length of its text."""

    def __init__(self, acc: Dict[str, Dict[str, Any]], wanted: int, bucket, readable):
        self.acc, self.wanted, self.bucket, self.readable = acc, wanted, bucket, readable
        self.same_length = True
        self.may: Dict[str, bool] = {}

    def best(self, count: int) -> List[tuple]:
        """The keys of the best chats this reader may see."""
        keys = sorted(_rank_key(self.bucket(sid), slot, sid) for sid, slot in self.acc.items())
        kept: List[tuple] = []
        for at in range(0, len(keys), count):
            some = keys[at:at + count]
            asked = [k[-1] for k in some if k[-1] not in self.may]
            if asked:
                may = self.readable(asked)
                self.may.update((sid, sid in may) for sid in asked)
            kept += [k for k in some if self.may[k[-1]]]
            if len(kept) >= count:
                break
        return kept[:count]

    def bar(self) -> Optional[tuple]:
        best = self.best(self.wanted) if self.same_length else []
        return best[-1] if len(best) == self.wanted else None


class _SearchArm:
    """The part of one source whose chats share a bucket."""

    def __init__(self, source: str, bucket: int, where: str, params: List[Any]):
        self.source, self.bucket, self.where, self.params = source, bucket, where, params
        # What the newest slice, ``share`` of all rows, held: finding words -> pieces.
        self.newest: collections.Counter = collections.Counter()
        self.share = 1.0
        self.done: set = set()  # word groups looked up
        self.tried = False  # groups that prove nothing yet, to raise the bar first

    def rows(self, group: tuple) -> float:
        return sum(n for hits, n in self.newest.items() if all(hits >> i & 1 for i in group)) / self.share

    def next_lookup(self, finding: int, whole: int, split: int) -> List[tuple]:
        """The next word groups to look up, rarest first; none when no unread
        piece can matter any more."""
        left = [i for i in range(finding) if (i,) not in self.done]
        if self.source == session_recall.EVENT:
            # A fragment with one whole word says nothing about the others, so every
            # word is needed, and none of them can raise the bar for the next.
            return [(i,) for i in left] if whole <= finding else []
        groups = [g for g in _word_groups(left, whole, split, self.rows) if g not in self.done]
        if not self.tried:
            self.tried = True
            if sum(map(self.rows, groups)) > _SEARCH_LOOKUP_ROWS:
                # Before many rows are read, the chats that hold two words are worth
                # finding: few rows, and they can make most others pointless.
                groups = [g for g in itertools.combinations(left, 2) if g not in groups] or groups
        batch: List[tuple] = []
        total = 0.0
        for group in sorted(groups, key=lambda g: (self.rows(g), g)):
            total += self.rows(group) + _SEARCH_SCAN_ROWS * len(group)
            if batch and total > _SEARCH_LOOKUP_ROWS:
                break
            batch.append(group)
        return batch


# The text events of remote chat ``c.sid`` and the number of the message that
# ``_fold_events`` puts each one in. Packed events come from the projection, and
# where their messages end from the block's marks: no block is opened. A packed
# question has a row for its text and one for its mark, with the same seq; the
# window counts rows with one seq together.
_FOLD_SQL = (
    "SELECT seq, asked, body, COUNT(*) FILTER (WHERE ends) OVER (ORDER BY seq) AS message FROM ("
    "SELECT seq, event_type = 'message.user' AS asked, CASE WHEN event_type NOT IN "
    f"{_EVENT_TEXT_TYPES} OR payload->'not_sent' = 'true'::jsonb THEN NULL "
    "ELSE recall_event_raw(event_type, payload) END AS body, "
    "(event_type = 'message.user' AND payload->'not_sent' IS DISTINCT FROM 'true'::jsonb) "
    "OR event_type IN ('turn.started', 'tool.result') OR (event_type = 'system.note' AND (payload->>'subtype' = 'attempt_discarded' "
    "OR payload #>> '{data,cause}' = 'connection_dropped')) AS ends "
    f"FROM session_events WHERE session_id = c.sid AND {_EVENT_WORDS_SQL} "
    "UNION ALL SELECT seq, event_type = 'message.user', raw, ends "
    f"FROM ({session_event_store.packed_text_sql('c.sid')}) packed) both_places"
)


def _remote_messages(sessions: List[str], words: _SearchWords) -> tuple:
    """SQL (and params) for the messages of remote chats that hold a finding word:
    session_id, first and last event, and their ``hits``.

    A streamed reply is stored in fragments that may cut any word in two, so what
    one fragment holds says little about its message. The words are tested on the
    joined text, which PostgreSQL makes much faster than Python.
    """
    finding = (1 << len(words.finding)) - 1
    return (
        # Chat by chat, each in its index order, rather than one sort of them all.
        f"SELECT c.sid, m.first, m.last, m.hits FROM unnest(%s::text[]) c(sid) CROSS JOIN LATERAL ("
        f"SELECT first, last, {_hits_sql_bits('body', words)} AS hits FROM ("
        "SELECT MIN(seq) AS first, MAX(seq) AS last, lower(string_agg(body, '' ORDER BY seq)) AS body "
        f"FROM ({_FOLD_SQL}) e WHERE body <> '' GROUP BY message, asked OFFSET 0) g OFFSET 0) m "
        f"WHERE m.hits & {finding} <> 0",
        [sessions, *words.patterns],
    )


class _IndexedSearch:
    """One search over the projection, scored into ``found``."""

    def __init__(self, words: _SearchWords, table: str, since: Optional[float], share: float, found: _FoundChats,
                 remote_chats: Iterable[str]):
        self.words, self.table, self.since, self.share, self.found = words, table, since, share, found
        self.remote_chats = set(remote_chats)
        self.clock = _SearchClock(_SEARCH_FIND_SECONDS)
        self.end = self.clock.deadline + _SEARCH_SECONDS - _SEARCH_FIND_SECONDS
        # Messages not scored yet, best promise first: (what its chat's key could be,
        # source, session_id, row_key or for a remote message its first and last event).
        self.waiting: List[tuple] = []
        # Remote chats with a finding word whose messages are not known yet, and the
        # most words one stored fragment of the chat holds.
        self.remote: Dict[str, int] = {}
        self.joined: set = set()  # remote chats whose messages are known
        self.scored: set = set()
        self.elsewhere: set = set()  # chats of other projects that may match; not read

    def _keep(self, source: str, rows: Iterable[tuple]) -> None:
        for sid, key, ts, hits, before, after in rows:
            bucket = self.found.bucket(sid)
            if bucket == _ELSEWHERE:
                if hits is not None:
                    self.elsewhere.add(sid)
                continue
            if hits is None:  # waiting to be indexed, and too much text to read now
                self.clock.partial = True
                continue
            if source == session_recall.EVENT:
                if sid not in self.joined:
                    self.remote[sid] = max(self.remote.get(sid, 0), hits.bit_count())
                continue
            heapq.heappush(self.waiting, ((bucket, *self.words.promise(hits, before, after), -ts), source, sid, key))

    def read_newest(self, source: str, arms: List[_SearchArm], where: str, params: List[Any]) -> None:
        sql, args = _recall_matches(source, where, params, self.words, self.table, since=self.since)
        finding = (1 << len(self.words.finding)) - 1
        rows = self.clock.fetch(sql, args, enable_seqscan="off", enable_indexscan="off") or []
        by_bucket = {arm.bucket: arm for arm in arms}
        for sid, _key, _ts, hits, _before, _after in rows:
            arm = by_bucket.get(self.found.bucket(sid))
            if arm:
                arm.newest[hits & finding] += 1
        for arm in arms:
            arm.share = self.share
        self._keep(source, rows)
        sql, args = _waiting_matches(source, where, params, self.words, self.table)
        self._keep(source, [r for r in self.clock.fetch(sql, args) or [] if r[3] is None or r[3] & finding])

    def look_up(self, arm: _SearchArm) -> bool:
        """Read the arm's next older pieces; False when there are none to read."""
        whole, split = self.words.needed(arm.bucket, self.found.bar(),
                                         None if arm.source == session_recall.EVENT else self.since)
        groups = arm.next_lookup(len(self.words.finding), whole, split)
        if not groups:
            return False
        if arm.source == session_recall.EVENT and sum(map(arm.rows, groups)) > _SEARCH_LOOKUP_ROWS:
            # Finding the fragments would take longer than joining every remote chat.
            arm.done.update(groups)
            for sid in self.remote_chats - self.joined:
                self.remote.setdefault(sid, 0)
            return True
        sql, args = _recall_matches(arm.source, arm.where, arm.params, self.words, self.table, groups=groups)
        # Only the trigram index can be meant: a word without statistics is taken for a rare one.
        rows = self.clock.fetch(sql, args, enable_seqscan="off")
        if rows is None:
            return False
        arm.done.update(groups)
        self._keep(arm.source, rows)
        return True

    def _join_remote(self) -> bool:
        """Find the messages of the next remote chats; False when time ran out."""
        chats = sorted(self.remote, key=lambda sid: (-self.remote[sid], sid))[:_SEARCH_JOIN_CHATS]
        rows = self.clock.fetch(*_remote_messages(chats, self.words))
        if rows is None:
            return False
        for sid in chats:
            del self.remote[sid]
        self.joined.update(chats)
        for sid, first, last, hits in rows:
            count = min(len(self.words.terms), hits.bit_count() + self.words.untested)
            # Its passage may carry the time of any of its events.
            promise = self.found.bucket(sid), -count, self.words.shortest(count), -math.inf
            heapq.heappush(self.waiting, (promise, session_recall.EVENT, sid, (first, last)))
        return True

    def score(self, rounds: Optional[int] = None) -> None:
        """Read and score the most promising messages until none left can beat the
        chat to beat, or for so many rounds."""
        most = len(self.words.terms)
        while rounds != 0:
            bar = self.found.bar()
            # Until its messages are known, a remote chat may hold every word.
            remote = self.remote and (bar is None or (
                self.found.bucket(next(iter(self.remote))), -most, self.words.shortest(most), -math.inf) <= bar[:4])
            if not remote and not (self.waiting and (bar is None or self.waiting[0][0] <= bar[:4])):
                return
            if self.clock.over() or (remote and not self._join_remote()):
                return
            batch: List[tuple] = []
            while self.waiting and len(batch) < _SEARCH_SCORE_ROWS and (bar is None or self.waiting[0][0] <= bar[:4]):
                batch.append(heapq.heappop(self.waiting))
            if not self._read(batch, self.clock.over):
                return
            rounds = None if rounds is None else rounds - 1

    def _read(self, batch: List[tuple], stop) -> bool:
        """Score these messages; False when time ran out. ``stop()`` may end the
        look through one text early."""
        picked: Dict[str, List[tuple]] = {}
        for _promise, *message in batch:
            if tuple(message) not in self.scored:
                self.scored.add(tuple(message))
                picked.setdefault(message[0], []).append((message[1], message[2]))
        acc, terms, finding = self.found.acc, self.words.terms, self.words.finding
        for source, messages in picked.items():
            keys = [[m[0] for m in messages], [m[1] for m in messages]]
            if source == session_recall.EVENT:
                wanted = [keys[0], *map(list, zip(*keys[1]))]
                these = "unnest(%s::text[], %s::bigint[], %s::bigint[]) WITH ORDINALITY w(sid, first, last, n) "
                rows = self.clock.fetch(
                    f"SELECT w.n, e.seq, e.event_type, {_EVENT_WORDS_PAYLOAD}, e.created_at "
                    f"FROM {these}"
                    "JOIN session_events e ON e.session_id = w.sid AND e.seq BETWEEN w.first AND w.last "
                    f"WHERE {_EVENT_WORDS_SQL} "
                    "UNION ALL SELECT w.n, p.seq, p.event_type, jsonb_build_object("
                    "CASE WHEN p.event_type = 'assistant.text_delta' THEN 'text' ELSE 'content' END, p.raw, "
                    f"'timestamp', p.stamp), to_timestamp(p.ts) FROM {these}"
                    f"CROSS JOIN LATERAL ({session_event_store.packed_text_sql('w.sid')}) p "
                    "WHERE p.raw IS NOT NULL AND p.seq BETWEEN w.first AND w.last ORDER BY 1, 2",
                    [*wanted, *wanted])
                if rows is None:
                    return False
                for n, events in itertools.groupby(rows, key=lambda row: row[0]):
                    events = [dict(zip(("seq", "event_type", "payload", "created_at"), row[1:])) for row in events]
                    _accumulate_events(acc, keys[0][n - 1], events, terms, finding, stop)
            elif source == session_recall.NATIVE:
                rows = self.clock.fetch(
                    "SELECT d.session_id, d.ts, d.message FROM unnest(%s::text[], %s::text[]) w(sid, k) "
                    "JOIN fluid_session_nodes d ON d.session_id = w.sid AND d.node_id = w.k", keys)
                if rows is None:
                    return False
                for sid, ts, message in rows:
                    message = _as_dict(message)
                    _accumulate(acc, sid, recall_role(message), message_texts(message), float(ts or 0.0), terms,
                                finding, stop)
            else:
                rows = self.clock.fetch(
                    "SELECT d.session_id, d.created_at, d.entry FROM unnest(%s::bigint[]) w(k) "
                    "JOIN session_store_entries d ON d.id = w.k", keys[1:])
                if rows is None:
                    return False
                for sid, created, entry in rows:
                    entry = _as_dict(entry)
                    _accumulate(acc, sid, str(entry.get("type") or "?"), _sse_entry_texts(entry), _entry_ts(created),
                                terms, finding, stop)
        return True

    def run(self, arms: List[_SearchArm]) -> None:
        """After ``read_newest``: find and score what could still rank."""
        self.score(rounds=2)
        open_arms = list(arms) if self.since is not None and not self.words.newest_only else []
        while open_arms:
            for arm in list(open_arms):
                if self.look_up(arm):
                    # Every lookup can raise what the next one has to beat.
                    self.score(rounds=2)
                else:
                    open_arms.remove(arm)
        self.clock.deadline = self.end
        self.score()
        self._fill()

    def _fill(self) -> None:
        """With time left, more matches of the best chats to show, and more chats
        after the certain ones. Neither changes which chats those are, and a text
        cut off by the time limit is left out."""
        def stop() -> bool:
            if self.clock.over():
                raise _OutOfTime
            return False

        partial = self.clock.partial
        best = {key[-1]: 0 for key in self.found.best(_SEARCH_SESSION_CAP)}
        spare = _SEARCH_SESSION_CAP - len(best)
        batch = []
        for entry in sorted(self.waiting):
            sid = entry[2]
            if sid not in best and spare > 0:
                best[sid] = 0
                spare -= 1
            if best.get(sid, _SEARCH_ROWS_PER_SESSION) < _SEARCH_ROWS_PER_SESSION:
                best[sid] += 1
                batch.append(entry)
        try:
            for at in range(0, len(batch), _SEARCH_SCORE_ROWS):
                if self.clock.over() or not self._read(batch[at:at + _SEARCH_SCORE_ROWS], stop):
                    break
        except _OutOfTime:
            pass
        self.clock.partial = partial


# How far a worker's ownership is inherited up its parent chain, as in
# api_user_scope._OWNER_DEPTH and artifact_access._CHAT_PARENT_DEPTH.
_SCOPE_DEPTH = 8
_KNOWN_PROVENANCE = ("(m.owner IS NOT NULL OR s.provenance_owner = 'install-admin' "
                     "OR s.provenance_owner LIKE 'account:_%%' OR s.provenance_owner LIKE 'paired:%%' "
                     "OR s.provenance_owner LIKE 'api_user:%%')")


def _scope_ids(cur, api_user_id: Optional[str], reader: Optional[Dict[str, Any]]) -> Optional[List[str]]:
    """Session ids (app and store) a scoped reader could possibly recall; None
    for the owner, who reads everything.

    A superset of what ``api_user_scope.visible_store_ids`` and
    ``artifact_access.readable_store_ids`` allow, which still decide every hit.
    It only spares the indexed search reading sessions this reader can never see.
    """
    if not api_user_id and reader is None:
        return None
    if reader is not None and not api_user_id and reader.get("owner_authority"):
        # The install owner's authority reads every chat without an API key,
        # plus its own account's chats.
        cur.execute(
            "SELECT s.id, s.sdk_session_id FROM sessions s "
            "LEFT JOIN mobile_tool_identity m ON m.session_id = s.id "
            "WHERE s.api_user_id IS NULL OR m.owner = %s OR s.provenance_owner = %s",
            (reader.get("owner"), reader.get("owner")),
        )
    else:
        if api_user_id:
            join, decided, match, params = "", "s.api_user_id IS NOT NULL", "s.api_user_id = %s", [api_user_id]
        else:
            join = "LEFT JOIN mobile_tool_identity m ON m.session_id = s.id"
            decided, match = _KNOWN_PROVENANCE, "(m.owner = %s OR s.provenance_owner = %s)"
            params = [reader.get("owner"), reader.get("owner")]
        # A worker without its own owner record belongs to its parent chat's.
        cur.execute(
            "WITH RECURSIVE w(id, sdk, at, depth) AS ("
            "SELECT id, sdk_session_id, id, 0 FROM sessions "
            "UNION ALL "
            f"SELECT w.id, w.sdk, s.parent_session_id, w.depth + 1 FROM w JOIN sessions s ON s.id = w.at {join} "
            f"WHERE NOT {decided} AND s.is_worker AND s.parent_session_id IS NOT NULL AND w.depth < {_SCOPE_DEPTH}) "
            f"SELECT w.id, w.sdk AS sdk_session_id FROM w JOIN sessions s ON s.id = w.at {join} WHERE {match}",
            params,
        )
    return sorted({sid for r in cur.fetchall() for sid in (r["id"], r["sdk_session_id"]) if sid})


class SessionSearchTimedOut(RuntimeError):
    """The search hit the statement time limit; the text says why and what to do."""


def _cancelled_reason(exc: BaseException, indexed: Optional[bool]) -> str:
    # Worded from what the search already knew: the database may be the slow
    # part, so explaining the failure must not query it again.
    if "statement timeout" not in str(exc):
        return "SessionSearch was cancelled before it finished. Try again."
    return _too_slow_reason(indexed)


def _too_slow_reason(indexed: Optional[bool]) -> str:
    if indexed is False:
        # Until the projection is backfilled (first start, or a rebuild)
        # search scans raw transcripts, which cannot finish in time on a
        # large history.
        return ("SessionSearch timed out: its search index is still being built, so search "
                "scans raw transcripts, which is too slow on a large history. Try again later.")
    return ("SessionSearch took too long and stopped before it found a match. Search again with "
            "fewer or rarer words, such as a file name, an error text or a number.")


def _search_sync(
    terms: List[str], limit: int, exclude_session_id: Optional[str], project: Optional[str] = None
) -> SessionSearchHits:
    path: Dict[str, bool] = {}
    try:
        hits = _run_search(terms, limit, exclude_session_id, path, project)
    except psycopg2.errors.QueryCanceled as exc:
        raise SessionSearchTimedOut(_cancelled_reason(exc, path.get("indexed"))) from exc
    if hits.partial:
        if not hits:
            raise SessionSearchTimedOut(_too_slow_reason(path.get("indexed")))
        logger.info("SessionSearch reached its time limit; returning %d chats found so far", len(hits))
    return hits


@contextmanager
def _keep_found(cur, path: Dict[str, bool]) -> Iterator[None]:
    """Let a time limit cut off the raw-transcript search without losing what an
    earlier arm found. Later arms are skipped: each may take the whole limit again."""
    execute_savepoint(cur, "SAVEPOINT session_search")
    try:
        yield
    except psycopg2.errors.QueryCanceled as exc:
        if "statement timeout" not in str(exc):
            raise
        execute_savepoint(cur, "ROLLBACK TO SAVEPOINT session_search")
        path["partial"] = True
    execute_savepoint(cur, "RELEASE SAVEPOINT session_search")


def _in_time(rows: Iterable[Any], clock: _SearchClock) -> Iterator[Any]:
    """The rows there is time to score; always the first, the best its query found."""
    for index, row in enumerate(rows):
        if index and clock.over():
            break
        yield row


def _raw_search(cur, terms: List[str], not_excluded: str, excluded: List[str], me: Optional[str],
                cached: bool, acc: Dict[str, Dict[str, Any]], clock: _SearchClock) -> Dict[str, str]:
    """The legacy raw-JSON queries, used until the projection is ready. No arm
    starts once ``clock`` ran out."""
    # Each local arm anti-joins moved chats with an existing event mirror
    # before ranking/caps. Until any events arrive, keep the local fallback.
    patterns = [f"%{t}%" for t in terms]
    # Arm A — this store's own native session node tree.
    rows = _top_rows(cur, "fluid_session_nodes", "recall_text" if cached else "message::text", "ts",
                     not_excluded, excluded, "session_id, ts, message", patterns, me)
    for row in _in_time(rows, clock):
        message = _as_dict(row["message"])
        _accumulate(acc, row["session_id"], recall_role(message),
                    message_texts(message), float(row["ts"] or 0.0), terms, stop=clock.over)
    if clock.over():
        return {}

    # Arm B — the Claude-format transcript (subpath IS NULL = the main
    # transcript; sidechain files live under a subpath and are not recall).
    rows = _top_rows(cur, "session_store_entries", "recall_text" if cached else "entry::text", "created_at",
                     f"subpath IS NULL AND {not_excluded}", excluded,
                     "session_id, created_at, entry", patterns, me)
    for row in _in_time(rows, clock):
        entry = _as_dict(row["entry"])
        _accumulate(acc, row["session_id"], str(entry.get("type") or "?"),
                    _sse_entry_texts(entry), _entry_ts(row["created_at"]), terms, stop=clock.over)

    # Arm C — sessions another worker runs, from their mirrored events.
    # A match inside one streamed delta selects the session; the whole
    # folded conversation is then scored, so a phrase split across
    # deltas still counts as one text.
    if not me or clock.over():
        return {}
    from app.db.history_indexing import search_table

    types = list(_EVENT_TEXT_TYPES)
    event_column = "recall_text" if cached else "payload"
    source = (
        f"(SELECT e.session_id, e.created_at, e.{event_column}, s.owner_device_id AS owner "
        f"FROM {search_table(cur, 'session_events', 'e')} JOIN sessions s ON s.id = e.session_id "
        f"WHERE {_remote_sql('s.')} "
        f"AND e.event_type IN ({_in(types)})) ev"
    )
    found = _candidate_sessions(
        cur, source, [me, *types], "recall_text" if cached else "payload::text", "created_at",
        not_excluded, excluded, patterns, owner="owner",
    )
    workers = {r["session_id"]: r["owner"] for r in found}
    # No table of search text yet, so the chats with packed messages are read one
    # by one, newest first, for as long as there is time.
    cur.execute(f"SELECT id, owner_device_id FROM sessions WHERE {_remote_sql()} AND {not_excluded.replace('session_id', 'id')} "
                "ORDER BY updated_at DESC", [me, *excluded])
    remote = {r["id"]: r["owner_device_id"] for r in cur.fetchall()}
    packed = set(session_event_store.chats_with(cur, list(remote), _EVENT_TEXT_TYPES))
    for sid in _in_time([sid for sid in remote if sid in packed], clock):
        try:
            rows = _event_rows(cur, sid, _EVENT_VIEW_TYPES, (*_EVENT_TEXT_TYPES, "system.note"))
        except session_event_store.DamagedBlockError as exc:
            session_event_store.leave_out(sid, "Searching", exc)
            continue
        for message in _fold_events(rows):
            _accumulate(acc, sid, message.role, [message.text], message.ts, terms, stop=clock.over)
        workers[sid] = remote[sid]
    found = [r for r in found if r["session_id"] not in packed]
    if not found:
        return workers
    cur.execute(
        f"SELECT session_id, event_type, {_EVENT_WORDS_PAYLOAD}, created_at FROM session_events "
        f"WHERE session_id IN ({_in([r['session_id'] for r in found])}) AND {_EVENT_WORDS_SQL} ORDER BY session_id, seq",
        [r["session_id"] for r in found],
    )
    by_session: Dict[str, List[Dict[str, Any]]] = {}
    for row in cur.fetchall():
        by_session.setdefault(row["session_id"], []).append(dict(row))
    for sid, rows in _in_time(by_session.items(), clock):
        for message in _fold_events(rows):
            _accumulate(acc, sid, message.role, [message.text], message.ts, terms, stop=clock.over)
    return workers


def _project_buckets(cur, project: str) -> tuple:
    """The recorded roots that are ``project``, and per native chat with a root
    whether it is one of them. SessionSearch ranks a chat without a root, which
    includes every other kind of chat, after this project's."""
    cur.execute("SELECT DISTINCT project_root FROM fluid_sessions WHERE project_root <> ''")
    roots = [r["project_root"] for r in cur.fetchall() if same_project(r["project_root"], project)]
    cur.execute("SELECT session_id, project_root = ANY(%s) AS here FROM fluid_sessions WHERE project_root <> ''", (roots,))
    return roots, {r["session_id"]: _HERE if r["here"] else _ELSEWHERE for r in cur.fetchall()}


def _search_projection(cur, words: _SearchWords, excluded: List[str], scope: Optional[List[str]], me: Optional[str],
                       project: Optional[str], found: _FoundChats, owners: Dict[str, str]) -> tuple:
    """The search over the projection and its arms, ready to run without ``cur``.
    Fills ``owners`` with the chats another worker runs (id to owner)."""
    from app.db.history_indexing import search_table

    where, params = "TRUE", []
    if excluded:
        where, params = "session_id <> ALL(%s)", [excluded]
    if scope is not None:
        # Chats this reader can never see would only cost time.
        where += " AND session_id = ANY(%s)"
        params.append(scope)
    if me:
        ctes, cte_params, _ = _local_search_filter("", me)
        cur.execute(f"WITH {ctes}ids AS (SELECT ARRAY_AGG(mirrored_id) AS ids FROM mirrored_ids) SELECT ids FROM ids",
                    cte_params)
        moved = cur.fetchone()["ids"]
        if moved:
            where += " AND session_id NOT IN (SELECT unnest(%s::text[]))"
            params.append(moved)
        cur.execute(f"SELECT id, owner_device_id FROM sessions WHERE {_remote_sql()}", (me,))
        allowed = set(scope) if scope is not None else None
        owners.update((r["id"], r["owner_device_id"]) for r in cur.fetchall()
                      if r["id"] not in excluded and (allowed is None or r["id"] in allowed))
    since, share = session_recall.newest_slice(cur)
    search = _IndexedSearch(words, search_table(cur, session_recall.TABLE), since, share, found, owners)
    if project:
        roots, buckets = _project_buckets(cur, project)
        found.bucket = lambda sid: buckets.get(sid, _UNKNOWN_PROJECT)
        rooted = "SELECT session_id FROM fluid_sessions WHERE project_root"
        native = [
            _SearchArm(session_recall.NATIVE, _HERE, f"{where} AND session_id IN ({rooted} = ANY(%s))", [*params, roots]),
            _SearchArm(session_recall.NATIVE, _UNKNOWN_PROJECT, f"{where} AND session_id NOT IN ({rooted} <> '')", params),
        ]
    else:
        native = [_SearchArm(session_recall.NATIVE, _HERE, where, params)]
    other = _UNKNOWN_PROJECT if project else _HERE
    sources = [(session_recall.NATIVE, native, where, params),
               (session_recall.ENTRY, [_SearchArm(session_recall.ENTRY, other, where, params)], where, params)]
    if owners:
        mine = "session_id = ANY(%s)", [sorted(owners)]
        sources.append((session_recall.EVENT, [_SearchArm(session_recall.EVENT, other, *mine)], *mine))
    return search, sources


def _run_search(terms: List[str], limit: int, exclude_session_id: Optional[str], path: Dict[str, bool],
                project: Optional[str] = None) -> SessionSearchHits:
    acc: Dict[str, Dict[str, Any]] = {}
    workers: Dict[str, str] = {}
    terms = [session_recall.searchable(t) for t in terms]
    me = _my_device_id()
    # An API key's session recalls only its own sessions; the owner, all. A
    # chat a member's device started recalls only what that device may read
    # over REST (#1897).
    api_user_id = api_user_scope.viewer_api_user_id(exclude_session_id)
    reader = artifact_access.chat_reader(exclude_session_id)
    private = _private_recall_ids(exclude_session_id)

    def readable(ids: List[str]) -> set:
        may = api_user_scope.visible_store_ids(ids, api_user_id) if api_user_id else set(ids)
        return may if reader is None else artifact_access.readable_store_ids(may, reader)

    wanted = min(max(_SEARCH_PROVEN, limit), _SEARCH_SESSION_CAP)
    found = _FoundChats(acc, wanted, lambda _sid: _HERE, readable)
    clock = _SearchClock(_SEARCH_SECONDS)
    search = None
    with get_db() as conn:
        cur = conn.cursor()
        from app.db.schema_postgres import session_recall_cache_ready

        # The maintained projection once backfilled; until then the legacy
        # raw-JSON queries (over the opt-in stored cache when present).
        path["indexed"] = indexed = bool(session_recall.ready(cur))
        excluded = _exclusion_ids(cur, exclude_session_id) + sorted(private)
        if indexed:
            scope = _scope_ids(cur, api_user_id, reader)
            forms, found.same_length = session_recall.stored_forms(cur, terms)
            words = _SearchWords(terms, forms, found.same_length)
            search, sources = _search_projection(cur, words, excluded, scope, me, project, found, workers)
        else:
            cached = session_recall_cache_ready(cur, legacy_only=True)
            if cached:
                # The background may drop the stored text as soon as the projection
                # is ready. With these locks it stays for this search, or it is gone
                # already and the second look says so.
                cur.execute("LOCK TABLE fluid_session_nodes, session_store_entries, session_events "
                            "IN ACCESS SHARE MODE")
                cached = session_recall_cache_ready(cur, legacy_only=True)
            if cached:
                # The heap can contain little but TOAST pointers. PG's default
                # per-tuple cost misses fetching/scanning the stored transcript,
                # making a selective GIN lookup look dearer than a full scan.
                # Price that work only in this recall transaction, without
                # disabling scans or lowering an operator's higher cost setting.
                cur.execute(
                    "SELECT set_config('cpu_tuple_cost', "
                    "GREATEST(current_setting('cpu_tuple_cost')::numeric, 0.05)::text, true)"
                )
            not_excluded = f"session_id NOT IN ({_in(excluded)})" if excluded else "TRUE"
            with _keep_found(cur, path):
                workers = _raw_search(cur, terms, not_excluded, excluded, me, cached, acc, clock)

    hits = SessionSearchHits()
    if search is not None:
        for source in sources:
            search.read_newest(*source)
        search.run([arm for _source, arms, *_ in sources for arm in arms])
        hits.partial = search.clock.partial
        hits.newest_only = words.newest_only and search.since is not None
        others = sorted(search.elsewhere)
        hits.elsewhere = any(readable(others[at:at + _SEARCH_PREFILTER_SESSIONS])
                             for at in range(0, len(others), _SEARCH_PREFILTER_SESSIONS))
        hits.elsewhere_newest_only = bool(project) and search.since is not None
    else:
        hits.partial = clock.partial or bool(path.get("partial"))
    for *_, sid in found.best(_SEARCH_SESSION_CAP):
        slot = acc[sid]
        (best, minus_spread, _time), *_ = slot["texts"][0]
        hits.append(SessionSearchHit(
            session_id=sid,
            score=slot["score"],
            last_ts=slot["last_ts"],
            texts=[_shown(role, text, terms) for _n, role, text, _ts in slot["texts"]],
            text_times=[ts for _n, _role, _text, ts in slot["texts"]],
            best=best,
            spread=-minus_spread,
        ))
    if hits:
        with get_db() as conn:
            cur = conn.cursor()
            ids = [h.session_id for h in hits]
            titles = _titles_for(cur, ids)
            roots = _roots_for(cur, ids)
        for hit in hits:
            hit.title = titles.get(hit.session_id)
            hit.project_root = roots.get(hit.session_id)
            if workers.get(hit.session_id):
                hit.worker = _worker_name(workers[hit.session_id])
    return hits


# ─── Recent-session listing + session viewing ────────────────────────────────
#
# The other two recall hooks (fluid's contract comment in store/base.py):
# ``recent_sessions`` backs SessionSearch's no-query listing, ``session_slice``
# backs SessionView. The ``sessions`` app table is the listing's spine — it is
# the one place both legs' sessions carry a title, a project, and a live
# status — while previews and message windows come from whichever transcript
# store the session actually wrote.

_RECENT_LIMIT_CAP = 25
# A member's chat lists what its device may read, so its listing pages
# through newer chats it may not; bounded so a long history stays cheap.
_READER_PAGE = 50
_READER_SCAN_CAP = 500
_PREVIEW_SCAN_ROWS = 25       # newest transcript rows scanned for a preview
_PREVIEW_CHARS = 120
_TOOL_LINE_CAP = 200


def _clip(text: str, cap: int) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= cap else flat[: cap - 1] + "…"


def _sse_recall_message(entry: Dict[str, Any], ts: float) -> Optional[RecallMessage]:
    """One Claude transcript entry as a RecallMessage, or None for non-messages.

    The Claude arm's twin of ``fluid.store.base.recall_message``: user/assistant
    entries only, sidechain and meta rows invisible, tool_use/tool_result
    blocks compacted to one line each.
    """
    etype = entry.get("type")
    if etype not in ("user", "assistant"):
        return None
    if entry.get("isMeta") or entry.get("isSidechain"):
        return None
    content = (entry.get("message") or {}).get("content")
    texts: List[str] = []
    tools: List[str] = []
    if isinstance(content, str):
        texts.append(content)
    elif isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text" and block.get("text"):
                texts.append(str(block["text"]))
            elif btype == "tool_use":
                try:
                    arg = json.dumps(block.get("input") or {}, ensure_ascii=False)
                except (TypeError, ValueError):
                    arg = "…"
                tools.append(_clip(f"{block.get('name', '?')}({arg})", _TOOL_LINE_CAP))
            elif btype == "tool_result":
                inner = block.get("content")
                if isinstance(inner, list):
                    inner_text = " ".join(
                        str(c.get("text", ""))
                        for c in inner
                        if isinstance(c, dict) and c.get("type") == "text" and c.get("text")
                    )
                else:
                    inner_text = str(inner or "")
                marker = "ERROR" if block.get("is_error") else "->"
                tools.append(_clip(f"{marker} {inner_text or '(no text)'}", _TOOL_LINE_CAP))
    if not texts and not tools:
        return None
    return RecallMessage(role=str(etype), text="\n".join(texts), tools=tools, ts=ts)


def _fluid_recall_rows(cur, session_id: str) -> Optional[List[RecallMessage]]:
    """The session's active fluid node path as RecallMessages, or None when the
    session is not a fluid one."""
    cur.execute(
        "SELECT head_node_id FROM fluid_sessions WHERE session_id = %s",
        (session_id,),
    )
    row = cur.fetchone()
    if row is None:
        return None
    cur.execute(
        "SELECT node_id, parent_id, ts, message FROM fluid_session_nodes "
        "WHERE session_id = %s",
        (session_id,),
    )
    nodes = {r["node_id"]: dict(r) for r in cur.fetchall()}
    path: List[Dict[str, Any]] = []
    cursor_id = row["head_node_id"]
    while cursor_id is not None:
        node = nodes.get(cursor_id)
        if node is None:
            break
        path.append(node)
        cursor_id = node["parent_id"]
    path.reverse()
    return [
        _shown_message(recall_message(_as_dict(r["message"]), ts=float(r["ts"] or 0.0)))
        for r in path
    ]


def _sse_recall_rows(cur, session_id: str) -> Optional[List[RecallMessage]]:
    """The session's Claude transcript as RecallMessages, or None when absent."""
    cur.execute(
        "SELECT entry, created_at FROM session_store_entries "
        "WHERE session_id = %s AND subpath IS NULL ORDER BY id",
        (session_id,),
    )
    rows = cur.fetchall()
    if not rows:
        return None
    out: List[RecallMessage] = []
    for r in rows:
        msg = _sse_recall_message(_as_dict(r["entry"]), _entry_ts(r["created_at"]))
        if msg is not None:
            out.append(_shown_message(msg))
    return out


def _preview_sync(cur, session_id: str) -> tuple:
    """(last assistant text, message count) for one listed session, cheaply.

    Scans only the newest ``_PREVIEW_SCAN_ROWS`` transcript rows — a listing
    never needs the whole session.
    """
    cur.execute(
        "SELECT COUNT(*) AS n FROM fluid_session_nodes WHERE session_id = %s",
        (session_id,),
    )
    fluid_count = int((cur.fetchone() or {}).get("n") or 0)
    if fluid_count:
        cur.execute(
            "SELECT message FROM fluid_session_nodes WHERE session_id = %s "
            f"ORDER BY ts DESC LIMIT {_PREVIEW_SCAN_ROWS}",
            (session_id,),
        )
        for row in cur.fetchall():
            message = _as_dict(row["message"])
            if message.get("role") != "assistant":
                continue
            texts = [
                str(b.get("text"))
                for b in message.get("content") or []
                if isinstance(b, dict) and b.get("kind") == "text" and b.get("text")
            ]
            if texts:
                return _clip(" ".join(texts), _PREVIEW_CHARS), fluid_count
        return "", fluid_count
    cur.execute(
        "SELECT COUNT(*) AS n FROM session_store_entries "
        "WHERE session_id = %s AND subpath IS NULL",
        (session_id,),
    )
    sse_count = int((cur.fetchone() or {}).get("n") or 0)
    if sse_count:
        cur.execute(
            "SELECT entry, created_at FROM session_store_entries "
            "WHERE session_id = %s AND subpath IS NULL "
            f"ORDER BY id DESC LIMIT {_PREVIEW_SCAN_ROWS}",
            (session_id,),
        )
        for row in cur.fetchall():
            entry = _as_dict(row["entry"])
            if entry.get("type") != "assistant":
                continue
            texts = _sse_entry_texts(entry)
            if texts:
                return _clip(" ".join(texts), _PREVIEW_CHARS), sse_count
    return "", sse_count


def _recent_sync(
    limit: int, exclude_session_id: Optional[str], project_id: Optional[str]
) -> List[SessionSummary]:
    limit = max(1, min(int(limit), _RECENT_LIMIT_CAP))
    api_user_id = api_user_scope.viewer_api_user_id(exclude_session_id)
    # A chat a member's device started lists only what that device may read
    # over REST (#1897); the rule needs the whole row.
    reader = artifact_access.chat_reader(exclude_session_id)
    me = _my_device_id()
    columns = "*" if reader is not None else "id, sdk_session_id, owner_device_id, title, updated_at"
    params: List[Any] = []
    listed = "sdk_session_id IS NOT NULL"
    if me:
        # ...and the sessions another of the owner's workers runs.
        listed = f"({listed} OR ({_remote_sql()}))"
        params.append(me)
    sql = (
        f"SELECT {columns} FROM sessions "
        f"WHERE {listed} "
        "AND COALESCE(hidden, FALSE) = FALSE "
        "AND COALESCE(status, 'active') <> 'failed'"
    )
    if project_id is not None:
        sql += " AND project_id = %s"
        params.append(project_id)
    if api_user_id:
        # (Workers are hidden, so the column alone is the key's listing.)
        sql += " AND api_user_id = %s"
        params.append(api_user_id)
    with get_db() as conn:
        excluded = _exclusion_ids(conn.cursor(), exclude_session_id)
    excluded.extend(_private_recall_ids(exclude_session_id))
    if excluded:
        sql += (
            f" AND id NOT IN ({_in(excluded)})"
            f" AND COALESCE(sdk_session_id, '') NOT IN ({_in(excluded)})"
        )
        params += excluded + excluded
    sql += " ORDER BY updated_at DESC LIMIT %s OFFSET %s"
    rows: List[Dict[str, Any]] = []
    page = limit if reader is None else _READER_PAGE
    offset = 0
    while True:
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute(sql, params + [page, offset])
            batch = [dict(r) for r in cur.fetchall()]
        rows += [r for r in batch
                 if artifact_access.chat_reader_may_read(reader, r)]
        offset += page
        if (reader is None or len(rows) >= limit or len(batch) < page
                or offset >= _READER_SCAN_CAP):
            break
    rows = rows[:limit]
    with get_db() as conn:
        cur = conn.cursor()
        roots = _roots_for(cur, [r["sdk_session_id"] for r in rows if r["sdk_session_id"]])
        out: List[SessionSummary] = []
        for row in rows:
            remote = _uses_mirror(row, me)
            store_id = row["id"] if remote else row["sdk_session_id"]
            try:
                preview, count = (
                    _event_preview_sync(cur, store_id) if remote
                    else _preview_sync(cur, store_id)
                )
            except session_event_store.DamagedBlockError as exc:
                session_event_store.leave_out(store_id, "Listing chats", exc)
                preview, count = "[This chat's stored log is damaged and cannot be read.]", 0
            out.append(SessionSummary(
                session_id=store_id,
                title=str(row["title"]) if row.get("title") else None,
                last_ts=_entry_ts(row.get("updated_at")),
                preview=preview,
                message_count=count,
                project_root=roots.get(store_id),
                worker=_worker_name(row.get("owner_device_id")) if remote else None,
            ))
    return out


def _resolve_recall_sync(cur, session_id: str):
    """(recall id, messages, sessions row, remote?) for either id, or None.

    Ownership wins over local store rows: a moved chat leaves its old store
    id on the source, but its current transcript is the same event mirror the
    web UI reads. Resolve both app and store ids before choosing the source.
    Unlinked store ids still read their local transcript as before.
    """
    cur.execute(
        "SELECT id, sdk_session_id, owner_device_id, title FROM sessions "
        "WHERE id = %s OR sdk_session_id = %s "
        "ORDER BY CASE WHEN id = %s THEN 0 ELSE 1 END LIMIT 1",
        (session_id, session_id, session_id),
    )
    row = cur.fetchone()
    row = dict(row) if row else None
    if _uses_mirror(row, _my_device_id()):
        return row["id"], _event_recall_rows(cur, row["id"]), row, True
    for arm in (_fluid_recall_rows, _sse_recall_rows):
        messages = arm(cur, session_id)
        if messages is not None:
            return session_id, messages, row, False
    if row and row.get("sdk_session_id"):
        for arm in (_fluid_recall_rows, _sse_recall_rows):
            messages = arm(cur, row["sdk_session_id"])
            if messages is not None:
                return row["sdk_session_id"], messages, row, False
    return None


def _slice_sync(
    session_id: str, start: int, count: int, viewer_session_id: Optional[str] = None,
) -> Optional[SessionSlice]:
    if session_id in _private_recall_ids(viewer_session_id):
        return None
    api_user_id = api_user_scope.viewer_api_user_id(viewer_session_id)
    if api_user_id and session_id not in api_user_scope.visible_store_ids(
        [session_id], api_user_id
    ):
        return None  # another principal's session reads as unknown
    # A member's device's chat opens only what that device may read (#1897).
    reader = artifact_access.chat_reader(viewer_session_id)
    if reader is not None and not artifact_access.readable_store_ids([session_id], reader):
        return None
    with get_db() as conn:
        cur = conn.cursor()
        resolved = _resolve_recall_sync(cur, session_id)
        if resolved is None:
            return None
        recall_id, messages, row, remote = resolved
        title = (row or {}).get("title") or _titles_for(cur, [recall_id]).get(recall_id)
    total = len(messages)
    count = max(1, int(count))
    first = max(0, total + start) if start < 0 else min(int(start), total)
    return SessionSlice(
        session_id=recall_id,
        total=total,
        start=first,
        messages=messages[first:first + count],
        title=str(title) if title else None,
        last_ts=max((m.ts for m in messages), default=0.0),
        worker=_worker_name(row.get("owner_device_id")) if remote else None,
    )


# ─── Async SessionStore ──────────────────────────────────────────────────────

class PgFluidStore:
    """fluid ``SessionStore`` over the app's PostgreSQL database."""

    EVENT_CACHE_LIMIT = 128
    EVENT_CACHE_BYTES = 8 * 1024 * 1024
    # Nothing reads these rows while a turn streams: the UI has its own log, and a
    # subscriber behind the bus ring flushes them first (``events_page``). So the
    # batch only bounds memory and what a crash loses from a reply it interrupted.
    STREAM_BATCH_LIMIT = 256
    STREAM_BATCH_BYTES = 256 * 1024
    STREAM_BATCH_SECONDS = 1.0

    def __init__(self, *, cache_nodes: bool = True) -> None:
        # Native prompt building needs the tree every turn. Delegated CLIs own
        # their context: retain metadata only, and read history on demand.
        self.cache_nodes = cache_nodes
        self._sessions: Dict[str, SessionMeta] = {}
        self._nodes: Dict[str, Dict[str, SessionNode]] = {}
        self._memory_paths: Dict[str, tuple[Optional[str], Optional[List[SessionNode]]]] = {}
        self._events: Dict[str, List[Event]] = {}
        self._event_floor: Dict[str, int] = {}
        self._event_bytes: Dict[str, int] = {}
        self._node_json_bytes: Dict[str, int] = {}
        self._node_sizes: Dict[str, Dict[str, int]] = {}
        self._pending_events: Dict[str, List[Event]] = {}
        self._pending_since: Dict[str, float] = {}
        self._pending_bytes: Dict[str, int] = {}
        # Native live-session window (see evict_prefix): the checkpoint end
        # the engine windowed at and the anchors kept before it, root-first
        # and ending with that node. Sessions that ever evicted read cache
        # misses back from the database instead of treating them as absent.
        self._windows: Dict[str, tuple[str, List[SessionNode]]] = {}
        self._evicted: set = set()
        self._loaded: set = set()
        self._load_lock = asyncio.Lock()
        self._event_lock = asyncio.Lock()
        # Handle writes are fire-and-forget tasks on separate threads. Keep them
        # in order: a refused --resume's erase must land before the new handle.
        self._handle_lock = asyncio.Lock()
        self._resume_trim_pending = False
        # The generation each claimed session is written under, and the sessions
        # another writer has since taken over (see the module docstring).
        self._generations: Dict[str, int] = {}
        self._replaced: set = set()
        # Claimed before their row existed, so nothing has been taken over yet.
        self._claim_when_found: set = set()

    async def claim_session(self, session_id: str) -> None:
        """Take the session over from any earlier writer, before reading it.

        Raises if the claim fails: carrying on could reuse numbers the previous
        writer has already issued. No session yet is fine, ``create_session``
        then records the generation of the row it creates.
        """
        generation = await run_maintenance(_claim_session_sync, session_id)
        if generation is None:
            self._claim_when_found.add(session_id)
        else:
            self._claim_when_found.discard(session_id)
            self._generations[session_id] = generation

    def abandon_writes(self) -> None:
        """Fence an evicted engine locally before admission can pass to its successor.

        Generations in the DB are positive. In-flight old writes still serialize
        with the next engine's claim on the same row; new writes cannot pass.
        """
        for session_id in self._generations:
            self._generations[session_id] = -1
            self._note_replaced(session_id)
        self._claim_when_found.clear()

    def claimed_generation(self, session_id: str) -> Optional[int]:
        """The generation this store writes the session under, once claimed."""
        return self._generations.get(session_id)

    def lost_ownership(self) -> bool:
        """Whether a write here was refused because another writer took over."""
        return bool(self._replaced)

    async def check_ownership(self) -> bool:
        """Whether another writer took over, including while nothing here wrote.

        A session row that has gone is not a takeover.
        """
        if self._generations:
            current = await run_sync(_writer_generations_sync, list(self._generations))
            for session_id, generation in self._generations.items():
                if current.get(session_id, generation) != generation:
                    self._note_replaced(session_id)
        return self.lost_ownership()

    def _note_replaced(self, session_id: str) -> None:
        if session_id not in self._replaced:
            self._replaced.add(session_id)
            logger.info("Session %s has a new writer; this engine's writes are ignored", session_id)
        self.discard_pending_events(session_id)

    async def _ensure_loaded(self, session_id: str) -> bool:
        # Another engine created the row after this store's claim found none.
        if session_id in self._claim_when_found:
            await self.claim_session(session_id)
        async with self._load_lock:
            if session_id in self._loaded:
                return session_id in self._sessions
            data = await run_sync(_load_session_sync, session_id, include_nodes=self.cache_nodes)
            # A failed read must be retryable; never publish a half-loaded cache.
            if data is not None:
                self._sessions[session_id] = data["meta"]
                self._nodes[session_id] = data["nodes"]
                self._node_sizes[session_id] = data["node_sizes"]
                self._node_json_bytes[session_id] = sum(data["node_sizes"].values())
                if self._node_json_bytes[session_id] >= 8 * 1024 * 1024:
                    self._resume_trim_pending = True
            self._loaded.add(session_id)
            return data is not None

    def _cache_node(self, session_id: str, node: SessionNode, size: int) -> None:
        nodes = self._nodes.setdefault(session_id, {})
        sizes = self._node_sizes.setdefault(session_id, {})
        delta = size - sizes.get(node.node_id, 0)
        self._node_json_bytes[session_id] = self._node_json_bytes.get(session_id, 0) + delta
        sizes[node.node_id] = size
        nodes[node.node_id] = node

    def cache_stats(self) -> Dict[str, int]:
        """Cheap diagnostics; JSON byte counts are captured at cache insertion.

        JSON's default ASCII escaping makes character count equal encoded bytes.
        This is payload size, not an RSS/heap estimate, and never logs content.
        """
        return dict(retained_nodes=sum(map(len, self._nodes.values())),
                    message_json_bytes=sum(self._node_json_bytes.values()),
                    event_cache_estimated_bytes=sum(self._event_bytes.values()),
                    windowed_sessions=len(self._windows))

    async def release_resume_memory(self) -> None:
        # Only a large cold load followed by actual prefix eviction qualifies.
        # The adapter calls this at the first live turn terminal, after the
        # full-path hydration's temporary lists have left the engine stack.
        if not self._resume_trim_pending or not self._windows:
            return
        self._resume_trim_pending = False
        from app.core.resume_memory import release_cold_resume_memory

        await release_cold_resume_memory()

    def _uncache_node(self, session_id: str, node_id: str) -> None:
        self._nodes.get(session_id, {}).pop(node_id, None)
        size = self._node_sizes.get(session_id, {}).pop(node_id, 0)
        if session_id in self._node_json_bytes:
            self._node_json_bytes[session_id] -= size

    def _cache_events(self, session_id: str, events: List[Event], floor: int) -> None:
        from fluid.events.bus import _retained_size

        # Keep a contiguous newest suffix. An oversized newest event means an
        # empty cache, not a hole that could silently omit it on reconnect.
        tail = []
        size = 0
        for event in reversed(events[-self.EVENT_CACHE_LIMIT:]):
            weight = _retained_size(event)
            if size + weight > self.EVENT_CACHE_BYTES:
                break
            tail.append(event)
            size += weight
        tail.reverse()
        self._events[session_id] = tail
        self._event_bytes[session_id] = size
        if len(tail) < len(events):
            floor = max(floor, tail[0].seq - 1 if tail else events[-1].seq)
        self._event_floor[session_id] = floor

    async def _write_pending(self, session_id: str, extra: Optional[Event] = None) -> None:
        # Accepted deltas remain retryable until the transaction acknowledges
        # them. The caller owns retrying an unacknowledged durable extra.
        events = list(self._pending_events.get(session_id, []))
        if extra is not None:
            events.append(extra)
        if not events:
            return
        # A lost commit acknowledgement can leave durable rows behind. Never
        # serve a pre-write cache after either success or an uncertain failure.
        self._events.pop(session_id, None)
        self._event_floor.pop(session_id, None)
        self._event_bytes.pop(session_id, None)
        # The caller holds the event lock, so later events wait behind a re-send
        # and the order stays.
        for delay in (*_LOCK_RETRY_DELAYS_SECONDS, None):
            try:
                accepted = await run_event_write(
                    _append_events_sync, session_id, events,
                    generation=self._generations.get(session_id),
                )
                break
            except psycopg2.errors.LockNotAvailable:
                if delay is None:
                    raise
                logger.warning(
                    "lock timeout saving %d event(s) of %s; rolled back, retrying in %.2fs",
                    len(events), session_id, delay,
                )
                await asyncio.sleep(delay)
        if not accepted:
            self._note_replaced(session_id)
            return
        self._pending_events.pop(session_id, None)
        self._pending_since.pop(session_id, None)
        self._pending_bytes.pop(session_id, None)

    async def append_stream_event(self, session_id: str, event: Event) -> None:
        """Optional engine hook (native and delegated, via ``persist_event``);
        only reconstructible deltas may be buffered.

        Flush on the next delta after a second, at 256 events, or before a durable
        event/node/replay. No background task or timer survives a parked turn.
        A crash may lose this bounded tail, never a durable lifecycle event.
        """
        if not isinstance(event, RECONSTRUCTIBLE_EVENTS):
            await self.append_event(session_id, event)
            return
        async with self._event_lock:
            pending = self._pending_events.setdefault(session_id, [])
            pending.append(event)
            since = self._pending_since.setdefault(session_id, time.monotonic())
            text = getattr(event, "text", getattr(event, "partial_json", ""))
            # Four bytes per codepoint is a conservative UTF-8 payload bound.
            size = self._pending_bytes.get(session_id, 0) + 4 * len(text)
            self._pending_bytes[session_id] = size
            if (len(pending) >= self.STREAM_BATCH_LIMIT or size >= self.STREAM_BATCH_BYTES
                    or time.monotonic() - since >= self.STREAM_BATCH_SECONDS):
                await self._write_pending(session_id)

    async def flush_events(self, session_id: str) -> None:
        async with self._event_lock:
            await self._write_pending(session_id)

    def discard_pending_events(self, session_id: str) -> None:
        """Forget this store's batched deltas: their engine was abandoned, so
        a later read must not commit numbers its replacement may have issued.
        The same reconstructible tail a crash loses."""
        self._pending_events.pop(session_id, None)
        self._pending_since.pop(session_id, None)
        self._pending_bytes.pop(session_id, None)

    async def last_event_seq(self, session_id: str) -> int:
        await self.flush_events(session_id)
        return await run_sync(_last_event_seq_sync, session_id)

    # ─── SessionStore protocol ───────────────────────────────────────

    async def create_session(
        self, session_id: Optional[str] = None, *, cwd: Optional[str] = None
    ) -> SessionMeta:
        # Resuming an existing id returns the stored meta (JsonlStore parity:
        # its meta record would be replayed rather than re-created).
        if session_id and await self._ensure_loaded(session_id):
            return self._sessions[session_id]
        meta = SessionMeta(
            session_id=session_id or new_id("ses"),
            project_root=project_root_for(cwd),
        )
        self._generations[meta.session_id] = await run_sync(_create_session_sync, meta)
        self._claim_when_found.discard(meta.session_id)
        self._sessions[meta.session_id] = meta
        self._nodes[meta.session_id] = {}
        self._node_json_bytes[meta.session_id] = 0
        if not self.cache_nodes:
            self._memory_paths[meta.session_id] = (None, [])
        self._events[meta.session_id] = []
        self._loaded.add(meta.session_id)
        return meta

    async def get_session(self, session_id: str) -> Optional[SessionMeta]:
        if await self._ensure_loaded(session_id):
            return self._sessions[session_id]
        return None

    async def append(self, session_id: str, node: SessionNode) -> None:
        await self.flush_events(session_id)
        await self._ensure_loaded(session_id)
        for delay in (*_LOCK_RETRY_DELAYS_SECONDS, None):
            try:
                size = await run_sync(
                    _append_node_sync, session_id, node, measure_bytes=self.cache_nodes,
                    generation=self._generations.get(session_id),
                )
                break
            except psycopg2.errors.LockNotAvailable:
                if delay is None:
                    raise
                logger.warning(
                    "lock timeout saving node %s of %s; rolled back, retrying in %.2fs",
                    node.node_id, session_id, delay,
                )
                await asyncio.sleep(delay)
        if size is None:
            self._note_replaced(session_id)
            # Not saved, but the old engine's turn still builds its next prompt
            # from this cache, so it carries on as if the write had landed.
            size = len(json.dumps(node.message.to_dict())) if self.cache_nodes else 0
        if self.cache_nodes:
            self._cache_node(session_id, node, size)
        elif session_id in self._memory_paths:
            head, projection = self._memory_paths[session_id]
            if node.parent_id == head:
                self._memory_paths[session_id] = (node.node_id, _memory_projection(projection, node))
            else:
                self._memory_paths.pop(session_id, None)
        if session_id in self._sessions:
            self._sessions[session_id].head_node_id = node.node_id

    async def get_node(self, session_id: str, node_id: str) -> Optional[SessionNode]:
        if not await self._ensure_loaded(session_id):
            return None
        node = self._nodes.get(session_id, {}).get(node_id) if self.cache_nodes else None
        if node is None and (not self.cache_nodes or session_id in self._evicted):
            # Evicted nodes stay durable: read one back without re-caching it.
            node = await run_sync(_get_node_sync, session_id, node_id)
        return node

    def _cached_walk(
        self, session_id: str, leaf_node_id: Optional[str], *, windowed: bool,
    ) -> tuple[List[SessionNode], Optional[str], Optional[str]]:
        """Walk leaf→root over the cache: ``(path root-first, window end, miss)``.

        ``windowed`` stops at the session's window end and splices in its
        anchors. ``miss`` is the first uncached id; the path then holds only
        the cached part below it (leaf-side), still in root-first order.
        """
        meta = self._sessions[session_id]
        nodes = self._nodes[session_id]
        window = self._windows.get(session_id) if windowed else None
        cursor = leaf_node_id or meta.head_node_id
        path: List[SessionNode] = []
        while cursor is not None:
            if window is not None and cursor == window[0]:
                path.extend(reversed(window[1]))
                path.reverse()
                return path, window[0], None
            node = nodes.get(cursor)
            if node is None:
                path.reverse()
                return path, None, cursor
            path.append(node)
            if len(path) > len(nodes):  # a tree path visits a node once
                raise TranscriptCycleError(session_id, leaf_node_id or meta.head_node_id)
            cursor = node.parent_id
        path.reverse()
        return path, None, None

    async def _load_full_path(
        self, session_id: str, leaf_node_id: Optional[str], *, recache: bool,
    ) -> List[SessionNode]:
        path, _end, miss = self._cached_walk(session_id, leaf_node_id, windowed=False)
        if miss is None:
            return path
        if session_id not in self._evicted:
            raise KeyError(miss)  # never cached and never evicted: unknown node
        rows = await run_sync(_load_ancestors_sync, session_id, miss)
        # A window formed during the read (evict_prefix ran meanwhile): keep
        # it, and do not re-cache the interior it just evicted.
        if recache and session_id not in self._windows:
            for node, size in rows:
                if node.node_id not in self._nodes[session_id]:
                    self._cache_node(session_id, node, size)
        return [node for node, _size in rows] + path

    async def load_path(
        self, session_id: str, leaf_node_id: Optional[str] = None
    ) -> List[SessionNode]:
        """The whole root→leaf path. Nodes a live window evicted are read back
        from the database for this call only; they are not re-cached."""
        await self._ensure_loaded(session_id)
        if not self.cache_nodes:
            await self.flush_events(session_id)
            return await run_sync(_load_path_sync, session_id, leaf_node_id)
        return await self._load_full_path(session_id, leaf_node_id, recache=False)

    async def load_window(
        self, session_id: str, leaf_node_id: Optional[str] = None
    ) -> tuple[List[SessionNode], Optional[str]]:
        """fluid's optional windowed read (``NativeLoop._context_path``).

        ``(path, end)``: root→leaf with the interior evicted before ``end``
        left out (its anchors kept), or the whole path and None when the leaf
        is not below the window. A leaf inside the evicted interior (a rewind)
        drops the window and re-caches the path it reads.
        """
        await self._ensure_loaded(session_id)
        if not self.cache_nodes:
            return await self.load_path(session_id, leaf_node_id), None
        path, end, miss = self._cached_walk(session_id, leaf_node_id, windowed=True)
        if miss is None:
            return path, end
        self._windows.pop(session_id, None)
        return await self._load_full_path(session_id, leaf_node_id, recache=True), None

    async def evict_prefix(self, session_id: str, end_node_id: str, keep: Any) -> None:
        """Stop retaining the frozen prefix before ``end_node_id``.

        ``keep`` names the anchors the engine still reads there (the root,
        ``end_node_id`` and pinned-reminder nodes). Everything else cached
        that is not below ``end_node_id`` leaves memory: the prefix interior
        and branches off it. All of it is already durable (``append`` writes
        before caching), and ``load_path``/``get_node`` read it back.
        """
        if not self.cache_nodes or not await self._ensure_loaded(session_id):
            return
        path, _end, miss = (self._cached_walk(session_id, end_node_id, windowed=True)
                            if end_node_id in self._nodes.get(session_id, {}) else ([], None, end_node_id))
        if miss is not None or not path:
            # An end inside what an older window evicted: drop that window so
            # the next load_window re-caches the path and this can run again.
            self._windows.pop(session_id, None)
            return
        keep = set(keep) | {path[0].node_id, end_node_id}
        anchors = [node for node in path if node.node_id in keep]
        nodes = self._nodes[session_id]
        children: Dict[Optional[str], List[str]] = {}
        for node in nodes.values():
            children.setdefault(node.parent_id, []).append(node.node_id)
        retained = {node.node_id for node in anchors}
        stack = [end_node_id]
        while stack:
            for child in children.get(stack.pop(), ()):
                if child not in retained:
                    retained.add(child)
                    stack.append(child)
        for node_id in [key for key in nodes if key not in retained]:
            self._uncache_node(session_id, node_id)
        self._windows[session_id] = (end_node_id, anchors)
        self._evicted.add(session_id)

    async def load_memory_path(self, session_id: str) -> Optional[List[SessionNode]]:
        """Bounded pinned-memory projection, validated against the durable head."""
        await self._ensure_loaded(session_id)
        await self.flush_events(session_id)
        head = await run_sync(_session_head_sync, session_id)
        cached = self._memory_paths.get(session_id)
        if cached is None or cached[0] != head:
            projection = await run_sync(_load_memory_path_sync, session_id, head)
            cached = self._memory_paths[session_id] = (head, projection)
        return cached[1]

    async def initial_task_query(self, session_id: str, owner_ids: List[str]) -> str:
        return await run_sync(_initial_task_sync, session_id, owner_ids)

    async def set_head(self, session_id: str, node_id: Optional[str]) -> None:
        await self._ensure_loaded(session_id)
        if session_id in self._sessions:
            self._sessions[session_id].head_node_id = node_id
        if not await run_sync(
            _set_head_sync, session_id, node_id,
            generation=self._generations.get(session_id),
        ):
            self._note_replaced(session_id)
        self._memory_paths.pop(session_id, None)

    async def set_cli_session_id(
        self, session_id: str, cli_session_id: Optional[str]
    ) -> None:
        """Persist the delegated CLI's ``--resume`` handle for this session.

        DelegatedLoop calls this every time the CLI's ``init`` frame reports a
        new id. Without it the handle only ever lived on the engine object, so
        a restart resumed the CLI with the fluid session id and the turn died.
        """
        async with self._handle_lock:
            await self._ensure_loaded(session_id)
            # Cached once the database answered: an update that raised leaves
            # the cache on the handle a reopened chat would read.
            written = await run_sync(
                _set_cli_session_id_sync, session_id, cli_session_id,
                generation=self._generations.get(session_id),
            )
            meta = self._sessions.get(session_id)
            if meta is not None:
                meta.cli_session_id = cli_session_id
            if not written:
                self._note_replaced(session_id)

    async def stored_cli_session_id(self, session_id: str) -> Optional[str]:
        """The resume handle the database holds, read past the cache (which
        it refreshes). Raises when the database cannot be read. The session
        recorder judges a handle write that raised by this."""
        async with self._handle_lock:
            data = await run_sync(_load_session_sync, session_id, include_nodes=False)
            handle = data["meta"].cli_session_id if data is not None else None
            meta = self._sessions.get(session_id)
            if meta is not None:
                meta.cli_session_id = handle
            return handle

    async def set_cli_resume_recovery(
        self, session_id: str, recovery: Optional[Dict[str, Any]]
    ) -> None:
        """Persist what a delegated recovery re-seed left owing on its handle
        (``SessionMeta.cli_resume_recovery``), so a new adapter knows it too."""
        async with self._handle_lock:
            await self._ensure_loaded(session_id)
            meta = self._sessions.get(session_id)
            if meta is not None:
                meta.cli_resume_recovery = dict(recovery) if recovery else None
            if not await run_sync(
                _set_cli_resume_recovery_sync, session_id, recovery,
                generation=self._generations.get(session_id),
            ):
                self._note_replaced(session_id)

    async def append_event(self, session_id: str, event: Event) -> None:
        async with self._event_lock:
            await self._write_pending(session_id, event)

    async def iter_events_of_class(
        self, session_id: str, seq: int, classes: tuple[type[Event], ...], *,
        page_size: int = EVENT_CACHE_LIMIT,
    ) -> AsyncIterator[Event]:
        """Class-filtered replay with the same finite prefix and page budgets."""
        if not classes:
            return
        async for event in self.iter_events(
            session_id, seq, page_size=page_size,
            classes=tuple(cls.__name__ for cls in classes),
        ):
            yield event

    async def iter_events(
        self, session_id: str, seq: int, *, page_size: int = EVENT_CACHE_LIMIT,
        classes: Optional[tuple[str, ...]] = None,
    ) -> AsyncIterator[Event]:
        """Replay a finite committed prefix without retaining the whole history.

        Decode each page off-loop and release its connection before yielding.
        Later writes belong to the next replay, even if they arrive mid-page.
        Gaps from retention are legal: the cursor advances by sequence, not count.
        """
        if not 1 <= page_size <= 1024:
            raise ValueError("page_size must be between 1 and 1024")
        async with self._event_lock:
            await self._write_pending(session_id)
            through = await run_sync(_last_event_seq_sync, session_id)
        while seq < through:
            if classes is None:
                page = await run_sync(_events_page_sync, session_id, seq, through, page_size)
            else:
                page = await run_sync(_events_page_sync, session_id, seq, through, page_size, classes)
            if not page:
                break
            for event in page:
                yield event
            seq = page[-1].seq

    async def events_page(
        self, session_id: str, seq: int, limit: int = EVENT_CACHE_LIMIT,
    ) -> List[Event]:
        """At most ``limit`` committed events after ``seq``, oldest first.

        Pages also obey EVENT_PAGE_BYTES of serialized JSON. A single oversized
        first event is returned alone, so callers must advance by the last seq
        and continue until empty, not treat a short page as end-of-history.

        The EventBus replay source (``fluid.store.base.replay_source``): a
        subscriber behind the bus ring catches up one page per call instead of
        loading everything after its cursor at once. Batched deltas are
        committed first, so a page never skips an event the bus published.
        """
        if not 1 <= limit <= 1024:
            raise ValueError("limit must be between 1 and 1024")
        async with self._event_lock:
            await self._write_pending(session_id)
        return await run_sync(_events_page_sync, session_id, seq, _MAX_SEQ, limit)

    async def events_since(self, session_id: str, seq: int) -> List[Event]:
        async with self._event_lock:
            await self._write_pending(session_id)
            if session_id in self._event_floor and seq >= self._event_floor[session_id]:
                return [e for e in self._events[session_id] if e.seq > seq]
            events = await run_sync(_events_since_sync, session_id, seq)
            self._cache_events(session_id, events, seq)
            return events

    async def search(
        self,
        terms: List[str],
        *,
        limit: int = 5,
        exclude_session_id: Optional[str] = None,
        project: Optional[str] = None,
        typed: Optional[List[str]] = None,
    ) -> SessionSearchHits:
        """fluid's optional SessionStore recall hook (see
        ``fluid/fluid/store/base.py``) — backs the SessionSearch builtin
        over both the native fluid node tree and the Claude transcript store.
        """
        return await run_sync(_search_sync, list(typed or terms), int(limit), exclude_session_id, project)

    async def recent_sessions(
        self,
        *,
        limit: int = 10,
        exclude_session_id: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> List[SessionSummary]:
        """SessionSearch's no-query listing — newest sessions first, with the
        app's own titles and a last-reply preview. ``project_id`` narrows to
        one project when the host binds it (the tool itself never passes it).
        """
        return await run_sync(_recent_sync, int(limit), exclude_session_id, project_id)

    async def session_slice(
        self,
        session_id: str,
        *,
        start: int = -10,
        count: int = 10,
        viewer_session_id: Optional[str] = None,
    ) -> Optional[SessionSlice]:
        """SessionView's backend — a message window from whichever transcript
        store the session wrote (fluid node path, else Claude transcript).

        ``viewer_session_id`` is the calling session: an API key's session
        may open only its own sessions (the owner's opens any)."""
        return await run_sync(
            _slice_sync, session_id, int(start), int(count), viewer_session_id
        )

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

Event appends are idempotent per (session_id, seq) — ``ON CONFLICT DO
NOTHING`` — because fluid's EventBus can replay a tail after reconnect and the
store must not duplicate rows.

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
import collections
import itertools
import json
import logging
import re
import time
from contextlib import contextmanager
from datetime import datetime
from typing import Any, AsyncIterator, Dict, Iterator, List, Optional

import psycopg2.errors
import psycopg2.extensions
from psycopg2.extras import Json

from app.core import api_user_scope, artifact_access
from app.db import session_recall
from app.db.async_database import run_maintenance, run_sync, run_event_write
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
    PartialSessionSearchHits,
    RecallMessage,
    SessionSearchHit,
    SessionSlice,
    SessionSummary,
    message_texts,
    recall_message,
    recall_role,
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

# Waits between re-sends of a node append that PostgreSQL refused with a lock
# timeout (55P03). That is the server saying the whole transaction rolled back,
# so a re-send cannot duplicate the node, and each attempt re-checks the writer
# generation. The schedule is the event recorder's: about 43 s with a 5 s
# lock_timeout, longer than the server's 30 s statement limit lets one lock
# holder last. Before this, one ~25 s table lock ended every turn that saved a
# message during it.
_NODE_LOCK_RETRY_DELAYS_SECONDS = (0.1, 0.25, 0.5, 1.0, 2.0, 4.0)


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
    if classes == ():
        return []
    class_filter = ""
    if classes is not None:
        class_filter = " AND event ->> '_cls' IN (" + ", ".join("%s" for _ in classes) + ")"
    params = (session_id, seq, through, *(classes or ()))
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            # Estimate a useful row ceiling from the first event, so large
            # rows do not get repeatedly sized across many byte-limited pages.
            # The running sum still enforces the budget for mixed row sizes.
            "WITH first_size AS MATERIALIZED ("
            "SELECT octet_length(CAST(event AS TEXT)) AS bytes FROM fluid_session_events "
            f"WHERE session_id = %s AND seq > %s AND seq <= %s{class_filter} ORDER BY seq LIMIT 1"
            "), candidates AS MATERIALIZED ("
            "SELECT seq, event FROM fluid_session_events WHERE session_id = %s "
            f"AND seq > %s AND seq <= %s{class_filter} ORDER BY seq "
            "LIMIT LEAST(%s, COALESCE((SELECT GREATEST(1, %s / bytes) FROM first_size), 1))"
            "), sized AS (SELECT seq, event, "
            "SUM(octet_length(CAST(event AS TEXT))) OVER (ORDER BY seq "
            "ROWS UNBOUNDED PRECEDING) AS page_bytes, "
            "ROW_NUMBER() OVER (ORDER BY seq) AS row_num FROM candidates) "
            "SELECT event FROM sized WHERE page_bytes <= %s OR row_num = 1 ORDER BY seq",
            (*params, *params, limit, EVENT_PAGE_BYTES, EVENT_PAGE_BYTES),
        )
        rows = cur.fetchall()
    return [event_from_dict(_as_dict(r["event"])) for r in rows]


# Upper bound for an open-ended page (``seq`` is a PostgreSQL bigint).
_MAX_SEQ = 2**63 - 1


def _last_event_seq_sync(session_id: str) -> int:
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT seq FROM fluid_session_events WHERE session_id = %s "
            "ORDER BY seq DESC LIMIT 1", (session_id,),
        )
        row = cur.fetchone()
    return int(row["seq"]) if row else 0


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
        cur.execute(
            "INSERT INTO fluid_session_events (session_id, seq, event) VALUES "
            + ", ".join(["(%s, %s, %s)"] * len(payloads))
            + " ON CONFLICT (session_id, seq) DO NOTHING RETURNING seq",
            [value for seq, payload in payloads for value in (session_id, seq, Json(payload))],
        )
        if cur.rowcount != len(payloads):
            stored = {row["seq"] for row in cur.fetchall()}
            for seq, payload in payloads:
                if seq not in stored:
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
) -> None:
    """Score one row's texts into the per-session accumulator (fluid's contract:
    score = total term hits, best = most terms in one passage, spread = how many
    characters that passage takes, last_ts = newest matched row). The texts kept
    are the ones with the best passages."""
    for text in texts:
        lowered = text.lower()
        n_hit = sum(1 for t in terms if t in lowered)
        if not n_hit:
            continue
        slot = acc.setdefault(
            session_id, {"score": 0, "last_ts": 0.0, "texts": []}
        )
        slot["score"] += n_hit
        slot["last_ts"] = max(slot["last_ts"], ts)
        kept = slot["texts"]  # best first: (terms, -characters) of the passage, role, text, ts
        full = len(kept) == _SEARCH_TEXTS_PER_SESSION
        if full and n_hit < kept[-1][0][0]:
            continue
        found, spread = session_recall.best_passage(lowered, terms)
        if full and (found, -spread) <= kept[-1][0]:
            continue
        kept[_SEARCH_TEXTS_PER_SESSION - 1:] = []
        kept.append(((found, -spread), role, text, ts))
        kept.sort(key=lambda t: t[0], reverse=True)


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


def _fold_events(rows: List[Dict[str, Any]]) -> List[RecallMessage]:
    """A session's ``session_events`` (oldest first) as RecallMessages.

    The same shape the store arms give: a user message; an assistant message
    whose text is its streamed deltas (or final text) joined, with one line
    per tool call; then a "user" message holding the tool results, as fluid
    records them. Thinking and everything that is not a message is skipped.
    """
    from app.core.harness_reminders import strip_harness_reminders
    from app.db.session_events import _parse_payload

    out: List[RecallMessage] = []
    # Joined at the end: growing one long message piece by piece recopies it.
    pieces: Dict[int, List[str]] = {}
    open_msg: Optional[RecallMessage] = None
    last_delta = False
    for row in rows:
        etype = row["event_type"]
        payload = _parse_payload(row.get("payload"))
        ts = _event_ts(payload, row.get("created_at"))
        if etype == "message.user":
            if payload.get("not_sent"):  # Stopped before it ran; the model never saw it.
                continue
            text = strip_harness_reminders(str(payload.get("content") or ""))
            out.append(RecallMessage(role="user", text=text, ts=ts))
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
            message.text = "".join(pieces[id(message)])
    return out


def _event_recall_rows(cur, app_id: str, types=_EVENT_VIEW_TYPES) -> List[RecallMessage]:
    cur.execute(
        "SELECT event_type, payload, created_at FROM session_events "
        f"WHERE session_id = %s AND (event_type IN ({_in(list(types))}) OR {_EVENT_BREAK_SQL}) ORDER BY seq",
        [app_id, *types],
    )
    return _fold_events([dict(r) for r in cur.fetchall()])


def _event_preview_sync(cur, app_id: str) -> tuple:
    """(last assistant text, message count) for a session another worker runs.

    Tool payloads are left out: the fold's message boundaries do not depend
    on them, and they are most of a session's bytes.
    """
    cur.execute(
        "SELECT event_type, created_at, CASE WHEN event_type IN "
        f"({_in(list(_EVENT_TEXT_TYPES))}, 'system.note') THEN payload ELSE NULL END AS payload "
        "FROM session_events "
        f"WHERE session_id = %s AND (event_type IN ({_in(list(_EVENT_VIEW_TYPES))}) OR {_EVENT_BREAK_SQL}) "
        "ORDER BY seq",
        [*_EVENT_TEXT_TYPES, app_id, *_EVENT_VIEW_TYPES],
    )
    messages = _fold_events([dict(r) for r in cur.fetchall()])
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
# Once app.db.session_recall reports its projection backfilled, every arm
# prefilters there instead: the lowercased text the Python scorer reads, in
# small inline pieces, so a trigram recheck no longer detoasts whole JSON
# messages. Patterns are escaped, making the prefilter an exact substring test
# of that text (a term longer than the pieces' overlap by its prefix).
#
# Reading every row that holds a common word was most of a search's time, so
# a search has two steps:
#
# 1. Read the newest slice of the table once and note which words each piece holds.
#    That ranks recent chats and shows how common each word is.
# 2. Look for older pieces that could still beat the best chats so far. A piece with
#    ``b`` of the ``k`` words holds one of any ``k - b + 1`` words, or two of any
#    ``k - b + 2``, so only the rarest words, alone, in pairs or in threes, are
#    looked up.
#
# Rows looked up in one statement, most common words last.
_SEARCH_LOOKUP_ROWS = 20_000
# Older rows one arm may read. Past this its most common words stay recent-only.
_SEARCH_ARM_ROWS = 80_000
# What an index lookup costs besides the rows it returns, in rows.
_SEARCH_SCAN_ROWS = 1_500
# An older piece must match this many-th best chat to be worth finding.
_SEARCH_BEAT_RANK = 10
# Chats per arm whose text is fetched and scored in Python. The arm's candidates
# are ranked first by the scorer's own keys (most words in one piece, total
# hits, newest match), so only chats that can reach the final
# ``_SEARCH_SESSION_CAP`` pay for their transcript. A scoped reader (API key,
# paired device) may drop chats afterwards and keeps the full prefilter window.
_SEARCH_FETCH_SESSIONS = 2 * _SEARCH_SESSION_CAP
# Time for a whole indexed search. The first part finds candidates; what is left
# reads and scores them, so a search that runs out of time still has an answer.
_SEARCH_SECONDS = 12.0
_SEARCH_FIND_SECONDS = 8.0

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


def _finding_terms(terms: List[str]) -> List[str]:
    """The words that choose chats; none when all are common or short."""
    words = {t for t in terms
             if t.strip("?!.,;:'\"()") not in _COMMON_WORDS and re.search(r"[^\W_]{3}", t)}
    return sorted(words, key=lambda t: (-len(t), t))[:_SEARCH_FIND_TERMS]


def _like_pattern(term: str) -> str:
    # A longer term is matched by its prefix, which always lies within one piece.
    prefix = term.lower()[: session_recall.CHUNK_OVERLAP + 1]
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


# A row too long for its write to index has a marker instead of pieces until
# the background cuts it up, normally within a minute. Meanwhile its text is
# read and matched in full from the source table, as legacy recall did:
# newest markers first, up to this many characters per arm and search.
_MARKER_CHARS = 4_000_000
_MARKER_TEXT = {
    session_recall.NATIVE: ("(SELECT recall_node_text(d.message) FROM fluid_session_nodes d "
                            "WHERE d.session_id = o.session_id AND d.node_id = o.row_key)"),
    session_recall.ENTRY: ("(SELECT recall_entry_text(d.entry) FROM session_store_entries d "
                           "WHERE d.id = o.row_key::bigint)"),
    session_recall.EVENT: "lower(o.raw)",
}


# A piece's ``hits`` has a bit per word it holds and, above them, how many: each
# word is then tested once, and SQL can still ask for a number of words.
_HITS_COUNT = 1 << _SEARCH_FIND_TERMS


def _recall_matches(source: str, where: str, where_params: List[Any], patterns: List[str],
                    table: str = "session_recall_text", *, since: Optional[float] = None,
                    groups: Optional[List[tuple]] = None, at_least: int = 1, limit: int = 0) -> tuple:
    """SQL (and params) for an arm's pieces holding any pattern: session_id,
    row_key, ts and ``hits`` (see ``_HITS_COUNT``).

    Without ``groups`` it reads everything ``since`` a time and the rows waiting
    to be cut into pieces. With them it finds, through the trigram index, the
    newest ``limit`` pieces that hold all patterns (by position) of some group
    and ``at_least`` that many patterns in total.
    """
    def hits(body: str) -> str:
        return " + ".join(f"(CASE WHEN {body} LIKE %s THEN {_HITS_COUNT + (1 << i)} ELSE 0 END)"
                          for i in range(len(patterns)))

    narrow, params = "", [*patterns, source, *where_params]
    if groups:
        narrow = " AND (" + " OR ".join(
            "(" + " AND ".join(["body LIKE %s"] * len(group)) + ")" for group in groups) + ")"
        params += [patterns[i] for group in groups for i in group]
    elif since is not None:
        narrow = " AND ts >= %s"
        params.append(since)
    # OFFSET 0 keeps the words from being tested a second time in the filter.
    rows = (f"SELECT * FROM (SELECT session_id, row_key, ts, {hits('body')} AS hits FROM {table} "
            f"WHERE source = %s AND part >= 0{' AND ' + where if where else ''}{narrow} OFFSET 0) p "
            f"WHERE hits >= {_HITS_COUNT * int(at_least)}{f' ORDER BY ts DESC LIMIT {int(limit)}' if limit else ''}")
    if not groups:
        rows += (
            f" UNION ALL SELECT * FROM (SELECT o.session_id, o.row_key, o.ts, {hits('x.body')} AS hits FROM ("
            "SELECT * FROM (SELECT session_id, row_key, ts, raw, "
            "SUM(chars) OVER (ORDER BY ts DESC, session_id, row_key) - chars AS before "
            f"FROM {table} WHERE source = %s AND part = {session_recall.PENDING}{' AND ' + where if where else ''}) m "
            f"WHERE before < {_MARKER_CHARS}) o "
            f"CROSS JOIN LATERAL (SELECT {_MARKER_TEXT[source]} AS body OFFSET 0) x) q WHERE hits <> 0"
        )
        params += [*patterns, source, *where_params]
    return rows, params


class _SearchArm:
    """One transcript source's candidate rows."""

    def __init__(self, source: str, table: str, where: str, params: List[Any], *, together: float = 0.0):
        self.source, self.table, self.where, self.params = source, table, where, params
        # Rows at most this many seconds apart count as one message: a streamed
        # reply is stored in fragments, none of which holds the words of the whole.
        self.together = together
        self.rows: Dict[tuple, list] = {}  # (session_id, row_key) -> [ts, hits, most hits in one piece]
        # What the newest slice, ``share`` of all rows, held: hits -> pieces.
        self.newest: collections.Counter = collections.Counter()
        self.share = 1.0
        self.done: set = set()  # word groups looked up
        self.looked_up = 0.0  # rows they were expected to find

    def read(self, clock: "_SearchClock", patterns: List[str], **which: Any) -> bool:
        """Add the rows ``_recall_matches`` selects; False when time ran out."""
        sql, params = _recall_matches(self.source, self.where, self.params, patterns, self.table, **which)
        rows = clock.fetch(sql, params)
        for sid, key, t, hits in rows or ():
            row = self.rows.setdefault((sid, key), [t, 0, 0])
            held = hits % _HITS_COUNT
            row[1] |= held
            row[2] = max(row[2], hits // _HITS_COUNT)
            if "groups" not in which:
                self.newest[held] += 1
        return rows is not None

    def next_lookup(self, words: int, beat: int) -> List[tuple]:
        """The next word groups to look up, rarest first; none when every older
        piece holding ``beat`` of the words has been read."""
        left = [i for i in range(words) if (i,) not in self.done]
        if len(left) < beat:
            return []
        rows = {group: sum(n for hits, n in self.newest.items() if all(hits >> i & 1 for i in group)) / self.share
                for size in (1, 2, 3) for group in itertools.combinations(left, size)}
        rarest = sorted(left, key=lambda i: rows[(i,)])
        plans = []
        # Fragments of one reply hold its words apart, so there only single words are safe.
        for size in range(1, 2 if self.together else min(beat, 3) + 1):
            pool = sorted(rarest[:len(left) - beat + size])
            groups = sorted((g for g in itertools.combinations(pool, size) if g not in self.done), key=lambda g: rows[g])
            plans.append((sum(rows[g] + _SEARCH_SCAN_ROWS * size for g in groups), groups))
        batch: List[tuple] = []
        total = 0.0
        for group in min(plans)[1]:
            total += rows[group]
            if (batch and total > _SEARCH_LOOKUP_ROWS) or (
                    (batch or self.done) and self.looked_up + total > _SEARCH_ARM_ROWS):
                break
            batch.append(group)
        self.looked_up += sum(rows[g] for g in batch)
        self.done.update(batch)
        return batch

    def best(self, sessions: int) -> List[tuple]:
        """``(session_id, places)`` of the arm's best chats. A place is one message:
        (words held together, newest time, row keys), best first."""
        chats: Dict[str, List[tuple]] = {}
        for (sid, key), (t, hits, most) in self.rows.items():
            chats.setdefault(sid, []).append((t, key, hits, most))
        ranked = []
        for sid, rows in chats.items():
            rows.sort(key=lambda r: (-r[0], r[1]))
            places: List[list] = []
            last = 0.0
            for t, key, hits, most in rows:
                if places and self.together and last - t <= self.together:
                    places[-1][0] |= hits
                    places[-1][2].append(key)
                else:
                    places.append([hits, t, [key], most])
                last = t
            places = sorted(((h.bit_count() if self.together else most, t, keys) for h, t, keys, most in places),
                            key=lambda p: (-p[0], -p[1]))[:_SEARCH_ROWS_PER_SESSION]
            ranked.append((-places[0][0], -sum(p[0] for p in places), -rows[0][0], sid, places))
        ranked.sort(key=lambda r: r[:4])
        return [(r[3], r[4]) for r in ranked[:sessions]]


class _SearchClock:
    """Runs a search's statements inside one overall time limit.

    A statement cut off by the limit is undone alone, so the rows already read
    stay usable and the connection stays good.
    """

    def __init__(self, conn: Any, seconds: float):
        self.conn = conn
        self.deadline = time.monotonic() + seconds
        self.partial = False

    def fetch(self, sql: str, params: List[Any]) -> Optional[List[tuple]]:
        left = (self.deadline - time.monotonic()) / 2  # never all of it, so later arms get a turn
        if left < 0.05:
            self.partial = True
            return None
        # Plain tuples: a broad search reads tens of thousands of small rows.
        cur = self.conn.cursor(cursor_factory=psycopg2.extensions.cursor)
        execute_savepoint(cur, "SAVEPOINT session_search")
        try:
            cur.execute("SELECT set_config('statement_timeout', %s, true)", (f"{int(left * 1000)}ms",))
            cur.execute(sql, params)
            rows = cur.fetchall()
        except psycopg2.errors.QueryCanceled as exc:
            if "statement timeout" not in str(exc):
                raise
            execute_savepoint(cur, "ROLLBACK TO SAVEPOINT session_search")
            self.partial = True
            rows = None
        execute_savepoint(cur, "RELEASE SAVEPOINT session_search")
        return rows


def _store_rows(clock: _SearchClock, select: str, chats: List[tuple]) -> List[tuple]:
    """The transcript rows of an arm's best chats, in the order given."""
    picked = [(sid, key) for sid, places in chats for place in places for key in place[2]]
    if not picked:
        return []
    return clock.fetch(f"SELECT {select} ORDER BY w.n", [[p[0] for p in picked], [p[1] for p in picked]]) or []


# Text events read on each side of a matching one, and matching places read per
# chat. The words of one streamed reply lie next to each other, so the fold does
# not need the rest of the conversation.
_SEARCH_EVENT_CONTEXT = 40
_SEARCH_EVENT_PLACES = 5
_SEARCH_MESSAGE_SECONDS = 10.0


def _event_messages(clock: _SearchClock, chats: List[tuple]) -> List[tuple]:
    """``(session_id, message)`` folded from the events around each chat's best rows."""
    keys = [key for _sid, places in chats for place in places[:_SEARCH_EVENT_PLACES] for key in place[2]]
    if not keys:
        return []
    places = clock.fetch("SELECT session_id, seq FROM session_events WHERE id = ANY(%s) ORDER BY 1, 2", [keys])
    spans: List[list] = []
    for sid, seq in places or []:
        if spans and spans[-1][0] == sid and seq - _SEARCH_EVENT_CONTEXT <= spans[-1][2]:
            spans[-1][2] = seq + _SEARCH_EVENT_CONTEXT
        else:
            spans.append([sid, seq - _SEARCH_EVENT_CONTEXT, seq + _SEARCH_EVENT_CONTEXT])
    if not spans:
        return []
    rows = clock.fetch(
        "SELECT w.n, e.event_type, e.payload, e.created_at "
        "FROM unnest(%s::text[], %s::bigint[], %s::bigint[]) WITH ORDINALITY w(sid, lo, hi, n) "
        "JOIN session_events e ON e.session_id = w.sid AND e.seq BETWEEN w.lo AND w.hi "
        f"WHERE e.event_type IN ({_in(list(_EVENT_TEXT_TYPES))}) OR {_EVENT_BREAK_SQL} ORDER BY w.n, e.seq",
        [*map(list, zip(*spans)), *_EVENT_TEXT_TYPES],
    )
    by_span: Dict[int, List[Dict[str, Any]]] = {}
    for n, etype, payload, created in rows or []:
        by_span.setdefault(n, []).append({"event_type": etype, "payload": payload, "created_at": created})
    return [(spans[n - 1][0], message) for n, events in by_span.items() for message in _fold_events(events)]


def _indexed_search(conn, cur, terms: List[str], where: str, where_params: List[Any], me: Optional[str],
                    excluded: List[str], scope: Optional[List[str]], fetch_sessions: int,
                    acc: Dict[str, Dict[str, Any]]) -> tuple:
    """Search over the projection, scored into ``acc``. Returns the chats another
    worker runs (id to owner) and whether time ran out first."""
    from app.db.history_indexing import search_table

    clock = _SearchClock(conn, _SEARCH_FIND_SECONDS)
    end = clock.deadline + _SEARCH_SECONDS - _SEARCH_FIND_SECONDS
    table = search_table(cur, session_recall.TABLE)
    local_where, local_params = where, where_params
    owners: Dict[str, str] = {}
    if me:
        ctes, cte_params, _ = _local_search_filter(where, me)
        cur.execute(f"WITH {ctes}ids AS (SELECT ARRAY_AGG(mirrored_id) AS ids FROM mirrored_ids) SELECT ids FROM ids",
                    cte_params)
        moved = cur.fetchone()["ids"]
        if moved:
            local_where += " AND session_id NOT IN (SELECT unnest(%s::text[]))"
            local_params = [*where_params, moved]
        cur.execute(f"SELECT id, owner_device_id FROM sessions WHERE {_remote_sql()}", (me,))
        allowed = set(scope) if scope is not None else None
        owners = {r["id"]: r["owner_device_id"] for r in cur.fetchall()
                  if r["id"] not in excluded and (allowed is None or r["id"] in allowed)}
    arms = [_SearchArm(source, table, local_where, local_params)
            for source in (session_recall.NATIVE, session_recall.ENTRY)]
    if owners:
        arms.append(_SearchArm(session_recall.EVENT, table, "session_id = ANY(%s)", [sorted(owners)],
                               together=_SEARCH_MESSAGE_SECONDS))

    find = _finding_terms(terms)
    patterns = [_like_pattern(t) for t in find or dict.fromkeys(terms[:_SEARCH_FIND_TERMS])]
    since, share = session_recall.newest_slice(cur)
    # The planner takes a word it has no statistics on for a rare one and any
    # date range for a wide one, so say which index does what: the slice comes
    # from the date index, a word from the trigram index, never a walk of the
    # date index past millions of rows that belong to other chats.
    cur.execute("SELECT set_config(name, 'off', true) FROM unnest(ARRAY['enable_seqscan', 'enable_indexscan', "
                "'enable_indexonlyscan']) name UNION ALL SELECT set_config('max_parallel_workers_per_gather', '0', true)")
    # Rows that are not in memory are read many at a time instead of one by one.
    # The setting is 0 where the platform cannot (Windows), and must stay so.
    cur.execute("SELECT set_config('effective_io_concurrency', '200', true) "
                "WHERE current_setting('effective_io_concurrency')::int BETWEEN 1 AND 199")
    for arm in arms:
        arm.read(clock, patterns, since=since)
        arm.share = share
    waiting = list(reversed(arms)) if find and since is not None else []
    while waiting:
        # Every lookup can raise what the next one has to beat.
        held = sorted((places[0][0] for arm in arms for _sid, places in arm.best(_SEARCH_BEAT_RANK)), reverse=True)
        beat = held[_SEARCH_BEAT_RANK - 1] if len(held) >= _SEARCH_BEAT_RANK else 1
        arm = waiting[0]
        groups = arm.next_lookup(len(patterns), beat)
        # A fragment of a reply holds only part of the message's words.
        if not groups or not arm.read(clock, patterns, groups=groups, at_least=1 if arm.together else beat,
                                      limit=_SEARCH_ARM_ROWS):
            waiting.pop(0)
    cur.execute("SET LOCAL enable_seqscan = DEFAULT; SET LOCAL enable_indexscan = DEFAULT; "
                "SET LOCAL enable_indexonlyscan = DEFAULT")
    clock.deadline = end

    native, delegated = (arm.best(fetch_sessions) for arm in arms[:2])
    for sid, ts, message in _store_rows(
            clock, "d.session_id, d.ts, d.message FROM unnest(%s::text[], %s::text[]) WITH ORDINALITY w(sid, k, n) "
            "JOIN fluid_session_nodes d ON d.session_id = w.sid AND d.node_id = w.k", native):
        message = _as_dict(message)
        _accumulate(acc, sid, recall_role(message), message_texts(message), float(ts or 0.0), terms)
    for sid, created, entry in _store_rows(
            clock, "d.session_id, d.created_at, d.entry FROM unnest(%s::text[], %s::bigint[]) WITH ORDINALITY w(sid, k, n) "
            "JOIN session_store_entries d ON d.session_id = w.sid AND d.id = w.k", delegated):
        entry = _as_dict(entry)
        _accumulate(acc, sid, str(entry.get("type") or "?"), _sse_entry_texts(entry), _entry_ts(created), terms)
    if owners:
        for sid, message in _event_messages(clock, arms[2].best(_SEARCH_PREFILTER_SESSIONS)):
            _accumulate(acc, sid, message.role, [message.text], message.ts, terms)
    return owners, clock.partial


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
    ``artifact_access.readable_store_ids`` allow, which still decide every hit
    afterwards. It only keeps the indexed prefilter's newest-first caps from
    filling up with sessions this reader can never see.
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


def _first_readable(items: List[Any], reader: Dict[str, Any], cap: int, *, key) -> List[Any]:
    """The first ``cap`` of ``items`` (in order) whose chat ``reader`` may read."""
    kept: List[Any] = []
    for item in items:
        if len(kept) >= cap:
            break
        if artifact_access.readable_store_ids([key(item)], reader):
            kept.append(item)
    return kept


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
    terms: List[str], limit: int, exclude_session_id: Optional[str]
) -> List[SessionSearchHit]:
    path: Dict[str, bool] = {}
    try:
        hits = _run_search(terms, limit, exclude_session_id, path)
    except psycopg2.errors.QueryCanceled as exc:
        raise SessionSearchTimedOut(_cancelled_reason(exc, path.get("indexed"))) from exc
    if path.get("partial"):
        if not hits:
            raise SessionSearchTimedOut(_too_slow_reason(path.get("indexed")))
        logger.info("SessionSearch reached its time limit; returning %d chats found so far", len(hits))
        return PartialSessionSearchHits(hits)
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


def _raw_search(cur, terms: List[str], not_excluded: str, excluded: List[str], me: Optional[str],
                cached: bool, acc: Dict[str, Dict[str, Any]]) -> Dict[str, str]:
    """The legacy raw-JSON queries, used until the projection is ready."""
    # Each local arm anti-joins moved chats with an existing event mirror
    # before ranking/caps. Until any events arrive, keep the local fallback.
    patterns = [f"%{t}%" for t in terms]
    # Arm A — this store's own native session node tree.
    for row in _top_rows(cur, "fluid_session_nodes", "recall_text" if cached else "message::text", "ts",
                         not_excluded, excluded, "session_id, ts, message", patterns, me):
        message = _as_dict(row["message"])
        _accumulate(acc, row["session_id"], recall_role(message),
                    message_texts(message), float(row["ts"] or 0.0), terms)

    # Arm B — the Claude-format transcript (subpath IS NULL = the main
    # transcript; sidechain files live under a subpath and are not recall).
    for row in _top_rows(cur, "session_store_entries", "recall_text" if cached else "entry::text", "created_at",
                         f"subpath IS NULL AND {not_excluded}", excluded,
                         "session_id, created_at, entry", patterns, me):
        entry = _as_dict(row["entry"])
        _accumulate(acc, row["session_id"], str(entry.get("type") or "?"),
                    _sse_entry_texts(entry), _entry_ts(row["created_at"]), terms)

    # Arm C — sessions another worker runs, from their mirrored events.
    # A match inside one streamed delta selects the session; the whole
    # folded conversation is then scored, so a phrase split across
    # deltas still counts as one text.
    if not me:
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
    if not found:
        return {}
    cur.execute(
        "SELECT session_id, event_type, payload, created_at FROM session_events "
        f"WHERE session_id IN ({_in([r['session_id'] for r in found])}) "
        f"AND (event_type IN ({_in(types)}) OR {_EVENT_BREAK_SQL}) ORDER BY session_id, seq",
        [r["session_id"] for r in found] + types,
    )
    by_session: Dict[str, List[Dict[str, Any]]] = {}
    for row in cur.fetchall():
        by_session.setdefault(row["session_id"], []).append(dict(row))
    for sid, rows in by_session.items():
        for message in _fold_events(rows):
            _accumulate(acc, sid, message.role, [message.text], message.ts, terms)
    return {r["session_id"]: r["owner"] for r in found}


def _run_search(
    terms: List[str], limit: int, exclude_session_id: Optional[str], path: Dict[str, bool]
) -> List[SessionSearchHit]:
    acc: Dict[str, Dict[str, Any]] = {}
    workers: Dict[str, str] = {}
    me = _my_device_id()
    # An API key's session recalls only its own sessions; the owner, all. A
    # chat a member's device started recalls only what that device may read
    # over REST (#1897).
    api_user_id = api_user_scope.viewer_api_user_id(exclude_session_id)
    reader = artifact_access.chat_reader(exclude_session_id)
    private = _private_recall_ids(exclude_session_id)
    fetch_sessions = (_SEARCH_PREFILTER_SESSIONS if api_user_id or reader is not None
                      else _SEARCH_FETCH_SESSIONS)

    with get_db() as conn:
        cur = conn.cursor()
        from app.db.schema_postgres import session_recall_cache_ready

        # The maintained projection once backfilled; until then the legacy
        # raw-JSON queries (over the opt-in stored cache when present).
        indexed = session_recall.ready(cur)
        path["indexed"] = bool(indexed)
        cached = not indexed and session_recall_cache_ready(cur, legacy_only=True)
        if indexed:
            # Transaction-local, like the cost floor below. A broad search's
            # plans cross the JIT cost thresholds, and compiling them (hundreds
            # of functions per arm) cost about 2 s of CPU per arm on a large
            # install for no gain on these index-driven statements. A little
            # more sort memory keeps the per-term candidate sorts off disk.
            # Never lowers an operator's larger work_mem.
            cur.execute(
                "SELECT set_config('jit', 'off', true) AS jit, set_config('work_mem', CASE "
                "WHEN pg_size_bytes(current_setting('work_mem')) < 16777216 THEN '16MB' "
                "ELSE current_setting('work_mem') END, true) AS work_mem"
            )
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
        excluded = _exclusion_ids(cur, exclude_session_id) + sorted(private)
        not_excluded = f"session_id NOT IN ({_in(excluded)})" if excluded else "TRUE"
        if indexed:
            # Chats this reader can never see would only use up the newest-first limits.
            scope = _scope_ids(cur, api_user_id, reader)
            where, where_params = not_excluded, list(excluded)
            if scope is not None:
                where += " AND session_id = ANY(%s)"
                where_params.append(scope)
            workers, path["partial"] = _indexed_search(
                conn, cur, terms, where, where_params, me, excluded, scope, fetch_sessions, acc)
        else:
            with _keep_found(cur, path):
                workers = _raw_search(cur, terms, not_excluded, excluded, me, cached, acc)

    if api_user_id:
        visible = api_user_scope.visible_store_ids(acc, api_user_id)
        acc = {sid: slot for sid, slot in acc.items() if sid in visible}
    hits = [
        SessionSearchHit(
            session_id=sid,
            score=slot["score"],
            last_ts=slot["last_ts"],
            texts=[(role, text) for _n, role, text, _ts in slot["texts"]],
            text_times=[ts for _n, _role, _text, ts in slot["texts"]],
            best=slot["texts"][0][0][0],
            spread=-slot["texts"][0][0][1],
        )
        for sid, slot in acc.items()
        if slot["score"] > 0
    ]
    hits.sort(key=lambda h: (-h.best, h.spread, -h.score, -h.last_ts))
    # Readability is checked best-first, so only the hits that make the cut
    # cost a lookup.
    if reader is not None:
        hits = _first_readable(hits, reader, _SEARCH_SESSION_CAP, key=lambda h: h.session_id)
    hits = hits[:_SEARCH_SESSION_CAP]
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
        recall_message(_as_dict(r["message"]), ts=float(r["ts"] or 0.0))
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
            out.append(msg)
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
            preview, count = (
                _event_preview_sync(cur, store_id) if remote
                else _preview_sync(cur, store_id)
            )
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
        accepted = await run_event_write(
            _append_events_sync, session_id, events,
            generation=self._generations.get(session_id),
        )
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
        for delay in (*_NODE_LOCK_RETRY_DELAYS_SECONDS, None):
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
    ) -> List[SessionSearchHit]:
        """fluid's optional SessionStore recall hook (see
        ``fluid/fluid/store/base.py``) — backs the SessionSearch builtin
        over both the native fluid node tree and the Claude transcript store.
        """
        return await run_sync(_search_sync, list(terms), int(limit), exclude_session_id)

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

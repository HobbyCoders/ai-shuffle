"""Transcript / checkpoint facade for fluid-harness sessions.

Background
----------
With a database configured (every real deployment) a session's transcript
is NOT the legacy pair (CLI JSONL under ``~/.claude/projects`` + the
``session_store_entries`` mirror). It is fluid's parent-linked node DAG:
``fluid_sessions.head_node_id`` points at the leaf, and ``fluid_session_nodes``
holds ``(node_id, parent_id, ts, message)`` rows. ``sessions.sdk_session_id``
then carries the fluid session id (``ses_<hex12>``), not a CLI UUID.

Every app feature that reads "the transcript" (rewind checkpoint resolution,
fork, the ``/live`` reload path) was written against the legacy sources and
therefore sees an EMPTY transcript for a fluid session. This module is the
one place that knows how to read the fluid store for those features.

The central trick: fluid nodes are projected into **JSONL-shaped transcript
entries** — the same ``{"uuid", "type", "message": {"role", "content": [...]}}``
dicts the JSONL parser, the session-store parser, the rewind slicer
(:func:`app.core.jsonl_rewind.compute_rewind_keep_count`), the checkpoint
builder (:func:`app.core.jsonl_rewind.checkpoints_from_entries`) and the DB
anchor matcher (``rewind_db_sync``) already consume. Nothing about slicing,
checkpoint selection or message rendering is re-implemented for fluid; only the
*source* changes, so fluid sessions inherit the exact semantics the legacy path
has today.

Projection is 1:1 and order-preserving: ``entries[i]`` is always
``load_fluid_path()[i]``. Rewind depends on that (a keep-count over entries maps
straight back to the node that must become the new head).

Legacy-session safety: nothing here runs for a pre-fluid session. Every public entry
point is gated on :func:`looks_like_fluid_session_id` (a cheap ``ses_`` prefix
test that a CLI UUID can never satisfy) before any DB work, and the module is
imported lazily at each call site.

One thing here writes OUTSIDE the fluid store: the delegated-CLI re-seed.
The ``claude`` CLI keeps its own conversation and only reconnects to it by
uuid, so a head-move alone would leave it replaying the rewound-away turns —
the module therefore also materializes fluid's post-rewind path as a CLI session
file and repoints the session's ``--resume`` handle at it. See the "Delegated-CLI
re-seed" section.

Reads go straight to SQL rather than through
:class:`~app.core.provider.fluid_pg_store.PgFluidStore` on purpose: these callers
are synchronous request-path helpers, they must work when ``fluid`` itself is not
importable, and the store's per-instance memory cache would just be cold anyway.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import time
import uuid as _uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Collection, Dict, List, Optional, Sequence, Tuple

from app.core.jsonl_rewind import (
    HARNESS_NOTE_ENTRY_FLAG,
    Checkpoint,
    RewindResult,
    checkpoints_from_entries,
    compute_rewind_keep_count,
    is_harness_note,
)

logger = logging.getLogger(__name__)

# fluid's ``new_id("ses")`` (fluid.store.base) — the only id shape a session
# created by the harness can have. A Claude CLI session id is a UUID, so this
# prefix is an exact discriminator between the two transcript worlds.
FLUID_SESSION_ID_PREFIX = "ses_"


# ─── Session identity ────────────────────────────────────────────────────────

def looks_like_fluid_session_id(sdk_session_id: Optional[str]) -> bool:
    """Cheap, DB-free "could this be a fluid session?" test."""
    return bool(sdk_session_id) and str(sdk_session_id).startswith(
        FLUID_SESSION_ID_PREFIX
    )


def new_fluid_session_id() -> str:
    """Mint an id in fluid's own format (``fluid.store.base.new_id('ses')``)."""
    return f"{FLUID_SESSION_ID_PREFIX}{_uuid.uuid4().hex[:12]}"


def is_fluid_session(sdk_session_id: Optional[str]) -> bool:
    """True when *sdk_session_id* names a real row in ``fluid_sessions``.

    Prefix-gated so a legacy session never pays for a query, then CONFIRMED
    against the store. The confirmation matters: the id shape alone would make
    every caller treat a typo'd/deleted id as fluid and serve an empty
    transcript, whereas an unconfirmed id falls through to the legacy readers
    exactly as before — sessions recorded before the fluid cutover keep
    resolving through the JSONL/session-store path.
    """
    if not looks_like_fluid_session_id(sdk_session_id):
        return False
    try:
        return _session_row(str(sdk_session_id)) is not None
    except Exception as exc:  # a DB hiccup must not break the legacy fallback
        logger.debug("fluid session probe failed for %s: %s", sdk_session_id, exc)
        return False


# ─── Raw store reads ─────────────────────────────────────────────────────────

def _session_row(session_id: str) -> Optional[Dict[str, Any]]:
    from app.db.base import get_cursor, get_db

    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "SELECT session_id, head_node_id, created_at FROM fluid_sessions "
            "WHERE session_id = %s",
            (session_id,),
        )
        row = cursor.fetchone()
    return dict(row) if row is not None else None


def _node_rows(session_id: str) -> List[Dict[str, Any]]:
    from app.db.base import get_cursor, get_db

    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "SELECT node_id, parent_id, ts, message FROM fluid_session_nodes "
            "WHERE session_id = %s",
            (session_id,),
        )
        rows = cursor.fetchall()
    return [dict(r) for r in rows]


def _event_rows(session_id: str) -> List[Dict[str, Any]]:
    """The session's durable event log, in emission order.

    ``fluid_session_events`` is the only record of the tool calls a code-mode
    cell makes: ``CodeModeSession._host_call`` emits a ``ToolUse``/``ToolResult``
    pair per in-kernel call, and none of them reach the node tree (the model
    only ever emitted the enclosing ``run_python`` block).
    """
    from app.db.base import get_cursor, get_db

    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "SELECT seq, event FROM fluid_session_events "
            "WHERE session_id = %s ORDER BY seq",
            (session_id,),
        )
        rows = cursor.fetchall()
    return [
        {"seq": dict(r).get("seq"), "event": _as_dict(dict(r).get("event"))}
        for r in rows
    ]


def _event_rows_of_class(
    session_id: str, classes: Sequence[str]
) -> List[Dict[str, Any]]:
    """Like :func:`_event_rows`, but only the given ``_cls`` values.

    Same shape and same ``seq`` order — just filtered in the database. Callers
    that need two or three event classes out of a log with tens of thousands of
    rows must not pay to ship (and JSON-decode) the whole thing; the unfiltered
    read sorts and materializes every payload, which spills to disk on a long
    session. ``event ->> '_cls'`` is a single-key text extraction, which the
    SQLite test shim rewrites to ``json_extract`` (see ``tests/pg_shim.py``).
    """
    from app.db.base import get_cursor, get_db

    if not classes:
        return []
    slots = ", ".join("%s" for _ in classes)
    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            f"SELECT seq, event FROM fluid_session_events "
            f"WHERE session_id = %s AND event ->> '_cls' IN ({slots}) "
            f"ORDER BY seq",
            (session_id, *classes),
        )
        rows = cursor.fetchall()
    return [
        {"seq": dict(r).get("seq"), "event": _as_dict(dict(r).get("event"))}
        for r in rows
    ]


def _has_event_of_class(session_id: str, cls: str) -> bool:
    """Whether the session's log holds at least one event of ``_cls``.

    An existence probe, so the caller can bail before doing any of the real
    work. No ``ORDER BY``, no payloads returned, stops at the first hit.
    """
    from app.db.base import get_cursor, get_db

    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "SELECT 1 FROM fluid_session_events "
            "WHERE session_id = %s AND event ->> '_cls' = %s LIMIT 1",
            (session_id, cls),
        )
        return cursor.fetchone() is not None


def _as_dict(value: Any) -> Dict[str, Any]:
    """``jsonb`` arrives as a dict from psycopg2 but as a JSON string from the
    test shim's SQLite — normalize (mirrors ``fluid_pg_store._as_dict``)."""
    if isinstance(value, dict):
        return value
    try:
        return json.loads(value)
    except Exception:
        return {}


def load_fluid_path(sdk_session_id: str) -> List[Dict[str, Any]]:
    """The session's on-path nodes, root-first (``head`` walked to the root).

    Mirrors ``SessionStore.load_path``: off-path nodes (siblings left behind by
    an earlier rewind/fork) are excluded — they are history, not transcript.
    Returns ``[]`` for an unknown session or a session whose head is NULL (a
    rewind back past the first prompt leaves exactly that).
    """
    meta = _session_row(sdk_session_id)
    if meta is None:
        return []
    nodes = {r["node_id"]: r for r in _node_rows(sdk_session_id)}
    path: List[Dict[str, Any]] = []
    seen: set = set()
    cursor = meta.get("head_node_id")
    while cursor is not None:
        node = nodes.get(cursor)
        if node is None or cursor in seen:  # dangling/looping parent — stop
            break
        seen.add(cursor)
        path.append(node)
        cursor = node.get("parent_id")
    path.reverse()
    return path


# ─── fluid node → JSONL-shaped transcript entry ───────────────────────────────

def _block_to_transcript(block: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """One fluid content block (``ContentBlock.to_dict``) → an Anthropic-shaped
    transcript block. ``Reasoning`` has no transcript analogue (it is opaque
    provider state, never rendered) and maps to None."""
    kind = block.get("kind")
    if kind == "text":
        return {"type": "text", "text": block.get("text") or ""}
    if kind == "thinking":
        return {"type": "thinking", "thinking": block.get("text") or ""}
    if kind == "tooluseblock":
        return {
            "type": "tool_use",
            "id": block.get("id") or "",
            "name": block.get("name") or "",
            "input": block.get("input") or {},
        }
    if kind == "toolresultblock":
        inner = block.get("content") or []
        text = "".join(
            b.get("text") or ""
            for b in inner
            if isinstance(b, dict) and b.get("kind") == "text"
        )
        from app.core.provider.tool_media import tool_result_content
        content = tool_result_content(text, [b for b in inner if isinstance(b, dict) and b.get('kind') == 'image'])
        return {
            "type": "tool_result",
            "tool_use_id": block.get("tool_use_id") or "",
            "content": content,
            "is_error": bool(block.get("is_error")),
        }
    if kind == "image":
        return {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": block.get("media_type") or "",
                "data": block.get("data") or "",
            },
        }
    return None


def _iso(ts: Any) -> Optional[str]:
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat()
    except Exception:
        return None


def _node_to_entry(node: Dict[str, Any], sdk_session_id: str) -> Dict[str, Any]:
    """Project one node row onto a transcript entry.

    ALWAYS returns an entry, even for an unrecognized role or a message whose
    blocks all dropped out: the entries list must stay index-aligned with the
    node path, or the rewind keep-count could not be mapped back to a node.
    Readers already skip entry types they don't understand.
    """
    message = _as_dict(node.get("message"))
    role = message.get("role") or "assistant"
    content = [
        projected
        for projected in (
            _block_to_transcript(b)
            for b in (message.get("content") or [])
            if isinstance(b, dict)
        )
        if projected is not None
    ]
    inner: Dict[str, Any] = {"role": role, "content": content}
    model = (message.get("provider_meta") or {}).get("model")
    if model:
        inner["model"] = model
    entry: Dict[str, Any] = {
        "uuid": node.get("node_id"),
        "parentUuid": node.get("parent_id"),
        "type": role,
        "timestamp": _iso(node.get("ts")),
        "sessionId": sdk_session_id,
        "message": inner,
    }
    if is_harness_note({"message": message}):
        # Model context, not a prompt: ``isMeta`` keeps it out of the chat,
        # checkpoints, search and backfill; the flag keeps rewind from taking
        # it for the next request. Still one entry, so indexes stay aligned.
        entry["isMeta"] = True
        entry[HARNESS_NOTE_ENTRY_FLAG] = True
    return entry


# ─── Code-mode inner calls ───────────────────────────────────────────────────
#
# In code mode the model emits ONE ``run_python`` tool_use per cell; the tools
# the cell calls (Grep, Read, Bash, Task…) are dispatched host-side by
# ``CodeModeSession._host_call``, which emits a ``ToolUse``/``ToolResult`` pair
# per call to the event bus. Those events are persisted to
# ``fluid_session_events`` and never appear in the node tree, so a transcript
# read from nodes alone shows a bare ``run_python`` card where the live chat
# showed the individual tool cards. The helpers below recover the inner calls
# from the event log and splice them back in for read-only renderers.

#: Code-mode's cell tool. Only blocks with this name get inner calls spliced.
_CODE_MODE_TOOL = "run_python"


def _inner_calls_by_block(
    events: Sequence[Dict[str, Any]], outer_ids: set
) -> Dict[str, List[Dict[str, Any]]]:
    """Group the event log's in-kernel tool calls by the block that ran them.

    ``outer_ids`` are the tool_use ids that DO appear in the node tree. Any
    ToolUse/ToolResult carrying an id the node tree does not know about was
    dispatched from inside one of those blocks — the question is which one.

    The engine emits every outer ``ToolUse`` while the assistant message is
    still STREAMING (``NativeLoop._stream_once``), before it has dispatched
    anything, and only then runs the blocks one at a time in order. So an
    assistant message with two tool_use blocks logs
    ``ToolUse(a), ToolUse(b), <a's inner calls>, ToolResult(a), <b's inner
    calls>, ToolResult(b)`` — tracking a single "current" outer id would hand
    every one of a's inner calls to b, because b's ToolUse was seen last.

    The walk therefore keeps an ordered list of OPEN outer ids (an outer
    ``ToolUse`` appends, its ``ToolResult`` removes it) and attributes an inner
    event to the OLDEST one still open, which is the block actually being
    dispatched. Inner events with nothing open are ignored — they belong to the
    engine, not to a cell.

    Returns ``{outer_tool_use_id: [{"id", "name", "input", "output",
    "is_error"}, ...]}`` in first-seen order. An inner ``ToolUse`` with no
    matching result still yields a record, with ``output`` None.
    """
    calls: Dict[str, List[Dict[str, Any]]] = {}
    records: Dict[str, Dict[str, Any]] = {}
    open_outer: List[str] = []

    for row in events:
        event = row.get("event") or {}
        cls = event.get("_cls")
        if cls not in ("ToolUse", "ToolResult"):
            continue
        tool_use_id = event.get("tool_use_id") or ""
        if tool_use_id in outer_ids:
            if cls == "ToolUse":
                if tool_use_id not in open_outer:
                    open_outer.append(tool_use_id)
            elif tool_use_id in open_outer:
                open_outer.remove(tool_use_id)
            continue
        if not open_outer:
            continue
        current = open_outer[0]
        if cls == "ToolUse":
            if tool_use_id in records:
                continue
            record = {
                "id": tool_use_id,
                "name": event.get("name") or "",
                "input": event.get("input") or {},
                "output": None,
                "is_error": False,
            }
            records[tool_use_id] = record
            calls.setdefault(current, []).append(record)
        else:
            record = records.get(tool_use_id)
            if record is None:
                continue
            from app.core.provider.tool_media import tool_result_content
            record["output"] = tool_result_content(event.get("output"), event.get('images'), event.get('ui'))
            record["is_error"] = bool(event.get("is_error"))

    return calls


def _tool_use_blocks(entry: Dict[str, Any]) -> List[Dict[str, Any]]:
    if entry.get("type") != "assistant":
        return []
    content = (entry.get("message") or {}).get("content") or []
    return [
        b for b in content
        if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id")
    ]


def _synthetic_entry(
    uuid_: str,
    parent_uuid: Optional[str],
    role: str,
    block: Dict[str, Any],
    host: Dict[str, Any],
    model: Optional[str],
) -> Dict[str, Any]:
    """One spliced entry, shaped exactly like :func:`_node_to_entry` output."""
    message: Dict[str, Any] = {"role": role, "content": [block]}
    if model:
        message["model"] = model
    return {
        "uuid": uuid_,
        "parentUuid": parent_uuid,
        "type": role,
        "timestamp": host.get("timestamp"),
        "sessionId": host.get("sessionId"),
        "message": message,
    }


def _splice_inner_calls(
    entries: List[Dict[str, Any]], sdk_session_id: str
) -> List[Dict[str, Any]]:
    """Insert each ``run_python`` block's in-kernel calls after its entry.

    Every inner call becomes the same tool_use/tool_result pair a JSON-surface
    call produces, so the shared transform merges it into an ordinary tool card.
    The pair goes between the ``run_python`` tool_use entry and the tool_result
    entry that closes it, which is the order the live feed showed.
    """
    outer_ids = {
        block["id"] for entry in entries for block in _tool_use_blocks(entry)
    }
    has_cells = any(
        block.get("name") == _CODE_MODE_TOOL
        for entry in entries
        for block in _tool_use_blocks(entry)
    )
    if not has_cells:  # nothing to splice — don't pay for the event query
        return entries

    calls = _inner_calls_by_block(_event_rows(sdk_session_id), outer_ids)
    if not calls:
        return entries

    out: List[Dict[str, Any]] = []
    for entry in entries:
        out.append(entry)
        model = (entry.get("message") or {}).get("model")
        parent_uuid = entry.get("uuid")
        for block in _tool_use_blocks(entry):
            if block.get("name") != _CODE_MODE_TOOL:
                continue
            for record in calls.get(block["id"], []):
                use_uuid = f"evt_{record['id']}"
                out.append(_synthetic_entry(
                    use_uuid, parent_uuid, "assistant",
                    {
                        "type": "tool_use",
                        "id": record["id"],
                        "name": record["name"],
                        "input": record["input"],
                    },
                    entry, model,
                ))
                parent_uuid = use_uuid
                if record["output"] is None:
                    continue
                result_uuid = f"{use_uuid}_result"
                out.append(_synthetic_entry(
                    result_uuid, parent_uuid, "user",
                    {
                        "type": "tool_result",
                        "tool_use_id": record["id"],
                        "content": record["output"],
                        "is_error": bool(record["is_error"]),
                    },
                    entry, model,
                ))
                parent_uuid = result_uuid
    return out


def _splice_compaction_cards(
    entries: List[Dict[str, Any]], sdk_session_id: str, *, node_ids: set[str]
) -> List[Dict[str, Any]]:
    """Read-only audit projection; never add cards to rewind's node indexes.

    Use recorder rows (not engine summaries). Whitelist the display metadata
    even for private exports, so sharing cannot pick up a delegated summary or
    internal recovery fields. A persisted node anchor places each boundary
    after the full projected group of the node the engine had reached, even
    when clocks tie or go backwards. ``node_ids`` identifies the original path;
    entries spliced after each node (steers, inner calls) belong to that group.
    Older/missing anchors fall back to engine time (after tied user entries),
    not the time recovery appended the recorder row.
    """
    from app.db.base import get_cursor, get_db

    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "SELECT e.id, e.payload, e.created_at FROM session_events e "
            "JOIN sessions s ON s.id = e.session_id "
            "WHERE s.sdk_session_id = %s "
            "AND e.event_type = 'system.compaction_boundary' ORDER BY e.seq",
            (sdk_session_id,),
        )
        rows = cursor.fetchall()
    cards: List[Dict[str, Any]] = []
    node_indexes: Dict[str, int] = {}
    source_node = None
    for i, entry in enumerate(entries):
        if entry.get("uuid") in node_ids:
            source_node = entry["uuid"]
        if source_node is not None:
            node_indexes[source_node] = i
    anchored: Dict[int, List[Dict[str, Any]]] = {}
    for row in rows:
        payload = _as_dict(row["payload"])
        if payload.get("subtype") != "compact_boundary":
            continue
        data = _as_dict(payload.get("data"))
        metadata = _as_dict(data.get("compact_metadata"))
        safe = {k: metadata[k] for k in (
            "trigger", "pre_tokens", "post_tokens", "context_window",
            "requested_by", "context_post_tokens", "post_tokens_basis",
            "token_basis",
        ) if k in metadata}
        stamp = _iso(data.get("compaction_event_ts")) or str(row["created_at"])
        card = {
            "uuid": row["id"], "type": "system", "subtype": "compact_boundary",
            "timestamp": stamp, "content": "",
            "data": {"compact_metadata": safe},
        }
        anchor = data.get("compaction_after_node_id")
        if isinstance(anchor, str) and anchor in node_indexes:
            # Recorder sequence orders multiple boundaries at the same node.
            anchored.setdefault(node_indexes[anchor], []).append(card)
        else:
            cards.append(card)
    if not cards and not anchored:
        return entries
    cards.sort(key=lambda e: _entry_epoch(e) or 0)
    out: List[Dict[str, Any]] = []
    index = 0
    for entry_index, entry in enumerate(entries):
        stamp = _entry_epoch(entry)
        while index < len(cards) and stamp is not None:
            card_stamp = _entry_epoch(cards[index]) or 0
            if card_stamp > stamp or (card_stamp == stamp and entry.get("type") == "user"):
                break
            out.append(cards[index])
            index += 1
        out.append(entry)
        out.extend(anchored.get(entry_index, []))
    out.extend(cards[index:])
    return out


def latest_turn_compactions(sdk_session_id: str) -> List[Dict[str, Any]]:
    """The engine's ``ContextCompaction`` events since its last
    ``TurnStarted``, as stored event dicts (``seq`` included), oldest first.

    Feeds the connect-time card recovery (#1886): only the last turn can have
    died between the engine persisting a compaction and the recorder writing
    its card, because the next turn starts with a connect.
    """
    from app.db.base import get_cursor, get_db

    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "SELECT seq, event FROM fluid_session_events "
            "WHERE session_id = %s AND event ->> '_cls' = 'ContextCompaction' "
            "AND seq > COALESCE((SELECT MAX(seq) FROM fluid_session_events "
            "WHERE session_id = %s AND event ->> '_cls' = 'TurnStarted'), -1) "
            "ORDER BY seq",
            (sdk_session_id, sdk_session_id),
        )
        rows = cursor.fetchall()
    out: List[Dict[str, Any]] = []
    for row in rows:
        event = dict(_as_dict(dict(row).get("event")))
        event["seq"] = dict(row).get("seq")
        out.append(event)
    return out


def recorded_compaction_cards(app_session_id: str) -> List[Dict[str, Any]]:
    """The session's recorded ``system.compaction_boundary`` rows: ``id``,
    the card's ``compaction_event_id`` and ``compaction_event_ts`` (None on a
    card recorded without them) and ``created_at``."""
    from app.db.base import get_cursor, get_db

    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "SELECT id, payload, created_at FROM session_events "
            "WHERE session_id = %s AND event_type = 'system.compaction_boundary'",
            (app_session_id,),
        )
        rows = cursor.fetchall()
    out: List[Dict[str, Any]] = []
    for row in rows:
        data = _as_dict(_as_dict(row["payload"]).get("data"))
        identity = data.get("compaction_event_id")
        stamp = data.get("compaction_event_ts")
        out.append({
            "id": str(row["id"]),
            "compaction_event_id": identity if isinstance(identity, str) and identity else None,
            "compaction_event_ts": stamp if isinstance(stamp, (int, float)) and stamp else None,
            "created_at": row["created_at"],
        })
    return out


def fluid_transcript_entries(
    sdk_session_id: str, include_inner_calls: bool = False
) -> List[Dict[str, Any]]:
    """The session's transcript as JSONL-shaped entries, root-first.

    This is the facade's core: hand the result to any existing entries-based
    reader (``checkpoints_from_entries``, ``compute_rewind_keep_count``,
    ``jsonl_parser._transform_entries``, ``rewind_db_sync``'s matchers) and it
    behaves exactly as it does for a legacy transcript.

    ``include_inner_calls`` adds read-only audit records: code-mode kernel
    tool calls as ordinary tool_use/tool_result entries, and recorded
    compaction boundaries at their original engine timestamps. It defaults to
    False because the result MUST stay index-aligned with :func:`load_fluid_path` — rewind maps a
    keep-count over entries straight back to the node that becomes the new head,
    and fork and the checkpoint list depend on the same 1:1 mapping. Splicing
    breaks that alignment, so only read-only renderers (``/live``, the detail
    read, the export) may pass True.
    """
    if not looks_like_fluid_session_id(sdk_session_id):
        return []
    nodes = load_fluid_path(sdk_session_id)
    entries = [_node_to_entry(node, sdk_session_id) for node in nodes]
    if not include_inner_calls:
        return entries
    entries = _splice_delivered_steers(entries, nodes, sdk_session_id)
    return _splice_compaction_cards(
        _splice_inner_calls(entries, sdk_session_id), sdk_session_id,
        node_ids={node["node_id"] for node in nodes},
    )


# ─── Mid-turn steers ─────────────────────────────────────────────────────────
#
# fluid delivers a mid-turn steer by appending it to the next tool result the
# model reads (``ToolResultBlock.delivered_steers``); it never becomes a user
# node. A transcript read from the node tree alone therefore lost every steer
# the user typed while a turn ran, although the event log (and the live chat)
# showed it. The read-only renderers get each user steer back as its own user
# entry, right after the tool result that carried it.
#
# The delegated (Claude CLI) engine leaves no such record on its nodes: the
# steer rides a PostToolUse hook answer as ``additionalContext``, which the CLI
# keeps as a ``hook_additional_context`` attachment in its own transcript and
# never echoes on stream-json, so the tool result node fluid stores holds only
# the tool's output. Its only durable trace in fluid is the ``SteerDelivered``
# receipt in the event log, so the splice reads those receipts as well and
# places each one the nodes do not already account for.

#: Marks a spliced steer entry. Not a rewind checkpoint: it has no node.
STEER_ENTRY_FLAG = "fluidSteer"

#: ``fluid.context.steering.STEER_CLOSE``: the marker a native tool result
#: closes a user's interjection with. Copied, not imported (this module never
#: imports fluid); ``tests/core/test_fluid_transcript.py`` pins the two.
_STEER_CLOSE = "[/user interjection]"


def _is_user_steer(steer: Any) -> bool:
    """True for a delivery record of the user's own words.

    A peer agent's message (``sender`` on a node record, ``from`` on a
    receipt) and a harness notice (``origin`` other than ``user``) share the
    delivery queue but were never typed by the user, and the event log does
    not show them as user messages.
    """
    return (
        isinstance(steer, dict)
        and (steer.get("origin") or "user") == "user"
        and steer.get("sender") is None
        and steer.get("from") is None
        and isinstance(steer.get("text"), str)
        and bool(steer["text"].strip())
    )


def steer_receipts(session_id: str, since: float) -> Dict[str, Dict[str, Any]]:
    """``steer id -> SteerDelivered`` for what chat ``session_id``'s engine has
    receipted since ``since`` (epoch seconds; a re-queued message keeps its id)."""
    from app.db.base import get_cursor, get_db

    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "SELECT event FROM fluid_session_events WHERE session_id = "
            "(SELECT sdk_session_id FROM sessions WHERE id = %s) "
            "AND event ->> '_cls' = 'SteerDelivered' ORDER BY seq",
            (session_id,),
        )
        events = [_as_dict(dict(row).get("event")) for row in cursor.fetchall()]
    return {
        steer["id"]: event for event in events if (event.get("ts") or 0) >= since
        for steer in event.get("steers") or [] if isinstance(steer, dict) and steer.get("id")
    }


def _tool_result_blocks(node: Dict[str, Any]) -> List[Dict[str, Any]]:
    blocks = _as_dict(node.get("message")).get("content") or []
    return [
        b for b in blocks
        if isinstance(b, dict) and b.get("kind") == "toolresultblock"
    ]


def _steer_anchor_rows(sdk_session_id: str) -> List[Dict[str, Any]]:
    """``ToolResult`` and ``TurnStarted`` rows reduced to the fields the steer
    placement needs. Extracted in SQL: a tool result's output can be large and
    a long session logs thousands of them."""
    from app.db.base import get_cursor, get_db

    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "SELECT seq, event ->> '_cls' AS cls, event ->> 'turn_id' AS turn_id, "
            "event ->> 'tool_use_id' AS tool_use_id, event ->> 'node_id' AS node_id "
            "FROM fluid_session_events WHERE session_id = %s "
            "AND event ->> '_cls' IN ('ToolResult', 'TurnStarted') ORDER BY seq",
            (sdk_session_id,),
        )
        return [dict(row) for row in cursor.fetchall()]


def _logged_steers(
    sdk_session_id: str,
    nodes: Sequence[Dict[str, Any]],
    recorded_ids: set,
    recorded_texts: Dict[str, int],
) -> List[Tuple[int, str]]:
    """``(node index, text)`` for each user steer whose only record is its
    ``SteerDelivered`` receipt, in delivery order.

    A receipt the nodes already account for is skipped, so a steer is never
    shown twice: matched by id, or by text when the steer has no id. A steer
    in a node of its own ("Send now" cut a reply) goes at that node, whose
    marked text is not shown. Any other goes after the node holding the tool
    result it joined the turn on:

    1. the ``tool_use_id`` the receipt names (the delegated engine's hook lane);
    2. otherwise a tool result of the same turn whose text carries the steer
       in the user's interjection marker (a native turn written before nodes
       recorded ``delivered_steers``);
    3. otherwise the turn's first tool result logged after the receipt (the
       hook answer is written, and receipted, before the CLI emits the result
       it rides on; a stdin frame joins at the next tool boundary), else its
       last one before it (a stdin frame that found no later tool call);
    4. otherwise, for a turn with no tool result on the path, the last node of
       that turn written before the receipt.

    A receipt whose tool result or turn is not on the path (rewound away, or
    past a fork point) is not shown: that steer is no longer part of this
    transcript.
    """
    pending: List[Tuple[int, Dict[str, Any], Dict[str, Any]]] = []
    placed: List[Tuple[int, str]] = []
    node_index = {node.get("node_id"): i for i, node in enumerate(nodes)}
    for row in _event_rows_of_class(sdk_session_id, ["SteerDelivered"]):
        event = row["event"]
        own = node_index.get(event.get("node_id")) if event.get("node_id") else None
        if own is not None and not is_harness_note(
            {"message": _as_dict(nodes[own].get("message"))}
        ):
            continue  # delivered as a node of its own: already an entry
        for steer in event.get("steers") or []:
            if not _is_user_steer(steer):
                continue
            steer_id = steer.get("id")
            if steer_id is not None:
                if steer_id in recorded_ids:
                    continue
                recorded_ids.add(steer_id)
            elif recorded_texts.get(steer["text"]):
                recorded_texts[steer["text"]] -= 1
                continue
            if own is not None:
                placed.append((own, steer["text"]))
                continue
            pending.append((row["seq"] or 0, event, steer))
    if not pending:
        return placed

    result_index: Dict[str, int] = {}
    result_text: Dict[str, str] = {}
    for i, node in enumerate(nodes):
        for block in _tool_result_blocks(node):
            tool_use_id = block.get("tool_use_id")
            if not tool_use_id:
                continue
            result_index[tool_use_id] = i
            result_text[tool_use_id] = "".join(
                part.get("text") or ""
                for part in (block.get("content") or [])
                if isinstance(part, dict)
            )
    turn_results: Dict[str, List[Tuple[int, str]]] = {}
    turn_start: Dict[str, int] = {}
    for row in _steer_anchor_rows(sdk_session_id):
        turn = row.get("turn_id")
        if not turn:
            continue
        if row.get("cls") == "ToolResult":
            if row.get("tool_use_id") in result_index:
                turn_results.setdefault(turn, []).append(
                    (row.get("seq") or 0, row["tool_use_id"])
                )
        elif row.get("node_id") in node_index:
            turn_start[turn] = node_index[row["node_id"]]

    for seq, event, steer in pending:
        text = steer["text"]
        named = steer.get("tool_use_id")
        if named:
            if named in result_index:
                placed.append((result_index[named], text))
            continue  # its tool result is off the path, and so is the steer
        turn = event.get("turn_id")
        results = turn_results.get(turn, []) if turn else []
        marked = f"{text}\n{_STEER_CLOSE}"
        inline = [t for _, t in results if marked in result_text.get(t, "")]
        later = [t for s, t in results if s > seq]
        earlier = [t for s, t in results if s < seq]
        chosen = (inline or later or earlier[-1:] or [None])[0]
        anchor: Optional[int] = None
        if chosen is not None:
            anchor = result_index[chosen]
        elif turn in turn_start:
            anchor = turn_start[turn]
            stamp = event.get("ts")
            if isinstance(stamp, (int, float)) and stamp > 0:
                for i in range(anchor + 1, len(nodes)):
                    node_ts = nodes[i].get("ts")
                    if not isinstance(node_ts, (int, float)) or node_ts > stamp:
                        break
                    anchor = i
        if anchor is not None:
            placed.append((anchor, text))
    return placed


def _splice_delivered_steers(
    entries: List[Dict[str, Any]],
    nodes: Sequence[Dict[str, Any]],
    sdk_session_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Insert a user entry for each steer the user typed into a running turn.

    ``entries`` must still be index-aligned with ``nodes``. A native turn
    records its steers on the tool result that carried them; a steer only the
    event log knows about (the delegated engine's) is placed by
    :func:`_logged_steers` when ``sdk_session_id`` is given.
    """
    steers_at: List[List[str]] = [[] for _ in nodes]
    recorded_ids: set = set()
    recorded_texts: Dict[str, int] = {}
    for i, node in enumerate(nodes):
        for block in _tool_result_blocks(node):
            for steer in block.get("delivered_steers") or []:
                if not _is_user_steer(steer):
                    continue
                steers_at[i].append(steer["text"])
                if steer.get("id") is not None:
                    recorded_ids.add(steer["id"])
                else:
                    recorded_texts[steer["text"]] = recorded_texts.get(steer["text"], 0) + 1
    if sdk_session_id:
        for i, text in _logged_steers(sdk_session_id, nodes, recorded_ids, recorded_texts):
            steers_at[i].append(text)

    out: List[Dict[str, Any]] = []
    for entry, steers in zip(entries, steers_at):
        out.append(entry)
        for index, text in enumerate(steers):
            out.append({
                "uuid": f"{entry.get('uuid')}_steer_{index}",
                "parentUuid": entry.get("uuid"),
                "type": "user",
                "timestamp": entry.get("timestamp"),
                "sessionId": entry.get("sessionId"),
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": text}],
                },
                STEER_ENTRY_FLAG: True,
            })
    return out


# ─── Checkpoints ─────────────────────────────────────────────────────────────

def get_fluid_checkpoints(sdk_session_id: str) -> List[Checkpoint]:
    """Rewind checkpoints for a fluid session (uuid == fluid ``node_id``).

    Same population and ordering rules as
    :meth:`JSONLRewindService.get_checkpoints` — they share
    :func:`checkpoints_from_entries` — so tool-result-only user nodes are
    excluded and the list lines up with the prompts the event log records.
    """
    return checkpoints_from_entries(fluid_transcript_entries(sdk_session_id))


def get_all_fluid_prompts(sdk_session_id: str) -> List[Checkpoint]:
    """Every user prompt the engine ever stored for the session, in no order.

    Unlike :func:`get_fluid_checkpoints` this includes the prompts an earlier
    rewind left off the path: whoever asks which prompt a message is must see
    everything it could be.
    """
    return [cp for cp in checkpoints_from_entries(
        [_node_to_entry(node, sdk_session_id) for node in _node_rows(sdk_session_id)]
    ) if cp.role == "user"]


def has_acp_turn(sdk_session_id: str) -> bool:
    """Whether any turn of the session ran on an ACP agent (Antigravity)."""
    from app.db.base import get_cursor, get_db

    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "SELECT 1 FROM fluid_session_events WHERE session_id = %s "
            "AND event ->> '_cls' = 'TurnStarted' "
            "AND event ->> 'provider' IN ('antigravity', 'acp') LIMIT 1",
            (sdk_session_id,),
        )
        return cursor.fetchone() is not None


# ─── Rewind ──────────────────────────────────────────────────────────────────

def _count_user_prompts(entries: List[Dict[str, Any]]) -> int:
    return len([cp for cp in checkpoints_from_entries(entries) if cp.role == "user"])


def rewind_fluid_session(
    sdk_session_id: str,
    target_uuid: str,
    include_response: bool = True,
    target_role: str = "user",
    *,
    reset_session_id: Optional[str] = None,
    log_events: Sequence[Dict[str, Any]] = (),
    stop: Optional[threading.Event] = None,
) -> RewindResult:
    """Rewind a fluid session by moving its head to an earlier node.

    This is fluid's native rewind (``fluid.events.ops.Rewind`` /
    ``NativeLoop``'s handler): nothing is deleted, the head simply moves back
    up the parent chain. Nodes after the new head stay in the tree but off-path,
    so ``load_path`` — and therefore the prompt the next turn builds — stops at
    the checkpoint, and that next turn appends a sibling branch.

    WHERE it cuts is decided by :func:`compute_rewind_keep_count`, the same
    function the JSONL truncation and the session-store truncation use, so a
    rewind lands on the same message under fluid as it does on the legacy path.

    ``log_events`` are the chat's own record of the cut, for the event log of
    ``reset_session_id``. They commit with the head, or neither does. So does
    dropping the Claude Code resume handle, whose conversation still holds the
    removed messages; ``dropped_cli_session`` tells the caller to re-seed.

    ``stop`` says the request was cancelled. A claim from then on must not land:
    the chat is free again, and it would take the session from a newer engine.
    """
    # The pooled engine is evicted first, but its last writes can still be on their
    # way and landing later would undo the rewind. The claim waits them out, so the
    # path read below includes them, and refuses them from here on.
    from app.core.provider.fluid_pg_store import _claim_session_sync

    try:
        generation = _claim_session_sync(sdk_session_id, stop=stop or threading.Event())
    except Exception as exc:
        logger.warning("Rewind of %s could not take the session: %r", sdk_session_id, exc)
        return RewindResult(
            success=False,
            message="Fluid rewind failed",
            error="A write to this chat is still finishing. Try the rewind again in a moment.",
        )
    path = load_fluid_path(sdk_session_id)
    if not path:
        return RewindResult(
            success=False,
            message="Fluid rewind failed",
            error=f"No fluid transcript found for session {sdk_session_id}",
        )
    entries = [_node_to_entry(node, sdk_session_id) for node in path]

    keep_count, error = compute_rewind_keep_count(
        entries, target_uuid, include_response, target_role
    )
    if keep_count is None:
        return RewindResult(
            success=False, message="Fluid rewind failed", error=error
        )

    new_head = path[keep_count - 1]["node_id"] if keep_count > 0 else None
    # The claim above keeps every other writer off this handle until the move.
    had_cli_session = bool(get_cli_session_id(sdk_session_id))
    if not _set_head(sdk_session_id, new_head, generation, reset_session_id=reset_session_id,
                     log_events=log_events):
        return RewindResult(
            success=False,
            message="Fluid rewind failed",
            error="The session was continued while this rewind was running.",
        )

    return RewindResult(
        success=True,
        message="Fluid session head moved",
        checkpoint_uuid=target_uuid,
        messages_removed=len(entries) - keep_count,
        remaining_user_turns=_count_user_prompts(entries[:keep_count]),
        writer_generation=generation,
        dropped_cli_session=had_cli_session,
    )


def _set_head(
    session_id: str, node_id: Optional[str], generation: Optional[int], *,
    reset_session_id: Optional[str] = None,
    log_events: Sequence[Dict[str, Any]] = (),
) -> bool:
    """Move the head, unless another writer has claimed the session since.

    A rewind's thread outlives its request, and a connect made in between owns
    the session by then.
    """
    from app.db.session_events import with_lock_retry

    return with_lock_retry(reset_session_id or session_id, len(log_events), lambda: _set_head_once(
        session_id, node_id, generation, reset_session_id, log_events))


def _set_head_once(
    session_id: str, node_id: Optional[str], generation: Optional[int],
    reset_session_id: Optional[str], log_events: Sequence[Dict[str, Any]],
) -> bool:
    from app.db import turns as turns_db
    from app.db.base import get_cursor, get_db
    from app.db.session_events import append_events_in

    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            # The Claude Code conversation behind the old handle still holds what
            # is removed here. Without a handle the next connect writes a new one
            # from the kept path, whatever becomes of the re-seed after this.
            "UPDATE fluid_sessions SET head_node_id = %s, cli_session_id = NULL, "
            "cli_resume_recovery = NULL WHERE session_id = %s AND writer_generation = %s",
            (node_id, session_id, generation),
        )
        moved = bool(cursor.rowcount)
        if moved and reset_session_id:
            # The move, the chat's record of it and "that failure no longer
            # applies" land together or not at all. The log goes first: every
            # writer takes a chat's event counter before its session row.
            if log_events:
                append_events_in(conn, reset_session_id, list(log_events))
            turns_db.mark_conversation_reset(reset_session_id, cursor=cursor)
        return moved


# ─── Deletion ────────────────────────────────────────────────────────────────

def delete_fluid_session_data(sdk_session_id: str) -> int:
    """Purge a fluid session's transcript rows; returns the rows removed.

    The fluid analogue of the session-store purge in
    ``_cleanup_session_artifacts``: ``sessions`` has no foreign key into the
    ``fluid_*`` tables, so without this a deleted session's full transcript
    stays orphaned forever. A caller that still needs the delegated-CLI handle
    must read :func:`get_cli_session_id` BEFORE calling this — the handle lives
    on the ``fluid_sessions`` row this drops.

    Prefix-gated like every other entry point here, so a legacy session never
    reaches the database.
    """
    if not looks_like_fluid_session_id(sdk_session_id):
        return 0

    from app.db.base import get_cursor, get_db

    removed = 0
    with get_db() as conn:
        cursor = get_cursor(conn)
        for table in ("fluid_session_nodes", "fluid_session_events", "fluid_sessions"):
            cursor.execute(
                f"DELETE FROM {table} WHERE session_id = %s",
                (sdk_session_id,),
            )
            removed += cursor.rowcount or 0
    return removed


# ─── Delegated-CLI re-seed ───────────────────────────────────────────────────
#
# The rewind above moves fluid's head, which is the whole truth for a NATIVE
# session: fluid rebuilds the prompt from ``load_path`` on every turn, so the
# rewound-away turns are simply gone.
#
# The DELEGATED (claude CLI) engine is different. It does not receive the
# conversation — it receives only the new user turn and reconnects to its own
# history via ``--resume <cli_session_id>`` (see ``DelegatedLoop._build_argv``;
# ``EngineCaps.rewind = False``). So after a head-move the CLI would replay
# the turns fluid just dropped. **fluid owns the context**, so
# the rewind materializes fluid's post-rewind path as a CLI-format session file
# under a FRESH CLI uuid and points the session at it. The next turn's
# ``--resume`` then reconnects to a conversation that ends exactly where the
# user rewound to.
#
# The file format is the same one ``app.core.jsonl_rewind`` truncates in place
# on the legacy path: one JSON object per line under
# ``<projects>/<encoded cwd>/<cli uuid>.jsonl``, each carrying a
# ``uuid``/``parentUuid`` chain and the session's uuid in ``sessionId``. Fields
# the CLI writes for its own bookkeeping (``version``, ``gitBranch``,
# ``entrypoint``, ``promptId``, attachment/queue-operation lines, the trailing
# ``last-prompt`` record) are omitted — they are provenance, not conversation,
# and the CLI accepts a file without them (verified against the CLI once
# bundled with claude-agent-sdk; re-check on CLI upgrades).


#: CLI transcript entry kinds we can materialize. Everything else fluid's
#: projection can produce (or a future projection might) is provenance, not
#: conversation, and is dropped rather than guessed at.
_RESEEDABLE_TYPES = ("user", "assistant")


@dataclass
class ReseedResult:
    """Outcome of :func:`reseed_delegated_cli_session`.

    ``status`` is one of:

    * ``"reseeded"`` — a synthetic transcript was written and
      ``fluid_sessions.cli_session_id`` now points at it.
    * ``"cleared"``  — the rewind emptied the transcript, so the stored handle
      was dropped; the next turn starts a fresh CLI conversation (which is
      exactly an empty context).
    * ``"skipped"``  — the session has no delegated CLI conversation to diverge
      from (native engine, or delegated but never spawned), so there is nothing
      to re-seed and nothing to warn about.
    * ``"failed"``   — the materialization or the store write failed and the
      stored handle is unchanged. A rewind has dropped it by then, so the next
      connect re-seeds.
    * ``"superseded"`` — another writer claimed the session during the re-seed.
      Its handle and event numbers stand: this re-seed stored nothing more.
    """

    status: str
    cli_session_id: Optional[str] = None
    entries_written: int = 0
    path: Optional[str] = None
    error: Optional[str] = None


def get_cli_session_id(sdk_session_id: str) -> Optional[str]:
    """The delegated CLI's ``--resume`` handle for this fluid session, if any.

    Non-NULL only for a session whose delegated engine actually spawned the CLI
    (``DelegatedLoop`` writes the uuid back off the ``init`` frame — PR #811),
    which makes it the precise discriminator for "this session has a CLI
    conversation that a rewind would leave stale".
    """
    from app.db.base import get_cursor, get_db

    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "SELECT cli_session_id FROM fluid_sessions WHERE session_id = %s",
            (sdk_session_id,),
        )
        row = cursor.fetchone()
    if row is None:
        return None
    return dict(row).get("cli_session_id")


class SessionSuperseded(Exception):
    """Another writer claimed the session after this write's owner did."""


def _require_owner(cursor: Any, session_id: str, generation: Optional[int]) -> None:
    """Inside a write's transaction: hold the owner fixed until it commits, or raise.

    A claim's update waits for this row lock, so the claim's reads include the
    write. Without a ``generation`` the caller is the only writer there is.
    """

    if generation is None:
        return
    cursor.execute(
        "SELECT 1 FROM fluid_sessions WHERE session_id = %s "
        "AND writer_generation = %s FOR SHARE",
        (session_id, generation),
    )
    if cursor.fetchone() is None:
        raise SessionSuperseded(session_id)


def _set_cli_session_id(
    sdk_session_id: str, cli_session_id: Optional[str], *, generation: Optional[int] = None,
    recovery: Optional[Dict[str, Any]] = None,
) -> None:
    """Store the handle the next turn will ``--resume``.

    With it, in the same row update, ``fluid_sessions.cli_resume_recovery``:
    ``recovery`` with ``"handle"`` set to this handle when given (a delegated
    recovery re-seed), else NULL, as a new handle owes nothing.

    Plain SQL for the same reason every other write here is (module docstring):
    this runs on a synchronous request path that must work without ``fluid``
    importable. ``PgFluidStore``'s per-instance cache is not a hazard — the
    rewind endpoint evicts the pooled client before touching the transcript, so
    the next turn builds a fresh store that reads this row from the database.
    """
    from app.db.base import get_cursor, get_db

    with get_db() as conn:
        cursor = get_cursor(conn)
        _require_owner(cursor, sdk_session_id, generation)
        marker = (
            json.dumps({**recovery, "handle": cli_session_id})
            if recovery is not None and cli_session_id else None
        )
        cursor.execute(
            "UPDATE fluid_sessions SET cli_session_id = %s, "
            "cli_resume_recovery = %s WHERE session_id = %s",
            (cli_session_id, marker, sdk_session_id),
        )


def _cli_timestamp(value: Any) -> str:
    """Transcript timestamp in the CLI's own format (``...Z``, not ``+00:00``)."""
    if isinstance(value, str) and value:
        return value.replace("+00:00", "Z")
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _paired_tool_ids(entries: Sequence[Dict[str, Any]]) -> set:
    """Tool ids that have BOTH a ``tool_use`` and its ``tool_result`` on the path.

    A rewind cuts at a user-prompt boundary so pairs normally survive intact,
    but a half pair is fatal on replay (the API rejects a ``tool_use`` with no
    result, and a ``tool_result`` with no preceding use), and a projection gap
    must not be able to poison the whole re-seed. Unpaired blocks are dropped.
    """
    uses: set = set()
    results: set = set()
    for entry in entries:
        for block in (entry.get("message") or {}).get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("id"):
                uses.add(block["id"])
            elif block.get("type") == "tool_result" and block.get("tool_use_id"):
                results.add(block["tool_use_id"])
    return uses & results


def _reseed_blocks(
    content: Any, paired: set
) -> Optional[Any]:
    """Filter one entry's content down to blocks that can be safely replayed.

    Returns None when nothing survives (the entry itself is then dropped).

    * ``thinking`` blocks go: fluid's projection carries no ``signature`` and the
      API rejects an unsigned thinking block on replay. They are model scratch
      space, not conversation, so losing them costs the re-seeded context
      nothing.
    * unpaired ``tool_use`` / ``tool_result`` blocks go (see
      :func:`_paired_tool_ids`).
    * a user turn that is nothing but text collapses to a plain string, which is
      exactly how the CLI records a human prompt.
    """
    if isinstance(content, str):
        return content or None
    if not isinstance(content, list):
        return None

    kept: List[Dict[str, Any]] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "thinking":
            continue
        if kind == "tool_use" and block.get("id") not in paired:
            continue
        if kind == "tool_result" and block.get("tool_use_id") not in paired:
            continue
        kept.append(block)
    if not kept:
        return None
    if all(b.get("type") == "text" for b in kept):
        text = "\n".join(b.get("text") or "" for b in kept).strip()
        return text or None
    return kept


def build_cli_transcript_entries(
    entries: Sequence[Dict[str, Any]],
    cli_session_id: str,
    working_dir: str,
) -> List[Dict[str, Any]]:
    """Project fluid transcript entries onto CLI session-file entries.

    Pure — no DB, no filesystem — so the shape is unit-testable on its own.

    Invariants the CLI depends on and the tests pin:

    * every entry carries a fresh ``uuid``; ``parentUuid`` is the previous
      kept entry's uuid and ``None`` on the first, so the file is one
      unbroken chain (fluid node ids are ``nod_...``, not uuids, and reusing
      them would also make two different conversations share message ids);
    * every entry's ``sessionId`` is *this* file's uuid — the CLI keys its
      resume on the filename and cross-checks the field;
    * the first entry is always a ``user`` turn (the API refuses a history that
      opens on the assistant).
    """
    paired = _paired_tool_ids(entries)
    out: List[Dict[str, Any]] = []
    parent_uuid: Optional[str] = None

    for entry in entries:
        if entry.get("type") not in _RESEEDABLE_TYPES:
            continue
        message = entry.get("message") or {}
        role = message.get("role")
        if role not in _RESEEDABLE_TYPES:
            continue
        content = _reseed_blocks(message.get("content"), paired)
        if content is None:
            continue
        # A history opening on an assistant turn is rejected upstream; that can
        # only happen if the leading user turn dropped out above.
        if not out and role != "user":
            continue

        entry_uuid = str(_uuid.uuid4())
        line: Dict[str, Any] = {
            "parentUuid": parent_uuid,
            "isSidechain": False,
            "userType": "external",
            "cwd": working_dir,
            "sessionId": cli_session_id,
            "type": role,
            "uuid": entry_uuid,
            "timestamp": _cli_timestamp(entry.get("timestamp")),
        }
        if role == "user" and entry.get("isCompactSummary"):
            # The summary of an earlier CLI compaction, flagged the way the
            # CLI flags its own (see :func:`_after_compaction`).
            line["isCompactSummary"] = True
        if role == "user" and is_harness_note(entry):
            # The CLI still sends an isMeta line to the model; it never shows it.
            line["isMeta"] = True
        if role == "user":
            line["message"] = {"role": "user", "content": content}
        else:
            line["message"] = {
                "id": f"msg_{_uuid.uuid4().hex[:24]}",
                "type": "message",
                "role": "assistant",
                "model": message.get("model") or "<synthetic>",
                "content": content if isinstance(content, list) else [
                    {"type": "text", "text": content}
                ],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                },
            }
        out.append(line)
        parent_uuid = entry_uuid

    return out


#: Longest project dir name the CLI keeps whole. A longer encoded cwd is cut
#: to this many characters and gets ``-<hash>`` appended (Claude Code 2.1.285).
CLI_PROJECT_DIR_MAX = 200

#: How much of a CLI transcript's end :func:`cli_transcript_prompt_tail` reads.
CLI_TRANSCRIPT_TAIL_BYTES = 1024 * 1024

_CLI_HANDLE_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
)


def cli_project_dir_name(path: str) -> str:
    """The project dir name Claude Code gives ``path``: every character other
    than an ASCII letter or digit becomes ``-``.

    ``jsonl_parser.get_project_dir_name`` keeps ``.``, ``_`` and other symbols,
    so for a cwd such as ``...\\.claude\\worktrees\\a_b`` it names a directory
    the CLI never looks in. Names longer than :data:`CLI_PROJECT_DIR_MAX` are
    returned whole; :func:`_cli_project_dir` applies the CLI's shortening.
    Like JavaScript's non-Unicode regex, replace each UTF-16 code unit (an
    astral character becomes two hyphens).
    """
    units = str(path).encode("utf-16-le", errors="surrogatepass")
    return "".join(
        chr(code) if code < 128 and chr(code).isalnum() else "-"
        for lo, hi in zip(units[::2], units[1::2]) for code in [lo | hi << 8]
    )


def _cli_project_dir(root: Path, working_dir: str) -> Path:
    """Where the CLI keeps transcripts for ``working_dir`` under ``root``."""
    name = cli_project_dir_name(working_dir)
    if len(name) <= CLI_PROJECT_DIR_MAX:
        return root / name
    # Claude Code 2.1.319: a signed 32-bit (31 * hash + charCodeAt) hash
    # of the ORIGINAL cwd, absolute value, base 36. Never select a sibling by
    # prefix: even a unique foreign handle may fail its first --resume.
    hashed = 0
    units = str(working_dir).encode("utf-16-le", errors="surrogatepass")
    for lo, hi in zip(units[::2], units[1::2]):
        hashed = (31 * hashed + (lo | hi << 8)) & 0xFFFFFFFF
    if hashed & 0x80000000:
        hashed -= 0x100000000
    value = abs(hashed)
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    suffix = ""
    while value:
        value, digit = divmod(value, 36)
        suffix = digits[digit] + suffix
    return root / f"{name[:CLI_PROJECT_DIR_MAX]}-{suffix or '0'}"


def cli_projects_root(env: Optional[Dict[str, str]] = None) -> Path:
    """The CLI's transcript root: ``$CLAUDE_CONFIG_DIR/projects`` when the
    CLI's env (``env``, else this process's) sets it, else the app setting."""
    config_dir = (env or {}).get("CLAUDE_CONFIG_DIR") or os.environ.get(
        "CLAUDE_CONFIG_DIR"
    )
    if config_dir:
        return Path(config_dir) / "projects"
    from app.core.config import settings

    return Path(settings.get_claude_projects_dir)


def find_cli_transcript(
    cli_session_id: str,
    projects_dir: Path,
    working_dir: Optional[str] = None,
) -> Optional[Path]:
    """The ``<handle>.jsonl`` file ``--resume <handle>`` would load, or None.

    With a runtime cwd, only accept that cwd's exact project dirs (absolute
    or resolved), including the hash of a long cwd. A newly reseeded handle has no CLI
    index yet: even a UNIQUE
    global match can fail its first --resume from another folder. Accepting
    that match masks cwd changes and prevents connect-time self-healing.
    Already-indexed handles may work cross-folder; conservatively reseeding
    those from Fluid is safer than silently starting with empty context.
    Without a cwd, a diagnostic lookup can scan for a unique global match.
    Returns None for an unavailable file or a handle that is not a plain id.
    """
    if not cli_session_id or not set(cli_session_id) <= _CLI_HANDLE_CHARS:
        return None
    root = Path(projects_dir)
    if not root.is_dir():
        return None
    name = f"{cli_session_id}.jsonl"
    if working_dir:
        for cwd in dict.fromkeys(
            (os.path.abspath(working_dir), os.path.realpath(working_dir))
        ):
            candidate = _cli_project_dir(root, cwd) / name
            if candidate.is_file():
                return candidate
        return None
    found = [c for c in root.glob(f"*/{name}") if c.is_file()]
    return found[0] if len(found) == 1 else None


def prompt_text(content: Any) -> Optional[str]:
    """A user message's prompt text, or None when it is not a typed prompt.

    Text blocks are joined with newlines and stripped, the same way
    :func:`build_cli_transcript_entries` collapses a text-only user turn. A
    message carrying a ``tool_result`` is a tool echo, not a prompt.
    """
    if isinstance(content, str):
        return content.strip() or None
    if not isinstance(content, list):
        return None
    texts: List[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "tool_result":
            return None
        if kind == "text":
            texts.append(block.get("text") or "")
    joined = "\n".join(texts).strip()
    return joined or None


@dataclass(frozen=True)
class AmbiguousPrompt:
    """This CLI entry could be a notification, not a submitted turn."""

    text: str


def cli_transcript_prompt_tail(
    path: Path, tail_bytes: int = CLI_TRANSCRIPT_TAIL_BYTES
) -> Tuple[List[str | AmbiguousPrompt], bool]:
    """``(user prompt evidence, whole file read)`` for a CLI transcript.

    The prompts come from the last ``tail_bytes``, oldest first. A partial
    first line and lines that are not JSON are skipped, and so are the CLI's
    meta and compaction-summary entries. The flag is False when the file is
    longer than ``tail_bytes``, so earlier prompts were not read, and when it
    holds a compaction summary: a transcript re-seeded from a compacted
    context starts at that summary, so the prompts before it are not in the
    file at all (:func:`_after_compaction`).
    """
    with open(path, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        start = max(0, size - tail_bytes)
        # Include the preceding byte: if it is a newline, the first entry
        # inside the budget is complete and may be our only evidence.
        handle.seek(max(0, start - 1))
        data = handle.read()
    lines = data.split(b"\n")
    if start > 0:
        lines = lines[1:]
    prompts: List[str | AmbiguousPrompt] = []
    summarized = False
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("type") != "user":
            continue
        if entry.get("isCompactSummary"):
            summarized = True
            continue
        if entry.get("isMeta"):
            continue
        content = (entry.get("message") or {}).get("content")
        text = prompt_text(content)
        if not text:
            continue
        # Only the CLI's single, bare notification block is ambiguous. Do
        # not classify multipart submissions by their flattened text.
        if (not entry.get("promptId") and text == "[Request interrupted by user]"
                and content == [{"type": "text", "text": text}]):
            prompts.append(AmbiguousPrompt(text))
        else:
            prompts.append(text)
    return prompts, start == 0 and not summarized


#: How many of fluid's latest prompts :func:`cli_prompts_cover` lines up.
CLI_PROMPT_MATCH_WINDOW = 3

# "/name args": a command the delegated leg hands the CLI unexpanded. The CLI
# records its own command entries for it, not this text. "/some/path ..." is
# not a command.
_SLASH_COMMAND = re.compile(r"^/[A-Za-z][\w:.-]*(?:\s|$)")


def is_slash_command_prompt(text: str) -> bool:
    """Whether a prompt is a slash command the CLI records in its own form."""
    return bool(_SLASH_COMMAND.match(text))


def cli_prompts_cover(
    fluid_prompts: Sequence[str],
    cli_prompts: Sequence[str | AmbiguousPrompt],
    *,
    complete: bool,
    window: int = CLI_PROMPT_MATCH_WINDOW,
) -> bool:
    """Whether a CLI transcript ends on fluid's latest turns.

    ``fluid_prompts`` are the typed prompts on fluid's path, oldest first;
    ``cli_prompts`` those read from the CLI transcript's tail, and
    ``complete`` says whether that tail is the whole file.

    CLI entries whose text is not one of fluid's prompts are dropped first:
    mid-turn steers, "[Request interrupted by user]" markers and command
    wrappers are written into the CLI transcript but never become prompt
    nodes in fluid. Slash-command prompts are left out on both sides, because
    the CLI records its own command entries instead of the typed text. The
    CLI's remaining prompts must then end with fluid's last ``window``
    prompts, in order. A turn that ran on another provider is therefore
    caught even when its prompt repeats an earlier one ("continue"): the
    CLI's sequence then ends one prompt short.

    When the tail was cut and holds fewer than ``window`` of fluid's prompts,
    what it holds must be the end of fluid's window. A cut tail with none of
    them (one very long turn) gives no evidence either way and counts as
    covered, unless an ambiguous entry collides with an unproven prompt.
    A steer whose text equals one of fluid's prompts breaks the
    match and costs a re-seed, which is the safe direction.
    """
    ours = [p for p in fluid_prompts if not is_slash_command_prompt(p)]
    if not ours:
        return True
    known = set(ours)
    theirs = [p for p in cli_prompts if isinstance(p, str) and p in known]
    expected = ours[-window:]
    if len(theirs) >= len(expected):
        return theirs[-len(expected):] == expected
    missing = len(expected) - len(theirs)
    if complete or theirs != expected[missing:]:
        return False
    # A shortened tail normally cannot speak for the unseen prefix. If we
    # actually saw a candidate for one of those turns, require independent
    # submission evidence instead of letting truncation vouch for it.
    return not any(
        isinstance(p, AmbiguousPrompt) and p.text in expected[:missing]
        for p in cli_prompts
    )


def _write_cli_transcript(
    lines: Sequence[Dict[str, Any]],
    cli_session_id: str,
    working_dir: str,
    projects_dir: Optional[Path] = None,
) -> Path:
    """Write the materialized transcript to ``<projects>/<cwd>/<uuid>.jsonl``.

    The cwd is encoded the way the CLI encodes it (:func:`cli_project_dir_name`).

    Atomic (temp file + rename in the same directory), matching how
    ``JSONLRewindService.truncate_to_checkpoint`` rewrites a transcript: a
    half-written session file is one the CLI would refuse to resume.
    """
    from app.core.config import settings

    root = Path(projects_dir or settings.get_claude_projects_dir)
    project_dir = _cli_project_dir(root, working_dir)
    project_dir.mkdir(parents=True, exist_ok=True)
    target = project_dir / f"{cli_session_id}.jsonl"

    temp_fd, temp_path = tempfile.mkstemp(
        dir=project_dir, prefix=".reseed_", suffix=".jsonl"
    )
    try:
        with os.fdopen(temp_fd, "w", encoding="utf-8") as handle:
            for line in lines:
                handle.write(json.dumps(line) + "\n")
        os.replace(temp_path, target)
    except Exception:
        if os.path.exists(temp_path):
            os.unlink(temp_path)
        raise
    return target


def _entry_epoch(entry: Dict[str, Any]) -> Optional[float]:
    """An entry's ISO ``timestamp`` as epoch seconds, or None."""
    stamp = entry.get("timestamp")
    if not isinstance(stamp, str) or not stamp:
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _checkpoint_heads(session_id: str) -> List[Dict[str, Any]]:
    """``{"seq", "through", "compaction_id"}`` of each
    ``CompactionCheckpoint``, oldest first (``compaction_id`` "" on one
    persisted before the field existed).

    Only the node id is read here: a checkpoint's rows can be large, and only
    the one a re-seed starts from is fetched whole (:func:`_event_at`).
    """
    from app.db.base import get_cursor, get_db

    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "SELECT seq, event ->> 'through' AS through, "
            "event ->> 'compaction_id' AS compaction_id FROM fluid_session_events "
            "WHERE session_id = %s AND event ->> '_cls' = %s ORDER BY seq",
            (session_id, "CompactionCheckpoint"),
        )
        rows = cursor.fetchall()
    heads = []
    for r in rows:
        row = dict(r)
        through = row.get("through")
        if not isinstance(through, str) or not through:
            continue
        cid = row.get("compaction_id")
        heads.append({
            "seq": row.get("seq"), "through": through,
            "compaction_id": cid if isinstance(cid, str) else "",
        })
    return heads


def _host_turns(session_id: str) -> frozenset[str]:
    """The nodes of the turns the host started, by what their first
    ``TurnStarted`` recorded (as ``DelegatedLoop._host_turns`` reads them)."""
    from app.db.base import get_cursor, get_db
    from fluid.context.compaction import host_started

    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "SELECT event ->> 'node_id' AS node_id, event ->> 'source' AS source, "
            "event ->> 'automatic' AS automatic "
            "FROM fluid_session_events WHERE session_id = %s AND event ->> '_cls' = %s "
            "ORDER BY seq",
            (session_id, "TurnStarted"),
        )
        rows = cursor.fetchall()
    host: Dict[str, bool] = {}
    for row in rows:
        host.setdefault(row["node_id"], host_started(row["source"], str(row["automatic"]).lower() in ("true", "1")))
    return frozenset(node for node, started in host.items() if started)


def _paired_checkpoints(
    rows: Sequence[Dict[str, Any]], checkpoints: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """The checkpoints a re-seed may start from, each placed at its
    compaction's position (#755).

    A checkpoint with a ``compaction_id`` stands for the Claude Code boundary
    that carries the same id: it applies only when that boundary is stored,
    and it takes the boundary's ``seq``, so it is ordered as that compaction
    whatever was written between them. One without an id (persisted before
    the field existed) was only ever written right after its boundary and
    keeps its own ``seq``.
    """
    boundaries: Dict[str, Any] = {}
    for row in rows:
        event = _as_dict(row.get("event"))
        cid = event.get("compaction_id")
        if isinstance(cid, str) and cid and _is_cli_compaction(event):
            boundaries.setdefault(cid, row.get("seq"))
    paired: List[Dict[str, Any]] = []
    for head in checkpoints:
        cid = head.get("compaction_id") or ""
        if not cid:
            paired.append(head)
        elif cid in boundaries:
            paired.append({**head, "boundary_seq": boundaries[cid]})
        else:
            logger.info(
                "fluid re-seed: compaction checkpoint %s has no boundary with its "
                "id; not used", cid,
            )
    return paired


def _event_at(session_id: str, seq: Any) -> Dict[str, Any]:
    """The event stored at ``seq``; ``{}`` when there is none."""
    from app.db.base import get_cursor, get_db

    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "SELECT event FROM fluid_session_events "
            "WHERE session_id = %s AND seq = %s",
            (session_id, seq),
        )
        row = cursor.fetchone()
    return _as_dict(dict(row).get("event")) if row is not None else {}


def _checkpoint_entry(
    row: Any, stamp: Any, sdk_session_id: str
) -> Optional[Dict[str, Any]]:
    """One checkpoint row (the mod's row projection) as a transcript entry."""
    if not isinstance(row, dict) or row.get("role") not in ("user", "assistant"):
        return None
    role = row["role"]
    blocks: List[Dict[str, Any]] = []
    text = row.get("text")
    text_block = (
        {"type": "text", "text": text} if isinstance(text, str) and text else None
    )
    # An assistant row says its text, then calls tools. A user row answers
    # those calls first: the API refuses a text block ahead of the
    # tool_result blocks for the calls before it (Claude Code's 400 "due to
    # tool use concurrency issues"), and Claude Code itself appends text such
    # as ToolSearch's "Tool loaded." after the result.
    if text_block is not None and role == "assistant":
        blocks.append(text_block)
    if role == "assistant":
        for use in row.get("toolUses") or []:
            if isinstance(use, dict) and use.get("tool_use_id"):
                blocks.append({
                    "type": "tool_use", "id": use["tool_use_id"],
                    "name": use.get("tool") or "", "input": use.get("input") or {},
                })
    else:
        for result in row.get("toolResults") or []:
            if isinstance(result, dict) and result.get("tool_use_id"):
                blocks.append({
                    "type": "tool_result", "tool_use_id": result["tool_use_id"],
                    "content": str(result.get("text") or ""),
                    "is_error": bool(result.get("isError")),
                })
        if text_block is not None:
            blocks.append(text_block)
    if not blocks:
        return None
    return {
        "uuid": None,
        "type": role,
        "timestamp": stamp,
        "sessionId": sdk_session_id,
        "message": {"role": role, "content": blocks},
    }


def _after_checkpoint(
    sdk_session_id: str,
    head: Dict[str, Any],
    entries: List[Dict[str, Any]],
    index: Dict[Any, int],
) -> Optional[List[Dict[str, Any]]]:
    """``entries`` started from a mechanical compaction's checkpoint, or None
    when it does not apply (its node is off the current path, or it cannot
    be read)."""
    through = head.get("through")
    if through not in index:
        return None
    try:
        event = _event_at(sdk_session_id, head.get("seq"))
    except Exception:
        logger.warning(
            "fluid re-seed could not read %s's compaction checkpoint",
            sdk_session_id, exc_info=True,
        )
        return None
    if event.get("_cls") != "CompactionCheckpoint" or event.get("through") != through:
        return None
    cut = index[through] + 1
    stamp = _iso(event.get("ts")) or entries[cut - 1].get("timestamp")
    replayed = [
        entry for row in event.get("rows") or []
        if (entry := _checkpoint_entry(row, stamp, sdk_session_id)) is not None
    ]
    if not replayed or replayed[0]["type"] != "user":
        return None
    # The prompts before it are not in the file (see cli_transcript_prompt_tail).
    replayed[0]["isCompactSummary"] = True
    # A tool id the rows already carry is never replayed twice.
    ids = {
        block.get("id") or block.get("tool_use_id")
        for entry in replayed for block in entry["message"]["content"]
        if block.get("type") in ("tool_use", "tool_result")
    }
    rest: List[Dict[str, Any]] = []
    for entry in entries[cut:]:
        content = (entry.get("message") or {}).get("content")
        if isinstance(content, list) and ids:
            kept = [
                block for block in content
                if not (isinstance(block, dict)
                        and (block.get("id") or block.get("tool_use_id")) in ids
                        and block.get("type") in ("tool_use", "tool_result"))
            ]
            if not kept:
                continue
            if len(kept) != len(content):
                entry = {**entry, "message": {**entry["message"], "content": kept}}
        rest.append(entry)
    logger.info(
        "fluid re-seed: session %s starts from its Fluid compaction checkpoint "
        "(%d rows, then %d of %d entries)",
        sdk_session_id, len(replayed), len(rest), len(entries),
    )
    return [*replayed, *rest]


def _is_cli_compaction(event: Dict[str, Any]) -> bool:
    """A boundary the Claude Code CLI reported (``cli_*``), not one Fluid's
    own native ladder decided."""
    return str(event.get("reason") or "").startswith("cli_")


def _session_nodes(path: Sequence[Dict[str, Any]]) -> List[Any]:
    """Node rows (:func:`load_fluid_path`) as fluid ``SessionNode`` objects."""
    from fluid.messages import Message
    from fluid.store.base import SessionNode

    return [
        SessionNode(
            node_id=row.get("node_id"),
            parent_id=row.get("parent_id"),
            message=Message.from_dict(_as_dict(row.get("message"))),
            ts=float(row.get("ts") or 0.0),
        )
        for row in path
    ]


def _native_rows_on_path(
    rows: Sequence[Dict[str, Any]], on_path: set
) -> List[Dict[str, Any]]:
    """The event rows of native ``ContextCompaction`` decisions that belong
    to the current path, in ``seq`` order.

    A decision anchored to a node a rewind left behind was made on that
    branch and is skipped, like a summary or checkpoint off the path. An
    older event with no anchor applies when every node it names is on the
    path.
    """
    kept: List[Dict[str, Any]] = []
    for row in rows:
        event = _as_dict(row.get("event"))
        if _is_cli_compaction(event):
            continue
        anchor = event.get("node_id")
        if anchor:
            if anchor not in on_path:
                continue
        elif not _compaction_node_ids(event) <= on_path:
            continue
        kept.append(row)
    return kept


def _native_view(
    sdk_session_id: str,
    entries: List[Dict[str, Any]],
    nodes: Sequence[Any],
    events: Sequence[Dict[str, Any]],
) -> Optional[List[Dict[str, Any]]]:
    """``entries`` as the native loop sends them under its persisted
    compaction decisions; None when they change nothing (or fluid's compactor
    is unavailable).

    The native loop rebuilds its view on resume by replaying every
    ``ContextCompaction`` into a :class:`~fluid.context.compaction.Compactor`
    (``NativeLoop._rehydrate_compaction``); this replays the same decisions
    under the same config, so a Claude Code CLI re-seeded after a native
    compaction starts from the context the native model last saw, not the
    whole stored history. Digests, epochs and trimmed results all name their
    stored nodes, so ``HistoryExpand`` / ``HistorySearch`` still reach
    everything they stand for. A message the view leaves unchanged keeps its
    own entry (with its images).
    """
    if not events or len(nodes) != len(entries):
        return None
    try:
        from fluid.context.compaction import Compactor, Promotion

        from app.core.provider.harness_adapter import _compaction_config
    except ImportError:
        logger.warning("fluid re-seed: fluid's compactor is not importable")
        return None
    compactor = Compactor(config=_compaction_config())
    compactor.rehydrate(
        Promotion(
            tier=int(event.get("tier") or 1),
            reason=str(event.get("reason") or "trigger"),
            trimmed=tuple(
                (str(pair[0]), str(pair[1])) for pair in event.get("trimmed") or []
                if isinstance(pair, (list, tuple)) and len(pair) == 2
            ),
            spans=tuple(
                (str(span[0]), str(span[1]), str(span[2]))
                for span in event.get("spans") or []
                if isinstance(span, (list, tuple)) and len(span) == 3
            ),
            # Written before the field existed: rendered as version 1.
            render_version=int(event.get("render_version") or 1),
            summary_text=str(event.get("summary") or ""),
            path_end=event.get("node_id"),
            intent_pin_tokens=event.get("intent_pin_tokens"),
            summary_pin=event.get("summary_pin"),
        )
        for event in events
    )
    out: List[Dict[str, Any]] = []
    changed = False
    for first, last, message in compactor.view_segments(list(nodes)):
        if first == last and message is nodes[first].message:
            out.append(entries[first])
            continue
        changed = True
        out.append(_node_to_entry({
            "node_id": None, "parent_id": None, "ts": nodes[last].ts,
            "message": message.to_dict(),
        }, sdk_session_id))
    if not changed or not out:
        return None
    if out[0] is not entries[0] and out[0].get("type") == "user":
        # The prompts the opening fold stands for are not in the file (see
        # cli_transcript_prompt_tail).
        out[0] = {**out[0], "isCompactSummary": True}
    logger.info(
        "fluid re-seed: session %s starts from its native Fluid compaction "
        "(%d decisions; %d messages for %d stored)",
        sdk_session_id, len(events), len(out), len(entries),
    )
    return out


def _covers_only(sdk_session_id: str, event: Dict[str, Any], kept: Collection[str]) -> bool:
    """False for a Claude Code summary, recorded between turns (no node), that
    may hold a message which is not among the ``kept`` nodes.

    It covers whatever Claude Code had by then, so every node stored up to its
    time must be kept. A rewind leaves the nodes it removes in the store, and a
    move takes them along, so the answer stays the same on every later re-seed.
    """
    if not _is_cli_compaction(event) or event.get("node_id"):
        return True
    from app.db.base import get_cursor, get_db

    try:
        with get_db() as conn:
            cursor = get_cursor(conn)
            cursor.execute(
                "SELECT node_id FROM fluid_session_nodes WHERE session_id = %s "
                "AND (ts IS NULL OR ts <= %s)", (sdk_session_id, float(event.get("ts") or 0.0)),
            )
            return all(row["node_id"] in kept for row in cursor.fetchall())
    except Exception:  # noqa: BLE001 — without an answer, replay the messages
        logger.warning("could not place a compaction summary of %s", sdk_session_id, exc_info=True)
        return False


def _after_compaction(
    sdk_session_id: str,
    entries: List[Dict[str, Any]],
    nodes: Optional[Sequence[Any]] = None,
) -> List[Dict[str, Any]]:
    """``entries`` from the session's newest applicable compaction on,
    whichever provider made it.

    fluid's node tree keeps the whole conversation; a compaction is only an
    event. Re-seeding a CLI from the tree alone handed it back everything a
    compaction had folded away, which is how a session that moved to another
    worker, or switched to Claude Code after a native compaction, came back
    at full size (#1820). Three kinds of compaction apply, newest first:

    * the CLI's own summary (a ``cli_*`` ``ContextCompaction`` with its
      summary and the node it compacted after): that summary (flagged
      ``isCompactSummary``, as the CLI flags its own) and the entries after
      that node. One recorded between turns (no node) is placed by its time,
      and skipped when it may hold a rewound message (:func:`_covers_only`);
    * Fluid's mechanical compaction of Claude Code's rows, which persists a
      ``CompactionCheckpoint`` (#685): its rows (the first flagged like a
      summary, since the prompts before it are not in the file) and the
      entries after the node they cover. A checkpoint with a compaction id
      applies only with the boundary of the same id, at that boundary's
      place (:func:`_paired_checkpoints`, #755);
    * Fluid's native compaction (any other ``ContextCompaction``): the view
      the native loop sends under every native decision on the path
      (:func:`_native_view`).

    A compaction whose node is off the current path belongs to a branch a
    rewind left behind and is skipped. ``nodes`` are the path's
    ``SessionNode`` objects, index-aligned with ``entries``; they are loaded
    when needed and not given. Returns ``entries`` unchanged when no
    compaction applies. Never raises.
    """
    if not entries:
        return entries
    try:
        summaries = _has_event_of_class(sdk_session_id, "ContextCompaction")
        checkpoints = _checkpoint_heads(sdk_session_id)
        if not summaries and not checkpoints:
            return entries
        rows = (
            _event_rows_of_class(sdk_session_id, ("ContextCompaction",))
            if summaries else []
        )
    except Exception:
        logger.warning(
            "fluid re-seed could not read %s's compactions; replaying the "
            "whole conversation", sdk_session_id, exc_info=True,
        )
        return entries
    index = {entry.get("uuid"): i for i, entry in enumerate(entries)}
    native = _native_rows_on_path(rows, set(index))
    # A checkpoint sits at its own boundary's position (by compaction id) and
    # is tried before that boundary, which it stands for.
    candidates = sorted(
        [*rows, *_paired_checkpoints(rows, checkpoints)],
        key=lambda row: (row.get("boundary_seq") or row.get("seq") or 0, "through" in row),
    )
    for row in reversed(candidates):
        if "through" in row:
            replaced = _after_checkpoint(sdk_session_id, row, entries, index)
            if replaced is not None:
                return replaced
            continue
        event = _as_dict(row.get("event"))
        if not _is_cli_compaction(event):
            if not any(kept is row for kept in native):
                continue  # a rewound-away branch's decision
            try:
                if nodes is None:
                    nodes = _session_nodes(load_fluid_path(sdk_session_id))
                # Every native decision up to this one: the native loop
                # replays them all, and never reads a CLI compaction.
                upto = [
                    _as_dict(kept.get("event")) for kept in native
                    if (kept.get("seq") or 0) <= (row.get("seq") or 0)
                ]
                viewed = _native_view(sdk_session_id, entries, nodes, upto)
            except Exception:
                logger.warning(
                    "fluid re-seed could not render %s's native compaction; "
                    "trying older compactions", sdk_session_id, exc_info=True,
                )
                viewed = None
            if viewed is not None:
                return viewed
            continue
        summary = event.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            continue
        node_id = event.get("node_id")
        if node_id:
            if node_id not in index:
                continue
            cut = index[node_id] + 1
        else:
            try:
                at = float(event.get("ts") or 0.0)
            except (TypeError, ValueError):
                at = 0.0
            if at <= 0 or not _covers_only(sdk_session_id, event, index):
                continue
            cut = next(
                (
                    i for i, entry in enumerate(entries)
                    if (_entry_epoch(entry) or 0.0) > at
                ),
                len(entries),
            )
        stamp = _iso(event.get("ts")) or entries[min(cut, len(entries)) - 1].get("timestamp")
        summary_entry = {
            "uuid": None,
            "type": "user",
            "timestamp": stamp,
            "sessionId": sdk_session_id,
            "isCompactSummary": True,
            "message": {"role": "user", "content": summary},
        }
        logger.info(
            "fluid re-seed: session %s starts from its Claude Code compaction "
            "(%d of %d entries kept after the summary)",
            sdk_session_id, len(entries) - cut, len(entries),
        )
        return [summary_entry, *entries[cut:]]
    return entries


#: The window a re-seed is sized against when the host cannot name one
#: (``fluid.engine.claude_mod_compaction.DEFAULT_CONTEXT_WINDOW``).
RESEED_DEFAULT_WINDOW = 200_000
#: Claude Code compacts at its window less an output reserve (at most this)
#: and a fixed buffer (this).
_CLI_OUTPUT_RESERVE_TOKENS = 20_000
_CLI_AUTOCOMPACT_BUFFER_TOKENS = 13_000
#: Characters per token a re-seed estimate assumes: Claude Code's own local
#: estimator's rate (see ``environment.apply_provider_env``), denser than
#: Fluid's chars/4, so a transcript is never judged smaller than the CLI's
#: count of it.
_RESEED_CHARS_PER_TOKEN = 3


def reseed_compaction_threshold(context_window: int) -> int:
    """Tokens past which a re-seeded transcript is compacted before it is
    written: where Claude Code itself compacts under
    ``CLAUDE_CODE_AUTO_COMPACT_WINDOW=context_window``, never under half the
    window."""
    window = max(int(context_window), 1)
    reserve = min(_CLI_OUTPUT_RESERVE_TOKENS, window // 4)
    return max(window // 2, window - reserve - _CLI_AUTOCOMPACT_BUFFER_TOKENS)


#: What one image costs the model, whatever its encoded size: base64 data
#: counted as text would make a few screenshots look like a full window.
_RESEED_IMAGE_TOKENS = 2_000


def _without_images(value: Any, images: List[int]) -> Any:
    """``value`` with every image block replaced by a marker, counting them
    in ``images`` (tool results nest them inside their ``content``)."""
    if isinstance(value, list):
        return [_without_images(item, images) for item in value]
    if isinstance(value, dict):
        if value.get("type") == "image":
            images[0] += 1
            return {"type": "image"}
        return {key: _without_images(item, images) for key, item in value.items()}
    return value


def _estimated_tokens(entries: Sequence[Dict[str, Any]]) -> int:
    """A conservative token estimate of what the entries hand the CLI."""
    images = [0]
    chars = sum(
        len(json.dumps(
            _without_images((entry.get("message") or {}).get("content"), images),
            ensure_ascii=False,
        ))
        for entry in entries
    )
    return chars // _RESEED_CHARS_PER_TOKEN + images[0] * _RESEED_IMAGE_TOKENS


def delegated_window_for(sdk_session_id: str) -> int:
    """The Claude Code window the app session bound to this fluid session
    runs at (``HarnessAdapter``'s ``_delegated_context_window``), for a
    re-seed whose caller has no connect options (rewind, fork)."""
    try:
        from types import SimpleNamespace

        from app.db.base import get_cursor, get_db

        with get_db() as conn:
            cursor = get_cursor(conn)
            cursor.execute(
                "SELECT model, provider_id, context_window FROM sessions "
                "WHERE sdk_session_id = %s LIMIT 1",
                (sdk_session_id,),
            )
            row = cursor.fetchone()
        if row is None:
            return RESEED_DEFAULT_WINDOW
        row = dict(row)
        from app.core.provider.harness_adapter import _delegated_context_window

        return int(_delegated_context_window(SimpleNamespace(
            model=row.get("model"),
            extra={"context_window": row.get("context_window"),
                   "provider_id": row.get("provider_id")},
        )) or RESEED_DEFAULT_WINDOW)
    except Exception:
        logger.warning(
            "fluid re-seed could not resolve %s's Claude Code window; sizing "
            "against %d", sdk_session_id, RESEED_DEFAULT_WINDOW, exc_info=True,
        )
        return RESEED_DEFAULT_WINDOW


def _entry_row(entry: Dict[str, Any], paired: set) -> Optional[Dict[str, Any]]:
    """One transcript entry in the Claude mod's row projection
    (``claude_mod_compaction.project``): its text, its paired tool calls and
    results. None for an entry with none of them (thinking or an image
    alone), which a re-seed drops anyway."""
    message = entry.get("message") or {}
    role = message.get("role")
    if role not in _RESEEDABLE_TYPES:
        return None
    content = message.get("content")
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return None
    row: Dict[str, Any] = {"role": role, "text": "", "toolUses": []}
    texts: List[str] = []
    results: List[Dict[str, Any]] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text":
            texts.append(block.get("text") or "")
        elif kind == "tool_use" and role == "assistant" and block.get("id") in paired:
            row["toolUses"].append({
                "tool_use_id": block["id"], "tool": block.get("name") or "",
                "input": block.get("input") if isinstance(block.get("input"), dict) else {},
            })
        elif kind == "tool_result" and role == "user" and block.get("tool_use_id") in paired:
            inner = block.get("content")
            text = inner if isinstance(inner, str) else "".join(
                str(part.get("text") or "") for part in inner or []
                if isinstance(part, dict) and part.get("type") == "text"
            )
            results.append({"tool_use_id": block["tool_use_id"], "text": text,
                            "isError": bool(block.get("is_error"))})
    row["text"] = "".join(texts)
    if results:
        row["toolResults"] = results
    if not row["text"] and not row["toolUses"] and not results:
        return None
    return row


def _append_archive(
    sdk_session_id: str, archive: Sequence[Dict[str, str]], *, generation: Optional[int] = None,
) -> None:
    """Persist the rows a re-seed's compaction took out of context that the
    stored path does not hold (``ContextArchived``), so the note's refs
    resolve through ``HistoryExpand`` / ``HistorySearch``. Raises on failure.

    The event takes the next ``seq``. A re-seed runs before the connect's
    engine seeds its bus from the stored maximum (rewind evicts the pooled
    client first; a fork's session is new), so its owner numbers no events
    meanwhile; a collision anyway retries on the next seq. A re-seed left running
    by a connect that gave up no longer owns the session and stops here, where it
    could otherwise take a seq its replacement has already issued.
    """
    from fluid.events.model import ContextArchived, event_to_dict
    from psycopg2.extras import Json

    from app.core.pg_session_store import _scrub_pg_illegal
    from app.core.scrub import scrub_url_credentials
    from app.db.base import get_cursor, get_db

    payload = event_to_dict(ContextArchived(
        session_id=sdk_session_id, entries=tuple(dict(e) for e in archive),
        ts=time.time(),
    ))
    payload["entries"] = [dict(e) for e in archive]
    for _ in range(5):
        with get_db() as conn:
            cursor = get_cursor(conn)
            _require_owner(cursor, sdk_session_id, generation)
            cursor.execute(
                "SELECT seq FROM fluid_session_events WHERE session_id = %s "
                "ORDER BY seq DESC LIMIT 1",
                (sdk_session_id,),
            )
            row = cursor.fetchone()
            payload["seq"] = (int(dict(row)["seq"]) if row else 0) + 1
            cursor.execute(
                "INSERT INTO fluid_session_events (session_id, seq, event) "
                "VALUES (%s, %s, %s) "
                "ON CONFLICT (session_id, seq) DO NOTHING",
                (sdk_session_id, payload["seq"],
                 Json(_scrub_pg_illegal(scrub_url_credentials(payload)))),
            )
            if cursor.rowcount:
                return
    raise RuntimeError("no free event seq for the re-seed archive")


def _shown_text(content: Any) -> List[str]:
    """Every text in an entry's content, tool results' included."""
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [text for item in content for text in _shown_text(item)]
    if isinstance(content, dict):
        return [*_shown_text(content.get("text")), *_shown_text(content.get("content"))]
    return []


def _results_with_deliveries(nodes: Optional[Sequence[Any]]) -> Dict[str, Any]:
    """The stored result blocks a message was delivered on, by tool id."""
    from fluid.messages import ToolResultBlock

    return {block.tool_use_id: block for node in nodes or () for block in node.message.content
            if isinstance(block, ToolResultBlock) and block.delivered_steers}


def _with_deliveries_in_place(
    entries: List[Dict[str, Any]], nodes: Optional[Sequence[Any]],
) -> List[Dict[str, Any]]:
    """``entries``, each tool result showing the messages delivered on it.

    They reached the model through Claude Code's hook lane, so no entry has them,
    a checkpoint's rows included. Written where they arrived, none is lost to the
    size limit of the note :func:`_with_what_it_was_told` adds."""
    from fluid.engine.claude_mod_compaction import with_deliveries

    stored = _results_with_deliveries(nodes)
    for entry in entries if stored else ():
        content = entry.get("message", {}).get("content")
        for item in content if isinstance(content, list) else ():
            is_result = isinstance(item, dict) and item.get("type") == "tool_result"
            block = stored.get(item.get("tool_use_id")) if is_result else None
            if block is None:
                continue
            shown = "".join(_shown_text(item.get("content")))
            added = with_deliveries(shown, block)[len(shown):]
            if added and isinstance(item["content"], list):
                item["content"] = [*item["content"], {"type": "text", "text": added}]
            elif added:
                item["content"] = shown + added
    return entries


def _with_what_it_was_told(
    sdk_session_id: str,
    entries: List[Dict[str, Any]],
    nodes: Optional[Sequence[Any]],
) -> List[Dict[str, Any]]:
    """``entries``, with a row repeating the brief and delivered messages they no
    longer show (#996).

    A compaction can have folded away the brief, or the result a message was
    delivered on, and a result with no call is not written at all. A message its
    own result still ends with (:func:`_with_deliveries_in_place`) is not
    repeated: this row goes ahead of it. Added after :func:`_fit_window`, which
    would archive a row the path does not hold. Bounded (``render_told``), and
    never raises.
    """
    if not nodes or not entries:
        return entries
    try:
        from fluid.context.compaction import flat_text, render_told, still_missing, told_on_path

        from fluid.engine.claude_mod_compaction import shows_deliveries

        stored, paired = _results_with_deliveries(nodes), _paired_tool_ids(entries)
        texts: List[str] = []
        in_place = set()
        for entry in entries:
            content = entry.get("message", {}).get("content")
            for item in content if isinstance(content, list) else [content]:
                if not isinstance(item, dict) or item.get("type") != "tool_result":
                    texts += _shown_text(item)
                    continue
                block = stored.get(item.get("tool_use_id"))
                if block and block.tool_use_id in paired and shows_deliveries(
                        "".join(_shown_text(item.get("content"))), block):
                    in_place.add(block.tool_use_id)
        shown = flat_text(" ".join(texts))
        brief, told = told_on_path(list(nodes))
        note = render_told(
            brief if brief and flat_text(brief) not in shown else "",
            still_missing(told, shown, in_place, onwards=False),
        )
    except Exception as exc:  # noqa: BLE001 — the re-seed still works without it
        logger.warning("could not repeat instructions in the re-seed of %s: %s", sdk_session_id, exc)
        return entries
    if note is None:
        return entries
    row = {"type": "user", "message": {"role": "user", "content": note}}
    # Behind the first row, so the file still ends as it did: Claude Code can read
    # a last user row as a turn that never got its answer. A first assistant row
    # may hold a call whose result must come next, so then it goes last.
    at = 1 if entries[0].get("type") == "user" else len(entries)
    return [*entries[:at], row, *entries[at:]]


def _fit_window(
    sdk_session_id: str,
    entries: List[Dict[str, Any]],
    nodes: Optional[Sequence[Any]],
    context_window: int,
    *,
    generation: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """``entries``, compacted mechanically when they would hand Claude Code
    more than it compacts at (:func:`reseed_compaction_threshold`).

    Why here and not at the CLI's first compaction: a re-seeded transcript
    carries no usage (every assistant entry reports 0 tokens), so Claude Code
    cannot see its size until the first request has already sent all of it,
    and that request can be larger than the window. So the guard runs on
    every re-seed (provider switch, worker move, fork, rewind).

    It is the same compaction Claude Code's own threshold would get through
    the mod (``claude_mod_compaction.compact_messages``), run against the
    stored path: digests and epochs name their stored nodes, and rows the
    path does not hold (a CLI summary, a checkpoint's own rows) leave
    through the compaction note after being archived, so everything trimmed
    stays recoverable through ``HistoryExpand`` / ``HistorySearch``. No model
    is called. Returns ``entries`` unchanged when they fit, when nothing can
    be reclaimed, or on any failure (logged). Raises only
    :class:`SessionSuperseded`: then nothing here may be stored at all.
    """
    threshold = reseed_compaction_threshold(context_window)
    before = _estimated_tokens(entries)
    if before <= threshold:
        return entries
    try:
        from fluid.engine.claude_mod_compaction import compact_messages

        if nodes is None:
            nodes = _session_nodes(load_fluid_path(sdk_session_id))
        paired = _paired_tool_ids(entries)
        rows: List[Dict[str, Any]] = []
        origin: Dict[int, Dict[str, Any]] = {}
        for position, entry in enumerate(entries):
            row = _entry_row(entry, paired)
            if row is None:
                continue
            row["handle"] = f"reseed-{position}"
            origin[id(row)] = entry
            rows.append(row)
        archive: List[Dict[str, str]] = []
        compacted = compact_messages(
            rows, list(nodes), host_turns=_host_turns(sdk_session_id),
            context_window=context_window, trigger="manual", archive=archive,
        )
        if archive:
            _append_archive(sdk_session_id, archive, generation=generation)
    except SessionSuperseded:
        raise
    except Exception as exc:  # NothingToCompact is a ValueError
        logger.warning(
            "fluid re-seed: session %s is ~%d tokens, over the %d-token "
            "threshold of a %d window, and could not be compacted (%s: %s); "
            "writing it whole", sdk_session_id, before, threshold,
            context_window, type(exc).__name__, exc,
        )
        return entries
    stamp = entries[-1].get("timestamp")
    out: List[Dict[str, Any]] = []
    for row in compacted:
        entry = origin.get(id(row)) or _checkpoint_entry(row, stamp, sdk_session_id)
        if entry is not None:
            out.append(entry)
    if out and out[0] is not entries[0] and out[0].get("type") == "user":
        out[0] = {**out[0], "isCompactSummary": True}
    logger.info(
        "fluid re-seed: session %s compacted from ~%d to ~%d tokens for a %d "
        "window (threshold %d; %d rows archived), no summarizer",
        sdk_session_id, before, _estimated_tokens(out), context_window,
        threshold, len(archive),
    )
    return out


def reseed_delegated_cli_session(
    sdk_session_id: str,
    working_dir: str,
    projects_dir: Optional[Path] = None,
    *,
    force: bool = False,
    context_window: Optional[int] = None,
    generation: Optional[int] = None,
    before_node: Optional[str] = None,
    recovery: Optional[Dict[str, Any]] = None,
) -> ReseedResult:
    """Re-seed the delegated CLI from fluid's (already rewound) context.

    Call AFTER :func:`rewind_fluid_session` has moved the head — the transcript
    this materializes is whatever ``load_path`` returns now.

    ``force=True`` writes even when this session has no stored CLI handle.
    A rewind that dropped the handle uses it (``dropped_cli_session``), and so
    does a fork: the new fluid session is empty of a handle, but the parent
    was delegated, so the fork must mint its own CLI conversation from the
    copied path or the next turn starts with empty model context. A delegated
    connect uses it too (``HarnessAdapter._resolve_cli_session_id``), when the
    session ran on another provider, its transcript is not on this worker, or
    turns ran elsewhere since the CLI last saw it.

    The transcript starts from the newest applicable compaction, whichever
    provider made it (:func:`_after_compaction`), and is compacted further
    when it would still exceed what Claude Code compacts at in
    ``context_window`` (:func:`_fit_window`; resolved from the bound app
    session when not given).

    ``generation`` is the caller's claim on the session. Its thread can outlive
    the caller, so with it every store write here is refused once a newer claim
    exists. Only a fork omits it: nothing else can reach its brand-new session.

    ``before_node`` cuts the path just before that node: a delegated turn that
    replays its own prompt on the new transcript must not find it there too.
    ``recovery`` (a delegated recovery re-seed) is stored with the new handle
    as its ``cli_resume_recovery`` (:func:`_set_cli_session_id`).

    Never raises: after a failed re-seed the store is still correct, and the
    next connect writes the CLI's copy.
    """
    if not looks_like_fluid_session_id(sdk_session_id):
        return ReseedResult(status="skipped")

    try:
        previous = get_cli_session_id(sdk_session_id)
    except Exception as exc:
        logger.error(
            "fluid re-seed could not read the CLI handle for %s: %s",
            sdk_session_id, exc, exc_info=True,
        )
        return ReseedResult(status="failed", error=str(exc))

    if not previous and not force:
        # Native engine, or a delegated session whose CLI never spawned: there
        # is no CLI-side history, so nothing can diverge.
        return ReseedResult(status="skipped")

    try:
        path = load_fluid_path(sdk_session_id)
        if before_node is not None:
            cut = next((i for i, node in enumerate(path) if node.get("node_id") == before_node), None)
            if cut is not None:
                path = path[:cut]
        entries = [_node_to_entry(node, sdk_session_id) for node in path]
        try:
            nodes: Optional[List[Any]] = _session_nodes(path)
        except ImportError:  # no compactor to render or fit with either
            nodes = None
        entries = _after_compaction(sdk_session_id, entries, nodes)
        if entries:
            if nodes:
                entries = _with_deliveries_in_place(entries, nodes)
            entries = _fit_window(
                sdk_session_id, entries, nodes,
                context_window or delegated_window_for(sdk_session_id),
                generation=generation,
            )
            entries = _with_what_it_was_told(sdk_session_id, entries, nodes)
        new_cli_session_id = str(_uuid.uuid4())
        lines = build_cli_transcript_entries(
            entries, new_cli_session_id, working_dir
        )
    except SessionSuperseded:
        logger.info("fluid re-seed for %s stopped: the session has a newer writer", sdk_session_id)
        return ReseedResult(status="superseded")
    except Exception as exc:
        logger.error(
            "fluid re-seed could not materialize a CLI transcript for %s: %s",
            sdk_session_id, exc, exc_info=True,
        )
        return ReseedResult(status="failed", error=str(exc))

    if not lines:
        # Rewound past the first prompt. A fresh CLI conversation IS the empty
        # context, so drop the handle rather than writing an empty file the CLI
        # would refuse to resume.
        try:
            _set_cli_session_id(sdk_session_id, None, generation=generation)
        except SessionSuperseded:
            logger.info("fluid re-seed for %s stopped: the session has a newer writer", sdk_session_id)
            return ReseedResult(status="superseded")
        except Exception as exc:
            logger.error(
                "fluid re-seed could not clear the CLI handle for %s: %s",
                sdk_session_id, exc, exc_info=True,
            )
            return ReseedResult(status="failed", error=str(exc))
        return ReseedResult(status="cleared")

    try:
        path = _write_cli_transcript(
            lines, new_cli_session_id, working_dir, projects_dir
        )
    except Exception as exc:
        logger.error(
            "fluid re-seed could not write the CLI transcript for %s: %s",
            sdk_session_id, exc, exc_info=True,
        )
        return ReseedResult(status="failed", error=str(exc))

    try:
        _set_cli_session_id(
            sdk_session_id, new_cli_session_id, generation=generation, recovery=recovery,
        )
    except SessionSuperseded:
        logger.info("fluid re-seed for %s stopped: the session has a newer writer", sdk_session_id)
        return ReseedResult(status="superseded")
    except Exception as exc:
        logger.error(
            "fluid re-seed wrote %s but could not store the handle for %s: %s",
            path, sdk_session_id, exc, exc_info=True,
        )
        return ReseedResult(status="failed", error=str(exc))

    logger.info(
        "fluid re-seed: session=%s cli_session=%s -> %s (%d entries) at %s",
        sdk_session_id, previous, new_cli_session_id, len(lines), path,
    )
    return ReseedResult(
        status="reseeded",
        cli_session_id=new_cli_session_id,
        entries_written=len(lines),
        path=str(path),
    )


# ─── Fork ────────────────────────────────────────────────────────────────────

def _compaction_node_ids(event: Dict[str, Any]) -> set:
    """Node ids a ContextCompaction promotion names (trim pairs + span bounds)."""
    refs: set = set()
    for pair in event.get("trimmed") or []:
        if isinstance(pair, (list, tuple)) and pair:
            refs.add(pair[0])
    for span in event.get("spans") or []:
        if isinstance(span, (list, tuple)) and span:
            refs.add(span[0])
            if len(span) > 1:
                refs.add(span[1])
    return refs


def _events_for_prefix(
    events: Sequence[Dict[str, Any]],
    prefix_ids: set,
    *,
    at_head: bool,
) -> List[Dict[str, Any]]:
    """Events the fork must carry so the next turn rebuilds the same view.

    ContextCompaction promotions live only in the event log; without them the
    fork re-sends the uncompacted tree and the model sees a different context.
    Code-mode inner ToolUse/ToolResult pairs are also event-only.

    A whole-session fork (at the current head) copies every event. A mid-session
    fork keeps events that belong to the prefix path — plus ContextCompaction
    whose named nodes all sit on that prefix — and drops ones tagged with a
    later node.
    """
    if at_head:
        return list(events)

    kept: List[Dict[str, Any]] = []
    include_untagged = True
    for row in events:
        event = _as_dict(row.get("event"))
        cls = event.get("_cls")
        nid = event.get("node_id")
        if cls == "ContextCompaction":
            refs = _compaction_node_ids(event)
            if not refs or refs <= prefix_ids:
                kept.append(row)
            continue
        if nid:
            if nid in prefix_ids:
                include_untagged = True
                kept.append(row)
            else:
                include_untagged = False
        elif include_untagged:
            kept.append(row)
    return kept


def fork_fluid_session(
    source_sdk_session_id: str,
    fork_node_id: str,
    new_sdk_session_id: Optional[str] = None,
    *,
    working_dir: Optional[str] = None,
    projects_dir: Optional[Path] = None,
) -> Tuple[str, int]:
    """Create a new fluid session whose transcript is the source's ancestry up
    to (and including) ``fork_node_id``. Returns ``(new_session_id, node_count)``.

    fluid's in-engine ``Fork`` op only moves the head *within one session* —
    it exists so a single conversation can branch. The app's fork is a
    different product concept: a SECOND session row the user can drive
    independently. Since ``fluid_session_nodes`` is keyed by
    ``(session_id, node_id)``, two sessions cannot literally share rows, so the
    ancestry prefix is copied — but every ``node_id``/``parent_id``/``ts``/
    ``message`` is preserved verbatim, so the forked prefix is byte-identical
    to the original's (which is what keeps provider prompt caching warm) and
    node handles stay comparable across the two sessions.

    The durable event log is copied too (rewritten onto the new session id,
    seqs renumbered 1..N so the EventBus seed stays contiguous). Compaction
    promotions and code-mode inner calls live only there; dropping them made
    the fork's next prompt a different context from the parent's.

    When ``working_dir`` is set and the source has a delegated CLI handle, the
    copied path is also materialized as a fresh CLI transcript
    so the next ``--resume`` does not start empty.

    Raises ``ValueError`` when the fork point is not on the source's path.
    """
    path = load_fluid_path(source_sdk_session_id)
    index = next(
        (i for i, node in enumerate(path) if node["node_id"] == fork_node_id), None
    )
    if index is None:
        raise ValueError(
            f"fork node {fork_node_id} is not on session {source_sdk_session_id}'s path"
        )
    prefix = path[: index + 1]
    new_id = new_sdk_session_id or new_fluid_session_id()
    prefix_ids = {node["node_id"] for node in prefix}
    at_head = index == len(path) - 1
    # The copy has only the prefix's nodes, so it could not tell any more that a
    # summary holds a message left out of it.
    kept_events = [
        row for row in _events_for_prefix(
            _event_rows(source_sdk_session_id), prefix_ids, at_head=at_head
        ) if _as_dict(row.get("event")).get("_cls") != "ContextCompaction"
        or _covers_only(source_sdk_session_id, _as_dict(row.get("event")), prefix_ids)
    ]
    source_had_cli = bool(get_cli_session_id(source_sdk_session_id))

    from psycopg2.extras import Json

    from app.db.base import get_cursor, get_db

    # Same Postgres-illegal code-point scrub the SDK session store applies at
    # its own jsonb boundary — see the comment block above ``_PG_ILLEGAL_RE``
    # there for why NUL and lone surrogates have to go before an INSERT.
    from app.core.pg_session_store import _scrub_pg_illegal
    from app.core.scrub import scrub_url_credentials

    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "INSERT INTO fluid_sessions (session_id, head_node_id, created_at) "
            "VALUES (%s, %s, %s) ON CONFLICT (session_id) DO NOTHING",
            (new_id, fork_node_id, time.time()),
        )
        for node in prefix:
            cursor.execute(
                "INSERT INTO fluid_session_nodes "
                "(session_id, node_id, parent_id, ts, message) "
                "VALUES (%s, %s, %s, %s, %s) "
                "ON CONFLICT (session_id, node_id) DO NOTHING",
                (
                    new_id,
                    node["node_id"],
                    node.get("parent_id"),
                    node.get("ts"),
                    # Same jsonb adaptation PgFluidStore uses on the write path.
                    Json(_as_dict(node.get("message"))),
                ),
            )
        for seq, row in enumerate(kept_events, start=1):
            event = json.loads(json.dumps(_as_dict(row.get("event"))))
            event["session_id"] = new_id
            event["seq"] = seq
            cursor.execute(
                "INSERT INTO fluid_session_events (session_id, seq, event) "
                "VALUES (%s, %s, %s) "
                "ON CONFLICT (session_id, seq) DO NOTHING",
                # A row stored before tuple content was scrubbed (#685
                # checkpoints) can still hold a URL password: scrub the copy.
                (new_id, seq, Json(_scrub_pg_illegal(scrub_url_credentials(event)))),
            )

    # Best-effort: the node/event copy is the source of truth. A failed CLI
    # re-seed leaves the fork driveable on the native path; the next delegated
    # turn would just start a fresh CLI conversation (same degraded case as a
    # failed rewind re-seed).
    if working_dir and source_had_cli:
        reseed = reseed_delegated_cli_session(
            new_id, working_dir, projects_dir, force=True,
            context_window=delegated_window_for(source_sdk_session_id),
        )
        if reseed.status == "failed":
            logger.warning(
                "fork CLI re-seed failed for %s (parent %s): %s",
                new_id, source_sdk_session_id, reseed.error,
            )

    return new_id, len(prefix)


# ─── Compaction replay boundary ──────────────────────────────────────────────

def _is_turn_start_node(node: Dict[str, Any]) -> bool:
    """Whether *node* starts a real user turn (not a tool-result node or a
    harness note), matching Fluid's ``is_turn_start``."""
    message = _as_dict(node.get("message"))
    if message.get("role") != "user" or is_harness_note({"message": message}):
        return False
    for block in message.get("content") or []:
        if not isinstance(block, dict):
            continue
        kind = str(block.get("kind") or "").replace("_", "").lower()
        if kind != "toolresultblock":
            return True
    return False


def latest_compaction_boundary(
    sdk_session_id: str,
) -> Optional[Dict[str, Any]]:
    """Return the end of the active path's compacted prefix, if one exists.

    Fluid persists compaction as view-level ``ContextCompaction`` span
    promotions; the node tree itself remains full fidelity.  A browser replay
    may omit only a CONTIGUOUS promoted prefix.  Promotions on an abandoned
    branch are inert, malformed/current-path-crossing spans fail closed, and
    tier-1-only trimming has no turn boundary to omit.

    The returned first-retained turn id comes from Fluid's durable
    ``TurnStarted(node_id, turn_id)`` event. It is the exact bridge to the app
    event log; no positional assumption about user rows is required.

    Every session open calls this, so the reads are kept proportional to the
    answer. The ``ContextCompaction`` existence probe runs FIRST: a session that
    has never compacted — which is nearly all of them — returns ``None`` without
    walking its node tree or decoding a single event payload. Only past that
    probe do we load the path and the two event classes this actually reads.
    """
    try:
        if not _has_event_of_class(sdk_session_id, "ContextCompaction"):
            return None
        path = load_fluid_path(sdk_session_id)
        if not path:
            return None
        index = {str(node.get("node_id")): i for i, node in enumerate(path)}

        # Exact local equivalent of Fluid split_spans(): the first node starts a
        # span, then each real user node starts the next. Persisted promotions
        # are accepted only when their endpoints align to these complete spans.
        turn_ranges: List[Tuple[int, int]] = []
        turn_start = 0
        for position in range(1, len(path)):
            if _is_turn_start_node(path[position]):
                turn_ranges.append((turn_start, position - 1))
                turn_start = position
        turn_ranges.append((turn_start, len(path) - 1))
        start_to_turn = {start: i for i, (start, _end) in enumerate(turn_ranges)}
        end_to_turn = {end: i for i, (_start, end) in enumerate(turn_ranges)}

        # Only these two classes are read below: ContextCompaction for the
        # promoted spans, TurnStarted for the node -> durable turn-id bridge.
        fluid_events = [
            _as_dict(row.get("event"))
            for row in _event_rows_of_class(
                sdk_session_id, ("ContextCompaction", "TurnStarted")
            )
        ]
        intervals: List[Tuple[int, int, int]] = []
        for event in fluid_events:
            if event.get("_cls") != "ContextCompaction":
                continue
            tier = int(event.get("tier") or 0)
            for raw_span in event.get("spans") or []:
                if not isinstance(raw_span, (list, tuple)) or len(raw_span) != 3:
                    return None
                start_id, end_id, kind = (
                    str(raw_span[0]),
                    str(raw_span[1]),
                    str(raw_span[2]),
                )
                if kind not in {"digest", "epoch"}:
                    return None
                start_on_path = start_id in index
                end_on_path = end_id in index
                if not start_on_path and not end_on_path:
                    # A well-formed promotion from a branch discarded by rewind.
                    continue
                if not start_on_path or not end_on_path:
                    return None
                start, end = index[start_id], index[end_id]
                start_turn = start_to_turn.get(start)
                end_turn = end_to_turn.get(end)
                if start_turn is None or end_turn is None or start_turn > end_turn:
                    return None
                if kind == "digest" and start_turn != end_turn:
                    return None
                intervals.append((start, end, tier))

        if not intervals:
            return None

        covered_end = -1
        tier = 0
        spans = 0
        for start, end, span_tier in sorted(intervals):
            if start > covered_end + 1:
                break
            if end > covered_end:
                covered_end = end
            tier = max(tier, span_tier)
            spans += 1

        # Only a prefix beginning at the root is safe to hide.
        if covered_end < 0:
            return None
        turns = sum(1 for node in path[: covered_end + 1] if _is_turn_start_node(node))
        if turns <= 0 or covered_end + 1 >= len(path):
            return None
        first_retained = path[covered_end + 1]
        if not _is_turn_start_node(first_retained):
            return None
        retained_node_id = str(first_retained.get("node_id") or "")
        retained_turn_ids = {
            str(event.get("turn_id"))
            for event in fluid_events
            if event.get("_cls") == "TurnStarted"
            and str(event.get("node_id") or "") == retained_node_id
            and event.get("turn_id")
        }
        if len(retained_turn_ids) != 1:
            return None
        boundary = path[covered_end]
        return {
            "node_id": boundary.get("node_id"),
            "ts": boundary.get("ts"),
            "turns": turns,
            "first_retained_node_id": retained_node_id,
            "first_retained_turn_id": retained_turn_ids.pop(),
            "spans": spans,
            "tier": tier,
        }
    except Exception:
        logger.debug(
            "compaction boundary lookup failed for %s",
            sdk_session_id,
            exc_info=True,
        )
        return None


# ─── Live transcript rendering ───────────────────────────────────────────────

def fluid_live_messages(
    sdk_session_id: str, working_dir: str = "/workspace"
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """``(messages, usage_data)`` for a fluid session, in the shape the
    session read paths expect.

    Runs the projected entries through ``jsonl_parser._transform_entries`` —
    the pure, source-agnostic core already shared by the JSONL parser and the
    Postgres session-store parser — so a fluid transcript renders through the
    identical transform (tool cards, thinking blocks, subagent rows, usage
    accounting) as every other source. Subagent children are not resolvable
    from the node tree yet, so no children loader is supplied.

    Code-mode inner calls are included: this is a rendering path, so it wants
    the cards the live feed showed rather than the node-aligned entries rewind
    needs.
    """
    entries = fluid_transcript_entries(sdk_session_id, include_inner_calls=True)
    if not entries:
        return [], {}
    from app.core.jsonl_parser import _transform_entries

    messages, usage = _transform_entries(entries, sdk_session_id, working_dir)
    # A spliced steer has no node, so it can be neither a rewind target nor an
    # ordinal in the checkpoint list rewind uses.
    checkpoint_ids = {
        cp.uuid
        for cp in checkpoints_from_entries(
            [e for e in entries if not e.get(STEER_ENTRY_FLAG)]
        )
        if cp.role == "user"
    }
    for message in messages:
        if message.get("role") == "user":
            message["checkpoint_backed"] = message.get("uuid") in checkpoint_ids
    return messages, usage

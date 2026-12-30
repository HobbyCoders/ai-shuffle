"""One chat's event log and every reader of it, for the packing suites.

``test_fluid_event_blocks.py`` runs them on the SQLite shim and
``test_fluid_event_blocks_postgres.py`` on PostgreSQL. Events are written with
the engine's store, as a real chat writes them.
"""
from datetime import datetime, timedelta, timezone
import json

from fluid.events import model as events

from app.core import pending_reconcile
from app.core.provider import fluid_pg_store, fluid_transcript
from app.db import event_blocks, fluid_event_store as store, fluid_events
from app.db.base import get_db

SDK, CHAT = "ses_packed00001", "chat-packed"
LONG_AGO = datetime(2026, 1, 1, tzinfo=timezone.utc)


def turn(first: int, name: str, *, provider: str = "anthropic", sdk: str = SDK) -> list:
    """The events of one turn, seqs ``first`` to ``first + 13`` with a gap."""
    at = {"session_id": sdk, "turn_id": f"turn-{name}", "node_id": f"node-{name}",
          "ts": LONG_AGO.timestamp() + first}
    made = [
        events.TurnStarted(**at, model="m", provider=provider, source="user", automatic=name != "one"),
        events.BlockStart(**at, index=0, block_type="text"),
        events.TextDelta(**at, index=0, text="streamed"),
        events.ToolUse(**at, tool_use_id=f"call-{name}", name="Bash",
                       input={"command": "echo 'žluťoučký 🌱'", "n": 12345678901234567890, "f": 1e-07}),
        events.ToolResult(**at, tool_use_id=f"call-{name}", name="Bash", output=f"{name} " * 400),
        events.SubagentEvent(**at, task_id=f"done-{name}", kind="started"),
        events.SubagentEvent(**at, task_id=f"done-{name}", kind="finished"),
        events.SubagentEvent(**at, task_id=f"open-{name}", kind="started"),
        events.SteerDelivered(**at, steers=[{"id": f"steer-{name}", "text": "also this"}]),
        events.ContextCompaction(**at, tier=2, reason="auto", compaction_id=f"c-{name}"),
        events.CompactionCheckpoint(**at, through=f"node-{name}", compaction_id=f"c-{name}",
                                    rows=({"role": "user", "text": "earlier"},)),
        events.Usage(**at, input_tokens=100, output_tokens=7, cache_read_tokens=3),
        events.TurnComplete(**at, stop_reason="end_turn", num_model_calls=1),
    ]
    # Real logs have gaps: a dropped or pruned event leaves its number unused.
    for seq, event in zip([*range(first, first + 5), *range(first + 6, first + 14)], made):
        object.__setattr__(event, "seq", seq)
    return made


def write(made: list, sdk: str = SDK) -> None:
    assert fluid_pg_store._append_events_sync(sdk, made)


def add_chat(cur, *, chat: str = CHAT, sdk: str = SDK, idle_days: float = 30) -> None:
    updated = datetime.now(timezone.utc) - timedelta(days=idle_days)
    cur.execute("INSERT INTO sessions (id, sdk_session_id, title, status, updated_at) VALUES (%s, %s, %s, %s, %s)",
                (chat, sdk, "Packed chat", "completed", updated.isoformat()))
    cur.execute("INSERT INTO fluid_sessions (session_id, head_node_id, created_at) VALUES (%s, NULL, 1.0)", (sdk,))


def add_nodes(cur, sdk: str = SDK) -> None:
    """Two prompts and their answers, for what reads the chat's messages."""
    from fluid.messages import Message, Text

    parent = None
    for ts, (node, role, text) in enumerate((("node-one", "user", "first"), ("answer-one", "assistant", "ok"),
                                             ("node-two", "user", "second"), ("answer-two", "assistant", "done"))):
        cur.execute("INSERT INTO fluid_session_nodes (session_id, node_id, parent_id, ts, message) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (sdk, node, parent, ts, json.dumps(Message(role, [Text(text)]).to_dict())))
        parent = node
    cur.execute("UPDATE fluid_sessions SET head_node_id = %s WHERE session_id = %s", (parent, sdk))


def open_gate() -> None:
    with get_db() as conn:
        store.gate._write(conn.cursor(), {"start": "test", "healthy_seconds": 24 * 3600})


def close_gate() -> None:
    with get_db() as conn:
        conn.cursor().execute("DELETE FROM system_settings WHERE key = %s", (store.gate.key,))


def small_blocks(monkeypatch, size: int = 4096) -> None:
    """Several blocks from a small chat, down to the last row."""
    monkeypatch.setattr(event_blocks, "BLOCK_BYTES", size)
    monkeypatch.setattr(event_blocks, "MIN_BLOCK_BYTES", 1)
    monkeypatch.setattr(event_blocks.Pace, "REST", 0)


def counts(sdk: str = SDK) -> tuple[int, int]:
    """How many events are ``(rows, packed)``."""
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(f"SELECT COUNT(*) AS n FROM {store.ROWS} WHERE session_id = %s", (sdk,))
        rows = cur.fetchone()["n"]
        cur.execute(f"SELECT COALESCE(SUM(row_count), 0) AS n FROM {store.BLOCKS} WHERE session_id = %s", (sdk,))
        return int(rows), int(cur.fetchone()["n"])


def pack() -> dict:
    """The maintenance walk, packing allowed; returns its packing counts."""
    open_gate()
    return fluid_events.maintain_fluid_event_log(7)["packed"]


def _with_cursor(read):
    with get_db() as conn:
        return read(conn.cursor())


def _pages(limit: int, max_bytes: int, classes=None) -> list:
    """The events of all pages, each page within its limits. Where a page ends
    may differ (one never goes past its block); an empty one is the end."""
    out, after = [], 0
    while page := _with_cursor(lambda cur: store.read_page(
            cur, SDK, after=after, through=10_000, limit=limit, max_bytes=max_bytes, classes=classes)):
        sizes = [len(json.dumps(row["event"], ensure_ascii=False).encode()) for row in page]
        assert len(page) <= limit and (len(page) == 1 or sum(sizes) <= max_bytes)
        out += page
        after = page[-1]["seq"]
    return out


def _attempts(cur):
    from scripts.dedupe_cancelled_usage import _engine_attempts
    return {turn_id: vars(attempt) for turn_id, attempt in _engine_attempts(cur, SDK).items()}


def _totals():
    from scripts.backfill_usage_from_events import _totals_for
    return _totals_for(SDK)


def _handoff():
    from app.network import handoff
    return handoff._history({"id": CHAT, "sdk_session_id": SDK})[handoff.EVENT_LOG]


ALL_CLASSES = ("TurnStarted", "BlockStart", "ToolUse", "ToolResult", "SubagentEvent", "SteerDelivered",
               "ContextCompaction", "CompactionCheckpoint", "Usage", "TurnComplete", "NeverStored")

READERS = {
    "store.read": lambda: _with_cursor(lambda cur: store.read(cur, SDK)),
    "store.read ranges": lambda: [
        _with_cursor(lambda cur: store.read(cur, SDK, after=after, through=through))
        for after, through in ((None, 9), (0, 14), (5, 5), (4, 6), (13, 31), (30, None), (500, None))],
    "store.read classes": lambda: [
        _with_cursor(lambda cur: store.read(cur, SDK, classes=(name,))) for name in ALL_CLASSES],
    "store.read no class": lambda: _with_cursor(lambda cur: store.read(cur, SDK, classes=())),
    "store.read_fields": lambda: _with_cursor(lambda cur: store.read_fields(
        cur, SDK, ("_cls", "name", "tool_use_id", "node_id", "missing"),
        ("TurnStarted", "ToolUse", "ToolResult"))),
    "store.read_page rows": lambda: _pages(3, 10 ** 9),
    "store.read_page bytes": lambda: _pages(1000, 700),
    "store.read_page classes": lambda: _pages(2, 2000, ("Usage", "ToolResult")),
    "store.last_seq": lambda: _with_cursor(lambda cur: store.last_seq(cur, SDK)),
    "store.last_seq_of": lambda: [_with_cursor(lambda cur: store.last_seq_of(cur, SDK, n)) for n in ALL_CLASSES],
    "store.has": lambda: [_with_cursor(lambda cur: store.has(cur, SDK, name)) for name in ALL_CLASSES],
    "engine replay": lambda: fluid_pg_store._events_since_sync(SDK, 0),
    "engine last seq": lambda: fluid_pg_store._last_event_seq_sync(SDK),
    "event rows": lambda: fluid_transcript._event_rows(SDK),
    "event rows of class": lambda: fluid_transcript._event_rows_of_class(SDK, ("ToolUse", "ToolResult")),
    "has event of class": lambda: [fluid_transcript._has_event_of_class(SDK, name) for name in ALL_CLASSES],
    "event at": lambda: [fluid_transcript._event_at(SDK, seq) for seq in range(1, 60)],
    "last turn's compactions": lambda: fluid_transcript.latest_turn_compactions(SDK),
    "steer receipts": lambda: fluid_transcript.steer_receipts(CHAT, 0),
    "steer anchors": lambda: fluid_transcript._steer_anchor_rows(SDK),
    "acp turn": lambda: fluid_transcript.has_acp_turn(SDK),
    "checkpoint heads": lambda: fluid_transcript._checkpoint_heads(SDK),
    "host turns": lambda: fluid_transcript._host_turns(SDK),
    "pending tasks": lambda: pending_reconcile.orphan_pending_ids(SDK),
    "pending last seq": lambda: pending_reconcile._max_event_seq(SDK),
    "hand-off export": _handoff,
    "usage backfill": _totals,
    "cancelled usage": lambda: _with_cursor(_attempts),
}


def answers() -> dict:
    return {name: read() for name, read in READERS.items()}


def assert_same(actual: dict, expected: dict) -> None:
    for name in READERS:
        assert actual[name] == expected[name], name

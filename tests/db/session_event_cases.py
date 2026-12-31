"""One chat's display log and every reader of it, for the packing suites.

``test_session_event_blocks.py`` runs them on the SQLite shim and
``test_session_event_blocks_postgres.py`` on PostgreSQL. Events are written with
``append_events``, as a real chat writes them.
"""
from datetime import datetime, timedelta, timezone
import json

from app.db import base, event_blocks, session_event_store as store, session_events
from app.db.base import get_db

CHAT, SDK = "chat-packed", "ses_display0001"
OTHER = "chat-other"
LONG_AGO = datetime(2026, 1, 1, tzinfo=timezone.utc)
TURNS = ("one", "two", "three", "four", "five")


def turn_events(name: str) -> list:
    """The events of one turn: every type and payload field some reader wants."""
    call, child = f"call-{name}", f"task-{name}"
    usage = {"input_tokens": 100, "output_tokens": 7, "cache_read_input_tokens": 5, "cost_usd": 0.25,
             "model_call_index": 1}
    if name == "two":
        usage["cache_creation_input_tokens"] = 40
        usage["cache_creation"] = {"ephemeral_5m_input_tokens": 40}
    made = [
        ("turn.started", {"model": "m", "source": "user"}),
        ("message.user", {"content": f"question {name} žluťoučký 🌱 needle{name}", "source": "user",
                          "accepted_input_id": f"input-{name}", "owner_input_id": f"input-{name}",
                          "attachments": [{"name": f"{name}.txt", "upload_id": f"upload-{name}"}]}),
        ("system.compaction_status", {"state": "started"}),
        ("system.compaction_boundary", {"data": {"trigger": "auto", "compaction_event_id": f"c-{name}",
                                                 "compaction_event_ts": 5.0, "pre_tokens": 9}}),
        ("assistant.text_delta", {"text": f"answer {name} "}),
        ("assistant.text_delta", {"text": "goes on. " * 40}),
        ("tool.use", {"tool_use_id": call, "name": "Bash", "input": {"n": 12345678901234567890, "f": 1e-07},
                      "screenshot": f"/api/v1/artifacts/shot-{name}", "tool_name": "Bash"}),
        ("subagent.started", {"task_id": child, "tool_use_id": call, "description": "work"}),
        ("subagent.progress", {"kind": "tool_result", "task_id": child, "payload": {
            "artifact_hashes": [f"child-{name}"], "output": f"names-{name}"}}),
        ("task.updated", {"task_id": child, "tool_use_id": call, "state": "running", "task": {"id": child}}),
        ("task.updated", {"task_id": child, "tool_use_id": call, "state": "completed", "task": {"id": child}}),
        ("swarm.updated", {"swarm": {"id": f"swarm-{name}", "state": "running"}}),
        ("tool.result", {"tool_use_id": call, "content": f"{name} output " * 300, "is_error": False}),
        ("interaction.requested", {"interaction_id": f"ask-{name}", "kind": "question"}),
        ("interaction.resolved", {"interaction_id": f"ask-{name}", "status": "answered"}),
        ("plan.updated", {"plan": f"plan {name}", "status": "ready", "revision": 1}),
        ("artifact.created", {"hash": name, "name": f"{name}.png"}),
        ("system.note", {"subtype": "handoff", "text": f"note {name}",
                         "data": {"handoff_id": f"move-{name}", "status": "moved"}}),
        ("system.note", {"subtype": "agent_post", "text": f"post {name}", "data": {"post_id": f"post-{name}"}}),
        ("system.note", {"subtype": "limit_resume", "data": {"limit_key": f"limit-{name}", "status": "cancelled"}}),
        ("away.context_delivered", {"away": name != "five"}),
        ("message.assistant", {"content": f"final {name}. needle{name}", "model": "m"}),
        ("turn.usage", {"usage": usage, "call_index": 0, "model": "m"}),
    ]
    end = ("turn.aborted", {"reason": "error", "retry_at": "2026-01-01T00:00:00+00:00"}) if name == "three" \
        else ("turn.completed", {"usage": usage, "stop_reason": "end_turn", "num_model_calls": 1})
    return [{"id": f"{CHAT}-{name}-{at}", "type": kind, "payload": payload, "turn_id": f"turn-{name}",
             "command_id": f"command-{name}" if kind == "message.user" else None}
            for at, (kind, payload) in enumerate([*made, end])]


def add_chat(session_id: str = CHAT, sdk: str = SDK, *, idle_days: float = 30) -> None:
    updated = datetime.now(timezone.utc) - timedelta(days=idle_days)
    with get_db() as conn:
        conn.cursor().execute(
            "INSERT INTO sessions (id, sdk_session_id, title, status, updated_at) VALUES (%s, %s, %s, %s, %s)",
            (session_id, sdk, session_id, "completed", updated.isoformat()))


def age(session_id: str = CHAT, *, idle_days: float = 30) -> None:
    """Make the chat idle, and date each event a minute after the one before."""
    updated = datetime.now(timezone.utc) - timedelta(days=idle_days)
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, seq FROM session_events WHERE session_id = %s", (session_id,))
        for row in cur.fetchall():
            at = LONG_AGO + timedelta(minutes=row["seq"], microseconds=123456)
            cur.execute("UPDATE session_events SET created_at = %s, run_id = 'run-' || substr(turn_id, 6) "
                        "WHERE id = %s", (at.isoformat(), row["id"]))
        cur.execute("UPDATE sessions SET updated_at = %s WHERE id = %s", (updated.isoformat(), session_id))


def seed(turns=TURNS) -> None:
    add_chat()
    for name in turns:
        session_events.append_events(CHAT, turn_events(name))
        if name == "two":  # Real logs have gaps: an unused number, a merged delta.
            with get_db() as conn:
                conn.cursor().execute("DELETE FROM session_events WHERE id = %s", (f"{CHAT}-two-5",))
    age()


def small_blocks(monkeypatch, size: int = 3000) -> None:
    """Several blocks from a small chat, down to the last rows."""
    monkeypatch.setattr(event_blocks, "BLOCK_BYTES", size)
    monkeypatch.setattr(event_blocks, "MIN_BLOCK_BYTES", 1)
    monkeypatch.setattr(event_blocks.Pace, "REST", 0)


def set_gate(hours: float) -> None:
    """Written here, since the app's helper looks for the table in ``public`` and
    the sync suite's workers each have a schema."""
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM system_settings WHERE key = %s", (store.gate.key,))
        cur.execute("INSERT INTO system_settings (key, value) VALUES (%s, %s)",
                    (store.gate.key, json.dumps({"start": "test", "healthy_seconds": hours * 3600})))


def cutoff(idle_days: float = 7) -> str:
    """What the packer calls idle: not used since. Never a fixed date, as ``add_chat`` counts from today."""
    return (datetime.now(timezone.utc) - timedelta(days=idle_days)).isoformat()


def pack(session_id: str = CHAT, *, idle_days: float = 7, failed: int = 0) -> dict:
    set_gate(24)
    counts = dict.fromkeys(("sessions", "blocks", "rows", "bytes_before", "bytes_after", "failed"), 0)
    store.pack_chat(session_id, cutoff(idle_days), event_blocks.Pace(), counts)
    assert counts["failed"] == failed, counts
    return counts


def unpack_all(session_id: str = CHAT) -> int:
    with get_db() as conn:
        cur = conn.cursor()
        store.lock(cur, session_id)
        return store.make_writable(cur, session_id)


def counts(session_id: str = CHAT) -> tuple[int, int]:
    """How many events are ``(rows, packed)``."""
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) AS n FROM session_events WHERE session_id = %s", (session_id,))
        rows = cur.fetchone()["n"]
        cur.execute("SELECT COALESCE(SUM(row_count), 0) AS n FROM session_event_blocks WHERE session_id = %s",
                    (session_id,))
        return int(rows), int(cur.fetchone()["n"])


def raw_rows(session_id: str = CHAT) -> list:
    """The rows as stored, for comparing the table before packing and after unpacking."""
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT *, CAST(payload AS TEXT) AS body FROM session_events WHERE session_id = %s ORDER BY seq",
                    (session_id,))
        return [dict(row) for row in cur.fetchall()]


def _cur(read):
    with get_db() as conn:
        return read(conn.cursor())


def _turnwise(read):
    return lambda: [read(f"turn-{name}", name) for name in TURNS]


def _pages() -> list:
    out, after = [], 0
    while page := session_events.get_events(CHAT, after, limit=7):
        assert len(page) <= 7
        out += page
        after = page[-1]["seq"]
    return out


def _tail_windows():
    return [session_events.get_tail_window_start(CHAT, before=before, turns_wanted=wanted)
            for before in (None, 60, 30, 3) for wanted in (1, 2, 4)]


def _user_metadata():
    from app.db.session_message_windows import read_window_user_metadata
    return [read_window_user_metadata(CHAT, start, {f"question {name} žluťoučký 🌱 needle{name}": 1 for name in TURNS})
            for start in (0, 40)]


def _projection():
    from app.db import transcript_projection_work as work
    return [(work.source_index(CHAT, after, through), work.source_rows(CHAT, after, through))
            for after, through in ((0, 10_000), (10, 50), (200, 300))]


def _may_fetch():
    """Which bytes this chat grants: its own artifact, a screenshot and a child
    worker's image, but not a hash that some output only mentions."""
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.core.artifact_access import authorize_session_artifact

    def allowed(digest):
        try:
            authorize_session_artifact(SimpleNamespace(state=SimpleNamespace(is_admin=True)),
                                       {"created_by_session": OTHER}, digest, CHAT)
        except HTTPException:
            return False
        return True

    found = {kind: [allowed(kind + name) for name in TURNS] for kind in ("", "shot-", "child-", "names-", "absent-")}
    assert found == {kind: [kind not in ("names-", "absent-")] * len(TURNS) for kind in found}
    return found


def _fluid(name, *args):
    from app.core.provider import fluid_pg_store
    return _cur(lambda cur: getattr(fluid_pg_store, name)(cur, CHAT, *args))


def _call(module, name, *args, **kwargs):
    import importlib
    return getattr(importlib.import_module(module), name)(*args, **kwargs)


ALL_TYPES = tuple(dict.fromkeys(event["type"] for name in ("one", "three") for event in turn_events(name)))

#: Name: read. Each gives the same for a chat of rows and a packed one.
READERS = {
    "store.read": lambda: _cur(lambda cur: store.read(cur, CHAT)),
    "store.read ranges": lambda: [
        _cur(lambda cur: store.read(cur, CHAT, ("seq", "id"), after=after, through=through))
        for after, through in ((None, 9), (0, 14), (5, 5), (4, 6), (13, 91), (30, None), (900, None))],
    "store.read types": lambda: [_cur(lambda cur: store.read(cur, CHAT, types=(kind,))) for kind in ALL_TYPES],
    "store.read limits": lambda: [
        _cur(lambda cur: store.read(cur, CHAT, ("seq",), after=after, limit=limit, newest_first=newest))
        for after in (None, 7, 60) for limit in (1, 2, 5, 40, 500) for newest in (False, True)],
    "store.read turn": _turnwise(lambda turn, _: _cur(lambda cur: store.read(cur, CHAT, turn_id=turn))),
    "store.read text and size": lambda: _cur(lambda cur: store.read(
        cur, CHAT, ("seq",), text={"tool": ("tool_use_id",), "swarm": ("swarm", "id")},
        size="chars")) + _cur(lambda cur: store.read(cur, CHAT, ("seq",), size="bytes")),
    "store.read payload_of": lambda: _cur(lambda cur: store.read(cur, CHAT, payload_of=("tool.use",))),
    "store.read match": lambda: [_cur(lambda cur: store.read(cur, CHAT, ("seq",), match=match)) for match in (
        store.payload_is(task_id="task-two"), store.payload_is(subtype="handoff"),
        store.written_since((LONG_AGO + timedelta(minutes=50)).isoformat()))],
    "store.read seqs": lambda: _cur(lambda cur: store.read(cur, CHAT, seqs=(1, 2, 29, 50, 90, 4000))),
    "store.read_many": lambda: [_cur(lambda cur: store.read_many(cur, {CHAT: after, OTHER: 0}, limit))
                                for after in (0, 40, 100) for limit in (3, 1000)],
    "store.by_id": lambda: _cur(lambda cur: store.by_id(
        cur, CHAT, [f"{CHAT}-{name}-{at}" for name in TURNS for at in (0, 5, 9, 22)] + ["absent"])),
    "store.rows_of": lambda: _cur(lambda cur: store.rows_of(
        cur, [f"{CHAT}|{seq}" for seq in (1, 28, 29, 77)] + ["nobody|4", "odd"])),
    "store.has": lambda: [_cur(lambda cur: store.has(cur, CHAT, types=(kind,))) for kind in (*ALL_TYPES, "absent")]
    + [_cur(lambda cur: store.has(cur, CHAT, seqs=(seq,))) for seq in range(0, 120)],
    "store ends": lambda: _cur(lambda cur: (store.first_id(cur, CHAT), store.last_seq(cur, CHAT))),
    "get_events": lambda: session_events.get_events(CHAT, 0, limit=1000),
    "get_events pages": _pages,
    "get_events types": lambda: session_events.get_events(CHAT, 0, event_types=("message.user", "turn.usage")),
    "read_events": lambda: session_events.read_events(CHAT, event_types=("message.user",)),
    "get_events_multi": lambda: session_events.get_events_multi({CHAT: 20, OTHER: 1}, limit=60),
    "get_max_seq": lambda: session_events.get_max_seq(CHAT),
    "get_tail_window_start": _tail_windows,
    "get_launches_before": lambda: [session_events.get_launches_before(CHAT, seq) for seq in (30, 60, 200)],
    "get_last_lifecycle_event": lambda: [
        session_events.get_last_lifecycle_event(CHAT, ("turn.completed", "turn.aborted"), turn_id=turn)
        for turn in (None, "turn-one", "turn-three")],
    "get_turn_terminal": _turnwise(lambda turn, _: session_events.get_turn_terminal(CHAT, turn)),
    "get_latest_task_updates": lambda: session_events.get_latest_task_updates(CHAT),
    "get_latest_swarm_snapshots": lambda: session_events.get_latest_swarm_snapshots(CHAT),
    "get_compaction_events_before": lambda: [session_events.get_compaction_events_before(CHAT, seq)
                                             for seq in (5, 50, 500)],
    "get_latest_system_note": lambda: [session_events.get_latest_system_note(CHAT, kind)
                                       for kind in ("handoff", "agent_post", "absent")],
    "has_subagent_started": _turnwise(lambda _, name: session_events.has_subagent_started(CHAT, f"task-{name}")),
    "get_user_seq_for_turn": _turnwise(lambda turn, _: session_events.get_user_seq_for_turn(CHAT, turn)),
    "has_event_at": lambda: [session_events.has_event_at(CHAT, seq) for seq in range(0, 120)],
    "get_log_check": lambda: [session_events.get_log_check(CHAT, seq) for seq in (0, 1, 28, 29, 60, 114, 500)],
    "get_reader_epoch": lambda: session_events.get_reader_epoch(CHAT),
    "get_tool_use_seqs": lambda: [session_events.get_tool_use_seqs(CHAT, seq) for seq in (0, 50)],
    "get_watermark": lambda: [session_events.get_watermark(CHAT, at_seq=seq) for seq in (None, 3, 28, 80)],
    "event messages": lambda: _call("app.api.sessions_helpers", "load_event_messages", CHAT),
    "projection work": _projection,
    "plan": lambda: _call("app.db.session_plans", "projection", CHAT),
    "questions tail": lambda: [_cur(lambda cur: list(_call(
        "app.db.session_questions", "_tail", cur, CHAT, lifecycle_only=only))) for only in (False, True)],
    "worker steps": lambda: _call("app.db.background_tasks", "latest_worker_steps", [CHAT]),
    "transcript text": lambda: _call("app.network.catalog", "transcript_text", CHAT),
    "away": lambda: _call("app.core.away_mode", "_last_delivered_away", CHAT),
    "final answer": _turnwise(lambda turn, _: _call("app.core.composer_suggestions", "_final_answer", CHAT, turn)),
    "limit keys": lambda: _call("app.core.limit_resume", "handled_limit_keys", CHAT),
    "limit decision": lambda: _call("app.core.limit_resume", "_last_decision", CHAT),
    "compaction cards": lambda: _call("app.core.provider.fluid_transcript", "recorded_compaction_cards", CHAT),
    "last call": lambda: [_call("app.core.send_cost", "_last_call", CHAT, include_cache_write=write)
                          for write in (False, True)],
    "terminal": _turnwise(lambda turn, _: _call("app.core.turn_scheduler", "_turn_terminal_payload", CHAT, turn)),
    "limit": _turnwise(lambda turn, _: _call("app.core.turn_scheduler", "_turn_limit_payload", CHAT, turn)),
    "compaction outcome": _turnwise(
        lambda turn, _: _call("app.core.turn_scheduler", "_compaction_outcome", CHAT, turn)),
    "model calls": _turnwise(lambda turn, _: _call("app.core.turn_scheduler", "_turn_model_call_count", CHAT, turn)),
    "upload events": lambda: [_call("app.core.upload_transfer", "_recorded_upload_events", CHAT, event_id)
                              for event_id in (None, f"{CHAT}-two-1", f"{CHAT}-two-2")],
    "attention tool": lambda: [_call("app.services.attention_dispatcher", "latest_tool_id", CHAT, name)
                               for name in (None, "Bash")],
    "spent before": lambda: _call("app.core.task_handoff", "_unbooked_earlier", CHAT, {"run-five"}),
    "spend records": lambda: _cur(lambda cur: _call("app.core.spending_limits", "_has_spend_records", cur, CHAT)),
    "compacting": lambda: _call("app.core.streaming_status", "compacting_session_ids", [CHAT, OTHER]),
    "time context": lambda: _call("app.core.time_awareness", "session_time_context", CHAT, "user", "input-five")[
        "last_owner_at"],
    "handoff rows": lambda: _call("app.network.handoff", "_history", {"id": CHAT, "sdk_session_id": SDK})[
        "session_events"],
    "artifact access": _may_fetch,
    "recall rows": lambda: _fluid("_event_recall_rows"),
    "recall preview": lambda: _fluid("_event_preview_sync"),
    "dedupe calls": lambda: _cur(lambda cur: _call("scripts.dedupe_cancelled_usage", "_app_call_indices", cur, CHAT)),
}

#: PostgreSQL only: SQLite has no ``ANY(array)`` and no real times, and its
#: ``->>`` gives a boolean as a number.
PG_READERS = {
    "window user metadata": _user_metadata,
    "store.read booleans": lambda: _cur(lambda cur: store.read(
        cur, CHAT, ("seq",), text={"wrong": ("is_error",)}, match=store.payload_is(is_error="false"))),
    "store.read since": lambda: _cur(lambda cur: store.read(
        cur, CHAT, ("seq",), match=store.written_since(LONG_AGO + timedelta(minutes=50)))),
}
#: Those whose answer for this chat is nothing.
EMPTY = {"away", "compacting", "window user metadata"}


def snapshot() -> dict:
    readers = {**READERS, **(PG_READERS if base._pg_pool is not None else {})}
    found = {name: read() for name, read in readers.items()}
    empty = {name for name, value in found.items() if not value} - EMPTY
    assert not empty, f"the corpus has nothing for {sorted(empty)}"
    return found

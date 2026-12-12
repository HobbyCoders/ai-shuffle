"""Real PostgreSQL message-window budgets and differential REST projection tests."""
from __future__ import annotations

from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.auth import require_auth
from app.api.sessions import router
from app.db import database
from scripts.devloop.seed import ensure_dev_agent
from tests.db.postgres_harness import pg_schema as pg_schema, requires_real_pg

pytestmark = requires_real_pg


@pytest.fixture
def api():
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_auth] = lambda: "test-token"
    return app


@pytest.fixture
def chat(pg_schema):
    from uuid import uuid4
    sid = f"message-window-{uuid4()}"
    ensure_dev_agent()
    database.create_session(session_id=sid, profile_id="dev-agent", title="Window parity")
    yield sid
    database.delete_session(sid)


def append(sid, rows):
    """Persist through the real source writer, not a mock returning prepared messages."""
    from app.db.session_events import append_events
    return append_events(sid, [{"type": kind, "payload": payload, "turn_id": turn}
                               for kind, payload, turn in rows])


def assert_route_parity(client, sid, limit, before=None):
    from app.api import sessions
    params = {"message_limit": limit}
    if before is not None:
        params["before_seq"] = before
    actual = client.get(f"/api/v1/sessions/{sid}", params=params)
    with patch.object(sessions, "load_event_message_window", return_value=None):
        full = client.get(f"/api/v1/sessions/{sid}", params=params)
    assert actual.status_code == full.status_code == 200
    assert actual.json()["messages"] == full.json()["messages"]
    assert {k: v for k, v in actual.headers.items() if k.startswith("x-message-")} == {
        k: v for k, v in full.headers.items() if k.startswith("x-message-")}
    return actual


def test_differential_streams_tools_answers_compaction_cost_and_user_occurrences(chat, api):
    from app.api.sessions_helpers import load_event_message_window
    from app.db.analytics import log_usage

    rows = []
    for index in range(4):
        turn = f"t{index}"
        rows += [("turn.started", {"profile_id": f"profile-{index}"}, turn),
                 ("message.user", {"content": "same"}, turn)]
        # Cross the full reader's 500-row page boundary in the first message.
        rows += [("assistant.text_delta", {"text": f"{index}:"}, turn)] * (510 if index == 0 else 2)
        rows += [("tool.input_delta", {"tool_use_id": f"tool-{index}", "partial_json": '{"a":'}, turn),
                 ("assistant.thinking_delta", {"text": "**First**", "subtype": "reasoning"}, turn),
                 ("assistant.thinking_delta", {"text": "**Next**", "subtype": "reasoning"}, turn),
                 ("tool.use", {"tool_use_id": f"tool-{index}", "name": "Read", "input": {"a": 1}}, turn),
                 ("assistant.text_delta", {"text": "final"}, turn),
                 # Updating an existing tool does not split the open text.
                 ("tool.input_delta", {"tool_use_id": f"tool-{index}", "partial_json": "1}"}, turn),
                 ("tool.result", {"tool_use_id": f"tool-{index}", "content_preview": "done"}, turn),
                 ("assistant.text_delta", {"text": " answer"}, turn),
                 ("interaction.requested", {"kind": "question", "request_id": f"q{index}"}, turn),
                 ("interaction.answered", {"request_id": f"q{index}", "answer": {"text": "yes"}}, turn),
                 ("system.note", {"subtype": "model_info"}, turn),
                 ("assistant.text_delta", {"text": "."}, turn),
                 ("system.compaction_boundary", {"subtype": "compact_boundary", "data": {
                     "compact_metadata": {"pre_tokens": 1000}}}, turn),
                 ("turn.completed", {}, turn)]
        database.add_session_message(chat, "user", "same", metadata={"occurrence": index})
        log_usage(chat, "dev-agent", "test-model", 20, index + 1, .125 * (index + 1),
                  100 + index, usage_estimated=index == 3, cost_unpriced=index == 1)
    # A much later result must update the original card, not become a new bubble.
    rows.append(("tool.result", {"tool_use_id": "tool-0", "content_preview": "late result"}, "t3"))
    append(chat, rows)
    assert load_event_message_window(chat, limit=1) is not None
    with TestClient(api) as client:
        for limit, before in ((1, None), (2, None), (4, None), (7, None), (100, None),
                              (3, 8), (2, 2), (1, 0), (7, 9999)):
            assert_route_parity(client, chat, limit, before)
        last = client.get(f"/api/v1/sessions/{chat}?message_limit=4").json()["messages"]
        final = next(m for m in last if (m.get("metadata") or {}).get("is_final_message"))
        assert final["metadata"]["total_cost_usd"] == 1.25
        assert final["metadata"]["cost_unpriced"] is True
        assert final["metadata"]["usage_estimated"] is True
        # Exercise the real lossless retention rewrite too: holes, first IDs
        # retained at the last delta seq, and compacted thinking all still agree.
        from app.db.session_events import compact_session_deltas
        runs, removed = compact_session_deltas(chat, keep_tail_events=0)
        assert runs > 0 and removed > 0
        for limit, before in ((1, None), (7, None), (3, 8)):
            assert_route_parity(client, chat, limit, before)


@pytest.mark.parametrize("reason", ["rewind", "discarded", "restored", "approval", "reopened-tool", "reminder",
                                    "agent-post", "oversize"])
def test_nonlocal_or_oversize_event_shapes_fall_back_without_changing_pages(chat, api, monkeypatch, reason):
    from app.api.sessions_helpers import load_event_message_window
    from app.db import session_message_windows

    rows = [("turn.started", {}, "a"), ("message.user", {"content": "first"}, "a"),
            ("tool.use", {"tool_use_id": "shared", "name": "Read", "input": {}}, "a"),
            ("message.assistant", {"content": "before"}, "a"), ("turn.completed", {}, "a"),
            ("turn.started", {}, "b"), ("message.user", {"content": "second"}, "b"),
            ("message.assistant", {"content": "after"}, "b")]
    if reason == "rewind":
        rows += [("transcript.rewound", {"from_seq": 7}, "b"),
                 ("message.assistant", {"content": "replacement"}, "b")]
    elif reason == "discarded":
        # A safety check declined the call that streamed "after".
        rows += [("system.note", {"subtype": "attempt_discarded", "data": {"reason": "guardrail"}}, "b"),
                 ("message.assistant", {"content": "replacement"}, "b")]
    elif reason == "restored":
        # A stopped message went back to the composer: its row must go too.
        rows += [("system.note", {"subtype": "unsent_restored", "data": {"message_id": "stopped-row"}}, "b"),
                 ("message.assistant", {"content": "replacement"}, "b")]
    elif reason == "approval":
        rows += [("interaction.requested", {"kind": "permission", "request_id": "r1",
                    "request": {"assistant_confirm": {"question": "May I?"}}}, "b"),
                 ("interaction.answered", {"request_id": "r1", "answer": {"decision": "deny"}}, "b"),
                 ("interaction.requested", {"kind": "permission", "request_id": "r2",
                    "request": {"assistant_confirm": {"question": "May I?"}}}, "b")]
    elif reason == "reopened-tool":
        rows += [("tool.use", {"tool_use_id": "shared", "name": "Read", "input": {"late": True}}, "b")]
    elif reason == "reminder":
        rows += [("message.user", {"content": "hi\n<system•reminder>\n# Memory\nsecret fixture\n</system•reminder>"}, "b")]
    elif reason == "agent-post":
        # A task's progress line delivered in the first turn and updated in the
        # last: the update belongs to the first card (in the counted prefix),
        # not a new bubble in the folded suffix.
        def note(revision, text):
            return ("system.note", {"subtype": "agent_post", "data": {
                "post_id": "task-progress:t1", "revision": revision, "text": text}}, None)
        rows[3:3] = [note(1, "Step 1")]
        rows += [note(3, "Step 3")]
    else:
        monkeypatch.setattr(session_message_windows, "MAX_WINDOW_SOURCE_ROWS", 2)
    append(chat, rows)
    assert load_event_message_window(chat, limit=1) is None
    with TestClient(api) as client:
        for limit, before in ((1, None), (3, None), (3, 4)):
            assert_route_parity(client, chat, limit, before)
        if reason == "agent-post":  # Revisions out of order: tests/core/test_agent_progress.py.
            shown = client.get(f"/api/v1/sessions/{chat}").json()["messages"]
            cards = [m for m in shown if m.get("systemSubtype") == "agent_post"]
            assert [(c["content"], c["systemData"]["revision"]) for c in cards] == [("Step 3", 3)]
            # After the first user message and its tool card, where Step 1 landed.
            assert shown.index(cards[0]) == 2


def test_legacy_fallback_and_event_only_nonbubble_history_do_not_resurrect_rows(chat, api):
    database.add_session_message(chat, "user", "legacy prompt")
    database.add_session_message(chat, "assistant", "legacy answer")
    with TestClient(api) as client:
        assert_route_parity(client, chat, 1)
        append(chat, [("turn.started", {}, "t"), ("turn.completed", {}, "t")])
        response = assert_route_parity(client, chat, 1)
        assert response.json()["messages"] == []
        assert response.headers["x-message-total"] == "0"


@pytest.mark.parametrize("source", ["store", "fluid"])
def test_rich_local_sources_keep_their_full_reader_and_exact_windows(chat, api, source):
    import asyncio
    from uuid import uuid4
    from app.api import sessions

    sdk = "ses_" + uuid4().hex[:12] if source == "fluid" else str(uuid4())
    database.update_session(chat, sdk_session_id=sdk)
    if source == "store":
        from app.core.pg_session_store import _backfill_entries_sync
        entries = [{"type": role, "uuid": f"{sdk}-{i}", "message": {"role": role, "content": content}}
                   for i, (role, content) in enumerate([
                       ("user", "one"), ("assistant", "first answer"),
                       ("user", "two"), ("assistant", "last answer")])]
        _backfill_entries_sync({"project_key": "window-project", "session_id": sdk}, entries)
    else:
        from app.core.provider.fluid_pg_store import PgFluidStore
        from fluid.messages import Message, Text
        from fluid.store.base import SessionNode

        async def write():
            store = PgFluidStore()
            await store.create_session(sdk)
            parent = None
            for i, (role, content) in enumerate([
                ("user", "one"), ("assistant", "first answer"),
                ("user", "two"), ("assistant", "last answer")]):
                node = SessionNode(f"node-{i}", parent, Message(role, [Text(content)]))
                await store.append(sdk, node)
                parent = node.node_id
            await store.set_head(sdk, parent)
        asyncio.run(write())
    # If a rich local reader succeeds, the new event-window reader must NOT run.
    with patch.object(sessions, "load_event_message_window", side_effect=AssertionError("local source changed")):
        with TestClient(api) as client:
            for limit, before in ((1, None), (2, None), (2, 2)):
                response = assert_route_parity(client, chat, limit, before)
                assert response.headers["x-message-total"] == "4"


def test_store_backfill_folds_the_main_transcript_into_its_summary():
    """The backfill's summary fold: first prompt kept, watermark on the last main row."""
    from uuid import uuid4
    from app.core.pg_session_store import _backfill_entries_sync
    from app.db.base import get_db

    sdk = str(uuid4())
    key = {"project_key": "fold-project", "session_id": sdk}
    _backfill_entries_sync(key, [
        {"type": "user", "uuid": f"{sdk}-0", "message": {"role": "user", "content": "hello"}},
        {"type": "assistant", "uuid": f"{sdk}-1", "message": {"role": "assistant", "content": "hi"}}])
    _backfill_entries_sync({**key, "subpath": "subagents/agent-fold"}, [
        {"type": "user", "uuid": f"{sdk}-s", "message": {"role": "user", "content": "subagent prompt"}}])
    try:
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT data, folded_through_id FROM session_store_summaries "
                        "WHERE session_id = %s", (sdk,))
            summary = cur.fetchone()
            cur.execute("SELECT MAX(id) AS last_main FROM session_store_entries "
                        "WHERE session_id = %s AND subpath IS NULL", (sdk,))
            last_main = cur.fetchone()["last_main"]
        assert summary["data"]["first_prompt"] == "hello"
        assert int(summary["folded_through_id"]) == int(last_main)
    finally:
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM session_store_entries WHERE session_id = %s", (sdk,))
            cur.execute("DELETE FROM session_store_summaries WHERE session_id = %s", (sdk,))


def test_sdk_alias_keeps_full_path_metadata_compatibility(chat, api):
    from uuid import uuid4
    from app.db.analytics import log_usage
    sdk = str(uuid4())
    database.update_session(chat, sdk_session_id=sdk)
    append(chat, [("turn.started", {}, "t"), ("message.user", {"content": "one"}, "t"),
                  ("message.assistant", {"content": "answer"}, "t")])
    log_usage(chat, "dev-agent", "test", 1, 2, .25, 5)
    with TestClient(api) as client:
        assert_route_parity(client, sdk, 1)


def test_differential_adversarial_boundary_grammar(chat, api):
    """Deterministic interleavings, not a timing or random-coverage assertion."""
    import random
    randomizer = random.Random(845)
    rows = [("message.assistant", {"content": "before any user"}, None)]
    for i in range(12):
        turn = f"t{i}"
        rows += [("turn.started", {"profile_id": f"p{i}"}, turn),
                 ("message.user", {"content": "" if i % 3 else None}, turn)]
        for j in range(8):
            kind, payload = randomizer.choice([
                ("assistant.text_delta", {"text": " a"}),
                ("assistant.text_delta", {"text": "\u2003"}),
                ("assistant.thinking_delta", {"text": "**x**", "subtype": "reasoning"}),
                ("assistant.thinking_delta", {"text": " y"}),
                ("tool.input_delta", {"tool_use_id": f"tool-{i}", "partial_json": "{}"}),
                ("tool.use", {"tool_use_id": f"tool-{i}", "name": "Read", "input": {}}),
                ("tool.result", {"tool_use_id": f"tool-{i}", "content_preview": "output"}),
                ("system.note", {"subtype": "model_info"}),
                ("system.note", {"subtype": "notice", "data": {"content": "note"}}),
                ("message.assistant", {"content": "", "kind": "thinking"}),
                ("message.user", {"content": "steer"}),
            ])
            rows.append((kind, payload, turn))
        rows.append(("turn.parked", {}, turn))
    append(chat, rows)
    for index in range(15):
        database.add_session_message(chat, "user", "", metadata={"empty_occurrence": index})
    from app.db.analytics import log_usage
    for i in range(24):
        log_usage(chat, "dev-agent", "test", 1, 2, .0625, i)
    from app.api.sessions_helpers import load_event_message_window
    with TestClient(api) as client:
        for limit, before in ((1, None), (7, None), (15, None), (5, 16), (5, 43), (1000, None)):
            assert load_event_message_window(chat, limit=limit, before_seq=before) is not None
            assert_route_parity(client, chat, limit, before)


@pytest.mark.parametrize("kind,payload", [
    ("system.note", {"subtype": "model_info", "data": "ignored"}),
    ("system.note", {"subtype": "background_tasks_changed", "data": ["ignored"]}),
    ("interaction.requested", {"kind": "permission", "request": "not an object"}),
    ("interaction.requested", {"kind": "permission", "request": {"assistant_confirm": "not an object"}}),
    ("interaction.answered", {"request_id": ["invalid"], "answer": {"decision": {"invalid": True}}}),
    ("interaction.expired", {"request_id": {"invalid": True}}),
    ("tool.result", {"tool_use_id": "prefix-tool", "artifact_hashes": [7, {"ignored": True}, "bad"]}),
    ("tool.use", {"tool_use_id": "prefix-tool", "input": ["opaque", "input"]}),
])
def test_checked_or_ignored_prefix_shapes_still_match_full_path(chat, api, kind, payload):
    from app.api.sessions_helpers import load_event_message_window
    append(chat, [("turn.started", {}, "a"), ("message.user", {"content": "old"}, "a"),
                  ("tool.use", {"tool_use_id": "prefix-tool", "name": "Read", "input": {}}, "a"),
                  (kind, payload, "a"), ("turn.completed", {}, "a"),
                  ("turn.started", {}, "b"), ("message.user", {"content": "new"}, "b"),
                  ("message.assistant", {"content": "new answer"}, "b")])
    with TestClient(api) as client:
        assert_route_parity(client, chat, 1)
        assert load_event_message_window(chat, limit=1) is not None

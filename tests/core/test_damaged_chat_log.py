"""A chat whose packed events are damaged is never taken for an empty or shorter one.

What reads one chat raises, or says that it cannot be read. Work on many chats
leaves that chat out and goes on with the others.
"""
import json
from unittest.mock import AsyncMock

import pytest

from app.core import (agent_chat, agent_messaging, provider_agent, provider_agent_feed, rewind_db_sync,
                      session_orchestration, spending_limits, streaming_status, turn_outcome)
from app.core.task_registry import task_registry
from app.db import background_tasks, session_event_store as store, session_events, sessions, task_runs
from app.db.base import get_db
from app.db.event_blocks import DamagedBlockError
from tests.db import session_event_cases as cases
from tests.db.session_event_cases import CHAT, OTHER


def sql(statement, params=()):
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(statement, params)
        return [dict(row) for row in cur.fetchall()] if cur.description else []


@pytest.fixture(autouse=True)
def damaged(monkeypatch):
    """CHAT came back after it was packed. Its blocks are damaged since."""
    store._left_out.clear()
    task_registry.reset_all()
    cases.small_blocks(monkeypatch)
    cases.seed()
    cases.pack()
    session_events.append_events(CHAT, [
        {"type": "turn.started", "turn_id": "again", "payload": {}},
        {"type": "message.assistant", "turn_id": "again", "payload": {"content": "The new report", "kind": "text"}},
        {"type": "turn.completed", "turn_id": "again", "payload": {}}])
    for block in sql("SELECT first_seq, data FROM session_event_blocks"):
        data = bytes(block["data"])
        sql("UPDATE session_event_blocks SET data = %s WHERE first_seq = %s",
            (data[:-1] + bytes([data[-1] ^ 1]), block["first_seq"]))
    yield
    task_registry.reset_all()


def add_whole_chat():
    cases.add_chat(OTHER, "ses_other000001")
    session_events.append_events(OTHER, [
        {"id": f"other-{at}", "type": kind, "turn_id": "t", "payload": payload} for at, (kind, payload) in enumerate([
            ("turn.started", {}), ("system.compaction_status", {"state": "started"}),
            ("message.assistant", {"content": "whole", "kind": "text"})])])


@pytest.mark.parametrize("read", [
    lambda: provider_agent._load_session_events(CHAT, "again"),
    lambda: provider_agent.final_assistant_text(CHAT),
    lambda: turn_outcome.load_session_events(CHAT),
    lambda: turn_outcome.final_turn_outcome(CHAT, "no such turn"),
    lambda: turn_outcome.extract_final_assistant_text(CHAT, "turn-one"),
], ids=["report events", "report", "log", "outcome", "text"])
def test_a_reader_of_one_chat_raises(read):
    with pytest.raises(DamagedBlockError):
        read()


def test_what_needs_no_damaged_block_still_answers():
    assert turn_outcome.extract_final_assistant_text(CHAT, "again") == "The new report"
    assert provider_agent.final_turn_outcome(CHAT)["terminal_found"]


def test_an_outcome_whose_last_turn_is_in_the_damaged_block_raises():
    sql("DELETE FROM session_events WHERE session_id = %s AND event_type LIKE 'turn.%%'", (CHAT,))
    with pytest.raises(DamagedBlockError):
        provider_agent.final_turn_outcome(CHAT)


def test_positions_are_not_guessed(monkeypatch):
    from app.api import sessions_helpers

    messages = [{"role": "assistant", "content": "The new report"}]
    with pytest.raises(DamagedBlockError):
        sessions_helpers.attach_event_positions(messages, CHAT)
    assert messages == [{"role": "assistant", "content": "The new report"}]


async def test_a_continued_worker_says_why_there_is_no_report(monkeypatch, tmp_path):
    """Its parent hears of an error at once: not of an empty success, not never."""
    from app.core import turn_scheduler
    from app.db import database

    task_registry.start_task("parent", CHAT, "agent", "Review", tool_use_id=CHAT)
    monkeypatch.setattr(database, "get_session", lambda sid: None)
    monkeypatch.setattr(turn_scheduler, "_session_has_parked_turn", lambda sid: False)
    monkeypatch.setattr("app.db.turns.session_has_unsettled_turns", lambda sid: False)
    monkeypatch.setattr("app.db.turns.get_cwd_failure", lambda sid: None)
    monkeypatch.setattr(turn_scheduler, "_latest_context_turn", lambda sid: {"id": "again"})
    monkeypatch.setattr(agent_messaging, "_persist_continuation_report", lambda *_: (None, None))
    monkeypatch.setattr("app.core.turn_recorder.record_task_settle_frame", AsyncMock())
    monkeypatch.setattr("app.core.provider_agent_feed.record_continuation_report", AsyncMock())
    monkeypatch.setattr("app.core.worker_checkout.reclaim_untouched_worker_checkout", lambda sid, checkout=None: None)
    woken = AsyncMock()
    monkeypatch.setattr(turn_scheduler, "on_task_terminal", woken)

    await agent_messaging.finish_message_resume(
        CHAT, {"id": "again", "payload": {"agent_message_reply_to": "parent"}}, "completed")

    [frame] = [call.args[1] for call in woken.await_args_list]
    assert frame["status"] == "error" and "cannot be read" in frame["summary"] and "damaged" in frame["summary"]
    assert task_registry.get_task("parent", CHAT)["status"] == "error"


def test_a_started_chat_reports_a_failure_not_an_empty_success():
    status, report, _ = session_orchestration._turn_report(CHAT, "again", "completed", "again")
    assert status == "failed" and "cannot be read" in report and "damaged" in report


def test_task_get_says_that_the_report_cannot_be_read():
    from app.mcp.builtin_tools import _agent_report_fields

    assert "damaged" in _agent_report_fields(CHAT, {})["note"]


def test_the_agents_reply_does_not_hold_up_its_outbox(monkeypatch):
    monkeypatch.setattr(agent_chat.store, "get_inbound", lambda *_: {"turn_id": "turn-one"})
    monkeypatch.setattr("app.db.turns.get_turn", lambda _: {"id": "turn-one", "session_id": CHAT})
    assert agent_chat._reply_text({"connector_id": "c"}, "m") == agent_chat.UNREADABLE_REPLY


@pytest.mark.parametrize("at_head", [True, False])
def test_a_fork_is_refused(at_head):  # What it had made is removed: tests/api/test_sessions_fork_inheritance.py.
    from app.api import sessions_fork

    cases.add_chat("the-fork", "the-fork")
    page = "a" * 64
    entries = [{"message": {"content": [{"type": "tool_use", "id": "p", "name": "ShowPage"}]}},
               {"message": {"content": [{"type": "tool_result", "tool_use_id": "p",
                                         "content": f"/api/v1/artifacts/{page} page_id: {page}"}]}}]
    calls = []
    if not at_head:
        from app.core import show_page

        def carry(*args):
            calls.append(args)
            raise DamagedBlockError("events 1 to 9 are damaged")
        with pytest.MonkeyPatch.context() as patch, pytest.raises(DamagedBlockError):
            patch.setattr(show_page, "carry_page_references", carry)
            sessions_fork._copy_app_event_log(CHAT, "the-fork", at_head=False, kept_entries=lambda: entries,
                                              carry_artifacts=True)
        assert calls
    else:
        with pytest.raises(DamagedBlockError):
            sessions_fork._copy_app_event_log(CHAT, "the-fork", at_head=True, kept_entries=lambda: entries,
                                              carry_artifacts=True)


def test_an_engine_transcript_that_is_damaged_is_not_an_empty_one(monkeypatch):
    from app.core.provider import fluid_transcript

    def damaged(_):
        raise DamagedBlockError("events 1 to 9 are damaged")

    monkeypatch.setattr(fluid_transcript, "is_fluid_session", lambda _: True)
    monkeypatch.setattr(fluid_transcript, "fluid_transcript_entries", damaged)
    with pytest.raises(DamagedBlockError):
        rewind_db_sync._load_transcript_entries("ses_x", "/tmp")


# ─── Work on many chats ──────────────────────────────────────────────────────

def test_the_compacting_state_of_the_others(caplog):
    add_whole_chat()
    sql("DELETE FROM session_events WHERE session_id = %s", (CHAT,))
    for _ in range(2):
        assert streaming_status.compacting_session_ids([CHAT, OTHER]) == {OTHER}
    assert [r.levelname for r in caplog.records if CHAT in r.getMessage()] == ["ERROR"]  # Once, not at every poll.


def test_the_newest_steps_of_the_others():
    add_whole_chat()
    sql("DELETE FROM session_events WHERE session_id = %s", (CHAT,))
    steps = background_tasks.latest_worker_steps([CHAT, OTHER])
    assert list(steps) == [OTHER]


async def test_the_progress_of_the_other_workers():
    add_whole_chat()
    group = provider_agent_feed.WorkerFeedGroup.__new__(provider_agent_feed.WorkerFeedGroup)
    group.parent_session_id = "parent"

    class Feed:
        def __init__(self, sid):
            self.worker_session_id, self.cursor = sid, 0

    found = await group._read_batches([Feed(CHAT), Feed(OTHER)])
    assert [row["id"] for row in found[OTHER]] == ["other-0", "other-1", "other-2"] and CHAT not in found


def test_the_watch_on_the_others(caplog):
    from app.core import watch_sources

    add_whole_chat()
    session_events.append_events(OTHER, [{"type": "turn.completed", "turn_id": "t", "payload": {}}])
    sql("UPDATE sessions SET instance_id = 'here', title = 'Whole chat'")
    found, _ = watch_sources.session_poll({
        "id": "w", "worker_id": "here", "cursor": {}, "source": {"state": "finished"},
        "created_at": "2020-01-01T00:00:00+00:00"})
    assert [(event["session_id"], event["title"]) for _, event in found] == [(OTHER, "Whole chat")]
    assert f"Watching chats without chat {CHAT}" in caplog.text


def test_the_spend_of_the_others(caplog):
    live = [{"session_id": CHAT, "id": "turn-one", "run_id": "r", "source": "user", "payload": {}, "started_at": None}]
    with get_db() as conn:
        assert list(spending_limits._in_flight_items(conn.cursor(), {}, live)) == []
    assert f"Counting spend without chat {CHAT}" in caplog.text


async def test_the_views_of_the_others(monkeypatch):
    from app.core.transcript_views import manager as views

    done, waits = [], []

    class Actor:
        async def process(self, session_id):
            done.append(session_id)
            if session_id == CHAT:
                raise DamagedBlockError("events 1 to 9 are damaged")
            raise StopProducer

    class StopProducer(BaseException):
        pass

    async def nothing(*_, **__):
        return []

    async def sleep(seconds):
        waits.append(seconds)

    producer = views.ProjectionProducer(
        bridge=type("Bridge", (), {"request": nothing, "close": nothing})(), actor=Actor(), scan_seconds=1000,
        gateway=type("Gateway", (), {name: lambda *_: None for name in (
            "add_global_listener", "remove_global_listener")})())
    queue = [CHAT, OTHER]
    monkeypatch.setattr(views, "enabled", lambda: True)
    monkeypatch.setattr(views, "database", nothing)
    monkeypatch.setattr(views.asyncio, "sleep", sleep)
    monkeypatch.setattr(producer, "_next", lambda: queue.pop(0))
    monkeypatch.setattr(producer, "wake", lambda *_, **__: pytest.fail("not tried again at once"))
    with pytest.raises(StopProducer):
        await producer._run()
    assert done == [CHAT, OTHER] and views.RETRY_SECONDS not in waits


# ─── Removing it ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("remove", [sessions.delete_session, sessions.clear_session_conversation])
def test_a_damaged_chat_can_be_removed(remove, monkeypatch, caplog):
    # A chat whose spend a limit counts: removing it first reads its usage events.
    monkeypatch.setattr(spending_limits, "_role_for_removal", lambda _: ("job", None))
    monkeypatch.setattr(spending_limits, "_tracked", lambda *_: {CHAT: None})
    sql("INSERT INTO runs (id, session_id, runner_id, fence_token, state, lease_expires_at) "
        "VALUES ('r', %s, 'w', 1, 'released', '2026-01-01')", (CHAT,))
    assert remove(CHAT)
    assert f"Counting spend without chat {CHAT}" in caplog.text
    assert cases.counts() == (0, 0)


@pytest.mark.parametrize("remove, charged", [(sessions.delete_session, 0.8), (sessions.clear_session_conversation, 0.6)])
def test_a_damaged_chat_of_a_task_can_be_removed(remove, charged, caplog):
    """What the chat is known to have cost still goes to its task: here one call
    in a row, never booked, and one booked. The block's calls cannot be read."""
    sql("INSERT INTO session_events (id, session_id, seq, event_type, run_id, payload) "
        "VALUES ('cut', %s, 9999, 'turn.usage', 'cut-off', %s)",
        (CHAT, json.dumps({"usage": {"model_call_index": 0, "cost_usd": 0.6}})))
    sql("INSERT INTO usage_log (session_id, cost_usd, settlement_key) VALUES (%s, 0.2, %s)",
        (CHAT, json.dumps([CHAT, "turn-one", "run-booked", "2026-01-01"])))
    sql("INSERT INTO agent_tasks (id, agent_id, title, goal) VALUES ('task', 'agent', 'T', 'G')")
    with get_db() as conn:
        task_runs.insert_handoff(conn, session_id=CHAT, task_id="task", agent_id="agent", project_id="p",
                                 action_id=None, start_turn_id=None)
    assert remove(CHAT)
    assert cases.counts() == (0, 0)
    assert sql("SELECT handoff_cost_usd AS usd FROM agent_tasks")[0]["usd"] == pytest.approx(charged)
    assert f"Charging a task all it spent without chat {CHAT}" in caplog.text


@pytest.mark.parametrize("remove, booked", [(sessions.delete_session, 0.2), (sessions.clear_session_conversation, 0)])
def test_only_what_a_damaged_block_held_is_missing_from_the_charge(remove, booked):
    """Every other block still counts what was never booked, each call once."""
    held = [row for row in sql("SELECT first_seq, last_seq, data FROM session_event_blocks WHERE types LIKE %s "
                               "ORDER BY first_seq", ("%|turn.usage|%",))]
    whole, broken = held[:-1], held[-1]
    for block in whole:
        data = bytes(block["data"])
        sql("UPDATE session_event_blocks SET data = %s WHERE first_seq = %s",
            (data[:-1] + bytes([data[-1] ^ 1]), block["first_seq"]))
    with get_db() as conn:
        runs = {row["run_id"] for block in whole for row in store.read(
            conn.cursor(), CHAT, ("run_id",), after=block["first_seq"] - 1, through=block["last_seq"],
            types=("turn.usage",))}
        with pytest.raises(DamagedBlockError):
            store.read(conn.cursor(), CHAT, after=broken["first_seq"] - 1, types=("turn.usage",))
    assert len(runs) > 1
    paid, *unpaid = sorted(runs)
    sql("INSERT INTO usage_log (session_id, cost_usd, settlement_key) VALUES (%s, 0.2, %s)",
        (CHAT, json.dumps([CHAT, "turn", paid, "2026-01-01"])))
    # A call of a block that a row names again.
    sql("INSERT INTO session_events (id, session_id, seq, event_type, run_id, payload) "
        "VALUES ('again', %s, 9999, 'turn.usage', %s, %s)",
        (CHAT, unpaid[0], json.dumps({"usage": {"model_call_index": 1, "cost_usd": 0.25}})))
    sql("INSERT INTO agent_tasks (id, agent_id, title, goal) VALUES ('task', 'agent', 'T', 'G')")
    with get_db() as conn:
        task_runs.insert_handoff(conn, session_id=CHAT, task_id="task", agent_id="agent", project_id="p",
                                 action_id=None, start_turn_id=None)
    assert remove(CHAT)
    assert sql("SELECT handoff_cost_usd AS usd FROM agent_tasks")[0]["usd"] == pytest.approx(
        booked + 0.25 * len(unpaid))

"""The memory learner is handed only what a person wrote, read from the turn row."""

from types import SimpleNamespace

import pytest
from fluid.codemode.journal import journal_steers, words_of

from app.core import owner_words, session_runtime
from app.core.provider.harness_adapter import HarnessAdapter
from app.core.query_background import apply_turn_context
from app.db import turns as turns_db
from tests.core.test_steering_delivery_flows import _harness, _live_runtime, _native_loop, _pooled, _start_live


@pytest.mark.parametrize("source, person, words", [
    ("user", True, "use pnpm here"),
    ("queue", True, "use pnpm here"),
    ("worktree", True, "use pnpm here"),
    ("user", False, ""),            # an automatic writer, a voice model's request, a preview link
    ("agent_message", True, ""),    # another agent's message, whatever its payload says
    ("provider_agent", False, ""),  # a subagent's brief
    ("unpark", False, ""),          # a finished task
])
def test_only_a_row_a_person_entered_holds_the_owners_words(mock_db, source, person, words):
    row = turns_db.enqueue_turn("s-words", source, prompt="use pnpm here", person_entered=person)
    assert owner_words.owner_words(turns_db.get_turn(row["id"])) == words


def test_a_question_card_answer_is_its_answer_without_the_agents_question(mock_db, monkeypatch):
    monkeypatch.setattr(owner_words, "_answer", lambda session_id, request_id: f"{request_id}: staging")
    prompt = "The agent asked: Should I always deploy to production?\nAnswer: staging"
    row = {"session_id": "s-q", "source": "user", "prompt": prompt,
           "payload": {"person_entered": True, "question_request_id": "q-1"}}
    assert owner_words.owner_words(row) == "q-1: staging"
    row["payload"]["question_answer_human_input"] = False  # Away answered it
    assert owner_words.owner_words(row) == ""


def test_an_unreadable_row_has_no_owner_words(monkeypatch):
    monkeypatch.setattr(owner_words, "_answer", lambda *_: 1 / 0)
    assert owner_words.owner_words({"source": "user", "prompt": "x", "payload": {
        "person_entered": True, "question_request_id": "q-1"}}) == ""
    assert owner_words.owner_words(None) == ""


@pytest.mark.parametrize("words, journaled", [
    ("rename it", "rename it"), ("", ""), (None, ""),  # a host that says nothing vouches for nothing
])
async def test_the_turn_handed_to_the_engine_states_the_owners_words_once(monkeypatch, words, journaled):
    adapter = HarnessAdapter()
    await apply_turn_context(adapter, SimpleNamespace(aih_turn_user_words=words, aih_turn_source="user"))
    assert adapter._next_turn_user_words == journaled


async def test_a_message_sent_mid_task_reaches_the_journal_as_the_owners(mock_db):
    """Two rows steer into a running turn: the owner's own, and one an
    automatic writer queued under the same source."""
    sid = "s-mid-task"
    _live_runtime(sid, _start_live(sid))
    turns_db.enqueue_turn(sid, "user", prompt="no, the other file", person_entered=True)
    turns_db.enqueue_turn(sid, "user", prompt="written by the app")
    loop = _native_loop()
    with _pooled(_harness(loop)):
        assert await session_runtime.try_steer_pending(sid) == 2
    steers = list(loop._pending_steers)
    assert [words_of(op, op.text) for op in steers] == ["no, the other file", ""]

    lines = []
    recorder = SimpleNamespace(record_event=lambda *a, **k: lines.append((a, k)))
    journal_steers(recorder, steers, "m")
    assert lines == [(("user", "no, the other file", "m"), {"mid_turn": True})]

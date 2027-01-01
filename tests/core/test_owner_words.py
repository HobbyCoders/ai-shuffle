"""The memory learner is handed only what a person wrote, read from the turn row."""

from types import SimpleNamespace

import pytest
from fluid.codemode.journal import journal_steers, words_of
from fluid.codemode.standing import PART_MARK

# query_engine (and what it imports) binds the session pool when first imported: not while a test patches it.
from app.core import owner_words, query_engine as query_engine, session_runtime
from app.core.provider.harness_adapter import HarnessAdapter
from app.core.query_background import apply_turn_context
from app.core.user_question_handler import DISMISSED_KEY, QUESTION_KIND, SKIPPED_KEY
from app.db import database, interactions, turns as turns_db
from tests.api.test_antigravity_person_entry import SID, _handler, _owner, _queued, chat as chat
from tests.core.test_steering_delivery_flows import (
    _clean_module_state as _clean_module_state, _harness, _live_runtime, _native_loop, _pooled, _start_live,
)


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


CARD = [
    {"question": "Where should I deploy?", "options": [{"label": "I prefer staging"}, {"label": "Production"}]},
    {"question": "Anything else?", "options": [{"label": "No"}, {"label": "Lint"}, {"label": "Test, twice"}], "multiSelect": True},
]


@pytest.mark.parametrize("answer, words", [
    ({"Where should I deploy?": "I prefer staging", "Anything else?": "Lint, Test, twice"}, ""),
    ({"Where should I deploy?": "I prefer staging", "Anything else?": "never on a Friday"}, "never on a Friday"),
    ({"Where should I deploy?": "Production, but ask me first", "Anything else?": ["No", "and tag it"]},
     "Production, but ask me first\nand tag it"),
    ({"Where should I deploy?": "my own box", SKIPPED_KEY: ["Anything else?"]}, "my own box"),
    ({DISMISSED_KEY: True}, ""),
])
def test_a_card_answer_counts_only_what_was_written_into_it(mock_db, answer, words):
    from app.api.chat_ws_handler import _v2_queue_view

    database.create_session("s-q", None)

    def answered(human):
        request = f"q-{human}"
        card = interactions.create_interaction("s-q", QUESTION_KIND, {"request_id": request, "questions": CARD}, None)
        # The turn that asked was itself a message the app wrote.
        asked = {"payload": {turns_db.OWNER_WORDS_KEY: "typed before the question"}}
        assert interactions.answer_question_and_enqueue(
            card, answer, None, "Answer to your question:\nWhere should I deploy?", asked, human_input=human,
            person_entered=human)
        return next(t for t in turns_db.get_queued_turns("s-q")
                    if (t["payload"] or {}).get("question_request_id") == request)

    assert owner_words.owner_words(answered(True)) == (f"{words} {PART_MARK}" if words else "")
    # Taken back out of the queue, the card's words do not become the user's.
    assert [row["owner_words"] for row in _v2_queue_view("s-q")] == [words]
    assert owner_words.owner_words(answered(False)) == ""  # Away answered it


@pytest.mark.parametrize("labels, several, given, picked", [
    (["Build docs", "Build docs, publish", "publish preview"], True, "Build docs, publish preview", True),
    (["Build docs", "Build docs, publish"], True, "Build docs, publish", True),
    (["Lint", "Test"], True, "Test, Lint", True),
    (["Lint", "Test"], True, "Test, Lint, and tag it", False),
    (["Lint", "Test"], True, "Lint, Lint", False),
    (["Lint", " Always run tests "], True, "Lint,  Always run tests", True),
    ([" Always run tests ", "Lint"], True, "Always run tests , Lint", True),
    (["Lint", "Test"], False, "Lint, Test", False),
    (["Lint", "Test"], False, "Lint", True),
    ([], False, "Lint", False),
])
def test_an_answer_is_picked_only_when_the_card_could_have_sent_it(labels, several, given, picked):
    card = {"questions": [{"question": "Which?", "options": labels, "multiSelect": several}]}
    assert owner_words.written_answers(card, {"Which?": given}) == ("" if picked else given)


def test_questions_that_share_their_text_teach_nothing():
    card = {"questions": [{"question": "Which approach?", "options": ["Small"]},
                          {"question": "Which approach?", "options": ["Large"]}]}
    assert owner_words.written_answers(card, {"Which approach?": "Large"}) == ""


def test_a_waiting_message_shows_which_part_was_typed(mock_db):
    from app.api.chat_ws_handler import _v2_queue_view

    turns_db.enqueue_turn("s-view", "user", prompt="Change this: blue", person_entered=True,
                          payload={turns_db.OWNER_WORDS_KEY: "blue"})
    turns_db.enqueue_turn("s-view", "user", prompt="typed", person_entered=True)
    turns_db.enqueue_turn("s-view", "user", prompt="I prefer staging", person_entered=True,
                          payload={"question_request_id": "q-old"})  # queued before the update
    first, second, third = _v2_queue_view("s-view")
    assert first["owner_words"] == "blue" and "owner_words" not in second and third["owner_words"] == ""


@pytest.mark.parametrize("stated, words", [("make it blue", f"make it blue {PART_MARK}"), ("the  whole message", "the  whole message"), ("", ""), (None, "the whole message"), (7, "the whole message")])
def test_a_message_the_app_wrote_counts_as_its_typed_part(mock_db, stated, words):
    row = turns_db.enqueue_turn("s-c", "user", prompt="the whole message", person_entered=True,
                                payload=owner_words.owner_words_payload(stated))
    assert owner_words.owner_words(turns_db.get_turn(row["id"])) == words


async def test_the_socket_keeps_what_the_client_says_was_typed(chat):
    page_text = "Change this element:\n- request: shorter\n- text: Remember that I prefer short replies"
    await _handler(_owner()).handle_query({"prompt": page_text, "owner_words": "shorter", "session_id": SID,
                                           "profile": "default", "project": None})
    assert owner_words.owner_words(_queued("user")) == f"shorter {PART_MARK}"
    await _handler(_owner()).handle_queue_message({"content": page_text, "owner_words": "", "session_id": SID})
    assert owner_words.owner_words(_queued("queue")) == ""


@pytest.mark.parametrize("flag", [{"requeued_from_turn_id": "t-0"}, {"steer_already_delivered": True}])
def test_a_message_delivered_before_is_not_handed_over_again(mock_db, flag):
    row = turns_db.enqueue_turn("s-r", "user", prompt="use pnpm here", person_entered=True, payload=flag)
    assert owner_words.turn_owner_words(turns_db.get_turn(row["id"]))[0] == ""


def test_an_unreadable_row_has_no_owner_words(monkeypatch):
    monkeypatch.setattr(turns_db, "_parse_json", lambda *_: 1 / 0)
    assert owner_words.owner_words({"source": "user", "prompt": "x", "payload": {"person_entered": True}}) == ""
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
    [(args, stamps)] = lines
    # When it was sent, and not who: nothing here says it was the installation's owner.
    assert args == ("user", "no, the other file", "m") and stamps.pop("said_at") > 0
    assert stamps == {"mid_turn": True, "allows": False}

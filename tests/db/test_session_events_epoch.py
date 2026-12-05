"""Log epoch, tool.use lookup, and the short compaction idle window.

The epoch lets a resuming SSE client tell that the log it has a cursor into
was cleared or rewritten. It must change on every clear and must NOT change
for anything that keeps the same log (appends, delta compaction).
"""


import pytest

from app.db import database
from app.db import session_events as se


@pytest.fixture(autouse=True)
def _reset_rotation():
    se._compaction_cursor = ""
    yield
    se._compaction_cursor = ""


def _deltas(n, turn="t1"):
    return [
        {"type": "assistant.text_delta", "payload": {"text": f"x{i}"}, "turn_id": turn}
        for i in range(n)
    ]


def test_epoch_is_stable_across_appends(mock_db):
    database.create_session("s1", "default")
    se.append_events("s1", [{"type": "turn.started"}])
    epoch = se.get_log_epoch("s1")
    se.append_events("s1", _deltas(3))

    assert epoch != se.EMPTY_LOG_EPOCH
    assert se.get_log_epoch("s1") == epoch


def test_epoch_changes_when_the_session_is_cleared(mock_db):
    database.create_session("s1", "default")
    se.append_events("s1", [{"type": "turn.started"}])
    before = se.get_log_epoch("s1")

    database.clear_session_conversation("s1")
    assert se.get_log_epoch("s1") == se.EMPTY_LOG_EPOCH

    se.append_events("s1", [{"type": "turn.started"}])
    after = se.get_log_epoch("s1")
    assert after not in (before, se.EMPTY_LOG_EPOCH)


def test_compacting_a_leading_delta_run_keeps_the_epoch(mock_db):
    """Compaction moves the run's first id onto the survivor, so the epoch of a
    log that starts with a delta run survives it."""
    database.create_session("s1", "default")
    se.append_events("s1", _deltas(5))
    se.append_events("s1", [{"type": "turn.completed", "turn_id": "t1"}])
    epoch = se.get_log_epoch("s1")

    assert se.compact_session_deltas("s1", keep_tail_events=0) == (1, 4)
    assert se.get_log_epoch("s1") == epoch


def test_has_event_at(mock_db):
    database.create_session("s1", "default")
    se.append_events("s1", _deltas(3))
    se.append_events("s1", [{"type": "turn.completed", "turn_id": "t1"}])
    se.compact_session_deltas("s1", keep_tail_events=0)

    assert [se.has_event_at("s1", n) for n in (1, 2, 3, 4, 5)] == [
        False, False, True, True, False,
    ]


def test_get_tool_use_seqs(mock_db):
    database.create_session("s1", "default")
    se.append_events("s1", [
        {"type": "tool.input_delta", "payload": {"tool_use_id": "a", "partial_json": "{"},
         "turn_id": "t1"},
        {"type": "tool.use", "payload": {"tool_use_id": "a", "name": "Read", "input": {}},
         "turn_id": "t1"},
        {"type": "tool.use", "payload": {"tool_use_id": "b", "name": "Read", "input": {}},
         "turn_id": "t2"},
        {"type": "tool.use", "payload": {"name": "no-id"}, "turn_id": "t2"},
    ])

    assert se.get_tool_use_seqs("s1") == {("t1", "a"): 2, ("t2", "b"): 3}
    assert se.get_tool_use_seqs("s1", 2) == {("t2", "b"): 3}

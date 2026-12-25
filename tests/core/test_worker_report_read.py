"""A finished worker's log is read from where its report starts, not from event 0.

The bounded read must answer exactly what the whole log answers. The hard case
is a worker woken several times: its report spans turns, and a turn parked
before the request can start again in the middle of it.
"""

import random

from app.core import provider_agent as pa
from app.db import database, session_events

SID = "read-session"


def _seed(events):
    database.create_session(session_id=SID, profile_id="default")
    session_events.append_events(SID, [
        {"type": kind, "turn_id": turn, "payload": payload} for turn, kind, payload in events])


def _start(turn, source):
    return (turn, "turn.started", {"source": source})


def _text(turn, text):
    return (turn, "assistant.text_delta", {"text": text})


WOKEN = [
    _start("old", "user"), ("old", "message.user", {"content": "first job"}),
    _text("old", "Old answer."), ("old", "turn.completed", {}),
    _start("parked", "user"), ("parked", "message.user", {"content": "watch it"}),
    _text("parked", "Watching."), ("parked", "turn.parked", {}),
    _start("job", "agent_message"), ("job", "message.user", {"content": "review", "source": "agent_message"}),
    ("job", "assistant.thinking_delta", {"text": "hmm"}),
    ("job", "tool.result", {"content_preview": "x"}),
    _text("job", "The full report."), ("job", "turn.completed", {}),
    # A turn from before the request runs again between two of its wakes.
    _start("parked", "unpark"), ("parked", "turn.parked", {}),
    _start("wake", "unpark"), _text("wake", "One correction."), ("wake", "turn.completed", {}),
]


def _whole(turn_id, reported=()):
    return pa.closing_text(session_events.read_events(SID), turn_id, reported=reported)


def test_woken_workers_report_is_what_the_whole_log_gives(mock_db):
    _seed(WOKEN)
    blocks = pa.final_report_blocks(SID)
    assert blocks == ["The full report.", "One correction."] == _whole("wake")[0]
    read = pa._load_session_events(SID)
    # Before the request only the turn boundaries are read, and no thinking at all.
    first = next(ev["seq"] for ev in read if ev["turn_id"] == "job")
    assert {ev["event_type"] for ev in read if ev["seq"] < first} == {
        "turn.started", "turn.parked", "turn.completed"}
    assert "assistant.thinking_delta" not in {ev["event_type"] for ev in read}


def test_bounded_read_equals_the_whole_log_on_random_histories(mock_db, monkeypatch):
    rng = random.Random(7)
    log = []
    monkeypatch.setattr(session_events, "get_events", lambda sid, from_seq=0, limit=500, event_types=None: [
        ev for ev in log if ev["seq"] > from_seq and (not event_types or ev["event_type"] in event_types)][:limit])
    wakes = 0
    for _ in range(400):
        log.clear()
        turns = []
        for _ in range(rng.randint(1, 9)):
            again = turns and rng.random() < 0.25
            turn = rng.choice(turns) if again else f"t{len(turns)}"
            if not again:
                turns.append(turn)
            source = rng.choice(["user", "agent_message", "unpark", "unpark", "unpark"])
            wakes += source == "unpark"
            events = [_start(turn, source)]
            for _ in range(rng.randint(0, 6)):
                events.append(rng.choice([
                    _text(turn, f"text {rng.randint(0, 99)}. "),
                    (turn, "tool.result", {}), (turn, "tool.use", {}), (turn, "assistant.thinking_delta", {"text": "t"}),
                    (turn, "message.user", {"content": "steer", "source": source}),
                    (turn, "message.assistant", {"kind": "text", "content": "whole text"}),
                    (turn, "system.note", {"subtype": "attempt_discarded"}),
                    (turn, "system.note", {"subtype": "provider_retry",
                                           "data": {"cause": "connection_dropped", "app_stopped": True}}),
                ]))
            events.append((turn, *rng.choice([
                ("turn.completed", {}), ("turn.completed", {"is_error": True}),
                ("turn.parked", {}), ("turn.aborted", {"reason": "interrupt"})])))
            log.extend({"seq": len(log) + i, "turn_id": t, "event_type": k, "payload": p}
                       for i, (t, k, p) in enumerate(events, 1))
        reported = set(rng.sample(turns, rng.randint(0, len(turns))))
        for turn in (*turns, "unknown"):
            assert pa.closing_text(pa._load_session_events(SID, turn, reported=reported), turn, reported=reported) \
                == _whole(turn, reported)
        done = [ev["turn_id"] for ev in log if ev["event_type"] == "turn.completed"]
        if done:
            blocks, everything = _whole(done[-1])
            assert pa.final_report_blocks(SID) == (blocks or ([everything] if everything else []))
    assert wakes > 400

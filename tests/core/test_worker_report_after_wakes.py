"""A worker's report survives the wakes of its own background work.

A worker wrote its full report while a Monitor was still shutting down, was
woken when it ended and answered with one line. The parent got only that line.
"""

import pytest

from app.core import agent_messaging, provider_agent, remote_task, session_orchestration
from app.db import database, session_events, turns

REPORT = "# Findings\n\nThree bugs, all reproduced.\n\nVerdict: DO NOT MERGE"
ACK = "All test processes are stopped."
BOTH = f"{REPORT}\n\n{ACK}"


def _started(turn, source, continued=False):
    return [
        {"turn_id": turn, "event_type": "turn.started",
         "payload": {"source": source, **({"continued": True} if continued else {})}},
        {"turn_id": turn, "event_type": "message.user", "payload": {"source": source, "content": "input"}},
    ]


def _text(turn, text):
    return {"turn_id": turn, "event_type": "assistant.text_delta", "payload": {"text": text}}


def _tool(turn):
    return {"turn_id": turn, "event_type": "tool.result", "payload": {}}


def _end(turn, event_type="turn.completed", **payload):
    return {"turn_id": turn, "event_type": event_type, "payload": payload}


def _reported(turn="t1", source="user"):
    return [*_started(turn, source), _text(turn, "Starting."), _tool(turn), _text(turn, REPORT)]


def _wake(turn, *answer, resumed=True):
    return [*_started(turn, "unpark", continued=resumed), *answer]


def _final(monkeypatch, events):
    monkeypatch.setattr(provider_agent, "_load_session_events", lambda sid, *_, **__: events)
    return provider_agent.final_assistant_text("w1")


@pytest.mark.parametrize("wake_turn", ["t1", "t2"], ids=["resumes_the_parked_turn", "own_turn"])
def test_the_report_comes_first_and_the_answer_to_the_wake_follows(monkeypatch, wake_turn):
    resumed = wake_turn == "t1"
    events = [
        *_reported(), _end("t1", "turn.parked" if resumed else "turn.completed"),
        *_wake(wake_turn, _text(wake_turn, "Checking."), _tool(wake_turn), _text(wake_turn, ACK),
               resumed=resumed),
        _end(wake_turn),
    ]
    assert _final(monkeypatch, events) == BOTH


def test_several_wakes_keep_the_report_and_say_a_repeated_line_once(monkeypatch):
    events = [
        *_reported(), _end("t1", "turn.parked"),
        *_wake("t1", _text("t1", ACK)), _end("t1", "turn.parked"),
        *_wake("t1"), _end("t1", "turn.parked"),
        *_wake("t1", _text("t1", ACK)), _end("t1"),
    ]
    assert _final(monkeypatch, events) == BOTH


def test_a_result_that_comes_back_is_not_a_repeat(monkeypatch):
    events = [*_started("t1", "user"), _text("t1", "Tests failed."), _end("t1", "turn.parked"),
              *_wake("t1", _text("t1", "Tests passed.")), _end("t1", "turn.parked"),
              *_wake("t1", _text("t1", "Tests failed.")), _end("t1")]
    assert _final(monkeypatch, events) == "Tests failed.\n\nTests passed.\n\nTests failed."


def test_a_request_answered_only_before_a_tool_never_returns_the_older_report(monkeypatch):
    events = [
        *_reported(), _end("t1"),
        *_wake("t2", _text("t2", ACK), resumed=False), _end("t2", "turn.parked"),
        *_started("t2", "agent_message"), _text("t2", "Request B is done."), _tool("t2"), _end("t2"),
    ]
    assert _final(monkeypatch, events) == "Request B is done."


def test_a_late_message_nobody_answered_leaves_the_report_standing(monkeypatch):
    events = [*_reported(), _end("t1", "turn.parked"), *_wake("t1", _text("t1", ACK)),
              *_started("t1", "agent_message")[1:], _tool("t1"), _end("t1")]
    assert _final(monkeypatch, events) == BOTH
    assert session_orchestration._turn_report("w1", "t1", "completed", "t1")[1] == BOTH


def _crash(turn, source, *, open_tool=False):
    """What recovery records before a turn whose app process died runs again
    (``TurnRecorder.start``, ``cut_short``). The message is not recorded twice."""
    return [
        *([_tool(turn)] if open_tool else []),
        {"turn_id": turn, "event_type": "system.note", "payload": {
            "subtype": "provider_retry", "data": {"cause": "connection_dropped", "app_stopped": True}}},
        _started(turn, source)[0],
    ]


CUT = _text("t1", "# Findings\n\nThree b")
CRASHES = {
    "mid_report": ([*_started("t1", "user"), _text("t1", "Starting."), _tool("t1"), CUT,
                    *_crash("t1", "user"), _text("t1", "Starting."), _tool("t1"), _text("t1", REPORT)], REPORT),
    "twice": ([*_started("t1", "user"), CUT, *_crash("t1", "user"), CUT, *_crash("t1", "user"),
               _text("t1", REPORT)], REPORT),
    # The fallback is all text of the run that finished, and nothing of the dead one.
    "retry_without_closing_text": (
        [*_started("t1", "user"), _text("t1", "Looking."), _tool("t1"), _text("t1", "Running it."),
         *_crash("t1", "user", open_tool=True), _text("t1", "Looking again."), _tool("t1")], "Looking again."),
    "answering_a_wake": ([*_reported(), _end("t1"), _end("t1", "turn.parked"), *_wake("t1", _text("t1", "All te")),
                          *_crash("t1", "unpark"), _text("t1", ACK)], BOTH),
    "answering_a_wake_in_its_own_turn": (
        [*_reported("t0"), _end("t0"), *_wake("t1", _text("t1", "All te"), resumed=False),
         *_crash("t1", "unpark"), _text("t1", ACK)], BOTH),
    "answering_a_message": (
        [*_reported("t0"), _end("t0"), *_started("t1", "agent_message"), CUT,
         *_crash("t1", "agent_message"), _text("t1", "Rechecked. Verdict: MERGE")], "Rechecked. Verdict: MERGE"),
}


@pytest.mark.parametrize("crash", CRASHES)
def test_a_crash_takes_back_only_the_run_it_cut_short(monkeypatch, crash):
    events, report = CRASHES[crash]
    events = [*events, _end("t1")]
    assert _final(monkeypatch, events) == report
    assert agent_messaging._turn_report("w1", {"id": "t1"}, "completed", events)[1] == report
    if crash != "retry_without_closing_text":  # This reader has no fallback text.
        assert session_orchestration._turn_report("w1", "t1", "completed", "t1")[1] == report


@pytest.mark.parametrize(("blocks", "headline"), [
    ([REPORT, ACK], f"Findings (then: {ACK})"),
    (["Waiting for background checks.", "Checks failed: 3 of 40. Do not merge."],
     "Checks failed: 3 of 40. Do not merge."),
    (["Waiting for checks.", REPORT, "Correction: MERGE."], "Findings (then: Correction: MERGE.)"),
    (["Tests failed.", "Tests passed."], "Tests passed."),
    ([], None),
])
def test_the_headline_is_the_result_not_the_remark_around_it(blocks, headline):
    assert provider_agent.report_headline(blocks) == headline


def test_a_correction_after_the_wake_reaches_the_parent(monkeypatch):
    correction = "Correction: bug 3 was my setup. Verdict: MERGE"
    events = [*_reported(), _end("t1", "turn.parked"), *_wake("t1", _text("t1", correction)), _end("t1")]
    assert _final(monkeypatch, events) == f"{REPORT}\n\n{correction}"


@pytest.mark.parametrize("turn", ["t1", "t2"], ids=["resumes_the_parked_turn", "own_turn"])
def test_a_new_request_gets_only_its_own_answer(monkeypatch, turn):
    events = [
        *_reported(), _end("t1", "turn.parked"),
        *_wake("t1", _text("t1", ACK)), _end("t1", "turn.parked" if turn == "t1" else "turn.completed"),
        *_started(turn, "agent_message"), _text(turn, "Rechecked. Verdict: MERGE"),
        *_wake(turn, _text(turn, "Server stopped.")), _end(turn),
    ]
    assert _final(monkeypatch, events) == "Rechecked. Verdict: MERGE\n\nServer stopped."


def test_a_withdrawn_message_between_the_report_and_the_wake_changes_nothing(monkeypatch):
    unsent = {"turn_id": "t9", "event_type": "message.user", "payload": {"not_sent": True, "content": "x"}}
    events = [*_reported(), _end("t1", "turn.parked"), unsent, *_wake("t1", _text("t1", ACK)), _end("t1")]
    assert _final(monkeypatch, events) == BOTH


def test_a_continuation_reports_through_its_wake_and_still_reports_a_failure():
    """The message's turn ended, and its Monitor's wake ran as another turn."""
    events = [
        *_started("t0", "user"), _text("t0", "Round one."), _end("t0"),
        *_reported("t1", "agent_message"), _end("t1"),
        *_wake("t2", _text("t2", ACK), resumed=False),
    ]
    status, report, _ = agent_messaging._turn_report("w1", {"id": "t2"}, "completed", [*events, _end("t2")])
    assert (status, report) == ("completed", BOTH)
    status, report, _ = agent_messaging._turn_report(
        "w1", {"id": "t2"}, "completed", [*events, _end("t2", is_error=True, errors="overloaded")])
    assert (status, report) == ("error", "overloaded")


def test_a_remote_child_reports_all_of_it_and_a_started_chat_never_repeats_itself(mock_db, monkeypatch):
    """The remote child reports once, after its last turn. A chat started with
    StartSession may report between them, so what was sent is left out."""
    database.create_session(session_id="child", profile_id="default")
    first = turns.enqueue_turn("child", "provider_agent", prompt="work", profile_id="default")
    wake = turns.enqueue_turn("child", "unpark", prompt="exit 0", profile_id="default",
                              parent_turn_id=first["id"])
    for event in [
        *_reported(first["id"]), _end(first["id"]),
        *_wake(wake["id"], _text(wake["id"], ACK), resumed=False), _end(wake["id"]),
    ]:
        session_events.append_events("child", [
            {"type": event["event_type"], "turn_id": event["turn_id"], "payload": event["payload"]}])
    monkeypatch.setattr(remote_task, "_settled_outcome", lambda sid: {**wake, "_outcome": "completed"})
    monkeypatch.setattr("app.db.remote_tasks.latest_resume_turn", lambda sid: first["id"])
    body = remote_task.build_child_report("child")
    assert (body["report"], body["headline"]) == (BOTH, f"Findings (then: {ACK})")
    _, report, _ = session_orchestration._turn_report("child", wake["id"], "completed", first["id"],
                                                      reported={first["id"]})
    assert report == ACK


def test_the_owners_record_keeps_a_report_whose_wake_had_another_queued_behind_it(mock_db, monkeypatch):
    from app.core import working_record
    from app.db import working_record as store

    monkeypatch.setattr(session_orchestration, "is_owner_session", lambda row, **_: True)
    database.create_session(session_id="chat", profile_id="default")
    rows = [turns.enqueue_turn("chat", source, prompt="x", profile_id="default")
            for source in ("user", "unpark", "unpark", "unpark")]
    first, unrecorded, wake, later = (row["id"] for row in rows)
    for event in [*_reported(first), _end(first, "turn.parked"),
                  *_wake(unrecorded, _text(unrecorded, ACK), resumed=False), _end(unrecorded),
                  *_wake(wake, _text(wake, "Logs archived."), resumed=False), _end(wake),
                  *_wake(later, _text(later, "Disk cleaned."), resumed=False), _end(later)]:
        session_events.append_events("chat", [
            {"type": event["event_type"], "turn_id": event["turn_id"], "payload": event["payload"]}])
    for turn in (wake, later):
        working_record.record_completion("chat", {"id": turn}, "completed")
    summaries = {item["source_turn_id"]: item["content"] for item in store.items() if item["kind"] == "report"}
    assert f"{BOTH}\n\nLogs archived." in summaries[wake]
    assert "Disk cleaned." in summaries[later] and "Findings" not in summaries[later]


def test_the_wake_names_the_saved_report_when_the_headline_is_not_all_of_it(tmp_path):
    from app.core.turn_scheduler import _build_task_notification_prompt

    frame = {"task_id": "w1", "status": "completed", "summary": "Findings",
             "report_path": "/reports/w1.md", "report_chars": 4812}
    assert ("<report>Full report (4812 characters): /reports/w1.md</report>"
            in _build_task_notification_prompt([frame]))
    saved = tmp_path / "w1.md"
    whole = {**frame, "summary": "All good.", "report_path": str(saved), "report_chars": len("All good.")}
    assert "<report>" in _build_task_notification_prompt([whole])  # unreadable: never assume
    saved.write_text("All good.", encoding="utf-8")
    assert "<report>" not in _build_task_notification_prompt([whole])


def test_a_headline_as_long_as_the_report_still_names_the_file(tmp_path):
    from app.core.turn_scheduler import _build_task_notification_prompt

    blocks = ["Verdict:\nFAILED", "Stopped."]
    report, headline = "\n\n".join(blocks), provider_agent.report_headline(blocks)
    assert len(headline) == len(report) and "FAILED" not in headline
    saved = tmp_path / "w1.md"
    saved.write_text(report, encoding="utf-8")
    prompt = _build_task_notification_prompt([{
        "task_id": "w1", "status": "completed", "summary": headline,
        "report_path": str(saved), "report_chars": len(report)}])
    assert f"<report>Full report ({len(report)} characters): {saved}</report>" in prompt

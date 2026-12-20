"""Exercise the recorder-to-voice path, not invented provider event shapes."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.core import voice_progress, voice_stream, turn_recorder


def event(kind, payload=None, turn="t"):
    return {"event_type": kind, "turn_id": turn, "payload": payload or {}}


def recorded(frame, turn="t"):
    rows = turn_recorder._translate_shared(frame, "s", turn_id=turn)
    return [{"event_type": row["type"], "turn_id": row.get("turn_id"), "payload": row["payload"]} for row in rows]


@pytest.mark.asyncio
async def test_real_recorder_task_frames_update_voice_and_dedupe(monkeypatch):
    send = AsyncMock()
    progress = voice_progress.VoiceProgress("s", send)
    for e in recorded({"type": "subagent_start", "agent_id": "child", "description": "Fix voice flicker"}):
        progress.consume(e)
    await progress.flush(force=True)
    assert progress.active_count == 1
    assert "Fix voice flicker, is running" in send.call_args.args[0]["content"]
    for e in recorded({"type": "subagent_done", "agent_id": "child", "result": "The fix is in review."}):
        progress.consume(e)
    await progress.flush(force=True)
    assert progress.active_count == 0
    assert "completed" in send.call_args.args[0]["content"]
    progress.consume(event("task.updated", {"task_id": "child", "state": "completed"}))
    progress.consume(event("task.updated", {"task_id": "child", "state": "notified"}))
    await progress.flush(force=True)
    assert send.await_count == 2


@pytest.mark.asyncio
async def test_public_progress_and_later_wake_results_are_spoken_not_tools():
    send = AsyncMock()
    p = voice_progress.VoiceProgress("s", send)
    await p.submitted("t", "d")
    for frame in [
        {"type": "chunk", "content": "I found the setting and am checking the change."},
        {"type": "tool_use", "id": "tool", "name": "Bash", "input": {"command": "private command"}},
        {"type": "tool_result", "tool_use_id": "tool", "output": "private output"},
    ]:
        for e in recorded(frame):
            p.consume(e)
    await p.flush(force=True)
    assert "I found the setting" in send.call_args.args[0]["content"]
    p.consume(event("turn.parked"))
    await p.flush(force=True)
    # The park answers the handoff; the wake is a new queued turn of its own.
    assert send.call_args.args[0]["delegation_id"] == "d" and p.delegations == {}
    p.consume(event("turn.started", turn="wake"))
    p.consume(event("assistant.text_delta", {"text": "The checks passed."}, turn="wake"))
    p.consume(event("turn.completed", turn="wake"))
    await p.flush(force=True)
    # A result after the wake must not disappear with the old waiter.
    final = send.call_args.args[0]
    assert final["type"] == "session.commentary.append" and final["delegation_id"] is None
    assert "The checks passed" in final["content"]
    assert "private" not in json.dumps(send.call_args_list, default=str)


@pytest.mark.asyncio
async def test_speech_cannot_feed_itself_and_reasoning_is_never_forwarded():
    send = AsyncMock()
    p = voice_progress.VoiceProgress("s", send)
    for e in [event("assistant.text_delta", {"text": "spoken"}, "voice-1"),
              event("turn.completed", turn="voice-1"),
              event("assistant.thinking_delta", {"text": "private reasoning"}),
              event("subagent.progress", {"kind": "tool_result", "payload": {"output": "secret"}})]:
        p.consume(e)
    await p.flush(force=True)
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_approvals_are_announced_not_granted_and_aborts_are_not_success():
    send = AsyncMock()
    p = voice_progress.VoiceProgress("s", send)
    p.consume(event("interaction.requested", {"kind": "permission", "interaction_id": "i", "request": {"command": "secret"}}))
    await p.flush(force=True)
    assert "approval" in send.call_args.args[0]["content"]
    assert "secret" not in send.call_args.args[0]["content"]
    p.consume(event("turn.aborted"))
    await p.flush(force=True)
    assert "Do not report success" in send.call_args.args[0]["content"]


@pytest.mark.asyncio
async def test_recorded_spoken_overlap_keeps_speaker_order(monkeypatch):
    capture = AsyncMock()
    monkeypatch.setattr(turn_recorder, "record_voice_exchange", capture)
    call = voice_stream.VoiceStream(AsyncMock(), {"id": "s"}, {"model": "gpt-live-1", "voice": "marin"}, "", 5)
    await call.caption("assistant", "I am checking ")
    await call.caption("assistant", "the profiles.")
    await call.caption("user", "Actually, use Sonarr first.")
    await call.caption("assistant", "Okay.")
    await call.flush()
    # The barge-in is stored after the speech it interrupted; the caller's
    # words and the reply to them form one exchange, caller first.
    assert [(a.args[1], a.args[2]) for a in capture.call_args_list] == [
        (None, "I am checking the profiles."), ("Actually, use Sonarr first.", "Okay.")]


@pytest.mark.asyncio
async def test_concurrent_flush_cannot_overtake_earlier_speech(monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    order = []
    async def record(sid, user, assistant, **kw):
        if user == "first":
            entered.set()
            await release.wait()
        order.append(user)
    monkeypatch.setattr(turn_recorder, "record_voice_exchange", record)
    call = voice_stream.VoiceStream(AsyncMock(), {"id": "s"}, {"model": "gpt-live-1", "voice": "marin"}, "", 5)
    call.pending["user"] = "first"
    first = asyncio.create_task(call.flush())
    await entered.wait()
    call.pending["user"] = "second"
    second = asyncio.create_task(call.flush())
    release.set()
    await asyncio.gather(first, second)
    assert order == ["first", "second"]


@pytest.mark.asyncio
async def test_live_submit_returns_without_waiting_for_background_work(monkeypatch):
    from app.core import turn_manager
    monkeypatch.setattr(voice_stream.database, "get_session", lambda _: {"model": "haiku", "profile_id": "p"})
    submit = AsyncMock(return_value="turn")
    wait = AsyncMock()
    monkeypatch.setattr(turn_manager, "submit_async", submit)
    monkeypatch.setattr(turn_manager, "wait_settled", wait)
    notify = AsyncMock()
    assert await voice_stream.delegate_to_selected_model("s", "request", on_submitted=notify) == ""
    notify.assert_awaited_once_with("turn")
    wait.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_steered_handoff_is_settled_quietly_not_left_running(monkeypatch):
    """#1990: a handoff steered into the running turn is retired by its delivery
    receipt and never starts as a turn, so no turn event ever ends it. It must
    not stay "active" for the rest of the call, and its handoff hears back."""
    rows = {"steered": {"state": "completed", "stop_reason": "steered"},
            "waiting": {"state": "queued"}, "started": {"state": "live"}}
    reads = []
    def get_turn(turn_id):
        reads.append(turn_id)
        return rows[turn_id]
    monkeypatch.setattr(voice_progress.turns, "get_turn", get_turn)
    send = AsyncMock()
    p = voice_progress.VoiceProgress("s", send)
    for turn_id, did in (("steered", "d2"), ("waiting", "d3"), ("started", "d4"), ("ran", "d5")):
        await p.submitted(turn_id, did)
    p.consume(event("turn.started", turn="ran"))
    send.reset_mock()
    await p.check_unstarted(now=100.0)
    assert sorted(reads) == ["started", "steered", "waiting"]
    assert p.unstarted == {"waiting"}
    assert p.active_turns == {"waiting", "started", "ran"}
    assert "steered" not in p.delegations
    p.pending.pop("chat", None)
    await p.flush(force=True)
    sent = send.call_args.args[0]
    assert sent["type"] == "session.thinking.append" and sent["delegation_id"] == "d2"
    assert "already running" in sent["content"]
    # Bounded: no second read inside the interval.
    await p.check_unstarted(now=101.0)
    assert len(reads) == 3


@pytest.mark.asyncio
async def test_peer_receipt_reaches_voice_without_a_user_queue_or_interrupt():
    from types import SimpleNamespace
    from app.core.session_runtime import SessionRuntime
    runtime = SimpleNamespace(session_id="s")
    runtime._peer_note_data = lambda sender, content: SessionRuntime._peer_note_data(runtime, sender, content)
    send = AsyncMock()
    progress = voice_progress.VoiceProgress("s", send)
    async def record(frame):
        for e in recorded(frame):
            progress.consume(e)
    recorder = SimpleNamespace(on_event=record)
    await SessionRuntime._on_steer_delivered(runtime, recorder, {"steers": [
        {"id": None, "from": "child", "text": "The fix passes its tests; browser verification is next."},
    ]})
    await progress.flush(force=True)
    assert "browser verification is next" in send.call_args.args[0]["content"]
    assert "A background agent reports" in send.call_args.args[0]["content"]


@pytest.mark.asyncio
async def test_subscription_resumes_active_tasks_and_cleans_up(monkeypatch):
    from types import SimpleNamespace
    from app.core import event_gateway
    queue = asyncio.Queue()
    gateway = SimpleNamespace(subscribe=lambda sid: queue, unsubscribe=lambda sid, q: detached.append((sid, q)))
    detached = []
    monkeypatch.setattr(event_gateway, "get_gateway", lambda: gateway)
    monkeypatch.setattr(voice_progress.session_events, "get_max_seq", lambda sid: 10)
    monkeypatch.setattr(voice_progress.background_tasks, "list_session_nonterminal_background_tasks", lambda sid: [{"task_id": "child", "title": "Check profiles", "status": "running"}])
    monkeypatch.setattr(voice_progress.turns, "get_live_turn", lambda sid: None)
    batches = [[dict(event("task.updated", {"task_id": "child", "state": "completed", "summary": "Verified."}), seq=11)]]
    monkeypatch.setattr(voice_progress.session_events, "get_events", lambda *a, **k: batches.pop(0) if batches else [])
    delivered = asyncio.Event()
    async def send(e):
        if "completed" in e["content"]:
            delivered.set()
    p = voice_progress.VoiceProgress("s", send)
    await p.open()
    assert p.active_count == 1
    runner = asyncio.create_task(p.run())
    queue.put_nowait({"seq": 11})
    await asyncio.wait_for(delivered.wait(), 2)
    assert p.seq == 11 and p.active_count == 0
    runner.cancel()
    await asyncio.gather(runner, return_exceptions=True)
    assert detached == [("s", queue)]


@pytest.mark.asyncio
async def test_a_call_placed_mid_reply_tells_the_whole_reply(monkeypatch):
    """Found by the voice-call journey (busy): a call started while the chat
    streamed said only the words after the call began, from mid-sentence."""
    from types import SimpleNamespace
    from app.core import event_gateway
    monkeypatch.setattr(event_gateway, "get_gateway", lambda: SimpleNamespace(subscribe=lambda sid: asyncio.Queue(),
                                                                             unsubscribe=lambda sid, q: None))
    monkeypatch.setattr(voice_progress.background_tasks, "list_session_nonterminal_background_tasks", lambda sid: [])
    monkeypatch.setattr(voice_progress.turns, "get_live_turn", lambda sid: {"id": "t"})
    monkeypatch.setattr(voice_progress.session_events, "get_max_seq", lambda sid: 15)
    monkeypatch.setattr(voice_progress.session_events, "get_user_seq_for_turn", lambda sid, tid: 11)
    log = [
        dict(event("assistant.text_delta", {"text": "Old turn."}, turn="old"), seq=9),
        dict(event("message.user", {"content": "go"}), seq=11),
        dict(event("assistant.text_delta", {"text": "Let me look."}), seq=12),
        dict(event("tool.use", {"name": "Read"}), seq=13),
        dict(event("assistant.text_delta", {"text": "This reply streams slowly, "}), seq=14),
        dict(event("assistant.text_delta", {"text": "a few tokens per "}, turn="other"), seq=15),
        dict(event("assistant.text_delta", {"text": "second. Done."}), seq=16),  # after the call opened
    ]
    reads = []

    def get_events(sid, from_seq=0, limit=500):
        reads.append(from_seq)
        return [e for e in log if e["seq"] > from_seq][:limit]

    monkeypatch.setattr(voice_progress.session_events, "get_events", get_events)
    p = voice_progress.VoiceProgress("s", AsyncMock())
    await p.open()
    assert reads == [10]  # from the turn's start, not the whole log
    assert p.text == {"t": "This reply streams slowly, "}
    p.consume(log[-1])
    p.consume(dict(event("turn.completed"), seq=17))
    assert p.pending["turn:t"][0] == voice_progress.RESULT_NOTE + "This reply streams slowly, second. Done."


@pytest.mark.asyncio
async def test_handoffs_capture_only_new_speech(monkeypatch):
    from app.core import turn_recorder
    monkeypatch.setattr(turn_recorder, "record_voice_exchange", AsyncMock())
    contexts = []
    async def delegate(sid, transcript, **kwargs):
        contexts.append(transcript)
        return "Done."
    monkeypatch.setattr(voice_stream, "delegate_to_selected_model", delegate)
    call = voice_stream.VoiceStream(AsyncMock(), {"id": "s"}, {"model": "gpt-live-1", "voice": "marin"}, "", 5)
    call.send = AsyncMock()
    await call.caption("user", "First task.")
    entries = [e for e in call.transcript if e.get("seq", 0) > call.delegated_seq]
    call.delegated_seq = call.transcript_seq
    await call.run_delegation("d1", entries)
    await call.caption("assistant", "On it.")
    await call.caption("user", "Now the second task.")
    entries = [e for e in call.transcript if e.get("seq", 0) > call.delegated_seq]
    await call.run_delegation("d2", entries)
    assert "First task." in contexts[0]
    assert "First task." not in contexts[1]
    assert "Now the second task." in contexts[1]


@pytest.mark.asyncio
async def test_routine_progress_is_quiet_context_and_outcomes_are_spoken():
    """GPT Live says commentary aloud; thinking is context it uses when asked."""
    send = AsyncMock()
    p = voice_progress.VoiceProgress("s", send)
    await p.submitted("t", "d")
    received = send.call_args.args[0]
    assert received["type"] == "session.thinking.append"
    for e in recorded({"type": "chunk", "content": "I'll look at the rail icons first."}):
        p.consume(e)
    for e in recorded({"type": "tool_use", "id": "tool", "name": "Read", "input": {}}):
        p.consume(e)
    await p.flush(force=True)
    assert send.call_args.args[0]["type"] == "session.thinking.append"
    assert "rail icons" in send.call_args.args[0]["content"]
    p.consume(event("turn.parked"))
    await p.flush(force=True)
    parked = send.call_args.args[0]
    assert parked["type"] == "session.thinking.append" and parked["delegation_id"] == "d"
    # No canned presence line for the voice to repeat to the caller.
    assert "listening" not in parked["content"] and "still" not in parked["content"]
    p.consume(event("subagent.started", {"task_id": "child", "description": "Resize icons"}))
    await p.flush(force=True)
    assert send.call_args.args[0]["type"] == "session.thinking.append"
    p.consume(event("subagent.completed", {"task_id": "child", "status": "completed", "result_preview": "Icons resized."}))
    await p.flush(force=True)
    # Parked on that task: the wake's reply tells what it found, not its raw report (#768).
    finished = send.call_args.args[0]
    assert finished["type"] == "session.thinking.append" and "Icons resized." not in finished["content"]
    assert "do not guess what it found" in finished["content"]
    p.consume(event("turn.started", turn="wake"))
    p.consume(event("assistant.text_delta", {"text": "The icons now match."}, turn="wake"))
    p.consume(event("turn.completed", turn="wake"))
    await p.flush(force=True)
    assert send.call_args.args[0] == {"type": "session.commentary.append", "delegation_id": None,
                                      "content": voice_progress.SPOKEN_NOTE_PREFIX + voice_progress.RESULT_NOTE
                                      + "The icons now match."}


# ---------------------------------------------------------------------------
# A reply written before the chat parks is a milestone the caller hears
# (owner's call, 2026-10-26: the report before a reviewer wait was never spoken)
# ---------------------------------------------------------------------------

def _spoken(send):
    return [c.args[0] for c in send.await_args_list if c.args[0]["type"] == "session.commentary.append"]


@pytest.mark.asyncio
async def test_a_reply_before_parking_is_spoken_once_as_a_milestone():
    send = AsyncMock()
    # One item per note, as the Realtime sideband takes it.
    p = voice_progress.VoiceProgress("s", send, append_bytes=None)
    await p.submitted("t", "d")
    p.consume(event("turn.started"))
    p.consume(event("assistant.text_delta", {"text": "The fix is written. I'm waiting on the review before I push it."}))
    p.consume(event("turn.parked"))
    await p.flush(force=True)
    (milestone,) = _spoken(send)
    assert voice_progress.MILESTONE_NOTE in milestone["content"]
    assert milestone["content"].endswith("The fix is written. I'm waiting on the review before I push it.")
    # The milestone answers the handoff: the wake runs as a new turn, so a
    # binding kept for it would never be used.
    assert milestone["delegation_id"] == "d" and p.delegations == {}
    assert p.last_result.startswith("The fix is written.")
    await p.flush(force=True)
    assert len(_spoken(send)) == 1


@pytest.mark.asyncio
async def test_a_park_with_no_reply_stays_a_quiet_note():
    send = AsyncMock()
    p = voice_progress.VoiceProgress("s", send)
    p.consume(event("turn.started"))
    p.consume(event("assistant.text_delta", {"text": "I'll start the reviewer."}))
    p.consume(event("tool.use", {"name": "Task"}))
    p.consume(event("tool.result"))
    p.consume(event("turn.parked"))
    await p.flush(force=True)
    assert _spoken(send) == []
    assert send.call_args.args[0]["content"].endswith(voice_progress.PARKED_NOTE)


@pytest.mark.asyncio
async def test_a_session_scoped_park_speaks_the_live_turns_reply():
    send = AsyncMock()
    # One item per note, as the Realtime sideband takes it.
    p = voice_progress.VoiceProgress("s", send, append_bytes=None)
    p.consume(event("turn.started"))
    p.consume(event("assistant.text_delta", {"text": "Tests are running in CI now."}))
    p.consume(event("turn.parked", turn=""))
    await p.flush(force=True)
    (milestone,) = _spoken(send)
    assert milestone["content"].endswith("Tests are running in CI now.")
    assert p.text == {} and p.active_turns == set()


@pytest.mark.asyncio
async def test_a_grok_handoff_gets_its_output_across_a_park():
    """Grok's handoff is a function call that needs an output. The wake is a
    new turn, so the output has to go with the park."""
    from app.core.voice_grok import GrokVoiceStream
    from app.core.voice_models import GROK_MODEL
    call = GrokVoiceStream(AsyncMock(), {"id": "s"}, {"model": GROK_MODEL, "voice": "ara"}, "secret", 5)
    call.upstream = AsyncMock()
    call.pending_tools = {"tool-1"}
    p = voice_progress.VoiceProgress("s", call.send)
    await p.submitted("t", "tool-1")
    p.consume(event("turn.started"))
    p.consume(event("assistant.text_delta", {"text": "The fix is written; I'm waiting on the review."}))
    p.consume(event("turn.parked"))
    await p.flush(force=True)
    items = [json.loads(c.args[0]).get("item") or {} for c in call.upstream.send.await_args_list]
    (output,) = [i for i in items if i.get("type") == "function_call_output"]
    assert output["call_id"] == "tool-1"
    # A long milestone goes in appends; the first one completes the call.
    assert "waiting on the review" in json.dumps(items[items.index(output):])
    assert call.pending_tools == set()


@pytest.mark.asyncio
async def test_a_turn_that_ends_with_nothing_to_say_is_not_announced():
    send = AsyncMock()
    p = voice_progress.VoiceProgress("s", send)
    p.consume(event("turn.started"))
    p.consume(event("turn.completed"))
    await p.flush(force=True)
    assert send.call_args.args[0]["type"] == "session.thinking.append"
    p.consume(event("turn.aborted", turn="t2"))
    await p.flush(force=True)
    assert send.call_args.args[0]["type"] == "session.commentary.append"


@pytest.mark.asyncio
async def test_realtime_bridge_only_asks_for_speech_on_outcomes():
    from app.core.voice_bridge import VoiceBridge
    bridge = SimpleNamespace(_send_item=AsyncMock())
    await VoiceBridge._progress_note(bridge, {"type": "session.thinking.append", "content": "Chat progress: reading files."})
    await VoiceBridge._progress_note(bridge, {"type": "session.commentary.append", "content": "Chat result: done."})
    assert [(c.args[0], c.kwargs["respond"]) for c in bridge._send_item.await_args_list] == [
        ("[work update] Chat progress: reading files.", False), ("[work update] Chat result: done.", True)]


# ---------------------------------------------------------------------------
# The whole chat reply is spoken, as plain sentences (owner, 2026-10-10)
# ---------------------------------------------------------------------------


def test_speech_text_speaks_link_labels_and_drops_code_tables_and_long_urls():
    reply = ("See [the pull request](https://github.com/HobbyCoders/ai-shuffle/pull/2200) "
             "and https://github.com/HobbyCoders/ai-shuffle/actions/runs/123456789 for the run.\n\n"
             "```python\nprint('secret code')\n```\n\n"
             "| a | b |\n|---|---|\n| 1 | 2 |\n\n"
             "Run `make test` next; `my_snake_case` stays.")
    spoken = voice_progress.speech_text(reply)
    assert "the pull request" in spoken and "github.com" not in spoken
    assert "the link in the chat" in spoken
    assert "print" not in spoken and "| a |" not in spoken
    assert "make test" in spoken and "my_snake_case" in spoken
    assert spoken.endswith(voice_progress.CHAT_DETAILS_NOTE)


def test_speech_text_bounds_a_long_reply_and_keeps_its_closing_question():
    reply = "\n\n".join(f"Step {i} is finished and checked." for i in range(200)) + "\n\nShall I merge it?"
    spoken = voice_progress.speech_text(reply)
    assert len(spoken.encode()) <= voice_progress.SPEECH_MAX_BYTES
    assert spoken.startswith("Step 0 is finished")
    assert spoken.endswith(voice_progress.CHAT_REST_NOTE + " Shall I merge it?")


def test_excerpt_speaks_a_link_label_and_stops_before_code():
    assert voice_progress.excerpt("Opened [PR 12](https://example.com/very/long/path/to/pr/12).\n```\nx\n```") \
        == "Opened PR 12."


@pytest.mark.parametrize("size", [5, 40, 400])
def test_split_bytes_is_lossless_and_bounded(size):
    text = "First sentence here. " * 30 + "界" * 50 + " end"
    pieces = voice_progress.split_bytes(text, size)
    assert "".join(pieces) == text
    assert all(len(p.encode()) <= size for p in pieces)
    assert voice_progress.split_bytes("ab", 1) == ["a", "b"]


@pytest.mark.asyncio
async def test_blocking_elicitation_keeps_question_and_options_without_soliciting_speech():
    from app.core.user_question_handler import questions_from_tool_input

    questions = questions_from_tool_input({"question": "Which branch?", "schema": {
        "question": "Which branch?", "options": [{"label": "main"}, {"label": "dev"}],
    }})
    send = AsyncMock()
    p = voice_progress.VoiceProgress("s", send)
    p.consume(event("interaction.requested", {"kind": "question", "interaction_id": "q",
                                               "request": {"questions": questions}}))
    await p.flush(force=True)
    (sent,) = _spoken(send)
    assert "Which branch? Options: main; dev." in sent["content"]
    assert "in chat" in sent["content"]
    assert voice_progress.note_kind(sent["content"]) == "question"


@pytest.mark.asyncio
async def test_screen_only_elicitation_is_not_read_as_a_voice_question():
    send = AsyncMock()
    p = voice_progress.VoiceProgress("s", send)
    p.consume(event("interaction.requested", {"kind": "question", "interaction_id": "q", "request": {
        "questions": [{"question": "Private prompt", "properties": {"password": {"type": "string"}}}]}}))
    await p.flush(force=True)
    (sent,) = _spoken(send)
    assert "Private" not in sent["content"]
    assert voice_progress.note_kind(sent["content"]) == "question"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["AskUser", "AskUserQuestion"])
async def test_question_preamble_cannot_compete_with_the_spoken_reply(tool):
    send = AsyncMock()
    p = voice_progress.VoiceProgress("s", send)
    p.consume(event("turn.started"))
    for frame in [
        {"type": "chunk", "content": "Should I keep going?"},
        {"type": "tool_use", "id": "q", "name": tool},
        {"type": "tool_result", "tool_use_id": "q", "output": "Question not posted."},
    ]:
        for row in recorded(frame):
            p.consume(row)
    assert not p.progress_line and not p.latest_progress
    for row in recorded({"type": "chunk", "content": "Should I keep going?"}):
        p.consume(row)
    p.consume(event("turn.completed"))
    await p.flush(force=True)
    await p.flush(force=True)
    (sent,) = _spoken(send)
    assert sent["content"].count("Should I keep going?") == 1


def _long_reply():
    return " ".join(f"Paragraph {i} explains one part of the change in a full sentence." for i in range(20))


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["turn.completed", "turn.parked"])
async def test_short_live_reply_and_closing_question_share_one_append(end):
    send = AsyncMock()
    progress = voice_progress.VoiceProgress("s", send)
    reply = "The repair passed the checks, but the update isn’t installed yet. Should I install it on the second device too?"
    for row in recorded({"type": "chunk", "content": reply}):
        progress.consume(row)
    progress.consume(event(end))
    await progress.flush(force=True)
    (note,) = _spoken(send)
    assert note["content"].startswith(voice_progress.SPOKEN_NOTE_PREFIX)
    assert note["content"].endswith(reply)
    assert len(note["content"].encode()) <= voice_progress.MAX_NOTE_BYTES


@pytest.mark.asyncio
async def test_a_long_result_reaches_gpt_live_in_appends_it_accepts():
    send = AsyncMock()
    p = voice_progress.VoiceProgress("s", send)
    p.consume(event("assistant.text_delta", {"text": _long_reply()}))
    p.consume(event("turn.completed"))
    await p.flush(force=True)
    pieces = [c.args[0] for c in send.await_args_list]
    assert len(pieces) > 1
    assert all(e["type"] == "session.commentary.append" for e in pieces)
    assert all(len(e["content"].encode()) <= voice_progress.MAX_NOTE_BYTES for e in pieces)
    joined = "".join(e["content"] for e in pieces)
    assert "Paragraph 0 " in joined and "Paragraph 19 " in joined


@pytest.mark.asyncio
async def test_the_realtime_bridge_takes_a_long_result_as_one_item():
    send = AsyncMock()
    p = voice_progress.VoiceProgress("s", send, append_bytes=None)
    p.consume(event("assistant.text_delta", {"text": _long_reply()}))
    p.consume(event("turn.completed"))
    await p.flush(force=True)
    (only,) = [c.args[0] for c in send.await_args_list]
    assert "Paragraph 0 " in only["content"] and "Paragraph 19 " in only["content"]


def _grok_call():
    from app.core.voice_grok import GrokVoiceStream
    from app.core.voice_models import GROK_MODEL
    call = GrokVoiceStream(AsyncMock(), {"id": "s"}, {"model": GROK_MODEL, "voice": "ara"}, "secret", 5)
    call.upstream = AsyncMock()
    return call


def _grok_wire(call):
    return [json.loads(c.args[0]) for c in call.upstream.send.await_args_list]


def _assert_one_spoken_response(call, *needles):
    """One conversation item holding the whole note, and one response for it."""
    wire = _grok_wire(call)
    items = [e for e in wire if e["type"] == "conversation.item.create"]
    assert [e["type"] for e in wire].count("response.create") == 1
    (item,) = items
    text = json.dumps(item)
    for needle in needles:
        assert needle in text
    # No second response is queued to re-tell the reply once this one ends.
    assert call.speech_pending is False


@pytest.mark.asyncio
async def test_a_long_result_on_grok_is_one_item_and_one_spoken_response():
    """#732: split into 400-byte appends, Grok started a reply from the first
    piece and a second response told the whole reply again."""
    call = _grok_call()
    reply = _long_reply()
    assert len(reply.encode()) > 1200
    # As VoiceStream.run builds it for this transport.
    p = voice_progress.VoiceProgress("s", call.send, quiet=call.is_quiet, append_bytes=call.append_bytes)
    p.consume(event("assistant.text_delta", {"text": reply}))
    p.consume(event("turn.completed"))

    await p.flush(force=True)

    _assert_one_spoken_response(call, "Paragraph 0 ", "Paragraph 19 ")


@pytest.mark.asyncio
async def test_a_long_handoff_answer_on_grok_is_one_item_and_one_spoken_response(monkeypatch):
    """The direct delegation path (no progress feed) sends its answer whole too."""
    from app.core import voice_stream
    call = _grok_call()
    reply = _long_reply()
    monkeypatch.setattr(voice_stream, "delegate_to_selected_model", AsyncMock(return_value=reply))
    call.flush = AsyncMock()
    call.transcript.append({"role": "user", "text": "Summarize the change.", "seq": 1})

    await call.run_delegation("tool-1")

    _assert_one_spoken_response(call, "Paragraph 0 ", "Paragraph 19 ")


@pytest.mark.asyncio
async def test_the_end_of_a_long_streamed_reply_survives_accumulation():
    send = AsyncMock()
    p = voice_progress.VoiceProgress("s", send, append_bytes=None)
    for i in range(80):
        p.consume(event("assistant.text_delta", {"text": f"Line {i} of a long report that keeps going.\n\n"}))
    p.consume(event("assistant.text_delta", {"text": "Do you want me to open the PR?"}))
    p.consume(event("turn.completed"))
    await p.flush(force=True)
    assert send.call_args.args[0]["content"].endswith("Do you want me to open the PR?")


@pytest.mark.asyncio
async def test_status_answers_include_the_last_reply_while_chat_is_idle():
    p = voice_progress.VoiceProgress("s", AsyncMock())
    assert p.with_last_reply("Nothing is running.", {"chat": "idle"}) == "Nothing is running."
    p.consume(event("assistant.text_delta", {"text": "Done. Should I deploy it?"}))
    p.consume(event("turn.completed"))
    answer = p.with_last_reply("Nothing is running.", {"chat": "idle"})
    assert answer.startswith("Nothing is running.") and answer.endswith("Done. Should I deploy it?")
    assert p.with_last_reply("Working.", {"chat": "working"}) == "Working."

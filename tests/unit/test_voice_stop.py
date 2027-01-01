"""A spoken "stop" ends the conversation's work at once, as its Stop button does.

No provider, hub or network: the streamed transport is driven with a fake send,
and the stop runs the real turn rows on the per-test SQLite shim.
"""
import asyncio
from unittest.mock import AsyncMock

import pytest

from app.core import voice_progress, voice_stop, voice_stream
from app.network import control


@pytest.mark.parametrize("text", [
    "Stop.", "stop", "Stop, stop, stop!", "Please stop.", "Okay, stop now.", "No, stop it.", "Wait, stop that please",
    "Stop what you're doing.", "Stop whatever you’re doing right now.", "Can you stop?", "Cancel that.", "Cancel.",
    "Never mind, cancel it.", "Just stop everything.", "I want you to stop working on that.", "Stop all the work.",
    "Abort.", "Stop. Stop working.", "Hold on, stop, please.", "Hmm, stop.", "Um. Stop.",
])
def test_a_plain_stop_is_one(text):
    assert voice_stop.is_stop_request(text)


@pytest.mark.parametrize("text", [
    "", "Um.", "Don't stop.", "Do not stop the work.", "Stop the dev server.", "Stop the build.", "Cancel the job.",
    "Stop the tests and run the linter instead.", "Stop, and do the docs first.", "Stop. No wait, keep going.",
    "Did you stop?", "Should I stop it?", "Why did it stop?", "Stop the updates.", "Stop saying that.", "Never mind.",
    "Wait.", "Hold on.", "Cancel my subscription.", "When it's done, stop.", "Stop when the tests pass.",
])
def test_anything_more_or_less_goes_to_the_chat_agent(text):
    assert not voice_stop.is_stop_request(text)


def _call(monkeypatch, *, api_user_id=None):
    from app.core import turn_recorder
    monkeypatch.setattr(turn_recorder, "record_voice_exchange", AsyncMock())
    monkeypatch.setattr(voice_stream, "SETTLE_QUIET_S", 0.0)
    monkeypatch.setattr(voice_stream, "SETTLE_MAX_S", 0.0)
    call = voice_stream.VoiceStream(AsyncMock(), {"id": "s"},
                                    {"model": "gpt-live-1", "voice": "marin", "conversation_surface": True}, "", 5)
    call.api_user_id = api_user_id
    call.send = AsyncMock()
    call.progress = voice_progress.VoiceProgress("s", call.send)
    return call


async def _say(call, text, did):
    await call.caption("user", text)
    call.settling = [did]
    await call.dispatch_when_settled()


def _session():
    from app.db import database
    database.create_profile("p", "Assistant", None, {})
    database.create_session("s", "p", mode="chat", model="text-model")


@pytest.mark.asyncio
async def test_stop_ends_the_running_turn_and_the_queue_and_sends_no_message(mock_db, monkeypatch):
    """The real Stop path on real rows: nothing is added to the chat's queue."""
    from app.core import turn_manager, turn_recorder
    from app.db import turns
    _session()
    turn_manager.register_kick(None)
    running = await turn_manager.submit_async("s", "user", prompt="Long work", profile_id="p")
    assert turns.start_turn(running)
    waiting = await turn_manager.submit_async("s", "user", prompt="Next", profile_id="p")
    call = _call(monkeypatch)
    delegate = AsyncMock(return_value="")
    monkeypatch.setattr(voice_stream, "delegate_to_selected_model", delegate)

    await _say(call, "Okay, stop.", "d1")

    delegate.assert_not_awaited()
    assert turns.get_turn(running)["state"] in ("interrupting", "aborted")
    assert turns.get_turn(waiting)["state"] == "aborted" and turns.get_queued_turns("s") == []
    assert turn_recorder.record_voice_exchange.await_args.args[1] == "Okay, stop."
    (sent,) = [c.args[0] for c in call.send.await_args_list]
    assert sent == {"type": "session.commentary.append", "delegation_id": "d1", "content": voice_stop.STOPPED_NOTE}


@pytest.mark.asyncio
@pytest.mark.parametrize("before", ["nothing", "small talk", "acknowledgement", "small talk and acknowledgement",
                                    "small talk transcribed after its answer", "small talk that ends after its answer"])
async def test_a_stop_transcribed_after_its_handoff_still_stops(monkeypatch, before):
    """GPT Live can open the handoff before it sends the caller's words."""
    call, delegate = _call(monkeypatch), AsyncMock()
    stop = AsyncMock(return_value=(True, voice_stop.STOPPED_NOTE))
    monkeypatch.setattr(voice_stream, "delegate_to_selected_model", delegate)
    monkeypatch.setattr(voice_stop, "stop_work", stop)
    monkeypatch.setattr(voice_stream, "SETTLE_QUIET_S", 0.3)
    monkeypatch.setattr(voice_stream, "SETTLE_MAX_S", 1.0)
    if "small talk" in before:
        captions = [("user", "How's your day?", 1000), ("assistant", "Pretty good.", 3000)]
        if "ends after" in before:  # "Okay." is an answer here, not a listening sound.
            captions = [("user", "That", 1000), ("assistant", "Okay.", 3000), ("user", " sounds good.", 1500)]
        elif "transcribed after" in before:
            captions.reverse()
        for role, text, start in captions:
            await call.caption(role, text, start_ms=start)
        await asyncio.sleep(0.35)
    if "acknowledgement" in before:
        await call.caption("assistant", "Okay, stopping.")
    call.settling = ["d1"]
    call.start_handoff(call.dispatch_when_settled())
    await asyncio.sleep(0.1)
    await call.caption("user", "Stop.", start_ms=9000 if "small talk" in before else None)
    await call.delegation_task
    stop.assert_awaited_once()
    delegate.assert_not_awaited()


@pytest.mark.asyncio
async def test_words_the_reply_was_transcribed_between_are_one_request(monkeypatch):
    """"Do not" and a late "stop." must never read as a stop."""
    call, stop = _call(monkeypatch), AsyncMock()
    delegate = AsyncMock(return_value="")
    monkeypatch.setattr(voice_stream, "delegate_to_selected_model", delegate)
    monkeypatch.setattr(voice_stop, "stop_work", stop)
    await call.caption("user", "Do not", start_ms=1000)
    await call.caption("assistant", "I'll keep going.", start_ms=3000)
    await call.caption("user", " stop.", start_ms=1800)
    call.settling = ["d1"]
    await call.dispatch_when_settled()
    stop.assert_not_awaited()
    delegate.assert_awaited_once()
    # Said after the reply, it is a stop of its own, whichever was transcribed first.
    await call.caption("assistant", "On it.", start_ms=6000)
    await call.caption("user", "Do the docs.", start_ms=5000)
    await call.caption("user", "Stop.", start_ms=7000)
    stop.return_value = (True, voice_stop.STOPPED_NOTE)
    call.settling = ["d2"]
    await call.dispatch_when_settled()
    stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_stop_on_a_new_provider_session_is_not_joined_to_the_old_one(monkeypatch):
    """Each provider session counts its time from zero."""
    call, stop = _call(monkeypatch), AsyncMock(return_value=(True, voice_stop.STOPPED_NOTE))
    monkeypatch.setattr(voice_stop, "stop_work", stop)
    await call.caption("user", "How's your day?", start_ms=55000)
    await call.caption("assistant", "Pretty good.", start_ms=57000)
    call.reconnects += 1
    await _say_at(call, "Stop.", 1000)
    stop.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("first,start,stops", [
    ("That sounds good.", 4000, True), ("That sounds good.", 1900, False), ("Do not", 4000, False)])
async def test_a_dropped_listening_sound_still_separates_a_later_stop(monkeypatch, first, start, stops):
    """"Okay." after the caller's words is dropped as a listening sound."""
    call, stop = _call(monkeypatch), AsyncMock(return_value=(True, voice_stop.STOPPED_NOTE))
    delegate = AsyncMock(return_value="")
    monkeypatch.setattr(voice_stream, "delegate_to_selected_model", delegate)
    monkeypatch.setattr(voice_stop, "stop_work", stop)
    await call.caption("user", first, 1600, start_ms=1000)
    await call.caption("assistant", "Okay.", 1850, start_ms=1700)
    await _say_at(call, "Stop.", start)
    assert (stop.await_count, delegate.await_count) == ((1, 0) if stops else (0, 1))


@pytest.mark.asyncio
@pytest.mark.parametrize("noise", ["Hmm", "Um."])
@pytest.mark.parametrize("greeted", [False, True])
async def test_a_stop_after_an_answered_hmm_is_still_a_stop(monkeypatch, noise, greeted):
    call, stop = _call(monkeypatch), AsyncMock(return_value=(True, voice_stop.STOPPED_NOTE))
    monkeypatch.setattr(voice_stop, "stop_work", stop)
    if greeted:  # Unpunctuated, but answered: not a sentence left open.
        await call.caption("user", "Hi", 1300, start_ms=1000)
        await call.caption("assistant", "Hello!", 2200, start_ms=1800)
    await call.caption("user", noise, 3800, start_ms=3500)
    await call.caption("assistant", "Okay.", 4500, start_ms=4300)
    await _say_at(call, "Stop.", 6000)
    stop.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("start", ["Stop", "Stop, um."])
async def test_a_handoff_waits_for_the_rest_of_an_unfinished_sentence(monkeypatch, start):
    call, stop = _call(monkeypatch), AsyncMock()
    delegate = AsyncMock(return_value="")
    monkeypatch.setattr(voice_stream, "delegate_to_selected_model", delegate)
    monkeypatch.setattr(voice_stop, "stop_work", stop)
    await call.caption("user", start, start_ms=1000)
    await asyncio.sleep(0.05)
    monkeypatch.setattr(voice_stream, "SETTLE_QUIET_S", 0.3)
    call.last_user_caption_at -= 1  # Quiet for longer than the settle time already.
    call.settling = ["d1"]
    call.start_handoff(call.dispatch_when_settled())
    await asyncio.sleep(0.1)
    await call.caption("user", " the dev server.", start_ms=1400)
    await call.delegation_task
    stop.assert_not_awaited()
    assert delegate.await_args.kwargs["spoken"] == start + " the dev server."


@pytest.mark.asyncio
@pytest.mark.parametrize("captions,stored", [
    ([("user", "Do", 1000, 1300), ("assistant", "Okay.", 2100, 2300), ("user", " not", 1400, 1800),
      ("user", " stop.", 2700, 3000)], "Do not stop."),
    ([("user", "Do not", 1000, 1600), ("assistant", "I", 1800, 1900), ("assistant", " ", 1900, 1950),
      ("assistant", "see.", 1950, 2300), ("user", " stop.", 2700 + 300, 3300)], "Do not stop."),
    ([("user", "Do", 1000, 1300), ("assistant", "Okay", 1350, 1500), ("assistant", ".", 2200, 2300),
      ("user", " not", 1600, 1900), ("user", " stop.", 3000, 3300)], "Do not stop."),
    ([("user", "Do not", 1000, 1600), ("assistant", "Okay.", 1800, 2000), ("user", " um", 2800, 2900),
      ("assistant", "Mm-hmm.", 3100, 3300), ("user", " stop.", 4200, 4500)], "Do not um stop."),
    ([("user", "Do not", 1000, 1600), ("assistant", "Okay.", 1800, 2000), ("user", " um.", 2800, 2900),
      ("assistant", "Mm-hmm.", 3100, 3300), ("user", " stop.", 4200, 4500)], "Do not um. stop."),
    ([("user", "Check the", 1000, 1600), ("assistant", "I", 1800, 1950), ("assistant", " see.", 2100, 2350),
      ("user", " latest build.", 2000, 2600)], "Check the latest build."),
])
async def test_a_listening_sound_never_splits_an_unfinished_sentence(monkeypatch, captions, stored):
    """Whatever order GPT Live transcribes the two voices in."""
    from app.core import turn_recorder
    call, stop = _call(monkeypatch), AsyncMock()
    delegate = AsyncMock(return_value="")
    monkeypatch.setattr(voice_stream, "delegate_to_selected_model", delegate)
    monkeypatch.setattr(voice_stop, "stop_work", stop)
    for role, text, start, end in captions:
        await call.caption(role, text, end, start_ms=start)
    call.settling = ["d1"]
    await call.dispatch_when_settled()
    stop.assert_not_awaited()
    assert delegate.await_args.kwargs["spoken"] == stored
    assert [c.args[1:3] for c in turn_recorder.record_voice_exchange.await_args_list] == [(stored, None)]


@pytest.mark.asyncio
async def test_a_reply_over_an_um_does_not_split_the_sentence(monkeypatch):
    """The pause is counted from the caller's last sound, a filler included."""
    call, stop = _call(monkeypatch), AsyncMock()
    monkeypatch.setattr(voice_stream, "delegate_to_selected_model", delegate := AsyncMock(return_value=""))
    monkeypatch.setattr(voice_stop, "stop_work", stop)
    for role, text, start, end in [("user", "Do not", 1000, 1600), ("assistant", "Okay,", 1800, 2000),
                                   ("user", " um", 2100, 2300), ("assistant", " go on.", 2400, 2700)]:
        await call.caption(role, text, end, start_ms=start)
    await _say_at(call, " stop.", 2600)
    stop.assert_not_awaited()
    delegate.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("filler", [["Um"], ["Um", " ", "uh."], ["Um", "(Mm-hmm.)", "."]])
async def test_a_handoff_waits_past_an_um_after_answered_small_talk(monkeypatch, filler):
    """The sentence that ended before the answer says nothing about this one."""
    call, stop = _call(monkeypatch), AsyncMock(return_value=(True, voice_stop.STOPPED_NOTE))
    monkeypatch.setattr(voice_stop, "stop_work", stop)
    await call.caption("user", "Hi.", 1300, start_ms=1000)
    await call.caption("assistant", "Hello!", 2200, start_ms=1800)
    for at, text in enumerate(filler):  # In brackets: the voice.
        await call.caption("assistant" if text[0] == "(" else "user", text.strip("()"), 4050 + 100 * at,
                           start_ms=4000 + 100 * at)
    monkeypatch.setattr(voice_stream, "SETTLE_QUIET_S", 0.3)
    call.last_user_caption_at -= 1
    call.last_caption_at -= 1
    call.settling = ["d1"]
    call.start_handoff(call.dispatch_when_settled())
    await asyncio.sleep(0.1)
    await call.caption("user", " Stop.", 5200, start_ms=4900)
    await call.delegation_task
    stop.assert_awaited_once()


async def _say_at(call, text, start_ms):
    await call.caption("user", text, start_ms=start_ms)
    call.settling = ["d1"]
    await call.dispatch_when_settled()


def test_a_voice_talking_over_the_caller_does_not_split_their_words():
    def said(role, text, start, end):
        return {"role": role, "text": text, "start_ms": start, "offset_ms": end, "session": 0}

    over = [said("user", "Do not", 1500, 1900), said("assistant", " and then", 1950, 2300), said("user", " stop.", 2100, 2400)]
    assert voice_stream.newest_utterance(over) == "Do not stop."
    # After a real pause the voice's words do end the caller's.
    over[2] = said("user", " Stop.", 4000, 4300)
    assert voice_stream.newest_utterance(over) == "Stop."


@pytest.mark.asyncio
async def test_a_stop_goes_to_the_worker_that_runs_the_chat(mock_db, monkeypatch):
    _session()
    monkeypatch.setattr(control, "owner_of", lambda row: "peer")
    interrupt = AsyncMock(return_value={"interrupted": True})
    monkeypatch.setattr(control, "interrupt", interrupt)
    assert await voice_stop.stop_work("s") == (True, voice_stop.STOPPED_NOTE)
    interrupt.assert_awaited_once_with("peer", "s", "stop", stop_background=True, source="user_stop")
    interrupt.return_value = {"interrupted": True, "incomplete": True}
    assert await voice_stop.stop_work("s") == (True, voice_stop.INCOMPLETE_NOTE)
    interrupt.side_effect = control.MaybeApplied("no answer")
    assert await voice_stop.stop_work("s") == (False, voice_stop.UNCONFIRMED_NOTE)
    interrupt.side_effect = control.RunnerUnreachable("offline")
    assert await voice_stop.stop_work("s") == (False, voice_stop.FAILED_NOTE)


@pytest.mark.asyncio
async def test_a_key_that_lost_the_chat_cannot_stop_it(mock_db, monkeypatch):
    from app.core import query_session_lifecycle
    _session()
    stop = AsyncMock()
    monkeypatch.setattr(query_session_lifecycle, "stop_chat", stop)
    stopped, note = await voice_stop.stop_work("s", api_user_id="gone")
    assert not stopped and "Nothing was stopped" in note
    stop.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("in_time", [True, False])
async def test_a_stop_waits_for_a_request_still_on_its_way_to_the_chat(monkeypatch, in_time):
    order, release = [], asyncio.Event()

    async def delegate(*_args, **_kwargs):
        await release.wait()
        order.append("submitted")
        return "ok"

    async def stop_work(session_id, *, api_user_id=None):
        order.append("stopped")
        release.set()  # Too late for the stop, it still goes in.
        return True, voice_stop.STOPPED_NOTE

    monkeypatch.setattr(voice_stream, "delegate_to_selected_model", delegate)
    monkeypatch.setattr(voice_stop, "stop_work", stop_work)
    if not in_time:
        monkeypatch.setattr(voice_stop, "SUBMIT_WAIT_S", 0.01)
    call = _call(monkeypatch)
    call.start_handoff(_say(call, "Run the tests.", "d1"))
    first = call.delegation_task
    await asyncio.sleep(0.01)
    await call.caption("assistant", "On it.")
    call.start_handoff(_say(call, "Stop.", "d2"))
    second = call.delegation_task
    if in_time:
        await asyncio.sleep(0.02)
        release.set()
    await asyncio.gather(first, second)
    await asyncio.sleep(0)
    told = [c.args[0]["content"] for c in call.send.await_args_list if c.args[0].get("delegation_id") == "d2"]
    if in_time:
        assert order == ["submitted", "stopped"] and told == [voice_stop.STOPPED_NOTE]
    else:
        # Never confirmed as a clean stop: the earlier request may still run.
        assert order == ["stopped", "submitted"] and told == [voice_stop.EARLIER_REQUEST_NOTE]
    assert not call.submitting


def _event(kind, turn, payload=None):
    return {"event_type": kind, "turn_id": turn, "payload": payload or {}}


@pytest.mark.asyncio
async def test_endings_the_stop_causes_are_not_told_again_but_later_failures_are():
    send = AsyncMock()
    progress = voice_progress.VoiceProgress("s", send)
    await progress.submitted("t1", "d1")
    progress.consume(_event("turn.started", "t1"))
    progress.task("bg", "Build", "running")
    await progress.submitted("t2", "d2")  # Queued behind t1; the stop drops it.
    progress.stopping()
    progress.consume(_event("turn.aborted", "t1"))
    progress.stop_settled(True)
    progress.task("bg", None, "killed")
    assert not any(urgent for _text, _did, urgent in progress.pending.values())
    # Each open handoff still hears back once, quietly.
    assert {did for _text, did, _urgent in progress.pending.values()} >= {"d1", "d2"}
    assert not progress.has_open_handoff()

    await progress.submitted("t3", "d3")
    progress.consume(_event("turn.started", "t3"))
    progress.consume(_event("turn.aborted", "t3"))
    assert progress.pending["turn:t3"][2]


def test_a_failed_stop_leaves_the_work_reported_as_before():
    progress = voice_progress.VoiceProgress("s", AsyncMock())
    progress.consume(_event("turn.started", "t1"))
    progress.stopping()
    progress.stop_settled(False)
    progress.consume(_event("turn.aborted", "t1"))
    assert progress.pending["turn:t1"][2]


@pytest.mark.asyncio
@pytest.mark.parametrize("by_stop", [True, False])
async def test_a_request_removed_from_the_queue_is_no_longer_open(mock_db, by_stop):
    """The queue row can be seen gone while the stop is still ending jobs."""
    from app.core import turn_manager
    from app.db import turns
    _session()
    turn_manager.register_kick(None)
    queued = await turn_manager.submit_async("s", "user", prompt="Next", profile_id="p")
    progress = voice_progress.VoiceProgress("s", AsyncMock())
    await progress.submitted(queued, "d1")
    assert progress.has_open_handoff()
    if by_stop:
        progress.stopping()
    assert turns.stop_queued_turns("s", [queued])
    await progress.check_unstarted()
    if by_stop:
        progress.stop_settled(True)
    assert not progress.has_open_handoff()
    text, did, urgent = progress.pending["turn:" + queued]
    assert did == "d1" and not urgent
    assert text == (voice_progress.STOPPED_BY_CALLER if by_stop else voice_progress.WITHDRAWN_NOTE)

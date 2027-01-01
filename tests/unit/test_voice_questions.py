"""A spoken decision takes the chat reply path, not the durable question outbox."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core import away_mode, turn_manager, turn_recorder, voice_bridge, voice_progress, voice_stream
from app.core import session_runtime, voice_prompts, voice_questions, voice_remote
from app.core.provider.harness_adapter import HarnessAdapter
from app.core.voice_codex import CodexVoiceStream
from app.core.voice_codex_transport import incoming_event
from app.core.voice_models import CODEX_12_MODEL
from fluid.tools.builtins.ask_user import handler


@pytest.fixture
def call(monkeypatch):
    stream = CodexVoiceStream(AsyncMock(), {"id": "s"}, {
        "model": CODEX_12_MODEL, "voice": "cove", "conversation_surface": True,
    }, "", 5)
    stream.send = AsyncMock()
    stream.connected = True
    stream.progress = voice_progress.VoiceProgress("s", stream.send)
    monkeypatch.setitem(voice_stream.calls, "s", stream)
    monkeypatch.setattr(away_mode, "answer_if_away", AsyncMock(return_value=None))
    return stream


def context(session="s"):
    adapter = HarnessAdapter()
    adapter._options = SimpleNamespace(extra={"app_session_id": session})
    ctx = SimpleNamespace(extra={"post_questions": AsyncMock(return_value=["q"])})
    return adapter._with_away_hook(ctx)


CHOICE = {"questions": [{"question": "Which color?", "options": [{"label": "Blue"}, {"label": "Red"}]}]}


@pytest.mark.asyncio
async def test_live_ask_user_does_not_post_or_answer_and_disconnect_restores_cards(call):
    ctx = context()
    result = await handler(CHOICE, ctx)
    ctx.extra["post_questions"].assert_not_awaited()
    away_mode.answer_if_away.assert_not_awaited()
    assert "not posted" in result.text and "reply" in result.text
    other = context("other")
    await handler(CHOICE, other)
    other.extra["post_questions"].assert_awaited_once()
    call.closed = True
    await handler(CHOICE, ctx)
    ctx.extra["post_questions"].assert_awaited_once()


@pytest.mark.asyncio
async def test_spoken_correction_is_one_handoff_to_the_same_chat(call, monkeypatch):
    monkeypatch.setattr(turn_recorder, "record_voice_exchange", AsyncMock())
    monkeypatch.setattr(voice_stream.database, "get_session", lambda _: {"model": "haiku", "profile_id": "p"})
    submit = AsyncMock(return_value="turn")
    monkeypatch.setattr(turn_manager, "submit_async", submit)
    monkeypatch.setattr(voice_stream, "SETTLE_QUIET_S", 0)

    async def receive(*frames):
        async def wire():
            for frame in frames:
                yield json.dumps(incoming_event(frame))
        call.upstream = wire()
        await call.receive_upstream()
        await call.delegation_task

    def handoff(did):
        return {"type": "delegation.created", "item": {"type": "delegation", "target": "client", "id": did}}

    await receive({"type": "output_transcript.added", "item": {"text": "Which color?"}},
                  {"type": "input_transcript.added", "item": {"text": "Um."}}, handoff("pause"))
    submit.assert_not_awaited()
    await receive({"type": "input_transcript.added", "item": {"text": "Red."}}, handoff("first"),
                  {"type": "input_transcript.added", "item": {"text": " Actually, blue."}},
                  handoff("first"), handoff("second"))
    await receive(handoff("late"))
    submit.assert_awaited_once()
    assert submit.await_args.args == ("s", "user")
    assert "Red. Actually, blue." in submit.await_args.kwargs["prompt"]
    assert submit.await_args.kwargs["payload"]["voice_delegation"] is True


def test_call_overlay_includes_short_answers_even_with_custom_voice_instructions(monkeypatch):
    monkeypatch.setattr(voice_bridge, "_profile_prompt", lambda row: "")
    instructions = voice_bridge.conversation_instructions({})
    assert "complete answer once, even a short choice" in instructions
    assert "Never do this for approvals" in instructions
    assert "answer it on screen" not in voice_prompts.LIVE_INSTRUCTIONS
    assert "not with AskUser" in voice_prompts.DELEGATION_INSTRUCTIONS


def test_prompts_describe_how_the_app_really_delivers_requests_and_notes():
    """The prompts name things other code decides; a change there must reach them."""
    from app.core.voice_progress import NOTE_PREFIX, SPOKEN_NOTE_PREFIX

    # The guidance follows the request, so the request is above it, never below.
    sent = session_runtime._with_voice_note("user: fix it", {
        "voice_delegation": True, "voice_instructions": voice_prompts.DELEGATION_INSTRUCTIONS})
    assert sent.index("user: fix it") < sent.index("The request is above this note")
    # The labels the voice tells spoken notes from background by; a transport may put its own lead before them.
    for prefix, label in ((SPOKEN_NOTE_PREFIX, "Work update to tell now"), (NOTE_PREFIX, "Work update (data")):
        assert label in prefix
        assert f'"{label}"' in voice_prompts.LIVE_INSTRUCTIONS


def test_realtime_only_redirects_an_attached_conversation(monkeypatch):
    bridge = SimpleNamespace(active=True, connected=True, _conversation_surface=True)
    monkeypatch.setitem(voice_bridge.registry._bridges, "sideband", bridge)
    assert voice_questions.on_call("sideband")
    bridge.connected = False
    assert not voice_questions.on_call("sideband")


@pytest.mark.asyncio
async def test_forwarded_speech_rule_ends_with_its_runtime(monkeypatch):
    forward = AsyncMock(return_value={"turn_id": "t"})
    from app.network import control
    monkeypatch.setattr(control, "submit_turn", forward)
    monkeypatch.setattr(turn_manager, "reactivate_for_send", AsyncMock())
    await voice_remote.submit("peer", {"id": "s", "profile_id": "p"}, "Choose a color.", instructions="Live")
    payload = forward.await_args.kwargs["payload"]
    runtime = session_runtime.SessionRuntime({"session_id": "s", "id": "t", "payload": payload})
    monkeypatch.setitem(session_runtime._live_runtimes, "s", runtime)
    assert voice_questions.on_call("s")
    monkeypatch.setitem(session_runtime._live_runtimes, "s", session_runtime.SessionRuntime({
        "session_id": "s", "id": "next", "payload": {},
    }))
    assert not voice_questions.on_call("s")

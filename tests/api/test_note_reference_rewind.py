"""#1401: a sent message that mentions a note by reference can be edited and restored.

The chat shows the message as typed (``read @Notes/<id>``). The worker that ran
it gave the agent the note's file path or text instead, so the transcript holds
that text. The turn records it on the ``message.user`` event at send time, and
the rewind guard matches the transcript against what was recorded. It never
expands the note again: the note may have changed since.

The message goes through the real chat intake, the turn runtime and the engine
entry; the agent and the transcript store are stubbed.
"""
from contextlib import ExitStack
from unittest.mock import patch

import pytest

from app.api import commands
from app.core import query_engine, session_runtime, turn_manager, turn_recorder
from app.core.agent_config import resolve_note_references as real_resolve
from app.db import database, session_events, turns
from tests.api.test_chat_ws_v2_turns import _make_handler, _Patches
from tests.core.query_engine_flow_harness import engine_patches
from tests.core.test_rewind_resolution import SID, _asst_ev, _cp, _patch_checkpoints, rewind_env  # noqa: F401
from tests.core.test_steering_delivery_flows import _pump_env
from tests.rewind_helpers import execute_rewind_and_wait

NOTE = "note-0a1b2c"
SHOWN = f"read @Notes/{NOTE}"


@pytest.fixture
def chat(mock_db, monkeypatch, tmp_path):
    from app.core import config
    from app.core.config import settings

    monkeypatch.setitem(config._runtime_overrides, "workspace_dir", tmp_path)
    database.register_install(settings.effective_instance_id, "test-runner", None, "local", "1", {}, approve_new=True)
    database.create_session(SID, "default", mode="chat", title="t")
    # As the worker that runs the chat has it: synced, no file of its own yet.
    database.create_note(NOTE, "Plan", "Secret word: pelican")
    monkeypatch.setattr(turn_manager, "_kick", lambda sid: None)


def _prompt_rows():
    return [row for row in session_events.get_events(SID) if row["event_type"] == "message.user"]


async def _send(prompt, tmp_path):
    """Send ``prompt`` from the composer and run its turn; return what the agent got."""
    with _Patches():
        handler = _make_handler()
        await handler.handle_query({"session_id": SID, "profile": "default", "prompt": prompt})
    [queued] = turns.get_queued_turns(SID)
    real_stream = query_engine._stream_to_websocket_impl
    real_create = turn_recorder.TurnRecorder.create_for_run
    with _pump_env(None), ExitStack() as stack:
        bounds = engine_patches(stack, cwd=str(tmp_path), session_row=database.get_session(SID))
        stack.enter_context(patch.object(query_engine, "resolve_note_references", new=real_resolve))
        stack.enter_context(patch.object(query_engine, "_stream_to_websocket_impl", real_stream))
        stack.enter_context(patch.object(turn_recorder.TurnRecorder, "create_for_run", real_create))
        assert await session_runtime.SessionRuntime(turns.get_turn(queued["id"])).execute() == "completed"
    bounds.adapter.send_query.assert_awaited_once()
    return bounds.adapter.send_query.await_args.args[0]


@pytest.mark.parametrize("by_uuid", [False, True])
@pytest.mark.parametrize("include_response", [False, True])
async def test_a_sent_note_reference_rewinds(chat, rewind_env, monkeypatch, tmp_path, by_uuid, include_response):  # noqa: F811
    sent = await _send(SHOWN, tmp_path)
    assert sent == "read [Note: Plan]\nSecret word: pelican"
    [user] = [row for row in session_events.get_events(SID) if row["event_type"] == "message.user"]
    assert user["payload"]["content"] == SHOWN  # the chat shows what was typed
    session_events.append_events(SID, [_asst_ev("answer")])
    _patch_checkpoints(monkeypatch, [_cp("user-id", sent, at=user["payload"]["owner_message_at"])])
    # The note changes afterwards: the rewind does not read it again.
    database.update_note(NOTE, content="something else")
    if by_uuid:
        request = commands.RewindRequestV2(target_uuid="user-id", include_response=include_response)
    else:
        # A live bubble has no uuid: it names its event and its text.
        request = commands.RewindRequestV2(
            target_event_id=user["id"], target_content=SHOWN, include_response=include_response,
        )
    result = await execute_rewind_and_wait(SID, request)
    assert result.success, result.error


async def test_a_different_message_is_still_refused(chat, rewind_env, monkeypatch, tmp_path):  # noqa: F811
    sent = await _send(SHOWN, tmp_path)
    _patch_checkpoints(monkeypatch, [_cp("user-id", sent)])
    [user] = _prompt_rows()
    for content in (f"{SHOWN} please", "read @Notes/note-ffff"):
        result = await execute_rewind_and_wait(SID, commands.RewindRequestV2(
            target_event_id=user["id"], target_content=content, include_response=False,
        ))
        assert not result.success and "different text" in result.error


async def test_the_same_reference_sent_twice_rewinds_to_the_one_picked(chat, rewind_env, monkeypatch, tmp_path):  # noqa: F811
    first = await _send(SHOWN, tmp_path)
    database.update_note(NOTE, content="Secret word: heron")
    second = await _send(SHOWN, tmp_path)
    assert first != second
    times = [row["payload"]["owner_message_at"] for row in _prompt_rows()]
    _patch_checkpoints(monkeypatch, [_cp("first-id", first, at=times[0]), _cp("second-id", second, index=1, at=times[1])])
    seen = []
    monkeypatch.setattr(commands, "_resolve_rewind_from_seq", lambda *a, **k: (seen.append(a[3]), (None, None))[1])
    result = await execute_rewind_and_wait(SID, commands.RewindRequestV2(
        target_event_id=_prompt_rows()[1]["id"], target_content=SHOWN, include_response=False,
    ))
    assert result.success, result.error
    assert seen == ["second-id"]


# A reference the worker expanded and the expanded text typed literally show
# different bubbles but give the agent the same text. The client names a bubble
# and what it shows; the transcript holds what the agent got. Each restore must
# cut at its own bubble's checkpoint and event, never at the other one's.
EXPANDED = "read @/running/data/notes/plan.md"
REF = ("ref", SHOWN, EXPANDED)
LIT = ("lit", EXPANDED, None)


def _seed(sequence, *, recorded=True):
    """One event and one transcript checkpoint per prompt, in order; return
    the checkpoints and the prompts' event rows."""
    from tests.shared_fixtures import seed_session

    seed_session(SID)
    events, cps = [], []
    for i, (_, shown, agent) in enumerate(sequence):
        at = 1000.0 + i if recorded else None  # chats that old have no receipts either
        payload = {"content": shown, **({"owner_message_at": at} if at else {})}
        if agent and recorded:
            payload["agent_content"] = agent
        events += [{"type": "message.user", "turn_id": f"t{i}", "payload": payload},
                   {"type": "message.assistant", "turn_id": f"t{i}", "payload": {"content": f"a{i}", "kind": "text"}}]
        cps += [_cp(f"cp{i}", agent or shown, index=2 * i, at=at), _cp(f"cp{i}-a", f"a{i}", role="assistant", index=2 * i + 1)]
    session_events.append_events(SID, events)
    return cps, _prompt_rows()


@pytest.mark.parametrize("include_response", [False, True])
@pytest.mark.parametrize("sequence,target", [
    ((REF, LIT), 0), ((REF, LIT), 1),
    ((LIT, REF), 0), ((LIT, REF), 1),
    ((REF, LIT, REF, LIT), 0), ((REF, LIT, REF, LIT), 1),
    ((REF, LIT, REF, LIT), 2), ((REF, LIT, REF, LIT), 3),
    ((LIT, LIT, REF, REF), 1), ((LIT, LIT, REF, REF), 2),
])
async def test_a_reference_and_its_expanded_text_typed_literally_rewind_to_their_own_turns(
    rewind_env, monkeypatch, sequence, target, include_response,  # noqa: F811
):
    cps, rows = _seed(sequence)
    _patch_checkpoints(monkeypatch, cps)
    result = await execute_rewind_and_wait(SID, commands.RewindRequestV2(
        target_event_id=rows[target]["id"], target_content=sequence[target][1],
        include_response=include_response,
    ))
    assert result.success, result.error
    assert rewind_env.truncate_calls == [f"cp{target}"]
    cut = [row for row in session_events.get_events(SID) if row["event_type"] == "transcript.rewound"]
    if include_response and target == len(sequence) - 1:
        assert cut == []  # already the tail
    else:
        assert [row["payload"]["from_seq"] for row in cut] == [rows[target + include_response]["seq"]]


async def test_a_collision_recorded_before_agent_text_was_kept_is_refused(rewind_env, monkeypatch):  # noqa: F811
    # No event says what the agent got, so the event log has one prompt with
    # the expanded text and the transcript two: the turn cannot be told apart.
    cps, rows = _seed((REF, LIT), recorded=False)
    _patch_checkpoints(monkeypatch, cps)
    result = await execute_rewind_and_wait(SID, commands.RewindRequestV2(
        target_event_id=rows[1]["id"], target_content=EXPANDED, include_response=False,
    ))
    assert not result.success and "Nothing was removed" in result.error
    assert rewind_env.truncate_calls == []


def _seed_with_stopped(sequence, stopped, *, recorded=True):
    """Like ``_seed``, but the prompts at ``stopped`` were stopped after their
    event was written and before the engine ran: no reply, no checkpoint.
    Every prompt carries the receipt its transcript node was stamped with.
    Returns the checkpoint uuid per prompt (None when stopped) and the rows."""
    from tests.shared_fixtures import seed_session

    seed_session(SID)
    events, cps, uuids = [], [], []
    for i, (_, shown, agent) in enumerate(sequence):
        at = 1000.0 + i
        payload = {"content": shown, "owner_message_at": at,
                   **({"agent_content": agent} if agent and recorded else {})}
        events.append({"type": "message.user", "turn_id": f"t{i}", "payload": payload})
        if i in stopped:
            uuids.append(None)
            continue
        events.append({"type": "message.assistant", "turn_id": f"t{i}", "payload": {"content": f"a{i}", "kind": "text"}})
        uuids.append(f"cp{i}")
        cps += [_cp(f"cp{i}", agent or shown, index=len(cps), at=at), _cp(f"cp{i}-a", f"a{i}", role="assistant", index=len(cps) + 1)]
    session_events.append_events(SID, events)
    return cps, uuids, _prompt_rows()


HELLO = ("hello", "hello", None)


@pytest.mark.parametrize("recorded", [True, False])
async def test_a_plain_message_in_a_chat_with_a_note_rewinds_as_before(rewind_env, monkeypatch, recorded):  # noqa: F811
    # The note reference does not touch "hello": its stopped repeat must not
    # refuse the first one, with or without the reference's recorded text.
    cps, uuids, rows = _seed_with_stopped((REF, HELLO, HELLO), stopped={2}, recorded=recorded)
    _patch_checkpoints(monkeypatch, cps)
    result = await execute_rewind_and_wait(SID, commands.RewindRequestV2(
        target_event_id=rows[1]["id"], target_content="hello", include_response=False,
    ))
    assert result.success, result.error
    assert rewind_env.truncate_calls == [uuids[1]]
    cut = [row["payload"]["from_seq"] for row in session_events.get_events(SID) if row["event_type"] == "transcript.rewound"]
    assert cut == [rows[1]["seq"]]


@pytest.mark.parametrize("target", [0, 1])
async def test_a_note_reference_sent_twice_rewinds_only_the_one_that_ran(rewind_env, monkeypatch, target):  # noqa: F811
    # The event log has two prompts the agent would have got the expanded text
    # for, the transcript one. The receipt says which bubble owns it.
    cps, uuids, rows = _seed_with_stopped((REF, REF), stopped={1})
    _patch_checkpoints(monkeypatch, cps)
    result = await execute_rewind_and_wait(SID, commands.RewindRequestV2(
        target_event_id=rows[target]["id"], target_content=SHOWN, include_response=False,
    ))
    cut = [row["payload"]["from_seq"] for row in session_events.get_events(SID) if row["event_type"] == "transcript.rewound"]
    if target == 0:
        assert result.success, result.error
        assert (rewind_env.truncate_calls, cut) == ([uuids[0]], [rows[0]["seq"]])
    else:
        assert not result.success and "Nothing was removed" in result.error
        assert (rewind_env.truncate_calls, cut) == ([], [])

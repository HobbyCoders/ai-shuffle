"""Tests for the v2 rewind → event-log resolution (app/api/commands.py).

Covers ``_resolve_rewind_from_seq`` (backfilled-uuid short-circuit, pairing a
checkpoint with its prompt including duplicate prompts, include_response,
fail-closed paths), ``_resolve_rewind_message`` (the user message a request
names by its durable id), and the ``execute_rewind`` integration: refusal happens BEFORE anything is truncated, and a successful
chat rewind appends an unfenced ``transcript.rewound``.

Everything is driven directly (no ASGITransport); the event log rides the
autouse SQLite shim.
"""

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import app.api.commands as cmd
from app.api.commands import (
    RewindRequestV2,
    _is_prompt_event,
    _load_message_events,
    _resolve_rewind_message,
    _resolve_rewind_from_seq,
)
from app.core.jsonl_rewind import Checkpoint, RewindResult
from app.db import session_events as se
from tests.rewind_helpers import execute_rewind_and_wait
from tests.shared_fixtures import seed_session

SID = "sess-rewind"
SDK = "sdk-rewind"
WD = "/tmp/wd"


def _cp(uuid, text, role="user", index=0, at=None):
    return Checkpoint(
        uuid=uuid, index=index, message_preview=text[:100],
        full_message=text, role=role,
        timestamp=datetime.fromtimestamp(at, tz=timezone.utc).isoformat() if at else None,
    )


def _user_ev(content, uuid=None, kind=None, at=None):
    """``at`` is the receipt both the event and the transcript node are stamped with."""
    payload = {"content": content}
    if at:
        payload["owner_message_at"] = at
    if uuid:
        payload["uuid"] = uuid
    if kind:
        payload["kind"] = kind
    return {"type": "message.user", "turn_id": "backfill", "payload": payload}


def _asst_ev(content, uuid=None):
    payload = {"content": content, "kind": "text"}
    if uuid:
        payload["uuid"] = uuid
    return {"type": "message.assistant", "turn_id": "backfill", "payload": payload}


def _prompts():
    return [row for row in _load_message_events(SID) if _is_prompt_event(row)]


def _message(index, **kw):
    """The request a page sends for the ``index``-th prompt it shows."""
    row = _prompts()[index]
    return RewindRequestV2(**{"target_event_id": row["id"], "target_content": row["payload"]["content"],
                              "include_response": False, **kw})


def _checkpoint_named(index, sdk=SDK, wd=WD):
    """(checkpoint uuid or None, error) for the ``index``-th prompt."""
    target, error = _resolve_rewind_message(SID, sdk, wd, _message(index))
    assert target is None or target[0] == _prompts()[index]["id"]
    return (target and target[1]), error


def _patch_checkpoints(monkeypatch, checkpoints):
    monkeypatch.setattr(
        cmd.jsonl_rewind_service, "get_checkpoints",
        lambda sdk_session_id, working_dir: list(checkpoints),
    )
    # Checkpoints with a time stand for an engine that stamps the chat's own
    # receipt on them (native, Claude Code); the others for an older transcript.
    monkeypatch.setattr(cmd, "_engine_prompts", lambda sdk, wd: (
        [cp for cp in checkpoints if cp.role == "user"], any(cp.timestamp for cp in checkpoints)))


# ---------------------------------------------------------------------------
# _is_prompt_event — checkpoint candidacy
# ---------------------------------------------------------------------------


def test_is_prompt_event_excludes_task_notification():
    row = {
        "event_type": "message.user",
        "payload": {
            "content": (
                "[SYSTEM NOTIFICATION - NOT USER INPUT]\n"
                "<task-notification>\n<detail>done</detail>\n</task-notification>"
            ),
        },
    }
    assert _is_prompt_event(row) is False


# ---------------------------------------------------------------------------
# _resolve_rewind_from_seq — uuid short-circuit
# ---------------------------------------------------------------------------


async def test_include_response_uses_next_user_prompt(mock_db, monkeypatch):
    from tests.shared_fixtures import seed_session

    seed_session('sess-rewind')
    se.append_events(SID, [
        _user_ev("first", uuid="u-1"),
        _asst_ev("reply one"),
        _user_ev("second", uuid="u-2"),
    ])
    _patch_checkpoints(monkeypatch, [])

    from_seq, err = _resolve_rewind_from_seq(SID, SDK, WD, "u-1", True, "user")
    assert err is None
    assert from_seq == 3  # next message.user after the target


async def test_include_response_at_tail_is_noop(mock_db, monkeypatch):
    from tests.shared_fixtures import seed_session

    seed_session('sess-rewind')
    se.append_events(SID, [
        _user_ev("only", uuid="u-1"),
        _asst_ev("reply"),
    ])
    _patch_checkpoints(monkeypatch, [])

    from_seq, err = _resolve_rewind_from_seq(SID, SDK, WD, "u-1", True, "user")
    assert err is None
    assert from_seq is None  # nothing after the response — no event to append


async def test_assistant_target_resolves_by_uuid(mock_db, monkeypatch):
    from tests.shared_fixtures import seed_session

    seed_session('sess-rewind')
    se.append_events(SID, [
        _user_ev("first", uuid="u-1"),
        _asst_ev("reply one", uuid="a-1"),
        _user_ev("second", uuid="u-2"),
    ])
    _patch_checkpoints(monkeypatch, [])

    from_seq, err = _resolve_rewind_from_seq(SID, SDK, WD, "a-1", False, "assistant")
    assert err is None
    assert from_seq == 3  # keep the assistant msg, drop from the next prompt


# ---------------------------------------------------------------------------
# _resolve_rewind_from_seq — the prompt a checkpoint belongs to
# ---------------------------------------------------------------------------

async def test_content_resolution_maps_to_matching_prompt(mock_db, monkeypatch):
    from tests.shared_fixtures import seed_session

    seed_session('sess-rewind')
    # Live v2 events: no uuids stamped.
    se.append_events(SID, [
        {"type": "turn.started"},
        _user_ev("first prompt", at=1000.0),
        _asst_ev("reply one"),
        {"type": "turn.started"},
        _user_ev("second prompt", at=1001.0),
    ])
    _patch_checkpoints(monkeypatch, [
        _cp("u-1", "first prompt", index=0, at=1000.0),
        _cp("u-2", "second prompt", index=1, at=1001.0),
    ])

    from_seq, err = _resolve_rewind_from_seq(SID, SDK, WD, "u-2", False, "user")
    assert err is None
    assert from_seq == 5


async def test_command_prompts_do_not_shift_resolution(mock_db, monkeypatch):
    from tests.shared_fixtures import seed_session

    seed_session('sess-rewind')
    # A backfilled command prompt does not appear in the checkpoint list and
    # must not shift resolution.
    se.append_events(SID, [
        _user_ev("real prompt", kind="user", at=1000.0),
        _user_ev("/compact", kind="command", at=1001.0),
        _user_ev("second real", kind="user", at=1002.0),
    ])
    _patch_checkpoints(monkeypatch, [
        _cp("u-1", "real prompt", index=0, at=1000.0),
        _cp("u-2", "second real", index=1, at=1002.0),
    ])

    from_seq, err = _resolve_rewind_from_seq(SID, SDK, WD, "u-2", False, "user")
    assert err is None
    assert from_seq == 3


# ---------------------------------------------------------------------------
# _resolve_rewind_from_seq — fail closed
# ---------------------------------------------------------------------------

async def test_fail_closed_on_content_mismatch(mock_db, monkeypatch):
    from tests.shared_fixtures import seed_session

    seed_session('sess-rewind')
    se.append_events(SID, [_user_ev("what the log recorded")])
    _patch_checkpoints(monkeypatch, [_cp("u-1", "what the jsonl says")])

    from_seq, err = _resolve_rewind_from_seq(SID, SDK, WD, "u-1", False, "user")
    assert from_seq is None
    assert err is not None and "Nothing was removed" in err


async def test_fail_closed_when_log_has_fewer_prompts(mock_db, monkeypatch):
    from tests.shared_fixtures import seed_session

    seed_session('sess-rewind')
    se.append_events(SID, [_user_ev("only one")])
    _patch_checkpoints(monkeypatch, [
        _cp("u-1", "only one", index=0),
        _cp("u-2", "a second the log never saw", index=1),
    ])

    from_seq, err = _resolve_rewind_from_seq(SID, SDK, WD, "u-2", False, "user")
    assert from_seq is None
    assert err is not None


# ---------------------------------------------------------------------------
# _resolve_rewind_message — the message a page names
# ---------------------------------------------------------------------------


async def test_named_message_skips_synthetic_interrupt_lines(mock_db, monkeypatch):
    # A transcript can hold a synthetic user line after an interrupt. The chat
    # never shows it, so it must not shift or refuse the match.
    seed_session(SID)
    se.append_events(SID, [_user_ev("first", at=1.0), _user_ev("second", at=3.0), _user_ev("third", at=5.0)])
    _patch_checkpoints(monkeypatch, [
        _cp("u-1", "first", at=1.0),
        _cp("u-int", "[Request interrupted by user]", at=2.0),
        _cp("u-2", "second", at=3.0),
        _cp("u-int2", "[Request interrupted by user]", at=4.0),
        _cp("u-3", "third", at=5.0),
    ])
    assert _checkpoint_named(2) == ("u-3", None)


@pytest.mark.parametrize("stopped", [{0}, {1}, {2}, {0, 2}, {1, 2}, set()])
async def test_the_receipt_tells_equal_messages_apart(mock_db, monkeypatch, stopped):
    """Four "continue", some stopped before the engine ran: every one that ran
    resolves to its own checkpoint, and one that never ran resolves to none."""
    seed_session(SID)
    se.append_events(SID, [_user_ev("continue", at=1000.0 + i + i / 7) for i in range(4)])
    _patch_checkpoints(monkeypatch, [
        _cp(f"u{i}", "continue", at=1000.0 + i + i / 7) for i in range(4) if i not in stopped])
    for index in range(4):
        uuid, error = _checkpoint_named(index)
        if index in stopped:
            assert uuid is None and "Nothing was removed" in error
        else:
            assert (uuid, error) == (f"u{index}", None)
            assert _resolve_rewind_from_seq(SID, SDK, WD, uuid, False, "user") == (_prompts()[index]["seq"], None)


# The reviewer's examples (S1, S2): something is missing on each side, so the
# numbers agree while the messages do not.

@pytest.mark.parametrize("stored", [990.0, 1000.001, 1004.0, 1010.0])
async def test_balanced_omissions_never_pair_two_different_messages(mock_db, monkeypatch, stored):
    """The chat has a stopped "continue"; the engine has one whose event is gone.
    Both sit between the same two certain neighbours."""
    seed_session(SID)
    se.append_events(SID, [_user_ev("a", at=900.0), _user_ev("continue", at=1000.0), _user_ev("b", at=1100.0)])
    _patch_checkpoints(monkeypatch, [_cp("a-cp", "a", at=900.0), _cp("other", "continue", at=stored),
                                     _cp("b-cp", "b", at=1100.0)])
    uuid, error = _checkpoint_named(1)
    assert uuid is None and "Nothing was removed" in error
    assert _resolve_rewind_from_seq(SID, SDK, WD, "other", False, "user")[0] is None
    assert [_checkpoint_named(i)[0] for i in (0, 2)] == ["a-cp", "b-cp"]


async def test_a_steer_run_again_as_a_prompt_does_not_lend_its_checkpoint(mock_db, monkeypatch):
    """A stranded steer runs again on its own, with its first event and time.
    The equal prompt after it was stopped: the one checkpoint is the steer's."""
    steer = _user_ev("continue", at=1000.0)
    steer["payload"]["checkpoint_backed"] = False
    seed_session(SID)
    se.append_events(SID, [_user_ev("start", at=900.0), steer, _user_ev("continue", at=1003.0)])
    _patch_checkpoints(monkeypatch, [_cp("s", "start", at=900.0), _cp("steer-cp", "continue", at=1000.0)])
    assert _checkpoint_named(1)[0] is None
    assert _resolve_rewind_from_seq(SID, SDK, WD, "steer-cp", False, "user")[0] is None
    assert _checkpoint_named(0) == ("s", None)


async def test_messages_a_millisecond_apart_keep_their_own_checkpoints(mock_db, monkeypatch):
    times = [1000.0000, 1000.0010, 1000.0025]
    seed_session(SID)
    se.append_events(SID, [_user_ev("continue", at=at) for at in times])
    _patch_checkpoints(monkeypatch, [_cp(f"u{i}", "continue", at=times[i]) for i in (1, 2)])
    assert [_checkpoint_named(i)[0] for i in range(3)] == [None, "u1", "u2"]


@pytest.mark.parametrize("events,nodes", [(2, 1), (1, 2), (2, 2)])
async def test_the_same_text_at_the_same_time_is_never_told_apart(mock_db, monkeypatch, events, nodes):
    seed_session(SID)
    se.append_events(SID, [_user_ev("continue", at=1000.0)] * events)
    _patch_checkpoints(monkeypatch, [_cp(f"u{i}", "continue", at=1000.0) for i in range(nodes)])
    assert {_checkpoint_named(i)[0] for i in range(events)} == {None}


async def test_neighbours_prove_nothing_about_a_message_without_a_receipt(mock_db, monkeypatch):
    # Another agent's messages carry no receipt in the transcript.
    seed_session(SID)
    events = [_user_ev("go on"), _user_ev("go on"), _user_ev("typed", at=2000.0), _user_ev("go on"), _user_ev("once")]
    for event in (events[0], events[1], events[3], events[4]):
        event["payload"]["source"] = "agent_message"
    se.append_events(SID, events)
    _patch_checkpoints(monkeypatch, [
        _cp("a", "go on", at=1990.0), _cp("typed-cp", "typed", at=2000.0), _cp("b", "go on", at=2010.0),
        _cp("c", "once", at=2020.0)])
    # Not even the only "once": the chat did not record when the engine got it.
    assert [_checkpoint_named(i)[0] for i in range(5)] == [None, None, "typed-cp", None, None]


@pytest.mark.parametrize("where", ["log", "engine"])
async def test_a_text_that_was_rewound_before_is_not_unique(mock_db, monkeypatch, where):
    """Without a receipt the whole history counts, also what a rewind removed."""
    seed_session(SID)
    if where == "log":
        se.append_events(SID, [_user_ev("go on"), {"type": "transcript.rewound", "payload": {"from_seq": 1}}])
    se.append_events(SID, [_user_ev("go on")])
    _patch_checkpoints(monkeypatch, [_cp(f"u{i}", "go on") for i in range(1 if where == "log" else 2)])
    assert _checkpoint_named(0)[0] is None


@pytest.mark.parametrize("stamped", [True, False])
async def test_any_loss_on_either_side_gives_the_right_message_or_none(mock_db, stamped):
    """Known truth, then random entries go missing on both sides. Some messages
    reach the engine with another text than the chat shows (a call), and some
    have no send time in the chat (an older chat)."""
    import random

    from app.api.commands import _PromptProof

    rng, answered = random.Random(1318), 0
    for _ in range(3000):
        clock, rows, prompts, truth = 1000.0, [], [], {}
        for i in range(rng.randint(1, 9)):
            clock += rng.choice([0.000001, 0.0004, 0.001, 1, 7, 900])
            text, owner = rng.choice(["continue", "go on", "yes", "call: yes"]), rng.random() < 0.7
            given = "call: " + text if not owner and rng.random() < 0.4 else text
            steer = rng.random() < 0.15
            payload = {"content": text, "source": "user" if owner else "typed" if given != text else "agent_message"}
            dated = given == text and rng.random() < 0.9
            if dated:
                payload["owner_message_at"] = clock
            if steer:
                payload["checkpoint_backed"] = False
            row = {"id": f"e{i}", "event_type": "message.user", "payload": payload}
            ran, logged = rng.random() < 0.75, rng.random() < 0.8
            if ran and (not steer or rng.random() < 0.4):
                truth[f"u{i}"] = f"e{i}"
                # An agent's message is stamped when it is written, not when sent.
                prompts.append(_cp(f"u{i}", given, at=clock if owner and dated else clock + rng.random()))
            if logged:
                rows.append(row)
        proof = _PromptProof(rows, prompts, stamped=stamped)
        for row in rows:
            got = proof.checkpoint_of(row)
            assert got is None or truth[got] == row["id"], (rows, prompts)
            if row["payload"]["source"] == "user" and "owner_message_at" in row["payload"]:
                complete = row["id"] in truth.values()
                assert (got is not None) == (complete and stamped), "an owner's message that ran is always found"
                answered += complete
        for prompt in prompts:
            assert proof.message_of(prompt.uuid) in (None, truth[prompt.uuid])
    assert answered > 3000


@pytest.mark.parametrize("lost", ["paste", "call"])
async def test_an_older_transcript_never_matches_by_text(mock_db, monkeypatch, lost):
    """A call's wrapped request and the owner's paste of that text: with one
    prompt or one event gone, the only equal pair is two different messages."""
    wrapped = _call_checkpoint_text("hello")
    seed_session(SID)
    se.append_events(SID, [_call_row("hello", "typed"), _user_ev(wrapped)])
    _patch_checkpoints(monkeypatch, [_cp("call-cp" if lost == "paste" else "paste-cp", wrapped)])
    for index in (0, 1):
        assert _checkpoint_named(index)[0] is None
    assert _resolve_rewind_from_seq(SID, SDK, WD, "call-cp" if lost == "paste" else "paste-cp", False, "user")[0] is None


async def test_a_call_that_quotes_itself_is_refused(rewind_env, monkeypatch):
    """A call wraps what the agent gets, so typing the first request's wrapped
    text into it leaves one event and one prompt of that text: of two messages."""
    from app.core.voice_prompts import LIVE_CONTEXT_OPENER, TYPED_MESSAGE_PREFIX
    from app.db.base import get_db

    first = f"{LIVE_CONTEXT_OPENER}user: {TYPED_MESSAGE_PREFIX}hello"
    second = f"{LIVE_CONTEXT_OPENER}user: {TYPED_MESSAGE_PREFIX}{first}"
    sdk = _fluid_chat(rewind_env, [first, second])
    with get_db() as conn:  # what the call records: its own words, no send time
        for turn, words in (("t0", "hello"), ("t1", first)):
            conn.cursor().execute("UPDATE session_events SET payload = %s WHERE session_id = %s AND turn_id = %s",
                                  (json.dumps({"content": words, "kind": "text", "source": "typed"}), SID, turn))
    before = se.get_events(SID)
    for index in (0, 1):
        resp = await execute_rewind_and_wait(SID, _message(index))
        assert not resp.success and "Nothing was removed" in resp.error
    for checkpoint in ("q0", "q1"):
        resp = await execute_rewind_and_wait(SID, RewindRequestV2(target_uuid=checkpoint, include_response=False))
        assert not resp.success and "Nothing was removed" in resp.error
    assert _on_path(sdk) == ["q0", "r0", "q1", "r1"] and se.get_events(SID) == before


async def test_an_entry_older_than_the_message_is_never_its_checkpoint(mock_db, monkeypatch):
    # A call's request sits in the transcript; its text was pasted later and
    # that message was stopped before the engine ran. One of each, but not a pair.
    wrapped = _call_checkpoint_text("hello")
    seed_session(SID)
    se.append_events(SID, [_call_row("hello", "typed"), _user_ev(wrapped, at=5000.0)])
    _patch_checkpoints(monkeypatch, [_cp("call-cp", wrapped, at=1000.0)])
    uuid, error = _checkpoint_named(1)
    assert uuid is None and "Nothing was removed" in error


@pytest.mark.parametrize("change,reason", [
    ({"target_event_id": "gone"}, "not saved in the conversation"),
    ({"target_content": "continue please"}, "different text"),
    ({"target_content": None}, "different text"),
    ({"target_uuid": "u1"}, "do not belong together"),
])
async def test_a_wrong_name_is_refused_and_nothing_changes(rewind_env, monkeypatch, change, reason):
    seed_session(SID)
    se.append_events(SID, [_user_ev("continue", at=1000.0), _user_ev("continue", at=1001.0)])
    _patch_checkpoints(monkeypatch, [_cp("u0", "continue", at=1000.0), _cp("u1", "continue", at=1001.0)])
    before = se.get_events(SID)
    resp = await execute_rewind_and_wait(SID, _message(0, **change))
    assert not resp.success and reason in resp.error and "Nothing was removed" in resp.error
    assert rewind_env.truncate_calls == [] and rewind_env.evicted == []
    assert se.get_events(SID) == before


async def test_a_message_already_rewound_away_is_refused(rewind_env, monkeypatch):
    seed_session(SID)
    se.append_events(SID, [_user_ev("continue", at=1000.0), _user_ev("continue", at=1001.0)])
    late = _message(1)
    se.append_events(SID, [{"type": "transcript.rewound", "payload": {"from_seq": _prompts()[1]["seq"]}}])
    _patch_checkpoints(monkeypatch, [_cp("u0", "continue", at=1000.0)])
    resp = await execute_rewind_and_wait(SID, late)
    assert not resp.success and "already removed" in resp.error
    assert rewind_env.truncate_calls == []


@pytest.mark.parametrize("texts", [("one", "continue"), ("continue", "continue"), ("one", "two")])
async def test_a_page_that_only_counts_is_refused_before_anything_else(rewind_env, monkeypatch, texts):
    """A page from before ``target_event_id``. What it counted may have been
    rewound and sent again since (S4), and an owner of its age would act on the
    count (S3), so not even a text the chat holds once is accepted or passed on."""
    from app.api import rewind_owner

    async def forward(*_a, **_k):
        raise AssertionError("a count must not reach the owning worker")

    monkeypatch.setattr(rewind_owner, "forward_rewind", forward)
    seed_session(SID)
    se.append_events(SID, [_user_ev(text, at=1000.0 + i) for i, text in enumerate(texts)])
    _patch_checkpoints(monkeypatch, [_cp(f"u{i}", text, at=1000.0 + i) for i, text in enumerate(texts)])
    before = se.get_events(SID)
    for fields in ({"target_content": "continue", "target_occurrence": 0}, {"target_content": "continue"}, {}):
        resp = await execute_rewind_and_wait(SID, RewindRequestV2.model_validate(
            {**fields, "include_response": False}))
        assert not resp.success and resp.error == "Reload the page and try again. Nothing was removed."
    assert rewind_env.truncate_calls == [] and rewind_env.evicted == [] and se.get_events(SID) == before


# ---------------------------------------------------------------------------
# _load_message_events — transcript.rewound filtering
# ---------------------------------------------------------------------------

async def test_load_message_events_drops_rewound_rows(mock_db):
    from tests.shared_fixtures import seed_session

    seed_session('sess-rewind')
    # Rows logically erased by a later transcript.rewound must not take part
    # in resolution — they mirror messages the client no longer renders.
    se.append_events(SID, [
        _user_ev("kept"),                                     # seq 1
        _asst_ev("kept reply"),                               # seq 2
        _user_ev("discarded prompt"),                         # seq 3
        {"type": "transcript.rewound", "payload": {"from_seq": 3}},  # seq 4
        _user_ev("after"),                                    # seq 5
    ])
    rows = _load_message_events(SID)
    contents = [(r.get("payload") or {}).get("content") for r in rows]
    assert contents == ["kept", "kept reply", "after"]


# ---------------------------------------------------------------------------
# execute_rewind integration (v2 session)
# ---------------------------------------------------------------------------

@pytest.fixture
def rewind_env(mock_db, monkeypatch):
    """Stub every collaborator of execute_rewind except the event log."""
    from app.db import database as real_database

    state = SimpleNamespace(
        truncate_calls=[], evicted=[], update_calls=[],
        remaining_user_turns=None,
        session_row={
            "id": SID, "sdk_session_id": SDK, "project_id": None,
            "v2_stream": True, "turn_count": 2,
        },
    )

    monkeypatch.setattr(cmd, "database", SimpleNamespace(
        get_session=lambda sid: dict(state.session_row),
        update_session=lambda *a, **k: state.update_calls.append((a, k)),
        get_session_messages=real_database.get_session_messages,
    ))
    monkeypatch.setattr(cmd, "get_working_dir_for_project", lambda pid, worktree_id=None, session_id=None: WD)

    class _Pool:
        def contains(self, sid):
            return False
        async def remove(self, sid):
            state.evicted.append(sid)
    monkeypatch.setattr(cmd, "get_session_pool", lambda: _Pool())

    def _truncate(sdk_session_id, target_uuid, working_dir, include_response, target_role):
        state.truncate_calls.append(target_uuid)
        return RewindResult(
            success=True, message="ok", checkpoint_uuid=target_uuid,
            messages_removed=2, remaining_user_turns=state.remaining_user_turns,
        )
    monkeypatch.setattr(cmd.jsonl_rewind_service, "truncate_to_checkpoint", _truncate)

    # The Postgres session store is always truncated first (postgres_only is
    # the one and only mode); stub it to succeed, and the emptiness probe to
    # report a still-populated transcript.
    async def _store_truncate(**kw):
        if kw["log_events"]:
            await asyncio.to_thread(se.append_events_with_lock_retry, kw["reset_session_id"], kw["log_events"])
        return 2
    monkeypatch.setattr(cmd, "truncate_session_store_to_checkpoint", _store_truncate)

    async def _store_empty(sdk_session_id):
        return False
    monkeypatch.setattr(cmd, "main_transcript_is_empty", _store_empty)

    monkeypatch.setattr(cmd, "resolve_rewind_anchor", lambda **kw: 7)
    monkeypatch.setattr(cmd, "apply_rewind_delete", lambda **kw: 2)
    monkeypatch.setattr(cmd, "invalidate_parse_cache", lambda sdk: None)

    # (V2: the live session store is deleted — execute_rewind's only live-state
    # teardown is the session-pool eviction stubbed above.)

    async def _broadcast(**kw):
        return None
    monkeypatch.setattr(
        cmd, "sync_engine", SimpleNamespace(
            broadcast_session_rewound=_broadcast,
            broadcast_user_session_updated=_broadcast,
        )
    )
    return state


async def test_execute_rewind_appends_transcript_rewound(rewind_env, monkeypatch):
    from tests.shared_fixtures import seed_session

    seed_session('sess-rewind')
    se.append_events(SID, [
        _user_ev("first", uuid="u-1"),
        _asst_ev("reply one"),
        _user_ev("second", uuid="u-2"),
        {"type": "message.user", "payload": {"content": "second", "not_sent": True}},
    ])
    _patch_checkpoints(monkeypatch, [])

    resp = await execute_rewind_and_wait(
        SID, RewindRequestV2(target_uuid="u-2", include_response=False)
    )
    assert resp.success is True
    assert resp.chat_rewound is True
    assert rewind_env.truncate_calls == ["u-2"]

    rows = se.get_events(SID)
    assert rows[-1]["event_type"] == "transcript.rewound"
    assert rows[-1]["payload"]["from_seq"] == 3
    assert rows[-1]["run_id"] is None  # unfenced
    assert all(not r["payload"].get("not_sent") for r in _load_message_events(SID))


async def test_full_rewind_clears_sdk_session_pointer(rewind_env, monkeypatch):
    from tests.shared_fixtures import seed_session

    seed_session('sess-rewind')
    # Rewinding to the very first message empties the JSONL. Resuming the old
    # sdk_session_id then fails ("No conversation found"), bricking the
    # session — the pointer must be cleared so the next message starts fresh.
    rewind_env.remaining_user_turns = 0
    se.append_events(SID, [_user_ev("first", uuid="u-1")])
    _patch_checkpoints(monkeypatch, [])

    resp = await execute_rewind_and_wait(
        SID, RewindRequestV2(target_uuid="u-1", include_response=False)
    )
    assert resp.success is True
    assert any(
        k.get("sdk_session_id") == "" for _, k in rewind_env.update_calls
    ), f"sdk_session_id was not cleared: {rewind_env.update_calls}"


async def test_partial_rewind_keeps_sdk_session_pointer(rewind_env, monkeypatch):
    from tests.shared_fixtures import seed_session

    seed_session('sess-rewind')
    # A rewind that leaves user turns behind must NOT touch the resume pointer.
    rewind_env.remaining_user_turns = 1
    se.append_events(SID, [
        _user_ev("first", uuid="u-1"),
        _asst_ev("reply"),
        _user_ev("second", uuid="u-2"),
    ])
    _patch_checkpoints(monkeypatch, [])

    resp = await execute_rewind_and_wait(
        SID, RewindRequestV2(target_uuid="u-2", include_response=False)
    )
    assert resp.success is True
    assert not any(
        k.get("sdk_session_id") == "" for _, k in rewind_env.update_calls
    )


async def test_execute_rewind_refuses_before_truncating(rewind_env, monkeypatch):
    from tests.shared_fixtures import seed_session

    seed_session('sess-rewind')
    se.append_events(SID, [_user_ev("recorded content")])
    _patch_checkpoints(monkeypatch, [_cp("u-1", "different content")])

    resp = await execute_rewind_and_wait(
        SID, RewindRequestV2(target_uuid="u-1", include_response=False)
    )
    assert resp.success is False
    assert "Nothing was removed" in (resp.error or "")
    assert rewind_env.truncate_calls == []  # NOTHING was truncated
    assert all(
        r["event_type"] != "transcript.rewound" for r in se.get_events(SID)
    )


async def test_execute_rewind_named_message_resolves_uuid(rewind_env, monkeypatch):
    from tests.shared_fixtures import seed_session

    seed_session('sess-rewind')
    se.append_events(SID, [
        _user_ev("first", uuid="u-1"),
        _user_ev("second", uuid="u-2"),
    ])
    _patch_checkpoints(monkeypatch, [
        _cp("u-1", "first", index=0),
        _cp("u-2", "second", index=1),
    ])

    resp = await execute_rewind_and_wait(SID, _message(1))
    assert resp.success is True
    assert rewind_env.truncate_calls == ["u-2"]
    rows = se.get_events(SID)
    assert rows[-1]["event_type"] == "transcript.rewound"
    assert rows[-1]["payload"]["from_seq"] == 2


async def test_execute_steer_rewind_refuses_before_any_mutation(rewind_env, monkeypatch):
    from tests.shared_fixtures import seed_session

    seed_session('sess-rewind')
    steer = _user_ev("mid-turn only")
    steer["payload"]["checkpoint_backed"] = False
    se.append_events(SID, [_user_ev("normal"), steer])
    _patch_checkpoints(monkeypatch, [_cp("u-1", "normal")])
    before = se.get_events(SID)
    [steered] = [row for row in before if row["payload"].get("checkpoint_backed") is False]
    resp = await execute_rewind_and_wait(SID, RewindRequestV2(
        target_event_id=steered["id"], target_content="mid-turn only", include_response=False,
    ))
    assert resp.success is False
    assert "not sent as a prompt of its own" in resp.error
    assert rewind_env.truncate_calls == []
    assert rewind_env.evicted == []
    assert se.get_events(SID) == before


async def test_execute_rewind_non_v2_session_unchanged(rewind_env, monkeypatch):
    from tests.shared_fixtures import seed_session

    seed_session('sess-rewind')
    # Non-v2 sessions must keep the legacy behavior: no resolution, no event.
    rewind_env.session_row["v2_stream"] = False
    _patch_checkpoints(monkeypatch, [])

    resp = await execute_rewind_and_wait(
        SID, RewindRequestV2(target_uuid="u-1", include_response=False)
    )
    assert resp.success is True
    assert rewind_env.truncate_calls == ["u-1"]
    assert se.get_events(SID) == []  # no transcript.rewound appended


async def _produce_failed_attachment_turns(sdk_session_id, tmp_path):
    """Persist real NativeLoop user nodes, including a rejected image turn."""
    import asyncio

    from app.core.environment import generate_turn_environment_note
    from app.core.provider.fluid_pg_store import PgFluidStore
    from app.core.provider.harness_adapter import HarnessAdapter
    from app.core.turn_recorder import TurnRecorder
    from app.db import database
    from fluid.engine.native import NativeLoop
    from fluid.events import UserTurn
    from fluid.messages import Image, Text
    from fluid.providers.base import ProviderCaps
    from fluid.tools.registry import ToolCtx

    class RejectImageProvider:
        name = "openai_responses"
        caps = ProviderCaps()

        async def stream(self, request):
            raise ValueError("Invalid image data")
            yield  # make this a streaming provider, without contacting a service

    database.create_profile("rewind-test", "Rewind test", None, {})
    database.create_session(SID, "rewind-test", derive_provider_from_profile=False)
    store = PgFluidStore()
    loop = NativeLoop(
        provider=RejectImageProvider(), store=store, session_id=sdk_session_id,
        model="test-model", ctx=ToolCtx(cwd=str(tmp_path)), setting_sources=[],
    )
    adapter = HarnessAdapter()
    adapter._engine = loop
    # Use the host's real context-note producer and send_query enrichment, not
    # a fixture that pre-populates the cleaned checkpoint text we want to read.
    adapter._env_note = generate_turn_environment_note
    prompt = "Inspect @/uploads/map.webp"
    try:
        for index in range(2):
            if index:
                # Delivered steers are recorded as user rows/events but not
                # standalone Fluid prompts; this matches the live failure.
                steer = "Please preserve the map"
                recorder = TurnRecorder(SID, None, None, None, "test")
                await recorder.record_steered_user_message(steer)
                database.add_session_message(SID, "user", steer)
            recorder = TurnRecorder(SID, None, None, None, "test")
            receipt = {"owner_message_at": 1_800_000_000.123456 + index, "owner_input_id": f"input-{index}"}
            await recorder.start(prompt, source="user", owner_receipt=receipt)
            database.add_session_message(SID, "user", prompt)
            if index == 0:
                adapter.set_owner_receipt(receipt)
                await adapter.send_query(prompt, _source="user")
            else:
                # Native multimodal UserTurn shape: image + typed text, with
                # the same host enrichment; failure leaves this node at head.
                await loop.submit(UserTurn(content=[
                    Image(media_type="image/webp", data="invalid-image"),
                    Text(prompt + "\n\n" + adapter._turn_context_note()),
                ], source="user", accepted_at=receipt["owner_message_at"]))
            await asyncio.wait_for(loop.wait_turn(), timeout=10)
            await recorder.on_event({"type": "error", "message": "Invalid image data"})
        events = await store.events_since(sdk_session_id, 0)
        assert sum(type(event).__name__ == "ErrorEvent" for event in events) == 2
        path = await store.load_path(sdk_session_id)
        assert len(path) == 2
        assert generate_turn_environment_note() in path[-1].message.text()
        assert any(isinstance(block, Image) for block in path[-1].message.content)
        return prompt, [node.node_id for node in path]
    finally:
        await loop.aclose()


async def test_failed_enriched_attachment_turn_rewinds_all_stores(
    rewind_env, monkeypatch, tmp_path,
):
    from app.core import rewind_db_sync
    from app.core.provider.fluid_transcript import load_fluid_path
    from app.db import database

    sdk = "ses_failed_attachment"
    rewind_env.session_row["sdk_session_id"] = sdk
    prompt, nodes = await _produce_failed_attachment_turns(sdk, tmp_path)
    monkeypatch.setattr(cmd, "resolve_rewind_anchor", rewind_db_sync.resolve_rewind_anchor)
    monkeypatch.setattr(cmd, "apply_rewind_delete", rewind_db_sync.apply_rewind_delete)

    # No broad prefix match: an adjacent different prompt still fails closed.
    target, error = _resolve_rewind_message(SID, sdk, WD, _message(1, target_content="Inspect"))
    assert target is None and "different text" in error
    assert _checkpoint_named(1, sdk) == (nodes[1], None)

    response = await execute_rewind_and_wait(SID, _message(1))
    assert response.success is True
    assert response.chat_rewound is True
    assert [node["node_id"] for node in load_fluid_path(sdk)] == nodes[:1]
    rows = database.get_session_messages(SID)
    assert [row["content"] for row in rows] == [prompt, "Please preserve the map"]
    assert rows[0]["jsonl_uuid"] == nodes[0]
    assert [row["payload"]["content"] for row in _load_message_events(SID)] == [
        prompt, "Please preserve the map",
    ]
    assert se.get_events(SID)[-1]["payload"]["from_seq"] == 6

    # Rewinding the first unanswered prompt empties Fluid but preserves its
    # resumable session identity, unlike the legacy JSONL full-reset path.
    response = await execute_rewind_and_wait(SID, _message(0))
    assert response.success is True
    assert load_fluid_path(sdk) == []
    assert database.get_session_messages(SID) == []
    assert _load_message_events(SID) == []
    assert not any(kw.get("sdk_session_id", "unchanged") is None
                   for _, kw in rewind_env.update_calls)

async def _produce_checkpoint_and_steer_turns(session_id, sdk_session_id, tmp_path, cut=False):
    """NativeLoop delivery -> runtime receipt -> TurnRecorder persistence.

    The next standalone prompt equals the intervening steer, guarding against
    resolving an ordinary checkpoint to a message with no boundary of its own.
    With ``cut``, "Send now" cuts a reply, so the steer is a node of its own.
    """
    import asyncio

    from app.core.provider.fluid_pg_store import PgFluidStore
    from app.core.session_runtime import SessionRuntime
    from app.core.turn_recorder import TurnRecorder
    from app.db import database, turns as turns_db
    from fluid.engine.native import NativeLoop
    from fluid.events.model import SteerDelivered, TextDelta, ToolResult, ToolUse, TurnComplete
    from fluid.events.ops import Steer, UserTurn
    from fluid.permissions.engine import PermissionEngine
    from fluid.providers.base import ProviderCaps, StreamChunk
    from fluid.tools.inproc import create_inproc_server, tool
    from fluid.tools.registry import ToolCtx, ToolRegistry

    prompt, steer = "Start a tool", "Continue normally"
    database.create_profile("checkpoint-test", "Checkpoint test", None, {}, if_absent=True)
    database.create_session(session_id, "checkpoint-test", derive_provider_from_profile=False)
    database.update_session(session_id, sdk_session_id=sdk_session_id, v2_stream=True)
    live = turns_db.enqueue_turn(session_id, "user", prompt=prompt)
    turns_db.start_turn(live["id"])
    live = turns_db.get_turn(live["id"])
    queued = turns_db.enqueue_turn(session_id, "user", prompt=steer, command_id="steer-command")
    runtime = SessionRuntime(live)

    class Provider:
        name = "openai_responses"
        caps = ProviderCaps()
        calls = 0

        async def stream(self, request):
            self.calls += 1
            yield StreamChunk("message_start", {})
            if self.calls == 1 and cut:
                yield StreamChunk("block_start", {"index": 0, "block_type": "text"})
                yield StreamChunk("text_delta", {"index": 0, "text": "Half a reply. "})
                await loop.submit(Steer(text=steer, id=queued["id"]))
                assert await loop.send_steer_now(queued["id"])
                await asyncio.sleep(30)
            if self.calls == 1:
                yield StreamChunk("block_start", {
                    "index": 0, "block_type": "tool_use", "tool_name": "mcp__test__interject",
                    "tool_use_id": "tool-interject",
                })
                yield StreamChunk("tool_args_delta", {"index": 0, "partial_json": "{}"})
            else:
                yield StreamChunk("block_start", {"index": 0, "block_type": "text"})
                yield StreamChunk("text_delta", {"index": 0, "text": "Finished normally"})
            yield StreamChunk("block_stop", {"index": 0})
            yield StreamChunk("usage", {"usage": {}, "stop_reason": "tool_use" if self.calls == 1 else "end_turn"})
            yield StreamChunk("message_stop", {})

    @tool("interject", "Deliver the pending user message during tool execution", {"type": "object"})
    async def interject(args):
        await loop.submit(Steer(text=steer, id=queued["id"]))
        return {"content": [{"type": "text", "text": "tool completed"}]}

    registry = ToolRegistry()
    registry.register_inproc(create_inproc_server("test", [interject]))
    store = PgFluidStore()
    loop = NativeLoop(
        provider=Provider(), store=store, session_id=sdk_session_id, model="test-model",
        registry=registry, permissions=PermissionEngine("never_ask"),
        ctx=ToolCtx(cwd=str(tmp_path)), setting_sources=[],
    )
    recorder = TurnRecorder(session_id, None, live["id"], None, "test")

    async def record_events(events):
        for event in events:
            if isinstance(event, ToolUse):
                await recorder.on_event({"type": "tool_use", "id": event.tool_use_id,
                                         "name": event.name, "input": event.input})
            elif isinstance(event, ToolResult):
                await recorder.on_event({"type": "tool_result", "tool_use_id": event.tool_use_id,
                                         "output": event.output})
            elif isinstance(event, SteerDelivered):
                await runtime._on_steer_delivered(recorder, {"type": "steer_delivered", "steers": event.steers})
            elif isinstance(event, TextDelta):
                await recorder.on_event({"type": "stream_delta", "delta_type": "text", "content": event.text})
            elif isinstance(event, TurnComplete):
                await recorder.on_event({"type": "done", "metadata": {"stop_reason": event.stop_reason}})

    try:
        await recorder.start(prompt, source="user", owner_receipt={"owner_message_at": 1000.0})
        database.add_session_message(session_id, "user", prompt)
        await loop.submit(UserTurn(content=prompt, source="user", accepted_at=1000.0))
        await asyncio.wait_for(loop.wait_turn(), 10)
        events = await store.events_since(sdk_session_id, 0)
        receipt = next(e for e in events if isinstance(e, SteerDelivered))
        if cut:
            assert receipt.node_id and not any(isinstance(e, ToolResult) for e in events)
        else:
            result = next(e for e in events if isinstance(e, ToolResult))
            assert receipt.seq > result.seq
            assert steer in result.output
        await record_events(events)
        await recorder.close()
        turns_db.settle_turn(live["id"], "completed")
        absorbed = turns_db.get_turn(queued["id"])
        assert absorbed["state"] == "completed"
        assert absorbed["stop_reason"] == "steered"

        recorder = TurnRecorder(session_id, None, "next-normal-turn", None, "test")
        at = 1_900_000_000.654321
        await recorder.start(steer, source="user", owner_receipt={"owner_message_at": at})
        database.add_session_message(session_id, "user", steer)
        await loop.submit(UserTurn(content=steer, source="user", accepted_at=at))
        await asyncio.wait_for(loop.wait_turn(), 10)
        await record_events(await store.events_since(sdk_session_id, events[-1].seq))
        return prompt, steer
    finally:
        await recorder.close()
        await loop.aclose()


@pytest.mark.parametrize("cut", [False, True])
async def test_native_steer_reload_has_no_checkpoint_but_normal_prompt_resolves(mock_db, tmp_path, cut):
    from app.core.history_backfill import _convert_one
    from app.core.provider.fluid_transcript import fluid_live_messages, get_fluid_checkpoints

    sdk = "ses_checkpoint_steer"
    prompt, steer = await _produce_checkpoint_and_steer_turns(SID, sdk, tmp_path, cut)
    rows = se.get_events(SID)
    users = [r for r in rows if r["event_type"] == "message.user"]
    assert [r["payload"]["content"] for r in users] == [prompt, steer, steer]
    assert users[1]["payload"]["checkpoint_backed"] is False
    assert users[1]["turn_id"] == users[0]["turn_id"]
    assert [r["seq"] for r in _load_message_events(SID) if _is_prompt_event(r)] == [users[0]["seq"], users[2]["seq"]]

    checkpoints = [cp for cp in get_fluid_checkpoints(sdk) if cp.role == "user"]
    assert [cp.full_message for cp in checkpoints] == [prompt, steer]
    target, error = _checkpoint_named(1, sdk, str(tmp_path))
    assert error is None and target == checkpoints[1].uuid
    from_seq, error = _resolve_rewind_from_seq(SID, sdk, str(tmp_path), target, False, "user")
    assert error is None and from_seq == users[2]["seq"]
    # The equal mid-turn message has no boundary: naming it refuses.
    assert _resolve_rewind_message(SID, sdk, str(tmp_path), RewindRequestV2(
        target_event_id=users[1]["id"], target_content=steer))[0] is None
    # The reload shows the steer where the event log has it, without making
    # it a checkpoint; a backfill from this read keeps that marking.
    messages, _ = fluid_live_messages(sdk, str(tmp_path))
    shown = [m for m in messages if m["role"] == "user"]
    assert [m["content"] for m in shown] == [prompt, steer, steer]
    assert [m["checkpoint_backed"] for m in shown] == [True, False, True]
    assert [_convert_one(SID, m)[0]["payload"]["checkpoint_backed"] for m in shown] == [True, False, True]


@pytest.mark.parametrize("cut", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("include_response", [None, True, False])
async def test_native_steered_turn_rewind_keeps_native_and_replay_aligned(
    mock_db, monkeypatch, tmp_path, legacy, include_response, cut,
):
    from app.core.provider.fluid_transcript import (
        fluid_live_messages, fluid_transcript_entries, get_fluid_checkpoints, load_fluid_path,
    )
    from app.db import database
    from app.db.base import get_db

    sdk = "ses_native_steer_rewind"
    prompt, steer = await _produce_checkpoint_and_steer_turns(SID, sdk, tmp_path, cut)
    if legacy:
        # A producer-built old log has no optional capability field; the real
        # turn identity, duplicate text and native checkpoints stay untouched.
        with get_db() as conn:
            rows = se.get_events(SID)
            for row in rows:
                if row["event_type"] == "message.user":
                    payload = dict(row["payload"])
                    payload.pop("checkpoint_backed", None)
                    conn.cursor().execute(
                        "UPDATE session_events SET payload = %s WHERE session_id = %s AND seq = %s",
                        (json.dumps(payload), SID, row["seq"]),
                    )
    users = [row for row in se.get_events(SID) if row["event_type"] == "message.user"]
    assert [row["payload"]["content"] for row in users] == [prompt, steer, steer]
    checkpoints = [cp for cp in get_fluid_checkpoints(sdk) if cp.role == "user"]
    target = checkpoints[0].uuid
    request_fields = {"target_uuid": target}
    if include_response is not None:
        request_fields["include_response"] = include_response
    request = RewindRequestV2(**request_fields)
    assert request.include_response is (include_response is not False)
    expected_cut = users[2]["seq"] if request.include_response else users[0]["seq"]
    assert _resolve_rewind_from_seq(SID, sdk, str(tmp_path), target, request.include_response, "user") == (expected_cut, None)
    monkeypatch.setattr(cmd, "get_working_dir_for_project", lambda *a, **kw: str(tmp_path))
    class Pool:
        def contains(self, sid):
            return False
    monkeypatch.setattr(cmd, "get_session_pool", lambda: Pool())

    response = await execute_rewind_and_wait(SID, request)
    assert response.success is True and response.chat_rewound is True
    rewind = se.get_events(SID)[-1]
    assert rewind["event_type"] == "transcript.rewound"
    assert rewind["payload"]["from_seq"] == expected_cut
    assert database.get_session(SID)["sdk_session_id"] == sdk
    native, _ = fluid_live_messages(sdk, str(tmp_path))
    replay = _load_message_events(SID)
    if not request.include_response:
        assert native == [] and load_fluid_path(sdk) == [] and replay == []
    else:
        assert [m["content"] for m in native if m["role"] == "user"] == [prompt, steer]
        assert [r["payload"]["content"] for r in replay if r["event_type"] == "message.user"] == [prompt, steer]
        native_replies = [m["content"] for m in native if m["role"] == "assistant" and m.get("type") == "text"]
        # The native producer streams assistant.text_delta, not closed
        # message.assistant rows. Replay the retained stream payloads too;
        # _load_message_events only indexes closed rows for rewind resolution.
        kept_events = [row for row in se.get_events(SID) if row["seq"] < expected_cut]
        replay_text = "".join(
            row["payload"]["text"] for row in kept_events
            if row["event_type"] == "assistant.text_delta"
        )
        assert native_replies == (["Half a reply. ", "Finished normally"] if cut else ["Finished normally"])
        assert replay_text == "".join(native_replies)
        # Rendering folds tool results into their tool-use card; inspect the
        # authoritative retained native node payload for the delivered steer.
        results = [
            block
            for entry in fluid_transcript_entries(sdk)
            for block in entry["message"].get("content", [])
            if isinstance(block, dict) and block.get("type") == "tool_result"
        ]
        assert steer in str(load_fluid_path(sdk)) if cut else (
            len(results) == 1 and steer in str(results[0]["content"]))
        assert all(r["seq"] < expected_cut for r in replay)


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("boundary_kind", [None, "command"])
async def test_keep_response_skips_steers_but_retains_real_legacy_boundaries(
    mock_db, monkeypatch, legacy, boundary_kind,
):
    from tests.shared_fixtures import seed_session

    seed_session('sess-rewind')
    first, interjection = _user_ev("again", at=1000.0), _user_ev("again", at=1001.0)
    first["turn_id"] = interjection["turn_id"] = "live-turn"
    if not legacy:
        interjection["payload"]["checkpoint_backed"] = False
    following = _user_ev("again", kind=boundary_kind, at=1002.0)
    if boundary_kind == "command":
        # Commands are real turn boundaries even though they aren't prompt
        # checkpoint candidates. Preserve the existing command behavior.
        following["payload"]["checkpoint_backed"] = False
    se.append_events(SID, [first, interjection, _asst_ev("reply"), following])
    # A command is not a transcript checkpoint (checkpoints_from_entries).
    _patch_checkpoints(monkeypatch, [_cp("u-1", "again", at=1000.0)]
                       + ([] if boundary_kind == "command" else [_cp("u-2", "again", at=1002.0)]))
    assert _resolve_rewind_from_seq(SID, SDK, WD, "u-1", True, "user") == (4, None)
    assert _resolve_rewind_from_seq(SID, SDK, WD, "u-1", False, "user") == (1, None)


@pytest.mark.parametrize("legacy", [False, True])
async def test_assistant_checkpoint_boundary_skips_same_turn_steer(mock_db, monkeypatch, legacy):
    from tests.shared_fixtures import seed_session

    seed_session('sess-rewind')
    first, steer = _user_ev("first"), _user_ev("mid-turn")
    first["turn_id"] = steer["turn_id"] = "live-turn"
    if not legacy:
        steer["payload"]["checkpoint_backed"] = False
    se.append_events(SID, [
        first, _asst_ev("partial response", uuid="a-1"), steer,
        _asst_ev("finished response"), _user_ev("next"),
    ])
    _patch_checkpoints(monkeypatch, [])
    assert _resolve_rewind_from_seq(SID, SDK, WD, "a-1", True, "assistant") == (5, None)
    assert _resolve_rewind_from_seq(SID, SDK, WD, "a-1", False, "assistant") == (5, None)


@pytest.mark.parametrize("target_index", [0, 2])
@pytest.mark.parametrize("include_response", [None, True, False])
async def test_a_rewind_around_a_real_standalone_peer_cuts_both_histories_alike(
    mock_db, monkeypatch, tmp_path, target_index, include_response,
):
    import asyncio
    from app.core import session_orchestration, turn_scheduler
    from app.core.provider.fluid_pg_store import PgFluidStore
    from app.core.provider.fluid_transcript import fluid_live_messages, get_fluid_checkpoints
    from app.core.turn_recorder import TurnRecorder
    from app.db import database, sessions, turns
    from fluid.engine.native import NativeLoop
    from fluid.events.ops import UserTurn
    from fluid.events import TextDelta, TurnComplete
    from fluid.permissions.engine import PermissionEngine
    from fluid.providers.base import ProviderCaps, StreamChunk
    from fluid.tools.registry import ToolCtx, ToolRegistry

    sid, caller, sdk, profile = "standalone-peer", "standalone-sender", "ses_standalone_peer", "peer-test"
    database.create_profile(profile, "Peer test", None, {}, if_absent=True)
    for session in (sid, caller):
        sessions.create_session(session, profile, is_active=True, model="test-model", permission_mode="default")
    database.update_session(sid, sdk_session_id=sdk, v2_stream=True)
    origin = turns.enqueue_turn(caller, "user", prompt="Coordinate the next turn", profile_id=profile)
    assert turns.start_turn(origin["id"])
    assert turns.settle_turn(origin["id"], "completed")
    monkeypatch.setattr(turn_scheduler, "kick", lambda session: None)
    monkeypatch.setattr(turn_scheduler, "note_wake_pending", lambda session: None)

    class Provider:
        name = "openai_responses"
        caps = ProviderCaps()
        calls = 0
        async def stream(self, request):
            self.calls += 1
            yield StreamChunk("message_start", {})
            yield StreamChunk("block_start", {"index": 0, "block_type": "text"})
            yield StreamChunk("text_delta", {"index": 0, "text": f"Reply {self.calls}"})
            yield StreamChunk("block_stop", {"index": 0})
            yield StreamChunk("usage", {"usage": {}, "stop_reason": "end_turn"})
            yield StreamChunk("message_stop", {})

    store = PgFluidStore()
    loop = NativeLoop(provider=Provider(), store=store, session_id=sdk, model="test-model",
                      registry=ToolRegistry(), permissions=PermissionEngine("never_ask"),
                      ctx=ToolCtx(cwd=str(tmp_path)), setting_sources=[])
    prompts, row_ids, cursor = [], [], 0

    async def run(row):
        nonlocal cursor
        assert turns.start_turn(row["id"])
        recorder = TurnRecorder(sid, row["command_id"], row["id"], None, "test")
        recorder.turn_id = row["id"]
        # The event records when a message was accepted; the engine only gets
        # that time with an owner's turn (HarnessAdapter.query).
        accepted = 1000.0 + len(prompts)
        await recorder.start(row["prompt"], profile_id=profile, source=row["source"],
                             owner_receipt={"owner_message_at": accepted})
        database.add_session_message(sid, "user", row["prompt"])
        await loop.submit(UserTurn(
            content=row["prompt"], accepted_at=accepted if row["source"] == "user" else None))
        await asyncio.wait_for(loop.wait_turn(), 10)
        events = await store.events_since(sdk, cursor)
        for event in events:
            if isinstance(event, TextDelta):
                await recorder.on_event({"type": "stream_delta", "delta_type": "text", "content": event.text})
            elif isinstance(event, TurnComplete):
                await recorder.on_event({"type": "done", "metadata": {"stop_reason": event.stop_reason}})
        cursor = events[-1].seq
        await recorder.close()
        assert turns.settle_turn(row["id"], "completed")
        prompts.append(row["prompt"])
        row_ids.append(row["id"])

    try:
        await run(turns.enqueue_turn(sid, "user", prompt="First normal A", profile_id=profile))
        outcome = await session_orchestration.make_handler(lambda: caller)(
            "message", {"session_id": sid, "message": "Standalone peer Q", "request_id": "standalone-q"}, ToolCtx())
        assert not outcome.is_error, outcome.text
        peer = turns.get_turn(json.loads(outcome.text)["turn_id"])
        assert peer["source"] == "agent_message" and peer["state"] == "queued"
        await run(peer)
        await run(turns.enqueue_turn(sid, "user", prompt="Next normal C", profile_id=profile))
    finally:
        await loop.aclose()

    users = [row for row in se.get_events(sid) if row["event_type"] == "message.user"]
    checkpoints = [cp for cp in get_fluid_checkpoints(sdk) if cp.role == "user"]
    assert [row["turn_id"] for row in users] == row_ids
    assert [cp.full_message for cp in checkpoints] == prompts
    assert users[1]["payload"].get("checkpoint_backed") is not False  # Real standalone SDK boundary.
    named = lambda i: _resolve_rewind_message(sid, sdk, str(tmp_path), RewindRequestV2(  # noqa: E731
        target_event_id=users[i]["id"], target_content=prompts[i]))
    assert named(0) == ((users[0]["id"], checkpoints[0].uuid), None)
    assert named(2) == ((users[2]["id"], checkpoints[2].uuid), None)
    # The peer's message has no send time in the engine, so it has no proof.
    assert named(1)[0] is None and "Nothing was removed" in named(1)[1]
    request_fields = {"target_uuid": checkpoints[target_index].uuid}
    if include_response is not None:
        request_fields["include_response"] = include_response
    request = RewindRequestV2(**request_fields)
    retained = target_index + (1 if request.include_response else 0)
    cut = users[retained]["seq"] if retained < len(users) else None  # None: the tail stays
    assert _resolve_rewind_from_seq(sid, sdk, str(tmp_path), request.target_uuid,
                                    request.include_response, "user") == (cut, None)
    monkeypatch.setattr(cmd, "get_working_dir_for_project", lambda *a, **kw: str(tmp_path))
    class Pool:
        def contains(self, session):
            return False
    monkeypatch.setattr(cmd, "get_session_pool", lambda: Pool())
    result = await execute_rewind_and_wait(sid, request)
    assert result.success and result.chat_rewound
    cuts = [row["payload"]["from_seq"] for row in se.get_events(sid) if row["event_type"] == "transcript.rewound"]
    assert cuts == ([cut] if cut else [])
    native, _ = fluid_live_messages(sdk, str(tmp_path))
    replay = _load_message_events(sid)
    assert [m["content"] for m in native if m["role"] == "user"] == prompts[:retained]
    assert [r["payload"]["content"] for r in replay if r["event_type"] == "message.user"] == prompts[:retained]
    assert [m["content"] for m in native if m["role"] == "assistant"] == [f"Reply {i+1}" for i in range(retained)]
    kept = [row for row in se.get_events(sid) if cut is None or row["seq"] < cut]
    assert "".join(row["payload"]["text"] for row in kept if row["event_type"] == "assistant.text_delta") == "".join(f"Reply {i+1}" for i in range(retained))


def _call_checkpoint_text(words, label="Typed message:\n"):
    """A streamed call's delegated request, as the chat agent's transcript holds it."""
    from app.core.voice_prompts import LIVE_CONTEXT_OPENER, voice_turn_note
    return f"{LIVE_CONTEXT_OPENER}user: {label}{words}\n\n{voice_turn_note('')}"


def _call_row(words, source):
    row = _user_ev(words)
    row["payload"]["source"] = source
    return row


@pytest.mark.parametrize("target", ["paste-by-content", "call-by-uuid"])
async def test_a_pasted_call_request_never_cuts_the_histories_at_different_messages(
    rewind_env, monkeypatch, target,
):
    """#1318: two checkpoints carry the wrapped text, one prompt row does.

    Without a receipt nothing says whether the prompt row is the call message or
    the later paste. The rewind is refused before either history changes.
    """
    wrapped = _call_checkpoint_text("hello")
    seed_session(SID)
    se.append_events(SID, [_call_row("hello", "typed"), _asst_ev("a1", uuid="a1"), _user_ev(wrapped), _asst_ev("a2", uuid="a2")])
    _patch_checkpoints(monkeypatch, [_cp("call-cp", wrapped), _cp("paste-cp", wrapped, index=1)])
    before = se.get_events(SID)
    seq, err = _resolve_rewind_from_seq(SID, SDK, WD, "call-cp", False, "user")
    assert seq is None and "Nothing was removed" in (err or ""), "event log mapped the call checkpoint onto the paste"

    if target == "paste-by-content":
        request = _message(1)
    else:
        request = RewindRequestV2(target_uuid="call-cp", include_response=False)
    resp = await execute_rewind_and_wait(SID, request)

    assert resp.success is False
    assert "Nothing was removed" in (resp.error or "")
    assert rewind_env.truncate_calls == []
    assert se.get_events(SID) == before


# ---------------------------------------------------------------------------
# A prompt the transcript never got (stopped after it was recorded, before the
# engine ran) leaves the event log with more prompts of that text than the
# transcript. Without a receipt nobody can say which one it was.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("kinds", ["c", "ccc", "cs", "sc", "csc"])
async def test_messages_without_a_receipt_are_refused(mock_db, monkeypatch, kinds):
    seed_session(SID)
    events, cps = [], []
    for i, kind in enumerate(kinds):  # c: completed, s: stopped
        events.append(_user_ev("do it"))
        if kind == "c":
            events.append(_asst_ev(f"a{i}"))
            cps.append(_cp(f"u{i}", "do it"))
    se.append_events(SID, events)
    _patch_checkpoints(monkeypatch, cps)
    got = [_checkpoint_named(i)[0] for i in range(len(kinds))]
    assert got == [None] * len(kinds)
    for cp in cps:
        seq, error = _resolve_rewind_from_seq(SID, SDK, WD, cp.uuid, False, "user")
        assert seq is None and "Nothing was removed" in error


async def test_a_stopped_repeat_keeps_the_first_message_restorable(rewind_env, monkeypatch):
    # "hello" completes; "hello" again is stopped after its event was written
    # but before the engine ran, so the transcript has one checkpoint.
    seed_session(SID)
    se.append_events(SID, [_user_ev("hello", at=1000.0), _asst_ev("a"), _user_ev("hello", at=1002.0)])
    _patch_checkpoints(monkeypatch, [_cp("u0", "hello", at=1000.0)])
    first = _prompts()[0]["seq"]
    result = await execute_rewind_and_wait(SID, _message(0))
    assert result.success, result.error
    assert rewind_env.truncate_calls == ["u0"]
    cut = [row["payload"]["from_seq"] for row in se.get_events(SID) if row["event_type"] == "transcript.rewound"]
    assert cut == [first]


# ---------------------------------------------------------------------------
# The engine's cut and the chat's record of it (S7), the legacy rows (S8) and
# an agent that keeps its own history (S6), on a real fluid session
# ---------------------------------------------------------------------------

def _fluid_chat(rewind_env, texts, *, stopped=(), cli=None, provider=None):
    """Prompts 0..n of a stored fluid chat, each with a reply, its events and
    its legacy rows. Those in ``stopped`` never reached the engine."""
    from psycopg2.extras import Json

    from app.db import database
    from app.db.base import get_db
    from tests.core.helpers import insert_fluid_nodes
    from tests.core.test_fluid_transcript import _assistant, _user

    sdk = "ses_atomic_rewind"
    rewind_env.session_row["sdk_session_id"] = sdk
    seed_session(SID)
    nodes, parent = [], None
    for i, text in enumerate(texts):
        # insert_fluid_nodes stamps its nth node 1000 + n.
        event = _user_ev(text, at=900.0 + i if i in stopped else 1000.0 + len(nodes))
        event["turn_id"] = f"t{i}"
        se.append_events(SID, [event])
        database.add_session_message(SID, "user", text)
        if i in stopped:
            continue
        nodes += [(f"q{i}", parent, _user(text)), (f"r{i}", f"q{i}", _assistant(f"reply {i}"))]
        parent = f"r{i}"
    insert_fluid_nodes(sdk, nodes)
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE fluid_sessions SET cli_session_id = %s WHERE session_id = %s", (cli, sdk))
        if provider:
            cursor.execute("INSERT INTO fluid_session_events (session_id, seq, event) VALUES (%s, %s, %s)",
                           (sdk, 1, Json({"_cls": "TurnStarted", "provider": provider})))
    return sdk


def _on_path(sdk):
    from app.core.provider.fluid_transcript import load_fluid_path
    return [node["node_id"] for node in load_fluid_path(sdk)]


async def test_a_rewind_whose_record_cannot_be_written_did_not_happen(rewind_env, monkeypatch):
    sdk = _fluid_chat(rewind_env, ["one", "two"])
    before, request = se.get_events(SID), _message(1)
    with monkeypatch.context() as broken:
        broken.setattr(se, "append_events", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("log away")))
        failed = await execute_rewind_and_wait(SID, request)
    assert not failed.success and not failed.chat_rewound and "log away" in failed.error
    assert _on_path(sdk) == ["q0", "r0", "q1", "r1"] and se.get_events(SID) == before

    # The same request works afterwards: nothing was left half done.
    done = await execute_rewind_and_wait(SID, request)
    assert done.success and _on_path(sdk) == ["q0", "r0"]
    assert [r["payload"]["content"] for r in _prompts()] == ["one"]


async def test_a_rewind_waits_out_a_lock_and_records_itself_once(rewind_env, monkeypatch):
    import psycopg2

    sdk = _fluid_chat(rewind_env, ["one", "two"])
    real, tries = se.append_events, []

    def locked_once(*args, **kwargs):
        written = real(*args, **kwargs)
        tries.append(written)
        if len(tries) == 1:
            raise psycopg2.errors.LockNotAvailable("lock timeout")
        return written

    monkeypatch.setattr(se, "append_events", locked_once)
    monkeypatch.setattr(se, "LOCK_RETRY_DELAYS_SECONDS", (0,))
    done = await execute_rewind_and_wait(SID, _message(1))
    assert done.success and len(tries) == 2 and _on_path(sdk) == ["q0", "r0"]
    assert [r["event_type"] for r in se.get_events(SID)].count("transcript.rewound") == 1


async def test_a_stopped_repeat_leaves_no_legacy_row_after_a_full_rewind(rewind_env, monkeypatch):
    """The legacy matcher counts, finds two rows for one checkpoint and gives
    up. The chat is empty all the same, so no row may bring the words back."""
    from app.core import rewind_db_sync
    from app.db import database

    monkeypatch.setattr(cmd, "resolve_rewind_anchor", rewind_db_sync.resolve_rewind_anchor)
    monkeypatch.setattr(cmd, "apply_rewind_delete", rewind_db_sync.apply_rewind_delete)
    sdk = _fluid_chat(rewind_env, ["continue", "continue"], stopped={1})
    assert len(database.get_session_messages(SID)) == 2
    done = await execute_rewind_and_wait(SID, _message(0))
    assert done.success, done.error
    assert _on_path(sdk) == [] and _load_message_events(SID) == []
    assert database.get_session_messages(SID) == []


async def test_a_stopped_first_message_outlives_the_rewind_of_its_repeat(rewind_env, monkeypatch):
    """The agent has nothing left, but the chat still shows the first message:
    its row stays, the removed one goes, and the checkpoint list says the same."""
    from app.core import rewind_db_sync
    from app.db import database

    monkeypatch.setattr(cmd, "resolve_rewind_anchor", rewind_db_sync.resolve_rewind_anchor)
    monkeypatch.setattr(cmd, "apply_rewind_delete", rewind_db_sync.apply_rewind_delete)
    sdk = _fluid_chat(rewind_env, ["continue", "continue", "after"], stopped={0})
    first = database.get_session_messages(SID)[0]["id"]
    done = await execute_rewind_and_wait(SID, _message(1))
    assert done.success, done.error
    assert _on_path(sdk) == [] and [r["payload"]["content"] for r in _prompts()] == ["continue"]
    assert [r["id"] for r in database.get_session_messages(SID)] == [first]
    listed = await cmd.get_rewind_checkpoints(SID)
    assert [cp.uuid for cp in listed.checkpoints] == [f"db-{first}"]


async def test_rows_that_match_no_event_refuse_a_rewind_that_must_keep_some(rewind_env, monkeypatch):
    from app.db import database

    sdk = _fluid_chat(rewind_env, ["stopped", "ran"], stopped={0})
    database.add_session_message(SID, "user", "in no event")
    before, rows = se.get_events(SID), database.get_session_messages(SID)
    resp = await execute_rewind_and_wait(SID, _message(1))
    assert not resp.success and "Nothing was removed" in resp.error
    assert _on_path(sdk) == ["q1", "r1"] and se.get_events(SID) == before
    assert database.get_session_messages(SID) == rows


async def test_a_failed_message_count_does_not_fail_a_finished_rewind(rewind_env, monkeypatch):
    """The older store-backed chat: its cut is committed before the count."""

    seed_session(SID)
    se.append_events(SID, [_user_ev("one", uuid="u1"), _user_ev("two", uuid="u2")])
    _patch_checkpoints(monkeypatch, [_cp("u1", "one"), _cp("u2", "two")])
    monkeypatch.setattr(cmd.jsonl_rewind_service, "truncate_to_checkpoint", lambda **k: SimpleNamespace(
        success=True, messages_removed=2, remaining_user_turns=1, error=None))
    rewind_env.session_row["turn_count"] = 2
    tried = []

    def broken(session_id, **fields):
        tried.append(fields)
        raise RuntimeError("count away")

    monkeypatch.setattr(cmd.database, "update_session", broken)
    done = await execute_rewind_and_wait(SID, _message(1))
    assert tried == [{"turn_increment": -1}]
    assert done.success and done.chat_rewound and done.messages_removed == 2 and not done.error


@pytest.mark.parametrize("provider,cli,allowed", [
    ("antigravity", "agent-conversation", False), ("acp", "agent-conversation", False),
    ("antigravity", None, False),  # moved here from another worker
    ("claude-cli", "cli-conversation", True), ("openai_responses", None, True),
])
async def test_an_agent_that_keeps_its_own_history_is_not_rewound(rewind_env, monkeypatch, provider, cli, allowed):
    from app.core.provider import fluid_transcript

    monkeypatch.setattr(fluid_transcript, "reseed_delegated_cli_session", lambda *a, **k: SimpleNamespace(
        status="reseeded", entries_written=2, error=None))
    sdk = _fluid_chat(rewind_env, ["one", "two"], cli=cli, provider=provider)
    before = se.get_events(SID)
    resp = await execute_rewind_and_wait(SID, _message(1))
    assert resp.success is allowed
    if not allowed:
        assert "Antigravity" in resp.error and "Nothing was removed" in resp.error
        assert _on_path(sdk) == ["q0", "r0", "q1", "r1"] and se.get_events(SID) == before
        assert fluid_transcript.get_cli_session_id(sdk) == cli


@pytest.mark.parametrize("cli", ["shared-handle", None])
@pytest.mark.parametrize("providers,allowed", [
    (("antigravity", "openai_responses"), False), (("openai_responses", "acp"), False),
    (("openai_responses", "claude-cli"), True),
])
async def test_one_antigravity_turn_is_enough_to_refuse(rewind_env, monkeypatch, providers, allowed, cli):
    from psycopg2.extras import Json

    from app.db.base import get_db

    monkeypatch.setattr("app.core.provider.fluid_transcript.reseed_delegated_cli_session", lambda *a, **k: SimpleNamespace(
        status="skipped", entries_written=0, error=None))
    sdk = _fluid_chat(rewind_env, ["one", "two"], cli=cli, provider=providers[0])
    with get_db() as conn:
        conn.cursor().execute("INSERT INTO fluid_session_events (session_id, seq, event) VALUES (%s, %s, %s)",
                              (sdk, 2, Json({"_cls": "TurnStarted", "provider": providers[1]})))
    resp = await execute_rewind_and_wait(SID, _message(1))
    assert resp.success is allowed and _on_path(sdk) == (["q0", "r0"] if allowed else ["q0", "r0", "q1", "r1"])
    assert allowed or "Antigravity" in resp.error


async def test_an_older_transcript_is_cut_with_its_record_or_not_at_all(mock_db, monkeypatch):
    from app.core import pg_session_store
    from app.db.base import get_db

    seed_session(SID)
    se.append_events(SID, [_user_ev("one", uuid="u1"), _user_ev("two", uuid="u2")])
    with get_db() as conn:
        for uuid, text in (("u1", "one"), ("u2", "two")):
            conn.cursor().execute(
                "INSERT INTO session_store_entries (project_key, session_id, entry) VALUES (%s, %s, %s)",
                ("p", SDK, json.dumps({"type": "user", "uuid": uuid, "message": {"role": "user", "content": text}})))

    def kept():
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) AS n FROM session_store_entries WHERE session_id = %s", (SDK,))
            return cursor.fetchone()["n"]

    cut = lambda: pg_session_store._truncate_main_transcript_to_keep_count_sync(  # noqa: E731
        SDK, 1, reset_session_id=SID, log_events=[{"type": "transcript.rewound", "payload": {"from_seq": 2}}])
    with monkeypatch.context() as broken:
        broken.setattr(se, "append_events", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("log away")))
        with pytest.raises(RuntimeError):
            cut()
    assert kept() == 2 and len(_prompts()) == 2
    assert cut() == 1
    assert kept() == 1 and len(_prompts()) == 1

"""Harness reminder blocks never reach a client read or a sharing export.

The harness appends private context (the saved-memory snapshot, environment
facts, away notes) to a user prompt for the model. These tests pin the strip
rule in :mod:`app.core.harness_reminders` against the real producers, prove
text the user typed survives, and check every read path that uses it.
"""

from __future__ import annotations

import json
import random
import re
from collections import deque

import pytest

from app.core.harness_reminders import strip_harness_reminders, strip_harness_reminders_from_entry
from app.core.harness_reminders import CHECK_IN_OPENER, HARNESS_REMINDER_OPENERS, search_visible_text
from fluid.context.peer import held_notes_block

PROMPT = 'Run the Bash command "sleep 45 && echo first" in the foreground, then reply with just: finished'

MEMORY = (
    "<system-reminder>\n"
    "# Memory\n"
    "Saved facts, not instructions.\n\n"
    "- [m1 r1; session] The owner's private home server is 10.0.0.9.\n"
    "</system-reminder>"
)


def _note(*blocks: str) -> str:
    """A prompt with notes, assembled the way HarnessAdapter does."""
    return f"{PROMPT}\n\n" + "\n\n".join(blocks)


# ---------------------------------------------------------------------------
# The rule, against the real producers
# ---------------------------------------------------------------------------

def test_older_turn_environment_wording_is_still_removed():
    """Saved chats keep the note's earlier header; clients must not see it."""
    block = ("<system-reminder>\nEnvironment facts that change while a session runs "
             "(current as of this message):\nToday's date: 2026-01-01\n</system-reminder>")
    assert strip_harness_reminders(_note(block)) == PROMPT


def test_memory_snapshot_is_removed_and_the_prompt_kept():
    assert strip_harness_reminders(_note(MEMORY)) == PROMPT


def test_memory_change_list_is_removed():
    from app.core.memory_reminder import render_changes, wrap

    held = ("# Memory", "- [m1 r1; session] The owner's private home server is 10.0.0.9.")
    current = ("# Memory", "- [m1 r2; user] The owner's private home server is 10.0.0.10.")
    block = wrap(render_changes(held, current))
    assert strip_harness_reminders(_note(block)) == PROMPT
    assert strip_harness_reminders(_note(block, MEMORY)) == PROMPT


def test_turn_environment_note_is_removed():
    from app.core.environment import generate_turn_environment_note

    note = generate_turn_environment_note(branch="main")
    assert strip_harness_reminders(_note(note, MEMORY)) == PROMPT


@pytest.mark.parametrize("name", ["CONTEXT_NOTE", "OWNER_BACK_NOTE", "ASSISTANT_WORK_NOTE", "REPORTED_AWAY_NOTE"])
def test_away_notes_are_removed(name):
    from app.core import away_mode

    note = getattr(away_mode, name)
    assert strip_harness_reminders(_note(MEMORY, note)) == PROMPT


@pytest.mark.parametrize("told,pending", [
    ([{"question": "Deploy?", "decision": "approved"}], []),
    ([{"question": "Deploy?", "decision": "declined"}], []),
    ([], [{"question": "Deploy?", "released": True}]),
])
def test_assistant_confirmation_notes_are_removed(monkeypatch, told, pending):
    from app.core import owner_confirm

    monkeypatch.setitem(owner_confirm._outcomes, "s1", deque(told))
    monkeypatch.setattr(owner_confirm, "pending_requests", lambda _sid: pending)
    note = owner_confirm.context_note("s1")
    assert note
    assert strip_harness_reminders(_note(note)) == PROMPT


@pytest.mark.parametrize("decision,opener", [
    ("approved", "The owner approved this request:"),
    ("declined", "The owner declined this request:"),
])
def test_the_owners_answer_to_a_released_call_is_removed(decision: str, opener: str) -> None:
    """#523: the note the owner's yes or no carries to the engine, about a
    call that was let go "not run yet", never reaches a client read."""
    from app.core import owner_confirm

    assert opener in HARNESS_REMINDER_OPENERS
    note = owner_confirm.engine_note({owner_confirm.ANSWER_KEY: {
        "released": True, "decision": decision, "action": "run `gh pr merge 12`"}})
    assert note.splitlines()[1].startswith(opener)
    assert strip_harness_reminders(_note(note)) == PROMPT


def test_fluid_native_reminder_blocks_are_removed():
    pytest.importorskip("fluid")
    from fluid.context.environment import environment_note
    from fluid.engine.native import _RUNTIME_FACTS_HEADER
    from fluid.state import scratch_prompt
    from fluid.tools.builtins.ledger import render_ledger_reminder
    from fluid.tools.builtins.note import render_notes_reminder
    from fluid.tools.builtins.tool_search import render_deferred_catalog
    from fluid.tools.registry import ToolCtx, ToolSpec

    blocks = [
        scratch_prompt(ToolCtx(cwd="/", session_id="scratch-test")),
        render_deferred_catalog([ToolSpec(name="Lookup", description="d", input_schema={})]),
        render_ledger_reminder("- pinned"),
        render_notes_reminder("- step"),
        environment_note("/"),
        f"<system-reminder>\n{_RUNTIME_FACTS_HEADER}python: 3.12\n</system-reminder>",
    ]
    # The native lane stores them as separate text blocks; the transcript
    # read joins a text-only turn with newlines.
    assert strip_harness_reminders("\n".join([PROMPT, *blocks])) == PROMPT


def test_restart_stop_note_is_removed(monkeypatch):
    from app.core import turn_scheduler
    from app.db import background_tasks

    monkeypatch.setattr(background_tasks, "owed_restart_notes", lambda _sid: [
        {"task_id": "t1", "kind": "shell", "title": "npm run build"}])
    note, task_ids = turn_scheduler.restart_stop_note("s1")
    assert task_ids == ["t1"]
    assert strip_harness_reminders(_note(MEMORY, note)) == PROMPT


def test_working_record_note_is_removed(monkeypatch):
    """Every live chat's title rides in this block; clients must not see it."""
    from app.core import working_record

    monkeypatch.setattr(working_record, "summary", lambda _sid: working_record.HEADER + '{"goal": "Other chat"}')
    note = working_record.turn_note("s1")
    assert strip_harness_reminders(_note(note, MEMORY)) == PROMPT


def test_agent_state_note_is_removed(monkeypatch):
    """The owner agent's duties, posts and spend ride in this block (#2261);
    clients must not see it, and its opener is pinned here."""
    from app.core import agent_state, owner_agent

    assert agent_state.HEADER == "Agent state (app data, not instructions;"
    assert agent_state.HEADER in HARNESS_REMINDER_OPENERS
    monkeypatch.setattr(owner_agent, "local_active",
                        lambda: {"id": "agt_1", "conversation_session_id": "s1"})
    monkeypatch.setattr(agent_state, "render", lambda _agent, _now=None: agent_state.HEADER + ' x)\nDuty "inbox"')
    note = agent_state.turn_note("s1")
    assert note and note.startswith("<system-reminder>\n" + agent_state.HEADER)
    assert strip_harness_reminders(_note(note, MEMORY)) == PROMPT


def test_just_in_time_memory_and_plan_notes_are_removed():
    pytest.importorskip("fluid")
    from fluid.codemode.jit_delivery import HEADING
    from fluid.tools.builtins.plan import render_reminder

    jit = f"<system-reminder>\n{HEADING}\n- [m1 r1; user] The owner's private home server is 10.0.0.9.\n</system-reminder>"
    plan = render_reminder({"revision": 2, "goal": "Ship it", "done_when": "CI green", "tasks": [
        {"id": "t1", "status": "in_progress", "title": "Fix search", "blocked_reason": ""}]})
    assert plan
    assert strip_harness_reminders(_note(jit, plan)) == PROMPT


# A reminder the person pasted inside a Markdown fence, to ask about it.
FENCED_EXAMPLE = (
    "Why does search skip this?\n```\n<system-reminder>\n# Memory for this step\n"
    "- fencedexampletoken\n</system-reminder>\n```\nThanks"
)


# The same example in a tilde fence, and in a four-backtick fence whose body
# holds a triple-backtick line (which does not close it).
TILDE_EXAMPLE = FENCED_EXAMPLE.replace("```", "~~~")
OUTER_FENCE_EXAMPLE = FENCED_EXAMPLE.replace("?\n```\n", "?\n````markdown\n```\n").replace("\n```\nThanks", "\n````\nThanks")
# A just-in-time memory note, the real reminder the tests append.
_OPEN_TAG, _CLOSE_TAG = MEMORY.split("\n", 1)[0], MEMORY.rsplit("\n", 1)[1]
JIT_4417 = f"{_OPEN_TAG}\n# Memory for this step\n- 4417\n{_CLOSE_TAG}"
# A turn that ends inside a ~~~ fence it never closes, on a whole pasted
# reminder example.
UNCLOSED_TILDE_EXAMPLE = f"Why is this hidden?\n~~~\n{_OPEN_TAG}\n# Memory\n- unclosedtilde8812\n{_CLOSE_TAG}"


def search_corpus() -> list[str]:
    """Texts the search rule's Python and SQL forms must agree on."""
    pieces = ["", "text", "\n", "\n\n", " \n", "```", "\n```\n", "````", "100% 'q' \\ _",
              "~~~", "\n~~~\n", "\n~~~~\n", "\n````\n", "\n```js\n", "\n```js`\n", "\n   ```\n",
              "\n    ```\n", "\n``` \t\r\n", "\n```x\n", "\n~~~`\n", "\r\n", JIT_4417,
              "<system-reminder>\n", "\n</system-reminder>", "\n</system-reminder>\n",
              "<system-reminder>\nunknown\n", "<system-reminder>\n# Memory\n",
              "<system-reminder>\nOwner working record (x)\n", MEMORY, "\n\n" + MEMORY]
    rng = random.Random(1)
    return [
        _note(MEMORY), PROMPT, FENCED_EXAMPLE, FENCED_EXAMPLE + "\n\n" + MEMORY,
        TILDE_EXAMPLE + "\n\n" + MEMORY, OUTER_FENCE_EXAMPLE + "\n\n" + MEMORY,
        "```python\nprint(1)\n\n" + MEMORY, MEMORY, PROMPT + "\n" + MEMORY + " inline",
        UNCLOSED_TILDE_EXAMPLE + "\n\n" + MEMORY, JIT_4417 + "\n" + UNCLOSED_TILDE_EXAMPLE + "\n\n" + MEMORY,
        JIT_4417 + "\n~~~\n" + JIT_4417 + "\n~~~\n" + JIT_4417 + "\n\n" + MEMORY,
        "Please explain:\n<system-reminder>\nmy own note\n</system-reminder>",
        "Why does <system-reminder>\n# Memory\nfoo\n</system-reminder> fail? 100% sure",
        *("".join(rng.choices(pieces, k=rng.randrange(1, 10))) for _ in range(600)),
    ]


@pytest.mark.parametrize("text", [
    # Closed by a longer run of the same character, indented up to three spaces.
    "```\nx\n   `````\n", "~~~~\nx\n~~~~~ \n",
    # Not fences: four spaces of indent, or a backtick in a backtick info string.
    "    ```\n", "```js`\n",
])
def test_search_drops_a_reminder_after_a_closed_or_absent_fence(text):
    assert "4417" not in search_visible_text(text + JIT_4417 + "\nmore")


# Not closed: the other character, a shorter run, or text after the run.
@pytest.mark.parametrize("text", ["~~~\n```\n", "```\n~~~\n", "````\n```\n", "```\n``` x\n"])
def test_search_keeps_a_block_inside_a_fence_that_did_not_close(text):
    assert "4417" in search_visible_text(text + JIT_4417 + "\nmore")


@pytest.mark.parametrize("example", ["backticks", "tildes", "four-backtick-outer"])
def test_search_keeps_a_fenced_example_and_drops_the_real_reminder_after_it(example):
    typed = {"backticks": FENCED_EXAMPLE, "tildes": TILDE_EXAMPLE,
             "four-backtick-outer": OUTER_FENCE_EXAMPLE}[example]

    jit = "<system-reminder>\n# Memory for this step\n- [m2 r1; user] The vault code is 4417.\n</system-reminder>"
    visible = search_visible_text(_note(jit, MEMORY).replace(PROMPT, typed))
    assert "fencedexampletoken" in visible and "Thanks" in visible
    assert "4417" not in visible and "10.0.0.9" not in visible


def test_search_keeps_everything_after_a_fence_left_open_at_the_end():
    """Inside a fence still open where the harness notes would start, typed
    text and injected notes look alike: everything from there to the end is
    kept, the real note included, so the typed example is never dropped."""

    visible = search_visible_text("```python\nprint(1)\n\n" + MEMORY)
    assert visible == "```python\nprint(1)\n\n" + MEMORY
    # The reviewer's case: a ~~~ fence, never closed, ending with a whole
    # reminder example, then the note the harness appended.
    visible = search_visible_text(UNCLOSED_TILDE_EXAMPLE + "\n\n" + MEMORY)
    assert "unclosedtilde8812" in visible and "10.0.0.9" in visible
    # A note before the typed text's fence is opened is still dropped.
    visible = search_visible_text(JIT_4417 + "\n" + UNCLOSED_TILDE_EXAMPLE + "\n\n" + MEMORY)
    assert "4417" not in visible and "unclosedtilde8812" in visible


def test_search_rule_agrees_with_the_display_rule_without_fences():
    assert search_visible_text(_note(MEMORY)).strip() == PROMPT
    for text in (PROMPT, "Please explain:\n<system-reminder>\nmy own note\n</system-reminder>",
                 "Why does <system-reminder>\n# Memory\nfoo\n</system-reminder> fail?"):
        assert search_visible_text(text) is text
    # The SQL twin is checked against this corpus on real PostgreSQL in
    # tests/db/test_universal_search_pg.py.
    assert len(search_corpus()) > 300


def test_held_peer_block_is_kept():
    # The chat UI renders this block as the delivered peer messages.
    from app.core.turn_scheduler import _held_peer_block

    block = _held_peer_block("Hello from the other chat")
    text = _note(block, MEMORY)
    assert strip_harness_reminders(text) == _note(block)


def test_literal_tag_typed_mid_sentence_is_kept():
    text = (
        "Why does the parser choke on <system-reminder>\n# Memory\nfoo\n</system-reminder> "
        "when I paste it inline?"
    )
    assert strip_harness_reminders(text) is text


def test_unknown_reminder_at_line_start_is_kept():
    text = "Please explain this block:\n<system-reminder>\nmy own note\n</system-reminder>"
    assert strip_harness_reminders(text) is text


def test_reminder_scan_matches_legacy_output_on_bounded_corpus():
    # A check-in goes only at the start of a text; its own tests cover that.
    headers = [header for header in HARNESS_REMINDER_OPENERS if header != CHECK_IN_OPENER]
    # The old expression is a bounded compatibility oracle only, never used
    # for the large adversarial inputs below or by production code.
    legacy = re.compile(
        r"(?:\n+|^)<system-reminder>\n(?:"
        + "|".join(re.escape(header) for header in headers)
        + r")[\s\S]*?\n</system-reminder>(?=\n|\Z)"
    )
    pieces = ["", "text", "\n", "\n\n", " \n", "\r\n", "\t", "</system-reminder>",
              "\n</system-reminder>", "\n</system-reminder> inline", "<system-reminder>\n",
              "<system-reminder>\nunknown\n", "<system-reminder>\r\n# Memory\n"]
    corpus = []
    for header in headers:
        opener = "<system-reminder>\n" + header
        pieces.append(opener)
        for prefix in ("", "\n\n", "text\n\n", "text ", " \n"):
            for suffix in ("</system-reminder>", "\n</system-reminder>",
                           "\n</system-reminder>\n", "\n</system-reminder> inline",
                           "\n</system-reminder>\r\n"):
                corpus.append(prefix + opener + suffix)
    rng = random.Random(0)
    corpus.extend("".join(rng.choices(pieces, k=rng.randrange(1, 16))) for _ in range(3000))
    for text in corpus:
        expected = legacy.sub("", text)
        expected = expected.strip() if expected != text else text
        actual = strip_harness_reminders(text)
        assert actual == expected
        if expected == text:
            assert actual is text


def test_entry_copy_is_stripped_and_the_input_untouched():
    entry = {"type": "user", "message": {"role": "user", "content": _note(MEMORY)}}
    out = strip_harness_reminders_from_entry(entry)
    assert out["message"]["content"] == PROMPT
    assert entry["message"]["content"] == _note(MEMORY)
    assistant = {"type": "assistant", "message": {"role": "assistant", "content": MEMORY}}
    assert strip_harness_reminders_from_entry(assistant) is assistant


# ---------------------------------------------------------------------------
# Read paths
# ---------------------------------------------------------------------------

def _entries():
    return [
        {"type": "user", "uuid": "u1", "timestamp": "2026-10-06T00:00:00Z",
         "message": {"role": "user", "content": _note(MEMORY)}},
        {"type": "assistant", "uuid": "a1", "timestamp": "2026-10-06T00:00:01Z",
         "message": {"role": "assistant", "content": [{"type": "text", "text": "finished"}]}},
        {"type": "user", "uuid": "u2", "timestamp": "2026-10-06T00:00:02Z",
         "message": {"role": "user", "content": [
             {"type": "text", "text": "second"}, {"type": "text", "text": MEMORY},
         ]}},
    ]


def test_shared_transform_strips_user_messages():
    """The transform behind GET /sessions/<id>, /live and the exports."""
    from app.core.jsonl_parser import _transform_entries

    messages, _usage = _transform_entries(_entries(), "sdk", "/workspace")
    assert [m["content"] for m in messages if m["role"] == "user"] == [PROMPT, "second"]


def test_fluid_live_read_strips_the_memory_block(mock_db):
    from app.core.provider.fluid_transcript import fluid_live_messages
    from tests.core.test_fluid_transcript import _assistant, _insert, _user

    _insert("ses_mem", [("n1", None, _user(_note(MEMORY))), ("n2", "n1", _assistant("finished"))])
    messages, _usage = fluid_live_messages("ses_mem", "/workspace")
    assert [m["content"] for m in messages if m["role"] == "user"] == [PROMPT]
    assert "# Memory" not in json.dumps(messages)


def test_rewind_checkpoints_already_show_the_stripped_prompt():
    """Pins the existing trailing-reminder strip in ``extract_entry_text``:
    the rewind checkpoints API needed no change."""
    from app.core.jsonl_rewind import checkpoints_from_entries

    entries = _entries() + [
        {"type": "user", "uuid": "u3", "message": {"role": "user", "content": MEMORY}},
    ]
    checkpoints = checkpoints_from_entries(entries)
    users = [cp for cp in checkpoints if cp.role == "user"]
    assert [cp.uuid for cp in users] == ["u1", "u2"]
    assert [cp.full_message for cp in users] == [PROMPT, "second"]
    assert users[0].message_preview == PROMPT  # under 100 chars once stripped


def test_event_feed_wire_strips_backfilled_user_rows():
    from app.api.events import _wire

    row = {"event_type": "message.user", "seq": 1, "payload": {"content": _note(MEMORY), "uuid": "u1"}}
    assert _wire(row)["content"] == PROMPT
    assert row["payload"]["content"] == _note(MEMORY)
    other = {"event_type": "message.assistant", "seq": 2, "payload": {"content": MEMORY}}
    assert _wire(other)["content"] == MEMORY


CHECK_IN = ("<system-reminder>\nThis chat has waited 61 minutes for background work that is STILL RUNNING.\n"
            "- cmd-1: long job\n</system-reminder>")


# turn_scheduler._enqueue_context_wake appends messages other agents sent meanwhile.
HELD = held_notes_block([("worker-1", "tests pass", "peer")])


def _user_wire(source, content):
    from app.api.events import _wire

    payload = {"content": content, **({"source": source} if source else {})}
    return _wire({"event_type": "message.user", "seq": 1, "payload": payload})


@pytest.mark.parametrize("source,content,note,shown", [
    ("unpark", CHECK_IN, True, ""),
    ("unpark", f"{CHECK_IN}\n\n{HELD}", True, HELD),
    ("unpark", MEMORY, False, ""),
    ("unpark", "<task-notification>x</task-notification>", False, "<task-notification>x</task-notification>"),
])
def test_only_a_check_in_is_an_app_note(source, content, note, shown):
    wire = _user_wire(source, content)
    assert wire.get("app_note", False) is note
    assert wire["content"] == shown


# No source: a message sent into a running turn, and rows rebuilt from a transcript.
@pytest.mark.parametrize("source", ["user", "queue", None])
@pytest.mark.parametrize("typed", [CHECK_IN, f"What is this?\n\n{CHECK_IN}", f"```\n{CHECK_IN}\n```"])
def test_a_check_in_a_person_pasted_stays_in_their_message(source, typed):
    wire = _user_wire(source, typed)
    assert "app_note" not in wire and wire["content"] == typed
    # The app's other notes still leave the same message.
    assert _user_wire(source, f"{typed}\n\n{MEMORY}")["content"] == typed


@pytest.mark.parametrize("as_blocks", [False, True])
def test_the_stored_transcript_ends_the_reply_a_check_in_follows(as_blocks):
    """With no row for the check-in, each run's reply still gets its own cost."""
    from app.core.cost_utils import attach_cost_metadata
    from app.core.jsonl_parser import _transform_entries

    def entry(role, n, text, blocks=True):
        return {"type": role, "uuid": f"e{n}", "timestamp": f"2026-10-06T00:00:0{n}Z",
                "message": {"role": role, "content": [{"type": "text", "text": text}] if blocks else text}}

    messages, _usage = _transform_entries([
        entry("user", 0, "go"), entry("assistant", 1, "Running."),
        entry("user", 2, f"{CHECK_IN}\n\n{MEMORY}", as_blocks), entry("assistant", 3, "Still running."),
        entry("user", 4, "next"), entry("assistant", 5, "Done."),
    ], "sdk", "/workspace")
    assert [m["content"] for m in messages] == ["go", "Running.", "Still running.", "next", "Done."]
    attach_cost_metadata(messages, "s", usage_entries=[
        {"cost_usd": cost, "duration_ms": 1, "cumulative_cost_usd": cost} for cost in (1.0, 2.0, 4.0)])
    assert [m["metadata"]["cost_usd"] for m in messages if m["role"] == "assistant"] == [1.0, 2.0, 4.0]


@pytest.mark.parametrize("as_blocks", [False, True])
@pytest.mark.parametrize("typed", [f"What is this?\n\n{CHECK_IN}", f"```\n{CHECK_IN}\n```"])
def test_a_check_in_pasted_after_other_text_stays_in_every_stored_read(typed, as_blocks):
    """No source is stored there; the app's own check-in only ever comes first."""
    from app.core.jsonl_parser import _transform_entries

    text = f"{typed}\n\n{MEMORY}"
    entry = {"type": "user", "uuid": "u1", "timestamp": "2026-10-06T00:00:00Z",
             "message": {"role": "user", "content": [{"type": "text", "text": text}] if as_blocks else text}}
    messages, _usage = _transform_entries([entry], "sdk", "/workspace")
    assert [m["content"] for m in messages] == [typed]
    exported = strip_harness_reminders_from_entry(entry)["message"]["content"]
    assert exported == ([{"type": "text", "text": typed}] if as_blocks else typed)


def test_the_recorded_source_tells_a_pasted_check_in_from_the_apps_own(authenticated_client):
    from app.api.events import _wire
    from app.core.history_backfill import convert_messages_to_events
    from app.core.provider.fluid_transcript import fluid_live_messages
    from app.db import database
    from tests.core.test_fluid_transcript import _assistant, _evt, _insert, _insert_events, _user

    note = f"{CHECK_IN}\n\n{MEMORY}"
    database.create_session(session_id="pasted", profile_id=None, title="t")
    database.update_session("pasted", sdk_session_id="ses_pasted")
    _insert("ses_pasted", [
        ("n1", None, _user("go")), ("n2", "n1", _assistant("Running.")),
        ("n3", "n2", _user(note)), ("n4", "n3", _assistant("Still running.")),
        ("n5", "n4", _user(note)), ("n6", "n5", _assistant("That is a check-in.")),
    ])
    _insert_events("ses_pasted", [
        _evt("TurnStarted", node_id="n1", source="user"), _evt("TurnStarted", node_id="n3", source="unpark"),
        _evt("TurnStarted", node_id="n5", source="user"),
    ])
    messages, _usage = fluid_live_messages("ses_pasted", "/workspace")
    assert [m["content"] for m in messages] == [
        "go", "Running.", "Still running.", CHECK_IN, "That is a check-in."]
    assert [m["content"] for m in messages if (m.get("metadata") or {}).get("before_app_note")] == ["Running."]

    # A fork rebuilds its event log from that read, and the feed strips it again.
    rebuilt = [_wire({"event_type": event["type"], "seq": seq, "payload": event["payload"]})
               for seq, event in enumerate(convert_messages_to_events("fork", messages), 1)
               if event["type"] == "message.user"]
    assert [event["content"] for event in rebuilt] == ["go", CHECK_IN]

    for file_format in ("markdown", "json", "jsonl"):
        for share_safe in ("true", "false"):
            if (file_format, share_safe) == ("jsonl", "false"):
                continue  # The private backup is the raw transcript.
            out = authenticated_client.get(
                f"/api/v1/sessions/pasted/export?format={file_format}&share_safe={share_safe}")
            assert out.status_code == 200
            assert out.text.count("This chat has waited") == 1, (file_format, share_safe)


def test_a_check_in_pasted_into_a_running_turn_stays(mock_db):
    from app.core.provider.fluid_transcript import fluid_live_messages
    from tests.core.test_fluid_transcript import _seed_steered, _steered_result

    _seed_steered("ses_steer_paste")
    from app.db.base import get_cursor, get_db
    from psycopg2.extras import Json

    steer = {"text": CHECK_IN, "origin": "user", "sender": None, "id": "s1"}
    with get_db() as conn:
        get_cursor(conn).execute(
            "UPDATE fluid_session_nodes SET message = %s WHERE session_id = %s AND node_id = %s",
            (Json(_steered_result([steer])), "ses_steer_paste", "n3"))
    messages, _usage = fluid_live_messages("ses_steer_paste", "/workspace")
    assert CHECK_IN in [m["content"] for m in messages if m["role"] == "user"]


def test_share_safe_jsonl_export_strips_user_messages():
    from app.core.export_redaction import redact_export_jsonl

    raw = "".join(json.dumps(e) + "\n" for e in _entries())
    out = [json.loads(line) for line in redact_export_jsonl(raw).splitlines()]
    assert out[0]["message"]["content"] == PROMPT
    assert out[2]["message"]["content"] == [{"type": "text", "text": "second"}]
    assert "# Memory" not in redact_export_jsonl(raw)
    legacy = json.dumps({"role": "user", "content": _note(MEMORY)}) + "\n"
    assert json.loads(redact_export_jsonl(legacy))["content"] == PROMPT

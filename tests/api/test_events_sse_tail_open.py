"""Opening a long chat at its newest turns (``/events?tail=1``).

``get_tail_window_start`` picks the turn, ``event_stream(tail_only=True)``
names it in a ``window_start`` frame and then sends the ordinary feed.
"""

import asyncio
import json

import pytest

from app.api import events as events_api
from app.api.events import earlier_page, event_stream
from app.db import session_events as se
from tests.api.sse_helpers import parse_frame
from tests.shared_fixtures import (  # noqa: F401  (reset_backfill_memo is autouse)
    reset_backfill_memo,
    seed_session,
)

SESSION = "sess-tail-open"


@pytest.fixture
def session():
    seed_session(SESSION)
    return SESSION


@pytest.fixture(autouse=True)
def small_logs_count(monkeypatch):
    """Built logs are short; only the test of that rule keeps the real floor."""
    monkeypatch.setattr(se, "TAIL_WINDOW_MIN_SKIPPED_ROWS", 0)


def add(*events) -> list[int]:
    first, last = se.append_events(SESSION, [
        {"type": kind, "turn_id": turn, "payload": payload} for kind, turn, payload in events
    ])
    return list(range(first, last + 1))


def turn(name: str, text: str = "continue", reply: str = "ok", **started) -> int:
    """One finished turn; returns the seq of its ``turn.started``."""
    return add(
        ("turn.started", name, started),
        ("message.user", name, {"content": text}),
        ("message.assistant", name, {"content": reply}),
        ("turn.completed", name, {}),
    )[0]


async def load(tail_only: bool = True, full: bool = False) -> list[dict]:
    frames = []
    stream = event_stream(SESSION, 0, None, tail_only, full)
    try:
        async for chunk in stream:
            frames.append({**parse_frame(chunk), "size": len(chunk)})
            if frames[-1].get("event") == "caught_up":
                return frames
    finally:
        await stream.aclose()
    raise AssertionError("no caught_up")


def test_starts_at_the_thirtieth_last_turn(session):
    starts = [turn(f"t{i}") for i in range(40)]
    assert se.get_tail_window_start(session) == starts[10]


def test_a_chat_with_no_more_than_thirty_turns_loads_whole(session):
    for i in range(29):
        turn(f"t{i}")
    assert se.get_tail_window_start(session) is None


def test_a_short_log_is_not_worth_a_window(session, monkeypatch):
    monkeypatch.setattr(se, "TAIL_WINDOW_MIN_SKIPPED_ROWS", 1000)
    for i in range(60):
        turn(f"t{i}")
    assert se.get_tail_window_start(session) is None


def test_big_turns_shorten_the_window_but_the_newest_is_whole(session, monkeypatch):
    monkeypatch.setattr(se, "TAIL_WINDOW_BYTES", 10_000)
    starts = [turn(f"t{i}", reply="x" * 4_000) for i in range(6)]
    assert se.get_tail_window_start(session) == starts[4]
    huge = turn("huge", reply="x" * 50_000)
    assert se.get_tail_window_start(session) == huge


def test_removed_turns_are_not_a_start_but_their_size_counts(session, monkeypatch):
    kept = [turn(f"t{i}") for i in range(3)]
    removed = [turn(f"gone{i}") for i in range(40)]
    # The cut is the removed prompt's seq, one past its turn.started.
    add(("transcript.rewound", None, {"from_seq": removed[0] + 1}))
    assert se.get_tail_window_start(session) is None
    monkeypatch.setattr(se, "TAIL_WINDOW_BYTES", 1_000)
    assert se.get_tail_window_start(session) == kept[-1]


def test_only_a_turn_with_its_own_prompt_is_a_start(session, monkeypatch):
    monkeypatch.setattr(se, "TAIL_WINDOW_TURNS", 1)
    turn("old")
    own = turn("live")
    add(
        # A steer, then the parked turn carried on, a wake-up with no prompt,
        # a retry after a crash, and a voice exchange.
        ("message.user", "live", {"content": "steer", "checkpoint_backed": False}),
        ("turn.started", "live", {"continued": True}),
        ("message.user", "live", {"content": "answer", "accepted_input_id": "a"}),
        ("turn.started", "live", {}),
        ("message.user", "live", {"content": "steer 2", "checkpoint_backed": False}),
        ("turn.started", "wake", {"source": "promotion"}),
        ("message.assistant", "wake", {"content": "done"}),
        ("turn.started", "voice-1", {}),
        ("message.user", "voice-1", {"content": "hello"}),
        ("turn.completed", "voice-1", {}),
    )
    assert se.get_tail_window_start(session) == own


def test_a_crashed_turn_starts_where_it_first_ran(session, monkeypatch):
    """Old logs repeat the prompt on the re-run; the reducer keeps the first."""
    monkeypatch.setattr(se, "TAIL_WINDOW_TURNS", 1)
    turn("old")
    first = add(
        ("turn.started", "crashed", {}),
        ("message.user", "crashed", {"content": "go"}),
        ("assistant.text_delta", "crashed", {"text": "partial"}),
        ("turn.started", "crashed", {}),
        ("message.user", "crashed", {"content": "go"}),
        ("message.assistant", "crashed", {"content": "final"}),
        ("turn.completed", "crashed", {}),
    )[0]
    assert se.get_tail_window_start(session) == first
    # The same when size, not the number of turns, is what ends the window.
    monkeypatch.setattr(se, "TAIL_WINDOW_TURNS", 30)
    monkeypatch.setattr(se, "TAIL_WINDOW_BYTES", 85)
    assert se.get_tail_window_start(session) == first


def task(task_id: str, state: str, turn_id: str = "t5"):
    return ("task.updated", turn_id, {"task_id": task_id, "state": state})


@pytest.mark.parametrize("end, first", [(None, 5), ("running", 5), ("completed", 40), ("killed", 40)])
def test_a_turn_that_still_owns_running_work_is_in_the_window(session, end, first):
    starts = [turn(f"t{i}") for i in range(5)]
    starts.append(add(("turn.started", "t5", {}), ("message.user", "t5", {"content": "go"}),
                      task("agent-1", "running"), ("turn.completed", "t5", {}))[0])
    starts += [turn(f"t{i}") for i in range(6, 70)]
    if end:
        add(task("agent-1", end))
    assert se.get_tail_window_start(session) == starts[first]


def ask(kind: str = "question") -> str:
    from app.db import interactions
    return interactions.create_interaction(SESSION, kind, {"request_id": "r1", "questions": []}, None)["id"]


@pytest.mark.parametrize("kind", ["question", "permission"])
def test_a_turn_with_an_unanswered_prompt_is_in_the_window(session, kind):
    from app.db import interactions

    starts = [turn(f"t{i}") for i in range(5)]
    asked = ask(kind)
    starts.append(add(("turn.started", "t5", {}), ("message.user", "t5", {"content": "go"}),
                      ("turn.completed", "t5", {}))[0])
    se.append_events(SESSION, [{"id": f"interaction-requested:{asked}", "type": "interaction.requested",
                                "payload": {"interaction_id": asked}}])
    starts += [turn(f"t{i}") for i in range(6, 70)]
    assert se.get_tail_window_start(session) == starts[5]
    interactions.cancel_interaction(asked)
    assert se.get_tail_window_start(session) == starts[40]


def test_open_work_that_does_not_fit_loads_the_chat_whole(session, monkeypatch):
    add(("turn.started", "t0", {}), ("message.user", "t0", {"content": "go"}), task("agent-1", "running", "t0"))
    for i in range(1, 60):
        turn(f"t{i}", reply="x" * 4_000)
    assert se.get_tail_window_start(session) is not None
    monkeypatch.setattr(se, "TAIL_WINDOW_BYTES", 40 * 4_000)
    assert se.get_tail_window_start(session) is None


def test_a_prompt_with_no_place_in_the_log_loads_the_chat_whole(session):
    for i in range(60):
        turn(f"t{i}")
    ask()
    assert se.get_tail_window_start(session) is None


def launch(tool_id: str, child: str, *, error: bool = False):
    return (
        ("tool.use", "t0", {"tool_use_id": tool_id, "name": "mcp__builtins__StartSession",
                            "input": {"title": f"Title of {child}", "prompt": "p" * 9_000}}),
        ("tool.result", "t0", {"tool_use_id": tool_id, "is_error": error,
                               "content_preview": json.dumps({"session_id": child, "note": "n" * 5_000})}),
    )


def test_launches_left_out_of_the_window_are_still_named(session):
    """A chat started long ago can be working, or be woken later (Stop all)."""
    add(("turn.started", "t0", {}), ("message.user", "t0", {"content": "go"}),
        *launch("u1", "child-1"), *launch("u2", "refused", error=True),
        ("tool.use", "t0", {"tool_use_id": "u3", "name": "Bash", "input": {}}),
        ("subagent.started", "t0", {"task_id": "worker-1", "worker_session_id": "worker-1",
                                    "description": "Look", "prompt_preview": "p" * 400}))
    gone = turn("gone", text="removed")
    add(*launch("u4", "child-of-removed-turn"))
    add(("transcript.rewound", None, {"from_seq": gone + 1}))
    end = turn("t1")
    rows = se.get_launches_before(session, end)
    assert [(row["event_type"], row["payload"]) for row in rows] == [
        ("tool.use", {"tool_use_id": "u1", "name": "mcp__builtins__StartSession",
                      "input": {"title": "Title of child-1"}}),
        ("tool.result", {"tool_use_id": "u1", "is_error": False,
                         "content_preview": '{"session_id": "child-1"}'}),
        ("subagent.started", {"task_id": "worker-1", "worker_session_id": "worker-1", "description": "Look"}),
    ]


def test_history_without_turn_markers_loads_whole(session):
    for i in range(50):
        add(("message.user", "backfill", {"content": f"q{i}"}),
            ("message.assistant", "backfill", {"content": "a"}))
    assert se.get_tail_window_start(session) is None


@pytest.mark.asyncio
async def test_the_window_is_the_end_of_the_full_replay(session, gw):
    starts = [turn(f"t{i}", text=f"q{i}") for i in range(40)]
    full, window = await load(tail_only=False), await load()
    assert "window_start" not in [f["event"] for f in full]
    marker = window[0]
    assert (marker["event"], marker["data"]) == ("window_start", {"seq": starts[10], "launches": []})
    assert "id" not in marker
    assert window[1:-1] == [f for f in full if f.get("id", 0) >= starts[10]]
    # Same cursor and epoch, so a reconnect is the same either way.
    assert window[-1]["data"] == full[-1]["data"]


@pytest.mark.asyncio
async def test_opening_a_long_chat_sends_a_bounded_amount(session, gw):
    """The budget the change exists for: open size does not grow with the chat."""
    def grow(first, last):
        for i in range(first, last):
            turn(f"t{i}", text=f"q{i}", reply="x" * 4_000)

    grow(0, 60)
    before = sum(f["size"] for f in await load())
    grow(60, 160)
    after = sum(f["size"] for f in await load())
    assert after <= before * 1.02
    assert after < 30 * 6_000
    assert sum(f["size"] for f in await load(tail_only=False)) > 160 * 4_000


@pytest.mark.asyncio
async def test_a_resume_ignores_the_option(session, gw):
    for i in range(40):
        turn(f"t{i}")
    stream = event_stream(SESSION, 4, None, True)
    try:
        assert parse_frame(await stream.__anext__())["id"] == 5
    finally:
        await stream.aclose()


@pytest.mark.asyncio
async def test_a_reset_resume_opens_at_the_newest_turns(session, gw):
    starts = [turn(f"t{i}") for i in range(40)]
    stream = event_stream(SESSION, 4, "another-log", True)
    try:
        assert parse_frame(await stream.__anext__())["event"] == "reset"
        assert parse_frame(await stream.__anext__())["data"] == {"seq": starts[10], "launches": []}
    finally:
        await stream.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("first_kept_turn", [5, 20, 39])
@pytest.mark.parametrize("fits", [True, False])
async def test_compaction_never_moves_or_shortens_what_is_sent(session, gw, monkeypatch, first_kept_turn, fits):
    """The window is decided once. When none is safe the whole log is sent, with
    nothing left out for a compaction either."""
    starts = [turn(f"t{i}") for i in range(40)]
    if not fits:
        ask()  # an open question the log has no place for
    first_kept = starts[first_kept_turn] + 1
    monkeypatch.setattr(events_api, "_compacted_replay_start", lambda _s: (first_kept, first_kept - 1, 2))
    frames = await load()
    assert "system.compaction_boundary" not in [f["event"] for f in frames]
    sent = [f["id"] for f in frames if "id" in f]
    assert sent == list(range(starts[10] if fits else 1, starts[39] + 4))
    assert (frames[0]["event"] == "window_start") is fits


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(30))
async def test_any_log_opens_at_a_safe_turn_or_whole(session, gw, monkeypatch, seed):
    """Background work that ends later or never, open questions, crash re-runs,
    rewinds and a compaction, in any order and together."""
    import random

    rng = random.Random(seed)
    monkeypatch.setattr(se, "TAIL_WINDOW_TURNS", rng.choice([1, 3, 8]))
    monkeypatch.setattr(se, "TAIL_WINDOW_BYTES", rng.choice([300, 1_500, 10**6]))
    prompts, running = {}, {}
    for n in range(rng.randint(12, 30)):
        name = f"t{n}"
        first = add(("turn.started", name, {}), ("message.user", name, {"content": "continue"}))
        prompts[name] = first
        if rng.random() < 0.15:
            running[f"task-{n}"] = add(task(f"task-{n}", "running", name))[0]
        if rng.random() < 0.2:  # crashed and run again, in old logs with the prompt once more
            again = [("turn.started", name, {}), ("message.user", name, {"content": "continue"})]
            add(*again[:rng.choice([1, 2])])
        add(("message.assistant", name, {"content": "x" * rng.choice([1, 80])}), ("turn.completed", name, {}))
        if running and rng.random() < 0.3:
            ended = rng.choice(sorted(running))
            running.pop(ended)
            add(task(ended, "completed", name))
        if len(prompts) > 2 and rng.random() < 0.08:
            cut = rng.choice(sorted(prompts, key=lambda t: prompts[t][1])[-3:])
            add(("transcript.rewound", None, {"from_seq": prompts[cut][1]}))
            prompts = {t: at for t, at in prompts.items() if at[1] < prompts[cut][1]}
    asked = None
    if rng.random() < 0.3:
        asked = ask()
        [asked_at] = [se.append_events(SESSION, [{"id": f"interaction-requested:{asked}",
                                                  "type": "interaction.requested",
                                                  "payload": {"interaction_id": asked}}])[0]]
        running["asked"] = asked_at
    if prompts:
        kept = rng.choice(sorted(at[1] for at in prompts.values()))
        monkeypatch.setattr(events_api, "_compacted_replay_start", lambda _s: (kept, kept - 1, 1))

    whole, opened = await load(full=True), await load()
    assert "system.compaction_boundary" not in [f["event"] for f in opened]
    if opened[0]["event"] != "window_start":
        assert opened == whole
        return
    start = opened[0]["data"]["seq"]
    assert start in {at[0] for at in prompts.values()}, "a turn that is still shown, from where it first ran"
    assert all(start <= at for at in running.values()), "everything open is inside"
    assert opened[1:] == [f for f in whole if f.get("id", 0) >= start or f["event"] == "caught_up"]

    # Read on backwards: page by page it is the same history, whole.
    held = [f["data"] for f in opened[1:-1]]
    while start is not None:
        page = await earlier_page(SESSION, start, rng.choice([None, 1, 4]))
        assert page["epoch"] == whole[-1]["data"]["epoch"]
        # (The real floor never opens a window at the very first event.)
        assert page["events"] or start == 1, "a page that says there is more always brings some"
        if page["start"] is not None:
            assert page["start"] in {at[0] for at in prompts.values()}
            assert page["events"][0]["seq"] == page["start"] < start
        held, start = page["events"] + held, page["start"]
    assert held == [f["data"] for f in whole[:-1]]


@pytest.mark.asyncio
async def test_the_full_replay_leaves_out_no_compacted_prefix(session, gw, monkeypatch):
    starts = [turn(f"t{i}") for i in range(40)]
    first_kept = starts[20] + 1
    monkeypatch.setattr(events_api, "_compacted_replay_start", lambda _s: (first_kept, first_kept - 1, 2))
    whole = await load(full=True)
    assert [f["id"] for f in whole[:-1]] == list(range(1, starts[39] + 4))


@pytest.mark.asyncio
async def test_the_switch_restores_the_full_load(session, gw, monkeypatch):
    for i in range(40):
        turn(f"t{i}")
    monkeypatch.setenv("AI_SHUFFLE_PERF_TAIL_OPEN", "0")
    assert await load() == await load(tail_only=False)


@pytest.mark.asyncio
async def test_the_route_reads_the_option(session, monkeypatch):
    seen = {}

    async def fake(session_id, from_seq, epoch, tail_only, full):
        seen.update(from_seq=from_seq, tail_only=tail_only, full=full)
        yield "event: caught_up\ndata: {}\n\n"

    monkeypatch.setattr(events_api, "event_stream", fake)

    async def allowed(*_):
        return None

    monkeypatch.setattr(events_api, "require_transcript_session", allowed)
    response = await events_api.stream_session_events(None, SESSION, 0, None, True, True, "token")
    await asyncio.wait_for(anext(aiter(response.body_iterator)), 5)
    assert seen == {"from_seq": 0, "tail_only": True, "full": True}


@pytest.mark.asyncio
async def test_a_page_ends_where_the_held_turns_begin(session):
    starts = [turn(f"t{i}") for i in range(80)]
    page = await earlier_page(session, starts[50])
    assert page["start"] == starts[20]
    assert [e["seq"] for e in page["events"]] == list(range(starts[20], starts[50]))
    first = await earlier_page(session, starts[20])
    assert first["start"] is None
    assert [e["seq"] for e in first["events"]] == list(range(1, starts[20]))


@pytest.mark.asyncio
async def test_a_page_stays_bounded_however_long_the_chat_is(session, monkeypatch):
    monkeypatch.setattr(se, "TAIL_WINDOW_BYTES", 40_000)
    starts = [turn(f"t{i}", reply="x" * 4_000) for i in range(100)]
    page = await earlier_page(session, starts[90])
    assert len(json.dumps(page)) < 60_000
    # A bigger page brings its byte limit with it.
    assert len((await earlier_page(session, starts[90], 60))["events"]) > len(page["events"])


@pytest.mark.asyncio
async def test_a_page_near_the_start_keeps_to_its_size_too(session, monkeypatch):
    """The floor under which a chat opens whole is not one for its pages."""
    monkeypatch.setattr(se, "TAIL_WINDOW_MIN_SKIPPED_ROWS", 1000)
    starts = [turn(f"t{i}") for i in range(280)]
    opened = se.get_tail_window_start(session)
    assert opened == starts[250] > 1000
    assert (await earlier_page(session, opened, 1))["start"] == starts[249]
    assert (await earlier_page(session, opened))["start"] == starts[220]
    monkeypatch.setattr(se, "TAIL_WINDOW_BYTES", 300)
    assert (await earlier_page(session, opened))["start"] > starts[240]


@pytest.mark.asyncio
async def test_a_rewind_after_the_page_still_decides_where_it_starts(session, monkeypatch):
    """The rewind is among the turns the reader holds; its cut reaches further back."""
    monkeypatch.setattr(se, "TAIL_WINDOW_TURNS", 1)
    kept = [turn(f"t{i}") for i in range(3)]
    gone = [turn(f"gone{i}") for i in range(5)]
    add(("transcript.rewound", None, {"from_seq": gone[0] + 1}))
    held = turn("after")
    assert (await earlier_page(session, held))["start"] == kept[-1]


@pytest.mark.asyncio
async def test_the_page_names_the_launches_still_left_out(session):
    add(("turn.started", "t0", {}), ("message.user", "t0", {"content": "go"}), *launch("u1", "child-1"))
    starts = [turn(f"t{i}") for i in range(1, 80)]
    page = await earlier_page(session, starts[60])
    assert [e["type"] for e in page["launches"]] == ["tool.use", "tool.result"]
    assert (await earlier_page(session, starts[10]))["launches"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", ["", "gzip, br"])
async def test_the_page_route_compresses_for_clients_that_accept_it(session, monkeypatch, accepted):
    import gzip
    from types import SimpleNamespace

    async def allowed(*_):
        return None

    monkeypatch.setattr(events_api, "require_transcript_session", allowed)
    starts = [turn(f"t{i}", reply="x" * 500) for i in range(40)]
    request = SimpleNamespace(headers={"accept-encoding": accepted})
    response = await events_api.read_earlier_events(request, session, starts[35], None, "token")
    assert response.headers.get("content-encoding") == ("gzip" if accepted else None)
    body = gzip.decompress(response.body) if accepted else response.body
    assert json.loads(body) == json.loads(json.dumps(await earlier_page(session, starts[35]), default=str))


@pytest.mark.asyncio
async def test_a_log_replaced_during_the_read_is_refused(session, monkeypatch):
    from fastapi import HTTPException
    from types import SimpleNamespace

    async def allowed(*_):
        return None

    monkeypatch.setattr(events_api, "require_transcript_session", allowed)
    epochs = iter(["one", "two"])
    monkeypatch.setattr(events_api, "get_reader_epoch", lambda _s: next(epochs))
    turn("t0")
    with pytest.raises(HTTPException) as refused:
        await events_api.read_earlier_events(SimpleNamespace(headers={}), session, 4, None, "token")
    assert refused.value.status_code == 409

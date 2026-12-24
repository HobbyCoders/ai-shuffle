"""Opening a long chat at its newest turns (``/events?tail=1``).

``get_tail_window_start`` picks the turn, ``event_stream(tail_only=True)``
names it in a ``window_start`` frame and then sends the ordinary feed.
"""

import asyncio

import pytest

from app.api import events as events_api
from app.api.events import event_stream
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


async def load(tail_only: bool = True) -> list[dict]:
    frames = []
    stream = event_stream(SESSION, 0, None, tail_only)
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
    assert (marker["event"], marker["data"]) == ("window_start", {"seq": starts[10]})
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
        assert parse_frame(await stream.__anext__())["data"] == {"seq": starts[10]}
    finally:
        await stream.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("first_kept_turn, windowed", [(5, True), (20, False)])
async def test_the_later_of_the_window_and_the_compacted_prefix_wins(
    session, gw, monkeypatch, first_kept_turn, windowed,
):
    starts = [turn(f"t{i}") for i in range(40)]
    first_kept = starts[first_kept_turn] + 1
    monkeypatch.setattr(events_api, "_compacted_replay_start", lambda _s: (first_kept, first_kept - 1, 2))
    first = (await load())[0]["event"]
    assert first == ("window_start" if windowed else "system.compaction_boundary")


@pytest.mark.asyncio
async def test_the_switch_restores_the_full_load(session, gw, monkeypatch):
    for i in range(40):
        turn(f"t{i}")
    monkeypatch.setenv("AI_SHUFFLE_PERF_TAIL_OPEN", "0")
    assert await load() == await load(tail_only=False)


@pytest.mark.asyncio
async def test_the_route_reads_the_option(session, monkeypatch):
    seen = {}

    async def fake(session_id, from_seq, epoch, tail_only):
        seen.update(from_seq=from_seq, tail_only=tail_only)
        yield "event: caught_up\ndata: {}\n\n"

    monkeypatch.setattr(events_api, "event_stream", fake)

    async def allowed(*_):
        return None

    monkeypatch.setattr(events_api, "require_transcript_session", allowed)
    response = await events_api.stream_session_events(None, SESSION, 0, None, True, "token")
    await asyncio.wait_for(anext(aiter(response.body_iterator)), 5)
    assert seen == {"from_seq": 0, "tail_only": True}

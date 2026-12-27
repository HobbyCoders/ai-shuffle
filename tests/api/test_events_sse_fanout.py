"""Shared-reader fan-out for the SSE tail (audit W4 / F9).

The live tail used to cost every connected client a ``get_max_seq`` + a
``get_events`` + a full re-serialization on every notify tick. These tests pin
the replacement: ONE read and ONE serialization per append batch per session,
fanned out as pre-rendered frames — plus the guarantees that make pushing rows
safe (a client emits a batch only when it continues exactly where that client
left off; anything else falls back to a read).

Like the other SSE tests these consume the module-level ``event_stream``
generator directly (ASGI test transports buffer the infinite body) and stub the
gateway's PostgreSQL listener thread.
"""

import asyncio

import pytest

import app.api.events as events_mod
from app.api.events import event_stream
from app.db import session_events as se
from tests.api.sse_helpers import collect_frames, parse_frame


@pytest.fixture(autouse=True)
def _clean_tails():
    events_mod._tails.clear()
    yield
    for tail in list(events_mod._tails.values()):
        tail.close()
    events_mod._tails.clear()


async def _to_live(agen, timeout=5.0):
    """Pump until the ``caught_up`` sentinel, so the stream is in its live tail.

    Returns the backfill frames. Stopping at the first frame instead would park
    the generator mid-backfill, before it has seeded the shared reader.
    """
    frames = []

    async def _pump():
        async for chunk in agen:
            if chunk.startswith(":"):
                continue
            parsed = parse_frame(chunk)
            if parsed.get("event") == "caught_up":
                return
            frames.append(parsed)

    await asyncio.wait_for(_pump(), timeout=timeout)
    return frames


# ---------------------------------------------------------------------------
# W4 — one DB read + one serialization per batch, whatever the client count
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# W4 — ordering / gap-free / duplicate-free under the pushed path
# ---------------------------------------------------------------------------


async def test_pushed_batches_preserve_order_and_are_gap_free(
    mock_db, gw, monkeypatch
):
    from tests.shared_fixtures import seed_session

    seed_session('sess-ord')
    monkeypatch.setattr(events_mod, "KEEPALIVE_SECONDS", 30.0)
    se.append_events("sess-ord", [{"type": "turn.started"}])

    agens = [event_stream("sess-ord", 0) for _ in range(2)]
    try:
        for agen in agens:
            await _to_live(agen)
        await asyncio.sleep(0.05)

        for i in range(5):
            _, last_seq = se.append_events(
                "sess-ord",
                [{"type": "assistant.text_delta", "payload": {"text": str(i)}}],
            )
            gw._dispatch("sess-ord", last_seq)

        for agen in agens:
            got = await collect_frames(agen, 5, timeout=3.0)
            assert [f["id"] for f in got] == [2, 3, 4, 5, 6]
            assert [f["data"]["text"] for f in got] == ["0", "1", "2", "3", "4"]
    finally:
        for agen in agens:
            await agen.aclose()


async def test_reconnect_cursor_semantics_hold_on_the_push_path(
    mock_db, gw, monkeypatch
):
    """``from_seq`` stays exclusive: a resumed client sees seq > from_seq only."""
    from tests.shared_fixtures import seed_session

    seed_session('sess-res')
    monkeypatch.setattr(events_mod, "KEEPALIVE_SECONDS", 30.0)
    se.append_events("sess-res", [{"type": "a"}, {"type": "b"}, {"type": "c"}])

    agen = event_stream("sess-res", 2)
    try:
        assert [f["id"] for f in await _to_live(agen)] == [3]
        await asyncio.sleep(0.05)
        _, last_seq = se.append_events("sess-res", [{"type": "d"}])
        gw._dispatch("sess-res", last_seq)
        got = await collect_frames(agen, 1, timeout=3.0)
    finally:
        await agen.aclose()

    assert [f["id"] for f in got] == [4]


async def test_discontinuous_batch_is_never_emitted_but_read_instead(
    mock_db, gw, monkeypatch
):
    """A batch that does not continue this client's cursor must be repaired.

    This is the invariant that makes pushing rows safe at all: a dropped batch
    (slow client, queue overflow) or a late attach leaves a discontinuity, and
    the client must fall back to a read rather than emit what it was handed.
    """
    from tests.shared_fixtures import seed_session

    seed_session('sess-gap')
    monkeypatch.setattr(events_mod, "KEEPALIVE_SECONDS", 30.0)
    se.append_events("sess-gap", [{"type": "turn.started"}])

    agen = event_stream("sess-gap", 0)
    try:
        await _to_live(agen)
        await asyncio.sleep(0.05)

        tail = events_mod._tails["sess-gap"]
        sub = next(iter(tail._subs))
        # A real event lands, but this client is handed a batch that starts far
        # past its cursor (as if everything in between had been dropped).
        se.append_events("sess-gap", [{"type": "turn.completed"}])
        poisoned = events_mod._TailBatch(
            98, 99, ((99, "id: 99\nevent: bogus\ndata: {}\n\n"),)
        )
        sub.queue.put_nowait(poisoned)

        got = await collect_frames(agen, 1, timeout=3.0)
    finally:
        await agen.aclose()

    # The bogus frame is discarded; the real row is read from the log.
    assert got[0]["id"] == 2
    assert got[0]["event"] == "turn.completed"


async def test_already_seen_batch_is_dropped_not_duplicated(
    mock_db, gw, monkeypatch
):
    from tests.shared_fixtures import seed_session

    seed_session('sess-dup')
    monkeypatch.setattr(events_mod, "KEEPALIVE_SECONDS", 30.0)
    se.append_events("sess-dup", [{"type": "turn.started"}])

    agen = event_stream("sess-dup", 0)
    try:
        await _to_live(agen)
        await asyncio.sleep(0.05)

        tail = events_mod._tails["sess-dup"]
        sub = next(iter(tail._subs))
        # Re-deliver the backfilled row: wholly at/below the cursor -> dropped.
        stale = events_mod._TailBatch(
            0, 1, ((1, "id: 1\nevent: turn.started\ndata: {}\n\n"),)
        )
        sub.queue.put_nowait(stale)

        _, last_seq = se.append_events("sess-dup", [{"type": "turn.completed"}])
        gw._dispatch("sess-dup", last_seq)
        got = await collect_frames(agen, 1, timeout=3.0)
    finally:
        await agen.aclose()

    assert got[0]["id"] == 2  # the stale re-delivery never reached the wire


async def test_event_appended_between_backfill_and_seed_still_arrives(
    mock_db, gw, monkeypatch
):
    """The reader starts at min(client cursor, tail) — never above a client."""
    from tests.shared_fixtures import seed_session

    seed_session('sess-race')
    monkeypatch.setattr(events_mod, "KEEPALIVE_SECONDS", 30.0)
    se.append_events("sess-race", [{"type": "turn.started"}])

    agen = event_stream("sess-race", 0)
    try:
        await _to_live(agen)
        # Land the event BEFORE the reader has had a chance to seed itself, then
        # tick: a reader seeded at the current tail would swallow it forever.
        _, last_seq = se.append_events("sess-race", [{"type": "turn.completed"}])
        gw._dispatch("sess-race", last_seq)
        got = await collect_frames(agen, 1, timeout=3.0)
    finally:
        await agen.aclose()

    assert got[0]["id"] == 2


async def test_bogus_from_seq_cannot_starve_other_clients(mock_db, gw, monkeypatch):
    """``from_seq`` is caller-supplied; the reader must clamp it to the tail."""
    from tests.shared_fixtures import seed_session

    seed_session('sess-bogus')
    monkeypatch.setattr(events_mod, "KEEPALIVE_SECONDS", 30.0)
    se.append_events("sess-bogus", [{"type": "turn.started"}])

    liar = event_stream("sess-bogus", 10**9)
    honest = event_stream("sess-bogus", 0)
    try:
        await _to_live(liar)
        await _to_live(honest)
        await asyncio.sleep(0.05)
        _, last_seq = se.append_events("sess-bogus", [{"type": "turn.completed"}])
        gw._dispatch("sess-bogus", last_seq)
        got = await collect_frames(honest, 1, timeout=3.0)
    finally:
        await liar.aclose()
        await honest.aclose()

    assert got[0]["id"] == 2
    assert events_mod._tails == {}  # both detached -> reader torn down


# ---------------------------------------------------------------------------
# F9 — the keepalive tick stops costing a DB read on a quiet, healthy feed
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# B6 — the legacy-history seeding is lazy
# ---------------------------------------------------------------------------


async def test_reconnect_never_reseeds_legacy_history(mock_db, gw, monkeypatch):
    """A resumed client already holds its history; seeding one there would
    replay a duplicate legacy prefix past a cursor it cannot reconcile."""
    monkeypatch.setattr(events_mod, "KEEPALIVE_SECONDS", 30.0)
    calls = []

    async def _spy(session_id):
        calls.append(session_id)

    monkeypatch.setattr(events_mod, "ensure_backfilled", _spy)

    agen = event_stream("sess-lazy-2", 7)  # empty log, resumed cursor
    try:
        await _to_live(agen)
    finally:
        await agen.aclose()

    assert calls == []


@pytest.mark.parametrize("count", [events_mod._BULK_ROWS, 2 * 10, 2 * 10 + 1])
@pytest.mark.parametrize("pushed", [True, False])
async def test_a_backlog_is_marked_so_an_open_chat_shows_it_at_once(mock_db, gw, monkeypatch, count, pushed):
    from tests.shared_fixtures import seed_session

    seed_session("sess-bulk")
    if count != events_mod._BULK_ROWS:  # several pages, the last one full or not
        monkeypatch.setattr(events_mod, "_PAGE", 10)
        monkeypatch.setattr(events_mod, "_BULK_ROWS", 10)
    monkeypatch.setattr(events_mod, "KEEPALIVE_SECONDS", 30.0 if pushed else 0.05)
    if not pushed:
        monkeypatch.setattr(events_mod, "_push_delivery_healthy", lambda tail: False)
    se.append_events("sess-bulk", [{"type": "turn.started"}])
    agen = event_stream("sess-bulk", 0)
    try:
        await _to_live(agen)
        await asyncio.sleep(0.05)
        _, last_seq = se.append_events("sess-bulk", [
            {"type": "assistant.text_delta", "payload": {"text": str(i)}} for i in range(count)])
        if pushed:
            gw._dispatch("sess-bulk", last_seq)

        async def read(until):
            frames = []
            async for chunk in agen:
                frames += [parse_frame(part) for part in chunk.split("\n\n") if part and not part.startswith(":")]
                if until(frames):
                    return frames

        frames = await asyncio.wait_for(read(lambda f: f and f[-1]["event"] == "caught_up"), 5)
        assert frames[0]["event"] == "catching_up"
        assert [f["id"] for f in frames[1:-1]] == list(range(2, count + 2))
        assert frames[-1]["data"]["seq"] == last_seq
        # A live event after it goes out by itself.
        _, last_seq = se.append_events("sess-bulk", [{"type": "assistant.text_delta", "payload": {"text": "live"}}])
        if pushed:
            gw._dispatch("sess-bulk", last_seq)
        live = await asyncio.wait_for(read(bool), 5)
        assert [(f["id"], f["event"]) for f in live] == [(last_seq, "assistant.text_delta")]
    finally:
        await agen.aclose()

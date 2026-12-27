# ruff: noqa: F811
"""Envelopes of transcript fragments merged by idle delta compaction retire (#1328).

Idle delta compaction keeps one row per run, at the run's last seq, naming the
run's first seq in ``merged_from_seq``, and deletes the other fragments without
tombstones. Their sync records stay live with no row. The transcript retention
pass now retires such a fragment's envelope when the next row of its session is
a delta with a valid marker reaching down to it and a live record newer than
the fragment's, under the same peer-frontier, age and stream-head rules as any
other transcript envelope. A missing row alone is never proof.

Real PostgreSQL, independent worker schemas, the real event, catalog and
compaction producers, signed exchange through the actual peer router and the
scheduled maintenance loop. Never the configured application database.
"""

import pytest

from app.db import network as store
from app.db import session_events as events_db
from app.network import catalog, engine
from tests.core.network.test_merged_run_recovery_postgres import (
    WHOLE,
    expire,
    fill,
    frames,
)
from tests.core.network.test_transcript_op_retention_postgres import (  # noqa: F401
    admit,
    cluster,
    old_ops,
    pg_workers,
    protected_rows,
    prune_once,
    publish,
    sync,
    transcript,
)
from tests.core.network.test_transport import ServedBy

FRAGMENTS = [f"chat|{seq}" for seq in range(2, 7)]  # merged into the survivor at seq 7
REPLY = [("message.user", "message 1"), ("assistant.text_delta", WHOLE), ("message.assistant", "done")]


def stream(worker, kind, count, *, start=0, finish=False):
    """A streamed answer as the turn recorder saves it, published by the catalog."""
    with worker.active():
        events_db.append_events("chat", [
            {"type": kind, "payload": {"text": f"part {n} "}} for n in range(start, start + count)])
        if finish:
            events_db.append_events("chat", [{"type": "message.assistant", "payload": {"content": "done"}}])
        catalog.publish_owned()


def compact(worker, **kwargs):
    with worker.active():
        return events_db.compact_session_deltas("chat", **kwargs)


def network(name, pg_workers):
    worker = pg_workers(name)
    with worker.active():
        engine.create_network("Merged retention")
    publish(worker, 1, create=True)
    return worker


def merged_chat(pg_workers):
    """Message 1, a six-fragment reply merged into seq 7, ``done`` at 8, a later message at 9."""
    source = network("source", pg_workers)
    stream(source, "assistant.text_delta", 6, finish=True)
    assert compact(source, keep_tail_events=0) == (1, 5)
    publish(source, 1)
    assert [row["seq"] for row in transcript(source)] == [1, 7, 8, 9]
    return source


def event_ops(worker):
    return [row["record_id"] for row in worker.sql(
        "SELECT record_id FROM sync_ops WHERE collection = 'session_events' ORDER BY seq")]


def stream_head(worker):
    return worker.sql("SELECT collection, record_id FROM sync_ops WHERE origin_device_id = %s "
                      "ORDER BY seq DESC LIMIT 1", (worker.device_id,))[0]


def prune(worker):
    with worker.active():
        return store.prune_transcript_ops(worker.device_id, {})


def survivor_record(worker):
    return worker.sql("SELECT deleted, clock FROM sync_records WHERE collection = 'session_events' "
                      "AND record_id = 'chat|7'")


async def test_fragments_of_a_marked_merged_run_retire(pg_workers, monkeypatch):
    source = merged_chat(pg_workers)
    old_ops(source)
    shown = frames(source)
    assert shown == [*REPLY, ("message.user", "message 9")]
    content = protected_rows(source)
    before = event_ops(source)
    assert set(FRAGMENTS) <= set(before)  # live records, no rows: kept forever on main
    head = stream_head(source)

    await prune_once(source, monkeypatch)

    after = event_ops(source)
    assert not set(FRAGMENTS) & set(after)
    assert after == ([head["record_id"]] if head["collection"] == "session_events" else [])
    assert stream_head(source) == head  # the stream head is never deleted
    assert protected_rows(source) == content  # rows and sync_records untouched
    survivor = next(row for row in transcript(source) if row["seq"] == 7)
    assert survivor["payload"]["text"] == WHOLE and survivor["payload"][events_db.MERGED_FROM_KEY] == 2
    assert [row["deleted"] for row in survivor_record(source)] == [False]
    assert frames(source) == shown
    # Bounded: a second pass finds nothing more to delete.
    assert prune(source) == 0
    assert event_ops(source) == after


@pytest.mark.parametrize("current", [True, False], ids=["catch-up", "older-peer"])
async def test_recovery_still_delivers_the_merged_text(pg_workers, monkeypatch, current):
    source = network("source", pg_workers)
    peer = pg_workers("peer")
    admit(source, peer)
    served = ServedBy(source, "https://source.example.com")
    await sync(peer, served)
    stream(source, "assistant.text_delta", 6, finish=True)
    assert compact(source, keep_tail_events=0) == (1, 5)
    expire(source, peer)
    await prune_once(source, monkeypatch)
    assert not set(FRAGMENTS) & set(event_ops(source))
    served.requests.clear()
    served.catch_up = current
    if current:
        assert (await sync(peer, served))["caught_up"]
    else:
        assert (await sync(peer, served))["snapshot_required"]
        await fill(peer, served, monkeypatch)
    for route in ("/state", "/transcripts"):
        assert any(path.endswith(route) for _, path in served.requests) is not current
    assert frames(peer) == frames(source) == REPLY
    assert transcript(peer) == transcript(source)
    # Later writes still flow by ops.
    publish(source, 1)
    assert not (await sync(peer, served)).get("snapshot_required")
    assert frames(peer) == frames(source)


def test_a_run_merged_in_two_steps_retires_every_fragment(pg_workers):
    source = network("source", pg_workers)
    stream(source, "assistant.text_delta", 6, finish=True)
    # The retention ceiling splits the run: 2-4 merge into 4, 5-7 stay fragments.
    assert compact(source, keep_tail_events=4) == (1, 2)
    assert [row["seq"] for row in transcript(source)] == [1, 4, 5, 6, 7, 8]
    publish(source, 1)
    shown = frames(source)
    old_ops(source)
    prune(source)
    held = event_ops(source)
    assert not {"chat|2", "chat|3"} & set(held)  # covered by the survivor at 4
    assert frames(source) == shown  # survivor + remainder replay as one frame
    # A second step merges the survivor again into 7; it keeps the first seq.
    source2 = network("source2", pg_workers)
    stream(source2, "assistant.text_delta", 6, finish=True)
    assert compact(source2, keep_tail_events=4) == (1, 2)
    assert compact(source2, keep_tail_events=0) == (1, 3)
    survivor = next(row for row in transcript(source2) if row["seq"] == 7)
    assert survivor["payload"][events_db.MERGED_FROM_KEY] == 2
    publish(source2, 1)
    old_ops(source2)
    prune(source2)
    assert not set(FRAGMENTS) & set(event_ops(source2))
    assert frames(source2) == [*REPLY, ("message.user", "message 9")]


def test_a_neighbouring_run_that_does_not_cover_the_gap_is_no_proof(pg_workers):
    source = network("source", pg_workers)
    stream(source, "assistant.thinking_delta", 3)  # seqs 2-4
    stream(source, "assistant.text_delta", 3, finish=True)  # seqs 5-7, done at 8
    assert compact(source, keep_tail_events=0) == (2, 4)
    assert [row["seq"] for row in transcript(source)] == [1, 4, 7, 8]
    # The thinking survivor goes for another reason: its run now has no row,
    # and the next row is the text run's merged row, which starts above it.
    source.sql("DELETE FROM session_events WHERE session_id = 'chat' AND seq = 4")
    publish(source, 1)
    old_ops(source)
    prune(source)
    held = set(event_ops(source))
    assert {"chat|2", "chat|3", "chat|4"} <= held
    assert not {"chat|5", "chat|6"} & held  # covered by the text survivor at 7


NO_PROOF = {
    "legacy unmarked survivor": "UPDATE session_events SET payload = payload - 'merged_from_seq' "
                                "WHERE session_id = 'chat' AND seq = 7",
    "next row not a delta": "DELETE FROM session_events WHERE session_id = 'chat' AND seq = 7",
    "no later row": "DELETE FROM session_events WHERE session_id = 'chat' AND seq >= 7",
    "session deleted": "DELETE FROM sessions WHERE id = 'chat'",
    "survivor record missing": "DELETE FROM sync_records WHERE collection = 'session_events' "
                               "AND record_id = 'chat|7'",
    "survivor record deleted": "UPDATE sync_records SET deleted = TRUE WHERE collection = 'session_events' "
                               "AND record_id = 'chat|7'",
    "survivor record not newer": "UPDATE sync_records SET clock = (SELECT clock FROM sync_records "
                                 "WHERE collection = 'session_events' AND record_id = 'chat|2') "
                                 "WHERE collection = 'session_events' AND record_id = 'chat|7'",
    "survivor payload not an object": "UPDATE session_events SET payload = '[2]'::jsonb "
                                      "WHERE session_id = 'chat' AND seq = 7",
}


@pytest.mark.parametrize("damage", list(NO_PROOF), ids=list(NO_PROOF))
def test_a_missing_row_without_a_covering_merged_row_stays(pg_workers, damage):
    source = merged_chat(pg_workers)
    source.sql(NO_PROOF[damage])
    old_ops(source)
    prune(source)
    assert set(FRAGMENTS) <= set(event_ops(source))
    assert prune(source) == 0

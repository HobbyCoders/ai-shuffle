# ruff: noqa: F811
"""A worker back after a long absence fetches what changed, not every operation."""
import httpx
import pytest

from app.core import event_gateway, owner_auth
from app.db import database
from app.db import network as store
from app.db import session_events as events_db
from app.db.sessions import clear_session_conversation
from app.network import catalog, catch_up, engine, hub, peer_snapshot, transcripts, transport
from tests.core.network.harness import converge, owner_pref, set_owner_pref
from tests.core.network.test_transport import ServedBy, workers as workers


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(peer_snapshot, "_jobs", {})
    monkeypatch.setattr(hub, "_binding", lambda: None)
    monkeypatch.setattr(catch_up, "MIN_OPERATIONS", 20)
    for module in (hub, transcripts, catch_up):
        module.reset_for_tests()
    yield
    for module in (hub, transcripts, catch_up):
        module.reset_for_tests()


def say(worker, session_id, *texts, title=None):
    with worker.active():
        if database.get_session(session_id) is None:
            database.create_session(session_id=session_id, profile_id="default", project_id=None, title=session_id)
        if title:
            database.update_session(session_id, title=title)
        events_db.append_events(session_id, [
            {"type": "message.user", "payload": {"type": "message.user", "content": text}} for text in texts])
        engine.scan_all()
        catalog.publish_events(recent_only=False, limit=100_000)


@pytest.fixture
def pair(workers):
    """Two paired, converged workers; A runs the chat "kept"."""
    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Home", device_name="A")
        admission = engine.admit_device(device_id=b.device_id, signing_public=b.identity.signing_public,
                                        encryption_public=b.identity.encryption_public, name="B")
    with b.active():
        engine.enroll_from_response(admission, device_name="B")
        engine.finish_bootstrap()
    say(a, "kept", "one", "two")
    set_owner_pref(a, "colour", "old")
    converge([a, b])
    assert transcript(b, "kept") == transcript(a, "kept") != []
    return a, b, ServedBy(a, "https://a.example.com")


def transcript(worker, session_id):
    with worker.active():
        return [(e["seq"], e["payload"]) for e in events_db.get_events(session_id, 0)]


def records(worker):
    with worker.active():
        return {(r["collection"], r["record_id"]): (r["clock"], r["origin_device_id"], bool(r["deleted"]))
                for r in worker.sql("SELECT * FROM sync_records") if r["collection"] not in ("presence",)}


async def sync(b, served, **kwargs):
    with b.active():
        async with httpx.AsyncClient(transport=served.transport()) as client:
            link = transport.PeerLink(served.server.device_id, [served.base_url])
            return link, await link.sync_once(client, engine.context(), **kwargs)


async def fill(b, served, monkeypatch):
    monkeypatch.setattr(transcripts, "_link", lambda device_id: transport.PeerLink(device_id, [served.base_url]))
    with b.active():
        async with httpx.AsyncClient(transport=served.transport()) as client:
            return await transcripts.run_once(client)


def away(a):
    """What A does while B is off: many versions of few records, and a chat of its own."""
    for i in range(15):
        set_owner_pref(a, "colour", f"v{i}")
        say(a, "kept", f"while away {i}", title=f"Title {i}")
    say(a, "fresh", "hello", "again")


async def test_a_returning_worker_gets_current_state_in_one_step(pair, monkeypatch):
    a, b, served = pair
    away(a)
    applied, notified = [], []
    real = engine.apply_batch
    monkeypatch.setattr(engine, "apply_batch", lambda ops, **kw: (applied.extend(ops), real(ops, **kw))[1])
    with b.active():
        unsubscribe = engine.on_applied(lambda touched: notified.append(list(touched)))
    try:
        link, summary = await sync(b, served)
    finally:
        unsubscribe()
    assert [path for _, path in served.requests].count(catch_up.PATH) == 1
    assert applied == []  # nothing was replayed
    assert len(notified) == 1  # and the app was told once
    assert link.last_pass[1] == transport.PASS_CURRENT and "snapshot_required" not in summary
    with b.active():
        assert database.get_session("kept")["title"] == "Title 14"
        assert database.get_session("fresh") is not None
        assert transcripts.pending() and transcripts.session_pending("kept")
        with a.active():
            heads = store.local_watermarks()[a.device_id]
        assert store.local_watermarks()[a.device_id] == heads
    assert owner_pref(b, "colour") == "v14"
    asked = []
    serve = transcripts.serve
    monkeypatch.setattr(transcripts, "serve", lambda who, sessions, *rest: (asked.extend(sessions),
                                                                         serve(who, sessions, *rest))[1])
    assert await fill(b, served, monkeypatch)
    assert {entry["id"]: entry["after"] for entry in asked} == {"kept": 2, "fresh": 0}  # only what is missing
    for session_id in ("kept", "fresh"):
        assert transcript(b, session_id) == transcript(a, session_id)
    assert records(b) == records(a)


async def test_a_short_absence_still_uses_operations(pair):
    a, b, served = pair
    set_owner_pref(a, "colour", "new")
    await sync(b, served)
    assert catch_up.PATH not in [path for _, path in served.requests]
    assert owner_pref(b, "colour") == "new"


async def test_an_absence_longer_than_the_log_needs_no_full_copy(pair, monkeypatch):
    a, b, served = pair
    away(a)
    with a.active(), store.get_db() as conn:
        conn.cursor().execute("DELETE FROM sync_ops WHERE seq > 3 AND seq < "
                              "(SELECT MAX(seq) FROM sync_ops WHERE origin_device_id = %s)", (a.device_id,))
    _, summary = await sync(b, served)
    paths = [path for _, path in served.requests]
    assert paths.count(catch_up.PATH) == 1 and "/api/v1/network/peer/state" not in paths
    assert "snapshot_required" not in summary
    assert owner_pref(b, "colour") == "v14"
    assert await fill(b, served, monkeypatch)
    assert transcript(b, "kept") == transcript(a, "kept") and records(b) == records(a)


async def test_edits_and_deletions_on_both_sides_follow_the_usual_rules(pair, monkeypatch):
    a, b, served = pair
    say(a, "gone", "soon deleted")
    set_owner_pref(b, "mine", "before")
    converge([a, b])
    away(a)
    with a.active():
        database.delete_session("gone")
        engine.scan_all()
    # B edited, unsynced and unsigned, before it reached A again; A changed the same record.
    set_owner_pref(a, "mine", "changed on A")
    with b.active():
        database.set_user_preference("admin", owner_auth.preference_identity(), "mine", "edited offline")
    await sync(b, served)
    with b.active():
        assert database.get_session("gone") is None
        assert b.sql("SELECT COUNT(*) AS n FROM session_events WHERE session_id = 'gone'")[0]["n"] == 0
    assert await fill(b, served, monkeypatch)
    converge([a, b])
    assert owner_pref(a, "mine") == owner_pref(b, "mine")
    with b.active():  # the losing edit is kept as a conflict, not dropped
        assert b.sql("SELECT COUNT(*) AS n FROM sync_conflicts WHERE collection = 'user_preferences'")[0]["n"] >= 1
    mine, theirs = records(b), records(a)
    # A mirror drops the records of a deleted chat's events; its owner keeps them.
    assert mine == {key: value for key, value in theirs.items() if not key[1].startswith("gone|")}


async def test_a_failed_catch_up_replays_the_operations(pair, monkeypatch):
    a, b, served = pair
    away(a)
    monkeypatch.setattr(catch_up, "serve", lambda *_: (_ for _ in ()).throw(ValueError("cannot answer")))
    link, _ = await sync(b, served)
    assert link._catch_up_failures == 1 and link._catch_up_retry_at > 0
    assert owner_pref(b, "colour") == "v14"
    assert transcript(b, "kept") == transcript(a, "kept") and records(b) == records(a)


async def test_replies_continue_where_the_last_one_ended(pair, monkeypatch):
    a, b, served = pair
    away(a)
    monkeypatch.setattr(catch_up, "REPLY_BYTES", 1)
    await sync(b, served)
    assert [path for _, path in served.requests].count(catch_up.PATH) > 3
    assert await fill(b, served, monkeypatch)
    assert records(b) == records(a) and transcript(b, "kept") == transcript(a, "kept")


async def test_a_catch_up_cut_off_midway_keeps_the_old_position(pair, monkeypatch):
    a, b, served = pair
    away(a)
    monkeypatch.setattr(catch_up, "REPLY_BYTES", 1)
    with b.active():
        run = catch_up.CatchUp(a.device_id, store.local_watermarks())
        request = run.request()
        with a.active():
            reply = catch_up.serve(b.device_id, request)
        run.apply(reply)
        assert not run.done
        assert store.local_watermarks() == run.marks and not transcripts.pending()
        # Its answer for another request, or altered, is refused.
        with pytest.raises(ValueError, match="does not answer"):
            run.apply(reply)
        with pytest.raises(ValueError, match="did not verify"):
            run.apply({**reply, "position": run.position})
    await sync(b, served)
    assert await fill(b, served, monkeypatch)
    assert records(b) == records(a) and transcript(b, "kept") == transcript(a, "kept")


async def test_a_worker_with_gaps_does_not_serve_and_causes_no_full_copy(pair, monkeypatch):
    a, b, served = pair
    away(a)
    with a.active():
        monkeypatch.setattr(catch_up.peer_snapshot, "_refuse_partial",
                            lambda: (_ for _ in ()).throw(ValueError("This worker is still receiving its transcripts")))
        with store.get_db() as conn:
            conn.cursor().execute("DELETE FROM sync_ops WHERE origin_device_id = %s AND seq = "
                                  "(SELECT MAX(seq) - 3 FROM sync_ops WHERE origin_device_id = %s)",
                                  (a.device_id, a.device_id))
    link, summary = await sync(b, served)
    assert summary["snapshot_deferred"] and link._catch_up_failures == 0
    assert "/api/v1/network/peer/state" not in [path for _, path in served.requests]


async def test_a_live_event_that_overtook_the_history_makes_open_readers_reload(pair, monkeypatch):
    a, b, served = pair
    away(a)
    await sync(b, served)
    say(a, "kept", "live")
    await sync(b, served)  # one operation: applied above the missing history
    with b.active():
        epoch = events_db.get_reader_epoch("kept")
    assert await fill(b, served, monkeypatch)
    with b.active():
        assert events_db.get_reader_epoch("kept") != epoch
    assert transcript(b, "kept") == transcript(a, "kept")


async def test_a_push_leaves_a_large_backlog_to_the_peer_for_a_while(pair, monkeypatch):
    a, b, _ = pair
    away(a)
    monkeypatch.setattr(transport, "BATCH_LIMIT", 10)
    to_b = ServedBy(b, "https://b.example.com")
    link, summary = await sync(a, to_b)
    assert summary["sent"] == 0 and summary["unsettled"]
    assert owner_pref(b, "colour") == "old"
    # B never asked (it cannot reach A): send it after all.
    link._push_waits_since -= transport.CATCH_UP_PUSH_WAIT_SECONDS + 1
    with a.active():
        async with httpx.AsyncClient(transport=to_b.transport()) as client:
            assert (await link.sync_once(client, engine.context()))["sent"] > 20
    assert owner_pref(b, "colour") == "v14"


async def test_each_absence_waits_for_the_peer_anew(pair):
    a, b, served = pair
    to_b = ServedBy(b, "https://b.example.com")
    link = None
    for round_ in range(2):
        away(a)
        with a.active():
            async with httpx.AsyncClient(transport=to_b.transport()) as client:
                link = link or transport.PeerLink(b.device_id, [to_b.base_url])
                assert (await link.sync_once(client, engine.context()))["sent"] == 0, round_
        await sync(b, served)
        transport._served.clear()  # A's next pass is a while later, with nothing left to send
        with a.active():
            async with httpx.AsyncClient(transport=to_b.transport()) as client:
                await link.sync_once(client, engine.context())
        assert link._push_waits_since is None


@pytest.mark.parametrize("pruned", [False, True])
async def test_a_chat_rewritten_shorter_while_away_keeps_no_old_messages(pair, monkeypatch, pruned):
    a, b, served = pair
    say(a, "kept", *(f"old {i}" for i in range(30)))
    converge([a, b])
    away(a)
    with a.active():
        clear_session_conversation("kept")
    say(a, "kept", "new one", "new two")
    if pruned:
        with a.active(), store.get_db() as conn:
            conn.cursor().execute("DELETE FROM sync_ops WHERE origin_device_id = %s AND collection = 'session_events' "
                                  "AND seq < (SELECT MAX(seq) FROM sync_ops)", (a.device_id,))
    await sync(b, served)
    assert [path for _, path in served.requests].count(catch_up.PATH) == 1
    assert await fill(b, served, monkeypatch)
    assert transcript(b, "kept") == transcript(a, "kept")
    assert len(transcript(b, "kept")) == 2
    # Deletions of events B never held are not sent (as in a first copy).
    mine, theirs = records(b), records(a)
    assert {key: theirs.get(key) for key in mine} == mine
    assert all(theirs[key][2] for key in theirs.keys() - mine.keys())


async def test_the_chat_on_screen_is_filled_first(pair, monkeypatch):
    a, b, served = pair
    away(a)
    for name in ("x", "y", "z"):
        say(a, name, "newer")
    gateway = event_gateway.EventGateway()
    monkeypatch.setattr(gateway, "_ensure_listener", lambda: None)
    monkeypatch.setattr(event_gateway, "get_gateway", lambda: gateway)
    gateway.subscribe("kept")
    await sync(b, served)
    with b.active():
        _, requests = transcripts._next_requests()
    assert requests[0]["id"] == "kept" and len(requests) == 5

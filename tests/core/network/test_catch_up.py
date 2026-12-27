# ruff: noqa: F811
"""A worker back after a long absence fetches what changed, not every operation."""
import asyncio
import threading
import time

import httpx
import pytest

from app.core import event_gateway, owner_auth
from app.db import database
from app.db import network as store
from app.db import session_events as events_db
from app.db.sessions import clear_session_conversation
from app.network import catalog, catch_up, engine, hub, peer_snapshot, transcripts, transport
from tests.core.network.harness import converge, exchange, join, owner_pref, set_owner_pref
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


def away(a, chat="kept"):
    """What A does while B is off: many versions of few records, and a new chat."""
    for i in range(15):
        set_owner_pref(a, "colour", f"v{i}")
        say(a, chat, f"while away {i}", title=f"Title {i}")
    say(a, f"{chat}-2" if chat != "kept" else "fresh", "hello", "again")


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
    assert [path for _, path in served.requests].count(catch_up.PATH) == 2  # the records, then the events
    assert applied == []  # nothing was replayed
    assert {c for c, _, _ in notified[0]} >= {"sessions", "user_preferences"}  # the app was told once,
    assert all({c for c, _, _ in touched} == {"session_events"} for touched in notified[1:])  # then per chat
    assert len(notified) == 3
    assert link.last_pass[1] == transport.PASS_CURRENT and "snapshot_required" not in summary
    with b.active():
        assert database.get_session("kept")["title"] == "Title 14"
        assert database.get_session("fresh") is not None
        assert not transcripts.pending()  # nothing is owed: it may serve others at once
        with a.active():
            heads = store.local_watermarks()[a.device_id]
        assert store.local_watermarks()[a.device_id] == heads
    assert owner_pref(b, "colour") == "v14"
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
    assert paths.count(catch_up.PATH) == 2 and "/api/v1/network/peer/state" not in paths
    assert "snapshot_required" not in summary
    assert owner_pref(b, "colour") == "v14"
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
    assert [path for _, path in served.requests].count(catch_up.PATH) > 15  # one item each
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
        assert store.local_watermarks() == run.marks
        # Its answer for another request, or altered, is refused.
        with pytest.raises(ValueError, match="does not answer"):
            run.apply(reply)
        with pytest.raises(ValueError, match="did not verify"):
            run.apply({**reply, "position": run.position})
    await sync(b, served)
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
    assert catch_up.PATH in [path for _, path in served.requests]
    assert transcript(b, "kept") == transcript(a, "kept")
    assert len(transcript(b, "kept")) == 2
    assert records(b) == records(a)  # deletions included, for a worker that asks B next


async def test_the_chat_on_screen_is_filled_first(pair, monkeypatch):
    a, b, served = pair
    away(a)
    for name in ("x", "y", "z"):
        say(a, name, "newer")
    gateway = event_gateway.EventGateway()
    monkeypatch.setattr(gateway, "_ensure_listener", lambda: None)
    monkeypatch.setattr(event_gateway, "get_gateway", lambda: gateway)
    gateway.subscribe("kept")
    asked, serve = [], catch_up.serve
    monkeypatch.setattr(catch_up, "serve", lambda who, body: (asked.append(body), serve(who, body))[1])
    await sync(b, served)
    chats = [entry["id"] for body in asked for entry in body.get("sessions", ())]
    assert chats[0] == "kept" and sorted(chats) == ["fresh", "kept", "x", "y", "z"]


def answer(server, client, request):
    with server.active():
        return catch_up.serve(client.device_id, request)


def catch_up_run(client, server):
    """A catch-up of ``client`` from ``server`` with its first reply fetched but not applied."""
    with client.active():
        run = catch_up.CatchUp(server.device_id, store.local_watermarks())
        return run, answer(server, client, run.request())


def finish(client, server, run, reply):
    with client.active():
        run.apply(reply)
        while not run.done:
            run.apply(answer(server, client, run.request()))


async def test_two_returning_workers_answer_each_other(pair):
    a, b, _ = pair
    away(a)
    for i in range(25):
        say(b, "of-b", f"b {i}")
    # Both ask before either has applied anything.
    first, second = catch_up_run(b, a), catch_up_run(a, b)
    finish(b, a, *first)
    finish(a, b, *second)
    for session_id in ("kept", "fresh", "of-b"):
        assert transcript(a, session_id) == transcript(b, session_id) != []
    with a.active():
        mine = store.local_watermarks()
    with b.active():
        assert store.local_watermarks() == mine


async def test_a_relay_passes_deletions_on(pair, workers):
    a, b, served = pair
    c = workers("c")
    join(a, c)
    converge([a, b, c])
    say(a, "kept", *(f"old {i}" for i in range(30)))
    converge([a, c])
    assert len(transcript(c, "kept")) == 32 and len(transcript(b, "kept")) == 2
    with a.active():
        clear_session_conversation("kept")
    away(a)
    await sync(b, served)
    assert transcript(b, "kept") == transcript(a, "kept")
    await sync(c, ServedBy(b, "https://b.example.com"))
    assert transcript(c, "kept") == transcript(a, "kept")
    with b.active():
        held = store.local_watermarks()
    with c.active():
        assert store.local_watermarks()[a.device_id] == held[a.device_id]


async def test_a_restored_worker_still_gets_proof_from_one_that_caught_up(pair):
    a, b, served = pair
    with a.active():
        before = [r["ingest_id"] for r in a.sql("SELECT ingest_id FROM sync_ops")]
        incarnation = a.identity.incarnation
    away(a)
    await sync(b, served)
    # A comes back from a backup taken before; nothing was written since the catch-up.
    a.sql(f"DELETE FROM sync_ops WHERE ingest_id NOT IN ({','.join(map(str, before))})")
    a.raw.commit()
    await sync(a, ServedBy(b, "https://b.example.com"))
    with a.active():
        assert engine.require_context().identity.incarnation > incarnation


async def test_a_peer_removed_while_its_answer_is_read_gets_none(pair, monkeypatch):
    a, b, _ = pair
    away(a)
    read = catch_up._record_pages

    def removed_meanwhile(*args):
        pages = read(*args)
        engine.revoke_device(b.device_id)
        return pages

    monkeypatch.setattr(catch_up, "_record_pages", removed_meanwhile)
    with pytest.raises(ValueError, match="Membership changed"):
        catch_up_run(b, a)


async def test_admissions_apply_in_order_and_a_late_one_is_withdrawn(pair, workers):
    a, b, served = pair
    others = [workers(name) for name in "cdefgh"]
    # Each admits the next one, so whatever their ids, some certificate sorts before its issuer's.
    chain = [a, *others]
    for inviter, joiner in zip(chain, chain[1:]):
        join(inviter, joiner)
    converge(chain)
    away(a)
    await sync(b, served)
    with b.active():
        members = engine.require_context().members
        assert {w.device_id for w in others} <= {m.device_id for m in members.values() if m.status == "active"}

    # C admits X after the point at which A, which has not heard of it, removes C.
    c, x, d = others[0], workers("x"), others[1]
    converge([a, b, c, d])
    with c.active():
        public = x.identity
        engine.admit_device(device_id=x.device_id, signing_public=public.signing_public,
                            encryption_public=public.encryption_public, name="X")
    away(c, "of-c")
    from_c = ServedBy(c, "https://c.example.com")
    await sync(b, from_c)
    assert catch_up.PATH in [path for _, path in from_c.requests]
    with b.active():
        assert engine.require_context().member(x.device_id).status == "active"
    with a.active():
        engine.revoke_device(c.device_id)
    exchange(a, b)
    with b.active():
        assert engine.require_context().member(x.device_id).status == "revoked"


async def test_a_fork_keeps_its_parent_whatever_their_ids(pair):
    a, b, served = pair
    away(a)
    say(a, "z-parent", "one")
    with a.active():
        for session_id, parent in (("m-child", "z-parent"), ("a-grandchild", "m-child")):
            database.create_session(session_id=session_id, profile_id="default", project_id=None, title=session_id,
                                    parent_session_id=parent)
        engine.scan_all()
        catalog.publish_owned()
    await sync(b, served)
    with b.active():
        assert database.get_session("m-child")["parent_session_id"] == "z-parent"
        assert database.get_session("a-grandchild")["parent_session_id"] == "m-child"


def test_a_position_never_claims_an_incarnation_that_was_skipped():
    marks, theirs = {"x": {"2": 5}}, {"x": {"1": 90, "2": 40}, "me": {"1": 500}}
    assert catch_up._missing(marks, theirs, "me") == {"x": {"2": 40}}
    assert catch_up.deficit(marks, theirs, "me") == 35


async def test_a_gap_in_one_stream_does_not_stop_the_others(pair, workers):
    a, b, _ = pair
    c = workers("c")
    join(a, c)
    converge([a, b, c])
    away(c, "of-c")
    await sync(a, ServedBy(c, "https://c.example.com"))  # A holds no operations for what it skipped
    set_owner_pref(a, "colour", "from a")
    # Only A can reach B, so B's own catch-up never comes.
    to_b = ServedBy(b, "https://b.example.com")
    link, summary = await sync(a, to_b)
    assert summary["sent"] == 0 and summary["unsettled"]
    link._push_waits_since -= transport.CATCH_UP_PUSH_WAIT_SECONDS + 1
    with a.active():
        async with httpx.AsyncClient(transport=to_b.transport()) as client:
            assert (await link.sync_once(client, engine.context()))["sent"] >= 1
    assert owner_pref(b, "colour") == "from a"


async def test_replies_of_deletions_are_bounded(pair, monkeypatch):
    a, b, served = pair
    say(a, "kept", *(f"old {i}" for i in range(60)))
    converge([a, b])
    with a.active():
        clear_session_conversation("kept")
    away(a)
    monkeypatch.setattr(catch_up, "REPLY_BYTES", 10 * catch_up.RECORD_COST)
    sizes, serve = [], catch_up.serve

    def measured(who, body):
        reply = serve(who, body)
        sizes.append(sum(chunk["count"] for chunk in reply.get("chunks") or [p["chunk"] for p in reply["parts"]]))
        return reply

    monkeypatch.setattr(catch_up, "serve", measured)
    await sync(b, served)
    assert max(sizes) <= 45 and len(sizes) > 5
    assert records(b) == records(a) and transcript(b, "kept") == transcript(a, "kept")


async def test_a_lost_connection_goes_on_where_it_was(pair, monkeypatch):
    a, b, served = pair
    away(a)
    monkeypatch.setattr(catch_up, "REPLY_BYTES", 1)
    replies, handler = [], served.handler

    def flaky(request):
        if request.url.path == catch_up.PATH:
            replies.append(request)
            if len(replies) in (4, 5):  # the retry too
                raise httpx.ReadError("cut")
        return handler(request)

    monkeypatch.setattr(served, "handler", flaky)
    started, real = [], catch_up._list_changes
    monkeypatch.setattr(catch_up, "_list_changes", lambda *args: (started.append(1), real(*args))[1])
    with b.active():
        async with httpx.AsyncClient(transport=served.transport()) as client:
            link = transport.PeerLink(a.device_id, [served.base_url])
            with pytest.raises(httpx.ReadError):
                await link.sync_once(client, engine.context())
            await link.sync_once(client, engine.context())
    assert started == [1]  # one catch-up, over both passes
    assert records(b) == records(a) and transcript(b, "kept") == transcript(a, "kept")


async def test_a_cancelled_pass_notes_what_its_last_step_committed(pair, monkeypatch):
    a, b, served = pair
    away(a)
    entered, notified, real = threading.Event(), [], catch_up.CatchUp._apply_records

    def slow(self, reply):
        entered.set()
        time.sleep(0.3)
        real(self, reply)

    monkeypatch.setattr(catch_up.CatchUp, "_apply_records", slow)
    with b.active():
        unsubscribe = engine.on_applied(lambda touched: notified.extend(touched))
        async with httpx.AsyncClient(transport=served.transport()) as client:
            link = transport.PeerLink(a.device_id, [served.base_url])
            task = asyncio.create_task(link.sync_once(client, engine.context()))
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert transport._receiving_state is None
            assert ("sessions", "kept", "upsert") in notified  # committed, so announced
            assert link._catch_up_run.position is None
            await link.sync_once(client, engine.context())
        unsubscribe()
    assert records(b) == records(a) and transcript(b, "kept") == transcript(a, "kept")

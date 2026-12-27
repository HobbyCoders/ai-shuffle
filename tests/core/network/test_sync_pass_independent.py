"""One peer's sync pass does not wait for another's.

A worker with two peers runs their passes side by side, so a peer that is
slow, catching up or timing out no longer delays the others. A pass still
runs one exchange at a time per peer, and while the outbox is held (startup
rollback protection) the peers are compared one after another as before.

The push to a peer stops at a time budget, and the next pass continues where
it stopped.
"""
import asyncio
import contextlib
import json
import time

import httpx
import pytest

from app.db import network as store
from app.network import blobs, engine, transport
from tests.core.network.harness import owner_pref, set_owner_pref
from tests.core.network.test_ownership_revocation import Network, _network

QUIET = {"received": 0, "sent": 0}


async def _until(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "the expected state was not reached"
        await asyncio.sleep(0.01)


@pytest.fixture
def trio(workers, monkeypatch):
    """Worker A with two dialable peers, B and C. Tests stub the exchange itself."""
    a, b, c = _network(workers, "a", "b", "c")
    with a.active():
        store.touch_member(b.device_id, endpoints=["https://b.example.com"])
        store.touch_member(c.device_id, endpoints=["https://c.example.com"])

    async def no_missing_blobs(limit=4):
        return 0

    monkeypatch.setattr(blobs, "fetch_missing", no_missing_blobs)
    return a, b, c


async def _stop(task):
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_a_wake_reaches_a_healthy_peer_while_another_peer_is_still_syncing(trio, monkeypatch):
    a, b, c = trio
    calls, release = [], asyncio.Event()

    async def sync_once(self, client, ctx, catch_up=False):
        calls.append(self.device_id)
        if self.device_id == b.device_id:
            await release.wait()
        return dict(QUIET)

    monkeypatch.setattr(transport.PeerLink, "sync_once", sync_once)
    monkeypatch.setattr(transport, "SYNC_PASS_WAIT_SECONDS", 0.05)
    with a.active():
        loop = asyncio.create_task(transport.sync_loop())
        try:
            await _until(lambda: {b.device_id, c.device_id} <= set(calls))
            transport._kick()  # a local write, while B's pass is still running
            await _until(lambda: calls.count(c.device_id) == 2)
            assert calls.count(b.device_id) == 1  # one pass per peer at a time
            release.set()
            # The pass that found B busy runs it again once it is free.
            await _until(lambda: calls.count(b.device_id) == 2)
        finally:
            await _stop(loop)


async def test_a_pass_runs_its_peers_side_by_side_and_returns_every_result(trio, monkeypatch):
    a, b, c = trio
    started, both = set(), asyncio.Event()

    async def sync_once(self, client, ctx, catch_up=False):
        started.add(self.device_id)
        if len(started) == 2:
            both.set()
        await both.wait()  # returns only once the other peer's pass has started too
        return {"received": 1, "sent": 0}

    monkeypatch.setattr(transport.PeerLink, "sync_once", sync_once)
    with a.active():
        async with httpx.AsyncClient() as client:
            results = await asyncio.wait_for(transport.sync_pass(client), 5)
        assert set(results) == {b.device_id, c.device_id}
        assert set(transport.online_devices()) == {b.device_id, c.device_id}
        assert all(link.failures == 0 for link in transport._links.values())


async def test_a_failing_peer_backs_off_alone(trio, monkeypatch):
    a, b, c = trio

    async def sync_once(self, client, ctx, catch_up=False):
        if self.device_id == b.device_id:
            raise transport.PeerError("HTTP 502 unreachable")
        return dict(QUIET)

    monkeypatch.setattr(transport.PeerLink, "sync_once", sync_once)
    with a.active():
        async with httpx.AsyncClient() as client:
            assert set(await transport.sync_pass(client)) == {c.device_id}
        failed, healthy = transport._links[b.device_id], transport._links[c.device_id]
        assert failed.failures == 1 and failed.backoff_until > time.monotonic() and "502" in failed.last_error
        assert healthy.failures == 0 and healthy.backoff_until == 0.0


async def test_a_held_outbox_still_compares_one_peer_at_a_time(trio, monkeypatch):
    a, b, c = trio
    running = most = 0

    async def sync_once(self, client, ctx, catch_up=False):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.01)
        running -= 1
        return dict(QUIET)

    monkeypatch.setattr(transport.PeerLink, "sync_once", sync_once)
    with a.active():
        engine.hold_outbox(True)
        try:
            async with httpx.AsyncClient() as client:
                results = await transport.sync_pass(client)
            # Neither stub compared streams, and both peers have addresses: the hold stays.
            assert engine.outbox_held()
        finally:
            engine.hold_outbox(False)
        assert most == 1 and set(results) == {b.device_id, c.device_id}
        assert {b.device_id, c.device_id} <= transport._tried_since_hold


async def test_a_late_busy_pass_wakes_the_loop_and_a_late_quiet_one_does_not(trio, monkeypatch):
    a, b, c = trio
    calls, release = [], asyncio.Event()
    answers = {b.device_id: {"received": 3, "sent": 0}}

    async def sync_once(self, client, ctx, catch_up=False):
        calls.append(self.device_id)
        if self.device_id == b.device_id and calls.count(b.device_id) <= 2:
            await release.wait()
            release.clear()
        return dict(answers.get(self.device_id, QUIET))

    monkeypatch.setattr(transport.PeerLink, "sync_once", sync_once)
    monkeypatch.setattr(transport, "SYNC_PASS_WAIT_SECONDS", 0.05)
    with a.active():
        loop = asyncio.create_task(transport.sync_loop())
        try:
            await _until(lambda: {b.device_id, c.device_id} <= set(calls))
            await asyncio.sleep(0.2)  # the pass gave up waiting; the loop rests for SYNC_IDLE_SECONDS
            release.set()
            # B's late pass pulled operations: the loop follows up without waiting out the rest.
            await _until(lambda: calls.count(b.device_id) == 2)
            await asyncio.sleep(0.2)
            answers.clear()
            seen = len(calls)
            release.set()
            # This late pass was quiet: nothing to follow up, the loop keeps resting.
            await asyncio.sleep(0.3)
            assert len(calls) == seen
        finally:
            await _stop(loop)


async def test_an_unfinished_push_continues_without_the_idle_rest(trio, monkeypatch):
    a, b, c = trio
    calls = []

    async def sync_once(self, client, ctx, catch_up=False):
        calls.append(self.device_id)
        if self.device_id == b.device_id and calls.count(b.device_id) == 1:
            return {"received": 0, "sent": 500, "more": True}
        return dict(QUIET)

    monkeypatch.setattr(transport.PeerLink, "sync_once", sync_once)
    with a.active():
        loop = asyncio.create_task(transport.sync_loop())
        try:
            await _until(lambda: calls.count(b.device_id) == 2, timeout=2.0)
        finally:
            await _stop(loop)


async def test_stopping_the_loop_cancels_passes_still_running(trio, monkeypatch):
    a, b, c = trio
    started, cancelled = set(), set()

    async def sync_once(self, client, ctx, catch_up=False):
        started.add(self.device_id)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.add(self.device_id)
            raise

    monkeypatch.setattr(transport.PeerLink, "sync_once", sync_once)
    monkeypatch.setattr(transport, "SYNC_PASS_WAIT_SECONDS", 0.05)
    with a.active():
        loop = asyncio.create_task(transport.sync_loop())
        await _until(lambda: started == {b.device_id, c.device_id})
        await asyncio.sleep(0.2)  # past the pass's wait: both run in the background now
        await _stop(loop)
        assert cancelled == {b.device_id, c.device_id}
        assert not transport._link_passes


async def test_a_revoked_peers_pass_is_cancelled_at_the_next_pass(trio, monkeypatch):
    a, b, c = trio
    started, cancelled = set(), set()

    async def sync_once(self, client, ctx, catch_up=False):
        started.add(self.device_id)
        if self.device_id != b.device_id:
            return dict(QUIET)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.add(self.device_id)
            raise

    monkeypatch.setattr(transport.PeerLink, "sync_once", sync_once)
    monkeypatch.setattr(transport, "SYNC_PASS_WAIT_SECONDS", 0.05)
    with a.active():
        loop = asyncio.create_task(transport.sync_loop())
        try:
            await _until(lambda: started == {b.device_id, c.device_id})
            await asyncio.sleep(0.2)  # B's pass runs in the background now
            engine.revoke_device(b.device_id)
            transport._kick()
            await _until(lambda: cancelled == {b.device_id})
            assert b.device_id not in transport._links and c.device_id in transport._links
        finally:
            await _stop(loop)


async def test_leaving_the_network_cancels_passes_still_running(trio, monkeypatch):
    a, b, c = trio
    started, cancelled = set(), set()

    async def sync_once(self, client, ctx, catch_up=False):
        started.add(self.device_id)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.add(self.device_id)
            raise

    monkeypatch.setattr(transport.PeerLink, "sync_once", sync_once)
    monkeypatch.setattr(transport, "SYNC_PASS_WAIT_SECONDS", 0.05)
    with a.active():
        loop = asyncio.create_task(transport.sync_loop())
        try:
            await _until(lambda: started == {b.device_id, c.device_id})
            # Called from another thread, as the leave request does.
            await asyncio.to_thread(transport.forget_peers)
            await _until(lambda: cancelled == {b.device_id, c.device_id})
        finally:
            await _stop(loop)


async def test_a_stalled_file_fetch_does_not_hold_up_the_next_pass(trio, monkeypatch):
    a, b, c = trio
    passes, fetches, cancelled, release = [], [], [], asyncio.Event()

    async def sync_once(self, client, ctx, catch_up=False):
        passes.append(self.device_id)
        return dict(QUIET)

    async def fetch_missing(limit=4):
        fetches.append(limit)
        try:
            await release.wait()  # a holder that does not answer the file request
        except asyncio.CancelledError:
            cancelled.append(len(fetches))
            raise
        release.clear()
        return 1

    monkeypatch.setattr(transport.PeerLink, "sync_once", sync_once)
    monkeypatch.setattr(blobs, "fetch_missing", fetch_missing)
    monkeypatch.setattr(transport, "SYNC_PASS_WAIT_SECONDS", 0.05)
    with a.active():
        loop = asyncio.create_task(transport.sync_loop())
        try:
            await _until(lambda: len(fetches) == 1)
            await asyncio.sleep(0.2)  # the loop gave up waiting for the fetch and rests
            transport._kick()  # a local write
            await _until(lambda: passes.count(c.device_id) == 2)
            assert len(fetches) == 1  # one file catch-up at a time
            release.set()
            # The late fetch brought a file: the loop follows up and fetches the next.
            await _until(lambda: len(fetches) == 2 and passes.count(c.device_id) == 3)
        finally:
            await _stop(loop)
        assert cancelled == [2] and transport._file_catch_up is None  # ended with the loop


def _on_request(net, name, suffix, edit):
    """``name`` answers requests to ``suffix`` with ``edit(response)``."""
    served = net.served[name]
    handler = served.handler

    def answer(request):
        response = handler(request)
        if str(request.url).split("?")[0].endswith(suffix) and response.status_code == 200:
            return edit(response)
        return response

    served.handler = answer


async def test_a_push_stops_when_the_peer_is_revoked_while_it_runs(workers, monkeypatch):
    a, b = _network(workers, "a", "b")
    net = Network(monkeypatch, b=b)
    for i in range(7):
        set_owner_pref(a, f"k{i}", i)
    monkeypatch.setattr(transport, "BATCH_LIMIT", 3)

    def revoke(response):
        engine.revoke_device(b.device_id)  # as A: another peer's pass or a request can do this mid-push
        return response

    _on_request(net, "b", "/peer/ops", revoke)
    async with httpx.AsyncClient() as client:
        with a.active():
            store.touch_member(b.device_id, endpoints=[net.url("b")])
            link = transport.PeerLink(b.device_id, [net.url("b")])
            summary = await link.sync_once(client, engine.context())
            assert engine.context().member(b.device_id).status == "revoked"
    # The batch in flight was sent; nothing followed it.
    assert summary["sent"] == 3
    assert net.requests("b").count(("POST", "/api/v1/network/peer/ops")) == 1


@contextlib.asynccontextmanager
async def _refused_while_others_waited(workers, monkeypatch, peers="bc", refusing="b"):
    """A needs a state copy from each of its peers. B had the turn and could
    not serve it; the other peers' passes waited behind B meanwhile, in
    order. Peers in ``refusing`` cannot serve the copy. Yields A, its links,
    the peers asked for the copy so far, and the client to sync with."""
    a, *others = _network(workers, "a", *peers)
    net = Network(monkeypatch, **dict(zip(peers, others)))
    for name in peers:  # each tells A it needs a full state copy, and is too old to offer a catch-up
        net.served[name].catch_up = False
        _on_request(net, name, "/peer/exchange",
                    lambda response: httpx.Response(200, json={**response.json(), "snapshot_required": True}))
    cannot_serve = {worker.device_id for name, worker in zip(peers, others) if name in refusing}
    asked, asking, refuse = [], asyncio.Event(), asyncio.Event()

    async def receive_state(self, client, ctx, *, on_wait=None, held_view=None):
        asked.append(self.device_id)
        if self.device_id not in cannot_serve:
            return 0
        asking.set()
        await refuse.wait()
        raise transport.PeerStateUnavailable("HTTP 409 still receiving")

    monkeypatch.setattr(transport.PeerLink, "receive_state", receive_state)
    links = {}
    async with httpx.AsyncClient() as client:
        with a.active():
            for name, worker in zip(peers, others):
                store.touch_member(worker.device_id, endpoints=[net.url(name)])
                links[name] = transport._links[worker.device_id] = transport.PeerLink(
                    worker.device_id, [net.url(name)])
            ctx = engine.context()
            first = asyncio.create_task(links["b"].sync_once(client, ctx))
            await asyncio.wait_for(asking.wait(), 5)
            # B has the copy slot: the others keep exchanging and wait their turn.
            for name in peers[1:]:
                assert (await links[name].sync_once(client, ctx))["snapshot_deferred"] is True
            assert asked == [links["b"].device_id]
            refuse.set()
            assert (await first)["snapshot_deferred"] is True  # B cannot serve it yet
        yield a, links, asked, client


async def test_a_peer_that_cannot_serve_a_state_copy_gives_the_next_turn_to_one_that_waited(workers, monkeypatch):
    async with _refused_while_others_waited(workers, monkeypatch) as (a, links, asked, client):
        b, c = links["b"].device_id, links["c"].device_id
        with a.active():
            ctx = engine.context()
            # B answers first again, twice: C's exchange is the slower one and
            # local writes keep starting passes. The turn stays C's.
            for _ in range(2):
                assert (await links["b"].sync_once(client, ctx))["snapshot_deferred"] is True
            assert asked == [b]
            await links["c"].sync_once(client, ctx)
            assert asked == [b, c]
            # Nobody waits behind B now: it asks again on its next pass.
            await links["b"].sync_once(client, ctx)
            assert asked == [b, c, b]


async def test_peers_that_cannot_serve_a_state_copy_do_not_pass_the_turn_between_them(workers, monkeypatch):
    async with _refused_while_others_waited(workers, monkeypatch, peers="bcd", refusing="bc") as (
            a, links, asked, client):
        b, c, d = (links[name].device_id for name in "bcd")
        with a.active():
            ctx = engine.context()
            # C waited longest, so it is asked next; it cannot serve either.
            # B and C answer before D every time, and queue behind it.
            assert (await links["b"].sync_once(client, ctx))["snapshot_deferred"] is True
            assert (await links["c"].sync_once(client, ctx))["snapshot_deferred"] is True
            assert asked == [b, c]
            for name in "bc":
                assert (await links[name].sync_once(client, ctx))["snapshot_deferred"] is True
            assert asked == [b, c]
            await links["d"].sync_once(client, ctx)  # D can serve it
            assert asked == [b, c, d]


@pytest.mark.parametrize("gone", ["backs off", "is removed"])
async def test_a_state_copy_turn_ends_when_the_peer_that_waited_cannot_take_it(workers, monkeypatch, gone):
    async with _refused_while_others_waited(workers, monkeypatch) as (a, links, asked, client):
        b, c = links["b"].device_id, links["c"].device_id
        with a.active():
            if gone == "backs off":
                links["c"].note_failure()
            else:
                del transport._links[c]
            await links["b"].sync_once(client, engine.context())
            assert asked == [b, b]


class _FrozenView:
    """B answers as itself, but always reports the same view of A's stream.

    That is what a peer does while it holds pushed operations out of its
    stream (they wait for a dependency): its watermark does not move.
    """

    def __init__(self, net, name, origin):
        self.served, self.origin, self.pushed = net.served[name], origin, []
        self._handler, self._frozen = self.served.handler, None
        self.served.handler = self.handler

    def handler(self, request):
        response = self._handler(request)
        path = str(request.url).split("?")[0]
        if path.endswith("/peer/ops"):
            self.pushed.append([op["origin_seq"] for op in json.loads(request.content)["ops"]])
        if not path.endswith("/peer/exchange") or response.status_code != 200:
            return response
        body = response.json()
        if self._frozen is None:
            self._frozen = dict(body["watermarks"].get(self.origin) or {})
        body["watermarks"][self.origin] = dict(self._frozen)
        return httpx.Response(200, json=body)


async def test_a_long_push_stops_at_its_time_budget_and_the_next_pass_continues(workers, monkeypatch):
    a, b = _network(workers, "a", "b")
    net = Network(monkeypatch, b=b)
    for i in range(7):
        set_owner_pref(a, f"k{i}", i)
    monkeypatch.setattr(transport, "BATCH_LIMIT", 3)
    monkeypatch.setattr(transport, "SYNC_PUSH_SECONDS", 0)
    async with httpx.AsyncClient() as client:
        with a.active():
            store.touch_member(b.device_id, endpoints=[net.url("b")])
            link = transport.PeerLink(b.device_id, [net.url("b")])
            first = await link.sync_once(client, engine.context())
            assert first["sent"] == 3 and first["more"] is True
            second = await link.sync_once(client, engine.context())
            assert second["sent"] == 3 and second["more"] is True
            third = await link.sync_once(client, engine.context())
            assert third["sent"] == 1 and "more" not in third
            assert (await link.sync_once(client, engine.context()))["sent"] == 0
    for i in range(7):
        assert owner_pref(b, f"k{i}") == i
    assert net.requests("b").count(("POST", "/api/v1/network/peer/ops")) == 3


async def test_a_push_cut_short_continues_past_what_it_sent_not_from_the_peers_watermark(workers, monkeypatch):
    a, b = _network(workers, "a", "b")
    net = Network(monkeypatch, b=b)
    frozen = _FrozenView(net, "b", a.device_id)
    for i in range(7):
        set_owner_pref(a, f"k{i}", i)
    monkeypatch.setattr(transport, "BATCH_LIMIT", 3)
    monkeypatch.setattr(transport, "SYNC_PUSH_SECONDS", 0)
    async with httpx.AsyncClient() as client:
        with a.active():
            store.touch_member(b.device_id, endpoints=[net.url("b")])
            link = transport.PeerLink(b.device_id, [net.url("b")])
            for _ in range(3):
                await link.sync_once(client, engine.context())
            # Three passes sent every operation once, in order: none starved
            # behind a first batch the peer's watermark never moved past.
            sent = [seq for batch in frozen.pushed for seq in batch]
            assert len(frozen.pushed) == 3 and len(sent) == 7 and sent == sorted(set(sent))
            # The push completed, so the next pass starts from the peer's own
            # view again, as every pass did before the budget existed.
            await link.sync_once(client, engine.context())
            assert frozen.pushed[3] == frozen.pushed[0]


def _pull(server, receiver, *, limit):
    """``receiver`` pulls one batch from ``server`` as its own exchange does; nothing is applied yet."""
    with receiver.active():
        marks = store.local_watermarks()
    with server.active():
        ops, _, _ = store.exchange_batch(marks, limit=limit, exclude_origin=receiver.device_id)
        transport.note_served(receiver.device_id, ops, limit=limit)
    return ops


async def test_a_push_stands_down_while_the_peer_pulls_the_same_backlog(workers, monkeypatch):
    a, b = _network(workers, "a", "b")
    net = Network(monkeypatch, b=b)
    pushes = lambda: net.requests("b").count(("POST", "/api/v1/network/peer/ops"))  # noqa: E731
    for i in range(7):
        set_owner_pref(a, f"k{i}", i)
    monkeypatch.setattr(transport, "BATCH_LIMIT", 3)
    async with httpx.AsyncClient() as client:
        with a.active():
            store.touch_member(b.device_id, endpoints=[net.url("b")])
            link = transport.PeerLink(b.device_id, [net.url("b")])
        first = _pull(a, b, limit=3)
        assert len(first) == 3
        with a.active():
            result = await link.sync_once(client, engine.context())
        # Nothing is sent twice, and another pass is owed in case the pull breaks off.
        assert result["sent"] == 0 and result["unsettled"] is True and pushes() == 0
        # The peer never came back for the rest: the push takes over.
        monkeypatch.setattr(transport, "PEER_PULL_SECONDS", 0.0)
        with a.active():
            assert (await link.sync_once(client, engine.context()))["sent"] == 7
    for i in range(7):
        assert owner_pref(b, f"k{i}") == i


async def test_a_push_skips_only_what_the_peers_last_pull_already_took(workers, monkeypatch):
    a, b = _network(workers, "a", "b")
    net = Network(monkeypatch, b=b)
    set_owner_pref(a, "pulled", 1)
    pulled = _pull(a, b, limit=transport.BATCH_LIMIT)
    assert pulled
    set_owner_pref(a, "later", 2)  # written after the pull: still this worker's to deliver
    with b.active():
        engine.apply_batch(pulled[:0])  # the pulled batch is on its way, not applied
    sent = []
    handler = net.served["b"].handler

    def record(request):
        if str(request.url).endswith("/peer/ops"):
            sent.extend(op["origin_seq"] for op in json.loads(request.content)["ops"])
        return handler(request)

    monkeypatch.setattr(net.served["b"], "handler", record)
    async with httpx.AsyncClient() as client:
        with a.active():
            store.touch_member(b.device_id, endpoints=[net.url("b")])
            link = transport.PeerLink(b.device_id, [net.url("b")])
            result = await link.sync_once(client, engine.context())
    assert sent and min(sent) > max(op["origin_seq"] for op in pulled)
    assert result["unsettled"] is True
    with b.active():
        engine.apply_batch(pulled)
    assert owner_pref(b, "pulled") == 1 and owner_pref(b, "later") == 2


async def test_a_launch_pass_delivers_even_while_the_peer_pulls(workers, monkeypatch):
    a, b = _network(workers, "a", "b")
    net = Network(monkeypatch, b=b)
    for i in range(4):
        set_owner_pref(a, f"k{i}", i)
    monkeypatch.setattr(transport, "BATCH_LIMIT", 3)
    _pull(a, b, limit=3)
    async with httpx.AsyncClient() as client:
        with a.active():
            store.touch_member(b.device_id, endpoints=[net.url("b")])
            link = transport.PeerLink(b.device_id, [net.url("b")])
            assert (await link.sync_once(client, engine.context(), catch_up=True))["sent"] == 4


def test_a_head_probe_is_not_mistaken_for_a_pull():
    op = {"origin_device_id": "dev_a", "origin_incarnation": 1, "origin_seq": 9}
    transport.note_served("dev_b", [op], limit=1)  # ``fetch_heads`` ignores the op it gets
    assert transport._recently_served("dev_b") is None
    transport.note_served("dev_b", [op], limit=transport.BATCH_LIMIT)
    assert transport._recently_served("dev_b").frontier == {"dev_a": {"1": 9}}
    transport.note_served("dev_b", [], limit=transport.BATCH_LIMIT)  # it holds everything
    assert transport._recently_served("dev_b") is None


def _drop(net, name, error, *, times):
    """The peer handles nothing: its next ``times`` exchanges end with ``error``."""
    handler, dropped = net.served[name].handler, []

    def handle(request):
        if str(request.url).endswith("/peer/exchange") and len(dropped) < times:
            dropped.append(error)
            raise error("", request=request)
        return handler(request)

    net.served[name].handler = handle
    return dropped


@pytest.mark.parametrize("error, times, delivered", [
    (httpx.ReadError, 1, True),  # what a peer waking from sleep does to the connection it held
    (httpx.RemoteProtocolError, 1, True),
    (httpx.ReadError, 2, False),  # dropped again: it is in trouble
    (httpx.ReadTimeout, 1, False),  # no answer at all is an outage at once
])
async def test_a_dropped_connection_is_tried_once_more_and_an_outage_is_not(
        workers, monkeypatch, error, times, delivered):
    a, b = _network(workers, "a", "b")
    net = Network(monkeypatch, b=b)
    set_owner_pref(a, "theme", "dark")
    dropped = _drop(net, "b", error, times=times)
    async with httpx.AsyncClient() as client:
        with a.active():
            store.touch_member(b.device_id, endpoints=[net.url("b")])
            await transport.sync_pass(client)
            link = transport._links[b.device_id]
    assert len(dropped) == times
    assert (link.failures == 0) is delivered
    assert (owner_pref(b, "theme") == "dark") is delivered


async def test_a_failed_peer_is_retried_when_its_backoff_ends_not_at_the_next_idle_pass(trio, monkeypatch):
    a, b, c = trio
    calls = []

    async def sync_once(self, client, ctx, catch_up=False):
        calls.append(self.device_id)
        if self.device_id == b.device_id and calls.count(b.device_id) == 1:
            await asyncio.sleep(0.2)  # it fails late: the loop is waiting by then
            raise httpx.ReadTimeout("")
        return dict(QUIET)

    monkeypatch.setattr(transport.PeerLink, "sync_once", sync_once)
    monkeypatch.setattr(transport, "SYNC_PASS_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(transport, "peer_backoff_seconds", lambda failures: 0.3)
    monkeypatch.setattr(transport, "_loop", asyncio.get_running_loop())
    with a.active():
        loop = asyncio.create_task(transport.sync_loop())
        try:
            # The idle wait is 10 s; the retry must not take that long.
            await _until(lambda: calls.count(b.device_id) >= 2, timeout=3.0)
        finally:
            await _stop(loop)

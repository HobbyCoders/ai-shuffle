"""Background state capture, mixed-version peers, and bootstrap diagnostics."""
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from app.db import network as store
from app.network import engine, hub, peer_snapshot, transport
from tests.core.network.harness import join, owner_pref, set_owner_pref
from tests.core.network.test_transport import ServedBy


@pytest.fixture(autouse=True)
def capture_jobs(monkeypatch):
    # Do not retain Futures/worker contexts after their disposable DBs close.
    executor = ThreadPoolExecutor(max_workers=1)
    monkeypatch.setattr(peer_snapshot, "_executor", executor)
    monkeypatch.setattr(peer_snapshot, "_jobs", {})
    hub.reset_for_tests()
    yield
    executor.shutdown(wait=True)
    hub.reset_for_tests()


@pytest.mark.parametrize("known_head", [False, True])
async def test_old_manifest_shape_and_cached_frontier_catch_up(workers, monkeypatch, known_head):
    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    set_owner_pref(a, "before", 1)
    with a.active():
        old = peer_snapshot.capture(b.device_id)
    set_owner_pref(a, "after", 2)
    with a.active():
        assert peer_snapshot.capture(b.device_id) == old
        live = store.local_watermarks()
        assert live != old["watermarks"]
    if known_head:
        # snapshot_required can arrive with a newer exchange frontier. Do not
        # forget it merely because the reusable capture is older.
        transport.note_watermarks(a.device_id, live)
    served = ServedBy(a, "https://a.example.com")
    original = served.handler
    def older_server(request):
        if request.url.path == "/api/v1/network/peer/state":
            with a.active():
                # Older inviter ignores the opt-in query and returns a manifest.
                return httpx.Response(200, json=peer_snapshot.capture(b.device_id))
        return original(request)
    with b.active():
        async with httpx.AsyncClient(transport=httpx.MockTransport(older_server)) as client:
            link = transport.PeerLink(a.device_id, [served.base_url])
            await link.receive_state(client, engine.context())
            assert owner_pref(b, "before") == 1
            assert owner_pref(b, "after") is None
            assert store.local_watermarks()[a.device_id] == old["watermarks"][a.device_id]
            assert transport._peer_watermarks[a.device_id] == (live if known_head else old["watermarks"])
            incarnation = engine.context().identity.incarnation
            await link.sync_once(client, engine.context())
            assert engine.context().identity.incarnation == incarnation, "no false rollback"
            assert owner_pref(b, "after") == 2
            assert transport._peer_watermarks[a.device_id] != old["watermarks"]


@pytest.mark.parametrize("field,value,reason", [
    ("network_id", "wrong-network", "different network"),
    ("recipient", "wrong-device", "different device"),
])
async def test_mismatched_manifest_is_warned_and_shown(workers, monkeypatch, caplog, field, value, reason):
    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    with a.active():
        manifest = peer_snapshot.capture(b.device_id)
    manifest[field] = value
    served = ServedBy(a, "https://a.example.com")
    original = served.handler
    def mismatched(request):
        if request.url.path == "/api/v1/network/peer/state":
            return httpx.Response(200, json=manifest)
        return original(request)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: real_client(
        transport=httpx.MockTransport(mismatched), **kwargs))
    with b.active(), caplog.at_level(logging.WARNING, logger=hub.__name__):
        before = store.local_watermarks()
        with pytest.raises(hub.HubError, match=reason):
            await hub._bootstrap_from_peers({"issuer": {
                "device_id": a.device_id, "endpoints": [served.base_url]}})
        assert store.local_watermarks() == before
        assert reason in hub.status()["last_error"]
    assert any(a.device_id in r.message and reason in r.message for r in caplog.records)


def test_finished_capture_expires_and_revoked_recipient_cannot_reuse(workers, monkeypatch):
    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    with a.active():
        old = peer_snapshot.state(b.device_id)
        assert peer_snapshot.state(b.device_id) == old
        monkeypatch.setattr(peer_snapshot.time, "time", lambda: old["expires_at"] + 1)
        new = peer_snapshot.state(b.device_id)
        assert new["transfer"] != old["transfer"]
        engine.revoke_device(b.device_id)
        with pytest.raises(ValueError, match="no longer a member"):
            peer_snapshot.state(b.device_id, prepare=True)


def test_large_transfer_stays_downloadable_past_ttl_but_is_not_reused(workers, monkeypatch):
    """A copy too large to fetch within TTL must not expire mid-download.

    Seen live: 2.2M transcript events made ~22k pages; the joiner fetched
    ~9k of them, hit the 15-minute expiry (HTTP 409) and restarted forever.
    """
    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    set_owner_pref(a, "big_copy", 1)
    clock = [time.time()]
    monkeypatch.setattr(peer_snapshot.time, "time", lambda: clock[0])
    # Pretend each page is huge so the allowance dominates TTL.
    monkeypatch.setattr(peer_snapshot, "BYTES_PER_SECOND", 1)
    with a.active():
        captured_at = clock[0]
        manifest = peer_snapshot.state(b.device_id)
        assert manifest["expires_at"] > captured_at + peer_snapshot.TTL
        assert manifest["expires_at"] <= captured_at + peer_snapshot.MAX_LIFETIME
        # Well past TTL the recipient can still read every page...
        clock[0] = captured_at + peer_snapshot.TTL + 60
        last = len(manifest["pages"]) - 1
        assert peer_snapshot.page(b.device_id, manifest["transfer"], last)
        # ...cleanup keeps it, keyed on the signed expiry, not file age...
        directory = peer_snapshot._directory(manifest["transfer"])
        old = captured_at - 2 * peer_snapshot.TTL
        for path in [directory, *directory.iterdir()]:
            os.utime(path, (old, old))
        peer_snapshot.cleanup()
        assert directory.exists()
        # ...but a NEW download gets a fresh capture, not the aging one.
        fresh = peer_snapshot.state(b.device_id)
        assert fresh["transfer"] != manifest["transfer"]
        assert peer_snapshot.capture(b.device_id)["transfer"] == fresh["transfer"]
        # Once the signed expiry passes, the page endpoint and cleanup refuse it.
        clock[0] = manifest["expires_at"]
        with pytest.raises(ValueError, match="expired"):
            peer_snapshot.page(b.device_id, manifest["transfer"], 0)
        peer_snapshot.cleanup()
        assert not directory.exists()
    # The recipient's apply re-verifies the signed expiry; it holds past TTL.
    with b.active():
        clock[0] = captured_at + peer_snapshot.TTL + 60
        assert peer_snapshot.verify_manifest(manifest, a.device_id) is not None


def test_recipient_revoked_during_tail_validation_is_refused(workers, monkeypatch):
    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    validating, release = threading.Event(), threading.Event()
    requires_snapshot = store.requires_snapshot
    def blocked(*args, **kwargs):
        validating.set()
        assert release.wait(5)
        return requires_snapshot(*args, **kwargs)
    with a.active():
        peer_snapshot.state(b.device_id)  # A completed reusable capture.
        monkeypatch.setattr(store, "requires_snapshot", blocked)
        with ThreadPoolExecutor(max_workers=1) as callers:
            request = callers.submit(peer_snapshot.state, b.device_id)
            try:
                assert validating.wait(5)
                engine.revoke_device(b.device_id)
                assert engine.require_context().member(b.device_id).status == "revoked"
                release.set()
                with pytest.raises(ValueError, match="no longer a member"):
                    request.result(timeout=5)
            finally:
                release.set()

# ruff: noqa: F811
"""Launch sync uses the real producer, signed peer API and database apply path."""
import asyncio

import httpx
import pytest

from app.db import network as store
from app.network import engine, hub, startup_sync, transport
from tests.core.network.harness import join, owner_pref, set_owner_pref
from tests.core.network.test_transport import (  # noqa: F401
    ServedBy,
    workers,
)


@pytest.fixture(autouse=True)
def isolated_launch(monkeypatch):
    monkeypatch.setattr(startup_sync, "_task", None)
    monkeypatch.setattr(startup_sync, "_last_result", None)
    monkeypatch.setattr(hub, "_binding", lambda: None)
    hub.reset_for_tests()
    yield
    hub.reset_for_tests()


def connect(monkeypatch, source, destination):
    served = ServedBy(source, "https://source.example.com")
    with destination.active():
        store.touch_member(source.device_id, endpoints=[served.base_url])
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: real_client(transport=served.transport(), **kwargs))
    return served


async def test_launch_applies_newer_peer_data_across_all_pages_before_returning(workers, monkeypatch):
    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    set_owner_pref(b, "theme", "old")
    # Forward B's value first so A's update is causally newer.
    from tests.core.network.harness import exchange
    exchange(b, a)
    for i in range(8):
        set_owner_pref(a, f"new-{i}", i)
    set_owner_pref(a, "theme", "new")
    served = connect(monkeypatch, a, b)
    monkeypatch.setattr(transport, "BATCH_LIMIT", 2)
    with b.active():
        result = await startup_sync.synchronize()
        assert result == {"status": "synced", "peers": 1}
        assert owner_pref(b, "theme") == "new"
        assert all(owner_pref(b, f"new-{i}") == i for i in range(8))
    assert sum(path.endswith('/exchange') for _, path in served.requests) > 1
    # A later desktop launch attached to the same worker must check again.
    set_owner_pref(a, "theme", "newer")
    with b.active():
        assert (await startup_sync.synchronize())["status"] == "synced"
        assert owner_pref(b, "theme") == "newer"


async def test_catchup_reuses_the_post_apply_watermarks_for_the_next_page(workers, monkeypatch):
    from unittest.mock import patch
    a, b = workers("frontier-source"), workers("frontier-target")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    for i in range(8):
        set_owner_pref(a, f"page-{i}", i)
    served = connect(monkeypatch, a, b)
    monkeypatch.setattr(transport, "BATCH_LIMIT", 2)
    with b.active(), patch.object(store, "local_watermarks", wraps=store.local_watermarks) as heads:
        async with httpx.AsyncClient() as client:
            link = transport.PeerLink(a.device_id, [served.base_url])
            await link.sync_once(client, engine.context(), catch_up=True)
    pages = sum(path.endswith("/exchange") for _, path in served.requests)
    assert pages > 1
    # One initial pull frontier, one server and one post-apply frontier per
    # page, then one push frontier. No duplicate read between pull pages.
    assert heads.call_count == 2 * pages + 2
    assert all(owner_pref(b, f"page-{i}") == i for i in range(8))


async def test_snapshot_catchup_restores_peer_materialized_data(workers, monkeypatch):
    a, b, c = workers("a"), workers("b"), workers("c")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    join(a, c)
    set_owner_pref(a, "saved", "from snapshot")
    # B acquires materialized state through the real producing snapshot path,
    # without A's full operation log, then serves C while A is offline.
    source = ServedBy(a, "https://source.example.com")
    with b.active():
        async with httpx.AsyncClient(transport=source.transport()) as client:
            await transport.PeerLink(a.device_id, [source.base_url]).receive_state(client, engine.context())
    served = connect(monkeypatch, b, c)
    connect_limits = {}
    serve = served.handler

    def recording(request):
        connect_limits.setdefault(request.url.path, set()).add(request.extensions["timeout"]["connect"])
        return serve(request)
    monkeypatch.setattr(served, "handler", recording)
    with c.active():
        store.touch_member(a.device_id, endpoints=[])
        result = await startup_sync.synchronize()
        assert result["peers"] == 1
        assert owner_pref(c, "saved") == "from snapshot"
    # Snapshot pages are streamed GETs; they keep the launch's connect limit too.
    pages = {path: limits for path, limits in connect_limits.items() if "/peer/state" in path}
    assert len(pages) > 1, connect_limits
    assert set().union(*connect_limits.values()) == {startup_sync.CONNECT_TIMEOUT}


async def test_offline_peer_keeps_local_data_and_reports_fallback(workers, monkeypatch):
    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    set_owner_pref(b, "saved", "local")
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: real_client(transport=httpx.MockTransport(lambda r: httpx.Response(503)), **kwargs))
    with b.active():
        store.touch_member(a.device_id, endpoints=["https://offline.example.com"])
        result = await startup_sync.synchronize()
        assert result["status"] == "offline"
        assert owner_pref(b, "saved") == "local"
        assert startup_sync.status() == result


async def test_new_install_does_not_wait_for_nonexistent_peers(workers):
    with workers("fresh").active():
        assert (await startup_sync.synchronize())["status"] == "not_enrolled"


async def test_timeout_is_bounded_and_concurrent_requests_share_the_barrier(monkeypatch):
    calls = 0
    async def blocked():
        nonlocal calls
        calls += 1
        await asyncio.Event().wait()
    monkeypatch.setattr(startup_sync, "_sync", blocked)
    monkeypatch.setattr(startup_sync, "STARTUP_TIMEOUT", 0.02)
    a, b = await asyncio.gather(startup_sync.synchronize(), startup_sync.synchronize())
    assert a == b and a["status"] == "partial"
    assert calls == 1


async def test_a_wait_cut_off_by_the_launch_limit_still_logs_its_time(workers, monkeypatch, caplog):
    """A pending enrollment that uses the whole launch deadline is named in the log."""
    import logging
    from app.network import enrollment
    pending = asyncio.get_running_loop().create_future()
    monkeypatch.setattr(enrollment, "resume_enrollment", lambda: None)
    monkeypatch.setattr(enrollment, "_task", pending)
    monkeypatch.setattr(startup_sync, "STARTUP_TIMEOUT", 0.2)
    try:
        with workers("waiting").active(), caplog.at_level(logging.INFO, logger="app.network.startup_sync"):
            assert (await startup_sync.synchronize())["status"] == "partial"
    finally:
        pending.cancel()
    assert "enrollment wait took" in caplog.text
    assert "Desktop startup sync: partial in" in caplog.text


async def test_account_outage_does_not_skip_paired_peer(workers, monkeypatch):
    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    set_owner_pref(a, "available", True)
    connect(monkeypatch, a, b)
    async def unavailable():
        await asyncio.Event().wait()
    monkeypatch.setattr(hub, "_loop_body", unavailable)
    monkeypatch.setattr(startup_sync, "ACCOUNT_TIMEOUT", 0.02)
    with b.active():
        result = await startup_sync.synchronize()
        assert result["status"] == "partial" and result["peers"] == 1
        assert owner_pref(b, "available") is True

async def test_account_admission_finishes_peer_bootstrap_before_launch(workers, monkeypatch):
    a, b = workers("account-source"), workers("account-new")
    with a.active():
        engine.create_network("Home")
        admission = engine.admit_device(device_id=b.device_id, signing_public=b.identity.signing_public,
                                        encryption_public=b.identity.encryption_public, name="New desktop")
    set_owner_pref(a, "account-setting", "available on first load")
    served = connect(monkeypatch, a, b)
    admission["issuer"]["endpoints"] = [served.base_url]
    monkeypatch.setattr(hub, "_binding", lambda: {"hub_url": "https://account.example.com", "server_id": "new"})
    def account_call(method, route, *args, **kwargs):
        if method == "POST" and route == "":
            return {"status": "approved", "response": admission}
        return {"status": "active", "network_id": admission["network_id"], "devices": []}
    monkeypatch.setattr(hub, "_call", account_call)
    with b.active():
        result = await startup_sync.synchronize()
        assert result["status"] == "synced", (result, dict(hub._state))
        assert engine.context().bootstrap_state == engine.BOOTSTRAP_READY
        assert owner_pref(b, "account-setting") == "available on first load"


async def test_account_directory_refreshes_known_peer_but_cannot_admit_a_stranger(workers, monkeypatch):
    a, b, stranger = workers("a"), workers("b"), workers("stranger")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    monkeypatch.setattr(hub, "_binding", lambda: {"hub_url": "https://account.example.com", "server_id": "b"})
    with b.active():
        store.touch_member(a.device_id, endpoints=["https://lan.example.com"])
        ctx = engine.load_context()
        monkeypatch.setattr(hub, "_call", lambda *args, **kwargs: {"network_id": ctx.network_id, "devices": [
            {"device_id": a.device_id, "endpoints": ["https://new-address.example.com"]},
            {"device_id": stranger.device_id, "endpoints": ["https://stranger.example.com"]},
        ]})
        hub.refresh_peer_endpoints()
        assert store.get_member(a.device_id)["endpoints"] == ["https://new-address.example.com", "https://lan.example.com"]
        assert store.get_member(stranger.device_id) is None

async def test_startup_downloads_referenced_attachment_bytes_before_returning(workers, monkeypatch):
    from app.db import database
    from app.network import blobs
    a, b = workers("files-source"), workers("files-target")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    with a.active():
        database.create_note(note_id="note", title="A file", content="body")
        database.create_note_attachment(attachment_id="file", note_id="note", filename="x.txt",
                                        file_path="/source-only/x.txt", data=b"file bytes", size_bytes=10)
        engine.scan_all()
    connect(monkeypatch, a, b)
    with b.active():
        result = await startup_sync.synchronize()
        assert result["status"] == "synced"
        assert blobs.read_local(blobs.sha256(b"file bytes")) == b"file bytes"


async def test_missing_attachment_stays_pending_without_any_cloud_fallback(workers, monkeypatch):
    from app.network import blobs
    with workers("local").active():
        engine.create_network("Home")
        monkeypatch.setattr(store, "missing_blobs", lambda limit: [{"hash": "0" * 64}])
        monkeypatch.setattr(hub, "_call", lambda *a, **k: pytest.fail("Cloud transport called"))
        assert await blobs.fetch_missing() == 0

async def test_launch_flushes_remote_edits_not_yet_in_the_operation_log(workers, monkeypatch):
    from app.db import database
    a, b = workers("recent-source"), workers("recent-target")
    with a.active():
        engine.create_network("Home")
        database.create_note(note_id="recent", title="Recent", content="old")
        engine.scan_all()
    join(a, b)
    connect(monkeypatch, a, b)
    with b.active():
        await startup_sync.synchronize()
        assert database.get_note("recent")["content"] == "old"
    with a.active():
        # Same producing function as PATCH /notes; deliberately no scan call.
        database.update_note(note_id="recent", content="new edit before launch")
    with b.active():
        assert (await startup_sync.synchronize())["status"] == "synced"
        assert database.get_note("recent")["content"] == "new edit before launch"

async def test_old_worker_cannot_claim_a_fresh_startup_sync(workers, monkeypatch):
    a, b = workers("old"), workers("new")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    with b.active():
        link = transport.PeerLink(a.device_id, ["https://old.example.com"])
        async def authenticated(*args):
            return None
        async def exchange(*args, **kwargs):
            return {"ops": [], "watermarks": {}}
        monkeypatch.setattr(link, "authenticate", authenticated)
        monkeypatch.setattr(link, "_request", exchange)
        async with httpx.AsyncClient() as client:
            with pytest.raises(transport.PeerError, match="Update this worker"):
                await link.sync_once(client, engine.context(), catch_up=True)


def test_startup_barrier_requires_owner_access(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api import network
    from app.core import owner_auth, preview_access
    monkeypatch.setattr(owner_auth, "local_access", lambda request: False)
    monkeypatch.setattr(preview_access, "grant", lambda request: None)
    app = FastAPI()
    app.include_router(network.router)
    with TestClient(app) as client:
        assert client.post("/api/v1/network/startup-sync").status_code == 403


async def test_peer_still_delivering_at_the_launch_limit_is_reported_as_syncing(workers, monkeypatch, caplog):
    """A large backlog that outlasts PEER_TIMEOUT is not an outage (#1978).

    The peer delivers batches until the first backlog row has landed, then
    stalls until the launch limit fires. Racing fixed per-batch sleeps against
    a 0.3 s limit flaked on a loaded host when the first batch arrived late
    (#2056); the limit here is generous and only the stall reaches it.
    """
    import logging
    import threading
    a, b = workers("backlog-source"), workers("backlog-target")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    for i in range(12):
        set_owner_pref(a, f"backlog-{i}", i)
    served = connect(monkeypatch, a, b)
    monkeypatch.setattr(transport, "BATCH_LIMIT", 2)
    monkeypatch.setattr(startup_sync, "PEER_TIMEOUT", 2.0)
    real_apply = engine.apply_batch
    backlog_landed = threading.Event()
    release = threading.Event()

    def stalling_apply(ops):
        if backlog_landed.is_set():
            release.wait()  # the peer stops answering mid-backlog
            raise RuntimeError("stalled batch abandoned at the launch limit")
        result = real_apply(ops)
        if "backlog-" in repr(ops):
            backlog_landed.set()
        return result
    monkeypatch.setattr(engine, "apply_batch", stalling_apply)
    try:
        with b.active(), caplog.at_level(logging.INFO, logger="app.network.startup_sync"):
            result = await startup_sync.synchronize()
            assert backlog_landed.is_set()
            assert result["status"] == "partial" and result["status"] != "offline"
            assert result["peers"] == 0 and result["syncing"] == 1
            assert "syncing" in result["reason"] and "background" in result["reason"]
            assert 0 < sum(owner_pref(b, f"backlog-{i}") == i for i in range(12)) < 12
    finally:
        release.set()  # free the executor thread before the loop shuts down
    assert sum(path.endswith("/exchange") for _, path in served.requests) > 1
    assert "still syncing in the background" in caplog.text
    assert "unreachable" not in caplog.text


async def test_peer_that_answers_nothing_before_the_limit_is_still_unreachable(workers, monkeypatch):
    a, b = workers("silent-source"), workers("silent-target")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    set_owner_pref(a, "late", True)
    connect(monkeypatch, a, b)
    monkeypatch.setattr(startup_sync, "PEER_TIMEOUT", 0.05)

    async def hangs(*args, **kwargs):
        await asyncio.Event().wait()
    monkeypatch.setattr(transport.PeerLink, "authenticate", hangs)
    with b.active():
        result = await startup_sync.synchronize()
        assert result["status"] == "offline" and "syncing" not in result


async def test_launch_logs_every_phase_and_caps_each_peer_connect(workers, monkeypatch, caplog):
    """The phase log names where a slow launch went, and every request the peer
    phase sends carries the short connect limit: a peer that does not accept a
    connection costs CONNECT_TIMEOUT, not the full PEER_TIMEOUT. (The account
    and file phases keep their own timeouts; they are not covered here.)"""
    import logging
    a, b = workers("timed-source"), workers("timed-target")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    set_owner_pref(a, "timed", True)
    served = connect(monkeypatch, a, b)
    connect_limits = []
    serve = served.handler

    def recording(request):
        connect_limits.append(request.extensions["timeout"]["connect"])
        return serve(request)
    monkeypatch.setattr(served, "handler", recording)
    with b.active(), caplog.at_level(logging.INFO, logger="app.network.startup_sync"):
        result = await startup_sync.synchronize()
        assert result["status"] == "synced"
        assert owner_pref(b, "timed") is True
    assert connect_limits and set(connect_limits) == {startup_sync.CONNECT_TIMEOUT}
    for line in ("account phase took", "local phase took", "database scan", "link refresh",
                 "peer phase took", "file phase took", "Desktop startup sync: synced in"):
        assert line in caplog.text

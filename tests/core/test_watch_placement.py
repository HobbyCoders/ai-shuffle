"""Two isolated fake worker databases exercise placement and fenced cursor hand-over."""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pytest import MonkeyPatch

from app.core import watches, watch_placement as placement, watch_manager as manager
from app.core.config import settings
from app.db import base, database, watches as store
from app.network import control, runners, policy
from tests.core.test_watches import owner as owner, make_watch
from tests.pg_shim import ShimConnection


@pytest.fixture
def network(
    owner: dict[str, Any], test_db: sqlite3.Connection, monkeypatch: MonkeyPatch
) -> Iterator[Any]:
    database.delete_system_setting(placement.PREFERENCE)
    remote = sqlite3.connect(":memory:", check_same_thread=False)
    remote.row_factory = sqlite3.Row
    test_db.backup(remote)
    remote.execute("DELETE FROM sessions")
    remote.commit()
    shims = {"DesktopWorker": ShimConnection(test_db), "ServerWorker": ShimConnection(remote)}
    current = ["DesktopWorker"]
    devices = {"DesktopWorker": "dev_desktop", "ServerWorker": "dev_server"}
    monkeypatch.setattr(runners, "self_device_id", lambda: devices[current[0]])
    monkeypatch.setattr(settings, "instance_id", current[0])
    test_db.execute("UPDATE sessions SET instance_id=? WHERE id=?", (current[0], owner["id"]))
    test_db.commit()

    def connection() -> Any:
        return shims[current[0]]

    monkeypatch.setattr(base, "get_connection", connection)
    monkeypatch.setattr(database, "get_connection", connection)

    @contextmanager
    def on(worker: str) -> Iterator[None]:
        previous = current[0]
        current[0] = worker
        monkeypatch.setattr(settings, "instance_id", worker)
        try:
            yield
        finally:
            current[0] = previous
            monkeypatch.setattr(settings, "instance_id", previous)

    def directory() -> dict[str, Any]:
        return {"runners": [
            dict(id=devices[name], online=True, is_self=name == current[0],
                 legacy_instance_id=name, platform=platform, capabilities={}, device_name=name)
            for name, platform in [("DesktopWorker", "windows"), ("ServerWorker", "linux")]
        ]}

    async def rpc(device_id: str, action: str, body: dict[str, Any]) -> dict[str, Any]:
        sender = devices[current[0]]
        assert action == "watches" and control.known_action(action)
        receiver = next(name for name, device in devices.items() if device == device_id)
        with on(receiver):
            return await control.handle(action, body, from_device=sender)

    monkeypatch.setattr(runners, "directory", directory)
    monkeypatch.setattr(control, "call", rpc)
    yield on
    remote.close()


def test_default_override_and_unavailable(
    owner: dict[str, Any], network: Any, monkeypatch: MonkeyPatch
) -> None:
    assert placement.resolve() == "dev_server"
    assert placement.resolve("DesktopWorker") == "DesktopWorker"
    database.set_system_setting(placement.PREFERENCE, "DesktopWorker")
    assert placement.resolve() == "DesktopWorker"
    database.set_system_setting(placement.PREFERENCE, "ServerWorker")
    listing = runners.directory()
    listing["runners"][1]["online"] = False
    monkeypatch.setattr(runners, "directory", lambda: listing)
    with pytest.raises(ValueError, match="unavailable"):
        placement.resolve()
    assert placement.resolve("DesktopWorker") == "DesktopWorker"
    assert policy.is_shared_setting_key(placement.PREFERENCE)
    assert policy.is_shared_setting_key("watch_directory:ServerWorker")


def test_published_capabilities_drive_linux_desktop_server_and_override(
    owner: dict[str, Any], network: Any, monkeypatch: MonkeyPatch
) -> None:
    from app.core import runner_capabilities as rc
    from app.core import desktop_listener

    monkeypatch.setattr(settings, "local_mode", True)
    monkeypatch.setattr(desktop_listener, "configured", lambda: False)
    monkeypatch.delenv("SHUFFLE_LAUNCHER_VERSION", raising=False)
    listing = runners.directory()
    desktop, server = listing["runners"]
    desktop["platform"] = "linux"
    monkeypatch.setenv("SHUFFLE_DESKTOP", "1")
    desktop["capabilities"] = rc.detect_capabilities()
    monkeypatch.setattr(settings, "local_mode", False)
    server["capabilities"] = rc.detect_capabilities()
    monkeypatch.setattr(runners, "directory", lambda: listing)
    assert placement.resolve() == "dev_server"
    server["capabilities"]["always_on"] = False
    with pytest.raises(ValueError, match="No always-on"):
        placement.resolve()
    server["online"] = False
    with pytest.raises(ValueError, match="No always-on"):
        placement.resolve()

    # Exercise the real settings producer, not hand-seeded presence fields.
    from app.core import worker_availability

    monkeypatch.setattr(settings, "local_mode", True)
    worker_availability.save(True)
    desktop["capabilities"] = rc.detect_capabilities()
    assert desktop["capabilities"]["desktop"] is True
    assert placement.resolve() == "DesktopWorker"
    worker_availability.save(False)
    desktop["capabilities"] = rc.detect_capabilities()
    with pytest.raises(ValueError, match="No always-on"):
        placement.resolve()


@pytest.mark.asyncio
async def test_remote_create_list_controls_and_creator_offline(
    owner: dict[str, Any], network: Any, monkeypatch: MonkeyPatch
) -> None:
    from app.core.permission_handler import permission_handler
    from app.core.agent_types import PermissionResultAllow

    approve = AsyncMock(return_value=PermissionResultAllow())
    monkeypatch.setattr(permission_handler, "request_permission", approve)
    result = await watches.create_from_conversation(owner["id"], {
        "description": "server schedule", "source": {"kind": "schedule", "interval_seconds": 60}
    })
    wid = result["watch"]["id"]
    assert "ServerWorker" in approve.call_args.kwargs["description"]
    assert store.get(wid) is None
    assert (await placement.rows())[0]["worker_id"] == "ServerWorker"
    assert (await placement.change(wid, "paused"))["status"] == "paused"
    await placement.change(wid, "active")
    # No creator row exists in the executor database. Explicitly disconnect
    # the creating peer: retain its real event command, never run a mirror.
    rpc = control.call

    async def offline(device: str, action: str, body: dict[str, Any]) -> dict[str, Any]:
        if device == "dev_desktop":
            raise control.RunnerUnreachable("Creating worker is offline")
        return await rpc(device, action, body)

    monkeypatch.setattr(control, "call", offline)
    summary = AsyncMock(return_value=("Reminder", 0.001))
    monkeypatch.setattr(manager, "summarize", summary)
    monkeypatch.setattr(manager, "notify", AsyncMock())
    with network("ServerWorker"):
        assert database.get_session(owner["id"]) is None
        await manager.WatchManager().run_once()
        event = store.events(wid, ("admitted",))[0]
        assert not event["turn_id"]
        cursor = store.get(wid)["cursor"]
        await manager.WatchManager().run_once()
        assert [row["id"] for row in store.events(wid, ("admitted",))] == [event["id"]]
        assert store.get(wid)["cursor"] == cursor
        assert store.get(wid)["failures"] == 0
    summary.assert_not_awaited()
    assert (await placement.change(wid, "stopped"))["status"] == "stopped"
    assert (await placement.change(wid, "active"))["status"] == "stopped"


@pytest.mark.asyncio
async def test_move_cursor_outbox_dedupe_retry_and_return(
    owner: dict[str, Any], network: Any
) -> None:
    watch = make_watch(owner, worker_id="DesktopWorker")
    wid = watch["id"]
    assert store.checkpoint(watch, [("one", {"text": "one"})], {"next_at": "2099-01-01"})
    original_event = store.events(wid)[0]
    moved = await placement.move(wid, "ServerWorker")
    assert moved["cursor"] == {"next_at": "2099-01-01"}
    assert store.get(wid)["worker_id"] == "transfer:dev_server"
    assert not store.checkpoint(watch, [("stale", {})], {"bad": True})
    assert not store.reserve(wid, original_event["id"], 0.25)
    with network("ServerWorker"):
        assert store.events(wid)[0]["id"] == original_event["id"]
        current = store.get(wid)
        assert store.checkpoint(current, [("one", {})], current["cursor"])
        assert len(store.events(wid)) == 1
        snapshot = store.export_watch(wid, "DesktopWorker")
        assert store.export_watch(wid, "DesktopWorker")["token"] == snapshot["token"]
        row = placement.execution_row(snapshot["watch"])
    # Complete the reverse move using the same frozen snapshot twice: this is
    # also a receiver-committed / acknowledgement-lost retry.
    answer = await placement.call(
        "DesktopWorker", "import", snapshot=snapshot, source="ServerWorker"
    )
    retry = await placement.call(
        "DesktopWorker", "import", snapshot=snapshot, source="ServerWorker"
    )
    assert retry["watch"]["id"] == answer["watch"]["id"] == wid
    assert store.get(wid)["cursor"] == moved["cursor"]
    assert store.events(wid)[0]["id"] == original_event["id"]
    assert row["worker_id"] == "ServerWorker"
    bad = dict(snapshot, target="ServerWorker")
    with pytest.raises(ValueError, match="another worker"):
        await placement.call("DesktopWorker", "import", snapshot=bad, source="ServerWorker")


def test_transfer_refuses_inflight_and_preserves_pause(
    owner: dict[str, Any], network: Any
) -> None:
    watch = make_watch(owner, worker_id="DesktopWorker")
    store.append_events(watch, [("one", {})])
    eid = store.events(watch["id"])[0]["id"]
    assert store.reserve(watch["id"], eid, 0.25)
    with pytest.raises(ValueError, match="in-flight"):
        store.export_watch(watch["id"], "ServerWorker")
    assert store.get(watch["id"])["status"] == "active"
    second = make_watch(owner, worker_id="DesktopWorker")
    store.set_status(second["id"], "admin", "paused")
    snapshot = store.export_watch(second["id"], "ServerWorker")
    assert snapshot["watch"]["status"] == "paused"
    assert store.set_status(second["id"], "admin", "active")["status"] == "paused"


@pytest.mark.asyncio
async def test_catalog_sync_is_display_only(
    owner: dict[str, Any], network: Any, monkeypatch: MonkeyPatch
) -> None:
    from app.network import engine
    from types import SimpleNamespace

    watch = make_watch(owner, worker_id="DesktopWorker")
    ctx = SimpleNamespace(device_id="DesktopWorker")
    monkeypatch.setattr(engine, "cached_context", lambda: ctx)
    placement.publish()
    value = database.get_system_setting("watch_directory:DesktopWorker")
    with network("ServerWorker"):
        database.set_system_setting("watch_directory:DesktopWorker", value)
        assert placement.cached_rows()[0]["id"] == watch["id"]
        assert store.get(watch["id"]) is None
        assert not any(c.table == "watches" for c in policy.COLLECTIONS.values())

def test_owner_preference_api(owner: dict[str, Any], network: Any) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api import watches as api
    from app.api.auth import require_admin

    app = FastAPI()
    app.include_router(api.router)
    with TestClient(app) as client:
        path = "/api/v1/watches/preference"
        assert client.put(path, json={"worker_id": "ServerWorker"}).status_code in (401, 403)
        app.dependency_overrides[require_admin] = lambda: {"id": "admin"}
        response = client.put(path, json={"worker_id": "ServerWorker"})
        assert response.status_code == 200
        assert client.get("/api/v1/watches").json()["preferred_worker_id"] == "ServerWorker"
        assert client.put(path, json={"worker_id": "missing"}).status_code == 409
        assert client.put(path, json={"worker_id": None}).status_code == 200
        assert client.get("/api/v1/watches").json()["preferred_worker_id"] is None


@pytest.mark.parametrize(("error", "status", "detail"), [
    (control.ControlRefused("Telegram watches cannot move"), 409, "Telegram watches cannot move"),
    (ValueError("Wait for in-flight deliveries"), 409, "Wait for in-flight deliveries"),
    (control.MaybeApplied("ServerWorker did not answer in time"), 503, "retry the same operation"),
    (control.RunnerUnreachable("offline"), 503, "retry the same operation"),
])
def test_move_api_separates_refusal_from_unknown_outcome(
    owner: dict[str, Any], network: Any, monkeypatch: MonkeyPatch,
    error: Exception, status: int, detail: str,
) -> None:
    """The panel shows a refusal's reason; an unknown outcome must not read as done."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api import watches as api
    from app.api.auth import require_admin

    monkeypatch.setattr(placement, "move", AsyncMock(side_effect=error))
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[require_admin] = lambda: {"id": "admin"}
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.patch("/api/v1/watches/w1", json={"worker_id": "ServerWorker"})
    assert response.status_code == status
    assert detail in response.json()["detail"]


@pytest.mark.asyncio
async def test_owner_confirmed_move_keeps_scope(
    owner: dict[str, Any], network: Any, monkeypatch: MonkeyPatch
) -> None:
    from app.core.permission_handler import permission_handler
    from app.core.agent_types import PermissionResultAllow

    watch = make_watch(owner, worker_id="DesktopWorker")
    approve = AsyncMock(return_value=PermissionResultAllow())
    monkeypatch.setattr(permission_handler, "request_permission", approve)
    result = await watches.create_from_conversation(owner["id"], {
        "move_watch_id": watch["id"], "worker_id": "ServerWorker"
    })
    assert approve.call_args.kwargs["title"].startswith("Move this existing watch: Every hour")
    assert result["watch"]["source"] == watch["source"]
    assert result["watch"]["permissions"] == watch["permissions"]
    assert result["watch"]["id"] == watch["id"]


@pytest.mark.asyncio
async def test_listing_confirmed_move_is_reconciled_before_reverse_move(
    owner: dict[str, Any], network: Any, monkeypatch: MonkeyPatch
) -> None:
    """The panel re-sends a move whose import answer was lost (#565).

    The destination committed the import, so the listing already shows the
    watch there, but the source's transfer receipt is still open. Treating
    the listing as success would leave a reverse move fenced; the panel's
    automatic confirm-only PATCH closes the receipt first.
    """
    import httpx
    from fastapi import FastAPI
    from app.api import watches as api
    from app.api.auth import require_admin

    watch = make_watch(owner, worker_id="DesktopWorker")
    wid = watch["id"]
    dispatch = placement.call
    lost = False

    async def call(worker_id: str, operation: str, **body: Any) -> dict[str, Any]:
        nonlocal lost
        result = await dispatch(worker_id, operation, **body)
        if operation == "import" and not lost:
            lost = True
            raise control.MaybeApplied("import answer lost")
        return result

    def receipt_completed() -> bool:
        with base.get_db() as conn:
            c = conn.cursor()
            c.execute("SELECT completed FROM watch_transfers WHERE watch_id=%s", (wid,))
            return bool(c.fetchone()["completed"])

    monkeypatch.setattr(placement, "call", call)
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[require_admin] = lambda: {"id": "admin"}
    path = f"/api/v1/watches/{wid}"
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        unknown = await client.patch(path, json={"worker_id": "ServerWorker"})
        assert unknown.status_code == 503
        listing = (await client.get("/api/v1/watches")).json()["watches"]
        listed = [r for r in listing if r["id"] == wid]
        assert listed and listed[0]["worker_id"] == "ServerWorker"
        assert not receipt_completed()
        # What the panel sends when the listing shows the watch on its target.
        confirmed = await client.patch(path, json={"worker_id": "ServerWorker", "confirm": True})
        assert confirmed.status_code == 200, confirmed.text
        assert receipt_completed()
    with network("ServerWorker"):
        returned = await placement.move(wid, "DesktopWorker")
        assert returned["worker_id"] == "DesktopWorker"
    assert store.get(wid)["worker_id"] == "DesktopWorker"


@pytest.mark.asyncio
async def test_confirm_only_never_starts_a_transfer(
    owner: dict[str, Any], network: Any, monkeypatch: MonkeyPatch
) -> None:
    """A stale confirm cannot undo a newer move (#565 review).

    Browser 1 lost the import answer of DesktopWorker -> ServerWorker. Browser
    2 retried that move and then moved the watch back. Browser 1's listing is
    stale and still shows ServerWorker, so it sends its confirm-only PATCH:
    that must be refused without exporting or importing anything.
    """
    import httpx
    from fastapi import FastAPI
    from app.api import watches as api
    from app.api.auth import require_admin

    watch = make_watch(owner, worker_id="DesktopWorker")
    wid = watch["id"]
    dispatch = placement.call
    lost = False
    operations: list[str] = []

    async def call(worker_id: str, operation: str, **body: Any) -> dict[str, Any]:
        nonlocal lost
        operations.append(operation)
        result = await dispatch(worker_id, operation, **body)
        if operation == "import" and not lost:
            lost = True
            raise control.MaybeApplied("import answer lost")
        return result

    monkeypatch.setattr(placement, "call", call)
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[require_admin] = lambda: {"id": "admin"}
    path = f"/api/v1/watches/{wid}"
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.patch(path, json={"worker_id": "ServerWorker"})).status_code == 503
        # Browser 2: retries the move (closing the receipt), then moves it back.
        assert (await client.patch(path, json={"worker_id": "ServerWorker"})).status_code == 200
        with network("ServerWorker"):
            assert (await placement.move(wid, "DesktopWorker"))["worker_id"] == "DesktopWorker"
        assert store.get(wid)["worker_id"] == "DesktopWorker"
        operations.clear()
        # Browser 1's automatic confirm, from its stale view of ServerWorker.
        stale = await client.patch(path, json={"worker_id": "ServerWorker", "confirm": True})
        assert stale.status_code == 409
        assert "nothing was moved" in stale.json()["detail"]
        assert not {"prepare_export", "validate", "export", "import", "complete"} & set(operations)
        # confirm without a worker is refused too.
        bare = await client.patch(path, json={"status": "paused", "confirm": True})
        assert bare.status_code == 409
    assert store.get(wid)["worker_id"] == "DesktopWorker"
    assert store.get(wid)["status"] == "active"



def peer_directory(monkeypatch: MonkeyPatch, peers: list[str], cached: list[dict[str, Any]],
                   local: list[dict[str, Any]] | None = None, extra: list[dict[str, Any]] | None = None) -> None:
    monkeypatch.setattr(runners, "directory", lambda: {"runners": [
        *(dict(id=peer, online=True, is_self=False) for peer in peers), *(extra or [])]})
    monkeypatch.setattr(placement, "cached_rows", lambda: cached)
    monkeypatch.setattr(placement, "canonical", lambda worker: "dev_self")
    monkeypatch.setattr(watches, "panel_rows", lambda: local or [])


@pytest.mark.asyncio
async def test_listing_asks_peers_at_once_and_keeps_order_dedupe_and_fallback(
    monkeypatch: MonkeyPatch,
) -> None:
    import asyncio

    peers = ["dev_a", "dev_b", "dev_down"]
    peer_directory(monkeypatch, peers, cached=[
        {"id": "stale", "placement_device_id": "dev_a"},
        {"id": "kept", "placement_device_id": "dev_down"},
        {"id": "off", "placement_device_id": "dev_off"},
    ], local=[{"id": "local"}], extra=[
        dict(id="dev_self", online=True, is_self=True),
        dict(id="dev_off", online=False, is_self=False),
    ])
    # Every peer waits until all three are asking, which a one-at-a-time
    # listing never reaches. B then answers before A, but A comes first in the
    # directory: answers apply in directory order, so B's copy of the moved
    # watch still wins the dedupe.
    replies = {"dev_a": ["a1", "moved"], "dev_b": ["moved", "b1"]}
    asking: set[str] = set()
    everyone_asking, b_answered = asyncio.Event(), asyncio.Event()

    async def call(device: str, operation: str, **body: Any) -> dict[str, Any]:
        assert operation == "list"
        asking.add(device)
        if asking == set(peers):
            everyone_asking.set()
        await everyone_asking.wait()
        if device == "dev_down":
            raise control.RunnerUnreachable("offline")
        if device == "dev_a":
            await b_answered.wait()
        else:
            b_answered.set()
        return {"watches": [{"id": wid, "from": device} for wid in replies[device]]}

    monkeypatch.setattr(placement, "call", call)
    listed = await asyncio.wait_for(placement.rows(), timeout=30)  # watchdog only

    assert [(row["id"], row["placement_device_id"]) for row in listed] == [
        ("kept", "dev_down"), ("off", "dev_off"), ("local", "dev_self"), ("a1", "dev_a"),
        ("moved", "dev_b"), ("b1", "dev_b"),
    ]


@pytest.mark.asyncio
async def test_panel_bound_skips_a_silent_peer_and_concurrency_is_capped(
    monkeypatch: MonkeyPatch,
) -> None:
    import asyncio

    peer_directory(monkeypatch, ["dev_silent", "dev_a", "dev_b"],
                   cached=[{"id": "cached", "placement_device_id": "dev_silent"}])
    monkeypatch.setattr(placement, "PEER_LIST_CONCURRENCY", 2)
    in_flight = peak = 0
    abandoned: list[str] = []

    async def call(device: str, operation: str, **body: Any) -> dict[str, Any]:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        try:
            if device == "dev_silent":
                await asyncio.Event().wait()  # never answers
            return {"watches": [{"id": device}]}
        except asyncio.CancelledError:
            abandoned.append(device)
            raise
        finally:
            in_flight -= 1

    monkeypatch.setattr(placement, "call", call)
    listed = await asyncio.wait_for(placement.rows(timeout=0.2), timeout=30)  # watchdog only

    assert peak == 2 and abandoned == ["dev_silent"]
    assert [(row["id"], row["placement_device_id"]) for row in listed] == [
        ("cached", "dev_silent"), ("dev_a", "dev_a"), ("dev_b", "dev_b"),
    ]


@pytest.mark.asyncio
async def test_slow_peer_preserves_full_watch_rows_until_removed(monkeypatch: MonkeyPatch) -> None:
    import asyncio

    peer_directory(monkeypatch, ["peer"], cached=[{"id": "w", "placement_device_id": "peer"}])
    live = {"id": "w", "creating_session_id": "only-this-chat", "next_check_at": "later", "duty": {}}
    refreshed = asyncio.Event()
    calls = 0

    async def listing(device, operation):
        nonlocal calls
        calls += 1
        if calls == 2:
            await asyncio.sleep(0.3)
        if calls == 1:
            return {"watches": [live]}
        refreshed.set()
        return {"watches": []}

    monkeypatch.setattr(placement, "call", listing)
    for _ in range(2):
        assert await placement.rows(timeout=5) == [{**live, "placement_device_id": "peer"}]
    await asyncio.wait_for(refreshed.wait(), timeout=5)
    assert await placement.rows(timeout=5) == []
    peer_directory(monkeypatch, [], cached=[])
    assert await placement.rows(timeout=5) == []
    assert ("watches", "peer") not in control._panel_reads


@pytest.mark.asyncio
async def test_watch_write_drops_old_answer_and_hung_refresh_expires(monkeypatch: MonkeyPatch) -> None:
    import asyncio

    peer_directory(monkeypatch, ["peer"], cached=[])
    monkeypatch.setattr(placement, "local", lambda device: False)
    cancelled = asyncio.Event()
    state = "active"
    calls = 0

    async def remote(device, action, body):
        nonlocal state, calls
        if body["operation"] == "status":
            state = body["status"]
            return {}
        calls += 1
        if calls == 2:
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        if calls == 3:
            await asyncio.sleep(0.3)
        return {"watches": [{"id": "w", "status": state}]}

    monkeypatch.setattr(control, "call", remote)
    for _ in range(2):
        assert (await placement.rows(timeout=0.3))[0]["status"] == "active"
    await asyncio.wait_for(cancelled.wait(), timeout=5)
    await placement.call("peer", "status", status="paused")
    assert (await placement.rows(timeout=5))[0]["status"] == "paused"
    assert calls == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["age", "directory", "tool"])
async def test_reopened_panel_and_list_tool_wait_for_live_watch_state(
    owner: dict[str, Any], monkeypatch: MonkeyPatch, change: str,
) -> None:
    import asyncio

    directory = [{"id": "w", "placement_device_id": "peer", "status": "active"}]
    peer_directory(monkeypatch, ["peer"], cached=directory)
    status = "active"

    async def listing(device, operation):
        if status == "paused":
            await asyncio.sleep(0.3)
        return {"watches": [{"id": "w", "creating_session_id": owner["id"], "status": status}]}

    monkeypatch.setattr(placement, "call", listing)
    assert (await placement.rows(timeout=5))[0]["status"] == "active"
    status = "paused"
    if change == "tool":
        answer = await watch_tool(owner, "ListWatches").handler({})
        listed = json.loads(answer["content"][0]["text"])
    else:
        if change == "age":
            control._panel_reads["watches", "peer"]["answered_at"] -= 40
        else:
            directory[0] = dict(directory[0], status="paused")
        listed = await placement.rows(timeout=5)
    assert listed == [{"id": "w", "status": "paused", "placement_device_id": "peer",
                       "creating_session_id": owner["id"]}]


@pytest.mark.asyncio
async def test_panel_route_passes_the_bound(monkeypatch: MonkeyPatch) -> None:
    from app.api import watches as watches_api

    seen: list[float | None] = []

    async def rows(timeout: float | None = None) -> list[dict[str, Any]]:
        seen.append(timeout)
        return []

    monkeypatch.setattr(placement, "rows", rows)
    monkeypatch.setattr(database, "get_system_setting", lambda key: None)
    assert (await watches_api.list_watches())["watches"] == []
    assert seen == [placement.PEER_LIST_TIMEOUT_SECONDS]


@pytest.mark.asyncio
async def test_control_lookup_waits_past_the_panel_bound(monkeypatch: MonkeyPatch) -> None:
    """Pause finds a watch the cache has not synced yet even when its owner
    answers ``list`` slower than the panel would wait."""
    import asyncio

    peer_directory(monkeypatch, ["dev_a"], cached=[])
    monkeypatch.setattr(placement, "PEER_LIST_TIMEOUT_SECONDS", 0.01)

    async def call(device: str, operation: str, **body: Any) -> dict[str, Any]:
        if operation == "list":
            await asyncio.sleep(0.2)
            return {"watches": [{"id": "new"}]}
        assert (device, operation, body) == ("dev_a", "status", {"watch_id": "new", "status": "paused"})
        return {"watch": {"id": "new", "status": "paused"}}

    monkeypatch.setattr(placement, "call", call)
    assert await placement.change("new", "paused") == {"id": "new", "status": "paused"}


def watch_tool(owner: dict[str, Any], name: str) -> Any:
    return next(tool for tool in watches.tools(owner["id"]) if tool.name == name)


@pytest.mark.asyncio
async def test_list_watches_tool_takes_the_panel_bound_and_cached_rows(
    owner: dict[str, Any], monkeypatch: MonkeyPatch,
) -> None:
    """The agent's read-only ListWatches gives up on a stalled peer at the
    panel's bound and shows that peer's cached rows with the healthy ones."""
    import asyncio

    peer_directory(monkeypatch, ["dev_stalled", "dev_ok"],
                   cached=[{"id": "cached", "placement_device_id": "dev_stalled"}],
                   local=[{"id": "local"}])
    monkeypatch.setattr(placement, "PEER_LIST_TIMEOUT_SECONDS", 0.2)
    rows, bounds = placement.rows, []

    async def recording_rows(timeout: float | None = None, *, fresh=False) -> list[dict[str, Any]]:
        bounds.append(timeout)
        assert fresh
        return await rows(timeout, fresh=fresh)

    async def call(device: str, operation: str, **body: Any) -> dict[str, Any]:
        assert operation == "list"
        if device == "dev_stalled":
            await asyncio.Event().wait()  # never answers
        return {"watches": [{"id": "fresh"}]}

    monkeypatch.setattr(placement, "rows", recording_rows)
    monkeypatch.setattr(placement, "call", call)
    answer = await asyncio.wait_for(  # watchdog only: unbounded, the stalled peer hangs
        watch_tool(owner, "ListWatches").handler({}), timeout=30)

    assert bounds == [0.2] and "is_error" not in answer
    listed = json.loads(answer["content"][0]["text"])
    assert [(row["id"], row["placement_device_id"]) for row in listed] == [
        ("cached", "dev_stalled"), ("local", "dev_self"), ("fresh", "dev_ok"),
    ]


@pytest.mark.asyncio
async def test_list_watches_tool_does_not_swallow_a_real_peer_error(
    owner: dict[str, Any], monkeypatch: MonkeyPatch,
) -> None:
    peer_directory(monkeypatch, ["dev_a"], cached=[{"id": "cached", "placement_device_id": "dev_a"}])

    async def call(device: str, operation: str, **body: Any) -> dict[str, Any]:
        raise control.ControlRefused("refused by dev_a")

    monkeypatch.setattr(placement, "call", call)
    with pytest.raises(control.ControlRefused):
        await watch_tool(owner, "ListWatches").handler({})


@pytest.mark.asyncio
async def test_pause_tool_still_waits_past_the_panel_bound(
    owner: dict[str, Any], monkeypatch: MonkeyPatch,
) -> None:
    """Only ListWatches takes the short bound: PauseWatch still finds a watch
    whose owner answers ``list`` slower than that."""
    import asyncio

    peer_directory(monkeypatch, ["dev_a"], cached=[])
    monkeypatch.setattr(placement, "PEER_LIST_TIMEOUT_SECONDS", 0.01)

    async def call(device: str, operation: str, **body: Any) -> dict[str, Any]:
        if operation == "list":
            await asyncio.sleep(0.2)
            return {"watches": [{"id": "new"}]}
        assert (device, operation, body) == ("dev_a", "status", {"watch_id": "new", "status": "paused"})
        return {"watch": {"id": "new", "status": "paused"}}

    monkeypatch.setattr(placement, "call", call)
    answer = await watch_tool(owner, "PauseWatch").handler({"watch_id": "new"})
    assert json.loads(answer["content"][0]["text"]) == {"id": "new", "status": "paused"}


@pytest.mark.asyncio
@pytest.mark.parametrize("first, error", [
    ({"error": control.ControlRefused("refused by dev_a")}, control.ControlRefused),
    ({"answer": {}}, KeyError),  # a malformed success from the first peer
])
async def test_listing_fails_on_the_first_peer_error_in_directory_order(
    monkeypatch: MonkeyPatch, first: dict[str, Any], error: type[Exception],
) -> None:
    peer_directory(monkeypatch, ["dev_a", "dev_b"], cached=[])

    async def call(device: str, operation: str, **body: Any) -> dict[str, Any]:
        if device == "dev_b":
            raise control.ControlRefused("refused by dev_b")
        if "error" in first:
            raise first["error"]
        return first["answer"]

    monkeypatch.setattr(placement, "call", call)
    with pytest.raises(error):
        await placement.rows()


@pytest.mark.asyncio
async def test_remote_replace_is_one_transaction_so_a_lost_reply_keeps_one_watch(
    owner: dict[str, Any], network: Any, monkeypatch: MonkeyPatch
) -> None:
    from app.core.permission_handler import permission_handler
    from app.core.agent_types import PermissionResultAllow

    monkeypatch.setattr(
        permission_handler, "request_permission",
        AsyncMock(return_value=PermissionResultAllow()),
    )
    schedule = {"kind": "schedule", "interval_seconds": 60}
    old = (await watches.create_from_conversation(owner["id"], {
        "description": "old check", "source": schedule,
    }))["watch"]
    rpc = control.call

    async def lost_reply(device: str, action: str, body: dict[str, Any]) -> dict[str, Any]:
        result = await rpc(device, action, body)
        if body["operation"] in ("replace", "status"):  # Committed; the answer is lost.
            raise control.MaybeApplied("ServerWorker did not answer in time")
        return result

    monkeypatch.setattr(control, "call", lost_reply)
    with pytest.raises(control.MaybeApplied):
        await watches.create_from_conversation(owner["id"], {
            "description": "new check", "source": schedule, "replace_watch_id": old["id"],
        })
    monkeypatch.setattr(control, "call", rpc)
    with network("ServerWorker"):
        rows = {w["description"]: w for w in store.list_watches()}
    assert {name: w["status"] for name, w in rows.items()} == {
        "old check": "stopped", "new check": "active",
    }
    # Resending the same approval's replace returns the same successor.
    new = rows["new check"]
    body = {key: new[key] for key in (
        "owner", "creating_session_id", "worker_id", "agent_id", "description", "source",
        "filter", "action", "permissions", "daily_budget_usd", "ends_at",
    )}
    again = await placement.call(
        "dev_server", "replace", row=body, watch_id=new["id"], replace_watch_id=old["id"],
    )
    assert again["watch"]["id"] == new["id"]
    with network("ServerWorker"):
        assert len(store.list_watches()) == 2


@pytest.mark.asyncio
async def test_a_watch_from_an_earlier_build_keeps_its_filter_when_it_moves(
    owner: dict[str, Any], network: Any, monkeypatch: MonkeyPatch
) -> None:
    """An interval watch filtered on event_type "schedule" fires normally; the new
    rules refuse that filter for new watches, but moving it must not strand it."""
    from app.core.permission_handler import permission_handler
    from app.core.agent_types import PermissionResultAllow

    legacy = {"event_type": "schedule"}
    row = watches.prepare(owner["id"], {
        "description": "hourly reminder", "worker_id": "DesktopWorker",
        "source": {"kind": "schedule", "interval_seconds": 3600},
    })
    wid = store.create(**dict(row, filter=legacy))
    with pytest.raises(ValueError, match="no events to filter"):
        watches.prepare(owner["id"], dict(row, filter=legacy))  # A new one is refused.
    # The panel's move: the import does not reach the server, so the source is
    # left fenced; the retry must import the stored row as it is.
    dispatch = placement.call
    unreached = False

    async def call(worker_id: str, operation: str, **body: Any) -> dict[str, Any]:
        nonlocal unreached
        if operation == "import" and not unreached:
            unreached = True
            raise control.RunnerUnreachable("ServerWorker is offline")
        return await dispatch(worker_id, operation, **body)

    monkeypatch.setattr(placement, "call", call)
    with pytest.raises(control.RunnerUnreachable):
        await placement.move(wid, "ServerWorker")
    assert store.get(wid)["worker_id"] == "transfer:dev_server"
    moved = await placement.move(wid, "ServerWorker")
    assert moved["worker_id"] == "ServerWorker" and moved["filter"] == legacy
    # A chat's move back, confirmed by the owner, renders the stored filter.
    approve = AsyncMock(return_value=PermissionResultAllow())
    monkeypatch.setattr(permission_handler, "request_permission", approve)
    back = await watches.create_from_conversation(owner["id"], {
        "move_watch_id": wid, "worker_id": "DesktopWorker",
    })
    assert back["watch"]["worker_id"] == "DesktopWorker"
    assert back["watch"]["filter"] == legacy
    assert approve.call_args.kwargs["title"].startswith(
        'Move this existing watch: Every hour with event type "schedule", tell you about it.'
    )


def test_the_sentence_never_crashes_on_a_stored_filter_the_new_rules_refuse() -> None:
    ci = {"kind": "github", "repo": "example/project", "resource": "ci"}
    odd = {"conclusion": ["failure"], "state": 3, "number": "7", "contains": "x"}
    assert watches.trigger_phrase(ci, odd) == (
        'when a CI run #7 in example/project starts or changes with state "3" and'
        ' conclusion "[\'failure\']" mentioning "x"'
    )
    schedule = {"kind": "schedule", "interval_seconds": 60}
    assert watches.trigger_phrase(schedule, {"contains": "refund"}) == (
        'every minute mentioning "refund"'
    )

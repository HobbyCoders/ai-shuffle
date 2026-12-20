"""Runner Git state and operations cross the network owner boundary."""

import asyncio
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import cluster as cluster_api
from app.api import sessions_worktree as sessions_worktree
from app.api.auth import require_auth
from app.api.sessions_helpers import CreateWorktreeSessionRequest
from app.core import git_ops_runner, project_resolver
from app.core.config import settings
from app.db import checkouts as checkouts_db
from app.db import database, git_ops as git_ops_db
from app.db import network as store
from app.network import engine, transport
from tests.core.network.harness import exchange, join
from tests.core.network.test_transport import ServedBy


LEGACY_A = "legacy-a"
LEGACY_B = "legacy-b"
PROJECT_ID = "project-1"


def _effective_id_for(*workers):
    by_device = {
        worker.device_id: legacy
        for worker, legacy in zip(workers, (LEGACY_A, LEGACY_B))
    }

    def _effective(_settings):
        context = engine.context()
        return by_device.get(getattr(context, "device_id", None), "outside-test")

    return property(_effective)


def _join_with_distinct_legacy_ids(workers, monkeypatch):
    a, b = workers("a"), workers("b")
    monkeypatch.setattr(
        type(settings), "effective_instance_id", _effective_id_for(a, b)
    )
    with a.active():
        engine.create_network(
            "Home", device_name="A", legacy_instance_id=LEGACY_A
        )
    join(a, b, name="B", legacy_instance_id=LEGACY_B)
    return a, b


def _seed_project(worker, tmp_path):
    with worker.active():
        path = tmp_path / f"{worker.name}-repo"
        path.mkdir()
        database.create_project(
            project_id=PROJECT_ID, name="Repo", description=None, path=str(path)
        )
        pv2 = project_resolver.resolve_project_v2({"project_id": PROJECT_ID})
        assert pv2 is not None
        return {"legacy": database.get_project(PROJECT_ID), "pv2": pv2, "path": path}


def _serve_peer(monkeypatch, peer):
    served = ServedBy(peer, "http://peer.local:8000")
    real_async_client = httpx.AsyncClient

    def async_client(*args, **kwargs):
        kwargs["transport"] = served.transport()
        return real_async_client(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", async_client)
    return served


def _cluster_app():
    app = FastAPI()
    app.include_router(cluster_api.router)
    app.dependency_overrides[require_auth] = lambda: "test-token"
    return app


def _install(response_body, device_id):
    rows = [row for row in response_body["installs"] if row["id"] == device_id]
    assert rows, f"Missing {device_id} from git-state response"
    return rows[0]


async def test_catalog_context_reload_and_failed_refresh(workers, monkeypatch):
    from copy import copy
    from app.network import control

    a, b = _join_with_distinct_legacy_ids(workers, monkeypatch)
    calls = 0
    failed = asyncio.Event()

    async def answer(device_id, action, body):
        nonlocal calls
        calls += 1
        if calls == 1:
            # Usage-budget updates reload the same network while the call runs.
            reloaded = copy(engine.cached_context())
            monkeypatch.setattr(engine, "cached_context", lambda: reloaded)
            return {"project_ids": []}
        await asyncio.sleep(0.3)
        failed.set()
        raise control.RunnerUnreachable("offline")

    monkeypatch.setattr(control, "call", answer)
    with a.active():
        transport.note_contact(b.device_id)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_cluster_app()),
                                     base_url="http://test") as client:
            async def incomplete():
                return (await client.get("/api/v1/cluster/projects")).json()["incomplete"]

            assert not await incomplete()
            assert not await incomplete()  # previous answer during the refresh
            await asyncio.wait_for(failed.wait(), timeout=5)
            assert await incomplete()  # no good answer remains
            assert calls == 3


async def test_slow_catalog_keeps_only_current_members_answers(workers, monkeypatch, tmp_path):
    from app.core import project_setup
    from app.core.global_events import global_events
    from app.network import control

    a, b = _join_with_distinct_legacy_ids(workers, monkeypatch)
    project = _seed_project(b, tmp_path)
    with b.active():
        engine.scan_all()
    exchange(b, a)
    refresh, release = asyncio.Event(), asyncio.Event()
    requests = []
    ids = [project["pv2"]["id"]]

    async def answer(device_id, action, body):
        requests.append((device_id, action))
        if len(requests) == 2:
            await release.wait()
        await asyncio.sleep(0.3)
        return {"project_ids": list(ids)}

    def changed(resource, *, user_type, relay):
        assert resource == "projects" and relay is False
        refresh.set()

    monkeypatch.setattr(control, "call", answer)
    monkeypatch.setattr(global_events, "resources_changed", changed)
    with a.active():
        transport.note_contact(b.device_id)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_cluster_app()),
                                     base_url="http://test") as client:
            async def projects():
                return (await client.get("/api/v1/cluster/projects")).json()["projects"]

            first = await projects()
            assert [row["project_v2_id"] for row in first] == ids
            ids.clear()
            assert await projects() == first  # a complete answer while the refresh runs
            with patch.object(cluster_api, "_catalog_scoped_origin", return_value="another-origin"):
                assert await projects() == []
            release.set()
            await asyncio.wait_for(refresh.wait(), timeout=5)
            assert len(requests) == 2  # concurrent readers shared the refresh
            project_setup.invalidate_peer_status(b.device_id)
            assert await projects() == []
            assert len(requests) == 3
            transport.forget_peers()
            assert await projects() == []
            assert ("projects", b.device_id) not in control._panel_reads


def test_catalog_discovers_clone_less_viewer_project_from_owner(
    workers, monkeypatch, tmp_path
):
    a, b = _join_with_distinct_legacy_ids(workers, monkeypatch)
    project = _seed_project(b, tmp_path)
    with b.active():
        engine.scan_all()
    exchange(b, a)
    served = _serve_peer(monkeypatch, b)
    with a.active():
        assert checkouts_db.list_active_base_checkouts() == []
        store.touch_member(b.device_id, endpoints=["http://peer.local:8000"])
        transport.note_contact(b.device_id)
        with TestClient(_cluster_app()) as client:
            response = client.get("/api/v1/cluster/projects")
            assert response.status_code == 200
            row, = response.json()["projects"]
            assert row["project_v2_id"] == project["pv2"]["id"]
            assert row["remote_only"] is True
            assert row["local_project_id"] is None
            assert [item["install_id"] for item in row["eligible"]] == [b.device_id]
            assert str(project["path"]) not in response.text
            with b.active():
                checkouts_db.upsert_checkout(project["pv2"]["id"], LEGACY_B,
                                            str(project["path"]), status="archived")
            assert client.get("/api/v1/cluster/projects").json()["projects"] == []
            with b.active():
                checkouts_db.upsert_checkout(project["pv2"]["id"], LEGACY_B,
                                            str(project["path"]), status="active")
            transport.forget_peers()
            assert client.get("/api/v1/cluster/projects").json()["projects"] == []
    assert ("POST", "/api/v1/network/peer/control/git-catalog") in served.requests


@pytest.mark.parametrize("outcome, incomplete", [
    ("unreachable", True),  # no route answered at once
    ("dropped", True),      # dispatched, then the connection broke
    ("deadline", True),     # still online, never answered in the bound
    ("empty", False),       # the owner answered: it has no projects
    ("rows", False),        # the owner answered with its projects
])
def test_catalog_is_incomplete_only_when_an_online_owner_does_not_answer(
    workers, monkeypatch, tmp_path, outcome, incomplete
):
    from app.network import control

    a, b = _join_with_distinct_legacy_ids(workers, monkeypatch)
    project = _seed_project(b, tmp_path)
    with b.active():
        engine.scan_all()
    exchange(b, a)
    asked = []

    async def call(device_id, action, body=None, **kwargs):
        asked.append((device_id, action))
        if outcome == "unreachable":
            raise control.RunnerUnreachable("Couldn't reach B from A")
        if outcome == "dropped":
            raise control.MaybeApplied("B dropped the connection")
        if outcome == "deadline":
            await asyncio.Event().wait()
        return {"project_ids": [project["pv2"]["id"]] if outcome == "rows" else []}

    monkeypatch.setattr(control, "call", call)
    monkeypatch.setattr(cluster_api, "CATALOG_TIMEOUT_SECONDS", 0.2)
    with a.active():
        transport.note_contact(b.device_id)
        with TestClient(_cluster_app()) as client:
            body = client.get("/api/v1/cluster/projects").json()
    assert asked == [(b.device_id, "git-catalog")]
    assert body["incomplete"] is incomplete
    if outcome == "rows":
        row, = body["projects"]
        assert [item["install_id"] for item in row["eligible"]] == [b.device_id]
    else:
        # Only an owner's own answer makes it eligible to run a project.
        assert body["projects"] == []


def test_catalog_read_that_cannot_connect_is_incomplete(workers, monkeypatch, tmp_path):
    """The real control call to an online owner that refuses connections at
    once raises before the bound; the omission must not read as a removal."""
    from app.network import control

    a, b = _join_with_distinct_legacy_ids(workers, monkeypatch)
    _seed_project(b, tmp_path)
    with b.active():
        engine.scan_all()
    exchange(b, a)
    real_async_client = httpx.AsyncClient

    def refuse(request):
        raise httpx.ConnectError("[Errno 111] Connection refused", request=request)

    monkeypatch.setattr(httpx, "AsyncClient", lambda *args, **kwargs: real_async_client(
        **{**kwargs, "transport": httpx.MockTransport(refuse)}))
    monkeypatch.setattr(control, "CONNECT_RETRY_DELAY", 0)
    with a.active():
        store.touch_member(b.device_id, endpoints=["http://peer.local:8000"])
        transport.note_contact(b.device_id)
        with TestClient(_cluster_app()) as client:
            assert client.get("/api/v1/cluster/projects").json() == {"projects": [], "incomplete": True}


@pytest.mark.parametrize("answer, incomplete", [
    ("legacy", False),  # the owner's own "Unknown control action" 404: it has no catalog
    (404, True),        # a proxy or router 404 that never reached the owner's handler
    (429, True),        # a proxy before the owner throttled the read
    (403, True),        # a proxy before the owner forbade it
])
def test_catalog_refusal_is_complete_only_from_an_owner_without_the_action(
    workers, monkeypatch, tmp_path, answer, incomplete
):
    """An owner's refusal reaches the catalog through the real transport. Only
    the unknown-action reply of an older owner says it owns nothing to list;
    any other refused read says nothing, and the owner is never eligible."""
    from app.network import control

    a, b = _join_with_distinct_legacy_ids(workers, monkeypatch)
    _seed_project(b, tmp_path)
    with b.active():
        engine.scan_all()
    exchange(b, a)
    served = _serve_peer(monkeypatch, b)
    if answer == "legacy":
        # B's real endpoint, as a worker built before git-catalog existed.
        monkeypatch.delitem(control._LAZY_HANDLERS, "git-catalog")
    else:
        owner = served.handler

        def handler(request):
            if request.url.path == "/api/v1/network/peer/control/git-catalog":
                served.requests.append(("POST", request.url.path))
                return httpx.Response(answer, json={"detail": "Not Found" if answer == 404 else "Refused by proxy"})
            return owner(request)

        monkeypatch.setattr(served, "handler", handler)
    with a.active():
        store.touch_member(b.device_id, endpoints=["http://peer.local:8000"])
        transport.note_contact(b.device_id)
        with TestClient(_cluster_app()) as client:
            body = client.get("/api/v1/cluster/projects").json()
    assert ("POST", "/api/v1/network/peer/control/git-catalog") in served.requests
    assert body == {"projects": [], "incomplete": incomplete}


def test_catalog_batch_matches_owner_eligibility(workers, monkeypatch, tmp_path):
    a, b = _join_with_distinct_legacy_ids(workers, monkeypatch)
    project = _seed_project(b, tmp_path)
    pid = project["pv2"]["id"]
    with b.active():
        assert checkouts_db.eligible_base_project_ids(LEGACY_B) == [pid]
        with database.get_db() as conn:
            conn.cursor().execute("UPDATE checkouts SET status = 'archived' WHERE project_id = %s", (pid,))
        checkouts_db.upsert_checkout(pid, "", str(tmp_path / "legacy-base"))
        # An archived owner base suppresses the legacy sentinel fallback.
        assert checkouts_db.has_active_base_checkout(pid, LEGACY_B) is False
        assert checkouts_db.eligible_base_project_ids(LEGACY_B) == []
        with database.get_db() as conn:
            conn.cursor().execute("DELETE FROM checkouts WHERE runner_id = %s", (LEGACY_B,))
        assert checkouts_db.has_active_base_checkout(pid, LEGACY_B) is True
        assert checkouts_db.eligible_base_project_ids(LEGACY_B) == [pid]


def test_git_state_reads_each_independent_owner_with_legacy_checkout_ids(
    workers, monkeypatch, tmp_path
):
    """The UI receives device ids although each owner stores legacy runner ids."""
    a, b = _join_with_distinct_legacy_ids(workers, monkeypatch)
    a_project = _seed_project(a, tmp_path)
    b_project = _seed_project(b, tmp_path)
    assert a_project["pv2"]["id"] == b_project["pv2"]["id"]
    with b.active():
        assert checkouts_db.has_active_base_checkout(
            b_project["pv2"]["id"], LEGACY_B
        )
        assert not checkouts_db.has_active_base_checkout(
            b_project["pv2"]["id"], b.device_id
        )

    _serve_peer(monkeypatch, b)
    with a.active():
        store.touch_member(b.device_id, endpoints=["http://peer.local:8000"])
        transport.note_contact(b.device_id)
        with TestClient(_cluster_app()) as client:
            response = client.get(
                "/api/v1/cluster/git-state",
                params={"project_v2_id": a_project["pv2"]["id"]},
            )

    assert response.status_code == 200
    body = response.json()
    assert _install(body, a.device_id)["eligible"] is True
    peer = _install(body, b.device_id)
    assert peer["eligible"] is True
    assert peer["checkouts"]
    assert all("path" not in row for row in peer["checkouts"])


def test_refresh_dispatches_to_remote_owner_and_its_legacy_claim_loop(
    workers, monkeypatch, tmp_path
):
    """A device-id refresh is enqueued and claimed in B's separate database."""
    a, b = _join_with_distinct_legacy_ids(workers, monkeypatch)
    a_project = _seed_project(a, tmp_path)
    _seed_project(b, tmp_path)
    _serve_peer(monkeypatch, b)

    with a.active():
        store.touch_member(b.device_id, endpoints=["http://peer.local:8000"])
        transport.note_contact(b.device_id)
        with TestClient(_cluster_app()) as client:
            response = client.post(
                "/api/v1/cluster/git-state/refresh",
                json={"project_v2_id": a_project["pv2"]["id"], "runner_id": b.device_id},
            )
        assert response.status_code == 202
        assert response.json()["ops"][0]["runner_id"] == b.device_id
        assert git_ops_db.list_queued_for_runner(LEGACY_A) == []

    claimed = []

    async def record_claim(op):
        claimed.append(op)

    monkeypatch.setattr(git_ops_runner, "run_op", record_claim)
    with b.active():
        queued = git_ops_db.list_queued_for_runner(LEGACY_B)
        assert len(queued) == 1
        assert queued[0]["op"] == "refresh_status"
        assert asyncio.run(git_ops_runner.claim_once()) == 1
    assert claimed and claimed[0]["runner_id"] == LEGACY_B


def test_remote_worktree_target_queues_only_on_the_target_owner(
    workers, monkeypatch, tmp_path
):
    """A selected device is preflighted and receives Git work through control."""
    a, b = _join_with_distinct_legacy_ids(workers, monkeypatch)
    a_project = _seed_project(a, tmp_path)
    _seed_project(b, tmp_path)
    _serve_peer(monkeypatch, b)

    # The SQLite shim returns strings; production PostgreSQL returns datetimes.
    # Wrap the actual DB read instead of substituting a hand-built session row.
    from datetime import datetime

    get_session = database.get_session

    def get_session_with_dates(*args, **kwargs):
        row = get_session(*args, **kwargs)
        if row is not None:
            row = dict(row)
            for key in ("created_at", "updated_at"):
                if isinstance(row.get(key), str):
                    row[key] = datetime.fromisoformat(row[key])
        return row

    monkeypatch.setattr(database, "get_session", get_session_with_dates)

    # Observe both real writes at commit, before any later UPDATE can mask
    # a branchless session seen by the catalog scanner or first turn.
    from app.core import resource_sync
    from app.network import catalog

    committed = []
    emit = resource_sync._emit

    def observe(resource, scope, arguments, before, result):
        if resource == "sessions" and before is None and arguments.get("session_id"):
            row = get_session(arguments["session_id"])
            committed.append((settings.effective_instance_id, row["branch"]))
        return emit(resource, scope, arguments, before, result)

    monkeypatch.setattr(resource_sync, "_emit", observe)
    body = CreateWorktreeSessionRequest(
        project_id=PROJECT_ID,
        branch_name="feature/network-owner",
        base_branch="main",
        create_new_branch=True,
        target_instance_id=b.device_id,
    )
    with (
        patch.object(sessions_worktree, "_broadcast_session_created"),
        patch.object(catalog, "publish_owned", wraps=catalog.publish_owned) as publish,
        patch.object(transport, "request_scan", wraps=transport.request_scan) as scan,
        patch.object(git_ops_runner, "kick") as kick,
    ):
        with a.active():
            store.touch_member(b.device_id, endpoints=["http://peer.local:8000"])
            transport.note_contact(b.device_id)
            response = asyncio.run(
                sessions_worktree._create_remote_branch_session(
                    body,
                    a_project["legacy"],
                    None,
                    a_project["pv2"],
                    b.device_id,
                )
            )
            assert response.worktree_path is None
            assert git_ops_db.list_queued_for_runner(LEGACY_A) == []
            assert database.get_session(response.session_id)["owner_device_id"] == b.device_id

    with b.active():
        owned = database.get_session(response.session_id)
        assert owned["owner_device_id"] == b.device_id
        assert owned["instance_id"] == LEGACY_B
        queued = git_ops_db.list_queued_for_runner(LEGACY_B)
    assert len(queued) == 1
    assert queued[0]["op"] == "ensure_worktree"
    assert queued[0]["params"]["branch"] == "feature/network-owner"
    # The request identity crosses the owner boundary so the target's
    # new-branch refusal can tell a retry of THIS session from another (#1528).
    assert queued[0]["params"]["session_id"] == response.session_id
    assert committed == [(LEGACY_A, body.branch_name), (LEGACY_B, body.branch_name)]
    assert publish.call_count == 0  # no inline catalog scan on the create request
    scan.assert_any_call(["sessions"], session_ids=[response.session_id])
    kick.assert_called_once_with()


def test_remote_worktree_target_still_works_with_a_worker_without_session_id(
    workers, monkeypatch, tmp_path
):
    """Mixed versions: a worker from before the remote new-branch refusal
    rejects the unknown ``session_id`` param. Creation must still queue the
    checkout work there (without it), exactly as before that param existed."""
    from datetime import datetime

    from app.network import git as network_git

    a, b = _join_with_distinct_legacy_ids(workers, monkeypatch)
    a_project = _seed_project(a, tmp_path)
    _seed_project(b, tmp_path)
    _serve_peer(monkeypatch, b)

    get_session = database.get_session

    def get_session_with_dates(*args, **kwargs):
        row = get_session(*args, **kwargs)
        if row is not None:
            row = dict(row)
            for key in ("created_at", "updated_at"):
                if isinstance(row.get(key), str):
                    row[key] = datetime.fromisoformat(row[key])
        return row

    monkeypatch.setattr(database, "get_session", get_session_with_dates)

    # The older worker's validation: only these params; anything else is
    # refused before a row is written.
    real_handle_op = network_git.handle_op
    seen_params = []

    async def older_worker_handle_op(body, from_device):
        params = body.get("params") or {}
        seen_params.append(dict(params))
        if set(params) - {"branch", "base_branch", "create_new_branch"}:
            raise ValueError("Unsupported Git operation parameters")
        return await real_handle_op(body, from_device)

    monkeypatch.setattr(network_git, "handle_op", older_worker_handle_op)

    body = CreateWorktreeSessionRequest(
        project_id=PROJECT_ID,
        branch_name="feature/older-worker",
        base_branch="main",
        create_new_branch=True,
        target_instance_id=b.device_id,
    )
    with patch.object(sessions_worktree, "_broadcast_session_created"), a.active():
        store.touch_member(b.device_id, endpoints=["http://peer.local:8000"])
        transport.note_contact(b.device_id)
        response = asyncio.run(
            sessions_worktree._create_remote_branch_session(
                body,
                a_project["legacy"],
                None,
                a_project["pv2"],
                b.device_id,
            )
        )
    assert response.worktree_path is None
    # The first attempt carried the id and was refused; the re-send did not.
    assert [("session_id" in p) for p in seen_params] == [True, False]

    with b.active():
        queued = git_ops_db.list_queued_for_runner(LEGACY_B)
    assert len(queued) == 1
    assert queued[0]["params"] == {
        "branch": "feature/older-worker",
        "base_branch": "main",
        "create_new_branch": True,
    }

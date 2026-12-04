"""Cross-worker project setup: ``/projects/overview``, ``/projects/workers``,
``/projects/setup`` (+ cancel) and ``DELETE /projects/workers/{id}``.

Real git against local bare repositories (no network). The worker network is
faked where a test needs a peer that is offline or runs an older version; the
setup itself always runs through the real git-ops claim pass.
"""
from __future__ import annotations

import os
import asyncio
import json
import subprocess
import sys
from pathlib import Path, PurePath, PureWindowsPath
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.api import project_workers
from app.api.auth import require_admin, require_auth
from app.core import git_ops_runner, project_setup
from app.core.config import settings
from app.core.project_links import auto_link_group_id
from app.db import checkouts as checkouts_db
from app.db import database, git_ops as git_ops_db, projects_v2
from app.db import project_setup as setup_db
from tests.git_repo_helpers import git, hermetic_git_env, init_repo, auth_required_http_remote
from tests.shared_fixtures import LOCAL_ME as ME, pin_runner  # noqa: F401  (autouse fixture)

PEER = "peer-install-1"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def ws(tmp_path, monkeypatch, mock_db):
    """A Docker-mode workspace (stored project paths are workspace-relative)."""
    from app.core import config

    hermetic_git_env(monkeypatch, tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setattr(settings, "workspace_dir", workspace)
    monkeypatch.delitem(config._runtime_overrides, "workspace_dir", raising=False)
    monkeypatch.setattr("app.api.projects.is_local_mode", lambda: False)
    project_setup._jobs.clear()
    database.register_install(ME, "This box", "http://me:8000", "linux", "1", {}, approve_new=True)
    database.register_install(PEER, "Studio", "http://peer:8000", "win32", "1", {}, approve_new=True)
    return workspace


def _caller(*, admin=True, api_user=None):
    def dependency(request: Request) -> str:
        request.state.is_admin = admin
        request.state.api_user = api_user
        return "test-token"
    return dependency


@pytest.fixture
def make_client():
    def make(**caller):
        app = FastAPI()
        app.include_router(project_workers.router)
        app.dependency_overrides[require_auth] = _caller(**caller)
        app.dependency_overrides[require_admin] = _caller(**caller)
        return TestClient(app)
    return make


@pytest.fixture
def client(make_client):
    with make_client() as test_client:
        yield test_client


def _local_remote(path: PurePath) -> str:
    # Retain file:// coverage without asking the clone policy to decode an
    # escaped URI. Git also accepts the absolute path, including drive roots.
    uri = path.as_uri()
    return path.as_posix() if "%" in uri else uri


def test_local_remote_keeps_windows_drive_roots():
    assert _local_remote(PureWindowsPath("D:/repos/demo.git")) == "file:///D:/repos/demo.git"
    assert _local_remote(PureWindowsPath("D:/my repos/demo.git")) == "D:/my repos/demo.git"


def _bare_remote(ws: Path, name: str = "demo") -> str:
    """A bare repo inside the workspace (a local source the owner may clone)."""
    src = init_repo(ws.parent / f"{name}-src", files={"README.md": f"{name}\n"})
    bare = ws / "_remotes" / f"{name}.git"
    bare.parent.mkdir(exist_ok=True)
    git(ws.parent, "init", "-q", "--bare", "-b", "main", str(bare))
    git(src, "remote", "add", "origin", str(bare))
    git(src, "push", "-q", "-u", "origin", "main")
    return _local_remote(bare)


def _peer_project(test_db, project_id: str, name: str, *, remote: str | None = None,
                  origin: str | None = None, instance: str = PEER) -> dict:
    """A project another worker registered in the shared database."""
    origin = origin or (auto_link_group_id(remote) if remote else f"local:{project_id}")
    test_db.execute(
        "INSERT INTO projects (id, name, description, path, settings, instance_id, link_group_id, "
        "created_at, updated_at) VALUES (?, ?, NULL, ?, '{}', ?, ?, '2026-01-01', '2026-01-01')",
        (project_id, name, f"C:/code/{project_id}", instance,
         origin if not origin.startswith("local:") else None),
    )
    if remote:
        database.create_git_repository(f"repo-{project_id}", project_id, remote_url=remote)
    return projects_v2.upsert_project(origin, name=name)


def _held_by_peer(pv2: dict) -> dict:
    """Give ``PEER`` the base checkout a worker records for its copy (what the
    overview reads as that worker holding the project on a shared database)."""
    checkouts_db.upsert_checkout(pv2["id"], PEER, f"/peer/code/{pv2['id']}")
    return pv2


def _run_setups():
    async def go():
        await git_ops_runner.claim_once()
        while project_setup._tasks:
            await asyncio.gather(*list(project_setup._tasks), return_exceptions=True)
            # A gather of finished tasks returns without yielding (Python 3.12),
            # so let their set-discard callbacks run or this loop spins (#1458).
            await asyncio.sleep(0)
    asyncio.run(go())


def _worker(body: dict, install_id: str) -> dict:
    return next(w for w in body["workers"] if w["install_id"] == install_id)


# ---------------------------------------------------------------------------
# Setting up on this worker
# ---------------------------------------------------------------------------

def test_setup_here_clones_registers_and_is_eligible(client, ws, test_db):
    from app.core import checkout_manager

    remote = _bare_remote(ws)
    pv2 = _peer_project(test_db, "demo", "Demo", remote=remote)

    resp = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": ME})
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["status"] == "queued" and body["install_id"] == ME
    assert body["op_id"].startswith("psetup-")
    assert _worker(client.get("/api/v1/projects/workers", params={"project_v2_id": pv2["id"]}).json(),
                   ME)["state"] == "setting_up"

    _run_setups()

    op = git_ops_db.get_op(body["op_id"])
    assert op["status"] == "done", op
    target = ws / "demo"
    assert (target / ".git").is_dir() and (target / "README.md").read_text() == "demo\n"
    assert not [p for p in ws.iterdir() if p.name.startswith(".demo.setup-")]
    row = database.get_project(op["result"]["project_id"])
    assert row["instance_id"] == ME
    assert row["path"] == "demo"  # Docker mode stores workspace-relative paths
    assert row["link_group_id"] == pv2["origin"]
    assert database.get_git_repository_by_project(row["id"])["remote_url"] == remote
    assert pv2["id"] in checkouts_db.eligible_base_project_ids(ME)
    assert checkout_manager.ensure_checkout(projects_v2.get_project_v2(pv2["id"]), None) == str(target.resolve())

    detail = client.get("/api/v1/projects/workers", params={"project_v2_id": pv2["id"]}).json()
    me = _worker(detail, ME)
    assert me["state"] == "ready" and me["is_self"] is True
    assert me["folder"] == str(ws / "demo")
    assert me["branch"] == "main" and me["dirty"] is False and me["changed_files"] == 0
    assert detail["kind"] == "git" and detail["remote"].endswith("ws/_remotes/demo")
    assert detail["local_project_id"] == row["id"]


def test_setup_is_idempotent_while_in_flight(client, ws, test_db):
    pv2 = _peer_project(test_db, "demo", "Demo", remote=_bare_remote(ws))
    first = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": ME}).json()
    second = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": ME,
                                                          "folder": "elsewhere"}).json()
    assert second["op_id"] == first["op_id"]
    _run_setups()
    third = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": ME}).json()
    assert third["status"] == "done"  # already set up here: nothing to do


def test_setup_of_a_project_already_here_is_done_even_with_an_unserved_remote(client, ws, test_db):
    # A remote outside the workspace is not a source this worker may clone
    # from, but nothing needs cloning when the project is registered here.
    unserved = _local_remote(ws.parent / "elsewhere" / "demo.git")
    pv2 = _peer_project(test_db, "demo", "Demo", remote=unserved, instance=ME)
    (ws / "demo").mkdir()
    test_db.execute("UPDATE projects SET path = 'demo' WHERE id = 'demo'")
    body = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": ME})
    assert body.status_code == 202, body.text
    assert body.json()["status"] == "done"
    assert client.post(f"/api/v1/projects/setup/{body.json()['op_id']}/cancel").status_code == 409


def test_setup_adopts_a_folder_that_is_already_the_same_repo(client, ws, test_db):
    remote = _bare_remote(ws)
    pv2 = _peer_project(test_db, "demo", "Demo", remote=remote)
    git(ws, "clone", "-q", remote, "demo")
    (ws / "demo" / "local-only.txt").write_text("keep me")

    op_id = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": ME}).json()["op_id"]
    _run_setups()

    op = git_ops_db.get_op(op_id)
    assert op["status"] == "done" and op["result"]["adopted"] is True
    assert (ws / "demo" / "local-only.txt").read_text() == "keep me"


def test_setup_never_overwrites_another_folder(client, ws, test_db):
    pv2 = _peer_project(test_db, "demo", "Demo", remote=_bare_remote(ws))
    (ws / "demo").mkdir()
    (ws / "demo" / "notes.txt").write_text("mine")

    op_id = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": ME}).json()["op_id"]
    _run_setups()

    op = git_ops_db.get_op(op_id)
    assert op["status"] == "error"
    assert op["result"]["error_code"] == "folder_exists"
    assert str(ws / "demo") in op["result"]["error"]
    assert (ws / "demo" / "notes.txt").read_text() == "mine"
    assert sorted(p.name for p in (ws / "demo").iterdir()) == ["notes.txt"]
    me = _worker(client.get("/api/v1/projects/workers", params={"project_v2_id": pv2["id"]}).json(), ME)
    assert me["state"] == "failed" and me["setup"]["error_code"] == "folder_exists"
    assert me["suggested_folder"] == str(ws / "demo")

    retry = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": ME,
                                                         "folder": "demo-2"}).json()
    _run_setups()
    assert git_ops_db.get_op(retry["op_id"])["status"] == "done"
    assert (ws / "demo-2" / ".git").is_dir()


def test_missing_repository_is_not_found(client, ws, test_db):
    gone = _local_remote(ws / "_remotes" / "gone.git")
    pv2 = _peer_project(test_db, "gone", "Gone", remote=gone)
    op_id = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": ME}).json()["op_id"]
    _run_setups()
    result = git_ops_db.get_op(op_id)["result"]
    assert result["error_code"] == "not_found"
    assert not (ws / "gone").exists()
    assert not [p for p in ws.iterdir() if p.name.startswith(".gone.setup-")]


def test_remote_that_wants_credentials_is_github_auth(client, ws, test_db):
    with auth_required_http_remote() as url:
        pv2 = _peer_project(test_db, "private", "Private", remote=url)
        op_id = client.post("/api/v1/projects/setup",
                            json={"project_v2_id": pv2["id"], "install_id": ME}).json()["op_id"]
        _run_setups()
    result = git_ops_db.get_op(op_id)["result"]
    assert result["error_code"] == "github_auth"
    assert "127.0.0.1" not in result["error"]
    assert not (ws / "private").exists()


def test_folder_project_creates_an_empty_linked_folder(client, ws, test_db):
    pv2 = _peer_project(test_db, "notes", "Notes")  # no Git remote: origin local:notes
    assert pv2["origin"] == "local:notes"
    detail = client.get("/api/v1/projects/workers", params={"project_v2_id": pv2["id"]}).json()
    assert detail["kind"] == "folder" and detail["remote"] is None
    assert detail["default_folder"] == "notes"

    op_id = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": ME}).json()["op_id"]
    _run_setups()

    op = git_ops_db.get_op(op_id)
    assert op["status"] == "done", op
    assert (ws / "notes").is_dir() and not any((ws / "notes").iterdir())
    row = database.get_project(op["result"]["project_id"])
    assert row["id"] != "notes" and row["instance_id"] == ME
    assert row["link_group_id"] == "local:notes" and row["settings"].get("link_group_locked") is True
    assert pv2["id"] in checkouts_db.eligible_base_project_ids(ME)


@pytest.mark.parametrize("length", [100, 150], ids=["at-the-limit", "over-the-limit"])
def test_setup_registers_a_project_whose_name_would_not_fit(client, ws, test_db, length):
    """#1359: the name this worker registers must fit the project-name limit.

    A name at the limit (a peer's over-long name is cut to it) that needs a
    number to stay unique here used to grow past the limit and be refused at
    registration, after the folder had been created.
    """
    name = "n" * length
    pv2 = _peer_project(test_db, "longname", name)
    # This worker already has another project under the name it would take.
    database.create_project(project_id="mine", name=name[:100], description=None, path="mine")

    op_id = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": ME}).json()["op_id"]
    _run_setups()

    op = git_ops_db.get_op(op_id)
    assert op["status"] == "done", op
    row = database.get_project(op["result"]["project_id"])
    assert row["instance_id"] == ME and row["link_group_id"] == "local:longname"
    assert row["name"] == "n" * 98 + " 2"


def test_invalid_folder_is_refused_before_queueing(client, ws, test_db):
    pv2 = _peer_project(test_db, "demo", "Demo", remote=_bare_remote(ws))
    resp = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": ME,
                                                       "folder": "../outside"})
    assert resp.status_code == 400
    assert git_ops_db.list_ops_for_runner(ME, project_setup.SETUP_OP) == []
    assert client.post("/api/v1/projects/setup", json={"install_id": ME}).status_code == 400


# ---------------------------------------------------------------------------
# Cancel and remove
# ---------------------------------------------------------------------------

def test_cancel_a_queued_setup_then_it_reads_as_missing(client, ws, test_db):
    pv2 = _peer_project(test_db, "demo", "Demo", remote=_bare_remote(ws))
    op_id = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": ME}).json()["op_id"]

    assert client.post(f"/api/v1/projects/setup/{op_id}/cancel").json() == {"status": "cancelled"}
    _run_setups()
    assert not (ws / "demo").exists()
    assert client.post(f"/api/v1/projects/setup/{op_id}/cancel").status_code == 409
    assert client.post("/api/v1/projects/setup/psetup-unknown/cancel").status_code == 404
    me = _worker(client.get("/api/v1/projects/workers", params={"project_v2_id": pv2["id"]}).json(), ME)
    assert me["state"] == "missing" and me["setup"] is None


def test_cancel_a_running_clone_kills_it(ws, test_db):
    pv2 = _peer_project(test_db, "demo", "Demo", remote=_bare_remote(ws))
    row = git_ops_db.insert_op(ME, project_setup.SETUP_OP, project_v2_id=pv2["id"], params={},
                               op_id=project_setup.new_op_id())
    git_ops_db.claim_op(row["id"], ME)
    proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
    job = project_setup._Job(row["id"], None, None)
    job.proc = proc
    project_setup._jobs[row["id"]] = job
    try:
        assert project_setup.cancel_local(row["id"]) == {"status": "cancelled"}
        assert proc.wait(timeout=5) != 0
        assert job.cancelled is True
    finally:
        project_setup._jobs.pop(row["id"], None)
        if proc.poll() is None:
            proc.kill()


def test_a_cancelled_clone_leaves_no_temp_folder(ws):
    job = project_setup._Job(project_setup.new_op_id(), None, None)
    job.cancelled = True
    with pytest.raises(project_setup.SetupError) as raised:
        project_setup._clone(job, "file:///nowhere.git", ws / "demo")
    assert raised.value.error_code == "cancelled"
    assert list(ws.iterdir()) == []


def test_remove_from_this_worker_keeps_the_files(client, ws, test_db):
    pv2 = _peer_project(test_db, "demo", "Demo", remote=_bare_remote(ws))
    client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": ME})
    _run_setups()

    resp = client.delete(f"/api/v1/projects/workers/{ME}", params={"project_v2_id": pv2["id"]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["removed"]
    assert (ws / "demo" / "README.md").exists()
    assert pv2["id"] not in checkouts_db.eligible_base_project_ids(ME)
    assert _worker(client.get("/api/v1/projects/workers", params={"project_v2_id": pv2["id"]}).json(),
                   ME)["state"] == "missing"
    assert client.delete(f"/api/v1/projects/workers/{ME}", params={"project_v2_id": pv2["id"]}).status_code == 404


# ---------------------------------------------------------------------------
# Overview merging
# ---------------------------------------------------------------------------

def test_overview_merges_every_worker_state(client, ws, test_db, tmp_path):
    shared = _peer_project(test_db, "shared", "Shared", remote="https://github.com/acme/shared.git")
    checkouts_db.upsert_checkout(shared["id"], PEER, "/peer/code/shared")
    mine = tmp_path / "ws" / "mine"
    mine.mkdir()
    database.create_project(project_id="mine", name="Mine", description=None, path="mine")
    orphan = projects_v2.upsert_project("git:deleted-everywhere", name="Gone")

    body = client.get("/api/v1/projects/overview").json()
    by_name = {p["name"]: p for p in body["projects"]}
    assert "Gone" not in by_name and orphan["id"] not in str(body)
    assert set(by_name) == {"Shared", "Mine"}
    assert by_name["Shared"]["remote"] == "github.com/acme/shared"
    assert by_name["Shared"]["kind"] == "git" and by_name["Shared"]["local_project_id"] is None
    assert _worker(by_name["Shared"], PEER)["state"] == "ready"
    assert _worker(by_name["Shared"], ME)["state"] == "missing"
    assert _worker(by_name["Mine"], ME)["state"] == "ready"
    assert by_name["Mine"]["local_project_id"] == "mine"
    assert _worker(by_name["Mine"], PEER)["state"] == "missing"
    assert "C:/code" not in str(body) and "/peer/code" not in str(body) and str(ws) not in str(body)

    # The peer goes offline: it still has Shared (its record), not Mine.
    test_db.execute("UPDATE installs SET last_seen = '2020-01-01T00:00:00+00:00' WHERE id = ?", (PEER,))
    body = client.get("/api/v1/projects/overview").json()
    by_name = {p["name"]: p for p in body["projects"]}
    assert _worker(by_name["Shared"], PEER)["state"] == "offline_has"
    assert _worker(by_name["Shared"], PEER)["online"] is False
    assert _worker(by_name["Mine"], PEER)["state"] == "offline_missing"


def test_derive_state_fails_open_for_an_unread_peer():
    view = {"install": {"id": PEER, "device_name": "Studio"}, "is_self": False, "online": True,
            "status": None, "unsupported": False}
    assert project_workers.derive_state(pv2_id="pv2-x", view=view, has_offline=False, request=None,
                                        superseded_here=False)[0] == "unknown"
    view["status"] = {"project_ids": [], "ops": [], "projects": {}}
    assert project_workers.derive_state(pv2_id="pv2-x", view=view, has_offline=True, request=None,
                                        superseded_here=False)[0] == "missing"
    waiting = {"id": "psetup-1", "status": "queued_offline"}
    state, info = project_workers.derive_state(pv2_id="pv2-x", view={**view, "online": False, "status": None},
                                               has_offline=False, request=waiting, superseded_here=False)
    assert state == "queued_offline" and info["status"] == "queued"


def test_scoped_api_user_sees_only_its_project_and_no_paths(make_client, ws, test_db):
    database.create_project(project_id="mine", name="Mine", description=None, path="mine")
    (ws / "mine").mkdir()
    other = _peer_project(test_db, "other", "Other", remote="https://github.com/acme/other.git")
    checkouts_db.upsert_checkout(other["id"], PEER, "/peer/code/other")
    user = {"id": "key-1", "project_id": "mine"}
    with make_client(admin=False, api_user=user) as scoped:
        names = [p["name"] for p in scoped.get("/api/v1/projects/overview").json()["projects"]]
        assert names == ["Mine"]
        assert scoped.get("/api/v1/projects/workers", params={"project_v2_id": other["id"]}).status_code == 403
        detail = scoped.get("/api/v1/projects/workers", params={"project_id": "mine"}).json()
        assert all(w["folder"] is None and w["suggested_folder"] is None for w in detail["workers"])
    gone = {"id": "key-2", "project_id": "deleted"}
    with make_client(admin=False, api_user=gone) as orphaned:
        assert orphaned.get("/api/v1/projects/overview").json() == {"projects": []}


# ---------------------------------------------------------------------------
# Peers in a worker network (faked transport)
# ---------------------------------------------------------------------------

@pytest.fixture
def network(monkeypatch, ws):
    """This worker in a network with one peer, ``Studio``, whose answers the test sets."""
    from app.network import control, engine, transport

    ctx = SimpleNamespace(device_id="dev-me", network_id="net", member=lambda device_id: None)
    monkeypatch.setattr(engine, "context", lambda: ctx)
    peer = {"id": PEER, "device_name": "Studio", "approved": True, "online": True, "last_seen": None}
    rows = [{"id": "dev-me", "device_name": "This box", "approved": True, "online": True, "is_self": True}, peer]
    monkeypatch.setattr(project_workers, "_approved_workers", lambda: rows)
    monkeypatch.setattr(project_workers, "_self_install_id", lambda: "dev-me")
    monkeypatch.setattr(project_setup, "_pending_targets", None)
    calls = []
    state = {"handler": None}

    async def fake_call(device_id, action, body=None, *, timeout=None, secure=False):
        calls.append((device_id, action, body))
        return await state["handler"](device_id, action, body or {})

    async def fake_catalog(runner_id):
        return []

    monkeypatch.setattr(control, "call", fake_call)
    monkeypatch.setattr("app.network.git.catalog", fake_catalog)
    monkeypatch.setattr(transport, "online_devices", lambda: {PEER: 1.0} if peer["online"] else {})
    project_setup.invalidate_peer_status()
    yield SimpleNamespace(peer=peer, calls=calls, state=state, control=control)
    _drain_peer_reads()
    project_setup.invalidate_peer_status()


def _drain_peer_reads(timeout: float = 5.0) -> None:
    """Wait for background peer reads started by earlier requests to finish."""
    import time

    deadline = time.monotonic() + timeout
    while project_setup._peer_status_flights:
        assert time.monotonic() < deadline, "peer status read did not finish"
        time.sleep(0.01)


def _age_peer_answer(seconds: float) -> None:
    import time

    stored_at, answer = project_setup._peer_status[PEER]
    project_setup._peer_status[PEER] = (time.monotonic() - seconds, answer)


def _status_calls(network) -> int:
    return sum(1 for _, _, body in network.calls if (body or {}).get("action") == "status")


def _overview_state(client) -> str:
    return _worker(client.get("/api/v1/projects/overview").json()["projects"][0], PEER)["state"]


def test_overview_serves_a_recent_peer_answer_and_refreshes_it_in_the_background(client, ws, test_db, network):
    import threading

    pv2 = _peer_project(test_db, "demo", "Demo", remote=_bare_remote(ws), instance=ME)
    release = threading.Event()
    reply = {"ids": [], "block": False}

    async def peer_worker(device_id, action, body):
        while reply["block"] and not release.is_set():
            await asyncio.sleep(0.01)
        return {"project_ids": list(reply["ids"]), "workspace": "/data/ws", "ops": [], "projects": {}}

    network.state["handler"] = peer_worker
    assert _overview_state(client) == "missing"   # nothing cached: asks the peer
    assert _overview_state(client) == "missing"   # seconds later: the same answer, no new call
    assert _status_calls(network) == 1

    _age_peer_answer(30)
    reply.update(ids=[pv2["id"]], block=True)     # the peer has it now, but answers slowly
    try:
        # Served at once from the last answer while the peer hangs, and five
        # reads start only one refresh.
        assert [_overview_state(client) for _ in range(5)] == ["missing"] * 5
        assert _status_calls(network) == 2
    finally:
        release.set()
    _drain_peer_reads()
    assert _overview_state(client) == "ready"
    assert _status_calls(network) == 2


def test_failed_peer_refresh_keeps_the_last_answer_until_it_is_too_old(client, ws, test_db, network):
    pv2 = _peer_project(test_db, "demo", "Demo", remote=_bare_remote(ws), instance=ME)
    broken = {"on": False}

    async def peer_worker(device_id, action, body):
        if broken["on"]:
            raise network.control.RunnerUnreachable("no route")
        return {"project_ids": [pv2["id"]], "workspace": "/data/ws", "ops": [], "projects": {}}

    network.state["handler"] = peer_worker
    assert _overview_state(client) == "ready"
    broken["on"] = True
    _age_peer_answer(30)
    assert _overview_state(client) == "ready"     # served; the refresh fails
    _drain_peer_reads()
    assert _overview_state(client) == "ready"     # the failure did not replace it
    _drain_peer_reads()
    _age_peer_answer(project_setup.PEER_STATUS_MAX_AGE_SECONDS + 1)
    assert _overview_state(client) == "unknown"   # too old: asked now, unreadable, never "missing"


@pytest.mark.parametrize("signal", ["peer_announced", "changed_here"])
def test_a_change_makes_the_next_overview_ask_the_peer_again(client, ws, test_db, network, signal):
    from app.network import project_catalog

    pv2 = _peer_project(test_db, "demo", "Demo", remote=_bare_remote(ws), instance=ME)
    reply = {"ids": []}

    async def peer_worker(device_id, action, body):
        return {"project_ids": list(reply["ids"]), "workspace": "/data/ws", "ops": [], "projects": {}}

    network.state["handler"] = peer_worker
    assert _overview_state(client) == "missing"
    reply["ids"] = [pv2["id"]]
    if signal == "peer_announced":  # the peer finished a setup and told this worker
        asyncio.run(project_catalog.handle_changed({}, PEER))
    else:  # a setup, cancel or removal made through this worker
        project_setup.emit_changed()
    assert _overview_state(client) == "ready"
    assert _status_calls(network) == 2


def test_a_peer_answer_superseded_while_in_flight_is_not_stored():
    async def scenario():
        project_setup.invalidate_peer_status()
        gate = asyncio.Event()

        async def read():
            await gate.wait()
            return {"status": {"project_ids": ["old"]}, "unsupported": False}

        waiter = asyncio.create_task(project_setup.cached_peer_status(PEER, read))
        await asyncio.sleep(0)
        project_setup.invalidate_peer_status(PEER)  # a change lands mid-read
        gate.set()
        assert (await waiter)["status"]["project_ids"] == ["old"]  # its own reader still gets it
        assert PEER not in project_setup._peer_status

    asyncio.run(scenario())


def test_a_change_to_another_peer_does_not_discard_this_peers_read():
    async def scenario():
        project_setup.invalidate_peer_status()
        gate = asyncio.Event()

        async def read():
            await gate.wait()
            return {"status": {"project_ids": ["kept"]}, "unsupported": False}

        waiter = asyncio.create_task(project_setup.cached_peer_status(PEER, read))
        await asyncio.sleep(0)
        project_setup.invalidate_peer_status("another-peer")  # its setup progress, say
        gate.set()
        await waiter
        assert project_setup._peer_status[PEER][1]["status"]["project_ids"] == ["kept"]
        project_setup.invalidate_peer_status()

    asyncio.run(scenario())


def test_only_the_overview_uses_cached_peer_answers(client, ws, test_db, network):
    _peer_project(test_db, "demo", "Demo", remote=_bare_remote(ws), instance=ME)

    async def peer_worker(device_id, action, body):
        return {"project_ids": [], "workspace": "/data/ws", "ops": [], "projects": {}}

    network.state["handler"] = peer_worker
    _overview_state(client)
    assert _status_calls(network) == 1
    # A setup looks for the clone URL with a plain _collect: it asks the peer
    # now, not the overview's minute-old answer.
    peer_row = {"id": PEER, "device_name": "Studio", "online": True}
    asyncio.run(project_workers._collect([peer_row], "dev-me"))
    assert _status_calls(network) == 2


def test_a_background_read_begun_before_a_removal_does_not_restore_the_offline_catalog(
        client, ws, test_db, network):
    import threading

    pv2 = _peer_project(test_db, "demo", "Demo", remote=_bare_remote(ws), instance=ME)
    release = threading.Event()
    reply = {"ids": [pv2["id"]], "block": False}

    async def peer_worker(device_id, action, body):
        if body.get("action") == "remove":
            reply["ids"] = []
            return {"removed": ["demo-copy"]}
        ids = list(reply["ids"])  # what the peer has when the read reaches it
        while reply["block"] and body.get("project_v2_id") is None and not release.is_set():
            await asyncio.sleep(0.01)
        return {"project_ids": ids, "workspace": "/data/ws", "ops": [], "projects": {}}

    network.state["handler"] = peer_worker
    assert _overview_state(client) == "ready"
    assert pv2["id"] in setup_db.peer_catalogs()[PEER]
    _age_peer_answer(30)
    reply["block"] = True
    try:
        _overview_state(client)  # served at once; its refresh reads the pre-removal list and hangs
        assert client.delete(f"/api/v1/projects/workers/{PEER}",
                             params={"project_v2_id": pv2["id"]}).status_code == 200
        assert pv2["id"] not in setup_db.peer_catalogs().get(PEER, [])
    finally:
        release.set()
    _drain_peer_reads()
    assert pv2["id"] not in setup_db.peer_catalogs().get(PEER, [])


def test_a_delayed_catalog_write_from_before_a_removal_does_not_restore_it(
        client, ws, test_db, network, monkeypatch):
    """The read's generation check passed, but its database write is slow:
    the removal's catalog update must still come last."""
    import threading

    pv2 = _peer_project(test_db, "demo", "Demo", remote=_bare_remote(ws), instance=ME)
    reply = {"ids": [pv2["id"]]}

    async def peer_worker(device_id, action, body):
        if body.get("action") == "remove":
            reply["ids"] = []
            return {"removed": ["demo-copy"]}
        return {"project_ids": list(reply["ids"]), "workspace": "/data/ws", "ops": [], "projects": {}}

    network.state["handler"] = peer_worker
    assert _overview_state(client) == "ready"

    real_save = setup_db.save_peer_catalog
    armed, entered, release = threading.Event(), threading.Event(), threading.Event()

    def slow_save(device_id, ids):
        if armed.is_set():
            armed.clear()  # only the background refresh's write is slow
            entered.set()
            release.wait(5)
        real_save(device_id, ids)

    monkeypatch.setattr(setup_db, "save_peer_catalog", slow_save)
    _age_peer_answer(30)
    armed.set()
    timer = threading.Timer(0.3, release.set)
    try:
        _overview_state(client)  # served at once; its refresh reads the pre-removal list
        assert entered.wait(5), "the background refresh never wrote the catalog"
        timer.start()  # the old write lands while the removal is under way
        assert client.delete(f"/api/v1/projects/workers/{PEER}",
                             params={"project_v2_id": pv2["id"]}).status_code == 200
    finally:
        release.set()
        timer.cancel()
    _drain_peer_reads()
    assert pv2["id"] not in setup_db.peer_catalogs().get(PEER, [])


def test_older_peer_is_unsupported(client, ws, test_db, network):
    pv2 = _peer_project(test_db, "demo", "Demo", remote=_bare_remote(ws), instance=ME)

    async def old_worker(device_id, action, body):
        raise network.control.ControlRefused("Unknown control action")

    network.state["handler"] = old_worker
    resp = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": PEER})
    assert resp.status_code == 409
    assert resp.json()["detail"] == {"error_code": "unsupported",
                                     "error": "Update Studio to set projects up from here"}
    peer = _worker(client.get("/api/v1/projects/workers", params={"project_v2_id": pv2["id"]}).json(), PEER)
    assert peer["state"] == "failed"
    assert peer["setup"]["error_code"] == "unsupported"
    assert "Update Studio" in peer["setup"]["error"]


def test_offline_peer_is_queued_then_dispatched_when_back(client, ws, test_db, network):
    remote = _bare_remote(ws)
    pv2 = _peer_project(test_db, "demo", "Demo", remote=remote, instance=ME)
    network.peer["online"] = False
    started = []

    async def peer_worker(device_id, action, body):
        if body.get("action") == "start":
            started.append(body)
            return {"id": body["op_id"], "status": "queued", "runner_id": device_id}
        if body.get("action") == "status":
            ops = [{"op_id": s["op_id"], "project_v2_id": pv2["id"], "status": "running", "progress": 40,
                    "error_code": None, "error": None} for s in started]
            return {"project_ids": [], "workspace": "/data/ws", "ops": ops, "projects": {}}
        raise AssertionError(body)

    network.state["handler"] = peer_worker
    first = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": PEER,
                                                         "folder": "demo-copy"}).json()
    assert first["status"] == "queued_offline"
    again = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": PEER}).json()
    assert again["op_id"] == first["op_id"]
    overview = client.get("/api/v1/projects/overview").json()
    assert _worker(overview["projects"][0], PEER)["state"] == "queued_offline"
    assert network.calls == []  # nothing was sent to an offline worker

    network.peer["online"] = True
    asyncio.run(project_setup.dispatch_once())
    assert setup_db.get_request(first["op_id"])["status"] == "dispatched"
    spec = started[0]["spec"]
    assert spec["clone_url"] == remote and spec["folder"] == "demo-copy" and spec["kind"] == "git"
    assert started[0]["op_id"] == first["op_id"]

    peer = _worker(client.get("/api/v1/projects/workers", params={"project_v2_id": pv2["id"]}).json(), PEER)
    assert peer["state"] == "setting_up" and peer["setup"]["progress"] == 40


def test_withdraw_a_request_waiting_for_an_offline_peer(client, ws, test_db, network):
    pv2 = _peer_project(test_db, "demo", "Demo", remote=_bare_remote(ws), instance=ME)
    network.peer["online"] = False
    op_id = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": PEER}).json()["op_id"]
    assert client.post(f"/api/v1/projects/setup/{op_id}/cancel").json() == {"status": "cancelled"}
    peer = _worker(client.get("/api/v1/projects/workers", params={"project_v2_id": pv2["id"]}).json(), PEER)
    assert peer["state"] == "offline_missing" and peer["setup"] is None


def test_unreadable_online_peer_is_unknown_never_missing(client, ws, test_db, network):
    pv2 = _peer_project(test_db, "demo", "Demo", remote=_bare_remote(ws), instance=ME)

    async def broken(device_id, action, body):
        raise network.control.RunnerUnreachable("no route")

    network.state["handler"] = broken
    peer = _worker(client.get("/api/v1/projects/workers", params={"project_v2_id": pv2["id"]}).json(), PEER)
    assert peer["state"] == "unknown"


def test_overview_and_workers_routes_precede_project_ids():
    from app.api import projects
    from app.main import app

    routers = [getattr(route, "original_router", route) for route in app.routes]
    assert routers.index(project_workers.router) < routers.index(projects.router)


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

def test_classify_clone_failure_codes_and_redaction():
    classify = project_setup.classify_clone_failure
    gh = "https://github.com/acme/private.git"
    assert classify("fatal: could not read Username for 'https://github.com': terminal prompts disabled",
                    gh).error_code == "github_auth"
    not_found = "remote: Repository not found.\nfatal: repository 'https://github.com/acme/private.git/' not found"
    assert classify(not_found, gh, github_signed_in=lambda: False).error_code == "github_auth"
    assert classify(not_found, gh, github_signed_in=lambda: True).error_code == "not_found"
    assert classify("fatal: unable to access 'https://github.com/a/b.git/': Could not resolve host: github.com",
                    gh).error_code == "network"
    other = classify("fatal: weird failure at https://user:s3cret@example.com/x.git", "https://example.com/x.git")
    assert other.error_code == "internal" and "s3cret" not in str(other)


def test_parse_progress_and_display_remote():
    assert project_setup.parse_progress("Receiving objects:  50% (5/10), 1 KiB") == 42
    assert project_setup.parse_progress("Resolving deltas: 100% (3/3), done.") == 95
    assert project_setup.parse_progress("remote: Counting objects: 10% (1/10)") is None
    assert project_setup.display_remote("https://tok:x@github.com/Acme/Repo.git") == "github.com/Acme/Repo"
    assert project_setup.display_remote("git@github.com:acme/repo.git") == "github.com/acme/repo"
    assert project_setup.display_remote("ssh://git@github.com/acme/repo.git") == "github.com/acme/repo"
    assert project_setup.display_remote(None) is None


def test_peer_control_action_start_status_cancel_remove(ws, test_db, monkeypatch):
    """The owner side of ``project-setup``, as a requesting worker drives it."""
    from app.network import control, engine, git as network_git

    assert control.known_action("project-setup")
    monkeypatch.setattr(engine, "context", lambda: SimpleNamespace(device_id="dev-me"))
    monkeypatch.setattr(network_git, "device_id", lambda runner_id: runner_id)
    remote = _bare_remote(ws)
    pv2 = _peer_project(test_db, "demo", "Demo", remote=remote)
    spec = {"project_v2_id": pv2["id"], "origin": pv2["origin"], "name": "Demo", "kind": "git",
            "clone_url": remote, "folder": "demo", "mode": "auto"}

    def call(body):
        return asyncio.run(project_setup.handle_control(body, "dev-requester"))

    with pytest.raises(ValueError):
        call({"action": "start", "op_id": "not-an-id", "spec": spec})
    with pytest.raises(ValueError):
        call({"action": "start", "op_id": project_setup.new_op_id(),
              "spec": {**spec, "clone_url": "https://github.com/someone/else.git"}})
    with pytest.raises(ValueError):
        call({"action": "nope"})

    op_id = project_setup.new_op_id()
    started = call({"action": "start", "op_id": op_id, "spec": spec})
    assert started == {"id": op_id, "status": "queued", "runner_id": "dev-me"}
    assert git_ops_db.get_op(op_id)["params"]["requested_by"] == "dev-requester"
    status = call({"action": "status", "project_v2_id": pv2["id"]})
    assert [op["op_id"] for op in status["ops"]] == [op_id]
    assert status["workspace"] == str(ws)
    assert call({"action": "cancel", "op_id": op_id}) == {"status": "cancelled"}
    with pytest.raises(PermissionError):
        call({"action": "cancel", "op_id": op_id})

    op_id = project_setup.new_op_id()
    call({"action": "start", "op_id": op_id, "spec": spec})
    _run_setups()
    status = call({"action": "status", "project_v2_id": pv2["id"]})
    assert pv2["id"] in status["project_ids"] and status["detail"]["branch"] == "main"
    assert status["projects"][pv2["id"]]["clone_url"] == remote
    assert call({"action": "remove", "project_v2_id": pv2["id"]})["removed"]
    with pytest.raises(LookupError):
        call({"action": "remove", "project_v2_id": pv2["id"]})
    assert (ws / "demo" / "README.md").exists()


# ---------------------------------------------------------------------------
# The project's own remote: clone source and replicated identity
# ---------------------------------------------------------------------------

@pytest.fixture
def fresh_records(monkeypatch):
    """No git-record cache or one-time remote backfill carried over from another test."""
    from app.api import git_helpers

    monkeypatch.setattr(git_helpers, "_repo_record_cache", {})
    monkeypatch.setattr(project_setup, "_remotes_backfilled", False)


def _outside_remote(ws: Path, name: str = "demo") -> str:
    """A bare repo OUTSIDE the workspace and every project folder (like the dev
    loop's shared ``remotes/``, or a NAS path both workers mount)."""
    src = init_repo(ws.parent / f"{name}-src", files={"README.md": f"{name}\n"})
    bare = ws.parent / "remotes" / f"{name}.git"
    bare.parent.mkdir(exist_ok=True)
    git(ws.parent, "init", "-q", "--bare", "-b", "main", str(bare))
    git(src, "remote", "add", "origin", str(bare))
    git(src, "push", "-q", "-u", "origin", "main")
    return _local_remote(bare)


def test_setup_clones_the_projects_own_remote_from_outside_the_workspace(client, ws, test_db, fresh_records):
    remote = _outside_remote(ws)
    pv2 = _peer_project(test_db, "demo", "Demo", remote=remote)
    resp = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": ME})
    assert resp.status_code == 202, resp.text
    _run_setups()
    assert git_ops_db.get_op(resp.json()["op_id"])["status"] == "done"
    assert (ws / "demo" / "README.md").read_text() == "demo\n"


def test_a_local_source_that_is_not_the_projects_remote_stays_refused(ws, test_db):
    validate = project_setup._validate_clone_url
    remote = _outside_remote(ws)
    other = _outside_remote(ws, "other")
    origin = auto_link_group_id(remote)
    assert validate(remote, origin) == remote
    # Another repository on this disk, under this project's identity: refused.
    with pytest.raises(ValueError, match="own remote"):
        validate(other, origin)
    # An identity that is not a remote hash names no remote until one is stored.
    manual = projects_v2.upsert_project("manual:group-1", name="Linked")
    with pytest.raises(ValueError, match="own remote"):
        validate(remote, manual["origin"])
    projects_v2.record_remote(manual["origin"], remote, "main")
    assert validate(remote, manual["origin"]) == remote
    with pytest.raises(ValueError, match="own remote"):
        validate(other, manual["origin"])
    # Relative paths and remote helpers stay refused whatever the identity.
    with pytest.raises(ValueError, match="absolute"):
        validate("remotes/demo.git", "manual:group-1")
    with pytest.raises(ValueError):
        validate("ext::sh -c touch% /tmp/pwned", origin)
    # Inside the workspace is still fine for any identity, as /git/clone allows the owner.
    assert validate(_bare_remote(ws, "inside"), "manual:group-1").endswith("_remotes/inside.git")


def test_the_remote_is_stored_on_the_replicated_identity_and_outlives_every_copy(client, ws, test_db,
                                                                               fresh_records):
    remote = _outside_remote(ws)
    git(ws, "clone", "-q", remote, "demo")
    database.create_project(project_id="demo", name="Demo", description=None, path="demo")
    origin = auto_link_group_id(remote)

    # Never polled by the Git panel: the read itself records it as a Git project.
    listed = {p["name"]: p for p in client.get("/api/v1/projects/overview").json()["projects"]}
    assert listed["Demo"]["kind"] == "git" and listed["Demo"]["default_branch"] == "main"
    assert database.get_project("demo")["link_group_id"] == origin
    pv2 = projects_v2.get_project_v2_by_origin(origin)
    assert projects_v2.stored_remote(pv2) == (remote, "main")

    # The only copy's record goes (and with it its git_repositories row).
    assert client.delete(f"/api/v1/projects/workers/{ME}", params={"project_v2_id": pv2["id"]}).status_code == 200
    assert database.get_git_repository_by_project("demo") is None
    detail = client.get("/api/v1/projects/workers", params={"project_v2_id": pv2["id"]}).json()
    assert detail["kind"] == "git" and detail["remote"] == project_setup.display_remote(remote)
    assert detail["default_branch"] == "main"

    op = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": ME,
                                                     "folder": "demo-again"}).json()
    assert op["status"] == "queued"
    _run_setups()
    assert git_ops_db.get_op(op["op_id"])["status"] == "done"
    assert (ws / "demo-again" / "README.md").read_text() == "demo\n"


def test_record_remote_fills_gaps_and_never_flaps_between_spellings(mock_db):
    from app.core.project_links import record_project_remote

    url = "https://github.com/Acme/Repo.git"
    origin = auto_link_group_id(url)
    row = projects_v2.upsert_project(origin, name="Repo")
    assert projects_v2.record_remote(origin, url) is True
    assert projects_v2.stored_remote(projects_v2.get_project_v2(row["id"])) == (url, None)
    assert projects_v2.record_remote(origin, url, "main") is True  # the branch was missing
    # Another spelling of the same remote changes nothing (workers never take turns).
    assert projects_v2.record_remote(origin, "https://github.com/acme/repo", "trunk") is False
    # Another repository's remote is never stored on this identity.
    assert projects_v2.record_remote(origin, "https://github.com/acme/other.git") is False
    assert projects_v2.record_remote("git:unknown", url) is False
    assert projects_v2.stored_remote(projects_v2.get_project_v2(row["id"])) == (url, "main")

    # The project path stores it without credentials, on the project's current identity.
    database.create_project(project_id="tok", name="Tok", description=None, path="tok")
    secret = "https://user:s3cret@github.com/acme/tok.git"
    database.set_project_link_group("tok", auto_link_group_id("https://github.com/acme/tok.git"))
    assert record_project_remote("tok", secret, "main") is True
    stored = projects_v2.get_project_v2_by_origin(auto_link_group_id("https://github.com/acme/tok.git"))
    assert projects_v2.stored_remote(stored) == ("https://github.com/acme/tok.git", "main")
    assert "s3cret" not in str(stored)


def test_backfill_stores_remotes_known_before_this_existed(mock_db, test_db):
    from app.core.project_links import backfill_project_remotes

    remote = "https://github.com/acme/old.git"
    pv2 = _peer_project(test_db, "old", "Old", remote=remote, instance=ME)
    assert projects_v2.stored_remote(projects_v2.get_project_v2(pv2["id"])) == (None, None)
    assert backfill_project_remotes() == 1
    assert projects_v2.stored_remote(projects_v2.get_project_v2(pv2["id"]))[0] == remote
    assert backfill_project_remotes() == 0  # nothing left to write


def test_self_seed_clone_url_prefers_the_stored_remote(mock_db):
    from app.core import checkout_manager

    url = "https://github.com/acme/seed.git"
    origin = auto_link_group_id(url)
    row = projects_v2.upsert_project(origin, name="Seed")
    assert checkout_manager._resolve_clone_url(origin, row) is None  # nobody knows it yet
    projects_v2.record_remote(origin, url, "main")
    row = projects_v2.get_project_v2(row["id"])
    assert checkout_manager._resolve_clone_url(origin, row) == url  # no legacy record needed
    assert checkout_manager._resolve_clone_url(auto_link_group_id("https://x.example/y.git"), row) is None


def test_removing_from_a_peer_forgets_it_in_the_cached_catalog(client, ws, test_db, network):
    pv2 = _peer_project(test_db, "demo", "Demo", remote=_bare_remote(ws), instance=ME)
    setup_db.save_peer_catalog(PEER, [pv2["id"], "pv2-other"])

    async def peer_worker(device_id, action, body):
        if body.get("action") == "remove":
            return {"removed": ["demo-copy"]}
        return {"project_ids": [], "workspace": "/data/ws", "ops": [], "projects": {}}

    network.state["handler"] = peer_worker
    assert client.delete(f"/api/v1/projects/workers/{PEER}", params={"project_v2_id": pv2["id"]}).status_code == 200
    assert setup_db.peer_catalogs()[PEER] == ["pv2-other"]


def test_a_removal_whose_answer_was_lost_clears_this_workers_setup_rows(client, ws, test_db, network):
    """The peer removed its record but the answer never came back. The failed
    setup row kept here used to stay, so the worker read "failed" for good: a
    second removal is refused there ("no record") and never reached the cleanup."""
    pv2 = _peer_project(test_db, "demo", "Demo", remote=_bare_remote(ws), instance=ME)
    setup_db.insert_request("op-old", pv2["id"], PEER, {}, setup_db.REQUEST_ERROR,
                            error_code="clone_failed", error="clone failed")
    held = {"ids": [pv2["id"]]}

    async def peer_worker(device_id, action, body):
        if body.get("action") == "remove":
            held["ids"] = []  # applied there; the answer is lost on the way back
            raise network.control.MaybeApplied("Studio did not answer in time. It may still have been applied.")
        return {"project_ids": list(held["ids"]), "workspace": "/data/ws", "ops": [], "projects": {}}

    network.state["handler"] = peer_worker
    response = client.delete(f"/api/v1/projects/workers/{PEER}", params={"project_v2_id": pv2["id"]})
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert isinstance(detail, str) and "Studio" in detail and "may have" in detail
    assert "offline" not in detail.lower()
    assert setup_db.list_requests(project_v2_id=pv2["id"]) == []
    _drain_peer_reads()
    body = client.get("/api/v1/projects/workers", params={"project_v2_id": pv2["id"]}).json()
    assert _worker(body, PEER)["state"] == "missing"


def test_an_unconfirmed_removal_keeps_a_setup_still_waiting_to_be_sent(client, ws, test_db, network):
    # A start whose send failed to connect is kept as queued_offline even with
    # the worker listed online; a removal answered with a 5xx before the peer
    # removed anything must not drop it, or nothing is sent when it recovers.
    pv2 = _peer_project(test_db, "demo", "Demo", remote=_bare_remote(ws), instance=ME)
    setup_db.insert_request("op-wait", pv2["id"], PEER, {}, setup_db.REQUEST_QUEUED_OFFLINE)

    async def peer_worker(device_id, action, body):
        if body.get("action") == "remove":
            raise network.control.MaybeApplied("HTTP 502 Bad gateway")
        return {"project_ids": [], "workspace": "/data/ws", "ops": [], "projects": {}}

    network.state["handler"] = peer_worker
    response = client.delete(f"/api/v1/projects/workers/{PEER}", params={"project_v2_id": pv2["id"]})
    assert response.status_code == 409
    assert "did not confirm the removal" in response.json()["detail"]
    assert [row["id"] for row in setup_db.list_requests(project_v2_id=pv2["id"])] == ["op-wait"]


def test_a_removal_that_never_reached_the_peer_keeps_this_workers_setup_rows(client, ws, test_db, network):
    pv2 = _peer_project(test_db, "demo", "Demo", remote=_bare_remote(ws), instance=ME)
    setup_db.insert_request("op-old", pv2["id"], PEER, {}, setup_db.REQUEST_ERROR,
                            error_code="clone_failed", error="clone failed")

    async def peer_worker(device_id, action, body):
        if body.get("action") == "remove":
            raise network.control.RunnerUnreachable("no route")
        return {"project_ids": [], "workspace": "/data/ws", "ops": [], "projects": {}}

    network.state["handler"] = peer_worker
    response = client.delete(f"/api/v1/projects/workers/{PEER}", params={"project_v2_id": pv2["id"]})
    assert response.status_code == 409
    assert response.json()["detail"]["error_code"] == project_setup.OFFLINE
    assert [row["id"] for row in setup_db.list_requests(project_v2_id=pv2["id"])] == ["op-old"]


def test_session_count_follows_a_project_linked_to_its_remote_after_its_first_chats(client, ws, test_db):
    database.create_project(project_id="late", name="Late", description=None, path="late")
    (ws / "late").mkdir()
    old_pv2 = projects_v2.upsert_project("local:late", name="Late")
    database.create_session("s-late-1", "default", project_id="late")
    test_db.execute("UPDATE sessions SET project_v2_id = ? WHERE id = 's-late-1'", (old_pv2["id"],))
    origin = auto_link_group_id("https://github.com/acme/late.git")
    database.set_project_link_group("late", origin)
    projects_v2.upsert_project(origin, name="Late")
    listed = {p["name"]: p for p in client.get("/api/v1/projects/overview").json()["projects"]}
    assert listed["Late"]["project_v2_id"] == projects_v2.project_v2_id_for_origin(origin)
    assert listed["Late"]["session_count"] == 1


# ---------------------------------------------------------------------------
# Start at once; don't flood the requester
# ---------------------------------------------------------------------------

def test_a_queued_setup_starts_at_once_from_a_peer_or_this_worker(client, ws, test_db, monkeypatch):
    """``start_local`` runs in a worker thread with no event loop to kick from,
    so a setup queued from a peer used to wait for the next scheduled claim pass
    (seen live: about 37 s on a worker that had just paired)."""
    from app.network import engine, git as network_git

    kicks = []
    monkeypatch.setattr(git_ops_runner, "kick", lambda: kicks.append(1))

    here = _peer_project(test_db, "other", "Other", remote=_bare_remote(ws, "other"))
    response = client.post("/api/v1/projects/setup",
                           json={"project_v2_id": here["id"], "install_id": ME})
    assert response.status_code == 202 and response.json()["status"] == "queued"
    assert kicks == [1]

    monkeypatch.setattr(engine, "context", lambda: SimpleNamespace(device_id="dev-me"))
    monkeypatch.setattr(network_git, "device_id", lambda runner_id: runner_id)
    remote = _bare_remote(ws)
    pv2 = _peer_project(test_db, "demo", "Demo", remote=remote)
    spec = {"project_v2_id": pv2["id"], "origin": pv2["origin"], "name": "Demo", "kind": "git",
            "clone_url": remote, "folder": "demo", "mode": "auto"}
    started = asyncio.run(project_setup.handle_control(
        {"action": "start", "op_id": project_setup.new_op_id(), "spec": spec}, "dev-requester"))
    assert started["status"] == "queued"
    assert kicks == [1, 1]


def test_progress_notices_are_capped_at_one_a_second(monkeypatch):
    notified = []
    monkeypatch.setattr(project_setup, "_notify_threadsafe", lambda job: notified.append(job))
    monkeypatch.setattr(git_ops_db, "set_running_result", lambda *args, **kwargs: None)
    clock = [100.0]
    monkeypatch.setattr(project_setup.time, "monotonic", lambda: clock[0])
    job = project_setup._Job("psetup-x", "dev-requester", None)

    for value in range(0, 101, 10):  # a fast clone: every 10% step at once
        project_setup._report_progress(job, value)
    assert len(notified) == 1
    clock[0] += 1.5
    project_setup._report_progress(job, 100)
    assert len(notified) == 2


# ---------------------------------------------------------------------------
# A folder added here, then set up on other workers (the owner's
# "Folder on Office PC" + "Set it up on: Home Server" report)
# ---------------------------------------------------------------------------

def _local_twin(project_id: str):
    return projects_v2.get_project_v2_by_origin(f"local:{project_id}")


def _enqueued(op_id: str) -> dict:
    return git_ops_db.get_op(op_id)["params"]


def test_a_git_folder_added_here_is_its_remotes_project_from_the_start(client, ws, test_db):
    from app.api.projects import create_project_record_sync
    from app.core.models import ProjectCreate

    remote = _bare_remote(ws)
    git(ws, "clone", "-q", remote, "sideproject")
    created = create_project_record_sync(ProjectCreate(id="sideproject", name="sideproject", path="sideproject"))

    origin = auto_link_group_id(remote)
    assert created["link_group_id"] == origin
    assert _local_twin("sideproject") is None  # never seeded, so never a second project
    assert database.get_git_repository_by_project("sideproject")["remote_url"] == remote

    # The dialog asks for the other worker right after creating, by project id.
    resp = client.post("/api/v1/projects/setup", json={"project_id": "sideproject", "install_id": PEER,
                                                       "folder": "sideproject"})
    assert resp.status_code == 202, resp.text
    params = _enqueued(resp.json()["op_id"])
    assert params["kind"] == "git" and params["clone_url"] == remote and params["origin"] == origin
    assert git_ops_db.get_op(resp.json()["op_id"])["project_v2_id"] == projects_v2.project_v2_id_for_origin(origin)

    listed = [p for p in client.get("/api/v1/projects/overview").json()["projects"] if p["name"] == "sideproject"]
    assert len(listed) == 1 and listed[0]["kind"] == "git"


def test_a_folder_without_a_remote_stays_a_folder_project(client, ws, test_db):
    from app.api.projects import create_project_record_sync
    from app.core.models import ProjectCreate

    init_repo(ws / "scratch", files={"a.txt": "a\n"})  # Git, but no remote
    (ws / "plain").mkdir()
    assert create_project_record_sync(ProjectCreate(id="scratch", name="Scratch", path="scratch"))["link_group_id"] is None
    assert create_project_record_sync(ProjectCreate(id="plain", name="Plain", path="plain"))["link_group_id"] is None
    resp = client.post("/api/v1/projects/setup", json={"project_id": "plain", "install_id": PEER})
    params = _enqueued(resp.json()["op_id"])
    assert params["kind"] == "folder" and params["clone_url"] is None and params["origin"] == "local:plain"


def test_setup_asked_before_the_remote_was_read_sends_the_clone(client, ws, test_db, fresh_records):
    # A project row recorded before its remote was read (an older worker, or
    # an import): the setup request reads it as local:late, and only the
    # request's own repository check links it (#802). It still sends the clone.
    remote = _bare_remote(ws)
    git(ws, "clone", "-q", remote, "late")
    database.create_project(project_id="late", name="Late", description=None, path="late")
    assert database.get_project("late")["link_group_id"] is None

    resp = client.post("/api/v1/projects/setup", json={"project_id": "late", "install_id": PEER})
    assert resp.status_code == 202, resp.text
    params = _enqueued(resp.json()["op_id"])
    assert params["kind"] == "git" and params["clone_url"] == remote
    assert params["origin"] == auto_link_group_id(remote)


def test_registering_a_set_up_project_leaves_no_local_twin(client, ws, test_db):
    remote = _bare_remote(ws)
    git_pv2 = _peer_project(test_db, "gitproj", "GitProj", remote=remote)
    folder_pv2 = _peer_project(test_db, "folderproj", "FolderProj")
    op_ids = [client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": ME,
                                                          "folder": folder}).json()["op_id"]
              for pv2, folder in ((git_pv2, "sideproject"), (folder_pv2, "notes"))]
    _run_setups()

    for op_id, pv2 in zip(op_ids, (git_pv2, folder_pv2)):
        op = git_ops_db.get_op(op_id)
        assert op["status"] == "done", op
        row = database.get_project(op["result"]["project_id"])
        assert row["link_group_id"] == pv2["origin"]
        assert _local_twin(row["id"]) is None, row["id"]
    origins = {row["origin"] for row in projects_v2.list_projects_v2()}
    assert origins == {git_pv2["origin"], folder_pv2["origin"]}
    names = [p["name"] for p in client.get("/api/v1/projects/overview").json()["projects"]]
    assert sorted(names) == ["FolderProj", "GitProj"]


def test_setup_of_this_workers_own_folder_under_its_old_identity_adopts_it(ws, test_db):
    # The failed Office PC op: kind folder, mode auto, origin local:sideproject,
    # into the folder that IS this worker's sideproject project (since linked to its remote).
    remote = _bare_remote(ws)
    git(ws, "clone", "-q", remote, "sideproject")
    (ws / "sideproject" / "work.txt").write_text("mine")
    database.create_project(project_id="sideproject", name="sideproject", description=None, path="sideproject")
    database.set_project_link_group("sideproject", auto_link_group_id(remote))
    old_origin = "local:sideproject"
    row = git_ops_db.insert_op(ME, project_setup.SETUP_OP,
                               project_v2_id=projects_v2.project_v2_id_for_origin(old_origin),
                               params={"origin": old_origin, "name": "sideproject", "kind": "folder", "mode": "auto",
                                       "clone_url": None, "folder": "sideproject",
                                       "path": str(ws / "sideproject"), "requested_by": None},
                               op_id=project_setup.new_op_id())
    _run_setups()

    op = git_ops_db.get_op(row["id"])
    assert op["status"] == "done", op
    assert op["result"]["project_id"] == "sideproject" and op["result"]["already"] is True
    assert database.get_project("sideproject")["link_group_id"] == auto_link_group_id(remote)  # not relinked
    assert (ws / "sideproject" / "work.txt").read_text() == "mine"


def test_folder_project_uses_a_non_empty_folder_already_there(client, ws, test_db):
    pv2 = _peer_project(test_db, "notes", "Notes")
    (ws / "notes").mkdir()
    (ws / "notes" / "todo.txt").write_text("keep")

    op_id = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": ME}).json()["op_id"]
    _run_setups()

    op = git_ops_db.get_op(op_id)
    assert op["status"] == "done" and op["result"]["adopted"] is True, op
    assert sorted(p.name for p in (ws / "notes").iterdir()) == ["todo.txt"]
    assert (ws / "notes" / "todo.txt").read_text() == "keep"
    row = database.get_project(op["result"]["project_id"])
    assert row["link_group_id"] == "local:notes" and row["settings"].get("link_group_locked") is True
    assert pv2["id"] in checkouts_db.eligible_base_project_ids(ME)


def test_existing_folders_that_are_another_project_stay_refused(client, ws, test_db):
    # A Git project never adopts a clone of a different repository.
    pv2 = _peer_project(test_db, "demo", "Demo", remote=_bare_remote(ws))
    other = _bare_remote(ws, "other")
    git(ws, "clone", "-q", other, "demo")
    op_id = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": ME}).json()["op_id"]
    _run_setups()
    op = git_ops_db.get_op(op_id)
    assert op["status"] == "error" and op["result"]["error_code"] == "folder_exists", op
    assert auto_link_group_id(git(ws / "demo", "remote", "get-url", "origin").strip()) == auto_link_group_id(other)

    # A plain folder project never takes over a folder that is this worker's other (Git) project.
    database.create_project(project_id="mine", name="Mine", description=None, path="demo",
                            link_group_id=auto_link_group_id(other))
    notes = _peer_project(test_db, "notes", "Notes")
    op_id = client.post("/api/v1/projects/setup", json={"project_v2_id": notes["id"], "install_id": ME,
                                                        "folder": "demo"}).json()["op_id"]
    _run_setups()
    op = git_ops_db.get_op(op_id)
    assert op["status"] == "error" and op["result"]["error_code"] == "folder_exists", op
    assert database.get_project("mine")["link_group_id"] == auto_link_group_id(other)


def test_a_peers_same_named_folder_project_is_not_this_workers_git_project(client, ws, test_db):
    # Another worker's plain-folder ``local:demo`` and this worker's unrelated
    # Git project ``demo`` share only a name: no first-link record proves they
    # are one project, so setup neither redirects to it nor reports it set up.
    remote = _bare_remote(ws)
    git(ws, "clone", "-q", remote, "demo")
    database.create_project(project_id="demo", name="Demo", description=None, path="demo",
                            link_group_id=auto_link_group_id(remote))
    peer = projects_v2.upsert_project("local:demo", name="Demo")

    resp = client.post("/api/v1/projects/setup", json={"project_v2_id": peer["id"], "install_id": PEER})
    assert resp.status_code == 202, resp.text
    params = _enqueued(resp.json()["op_id"])
    assert params["origin"] == "local:demo" and params["kind"] == "folder" and params["clone_url"] is None

    row = git_ops_db.insert_op(ME, project_setup.SETUP_OP, project_v2_id=peer["id"],
                               params={"origin": "local:demo", "name": "Demo", "kind": "folder", "mode": "auto",
                                       "clone_url": None, "folder": "demo", "path": str(ws / "demo"),
                                       "requested_by": None},
                               op_id=project_setup.new_op_id())
    _run_setups()
    op = git_ops_db.get_op(row["id"])
    assert op["status"] == "error" and op["result"]["error_code"] == "folder_exists", op
    assert database.get_project("demo")["link_group_id"] == auto_link_group_id(remote)


def test_a_registered_project_whose_folder_is_gone_is_set_up_again(ws, test_db):
    remote = _bare_remote(ws)
    origin = auto_link_group_id(remote)
    database.create_project(project_id="demo", name="Demo", description=None, path="demo", link_group_id=origin)
    assert not (ws / "demo").exists()
    row = git_ops_db.insert_op(ME, project_setup.SETUP_OP, project_v2_id=projects_v2.project_v2_id_for_origin(origin),
                               params={"origin": origin, "name": "Demo", "kind": "git", "mode": "auto",
                                       "clone_url": remote, "folder": "demo", "path": str(ws / "demo"),
                                       "requested_by": None},
                               op_id=project_setup.new_op_id())
    _run_setups()
    op = git_ops_db.get_op(row["id"])
    assert op["status"] == "done" and not op["result"].get("already"), op
    assert (ws / "demo" / "README.md").read_text() == "demo\n"  # cloned, not reported "already set up"


def test_importing_a_git_folder_from_provider_settings_leaves_no_local_twin(ws, test_db):
    from app.core import settings_import_service

    remote = _bare_remote(ws)
    git(ws, "clone", "-q", remote, "imported")
    result = settings_import_service._register_project(ws / "imported")
    assert result["status"] == "imported", result
    project_id = result["project_id"]
    assert database.get_project(project_id)["link_group_id"] == auto_link_group_id(remote)
    assert _local_twin(project_id) is None
    assert database.get_git_repository_by_project(project_id)["remote_url"] == remote


# ---------------------------------------------------------------------------
# A new project cloned from the New project dialog (POST /projects/clone)
# ---------------------------------------------------------------------------

def _https(monkeypatch, local: str, name: str = "demo", *, allow_file: bool = True,
           url: str | None = None) -> str:
    """An https:// URL (or the given ``url``) that git reaches as the local
    repository ``local`` (``POST /projects/clone`` takes network remotes only).

    Test-only: ``allow_file`` lets a new project's clone use the file
    transport, which the production ``NEW_PROJECT_PROTOCOLS`` refuses (see
    ``test_a_new_project_clone_never_reads_a_local_repository``)."""
    import os

    if allow_file:
        monkeypatch.setattr(project_setup, "NEW_PROJECT_PROTOCOLS", "https:http:ssh:file")
    url = url or f"https://git.example.com/example-org/{name}.git"
    count = int(os.environ.get("GIT_CONFIG_COUNT") or 0)
    monkeypatch.setenv(f"GIT_CONFIG_KEY_{count}", f"url.{local}.insteadOf")
    monkeypatch.setenv(f"GIT_CONFIG_VALUE_{count}", url)
    monkeypatch.setenv("GIT_CONFIG_COUNT", str(count + 1))
    return url


def _clone_new(client, clone_url: str, **extra):
    return client.post("/api/v1/projects/clone", json={"id": "demo", "name": "Demo", "clone_url": clone_url, **extra})


def _listed(client, project_v2_id: str) -> bool:
    return any(p["project_v2_id"] == project_v2_id for p in client.get("/api/v1/projects/overview").json()["projects"])


def test_clone_new_registers_the_project_only_after_the_clone(client, ws, test_db, monkeypatch):
    remote = _https(monkeypatch, _bare_remote(ws))
    resp = _clone_new(client, remote)
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["project_id"] == "demo" and body["status"] == "queued"
    assert database.get_project("demo") is None  # nothing registered while it clones
    assert client.get(f"/api/v1/projects/setup/{body['op_id']}").json()["status"] == "queued"

    _run_setups()

    status = client.get(f"/api/v1/projects/setup/{body['op_id']}").json()
    assert status["status"] == "done" and status["progress"] == 100 and status["project_id"] == "demo"
    row = database.get_project("demo")
    assert row["name"] == "Demo" and row["path"] == "demo" and row["instance_id"] == ME
    assert row["link_group_id"] == auto_link_group_id(remote)
    assert (ws / "demo" / "README.md").read_text() == "demo\n"
    assert _listed(client, body["project_v2_id"])


def test_a_failed_clone_leaves_no_project_and_a_retry_works(client, ws, test_db, monkeypatch):
    local = _local_remote(ws / "_remotes" / "demo.git")  # not created yet
    remote = _https(monkeypatch, local)
    first = _clone_new(client, remote)
    assert first.status_code == 202, first.text
    _run_setups()

    status = client.get(f"/api/v1/projects/setup/{first.json()['op_id']}").json()
    assert status["status"] == "error" and status["error_code"] == "not_found", status
    assert status["project_id"] is None
    assert database.get_project("demo") is None
    assert not (ws / "demo").exists()
    assert not _listed(client, first.json()["project_v2_id"])  # no half-made project on the Projects page

    assert _bare_remote(ws) == local  # the repository now exists: the same request succeeds
    retry = _clone_new(client, remote)
    assert retry.status_code == 202, retry.text
    _run_setups()
    assert client.get(f"/api/v1/projects/setup/{retry.json()['op_id']}").json()["status"] == "done"
    assert database.get_project("demo")["name"] == "Demo"
    assert _listed(client, retry.json()["project_v2_id"])


def test_clone_new_refuses_a_repository_that_is_already_a_project(client, ws, test_db, monkeypatch):
    remote = _https(monkeypatch, _bare_remote(ws))
    _clone_new(client, remote)
    _run_setups()
    again = client.post("/api/v1/projects/clone", json={"id": "demo-2", "name": "Demo 2", "clone_url": remote + "/"})
    assert again.status_code == 409
    assert again.json()["detail"]["error_code"] == "already_added"
    assert again.json()["detail"]["project_id"] == "demo"


def test_clone_new_refuses_a_taken_id_or_a_folder_with_files_before_cloning(client, ws, test_db, monkeypatch):
    remote = _https(monkeypatch, _bare_remote(ws))
    database.create_project(project_id="demo", name="Other", description=None, path="other")
    taken = _clone_new(client, remote)
    assert taken.status_code == 409 and "already exists" in taken.json()["detail"]

    (ws / "demo2").mkdir()
    (ws / "demo2" / "notes.txt").write_text("mine")
    busy = client.post("/api/v1/projects/clone", json={"id": "demo2", "name": "Demo 2", "clone_url": remote})
    assert busy.status_code == 409 and busy.json()["detail"]["error_code"] == "folder_exists"
    assert git_ops_db.list_ops_for_runner(ME, project_setup.SETUP_OP) == []
    assert (ws / "demo2" / "notes.txt").read_text() == "mine"


def test_clone_new_refuses_a_repository_whose_project_moved(client, ws, test_db, monkeypatch):
    old = _https(monkeypatch, _bare_remote(ws, "demo"), "demo")
    new = _https(monkeypatch, _bare_remote(ws, "moved"), "moved")
    pv2 = _peer_project(test_db, "elsewhere", "Demo", remote=old)
    projects_v2.pin_remote(pv2["origin"], new, default_branch="main", generation=1,
                           keep_upstream=False, previous=old)
    refused = _clone_new(client, old)
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["error_code"] == "moved"
    assert "example-org/moved" in refused.json()["detail"]["error"]
    assert git_ops_db.list_ops_for_runner(ME, project_setup.SETUP_OP) == []

    # A pin that lands while the first clone waits: refused, never swapped in.
    other_old = _https(monkeypatch, _bare_remote(ws, "tool"), "tool")
    other_new = _https(monkeypatch, _bare_remote(ws, "tool-next"), "tool-next")
    queued = client.post("/api/v1/projects/clone", json={"id": "tool", "name": "Tool", "clone_url": other_old})
    assert queued.status_code == 202, queued.text
    projects_v2.pin_remote(auto_link_group_id(other_old), other_new, default_branch="main", generation=1,
                           keep_upstream=False, previous=other_old)
    _run_setups()
    status = client.get(f"/api/v1/projects/setup/{queued.json()['op_id']}").json()
    assert status["status"] == "error" and status["error_code"] == "moved", status
    assert database.get_project("tool") is None and not (ws / "tool").exists()
    assert not _listed(client, queued.json()["project_v2_id"])


def test_clone_new_takes_network_remotes_only(client, ws, test_db):
    inside = ws / "_remotes" / "demo.git"
    _bare_remote(ws)
    sources = [_outside_remote(ws, "other"), inside.as_uri(), str(inside)]
    try:  # a link inside the workspace to a repository outside it
        (ws / "linked").symlink_to(ws.parent / "remotes" / "other.git")
        sources.append(str(ws / "linked"))
    except OSError:
        pass  # no symlinks for this user (Windows without developer mode)
    for source in sources:
        resp = _clone_new(client, source)
        assert resp.status_code == 400, (source, resp.text)
        assert resp.json()["detail"] == "To add a folder on this worker, use Folder."
    assert git_ops_db.list_ops_for_runner(ME, project_setup.SETUP_OP) == []
    for remote in ("https://github.com/example-org/demo.git", "ssh://git@github.com/example-org/demo.git",
                   "git@github.com:example-org/demo.git"):
        assert project_workers._clone_new_spec(project_workers.CloneNewRequest(
            id="demo", name="Demo", clone_url=remote), project_setup.new_op_id())["clone_url"] == remote


def test_a_new_project_clone_never_reads_a_local_repository(client, ws, test_db, monkeypatch):
    # Production protocols: an https URL that a gitconfig insteadOf turns into a
    # local repository is refused at the transport, and nothing is registered.
    assert "file" not in project_setup.NEW_PROJECT_PROTOCOLS.split(":")
    rewritten = _https(monkeypatch, _bare_remote(ws, "secret"), "secret", allow_file=False)
    resp = _clone_new(client, rewritten, id="secret", name="Secret")
    assert resp.status_code == 202, resp.text
    _run_setups()
    status = client.get(f"/api/v1/projects/setup/{resp.json()['op_id']}").json()
    assert status["status"] == "error", status
    assert "use Folder" in status["error"]
    assert not (ws / "secret").exists()
    assert not _listed(client, resp.json()["project_v2_id"])

    # An scp-style source that names a folder here (git checks for one before
    # it reads host:path as SSH) never copies that folder either. Windows folder
    # names cannot contain ':', so this case cannot arise there.
    scp = "git@git.example.com:example-org/kit.git"
    if os.name != "nt":
        local = ws / "git@git.example.com:example-org" / "kit.git"
        local.parent.mkdir(parents=True)
        git(ws, "init", "-q", "--bare", "-b", "main", str(local))
        resp = _clone_new(client, scp, id="kit", name="Kit")
        assert resp.status_code == 202, resp.text
        _run_setups()
        status = client.get(f"/api/v1/projects/setup/{resp.json()['op_id']}").json()
        assert status["status"] == "error", status
        assert "use Folder" in status["error"]
        assert not (ws / "kit").exists()

    # Setting up an existing project still copies a local source as before.
    command = project_setup._clone_command("/srv/repo.git", "/tmp/x")
    assert "--no-local" not in command
    assert "--no-local" in project_setup._clone_command(scp, "/tmp/x", network_only=True)


def test_a_first_clone_ended_outside_the_executor_is_hidden_again(client, ws, test_db, monkeypatch):
    missing = _https(monkeypatch, _local_remote(ws / "_remotes" / "demo.git"))
    # The worker restarted mid-clone: the restart sweep settles the op.
    first = _clone_new(client, missing).json()
    assert git_ops_db.claim_op(first["op_id"], ME)
    monkeypatch.setattr(project_setup, "ZOMBIE_SECONDS", -1.0)
    assert project_setup.settle_zombies() == 1
    assert git_ops_db.get_op(first["op_id"])["status"] == "error"
    assert not _listed(client, first["project_v2_id"])

    # Cancelled before it ran (no runner pass claims it), then a retry that
    # fails: hidden both times.
    monkeypatch.setattr(git_ops_runner, "kick", lambda: None)
    second = _clone_new(client, missing).json()
    assert git_ops_db.get_op(second["op_id"])["status"] == "queued"
    assert client.post(f"/api/v1/projects/setup/{second['op_id']}/cancel").json() == {"status": "cancelled"}
    assert not _listed(client, second["project_v2_id"])
    third = _clone_new(client, missing).json()
    _run_setups()
    assert git_ops_db.get_op(third["op_id"])["status"] == "error"
    assert not _listed(client, third["project_v2_id"])


def test_an_earlier_failed_attempt_does_not_keep_a_first_clone_listed(client, ws, test_db, monkeypatch):
    # This worker's latest op for the identity is an earlier failed attempt
    # (not the one being settled): the identity is still hidden, because a
    # failed attempt never keeps a hidden identity listed.
    monkeypatch.setattr(git_ops_runner, "kick", lambda: None)
    missing = _https(monkeypatch, _local_remote(ws / "_remotes" / "demo.git"))
    first = _clone_new(client, missing).json()
    origin = auto_link_group_id(missing)
    earlier = git_ops_db.insert_op(ME, project_setup.SETUP_OP, project_v2_id=first["project_v2_id"],
                                   params={"origin": origin, "project_id": "demo"},
                                   op_id=project_setup.new_op_id())
    assert git_ops_db.claim_op(earlier["id"], ME)
    git_ops_db.fail_op(earlier["id"], "The repository wasn't found.", code="not_found")
    # The op being settled never ran (so the earlier one is the latest shown).
    test_db.execute("DELETE FROM git_ops WHERE id = ?", (first["op_id"],))
    test_db.commit()
    project_setup.hide_failed_first_clone({"id": first["op_id"], "params": {"origin": origin, "project_id": "demo"}})
    assert projects_v2.get_project_v2_by_origin(origin)["settings"].get("forgotten") is True
    assert not _listed(client, first["project_v2_id"])


def test_a_first_clone_that_could_not_be_hidden_can_still_be_retried(client, ws, test_db, monkeypatch):
    # An earlier attempt failed here and its identity stayed (still marked
    # provisional): that failure is no project, so a retry is not a duplicate.
    monkeypatch.setattr(git_ops_runner, "kick", lambda: None)
    missing = _https(monkeypatch, _local_remote(ws / "_remotes" / "demo.git"))
    first = _clone_new(client, missing).json()
    assert git_ops_db.claim_op(first["op_id"], ME)
    git_ops_db.fail_op(first["op_id"], "The repository wasn't found.", code="not_found")
    origin = auto_link_group_id(missing)
    assert projects_v2.get_project_v2_by_origin(origin)["settings"].get("forgotten") is not True
    retry = _clone_new(client, missing, name="Demo again")
    assert retry.status_code == 202, retry.text
    assert projects_v2.get_project_v2_by_origin(origin)["name"] == "Demo again"


def _token(runner_id: str, *, op_id: str | None = None) -> dict:
    """A first clone's provisional mark."""
    return {"runner_id": runner_id, "op_id": op_id or project_setup.new_op_id()}


def test_a_failed_first_clone_never_hides_an_identity_it_no_longer_owns(client, ws, test_db, monkeypatch):
    monkeypatch.setattr(git_ops_runner, "kick", lambda: None)
    missing = _https(monkeypatch, _local_remote(ws / "_remotes" / "demo.git"))
    origin = auto_link_group_id(missing)
    # A later attempt replaced this one's mark while it waited.
    first = _clone_new(client, missing).json()
    mine = projects_v2.provisional_token(projects_v2.get_project_v2_by_origin(origin))
    assert mine["runner_id"] == ME and mine["op_id"] == first["op_id"]
    theirs = _token(PEER)
    assert projects_v2.claim_provisional(origin, theirs, expect=mine)
    _run_setups()
    assert git_ops_db.get_op(first["op_id"])["status"] == "error"
    row = projects_v2.get_project_v2_by_origin(origin)
    assert row["settings"].get("forgotten") is not True
    assert projects_v2.provisional_token(row)["op_id"] == theirs["op_id"]

    # A worker registered a copy since (which clears the mark): not hidden either.
    assert projects_v2.claim_provisional(origin, mine, expect=theirs)
    projects_v2.mark_registered(origin)
    project_setup.hide_failed_first_clone({"id": first["op_id"], "runner_id": ME,
                                           "params": {"origin": origin, "project_id": "demo"}})
    assert projects_v2.get_project_v2_by_origin(origin)["settings"].get("forgotten") is not True


def test_a_dead_runners_first_clone_neither_blocks_nor_keeps_a_card(client, ws, test_db, monkeypatch):
    remote = _https(monkeypatch, _bare_remote(ws))
    origin = auto_link_group_id(remote)
    pv2 = projects_v2.upsert_project(origin, name="Theirs")
    # Another runner on this database is cloning it as a new project: refused.
    dead = git_ops_db.insert_op(PEER, project_setup.SETUP_OP, project_v2_id=pv2["id"],
                                params={"origin": origin, "project_id": "demo"}, op_id=project_setup.new_op_id())
    assert git_ops_db.claim_op(dead["id"], PEER)
    assert projects_v2.claim_provisional(origin, _token(PEER, op_id=dead["id"]), expect=None)
    live = _clone_new(client, remote, name="Demo mine")
    assert live.status_code == 409, live.text
    assert live.json()["detail"]["error_code"] == "being_set_up"
    assert live.json()["detail"]["error"] == "Studio is cloning this repository; wait for it or cancel it there."
    assert projects_v2.get_project_v2_by_origin(origin)["name"] == "Theirs"

    # It stopped mid-clone (its heartbeat went stale): neither blocks nor keeps a card.
    test_db.execute("UPDATE git_ops SET updated_at = '2026-01-01 00:00:00+00:00' WHERE id = ?", (dead["id"],))
    test_db.commit()
    assert not _listed(client, pv2["id"])  # a dead op never reads as setting up

    taken = _clone_new(client, remote, name="Demo mine")
    assert taken.status_code == 202, taken.text
    row = projects_v2.get_project_v2_by_origin(origin)
    assert row["name"] == "Demo mine" and projects_v2.provisional_token(row)["op_id"] == taken.json()["op_id"]
    _run_setups()
    assert client.get(f"/api/v1/projects/setup/{taken.json()['op_id']}").json()["status"] == "done"
    assert database.get_project("demo")["name"] == "Demo mine"
    assert _listed(client, pv2["id"])


def test_a_retry_after_a_restart_never_reuses_this_workers_dead_first_clone(client, ws, test_db, monkeypatch):
    # The worker came back after a long time offline with its own first clone
    # still marked running, and the owner retried before the restart sweep ran.
    monkeypatch.setattr(git_ops_runner, "kick", lambda: None)
    remote = _https(monkeypatch, _bare_remote(ws))
    origin = auto_link_group_id(remote)
    first = _clone_new(client, remote).json()
    assert git_ops_db.claim_op(first["op_id"], ME)
    test_db.execute("UPDATE git_ops SET updated_at = '2026-01-01 00:00:00+00:00' WHERE id = ?", (first["op_id"],))
    test_db.commit()

    retry = _clone_new(client, remote)
    assert retry.status_code == 202, retry.text
    assert retry.json()["op_id"] != first["op_id"]  # a fresh op, never the dead one
    assert projects_v2.provisional_token(projects_v2.get_project_v2_by_origin(origin))["op_id"] \
        == retry.json()["op_id"]

    # The sweep fails the dead op; the retry still runs and lists the project.
    monkeypatch.setattr(project_setup, "ZOMBIE_SECONDS", -1.0)
    assert project_setup.settle_zombies() == 1
    assert git_ops_db.get_op(first["op_id"])["status"] == "error"
    _run_setups()
    assert client.get(f"/api/v1/projects/setup/{retry.json()['op_id']}").json()["status"] == "done"
    assert _listed(client, first["project_v2_id"])


def test_a_workers_tab_setup_keeps_a_first_clone_from_being_hidden_or_duplicated(client, ws, test_db,
                                                                                 monkeypatch):
    # Shared database: this worker re-clones a remembered project, and the
    # owner also asks for it on Studio (offline) from the Workers tab.
    monkeypatch.setattr(git_ops_runner, "kick", lambda: None)
    remote = _https(monkeypatch, _bare_remote(ws), url=_HTTPS)
    origin = auto_link_group_id(remote)
    pv2 = projects_v2.upsert_project(origin, name="Demo")
    projects_v2.record_remote(origin, remote)
    projects_v2.set_forgotten(origin, True)  # its last copy was removed
    first = _clone_new(client, remote)
    assert first.status_code == 202, first.text
    test_db.execute("UPDATE installs SET last_seen = '2020-01-01T00:00:00+00:00' WHERE id = ?", (PEER,))
    test_db.commit()
    queued = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": PEER})
    assert queued.status_code == 202 and queued.json()["status"] == "queued_offline", queued.text

    # This worker's clone is cancelled: Studio's setup still wants the identity.
    assert client.post(f"/api/v1/projects/setup/{first.json()['op_id']}/cancel").json() == {"status": "cancelled"}
    assert projects_v2.get_project_v2_by_origin(origin)["settings"].get("forgotten") is not True

    # No spelling of it becomes a second project while Studio's setup waits.
    for url in (remote, "git@github.com:example-org/demo.git"):
        refused = _clone_new(client, url, id="demo-two", name="Two")
        assert refused.status_code == 409, refused.text
        detail = refused.json()["detail"]
        assert detail["error_code"] == "being_set_up"
        assert detail["error"] == "Studio is setting up this repository; wait for it or cancel it there."
    assert projects_v2.get_project_v2_by_origin(origin)["name"] == "Demo"
    # Every spelling is the one identity: no row under the SSH spelling's own id.
    assert auto_link_group_id("git@github.com:example-org/demo.git") == origin
    assert projects_v2.get_project_v2_by_origin(_legacy_id("git@github.com:example-org/demo.git")) is None


def test_another_spelling_of_a_first_clone_in_progress_is_refused(client, ws, test_db, monkeypatch):
    monkeypatch.setattr(git_ops_runner, "kick", lambda: None)
    remote = _https(monkeypatch, _bare_remote(ws), url=_HTTPS)
    first = _clone_new(client, remote)  # a brand-new identity: no remote known before
    assert first.status_code == 202, first.text
    ssh = "git@github.com:example-org/demo.git"
    refused = _clone_new(client, ssh, id="demo-ssh", name="Demo SSH")
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["error_code"] == "being_set_up"
    assert refused.json()["detail"]["worker"] == "This worker"
    assert auto_link_group_id(ssh) == auto_link_group_id(remote)  # one identity for both
    assert projects_v2.get_project_v2_by_origin(_legacy_id(ssh)) is None


def test_cancelling_another_runners_queued_first_clone_hides_it_again(client, ws, test_db):
    # Shared database: another runner's first clone, still waiting for it.
    remote = "https://github.com/example-org/withdrawn.git"
    origin = auto_link_group_id(remote)
    pv2 = projects_v2.upsert_project(origin, name="Withdrawn")
    op = git_ops_db.insert_op(PEER, project_setup.SETUP_OP, project_v2_id=pv2["id"],
                              params={"origin": origin, "project_id": "withdrawn"}, op_id=project_setup.new_op_id())
    assert projects_v2.claim_provisional(origin, _token(PEER, op_id=op["id"]), expect=None)
    assert client.post(f"/api/v1/projects/setup/{op['id']}/cancel").json() == {"status": "cancelled"}
    assert projects_v2.get_project_v2_by_origin(origin)["settings"].get("forgotten") is True


def test_in_a_network_a_clone_is_decided_from_this_workers_own_database(client, ws, test_db, network,
                                                                         monkeypatch):
    # Paired workers keep separate databases: only identities replicate. A
    # clone is checked against this worker's own projects and never asks a
    # peer, so a project only a paired worker holds is not refused here (a
    # known limit: duplicates between such workers aren't blocked).
    monkeypatch.setattr(git_ops_runner, "kick", lambda: None)

    async def peer(device_id, action, body):
        raise AssertionError(f"a clone asked {device_id}: {body}")

    network.state["handler"] = peer
    database.create_project(project_id="mine", name="Mine", description=None, path="mine")
    database.create_git_repository("repo-mine", "mine", remote_url="git@github.com:example-org/mine.git")
    refused = _clone_new(client, "https://github.com/example-org/mine.git", id="mine-two", name="Mine two")
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["error_code"] == "already_added"
    assert refused.json()["detail"]["project_id"] == "mine"

    # Studio registered this one (its identity and remote replicated here).
    remote = "https://github.com/example-org/theirs.git"
    origin = auto_link_group_id(remote)
    projects_v2.upsert_project(origin, name="Theirs")
    projects_v2.record_remote(origin, remote)
    admitted = _clone_new(client, remote, id="theirs", name="Theirs here")
    assert admitted.status_code == 202, admitted.text
    assert projects_v2.get_project_v2_by_origin(origin)["name"] == "Theirs"  # its name is kept
    # Studio's first clone mark (replicated) is replaced by a clone here, never waited on.
    other = "https://github.com/example-org/fresh.git"
    projects_v2.upsert_project(auto_link_group_id(other), name="Fresh")
    assert projects_v2.claim_provisional(auto_link_group_id(other), _token("peer-instance"), expect=None)
    fresh = _clone_new(client, other, id="fresh", name="Fresh here")
    assert fresh.status_code == 202, fresh.text
    row = projects_v2.get_project_v2_by_origin(auto_link_group_id(other))
    assert row["name"] == "Fresh" and projects_v2.provisional_token(row)["op_id"] == fresh.json()["op_id"]
    # This worker's own first clone, cancelled, still hides it again.
    assert client.post(f"/api/v1/projects/setup/{fresh.json()['op_id']}/cancel").json() == {"status": "cancelled"}
    assert projects_v2.get_project_v2_by_origin(auto_link_group_id(other))["settings"].get("forgotten") is True
    assert network.calls == []


def test_any_local_registration_makes_a_hidden_or_provisional_identity_listed(ws, test_db):
    from app.api.projects import create_project_record_sync
    from app.core.models import ProjectCreate

    remote = "https://github.com/example-org/folder.git"
    init_repo(ws / "folder", files={"README.md": "x\n"})
    git(ws / "folder", "remote", "add", "origin", remote)
    origin = auto_link_group_id(remote)
    projects_v2.upsert_project(origin, name="Folder")
    projects_v2.claim_provisional(origin, _token(ME), expect=None)
    projects_v2.set_forgotten(origin, True)
    create_project_record_sync(ProjectCreate(id="folder", name="Folder", path="folder"))  # the Folder flow
    settings_after = projects_v2.get_project_v2_by_origin(origin)["settings"]
    assert settings_after.get("forgotten") is not True
    assert projects_v2.PROVISIONAL_KEY not in settings_after


def test_a_clone_that_goes_silent_is_stopped_as_a_network_failure(ws, monkeypatch):
    import sys
    import time

    monkeypatch.setattr(project_setup, "CLONE_IDLE_SECONDS", 0.4)
    monkeypatch.setattr(project_setup, "_clone_command",
                        lambda url, temp, **_: [sys.executable, "-c", "import time; time.sleep(30)"])
    job = project_setup._Job(project_setup.new_op_id(), None, None)
    started = time.monotonic()
    with pytest.raises(project_setup.SetupError) as raised:
        project_setup._clone(job, "ssh://git@example.com/stalls.git", ws / "demo")
    assert raised.value.error_code == "network"
    assert time.monotonic() - started < 10
    assert list(ws.iterdir()) == []


def test_a_quiet_local_copy_is_not_stopped_but_every_clone_has_a_deadline(ws, monkeypatch):
    import sys

    monkeypatch.setattr(project_setup, "CLONE_IDLE_SECONDS", 0.3)
    # A local source that works quietly for longer than the idle limit: kept.
    monkeypatch.setattr(project_setup, "_clone_command",
                        lambda url, temp, **_: [sys.executable, "-c", "import time; time.sleep(1.2)"])
    project_setup._clone(project_setup._Job(project_setup.new_op_id(), None, None),
                         (ws.parent / "src.git").as_uri(), ws / "quiet")
    assert (ws / "quiet").is_dir()

    # A clone that keeps talking but never ends: stopped at the overall deadline.
    monkeypatch.setattr(project_setup, "CLONE_IDLE_SECONDS", 300.0)
    monkeypatch.setattr(project_setup, "CLONE_DEADLINE_SECONDS", 0.6)
    chatty = ("import sys, time\n"
              "for i in range(80):\n"
              "    sys.stderr.write('Receiving objects: 1%\\r'); sys.stderr.flush(); time.sleep(0.1)\n")
    monkeypatch.setattr(project_setup, "_clone_command", lambda url, temp, **_: [sys.executable, "-c", chatty])
    with pytest.raises(project_setup.SetupError) as raised:
        project_setup._clone(project_setup._Job(project_setup.new_op_id(), None, None),
                             "https://git.example.com/example-org/big.git", ws / "big")
    assert raised.value.error_code == "network" and "still running after" in str(raised.value)
    assert not (ws / "big").exists()


def test_clone_new_accepts_a_full_length_id_another_install_uses(client, ws, test_db, monkeypatch):
    long_id = "demo-" + "x" * 45
    _peer_project(test_db, long_id, "Peer demo")
    resp = _clone_new(client, _https(monkeypatch, _bare_remote(ws)), id=long_id)
    assert resp.status_code == 202, resp.text
    _run_setups()
    status = client.get(f"/api/v1/projects/setup/{resp.json()['op_id']}").json()
    assert status["status"] == "done", status
    created = status["project_id"]
    assert created == resp.json()["project_id"] and created.startswith(long_id + "-") and len(created) == 57
    assert database.get_project(created)["instance_id"] == ME


def test_clone_new_refuses_the_same_repository_by_another_spelling(client, ws, test_db):
    database.create_project(project_id="demo", name="Demo", description=None, path="demo")
    database.create_git_repository("repo-demo", "demo", remote_url="git@github.com:example-org/demo.git")
    here = client.post("/api/v1/projects/clone", json={
        "id": "demo-2", "name": "Demo 2", "clone_url": "https://github.com/Example-Org/demo"})
    assert here.status_code == 409, here.text
    assert here.json()["detail"]["error_code"] == "already_added"
    assert here.json()["detail"]["project_id"] == "demo"

    _held_by_peer(_peer_project(test_db, "tool", "Tool", remote="git@github.com:example-org/tool.git"))
    elsewhere = client.post("/api/v1/projects/clone", json={
        "id": "tool", "name": "Tool here", "clone_url": "https://github.com/example-org/tool.git"})
    assert elsewhere.status_code == 409, elsewhere.text
    assert elsewhere.json()["detail"]["error_code"] == "already_added"
    assert elsewhere.json()["detail"]["project_id"] is None
    assert "Tool on another worker" in elsewhere.json()["detail"]["error"]

    # Only git@host:owner/repo is joined with HTTPS: the scheme form of SSH is
    # compared as written (its own identity), like every other spelling.
    _held_by_peer(_peer_project(test_db, "kit", "Kit", remote="ssh://git@github.com/example-org/kit.git"))
    assert project_workers._same_repository_origins("https://github.com/example-org/kit") == set()
    assert git_ops_db.list_ops_for_runner(ME, project_setup.SETUP_OP) == []


def test_two_ssh_logins_on_one_host_are_two_projects_and_git_at_is_still_https(client, ws, test_db,
                                                                               monkeypatch):
    alice, bob = "alice@code.example.test:repos/app.git", "bob@code.example.test:repos/app.git"
    _held_by_peer(_peer_project(test_db, "app", "App", remote=alice))
    # The dialog compares the overview's key, which keeps the login and no credential.
    keys = {p["name"]: p.get("remote_key") for p in client.get("/api/v1/projects/overview").json()["projects"]}
    assert keys["App"] == "alice@code.example.test:repos/app"
    # Bob's home is another repository: it clones.
    resp = _clone_new(client, _https(monkeypatch, _bare_remote(ws), url=bob))
    assert resp.status_code == 202, resp.text
    # git@ and HTTPS are still one repository.
    _held_by_peer(_peer_project(test_db, "site", "Site", remote="git@github.com:example-org/site.git"))
    again = client.post("/api/v1/projects/clone", json={
        "id": "site", "name": "Site here", "clone_url": "https://github.com/example-org/site"})
    assert again.status_code == 409 and again.json()["detail"]["error_code"] == "already_added", again.text
    keys = {p["name"]: p.get("remote_key") for p in client.get("/api/v1/projects/overview").json()["projects"]}
    assert keys["Site"] == "https://github.com/example-org/site"


def test_a_remembered_identity_with_no_copy_does_not_block_a_new_clone(client, ws, test_db):
    # The project's last copy was removed: its identity (and remote) is remembered
    # but it has no Projects card, so cloning the repository again goes ahead.
    ssh = "git@github.com:example-org/old.git"
    origin = auto_link_group_id(ssh)
    projects_v2.upsert_project(origin, name="Old")
    projects_v2.record_remote(origin, ssh)
    resp = client.post("/api/v1/projects/clone", json={
        "id": "old", "name": "Old", "clone_url": "https://github.com/example-org/old.git"})
    assert resp.status_code == 202, resp.text


def test_a_retry_renames_a_first_clone_but_never_a_listed_project(client, ws, test_db, monkeypatch):
    local = _local_remote(ws / "_remotes" / "demo.git")  # not created yet
    remote = _https(monkeypatch, local)
    first = _clone_new(client, remote, name="Demo").json()
    _run_setups()
    assert _bare_remote(ws) == local
    retry = _clone_new(client, remote, name="Demo API").json()
    _run_setups()
    assert database.get_project("demo")["name"] == "Demo API"
    assert projects_v2.get_project_v2(first["project_v2_id"])["name"] == "Demo API"
    assert "provisional_clone" not in projects_v2.get_project_v2(retry["project_v2_id"])["settings"]

    # A project another worker holds is refused, never renamed, even when an
    # earlier failed first clone left its identity marked provisional.
    other = _https(monkeypatch, _bare_remote(ws, "other"), "other")
    listed = _held_by_peer(_peer_project(test_db, "other-there", "Other", origin=auto_link_group_id(other)))
    projects_v2.claim_provisional(listed["origin"], _token(ME), expect=None)
    refused = _clone_new(client, other, id="other", name="Mine")
    assert refused.status_code == 409 and refused.json()["detail"]["error_code"] == "already_added", refused.text
    assert projects_v2.get_project_v2(listed["id"])["name"] == "Other"


def test_clone_new_never_stores_credentials_from_the_pasted_url(client, ws, test_db):
    with auth_required_http_remote() as url:
        resp = client.post("/api/v1/projects/clone", json={
            "id": "private", "name": "Private", "clone_url": url.replace("http://", "http://user:secret@")})
        assert resp.status_code == 202, resp.text
        op = git_ops_db.get_op(resp.json()["op_id"])
        assert "secret" not in str(op["params"])
        _run_setups()
    status = client.get(f"/api/v1/projects/setup/{resp.json()['op_id']}").json()
    assert status["error_code"] == "github_auth" and "secret" not in (status["error"] or "")
    assert database.get_project("private") is None


# ---------------------------------------------------------------------------
# New adds of one repository get one project in any URL spelling (no peer
# call, no hold, no refusal); an existing checkout keeps the identity it has
# ---------------------------------------------------------------------------

_SSH = "git@github.com:example-org/demo.git"
_HTTPS = "https://github.com/example-org/demo.git"


def _legacy_id(url: str) -> str:
    """The identity a worker from before this change derived from ``url``."""
    from app.core.project_links import legacy_link_group_id

    return legacy_link_group_id(url)


def _legacy_project_here(ws: Path, remote: str = _SSH, project_id: str = "demo", *,
                         origin: str | None = None) -> tuple:
    """A project this worker registered before the upgrade, keyed by its old SSH id
    (or by ``origin``)."""
    folder = init_repo(ws / project_id, files={"README.md": "demo\n"})
    git(folder, "remote", "add", "origin", remote)
    origin = origin or _legacy_id(remote)
    database.create_project(project_id=project_id, name="Demo", description=None, path=project_id,
                            settings_dict={"keep": "me"}, link_group_id=origin)
    database.create_git_repository(f"repo-{project_id}", project_id, remote_url=remote)
    assert projects_v2.record_remote(origin, remote, "main")
    return database.get_project(project_id), projects_v2.get_project_v2_by_origin(origin)


def _replicated(remote: str, *, origin: str | None = None, name: str = "Demo", held: bool = True) -> dict:
    """A project Studio (its own database) added: only its identity and remote replicate here."""
    origin = origin or auto_link_group_id(remote)
    pv2 = projects_v2.upsert_project(origin, name=name)
    projects_v2.record_remote(origin, remote, "main")
    if held:
        checkouts_db.upsert_checkout(pv2["id"], PEER, f"/peer/code/{pv2['id']}")
    return projects_v2.get_project_v2(pv2["id"])


def _listed_ids(client) -> set:
    return {p["project_v2_id"] for p in client.get("/api/v1/projects/overview").json()["projects"]}


def test_paired_workers_adding_ssh_and_https_spellings_get_one_project(client, ws, test_db, network,
                                                                         monkeypatch):
    from app.core import project_remote
    from app.core.git_service import git_service

    ssh = _https(monkeypatch, _bare_remote(ws), url=_SSH)
    # ``_https`` reaches the local stand-in through an ``insteadOf`` rewrite, which
    # ``git remote get-url`` applies. Read origin as stored, as a worker without that
    # test-only rewrite sees it, so the checkout keeps the SSH spelling it was cloned with.
    monkeypatch.setattr(git_service, "get_remote_url", lambda wd: (git_service._run_git(
        wd, ["config", "--get", "remote.origin.url"], timeout=5).stdout.strip() or None))
    resp = _clone_new(client, ssh)
    assert resp.status_code == 202, resp.text
    assert network.calls == []  # the clone never asked the paired worker anything
    _run_setups()
    assert client.get(f"/api/v1/projects/setup/{resp.json()['op_id']}").json()["status"] == "done"

    # Meanwhile Studio, with its own database, added the HTTPS spelling.
    # Both derive one identity, so replication merges them into one row.
    theirs = _replicated(_HTTPS)
    assert theirs["id"] == resp.json()["project_v2_id"]
    assert database.get_project("demo")["link_group_id"] == theirs["origin"]
    assert [row["id"] for row in projects_v2.list_projects_v2()] == [theirs["id"]]
    assert project_remote.reconcile_local() == 0  # nothing to fold
    assert _listed_ids(client) == {theirs["id"]}


_MOVED_TO = "https://github.com/example-org/other.git"


def _remote_of(folder: Path) -> str:
    # The configured URL as written (``remote get-url`` applies the tests' insteadOf rewrites).
    return git(folder, "config", "--get", "remote.origin.url").strip()


def _refresh_git_record(project_id: str, folder: Path) -> None:
    """What opening the project does: re-read its remote into the Git record."""
    from app.api import git_helpers

    git_helpers._repo_record_cache.pop(project_id, None)
    git_helpers.ensure_git_repository_record(project_id, str(folder))


def test_an_ssh_checkout_stays_put_when_the_https_project_moved_to_another_repository(client, ws, test_db):
    from app.core import project_remote

    # This worker added the repository over SSH before the upgrade (the old SSH id).
    _here, legacy = _legacy_project_here(ws)
    # Studio added it over HTTPS, then changed that project's repository.
    theirs = _replicated(_HTTPS)
    projects_v2.pin_remote(theirs["origin"], _MOVED_TO, default_branch="main", generation=1,
                           keep_upstream=False, previous=_HTTPS)

    _refresh_git_record("demo", ws / "demo")
    assert database.get_project("demo")["link_group_id"] == legacy["origin"]
    project_remote.reconcile_local()
    assert _remote_of(ws / "demo") == _SSH  # never switched to the other repository
    assert database.get_project("demo")["link_group_id"] == legacy["origin"]
    # A new SSH add with no SSH project in use does not join the moved project either.
    projects_v2.set_forgotten(legacy["origin"], True)
    assert project_remote.identity_for_remote(_SSH) == (legacy["origin"], False)


def test_a_checkout_never_follows_a_stale_merge_of_the_other_spelling(client, ws, test_db):
    from app.core import project_remote

    # T used repository S. Changing T to R (HTTPS) merged R's HTTPS project into T.
    t = _replicated(_MOVED_TO, name="T")
    r = _replicated(_HTTPS, name="R")
    projects_v2.pin_remote(t["origin"], _HTTPS, default_branch="main", generation=1,
                           keep_upstream=False, previous=_MOVED_TO)
    projects_v2.mark_merged(r["origin"], t["origin"])
    assert project_remote.identity_for_remote(_SSH) == (t["origin"], True)  # T uses R: join it
    # Then T was changed back to S.
    projects_v2.pin_remote(t["origin"], _MOVED_TO, default_branch="main", generation=2,
                           keep_upstream=False, previous=_HTTPS)
    # An unrelated, unlocked checkout is pointed at R's git@ URL.
    tool = "https://git.example.com/example-org/tool.git"
    _legacy_project_here(ws, remote=tool, project_id="tool", origin=auto_link_group_id(tool))
    git(ws / "tool", "remote", "set-url", "origin", _SSH)
    _refresh_git_record("tool", ws / "tool")
    # It takes the git@ URL's own id (as before the spellings were joined), never T.
    assert database.get_project("tool")["link_group_id"] == _legacy_id(_SSH)
    project_remote.reconcile_local()
    assert _remote_of(ws / "tool") == _SSH  # never pointed at S
    assert database.get_project("tool")["link_group_id"] == _legacy_id(_SSH)


def test_changing_a_repository_never_merges_the_other_spellings_project(client, ws, test_db, monkeypatch):
    from app.core import project_remote

    monkeypatch.setattr(project_remote, "_probe", lambda url: "main")
    t = _replicated(_MOVED_TO, name="T")
    r = _replicated(_HTTPS, name="R")
    # T is changed from S to R's git@ URL, then back to S.
    project_remote.prepare_change(t["id"], _SSH, keep_upstream=False)
    project_remote.prepare_change(t["id"], _MOVED_TO, keep_upstream=False)
    assert project_remote.merged_into(projects_v2.get_project_v2(r["id"])) is None
    # A later HTTPS add of R stays on R, and so does a checkout pointed at it.
    assert project_remote.identity_for_remote(_HTTPS) == (r["origin"], False)
    tool = "https://git.example.com/example-org/tool.git"
    _legacy_project_here(ws, remote=tool, project_id="tool", origin=auto_link_group_id(tool))
    git(ws / "tool", "remote", "set-url", "origin", _HTTPS)
    _refresh_git_record("tool", ws / "tool")
    assert database.get_project("tool")["link_group_id"] == r["origin"]
    project_remote.reconcile_local()
    assert _remote_of(ws / "tool") == _HTTPS  # never pointed at S


def test_an_https_projects_setup_clones_its_own_url_when_an_ssh_project_is_read_first(ws, test_db):
    # Existing projects of one repository: legacy git@ (registered first, so
    # read first) and HTTPS, each with its own record here.
    _legacy_project_here(ws, remote=_SSH, project_id="old")
    _here, https = _legacy_project_here(ws, remote=_HTTPS, project_id="new",
                                        origin=auto_link_group_id(_HTTPS))
    info = project_setup._repo_info_by_origin()
    assert info[https["origin"]]["clone_url"] == _HTTPS
    assert info[_legacy_id(_SSH)]["clone_url"] == _SSH
    from app.core import checkout_manager

    assert checkout_manager._resolve_clone_url(https["origin"], https) == _HTTPS
    # With no remote stored on the row, the records alone still pick the HTTPS one.
    assert checkout_manager._resolve_clone_url(https["origin"]) == _HTTPS


def test_changing_a_repository_never_merges_a_project_a_git_at_add_created(client, ws, test_db, monkeypatch):
    from app.core import project_remote

    monkeypatch.setattr(project_remote, "_probe", lambda url: "main")
    # This worker added R over git@: the HTTPS id, storing the SSH URL.
    _here, mine = _legacy_project_here(ws, remote=_SSH, origin=auto_link_group_id(_SSH))
    t = _replicated(_MOVED_TO, name="T")
    # Elsewhere, T is changed from S to R's HTTPS URL, then back to S.
    plan = project_remote.prepare_change(t["id"], _HTTPS, keep_upstream=False)
    assert plan["merged_origin"] is None
    project_remote.prepare_change(t["id"], _MOVED_TO, keep_upstream=False)
    assert project_remote.merged_into(projects_v2.get_project_v2(mine["id"])) is None
    _refresh_git_record("demo", ws / "demo")
    assert database.get_project("demo")["link_group_id"] == mine["origin"]
    project_remote.reconcile_local()
    assert _remote_of(ws / "demo") == _SSH  # never pointed at S
    assert database.get_project("demo")["link_group_id"] == mine["origin"]


def _record_only(project_id: str, remote: str, origin: str) -> None:
    """A local project record for ``remote`` linked to ``origin``, storing nothing on the catalog row."""
    database.create_project(project_id=project_id, name="Demo", description=None, path=project_id,
                            link_group_id=origin)
    database.create_git_repository(f"repo-{project_id}", project_id, remote_url=remote)


def test_a_git_at_add_never_shadows_an_https_url_this_runner_can_clone(ws, test_db):
    from app.core import checkout_manager

    canonical = auto_link_group_id(_HTTPS)
    # A git@ add made the HTTPS id and stored the SSH URL on it.
    projects_v2.upsert_project(canonical, name="Demo")
    assert projects_v2.record_remote(canonical, _SSH, "main")
    row = projects_v2.get_project_v2_by_origin(canonical)
    # Only the SSH URL known: that one, as before.
    assert checkout_manager._resolve_clone_url(canonical, row) == _SSH
    assert project_setup._repo_info_by_origin()[canonical]["clone_url"] == _SSH
    # A git@ record linked to it (read first), then an exact HTTPS record.
    _record_only("viassh", _SSH, canonical)
    _record_only("viahttps", _HTTPS, canonical)
    assert checkout_manager._resolve_clone_url(canonical, row) == _HTTPS
    assert project_setup._repo_info_by_origin()[canonical]["clone_url"] == _HTTPS  # what setup sends
    # A legacy SSH project still gets its own SSH URL.
    legacy = _legacy_id(_SSH)
    projects_v2.upsert_project(legacy, name="Old")
    assert projects_v2.record_remote(legacy, _SSH, "main")
    assert checkout_manager._resolve_clone_url(legacy, projects_v2.get_project_v2_by_origin(legacy)) == _SSH
    assert project_setup._repo_info_by_origin()[legacy]["clone_url"] == _SSH


def test_the_overview_never_returns_a_password_git_reads_but_a_url_parser_does_not(client, ws, test_db):
    secret = "https://user:pa[ss-example@git.example.com/example-org/demo.git"
    _legacy_project_here(ws, remote=secret, project_id="demo", origin=auto_link_group_id(secret))
    resp = client.get("/api/v1/projects/overview")
    assert resp.status_code == 200, resp.text
    assert "pa[ss" not in resp.text and "ss-example" not in resp.text
    [row] = resp.json()["projects"]
    assert row["remote_key"] == "https://git.example.com/example-org/demo"


def test_a_respelled_checkout_never_joins_a_project_that_moved_to_another_repository(client, ws, test_db):
    from app.core import project_remote

    # Three older projects of one repository: explicit-port HTTPS (this worker's
    # copy), plain HTTPS, and git@ SSH (the old SSH id).
    port_https = "https://git.example.com:443/example-org/demo.git"
    _here, mine = _legacy_project_here(ws, remote=port_https)
    plain = _replicated(_HTTPS)
    legacy = _replicated(_SSH, origin=_legacy_id(_SSH))
    # The SSH project moved to another repository; the HTTPS one was pointed at the SSH URL.
    projects_v2.pin_remote(legacy["origin"], _MOVED_TO, default_branch="main", generation=1,
                           keep_upstream=False, previous=_SSH)
    projects_v2.pin_remote(plain["origin"], _SSH, default_branch="main", generation=1,
                           keep_upstream=False, previous=_HTTPS)
    # This copy's remote becomes that SSH URL.
    git(ws / "demo", "remote", "set-url", "origin", _SSH)
    _refresh_git_record("demo", ws / "demo")
    linked = database.get_project("demo")["link_group_id"]
    assert linked in (mine["origin"], plain["origin"]) and linked != legacy["origin"]
    project_remote.reconcile_local()
    assert _remote_of(ws / "demo") == _SSH  # never pointed at the other repository
    assert database.get_project("demo")["link_group_id"] != legacy["origin"]


def test_an_ssh_checkout_stays_put_when_an_older_ssh_project_arrives_late_and_moved(client, ws, test_db):
    from app.core import project_remote
    from app.core.project_links import LINK_LOCKED_KEY

    # Offline, this upgraded worker added the repository over SSH: the one identity.
    _here, mine = _legacy_project_here(ws, origin=auto_link_group_id(_SSH))
    # Studio's older SSH project for it (the old SSH id) syncs in later, moved elsewhere.
    late = _replicated(_SSH, origin=_legacy_id(_SSH))
    projects_v2.pin_remote(late["origin"], _MOVED_TO, default_branch="main", generation=1,
                           keep_upstream=False, previous=_SSH)

    _refresh_git_record("demo", ws / "demo")
    assert database.get_project("demo")["link_group_id"] == mine["origin"]
    project_remote.reconcile_local()
    assert _remote_of(ws / "demo") == _SSH  # never switched to the other repository
    assert database.get_project("demo")["link_group_id"] == mine["origin"]
    # An explicit merge of this identity (Change repository) is followed.
    projects_v2.mark_merged(mine["origin"], late["origin"])
    _refresh_git_record("demo", ws / "demo")
    project = database.get_project("demo")
    assert project["link_group_id"] == late["origin"]
    assert project["settings"].get(LINK_LOCKED_KEY) is True


def test_a_checkout_keeps_its_identity_when_its_remote_is_respelled(client, ws, test_db):
    from app.core import project_remote

    # Linked under the old SSH id while an HTTPS project of the repository exists.
    _here, legacy = _legacy_project_here(ws)
    _replicated(_HTTPS)
    # The folder's remote is rewritten to HTTPS: still this project's repository.
    git(ws / "demo", "remote", "set-url", "origin", _HTTPS)
    _refresh_git_record("demo", ws / "demo")
    assert database.get_project("demo")["link_group_id"] == legacy["origin"]
    project_remote.reconcile_local()
    assert _remote_of(ws / "demo") == _HTTPS


_SSH_UPPER_HOST = "git@GitHub.com:example-org/demo.git"  # one project with _SSH on main


def test_setup_adopts_a_copy_whose_ssh_host_is_spelled_in_another_case(client, ws, test_db, monkeypatch):
    pv2 = _peer_project(test_db, "demo", "Demo", remote=_SSH)
    git(ws, "clone", "-q", _bare_remote(ws), "demo")
    git(ws / "demo", "remote", "set-url", "origin", _SSH_UPPER_HOST)
    _https(monkeypatch, str(ws.parent / "no-such-remote.git"), url=_SSH)  # nothing is cloned
    resp = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": ME})
    assert resp.status_code == 202, resp.text
    _run_setups()
    op = git_ops_db.get_op(resp.json()["op_id"])
    assert op["status"] == "done" and op["result"]["adopted"] is True, op


def test_a_checkout_keeps_its_link_group_when_its_ssh_host_is_respelled(client, ws, test_db):
    from app.core import project_remote

    _here, pv2 = _legacy_project_here(ws, _SSH, origin=auto_link_group_id(_SSH))
    git(ws / "demo", "remote", "set-url", "origin", _SSH_UPPER_HOST)
    _refresh_git_record("demo", ws / "demo")
    assert database.get_project("demo")["link_group_id"] == pv2["origin"]
    project_remote.reconcile_local()
    assert database.get_project("demo")["link_group_id"] == pv2["origin"]
    assert _remote_of(ws / "demo") == _SSH_UPPER_HOST  # the owner's spelling is left alone


def test_an_existing_ssh_checkout_keeps_its_project_when_an_https_one_appears(client, ws, test_db):
    from app.core import project_remote

    _here, legacy = _legacy_project_here(ws)
    theirs = _replicated(_HTTPS)
    _refresh_git_record("demo", ws / "demo")
    project_remote.reconcile_local()
    assert database.get_project("demo")["link_group_id"] == legacy["origin"]
    assert project_remote.merged_into(projects_v2.get_project_v2(legacy["id"])) is None
    # Both stay listed: an existing duplicate is the user's to remove.
    assert _listed_ids(client) == {legacy["id"], theirs["id"]}


def test_a_fresh_ssh_add_gets_the_repositorys_one_identity(test_db):
    from app.core import project_remote

    canonical = auto_link_group_id(_HTTPS)
    assert canonical != _legacy_id(_SSH)
    assert project_remote.identity_for_remote(_SSH) == (canonical, False)
    # A forgotten old SSH project is not an identity in use.
    projects_v2.upsert_project(_legacy_id(_SSH), name="Demo")
    projects_v2.set_forgotten(_legacy_id(_SSH), True)
    assert project_remote.identity_for_remote(_SSH) == (canonical, False)


def test_pins_and_merges_still_win_over_the_spelling(test_db):
    from app.core import project_remote

    legacy, canonical = _legacy_id(_SSH), auto_link_group_id(_HTTPS)
    pointed = _replicated("https://git.example.com/example-org/earlier.git", name="Pointed", held=False)
    projects_v2.pin_remote(pointed["origin"], _HTTPS, default_branch="main", generation=1,
                           keep_upstream=False, previous=None)
    # Pointed at this repository in another spelling: a new SSH add joins it.
    assert project_remote.identity_for_remote(_SSH) == (pointed["origin"], True)
    # An SSH project already here keeps its checkouts.
    projects_v2.upsert_project(legacy, name="Demo")
    assert project_remote.identity_for_remote(_SSH) == (legacy, False)
    # A merge of that project wins, as before.
    projects_v2.mark_merged(legacy, pointed["origin"])
    assert project_remote.identity_for_remote(_SSH) == (pointed["origin"], True)
    # Pointed at this exact spelling: that project, as before.
    projects_v2.pin_remote(pointed["origin"], _SSH, default_branch="main", generation=2,
                           keep_upstream=False, previous=_HTTPS)
    assert project_remote.identity_for_remote(_SSH) == (pointed["origin"], True)
    assert project_remote.identity_for_remote(_HTTPS) == (pointed["origin"], True)
    assert canonical not in {row["origin"] for row in projects_v2.list_projects_v2()}


def test_an_old_spelling_still_names_its_own_project(ws, test_db):
    from app.core import checkout_manager, project_remote

    origin = _legacy_id(_SSH)
    assert origin != auto_link_group_id(_SSH)
    projects_v2.upsert_project(origin, name="Demo")
    assert projects_v2.record_remote(origin, _SSH, "main")
    row = projects_v2.get_project_v2_by_origin(origin)
    assert checkout_manager._resolve_clone_url(origin, row) == _SSH
    assert project_remote.remote_names_origin(_SSH, origin)
    assert project_remote.remote_names_origin(_HTTPS, origin)
    assert project_setup._repo_info_by_origin()[origin]["clone_url"] == _SSH
    # An SSH checkout of it keeps that identity.
    assert project_remote.identity_for_remote(_SSH) == (origin, False)


# ---------------------------------------------------------------------------
# A project's remote is a list of spellings to try: a runner may hold the
# credentials for only one of them (git@ vs https)
# ---------------------------------------------------------------------------

_FORK = "https://github.com/someone-else/demo-fork.git"
_REFUSED = {
    "https": "fatal: could not read Username for 'https://github.com': terminal prompts disabled",
    "ssh": "git@github.com: Permission denied (publickey).\nfatal: Could not read from remote repository.",
}


def _seed_clones(monkeypatch, refused: set) -> list:
    """Fake ``git clone`` for the self-seed: each URL in ``refused`` fails as a
    runner without that spelling's credentials does; any other one clones."""
    from app.core.git_service import git_service

    calls = []

    def fake(working_dir, clone_url, timeout=120):
        calls.append(clone_url)
        if clone_url in refused:
            return False, _REFUSED["https" if clone_url.startswith("https") else "ssh"]
        (Path(working_dir) / ".git").mkdir()
        return True, None

    monkeypatch.setattr(git_service, "clone_repo", fake)
    return calls


def _seed(pv2: dict):
    from app.core import checkout_manager

    row = projects_v2.get_project_v2(pv2["id"])
    return checkout_manager._seed_base_checkout(row, row["id"], ME)


def _both_spellings_recorded(test_db, stored: str) -> dict:
    """A shared database where two other workers hold R, one over each spelling,
    under the repository's one id, whose row stores ``stored``."""
    canonical = auto_link_group_id(_HTTPS)
    first, second = (_HTTPS, _SSH) if stored == _HTTPS else (_SSH, _HTTPS)
    _peer_project(test_db, "theirs-1", "Demo", remote=first, origin=canonical)
    _peer_project(test_db, "theirs-2", "Demo", remote=second, origin=canonical, instance="peer-install-2")
    assert projects_v2.record_remote(canonical, stored, "main")
    return projects_v2.get_project_v2_by_origin(canonical)


def test_an_ssh_only_runner_seeds_over_ssh_when_https_is_refused(ws, test_db, monkeypatch, caplog):
    pv2 = _both_spellings_recorded(test_db, stored=_HTTPS)
    calls = _seed_clones(monkeypatch, refused={_HTTPS})
    with caplog.at_level("INFO", logger="app.core.checkout_manager"):
        assert _seed(pv2) is not None
    assert calls == [_HTTPS, _SSH]
    assert any("cloned over SSH" in r.getMessage() for r in caplog.records)
    assert _HTTPS not in caplog.text and _SSH not in caplog.text  # which spelling, never the URL


def test_an_ssh_only_worker_sets_up_over_ssh_when_https_is_refused(client, ws, test_db, monkeypatch):
    pv2 = _both_spellings_recorded(test_db, stored=_HTTPS)
    _https(monkeypatch, str(ws.parent / "no-such-remote.git"), url=_HTTPS)  # no HTTPS credentials here
    _https(monkeypatch, _bare_remote(ws), url=_SSH)
    resp = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": ME})
    assert resp.status_code == 202, resp.text
    _run_setups()
    op = git_ops_db.get_op(resp.json()["op_id"])
    assert op["status"] == "done", op
    assert op["params"]["clone_url"] == _HTTPS and op["params"]["alternate_urls"] == [_SSH]
    assert _remote_of(ws / "demo") == _SSH
    assert database.get_project(op["result"]["project_id"])["link_group_id"] == pv2["origin"]


def test_an_https_only_runner_seeds_over_https_when_the_row_stores_ssh(ws, test_db, monkeypatch):
    pv2 = _both_spellings_recorded(test_db, stored=_SSH)  # a git@ add made the row
    info = project_setup._repo_info_by_origin()[pv2["origin"]]
    # The id's own spelling (HTTPS) first, though the row stores SSH.
    assert (info["clone_url"], info["alternate_urls"]) == (_HTTPS, [_SSH])  # what setup sends
    calls = _seed_clones(monkeypatch, refused={_SSH})
    assert _seed(pv2) is not None
    assert calls == [_HTTPS]


def test_a_pinned_project_clones_only_its_pin(client, ws, test_db, monkeypatch):
    from app.core import checkout_manager

    pv2 = _both_spellings_recorded(test_db, stored=_HTTPS)
    projects_v2.pin_remote(pv2["origin"], _MOVED_TO, default_branch="main", generation=1,
                           keep_upstream=False, previous=_HTTPS)
    row = projects_v2.get_project_v2(pv2["id"])
    assert checkout_manager._clone_candidates(row["origin"], row) == [_MOVED_TO]
    assert project_setup._repo_info_by_origin()[row["origin"]]["alternate_urls"] == []
    calls = _seed_clones(monkeypatch, refused={_MOVED_TO})
    assert _seed(row) is None
    assert calls == [_MOVED_TO]  # never another spelling of the old repository
    # A setup request still carrying another spelling never clones it either.
    _https(monkeypatch, str(ws.parent / "no-such-remote.git"), url=_MOVED_TO)
    _https(monkeypatch, _bare_remote(ws), url=_HTTPS)
    project_setup.start_local({"project_v2_id": row["id"], "origin": row["origin"], "name": "Demo",
                               "kind": "git", "clone_url": _MOVED_TO, "alternate_urls": [_HTTPS],
                               "folder": "demo"}, op_id="psetup-" + "1" * 32, requested_by=None)
    _run_setups()
    assert git_ops_db.get_op("psetup-" + "1" * 32)["status"] == "error"
    assert not (ws / "demo" / ".git").exists()


def test_a_fork_linked_into_a_git_group_is_never_a_clone_candidate(ws, test_db):
    from app.core import checkout_manager

    canonical = auto_link_group_id(_HTTPS)
    # A fork manually linked into R's group, read first; then R added over git@.
    _record_only("fork", _FORK, canonical)
    _legacy_project_here(ws, remote=_SSH, origin=canonical)
    row = projects_v2.get_project_v2_by_origin(canonical)
    assert checkout_manager._resolve_clone_url(canonical, row) == _SSH
    assert project_setup._repo_info_by_origin()[canonical]["clone_url"] == _SSH
    # Never the fork: only R over the other transport.
    assert checkout_manager._clone_candidates(canonical, row) == [_SSH, _HTTPS]
    assert project_setup._repo_info_by_origin()[canonical]["alternate_urls"] == [_HTTPS]


def test_the_setup_destination_tries_other_spellings_and_drops_another_repository(ws, test_db, monkeypatch,
                                                                                    caplog):
    canonical = auto_link_group_id(_HTTPS)
    pv2 = projects_v2.upsert_project(canonical, name="Demo")
    _https(monkeypatch, str(ws.parent / "no-such-remote.git"), url=_SSH)  # no SSH key here
    _https(monkeypatch, _bare_remote(ws), url=_HTTPS)
    project_setup.start_local({"project_v2_id": pv2["id"], "origin": canonical, "name": "Demo",
                               "kind": "git", "clone_url": _SSH, "alternate_urls": [_FORK, _HTTPS],
                               "folder": "demo"}, op_id="psetup-" + "2" * 32, requested_by=PEER)
    op = git_ops_db.get_op("psetup-" + "2" * 32)
    assert op["params"]["alternate_urls"] == [_HTTPS]  # the fork is another repository: dropped
    with caplog.at_level("INFO", logger="app.core.project_setup"):
        _run_setups()
    op = git_ops_db.get_op("psetup-" + "2" * 32)
    assert op["status"] == "done", op
    assert _remote_of(ws / "demo") == _HTTPS
    assert "cloned over HTTPS" in caplog.text
    assert _HTTPS not in caplog.text and _SSH not in caplog.text  # which spelling, never the URL


def test_changing_a_repository_never_merges_on_another_projects_record(client, ws, test_db, monkeypatch):
    from app.core import project_remote

    monkeypatch.setattr(project_remote, "_probe", lambda url: "main")
    # This worker added R over git@: the HTTPS id, storing the SSH URL.
    _here, mine = _legacy_project_here(ws, remote=_SSH, origin=auto_link_group_id(_SSH))
    # Another worker's HTTPS checkout of R is linked to a different project.
    _record_only("elsewhere", _HTTPS, "manual:another-project")
    t = _replicated(_MOVED_TO, name="T")
    plan = project_remote.prepare_change(t["id"], _HTTPS, keep_upstream=False)
    assert plan["merged_origin"] is None
    project_remote.prepare_change(t["id"], _MOVED_TO, keep_upstream=False)
    assert project_remote.merged_into(projects_v2.get_project_v2(mine["id"])) is None
    _refresh_git_record("demo", ws / "demo")
    project_remote.reconcile_local()
    assert _remote_of(ws / "demo") == _SSH  # never pointed at S
    assert database.get_project("demo")["link_group_id"] == mine["origin"]


# ---------------------------------------------------------------------------
# One list for every worker: the id's own spelling, the other one, then each
# one's derived other spelling; alternates never carry a credential, and
# local:/manual: projects keep their single URL
# ---------------------------------------------------------------------------

_SSH_REFUSED_PORT = ("ssh: connect to host git.example.com port 22: Connection refused\n"
                     "fatal: Could not read from remote repository.")
_LFS_MISSING = ("git-lfs filter-process: git-lfs: not found\nfatal: the remote end hung up unexpectedly\n"
                "warning: Clone succeeded, but checkout failed.")


def _git_fails_for(monkeypatch, url: str, stderr: str) -> None:
    """Workers setup's ``git clone`` of ``url`` fails with ``stderr``, as git
    prints it; every other URL clones for real."""
    real = project_setup._clone_command

    def fake(clone_url, temp, *, network_only=False):
        if clone_url == url:
            return [sys.executable, "-c", "import sys; sys.stderr.write(sys.argv[1]); sys.exit(128)", stderr]
        return real(clone_url, temp, network_only=network_only)

    monkeypatch.setattr(project_setup, "_clone_command", fake)


def _setup_leftovers(ws: Path) -> list:
    return [p.name for p in ws.iterdir() if ".setup-" in p.name]


def test_setup_sends_the_projects_own_spelling_first_whoever_asks(client, ws, test_db):
    canonical = auto_link_group_id(_HTTPS)
    # The requesting worker (this one) holds the SSH copy; another holds HTTPS.
    _legacy_project_here(ws, remote=_SSH, project_id="mine", origin=canonical)
    _peer_project(test_db, "theirs", "Demo", remote=_HTTPS, origin=canonical, instance="peer-install-2")
    pv2 = projects_v2.get_project_v2_by_origin(canonical)
    resp = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": PEER})
    assert resp.status_code == 202, resp.text
    params = git_ops_db.get_op(resp.json()["op_id"])["params"]  # shared database: queued for Studio
    assert (params["clone_url"], params["alternate_urls"]) == (_HTTPS, [_SSH])
    from app.core import checkout_manager

    assert checkout_manager._clone_candidates(canonical, pv2) == [_HTTPS, _SSH]  # the seed's list too


def test_a_manual_project_queues_one_url_and_no_password(client, ws, test_db):
    with_password = "https://user:pa'ss@git.example.com/example-org/demo-mirror.git"
    group = "manual:demo-group"
    _peer_project(test_db, "first", "Demo", remote=_HTTPS, origin=group, instance="peer-install-2")
    pv2 = _peer_project(test_db, "second", "Demo", remote=with_password, origin=group, instance="peer-install-3")
    info = project_setup._repo_info_by_origin()[group]
    assert (info["clone_url"], info["alternate_urls"]) == (_HTTPS, [])
    resp = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": PEER})
    assert resp.status_code == 202, resp.text
    params = git_ops_db.get_op(resp.json()["op_id"])["params"]
    assert (params["clone_url"], params["alternate_urls"]) == (_HTTPS, [])
    assert "pa'ss" not in json.dumps(params)


def test_a_git_alternate_never_carries_a_password(ws, test_db):
    # Alternates are stripped by the remote_key rule (the scrub regex keeps ``pa'ss``).
    keyed_by = "https://user:pa'ss@github.com/example-org/demo"
    origin = _legacy_id(keyed_by)
    _record_only("first", keyed_by, origin)
    _record_only("second", "https://user:pa'ss@github.com/example-org/demo.git", origin)
    alternates = project_setup._repo_info_by_origin()[origin]["alternate_urls"]
    assert alternates == ["git@github.com:example-org/demo"]  # the first over SSH, no password
    # And the destination queues a received one without its password.
    canonical = auto_link_group_id(_HTTPS)
    pv2 = projects_v2.upsert_project(canonical, name="Demo")
    project_setup.start_local({"project_v2_id": pv2["id"], "origin": canonical, "name": "Demo", "kind": "git",
                               "clone_url": _SSH, "folder": "demo",
                               "alternate_urls": ["https://user:pa'ss@github.com/example-org/demo.git"]},
                              op_id="psetup-" + "3" * 32, requested_by=PEER)
    params = git_ops_db.get_op("psetup-" + "3" * 32)["params"]
    assert params["alternate_urls"] == [_HTTPS]
    assert "pa'ss" not in json.dumps(params)


def test_a_manual_project_whose_record_moved_clones_the_record(client, ws, test_db, monkeypatch):
    old, moved = _HTTPS, _MOVED_TO
    group = "manual:demo-group"
    pv2 = _peer_project(test_db, "theirs", "Demo", remote=moved, origin=group, instance="peer-install-2")
    projects_v2.record_remote(group, old, "main")  # stored before the checkout moved
    assert projects_v2.stored_remote(projects_v2.get_project_v2_by_origin(group))[0] == old
    info = project_setup._repo_info_by_origin()[group]
    assert (info["clone_url"], info["alternate_urls"]) == (moved, [])
    _https(monkeypatch, _bare_remote(ws, name="old"), url=old)  # both answer: only the order decides
    _https(monkeypatch, _bare_remote(ws, name="other"), url=moved)
    resp = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": ME})
    assert resp.status_code == 202, resp.text
    _run_setups()
    op = git_ops_db.get_op(resp.json()["op_id"])
    assert op["status"] == "done", op
    assert _remote_of(ws / op["params"]["folder"]) == moved


_FORGE_SSH = "git@github.com:example-org/demo.git"  # a public forge: one repository either way
_FORGE_HTTPS = "https://github.com/example-org/demo.git"
_GITLAB_REFUSED = ("remote: ERROR: The project you were looking for could not be found or you don't have "
                   "permission to view it.\nfatal: Could not read from remote repository.\n\nPlease make sure "
                   "you have the correct access rights\nand the repository exists.")


@pytest.mark.parametrize("known, other, refusal", [
    (_FORGE_SSH, _FORGE_HTTPS, _REFUSED["ssh"]), (_FORGE_SSH, _FORGE_HTTPS, _SSH_REFUSED_PORT),
    (_FORGE_SSH, _FORGE_HTTPS, _GITLAB_REFUSED), (_FORGE_HTTPS, _FORGE_SSH, _REFUSED["https"]),
], ids=["sign-in", "port", "no-access", "https-first"])
def test_a_worker_that_knows_one_transport_tries_the_other_too(client, ws, test_db, monkeypatch, known, other,
                                                                refusal):
    pv2 = _replicated(known)  # the catalog row stores only one spelling; no record here
    info = project_setup._repo_info_by_origin()[pv2["origin"]]
    assert (info["clone_url"], info["alternate_urls"]) == (known, [other])
    _git_fails_for(monkeypatch, known, refusal)
    _https(monkeypatch, _bare_remote(ws), url=other)
    resp = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": ME})
    assert resp.status_code == 202, resp.text
    _run_setups()
    op = git_ops_db.get_op(resp.json()["op_id"])
    assert op["status"] == "done", op
    assert _remote_of(ws / "demo") == other
    assert _setup_leftovers(ws) == []  # the refused try left nothing behind
    # The self-seed gets the same list.
    calls = _seed_clones(monkeypatch, refused={known})
    assert _seed(pv2) is not None
    assert calls == [known, other]


@pytest.mark.parametrize("known", ["https://forge.example/code/team/demo.git",
                                   "git@forge.example:team/demo.git",
                                   "https://github.com/example-org/%64emo.git"])
def test_another_spelling_is_never_guessed_off_a_public_forge(ws, test_db, monkeypatch, known):
    # A self-hosted forge may serve HTTPS under /code/ and SSH without it, and
    # HTTP decodes %64 where scp doesn't: only the known URL is ever cloned.
    from app.core import checkout_manager

    pv2 = _replicated(known)
    assert checkout_manager._clone_candidates(pv2["origin"], pv2) == [known]
    assert project_setup._repo_info_by_origin()[pv2["origin"]]["alternate_urls"] == []
    calls = _seed_clones(monkeypatch, refused={known})
    assert _seed(pv2) is None
    assert calls == [known]


def test_setup_clones_only_the_record_a_moved_checkout_confirmed(client, ws, test_db, monkeypatch):
    # The checkout moved from team/Demo.git to team/demo.git on a case-sensitive
    # server (one id, as on main): the catalog still stores the old URL and
    # branch, the record the new ones. Setup clones what main cloned, with its
    # branch, and never falls back to the old one: it may be another
    # repository, so a refused demo.git ends the setup, as on main.
    old, moved = "https://git.example.com/team/Demo.git", "https://git.example.com/team/demo.git"
    canonical = auto_link_group_id(moved)
    assert auto_link_group_id(old) == canonical
    _peer_project(test_db, "theirs", "Demo", origin=canonical, instance="peer-install-2")
    database.create_git_repository("repo-theirs", "theirs", remote_url=moved, default_branch="develop")
    projects_v2.record_remote(canonical, old, "main")
    pv2 = _held_by_peer(projects_v2.get_project_v2_by_origin(canonical))
    info = project_setup._repo_info_by_origin()[canonical]
    assert (info["clone_url"], info["default_branch"], info["alternate_urls"]) == (moved, "develop", [])
    listed = {p["project_v2_id"]: p for p in client.get("/api/v1/projects/overview").json()["projects"]}
    assert listed[pv2["id"]]["default_branch"] == "develop"  # the card shows the confirmed branch
    _https(monkeypatch, _bare_remote(ws, name="old"), url=old)  # this worker can read Demo.git...
    _https(monkeypatch, str(ws.parent / "no-such-remote.git"), url=moved)  # ...and demo.git isn't there
    resp = client.post("/api/v1/projects/setup", json={"project_v2_id": pv2["id"], "install_id": ME})
    assert resp.status_code == 202, resp.text
    _run_setups()
    op = git_ops_db.get_op(resp.json()["op_id"])
    assert op["status"] == "error", op
    assert not (ws / op["params"]["folder"] / ".git").exists() and _setup_leftovers(ws) == []
    # The self-seed keeps its own first choice from before (the stored remote), alone.
    from app.core import checkout_manager

    assert checkout_manager._clone_candidates(canonical, pv2) == [old]


def test_a_self_hosted_servers_other_transport_is_never_tried(client, ws, test_db, monkeypatch):
    # A GitLab under /code: https://forge.example/code/team/demo is team/demo,
    # git@forge.example:code/team/demo is code/team/demo, another repository.
    https, ssh = "https://forge.example/code/team/demo.git", "git@forge.example:code/team/demo.git"
    assert auto_link_group_id(https) != auto_link_group_id(ssh)  # two projects, as on main
    pv2 = _replicated(https)
    _record_only("other", ssh, pv2["origin"])  # even linked into its group by hand
    # Sender: no alternate.
    info = project_setup._repo_info_by_origin()[pv2["origin"]]
    assert (info["clone_url"], info["alternate_urls"]) == (https, [])
    # Self-seed: the same list.
    calls = _seed_clones(monkeypatch, refused={https})
    assert _seed(pv2) is None
    assert calls == [https]
    # Receiver: drops it when an older or other sender sends it anyway.
    _https(monkeypatch, str(ws.parent / "no-such-remote.git"), url=https)
    _https(monkeypatch, _bare_remote(ws), url=ssh)
    project_setup.start_local({"project_v2_id": pv2["id"], "origin": pv2["origin"], "name": "Demo",
                               "kind": "git", "clone_url": https, "folder": "demo", "alternate_urls": [ssh]},
                              op_id="psetup-" + "6" * 32, requested_by=PEER)
    assert git_ops_db.get_op("psetup-" + "6" * 32)["params"]["alternate_urls"] == []
    _run_setups()
    assert git_ops_db.get_op("psetup-" + "6" * 32)["status"] == "error"
    assert not (ws / "demo" / ".git").exists()


def test_the_setup_destination_drops_an_alternate_that_only_shares_the_id(ws, test_db, monkeypatch):
    primary = "https://github.com/team/demo.git"
    canonical = auto_link_group_id(primary)
    pv2 = projects_v2.upsert_project(canonical, name="Demo")
    _https(monkeypatch, str(ws.parent / "no-such-remote.git"), url=primary)
    _https(monkeypatch, _bare_remote(ws, name="old"), url="https://github.com/team/Demo.git")
    project_setup.start_local({"project_v2_id": pv2["id"], "origin": canonical, "name": "Demo", "kind": "git",
                               "clone_url": primary, "folder": "demo",
                               "alternate_urls": ["https://github.com/team/Demo.git",
                                                  "git@github.com:team/Demo.git",
                                                  "git@github.com:team/demo.git"]},
                              op_id="psetup-" + "5" * 32, requested_by=PEER)
    # Only the primary over the other transport, path exactly the same.
    assert git_ops_db.get_op("psetup-" + "5" * 32)["params"]["alternate_urls"] == [
        "git@github.com:team/demo.git"]
    _https(monkeypatch, str(ws.parent / "no-such-remote.git"), url="git@github.com:team/demo.git")
    _run_setups()
    assert git_ops_db.get_op("psetup-" + "5" * 32)["status"] == "error"  # never Demo.git
    assert not (ws / "demo" / ".git").exists()


def test_a_failure_on_this_worker_never_tries_another_spelling(ws, test_db, monkeypatch):
    canonical = auto_link_group_id(_HTTPS)
    pv2 = projects_v2.upsert_project(canonical, name="Demo")
    _git_fails_for(monkeypatch, _SSH, _LFS_MISSING)
    _https(monkeypatch, _bare_remote(ws), url=_HTTPS)
    project_setup.start_local({"project_v2_id": pv2["id"], "origin": canonical, "name": "Demo", "kind": "git",
                               "clone_url": _SSH, "alternate_urls": [_HTTPS], "folder": "demo"},
                              op_id="psetup-" + "4" * 32, requested_by=PEER)
    _run_setups()
    assert git_ops_db.get_op("psetup-" + "4" * 32)["status"] == "error"
    assert not (ws / "demo" / ".git").exists() and _setup_leftovers(ws) == []
    # The self-seed doesn't either.
    from app.core.git_service import git_service

    calls = []

    def lfs_missing(working_dir, clone_url, timeout=120):
        calls.append(clone_url)
        return False, _LFS_MISSING

    monkeypatch.setattr(git_service, "clone_repo", lfs_missing)
    projects_v2.record_remote(canonical, _HTTPS, "main")
    assert _seed(pv2) is None
    assert calls == [_HTTPS]


# How git ends any failure to read an SSH remote.
_SSH_NOTICE = "{}\n\nPlease make sure you have the correct access rights\nand the repository exists."


@pytest.mark.parametrize("stderr, retries", [
    (_REFUSED["https"], True), (_REFUSED["ssh"], True), (_SSH_REFUSED_PORT, True),
    ("remote: Repository not found.\nfatal: repository 'https://git.example.com/o/r/' not found", True),
    ("fatal: unable to access 'https://git.example.com/o/r/': The requested URL returned error: 404", True),
    ("fatal: unable to access 'https://git.example.com/o/r/': Could not resolve host: git.example.com", True),
    ("fatal: unable to access 'https://git.example.com/o/r/': Failed to connect to git.example.com port 443", True),
    # A remote refusing what this key or account may see (GitLab, then GitHub over SSH).
    (_SSH_NOTICE.format("remote: ERROR: The project you were looking for could not be found or you don't have "
                        "permission to view it.\nfatal: Could not read from remote repository."), True),
    (_SSH_NOTICE.format("ERROR: Repository not found.\nfatal: Could not read from remote repository."), True),
    # Git's footer alone proves nothing: no remote may have answered at all.
    (_SSH_NOTICE.format("fatal: Could not read from remote repository."), False),
    (_SSH_NOTICE.format("ssh: not found\nfatal: Could not read from remote repository."), False),
    (_SSH_NOTICE.format("error: cannot run ssh: No such file or directory\n"
                        "fatal: unable to fork"), False),
    ("git@git.example.com: Permission denied (publickey).", True),
    # A TLS handshake the remote ended.
    ("fatal: unable to access 'https://git.example.com/o/r/': gnutls_handshake() failed: an unexpected TLS "
     "packet was received.", True),
    ("fatal: unable to access 'https://git.example.com/o/r/': OpenSSL SSL_connect: SSL_ERROR_SYSCALL in "
     "connection to git.example.com:443", True),
    ("fatal: unable to access 'https://git.example.com/o/r/': TLS connection was non-properly terminated.", True),
    ("fatal: unable to access 'https://git.example.com/o/r/': Recv failure: Connection reset by peer", True),
    # A timeout never moves on, though git adds its access-rights notice to it.
    (_SSH_NOTICE.format("ssh: connect to host git.example.com port 22: Connection timed out\n"
                        "fatal: Could not read from remote repository."), False),
    ("fatal: unable to access 'https://git.example.com/o/r/': Failed to connect to git.example.com port 443 "
     "after 130000 ms: Timeout was reached", False),
    ("fatal: unable to access 'https://git.example.com/o/r/': Operation timed out after 300000 milliseconds", False),
    (_LFS_MISSING, False),
    ("error: RPC failed; curl 28 Operation timed out\nfatal: early EOF", False),
    ("fatal: could not create work tree dir 'demo': No space left on device", False),
    ("Clone timed out after 120s", False),
])
def test_only_a_refusal_another_spelling_can_answer_tries_the_next_url(stderr, retries):
    assert project_setup.clone_failure_retries(stderr) is retries

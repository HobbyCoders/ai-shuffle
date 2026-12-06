"""Another worker's sign-ins: the closed peer contract, routing and reply filtering."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core import claude_cli_install, claude_cli_login, claude_cli_status, worker_settings, worker_sign_ins as wsi
from app.network import control, engine, membership


class FakeTerminal:
    def __init__(self):
        self.calls = []

    def _state(self, **extra):
        return {"supported": True, "active": True, "running": True, "exit_code": None,
                "succeeded": None, "output": "Paste code here if prompted >", "offset": 29,
                "reset": False, "url": "https://claude.ai/oauth/authorize?x=1", "error": None, **extra}

    def start(self):
        self.calls.append(("start",))
        return self._state()

    def read(self, offset=0, *, untagged=False):
        self.calls.append(("read", offset) + (("untagged",) if untagged else ()))
        return self._state()

    def send(self, text, offset=0, *, untagged=False):
        self.calls.append(("send", text, offset) + (("untagged",) if untagged else ()))
        return self._state()

    def cancel(self):
        self.calls.append(("cancel",))
        return self._state(running=False, active=False)


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    worker_settings._readings.clear()
    member = SimpleNamespace(kind=membership.KIND_WORKER, status=membership.STATUS_ACTIVE)
    monkeypatch.setattr(engine, "context", lambda: SimpleNamespace(device_id="receiver", member=lambda _: member))
    from app.core import claude_cli_login
    terminal = FakeTerminal()
    monkeypatch.setattr(claude_cli_login, "login_terminal", terminal)
    yield terminal
    worker_settings._readings.clear()


def rows(*extra):
    return [{"device_id": "me", "device_name": "Me", "is_self": True, "online": True, "capabilities": {}},
            {"device_id": "peer", "device_name": "Peer", "is_self": False, "online": True, "capabilities": {}},
            {"device_id": "away", "device_name": "Away", "is_self": False, "online": False, "capabilities": {}},
            *extra]


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    None,
    {"operation": "shell", "command": "whoami"},
    {"operation": "status", "url": "https://example.com"},
    {"operation": "claude-login", "step": "exec"},
    {"operation": "claude-login", "step": "start", "argv": ["sh"]},
    {"operation": "claude-login", "step": "send", "text": "x" * 5000},
    {"operation": "claude-login", "step": "read", "offset": -1},
    {"operation": "agy-login", "step": "start"},
    {"operation": "agy-login", "step": "complete", "provider_id": "p", "login_id": "../x", "code": "c"},
    {"operation": "agy-check", "provider_id": ""},
])
async def test_receiver_refuses_unknown_operations_and_arguments(body, isolated):
    with pytest.raises(ValueError):
        await control.handle("worker-sign-ins", body, from_device="sender")
    assert isolated.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,status,sender", [
    (membership.KIND_CONSUMER, membership.STATUS_ACTIVE, "sender"),
    (membership.KIND_WORKER, "revoked", "sender"),
    (membership.KIND_WORKER, membership.STATUS_ACTIVE, "receiver"),
])
async def test_receiver_refuses_anyone_but_another_active_worker(kind, status, sender, monkeypatch, isolated):
    ctx = SimpleNamespace(device_id="receiver", member=lambda _: SimpleNamespace(kind=kind, status=status))
    monkeypatch.setattr(engine, "context", lambda: ctx)
    with pytest.raises(PermissionError):
        await wsi.peer_action({"operation": "claude-login", "step": "start"}, sender)
    assert isolated.calls == []


@pytest.mark.asyncio
async def test_a_rejected_request_never_echoes_the_pasted_code():
    with pytest.raises(ValueError) as raised:
        await wsi.peer_action({"operation": "claude-login", "step": "send", "text": "secret-code",
                               "extra": 1}, "sender")
    assert "secret-code" not in str(raised.value)


@pytest.mark.asyncio
async def test_peer_drives_only_the_login_terminal(isolated):
    started = await wsi.peer_action({"operation": "claude-login", "step": "start"}, "sender")
    assert started["outcome"] == "ok" and started["terminal"]["url"].startswith("https://claude.ai/")
    await wsi.peer_action({"operation": "claude-login", "step": "send", "text": "code#state", "offset": 29}, "sender")
    await wsi.peer_action({"operation": "claude-login", "step": "read", "offset": 29}, "sender")
    stopped = await wsi.peer_action({"operation": "claude-login", "step": "cancel"}, "sender")
    assert stopped["terminal"]["running"] is False
    # Reads and writes refuse an Add Another Subscription run (untagged only).
    assert isolated.calls == [("start",), ("send", "code#state", 29, "untagged"),
                              ("read", 29, "untagged"), ("cancel",)]


@pytest.mark.asyncio
async def test_a_terminal_refusal_is_reported_not_raised(monkeypatch, isolated):
    def busy():
        raise RuntimeError("Another Claude sign-in is already running. Finish or cancel it first.")
    monkeypatch.setattr(isolated, "start", busy)
    result = await wsi.peer_action({"operation": "claude-login", "step": "start"}, "sender")
    assert result["outcome"] == "refused" and "already running" in result["message"]


@pytest.mark.asyncio
async def test_peer_reply_is_filtered_to_the_documented_fields(monkeypatch):
    monkeypatch.setattr(worker_settings, "_directory", rows)
    reply = {"outcome": "ok", "binary_path": "/home/x/.local/bin/claude",
             "terminal": {**FakeTerminal()._state(), "env": {"HOME": "/home/x"}},
             "status": {"claude": {"installed": True, "signed_in": False, "config_dir": "/home/x/.claude"}}}
    monkeypatch.setattr(control, "call", AsyncMock(return_value=reply))
    result = await wsi.call("peer", {"operation": "claude-login", "step": "read"})
    assert "binary_path" not in result and "env" not in result["terminal"]
    assert "config_dir" not in result["status"]["claude"]
    control.call.assert_awaited_once()
    assert control.call.await_args.args[:2] == ("peer", "worker-sign-ins")


@pytest.mark.asyncio
async def test_routing_never_sends_to_an_offline_or_unknown_worker(monkeypatch, isolated):
    monkeypatch.setattr(worker_settings, "_directory", rows)
    monkeypatch.setattr(control, "call", AsyncMock())
    assert (await wsi.call("away", {"operation": "claude-login", "step": "start"}))["outcome"] == "offline"
    with pytest.raises(LookupError):
        await wsi.call("nobody", {"operation": "claude-login", "step": "start"})
    control.call.assert_not_awaited()
    # This worker runs it here, through the same path a peer's request takes.
    assert (await wsi.call("me", {"operation": "claude-login", "step": "start"}))["outcome"] == "ok"
    assert isolated.calls == [("start",)]


@pytest.mark.asyncio
@pytest.mark.parametrize("raised,outcome", [
    (control.RunnerUnreachable("gone"), "offline"),
    (control.MaybeApplied("lost"), "uncertain"),
    (control.UnknownControlAction("worker-sign-ins"), "uncertain"),
])
async def test_delivery_failures_map_to_outcomes(raised, outcome, monkeypatch):
    monkeypatch.setattr(worker_settings, "_directory", rows)
    monkeypatch.setattr(control, "call", AsyncMock(side_effect=raised))
    result = await wsi.call("peer", {"operation": "claude-login", "step": "send", "text": "c"})
    assert result["outcome"] == outcome


@pytest.mark.asyncio
async def test_an_older_worker_is_unsupported(monkeypatch):
    monkeypatch.setattr(worker_settings, "_directory", rows)
    refused = control.ControlRefused("Unknown control action")
    monkeypatch.setattr(control, "call", AsyncMock(side_effect=refused))
    assert (await wsi.call("peer", {"operation": "status"}))["outcome"] == "unsupported"


@pytest.mark.asyncio
async def test_snapshot_lists_every_worker(monkeypatch):
    monkeypatch.setattr(worker_settings, "_directory", rows)
    local = {"claude": {"installed": True, "signed_in": True, "email": "a@example.com", "plan": "max",
                        "status_available": True, "terminal": True, "login_running": False},
             "antigravity_installed": False, "antigravity": []}
    monkeypatch.setattr(wsi, "local_status", AsyncMock(return_value=local))
    peer = {"outcome": "ok", "status": {"claude": {"installed": True, "signed_in": False}}}
    monkeypatch.setattr(control, "call", AsyncMock(return_value=peer))
    workers = {w["device_id"]: w for w in (await wsi.snapshot())["workers"]}
    assert workers["me"]["status"]["claude"]["signed_in"] is True
    assert workers["peer"]["status"]["claude"]["signed_in"] is False
    assert workers["away"]["outcome"] == "offline" and workers["away"]["status"] is None
    control.call.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_fresh_snapshot_skips_every_cached_reading(monkeypatch):
    """A sign-out on another worker shows at once on Refresh, not a minute later."""
    monkeypatch.setattr(worker_settings, "_directory", rows)
    worker_settings._readings.clear()
    seen = []

    def status(force=False):
        seen.append(force)
        return SimpleNamespace(signed_in=not force, email=None, plan=None, error=None)

    monkeypatch.setattr(claude_cli_status, "get_status", status)
    monkeypatch.setattr(claude_cli_install, "payload", lambda: {"installed": True})
    monkeypatch.setattr(claude_cli_login.login_terminal, "read", lambda _offset: {"running": False})
    monkeypatch.setattr(wsi, "_agy_status", lambda: (False, []))
    peer = {"outcome": "ok", "status": {"claude": {"installed": True, "signed_in": True}}}
    monkeypatch.setattr(control, "call", AsyncMock(return_value=peer))
    await wsi.snapshot()
    peer["status"]["claude"]["signed_in"] = False
    cached = {w["device_id"]: w for w in (await wsi.snapshot())["workers"]}
    assert cached["peer"]["status"]["claude"]["signed_in"] is True
    fresh = {w["device_id"]: w for w in (await wsi.snapshot(fresh=True))["workers"]}
    assert fresh["peer"]["status"]["claude"]["signed_in"] is False
    assert fresh["me"]["status"]["claude"]["signed_in"] is False and seen[-1] is True
    assert control.call.await_args.args[2] == {"operation": "status", "fresh": True}
    worker_settings._readings.clear()


@pytest.mark.asyncio
async def test_a_slow_fresh_status_still_lands(monkeypatch):
    """Refresh waits out a `claude auth status` slower than a page load's budget."""
    import asyncio
    monkeypatch.setattr(worker_settings, "_directory", rows)
    monkeypatch.setattr(worker_settings, "READ_TIMEOUT", 0.05)
    monkeypatch.setattr(wsi, "local_status", AsyncMock(return_value=None))
    peer = {"outcome": "ok", "status": {"claude": {"installed": True, "signed_in": False}}}

    async def slow(*_a, timeout=None, **_k):
        await asyncio.sleep(0.2)
        return peer

    monkeypatch.setattr(control, "call", slow)
    quick = {w["device_id"]: w for w in (await wsi.snapshot())["workers"]}
    assert quick["peer"]["outcome"] == "uncertain"
    fresh = {w["device_id"]: w for w in (await wsi.snapshot(fresh=True))["workers"]}
    assert fresh["peer"]["outcome"] == "ok"
    # The whole probe: three CLI commands, each with its own limit.
    probe = 3 * claude_cli_status._COMMAND_TIMEOUT_SECONDS
    assert wsi.FRESH_LOCAL_TIMEOUT > probe
    assert wsi._timeout(wsi.parse_request({"operation": "status", "fresh": True})) > wsi.FRESH_LOCAL_TIMEOUT


@pytest.mark.asyncio
async def test_the_receiving_worker_waits_out_a_slow_fresh_probe(monkeypatch):
    import time
    monkeypatch.setattr(worker_settings, "READ_TIMEOUT", 0.05)
    monkeypatch.setattr(wsi, "FRESH_LOCAL_TIMEOUT", 2.0)

    def slow_status(force=False):
        time.sleep(0.3)
        return SimpleNamespace(signed_in=True, email=None, plan=None, error=None)

    monkeypatch.setattr(claude_cli_status, "get_status", slow_status)
    monkeypatch.setattr(claude_cli_install, "payload", lambda: {"installed": True})
    monkeypatch.setattr(claude_cli_login.login_terminal, "read", lambda _offset: {"running": False})
    monkeypatch.setattr(wsi, "_agy_status", lambda: (False, []))
    status = await wsi.local_status(fresh=True)
    assert status["claude"]["signed_in"] is True


@pytest.mark.asyncio
async def test_the_caller_never_keeps_a_finished_fresh_peer_reply(monkeypatch):
    """An Unknown from a peer whose probe outran the wait is not reused: the
    next Refresh asks the peer, which by then has its result."""
    monkeypatch.setattr(worker_settings, "_directory", rows)
    monkeypatch.setattr(wsi, "local_status", AsyncMock(return_value=None))
    replies = [{"outcome": "uncertain"},
               {"outcome": "ok", "status": {"claude": {"installed": True, "signed_in": True}}}]
    monkeypatch.setattr(control, "call", AsyncMock(side_effect=replies))
    first = {w["device_id"]: w for w in (await wsi.snapshot(fresh=True))["workers"]}
    assert first["peer"]["outcome"] == "uncertain"
    second = {w["device_id"]: w for w in (await wsi.snapshot(fresh=True))["workers"]}
    assert second["peer"]["status"]["claude"]["signed_in"] is True
    assert control.call.await_count == 2


@pytest.mark.asyncio
async def test_a_probe_slower_than_refresh_lands_on_the_next_refresh(monkeypatch):
    """Several saved sign-ins can outlast any wait: the next Refresh joins that
    probe (or takes its result) instead of starting the scan over."""
    import asyncio
    import time
    monkeypatch.setattr(wsi, "FRESH_LOCAL_TIMEOUT", 0.1)
    probes = []

    def slow_status(force=False):
        probes.append(force)
        time.sleep(0.3)
        return SimpleNamespace(signed_in=True, email=None, plan=None, error=None)

    monkeypatch.setattr(claude_cli_status, "get_status", slow_status)
    monkeypatch.setattr(claude_cli_install, "payload", lambda: {"installed": True})
    monkeypatch.setattr(claude_cli_login.login_terminal, "read", lambda _offset: {"running": False})
    monkeypatch.setattr(wsi, "_agy_status", lambda: (False, []))
    assert (await wsi.local_status(fresh=True))["claude"] is None
    assert (await wsi.local_status(fresh=True))["claude"] is None  # joins, still running
    await asyncio.sleep(0.3)
    assert (await wsi.local_status(fresh=True))["claude"]["signed_in"] is True
    assert probes == [True]
    # A sign-in step forgets it: the next Refresh asks the CLI again.
    wsi._invalidate()
    await wsi.local_status(fresh=True)
    assert probes == [True, True]


@pytest.mark.asyncio
async def test_a_poll_for_an_ended_antigravity_sign_in_never_shows_a_newer_one(monkeypatch):
    from app.core import antigravity
    row = {"id": "p1", "provider_type": antigravity.PROVIDER_TYPE, "auth_mode": antigravity.STORED_SIGN_IN[0]}
    monkeypatch.setattr(wsi.database, "get_model_provider", lambda *_a, **_k: dict(row))
    monkeypatch.setattr(antigravity, "get_login", lambda _id: None)
    newer = {"login_id": "1" * 32, "provider_id": "p1", "state": "awaiting_code", "url": "https://example.com/y"}
    monkeypatch.setattr(antigravity, "pending_login", lambda _row: dict(newer))
    old = await wsi.peer_action({"operation": "agy-login", "step": "state", "provider_id": "p1",
                                 "login_id": "0" * 32}, "sender")
    assert old["agy"]["state"] == "ended" and old["agy"]["login_id"] == "0" * 32
    resumed = await wsi.peer_action({"operation": "agy-login", "step": "state", "provider_id": "p1"}, "sender")
    assert resumed["agy"]["login_id"] == "1" * 32


@pytest.mark.asyncio
async def test_antigravity_completion_needs_a_live_sign_in(monkeypatch):
    from app.core import antigravity
    row = {"id": "p1", "provider_type": antigravity.PROVIDER_TYPE, "auth_mode": antigravity.STORED_SIGN_IN[0]}
    monkeypatch.setattr(wsi.database, "get_model_provider", lambda *_a, **_k: dict(row))
    complete = AsyncMock()
    monkeypatch.setattr(antigravity, "complete_login", complete)
    result = await wsi.peer_action({"operation": "agy-login", "step": "complete", "provider_id": "p1",
                                    "login_id": "0" * 32, "code": "c"}, "sender")
    assert result["outcome"] == "refused" and "expired" in result["message"]
    complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_antigravity_check_returns_only_the_state(monkeypatch):
    from app.core import antigravity
    row = {"id": "p1", "provider_type": antigravity.PROVIDER_TYPE, "auth_mode": antigravity.STORED_SIGN_IN[0]}
    monkeypatch.setattr(wsi.database, "get_model_provider", lambda *_a, **_k: dict(row))
    monkeypatch.setattr(antigravity, "probe", AsyncMock(return_value={
        "state": "signed_out", "message": "Sign in at C:\\Users\\me\\home"}))
    result = await wsi.peer_action({"operation": "agy-check", "provider_id": "p1"}, "sender")
    assert result["agy"]["state"] == "signed_out" and result["agy"]["message"] is None


def test_sign_in_steps_require_the_owner_and_refuse_agent_previews(monkeypatch):
    from app.api.auth import require_admin
    from app.api.settings_workers import router
    from app.core import preview_access
    app = FastAPI()
    app.include_router(router, prefix="/api/v1/settings")
    body = {"operation": "claude-login", "step": "start"}
    with TestClient(app) as client:
        assert client.post("/api/v1/settings/worker-sign-ins/peer", json=body).status_code in (401, 403)
        assert client.get("/api/v1/settings/worker-sign-ins").status_code in (401, 403)
    app.dependency_overrides[require_admin] = lambda: "owner"
    monkeypatch.setattr(preview_access, "grant", lambda _: object())
    call = Mock()
    monkeypatch.setattr(wsi, "call", call)
    with TestClient(app) as client:
        assert client.post("/api/v1/settings/worker-sign-ins/peer", json=body).status_code == 403
    call.assert_not_called()

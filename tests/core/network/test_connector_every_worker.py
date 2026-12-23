"""A Gmail or Plaid login works on every worker, not only where it was made.

Same real routes, sync apply, reconcile and ``ConnectorManager`` as
``test_connector_routes_owner``; only the platform client is a stand-in.
"""
import pytest

from app.api import connectors as connectors_api
from app.core import connector_packages
from app.core.connectors import manager as manager_mod
from app.core.models import ConnectorCreate, ConnectorUpdate
from app.db import database
from app.network import ownership
from tests.core.network.test_connector_routes_owner import (  # noqa: F401 - fixtures
    _connector_runtime,
    _drain,
    _sync,
    net,
)

CONFIGS = {
    "gmail": {"client_id": "id", "client_secret": "s", "refresh_token": "r-1", "watch_inbox": True},
    "plaid": {"client_id": "id", "client_secret": "s", "access_token": "r-1", "environment": "sandbox"},
}


async def _signed_in(kind, owner, other, scheduled):
    with owner.active():
        created = await connectors_api.create_connector_endpoint(
            ConnectorCreate(name="Mine", type=kind, config=dict(CONFIGS[kind]), events=[]), "owner")
        await connectors_api.activate_connector(created["id"], "owner")
    _sync(owner, other)
    await _drain(scheduled)
    return created["id"]


@pytest.mark.parametrize("kind", ["gmail", "plaid"])
async def test_a_login_made_on_one_worker_runs_on_the_other(net, kind):  # noqa: F811
    a, b, _low, _high, managers, scheduled = net
    cid = await _signed_in(kind, b, a, scheduled)
    here = managers[a.name].get_running_instance(cid)
    assert here is not None and managers[b.name].get_running_instance(cid) is not None
    # The synced login itself, readable here.
    assert "r-1" in (here.config.get("refresh_token"), here.config.get("access_token"))
    with a.active():
        assert database.get_connector(cid)["owner_device_id"] == b.device_id  # still b's connection


async def test_only_the_owner_watches_the_inbox_and_a_move_swaps_it(net):  # noqa: F811
    """Two pollers would fire every email automation twice; none would fire it never."""
    a, b, _low, _high, managers, scheduled = net
    cid = await _signed_in("gmail", b, a, scheduled)

    def watching():
        return {w.name: bool(managers[w.name].get_running_instance(cid).config["watch_inbox"]) for w in (a, b)}

    assert watching() == {a.name: False, b.name: True}
    with a.active():
        ownership.assign("connectors", cid, a.device_id)
        from app.network import startup
        startup.request_connector_reconcile([cid])
    _sync(a, b)
    await _drain(scheduled)
    assert watching() == {a.name: True, b.name: False}
    with a.active():
        assert database.get_connector(cid)["config"]["watch_inbox"]  # the saved choice is kept


async def test_a_new_login_and_switching_off_reach_every_worker(net):  # noqa: F811
    a, b, _low, _high, managers, scheduled = net
    cid = await _signed_in("gmail", b, a, scheduled)
    with b.active():
        await connectors_api.update_connector_endpoint(
            cid, ConnectorUpdate(config={"refresh_token": "r-2"}), "owner")
    _sync(b, a)
    await _drain(scheduled)
    assert managers[a.name].get_running_instance(cid).config["refresh_token"] == "r-2"

    with a.active():  # switched off where it was not made
        off = await connectors_api.deactivate_connector(cid, "owner")
    assert not off["is_active"] and not off.get("applies_on")
    assert managers[a.name].get_running_instance(cid) is None
    _sync(a, b)
    await _drain(scheduled)
    assert managers[b.name].get_running_instance(cid) is None

    with a.active():
        await connectors_api.activate_connector(cid, "owner")
    _sync(a, b)
    await _drain(scheduled)
    assert all(managers[w.name].get_running_instance(cid) is not None for w in (a, b))
    with b.active():
        await connectors_api.delete_connector_endpoint(cid, "owner")
    _sync(b, a)
    await _drain(scheduled)
    assert managers[a.name].get_running_instance(cid) is None


async def test_a_login_that_arrives_before_the_plugin_starts_once_it_is_installed(net, monkeypatch, tmp_path):  # noqa: F811
    a, b, _low, _high, managers, scheduled = net
    installed = {b.name}

    def require(kind):
        from tests.core.network.harness import _ACTIVE
        if _ACTIVE.get().name not in installed:
            raise ValueError("Install and enable this app in Plugins before connecting an account")
        return f"{kind}@shuffle-connectors"

    monkeypatch.setattr(connector_packages, "require_installed", require)
    cid = await _signed_in("gmail", b, a, scheduled)
    assert managers[a.name].get_running_instance(cid) is None

    # The real enable of an installed package: only its files and record are stand-ins.
    monkeypatch.setattr(connector_packages, "root", lambda: tmp_path)
    monkeypatch.setattr(connector_packages, "_verify", lambda *_a, **_k: None)
    connector_packages._publish("gmail", {"release": "r", "spec": {}, "enabled": False})
    installed.add(a.name)
    with a.active():
        connector_packages.set_enabled("gmail", True)
    await _drain(scheduled)
    assert managers[a.name].get_running_instance(cid) is not None


async def test_a_fenced_worker_does_not_run_a_shared_login(net, monkeypatch):  # noqa: F811
    a, b, _low, _high, _managers, scheduled = net
    cid = await _signed_in("gmail", b, a, scheduled)
    with a.active():
        monkeypatch.setattr(ownership, "execution_eligible", lambda: False)
        assert ownership.decide_connector(database.get_connector(cid)) == "skip"


async def test_the_agent_tools_are_offered_on_both_workers(net, monkeypatch):  # noqa: F811
    from app.core.connectors.gmail import GmailConnector
    from app.mcp import connector_gateway_sdk

    a, b, _low, _high, managers, scheduled = net

    async def connect(self):
        from app.core.connectors.base import ConnectorStatus
        self._status = ConnectorStatus.CONNECTED
        return True

    monkeypatch.setattr(GmailConnector, "connect", connect)
    monkeypatch.setattr(manager_mod, "get_connector_class", lambda kind: GmailConnector)
    await _signed_in("gmail", b, a, scheduled)
    for worker in (a, b):
        with worker.active():
            names = {t.name for t in connector_gateway_sdk.build_gateway_tools("chat-1")}
        assert {"gmail_actions", "gmail_invoke"} <= names

"""A Gmail or Plaid login works on every worker, not only where it was made.

Same real routes, sync apply, reconcile and ``ConnectorManager`` as
``test_connector_routes_owner``; only the platform client is a stand-in.
"""
import json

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


async def test_two_accounts_are_never_mixed_up(net, monkeypatch):  # noqa: F811
    """Each worker signed in to its own mailbox; now both run on both. The one
    that started first must not be the one a chat silently reads or writes."""
    from app.core.connectors.base import ConnectorStatus
    from app.core.connectors.gmail import GmailConnector
    from app.mcp import connector_gateway_sdk

    a, b, _low, _high, managers, scheduled = net

    async def connect(self):
        self._status = ConnectorStatus.CONNECTED
        return True

    async def execute(self, action_id, params, context=None):
        return {"success": True, "mailbox": self.config["email_address"]}

    monkeypatch.setattr(GmailConnector, "connect", connect)
    monkeypatch.setattr(GmailConnector, "execute_action", execute)
    monkeypatch.setattr(manager_mod, "get_connector_class", lambda kind: GmailConnector)
    ids = {}
    for worker, other, name in ((a, b, "Personal"), (b, a, "Work")):
        with worker.active():
            config = {**CONFIGS["gmail"], "email_address": f"{name.lower()}@example.com"}
            created = await connectors_api.create_connector_endpoint(
                ConnectorCreate(name=name, type="gmail", config=config, events=[]), "owner")
            ids[name] = created["id"]
            await connectors_api.activate_connector(created["id"], "owner")
        _sync(worker, other)
        await _drain(scheduled)

    with a.active():
        invoke = next(t for t in connector_gateway_sdk.build_gateway_tools("chat-1") if t.name == "gmail_invoke")

        async def ask(**account):
            return json.loads((await invoke.handler({"action": "get_profile", **account}))["content"][0]["text"])

        for _ in range(2):  # before and after a restart changes the running order
            unnamed = await ask()
            assert not unnamed["success"]
            assert {row["id"]: row["name"] for row in unnamed["accounts"]} == {v: k for k, v in ids.items()}
            assert (await ask(account="personal"))["mailbox"] == "personal@example.com"
            assert (await ask(account=ids["Work"]))["mailbox"] == "work@example.com"
            assert (await ask(account="Work@Example.com"))["mailbox"] == "work@example.com"
            assert not (await ask(account="someone else"))["success"]
            await connectors_api.restart_connector(ids["Personal"], "owner")

        # A background duty that may only write drafts does not learn whose mailboxes there are.
        from app.core import session_modes
        tools = {t.name: t for t in connector_gateway_sdk.build_gateway_tools("chat-1")}
        for allowed, told in ((session_modes.WORK_MAIL_ACTIONS["mail.draft"], False),
                              (session_modes.WORK_MAIL_ACTIONS["mail.read"], True)):
            with monkeypatch.context() as duty:
                duty.setattr(session_modes, "work_run_mail_actions", lambda _sid, allowed=allowed: allowed)
                action = sorted(allowed)[0]
                for call in (tools["gmail_actions"].handler({"account": "nobody"}),
                             tools["gmail_invoke"].handler({"action": action})):
                    answer = (await call)["content"][0]["text"]
                    assert not json.loads(answer)["success"]
                    assert ("example.com" in answer and ids["Work"] in answer) is told
                    assert told or not any(word in answer for word in ("example.com", "Personal", *ids.values()))

        await connectors_api.deactivate_connector(ids["Work"], "owner")
        assert (await ask())["mailbox"] == "personal@example.com"  # one account: nothing to choose
        assert not (await ask(account="work"))["success"]


async def test_restart_does_not_bring_back_a_login_that_is_off(net):  # noqa: F811
    from fastapi import HTTPException

    a, b, _low, _high, managers, scheduled = net
    cid = await _signed_in("gmail", b, a, scheduled)
    with b.active():
        await connectors_api.deactivate_connector(cid, "owner")
    _sync(b, a)
    await _drain(scheduled)
    for worker in (a, b):
        with worker.active(), pytest.raises(HTTPException) as refused:
            await connectors_api.restart_connector(cid, "owner")
        assert refused.value.status_code == 409
        assert managers[worker.name].get_running_instance(cid) is None

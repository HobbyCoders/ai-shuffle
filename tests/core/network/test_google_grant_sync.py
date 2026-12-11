"""The Google Workspace grant crosses independently keyed workers sealed.

The refresh token is an ``enc:`` envelope under each worker's own data key,
travels re-encrypted under the network key (``policy._setting_secrets``), and
appears in plain text in no table of either worker, sync tables included. The
row holds no client secret. A sign-out's deletion reaches the other worker.
"""
import json
from dataclasses import replace

from app.core import encryption
from app.core.google_workspace import grant
from app.db import database as db
from app.network import engine, policy
from tests.core.network.harness import _ACTIVE
from tests.core.network.harness import data_keys as data_keys
from tests.core.network.harness import exchange
from tests.core.network.test_nested_secret_sync import join

TOKEN = "google-refresh-plain-test-value"
SCOPES = ("openid", "email", *grant.CAPABILITY_SCOPES["mail.read"], *grant.CAPABILITY_SCOPES["mail.draft"])


def _plain_token_tables(worker) -> list[str]:
    hits = []
    for table in [r["name"] for r in worker.sql("SELECT name FROM sqlite_master WHERE type='table'")]:
        for row in worker.sql(f'SELECT * FROM "{table}"'):
            for value in row.values():
                text = value.decode("utf-8", "ignore") if isinstance(value, bytes) else value
                if isinstance(text, str) and TOKEN in text:
                    hits.append(table)
    return hits


def test_grant_syncs_sealed_and_its_deletion_syncs(workers):
    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Google grant")
        grant.save(grant.Grant(client_id="test-client.apps.googleusercontent.com", refresh_token=TOKEN,
                               email="owner@example.test", scopes=SCOPES,
                               granted_at="2026-12-11T00:00:00+00:00", granted_on_device="device-a"))
        stored = json.loads(db.get_system_setting(grant.SETTING))
        assert encryption.is_encrypted(stored["refresh_token"])
        assert "client_secret" not in stored
        source_cipher = stored["refresh_token"]
        assert engine.scan_collection("system_settings") >= 1
    assert _plain_token_tables(a) == []

    join(a, b)
    with b.active():
        stored = json.loads(db.get_system_setting(grant.SETTING))
        # Re-sealed under b's own key: a different envelope, the same token.
        assert encryption.is_encrypted(stored["refresh_token"])
        assert stored["refresh_token"] != source_cipher
        loaded = grant.load()
        assert loaded.refresh_token == TOKEN
        assert loaded.email == "owner@example.test" and loaded.scopes == SCOPES
        assert engine.scan_collection("system_settings") == 0  # no echo write
    assert _plain_token_tables(b) == []

    with a.active():
        assert grant.delete()
        engine.scan_collection("system_settings")
    exchange(a, b)
    with b.active():
        assert db.get_system_setting(grant.SETTING) is None
        assert grant.load() is None


def _without_grant_key(record, transform):
    """``_setting_secrets`` as a peer that predates the grant's nested secret
    has it: the setting is not one of its JSON-secret keys."""
    if record.get("key") == grant.SETTING:
        return ()
    return policy._setting_secrets(record, transform)


def test_a_grant_stored_by_a_peer_that_predates_it_reads_after_that_peer_upgrades(workers, monkeypatch):
    """Rolling upgrade: b already rekeys nested secrets but does not know the
    grant key, so it stores the whole value as one envelope (plain JSON
    inside). After b upgrades, with a offline, b's reader still finds the
    grant instead of reporting signed out."""
    a, b = workers("a"), workers("b")
    systems = policy.collection("system_settings")
    old = replace(systems, map_secrets=_without_grant_key)

    def per_worker(record, transform):
        if _ACTIVE.get() is b:
            return old.map_secrets(record, transform)
        return systems.map_secrets(record, transform)

    with a.active():
        engine.create_network("Mixed versions")
        grant.save(grant.Grant(client_id="test-client.apps.googleusercontent.com", refresh_token=TOKEN,
                               email="owner@example.test", scopes=SCOPES,
                               granted_at="2026-12-11T00:00:00+00:00", granted_on_device="device-a"))
        engine.scan_collection("system_settings")
    with monkeypatch.context() as m:
        m.setitem(policy.COLLECTIONS, "system_settings", replace(systems, map_secrets=per_worker))
        join(a, b)
        with b.active():
            stored = db.get_system_setting(grant.SETTING)
            # The old receiver's shape: the whole value sealed, not the leaf.
            assert encryption.is_encrypted(stored)
            assert json.loads(encryption.decrypt_value(stored))["refresh_token"] == TOKEN
    # b upgrades; a is offline.
    with b.active():
        loaded = grant.load()
        assert loaded is not None and loaded.refresh_token == TOKEN
        assert loaded.email == "owner@example.test" and loaded.scopes == SCOPES
        state = grant.status()
        # Stored and readable (this peer has no sign-in client, so it cannot renew).
        assert state["stored"] and state.get("problem") != "unreadable"
    assert _plain_token_tables(b) == []

"""The Google Workspace grant crosses independently keyed workers sealed.

The refresh token is an ``enc:`` envelope under each worker's own data key,
travels re-encrypted under the network key (``policy._setting_secrets``), and
appears in plain text in no table of either worker, sync tables included. The
row holds no client secret. A sign-out's deletion reaches the other worker.
"""
import json

from app.core import encryption
from app.core.google_workspace import grant
from app.db import database as db
from app.network import engine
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

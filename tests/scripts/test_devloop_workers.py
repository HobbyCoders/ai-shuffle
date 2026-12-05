"""Two disposable workers use real pairing, never the installed worker's state."""
from __future__ import annotations

import sys

import pytest

if sys.platform == "win32":
    pytest.skip('The devloop is Linux/macOS only: it relies on os.getuid, O_NOFOLLOW, fcntl and SIGHUP', allow_module_level=True)

import argparse
import ipaddress
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts.devloop import workers


def _args(tmp_path, **overrides):
    values = {"host": ipaddress.ip_address("127.0.0.1"), "browser_host": None,
              "ttl_seconds": 60, "port": None, "vite_port": None, "no_vite": False,
              "transcript_producer": False, "voice_engine": "gpt-live", "seed": "default",
              "status": tmp_path / "dev.json", "workers": 2, "ci": False}
    return argparse.Namespace(**{**values, **overrides})


def test_workers_have_private_state_and_explicit_protected_peer_urls(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", "/owner/live-data")
    monkeypatch.setenv("DATABASE_URL", "must-not-be-inherited")
    monkeypatch.setenv("APP_VERSION", "host-worker-build")
    monkeypatch.setenv("CLUSTER_ADVERTISE_URL", "http://owner-live:8001")
    args = _args(tmp_path, port=18880, vite_port=18881)
    fake = SimpleNamespace(url="http://127.0.0.1:9/v1")
    voice = SimpleNamespace(url="ws://127.0.0.1:10")
    used = {18880, 18881, 9, 10}
    envs = [workers.worker_environment(args, tmp_path / name, index, fake, voice,
                                      used_ports=used)[0]
            for index, name in enumerate(("worker-a", "worker-b"))]
    all_ports = []
    for env in envs:
        all_ports.extend(int(env[key]) for key in ("PORT", "SHUFFLE_PROTECTED_PORT", "SHUFFLE_PREVIEW_PORT"))
        assert env["CLUSTER_ADVERTISE_URL"] == "http://127.0.0.1:" + env["SHUFFLE_PROTECTED_PORT"]
        assert env["SHUFFLE_PROTECTED_PORT"] != env["PORT"]
        assert "DATABASE_URL" not in env and "APP_VERSION" not in env
        assert len(env["SHUFFLE_DESKTOP_LISTENER_TOKEN"]) == 64
        data = Path(env["DATA_DIR"])
        assert (data.parent / ".branch-preview").read_text() == str(data.resolve())
        assert Path(env["SHUFFLE_DEV_REMOTES_DIR"]) == tmp_path / "remotes"
        assert not (tmp_path / "remotes").is_relative_to(Path(env["WORKSPACE_DIR"]))
    assert len(all_ports) == len(set(all_ports))
    for key in ("DATA_DIR", "HOME", "WORKSPACE_DIR", "SHUFFLE_DESKTOP_LISTENER_TOKEN"):
        assert envs[0][key] != envs[1][key]
    assert envs[0]["SHUFFLE_DEV_SEED"] == "default"
    assert envs[1]["SHUFFLE_DEV_SEED"] == "empty"


def test_owner_requests_use_the_real_listener_credential_not_origin(monkeypatch):
    connection = Mock()
    connection.getresponse.return_value = SimpleNamespace(status=200, read=lambda: b'{"ok": true}')
    factory = Mock(return_value=connection)
    monkeypatch.setattr(workers.http.client, "HTTPConnection", factory)
    instance = SimpleNamespace(env={"PORT": "18882", "SHUFFLE_DESKTOP_LISTENER_TOKEN": "private-test-token"})
    assert workers.owner_request(instance, "POST", "/api/v1/network/create", {"name": "Dev"}) == {"ok": True}
    factory.assert_called_once_with("127.0.0.1", 18882, timeout=5)
    headers = connection.request.call_args.kwargs["headers"]
    assert headers == {"X-Shuffle-Desktop-Listener": "private-test-token", "Content-Type": "application/json"}
    connection.close.assert_called_once()
    connection.getresponse.return_value = SimpleNamespace(status=403, read=lambda: b"do not log this credential")
    with pytest.raises(RuntimeError, match="HTTP 403") as error:
        workers.owner_request(instance, "GET", "/private")
    assert "credential" not in str(error.value)

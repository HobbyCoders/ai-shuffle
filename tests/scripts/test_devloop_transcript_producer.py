"""Explicit opt-in for dark production in the controlled disposable app environment."""
from __future__ import annotations

import sys

import pytest

if sys.platform == "win32":
    pytest.skip('The devloop is Linux/macOS only: it relies on os.getuid, O_NOFOLLOW, fcntl and SIGHUP', allow_module_level=True)

import ipaddress
from types import SimpleNamespace

import pytest

from scripts.devloop import __main__ as devloop


@pytest.mark.parametrize("opt_in", [False, True])
def test_producer_environment_is_explicit_and_does_not_inherit_worker_settings(
        tmp_path, monkeypatch, opt_in):
    monkeypatch.setenv("AI_SHUFFLE_TRANSCRIPT_PRODUCER", "1")
    args = SimpleNamespace(host=ipaddress.ip_address("127.0.0.1"), browser_host=None,
                           ttl_seconds=60, transcript_producer=opt_in)
    env = devloop.application_environment(args, tmp_path, 18880, 18881, extra={})

    assert env.get("AI_SHUFFLE_TRANSCRIPT_PRODUCER") == ("1" if opt_in else None)
    assert env["AI_SHUFFLE_PREVIEW"] == "1"
    assert env["DATA_DIR"] == str(tmp_path / "data")
    assert env["HOME"] == str(tmp_path / "home")
    assert env["AI_SHUFFLE_ENV_FILE"] == str(tmp_path / "empty.env")


@pytest.mark.parametrize("port", [9221, 80])
def test_browser_port_refuses_the_workers_own_browser_and_reserved_ports(monkeypatch, port):
    monkeypatch.setenv("CHROME_CDP_PORT", "9221")
    with pytest.raises(SystemExit):
        devloop.browser_environment(port)

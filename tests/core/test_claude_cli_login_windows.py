"""`claude auth login` on a real Windows ConPTY console, as an npm `claude.cmd`
shim installs it. Runs in the Windows suite; skipped elsewhere."""
from __future__ import annotations

import os
import subprocess
import sys
import time

import pytest

from app.core import claude_cli_login as cl

pytestmark = [
    pytest.mark.skipif(os.name != "nt", reason="needs Windows ConPTY"),
    pytest.mark.timeout(60),
]

# Stands in for the CLI: prints the link, waits for one pasted line.
FAKE_CLI = r'''
import sys
if sys.argv[1:] != ["auth", "login"]:
    print("unexpected:", sys.argv[1:]); sys.exit(9)
print("Opening browser to sign in")
print("If the browser did not open, visit: https://claude.com/cai/oauth/authorize?code=true&state=abc")
code = input("Paste code here if prompted > ").strip()
if code == "good#state":
    print("Login successful."); sys.exit(0)
print("Login failed: bad code"); sys.exit(1)
'''


@pytest.fixture
def fake_cli(tmp_path):
    # A profile folder with a space, as npm installs under one.
    folder = tmp_path / "Jane Doe" / "npm"
    folder.mkdir(parents=True)
    script = folder / "fake_claude.py"
    script.write_text(FAKE_CLI, encoding="utf-8")
    shim = folder / "claude.cmd"
    shim.write_text(f"@{subprocess.list2cmdline([sys.executable, '-I', str(script)])} %*\r\n",
                    encoding="utf-8")
    return str(shim)


def _until(term, pred, timeout=20.0):
    deadline = time.monotonic() + timeout
    state = term.read(0)
    while not pred(state) and time.monotonic() < deadline:
        time.sleep(0.1)
        state = term.read(0)
    return state


@pytest.mark.parametrize("code, succeeded", [("good#state", True), ("wrong-code", False)])
def test_login_runs_on_conpty(fake_cli, tmp_path, monkeypatch, code, succeeded):
    monkeypatch.setattr(cl.claude_cli_status, "invalidate", lambda: None)
    assert cl.terminal_supported() is True
    term = cl.LoginTerminal()
    first = term.start(binary=fake_cli, home_env={"CLAUDE_CONFIG_DIR": str(tmp_path / "cfg")})
    assert first["supported"] and first["error"] is None
    try:
        state = _until(term, lambda s: s["url"] and "Paste code" in s["output"])
        assert state["url"] == "https://claude.com/cai/oauth/authorize?code=true&state=abc", state["output"]
        assert "\x1b" not in state["output"]
        term.send(code)
        state = _until(term, lambda s: not s["running"])
        assert state["succeeded"] is succeeded, state["output"]
        assert ("Login successful." in state["output"]) is succeeded
        # The console echoes the typed line; the kept output never shows it.
        assert code not in state["output"]
    finally:
        term.cancel()


def test_cancel_ends_a_waiting_login(fake_cli, tmp_path):
    term = cl.LoginTerminal()
    term.start(binary=fake_cli, home_env={"CLAUDE_CONFIG_DIR": str(tmp_path / "cfg")})
    _until(term, lambda s: "Paste code" in s["output"])
    assert term.cancel()["running"] is False

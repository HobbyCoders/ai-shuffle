"""The in-app terminal that runs the stock CLI's `claude auth login`."""

import json
import os
import stat
import sys
import time

import pytest

from app.core import claude_cli_login as cl

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="PTY is Unix only")

# Stands in for the CLI: prints a link (inside a terminal hyperlink escape, as
# the CLI does), waits for a line, reports whether it was echoed back.
FAKE_CLI = r'''#!/bin/sh
if [ "$1 $2" != "auth login" ]; then echo "unexpected: $*"; exit 9; fi
printf 'Opening browser to sign in\n'
printf 'If the browser did not open, visit: \033]8;;https://claude.com/cai/oauth/authorize?code=true&state=abc\007https://claude.com/cai/oauth/authorize?code=true&state=abc\033]8;;\007\n'
printf 'Paste code here if prompted > '
read code
if [ "$code" = "good#state" ]; then echo "Login successful."; exit 0; fi
echo "Login failed: bad code"; exit 1
'''


@pytest.fixture
def fake_cli(tmp_path):
    path = tmp_path / "claude"
    path.write_text(FAKE_CLI)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


def _until(term, pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    state = term.read(0)
    while not pred(state) and time.monotonic() < deadline:
        time.sleep(0.05)
        state = term.read(0)
    return state


def test_login_success_invalidates_probe(fake_cli, monkeypatch):
    from app.core import claude_subscriptions

    invalidated = []
    identities = []
    monkeypatch.setattr(claude_subscriptions, "invalidate_identity", lambda: identities.append(1))
    monkeypatch.setattr(cl.claude_cli_status, "invalidate", lambda: invalidated.append(1))
    monkeypatch.delenv("SHUFFLE_DESKTOP", raising=False)
    term = cl.LoginTerminal()
    first = term.start(binary=fake_cli)
    assert first["running"] and first["supported"]
    state = _until(term, lambda s: s["url"] and "Paste code" in s["output"])
    assert state["url"] == "https://claude.com/cai/oauth/authorize?code=true&state=abc"
    assert "\x1b" not in state["output"]

    # A second start while it runs returns the same login.
    assert term.start(binary=fake_cli)["running"]

    term.send("good#state")
    state = _until(term, lambda s: not s["running"])
    assert state["succeeded"] is True and state["exit_code"] == 0
    assert "Login successful." in state["output"]
    # Echo is off: the code typed in never appears in the kept output.
    assert "good#state" not in state["output"]
    assert invalidated and identities


def test_offered_wherever_a_terminal_exists(monkeypatch, fake_cli):
    """The desktop app offers it too; only a worker with no terminal refuses."""
    monkeypatch.setenv("SHUFFLE_DESKTOP", "1")
    assert cl.terminal_supported() is True
    monkeypatch.setattr(cl, "is_pty_available", lambda: False)
    assert cl.terminal_supported() is False
    with pytest.raises(RuntimeError, match="claude auth login"):
        cl.LoginTerminal().start(binary=fake_cli)


def test_windows_runs_a_cmd_shim_through_cmd_exe():
    from app.core.cli_bridge import windows_command

    env = {"ComSpec": r"C:\Windows\System32\cmd.exe"}
    assert windows_command([r"C:\Program Files\x\claude.exe", "auth", "login"], env) == (
        r"C:\Program Files\x\claude.exe", r'"C:\Program Files\x\claude.exe" auth login')
    program, line = windows_command([r"C:\Users\Jane Doe\npm\claude.cmd", "auth", "login"], env)
    assert program == r"C:\Windows\System32\cmd.exe"
    # cmd /s strips only the outer quotes: the spaced path stays one quoted word.
    assert line == r'C:\Windows\System32\cmd.exe /d /s /c ""C:\Users\Jane Doe\npm\claude.cmd" auth login"'


def test_a_typed_line_is_masked_in_echoed_output(fake_cli, monkeypatch):
    """A console that echoes (Windows has no echo switch) never hands the code back."""
    monkeypatch.setattr(cl.claude_cli_status, "invalidate", lambda: None)
    term = cl.LoginTerminal()
    term.start(binary=fake_cli)
    _until(term, lambda s: "Paste code" in s["output"])
    term._typed.append("secret-code")
    term._proc.take_output = lambda: b"secret-code\r\n"
    assert "secret-code" not in term.read(0)["output"]
    assert "***********" in term.read(0)["output"]
    term.cancel()


def test_a_peer_cannot_read_or_type_into_an_add_another_login(fake_cli, monkeypatch, tmp_path):
    monkeypatch.delenv("SHUFFLE_DESKTOP", raising=False)
    term = cl.LoginTerminal()
    term.start(binary=fake_cli, home_env={"CLAUDE_CONFIG_DIR": str(tmp_path / "x")}, tag="add:1")
    try:
        with pytest.raises(RuntimeError, match="Another Subscription"):
            term.read(0, untagged=True)
        with pytest.raises(RuntimeError, match="Another Subscription"):
            term.send("good#state", untagged=True)
        assert term.read_for("add:1")["running"] is True
    finally:
        term.cancel_for("add:1")


def test_login_environment_has_no_keys(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    env = cl._login_env()
    assert "ANTHROPIC_API_KEY" not in env
    assert env["TERM"] == "dumb"
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-ant-test"


def test_tagged_login_targets_its_folder_and_is_owned_by_its_tag(fake_cli, monkeypatch, tmp_path):
    """An add-another login signs in to its own folder; nobody else can take it over."""
    monkeypatch.delenv("SHUFFLE_DESKTOP", raising=False)
    envs = []
    real = cl.PtyProcess
    monkeypatch.setattr(cl, "PtyProcess", lambda argv, env, **kw: envs.append(env) or real(argv, env, **kw))
    folder = str(tmp_path / "claude-logins" / "0123456789abcdef")
    term = cl.LoginTerminal()
    term.start(binary=fake_cli, home_env={"CLAUDE_CONFIG_DIR": folder}, tag="add:1")
    assert envs[0]["CLAUDE_CONFIG_DIR"] == folder and "ANTHROPIC_API_KEY" not in envs[0]
    with pytest.raises(RuntimeError, match="already running"):
        term.start(binary=fake_cli)
    assert term.read_for("other") is None
    assert term.read_for("add:1")["running"] is True
    term.cancel_for("other")
    assert term.read_for("add:1")["running"] is True
    term.cancel_for("add:1")
    assert term.read_for("add:1") is None


@pytest.mark.parametrize("selection", ["legacy", "shared-extra", "shared-default"])
def test_login_environment_follows_the_active_sign_in(monkeypatch, tmp_path, selection):
    from app.core import claude_auth_mode, claude_cli_home, claude_subscriptions as subs
    from app.core.claude_cli_status import ClaudeCliStatus

    account_id = "0123456789abcdef"
    row = {"id": account_id, "kind": subs.KIND_SAVED}
    state = {"accounts": [row], "active_id": account_id}
    monkeypatch.setattr(subs.database, "get_system_setting_cached", {subs.setting_key(): json.dumps(state)}.get)
    monkeypatch.setattr(claude_cli_home, "root", lambda: tmp_path / "claude-logins")
    monkeypatch.setattr(claude_cli_home, "default_dir", lambda: tmp_path / ".claude")
    monkeypatch.setattr(claude_cli_home, "platform_support", lambda: (True, None))
    claude_cli_home.ensure(account_id)
    folder = str(claude_cli_home.account_dir(account_id))
    signed_in = ClaudeCliStatus(installed=True, signed_in=True, auth_method="claude.ai",
                                email="selected@example.invalid", org_id="selected-org")
    signed_out = ClaudeCliStatus(installed=True, signed_in=False)
    chosen_home = None if selection == "shared-default" else account_id
    monkeypatch.setattr(subs, "_current_identity",
                        lambda home_id, **kw: signed_in if home_id == chosen_home else signed_out)
    choice = None if selection == "legacy" else {"mode": "subscription", "subscription": subs._binding(signed_in)}
    monkeypatch.setattr(claude_auth_mode, "shared_selection", lambda **kw: choice)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    if selection != "legacy":
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "wrong-folder"))
    assert cl._login_env().get("CLAUDE_CONFIG_DIR") == (folder if chosen_home else None)
    assert "CLAUDE_CONFIG_DIR" not in cl._login_env({})

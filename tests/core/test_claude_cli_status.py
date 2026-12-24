"""The CLI status probe: `claude auth status` parsed without reading any credential file."""

import json
import subprocess

import pytest

from app.core import claude_cli_status as cs


def _done(argv, stdout="", stderr="", code=0):
    return subprocess.CompletedProcess(argv, code, stdout, stderr)


class FakeCli:
    """Answers the three commands the probe runs."""

    def __init__(self, status_out="", status_code=0, auth_help="Commands:\n  login\n  logout\n  status",
                 version="2.1.280 (Claude Code)", json_flag=True, status_err="", text_out=None, text_code=0):
        self.calls = []
        self.status_out, self.status_code, self.status_err = status_out, status_code, status_err
        self.auth_help, self.version, self.json_flag = auth_help, version, json_flag
        # ``auth status --text``: None answers like the plain command.
        self.text_out, self.text_code = text_out, text_code

    def __call__(self, argv, env=None):
        self.calls.append(argv[1:])
        if argv[1:] == ["--version"]:
            return _done(argv, self.version + "\n")
        if argv[1:] == ["auth", "--help"]:
            return _done(argv, self.auth_help)
        if argv[1:] == ["auth", "status", "--text"] and self.text_out is not None:
            if isinstance(self.text_out, BaseException):
                raise self.text_out
            return _done(argv, self.text_out, "", self.text_code)
        if argv[1:] == ["auth", "status", "--json"] and not self.json_flag:
            return _done(argv, "", "error: unknown option '--json'", 1)
        if argv[1:3] == ["auth", "status"]:
            return _done(argv, self.status_out, self.status_err, self.status_code)
        raise AssertionError(argv)


@pytest.fixture
def fake(monkeypatch):
    def install(**kw):
        cli = FakeCli(**kw)
        monkeypatch.setattr(cs, "_run", cli)
        cs._auth_support.clear()
        return cli
    return install


def _probe():
    return cs.probe(resolver=lambda: "/home/appuser/.local/bin/claude")


def test_signed_in_claude_account(fake):
    fake(status_out=json.dumps({
        "loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
        "email": "me@example.com", "orgName": "Me", "subscriptionType": "max",
        "configDirectory": "/home/appuser/.claude", "somethingNew": [1, 2],
    }))
    status = _probe()
    assert status.installed and status.signed_in is True
    assert status.email == "me@example.com"
    assert status.plan == "max"
    assert status.org_name == "Me"
    assert status.auth_method == "claude.ai"
    assert status.auth_method_label == "Claude account"
    assert status.cli_version == "2.1.280"
    assert status.binary_path == "/home/appuser/.local/bin/claude"
    assert status.error is None


def test_not_signed_in_exit_code_one(fake):
    fake(status_out=json.dumps({"loggedIn": False, "authMethod": "none", "apiProvider": "firstParty"}),
         status_code=1)
    status = _probe()
    assert status.installed and status.signed_in is False
    assert status.email is None and status.error is None


def test_key_in_environment_is_not_a_cli_login(fake):
    fake(status_out=json.dumps({"loggedIn": True, "authMethod": "api_key", "apiKeySource": "ANTHROPIC_API_KEY"}))
    assert _probe().signed_in is False


def test_banner_around_json_is_tolerated(fake):
    fake(status_out="Update available!\n" + json.dumps({"loggedIn": True, "authMethod": "oauth_token"}) + "\n")
    status = _probe()
    assert status.signed_in is True
    assert status.auth_method_label == "Claude account token"


def test_cli_without_json_flag_falls_back_to_text(fake):
    cli = fake(json_flag=False, status_out="Login method: Claude Max account\nEmail: me@example.com\n")
    status = _probe()
    assert ["auth", "status"] in cli.calls
    assert status.signed_in is True
    assert status.email == "me@example.com"
    assert status.auth_method_label == "Claude Max account"


def test_unreadable_answer_uses_exit_code(fake):
    fake(status_out="???", status_code=0)
    assert _probe().signed_in is True


def test_unreadable_answer_with_odd_exit_code_reports_error(fake):
    fake(json_flag=False, status_out="???", status_code=3)
    status = _probe()
    assert status.signed_in is None
    assert "could not read" in status.error


def test_cli_without_auth_command(fake):
    cli = fake(auth_help="Usage: claude [options]")
    status = _probe()
    assert status.installed and status.signed_in is None
    assert "auth status" in status.error
    assert not any(c[:2] == ["auth", "status"] for c in cli.calls)


def test_missing_binary():
    def missing():
        raise RuntimeError("Claude Code CLI not found. Install it with Anthropic's installer.")
    status = cs.probe(resolver=missing)
    assert status.installed is False and status.signed_in is None
    assert "not found" in status.error


def test_timeout(fake, monkeypatch):
    cli = fake()
    real = cli.__call__

    def slow(argv, env=None):
        if argv[1:3] == ["auth", "status"]:
            raise subprocess.TimeoutExpired(argv, 15)
        return real(argv)
    monkeypatch.setattr(cs, "_run", slow)
    status = _probe()
    assert "did not answer" in status.error


def test_probe_environment_drops_api_keys(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "tok")
    env = cs._probe_env()
    assert "ANTHROPIC_API_KEY" not in env and "ANTHROPIC_AUTH_TOKEN" not in env


def test_probe_environment_keeps_the_hosts_claude_oauth_token(monkeypatch):
    """`claude auth status` is the stock CLI: it may see the subscription token
    it would run on (#2079), unlike every other child."""
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "host-oauth")
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    env = cs._probe_env()
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "host-oauth"
    assert "ADMIN_PASSWORD" not in env


def test_probe_never_opens_credentials_file(fake, monkeypatch, tmp_path):
    """The probe learns everything from the CLI; it opens no file itself."""
    import builtins
    opened = []
    real_open = builtins.open
    monkeypatch.setattr(builtins, "open", lambda *a, **k: opened.append(a[0]) or real_open(*a, **k))
    fake(status_out=json.dumps({"loggedIn": True, "authMethod": "claude.ai"}))
    _probe()
    assert opened == []


def test_probe_home_asks_about_that_folder_only(monkeypatch):
    """A saved sign-in's identity comes from `claude auth status` in its own folder."""
    cli = FakeCli(status_out=json.dumps({"loggedIn": True, "authMethod": "claude.ai",
                                         "email": "second@example.com", "subscriptionType": "max"}))
    folders = []

    def run(argv, env=None):
        folders.append((env or {}).get("CLAUDE_CONFIG_DIR", "<active>"))
        return cli(argv)
    monkeypatch.setattr(cs, "_run", run)
    cs._auth_support.clear()
    cs.invalidate()
    status = cs.probe_home({"CLAUDE_CONFIG_DIR": "/data/claude-logins/0123456789abcdef"},
                           resolver=lambda: "/home/appuser/.local/bin/claude")
    assert status.signed_in is True and status.email == "second@example.com" and status.plan == "max"
    assert set(folders) == {"/data/claude-logins/0123456789abcdef"}
    assert cs.peek() is None  # the shared cache keeps describing the active sign-in
    # This CLI answer names no folder: the status still says which one was read.
    assert status.config_dir == "/data/claude-logins/0123456789abcdef"


def test_probe_home_names_the_stock_folder_not_the_workers(monkeypatch, tmp_path):
    """The default sign-in is read from the home's folder even when the worker's
    own config dir points at another sign-in."""
    cli = FakeCli(status_out=json.dumps({"loggedIn": True, "authMethod": "claude.ai"}))
    monkeypatch.setattr(cs, "_run", lambda argv, env=None: cli(argv))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "another-sign-in"))
    cs._auth_support.clear()
    status = cs.probe_home({}, resolver=lambda: "/home/appuser/.local/bin/claude")
    assert status.config_dir == str(tmp_path / ".claude")


def test_probe_keeps_the_folder_the_cli_names(monkeypatch):
    cli = FakeCli(status_out=json.dumps({"loggedIn": True, "authMethod": "claude.ai",
                                         "configDirectory": "/named/by/cli"}))
    monkeypatch.setattr(cs, "_run", lambda argv, env=None: cli(argv))
    cs._auth_support.clear()
    status = cs.probe_home({"CLAUDE_CONFIG_DIR": "/data/claude-logins/0123456789abcdef"},
                           resolver=lambda: "/home/appuser/.local/bin/claude")
    assert status.config_dir == "/named/by/cli"


def test_probe_names_no_folder_for_a_sign_in_from_the_environment(fake, monkeypatch, tmp_path):
    """The host's token signs the CLI in as one account while the folder on
    disk holds another: the status must not point the resets at that folder."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "host-oauth")
    for answer in ({"loggedIn": True, "authMethod": "oauth_token"},
                   {"loggedIn": True, "authMethod": "claude.ai"},
                   {"loggedIn": True, "authMethod": "claude.ai", "configDirectory": str(tmp_path / ".claude")}):
        fake(status_out=json.dumps(answer))
        status = _probe()
        assert status.signed_in is True and status.config_dir is None


def test_probe_names_no_folder_for_another_sign_in_method(fake, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    fake(status_out=json.dumps({"loggedIn": True, "authMethod": "oauth_token",
                                "configDirectory": str(tmp_path / ".claude")}))
    assert _probe().config_dir is None
    # An older CLI's text answer names no method, so no folder either.
    fake(json_flag=False, status_out="Login method: Claude Max account\nEmail: me@example.com\n")
    assert _probe().config_dir is None
    fake(status_out=json.dumps({"loggedIn": True, "authMethod": "claude.ai"}))
    assert _probe().config_dir == str(tmp_path / ".claude")


@pytest.mark.parametrize("selection", ["legacy", "shared-extra", "shared-default"])
def test_probe_environment_follows_the_active_sign_in(monkeypatch, tmp_path, selection):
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
    assert cs._probe_env().get("CLAUDE_CONFIG_DIR") == (folder if chosen_home else None)
    assert "CLAUDE_CONFIG_DIR" not in cs._probe_env({})


# ─── Plan tier from `claude auth status --text` ─────────────────────────────

_MAX_JSON = json.dumps({"loggedIn": True, "authMethod": "claude.ai", "email": "me@example.com",
                        "subscriptionType": "max"})


def _text(login_method):
    return f"Login method: {login_method}\nOrganization: Me\nEmail: me@example.com\n"


@pytest.mark.parametrize("line,tier", [
    ("Login method: Claude Ultra account", "ultra"),
    ("Login method: Claude Max account", "max"),
    ("  login method:  claude PRO Account  ", "pro"),
    ("Login method: Claude account", None),
    ("Login method: API key", None),
    ("Plan: Claude Ultra account", None),
    ("", None),
])
def test_parse_text_tier(line, tier):
    assert cs.parse_text_tier(f"Claude Code status\n{line}\nEmail: me@example.com") == tier


def test_ultra_tier_replaces_the_json_max(fake):
    """JSON says "max" for Max and Ultra alike; the text form names Ultra."""
    cli = fake(status_out=_MAX_JSON, text_out=_text("Claude Ultra account"))
    status = _probe()
    assert ["auth", "status", "--text"] in cli.calls
    assert status.plan == "ultra"
    assert status.auth_method_label == "Claude account"  # the label stays the method's
    assert status.to_dict()["plan"] == "ultra"


@pytest.mark.parametrize("text_out,text_code", [
    ("Login method: Claude account\n", 0),                    # no tier in the line
    ("something new entirely", 0),                             # another shape
    ("Login method: Claude Ultra account\n", 2),              # the run failed
    (subprocess.TimeoutExpired(["claude"], 15), 0),           # it timed out
    (OSError("gone"), 0),
])
def test_unreadable_text_probe_keeps_the_json_plan(fake, text_out, text_code):
    fake(status_out=_MAX_JSON, text_out=text_out, text_code=text_code)
    status = _probe()
    assert status.plan == "max" and status.signed_in is True and status.error is None


# ─── The version and plan runs are not repeated; the sign-in always is ───────

_JSON, _TEXT = ["auth", "status", "--json"], ["auth", "status", "--text"]


@pytest.fixture
def repeat(fake, tmp_path):
    """Probe one folder again and again; returns the CLI and what each probe launched."""
    program = tmp_path / "claude"
    program.write_text("one")
    cli = fake(version="2.1.280 (Claude Code)", status_out=_MAX_JSON, text_out=_text("Claude Ultra account"))

    def probe():
        cli.calls.clear()
        status = cs.probe_home({"CLAUDE_CONFIG_DIR": str(tmp_path / "login")}, resolver=lambda: str(program))
        return status, list(cli.calls)
    cli.program = program
    first, calls = probe()
    assert first.plan == "ultra" and calls == [["--version"], ["auth", "--help"], _JSON, _TEXT]
    return cli, probe


def test_a_repeated_probe_launches_the_cli_once_and_says_the_same(repeat):
    _, probe = repeat
    status, calls = probe()
    assert calls == [_JSON]
    assert (status.cli_version, status.plan, status.email, status.signed_in) == (
        "2.1.280", "ultra", "me@example.com", True)


def test_a_sign_in_change_is_seen_by_the_very_next_probe(repeat):
    cli, probe = repeat
    cli.status_out = _MAX_JSON.replace("me@example.com", "other@example.com")
    cli.text_out = _text("Claude Max account")
    status, calls = probe()
    # Another account never inherits the previous one's plan name.
    assert (status.email, status.plan) == ("other@example.com", "max") and calls == [_JSON, _TEXT]
    cli.status_out, cli.status_code = json.dumps({"loggedIn": False, "authMethod": "none"}), 1
    status, calls = probe()
    assert (status.signed_in, status.email, status.plan) == (False, None, None) and calls == [_JSON]


def test_a_cli_updated_in_place_is_asked_for_its_version_again(repeat):
    cli, probe = repeat
    cli.program.write_text("two")
    cli.version = "2.1.281 (Claude Code)"
    status, calls = probe()
    assert status.cli_version == "2.1.281" and ["--version"] in calls


@pytest.mark.parametrize("fresh", ["invalidate", "refresh", "age"])
def test_the_plan_and_version_are_asked_again(repeat, monkeypatch, fresh):
    cli, probe = repeat
    if fresh == "invalidate":
        cs.invalidate()
    elif fresh == "refresh":
        monkeypatch.setattr(cs, "probe", lambda resolver: cs.ClaudeCliStatus())
        monkeypatch.setattr(cs, "_cached", None)
        cs.get_status(force=True)
    else:
        now = cs.time.monotonic()
        monkeypatch.setattr(cs.time, "monotonic", lambda: now + cs._DETAILS_MAX_AGE_SECONDS)
    cli.text_out = _text("Claude Pro account")
    status, calls = probe()
    assert status.plan == "pro" and calls == [["--version"], _JSON, _TEXT]

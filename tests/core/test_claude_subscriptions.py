"""Saved Claude subscription sign-ins: one CLI config folder per extra sign-in.

No real CLI, credentials or database: ``claude auth status`` is faked per
folder, the worker-local setting lives in a dict, and every folder is under
``tmp_path``. Nothing here opens a CLI credential file.
"""
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from app.core import claude_auth_mode, claude_cli_login
from app.core import claude_cli_home as home
from app.core import claude_cli_status as cs
from app.core import claude_subscriptions as subs
from app.network.policy import is_shared_setting_key

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink layout")
_real_probe_home = cs.probe_home


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A default CLI folder, an app data root and a fake per-folder CLI."""
    base = tmp_path / "home" / ".claude"
    (base / "projects" / "-repo").mkdir(parents=True)
    (base / "projects" / "-repo" / "chat.jsonl").write_text("{}\n")
    (base / "settings.json").write_text('{"model": "opus"}\n')
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    root = tmp_path / "data" / home.ROOT_NAME
    monkeypatch.setattr(home, "root", lambda: root)

    values = {}
    for name in ("get_system_setting", "get_system_setting_cached"):
        monkeypatch.setattr(subs.database, name, lambda key, *a, **k: values.get(key))
    monkeypatch.setattr(subs.database, "set_system_setting", values.__setitem__)
    def write_choice(key, value, _expected, *, alongside=None):
        if alongside is not None:
            values[alongside[0]] = alongside[1]
        values[key] = value
        return True

    monkeypatch.setattr(subs.database, "get_system_setting_snapshot", lambda key: (
        subs.database.SystemSettingSnapshot(values[key], None) if key in values else None
    ))
    monkeypatch.setattr(subs.database, "set_system_setting_if_unchanged", write_choice)
    monkeypatch.setattr(subs.database, "get_or_create_system_setting", lambda key, factory: values.setdefault(key, factory()))
    monkeypatch.setattr(subs, "setting_key", lambda: "claude_cli_logins:test-worker")
    monkeypatch.setattr(subs, "_verified", {})
    monkeypatch.setattr(subs, "_identity_cache", {})
    monkeypatch.setattr(subs, "_last_pending_probe", 0.0)
    monkeypatch.setattr(subs, "_reap_due", False)

    # Who each folder is signed in as; the default folder is keyed by "".
    signed = {"": "default@example.com"}
    probed, ran = [], []

    def probe_home(home_env, resolver=None):
        folder = home_env.get("CLAUDE_CONFIG_DIR", "")
        probed.append(folder)
        email = signed.get(folder)
        return cs.ClaudeCliStatus(installed=True, signed_in=bool(email), email=email,
                                  auth_method="claude.ai", org_id="fixture-org" if email else None,
                                  plan="max" if email else None, checked_at=subs.time.time(),
                                  reported_dir=folder or str(base), binary_path=str(tmp_path / "home" / "claude"))

    def run_home(args, home_env):
        ran.append((args, dict(home_env)))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(cs, "probe_home", probe_home)
    monkeypatch.setattr(cs, "run_home", run_home)
    monkeypatch.setattr(cs, "announce_account_change", lambda: None)
    monkeypatch.setattr(claude_cli_login, "terminal_supported", lambda: False)
    return SimpleNamespace(base=base, root=root, values=values, signed=signed, probed=probed, ran=ran)


def _finish_pending(world, email):
    """The owner completes `claude auth login` in the pending folder."""
    pending = subs._load()["pending"]
    world.signed[str(home.account_dir(pending["id"]))] = email
    subs._last_pending_probe = 0.0
    return pending["id"]


def _add(world, email):
    login = subs.start_login()
    account_id = _finish_pending(world, email)
    assert login["id"] == account_id
    subs.payload()
    subs.change(account_id, "activate")
    return account_id


def test_synced_selection_resolves_to_a_different_local_folder(world):
    from app.core.environment import ProviderTurnRefused, inject_claude_code_auth

    origin_id = _add(world, "paid@example.com")
    selection = world.values[claude_auth_mode.SELECTION_SETTING]
    assert is_shared_setting_key(subs.SELECTION_SETTING)
    assert origin_id not in selection and "paid@" not in selection

    # The same subscription on the peer is installed with a different local id.
    peer_folder = "0123456789abcdef"
    home.ensure(peer_folder)
    peer_path = str(world.root / peer_folder)
    world.signed[peer_path] = "PAID@example.com"
    subs._save({**subs._empty(), "accounts": [{"id": peer_folder, "kind": subs.KIND_SAVED}]})
    before = claude_auth_mode.spawn_fingerprint()
    env = inject_claude_code_auth({"ANTHROPIC_API_KEY": "other-key", "CLAUDE_CODE_OAUTH_TOKEN": "other-sub"})
    assert env["CLAUDE_CONFIG_DIR"] == peer_path
    assert "ANTHROPIC_API_KEY" not in env and "CLAUDE_CODE_OAUTH_TOKEN" not in env

    # A cached positive status must not authorize a launch after this folder
    # is signed into another identity. The default is signed in, too.
    world.signed[peer_path] = "different@example.com"
    assert claude_auth_mode.spawn_fingerprint() != before
    with pytest.raises(ProviderTurnRefused, match="selected Claude subscription"):
        inject_claude_code_auth({})


def test_subscription_mode_arriving_before_its_selection_refuses_default(world):
    from app.core.environment import ProviderTurnRefused, inject_claude_code_auth

    world.values[claude_auth_mode.SELECTION_SETTING] = '{"mode":"subscription"}'
    with pytest.raises(ProviderTurnRefused, match="selected Claude subscription"):
        inject_claude_code_auth({})
    assert cs.probe().signed_in is False


# ─── Folder layout ───────────────────────────────────────────────────────────

def test_delayed_login_does_not_override_same_account_reselect(world):
    alpha = _add(world, "alpha@example.com")
    subs.start_login()
    beta = json.loads(world.values[subs.setting_key()])["pending"]["id"]
    world.signed[str(world.root / beta)] = "beta@example.com"
    subs.change(alpha, "activate")
    subs._last_pending_probe = 0.0
    rows = subs.payload()["subscription"]
    assert [(row["id"], row["active"]) for row in rows] == [(alpha, True), (beta, False)]


def test_verified_default_recovers_first_sign_in_even_without_saved_folder_support(world, monkeypatch):
    world.signed.clear()
    claude_auth_mode.set_mode("off")
    claude_auth_mode.set_mode("subscription")
    assert subs.shared_target() == subs.UNRESOLVED
    monkeypatch.setattr(home, "platform_support", lambda: (False, "macOS"))
    world.signed[""] = "owner@example.com"
    cs.invalidate()
    assert not cs.probe().signed_in  # an arbitrary peer default cannot claim it
    claude_auth_mode.set_mode("subscription")
    assert subs.shared_target() == subs.UNRESOLVED
    subs.select_default()
    assert cs.probe().email == "owner@example.com"
    row = world.values[claude_auth_mode.SELECTION_SETTING]
    assert "owner@example.com" not in row and "fixture-org" not in row
    subs.invalidate_identity()
    assert cs.probe().email == "owner@example.com"  # persisted binding, cold cache


def test_refresh_rechecks_cached_negative_candidates(world):
    target = subs._binding(cs.probe_home({}))
    world.signed.pop("")
    with pytest.raises(subs.SubscriptionError):
        subs.shared_home(target)
    world.signed[""] = "default@example.com"
    assert subs.shared_home(target, force=True)[0] is None


def test_legacy_model_refresh_rejects_deleted_extra_after_stock_reprobe(world, monkeypatch, tmp_path):
    from app.core import claude_cli_models as models
    from scripts.devloop import fake_claude

    account = _add(world, "alpha@devloop.invalid")
    # An upgraded worker has the old local selection but no shared binding.
    del world.values[claude_auth_mode.SELECTION_SETTING]
    assert subs.shared_target() is None and subs._legacy_home_id() == account
    extra = home.account_dir(account)
    for folder in (world.base, extra):
        (folder / "devloop-account.txt").write_text("alpha")
    binary = str(fake_claude.install(tmp_path) / "claude")
    monkeypatch.setattr(cs, "_default_resolver", lambda: binary)
    for attr in ("_cached", "_cached_at", "_last_account"):
        monkeypatch.setattr(cs, attr, getattr(cs, attr))
    monkeypatch.setattr(models, "subscription_mode", lambda: True)
    path = tmp_path / "claude-cli-models.json"
    monkeypatch.setattr(models, "_path", lambda: path)
    handshake = models._handshake

    def delete_and_reprobe(binary, env):
        launched = cs.peek()
        assert launched.signed_in and launched.selected_home is None
        assert env["CLAUDE_CONFIG_DIR"] == str(extra)
        # Obtain a real fake-CLI reply in the extra folder, but don't let it
        # reach store() until the owner deletes that login and status refreshes.
        reply = handshake(binary, env)
        subs.change(account, "delete")
        assert not extra.exists() and cs.peek() is None
        assert subs.legacy_home_env() == {}
        stock = cs.get_status(force=True)
        assert stock.signed_in and stock.selected_home is None and stock is not launched
        assert (stock.email, stock.org_name, stock.org_id) == (launched.email, launched.org_name, launched.org_id)
        return reply

    monkeypatch.setattr(models, "_handshake", delete_and_reprobe)
    with pytest.raises(RuntimeError, match="sign-in changed"):
        models.refresh()
    assert models.peek() is None and not path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("default", [True, False])
async def test_fake_cli_turns_and_model_refresh_use_the_verified_folder(world, monkeypatch, tmp_path, default):
    import asyncio

    from fluid.engine.delegated import DelegatedLoop
    from fluid.events import UserTurn
    from fluid.store.base import MemoryStore
    from scripts.devloop import fake_claude
    from scripts.devloop.fake_claude.cli import FAKE_ORG

    from app.core import claude_cli_models
    from app.core.environment import ProviderTurnRefused, inject_claude_code_auth

    account_id = None if default else _add(world, "alpha@devloop.invalid")
    folder = world.base if default else world.root / account_id
    conflict = tmp_path / "conflicting-worker-folder"
    conflict.mkdir()
    (conflict / "devloop-account.txt").write_text("wrong-worker")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(conflict))
    monkeypatch.setenv("claude_config_dir", str(conflict))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "fixture-host-oauth")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://fixture.invalid")
    binary = str(fake_claude.install(tmp_path) / "claude")
    monkeypatch.setattr(cs, "_default_resolver", lambda: binary)
    monkeypatch.setattr(cs, "probe_home", _real_probe_home)
    monkeypatch.setattr(cs, "_cached", None)
    monkeypatch.setattr(cs, "_cached_at", 0.0)
    monkeypatch.setattr(claude_cli_models, "_loaded", True)
    monkeypatch.setattr(claude_cli_models, "_snapshot", None)
    monkeypatch.setattr(claude_cli_models, "_path", lambda: None)
    monkeypatch.setattr(claude_cli_models, "refresh_soon", lambda: None)
    marker = folder / "devloop-account.txt"
    marker.write_text("alpha")
    if default:
        subs.select_default()
    else:
        subs.change(account_id, "activate")  # bind the actual fake CLI's org, not the stub's
    marker.write_text("")
    assert cs.get_status(force=True).signed_in is False
    with pytest.raises(ProviderTurnRefused, match="selected Claude subscription"):
        inject_claude_code_auth({})
    marker.write_text("alpha")  # external login, without invalidating the negative cache
    assert cs.get_status().signed_in is False
    snapshot = claude_cli_models.refresh()
    assert snapshot["account"] == claude_cli_models.account_key("alpha@devloop.invalid", FAKE_ORG)
    assert claude_cli_models.catalog() == snapshot

    overlay = inject_claude_code_auth({"claude_config_dir": str(conflict), "HOME": str(conflict)})
    loop = DelegatedLoop(store=MemoryStore(), model="sonnet", claude_path=binary,
                         cwd=str(tmp_path), env=overlay)
    try:
        child = loop._child_env()
        assert child.get("CLAUDE_CONFIG_DIR") == (None if default else str(folder))
        assert "claude_config_dir" not in child
        for prompt in ("fresh B turn", "warm B turn"):
            await loop.submit(UserTurn(content=prompt))
            await asyncio.wait_for(loop.wait_turn(), timeout=12)
    finally:
        await loop.aclose()

    turns = [event for line in fake_claude.log_path(tmp_path).read_text().splitlines()
             if (event := json.loads(line))["kind"] == "turn"]
    assert [turn["prompt"] for turn in turns] == ["fresh B turn", "warm B turn"]
    assert turns[0]["pid"] == turns[1]["pid"]
    assert all(turn["subscription_email"] == "alpha@devloop.invalid" and not turn["auth_env"]
               for turn in turns)


def test_folder_links_shared_state_back_to_the_default_folder(world):
    account_id = "0123456789abcdef"
    report = home.ensure(account_id)
    folder = world.root / account_id
    assert report["exists"] and report["shared"]["projects"] and report["shared"]["settings.json"]
    assert os.path.islink(folder / "projects") and os.path.islink(folder / "settings.json")
    # Transcripts and settings resolve to the shared ones; a write through the
    # link lands in the default folder.
    assert (folder / "projects" / "-repo" / "chat.jsonl").read_text() == "{}\n"
    (folder / "projects" / "-repo" / "new.jsonl").write_text("x")
    assert (world.base / "projects" / "-repo" / "new.jsonl").exists()
    assert (folder / "settings.json").read_text() == '{"model": "opus"}\n'
    # Missing shared folders are created in the default folder (no fork later).
    assert (world.base / "agents").is_dir() and os.path.islink(folder / "agents")
    # Absent optional files are not linked yet; nothing else is created.
    assert not os.path.lexists(folder / "CLAUDE.md")
    assert not os.path.lexists(folder / ".claude.json")
    assert home.ensure(account_id) == report  # idempotent
    assert home.intact(account_id)
    assert home.env_for(None) == {}
    assert home.env_for(account_id) == {"CLAUDE_CONFIG_DIR": str(folder)}


def test_windows_without_file_symlinks_keeps_its_own_settings(world, monkeypatch):
    """No copy or hard link that could silently diverge: the file is reported unshared."""
    real_symlink = os.symlink
    monkeypatch.setattr(home.sys, "platform", "win32")
    # Stands in for a junction; the file symlink below is what Windows refuses.
    monkeypatch.setattr(home, "_make_dir_link", lambda link, target: real_symlink(target, link, True))

    def symlink(src, dst, target_is_directory=False):
        if not target_is_directory:
            raise OSError("A required privilege is not held by the client")
        return real_symlink(src, dst, target_is_directory=True)
    monkeypatch.setattr(home.os, "symlink", symlink)
    report = home.ensure("0123456789abcdef")
    folder = world.root / "0123456789abcdef"
    assert report["shared"]["projects"] is True
    assert report["shared"]["settings.json"] is False
    assert not os.path.lexists(folder / "settings.json")


def test_remove_never_follows_links(world, tmp_path):
    account_id = "0123456789abcdef"
    home.ensure(account_id)
    folder = world.root / account_id
    (folder / ".claude.json").write_text("{}")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    (folder / "nested").mkdir()
    os.symlink(outside, folder / "nested" / "escape", target_is_directory=True)
    home.remove(account_id)
    assert not os.path.lexists(folder)
    assert (world.base / "projects" / "-repo" / "chat.jsonl").exists()
    assert (world.base / "settings.json").exists()
    assert (outside / "keep.txt").read_text() == "keep"
    for bad in ("../x", "", "ABCDEF0123456789", "0123456789abcdef/.."):
        with pytest.raises(home.HomeError):
            home.remove(bad)


def test_remove_refuses_a_linked_root_and_a_linked_folder_is_only_unlinked(world, tmp_path):
    account_id = "0123456789abcdef"
    world.root.mkdir(parents=True)
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "data.txt").write_text("keep")
    os.symlink(victim, world.root / account_id, target_is_directory=True)
    with pytest.raises(home.HomeError):
        home.ensure(account_id)
    home.remove(account_id)
    assert not os.path.lexists(world.root / account_id)
    assert (victim / "data.txt").read_text() == "keep"


# ─── Saving, switching, deleting ─────────────────────────────────────────────

def test_add_another_saves_to_a_fresh_folder_without_switching(world):
    login = subs.start_login()
    folder = str(world.root / login["id"])
    assert login["terminal"] is False and login["env"] == {"CLAUDE_CONFIG_DIR": folder}
    assert folder in login["commands"]["powershell"] and folder in login["commands"]["posix"]
    assert home.intact(login["id"])
    waiting = subs.payload()
    assert waiting["login_pending"] and waiting["subscription"] == [] and waiting["default_in_use"]
    assert subs.active_home_env() == {}

    _finish_pending(world, "second@example.com")
    done = subs.payload()
    assert done["login_pending"] is False and done["login"] is None
    [row] = done["subscription"]
    assert row["kind"] == "saved" and not row["active"] and row["email"] == "second@example.com"
    assert row["plan"] == "max" and row["label"] == "second@example.com"
    assert done["default_in_use"] is True and done["recovery_required"] is False
    assert subs.active_home_env() == {}
    assert subs._reap_due is False
    assert set(world.probed) == {folder}
    subs.change(login["id"], "activate")
    assert subs.active_home_env() == {"CLAUDE_CONFIG_DIR": folder}
    assert subs._reap_due is True


def test_every_claude_spawn_gets_the_active_folder(world, monkeypatch):
    default_fingerprint = claude_auth_mode.spawn_fingerprint()
    account_id = _add(world, "second@example.com")
    folder = str(world.root / account_id)
    expected = {"CLAUDE_CONFIG_DIR": folder}

    from app.core import claude_cli_install
    from app.core.environment import inject_claude_code_auth
    assert inject_claude_code_auth({})["CLAUDE_CONFIG_DIR"] == folder
    # A non-Anthropic provider owns its spawn env; the folder is not forced on it.
    assert "CLAUDE_CONFIG_DIR" not in inject_claude_code_auth({}, "provider-1")
    assert cs._probe_env()["CLAUDE_CONFIG_DIR"] == folder
    assert claude_cli_login._login_env()["CLAUDE_CONFIG_DIR"] == folder
    assert "CLAUDE_CONFIG_DIR" not in claude_cli_login._login_env({})  # explicit default folder
    assert claude_cli_install._installer_env()["CLAUDE_CONFIG_DIR"] == folder
    assert subs.apply_cli_home({"PATH": "/bin"}) == {"PATH": "/bin", **expected}
    assert claude_auth_mode.spawn_fingerprint() != default_fingerprint

    # `claude auth logout` signs out the active folder only.
    from app.core.auth import AuthService
    calls = []
    monkeypatch.setattr(cs, "get_status", lambda *a, **k: cs.ClaudeCliStatus(
        installed=True, signed_in=True, binary_path="/usr/bin/claude"))
    monkeypatch.setattr("app.core.auth.subprocess.run",
                        lambda argv, **kw: calls.append(kw["env"]) or subprocess.CompletedProcess(argv, 0, "", ""))
    assert AuthService().claude_logout()["success"] is True
    assert calls[0]["CLAUDE_CONFIG_DIR"] == folder

    # Back on the default folder, spawns inherit the worker's own setting.
    default_id = subs.save_current("Personal")
    subs.change(default_id, "activate")
    assert "CLAUDE_CONFIG_DIR" not in inject_claude_code_auth({})
    assert "CLAUDE_CONFIG_DIR" not in cs._probe_env()
    assert subs.fingerprint_part()[0].endswith(":default")
    assert claude_auth_mode.spawn_fingerprint() != default_fingerprint


def test_transcripts_are_shared_across_sign_ins(world):
    from app.core import cli_sessions
    from app.core.config import settings
    from app.core.provider import fluid_transcript

    account_id = _add(world, "second@example.com")
    env = subs.active_home_env()
    account_root = fluid_transcript.cli_projects_root(env)
    assert account_root == world.root / account_id / "projects"
    assert account_root.resolve() == (world.base / "projects").resolve()
    (account_root / "-repo" / "after-switch.jsonl").write_text("{}\n")
    if settings.claude_projects_dir is None:
        assert (cli_sessions._projects() / "-repo" / "after-switch.jsonl").exists()
    assert (world.base / "projects" / "-repo" / "after-switch.jsonl").exists()


def test_payload_refreshes_expired_credentials_and_invalidates_on_relogin(world, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(subs.time, "monotonic", lambda: now[0])
    account_id = _add(world, "saved@example.com")
    folder = str(world.root / account_id)
    assert subs.payload()["subscription"][0]["needs_sign_in"] is False
    world.signed.pop(folder)
    now[0] += subs._VERIFY_INTERVAL_SECONDS + 1
    row = subs.payload()["subscription"][0]
    assert row["needs_sign_in"] is True
    assert row["signed_in"] is False
    assert subs.payload()["recovery_required"] is True
    world.signed[folder] = "saved@example.com"
    subs.invalidate_identity()
    assert subs.payload()["subscription"][0]["needs_sign_in"] is False


@pytest.mark.parametrize("signed_in", [False, True])
@pytest.mark.parametrize("active", [False, True])
def test_indeterminate_identity_keeps_last_readable_authentication(world, monkeypatch, signed_in, active):
    account_id = _add(world, "saved@example.com")
    if not signed_in:
        world.signed.pop(str(world.root / account_id))
    monkeypatch.setattr(subs.time, "time", lambda: 123.0)
    # Produce the stored auth state through an actual listing probe, without
    # trying to select an account known to be signed out.
    subs.invalidate_identity()
    subs.payload()
    if not active:
        _add(world, "other@example.com")
    subs.invalidate_identity()
    monkeypatch.setattr(subs, "_probe", lambda _: cs.ClaudeCliStatus(
        installed=True, signed_in=None, error="timeout"))

    listing = subs.payload()
    row = next(row for row in listing["subscription"] if row["id"] == account_id)
    assert row["signed_in"] is signed_in
    assert row["needs_sign_in"] is (not signed_in)
    assert row["checked_at"] == 123.0
    assert row["email"] == "saved@example.com"
    # Neither an unreadable active sign-in nor a signed-out one can authorize
    # a turn. The last determinate result remains visible on the saved row.
    assert listing["recovery_required"] is True


@pytest.mark.parametrize("reader", ["payload", "activate", "save_current", "pending_poll", "pending_cancel"])
def test_login_completion_rejects_an_inflight_identity_probe(world, monkeypatch, reader):
    if reader.startswith("pending_"):
        account_id = subs.start_login()["id"]
    elif reader == "save_current":
        account_id = None
    else:
        account_id = _add(world, "before@example.com")
    subs.invalidate_identity()
    probe_started, release_probe = Event(), Event()
    probes = []

    def probe(_):
        probes.append(1)
        if len(probes) == 1:
            probe_started.set()
            assert release_probe.wait(5), "the old identity probe was not released"
            email = "before@example.com"
        else:
            email = "after@example.com"
        return cs.ClaudeCliStatus(installed=True, signed_in=True, email=email,
                                  auth_method="claude.ai", org_id="fixture-org")

    monkeypatch.setattr(subs, "_probe", probe)
    # Complete the real terminal reader path while the listing/activation holds
    # the subscription lock. The terminal must not acquire that lock to invalidate.
    terminal = claude_cli_login.LoginTerminal()
    terminal._proc = SimpleNamespace(take_output=lambda: b"", running=False,
                                     wait=lambda _: None, exit_code=0)

    def read_identity():
        with subs._lock:
            if reader in ("payload", "pending_poll"):
                return subs.payload()
            if reader == "save_current":
                return subs.save_current()
            if reader == "pending_cancel":
                return subs.cancel_login()
            return subs.change(account_id, "activate")

    with ThreadPoolExecutor(max_workers=2) as pool:
        inflight = pool.submit(read_identity)
        try:
            assert probe_started.wait(5), "the old identity probe did not start"
            completed = pool.submit(terminal.read)
            assert completed.result(timeout=5)["succeeded"] is True
        finally:
            release_probe.set()
        result = inflight.result(timeout=5)
        if reader in ("payload", "pending_poll"):
            assert result["subscription"][0]["email"] == "after@example.com"

    row = subs.payload()["subscription"][0]
    assert row["email"] == "after@example.com"
    if reader in ("save_current", "pending_poll", "pending_cancel"):
        # New accounts must derive their labels from the guarded result too.
        assert row["label"] == "after@example.com"
        assert subs._load()["accounts"][0]["email"] == "after@example.com"
    assert subs._identity_cache[account_id][1].email == "after@example.com"
    # Activation/adoption invalidate the selected folder again; a listing with
    # no matching sign-in also probes the default rather than trusting it.
    assert len(probes) >= 2


def test_inactive_saved_login_commands_never_switch_accounts(world):
    first = _add(world, "first@example.com")
    second = _add(world, "second@example.com")
    before = subs._load()
    login = subs.sign_in_commands(first)["login"]
    assert login["terminal"] is False
    assert login["env"] == {"CLAUDE_CONFIG_DIR": str(world.root / first)}
    assert "claude auth login" in login["commands"]["posix"]
    assert subs._load() == before and before["active_id"] == second
    with pytest.raises(subs.SubscriptionError) as missing:
        subs.sign_in_commands("../outside")
    assert missing.value.status == 404


def test_failed_folder_deletion_is_retried_at_startup(world, monkeypatch):
    account_id = _add(world, "saved@example.com")
    real_remove = home.remove
    monkeypatch.setattr(home, "remove", lambda _: (_ for _ in ()).throw(PermissionError("locked")))
    with pytest.raises(subs.SubscriptionError, match="could not be deleted"):
        subs.change(account_id, "delete")
    assert not subs._load()["accounts"]
    assert subs._load()["cleanup"] == [account_id]
    monkeypatch.setattr(home, "remove", real_remove)
    subs.repair_on_startup()
    assert not (world.root / account_id).exists()
    assert subs._load()["cleanup"] == []
    assert (world.base / "projects" / "-repo" / "chat.jsonl").exists()


def test_one_active_at_a_time_and_delete_rules(world):
    default_id = subs.save_current("Personal")
    listing = subs.payload()
    assert [(r["id"], r["kind"], r["active"]) for r in listing["subscription"]] == [
        (default_id, "default", True)]
    first = _add(world, "first@example.com")
    second = _add(world, "second@example.com")
    rows = {r["id"]: r["active"] for r in subs.payload()["subscription"]}
    assert rows == {default_id: False, first: False, second: True}

    subs.change(first, "activate")
    rows = {r["id"]: r["active"] for r in subs.payload()["subscription"]}
    assert rows == {default_id: False, first: True, second: False}
    subs.change(first, "rename", "Work")
    assert next(r for r in subs.payload()["subscription"] if r["id"] == first)["label"] == "Work"

    # Deleting the local sign-in removes its folder, but does not change the
    # owner's selection on peers or let this worker bill a different account.
    first_folder = world.root / first
    subs.change(first, "delete")
    assert world.ran == [(["auth", "logout"], {"CLAUDE_CONFIG_DIR": str(first_folder)})]
    assert not os.path.lexists(first_folder)
    after = subs.payload()
    assert after["default_in_use"] is False and after["recovery_required"] is True
    rows = {r["id"]: r["active"] for r in after["subscription"]}
    assert rows == {default_id: False, second: False}
    with pytest.raises(subs.SubscriptionError, match="selected Claude subscription"):
        subs.active_home_env()

    # Forgetting the default entry never signs the CLI out or touches its folder.
    subs.change(default_id, "delete")
    assert len(world.ran) == 1
    assert (world.base / "settings.json").exists() and (world.base / "projects").is_dir()
    assert [r["id"] for r in subs.payload()["subscription"]] == [second]

    with pytest.raises(subs.SubscriptionError) as missing:
        subs.change("feedfacefeedface", "activate")
    assert missing.value.status == 404


def test_save_current_needs_a_signed_in_default(world):
    world.signed.pop("")
    with pytest.raises(subs.SubscriptionError) as exc:
        subs.save_current()
    assert exc.value.code == "not_signed_in"


def test_in_app_terminal_login_targets_the_new_folder(world, monkeypatch):
    started, cancelled = [], []
    run = {"running": True, "succeeded": None}

    class Terminal:
        def start(self, binary=None, *, home_env=None, tag=None):
            started.append((home_env, tag))
            return run

        def read_for(self, tag):
            return dict(run) if started and tag == started[-1][1] else None

        def cancel_for(self, tag):
            cancelled.append(tag)

    monkeypatch.setattr(claude_cli_login, "terminal_supported", lambda: True)
    monkeypatch.setattr(claude_cli_login, "login_terminal", Terminal())
    login = subs.start_login()
    folder = str(world.root / login["id"])
    assert started == [({"CLAUDE_CONFIG_DIR": folder}, "add-subscription:" + login["id"])]
    assert login["terminal"] is True and login["commands"] is None and login["status"] == "running"
    _finish_pending(world, "second@example.com")
    assert subs.payload()["login_pending"] is True  # still running: not probed yet
    run.update(running=False, succeeded=True)
    done = subs.payload()
    assert done["login_pending"] is False and not done["subscription"][0]["active"]
    assert subs.active_home_env() == {}

    # A failed run is reported and can be cancelled, which cleans up.
    run.update(running=False, succeeded=False)
    login = subs.start_login()
    subs._last_pending_probe = 0.0
    assert subs.payload()["login"]["status"] == "failed"
    subs.cancel_login()
    assert cancelled == ["add-subscription:" + login["id"]]
    assert not os.path.lexists(world.root / login["id"])


def test_pending_login_whose_run_is_gone_fails_and_cancel_cleans_up(world, monkeypatch):
    """The tagged run was stopped elsewhere: the pending sign-in must not wait forever."""
    run = {"state": {"running": True, "succeeded": None}}

    class Terminal:
        def start(self, binary=None, *, home_env=None, tag=None):
            return run["state"]

        def read_for(self, tag):
            return None if run["state"] is None else dict(run["state"])

        def cancel_for(self, tag):
            pass

    monkeypatch.setattr(claude_cli_login, "terminal_supported", lambda: True)
    monkeypatch.setattr(claude_cli_login, "login_terminal", Terminal())
    login = subs.start_login()
    assert subs.payload()["login"]["status"] == "running"
    run["state"] = None  # e.g. the regular view's Stop reset the terminal
    subs._last_pending_probe = 0.0
    listing = subs.payload()
    assert listing["login"]["status"] == "failed" and listing["login"]["error"]
    subs.cancel_login()
    assert not os.path.lexists(world.root / login["id"])
    assert subs.payload()["login_pending"] is False


def test_cancel_keeps_a_sign_in_that_already_finished(world):
    """The CLI finished before the poll adopted it: cancel saves it instead of deleting it."""
    login = subs.start_login()
    folder = world.root / login["id"]
    world.signed[str(folder)] = "late@example.com"
    # The 3 s poll has not run since the sign-in finished.
    subs._last_pending_probe = float("inf")
    assert subs.payload()["login_pending"] is True
    assert subs.cancel_login() == login["id"]
    assert folder.is_dir() and home.intact(login["id"])
    listing = subs.payload()
    assert listing["login_pending"] is False
    [row] = listing["subscription"]
    assert row["id"] == login["id"] and not row["active"] and row["email"] == "late@example.com"
    assert subs.active_home_env() == {}
    assert subs._reap_due is False
    # With nothing pending, cancel is a no-op.
    assert subs.cancel_login() is None


def test_commands_quote_a_data_dir_with_an_apostrophe(world, tmp_path, monkeypatch):
    root = tmp_path / "Bob's data" / home.ROOT_NAME
    monkeypatch.setattr(home, "root", lambda: root)
    login = subs.start_login()
    folder = str(root / login["id"])
    commands = login["commands"]
    quoted = folder.replace("'", "''")
    assert commands["powershell"] == f"$env:CLAUDE_CONFIG_DIR='{quoted}'; claude auth login"
    assert commands["cmd"] == f'set "CLAUDE_CONFIG_DIR={folder}" && claude auth login'
    # A real POSIX shell gets exactly the folder back.
    probe = commands["posix"].replace("claude auth login", "printenv CLAUDE_CONFIG_DIR")
    out = subprocess.run(["sh", "-c", probe], capture_output=True, text=True, check=True).stdout
    assert out.rstrip("\n") == folder
    # PowerShell's typographic quotes are single quotes too; cmd cannot quote % or ".
    assert subs._quote_powershell("a\u2019b") == "'a\u2019\u2019b'"
    for bad in ('/data/50%/x', '/data/a"b', '/data/a!b'):
        assert subs._cmd_command(bad) is None


def test_delete_drops_the_entry_before_removing_its_folder(world, monkeypatch):
    """A spawn during or after a delete never recreates the deleted folder."""
    account_id = _add(world, "second@example.com")
    folder = world.root / account_id
    seen = []

    def run_home(args, home_env):
        # The folder is still there, but the list already excludes it. Do not
        # race deletion by reusing it or by falling back to another account.
        with pytest.raises(subs.SubscriptionError, match="selected Claude subscription"):
            subs.active_home_env()
        seen.append((account_id in [a["id"] for a in subs._load()["accounts"]],
                     subs._load()["active_id"]))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(cs, "run_home", run_home)
    subs.change(account_id, "delete")
    assert seen == [(False, None)]
    assert not os.path.lexists(folder)
    with pytest.raises(subs.SubscriptionError, match="selected Claude subscription"):
        subs.active_home_env()
    assert not os.path.lexists(folder)


def test_claude_off_mode_does_not_point_spawns_at_a_saved_folder(world, monkeypatch):
    from app.core.environment import inject_claude_code_auth
    _add(world, "second@example.com")
    assert "CLAUDE_CONFIG_DIR" in inject_claude_code_auth({})
    world.values[claude_auth_mode.setting_key()] = claude_auth_mode.MODE_OFF
    assert "CLAUDE_CONFIG_DIR" not in inject_claude_code_auth({})


def test_missing_selected_folder_blocks_spawns_and_can_be_repaired_by_sign_in(world):
    account_id = _add(world, "second@example.com")
    folder = world.root / account_id
    home.remove(account_id)
    world.signed.pop(str(folder))
    subs._verified.clear()
    with pytest.raises(subs.SubscriptionError, match="selected Claude subscription"):
        subs.active_home_env()
    assert not folder.exists()
    subs.sign_in_commands(account_id)
    assert home.intact(account_id)
    with pytest.raises(subs.SubscriptionError, match="selected Claude subscription"):
        subs.active_home_env()
    listing = subs.payload()
    assert listing["recovery_required"] is True
    assert listing["subscription"][0]["needs_sign_in"] is True


def test_list_is_worker_local_and_never_synced(world):
    assert not is_shared_setting_key("claude_cli_logins:any-worker")
    assert not is_shared_setting_key("claude_cli_logins")
    _add(world, "second@example.com")
    assert set(world.values) == {"claude_cli_logins:test-worker", claude_auth_mode.SELECTION_SETTING}
    stored = world.values["claude_cli_logins:test-worker"]
    assert "CLAUDE_CONFIG_DIR" not in stored and "token" not in stored.lower()


def test_macos_reports_unavailable_and_can_only_match_the_default(world, monkeypatch):
    _add(world, "second@example.com")
    monkeypatch.setattr(home.sys, "platform", "darwin")
    support = subs.support()
    assert support["supported"] is False
    assert "unofficial" not in support["reason"].lower() and "unsupported" not in support["reason"].lower()
    with pytest.raises(subs.SubscriptionError, match="selected Claude subscription"):
        subs.active_home_env()
    world.signed[""] = "second@example.com"
    subs.invalidate_identity()
    assert subs.active_home_env() == {}
    with pytest.raises(subs.SubscriptionError) as exc:
        subs.start_login()
    assert exc.value.status == 501 and exc.value.code == "unsupported"


@pytest.mark.asyncio
async def test_switch_evicts_only_idle_sessions_on_the_old_sign_in(world, monkeypatch):
    from app.core import session_pool

    pool = session_pool.SessionPool(max_size=4)
    current = claude_auth_mode.spawn_fingerprint()

    def state(fingerprint, busy=False):
        return SimpleNamespace(connect_options=SimpleNamespace(aih_claude_auth_fingerprint=fingerprint),
                               busy=busy)
    pool._pool.update({"old-idle": state("old"), "old-busy": state("old", True),
                       "current": state(current), "provider": state(None)})
    monkeypatch.setattr(pool, "_is_busy", lambda sid, st: st.busy)
    evicted = []

    async def do_evict(sid, st, reason="evicted"):
        evicted.append((sid, reason))
        pool._pool.pop(sid)
        return sid
    monkeypatch.setattr(pool, "_do_evict", do_evict)
    monkeypatch.setattr(session_pool, "get_session_pool", lambda: pool)

    assert await subs.reap_idle_pooled_clis() == 0  # nothing switched yet
    subs._reap_due = True
    assert await subs.reap_idle_pooled_clis() == 1
    assert evicted == [("old-idle", "claude_auth")]
    assert set(pool._pool) == {"old-busy", "current", "provider"}


# ─── One sign-in check per turn start ────────────────────────────────────────

@pytest.fixture
def turn(world, monkeypatch, tmp_path):
    """A selected extra sign-in, and the steps of one turn start around its single check."""
    from app.core import credential_gate
    from app.core.environment import inject_claude_code_auth

    monkeypatch.setattr(cs, "_cached", None)
    monkeypatch.setattr(cs, "_cached_at", 0.0)
    monkeypatch.setattr(cs, "_last_account", None)
    monkeypatch.setattr(subs.sys, "platform", "linux")
    monkeypatch.chdir(tmp_path)  # this checkout may be a linked worktree, where nothing is proven
    program = tmp_path / "home" / "claude"
    program.write_text("v1")
    monkeypatch.setattr(cs, "_default_resolver", lambda: str(program))
    account = _add(world, "paid@example.com")
    folder = world.root / account
    (folder / ".claude.json").write_text("paid")
    (folder / "login-store").write_text("token-1")
    world.probed.clear()

    def build():
        fingerprint, check = claude_auth_mode.spawn_identity()
        return SimpleNamespace(aih_claude_auth_fingerprint=fingerprint, aih_claude_sign_in=check)

    return SimpleNamespace(
        world=world, account=account, folder=folder, build=build, program=program,
        gate=lambda options: credential_gate.turn_refusal("delegated", options),
        launch=lambda options: inject_claude_code_auth({}, sign_in=options.aih_claude_sign_in),
        asked=lambda: len(world.probed),
    )


@pytest.mark.real_agent_gate
def test_a_turn_start_asks_the_cli_once_and_the_next_turn_asks_again(turn):
    options = turn.build()
    assert turn.gate(options) is None
    assert turn.launch(options)["CLAUDE_CONFIG_DIR"] == str(turn.folder)
    assert turn.asked() == 1
    # The answer took the place of the probe the gate was due, so status readers do not ask either.
    assert cs.get_status().email == "paid@example.com" and turn.asked() == 1
    assert cs.peek().selected_home == (subs.shared_target(), turn.account)

    # Nothing is carried over: an unchanged sign-in is still asked about.
    again = turn.build()
    assert again.aih_claude_auth_fingerprint == options.aih_claude_auth_fingerprint and turn.asked() == 2


def test_two_turns_starting_at_once_each_use_their_own_check(turn):
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(lambda _: turn.build(), range(2))
    assert first.aih_claude_sign_in is not second.aih_claude_sign_in
    assert [turn.launch(o)["CLAUDE_CONFIG_DIR"] for o in (first, second)] == [str(turn.folder)] * 2
    assert turn.asked() == 2


def _replace_file(path, text):
    """How the CLI writes: a new file renamed over the old one."""
    fresh = path.with_name(path.name + ".tmp")
    fresh.write_text(text)
    os.replace(fresh, path)


def _login_elsewhere(turn, monkeypatch):
    _replace_file(turn.folder / ".claude.json", "free")
    turn.world.signed[str(turn.folder)] = "free@example.com"


def _login_elsewhere_in_place_with_an_older_time(turn, monkeypatch):
    # Same length, same file, and a clock that went backwards.
    path = turn.folder / ".claude.json"
    before = path.stat()
    path.write_text("free")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert (path.stat().st_size, path.stat().st_mtime_ns, path.stat().st_ino) == (
        before.st_size, before.st_mtime_ns, before.st_ino)
    turn.world.signed[str(turn.folder)] = "free@example.com"


def _logout_elsewhere(turn, monkeypatch):
    (turn.folder / "login-store").unlink()
    turn.world.signed.pop(str(turn.folder))


def _settings_now_name_a_key(turn, monkeypatch):
    # Shared through a link into the default folder.
    _replace_file(turn.world.base / "settings.json", '{"apiKeyHelper": "x"}')
    turn.world.signed.pop(str(turn.folder))


def _folder_removed(turn, monkeypatch):
    home.remove(turn.account)


def _transcripts_no_longer_shared(turn, monkeypatch):
    # Not a sign-in file: only the folder's own check notices it.
    (turn.folder / "projects").unlink()


def _login_ended_in_the_app(turn, monkeypatch):
    turn.world.signed[str(turn.folder)] = "free@example.com"
    cs.invalidate()


def _changed_unseen_after_a_long_wait(turn, monkeypatch):
    turn.world.signed[str(turn.folder)] = "free@example.com"
    now = subs.time.monotonic()
    monkeypatch.setattr(subs.time, "monotonic", lambda: now + subs._TURN_CHECK_SECONDS + 1)


def _changed_where_no_file_shows_it(turn, monkeypatch):
    # macOS keeps the sign-in in the Keychain; Windows is not proven either.
    # The gate then runs its own check, exactly as before there was a turn's one.
    turn.world.signed[str(turn.folder)] = "free@example.com"
    monkeypatch.setattr(subs.sys, "platform", "win32")


def _project_settings_now_name_a_key(turn, monkeypatch):
    # The CLI also reads the settings of the project it is asked in.
    (Path.cwd() / ".claude").mkdir()
    (Path.cwd() / ".claude" / "settings.local.json").write_text('{"apiKeyHelper": "x"}')
    turn.world.signed.pop(str(turn.folder))


def _another_program_that_says_otherwise(turn, monkeypatch):
    _replace_file(turn.program, "v2")
    turn.world.signed.pop(str(turn.folder))


def _settings_heard_otherwise_since(turn, monkeypatch):
    # No file shows it, but a later answer about this folder names another account.
    turn.world.signed[str(turn.folder)] = "free@example.com"
    subs._current_identity(turn.account, force=True)


@pytest.mark.real_agent_gate
@pytest.mark.parametrize("change", [
    _project_settings_now_name_a_key, _another_program_that_says_otherwise, _settings_heard_otherwise_since,
    _login_elsewhere, _login_elsewhere_in_place_with_an_older_time, _logout_elsewhere, _settings_now_name_a_key,
    _folder_removed, _transcripts_no_longer_shared, _login_ended_in_the_app, _changed_unseen_after_a_long_wait,
    _changed_where_no_file_shows_it,
])
def test_a_sign_in_that_changes_during_a_turn_start_never_launches(turn, monkeypatch, change):
    from app.core.environment import ProviderTurnRefused

    options = turn.build()
    assert subs.holds(options.aih_claude_sign_in, subs.shared_target())
    change(turn, monkeypatch)
    assert turn.gate(options) == subs.SELECTION_UNAVAILABLE  # its cache is empty: it asks for itself
    with pytest.raises(ProviderTurnRefused, match="selected Claude subscription"):
        turn.launch(options)


def test_a_token_refresh_during_a_turn_start_is_checked_and_still_launches(turn):
    options = turn.build()
    _replace_file(turn.folder / "login-store", "token-2")
    assert turn.launch(options)["CLAUDE_CONFIG_DIR"] == str(turn.folder)
    assert turn.asked() == 2


@pytest.mark.real_agent_gate
def test_switching_accounts_during_a_turn_start_launches_the_new_choice(turn):
    options = turn.build()
    other = _add(turn.world, "other@example.com")
    assert turn.gate(options) is None and cs.peek().email == "other@example.com"
    assert turn.launch(options)["CLAUDE_CONFIG_DIR"] == str(turn.world.root / other)
    # The chat's stored identity is the old account's, so its next turn reconnects.
    assert turn.build().aih_claude_auth_fingerprint != options.aih_claude_auth_fingerprint


@pytest.mark.real_agent_gate
def test_a_peers_switch_without_a_local_sign_in_refuses_the_launch(turn):
    from app.core.environment import ProviderTurnRefused

    options = turn.build()
    choice = json.loads(turn.world.values[claude_auth_mode.SELECTION_SETTING])
    turn.world.values[claude_auth_mode.SELECTION_SETTING] = json.dumps({**choice, "subscription": "0" * 64})
    assert turn.gate(options) == subs.SELECTION_UNAVAILABLE
    with pytest.raises(ProviderTurnRefused):
        turn.launch(options)


def test_a_check_overtaken_by_a_login_is_not_kept_for_status_readers(turn):
    check = turn.build().aih_claude_sign_in
    cs.invalidate()
    turn.world.signed[str(turn.folder)] = "free@example.com"
    assert cs.get_status(turn=check).signed_in is False and cs.peek().signed_in is False
    # Nor once the folder is asked again and names the same account.
    turn.world.signed[str(turn.folder)] = "paid@example.com"
    subs._current_identity(turn.account, force=True)
    assert not subs.holds(check, subs.shared_target())


def _expire_gate():
    cs._cached_at = subs.time.monotonic() - cs.POSITIVE_TTL_SECONDS - 1


def test_the_turns_check_only_replaces_a_probe_that_was_due(turn):
    older = turn.build().aih_claude_sign_in
    held = cs.get_status()
    newer = turn.build().aih_claude_sign_in
    asked = turn.asked()
    # An answer still in its time is returned as always, older or newer than the check.
    assert cs.get_status(turn=older) is held and cs.get_status(turn=newer) is held
    # Kept with the time it was asked at, so it lapses no later than a probe made now.
    _expire_gate()
    assert cs.get_status(turn=newer) is newer.status and cs._cached_at == newer.asked_at
    assert turn.asked() == asked
    # A check older than the last answer is not used even when that answer has lapsed.
    cs._cached_at, moment = newer.asked_at, newer.asked_at + cs.POSITIVE_TTL_SECONDS + 1
    late = subs.replace(older, asked_at=newer.asked_at)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(subs.time, "monotonic", lambda: moment)
        patch.setattr(subs, "_TURN_CHECK_SECONDS", 1000)
        assert subs.holds(late, subs.shared_target())
        assert cs.get_status(turn=late) is not late.status and turn.asked() == asked + 1


@pytest.mark.real_agent_gate
@pytest.mark.parametrize("named", ["another folder", "nothing"])
def test_a_folder_the_cli_did_not_name_is_no_proof(turn, monkeypatch, tmp_path, named):
    from app.core.environment import ProviderTurnRefused

    other = tmp_path / "elsewhere"
    other.mkdir()
    ask = cs.probe_home
    monkeypatch.setattr(cs, "probe_home", lambda env, resolver=None: subs.replace(
        ask(env), reported_dir=str(other) if named == "another folder" else None))
    options = turn.build()
    # The sign-in changes in the folder the CLI really reads; the one asked about does not.
    (other / ".claude.json").write_text("free")
    turn.world.signed[str(turn.folder)] = "free@example.com"
    assert turn.gate(options) == subs.SELECTION_UNAVAILABLE
    with pytest.raises(ProviderTurnRefused):
        turn.launch(options)


@pytest.mark.real_agent_gate
def test_the_same_folder_under_another_name_is_proof(turn, monkeypatch, tmp_path):
    from app.core.environment import ProviderTurnRefused

    alias = tmp_path / "alias"
    alias.symlink_to(turn.folder)
    ask = cs.probe_home
    monkeypatch.setattr(cs, "probe_home", lambda env, resolver=None: subs.replace(ask(env), reported_dir=str(alias)))
    options = turn.build()
    assert turn.gate(options) is None
    turn.launch(options)
    assert turn.asked() == 1

    # Only until that name leads to another sign-in folder.
    options = turn.build()
    other = tmp_path / "elsewhere"
    other.mkdir()
    alias.unlink()
    alias.symlink_to(other)
    turn.world.signed[str(turn.folder)] = "free@example.com"
    _expire_gate()
    assert turn.gate(options) == subs.SELECTION_UNAVAILABLE
    # The launch on its own, as if the gate had not just heard otherwise.
    subs._identity_cache[turn.account] = (subs.time.monotonic(), options.aih_claude_sign_in.status)
    with pytest.raises(ProviderTurnRefused):
        turn.launch(options)


def test_a_replaced_program_is_asked_before_the_launch(turn, monkeypatch, tmp_path):
    options = turn.build()
    _replace_file(turn.program, "v2")
    turn.launch(options)
    assert turn.asked() == 2
    # Another `claude` found first on PATH, though the old file is untouched.
    options = turn.build()
    first = tmp_path / "claude"
    first.write_text("v1")
    monkeypatch.setattr(cs, "_default_resolver", lambda: str(first))
    turn.launch(options)
    assert turn.asked() == 4


def test_nothing_is_proven_in_a_linked_worktree(turn):
    (Path.cwd() / ".git").write_text("gitdir: elsewhere")
    options = turn.build()
    turn.launch(options)
    assert options.aih_claude_sign_in.evidence is None and turn.asked() == 2


# ─── A pooled connection, which only the gate stands in front of ─────────────

async def _pooled_turn(turn, tmp_path, meanwhile, send=None):
    """One real engine turn that reuses a pooled client; ``meanwhile`` runs after its check."""
    from contextlib import ExitStack
    from unittest.mock import AsyncMock, MagicMock, patch

    import app.core.query_engine as qe
    from app.core import credential_gate
    from app.core.provider.events import ResultMessage
    from tests.core.engine_harness import collect, make_state, stream_response
    from tests.core.query_engine_flow_harness import RecordingPool, engine_patches

    state = make_state()
    state.adapter.receive_events = stream_response([ResultMessage(subtype="success")])
    state.adapter.send_query = AsyncMock(side_effect=send)
    state.connect_options = MagicMock(model=None, permission_mode="default", aih_provider_id=None)
    with ExitStack() as stack:
        b = engine_patches(stack, pool=RecordingPool(state), cwd=str(tmp_path), leg="delegated")

        def build(**_):
            built = turn.build()
            b.options.aih_claude_sign_in = built.aih_claude_sign_in
            meanwhile()
            return b.options, {}

        stack.enter_context(patch("app.core.sdk_options.build_options_from_profile", side_effect=build))
        stack.enter_context(patch.object(credential_gate, "leg_for_options", return_value="delegated"))
        events = await collect(qe._stream_to_websocket_impl("hi", "pooled-sign-in", "claude-code"))
        b.make_adapter.assert_not_called()
    refused = any(e.get("message") == subs.SELECTION_UNAVAILABLE for e in events if e.get("type") == "error")
    assert refused != bool(state.adapter.send_query.await_count)
    return refused


@pytest.mark.real_agent_gate
@pytest.mark.asyncio
async def test_a_pooled_turn_with_an_expired_gate_cache_uses_the_turns_check(turn, tmp_path):
    turn.gate(turn.build())
    asked = turn.asked()
    assert await _pooled_turn(turn, tmp_path, _expire_gate) is False
    assert turn.asked() == asked + 1


@pytest.mark.real_agent_gate
@pytest.mark.asyncio
@pytest.mark.parametrize("change", [_logout_elsewhere, _login_elsewhere, _another_program_that_says_otherwise])
async def test_a_pooled_turn_is_refused_after_an_outside_change(turn, monkeypatch, tmp_path, change):
    turn.gate(turn.build())

    def meanwhile():
        _expire_gate()
        change(turn, monkeypatch)
    assert await _pooled_turn(turn, tmp_path, meanwhile) is True


@pytest.mark.real_agent_gate
@pytest.mark.asyncio
@pytest.mark.parametrize("lapsed", [False, True])
async def test_a_pooled_turn_never_outranks_a_newer_negative_status(turn, tmp_path, lapsed):
    turn.gate(turn.build())

    def meanwhile():
        # Settings asks again and hears "not signed in"; no file shows why.
        turn.world.signed.pop(str(turn.folder))
        assert cs.get_status(force=True).signed_in is False
        if lapsed:
            cs._cached_at -= cs.NEGATIVE_TTL_SECONDS + 1
    assert await _pooled_turn(turn, tmp_path, meanwhile) is True
    assert cs.peek().signed_in is False


@pytest.mark.real_agent_gate
@pytest.mark.asyncio
async def test_a_pooled_connection_whose_child_exited_never_respawns_on_another_account(
        turn, monkeypatch, tmp_path):
    import asyncio

    from fluid.engine.delegated import DelegatedLoop
    from fluid.events import UserTurn
    from fluid.store.base import MemoryStore
    from scripts.devloop import fake_claude

    binary = str(fake_claude.install(tmp_path) / "claude")
    monkeypatch.setattr(cs, "_default_resolver", lambda: binary)
    monkeypatch.setattr(cs, "probe_home", _real_probe_home)
    marker = turn.folder / "devloop-account.txt"
    marker.write_text("alpha")
    subs.change(turn.account, "activate")
    options = turn.build()
    assert options.aih_claude_sign_in.evidence is not None and turn.gate(options) is None
    loop = DelegatedLoop(store=MemoryStore(), model="sonnet", claude_path=binary,
                         cwd=str(tmp_path), env=turn.launch(options))

    async def send(prompt, *_, **__):
        await loop.submit(UserTurn(content=prompt))
        await asyncio.wait_for(loop.wait_turn(), timeout=30)

    async def exit_child():
        loop._proc.kill()
        await loop._proc.wait()

    def ran():
        rows = map(json.loads, fake_claude.log_path(tmp_path).read_text().splitlines())
        return [(row["pid"], row["subscription_email"]) for row in rows if row["kind"] == "turn"]

    try:
        await send("first")
        await exit_child()
        assert await _pooled_turn(turn, tmp_path, _expire_gate, send) is False
        assert [email for _, email in ran()] == ["alpha@devloop.invalid"] * 2 and ran()[0][0] != ran()[1][0]
        await exit_child()

        def sign_in_elsewhere():
            _expire_gate()
            marker.write_text("beta")
        assert await _pooled_turn(turn, tmp_path, sign_in_elsewhere, send) is True
        assert len(ran()) == 2 and loop._proc.returncode is not None
    finally:
        await loop.aclose()


@pytest.mark.asyncio
async def test_the_idle_eviction_asks_the_cli_off_the_event_loop(world, monkeypatch):
    import threading

    from app.core import session_pool

    asked_on = []
    monkeypatch.setattr(claude_auth_mode, "spawn_fingerprint",
                        lambda: asked_on.append(threading.current_thread()) or "digest")
    monkeypatch.setattr(session_pool, "get_session_pool", lambda: session_pool.SessionPool(max_size=1))
    subs._reap_due = True
    await subs.reap_idle_pooled_clis()
    assert asked_on and asked_on[0] is not threading.current_thread()


@pytest.mark.real_agent_gate
def test_a_missing_sign_in_leaves_the_turn_without_a_check(turn):
    turn.world.signed.pop(str(turn.folder))
    options = turn.build()
    assert options.aih_claude_sign_in is None
    assert turn.gate(options) == subs.SELECTION_UNAVAILABLE


def test_sign_in_files_are_compared_without_opening_them(turn, monkeypatch):
    import builtins

    monkeypatch.setattr(builtins, "open", lambda *a, **k: pytest.fail("a sign-in file was opened"))
    monkeypatch.setattr(os, "open", lambda *a, **k: pytest.fail("a sign-in file was opened"))
    names = {Path(entry[0]).name for entry in subs._sign_in_files(turn.account)}
    assert {".claude.json", "login-store", "settings.json"} <= names


def test_no_credential_file_is_named_in_the_new_modules():
    root = Path(__file__).resolve().parents[2]
    for rel in ("app/core/claude_cli_home.py", "app/core/claude_subscriptions.py"):
        text = (root / rel).read_text()
        assert ".credentials" not in text and "claudeAiOauth" not in text and "oauthAccount" not in text

"""The dev loop launcher (scripts/devloop/__main__.py) and its seed bookkeeping."""
from __future__ import annotations

import sys

import pytest

if sys.platform == "win32":
    pytest.skip('The devloop is Linux/macOS only: it relies on os.getuid, O_NOFOLLOW, fcntl and SIGHUP', allow_module_level=True)

import asyncio
import ipaddress
import json
import os
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts.devloop import __main__ as devloop
from scripts.devloop import seed as seed_module


def _instance(tmp_path: Path, gate: devloop.RestartGate | None = None) -> devloop.Instance:
    fake = SimpleNamespace(url="http://127.0.0.1:9/v1", log_path=tmp_path / "log.jsonl",
                           scenarios=SimpleNamespace(directory=tmp_path, load=dict))
    args = SimpleNamespace(host=ipaddress.ip_address("127.0.0.1"), browser_host=None,
                           ttl_seconds=60, status=tmp_path / "status" / "dev.json")
    env = {"SHUFFLE_PREVIEW_PORT": "18880", "PORT": "18882", "SHUFFLE_PROTECTED_PORT": "18881",
           "DATA_DIR": str(tmp_path / "data"), "WORKSPACE_DIR": str(tmp_path / "workspace")}
    return devloop.Instance(args, tmp_path, env, fake, None, gate)


# ─── readiness announcement ─────────────────────────────────────────────────


# ─── status file ────────────────────────────────────────────────────────────


def test_status_directory_is_private_per_user(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    assert devloop.status_directory() == tmp_path / "ai-shuffle-devloop"
    monkeypatch.delenv("XDG_RUNTIME_DIR")
    assert devloop.status_directory() == (
        Path(tempfile.gettempdir()) / f"ai-shuffle-devloop-{os.getuid()}")
    assert devloop.default_status_path().parent == devloop.status_directory()


def test_private_dir_is_created_0700_and_shared_ones_are_refused(tmp_path):
    fresh = tmp_path / "fresh"
    devloop.ensure_private_dir(fresh)
    assert fresh.stat().st_mode & 0o777 == 0o700
    devloop.ensure_private_dir(fresh)  # ours: accepted again

    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o755)
    with pytest.raises(devloop.StatusError, match="chmod 700"):
        devloop.ensure_private_dir(shared)
    link = tmp_path / "link"
    link.symlink_to(fresh)
    with pytest.raises(devloop.StatusError):
        devloop.ensure_private_dir(link)


def test_private_dir_owned_by_someone_else_is_refused(tmp_path, monkeypatch):
    directory = tmp_path / "theirs"
    directory.mkdir(mode=0o700)
    monkeypatch.setattr(os, "getuid", lambda: os.stat(directory).st_uid + 1)
    with pytest.raises(devloop.StatusError, match="owned by you"):
        devloop.ensure_private_dir(directory)


def test_status_write_never_follows_a_planted_link(tmp_path):
    victim = tmp_path / "victim"
    victim.write_text("keep")
    path = tmp_path / "status" / "dev.json"
    devloop.ensure_private_dir(path.parent)
    path.with_name("dev.json.tmp").symlink_to(victim)  # a stale or planted tmp
    devloop.write_private_json(path, {"pid": 1})
    path.unlink()
    path.symlink_to(victim)  # the status path itself
    devloop.write_private_json(path, {"pid": 2})
    assert victim.read_text() == "keep"
    assert not path.is_symlink() and json.loads(path.read_text()) == {"pid": 2}
    assert path.stat().st_mode & 0o777 == 0o600


def test_down_and_status_refuse_a_status_file_they_do_not_own(tmp_path, monkeypatch, capsys):
    from app.core.temp_scratch import process_identity

    path = tmp_path / "dev.json"
    path.write_text(json.dumps({"pid": os.getpid(),
                                "pid_identity": process_identity(os.getpid())}))
    kill = Mock()
    monkeypatch.setattr(os, "kill", kill)
    monkeypatch.setattr(os, "getuid", lambda: os.stat(path).st_uid + 1)
    for command in ("down", "status"):
        assert devloop.main([command, "--status", str(path)]) == 2
        assert "not a regular file owned by you" in capsys.readouterr().err
    kill.assert_not_called()


def test_down_refuses_a_symlinked_status_file(tmp_path, monkeypatch, capsys):
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps({"pid": 1}))
    path = tmp_path / "dev.json"
    path.symlink_to(target)
    kill = Mock()
    monkeypatch.setattr(os, "kill", kill)
    assert devloop.main(["down", "--status", str(path)]) == 2
    assert "Refusing the status file" in capsys.readouterr().err
    kill.assert_not_called()


# ─── seed bookkeeping ───────────────────────────────────────────────────────


# ─── stopping, stale status and --ci ────────────────────────────────────────


def _parsed(argv):
    parser = Mock()
    parser.error.side_effect = SystemExit
    args = SimpleNamespace(host=ipaddress.ip_address("127.0.0.1"), browser_host=None, port=None,
                           vite_port=None, ttl_seconds=60, no_vite=False, ci=True, seed="default",
                           fake_voice_host=ipaddress.ip_address("127.0.0.1"))
    for key, value in argv.items():
        setattr(args, key, value)
    return parser, args


def test_ci_serves_the_stamped_build_on_loopback_only(monkeypatch):
    monkeypatch.setattr(devloop, "stamped_build_problem", lambda: None)
    parser, args = _parsed({})
    devloop._validate(parser, args)
    assert args.no_vite is True
    for bad in ({"host": ipaddress.ip_address("0.0.0.0"),
                 "browser_host": ipaddress.ip_address("10.0.0.5")},
                {"vite_port": 18555},
                {"fake_voice_host": ipaddress.ip_address("0.0.0.0")}):
        parser, args = _parsed(bad)
        with pytest.raises(SystemExit):
            devloop._validate(parser, args)
    monkeypatch.setattr(devloop, "stamped_build_problem", lambda: "frontend/build has no stamp")
    parser, args = _parsed({})
    with pytest.raises(SystemExit):
        devloop._validate(parser, args)
    assert "has no stamp" in parser.error.call_args.args[0]
    # CI evidence is a clean build, never one from the compile cache.
    assert "npm run build)" in parser.error.call_args.args[0]


def _ci_instance(tmp_path, seed):
    instance = _instance(tmp_path)
    instance.args.ci, instance.args.seed = True, "default"
    instance.stopped = threading.Event()
    (tmp_path / "access.json").write_text(json.dumps({"url": "http://127.0.0.1:18880/link"}))
    if seed is not None:
        (tmp_path / "seed.json").write_text(json.dumps(seed))
    return instance


def test_ci_prints_one_ready_line(tmp_path, capsys):
    instance = _ci_instance(tmp_path, {"ok": True, "seed": "default"})
    instance._announce(1.5)
    lines = [line for line in capsys.readouterr().out.splitlines()
             if line.startswith(("DEVLOOP_READY", "DEVLOOP_FAILED"))]
    assert len(lines) == 1 and lines[0].startswith("DEVLOOP_READY ")
    record = json.loads(lines[0].split(" ", 1)[1])
    assert record["status"] == str(instance.args.status) and record["seconds"] == 1.5
    assert not instance.stopped.is_set() and instance.failed is None


# ─── seed content ───────────────────────────────────────────────────────────


# ─── voice seed ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("engine,model", [("gpt-live", "gpt-live-1"), ("grok", "grok-voice-latest")])
def test_voice_is_seeded_on_the_fake_only_on_a_dev_instance(bare_db, mock_encryption, monkeypatch, engine, model):
    from app.api.settings import get_voice_settings
    from app.core import voice_endpoints
    from app.db.model_providers import get_all_model_providers

    monkeypatch.setenv("SHUFFLE_DEV_VOICE_ENGINE", engine)
    monkeypatch.setattr(voice_endpoints, "fake_voice_origin", lambda: None)
    assert "skipped" in asyncio.run(seed_module.seed_voice("http://127.0.0.1:9/v1"))
    assert not get_all_model_providers() and get_voice_settings()["voice_mode_enabled"] is False

    monkeypatch.setattr(voice_endpoints, "fake_voice_origin", lambda: "127.0.0.1:9")
    first = asyncio.run(seed_module.seed_voice("http://127.0.0.1:9/v1"))
    assert first["model"] == model
    voice = get_voice_settings()
    assert voice["voice_mode_enabled"] is True and voice["voice_model"] == model
    assert voice["voice_provider_id"] == first["providers"][engine]
    rows = {r["name"]: r for r in get_all_model_providers()}
    assert {rows[name]["provider_type"] for name in rows} == {"openai", "xai"}
    # Idempotent: a second run reuses the rows.
    assert asyncio.run(seed_module.seed_voice("http://127.0.0.1:9/v1"))["providers"] == first["providers"]
    assert len(get_all_model_providers()) == 2

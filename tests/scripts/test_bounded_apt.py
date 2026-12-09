"""Real process/record-lock regression for bounded privileged CI installs."""
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/ci/bounded_apt.py"
pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux apt process groups")


def load_helper():
    spec = importlib.util.spec_from_file_location("bounded_apt", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_elevation_includes_supervisor_and_preserves_runner_cache(monkeypatch):
    helper = load_helper()
    class ExecCalled(Exception):
        pass

    def execute(program, args):
        assert program == "sudo"
        assert args[:3] == ["sudo", "-n", "env"]
        assert f"HOME={os.environ['HOME']}" in args
        assert f"PATH={os.environ['PATH']}" in args
        assert args[-3:] == ["--root", "apt-get", "update"]
        raise ExecCalled

    monkeypatch.setattr(helper.os, "execvp", execute)
    with pytest.raises(ExecCalled):
        helper.main(["apt-get", "update"])
    assert helper.ATTEMPT_SECONDS == 300
    assert helper.KILL_AFTER_SECONDS == 10


def assert_authenticated_apt_options(options):
    # Reject the option names, not just one CLI spelling or one true value.
    # Leaf names also catch apt's nested scope syntax and case-insensitive keys.
    for forbidden in ("--allow-unauthenticated", "allowunauthenticated",
                      "allowinsecurerepositories", "allowdowngradetoinsecurerepositories",
                      "trusted"):
        assert forbidden not in options.lower(), f"insecure apt option: {forbidden}"


def test_apt_config_reuses_installed_packages_without_upgrades(tmp_path):
    helper = load_helper()
    # A non-root simulation rebuilds an unwritable system package cache from
    # every host index. Keep exercising real apt, but with one installed package
    # and no repository lists, independent of runner image size or cache warmth.
    for directory in ("state/lists", "cache", "etc/apt.conf.d", "etc/preferences.d",
                      "etc/sources.list.d", "etc/-"):
        (tmp_path / directory).mkdir(parents=True)
    (tmp_path / "etc/sources.list.d/ubuntu.sources").touch()
    (tmp_path / "state/status").write_text(textwrap.dedent("""\
        Package: libc6
        Status: install ok installed
        Architecture: all
        Version: 1.0
        Description: installed test package

    """))
    config = tmp_path / "apt.conf"
    config.write_text(helper.APT_OPTIONS + textwrap.dedent(f"""\
        Dir::State "{tmp_path}/state";
        Dir::State::status "{tmp_path}/state/status";
        Dir::Cache "{tmp_path}/cache";
        Dir::Etc "{tmp_path}/etc";
    """))
    # No root, network, host apt configuration, or real package database.
    result = subprocess.run(["apt-get", "--simulate", "install", "libc6"],
                            env={**os.environ, "APT_CONFIG": str(config), "LC_ALL": "C"},
                            text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Skipping libc6, it is already installed and upgrade is not set" in result.stdout
    assert "0 upgraded, 0 newly installed" in result.stdout
    assert_authenticated_apt_options(helper.APT_OPTIONS)
    assert 'Acquire::Languages "none"' in helper.APT_OPTIONS

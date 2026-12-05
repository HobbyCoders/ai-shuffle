"""Real process/record-lock regression for bounded privileged CI installs."""
import importlib.util
import os
from pathlib import Path
import re
import signal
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


@pytest.fixture
def fake_apt(tmp_path):
    def executable(name, body):
        path = tmp_path / name
        path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body), encoding="utf-8")
        path.chmod(0o755)
        return path

    executable("apt-get", r'''
        import fcntl, os, pathlib, subprocess, sys, time
        root = pathlib.Path(__file__).parent
        config = pathlib.Path(os.environ["APT_CONFIG"]).read_text()
        assert 'APT::Get::Upgrade "false";' in config
        assert 'Dir::Etc::sourceparts "-";' in config
        cache = pathlib.Path(os.environ["npm_config_cache"])
        assert cache.parent == pathlib.Path(os.environ["APT_CONFIG"]).parent
        cache.mkdir(exist_ok=True)
        (cache / "root-write").touch()
        (root / "npm-cache").write_text(str(cache))
        log = root / "events"
        with log.open("a") as stream:
            stream.write("apt\n")
        if (root / "mode").read_text() == "fail":
            sys.exit(100)
        if log.read_text().count("apt\n") == 1 or (root / "mode").read_text() == "always-timeout":
            holder = subprocess.Popen([sys.executable, str(root / "holder")],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            (root / "pid").write_text(str(holder.pid))
            while not (root / "ready").exists():
                time.sleep(0.01)
            time.sleep(60)
        with (root / "lock").open("r+") as lock:
            fcntl.lockf(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert log.read_text() == "apt\nrepair\napt\n"
    ''')
    executable("holder", r'''
        import fcntl, pathlib, signal, time
        root = pathlib.Path(__file__).parent
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        with (root / "lock").open("r+") as lock:
            fcntl.lockf(lock, fcntl.LOCK_EX)
            (root / "ready").touch()
            time.sleep(60)
    ''')
    executable("dpkg", r'''
        import fcntl, pathlib, sys
        assert sys.argv[1:] == ["--configure", "-a"]
        root = pathlib.Path(__file__).parent
        with (root / "lock").open("r+") as lock:
            fcntl.lockf(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with (root / "events").open("a") as log:
            log.write("repair\n")
        sys.exit(1 if (root / "repair-fails").exists() else 0)
    ''')
    # Exercise the unmodified supervisor, shortening only its two constants and
    # redirecting real POSIX lock probes to the fixture's lock. No sudo/root.
    helper = load_helper()
    source = SCRIPT.read_text().replace("ATTEMPT_SECONDS = 300", "ATTEMPT_SECONDS = 1")
    source = source.replace("KILL_AFTER_SECONDS = 10", "KILL_AFTER_SECONDS = 0.2")
    for lock in helper.LOCKS:
        source = source.replace(lock, str(tmp_path / "lock"))
    (tmp_path / "bounded_apt.py").write_text(source)
    (tmp_path / "lock").touch()
    (tmp_path / "mode").write_text("timeout")
    env = {**os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"]}
    try:
        yield tmp_path, env
    finally:
        pid_file = tmp_path / "pid"
        if pid_file.exists():
            try:
                os.kill(int(pid_file.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


def run_install(root, env):
    return subprocess.run([sys.executable, str(root / "bounded_apt.py"), "--root", "apt-get"],
                          env=env, text=True, capture_output=True, timeout=10)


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


def assert_budgets_fit_the_step(step):
    """A failed cache hit, a hung first attempt and a slow second attempt that then
    succeeds, then the browser download, must all finish inside the step deadline,
    or the workflow kills a setup that was about to succeed."""
    browser = re.search(r"timeout --kill-after=(\d+)s (\d+)s npx --no-install playwright-core "
                        r"install chromium", step["run"])
    helper = load_helper()
    grace = helper.KILL_AFTER_SECONDS
    worst = ((helper.CACHED_SECONDS + grace) + 2 * (helper.ATTEMPT_SECONDS + grace)
             + int(browser[2]) + int(browser[1]))
    # Keep a margin for sudo, interpreter and npx start-up and the cache checks.
    assert worst + 20 <= int(step["timeout-minutes"]) * 60, worst


@pytest.fixture
def deb_cache(tmp_path):
    """Fake apt/dpkg tools for the --debs cache paths; no root, network or real apt."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    def executable(name, body):
        path = bin_dir / name
        path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body), encoding="utf-8")
        path.chmod(0o755)

    # The install command (Playwright's apt in CI): downloads into apt's archive
    # directory, which already holds an older download that is not this install's.
    archives = tmp_path / "archives"
    (archives / "partial").mkdir(parents=True)
    (archives / "older_1.0_all.deb").write_text("older")
    executable("install-deps", r'''
        import os, pathlib, sys
        root = pathlib.Path(__file__).parents[1]
        with (root / "events").open("a") as log:
            log.write("apt\n")
        config = pathlib.Path(os.environ["APT_CONFIG"]).read_text()
        assert 'APT::Keep-Downloaded-Packages "true";' in config
        archives = root / "archives"
        if (root / "nothing-new").exists():
            sys.exit(0)
        for name in ("fonts-b", "fonts-a"):
            (archives / f"{name}_1.0_all.deb").write_text(name)
        (root / "installed").write_text("fonts-a\nfonts-b\n")
        sys.exit(int((root / "deps-exit").read_text()) if (root / "deps-exit").exists() else 0)
    ''')
    executable("apt-get", r'''
        import pathlib, sys
        root = pathlib.Path(__file__).parents[1]
        with (root / "events").open("a") as log:
            log.write("cached " + " ".join(pathlib.Path(arg).name for arg in sys.argv[1:]) + "\n")
        assert sys.argv[1:5] == ["install", "-y", "-q", "--no-install-recommends"]
        # No remote source: an empty list file and an empty parts directory.
        sources = sys.argv[5].removeprefix("-oDir::Etc::sourcelist=")
        parts = sys.argv[6].removeprefix("-oDir::Etc::sourceparts=")
        assert pathlib.Path(sources).read_text() == "" and not any(pathlib.Path(parts).iterdir())
        assert all(pathlib.Path(arg).is_absolute() for arg in sys.argv[7:])
        if (root / "cached-fails").exists():
            sys.exit(100)
        (root / "installed").write_text("".join(
            pathlib.Path(arg).read_text() + "\n" for arg in sys.argv[7:]))
    ''')
    executable("dpkg-query", r'''
        import pathlib, sys
        root = pathlib.Path(__file__).parents[1]
        installed = (root / "installed").read_text().split() if (root / "installed").exists() else []
        if sys.argv[-1] in installed:
            print("installed", end="")
        else:
            sys.exit(1)
    ''')
    executable("dpkg-deb", r'''
        import pathlib, sys
        print(pathlib.Path(sys.argv[-1]).read_text())
    ''')
    executable("dpkg", r'''
        import pathlib, sys
        assert sys.argv[1:] == ["--configure", "-a"]
        with (pathlib.Path(__file__).parents[1] / "events").open("a") as log:
            log.write("repair\n")
    ''')
    helper = load_helper()
    source = SCRIPT.read_text()
    for lock in helper.LOCKS:
        source = source.replace(lock, str(tmp_path / "lock"))
    source = source.replace('Path("/var/cache/apt/archives")', f'Path("{archives}")')
    (tmp_path / "bounded_apt.py").write_text(source)
    (tmp_path / "lock").touch()
    env = {**os.environ, "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"]}
    env.pop("SUDO_UID", None)
    env.pop("SUDO_GID", None)

    def run(debs):
        return subprocess.run([sys.executable, str(tmp_path / "bounded_apt.py"), "--root",
                               "--debs", str(debs), "install-deps"],
                              env=env, text=True, capture_output=True, timeout=30, check=False)

    return tmp_path, run


def events(root):
    return (root / "events").read_text().splitlines()


def fresh_runner(root):
    """The next job's machine: the restored cache, but nothing installed or downloaded."""
    for path in [root / "events", root / "installed", *(root / "archives").glob("fonts-*.deb")]:
        path.unlink(missing_ok=True)

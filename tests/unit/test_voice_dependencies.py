"""Optional native voice packages never gate app installation/startup."""
import importlib
from unittest.mock import Mock

import pytest

from app.core import voice_dependencies as deps


@pytest.fixture(autouse=True)
def reset_install_cooldown(monkeypatch):
    monkeypatch.setattr(deps, "_INSTALL_RETRY_AT", None, raising=False)


@pytest.mark.parametrize("failure", [ImportError("private-path"), OSError("private-path")])
def test_native_import_failure_is_sanitized(monkeypatch, failure):
    monkeypatch.setattr(deps, "platform_reason", lambda: None)
    def missing(name):
        raise failure
    monkeypatch.setattr(importlib, "import_module", missing)
    available, reason = deps.availability()
    assert available is False
    assert "isn't ready yet" in reason
    assert "still installing" in reason
    assert len(reason.encode("utf-8")) <= 123  # Fits a WebSocket close frame.
    assert "private-path" not in reason
    with pytest.raises(ValueError, match="isn't ready yet"):
        deps.load_native()


def test_optional_details_explain_unavailability(monkeypatch):
    from app.core.voice_models import model_details
    monkeypatch.setattr(deps, "availability", lambda: (False, "not available on this system"))
    details = model_details("gpt-live-1-codex")
    assert details["available"] is False
    assert details["unavailable_reason"] == "not available on this system"


@pytest.mark.parametrize("system,version", [("Darwin", "13.7"), ("Linux", "2.27")])
def test_older_system_does_not_attempt_import(monkeypatch, system, version):
    monkeypatch.setattr(deps.platform, "system", lambda: system)
    monkeypatch.setattr(deps.platform, "mac_ver", lambda: (version, (), ""))
    monkeypatch.setattr(deps.platform, "libc_ver", lambda: ("glibc", version))
    native = Mock(side_effect=AssertionError("must not import"))
    monkeypatch.setattr(importlib, "import_module", native)
    assert deps.availability()[0] is False
    native.assert_not_called()


def test_optional_install_failure_does_not_fail_app_install(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(deps, "platform_reason", lambda: None)
    (tmp_path / "requirements-voice.lock").write_text("synthetic")
    run = Mock(return_value=Mock(returncode=1))
    monkeypatch.setattr(deps.subprocess, "run", run)
    assert deps.install(tmp_path) is False
    assert "isn't ready yet" in capsys.readouterr().out
    assert "--require-hashes" in run.call_args.args[0]
    assert "--only-binary=:all:" in run.call_args.args[0]


def test_unsupported_install_never_runs_pip(monkeypatch, tmp_path):
    monkeypatch.setattr(deps, "platform_reason", lambda: "not available on this system")
    run = Mock(side_effect=AssertionError("no pip"))
    monkeypatch.setattr(deps.subprocess, "run", run)
    assert deps.install(tmp_path) is False
    run.assert_not_called()


@pytest.mark.parametrize("usable", [False, True])
def test_pip_success_is_complete_only_after_native_imports_work(monkeypatch, tmp_path, usable):
    monkeypatch.setattr(deps, "platform_reason", lambda: None)
    (tmp_path / "requirements-voice.lock").write_text("synthetic")
    run = Mock(side_effect=[Mock(returncode=0), Mock(returncode=0 if usable else 1)])
    monkeypatch.setattr(deps.subprocess, "run", run)
    assert deps.install(tmp_path) is usable
    assert run.call_args_list[0].kwargs["timeout"] == 180
    assert 0 < run.call_args_list[1].kwargs["timeout"] <= 180
    assert run.call_args_list[1].args[0][-1] == "import aiortc, av"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["pip", "native_probe"])
async def test_failed_optional_install_waits_ten_minutes_before_retry(monkeypatch, failure):
    monkeypatch.setattr(deps, "platform_reason", lambda: None)
    state = {"ready": False, "attempts": 0}
    clock = Mock(return_value=1000.0)
    monkeypatch.setattr(deps, "availability", lambda: (state["ready"], None if state["ready"] else deps.UNAVAILABLE))

    def run(args, **kwargs):
        if args[1:3] == ["-m", "pip"]:
            state["attempts"] += 1
            failed = failure == "pip" and state["attempts"] == 1
        else:
            state["ready"] = state["attempts"] == 2
            failed = not state["ready"]
        return Mock(returncode=int(failed), stdout="private-pip-output", stderr="private-path")

    pip = Mock(side_effect=run)
    monkeypatch.setattr(deps.subprocess, "run", pip)
    available, reason = await deps.ensure_available(clock=clock)
    assert available is False
    assert "try again in about 10 minutes" in reason
    assert len(reason.encode("utf-8")) <= 123  # Keep the whole reason in a WebSocket close frame.
    assert "private" not in reason
    assert state["attempts"] == 1
    calls_after_failure = pip.call_count

    assert await deps.ensure_available(clock=clock) == (False, reason)
    clock.return_value = 1599.0
    assert await deps.ensure_available(clock=clock) == (False, reason)
    assert pip.call_count == calls_after_failure

    clock.return_value = 1600.0
    assert await deps.ensure_available(clock=clock) == (True, None)
    assert await deps.ensure_available(clock=clock) == (True, None)
    assert state["attempts"] == 2


@pytest.mark.asyncio
async def test_no_duplicate_installer_is_queued_behind_an_active_attempt(monkeypatch):
    monkeypatch.setattr(deps, "platform_reason", lambda: None)
    monkeypatch.setattr(deps, "availability", lambda: (False, deps.UNAVAILABLE))
    install = Mock(side_effect=AssertionError("must not start a second installer"))
    monkeypatch.setattr(deps, "install", install)
    deps._INSTALL_LOCK.acquire()
    try:
        assert await deps.ensure_available() == (False, deps.UNAVAILABLE)
    finally:
        deps._INSTALL_LOCK.release()
    install.assert_not_called()


def _installer_layout(tmp_path):
    """A source tree with app/core/platform.py next to the script and no voice lock."""
    from pathlib import Path
    core = tmp_path / "app" / "core"
    core.mkdir(parents=True)
    for name in ("voice_dependencies.py", "platform.py"):
        (core / name).write_bytes((Path(deps.__file__).parent / name).read_bytes())
    return core / "voice_dependencies.py"


def _run_as_installers_do(tmp_path, *flags):
    import subprocess
    import sys
    script = _installer_layout(tmp_path)
    return subprocess.run([sys.executable, *flags, str(script.relative_to(tmp_path)), "--install"],
                          cwd=tmp_path, capture_output=True, text=True, timeout=60)


def test_installers_run_the_script_without_app_core_shadowing_platform(tmp_path):
    """#429: every installer runs this file directly. -P keeps app/core off sys.path."""
    result = _run_as_installers_do(tmp_path, "-P")
    assert "Traceback" not in result.stderr, result.stderr
    # platform_reason() ran with the stdlib module; the missing lock then stops the install.
    assert result.returncode == 1
    assert deps.UNAVAILABLE in result.stdout

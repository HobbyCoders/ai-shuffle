"""Tree-contained Git deadlines and checkout-wide single-flight regressions (#436)."""

import subprocess
from unittest.mock import Mock

import pytest

from app.core import git_service as gs
from app.core.git_cache import _git_cache


@pytest.fixture
def svc(monkeypatch):
    monkeypatch.setattr(gs, "_status_reads", gs._StatusReads())
    _git_cache.invalidate_prefix("")
    yield gs.GitService()
    _git_cache.invalidate_prefix("")


def test_runner_preserves_completed_process_and_check_contract(svc, monkeypatch, tmp_path):
    proc = Mock(returncode=3)

    def spawn(command, **kwargs):
        kwargs["stdout"].write(b"out\xff\r\n")
        kwargs["stderr"].write(b"error\n")
        return proc

    monkeypatch.setattr(subprocess, "Popen", spawn)
    result = svc._run_git(str(tmp_path), ["status"])
    assert (result.args, result.returncode, result.stdout, result.stderr) == (
        ["git", "status"], 3, "out\ufffd\n", "error\n",
    )
    with pytest.raises(subprocess.CalledProcessError) as caught:
        svc._run_git(str(tmp_path), ["status"], check=True)
    assert caught.value.output == result.stdout
    assert caught.value.stderr == result.stderr

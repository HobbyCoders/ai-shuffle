"""The app keeps itself and its children off transparent huge pages (Linux)."""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.core import startup

REPO = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="prctl is Linux-only")


def test_children_of_the_app_run_without_huge_pages() -> None:
    script = (
        "import subprocess\n"
        "from app.core import startup\n"
        "assert startup.disable_huge_pages()\n"
        "subprocess.run(['cat', '/proc/self/status'], start_new_session=True, check=True)\n"
    )
    env = {**os.environ, "TESTING": "0",
           "PYTHONPATH": os.pathsep.join(filter(None, [str(REPO), os.environ.get("PYTHONPATH")]))}
    out = subprocess.run([sys.executable, "-c", script], cwd=REPO, env=env, capture_output=True, text=True, timeout=120, check=False)
    assert out.returncode == 0, out.stderr[-2000:]
    states = [line.split()[1] for line in out.stdout.splitlines() if line.startswith("THP_enabled:")]
    if not states:
        pytest.skip("this kernel does not report THP_enabled")
    assert states == ["0"]


def test_a_refusal_never_fails_the_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TESTING", "0")
    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **k: Mock(prctl=lambda *args: -1))
    assert startup.disable_huge_pages() is False

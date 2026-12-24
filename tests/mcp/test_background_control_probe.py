"""Measures background control of Windows apps on a disposable GitHub runner.

    gh workflow run windows-suite.yml --ref <branch> \
        -f tests="tests/mcp/test_background_control_probe.py"

It opens apps, moves the pointer and takes the foreground, so it is skipped
everywhere else. The measurements are the ``PROBE`` lines in the job log; a test
fails only when an app could not be measured at all.
"""

import os
import platform
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.skipif(sys.platform != "win32" or os.environ.get("GITHUB_ACTIONS") != "true",
                       reason="takes over the desktop: disposable Windows runner only"),
    pytest.mark.timeout(900),
]
ROOT = Path(__file__).resolve().parents[2]
KINDS = ["win32", "winforms", "wpf", "tk", "chrome", "chrome-noocclusion", "edge",
         "electron", "winui", "uwp"]


@pytest.mark.parametrize("kind", KINDS)
def test_background_control(kind, tmp_path, capsys):
    with capsys.disabled():
        print(f"\n===== {kind} on {platform.platform()} =====", flush=True)
        done = subprocess.run(
            [sys.executable, "-m", "tests.mcp.background_control_probe.run", kind, str(tmp_path)],
            cwd=ROOT, timeout=840, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    assert done.returncode == 0

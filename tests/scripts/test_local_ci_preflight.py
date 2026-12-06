"""Fail before security scans, suites, or GitHub statuses on a bad Python."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import local_ci


@pytest.mark.parametrize("entry", ["../outside", "/outside"])
def test_external_pythonpath_refused(monkeypatch, entry):
    monkeypatch.setenv("PYTHONPATH", entry)
    with pytest.raises(local_ci.Failure, match="PYTHONPATH points outside"):
        local_ci.python_preflight(sys.executable)

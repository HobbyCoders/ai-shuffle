"""Exercise the performance CLIs without starting services or accessing live data."""
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_backend_lab_environment_excludes_inherited_data_and_credentials(tmp_path, monkeypatch):
    from scripts.profile_backend_costs import isolated_environment
    monkeypatch.setenv("DATA_DIR", "/not-the-fixture")
    monkeypatch.setenv("OWNER_SENTINEL", "not-a-credential")
    env = isolated_environment(tmp_path)
    assert env["DATA_DIR"] == str(tmp_path / "data")
    assert env["HOME"] == str(tmp_path / "home")
    assert env["WORKSPACE_DIR"] == str(tmp_path / "workspace")
    assert env["LOCAL_MODE"] == "true"
    assert "OWNER_SENTINEL" not in env
    assert Path(env["AI_SHUFFLE_ENV_FILE"]).read_text() == ""


@pytest.mark.parametrize("target", [
    "http://127.0.0.1:8000",
    "http://127.0.0.1:8002",
    "http://localhost:8000",
    "https://example.com:9001",
])
def test_private_client_rejects_live_or_nonlocal_targets_before_import(target, tmp_path):
    result = subprocess.run(
        ["node", str(ROOT / "scripts/profile_idle_client.mjs"), target,
         str(tmp_path / "missing-playwright.mjs")],
        cwd=tmp_path, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode != 0
    assert "Refusing non-isolated/live target" in result.stderr
    assert "ERR_MODULE_NOT_FOUND" not in result.stderr
    assert list(tmp_path.iterdir()) == []

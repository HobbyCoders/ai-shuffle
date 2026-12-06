"""The buyer install files in docs/install stay pinned, complete and safe."""
from pathlib import Path

import yaml

from app import __version__

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "docs/install/compose"
PERSISTENT = {"/data", "/workspace", "/home/appuser/.fluid", "/home/appuser/.claude", "/home/appuser/.local",
              "/home/appuser/.config/gh", "/home/appuser/chrome-profile"}


def env_example():
    values = {}
    for line in (COMPOSE / "env.example").read_text().splitlines():
        if line and not line.startswith("#"):
            key, value = line.split("=", 1)
            values[key] = value
    return values


def service():
    return yaml.safe_load((COMPOSE / "compose.yaml").read_text())["services"]["ai-shuffle"]


def test_compose_runs_a_pinned_release_image_never_a_build_or_moving_tag():
    ai_shuffle = service()
    assert "build" not in ai_shuffle
    image = ai_shuffle["image"]
    assert image == f"ghcr.io/hobbycoders/ai-shuffle-server:${{AI_SHUFFLE_VERSION:-{__version__}}}"
    assert "TOKEN" not in image
    assert "latest" not in image and "edge" not in image
    assert env_example()["AI_SHUFFLE_VERSION"] == __version__


def test_compose_carries_the_runtime_settings_the_image_needs():
    ai_shuffle = service()
    assert ai_shuffle["shm_size"] == "1gb"
    assert ai_shuffle["stop_grace_period"] == "120s"
    assert ai_shuffle["restart"] == "unless-stopped"
    targets = {volume.rsplit(":", 1)[1] for volume in ai_shuffle["volumes"]}
    assert targets == PERSISTENT
    assert ai_shuffle["ports"] == ["${BIND_HOST:-127.0.0.1}:${PORT:-8000}:8000"]
    assert "tty" not in ai_shuffle and "privileged" not in ai_shuffle


def test_env_example_lists_only_what_a_buyer_sets():
    assert set(env_example()) == {"AI_SHUFFLE_VERSION", "BIND_HOST", "PORT",
                                  "COOKIE_SECURE", "OWNER_PASSWORD", "WORKSPACE_DIR", "PUID", "PGID"}
    # The owner password is optional and seeds the first start only.
    assert env_example()["OWNER_PASSWORD"] == ""
    assert service()["environment"]["OWNER_PASSWORD"] == "${OWNER_PASSWORD:-}"
    # There is no license key: a Cloud plan follows the signed-in account.
    assert "LICENSE_KEY" not in env_example()
    assert "LICENSE_KEY" not in service()["environment"]
    assert "LICENSE_KEY" not in (COMPOSE / "compose.yaml").read_text()
    assert env_example()["BIND_HOST"] == "127.0.0.1"
    compose = (COMPOSE / "compose.yaml").read_text()
    for key in env_example():
        assert "${" + key in compose, f"{key} in env.example is not used by compose.yaml"
    text = (COMPOSE / "env.example").read_text()
    assert "0.0.0.0" in text and "Do not use 0.0.0.0" in text


def test_buyer_compose_is_verified_in_ci():
    workflow = yaml.safe_load((ROOT / ".github/workflows/container-postgres.yml").read_text())
    # Candidate verification uses a free standard runner: ci.yml calls it for
    # every pull request that changes what the image is built from.
    assert set(workflow[True]) == {"workflow_dispatch", "workflow_call"}
    assert workflow["permissions"] == {"contents": "read"}
    steps = workflow["jobs"]["container-postgres"]["steps"]
    assert any("verify_buyer_compose.py" in step.get("run", "") for step in steps)
    release = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())
    job = release["jobs"]["buyer-install"]
    assert job["runs-on"] == "ubuntu-24.04" and job["needs"] == ["create-release", "docker"]
    assert any("verify_buyer_compose.py" in step.get("run", "") for step in job["steps"])

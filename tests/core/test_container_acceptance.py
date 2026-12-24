"""Guards for the actual-image acceptance harness (Docker runs separately in CI)."""
import json

import yaml

from scripts.verify_container_postgres import Check


def test_pull_request_lanes_together_run_every_container_check():
    from scripts.verify_container_postgres import ROOT

    job = yaml.safe_load((ROOT / ".github/workflows/container-postgres.yml").read_text())["jobs"]["container-postgres"]
    lanes = job["strategy"]["matrix"]["lane"]
    assert lanes == ["lifecycle", "updater", "install"]
    commands = {"verify_container_postgres.py": None, "verify_agent_isolation.py": None,
                "verify_buyer_compose.py": None, "docker compose config --quiet": None}
    for step in job["steps"]:
        for command in commands:
            if command in step.get("run", ""):
                commands[command] = step
    verify = commands.pop("verify_container_postgres.py")
    # lifecycle and updater pass their own name to --phases; together they are "all".
    assert verify["if"] == "matrix.lane != 'install'"
    assert '--phases "$LANE"' in verify["run"] and verify["env"] == {"LANE": "${{ matrix.lane }}"}
    for step in commands.values():
        assert step["if"] == "matrix.lane == 'install'"
    # The fail-fast default would cancel the other groups' evidence on one failure.
    assert job["strategy"]["fail-fast"] is False


def test_only_the_updater_lane_builds_on_a_placeholder_ui():
    from scripts.verify_container_postgres import ROOT

    steps = yaml.safe_load((ROOT / ".github/workflows/container-postgres.yml").read_text())["jobs"]["container-postgres"]["steps"]
    (stub,) = [step for step in steps if "placeholder-ui" in step.get("run", "")]
    (build,) = [step for step in steps if step.get("uses", "").startswith("docker/build-push-action")]
    assert stub["if"] == "matrix.lane == 'updater'" and steps.index(stub) < steps.index(build)
    assert build["with"]["build-contexts"] == (
        "${{ matrix.lane == 'updater' && format('frontend-builder={0}/placeholder-ui', runner.temp) || '' }}")
    # The context stands in for the stage: same name, and the folder the image copies from it.
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert " AS frontend-builder\n" in dockerfile
    assert "COPY --from=frontend-builder --chown=root:root /src/frontend/build/ /app/app/static/" in dockerfile
    assert "placeholder-ui/src/frontend/build" in stub["run"]
    # Images that ship always hold the real UI.
    for name in ("docker-publish.yml", "build-branch.yml"):
        assert "build-contexts" not in (ROOT / ".github/workflows" / name).read_text()


def test_backup_helper_uses_a_real_isolated_compose_service(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", "postgresql://never-forward.invalid/production")
    monkeypatch.setenv("POSTGRES_PASSWORD", "never-forward-this-password")
    check = Check("local-acceptance:tested", tmp_path)
    check.workspaces["owned-data"] = "owned-workspace"
    calls = []
    monkeypatch.setattr(check, "docker", lambda *args, **kwargs: calls.append(args))

    container, compose_file = check.launch_compose("owned-data")

    config = json.loads(compose_file.read_text())
    service = config["services"]["ai-shuffle"]
    assert service["image"] == "local-acceptance:tested"
    assert service["container_name"] == container
    assert service["network_mode"] == "none"
    assert service["environment"] == {"START_CHROME": "0"}
    assert "env_file" not in service and "labels" not in service
    assert config["volumes"] == {
        "data": {"external": True, "name": "owned-data"},
        "workspace": {"external": True, "name": "owned-workspace"},
    }
    assert service["volumes"] == ["data:/data", "workspace:/workspace"]
    assert calls == [("compose", "--project-name", check.prefix, "--file", str(compose_file),
                      "up", "--detach", "--no-build", "--pull", "never")]
    assert check.containers == [container]  # Standard evidence/cleanup owns it.


def test_app_data_recovery_keeps_numeric_owners_in_image_and_runbook():
    import inspect
    from scripts.verify_container_postgres import ROOT

    # Recovery bypasses the normal entrypoint's UID mapping. Resolving the
    # archive's appuser name would change UID 99 (or a custom UID) to image UID
    # 1000; the actual-image restore test verifies the resulting permissions.
    assert "'--numeric-owner'" in inspect.getsource(Check.fresh_persistence_and_restore)
    runbook = (ROOT / "docs/RESTORE.md").read_text()
    restore_command = runbook.split('"$IMAGE" -xzf', 1)[1].split("```", 1)[0]
    assert "--numeric-owner" in restore_command

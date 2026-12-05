"""Offline setup/release/backup regression checks. Never contact Postgres or providers."""

import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

import run_local

ROOT = Path(__file__).resolve().parents[1]


def test_release_frontend_can_be_used_without_sources(tmp_path, monkeypatch):
    monkeypatch.setattr(run_local, "__file__", str(tmp_path / "run_local.py"))
    (tmp_path / "app/static").mkdir(parents=True)
    (tmp_path / "app/static/index.html").write_text("prebuilt")
    assert run_local.build_frontend()


def bash_path():
    git_bash = Path("C:/Program Files/Git/bin/bash.exe")
    if sys.platform == "win32":
        if git_bash.is_file():
            return str(git_bash)
        pytest.skip("Git Bash not installed")
    return shutil.which("bash") or pytest.skip("bash not installed")


def backup_fixture(tmp_path):
    data, workspace, settings, bindir = [
        tmp_path / name for name in ("data", "workspace", "settings", "bin")
    ]
    for folder in (
        data / "fluid/skills",
        workspace / "project with spaces/generated-images",
        workspace / "nested/project/generated-models",
        settings,
        bindir,
    ):
        folder.mkdir(parents=True)
    (data / "fluid/skills/memories.json").write_text("offline fixture")
    (data / ".instance_id").write_text("fixture-id")
    (workspace / "project with spaces/generated-images/image.png").write_text("fixture")
    (workspace / "nested/project/generated-models/model.glb").write_text("fixture")
    (settings / "settings.toml").write_text("fixture")
    def shell_path(path):
        value = path.as_posix()
        return "/" + value[0].lower() + value[2:] if sys.platform == "win32" else value

    # Exercise the real archive/retention shell logic with a synthetic managed
    # runtime. No database process, descriptor or inherited credential is used.
    runtime = tmp_path / "container_runtime.py"
    runtime.write_text("# isolated managed-runtime fixture")
    script = tmp_path / "backup.sh"
    script.write_text(
        (ROOT / "scripts/backup.sh").read_text().replace(
            "/app/docker/container_runtime.py", shell_path(runtime)
        )
    )
    stub = bindir / "python"
    stub.write_text(
        '#!/usr/bin/env bash\n'
        '[ "$2" = dump ] && [ "$3" = --file ] || exit 90\n'
        'printf fixture > "$4"\n'
    )
    stub.chmod(0o755)
    # Prevent root-only setpriv dispatch in this isolated shell fixture.
    identity = bindir / "id"
    identity.write_text('#!/usr/bin/env bash\nprintf "12345\\n"\n')
    identity.chmod(0o755)
    (data / "postgres/data").mkdir(parents=True)
    (data / "postgres/data/physical-cluster").write_text("never archive a live cluster")
    env = os.environ.copy()
    env.update(
        DATA_DIR=shell_path(data),
        WORKSPACE_DIR=shell_path(workspace),
        FLUID_HOME=shell_path(settings),
        BACKUP_DIR=shell_path(data / "backups"),
        PATH=str(bindir) + os.pathsep + env["PATH"],
    )
    return data, env, script


def test_backup_covers_project_media_memory_and_excludes_backup_recursion(tmp_path):
    data, env, script = backup_fixture(tmp_path)
    result = subprocess.run(
        [bash_path(), str(script)],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    with tarfile.open(
        next((data / "backups").glob("ai-shuffle-media-*.tar.gz"))
    ) as archive:
        names = archive.getnames()
        assert "./project with spaces/generated-images/image.png" in names
        assert "./nested/project/generated-models/model.glb" in names
    with tarfile.open(
        next((data / "backups").glob("ai-shuffle-data-*.tar.gz"))
    ) as archive:
        names = archive.getnames()
        assert "./fluid/skills/memories.json" in names
        assert "./.instance_id" in names
        assert not any(name.startswith("./backups") for name in names)
        assert not any(name.startswith("./postgres/data") for name in names)


def test_custom_backup_destination_inside_project_media_is_excluded(tmp_path):
    _data, env, script = backup_fixture(tmp_path)
    env["BACKUP_DIR"] = (
        env["WORKSPACE_DIR"] + "/project with spaces/generated-images/backups"
    )
    result = subprocess.run(
        [bash_path(), str(script)],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    backup_dir = tmp_path / "workspace/project with spaces/generated-images/backups"
    with tarfile.open(next(backup_dir.glob("ai-shuffle-media-*.tar.gz"))) as archive:
        assert "./project with spaces/generated-images/image.png" in archive.getnames()
        assert not any("/backups" in name for name in archive.getnames())


def test_legacy_sql_restore_refuses_before_running_docker(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    docker = bindir / "docker"
    docker.write_text(
        '#!/usr/bin/env bash\ncat >/dev/null\necho "fixture SQL error" >&2\nexit 1\n'
    )
    docker.chmod(0o755)
    backup = tmp_path / "fixture.sql"
    backup.write_text("invalid SQL for the fake client")
    env = os.environ.copy()
    env["PATH"] = str(bindir) + os.pathsep + env["PATH"]
    result = subprocess.run(
        [bash_path(), str(ROOT / "tools/restore-db.sh"), backup.as_posix()],
        input=b"y\n",
        env=env,
        text=False,
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert result.returncode != 0
    assert b"Refusing in-place SQL restore" in result.stderr
    assert b"fixture SQL error" not in result.stderr
    assert b"Done." not in result.stdout
    assert backup.read_text() == "invalid SQL for the fake client"


def test_backup_dry_run_ignores_removed_database_environment(tmp_path):
    data, env, script = backup_fixture(tmp_path)
    env.update(
        DATABASE_MODE="external",
        DATABASE_URL="postgresql://fixture:fixture@192.0.2.1/fixture",
        POSTGRES_HOST="192.0.2.1",
        POSTGRES_PASSWORD="fixture-only-password",
        PGHOST="192.0.2.1",
        PGPASSWORD="fixture-only-password",
    )
    result = subprocess.run(
        [bash_path(), str(script), "--dry-run"], env=env,
        capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "container_runtime.py dump --file" in result.stdout
    assert "192.0.2.1" not in result.stdout + result.stderr
    assert "fixture-only-password" not in result.stdout + result.stderr
    assert "pg_dump" not in result.stdout
    assert not (data / "backups").exists()


def test_backup_requires_managed_runtime_without_libpq_fallback(tmp_path):
    data, env, script = backup_fixture(tmp_path)
    (tmp_path / "container_runtime.py").unlink()
    forbidden = tmp_path / "bin/pg_dump"
    forbidden.write_text('#!/usr/bin/env bash\nprintf "forbidden external dump\\n" >&2\nexit 90\n')
    forbidden.chmod(0o755)
    env.update(PGHOST="192.0.2.1", PGPASSWORD="fixture-only-password")
    result = subprocess.run(
        [bash_path(), str(script)], env=env,
        capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 2
    assert "managed app" in result.stderr
    assert "forbidden external dump" not in result.stderr
    assert not (data / "backups").exists()

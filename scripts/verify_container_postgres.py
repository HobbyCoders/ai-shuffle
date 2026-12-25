#!/usr/bin/env python3
"""Exercise an actual built image using disposable Docker containers and volumes.

No host environment, production credentials, or existing volume is forwarded.
Run with --image ai-shuffle:local --artifacts /tmp/container-postgres-results.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = "/app/docker/container_runtime.py"
SQL_HELPER = """import sys
from docker.container_runtime import Database, load_settings
db = Database(load_settings())
try:
    db.open(purpose="dump")
    print(db.query(sys.stdin.read(), admin=sys.argv[1] == "admin"))
finally:
    db.close()
"""


# What an agent's shell in the container sees: no owner on loopback or on the
# container's own address, for reads or for a write with a forged Origin.
AGENT_LOOPBACK_PROBE = """import json, socket, urllib.error, urllib.request
def call(base, path, method="GET"):
    host = base.split("//", 1)[1]
    request = urllib.request.Request(base + path, method=method, data=b"{}" if method != "GET" else None,
                                     headers={"Host": host, "Origin": base, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
bases = ["http://127.0.0.1:8000", "http://localhost:8000"]
try:
    bases.append("http://" + socket.gethostbyname(socket.gethostname()) + ":8000")
except OSError:
    pass
for base in bases:
    status, body = call(base, "/api/v1/auth/status")
    auth = json.loads(body)
    assert status == 200 and auth["is_admin"] is False and auth["local_access"] is False, (base, auth)
    for path, method in (("/api/v1/workspace/config", "GET"), ("/api/v1/workspace/config", "POST"),
                         ("/api/v1/settings/application-updates", "GET")):
        status, _ = call(base, path, method)
        assert status in (401, 403), (base, path, method, status)
"""


class Check:
    def __init__(self, image, artifacts, probe_interval=None):
        self.image = image
        self.probe_interval = probe_interval
        self.artifacts = artifacts
        self.artifacts.mkdir(parents=True, exist_ok=True)
        self.prefix = "shuffle-pg-check-" + uuid.uuid4().hex[:10]
        self.containers = []
        self.volumes = []
        self.networks = []
        self.results = []
        self.workspaces = {}
        self.started = time.monotonic()

    def mark(self, label):
        # Elapsed time in the job log: where a slow run spent its minutes.
        print(f"TIME: {time.monotonic() - self.started:6.1f}s {label}", flush=True)

    def docker(self, *args, input=None, check=True, timeout=120):
        result = subprocess.run(["docker", *map(str, args)], input=input,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                timeout=timeout)
        if check and result.returncode:
            # Do not include command arguments: they can contain test credentials.
            raise RuntimeError("Docker operation failed: " + result.stderr.decode(errors="replace")[-2500:])
        return result

    def volume(self):
        name = self.prefix + "-v" + str(len(self.volumes))
        self.docker("volume", "create", name)
        self.volumes.append(name)
        return name

    def launch(self, volume, *, env=None, command=(), user=None, network="none", chrome=False, mounts=()):
        name = self.prefix + "-c" + str(len(self.containers))
        if volume not in self.workspaces:
            self.workspaces[volume] = self.volume()
        args = ["run", "-d", "--name", name, "--network", network,
                "--stop-timeout", "120", "--shm-size", "256m",
                "--mount", f"type=volume,src={volume},dst=/data",
                "--mount", f"type=volume,src={self.workspaces[volume]},dst=/workspace",
                "-e", "START_CHROME=" + ("1" if chrome else "0")]
        for key, value in (env or {}).items():
            args.extend(["-e", f"{key}={value}"])
        for mount in mounts:
            args.extend(["--mount", mount])
        if user:
            args.extend(["--user", user])
        self.containers.append(name)
        self.docker(*args, self.image, *command)
        return name

    def launch_compose(self, volume):
        # Exercise Compose's real producer, not a docker-run fixture pretending
        # to have Compose's internal discovery labels. Only owned fixture data
        # is reused; no host .env, interpolated settings or credentials enter it.
        name = self.prefix + "-c" + str(len(self.containers))
        compose_file = self.artifacts / "backup-compose.json"
        compose_file.write_text(json.dumps({
            "services": {"ai-shuffle": {
                "image": self.image, "container_name": name,
                "network_mode": "none", "stop_grace_period": "120s", "shm_size": "256m",
                "environment": {"START_CHROME": "0"},
                "volumes": ["data:/data", "workspace:/workspace"],
            }},
            "volumes": {
                "data": {"external": True, "name": volume},
                "workspace": {"external": True, "name": self.workspaces[volume]},
            },
        }))
        self.containers.append(name)
        self.docker("compose", "--project-name", self.prefix, "--file", str(compose_file),
                    "up", "--detach", "--no-build", "--pull", "never")
        return name, compose_file

    def state(self, container):
        return json.loads(self.docker("inspect", "--format", "{{json .State}}", container).stdout)

    def ready(self, container, timeout=180):
        deadline = time.monotonic() + timeout
        probe = "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/health/ready',timeout=3).read().decode())"
        while time.monotonic() < deadline:
            assert self.state(container)["Running"], "Container exited before the application was ready"
            result = self.docker("exec", container, "python", "-c", probe, check=False, timeout=10)
            if result.returncode == 0:
                body = json.loads(result.stdout)
                assert body["status"] == "ready" and body["checks"]["database"] == "ok"
                return
            # Each probe is one docker exec; a short interval stops waiting
            # soon after the app is ready, never sooner.
            time.sleep(0.5)
        raise TimeoutError("Application did not become ready")

    def exited(self, container, *, success, timeout=120):
        result = self.docker("wait", container, timeout=timeout)
        code = int(result.stdout)
        assert (code == 0) == success, f"Unexpected container exit code {code}"
        assert not self.state(container)["OOMKilled"], "Container was OOM-killed"

    def stop(self, container):
        self.docker("stop", "--time", "120", container, timeout=130)
        self.exited(container, success=True)

    def sql(self, container, query, uid="99:100", *, admin=False):
        result = self.docker("exec", "-i", "--user", uid, container, "python", "-c", SQL_HELPER,
                             "admin" if admin else "app", input=query.encode())
        return result.stdout.decode().strip()

    def inspect_volume(self, volume, code, *, input=None):
        return self.docker("run", "--rm", "-i", "--network", "none", "--entrypoint", "python",
                           "--mount", f"type=volume,src={volume},dst=/data", self.image,
                           "-c", code, input=input)

    def system_id(self, container):
        result = self.docker("exec", "--user", "99:100", container, "pg_controldata", "/data/postgres/data")
        match = re.search(rb"Database system identifier:\s+(\d+)", result.stdout)
        assert match, "Cluster identity missing from pg_controldata"
        return match.group(1)

    def passed(self, name):
        self.results.append(name)
        print("PASS:", name, f"(+{time.monotonic() - self.started:.0f}s)", flush=True)

    def updater_lifecycle(self):
        """A synthetic signed release, real builds/install/PG and supervisor exec.

        Runs only on GitHub's disposable candidate; no production key/feed,
        host worker config or existing data is used or modified.
        """
        # Direct script execution puts scripts/, not the repo, on sys.path.
        sys.path.insert(0, str(ROOT))
        from scripts.source_archive import build
        # CI tools are deliberately absent from the packaged image/source archive.
        # Bind only this fixture, outside /app, for both preparation and every
        # later exec. A container mount survives the supervisor's source execve.
        fixture = "/updater-candidate-fixture.py"
        fixture_mount = (f"type=bind,src={(ROOT / 'scripts/ci/updater_candidate_fixture.py').resolve(strict=True)},"
                         f"dst={fixture},readonly")
        archive = self.artifacts / "updater-source.zip"
        revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, check=True,
                                  capture_output=True, text=True).stdout.strip()
        build(revision, archive)
        volume = self.volume()
        initial = self.launch(volume)
        self.ready(initial)
        identity = self.system_id(initial)
        self.sql(initial, "CREATE TABLE updater_lifecycle_check (value text); INSERT INTO updater_lifecycle_check VALUES ('retained');")
        self.stop(initial)
        self.mark("updater: initial install stopped; preparing the synthetic release")
        # A separate offline preparation process: the supervisor is stopped, so
        # no two processes can race state.json or own the managed database.
        # Track it even if docker run times out; cleanup must stop its builds
        # before removing the disposable volume and must retain its logs.
        preparation = self.prefix + "-c" + str(len(self.containers))
        self.containers.append(preparation)
        try:
            prepared = self.docker("run", "--name", preparation, "--network", "bridge", "--user", "99:100",
                                   "--entrypoint", "python", "-e", "DATA_DIR=/data", "-e", "AI_SHUFFLE_UPDATER_FIXTURE=1",
                                   "--mount", f"type=volume,src={volume},dst=/data",
                                   "--mount", fixture_mount,
                                   "--mount", f"type=bind,src={archive.resolve()},dst=/fixture-source.zip,readonly",
                                   self.image, fixture, "prepare", "/fixture-source.zip", timeout=900)
            # The producer's own stage timings (pip, npm, UI build, cache hits).
            (self.artifacts / "updater-prepare.json").write_bytes(prepared.stdout)
            try:
                stages = json.loads(prepared.stdout.decode().strip().splitlines()[-1])["stages"]
                print("TIME: updater build stages:", ", ".join(
                    f"{item['stage']}={item['elapsed_ms'] / 1000:.1f}s/{item['outcome']}" for item in stages), flush=True)
            except (ValueError, LookupError, TypeError):
                pass  # timings are diagnostics; the fixture already asserted the result
            self.mark("updater: synthetic release built and staged")
        finally:
            self.docker("cp", initial + ":/data/application-updates/build.log",
                        self.artifacts / "updater-build.log", check=False)
        public = self.artifacts / "updater-ci-public.pem"
        self.docker("cp", initial + ":/data/application-updates/ci-public.pem", public)
        env = {"AI_SHUFFLE_UPDATER_FIXTURE": "1"}
        if self.probe_interval is not None:
            env["AI_SHUFFLE_TEST_ONLY_READY_PROBE_SECONDS"] = str(self.probe_interval)
        app = self.launch(volume, chrome=True, env=env,
                          mounts=[fixture_mount,
                                  f"type=bind,src={public.resolve()},dst=/app/docker/application-update-key.pem,readonly"])
        try:
            self.ready(app)
            self.mark("updater: resident app ready")
            self.docker("exec", "--user", "99:100", app, "python", fixture, "updater-ready")
            self.mark("updater: resident updater finished its first pass")
            self.docker("exec", "--user", "99:100", app, "python", fixture, "install")
            installed = self.docker("exec", "--user", "99:100", app, "python", fixture, "installed", timeout=260)
            (self.artifacts / "updater-installed.json").write_bytes(installed.stdout)
            self.ready(app)
            self.mark("updater: signed source installed and ready")
            assert self.system_id(app) == identity
            assert self.sql(app, "SELECT value FROM updater_lifecycle_check;") == "retained"
            # This CI-owned container restart is deliberately not an app/API
            # action. Normal process-start handover must verify the signed,
            # healthy source and close every prior lifecycle owner first.
            self.stop(app)
            stopped = self.state(app)
            assert not stopped["Running"] and stopped["ExitCode"] == 0
            (self.artifacts / "updater-container-stop.json").write_text(json.dumps(stopped))
            available_lock = ("from docker.container_runtime import ClusterLock; from pathlib import Path; "
                              "lock=ClusterLock(Path('/data/postgres/lifecycle.lock')); "
                              "assert lock.acquire(); lock.close()")
            self.docker("run", "--rm", "--network", "none", "--user", "99:100", "--entrypoint", "python",
                        "--mount", f"type=volume,src={volume},dst=/data", self.image, "-c", available_lock)
            self.mark("updater: container stopped for the controlled restart")
            self.docker("start", app)
            self.ready(app)
            restarted =self.docker("exec", "--user", "99:100", app, "python", fixture, "restarted", timeout=260)
            (self.artifacts / "updater-restarted.json").write_bytes(restarted.stdout)
            self.ready(app)
            assert self.system_id(app) == identity
            assert self.sql(app, "SELECT value FROM updater_lifecycle_check;") == "retained"
            # The new resident owns the same cluster, not a daemonized second PG.
            lock_probe = ("from docker.container_runtime import ClusterLock; from pathlib import Path; "
                          "lock=ClusterLock(Path('/data/postgres/lifecycle.lock')); assert not lock.acquire()")
            self.docker("exec", "--user", "99:100", app, "python", "-c", lock_probe)
        finally:
            try:
                captured = self.docker("exec", "--user", "99:100", app, "python", fixture, "diagnose",
                                       check=False, timeout=20)
                evidence = captured.stdout or json.dumps({"unavailable": "diagnostic process failed"}).encode()
            except subprocess.TimeoutExpired:
                evidence = b'{"unavailable":"diagnostic process timed out"}'
            (self.artifacts / "updater-lifecycle.json").write_bytes(evidence)
            # Shell/egress/Chromium failures are not in the app's Docker log.
            # Retain this disposable browser's log on failure as well as success.
            try:
                self.docker("cp", app + ":/home/appuser/.config/chrome.log",
                            self.artifacts / "updater-chrome.log", check=False, timeout=20)
            except subprocess.TimeoutExpired:
                pass  # evidence collection must not mask the lifecycle failure
        self.stop(app)
        self.passed("synthetic signed source: real pip/npm assembly, warm tools/browser hits, app-only install keeps "
                    "resident revision; controlled container restart loads the signed source supervisor and preserves "
                    "PG identity/data, exclusive lifetime lock and single app/browser/PG owners")

    def fresh_persistence_and_restore(self):
        volume = self.volume()
        app = self.launch(volume, chrome=True)
        self.ready(app)
        assert self.sql(app, "SHOW server_version;").startswith("16.")
        assert self.sql(app, "SELECT rolsuper FROM pg_roles WHERE rolname=current_user;") == "f"
        assert self.sql(app, "SELECT extname FROM pg_extension WHERE extname='pg_trgm';") == "pg_trgm"
        assert self.sql(app, "SHOW listen_addresses;") in ("127.0.0.1", "localhost", "127.0.0.1,::1")
        for binary in ("postgres", "initdb", "pg_ctl", "pg_dump", "pg_restore", "psql"):
            assert b" 16." in self.docker("exec", app, binary, "--version").stdout
        self.docker("exec", "--user", "99:100", app, "python", "-c",
                    "from pathlib import Path; import os,stat; s=Path('/data/postgres/data').stat(); assert s.st_uid==os.getuid()==99; assert stat.S_IMODE(s.st_mode)==0o700")
        identity = self.system_id(app)
        self.sql(app, "CREATE TABLE container_persistence_check (value text); INSERT INTO container_persistence_check VALUES ('retained');")
        self.passed("fresh one-container boot, PG16 clients/extension, non-superuser role and private storage")

        # Real local browser: render and operate the actual bundled UI/backend.
        self.docker("exec", "--user", "99:100", app, "python", "-c",
                    "from pathlib import Path; Path('/workspace/container-onboarding-check').mkdir(exist_ok=True)")
        script = ROOT / "tests/integration/container_ui_smoke.mjs"
        self.docker("cp", script, app + ":/tmp/container-ui-smoke.mjs")
        try:
            self.docker("exec", "--user", "99:100", app, "node", "/tmp/container-ui-smoke.mjs", timeout=120)
        finally:
            # Keep the failing page too; it explains stale selectors and UI errors.
            self.docker("cp", app + ":/tmp/container-ui.png", self.artifacts / "container-ui.png", check=False)
        self.passed("bundled UI initialization and onboarding write through the real browser")

        self.docker("restart", "--time", "90", app, timeout=100)
        self.ready(app)
        assert self.system_id(app) == identity
        assert self.sql(app, "SELECT value FROM container_persistence_check;") == "retained"
        self.stop(app)
        recreated = self.launch(volume)
        self.ready(recreated)
        assert self.system_id(recreated) == identity
        assert self.sql(recreated, "SELECT value FROM container_persistence_check;") == "retained"
        # Persistence is read from the database: an in-container process is
        # never the owner on loopback, so it cannot read the owner API.
        saved = self.sql(recreated, "SELECT value FROM system_settings WHERE key LIKE 'workspace_path%';")
        assert "/workspace/container-onboarding-check" in saved.splitlines(), saved
        self.docker("exec", "--user", "99:100", recreated, "python", "-c", AGENT_LOOPBACK_PROBE)
        self.passed("graceful restart and recreation preserve cluster identity, data and UI-authored workspace "
                    "settings; an in-container process gets no owner access on loopback")

        # Dump stdout must be only the custom archive, not entrypoint diagnostics.
        archive = self.docker("exec", "--user", "99:100", recreated, "python", RUNTIME,
                              "dump", "--file", "-").stdout
        assert archive.startswith(b"PGDMP"), "Dump stream is not a PostgreSQL custom archive"
        self.stop(recreated)
        compose_app, compose_file = self.launch_compose(volume)
        self.ready(compose_app)
        assert self.sql(compose_app, "SELECT value FROM container_persistence_check;") == "retained"
        host_backup = self.artifacts / "host-helper.dump"
        helper_env = dict(os.environ, COMPOSE_PROJECT_NAME=self.prefix,
                          COMPOSE_FILE=str(compose_file))
        helper = subprocess.run(["bash", str(ROOT / "tools/backup-db.sh"), str(host_backup)], env=helper_env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        helper_log = re.sub(rb"postgres(?:ql)?://[^\s]+", b"[redacted-database-url]",
                            helper.stdout + helper.stderr)
        (self.artifacts / "host-helper.log").write_bytes(helper_log)
        assert helper.returncode == 0, "Host backup helper failed: " + helper_log.decode(errors="replace")
        # Restore the helper's actual artifact below, not a separately seeded
        # archive that would prove only the consumer's half of this path.
        archive = host_backup.read_bytes()
        assert archive.startswith(b"PGDMP"), "Host backup helper corrupted the custom dump"
        host_backup.unlink()
        self.stop(compose_app)
        self.docker("start", recreated)
        self.ready(recreated)
        self.passed("host backup helper discovers a real Compose service and emits a custom dump")
        fixture = self.volume()
        self.inspect_volume(fixture, "from pathlib import Path; import sys; p=Path('/data/fixture.dump'); p.write_bytes(sys.stdin.buffer.read()); p.chmod(0o644)", input=archive)
        self.docker("exec", "-e", "BACKUP_DIR=/data/acceptance-backups", recreated,
                    "bash", "/app/scripts/backup.sh", timeout=180)
        self.docker("exec", "--user", "99:100", recreated, "python", "-c",
                    "from pathlib import Path; import stat,tarfile; "
                    "p=Path('/data/acceptance-backups'); files=list(p.iterdir()); "
                    "assert any('settings-' in f.name for f in files); "
                    "assert all(stat.S_IMODE(f.stat().st_mode)==0o600 for f in files if f.is_file()); "
                    "t=next(p.glob('ai-shuffle-data-*.tar.gz')); "
                    "assert not any(n.startswith('./postgres/data') for n in tarfile.open(t).getnames())")
        self.passed("online dump stream and packaged full-backup script work without exposing PostgreSQL")

        destination = self.volume()
        restored = self.launch(destination, command=("restore", "--file", "/fixture/fixture.dump"),
                               mounts=(f"type=volume,src={fixture},dst=/fixture,readonly",))
        self.exited(restored, success=True, timeout=180)
        # Restore matching app keys/identity from the real full-backup artifact,
        # preserving the NEW cluster's mode binding and database credentials.
        recover_files = (
            "from pathlib import Path; import subprocess; "
            "archives=list(Path('/source/acceptance-backups').glob('ai-shuffle-data-*.tar.gz')); "
            "assert len(archives)==1; "
            "subprocess.run(['tar','-xzf',str(archives[0]),'-C','/data','--numeric-owner',"
            "'--exclude=./postgres','--exclude=./database-mode.json'],check=True); "
            "assert Path('/data').stat().st_uid==Path('/source').stat().st_uid; "
            "assert Path('/data/.credential-keys').stat().st_uid==Path('/source/.credential-keys').stat().st_uid"
        )
        self.docker("run", "--rm", "--network", "none", "--entrypoint", "python",
                    "--mount", f"type=volume,src={volume},dst=/source,readonly",
                    "--mount", f"type=volume,src={destination},dst=/data",
                    self.image, "-c", recover_files)
        restored_app = self.launch(destination)
        self.ready(restored_app)
        assert self.sql(restored_app, "SELECT value FROM container_persistence_check;") == "retained"
        assert self.system_id(restored_app) != identity
        self.stop(restored_app)
        duplicate_restore = self.launch(destination, command=("restore", "--file", "/fixture/fixture.dump"),
                                        mounts=(f"type=volume,src={fixture},dst=/fixture,readonly",))
        self.exited(duplicate_restore, success=False)
        self.passed("offline logical restore into fresh cluster succeeds; nonempty destination restore is refused")

        # A valid dump referencing a source-only role must fail transactionally
        # on a fresh destination (policy role references survive --no-privileges).
        self.sql(recreated, "CREATE ROLE container_missing_restore_role;", admin=True)
        self.sql(recreated, "CREATE TABLE container_restore_failure (value text); "
                 "CREATE POLICY source_only ON container_restore_failure TO container_missing_restore_role USING (true);")
        failed_archive = self.docker("exec", "--user", "99:100", recreated, "python", RUNTIME,
                                     "dump", "--file", "-").stdout
        self.failure_fixture = self.volume()
        self.inspect_volume(self.failure_fixture,
            "from pathlib import Path; import sys; p=Path('/data/failure.dump'); p.write_bytes(sys.stdin.buffer.read()); p.chmod(0o644)",
            input=failed_archive)

        # A real unexpected database death must fence the app, then recover WAL.
        self.docker("exec", "--user", "99:100", recreated, "python", "-c",
                    "from pathlib import Path; import os,signal; os.kill(int(Path('/data/postgres/data/postmaster.pid').read_text().splitlines()[0]),signal.SIGKILL)")
        self.exited(recreated, success=False)
        recovered = self.launch(volume)
        self.ready(recovered)
        assert self.sql(recovered, "SELECT value FROM container_persistence_check;") == "retained"
        assert self.system_id(recovered) == identity
        self.stop(recovered)
        self.passed("unexpected PostgreSQL death stops the app; normal PostgreSQL recovery preserves committed data")

        # Modify only our stopped disposable volume; never a user's data.
        self.inspect_volume(volume, r"from pathlib import Path; Path('/data/postgres/data/PG_VERSION').write_text('17\n')")
        incompatible = self.launch(volume)
        self.exited(incompatible, success=False)
        self.inspect_volume(volume, r"from pathlib import Path; assert Path('/data/postgres/data/PG_VERSION').read_text()=='17\n'; assert Path('/data/postgres/data/global/pg_control').is_file()")
        self.passed("wrong PostgreSQL major fails closed without rewriting the old cluster")

    def identity_and_failure_safety(self):
        volume = self.volume()
        mapped = self.launch(volume, env={"PUID": "12345", "PGID": "12346"})
        self.ready(mapped)
        self.docker("exec", "--user", "12345:12346", mapped, "python", "-c",
                    "from pathlib import Path; import os; assert Path('/data/postgres/data').stat().st_uid==os.getuid()==12345")
        self.stop(mapped)
        direct = self.launch(self.volume(), user="1000:1000", env={"PUID": "1000", "PGID": "1000"})
        self.ready(direct)
        self.stop(direct)
        self.passed("custom Unraid PUID/PGID and explicit non-root Docker user boot successfully")

        legacy = self.volume()
        self.inspect_volume(legacy, "from pathlib import Path; import os; p=Path('/data/instance_id'); p.write_text('retained-install'); os.chown(p,99,100); os.chown('/data',99,100)")
        ambiguous = self.launch(legacy)
        self.exited(ambiguous, success=False)
        self.inspect_volume(legacy, "from pathlib import Path; assert Path('/data/instance_id').read_text()=='retained-install'; assert not Path('/data/postgres/data/PG_VERSION').exists()")

        invalid_source = self.volume()
        self.inspect_volume(invalid_source, "from pathlib import Path; Path('/data/bad.dump').write_text('not a PostgreSQL archive')")
        destination = self.volume()
        bad_restore = self.launch(destination, command=("restore", "--file", "/fixture/bad.dump"),
                                  mounts=(f"type=volume,src={invalid_source},dst=/fixture,readonly",))
        self.exited(bad_restore, success=False)
        self.inspect_volume(destination, "from pathlib import Path; assert not Path('/data/postgres/data/PG_VERSION').exists()")
        failed_destination = self.volume()
        failed_restore = self.launch(failed_destination, command=("restore", "--file", "/fixture/failure.dump"),
                                     mounts=(f"type=volume,src={self.failure_fixture},dst=/fixture,readonly",))
        self.exited(failed_restore, success=False)
        blocked = self.launch(failed_destination)
        self.exited(blocked, success=False)
        self.passed("legacy data is protected; invalid archives leave no cluster; failed restore transactions fence normal startup")

    def removed_environment_regression(self):
        volume = self.volume()
        app = self.launch(volume, env={
            "DATABASE_URL": "postgresql://unused:synthetic@external.invalid/production",
            "DATABASE_MODE": "external", "POSTGRES_HOST": "external.invalid",
            "POSTGRES_PORT": "invalid", "POSTGRES_PASSWORD": "synthetic-ignored",
            "PGHOSTADDR": "203.0.113.1", "PGSERVICE": "must-not-be-used",
        })
        self.ready(app)
        assert self.sql(app, "SELECT current_user;") == "ai_shuffle"
        assert self.sql(app, "SELECT inet_server_addr();") == "127.0.0.1"
        probe = (
            "from app.core.config import settings; "
            "c=settings.get_database_connection(); "
            "assert c['host']==c['hostaddr']=='127.0.0.1'; "
            "assert c['user']=='ai_shuffle'; "
            "assert not any(k.startswith(('database_','postgres_')) for k in type(settings).model_fields)"
        )
        self.docker("exec", "--user", "99:100", app, "python", "-c", probe)
        self.stop(app)
        self.inspect_volume(volume, "from pathlib import Path; assert not Path('/data/managed-postgres.json').exists()")
        retained = self.volume()
        self.inspect_volume(retained, "from pathlib import Path; import os; "
            "p=Path('/data/database-mode.json'); p.write_text('{\"version\":1,\"mode\":\"external\"}'); "
            "p.chmod(0o600); os.chown(p,99,100); os.chown('/data',99,100)")
        blocked = self.launch(retained)
        self.exited(blocked, success=False)
        self.inspect_volume(retained, "from pathlib import Path; assert not Path('/data/postgres').exists()")
        self.passed("inherited database environment is ignored; descriptor selects embedded DB; legacy external state is preserved and refused")

    def cleanup(self):
        for name in reversed(self.containers):
            captured = self.docker("logs", name, check=False)
            logs = captured.stdout + captured.stderr
            logs = re.sub(rb"postgres(?:ql)?://[^\s]+", b"[redacted-database-url]", logs)
            (self.artifacts / (name + ".log")).write_bytes(logs)
            state = self.docker("inspect", "--format", "{{json .State}}", name, check=False)
            (self.artifacts / (name + ".state.json")).write_bytes(state.stdout)
            metadata = self.docker("run", "--rm", "--network", "none", "--volumes-from", name,
                "--entrypoint", "python", self.image, "-c",
                "from pathlib import Path; import json; "
                "paths=[Path('/data'),Path('/workspace')]+list(Path('/data').glob('*'))[:12]; "
                "print(json.dumps([{'path':str(p),'uid':p.lstat().st_uid,'gid':p.lstat().st_gid,"
                "'mode':oct(p.lstat().st_mode & 0o777),'bytes':p.lstat().st_size} "
                "for p in paths if p.exists()]))", check=False)
            (self.artifacts / (name + ".storage.json")).write_bytes(metadata.stdout)
            self.docker("rm", "--force", "--volumes", name, check=False)
        for name in self.volumes:
            self.docker("volume", "rm", name, check=False)
        for name in self.networks:
            self.docker("network", "rm", name, check=False)
        (self.artifacts / "results.json").write_text(json.dumps(self.results, indent=2) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--artifacts", type=Path, required=True)
    # PR CI runs the two groups on separate runners at once (container-postgres.yml);
    # the release paths run both in one go. The groups share no container or volume.
    parser.add_argument("--phases", choices=("all", "lifecycle", "updater"), default="all",
                        help="lifecycle: boot, restore, identity and environment checks; updater: the signed update")
    # Only the pull request lane passes this; the release paths check the real 30 s timing.
    parser.add_argument("--test-only-probe-interval", type=int, default=None, metavar="SECONDS",
                        help="the updater check's supervisor probes the application every SECONDS instead of every 30")
    args = parser.parse_args()
    check = Check(args.image, args.artifacts, args.test_only_probe_interval)
    lifecycle = args.phases in ("all", "lifecycle")
    try:
        check.docker("image", "inspect", args.image)
        if lifecycle:
            check.fresh_persistence_and_restore()
        if args.phases in ("all", "updater"):
            check.updater_lifecycle()
        if lifecycle:
            # Needs the failing archive fresh_persistence_and_restore made.
            check.identity_and_failure_safety()
            check.removed_environment_regression()
    finally:
        check.cleanup()


if __name__ == "__main__":
    main()

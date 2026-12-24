"""Single-container PostgreSQL lifecycle and database-only maintenance.

No app startup imports, shell credential parsing, automatic recovery edits, or
external restore. Run as appuser (root is dropped before opening a database).
The lifetime lock belongs to the supervisor, never to a daemonized child.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import BinaryIO


MAJOR = "16"
# Health supervision: `restart: unless-stopped` only restarts an exited
# container, so the application is probed here every READY_PROBE_INTERVAL.
# Until the first successful /health/ready it is probed every
# READY_PROBE_STARTUP_INTERVAL. A start not ready for
# READY_PROBE_STARTUP_SECONDS (15 minutes) will not finish, and the app is
# restarted (an update's failed first start rolls back). That limit is time,
# not a number of probes: how often the app is probed must never decide how
# long a slow but healthy start may take.
# An update's first start is confirmed, and its rollback copy of the database
# deleted, only after UPDATE_HOLD_SECONDS of ready answers without a failed
# one. Until then it counts as starting: a crash rolls it back.
# After that, readiness only reports: a worker busy with many agents can miss
# /health/ready (database or executor saturated) and is never killed for it
# (#436). It is restarted only when /health/live, answered by the event loop
# alone, fails LIVE_PROBE_FAILURES times in a row (5 minutes): a frozen
# interpreter. An application without /health/live (404) falls back to
# readiness. Each probe is one cheap loopback GET.
READY_PROBE_INTERVAL = 30.0
READY_PROBE_TIMEOUT = 5.0
READY_PROBE_FAILURES = 4  # consecutive readiness failures logged as "not ready"
READY_PROBE_STARTUP_INTERVAL = 1.0
READY_PROBE_STARTUP_SECONDS = 900.0
UPDATE_HOLD_SECONDS = 30.0
UPDATE_HOLD_TEST_VARIABLE = "AI_SHUFFLE_TEST_ONLY_UPDATE_HOLD_SECONDS"
LIVE_PROBE_TIMEOUT = 10.0
LIVE_PROBE_FAILURES = 10
# Thread states, a SIGUSR1 stack dump and (when installed) py-spy are captured
# at this many liveness failures in a row and again before the stop.
FREEZE_CAPTURE_AT = 2
PY_SPY_TIMEOUT = 30
# faulthandler writes its SIGUSR1 dump from the signal handler; this gives it
# time to land before the next step (a stop's SIGTERM) arrives.
STACK_DUMP_SETTLE = 1.0
APP_USER = "ai_shuffle"
APP_DB = "ai_shuffle"
ADMIN = "shuffle_admin"


class StopFlag:
    """A stop request that a signal handler can set without taking a lock (#1317).

    Python runs a signal handler in the main thread between two bytecodes. A
    threading.Event takes its internal lock in both wait() and set(), and that
    lock is not reentrant. When SIGTERM lands while the main thread is inside
    STOP.wait() holding it, a handler calling Event.set() waits forever on its
    own thread: the supervisor never stops the app, and docker kills the whole
    container (exit 137) when the stop timeout runs out. set() here is a single
    attribute store; wait() polls in short sleeps, which a signal interrupts.
    """

    POLL_SECONDS = 0.05

    def __init__(self):
        self._stopped = False

    def set(self):
        self._stopped = True

    def clear(self):
        self._stopped = False

    def is_set(self):
        return self._stopped

    def wait(self, timeout=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self._stopped:
            remaining = self.POLL_SECONDS if deadline is None else deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(self.POLL_SECONDS, remaining))
        return self._stopped


STOP = StopFlag()
APP_STOP_SECONDS = 30
# Hand-over (#1821). An image that provides "source-supervisor" starts the
# active update's own copy of this file, passing SHUFFLE_HANDED_OVER (the
# revision), SHUFFLE_IMAGE_DIR (its image.json and trust key) and
# SHUFFLE_HANDOVER (this protocol number). Every later copy of this file must
# keep accepting what protocol 1 images pass, because those images stay in the
# field. SHUFFLE_SOURCE_SUPERVISOR=0 in the container settings turns it off.
HANDOVER_PROTOCOL = "1"
HANDOVER_TRIAL = "handover.json"
_handover_confirmed = False
# Opt-in agent account split (#1957, agent_isolation.py). With it on, the
# supervisor itself runs with a PATH of root-owned directories only; the app
# and its children get the image's full PATH back from this.
_agent_path = None
_isolation = None
_ISOLATION_FILE = Path(__file__).with_name("agent_isolation.py")


# An application update copies the database before the new code first starts
# and puts the copy back if that start fails (docker/application_updates.py).
ROLLBACK_PATTERN = r"^ai_shuffle_(rollback|failed)_[0-9a-f]{12}$"
SNAPSHOT_MARGIN = 256 * 1024**2
SNAPSHOT_TIMEOUT = 1800
# Copy-on-write copies. Where the data volume can share file blocks (btrfs,
# XFS reflink, ZFS block cloning), the copy is a clone of the stopped cluster
# directory instead of CREATE DATABASE ... FILE_COPY: seconds and no extra
# space for a database of any size. Field measurement, 59 GB database on
# btrfs: one update was down for 296 s, nearly all of it FILE_COPY; cloning
# the same directory durably (_clone_tree) takes 24 s.
#
# A first start that fails is put right by whichever supervisor starts next,
# and during a first start that is the IMAGE's own copy of this file, never an
# update's (application_updates.handover_target). A supervisor older than this
# feature finds no database of the copy's name and blocks the worker. So a
# clone is taken only on an image that names CLONE_CAPABILITY: its own
# supervisor can put a clone back. Older images keep FILE_COPY.
CLONE_CAPABILITY = "database-clone-v1"
CLONE_DIRECTORY = "update-copies"  # beside the cluster: same filesystem
# Written into a finished clone. After the swap it is in the live cluster and
# says the swap happened, which makes an interrupted restore repeatable.
CLONE_MARKER = "shuffle-update-copy.json"
CLONE_WORKERS = 8
_FICLONE = 0x40049409  # _IOW(0x94, 9, int): the same on x86_64 and aarch64
_RENAME_EXCHANGE = 2
# An application that exits or stops answering readiness is restarted in place,
# without restarting the container, at most this often. Past that the
# supervisor exits and the container's restart policy takes over (#2112).
RELAUNCH_LIMIT = 3
RELAUNCH_WINDOW = 15 * 60.0
# #533: a disposable shutdown checkpoint took 30.7s (22.4s in fsync) under
# two bounded same-volume writers. Give slow but progressing checkpoints room
# without disabling the forced-stop fence. Compose/docker run allow 120s for
# app (30+5), Chromium (5+5), PostgreSQL (60+5), and supervisor overhead.
PG_FAST_SHUTDOWN_TIMEOUT = 60
# Checkpoint and WAL settings, passed on every start so existing clusters pick
# them up. The 1 GB / 5 minute defaults forced a checkpoint every few seconds
# under load, and after each checkpoint the first write to every page logs a
# full 8 KB page image; a large trigram GIN index made that most of the WAL
# (#436). The PGDG postgresql-16 package is built with lz4. Keep in step with
# walSettingArgs in desktop/src/main/postgres.ts.
WAL_SETTINGS = ("max_wal_size=4GB", "checkpoint_timeout=15min",
    "checkpoint_completion_target=0.9", "wal_compression=lz4",
    # Per-start defaults also reach existing managed clusters. Maintenance may
    # explicitly raise statement_timeout; lease transactions set shorter limits.
    "statement_timeout=30s", "lock_timeout=5s", "idle_in_transaction_session_timeout=30s")
# For a throwaway cluster only (see Database): nothing waits for the disk. A
# PostgreSQL crash can lose its last commits and a machine crash can corrupt it;
# its data is deleted anyway. A clean stop and a later start lose nothing.
UNFLUSHED_SETTINGS = ("fsync=off", "synchronous_commit=off", "full_page_writes=off")
# Offline commands retain their existing 900s/1800s process deadlines. Do not
# cancel an index restore or FILE_COPY at the ordinary 30s query deadline.
OFFLINE_SQL_OPTIONS = (
    "-c statement_timeout=0 -c lock_timeout=0 -c idle_in_transaction_session_timeout=0"
)


def _rollback_name(name, kind):
    if not re.fullmatch(ROLLBACK_PATTERN, name) or not name.startswith(f"ai_shuffle_{kind}_"):
        raise RuntimeFailure("invalid update database name")


class RuntimeFailure(Exception):
    """Deliberately secret-free operator diagnostic."""


class RestartRejected(RuntimeFailure):
    """Preflight failed before any request could quiesce the running worker.

    ``reason`` is shown to the user when it says what to do next."""

    def __init__(self, message, reason=None):
        super().__init__(message)
        self.reason = reason


def log(message):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{stamp} container runtime: {message}", file=sys.stderr, flush=True)


def _telemetry_log(message):
    # Optional diagnostics must never change snapshot/spawn control flow. In
    # particular, a successful Popen must still return its now-running child.
    try:
        log(message)
    except Exception:
        pass


def load_startup_settings():
    """Only mount paths, from image-installed dependencies; no app imports.

    Keep the same environment/.env precedence as Settings. Values are data,
    never Python or shell code. The full application settings load after drop.
    """
    from pathlib import Path  # local namespace also supports standalone spec loaders
    from pydantic_settings import BaseSettings
    from types import SimpleNamespace

    class Paths(BaseSettings):
        data_dir: Path | None = None
        workspace_dir: Path | None = None
        model_config = {"extra": "ignore", "env_file_encoding": "utf-8"}

    ref = os.environ.get("AI_SHUFFLE_ENV_FILE", "").strip()
    paths = Paths(_env_file=ref if ref and os.path.isfile(ref) else ".env")
    # Match platform.py's container detection and Linux/macOS local overrides.
    local = os.environ.get("LOCAL_MODE", "").lower()
    docker = local in {"false", "0", "no"} or (
        local not in {"true", "1", "yes"} and (
            Path("/.dockerenv").exists() or os.environ.get("USER") == "appuser"
            or os.environ.get("HOME") == "/home/appuser"
            or all(Path(p).exists() for p in ("/data", "/workspace", "/app"))))
    home = Path.home()
    if docker:
        data, workspace = Path("/data"), Path("/workspace")
    else:
        data = (home / "Library/Application Support/ai-shuffle" if sys.platform == "darwin"
                else Path(os.environ.get("XDG_DATA_HOME") or home / ".local/share") / "ai-shuffle")
        workspace = home / "ai-shuffle-workspace"
    return SimpleNamespace(effective_data_dir=paths.data_dir or data,
                           effective_workspace_dir=paths.workspace_dir or workspace)


def load_settings():
    # This uses Pydantic's sources and the app's normalization, including the
    # explicit-fields set (which includes env-file values even equal to defaults).
    from app.core.config import Settings, _resolve_env_file
    return Settings(_env_file=_resolve_env_file())


def safe_path(path):
    """Refuse symlinks in every existing path component; do not resolve them."""
    path = Path(os.path.abspath(path))
    for item in reversed((path, *path.parents)):
        if item.is_symlink():
            raise RuntimeFailure("symlinked database storage is not supported")
    return path


def check_owned(path, *, directory=False, private=True, missing_ok=False):
    safe_path(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        if missing_ok:
            return
        raise RuntimeFailure("retained database state is missing; operator recovery required") from None
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if not kind(info.st_mode) or info.st_uid != os.geteuid():
        raise RuntimeFailure("database storage ownership/type mismatch; stop and repair ownership explicitly")
    if private and info.st_mode & 0o077:
        raise RuntimeFailure("database private state must have owner-only permissions")
    if not directory and info.st_nlink != 1:
        raise RuntimeFailure("hard-linked database state is not supported")


def write_private(path, text, *, replace=False):
    """Durable 0600 state; replacement is atomic and never follows a symlink."""
    safe_path(path)
    target = path.with_name(path.name + ".new-" + secrets.token_hex(6)) if replace else path
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            os.replace(target, path)
        dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        if replace and target.exists():
            target.unlink()


def read_record(path):
    check_owned(path)
    try:
        result = json.loads(path.read_text())
        if not isinstance(result, dict) or result.get("version") != 1:
            raise ValueError()
        return result
    except (ValueError, UnicodeError):
        raise RuntimeFailure("unrecognized database lifecycle record; operator recovery required") from None


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _clone_file(source, target, mode):
    """A new durable ``target`` sharing ``source``'s blocks; no data is copied.
    OSError where the filesystem cannot do that."""
    reader = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        writer = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
        try:
            fcntl.ioctl(writer, _FICLONE, reader)
            os.fchmod(writer, mode)
            os.fsync(writer)
        finally:
            os.close(writer)
    finally:
        os.close(reader)


def _exchange(first, second):
    """Swap two paths in one step (renameat2 RENAME_EXCHANGE): at every moment,
    also across a power loss, both names exist. OSError or AttributeError where
    the C library or the filesystem cannot."""
    import ctypes
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(-100, os.fsencode(first), -100, os.fsencode(second), _RENAME_EXCHANGE) != 0:  # -100: AT_FDCWD
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def _clone_tree(source, target):
    """Clone a stopped cluster directory into the new directory ``target``.

    Directories and singly linked regular files of this account only: a link,
    device or foreign file stops the clone (the caller then copies the usual
    way) and nothing is ever followed. Returns (files, bytes)."""
    uid, jobs, size = os.geteuid(), [], 0
    os.mkdir(target, 0o700)
    for directory, dirs, files in os.walk(source, followlinks=False):
        relative = os.path.relpath(directory, source)
        here = target if relative == "." else os.path.join(target, relative)
        for name in dirs:
            info = os.lstat(os.path.join(directory, name))
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid:
                raise RuntimeFailure("the database directory holds an entry that cannot be cloned")
            os.mkdir(os.path.join(here, name), 0o700)
            os.chmod(os.path.join(here, name), stat.S_IMODE(info.st_mode))
        for name in files:
            info = os.lstat(os.path.join(directory, name))
            if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_nlink != 1:
                raise RuntimeFailure("the database directory holds an entry that cannot be cloned")
            jobs.append((os.path.join(directory, name), os.path.join(here, name), stat.S_IMODE(info.st_mode)))
            size += info.st_size

    def clone(job):
        if STOP.is_set():
            raise RuntimeFailure("database clone interrupted")
        _clone_file(*job)

    # The ioctl and fsync release the GIL; large relation segments dominate.
    with ThreadPoolExecutor(CLONE_WORKERS) as pool:
        list(pool.map(clone, sorted(jobs)))
    for directory, _, _ in os.walk(target):
        _sync_directory(directory)
    return len(jobs), size


class ClusterLock:
    def __init__(self, path):
        self.path = path
        self.fd = None

    def acquire(self):
        safe_path(self.path)
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            check_owned(self.path)
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            self.close()
            return False
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def kill_group(process, sig):
    if process is not None:
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            pass


def stop_group(process, timeout):
    if process is None:
        return
    kill_group(process, signal.SIGTERM)
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        pass
    finally:
        # The leader exiting is not evidence its grandchildren exited.
        kill_group(process, signal.SIGKILL)
        process.wait(timeout=5)


# What PostgreSQL and its client tools take from the supervisor's environment.
# Everything else stays out: the supervisor carries the app's secrets
# (SECRET_KEY, OWNER_PASSWORD, provider keys, ...), and a same-uid process can
# read an exec'd child's start-up environment through /proc/<pid>/environ.
# LD_LIBRARY_PATH is the operator's own setting, not a secret: a PostgreSQL
# whose libraries are not on the default search path (an unpacked or
# relocated install, as the local boot smoke tests use) cannot start without it.
_POSTGRES_ENV_NAMES = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LANGUAGE", "TZ", "TMPDIR", "LD_LIBRARY_PATH",
})


def postgres_base_env(environ=None):
    """The allow-listed part of ``environ`` (default os.environ) for PostgreSQL:
    path, library path, home, user, locale and time zone. No PG* is inherited
    either; the callers set the ones they mean."""
    source = os.environ if environ is None else environ
    env = {k: v for k, v in source.items() if k in _POSTGRES_ENV_NAMES or k.startswith("LC_")}
    env.update(isolation().service_env())
    return env


def chrome_env(environ):
    """The environment for chrome-supervisor, start-chrome and Chromium.

    They need the display, profile, proxy and egress-policy settings (CHROME_*,
    BROWSER_*, HOME, PATH, the app's own non-secret settings, which
    ``python -m app.core.browser_egress`` reads to compute the policy). Host
    secrets go (the same list the hooks environment drops: SECRET_KEY,
    DATABASE_*, PG*, *_TOKEN including SHUFFLE_DESKTOP_LIFECYCLE_TOKEN,
    *_PASSWORD, ...), and so do the provider keys that list lets agent
    children keep: the browser needs no credential at all.
    """
    from fluid.tools.child_env import ALLOWED_CREDENTIAL_NAMES, is_host_secret
    return {k: v for k, v in environ.items()
            if not is_host_secret(k)
            and k.upper() not in ALLOWED_CREDENTIAL_NAMES
            and not k.upper().endswith("_KEY")}


PR_SET_DUMPABLE = 4


def harden_process_introspection(settings):
    """Mark the supervisor non-dumpable on Linux, as the app does itself.

    The supervisor's environment holds every .env/compose secret, and a same-uid
    process (a hook, the CLI's Bash, a kernel) could otherwise read it through
    /proc/<pid>/environ. A root start that drops privileges is already
    non-dumpable, a ``--user`` start is not. ``ALLOW_PROCESS_INTROSPECTION=true``
    keeps it dumpable. Best effort; children are dumpable again after execve.
    """
    if not sys.platform.startswith("linux") or getattr(settings, "allow_process_introspection", False):
        return False
    try:
        import ctypes
        import ctypes.util
        libc = ctypes.CDLL(ctypes.util.find_library("c") or None, use_errno=True)
        if libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "prctl failed")
    except Exception as error:
        log(f"could not mark the supervisor non-dumpable ({type(error).__name__})")
        return False
    return True


def client_env(url):
    # No inherited libpq service/password/options may silently redirect a
    # maintenance command. The normalized DSN is environment, never argv/logs.
    env = postgres_base_env()
    env.update(PGCONNECT_TIMEOUT="3", LC_ALL="C")
    if url:
        from urllib.parse import urlsplit, unquote, parse_qsl
        parts = urlsplit(url)
        if parts.scheme not in {"postgres", "postgresql"} or parts.hostname != "127.0.0.1":
            raise RuntimeFailure("managed database URL must identify the loopback host")
        env.update(PGHOST=parts.hostname, PGPORT=str(parts.port or 5432),
            PGUSER=unquote(parts.username or ""), PGPASSWORD=unquote(parts.password or ""),
            PGDATABASE=unquote(parts.path.lstrip("/")))
        for key, value in parse_qsl(parts.query):
            if key in {"sslmode", "sslcert", "sslkey", "sslrootcert", "sslcrl"}:
                env["PG" + key.upper()] = value
    return env


def offline_client_env(url: str) -> dict[str, str]:
    """Sanitized libpq environment for dump/restore with a process deadline."""
    env = client_env(url)
    env["PGOPTIONS"] = OFFLINE_SQL_OPTIONS
    return env


def warn_disposable_shm_pressure():
    """Diagnose the shared mount, never unlink another cluster's segments."""
    try:
        usage = shutil.disk_usage("/dev/shm")
    except OSError:
        return
    if usage.free <= usage.total // 10:
        log("WARNING: /dev/shm is at least 90% full; disposable PostgreSQL uses "
            "disk-backed mmap dynamic shared memory instead. Existing shared-memory "
            "files are not removed; other PostgreSQL instances may still need them.")


class Database:
    def __init__(self, settings, *, port=5432, disposable=False, durable=False):
        self.settings = settings
        # Explicit launcher opt-in only. Installed/production clusters retain
        # PostgreSQL's defaults; never infer this from inherited environment.
        # ``durable`` keeps real disk flushes on a disposable cluster, for work
        # that measures write timing; any other cluster is always durable.
        self.disposable = disposable
        self.dsm_settings = ("dynamic_shared_memory_type=mmap",) if disposable else ()
        self.flush_settings = UNFLUSHED_SETTINGS if disposable and not durable else ()
        self.mode = "embedded"
        self.root = Path(settings.effective_data_dir).absolute()
        self.pg = self.root / "postgres"
        self.data = self.pg / "data"
        self.mode_file = self.root / "database-mode.json"
        self.port = port
        self.process = None
        self.lock = None
        self.socket = None
        self.private_runtime = None
        self.pg_log = None
        self.password = None
        self.identifier = None
        self.url = None
        # Set by run() from the image's capabilities; see CLONE_CAPABILITY.
        self.clone_copies = False

    def command(self, args, *, env=None, text=None, source=None, output=None, timeout=30, reject_stderr=False):
        process = subprocess.Popen(args, env=env or client_env(""),
            stdin=source if source is not None else subprocess.PIPE,
            stdout=output if output is not None else subprocess.PIPE,
            stderr=subprocess.PIPE, start_new_session=True, **isolation().service_spawn())
        deadline = time.monotonic() + timeout
        first = True
        try:
            while True:
                try:
                    stdout, stderr = process.communicate(input=text.encode() if first and text is not None else None, timeout=0.2)
                    if process.returncode or (reject_stderr and stderr):
                        raise RuntimeFailure(f"{Path(args[0]).name} failed; no credentials or subprocess output are logged")
                    return (stdout or b"").decode()
                except subprocess.TimeoutExpired:
                    first = False
                    if STOP.is_set() or time.monotonic() >= deadline:
                        raise RuntimeFailure("database command interrupted or timed out")
                    if self.process is not None and self.process.poll() is not None:
                        raise RuntimeFailure("managed PostgreSQL exited unexpectedly")
        finally:
            if process.poll() is None:
                kill_group(process, signal.SIGKILL)
                process.communicate(timeout=5)

    def admin_env(self):
        env = client_env("")
        env.update(PGHOST=str(self.socket), PGPORT=str(self.port), PGUSER=ADMIN, PGDATABASE="postgres")
        return env

    def query(self, sql="SELECT 1", *, admin=False):
        env = self.admin_env() if admin else client_env(self.url)
        return self.command(["psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1"], env=env, text=sql, timeout=10).strip()

    def admin_script(self, sql: str, *, timeout: int = 10) -> str:
        """Offline admin work uses its command deadline, not ordinary SQL limits."""
        env = self.admin_env()
        env["PGOPTIONS"] = OFFLINE_SQL_OPTIONS
        return self.command(["psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1"], env=env,
                            text=sql, timeout=timeout).strip()

    # Update rollback copies (docker/application_updates.py). Only these names
    # are ever created, renamed or dropped here; pg_hba admits the app role to
    # APP_DB alone, so nothing but the admin socket can reach a copy.
    def update_databases(self):
        listed = self.query(f"SELECT datname FROM pg_database WHERE datname ~ '{ROLLBACK_PATTERN}'", admin=True)
        names = [name for name in listed.splitlines() if re.fullmatch(ROLLBACK_PATTERN, name)]
        copies = self.pg / CLONE_DIRECTORY
        if copies.is_dir() and not copies.is_symlink():
            for entry in sorted(copies.iterdir()):
                if re.fullmatch(ROLLBACK_PATTERN, entry.name):
                    if entry.name not in names:
                        names.append(entry.name)
                elif entry.name.startswith("."):
                    self._discard_tree(entry)  # an interrupted clone or removal
        return names

    def snapshot_space(self):
        """(free, needed) bytes on the data volume for one more copy of APP_DB."""
        if self._clone_supported():
            return shutil.disk_usage(self.data).free, SNAPSHOT_MARGIN
        size = int(self.query(f"SELECT pg_database_size('{APP_DB}')", admin=True))
        return shutil.disk_usage(self.data).free, size + max(size // 10, SNAPSHOT_MARGIN)

    def _snapshot_bytes(self, name):
        # Size telemetry must never prevent a copy or invalidate a good one.
        # pg_database_size measures the database's files, not WAL/device I/O.
        try:
            return int(self.query(f"SELECT pg_database_size('{name}')", admin=True))
        except Exception:
            return "unknown"

    def _discard_tree(self, path):
        """Remove a clone directory without making a start or a restart wait
        for it: unlinking a large cluster takes tens of seconds. Renamed out
        of the way first; what a stopped supervisor leaves is removed by
        update_databases at the next start."""
        if path.is_symlink() or not path.is_dir():
            path.unlink(missing_ok=True)
            return
        if not path.name.startswith("."):
            hidden = path.with_name(f".{path.name}.removing-{secrets.token_hex(4)}")
            os.rename(path, hidden)
            path = hidden
        threading.Thread(target=shutil.rmtree, args=(path,), kwargs={"ignore_errors": True},
                         daemon=True, name="database-copy-removal").start()

    def _clone_supported(self):
        """Whether a copy can be a clone here: an image whose own supervisor
        can put one back, the ordinary single account, and a volume that both
        shares file blocks and swaps two directories in one step. Probed with
        scratch files beside the cluster; the cluster itself is not touched."""
        if (not self.clone_copies or self.process is None or isolation().ACTIVE is not None
                or os.environ.get("AI_SHUFFLE_PERF_DATABASE_CLONE", "").strip().lower() in ("0", "false", "off")):
            return False
        try:
            with tempfile.TemporaryDirectory(prefix=".clone-probe-", dir=self.pg) as scratch:
                first, second = Path(scratch, "first"), Path(scratch, "second")
                first.mkdir()
                second.mkdir()
                (first / "block").write_bytes(b"\0" * 4096)
                _clone_file(first / "block", second / "copy", 0o600)
                _exchange(first, second)
                return (first / "copy").is_file() and (second / "block").is_file()
        except (OSError, AttributeError):
            return False

    def _stop_server(self):
        """FAST-stop PostgreSQL. False when it had to be killed."""
        clean = True
        if self.process is not None:
            if self.process.poll() is None:
                self.process.send_signal(signal.SIGINT)  # PostgreSQL FAST shutdown
                try:
                    self.process.wait(timeout=PG_FAST_SHUTDOWN_TIMEOUT)
                except subprocess.TimeoutExpired:
                    clean = False
            kill_group(self.process, signal.SIGKILL)
            self.process.wait(timeout=5)
        return clean

    def _start_server(self):
        """Start PostgreSQL again after an offline copy or swap, on the same
        port and password; only the private socket directory is new."""
        if self.pg_log is not None:
            self.pg_log.close()
        if self.private_runtime is not None:
            self.private_runtime.cleanup()
        self.start()
        self.wait_ready()
        write_private(self.pg / "runtime.json", json.dumps({"version": 1, "socket": str(self.socket),
            "port": self.port, "system_identifier": self.identifier}), replace=True)

    def _clone_snapshot(self, name):
        """Take the copy as a clone of the stopped cluster. True when the clone
        is complete and durable. False when it was not taken: PostgreSQL is
        running again and the caller copies the usual way. Raises only when
        PostgreSQL cannot be started again."""
        started = time.monotonic()
        copies = self.pg / CLONE_DIRECTORY
        partial = copies / f".{name}.partial"
        try:
            copies.mkdir(mode=0o700, exist_ok=True)
            check_owned(copies, directory=True)
            # One name is one copy: a restore looks for a clone first.
            self.admin_script(f"DROP DATABASE IF EXISTS {name}", timeout=120)
        except (OSError, RuntimeFailure):
            return False
        _telemetry_log("database snapshot starting strategy=CLONE")
        files = size = 0
        complete, clone_seconds = False, 0.0
        try:
            # Only a cleanly shut down cluster is cloned. One that had to be
            # killed is started again (crash recovery) and copied by SQL.
            if self._stop_server() and self._shut_down():
                clone_started = time.monotonic()
                try:
                    files, size = _clone_tree(self.data, partial)
                    write_private(partial / CLONE_MARKER, json.dumps({"version": 1, "name": name}))
                    os.rename(partial, copies / name)
                    _sync_directory(copies)
                    complete = True
                finally:
                    clone_seconds = time.monotonic() - clone_started
        except (OSError, RuntimeFailure) as exc:
            _telemetry_log(f"database snapshot clone not taken ({type(exc).__name__}); copying instead")
        finally:
            if not complete:
                shutil.rmtree(partial, ignore_errors=True)
            self._start_server()
        _telemetry_log(f"database snapshot {'complete' if complete else 'failed'} strategy=CLONE "
            f"duration_seconds={time.monotonic() - started:.3f} clone_seconds={clone_seconds:.3f} "
            f"files={files} cloned_bytes={size}")
        return complete

    def _shut_down(self):
        text = self.command(["pg_controldata", str(self.data)], reject_stderr=True)
        return bool(re.search(r"^Database cluster state:\s*shut down\s*$", text, re.M))

    def _restore_clone(self, name, discard):
        """Put a clone back as the cluster. False when ``name`` is not a clone
        (the caller then looks for a database of that name).

        Every step is a single rename and may be repeated after an
        interruption; the cluster directory exists throughout:
          1. swap the clone with the cluster (the clone carries CLONE_MARKER,
             so afterwards the marker is in the cluster);
          2. rename what the update left behind, now under the clone's name,
             to ``discard``;
          3. remove the marker."""
        copies = self.pg / CLONE_DIRECTORY
        if copies.is_symlink() or not copies.is_dir():
            return False
        clone, kept, swapped = copies / name, copies / discard, self.data / CLONE_MARKER
        present = clone.is_dir() and not clone.is_symlink()
        if not present and not swapped.is_file():
            return kept.is_dir() and not kept.is_symlink()  # finished before, or never a clone
        check_owned(copies, directory=True)
        if present and (clone / CLONE_MARKER).is_file():
            check_owned(clone, directory=True)
            version = clone / "PG_VERSION"
            if (read_record(clone / CLONE_MARKER).get("name") != name or not version.is_file()
                    or version.read_text().strip() != MAJOR or not (clone / "global" / "pg_control").is_file()):
                raise RuntimeFailure("the database copy taken before the update is damaged")
            # What the update left behind is being replaced: it need not stop cleanly.
            self._stop_server()
            _exchange(self.data, clone)
            _sync_directory(copies)
            _sync_directory(self.pg)
        elif present and not swapped.is_file():
            raise RuntimeFailure("the database copy taken before the update is incomplete")
        if present:
            if kept.exists() or kept.is_symlink():
                self._discard_tree(kept)
            os.rename(clone, kept)
            _sync_directory(copies)
        swapped.unlink(missing_ok=True)
        _sync_directory(self.data)
        if self.process is None or self.process.poll() is not None:
            self._start_server()
        _telemetry_log("database snapshot restored strategy=CLONE")
        return True

    def _forget_clones(self, name):
        """One name is one copy. Before a new copy is taken, nothing of an
        earlier attempt under this name may remain for a restore to mistake
        for it: not a clone, not what a restore set aside, not its marker."""
        copies = self.pg / CLONE_DIRECTORY
        try:
            for stale in (copies / name, copies / name.replace("_rollback_", "_failed_", 1),
                          copies / f".{name}.partial"):
                if stale.exists() or stale.is_symlink():
                    self._discard_tree(stale)
            (self.data / CLONE_MARKER).unlink(missing_ok=True)
        except OSError:
            raise RuntimeFailure("could not clear an earlier database copy") from None

    def snapshot(self, name):
        """Copy APP_DB to ``name`` while the application is stopped."""
        _rollback_name(name, "rollback")
        self._forget_clones(name)
        if self._clone_supported() and self._clone_snapshot(name):
            return
        started = time.monotonic()
        _telemetry_log("database snapshot starting strategy=FILE_COPY")
        _telemetry_log(f"database snapshot source_database_bytes={self._snapshot_bytes(APP_DB)}")
        complete, attempts, copy_seconds = False, 0, 0.0
        try:
            self.admin_script(f"DROP DATABASE IF EXISTS {name}")
            for attempt in range(3):
                attempts += 1
                copy_started = time.monotonic()
                try:
                    # CREATE DATABASE waits up to 5 s for terminated sessions to end.
                    self.admin_script(f"SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity "
                                      f"WHERE datname = '{APP_DB}' AND pid <> pg_backend_pid();\n"
                                      f"CREATE DATABASE {name} TEMPLATE {APP_DB} OWNER {APP_USER} STRATEGY FILE_COPY",
                                      timeout=SNAPSHOT_TIMEOUT)
                    complete = True
                    return
                except RuntimeFailure:
                    if attempt == 2 or STOP.is_set():
                        raise
                finally:
                    copy_seconds += time.monotonic() - copy_started
        finally:
            copied = self._snapshot_bytes(name) if complete else "unknown"
            _telemetry_log(f"database snapshot {'complete' if complete else 'failed'} "
                f"duration_seconds={time.monotonic() - started:.3f} copy_seconds={copy_seconds:.3f} "
                f"attempts={attempts} copied_database_bytes={copied}")

    def restore_snapshot(self, name, discard):
        """Put copy ``name`` back as APP_DB; the replaced database is renamed
        ``discard`` in the same transaction, so APP_DB always exists. Safe to
        repeat after an interruption: a finished swap leaves ``discard``."""
        _rollback_name(name, "rollback")
        _rollback_name(discard, "failed")
        if self._restore_clone(name, discard):
            return
        present = set(self.update_databases())
        if name not in present:
            if discard in present:
                return
            raise RuntimeFailure("the database copy taken before the update is missing")
        if discard in present:
            self.admin_script(f"DROP DATABASE {discard}")
        for attempt in range(3):
            try:
                self.admin_script(f"SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity "
                                  f"WHERE datname = '{APP_DB}' AND pid <> pg_backend_pid();\n"
                                  f"BEGIN;\nALTER DATABASE {APP_DB} RENAME TO {discard};\n"
                                  f"ALTER DATABASE {name} RENAME TO {APP_DB};\nCOMMIT", timeout=60)
                return
            except RuntimeFailure:
                if attempt == 2 or STOP.is_set():
                    raise

    def drop_update_database(self, name):
        if not re.fullmatch(ROLLBACK_PATTERN, name):
            raise RuntimeFailure("refusing to drop a database the updater did not create")
        clone = self.pg / CLONE_DIRECTORY / name
        if clone.exists() or clone.is_symlink():
            self._discard_tree(clone)
        self.admin_script(f"DROP DATABASE IF EXISTS {name}", timeout=120)

    def record_mode(self):
        write_private(self.mode_file, json.dumps({"version": 1, "mode": self.mode}), replace=True)

    def open(self, purpose="run"):
        if self.disposable:
            warn_disposable_shm_pressure()
        safe_path(self.root)
        # Never rename/import a legacy source or replace it with an empty DB.
        if (self.root / "db.sqlite").exists() or (self.root / "db.sqlite").is_symlink():
            raise RuntimeFailure("legacy SQLite detected; explicit offline migration is required")
        if self.mode_file.exists():
            if read_record(self.mode_file).get("mode") != "embedded":
                raise RuntimeFailure("previous external database state detected; refusing a new database; explicit offline migration is required")
        safe_path(self.pg)
        if not self.pg.exists():
            if purpose == "dump":
                raise RuntimeFailure("dump requires a retained database; it never initializes one")
            if self.root.exists() and any(not isolation().own_record(p) for p in self.root.iterdir()):
                raise RuntimeFailure("unrecognized legacy data; refusing to initialize PostgreSQL")
            self.root.mkdir(parents=True, exist_ok=True)
            self.pg.mkdir(mode=0o700)
            fresh = True
        else:
            check_owned(self.pg, directory=True)
            fresh = False
        self.lock = ClusterLock(self.pg / "lifecycle.lock")
        if not self.lock.acquire():
            if purpose != "dump":
                raise RuntimeFailure("managed database is already owned by another supervisor")
            self.validate_cluster(online=True)
            record = read_record(self.pg / "runtime.json")
            if record.get("system_identifier") != self.identifier:
                raise RuntimeFailure("online database identity mismatch")
            self.socket = Path(record["socket"])
            check_owned(self.socket, directory=True)
            self.port = int(record["port"])
            self.set_url()
            if self.query("SELECT system_identifier FROM pg_control_system()", admin=True) != self.identifier:
                raise RuntimeFailure("online database identity mismatch")
            self.query()
            return
        if fresh:
            self.initialize()
        else:
            self.validate_cluster()
            self.start()
            self.wait_ready()
        self.record_mode()
        write_private(self.pg / "runtime.json", json.dumps({"version": 1, "socket": str(self.socket),
            "port": self.port, "system_identifier": self.identifier}), replace=True)

    def control_identifier(self):
        # pg_controldata reports an invalid CRC with exit 0, on stdout on
        # PG16. Reject warnings on either stream before trusting any identifier.
        text = self.command(["pg_controldata", str(self.data)], reject_stderr=True)
        match = re.search(r"^Database system identifier:\s*(\d+)\s*$", text, re.M)
        if (not match or not text.startswith("pg_control version number:")
                or not re.search(r"^pg_control version number:\s*1300$", text, re.M)
                or not re.search(r"^Catalog version number:\s*202307071$", text, re.M)
                or re.search(r"^(WARNING|ERROR|FATAL):", text, re.M)):
            raise RuntimeFailure("invalid PostgreSQL control data")
        return match.group(1)

    def validate_cluster(self, *, online=False):
        for marker in ("initializing", "restore-incomplete"):
            if (self.pg / marker).exists() or (self.pg / marker).is_symlink():
                raise RuntimeFailure(f"incomplete {marker} operation; operator recovery required")
        if not (self.pg / "cluster.json").exists():
            raise RuntimeFailure("partial or unrecognized PostgreSQL state; refusing to initialize")
        record = read_record(self.pg / "cluster.json")
        if record.get("mode") != "embedded" or record.get("state") != "ready":
            raise RuntimeFailure("partial or unrecognized PostgreSQL state")
        check_owned(self.data, directory=True)
        # PG permits symlinks (tablespaces/WAL), but this single-volume contract
        # does not. Refuse instead of following/chowning arbitrary host paths.
        # Online, the running server removes temporary files, recycled WAL and
        # statistics between the listing and the lstat: an entry that vanished
        # is not missing state. The fixed files below stay required either way.
        for directory, dirs, files in os.walk(self.data, followlinks=False):
            for name in dirs + files:
                item = Path(directory) / name
                check_owned(item, directory=item.is_dir(), private=False, missing_ok=online)
        version = self.data / "PG_VERSION"
        if not version.is_file() or version.read_text().strip() != MAJOR:
            raise RuntimeFailure("unsupported or missing PostgreSQL major version; expected 16")
        # A retained postmaster.pid can be the result of SIGKILL, not corrupt
        # state. With the lifetime lock held for startup, leave it untouched:
        # PostgreSQL must reject a live PID or perform its own crash recovery.
        # Manually starting PostgreSQL outside our lock is unsupported.
        try:
            check_owned(self.pg / "password")
            self.password = (self.pg / "password").read_text()
        except (OSError, RuntimeFailure):
            raise RuntimeFailure("retained password missing or unsafe; credentials are never reset") from None
        if not re.fullmatch(r"[0-9a-f]{96}", self.password):
            raise RuntimeFailure("invalid retained password; credentials are never reset")
        self.identifier = self.control_identifier()
        if record.get("system_identifier") != self.identifier:
            raise RuntimeFailure("retained PostgreSQL cluster identity mismatch")
        self.set_url()

    def set_url(self):
        self.url = f"postgresql://{APP_USER}:{self.password}@127.0.0.1:{self.port}/{APP_DB}"

    def publish_descriptor(self):
        path = self.root / "managed-postgres.json"
        if path.exists() or path.is_symlink():
            check_owned(path)
        write_private(path, json.dumps({"version": 1, "host": "127.0.0.1",
            "port": self.port, "user": APP_USER, "password": self.password,
            "database": APP_DB}), replace=True)

    def initialize(self):
        if not re.search(r"\b16\.", self.command(["initdb", "--version"])):
            raise RuntimeFailure("managed PostgreSQL initdb major must be 16")
        write_private(self.pg / "initializing", "initialization in progress\n")
        self.password = secrets.token_hex(48)
        write_private(self.pg / "password", self.password)
        # initdb itself starts a temporary server: setting mmap only at start()
        # is too late on a full /dev/shm. Persist it in this disposable cluster.
        self.command(["initdb", "-D", str(self.data), "--username=" + ADMIN,
            "--auth-local=trust", "--auth-host=scram-sha-256", "--encoding=UTF8", "--locale=C",
            *(("--no-sync",) if self.flush_settings else ()),
            *(arg for setting in self.dsm_settings for arg in ("-c", setting))], timeout=60)
        self.identifier = self.control_identifier()
        self.set_url()
        self.start()
        self.wait_ready(admin=True)
        self.query(f"SET password_encryption = 'scram-sha-256'; CREATE ROLE {APP_USER} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD '{self.password}'; CREATE DATABASE {APP_DB} OWNER {APP_USER};", admin=True)
        self.wait_ready()
        write_private(self.pg / "cluster.json", json.dumps({"version": 1, "mode": "embedded", "state": "ready", "system_identifier": self.identifier}))
        (self.pg / "initializing").unlink()

    def start(self):
        if not re.search(r"\b16\.", self.command(["postgres", "--version"])):
            raise RuntimeFailure("managed PostgreSQL server major must be 16")
        self.private_runtime = tempfile.TemporaryDirectory(prefix="shuffle-pg-")
        self.socket = Path(self.private_runtime.name)
        hba = self.socket / "pg_hba.conf"
        write_private(hba, f"local all {ADMIN} trust\nhost {APP_DB} {APP_USER} 127.0.0.1/32 scram-sha-256\n")
        # Never put server/SQL error text into container logs. Operators can
        # explicitly inspect this protected file; bootstrap SQL includes a secret.
        logpath = self.pg / "server.log"
        safe_path(logpath)
        if logpath.exists():
            check_owned(logpath)
        fd = os.open(logpath, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        self.pg_log = os.fdopen(fd, "ab", buffering=0)
        self.process = subprocess.Popen(["postgres", "-D", str(self.data), "-h", "127.0.0.1",
            "-p", str(self.port), "-k", str(self.socket), "-c", "unix_socket_permissions=0700",
            "-c", "hba_file=" + str(hba), "-c", "password_encryption=scram-sha-256",
            "-c", "log_statement=none", "-c", "log_min_error_statement=panic",
            *(arg for setting in (*WAL_SETTINGS, *self.dsm_settings, *self.flush_settings) for arg in ("-c", setting))],
            env=client_env(""), stdout=self.pg_log, stderr=self.pg_log, start_new_session=True,
            **isolation().service_spawn())

    def wait_ready(self, *, admin=False):
        deadline = time.monotonic() + 30
        while not STOP.is_set() and time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeFailure("managed PostgreSQL exited before authenticated readiness")
            try:
                if self.query(admin=admin) == "1":
                    return
            except RuntimeFailure:
                pass
            STOP.wait(0.2)
        raise RuntimeFailure("authenticated database readiness timed out or was interrupted")

    def dump(self, filename: str) -> None:
        args = ["pg_dump", "--format=custom", "--no-owner", "--no-privileges"]
        if filename == "-":
            self.command(args, env=offline_client_env(self.url),
                         output=sys.stdout.buffer, timeout=900)
        else:
            # Never truncate an existing backup, follow a symlink, or copy its input.
            fd = os.open(filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as stream:
                self.command(args, env=offline_client_env(self.url), output=stream, timeout=900)
                stream.flush()
                os.fsync(stream.fileno())
        log("logical dump completed")

    def restore(self, source: BinaryIO) -> None:
        # Check more than tables: sequences, views, custom functions/types,
        # schemas and extensions are state too. Fresh public is permitted.
        empty = self.query("""SELECT NOT (
            EXISTS (SELECT FROM pg_namespace WHERE nspname !~ '^pg_' AND nspname NOT IN ('public','information_schema')) OR
            EXISTS (SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema') OR
            EXISTS (SELECT FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema') OR
            EXISTS (SELECT FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema') OR
            EXISTS (SELECT FROM pg_extension WHERE extname <> 'plpgsql') OR
            EXISTS (SELECT FROM pg_largeobject_metadata))""")
        if empty != "t":
            raise RuntimeFailure("restore target is not verified empty")
        write_private(self.pg / "restore-incomplete", "restore in progress; retained on failure\n")
        self.command(["pg_restore", "--exit-on-error", "--single-transaction", "--no-owner", "--no-privileges", "--dbname=" + APP_DB],
            env=offline_client_env(self.url), source=source, timeout=900)
        (self.pg / "restore-incomplete").unlink()
        log("database-only restore completed; application was not started")

    def close(self):
        try:
            if self.process is not None:
                if not self._stop_server():
                    raise RuntimeFailure("PostgreSQL fast shutdown deadline exceeded; operator inspection required")
                for endpoint in (self.pg / "runtime.json", self.root / "managed-postgres.json"):
                    if endpoint.exists():
                        endpoint.unlink()
        finally:
            if self.pg_log is not None:
                self.pg_log.close()
            if self.private_runtime is not None:
                self.private_runtime.cleanup()
            if self.lock is not None:
                self.lock.close()


def image_dir():
    """The image's own /app/docker: image.json and the update trust key. Under
    a hand-over this file runs from an update, but those stay the image's."""
    if os.environ.get("SHUFFLE_HANDED_OVER") and os.environ.get("SHUFFLE_IMAGE_DIR"):
        return Path(os.environ["SHUFFLE_IMAGE_DIR"])
    return Path(__file__).resolve().parent


def is_production(image):
    """A provenance-free development image stays pinned to its own code."""
    return image.get("sequence", 0) > 0 and bool(re.fullmatch(r"[a-f0-9]{40}", image.get("revision", "")))


def isolation():
    """The agent isolation helpers beside this file (#1957). A copy of this
    file without them (packaging tests) behaves as with the mode off."""
    global _isolation
    if _isolation is None:
        import importlib.util
        import types
        path = _ISOLATION_FILE
        if path.is_file():
            spec = importlib.util.spec_from_file_location("shuffle_agent_isolation", path)
            _isolation = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(_isolation)
        else:
            import contextlib
            _isolation = types.SimpleNamespace(ACTIVE=None, service_env=dict, service_spawn=dict,
                                               agent_spawn=dict, agent_files=contextlib.nullcontext,
                                               own_record=lambda path: False)
    return _isolation


def isolation_setting():
    module = isolation()
    if hasattr(module, "setting"):
        try:
            return module.setting()
        except module.IsolationError as error:
            raise RuntimeFailure(str(error)) from None
    # Packaging/older images may lack helpers, but must not silently accept typos.
    mode = os.environ.get("AGENT_ISOLATION", "").strip().lower() or "off"
    mode = {"1": "on", "true": "on", "yes": "on", "0": "off", "false": "off", "no": "off"}.get(mode, mode)
    if mode not in {"off", "on", "required"}:
        raise RuntimeFailure("AGENT_ISOLATION: startup refused; valid values: off, on, required")
    return mode


def isolate(settings, account):
    """Root, before the drop: migrate for AGENT_ISOLATION and return the
    identity to drop to, or None for the usual single-account drop."""
    required = isolation_setting() == "required"
    module = isolation()
    if not hasattr(module, "bootstrap"):
        if required:
            raise RuntimeFailure("required agent isolation: startup refused (image lacks isolation helpers)")
        return None
    try:
        ident = module.identity(account.pw_uid, account.pw_gid)
    except module.IsolationError as error:
        if required:
            raise RuntimeFailure(f"required agent isolation: startup refused ({error})") from None
        if module.setting() == "on":
            log(f"agent isolation could NOT be enabled ({error}); agents run unisolated")
        return None
    try:
        return module.bootstrap(Path(settings.effective_data_dir), ident,
                                app_dir=Path(__file__).resolve().parents[1], log=log)
    except module.IsolationError as error:
        raise RuntimeFailure(str(error)) from None


def start_app(command, cwd, env, updates_root=None):
    """The app process; through the isolation launcher when the split is on."""
    module = isolation()
    if module.ACTIVE is not None:
        if updates_root is not None:
            module.ensure_traversable(updates_root, log)
        command = module.app_command(command)
    # The app reserves settlement/lifespan time inside the same budget used by
    # every application stop below. This is supervisor metadata, not a setting.
    env = dict(env, SHUFFLE_SUPERVISOR_STOP_SECONDS=str(APP_STOP_SECONDS))
    started = time.monotonic()
    _telemetry_log("application child spawn starting")
    try:
        child = subprocess.Popen(command, cwd=cwd, env=env, start_new_session=True)
    except Exception as exc:
        _telemetry_log(f"application child spawn failed ({type(exc).__name__}) "
            f"duration_seconds={time.monotonic() - started:.3f}")
        raise
    _telemetry_log(f"application child spawned pid={child.pid} duration_seconds={time.monotonic() - started:.3f}")
    return child


def load_updater():
    """The updater beside this file (the image's, or the update's after a hand-over)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("shuffle_container_updates", Path(__file__).with_name("application_updates.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def handover(settings, execve=os.execve):
    """Start the active update's own supervisor in place of this image's copy.

    Runs once at container start, as appuser, before PostgreSQL or anything
    else starts. The update qualifies only when its signed manifest and every
    source file verify against this image's key, it runs on this image, and it
    is healthy (no first boot pending or blocked). A trial marker names it until
    its supervisor reports a ready app; if that never happens, the next start
    runs this image's supervisor instead, over the same update. Returns False
    when this image's supervisor should run; on success it does not return.
    """
    if (os.environ.get("SHUFFLE_HANDED_OVER")
            or os.environ.get("SHUFFLE_SOURCE_SUPERVISOR", "1").strip() == "0"):
        return False
    if STOP.is_set():
        return False
    if isolation().ACTIVE is not None:
        # An update's supervisor would start with the service account's ids
        # and code the agent could have written before the mode was on.
        log("agent isolation: running this image's supervisor; updates still apply to the app")
        return False
    here = image_dir()
    try:
        image = json.loads((here / "image.json").read_text())
    except (OSError, ValueError):
        return False
    if not is_production(image) or "source-supervisor" not in (image.get("provides") or []):
        return False
    root = safe_path(Path(settings.effective_data_dir) / "application-updates")
    try:
        module = load_updater()
        target = module.handover_target(root, image, (here / "application-update-key.pem").read_bytes())
    except Exception as exc:
        reason = str(exc) if type(exc).__name__ == "UpdateError" else f"{type(exc).__name__} while checking the update"
        log(f"running this image's supervisor: {reason}")
        return False
    if target is None:
        return False
    revision, python, script = target
    write_private(root / HANDOVER_TRIAL, json.dumps({"revision": revision}), replace=True)
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")}
    env.update(SHUFFLE_HANDED_OVER=revision, SHUFFLE_IMAGE_DIR=str(here),
               SHUFFLE_HANDOVER=HANDOVER_PROTOCOL, PYTHONNOUSERSITE="1")
    log(f"starting the supervisor of application update {revision[:12]}")
    sys.stdout.flush()
    sys.stderr.flush()
    execve(str(python), [str(python), str(script), "run"], env)
    return True


def confirm_handover(root):
    """This handed-over supervisor got the app ready: clear its trial marker."""
    global _handover_confirmed
    revision = os.environ.get("SHUFFLE_HANDED_OVER")
    if _handover_confirmed or not revision:
        return
    _handover_confirmed = True
    marker = Path(root) / HANDOVER_TRIAL
    try:
        if json.loads(marker.read_text()).get("revision") == revision:
            marker.unlink()
    except (OSError, ValueError, AttributeError):
        pass


def chrome_command(env):
    """chrome-supervisor and start-chrome from beside this file, copied to a
    private directory for this container's life: an in-place update prunes old
    builds while Chromium keeps running and relaunching from these scripts.
    Returns (command, env, directory or None)."""
    here = Path(__file__).resolve().parent
    scripts = [here / "chrome-supervisor.sh", here / "start-chrome.sh"]
    if not all(script.is_file() for script in scripts):
        return ["chrome-supervisor"], env, None
    private = Path(tempfile.mkdtemp(prefix="ai-shuffle-chrome-"))
    for script in scripts:
        shutil.copyfile(script, private / script.name)
        (private / script.name).chmod(0o700)
    return ([str(private / "chrome-supervisor.sh")],
            dict(env, START_CHROME_COMMAND=str(private / "start-chrome.sh")), private)


def open_directory(path, *, create=False):
    """Return a pinned directory, refusing symlinks in every component."""
    path = Path(os.path.abspath(path))
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for component in path.parts[1:]:
            if create:
                try:
                    os.mkdir(component, dir_fd=fd)
                except FileExistsError:
                    pass
            child_fd = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def mount_points():
    """Include same-filesystem bind mounts, which ismount alone misses."""
    result = set()
    try:
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            fields = line.split()
            if len(fields) >= 5:
                result.add(Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[4])))
    except OSError:
        pass
    return result


def mounted_directory(path):
    return os.path.ismount(path) or path in mount_points()


HOME_VOLUMES = (".fluid", ".config", ".config/gh", ".claude", ".local", "chrome-profile")


HOME_REPAIR_CURSOR = "home-repair-cursor.json"


def home_repair_cursor(data_dir, state=None):
    """Bounded, advisory progress only; never follow a cursor or parent symlink."""
    # remap-home runs as root before drop_privileges validates storage. Apply
    # its mount policy before even reading advisory metadata, not after writing.
    parent = open_directory(validate_mount_root("DATA_DIR", Path(data_dir)))
    try:
        if state is None:
            fd = os.open(HOME_REPAIR_CURSOR, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError("not a regular cursor")
                state = json.loads(stream.read(65537))
            # The cursor is agent-editable input, not authority to traverse paths.
            if (not isinstance(state, dict) or state.get("version") != 1
                    or type(state.get("scan")) is not int or not 0 <= state["scan"] < 16
                    or not isinstance(state.get("frames"), dict) or len(state["frames"]) > 65):
                raise ValueError("invalid cursor")
            for depth, frame in state["frames"].items():
                if (depth not in {str(i) for i in range(65)} or not isinstance(frame, dict)
                        or any(type(frame.get(key)) is not int or not 0 <= frame[key] < 2**64
                               for key in ("dev", "ino", "offset", "index"))
                        or frame["offset"] >= 2**63 or frame["index"] > 32768
                        or not isinstance(frame.get("pending"), str)
                        or len(os.fsencode(frame["pending"])) > 255
                        or "\0" in frame["pending"]
                        or "/" in frame["pending"] or frame["pending"] in {".", ".."}):
                    raise ValueError("invalid cursor frame")
            return state
        # Fresh named volumes must stay empty until drop_privileges prepares
        # their root ownership. The database initializes them later this boot;
        # advisory progress can start on the following container start.
        with os.scandir(parent) as entries:
            if next(entries, None) is None:
                return
        temporary = HOME_REPAIR_CURSOR + ".new-" + secrets.token_hex(6)
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=parent)
        try:
            with os.fdopen(fd, "w") as stream:
                # Advisory filenames/cookies, not secrets. appuser's backup
                # must be able to archive a cursor created by root, even with
                # a restrictive inherited umask.
                os.fchmod(stream.fileno(), 0o644)
                json.dump(state, stream)
            os.replace(temporary, HOME_REPAIR_CURSOR, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            try:
                os.unlink(temporary, dir_fd=parent)
            except FileNotFoundError:
                pass
    finally:
        os.close(parent)


def repair_home_root_files(home, data_dir, workspace_dir, uid, gid, *, max_entries=20000, max_seconds=5):
    """Best-effort, bounded repair of root writes in the fixed application home.

    Descriptors pin every parent and changed inode. No symlinks, shared files,
    retained storage aliases or unlisted mounts participate in ownership repair.
    """
    home = Path(os.path.abspath(home))
    protected = [Path(os.path.abspath(path)) for path in (data_dir, workspace_dir)]
    protected_inodes = set()
    result = {"repaired": 0, "skipped": 0, "reasons": {}, "visited": 0, "limited": False}
    sample = []
    started = time.monotonic()
    state = {"version": 1, "scan": 0, "frames": {}}
    try:
        state = home_repair_cursor(data_dir)
    except (OSError, ValueError, TypeError, RecursionError):
        pass  # Missing/stale state starts a fresh cycle; repair is best-effort.

    def skip(reason):
        result["skipped"] += 1
        result["reasons"][reason] = result["reasons"].get(reason, 0) + 1

    def storage(path, info):
        return ((info.st_dev, info.st_ino) in protected_inodes
                or any(path == parent or parent in path.parents for parent in protected))

    def limited():
        result["limited"] = result["visited"] >= max_entries or time.monotonic() - started >= max_seconds
        return result["limited"]

    def walk(root, mounts, priority, *, shallow=False):
        frames = state["frames"]

        def visit(fd, name, child, device, depth):
            if limited():
                return False
            process(fd, name, child, device, depth)
            return str(depth) not in frames

        def process(fd, name, child, device, depth):
            key = str(depth)
            resume = frames.pop(key, None)
            if resume is None:
                result["visited"] += 1
            try:
                entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if storage(child, entry):
                    skip("storage")
                    return
                if entry.st_dev != device:
                    skip("device")
                    return
                if name != "." and (child in mounts or os.path.ismount(child)):
                    skip("mount")
                    return
                if name != "." and child in priority:
                    skip("priority")  # already scanned separately, including unmounted paths
                    return
                directory = stat.S_ISDIR(entry.st_mode)
                if not directory and not stat.S_ISREG(entry.st_mode):
                    skip("type")
                    return
                if not directory and entry.st_nlink != 1:
                    skip("hardlink")
                    return
                if entry.st_uid != 0:
                    skip("not-root")
                    if not directory:
                        return
                child_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                try:
                    pinned = os.fstat(child_fd)
                    if ((pinned.st_dev, pinned.st_ino) != (entry.st_dev, entry.st_ino)
                            or pinned.st_uid != entry.st_uid
                            or not (stat.S_ISDIR(pinned.st_mode)
                                    or stat.S_ISREG(pinned.st_mode) and pinned.st_nlink == 1)):
                        skip("changed")
                        return
                    if pinned.st_uid == 0:
                        os.fchown(child_fd, uid, gid)
                        result["repaired"] += 1
                        if len(sample) < 5:
                            sample.append(str(child.relative_to(home))[:120])
                    if directory:
                        if shallow and depth >= 1:
                            return
                        if depth >= 64:
                            skip("depth")
                            return
                        if resume is None or (resume["dev"], resume["ino"]) != (pinned.st_dev, pinned.st_ino):
                            resume = {"dev": pinned.st_dev, "ino": pinned.st_ino,
                                      "offset": 0, "index": 0, "pending": ""}
                        frames[key] = resume
                        # A pending child was yielded but not finished last start.
                        if resume["pending"]:
                            name = resume["pending"]
                            if not visit(child_fd, name, child / name, device, depth + 1):
                                return
                            resume["pending"] = ""
                        # Linux scandir buffers getdents results. Save the cookie
                        # BEFORE the current buffer and an index within it, never
                        # the fd's end-of-buffer offset alone (which loses entries).
                        # Replaying at most one buffer avoids an ever-growing
                        # prefix scan on large directories.
                        os.lseek(child_fd, resume["offset"], os.SEEK_SET)
                        with os.scandir(child_fd) as entries:
                            for _ in range(resume["index"]):
                                if limited():
                                    return
                                if next(entries, None) is None:
                                    break  # directory changed; next cycle starts at zero
                            while not limited():
                                before = os.lseek(child_fd, 0, os.SEEK_CUR)
                                item = next(entries, None)
                                if item is None:
                                    break
                                after = os.lseek(child_fd, 0, os.SEEK_CUR)
                                if before != after:
                                    resume["offset"], resume["index"] = before, 0
                                resume["index"] += 1
                                resume["pending"] = item.name
                                if limited():
                                    return
                                if not visit(child_fd, item.name, child / item.name, device, depth + 1):
                                    return
                                resume["pending"] = ""
                        if not result["limited"]:
                            frames.pop(key, None)
                finally:
                    os.close(child_fd)
            except OSError:
                skip("unavailable")

        root_fd = open_directory(home)
        try:
            path = home
            info = os.fstat(root_fd)
            if storage(path, info):
                skip("storage")
                return
            # Reopen fixed paths component-by-component from the pinned home;
            # even an ancestor alias of retained storage must stay excluded.
            for component in root.relative_to(home).parts:
                child_fd = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
                os.close(root_fd)
                root_fd = child_fd
                path = path / component
                current = os.fstat(root_fd)
                if storage(path, current):
                    skip("storage")
                    return
                if current.st_dev != info.st_dev and not (path in mounts or os.path.ismount(path)):
                    skip("device")
                    return
                info = current
            visit(root_fd, ".", root, info.st_dev, 0)
        finally:
            os.close(root_fd)

    try:
        if min(uid, gid) <= 0:
            raise OSError("non-root destination required")
        for path in protected:
            try:
                info = path.stat()
            except FileNotFoundError:
                continue
            protected_inodes.add((info.st_dev, info.st_ino))
        mounts = mount_points()
        priority = {home / name for name in HOME_VOLUMES}
        # Common exec-as-root destinations precede caches and package installs,
        # whether or not these fixed paths are separately mounted.
        early = {".fluid", ".claude"}
        scans = [(home / name, False) for name in (".fluid", ".claude")]
        scans.append((home, True))  # direct home writes precede large package subtrees
        scans += [(home / name, False) for name in HOME_VOLUMES if name not in early]
        scans.append((home, False))
        if state["scan"] >= len(scans):
            state["scan"], state["frames"] = 0, {}
        for index in range(state["scan"], len(scans)):
            if limited():
                break
            root, shallow = scans[index]
            try:
                walk(root, mounts, priority, shallow=shallow)
            except FileNotFoundError:
                pass  # absent optional home directories need no repair
            except OSError:
                skip("unavailable")
            if result["limited"]:
                break
            state["scan"], state["frames"] = index + 1, {}
        if not result["limited"]:
            state["scan"], state["frames"] = 0, {}
    except OSError:
        skip("unavailable")
    try:
        home_repair_cursor(data_dir, state)
    except (OSError, ValueError):
        skip("cursor-unavailable")
    log(f"home ownership repair: repaired={result['repaired']} skipped={result['skipped']} "
        f"reasons={json.dumps(result['reasons'], sort_keys=True)} visited={result['visited']} "
        f"limit_reached={result['limited']} sample={json.dumps(sample)}")
    return result


def validate_isolation_startup(puid: int, pgid: int) -> None:
    """Refuse impossible required splits before home or mount-root writes."""
    if isolation_setting() != "required":
        return
    prefix = "required agent isolation: startup refused; "
    if os.geteuid() != 0:
        raise RuntimeFailure(prefix + "start the container as root, without --user")
    module = isolation()
    if not all(hasattr(module, name) for name in ("identity", "bootstrap", "drop")):
        raise RuntimeFailure(prefix + "image lacks isolation helpers")
    try:
        module.identity(puid, pgid)
    except module.IsolationError as error:
        raise RuntimeFailure(prefix + str(error)) from None


def home_service_uid(mode):
    """Validate before home preparation, preserving each isolation mode's policy."""
    module = isolation()
    try:
        return module._id(os.environ, "AGENT_ISOLATION_SERVICE_UID")
    except AttributeError:
        return 64000  # standalone bootstrap copy without isolation helpers
    except module.IsolationError as error:
        if mode == "required":
            raise RuntimeFailure(f"required agent isolation: startup refused; {error}") from None
        return module.DEFAULT_SERVICE_ID


def remap_home(home, data_dir, old_uid, old_gid, new_uid, new_gid):
    """Migrate agent-owned home entries, never service data or shared inodes."""
    mode = isolation_setting()
    service_uid = home_service_uid(mode)
    home, data_dir = safe_path(home), safe_path(data_dir)
    try:
        data = data_dir.stat()
        data_inode = (data.st_dev, data.st_ino)
    except FileNotFoundError:
        data_inode = None
    # Bind aliases on one host mount share this identity. Aliases reached through
    # two distinct host filesystems may not: keep retained data on its own volume.
    mounts = mount_points()
    roots = [(home, old_uid, old_gid, False)]
    roots += [(home / name, None, None, True) for name in HOME_VOLUMES if home / name in mounts]
    for root, previous_uid, previous_gid, mounted in roots:
        root_fd = None
        try:
            # Pin every component from the fixed image home. A cached mount path
            # is not proof its appuser-controlled parent still names that mount.
            try:
                root_fd = open_directory(root)
            except OSError:
                raise RuntimeFailure(f"home volume {root} must use real directories; check its mount and PUID:PGID ownership") from None
            info = os.fstat(root_fd)
            if (info.st_dev, info.st_ino) == data_inode:
                raise RuntimeFailure(f"home volume {root} overlaps DATA_DIR; use separate home and data volumes")
            if mounted:
                previous_uid, previous_gid = info.st_uid, info.st_gid
                if previous_uid == service_uid and previous_uid != new_uid:
                    raise RuntimeFailure(f"home volume {root} belongs to the service account; set its host ownership to PUID:PGID")
            if (previous_uid, previous_gid) == (new_uid, new_gid):
                continue
            for directory, dirs, files, fd in os.fwalk(".", dir_fd=root_fd, follow_symlinks=False):
                path = root / directory
                current = os.fstat(fd)
                if (current.st_dev, current.st_ino) == data_inode:
                    dirs[:] = []
                    continue
                # A fresh Docker bind can have a root-owned root. Change only that
                # directory inode, never any root-owned contents beneath it.
                if mounted and previous_uid == 0:
                    break
                kept = []
                for name in dirs:
                    entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    child = path / name
                    if (stat.S_ISDIR(entry.st_mode) and entry.st_dev == info.st_dev
                            and child not in mounts and not os.path.ismount(child)
                            and (entry.st_dev, entry.st_ino) != data_inode):
                        kept.append(name)
                dirs[:] = kept
                for name in (files if path == root else [".", *files]):
                    entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    if entry.st_uid != previous_uid or not (
                            stat.S_ISDIR(entry.st_mode) or stat.S_ISREG(entry.st_mode) and entry.st_nlink == 1):
                        continue
                    # Pin the inode as well as its parent: even a concurrent hardlink
                    # or parent-directory swap cannot redirect the ownership change.
                    child_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                    try:
                        pinned = os.fstat(child_fd)
                        if ((pinned.st_dev, pinned.st_ino) != (entry.st_dev, entry.st_ino)
                                or pinned.st_uid != previous_uid
                                or not (stat.S_ISDIR(pinned.st_mode)
                                        or stat.S_ISREG(pinned.st_mode) and pinned.st_nlink == 1)):
                            continue
                        gid = new_gid if pinned.st_gid == previous_gid else pinned.st_gid
                        os.fchown(child_fd, new_uid, gid)
                    finally:
                        os.close(child_fd)
            if root_fd is None:
                raise RuntimeFailure(f"home volume {root} changed during preparation; retry startup")
            # Commit last: an interrupted walk leaves the previous volume owner
            # as its retry marker, even after the container has been recreated.
            current = os.fstat(root_fd)
            if current.st_uid == previous_uid:
                gid = new_gid if current.st_gid == previous_gid else current.st_gid
                os.fchown(root_fd, new_uid, gid)
        finally:
            if root_fd is not None:
                os.close(root_fd)


def validate_mount_root(name, path):
    """Do not turn an unmounted image/import directory into runtime storage."""
    path = safe_path(path)
    trees = {Path(p) for p in ("/app", "/opt", "/usr", "/bin", "/sbin", "/etc",
                               "/lib", "/lib32", "/lib64", "/libx32",
                               sys.prefix, sys.base_prefix)}
    trees.add(Path(__file__).resolve().parents[1])
    if any(path == tree or tree in path.parents for tree in trees) and not mounted_directory(path):
        raise RuntimeFailure(f"{name} is inside an image tree; mount a volume at that path "
                             "or choose a path outside the image trees")
    return path


def maintenance_isolation(settings, account):
    """Dump/restore never migrate or release retained ownership, even against a live app.

    Reuse only a completed root-owned record. Database.open independently owns
    the cluster lock (online dumps may share; restores still require offline).
    """
    module = isolation()
    required = isolation_setting() == "required"
    prefix = "required agent isolation: startup refused; " if required else ""
    if not hasattr(module, "read_record"):
        if required:
            raise RuntimeFailure(prefix + "image lacks isolation helpers")
        return None
    record = module.read_record(Path(settings.effective_data_dir))
    if record is None:
        if required:
            raise RuntimeFailure(prefix + "maintenance requires an established isolation record; start the container normally first")
        # Optional isolation may have fallen back and rolled back at startup.
        # In that case maintenance must use the same single-account identity.
        return None
    try:
        ident = module.identity(account.pw_uid, account.pw_gid)
    except module.IsolationError as error:
        raise RuntimeFailure(prefix + str(error)) from None
    expected = {"puid": ident.puid, "pgid": ident.pgid,
                "service_uid": ident.suid, "service_gid": ident.sgid}
    if record.get("state") != "enabled" or any(record.get(k) != v for k, v in expected.items()):
        raise RuntimeFailure(prefix + "isolation record incomplete or identity changed; restart normally to retry")
    # A fresh offline maintenance container has the image's default passwd IDs.
    # Prepare its service account for custom IDs without touching retained data.
    try:
        module.ensure_account(ident)
    except (module.IsolationError, OSError, subprocess.CalledProcessError) as error:
        reason = str(error) if isinstance(error, module.IsolationError) else type(error).__name__
        raise RuntimeFailure(prefix + reason) from None
    return ident


def drop_privileges(settings, *, maintenance=False):
    """Root may prepare mount roots, never recursively repair database files."""
    global _agent_path
    mode = isolation_setting()  # Validate before touching mount roots or ownership.
    if os.geteuid() == 0:
        account = pwd.getpwnam("appuser")
        if not account.pw_uid or not account.pw_gid:
            raise RuntimeFailure("PUID/PGID must identify a non-root account")
        if account.pw_dir != "/home/appuser":
            raise RuntimeFailure("appuser home must be /home/appuser; recreate the container to repair its account")
        validate_isolation_startup(account.pw_uid, account.pw_gid)
        paths = [("DATA_DIR", settings.effective_data_dir)]
        if not maintenance:
            paths.append(("WORKSPACE_DIR", settings.effective_workspace_dir))
        roots = [validate_mount_root(name, Path(path)) for name, path in paths]
        for path in roots:
            fd = open_directory(path, create=True)
            try:
                # New named volumes retain the image UID, including offline
                # restore targets. Only the empty root inode may be re-owned;
                # maintenance never traverses or repairs retained contents.
                # Pin both lookup and chown against parent symlink swaps.
                if not os.listdir(fd):
                    os.fchown(fd, account.pw_uid, account.pw_gid)
            finally:
                os.close(fd)
        split = maintenance_isolation(settings, account) if maintenance else isolate(settings, account)
        if split is not None:
            try:
                isolation().drop(split)
            except (isolation().IsolationError, OSError) as error:
                prefix = "required agent isolation: startup refused; " if isolation().setting() == "required" else ""
                reason = str(error) if isinstance(error, isolation().IsolationError) else type(error).__name__
                raise RuntimeFailure(prefix + reason) from None
            _agent_path = os.environ.pop("SHUFFLE_CONTAINER_PATH", os.environ.get("PATH", ""))
            os.environ["PATH"] = isolation().trusted_path(_agent_path)
        else:
            os.initgroups(account.pw_name, account.pw_gid)
            os.setgid(account.pw_gid)
            os.setuid(account.pw_uid)
            if "SHUFFLE_CONTAINER_PATH" in os.environ:
                os.environ["PATH"] = os.environ.pop("SHUFFLE_CONTAINER_PATH")
        os.environ["HOME"] = account.pw_dir
    elif mode == "required":
        raise RuntimeFailure("required agent isolation: startup refused (container must start as root; remove --user)")
    elif mode == "on":
        log("agent isolation could NOT be enabled: the container did not start as root "
            "(--user or a hand-over); agents run unisolated")
    # Real ids: with agent isolation the effective ids are the service account's.
    for name, actual in (("PUID", os.getuid()), ("PGID", os.getgid())):
        if name in os.environ and int(os.environ[name]) != actual:
            raise RuntimeFailure("direct --user identity must match PUID/PGID; ownership is never repaired recursively")
    if not os.geteuid():
        raise RuntimeFailure("managed runtime must not run as root")
    root = safe_path(Path(settings.effective_data_dir))
    if not root.exists() or not os.access(root, os.W_OK | os.X_OK):
        raise RuntimeFailure("DATA_DIR must exist and be writable by the runtime UID; prepare mount ownership explicitly")


def probe_ready(url, timeout=None):
    """True when the readiness endpoint answers 200; never logs response content."""
    from urllib.request import urlopen
    try:
        with urlopen(url, timeout=READY_PROBE_TIMEOUT if timeout is None else timeout) as response:
            return response.status == 200
    except Exception:
        return False


def probe_live(url, timeout=None):
    """True when the liveness endpoint answers 200, None when the application
    has none (404: a revision older than /health/live), otherwise False."""
    from urllib.error import HTTPError
    from urllib.request import urlopen
    try:
        with urlopen(url, timeout=LIVE_PROBE_TIMEOUT if timeout is None else timeout) as response:
            return response.status == 200
    except HTTPError as exc:
        return None if exc.code == 404 else False
    except Exception:
        return False


def _live_url(ready_url):
    suffix = "/health/ready"
    return ready_url[:-len(suffix)] + "/health/live" if ready_url.endswith(suffix) else None


def update_hold():
    """Seconds an update must stay ready before it is confirmed.

    CI's updater lane shortens the wait through a test-only variable; nothing
    else sets it. It can only shorten the wait, and says so in the log."""
    value = os.environ.get(UPDATE_HOLD_TEST_VARIABLE)
    if value is None:
        return UPDATE_HOLD_SECONDS
    try:
        seconds = float(value)
    except ValueError:
        seconds = -1
    if not 0 <= seconds < UPDATE_HOLD_SECONDS:
        log(f"WARNING: ignoring the invalid test-only setting {UPDATE_HOLD_TEST_VARIABLE}")
        return UPDATE_HOLD_SECONDS
    log(f"WARNING: {UPDATE_HOLD_TEST_VARIABLE} is set: an update is confirmed after {seconds:g}s instead of "
        f"{UPDATE_HOLD_SECONDS:g}s and can then no longer be rolled back. It is for tests only; remove it")
    return seconds


class ReadinessMonitor:
    """Counts consecutive health failures; `check` says when to restart the app.

    The app is starting until it is `confirmed`: at its first ready answer, or
    with ``hold`` (an update's first start) once it has answered ready for
    that many seconds without a failure. While starting,
    READY_PROBE_STARTUP_SECONDS of not being ready restart it. After that only
    liveness counts: a live but unready app is reported, never restarted (#436)."""

    def __init__(self, url, *, probe=probe_ready, live_probe=probe_live, failures=None, startup_seconds=None,
                 live_failures=None, hold=0.0):
        self.url = url
        self.hold = hold
        self.live_url = _live_url(url)
        self.probe = probe
        self.live_probe = live_probe
        self.limit = READY_PROBE_FAILURES if failures is None else failures
        self.startup_limit = READY_PROBE_STARTUP_SECONDS if startup_seconds is None else startup_seconds
        self.live_limit = LIVE_PROBE_FAILURES if live_failures is None else live_failures
        self.failures = 0
        self.live_failures = 0
        self.confirmed = False
        self.ready_for = None  # seconds of unbroken ready answers while starting
        self.starting_for = 0.0  # seconds it was not ready while starting
        self.checked_at = time.monotonic()

    @property
    def interval(self):
        """Seconds until the next probe."""
        return READY_PROBE_INTERVAL if self.confirmed else min(READY_PROBE_STARTUP_INTERVAL, READY_PROBE_INTERVAL)

    def check(self):
        ready = self.probe(self.url)
        if ready or not self.confirmed or self.live_url is None:
            return self.record(ready)
        return self.record(False, live=self.live_probe(self.live_url))

    def record(self, ready, live=None):
        """``live`` is the liveness answer for an unready app: True, False, or
        None when there is none, so readiness decides as it did before."""
        # A paused container adds one long gap in which the app did not run, so a
        # gap counts for no more than the longest one between two probes.
        now = time.monotonic()
        gap = now - self.checked_at
        self.checked_at = now
        if ready:
            self.failures = self.live_failures = 0
            if not self.confirmed:
                self.ready_for = 0.0 if self.ready_for is None else self.ready_for + min(gap, READY_PROBE_STARTUP_INTERVAL)
                self.confirmed = self.ready_for >= self.hold
            return False
        self.failures += 1
        if not self.confirmed:
            self.ready_for = None
            self.starting_for += min(gap, READY_PROBE_INTERVAL)
            return self.starting_for >= self.startup_limit
        if live is None:
            return self.failures >= self.limit
        if live:
            self.live_failures = 0
            return False
        self.live_failures += 1
        return self.live_failures >= self.live_limit


_PROC = Path("/proc")
_thread_cpu = {}


def _signal_caught(pid, signum):
    """Whether ``pid`` installed a handler for ``signum`` (SigCgt in /proc).

    SIGUSR1's default action terminates, so it is sent only to an application
    whose faulthandler registered it."""
    try:
        for line in (_PROC / str(pid) / "status").read_text().splitlines():
            if line.startswith("SigCgt:"):
                return bool(int(line.split()[1], 16) >> (signum - 1) & 1)
    except (OSError, ValueError, IndexError):
        pass
    return False


def thread_states(pid, *, limit=256):
    """One line per thread of ``pid``: state (R running, D disk wait, S sleep),
    kernel wait channel, CPU seconds and their change since the last capture."""
    try:
        ticks = os.sysconf("SC_CLK_TCK")
    except (AttributeError, OSError, ValueError):
        ticks = 100
    try:
        tasks = sorted((_PROC / str(pid) / "task").iterdir(), key=lambda path: int(path.name))
    except (OSError, ValueError) as exc:
        return [f"thread states for pid {pid} unavailable ({type(exc).__name__})"]
    lines = []
    for task in tasks[:limit]:
        try:
            raw = (task / "stat").read_text()
            name = raw[raw.index("(") + 1:raw.rindex(")")]
            fields = raw[raw.rindex(")") + 2:].split()
            state, cpu = fields[0], (int(fields[11]) + int(fields[12])) / ticks
        except (OSError, ValueError, IndexError):
            continue
        try:
            wchan = (task / "wchan").read_text().strip() or "0"
        except OSError:
            wchan = "?"
        key = (pid, task.name)
        delta = "" if key not in _thread_cpu else f" (+{cpu - _thread_cpu[key]:.2f}s since the last capture)"
        _thread_cpu[key] = cpu
        lines.append(f"thread {task.name} ({name}) state={state} wchan={wchan} cpu={cpu:.2f}s{delta}")
    if len(tasks) > limit:
        lines.append(f"... {len(tasks) - limit} more threads not shown")
    return lines


def capture_freeze(process):
    """Record why a running app stopped answering, before it is stopped (#436).

    SIGUSR1 makes the app's faulthandler write every thread's stack to its
    freeze.log, without the GIL. The kernel's per-thread state tells a CPU spin
    (one thread R) from native I/O (D with a filesystem wait channel). py-spy,
    only when the image already has it, adds native frames."""
    pid = getattr(process, "pid", None)
    if not isinstance(pid, int) or pid <= 0 or process.poll() is not None:
        return
    usr1 = getattr(signal, "SIGUSR1", None)
    if usr1 is not None and _signal_caught(pid, usr1):
        try:
            os.kill(pid, usr1)
            log(f"asked application pid {pid} to dump every thread's stack to its freeze.log")
            time.sleep(STACK_DUMP_SETTLE)
        except OSError as exc:
            log(f"could not signal application pid {pid} for a stack dump ({type(exc).__name__})")
    else:
        log(f"application pid {pid} has no SIGUSR1 stack-dump handler; none requested")
    for line in thread_states(pid):
        log(line)
    py_spy = shutil.which("py-spy")
    if py_spy is None:
        return
    try:
        # The allow-listed environment only: the supervisor's own carries the
        # app's secrets (see _POSTGRES_ENV_NAMES).
        result = subprocess.run([py_spy, "dump", "--native", "--pid", str(pid)], capture_output=True, text=True,
                                timeout=PY_SPY_TIMEOUT, check=False, env=postgres_base_env())
    except (OSError, subprocess.SubprocessError) as exc:
        log(f"py-spy dump failed ({type(exc).__name__})")
        return
    for line in (result.stdout + result.stderr).splitlines():
        log(f"py-spy: {line}")


def watch(app, db, chrome, monitor=None, updates=None, restart=None, relaunch=None, chrome_current=None):
    """Supervise until STOP (returns 0) or a failure the container must restart for (1).

    An application that exits or stops answering readiness is handed to
    ``relaunch(app)``, which stops it, rolls back an update's failed first
    start, and returns the new process (None when the worker cannot run).
    At most RELAUNCH_LIMIT relaunches per RELAUNCH_WINDOW; then, or without
    ``relaunch``, the supervisor exits and the restart policy takes over."""
    hold, started = update_hold(), time.monotonic()
    next_probe = started + (monitor.interval if monitor is not None else 0)
    next_update = time.monotonic() + 1
    relaunched = []
    while not STOP.is_set():
        chrome_process = chrome_current() if chrome_current is not None else chrome
        failure = update_failure = None
        probe_failure = False
        if app.poll() is not None:
            failure = "application exited unexpectedly"
        elif db.process is not None and db.process.poll() is not None:
            log("managed PostgreSQL exited unexpectedly")
            return 1
        elif chrome_process is not None and chrome_process.poll() is not None:
            log("Chromium supervisor exited unexpectedly")
            return 1
        elif monitor is not None and time.monotonic() >= next_probe:
            probed_at = time.monotonic()
            previous_failures, previous_live_failures = monitor.failures, monitor.live_failures
            was_confirmed, previous_starting = monitor.confirmed, monitor.starting_for
            was_answering = monitor.ready_for is not None
            must_restart = monitor.check()
            next_probe = probed_at + monitor.interval
            if must_restart:
                probe_failure = True
                if not monitor.confirmed:
                    failure = f"application still not ready after {monitor.starting_for:.0f}s"
                elif monitor.live_failures:
                    failure = f"application liveness probe failed {monitor.live_failures} times in a row"
                else:
                    failure = f"application readiness probe failed {monitor.failures} times in a row"
            else:
                if not was_confirmed:
                    # Not ready yet is normal while starting: say so once, when it is slow.
                    if monitor.confirmed:
                        if previous_starting >= READY_PROBE_INTERVAL:
                            log(f"application ready after a slow start (over {previous_starting:.0f}s)")
                    elif monitor.failures and was_answering:
                        log(f"the updated application stopped answering within its first {monitor.hold:g}s; "
                            "not confirmed until it stays ready that long")
                    elif previous_starting < READY_PROBE_INTERVAL <= monitor.starting_for:
                        log(f"application still not ready after {monitor.starting_for:.0f}s; "
                            f"waiting up to {monitor.startup_limit:.0f}s")
                elif monitor.failures == 1:
                    log("application readiness degraded; waiting for subsequent probes")
                elif monitor.failures == monitor.limit and monitor.confirmed and monitor.live_failures == 0:
                    log(f"application not ready for {monitor.failures} probes in a row but still live; "
                        "leaving it running")
                elif previous_failures and monitor.failures == 0:
                    log("application readiness recovered")
                if monitor.live_failures > previous_live_failures:
                    log(f"application liveness probe failed ({monitor.live_failures} of {monitor.live_limit} "
                        "in a row before a restart)")
                elif previous_live_failures and monitor.live_failures == 0:
                    log(f"application liveness recovered after {previous_live_failures} failed probes")
                if monitor.live_failures == FREEZE_CAPTURE_AT:
                    log(f"application liveness probe failed {monitor.live_failures} times in a row; capturing diagnostics")
                    capture_freeze(app)
                if updates is not None and monitor.confirmed and monitor.failures == 0:
                    updates.healthy()
                    # An updated supervisor proves itself as long as an updated app.
                    if time.monotonic() - started >= hold:
                        confirm_handover(updates.root)
        if failure is None and updates is not None and time.monotonic() >= next_update:
            next_update = time.monotonic() + 1
            if getattr(updates, "refresh_requested", None) is not None and updates.refresh_requested.is_set():
                updates.refresh_requested.clear()
                # An older producer may have queued the now-deferred shortcut.
                # Refusal (including a failed status write) must leave the app serving.
                try:
                    updates.publish("ready" if updates.state.get("pending") else "idle",
                                    error=UPDATER_REFRESH_UNAVAILABLE)
                except Exception:
                    log("could not publish the updater refresh refusal; current worker left running")
            elif updates.install_requested.is_set():
                updates.install_requested.clear()
                try:
                    app = restart(app)
                    monitor = ReadinessMonitor(monitor.url, hold=hold)
                    next_probe = time.monotonic() + monitor.interval
                except RestartRejected as exc:
                    updates.publish("ready", error=exc.reason or "Could not restart for the update. Finish active sessions, check Allow updates, then retry.")
                except Exception:
                    # A stop request may have latched shutdown even when its
                    # response failed or timed out, so this worker is never
                    # advertised as usable again: relaunch replaces it with a
                    # fresh process (rolling back a started first boot).
                    failure = "application update restart failed after preflight"
                    update_failure = ("The update could not be started, so this worker went back to the "
                                      "version it was running. Try again later.")
            elif monitor.confirmed and monitor.failures == 0:
                updates.tick()
            elif updates.request_path.exists():
                # HTTP readiness can precede our first periodic probe. Service
                # explicit commands within their TTL, but do not begin automatic
                # checks yet. Install still validates live lifecycle preflight.
                updates.tick(requested_only=True)
        if failure is not None:
            if probe_failure:
                log(f"{failure}; capturing diagnostics before stopping it")
                capture_freeze(app)
            now = time.monotonic()
            relaunched = [moment for moment in relaunched if now - moment < RELAUNCH_WINDOW]
            if relaunch is None or len(relaunched) >= RELAUNCH_LIMIT:
                if relaunch is None and updates is not None:
                    updates.failed()
                log(f"{failure}; exiting so the container restarts")
                return 1
            log(f"{failure}; restarting the application")
            try:
                app = relaunch(app)
            except Exception as exc:
                log(f"could not restart the application ({type(exc).__name__}); exiting so the container restarts")
                return 1
            if app is None:
                log("the application cannot be started again; exiting so the container restarts")
                return 1
            relaunched.append(now)
            if updates is not None and update_failure and updates.state.get("pending"):
                updates.publish("ready", error=update_failure)
            if monitor is not None:
                monitor = ReadinessMonitor(monitor.url)
                next_probe = time.monotonic() + monitor.interval
            continue
        STOP.wait(0.2)
    return 0


def _update_error(exc):
    # UpdateError comes from the updater module loaded beside this file.
    return type(exc).__name__ == "UpdateError"


def updater_refresh_mode(image):
    if isolation().ACTIVE is not None or "source-supervisor" not in (image.get("provides") or []):
        return "image_update_required"
    if os.environ.get("SHUFFLE_SOURCE_SUPERVISOR", "1").strip() == "0":
        return "disabled"
    return "container_restart_required"


UPDATER_REFRESH_UNAVAILABLE = (
    "In-app updater refresh is unavailable. Reloading the updater requires a separately approved container restart."
)


def prepare_updater_refresh(updates):
    """Fail closed for stale callers; only process startup may hand over the supervisor."""
    raise RestartRejected("Updater refresh is unavailable", UPDATER_REFRESH_UNAVAILABLE)


def _release_restart(updates, token):
    if token is None:
        return
    try:
        updates.lifecycle(f"restart-release?token={token}")
    except Exception:
        log("could not release the restart reservation; it expires on its own")


def _reserve_restart(updates):
    """Close the app's admission before verifying the update (#1121).

    An idle restart never stops work: a turn or task that starts during
    verification would otherwise be stopped by the quiesce call. Returns the
    reservation token to release on refusal, or None when the running app
    predates the fence (then today's active-sessions check applies)."""
    token = secrets.token_hex(16)
    answer = None
    try:
        answer = updates.lifecycle(f"restart-reserve?token={token}")
    except Exception as exc:
        if getattr(getattr(exc, "response", None), "status_code", None) not in (404, 405):
            _release_restart(updates, token)  # the request may still have landed
            raise RestartRejected("Application update preflight failed") from exc
    if isinstance(answer, dict) and "reserved" in answer:
        if answer["reserved"] is not True:
            raise RestartRejected(str(answer.get("reason") or "Finish active sessions before restarting"))
        return token
    try:
        busy = updates.lifecycle("active-sessions").get("active_sessions") != 0
    except Exception as exc:
        raise RestartRejected("Application update preflight failed") from exc
    if busy:
        raise RestartRejected("Finish active sessions before restarting")
    return None


def _quiesce(updates, token):
    """Ask the app to stop its sessions; True when it did.

    With a reservation the request carries its token, and the app decides in
    one step whether admission is still closed (or the worker is still idle)
    and latches it until the process is replaced. Verification may have
    outlasted the lease, and this supervisor may be delayed before or after
    this call: neither can stop work that started in between. A refusal (409)
    stops nothing."""
    if token is None:
        return updates.lifecycle("stop-sessions").get("stopped") is True
    try:
        return updates.lifecycle(f"stop-sessions?token={token}").get("stopped") is True
    except Exception as exc:
        if getattr(getattr(exc, "response", None), "status_code", None) == 409:
            raise RestartRejected("Finish active sessions before restarting") from exc
        raise


def restart_into_update(current, updates, env, before_start=None):
    """Replace the running app with the staged update; returns the new process.

    RestartRejected leaves ``current`` untouched and serving, with its
    admission reopened. Any other error comes after the worker was asked to
    quiesce, and watch replaces it with a fresh process (start_current)."""
    token = _reserve_restart(updates)
    try:
        # Validate staged files, policy and room for the database copy
        # before stopping the healthy app.
        command, cwd, child_env = updates.launch(env, activate=True)
        updates.snapshot_room()
    except BaseException as exc:
        _release_restart(updates, token)
        if not isinstance(exc, Exception):
            raise
        raise RestartRejected("Application update preflight failed", str(exc) if _update_error(exc) else None) from exc
    # Admission is closed, so this quiesce finds nothing new to stop; an
    # older app without the fence keeps today's behaviour.
    # Once sent, even a timeout cannot prove the worker is still usable.
    if not _quiesce(updates, token):
        raise RuntimeFailure("Could not quiesce the worker")
    stop_group(current, APP_STOP_SECONDS)
    updates.activating()  # copies the database when the update needs it, then records the first start
    if before_start is not None:
        before_start(child_env)
    return start_app(command, cwd, child_env, updates.root)


def start_current(current, updates, env, before_start=None):
    """Stop ``current`` and start the version that should run now: after a
    failed first start, the previous one over the restored database copy.
    None when the worker cannot run (blocked, or its build fails to verify)."""
    stop_group(current, APP_STOP_SECONDS)
    command, cwd, child_env = [sys.executable, "-m", "app.main"], None, env
    if updates is not None:
        updates.failed()
        if updates.state.get("blocked"):
            return None
        try:
            command, cwd, child_env = updates.launch(env)
        except Exception as exc:
            log(str(exc) if _update_error(exc) else f"cannot start the application ({type(exc).__name__})")
            return None
    if before_start is not None:
        before_start(child_env)
    return start_app(command, cwd, child_env, updates.root if updates is not None else None)


def shutdown(app, chrome, db):
    # tini forwards only to THIS supervisor. All three children have separate
    # process groups, so app cleanup can still use PostgreSQL and Chromium.
    try:
        stop_group(app, APP_STOP_SECONDS)
    finally:
        try:
            stop_group(chrome, 5)
        finally:
            db.close()


def run(settings, action, filename=None):
    db = Database(settings)
    app = chrome = chrome_log = chrome_scripts = source = updates = None
    try:
        if action == "restore":
            # pg_restore inherits the OS descriptor, not Python's buffered
            # position. Header validation must not leave native reads at the
            # buffer's read-ahead offset after seek(0).
            source = open(filename, "rb", buffering=0)
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode) or source.read(5) != b"PGDMP":
                raise RuntimeFailure("restore requires a custom-format PostgreSQL logical archive")
            source.seek(0)
            db.command(["pg_restore", "--list"], source=source, timeout=30)
            source.seek(0)
        db.open(purpose=action)
        if action == "dump":
            db.dump(filename)
            return 0
        if action == "restore":
            db.restore(source)
            return 0
        # The descriptor is published only after authenticated readiness and
        # before any child starts. Inherited retired DB settings cannot select
        # a different server, even in worktrees or child processes.
        db.publish_descriptor()
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("DATABASE_", "POSTGRES_", "PG"))}
        env["DATA_DIR"] = str(settings.effective_data_dir)
        if isolation().ACTIVE is not None:
            env.update(isolation().app_environment(settings, _agent_path))
        # A provenance-free development image stays pinned. Production images
        # carry a main-history ordinal and what they provide (update_contract).
        image_file = image_dir() / "image.json"
        if image_file.is_file():
            image = json.loads(image_file.read_text())
            db.clone_copies = CLONE_CAPABILITY in (image.get("provides") or [])
            if is_production(image):
                import httpx
                module = load_updater()
                ContainerUpdates, UpdateError = module.ContainerUpdates, module.UpdateError
                token = secrets.token_hex(32)
                env["SHUFFLE_DESKTOP_LIFECYCLE_TOKEN"] = token
                root = safe_path(settings.effective_data_dir / "application-updates")
                root.mkdir(parents=True, exist_ok=True, mode=0o700)
                safe_path(root / "versions").mkdir(exist_ok=True, mode=0o700)
                env["SHUFFLE_CONTAINER_UPDATES"] = str(root)

                def lifecycle(action):
                    method = "POST" if action.split("?", 1)[0] in (
                        "stop-sessions", "restart-reserve", "restart-release") else "GET"
                    with httpx.Client(trust_env=False, timeout=35) as client:
                        response = client.request(method, f"http://127.0.0.1:{settings.port}/api/v1/internal/desktop/{action}",
                                                  headers={"Authorization": f"Bearer {token}"})
                        response.raise_for_status()
                        return response.json()

                from app.core.update_channel import selection
                try:
                    channel, _ = selection(root)
                except (ValueError, KeyError, TypeError) as exc:
                    raise RuntimeFailure("Invalid update channel configuration") from exc
                # The API compares the saved choice with this running supervisor.
                env["SHUFFLE_UPDATE_CHANNEL"] = channel
                try:
                    updates = ContainerUpdates(root, image, (image_dir() / "application-update-key.pem").read_bytes(),
                                               lambda: lifecycle("update-policy").get("allow_updates") is True, lifecycle,
                                               channel=channel, database=db, refresh_mode=updater_refresh_mode(image),
                                               image_root=image_dir().parent)
                except UpdateError as exc:
                    raise RuntimeFailure(str(exc)) from exc
        chrome_selection = None

        def select_chrome(selected_env):
            # Re-select with the application revision, including rollback. Never
            # modify os.environ: PostgreSQL keeps the image's PATH/libraries.
            nonlocal chrome, chrome_log, chrome_scripts, chrome_selection
            if os.environ.get("START_CHROME", "1") != "1":
                return
            if selected_env.get("SHUFFLE_RUNTIME_OVERLAYS") != "1":
                selected_env = env  # preserve the image browser path for ordinary releases
            selection = tuple(selected_env.get(key) for key in ("PATH", "LD_LIBRARY_PATH", "CHROME_EXECUTABLE"))
            if chrome is not None and chrome.poll() is None and selection == chrome_selection:
                return
            stop_group(chrome, 5)
            if updates is not None and isolation().ACTIVE is not None:
                isolation().ensure_traversable(updates.root, log)
            with isolation().agent_files():
                if chrome_scripts is not None:
                    shutil.rmtree(chrome_scripts)
                if chrome_log is None:
                    logdir = Path.home() / ".config"
                    logdir.mkdir(parents=True, exist_ok=True)
                    chrome_log = open(logdir / "chrome.log", "ab")
                command, browser_env, chrome_scripts = chrome_command(chrome_env(selected_env))
            chrome = subprocess.Popen(command, env=browser_env, stdout=chrome_log, stderr=chrome_log,
                                      start_new_session=True, **isolation().agent_spawn())
            chrome_selection = selection

        if STOP.is_set():
            return 0
        try:
            command, cwd, child_env = updates.launch(env) if updates else ([sys.executable, "-m", "app.main"], None, env)
        except UpdateError as exc:
            raise RuntimeFailure(str(exc)) from exc
        select_chrome(child_env)
        app = start_app(command, cwd, child_env, updates and updates.root)

        def restart(current):
            nonlocal app
            app = restart_into_update(current, updates, env, before_start=select_chrome)
            return app

        def relaunch(current):
            nonlocal app
            app = start_current(current, updates, env, before_start=select_chrome)
            return app

        log("authenticated database ready; application started")
        return watch(app, db, chrome, ReadinessMonitor(f"http://127.0.0.1:{settings.port}/health/ready"), updates,
                     restart, relaunch, chrome_current=lambda: chrome)
    finally:
        try:
            if updates is not None:
                updates.close()
            shutdown(app, chrome, db)
        finally:
            if source is not None:
                source.close()
            if chrome_log is not None:
                chrome_log.close()
            if chrome_scripts is not None:
                with isolation().agent_files():
                    shutil.rmtree(chrome_scripts, ignore_errors=True)


def request_stop(signum, frame):
    # Signal context: no locks, no logging (see StopFlag).
    STOP.set()


def install_stop_handlers():
    STOP.clear()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, request_stop)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action")
    sub.add_parser("run")
    validate = sub.add_parser("validate-isolation")
    validate.add_argument("--new-uid", type=int, required=True)
    validate.add_argument("--new-gid", type=int, required=True)
    remap = sub.add_parser("remap-home")
    for name in ("old-uid", "old-gid", "new-uid", "new-gid"):
        remap.add_argument("--" + name, type=int, required=True)
    for action in ("dump", "restore"):
        sub.add_parser(action).add_argument("--file", required=True)
    args = parser.parse_args(argv)
    install_stop_handlers()
    try:
        if args.action in {"validate-isolation", "remap-home"}:
            validate_isolation_startup(args.new_uid, args.new_gid)
            if args.action == "validate-isolation":
                return 0
            mode = isolation_setting()
            home_service_uid(mode)
            if os.geteuid() != 0 or min(args.old_uid, args.old_gid, args.new_uid, args.new_gid) <= 0:
                raise RuntimeFailure("home remapping requires root and non-root account IDs")
            settings = load_startup_settings()
            home = Path("/home/appuser")
            remap_home(home, settings.effective_data_dir,
                       args.old_uid, args.old_gid, args.new_uid, args.new_gid)
            repair_home_root_files(home, settings.effective_data_dir, settings.effective_workspace_dir,
                                   args.new_uid, args.new_gid)
            return 0
        drop_privileges(load_startup_settings(), maintenance=args.action in {"dump", "restore"})
        # Only unprivileged code may import the application (or hand over to a
        # retained update's supervisor/interpreter on the data volume).
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        settings = load_settings()
        # After the drop: setuid() resets the flag to suid_dumpable.
        harden_process_introspection(settings)
        if (args.action or "run") == "run":
            handover(settings)
        return run(settings, args.action or "run", getattr(args, "file", None))
    except RuntimeFailure as error:
        log(str(error))
    except Exception as error:
        # Never include exception text, source lines or locals: those may hold a
        # DSN/password. The type and our own call site still make CI actionable.
        trace = error.__traceback__
        line = 0
        while trace is not None:
            if trace.tb_frame.f_code.co_filename == __file__:
                line = trace.tb_lineno
            trace = trace.tb_next
        log(f"operation failed ({type(error).__name__} at container_runtime.py:{line}); "
            "check configuration, permissions, and retained state (details suppressed)")
    return 1


if __name__ == "__main__":
    # Entrypoint runs the image interpreter with -I: no user site, PYTHONPATH,
    # or caller working directory participates in the root phase's imports.
    sys.exit(main())

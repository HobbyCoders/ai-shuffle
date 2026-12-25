"""One command for a private, live-reloading dev copy of this checkout.

    python -m scripts.devloop up [--workers 1|2] [--host 0.0.0.0 --browser-host IP] [--ttl-seconds N]
                                 [--no-vite] [--seed default|none] [--status PATH] [--ci]
                                 [--durable-db]
                                 [--claude-cli fake|none] [--voice-engine gpt-live|gpt-live-1.2|grok]
                                 [--fake-voice-host 127.0.0.1|0.0.0.0]
    python -m scripts.devloop status [--status PATH] [--wait SECONDS]
    python -m scripts.devloop down [--status PATH]

``up`` starts the fake AI and the fake voice provider, an isolated app with its own throwaway PostgreSQL
(``app.preview_run``'s lease), and Vite dev with HMR for this checkout's
frontend; seeds data; prints one access link; writes a status JSON. It
restarts only the app process when a Python file under app/ or fluid/
changes. Run it under a Monitor task, never daemonize it: Ctrl-C, SIGTERM,
SIGHUP, ``down``, parent loss and the TTL all tear everything down, and a
detached guardian (``scripts/devloop/guardian.py``) finishes the teardown if
``up`` itself is SIGKILLed. ``--ci`` is the non-interactive form CI uses.
"""
from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import logging
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend"
log = logging.getLogger("devloop")
#: Graceful stop budget for the app (restarts and teardown). Open SSE/WebSocket
#: streams keep uvicorn waiting, so after this the app is SIGKILLed and any
#: in-flight work in it is cut off. PostgreSQL is a separate process and
#: survives. The one start-up job that must not be cut, the first start's seed,
#: is protected twice: :class:`RestartGate` holds file-change restarts until
#: that start is ready, and a seed cut anyway is reported, never re-run.
APP_STOP_SECONDS = 4
#: How long the gate holds restarts for a first start that neither answers nor
#: exits (a hang): after this an edit restarts it anyway.
FIRST_START_GRACE_SECONDS = 180
#: ``--ci`` prints exactly one of these, then a JSON object, on one stdout line.
READY_LINE = "DEVLOOP_READY"
FAILED_LINE = "DEVLOOP_FAILED"
#: Signals that stop ``up`` with a full teardown. SIGHUP: the terminal or the
#: Monitor's pty went away. TaskStop SIGTERMs the group, then SIGKILLs every
#: descendant about a second later; the guardian finishes what that cuts off.
#: Windows has no SIGHUP; leaving it out keeps this module importable there.
STOP_SIGNALS = tuple(
    sig for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGHUP", None)) if sig is not None
)
#: ``up --voice-engine``: the engine the seed sets for calls (both reach the fake voice provider).
VOICE_ENGINES = ("gpt-live", "gpt-live-1.2", "grok")


class StatusError(Exception):
    """A status path that is not safely private to this user."""


def status_directory() -> Path:
    """Private to this user: ``$XDG_RUNTIME_DIR`` when set, else a per-uid temp dir."""
    from app.core.temp_scratch import devloop_status_directory
    return devloop_status_directory()


def default_status_path(root: Path = ROOT) -> Path:
    """Per checkout, in :func:`status_directory` (never the repo).

    The definition lives in ``app.core.temp_scratch``: the installed app's
    scratch reaper reads the same path and ships without this package.
    """
    from app.core.temp_scratch import devloop_status_path
    return devloop_status_path(root)


def ensure_private_dir(directory: Path) -> None:
    """Create ``directory`` 0700, or accept it only if it is already private to us.

    A shared temp dir lets another user pre-create the directory (or a symlink
    in its place) and then read or swap the status file; refuse that.
    """
    try:
        directory.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        pass
    info = os.lstat(directory)
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077):
        raise StatusError(
            f"Refusing the status directory {directory}: it must be a real directory owned "
            "by you with no group or other access (chmod 700), or pass another --status")


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat(timespec="seconds")


def read_status(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def load_status(path: Path) -> dict | None:
    """The launcher status at ``path``: None if absent or unreadable JSON.

    Raises :class:`StatusError` for a symlink, a non-file or a file another
    user owns, so ``down`` never signals a pid someone else wrote down.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as exc:  # ELOOP: a symlink
        raise StatusError(f"Refusing the status file {path}: {exc.strerror}") from None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise StatusError(
                f"Refusing the status file {path}: it is not a regular file owned by you")
        try:
            data = json.loads(stream.read().decode("utf-8"))
        except ValueError:
            return None
    return data if isinstance(data, dict) else None


def write_private_json(path: Path, data: dict) -> None:
    """Atomically replace ``path`` with a 0600 file, never through a planted link."""
    ensure_private_dir(path.parent)
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)  # a stale tmp from a killed launcher
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(data, stream, indent=2)
    os.replace(tmp, path)


def status_alive(status: dict) -> bool:
    """The recorded launcher is still the same live process (not a reused pid).

    An exited launcher its parent has not reaped yet (a zombie, as when the
    CI driver that started it runs ``down``) still has its start time; it is
    gone all the same.
    """
    from scripts.devloop.guardian import alive

    pid, identity = status.get("pid"), status.get("pid_identity")
    return isinstance(pid, int) and isinstance(identity, str) and alive(pid, identity)


def answers_http(host: str, port: int, path: str = "/", timeout: float = 1.0) -> bool:
    """Any HTTP response (403 included) means the listener finished starting."""
    connection = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        connection.request("GET", path)
        connection.getresponse().read()
        return True
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def _connect_host(host: str) -> str:
    return "127.0.0.1" if ipaddress.ip_address(host).is_unspecified else host


def _url_host(host: str) -> str:
    return f"[{host}]" if ":" in host else host


class RestartGate:
    """Holds file-change restarts until a start has got ready (and so seeded).

    A start seeds the data inside its lifespan, and the app answers HTTP only
    after that, so "ready" means the seed is finished (done or failed). A
    restart before then would SIGKILL a half-done seed. The gate opens for good
    (:attr:`is_open`) only when a start gets ready. Until then each start holds
    the changes seen while it runs and folds them into one restart when it
    stops being cuttable: it exited by itself (a crash must stay fixable) or it
    hung past :data:`FIRST_START_GRACE_SECONDS`. That pass lasts only until the
    next start: the start the fix triggers is the one that seeds, so it is held
    closed again (:meth:`started`).
    """

    def __init__(self, restart: threading.Event) -> None:
        self.restart = restart
        self.lock = threading.Lock()
        self.is_open = False
        #: The current start crashed or hung: nothing to cut until the next one.
        self.passing = False
        self.pending = False

    def request(self) -> bool:
        """A source change: restart now, or hold it. True if it was held."""
        with self.lock:
            if self.is_open or self.passing:
                self.restart.set()
                return False
            self.pending = True
            return True

    def started(self) -> None:
        """A new app start: hold changes again until it is ready (or not cuttable)."""
        with self.lock:
            self.passing = False

    def release(self) -> None:
        """The current start exited by itself or hung: let changes restart it."""
        with self.lock:
            if self.is_open or self.passing:
                return
            self.passing = True
            self._flush("the app start ended or hung; applying the change seen meanwhile")

    def open(self) -> None:
        """A start got ready: its seed is finished, restarts pass from now on."""
        with self.lock:
            if self.is_open:
                return
            self.is_open = True
            self._flush("first start settled; applying the change seen meanwhile")

    def _flush(self, message: str) -> None:
        if self.pending:
            self.pending = False
            log.info(message)
            self.restart.set()


class Watcher(threading.Thread):
    """Requests a restart when a Python file under app/ or fluid/ changes."""

    def __init__(self, gate: RestartGate, *, poll: bool = False) -> None:
        super().__init__(name="devloop-watch", daemon=True)
        self.gate, self.poll = gate, poll
        self.stop_event = threading.Event()

    def run(self) -> None:
        from watchfiles import PythonFilter, watch

        class SourceFilter(PythonFilter):
            def __call__(self, change: Any, path: str) -> bool:
                parts = Path(path).parts
                return super().__call__(change, path) and "tests" not in parts

        for changes in watch(ROOT / "app", ROOT / "fluid", watch_filter=SourceFilter(),
                             stop_event=self.stop_event, debounce=1600, step=300,
                             raise_interrupt=False, force_polling=self.poll or None):
            names = sorted({os.path.relpath(path, ROOT) for _, path in changes})
            shown = ", ".join(names[:5])
            if len(names) > 5:
                shown += f" (+{len(names) - 5} more)"
            if self.gate.request():
                log.info("change: %s -> restarting once the first start (and seed) is done",
                         shown)
            else:
                log.info("change: %s -> restarting the app", shown)

    def stop(self) -> None:
        self.stop_event.set()


class Instance:
    """The status file and the readiness reporting for one ``up``."""

    def __init__(self, args: argparse.Namespace, directory: Path, env: dict, fake: Any,
                 vite_port: int | None, gate: RestartGate | None = None,
                 *, status_writer: Callable[[dict], None] | None = None) -> None:
        from app.core.temp_scratch import process_identity

        self.args, self.directory, self.env, self.fake = args, directory, env, fake
        self.vite_port = vite_port
        self.status_writer = status_writer
        self.gate = gate or RestartGate(threading.Event())
        #: Set by a stop signal: the status says "stopping" and is never rewritten.
        self.retired = False
        #: ``up``'s managed PostgreSQL, recorded for the guardian once it runs.
        self.database: Any = None
        #: ``up``'s stop event; ``--ci`` sets it when the instance cannot be used.
        self.stopped: threading.Event | None = None
        self.failed: str | None = None
        #: The link and seed are announced on the first start that gets ready,
        #: which is not the first start when that one crashed.
        self.announced = False
        self.vite: subprocess.Popen | None = None
        self.port = int(env["SHUFFLE_PREVIEW_PORT"])
        self.connect = _connect_host(str(args.host))
        self.browser = _url_host(str(args.browser_host or args.host))
        self.started = time.time()
        self.app: subprocess.Popen | None = None
        self.app_started = 0.0
        self.starts = 0
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.done = threading.Event()
        self.data: dict[str, Any] = {
            "format": 1, "pid": os.getpid(), "pid_identity": process_identity(os.getpid()),
            "checkout": str(ROOT), "branch": _branch(), "state": "starting",
            "mode": "ci" if getattr(args, "ci", False) else "dev",
            "started_at": _iso(self.started), "expires_at": _iso(self.started + args.ttl_seconds),
            "access_link": None,
            "urls": {"ui": f"http://{self.browser}:{vite_port or self.port}/",
                     "vite": f"http://{self.browser}:{vite_port}/" if vite_port else None,
                     "preview_listener": f"http://{self.browser}:{self.port}/"},
            "app": {"pid": None, "pid_identity": None, "starts": 0, "last_ready_seconds": None,
                    "local_port": int(env["PORT"]),
                    "protected_port": int(env["SHUFFLE_PROTECTED_PORT"])},
            "vite": None, "postgres": None,
            "fake_ai": {"url": fake.url, "request_log": str(fake.log_path),
                        "scenarios_dir": str(fake.scenarios.directory),
                        "scenarios": sorted(fake.scenarios.load())},
            "scratch_dir": str(directory), "data_dir": env["DATA_DIR"],
            "workspace_dir": env["WORKSPACE_DIR"], "seed": None,
        }

    # ── status file ──
    def write(self, **changes: Any) -> None:
        with self.lock:
            if self.retired:
                return
            self.data.update(changes)
            self._write_status()

    def _write_status(self) -> None:
        if self.status_writer is not None:
            self.status_writer(self.data)
        else:
            write_private_json(self.args.status, self.data)

    def retire(self) -> None:
        """A stop began: say so at once, before the slow teardown.

        A stop from Monitor/TaskStop SIGKILLs this process about a second after
        its SIGTERM, long before the app and PostgreSQL are down, so "ready"
        must not survive until the end of the teardown. Nothing rewrites the
        file after this; the guardian removes it if the teardown is cut off.
        """
        with self.lock:
            if self.retired:
                return
            self.retired = True
            self.data["state"] = "stopping"
            try:
                self._write_status()
            except (OSError, StatusError):
                self.args.status.unlink(missing_ok=True)

    # ── supervise() hook ──
    def on_app_start(self, process: subprocess.Popen) -> None:
        from app.core.temp_scratch import process_identity

        self.starts += 1
        self.gate.started()
        self.app, self.app_started = process, time.monotonic()
        log.info("app %s (pid %s)", "starting" if self.starts == 1 else "restarting", process.pid)
        with self.lock:
            self.data["app"].update(pid=process.pid, pid_identity=process_identity(process.pid),
                                    starts=self.starts)
        self.record_postgres()
        self.write(state="waking" if self.data["state"] == "waking"
                   else "starting" if self.starts == 1 else "restarting")
        self.wake.set()

    def record_postgres(self) -> None:
        """Publish EVERY postmaster identity, before app startup (also after wake)."""
        from app.core.temp_scratch import process_identity

        postgres = getattr(self.database, "process", None)
        if postgres is not None:
            socket = getattr(self.database, "socket", None)
            self.write(postgres={"pid": postgres.pid,
                                 "pid_identity": process_identity(postgres.pid),
                                 "socket_dir": str(socket) if socket else None})

    # ── readiness ──
    def on_app_exit(self, process: subprocess.Popen) -> None:
        """supervise(): the app exited on its own (not a restart or teardown)."""
        self.write(state="app-exited")
        # Nothing left to interrupt: the fix must restart it. Only this start's
        # pass: the start the fix triggers seeds and is held closed again.
        self.gate.release()

    def report(self) -> None:
        """Thread: report every app (re)start once it answers HTTP."""
        while not self.done.is_set():
            self.wake.wait(0.5)
            if not self.wake.is_set():
                continue
            self.wake.clear()
            process, started = self.app, self.app_started
            while not self.done.is_set() and process is self.app and process.poll() is None:
                if (answers_http(self.connect, self.port, "/api/preview")
                        and (not self.vite_port or answers_http(self.connect, self.vite_port))):
                    self._ready(process, round(time.monotonic() - started, 1))
                    break
                if time.monotonic() - started > FIRST_START_GRACE_SECONDS:
                    self.gate.release()
                time.sleep(0.25)

    def _ready(self, process: subprocess.Popen, seconds: float) -> None:
        with self.lock:
            self.data["app"]["last_ready_seconds"] = seconds
        if not self.announced:
            self.announced = True
            self._announce(seconds)
        else:
            log.info("app ready again in %.1fs (pid %s)", seconds, process.pid)
            self.write(state="ready")
        self.gate.open()

    def _announce(self, seconds: float) -> None:
        from app.core import preview_access

        access = read_status(self.directory / "access.json") or {}
        seed = read_status(self.directory / "seed.json")
        link = access.get("url")
        if link and self.vite_port:
            link = preview_access.preview_url(access["session_id"], self.browser.strip("[]"),
                                              self.vite_port, token=access["token"])
        self.write(state="ready", access_link=link, seed=seed)
        lines = [
            f"app ready in {seconds:.1f}s",
            f"open once in the agent browser: {link}",
            f"status file: {self.args.status}",
            f"fake AI: {self.fake.url} (request log {self.fake.log_path})",
        ]
        if seed is not None:
            lines.append("seed: " + ("ok" if seed.get("ok") else f"FAILED: {seed.get('error')}"))
        if seed is not None and not seed.get("ok"):
            log.error("SEED FAILED: %s", seed.get("error"))
        for line in lines:
            log.info(line)
        if getattr(self.args, "ci", False):
            self._ci_verdict(link, seed, seconds)

    def _ci_verdict(self, link: str | None, seed: dict | None, seconds: float) -> None:
        """``--ci``: one machine-readable line; an unusable instance stops at once."""
        problem = None
        if not link:
            problem = "no access link was minted"
        elif self.args.seed != "none" and not (seed or {}).get("ok"):
            problem = f"seed failed: {(seed or {}).get('error', 'no seed result')}"
        record = {"status": str(self.args.status), "ui": self.data["urls"]["ui"],
                  "pid": os.getpid(), "seconds": seconds}
        if problem is None:
            print(READY_LINE + " " + json.dumps(record), flush=True)
            return
        self.failed = problem
        print(FAILED_LINE + " " + json.dumps({**record, "error": problem}), flush=True)
        if self.stopped is not None:
            self.stopped.set()


def _branch() -> str | None:
    try:
        return subprocess.run(["git", "-C", str(ROOT), "branch", "--show-current"],
                              capture_output=True, text=True, timeout=10,
                              check=False).stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def _vite_command(host: str, port: int) -> list[str]:
    return [str(FRONTEND / "node_modules" / ".bin" / "vite"), "dev", "--host", host,
            "--port", str(port), "--strictPort"]


def application_environment(args: argparse.Namespace, directory: Path, port: int,
                            protected: int, *, extra: dict) -> dict:
    """Keep the preview isolated; optional background work needs an explicit CLI opt-in."""
    from app.preview_run import preview_environment

    env = preview_environment(
        directory, port, protected, host=str(args.host),
        browser_host=str(args.browser_host or args.host), ttl_seconds=args.ttl_seconds,
        extra=extra,
    )
    if args.transcript_producer:
        env["AI_SHUFFLE_TRANSCRIPT_PRODUCER"] = "1"
    if getattr(args, "browser_cdp_port", None):
        env.update(browser_environment(args.browser_cdp_port))
    return env


def browser_environment(port: int) -> dict:
    """Opt the copy into the Browser panel against a separately launched Chromium.

    The copy never starts a browser: the caller runs a throwaway Chromium
    (docker/start-chrome.sh, its own HOME and port) and names its loopback
    DevTools port here. The worker's known port is refused; a port number
    cannot prove whose browser it is, so naming a throwaway one is the caller's
    job (docs/internal/dev-loop.md).
    """
    own = int(os.environ.get("CHROME_CDP_PORT") or 9221)
    if port == own or not 1024 <= port <= 65535:
        raise SystemExit(f"--browser-cdp-port must be a free port other than the worker's own ({own})")
    built = ROOT / "browser-mcp" / "dist" / "index.js"
    entry = str(built) if built.exists() else os.environ.get("BROWSER_MCP_ENTRY", "")
    env = {"START_CHROME": "1", "CHROME_CDP_PORT": str(port)}
    if entry:
        env["BROWSER_MCP_ENTRY"] = entry
    return env


def vite_environment(env: dict, api: str) -> dict:
    """Vite needs no credentials either: the app's controlled PATH/LANG/HOME."""
    keep = {key: env[key] for key in ("PATH", "LANG", "LD_LIBRARY_PATH", "HOME") if key in env}
    return {**keep, "AI_SHUFFLE_DEV_API": api, "BROWSER": "none", "NO_COLOR": "1",
            "FORCE_COLOR": "0"}


def _ensure_frontend() -> None:
    if (FRONTEND / "node_modules" / ".bin" / "vite").exists():
        return
    log.info("frontend/node_modules is missing: running npm ci (one time)")
    subprocess.run(["npm", "ci", "--no-audit", "--no-fund"], cwd=FRONTEND, check=True)


def _validate(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    browser = args.browser_host or args.host
    if browser.is_unspecified:
        parser.error("--browser-host must name a reachable address for a wildcard --host")
    for name in ("port", "vite_port"):
        value = getattr(args, name)
        if value is not None and (not 1024 <= value <= 65535 or value in (8000, 8001)):
            parser.error(f"--{name.replace('_', '-')} must be a free port other than 8000/8001")
    if args.port is not None and args.port == args.vite_port:
        parser.error("--port and --vite-port must differ")
    if not 0 < args.ttl_seconds <= 14400:
        parser.error("--ttl-seconds must be positive and at most four hours")
    if str(args.fake_voice_host) not in ("127.0.0.1", "0.0.0.0"):
        parser.error("--fake-voice-host must be 127.0.0.1 or 0.0.0.0 (the app reaches it over loopback)")
    if getattr(args, "workers", 1) == 2 and args.seed != "default":
        parser.error("--workers 2 uses the default seed on A and an empty seed on B")
    if args.ci:
        if not args.host.is_loopback or args.browser_host is not None:
            parser.error("--ci binds loopback only (no --host/--browser-host)")
        if not args.fake_voice_host.is_loopback:
            parser.error("--ci binds loopback only (no --fake-voice-host)")
        if args.vite_port is not None:
            parser.error("--ci serves the stamped build; --vite-port does not apply")
        args.no_vite = True
    # Pair presence and CI need stable processes, even without browser traffic.
    args.no_pause = getattr(args, "no_pause", False) or args.ci or getattr(args, "workers", 1) == 2
    if args.no_vite:
        problem = stamped_build_problem()
        if problem:
            build = "build" if args.ci else "build:cached"  # CI evidence never comes from the compile cache.
            parser.error(f"--no-vite{'/--ci' if args.ci else ''} serves the stamped build, "
                         f"but {problem}: (cd frontend && SHUFFLE_SKIP_MOBILE_UI=1 npm run {build}) "
                         "&& python -m app.preview stamp")


def stamped_build_problem(root: Path = ROOT) -> str | None:
    """Why the app would refuse this checkout's frontend build, or None.

    The app compares the stamp with the sources and the build at start and
    exits when they differ; checking first turns that into one clear error.
    """
    from app.preview import MANIFEST, _build_digest, _build_dir, _source_identity

    directory = _build_dir(root)
    try:
        stamp = json.loads((directory / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "frontend/build has no stamp"
    try:
        expected = {**_source_identity(root), "build_sha256": _build_digest(directory)}
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return f"the build cannot be checked ({exc})"
    if stamp != expected:
        return "the frontend sources or build changed since the stamp"
    return None


def up(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    if sys.platform != "linux":
        parser.error("The dev loop's owned PostgreSQL lease needs Linux")
    lease_fd = args.guardian_lease_fd
    if lease_fd is not None:
        if lease_fd < 3 or args.workers != 1:
            parser.error("The guardian lease requires a separate inherited fd and one worker")
        try:
            # Keep it in this launcher, but never in app/database subprocesses.
            os.set_inheritable(lease_fd, False)
        except OSError:
            parser.error("The guardian lease fd is not open")
    _validate(parser, args)
    try:
        ensure_private_dir(args.status.parent)
        existing = load_status(args.status)
    except StatusError as exc:
        parser.error(str(exc))
    if existing and status_alive(existing):
        parser.error(f"A dev instance for this checkout is already running (pid "
                     f"{existing['pid']}): python -m scripts.devloop down")
    if args.workers == 2:
        from scripts.devloop.workers import up_workers

        return up_workers(args)
    from app.core.temp_scratch import scratch_directory
    from app.preview_run import free_port, supervise
    from docker import container_runtime as runtime
    from docker.container_runtime import stop_group
    from scripts.devloop.fake_ai import DEV_MODELS, FakeAI
    from scripts.devloop.fake_voice import FakeVoice
    from scripts.devloop.guardian import spawn_guardian

    if not args.no_vite:
        _ensure_frontend()
    # stopped is set from a signal handler: lock-free, not threading.Event (#1317).
    stopped, restart = runtime.StopFlag(), threading.Event()
    gate = RestartGate(restart)
    holder: dict[str, Instance] = {}

    def stop(signum: int, frame: Any) -> None:
        log.info("stopping (signal %s)", signum)
        stopped.set()
        runtime.STOP.set()
        if "instance" in holder:
            # Off the signal frame: retire() takes the status lock, which this
            # (main) thread may hold right now.
            threading.Thread(target=holder["instance"].retire, name="devloop-retire",
                             daemon=True).start()

    old = {sig: signal.signal(sig, stop) for sig in STOP_SIGNALS}
    fake = fake_voice = fake_fal = vite = watcher = instance = reporter = None
    try:
        with scratch_directory("ai-shuffle-preview-") as raw:
            directory = Path(raw)
            # Before publishing status or starting any services, give the
            # detached guardian its own copy of the harness's lease fd.
            guardian = spawn_guardian(args.status, directory, lease_fd=lease_fd)
            fake = FakeAI(log_path=directory / "fake-ai-requests.jsonl",
                          latency_ms=args.latency_ms, tps=args.tps, models=DEV_MODELS)
            # The app always reaches it over loopback; --fake-voice-host only
            # opens its log and scenario controls to another machine.
            fake_voice = FakeVoice(log_path=directory / "fake-voice.jsonl",
                                   host=str(args.fake_voice_host))
            port = args.port or free_port()
            protected = free_port(exclude=(port,))
            vite_port = None if args.no_vite else (
                args.vite_port or free_port(exclude=(port, protected)))
            extra = {"SHUFFLE_DEV_FAKE_AI_URL": fake.url,
                     "SHUFFLE_DEV_FAKE_VOICE_URL": fake_voice.url,
                     # GPT-Live-1.2 WebRTC (video); absent without aiortc.
                     **({"SHUFFLE_DEV_FAKE_VOICE_RTC_URL": fake_voice.rtc_url} if fake_voice.rtc_url else {}),
                     "SHUFFLE_DEV_VOICE_ENGINE": args.voice_engine,
                     "SHUFFLE_DEV_ACCESS_FILE": str(directory / "access.json"),
                     "SHUFFLE_DEV_SEED_FILE": str(directory / "seed.json")}
            if args.seed != "none":
                extra["SHUFFLE_DEV_SEED"] = args.seed
            if vite_port:
                extra["SHUFFLE_DEV_UI"] = "vite"
            env = application_environment(args, directory, port, protected, extra=extra)
            claude_cli = None
            if args.claude_cli == "fake":
                from scripts.devloop import fake_claude

                # Only the instance's PATH: the shim lives in its scratch dir.
                bin_dir = fake_claude.install(directory)
                env["PATH"] = fake_claude.instance_path(env["PATH"], bin_dir)
                fake_claude.cover_home(Path(env["HOME"]), bin_dir)
                claude_cli = {"mode": "fake", "path": str(bin_dir / "claude"),
                              "log": str(fake_claude.log_path(directory))}
                log.info("fake Claude Code CLI on the app's PATH only: %s (log %s)",
                         claude_cli["path"], claude_cli["log"])
            if args.fake_antigravity:
                from scripts.devloop import fake_agy

                env["AI_SHUFFLE_ANTIGRAVITY_BIN"] = str(fake_agy.install(directory))
                log.info("fake Antigravity agent (agy): %s (log %s)",
                         env["AI_SHUFFLE_ANTIGRAVITY_BIN"], fake_agy.log_path(directory))
            if args.fake_fal:
                from scripts.devloop import fake_fal as fal_fixture

                fake_fal = fal_fixture.FakeFal(log_path=directory / "fake-fal.jsonl")
                env["PATH"] = fal_fixture.install(directory, fake_fal.url, env["PATH"])
                log.info("fake fal.ai: %s (log %s)", fake_fal.url, fake_fal.state.log)
            database = runtime.Database(
                SimpleNamespace(effective_data_dir=Path(env["DATA_DIR"])),
                port=free_port(exclude=(port, protected, int(env["PORT"]), vite_port or 0)), disposable=True,
                durable=args.durable_db,
            )
            instance = Instance(args, directory, env, fake, vite_port, gate)
            instance.data["pause"] = {"enabled": not args.no_pause, "idle_seconds": 300}
            instance.data["durable_db"] = args.durable_db
            instance.database, instance.stopped = database, stopped
            instance.data["guardian"] = guardian
            instance.data["claude_cli"] = claude_cli or {"mode": "none"}
            instance.data["fake_antigravity"] = args.fake_antigravity
            instance.data["fake_fal"] = {"url": fake_fal.url, "log": str(fake_fal.state.log)} if fake_fal else None
            control_host = (instance.browser if not ipaddress.ip_address(str(args.fake_voice_host)).is_loopback
                            else "127.0.0.1")
            instance.data["fake_voice"] = {
                "url": fake_voice.url, "engine": args.voice_engine, "rtc_url": fake_voice.rtc_url,
                "control": f"http://{control_host}:{fake_voice.port}/fake/",
                "log": str(fake_voice.log_path),
                "scenarios_dir": str(fake_voice.scenarios.directory),
                "scenarios": sorted(fake_voice.scenarios.load())}
            holder["instance"] = instance
            log.info("status file: %s", args.status)
            instance.write()
            if stopped.is_set():  # a signal before the instance existed
                instance.retire()
            def start_vite():
                nonlocal vite
                if not vite_port:
                    return
                from app.core.temp_scratch import process_identity

                api = f"http://{_url_host(instance.connect)}:{port}"
                vite = subprocess.Popen(_vite_command(str(args.host), vite_port), cwd=FRONTEND,
                                        env=vite_environment(env, api), start_new_session=True)
                instance.write(vite={"pid": vite.pid,
                                     "pid_identity": process_identity(vite.pid),
                                     "port": vite_port,
                                     "proxies_to": api})
                log.info("vite dev (pid %s) on port %s, proxying /api to %s", vite.pid,
                         vite_port, api)

            def stop_vite(*, clean=False, timeout=20):
                nonlocal vite
                if vite is not None:
                    if clean:
                        # A pause is not a teardown: never SIGKILL a live child.
                        os.killpg(vite.pid, signal.SIGTERM)
                        vite.wait(timeout=timeout)
                    else:
                        stop_group(vite, 10)
                    vite = None
                    instance.write(vite=None)

            lease = None
            if not args.no_pause:
                from scripts.devloop.idle import IdleLease, SourceActivity

                lease = IdleLease(instance, stopped)
                SourceActivity(lease, poll=args.poll).start()
            else:
                start_vite()
            if not args.ci:  # a CI run tests one fixed revision: no restarts
                watcher = Watcher(gate, poll=args.poll)
                watcher.start()
            reporter = threading.Thread(target=instance.report, name="devloop-report",
                                        daemon=True)
            reporter.start()
            if lease is not None:
                from scripts.devloop.idle import supervise as idle_supervise

                code = idle_supervise(instance, env, database, lease, restart,
                                      start_vite=start_vite, stop_vite=stop_vite)
            else:
                code = supervise([sys.executable, "-m", "app.main"], env, database,
                                 ttl=args.ttl_seconds, owner_pid=os.getppid(), stopped=stopped,
                                 restart=None if args.ci else restart,
                                 on_start=instance.on_app_start, on_exit=instance.on_app_exit,
                                 stop_timeout=APP_STOP_SECONDS)
            log.info("lease ended (app exit code %s); tearing down", code)
            if args.ci and not instance.announced and not stopped.is_set():
                instance.failed = f"the app exited (code {code}) before it was ready"
                print(FAILED_LINE + " " + json.dumps({"status": str(args.status),
                                                      "error": instance.failed}), flush=True)
            if args.ci:
                return 1 if instance.failed else 0
            return code
    finally:
        if instance is not None:
            instance.done.set()
            instance.retire()
        if watcher is not None:
            watcher.stop()
        if vite is not None:
            stop_group(vite, 10)
        if fake is not None:
            fake.close()
        if fake_voice is not None:
            fake_voice.close()
        if fake_fal is not None:
            fake_fal.close()
        if instance is not None:
            remove_own_status(args.status, os.getpid())
        for sig, handler in old.items():
            signal.signal(sig, handler)
        log.info("stopped; app, PostgreSQL, Vite, the fake AI and the fake voice are down")


def down(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    status = load_status(args.status)
    if status is None:
        print(f"No dev instance recorded at {args.status}")
        return 0
    if not status_alive(status):
        print(f"The recorded launcher (pid {status.get('pid')}) is gone; removing its stale "
              "status file")
        args.status.unlink(missing_ok=True)
        return 0
    try:
        os.kill(status["pid"], signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if not status_alive(status):
            print(f"Stopped the dev instance (pid {status['pid']})")
            return 0
        time.sleep(0.25)
    print(f"The dev instance (pid {status['pid']}) did not stop within 60s", file=sys.stderr)
    return 1


def remove_own_status(path: Path, pid: int, identity: str | None = None) -> bool:
    """Delete the status file only if it still names launcher ``pid`` (and identity).

    A newer ``up`` for the same checkout may already have replaced it; that
    one's file must survive an older launcher's (or guardian's) cleanup.
    """
    try:
        status = load_status(path)
    except StatusError:
        return False
    if status is None or status.get("pid") != pid:
        return False
    if identity is not None and status.get("pid_identity") != identity:
        return False
    path.unlink(missing_ok=True)
    return True


def wake_instance(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    """Explicitly resume the same lease; status --wait alone never wakes it."""
    status = load_status(args.status)
    if status is None or not status_alive(status):
        parser.error("No live dev instance to wake; run `python -m scripts.devloop up`")
    if (status.get("pause") or {}).get("enabled"):
        write_private_json(Path(status["scratch_dir"]) / "wake.request", {"pid": status["pid"]})
    args.wait = 180
    return show(parser, args)


def show(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    """Print the running instance's status. 0 when it is running (``--wait``: ready).

    A file whose launcher is gone (a reused pid included) is stale: it is
    reported and removed, never shown as a running instance.
    """
    deadline = time.monotonic() + (args.wait or 0)
    while True:
        status = load_status(args.status)
        if status is not None and not status_alive(status):
            remove_own_status(args.status, status.get("pid"), status.get("pid_identity"))
            print(f"Stale dev instance status at {args.status}: launcher pid "
                  f"{status.get('pid')} is gone; removed it")
            return 1
        ready = status is not None and status.get("state") == "ready"
        if status is not None and (ready or not args.wait):
            print(json.dumps(status, indent=2))
            return 0
        if status is not None and status.get("state") in ("app-exited", "stopping", "pause-failed"):
            print(json.dumps(status, indent=2))
            print(f"The dev instance is {status['state']}, not ready", file=sys.stderr)
            return 1
        if time.monotonic() >= deadline:
            if status is None:
                print(f"No running dev instance recorded at {args.status}")
            else:
                print(json.dumps(status, indent=2))
                print(f"The dev instance did not get ready within {args.wait}s",
                      file=sys.stderr)
            return 1
        time.sleep(0.5)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.devloop", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("up", help="Start a dev instance (run under Monitor)")
    start.add_argument("--host", type=ipaddress.ip_address,
                       default=ipaddress.ip_address("127.0.0.1"),
                       help="Bind address for the UI listeners; 0.0.0.0 for a remote browser")
    start.add_argument("--browser-host", type=ipaddress.ip_address,
                       help="Address the browser reaches this machine by (required with 0.0.0.0)")
    start.add_argument("--workers", type=int, choices=(1, 2), default=1,
                       help="One worker (default), or two real paired workers on this machine")
    start.add_argument("--ttl-seconds", type=int, default=3600)
    start.add_argument("--port", type=int, help="Preview listener port (default: free)")
    start.add_argument("--vite-port", type=int, help="Vite dev port (default: free)")
    start.add_argument("--no-vite", action="store_true",
                       help="Serve the stamped frontend build instead of Vite dev")
    start.add_argument("--no-pause", action="store_true",
                       help="Keep app, Vite and PostgreSQL running while idle (CI and --workers 2 always do)")
    start.add_argument("--durable-db", action="store_true",
                       help="Keep PostgreSQL's disk flushes on, for performance work that times "
                            "writes. Off by default: the data is thrown away, and starting is "
                            "several times faster")
    start.add_argument("--transcript-producer", action="store_true",
                       help="Opt into dark transcript production in this disposable instance only")
    start.add_argument("--browser-cdp-port", type=int,
                       help="Turn the Browser panel on against a throwaway Chromium you started "
                            "on this loopback DevTools port. Never name a browser a real chat uses")
    start.add_argument("--seed", default="default", help="Seed name: default, long (performance), or none")
    start.add_argument("--latency-ms", type=float, default=0.0,
                       help="Fake AI delay before each reply")
    start.add_argument("--tps", type=float, default=0.0,
                       help="Fake AI streamed tokens per second (0 = fast)")
    start.add_argument("--voice-engine", choices=VOICE_ENGINES, default="gpt-live",
                       help="Voice engine the seed sets for calls; both reach the fake voice provider")
    start.add_argument("--fake-voice-host", type=ipaddress.ip_address,
                       default=ipaddress.ip_address("127.0.0.1"),
                       help="Bind the fake voice provider's log and scenario controls here "
                            "(127.0.0.1, or 0.0.0.0 for a phone or emulator test on another machine)")
    start.add_argument("--claude-cli", choices=("fake", "none"), default="fake",
                       help="fake (default): a scripted claude CLI on the app's PATH, so Claude "
                            "Code chats run (scripts/devloop/fake_claude); none: leave PATH alone")
    start.add_argument("--fake-antigravity", action="store_true",
                       help="Run fluid's scripted ACP agent as Google's agy, so the Antigravity "
                            "provider, its sign-in and its chats work (scripts/devloop/fake_agy.py)")
    start.add_argument("--fake-fal", action="store_true",
                       help="Run fal.ai generation against a fake catalog, price list, job queue and "
                            "file host, with the real Node worker (scripts/devloop/fake_fal.py)")
    start.add_argument("--poll", action="store_true",
                       help="Poll for source changes (for filesystems without inotify)")
    start.add_argument("--ci", action="store_true", default=os.environ.get("DEVLOOP_CI") == "1",
                       help="Non-interactive run (also DEVLOOP_CI=1): loopback only, the "
                            "stamped build instead of Vite, no restarts, one "
                            f"{READY_LINE}/{FAILED_LINE} JSON line, exit 1 if unusable")
    # Internal launcher/harness ownership channel, not a devloop user option.
    start.add_argument("--guardian-lease-fd", type=int, help=argparse.SUPPRESS)
    status_command = commands.add_parser("status", help="Print the running instance's status")
    status_command.add_argument("--wait", type=float, default=0, metavar="SECONDS",
                                help="Wait up to SECONDS for the instance to be ready; "
                                     "exit 0 only once it is")
    for command in (start, commands.add_parser("down", help="Stop the running instance"),
                    commands.add_parser("wake", help="Wake a paused instance and wait until ready"),
                    status_command):
        command.add_argument("--status", type=Path, default=default_status_path(),
                             help="Status JSON path in a private (0700) directory (default: "
                                  "per checkout, under $XDG_RUNTIME_DIR or the temp dir)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="[devloop] %(message)s", stream=sys.stdout,
                        force=True)
    logging.getLogger("watchfiles").setLevel(logging.WARNING)  # we log each restart ourselves
    handler = {"up": up, "down": down, "status": show, "wake": wake_instance}[args.command]
    try:
        return handler(parser, args)
    except StatusError as exc:
        print(exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    raise SystemExit(main())

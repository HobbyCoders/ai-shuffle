"""Shared account update policy and local container updater control.

Only the supervisor selects code. The API can enqueue a fixed action, never a
path, URL or command. No Docker socket or elevated container permissions.
"""
from datetime import datetime
import json
import os
from pathlib import Path
import re
import tempfile
import time
import threading
from typing import Literal
from pydantic import BaseModel, Field, ValidationError

from app.core.private_storage import service_files
from app.db import database


class ResidentUpdater(BaseModel):
    revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{40}$")
    capabilities: list[Literal["stage-diagnostics-v1", "dependency-cache-v1", "prebuilt-ui-v1",
                               "node-output-cache-v1", "refresh-updater-v1"]] = Field(default_factory=list, max_length=16)
    refresh: Literal["available", "current", "container_restart_required", "image_update_required",
                     "disabled", "unknown"] = "unknown"


class UpdateStage(BaseModel):
    stage: Literal["command", "source_download", "source_extract", "source_verify", "runtimes", "assembly",
                   "python_dependencies", "python_cache", "fluid", "bytecode", "prebuilt_ui", "prepare_files",
                   "frontend_cache", "frontend_dependencies", "frontend_build", "tools_cache",
                   "tools_dependencies", "tools_build", "browser_mcp_cache", "browser_mcp_dependencies",
                   "browser_mcp_build", "desktop_cache", "desktop_dependencies", "desktop_build"]
    elapsed_ms: float = Field(ge=0, le=2**53, allow_inf_nan=False)
    outcome: Literal["completed", "failed", "hit", "miss", "fallback", "disabled"]


class UpdateDiagnostics(BaseModel):
    revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{40}$")
    stages: list[UpdateStage] = Field(default_factory=list, max_length=96)
    total_elapsed_ms: float = Field(ge=0, le=2**53, allow_inf_nan=False)


def safe_update_metadata(result):
    # Both the filesystem producer and old/new desktop bridges use this contract.
    # Absence is UNKNOWN, never evidence that a particular updater is outdated.
    for key, model, fallback in (("updater", ResidentUpdater, ResidentUpdater().model_dump()),
                                  ("diagnostics", UpdateDiagnostics, None)):
        try:
            result[key] = model.model_validate(result.get(key)).model_dump()
        except (ValidationError, ValueError, TypeError):
            result[key] = fallback
    return result


UPDATER_REFRESH_UNAVAILABLE = (
    "In-app updater refresh is unavailable. Reloading the updater requires a separately approved container restart."
)

KEY = "allow_updates"
ALL_KEY = "update_all_workers"
_bridge_lock = threading.Lock()
_desktop_state = {}
_desktop_seen = 0.0
_desktop_request = None
# A download handed to a desktop shell that has not found the update yet: the
# shell is sent a check and gets the download once it reports "available".
_desktop_followup = None
_desktop_channel_request = None
# A return to stable carries the signed stable manifest it was checked against,
# so the shell verifies the same release itself (desktop/src/main/channel-return.ts).
_desktop_stable_manifest = None
# Why the shell refused the last return to stable; cleared by the next request.
_desktop_channel_error = None
# Numbers each return to stable; the shell names it when refusing, so a late
# refusal of an earlier request never ends a newer one.
_desktop_channel_attempt = 0
# The desktop shell reports every 30 s (BRIDGE_INTERVAL_MS in
# desktop/src/main/updater.ts) and at once on a phase change. One missed
# report means about 60 s of silence, so presence spans two intervals plus
# slack; a queued request outlives presence, so an accepted request is never
# dropped while the updater still counts as present.
DESKTOP_PRESENCE_SECONDS = 75
DESKTOP_REQUEST_SECONDS = 90
# The container supervisor, unlike the desktop shell, polls request.json about
# once a second (watch() in docker/container_runtime.py starts a service pass
# each second while the app is ready and no pass is running), so 10 s covers
# idle polling several times over. It is deliberately not widened to the
# desktop's 90 s: a request that lands while a check or download is running,
# or while the readiness probe is failing, should expire rather than replay
# minutes later (docker/application_updates.py service() never replays old
# requests); the UI then shows the finished pass and the owner can retry.
CONTAINER_REQUEST_SECONDS = 10
# How long a desktop check may run before the download chained to it is dropped.
DESKTOP_FOLLOWUP_SECONDS = 120
# An idle or ready updater is not doing anything. Older container supervisors
# leave "Application update is running." on the idle status after an install,
# which reads as work in progress, so a message like that is dropped.
IN_PROGRESS = re.compile(r"\b(?:update is running|checking|downloading|building|preparing|installing)\b", re.I)


def _desktop_present():
    return bool(_desktop_seen) and time.monotonic() - _desktop_seen < DESKTOP_PRESENCE_SECONDS


def all_workers():
    return database.get_system_setting(ALL_KEY) == "true"


def _epoch(value):
    """An ISO timestamp from the desktop shell as epoch seconds, or None."""
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp() if value else None
    except ValueError:
        return None


_desktop_wake_generation = 0
_desktop_wake_waiter = None


def _signal_desktop_request():
    """Called under _bridge_lock, after the existing queue was written."""
    global _desktop_wake_generation
    _desktop_wake_generation += 1
    if _desktop_wake_waiter is not None:
        loop, future = _desktop_wake_waiter
        def wake():
            if not future.done():
                future.set_result(None)
        if not loop.is_closed():
            loop.call_soon_threadsafe(wake)


async def desktop_update_wake(generation, *, timeout=60):
    """One bounded, cancellable hint subscriber. Never consumes a command."""
    import asyncio

    global _desktop_wake_waiter
    loop = asyncio.get_running_loop()
    future = loop.create_future()
    with _bridge_lock:
        if generation != _desktop_wake_generation:
            return {"generation": _desktop_wake_generation}
        if _desktop_wake_waiter is not None:
            raise ValueError("A desktop update wake is already waiting")
        _desktop_wake_waiter = (loop, future)
    try:
        await asyncio.wait_for(future, timeout=timeout)
    except TimeoutError:
        pass
    finally:
        with _bridge_lock:
            if _desktop_wake_waiter is not None and _desktop_wake_waiter[1] is future:
                _desktop_wake_waiter = None
    with _bridge_lock:
        return {"generation": _desktop_wake_generation}


def desktop_exchange(state):
    """Only called by the token-authenticated local launcher, never a browser."""
    global _desktop_state, _desktop_seen, _desktop_request, _desktop_followup, _desktop_channel_request
    global _desktop_stable_manifest, _desktop_channel_error
    state = dict(state)
    # Reported once, after the shell refused a return to stable it was sent.
    refused = state.pop("channel_error", None)
    refused_attempt = state.pop("channel_attempt", None)
    # When the shell last asked its feed. A worker that is idle but checked
    # before another worker found an update has simply not seen it yet.
    state["checked_at"] = _epoch(state.pop("checkedAt", None))
    with _bridge_lock:
        _desktop_state = state
        _desktop_seen = time.monotonic()
        # Retain a channel write until the launcher reports the persisted value.
        # A lost HTTP reply must not lose the owner's accepted setting.
        if _desktop_channel_request:
            config = state.get("channel_config") or {}
            if config.get("channel") == _desktop_channel_request:
                _desktop_channel_request = _desktop_stable_manifest = None
            elif refused and _desktop_stable_manifest and refused_attempt == _desktop_channel_attempt:
                _desktop_channel_request = _desktop_stable_manifest = None
                _desktop_channel_error = str(refused)
            elif config.get("editable") and state.get("phase") in ("idle", "error", "available"):
                request = {"action": "set_channel", "channel": _desktop_channel_request,
                           "expires_at": time.time() + DESKTOP_REQUEST_SECONDS}
                if _desktop_stable_manifest:
                    request.update(stable_manifest=_desktop_stable_manifest, attempt=_desktop_channel_attempt)
                return request
        # A phase-change report can race an already accepted action. The shell
        # refuses actions while checking or downloading, so leave the request
        # queued until it can accept it, without extending its original expiry.
        if (_desktop_request and _desktop_request["expires_at"] >= time.time()
                and state.get("phase") in ("checking", "downloading")):
            return {}
        request, _desktop_request = _desktop_request, None
        if request is None and _desktop_followup:
            # The check this download waits on was handed over. Keep the
            # download while the check runs, send it once an update is found,
            # and drop it when the check finds nothing, fails or runs too long.
            phase = state.get("phase")
            if _desktop_followup["expires_at"] < time.time() or phase not in ("checking", "available"):
                _desktop_followup = None
            elif phase == "available":
                _desktop_followup = None
                request = {"action": "download", "expires_at": time.time() + DESKTOP_REQUEST_SECONDS}
    # Most reports carry nothing back: answer those without the settings read.
    if not request or request["expires_at"] < time.time() or not allowed():
        if request:
            with _bridge_lock:
                _desktop_followup = None  # its check was never sent
        return {}
    return request


_write_lock = threading.Lock()
# Windows refuses a rename onto a file another process has open (the desktop
# shell reads allow-updates.json while the settings page polls), with
# PermissionError (WinError 5). The reader holds it for milliseconds.
_REPLACE_ATTEMPTS = 8
_WINDOWS = os.name == "nt"
_REPLACE_BACKOFF_SECONDS = 0.025


def _replace(temporary, path):
    # Writers in this process take turns, so two requests never race the
    # same rename; another process's brief open is waited out.
    with _write_lock:
        for attempt in range(_REPLACE_ATTEMPTS):
            try:
                os.replace(temporary, path)
                return
            except PermissionError:
                if not _WINDOWS or attempt == _REPLACE_ATTEMPTS - 1:
                    raise
                time.sleep(_REPLACE_BACKOFF_SECONDS * (attempt + 1))


def atomic_json(path, value):
    path = Path(path)
    # The container's update directory belongs to the service account under
    # Docker agent isolation; elsewhere this is a no-op.
    with service_files():
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temporary = tempfile.mkstemp(prefix=".update-", dir=path.parent)
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(value, stream)
                # Durable before the rename: after a power loss the supervisor's
                # state.json is the old or the new record, never an empty file
                # that keeps the container from starting.
                stream.flush()
                os.fsync(stream.fileno())
            _replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        if hasattr(os, "O_DIRECTORY"):  # POSIX: make the rename itself durable
            try:
                directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            except OSError:
                pass


def allowed():
    # No row means enabled; a corrupt value is not permission to execute code.
    value = database.get_system_setting(KEY)
    return value is None or value == "true"


def _mirrored(path):
    """The value the desktop shell reads now, or None when it needs writing.
    Every settings poll calls mirror_policy, so an unchanged policy is not
    rewritten."""
    try:
        value = json.loads(Path(path).read_text()).get("allow_updates")
    except (OSError, ValueError, AttributeError):
        return None
    return value if isinstance(value, bool) else None


def mirror_policy():
    global _desktop_request, _desktop_followup
    enabled = allowed()
    if not enabled:
        with _bridge_lock:
            _desktop_request = _desktop_followup = None
    path = os.environ.get("SHUFFLE_UPDATE_POLICY_FILE")
    if path and _mirrored(path) != enabled:
        atomic_json(path, {"allow_updates": enabled})
    if not enabled and control_root():
        with service_files():
            (control_root() / "request.json").unlink(missing_ok=True)
    return enabled


def control_root():
    value = os.environ.get("SHUFFLE_CONTAINER_UPDATES")
    return Path(value) if value else None


def channel_status():
    from app.core.update_channel import CHANNELS, normalize, selection

    root = control_root()
    if root:
        with service_files():
            channel, source = selection(root)
        running = normalize(os.environ.get("SHUFFLE_UPDATE_CHANNEL", channel))
        return {"channel": channel, "available": list(CHANNELS), "source": source,
                "editable": source != "env" and "SHUFFLE_UPDATE_CHANNEL" in os.environ,
                "restart_required": channel != running}
    with _bridge_lock:
        config = _desktop_state.get("channel_config") if _desktop_present() else None
        if config:
            return {**config, "available": list(CHANNELS), "restart_required": False,
                    "error": _desktop_channel_error}
    return {"channel": "stable", "available": list(CHANNELS), "source": "default",
            "editable": False, "restart_required": False}


_channel_lock = threading.Lock()


def set_channel(value):
    with _channel_lock:
        return _set_channel(value)


def _set_channel(value):
    from app.core.update_channel import normalize

    global _desktop_channel_request, _desktop_stable_manifest, _desktop_channel_error, _desktop_channel_attempt
    channel = normalize(value)
    current = channel_status()
    if not current["editable"]:
        raise ValueError("Update channel is controlled by UPDATE_CHANNEL or this launcher does not support editing it")
    root = control_root()
    if root:
        if current["channel"] == "nightly" and channel == "stable":
            _container_return(root)
        atomic_json(root / "update-channel.json", {"channel": channel})
        return channel_status()
    with _bridge_lock:
        # The launcher may have written nightly while its acknowledgement
        # is still in flight. Never queue a reversal based on stale status.
        if channel == "stable" and _desktop_channel_request == "nightly":
            raise ValueError("The switch to nightly has not been confirmed yet, so this worker cannot go back to stable "
                             "until it has. Try again in a minute.")
        returning = channel == "stable" and (current["channel"] == "nightly"
                                             or (_desktop_state.get("channel_config") or {}).get("channel") == "nightly")
        installed = _desktop_state.get("installed_release")
        _desktop_channel_error = None
    signed = _desktop_return(installed) if returning else None
    with _bridge_lock:
        if _desktop_state.get("phase") not in ("idle", "error", "available"):
            raise ValueError("Finish the current update before changing channel")
        _desktop_channel_request = channel
        _desktop_stable_manifest = signed
        if signed:
            _desktop_channel_attempt += 1
        _signal_desktop_request()
    # Desktop reports the old value until its next authenticated heartbeat
    # acknowledges the write. The picker must poll GET, not assume it persisted.
    return channel_status()


def _container_return(root):
    """Refuses going back to stable when this container runs code ahead of it."""
    from app.core import stable_return
    from app.core.config import settings

    with service_files():
        installed = stable_return.container_installed(root, settings.version)
    _, stable = stable_return.fetch_stable()
    reason = stable_return.refusal(installed, stable)
    if reason:
        raise stable_return.Refused(reason)


def _desktop_return(installed):
    """The signed stable manifest a desktop may return to, or Refused.

    Shells that do not report what they run cannot check the release they are
    handed; they still refuse to leave nightly, so the switch is refused here."""
    from app.core import stable_return

    if not isinstance(installed, dict):
        raise stable_return.Refused("This desktop app cannot check whether it may switch back to stable yet. "
                                    "Install the next update (on macOS, the latest installer), then try again.")
    signed, stable = stable_return.fetch_stable()
    reason = stable_return.refusal({"revision": installed.get("revision"),
                                    "sequence": installed.get("container_sequence"),
                                    "version": installed.get("version")}, stable)
    if reason:
        raise stable_return.Refused(reason)
    return signed


def reported_channel(state):
    """The channel a worker follows. The desktop shell names it only inside ``channel_config``."""
    config = state.get("channel_config")
    return state.get("channel") or (config.get("channel") if isinstance(config, dict) else None)


def status():
    root = control_root()
    result = {"allow_updates": mirror_policy(), "update_all_workers": all_workers(), "supported": root is not None,
              "phase": "idle", "version": None, "error": None, "request_pending": False, "install_pending": False, "checked_at": None,
              "running_version": os.environ.get("GIT_SHA") if root else None}
    if root:
        try:
            path = root / "status.json"
            with service_files():
                saved = json.loads(path.read_text())
            # notice: a coming update needs a newer Docker image (#1821).
            result.update({key: saved.get(key) for key in ("phase", "version", "error", "message",
                                                           "release", "notes", "channel", "notice", "staged_version",
                                                           "updater", "diagnostics")})
            # When the supervisor last asked the feed. Older supervisors do not
            # say, but they write an available status when a check ends and an
            # idle one mostly then too (also at startup and after an install),
            # so the file time stands in. Other phases are rewritten as work
            # goes on and give no time.
            if "checked_at" in saved:
                result["checked_at"] = saved["checked_at"] if isinstance(saved["checked_at"], (int, float)) else None
            elif result["phase"] in ("idle", "available"):
                with service_files():
                    result["checked_at"] = path.stat().st_mtime
        except FileNotFoundError:
            result["message"] = "Starting application updater…"
        except (ValueError, TypeError, AttributeError, OSError):
            result.update(phase="error", error="Cannot read application updater status. Check the container logs.")
        # The supervisor deletes request.json when it takes the request.
        with service_files():
            result["request_pending"] = (root / "request.json").exists()
        try:
            with service_files():
                request = json.loads((root / "request.json").read_text())
            result["install_pending"] = request.get("action") == "install" and request.get("expires_at", 0) >= time.time()
        except (ValueError, TypeError, AttributeError, OSError):
            pass  # Taken, expired, or unreadable is not proof of a queued restart.
    else:
        with _bridge_lock:
            if _desktop_present():
                result.update(_desktop_state)
                result["supported"] = _desktop_state.get("phase") != "unsupported"
                result["kind"] = "desktop"
                result["channel"] = reported_channel(_desktop_state)
                result["request_pending"] = any(queued and queued["expires_at"] >= time.time()
                                                for queued in (_desktop_request, _desktop_followup))
                result["install_pending"] = bool(_desktop_request and _desktop_request["action"] == "install"
                                                 and _desktop_request["expires_at"] >= time.time())
                # The same gate as the worker list: never alongside the "installer" remedy.
                from app.core.update_workers import installer_recommended  # update_workers imports this module
                result["installer_recommended"] = installer_recommended(result)
    if result.get("phase") in ("idle", "ready") and IN_PROGRESS.search(str(result.get("message") or "")):
        result["message"] = None
    return safe_update_metadata(result)


def enqueue(action):
    global _desktop_request, _desktop_followup
    if action not in ("check", "download", "install", "refresh-updater"):
        raise ValueError("Unknown update action")
    if not allowed():
        raise ValueError("Application updates are disabled in Account settings")
    if action == "refresh-updater":
        # Old residents may still advertise the deferred shortcut. Never queue it.
        raise ValueError(UPDATER_REFRESH_UNAVAILABLE)
    root = control_root()
    if root:
        atomic_json(root / "request.json", {"action": action, "expires_at": time.time() + CONTAINER_REQUEST_SECONDS})
        return
    request = {"action": action, "expires_at": time.time() + DESKTOP_REQUEST_SECONDS}
    with _bridge_lock:
        if not _desktop_present() or _desktop_state.get("phase") == "unsupported":
            raise ValueError("This worker's application updater is unavailable")
        if _desktop_request and _desktop_request["expires_at"] >= time.time():
            raise ValueError("An update request is already queued")
        _desktop_followup = None
        if action == "download" and _desktop_state.get("phase") == "idle":
            # The shell only downloads an update it has already found.
            request["action"] = "check"
            _desktop_followup = {"action": "download", "expires_at": request["expires_at"] + DESKTOP_FOLLOWUP_SECONDS}
        _desktop_request = request
        _signal_desktop_request()

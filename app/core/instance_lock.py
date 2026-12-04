"""One app process per data directory (#2050).

``python -m app.main`` takes an exclusive lock on ``<data_dir>/instance.lock``
before it binds a listener, writes a log file, migrates the database,
registers its instance id or starts any background loop. A second process
pointed at the same data directory waits a bounded time for the lock (the
previous process may still be finishing its shutdown during a restart) and
then exits with :data:`EXIT_CODE`, naming the data directory and the holder.

The operating system owns the lock, not a pid file: ``flock`` on POSIX
(Linux, Docker bind mounts and volumes, macOS) and a byte-range lock on
Windows. Both are released when the holding process exits for any reason,
SIGKILL and crashes included, so a dead process never leaves a stale lock.
The descriptor is close-on-exec and not inheritable (Python's default), so
child processes (CLI harnesses, MCP servers, agent commands) that outlive the
app never keep the lock. The file is never deleted: unlinking a lock file lets
two processes lock different inodes.

The holder writes its pid, host and start time into the file, for the refusal
message only. Lock decisions never read it.

Anything other than a lock held by another process (a filesystem without lock
support, an unwritable data directory) logs a warning and lets the app start:
a worker that cannot start after an update is worse than the duplicate this
guards against.
"""
from __future__ import annotations

import errno
import json
import logging
import math
import os
import socket
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

LOCK_NAME = "instance.lock"
#: EX_TEMPFAIL: another process owns the data directory; try again later.
EXIT_CODE = 75
#: Covers a previous process that is still shutting down: the container
#: supervisor gives the app 30 s to stop before it kills the process group.
DEFAULT_WAIT_SECONDS = 40.0
WAIT_ENV = "SHUFFLE_INSTANCE_LOCK_WAIT_SECONDS"
POLL_SECONDS = 0.25
# Windows byte-range locks are mandatory: other processes cannot read a locked
# range. Lock one byte far past the holder record so the record stays readable.
_WINDOWS_LOCK_OFFSET = 1 << 30
_INFO_LIMIT = 4096

_held: dict[str, int] = {}


class DataDirLocked(Exception):
    """Another live process holds the data directory's instance lock."""

    def __init__(self, data_dir: Path, holder: str):
        self.data_dir = data_dir
        self.holder = holder
        super().__init__(f"{data_dir} is in use by {holder}")


def _try_lock(fd: int) -> bool:
    """True when this process now holds the lock; False when another does."""
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, _WINDOWS_LOCK_OFFSET, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    except OSError as exc:
        # Windows reports a held byte range as EACCES (or EDEADLOCK).
        if os.name == "nt" and exc.errno in (errno.EACCES, getattr(errno, "EDEADLOCK", errno.EDEADLK)):
            return False
        raise


def _holder(fd: int) -> str:
    """Who holds the lock, from the record it wrote; best effort."""
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        record = json.loads(os.read(fd, _INFO_LIMIT).decode("utf-8"))
        parts = [f"pid {int(record['pid'])}"]
        if record.get("host"):
            parts.append(f"on host {record['host']}")
        if record.get("started"):
            parts.append(f"started {record['started']}")
        return "another AI Shuffle process (" + ", ".join(parts) + ")"
    except (OSError, ValueError, KeyError, TypeError):
        return "another AI Shuffle process"


def _write_record(fd: int) -> None:
    record = json.dumps({
        "pid": os.getpid(),
        "host": socket.gethostname(),
        "started": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }).encode("utf-8")
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, record)
        os.ftruncate(fd, len(record))
    except OSError:
        logger.debug("Could not record the instance lock holder", exc_info=True)


def _open(path: Path) -> int:
    flags = os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        return os.open(path, flags | os.O_RDWR, 0o600)
    except PermissionError:
        # flock needs no write access; the holder record is then not written.
        return os.open(path, flags | os.O_RDONLY)


def wait_seconds(env=os.environ) -> float:
    try:
        seconds = float(env.get(WAIT_ENV, DEFAULT_WAIT_SECONDS))
    except (TypeError, ValueError):
        return DEFAULT_WAIT_SECONDS
    # The wait must stay bounded: "inf" or "nan" would never give up.
    return max(0.0, seconds) if math.isfinite(seconds) else DEFAULT_WAIT_SECONDS


def acquire(data_dir, wait: float | None = None) -> int | None:
    """Hold ``data_dir``'s instance lock until this process exits.

    Returns the lock descriptor, or None when the lock cannot be used at all
    (logged; the app starts anyway). Raises :class:`DataDirLocked` when another
    process still holds it after ``wait`` seconds.
    """
    data_dir = Path(data_dir)
    key = str(data_dir.resolve())
    if key in _held:
        return _held[key]
    wait = wait_seconds() if wait is None else wait
    path = data_dir / LOCK_NAME
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        fd = _open(path)
    except OSError as exc:
        logger.warning("Cannot open %s (%s); starting without the single-instance check", path, exc)
        return None
    try:
        deadline = time.monotonic() + wait
        announced = False
        while not _try_lock(fd):
            holder = _holder(fd)
            if time.monotonic() >= deadline:
                raise DataDirLocked(data_dir, holder)
            if not announced:
                logger.warning("Data directory %s is in use by %s; waiting up to %.0f s for it to exit",
                               data_dir, holder, wait)
                announced = True
            time.sleep(POLL_SECONDS)
    except DataDirLocked:
        os.close(fd)
        raise
    except OSError as exc:
        os.close(fd)
        logger.warning("Cannot lock %s (%s); starting without the single-instance check", path, exc)
        return None
    except BaseException:
        os.close(fd)
        raise
    _write_record(fd)
    _held[key] = fd
    return fd


def acquire_or_exit(data_dir, wait: float | None = None) -> int | None:
    """:func:`acquire`, exiting with :data:`EXIT_CODE` when the directory is taken."""
    try:
        return acquire(data_dir, wait)
    except DataDirLocked as exc:
        logger.error(
            "AI Shuffle is not starting: data directory %s is in use by %s. Only one app process may run "
            "on a data directory. Stop the other process (or point this one at another DATA_DIR) and start "
            "again.", exc.data_dir, exc.holder)
        for handler in logging.getLogger().handlers:
            try:
                handler.flush()
            except Exception:  # noqa: BLE001 - exiting anyway
                pass
        sys.exit(EXIT_CODE)

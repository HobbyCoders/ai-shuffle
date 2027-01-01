"""Stdlib-only ownership receipt shared by checks and the app's scratch reaper."""
import errno
import hashlib
import json
import os
import shutil
import signal
import stat
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

MARKER = ".ai-shuffle-scratch-owner"
PREFIXES = ("ai-shuffle-ci-", "ai-shuffle-pytest-", "ai-shuffle-probe-", "ai-shuffle-preview-", "ai-shuffle-browser-")
#: Added to the name of a folder that holds nothing but its receipt, so that the
#: empty folder left by a crash right after the receipt went is still known as ours.
EMPTIED = ".removed"
#: Mode of the receipt once deletion has begun. What remains is then rubbish,
#: whatever its half-deleted repositories or new directory times look like.
CONDEMNED = 0o400


def devloop_status_directory():
    """Private to this user: ``$XDG_RUNTIME_DIR`` when set, else a per-uid temp dir."""
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        return Path(runtime) / "ai-shuffle-devloop"
    return Path(tempfile.gettempdir()) / f"ai-shuffle-devloop-{os.getuid()}"


def devloop_status_path(root):
    """Where ``scripts.devloop`` keeps a checkout's status (never in the repo).

    Defined here, not in ``scripts``: the installed app ships without that
    package, and its scratch reaper reads this path to recognise a dev instance.
    """
    digest = hashlib.sha256(str(Path(root).resolve()).encode()).hexdigest()[:12]
    return devloop_status_directory() / f"{digest}.json"


def process_identity(pid, proc=Path("/proc")):
    """Linux start ticks distinguish a dead owner from a reused PID."""
    try:
        return (proc / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()[19]
    except (FileNotFoundError, ProcessLookupError):
        return None


@contextmanager
def cleanup_on_sigterm(*, handler=None):
    """Unwind cleanup on termination without replacing staged/custom handlers."""
    def stop(signum, frame):
        raise SystemExit(128 + signum)

    previous = signal.getsignal(signal.SIGTERM)
    installed = False
    if previous == signal.SIG_DFL:
        try:
            signal.signal(signal.SIGTERM, handler or stop)
            installed = True
        except ValueError:  # signals can only be installed by the main thread
            pass
    try:
        yield
    finally:
        if installed:
            signal.signal(signal.SIGTERM, previous)


def last_written(info):
    """When an entry was last written, as far as its times can be trusted.

    Code can set mtime into the future, and ctime is renewed without a write
    when a hard link is made or removed elsewhere. The earlier one is neither.
    """
    return min(info.st_mtime, info.st_ctime)


def open_directory(name, device, *, parent=None):
    """Open a real directory on ``device``, never a link, giving its owner access.

    Tests leave directories without the owner's rwx bits; nothing in them can be
    listed or deleted until those are back.
    """
    handle = os.open(name, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        info = os.fstat(handle)
        if info.st_dev != device:
            raise OSError(errno.EXDEV, "Mount inside scratch")
        if info.st_uid == os.getuid() and info.st_mode & 0o700 != 0o700:
            os.chmod(f"/proc/self/fd/{handle}", stat.S_IMODE(info.st_mode) | 0o700)
        return os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=handle)
    finally:
        os.close(handle)


def _empty(directory, device, cutoff, deadline, *, keep=None):
    """Delete what an open directory holds; False if the deadline came first.

    An entry that cannot be deleted does not save the rest: the first such error
    is raised at the end.
    """
    failure = None
    with os.scandir(directory) as entries:
        entries = list(entries)
    for entry in entries:
        if entry.name == keep:
            continue
        if time.monotonic() >= deadline:
            return False
        try:
            if entry.is_dir(follow_symlinks=False):
                child = open_directory(entry.name, device, parent=directory)
                try:
                    if not _empty(child, device, cutoff, deadline):
                        return False
                finally:
                    os.close(child)
                os.rmdir(entry.name, dir_fd=directory)
            else:
                if cutoff is not None and last_written(entry.stat(follow_symlinks=False)) > cutoff:
                    raise ValueError("written to during deletion")
                os.unlink(entry.name, dir_fd=directory)
        except FileNotFoundError:
            continue
        except OSError as error:
            failure = failure or error
    if failure:
        raise failure
    return True


def remove_scratch(path, *, cutoff=None, deadline=float("inf")):
    """Delete a scratch folder; False if the deadline came first.

    The receipt goes last, so that a folder cut off at any point stays known as
    ours and a later sweep finishes it. With ``cutoff``, a file written since
    then stops the deletion with ValueError.
    """
    path = Path(path)
    if not Path("/proc/self/stat").exists():
        shutil.rmtree(path)
        return True
    try:
        device = path.lstat().st_dev
    except FileNotFoundError:
        return True
    directory = open_directory(path, device)
    try:
        marker = path / MARKER
        receipt = marker.read_bytes() if marker.is_file() else None
        if receipt is not None:
            marker.chmod(CONDEMNED)
        if not _empty(directory, device, cutoff, deadline, keep=MARKER):
            return False
    finally:
        os.close(directory)
    last = path if path.name.endswith(EMPTIED) else path.rename(path.with_name(path.name + EMPTIED))
    (last / MARKER).unlink(missing_ok=True)
    try:
        last.rmdir()
    except OSError:  # a process still inside it wrote again: it stays ours
        if receipt is not None:
            (last / MARKER).write_bytes(receipt)
        last.rename(path)
        raise
    return True


@contextmanager
def scratch_directory(prefix, *, root=None):
    if prefix not in PREFIXES:
        raise ValueError("Scratch prefix is not allowlisted")
    if os.name != "posix" or not Path("/proc/self/stat").exists():
        with tempfile.TemporaryDirectory(prefix=prefix, dir=root) as directory:
            yield directory
        return
    directory = tempfile.mkdtemp(prefix=prefix, dir=root)
    try:
        receipt = {"version": 1, "pid": os.getpid(), "start": process_identity(os.getpid()),
                   "created": time.time(), "uid": os.getuid()}
        (Path(directory) / MARKER).write_text(json.dumps(receipt), encoding="utf-8")
        yield directory
    finally:
        remove_scratch(directory)

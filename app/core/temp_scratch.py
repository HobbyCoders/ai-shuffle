"""Stdlib-only ownership receipt shared by checks and the app's scratch reaper."""
import errno
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

MARKER = ".ai-shuffle-scratch-owner"
PREFIXES = ("ai-shuffle-ci-", "ai-shuffle-pytest-", "ai-shuffle-probe-", "ai-shuffle-preview-", "ai-shuffle-browser-")
#: Added to a folder's name when its deletion begins. What remains is then
#: rubbish, whatever its half-deleted repositories or new directory times look like.
REMOVED = ".removed"
MOUNTS = Path("/proc/self/mountinfo")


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


def removal_name(path):
    """What a scratch folder is called once its deletion has begun."""
    return path if path.name.endswith(REMOVED) else path.with_name(path.name + REMOVED)


def mount_points():
    """Where anything is mounted. A bind mount from the same filesystem looks like
    a plain directory to stat."""
    return [re.sub(rb"\\([0-7]{3})", lambda octal: bytes([int(octal[1], 8)]), line.split(b" ")[4])
            for line in MOUNTS.read_bytes().split(b"\n") if line]


def refuse_mounts(*folders):
    """Raise OSError if anything is mounted on or below one of the folders."""
    folders = [os.fsencode(os.path.join(os.path.realpath(folder.parent), folder.name)) for folder in folders]
    for mount in mount_points():
        if any(mount == folder or mount.startswith(folder + b"/") for folder in folders):
            raise OSError(errno.EBUSY, "Mount inside scratch")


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


class _Pass:
    """The limits of one walk over a folder being deleted, and what came of it."""

    def __init__(self, device, cutoff, deadline):
        self.device, self.cutoff, self.deadline = device, cutoff, deadline
        self.removed = False  # anything at all
        self.failure = None  # the first entry that could not be deleted; the rest still goes


def _empty(directory, run, *, keep=None):
    """Delete what an open directory holds; False if the deadline came first.

    It deletes while it lists, so a directory too large to list in one pass still
    shrinks. The listing may then skip entries: only a walk that finds nothing to
    remove proves the folder empty.
    """
    with os.scandir(directory) as entries:
        for entry in entries:
            if entry.name == keep:
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    child = open_directory(entry.name, run.device, parent=directory)
                    try:
                        if not _empty(child, run):
                            return False
                    finally:
                        os.close(child)
                    os.rmdir(entry.name, dir_fd=directory)
                else:
                    if run.cutoff is not None and last_written(entry.stat(follow_symlinks=False)) > run.cutoff:
                        raise ValueError("written to during deletion")
                    os.unlink(entry.name, dir_fd=directory)
                run.removed = True
            except FileNotFoundError:
                pass
            except OSError as error:
                run.failure = run.failure or error
            # Not before the first entry: however slow the listing, each pass gets on.
            if time.monotonic() >= run.deadline:
                return False
    return True


def remove_scratch(path, *, cutoff=None, deadline=float("inf")):
    """Delete a scratch folder; False if there is more to do in another call.

    It is renamed first and its receipt goes last, so that a folder cut off at
    any point stays known as ours: a later call or sweep finishes it. With
    ``cutoff``, a file written since then stops the deletion with ValueError.
    A call that could not delete anything raises OSError.
    """
    path = Path(path)
    if not Path("/proc/self/stat").exists():
        shutil.rmtree(path)
        return True
    last = removal_name(path)
    refuse_mounts(path, last)
    try:
        if last != path:
            path.rename(last)
    except FileNotFoundError:
        pass  # an earlier call already renamed it
    try:
        device = last.lstat().st_dev
    except FileNotFoundError:
        return True
    progress = False
    directory = open_directory(last, device)
    try:
        for _ in range(10):  # a folder that something keeps refilling must not hold us
            run = _Pass(device, cutoff, deadline)
            finished = _empty(directory, run, keep=MARKER)
            progress = progress or run.removed
            if not finished or not run.removed:
                break
    finally:
        os.close(directory)
    if run.failure and not run.removed and (finished or not progress):
        raise run.failure
    if not finished or run.removed:
        if deadline == float("inf"):
            raise OSError(errno.ENOTEMPTY, "Refilled during deletion", str(last))
        return False
    (last / MARKER).unlink(missing_ok=True)
    last.rmdir()
    if last != path and os.path.lexists(path):
        raise OSError(errno.ENOTEMPTY, "Created again during deletion", str(path))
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

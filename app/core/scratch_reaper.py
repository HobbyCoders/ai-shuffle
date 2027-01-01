"""Bounded Linux cleaner for the temp directory.

Everywhere: folders with an AI Shuffle receipt, once their owner is dead and they
are six hours old. Nothing else, whatever its name: on a desktop the temp directory
belongs to the user's other programs too.

In a Docker install the container's own /tmp belongs to the worker alone. There
every entry of our user goes once nothing in it changed for 24 hours, receipt or
not, unless a live process uses it: as cwd, open or mapped file, bound socket, or
named in its command line or environment. A process that keeps a path in its memory
only is not seen.

Potentially relevant permission/scan failures fail closed. In that /tmp, a process
that cannot be inspected only protects what has no receipt and changed since it started.
Size is no obstacle: a large tree is checked, then deleted, over several passes.
"""
import asyncio
import json
import logging
import os
import re
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from app.core.temp_scratch import (
    MARKER, PREFIXES, REMOVED, devloop_status_path, last_written, mount_points, open_directory,
    process_identity, refuse_mounts, removal_name, remove_scratch)

log = logging.getLogger(__name__)
MAX_ENTRIES = 10000
MAX_DESCRIPTORS = 100000
SWEEP_SECONDS = 2.0
GIT_SECONDS = 1.0
INTERVAL_SECONDS = 1800
CONTINUE_SECONDS = 10
UNMARKED_SECONDS = 86400
#: The name of an entry without a receipt once its deletion began, in place of one.
UNMARKED_REMOVED = ".ai-shuffle" + REMOVED
_disabled_logged = {}  # reason without its pid: when it was last logged


def _disabled(reason):
    key = re.sub(r"pid=\d+ ", "", reason)
    now = time.monotonic()
    if now - _disabled_logged.get(key, float("-inf")) >= 86400:
        log.warning("Owned scratch sweep disabled: %s", reason)
        _disabled_logged[key] = now


def _finished(status):
    """Only waiting for its parent to collect its exit code. The kernel has closed
    its files and cwd. (With more threads, one may still run.)"""
    return status.get("State", "").split()[:1] == ["Z"] and status.get("Threads", "").strip() == "1"


def _uninspectable_is_unrelated(base, proc, protected_prefixes=None, *, strict=False):
    status = dict(line.split(":", 1) for line in (base / "status").read_text().splitlines() if ":" in line)
    uids = {int(uid) for uid in status["Uid"].split()}
    if strict and os.getuid() in uids:
        # Ancestry, not argv spelling, establishes a launcher's role. An opaque
        # ancestor can still hold external scratch: settled paths have no lease.
        return _is_ancestor(base, proc, strict=True)
    if not strict and _finished(status):
        return True
    if 0 not in uids:
        if strict:
            return False  # Opaque apps may reference arbitrary session scratch.
        # Retaining cwd/fds then switching every UID to another user is a known gap.
        if os.getuid() not in uids:
            return True
        return _is_application_process(base, status, proc, protected_prefixes)
    # Only exempt established init ancestors, not arbitrary root daemons or
    # elevated children. Init shims predate our scratch and only reap/forward
    # signals; they cannot have inherited its cwd/fds. Trust their fixed role
    # not to open application scratch later. Unknown root processes fail closed.
    name = status["Name"].strip()
    if name not in {"tini", "docker-init"} and not (base.name == "1" and name in {"init", "systemd"}):
        return False
    return _is_ancestor(base, proc)


def _python_args(base, status):
    if not re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)*)?", status["Name"].strip()):
        return None
    argv = (base / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
    if not argv or not re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)*)?", Path(os.fsdecode(argv[0])).name):
        return None
    args = argv[1:]
    while args and args[0] in {b"-s", b"-I", b"-E", b"-u", b"-B"}:
        args = args[1:]
    return args


def _is_application_process(base, status, proc, protected_prefixes=None):
    # Normal startup makes app/runner processes non-dumpable. Live-owner receipts
    # protect their own scratch, but an orphaned preview app can retain a dead
    # launcher's tree. Exempting an opaque app therefore protects ALL preview
    # trees for this sweep. The supervisor only starts/reaps children and never
    # opens their scratch.
    args = _python_args(base, status)
    if args is None:
        return False
    devloop = (len(args) == 3 and args[:2] == [b"-m", b"scripts.devloop.child"]
               and Path(os.fsdecode(args[2])).is_absolute())
    if devloop or args in ([b"-m", b"app.main"], [b"-m", b"app.preview_process"]):
        if protected_prefixes is not None:
            protected_prefixes.add("ai-shuffle-preview-")
        return True
    if len(args) == 2 and args[0] == b"-c":
        from docker.agent_isolation import APP_SHIM
        return args[1] == APP_SHIM.encode()
    # Restrict this launcher exemption to our ancestry, never a similarly named sibling.
    return _is_supervisor(args) and _is_ancestor(base, proc)


def _is_supervisor(args):
    # The image's entrypoint names no action; only the hand-over to an update's
    # supervisor, which agent isolation turns off, adds "run".
    if not args or args[1:] not in ([], [b"run"]):
        return False
    script = Path(os.fsdecode(args[0]))
    return script.is_absolute() and script.parts[-2:] == ("docker", "container_runtime.py")


def _is_ancestor(base, proc, *, strict=False):
    pid = os.getpid()
    seen = {int(base.name): process_identity(int(base.name), proc)} if strict else {}
    while pid and pid not in seen and len(seen) < MAX_ENTRIES:
        seen[pid] = process_identity(pid, proc) if strict else None
        try:
            parent = dict(line.split(":", 1) for line in (proc / str(pid) / "status").read_text().splitlines() if ":" in line)
        except (FileNotFoundError, ProcessLookupError):
            return False  # incomplete ancestry cannot establish an exemption
        pid = int(parent["PPid"])
        if str(pid) == base.name:
            # Recheck every start identity, not just the target: an intermediate
            # PID may also exit and be reused while this live chain is read.
            return not strict or all(start is not None and process_identity(pid, proc) == start
                                     for pid, start in seen.items())
    return False


def _managed_postgres(base, proc, deadline):
    # Use the established saved service identity, never an environment UID alone.
    # Require a postgres-only service chain reaching our live non-init ancestry,
    # not a launcher spelling. Agent databases and unrelated daemons do not qualify.
    from app.core.private_storage import _service_ids
    ids = _service_ids()
    if ids is None or ids[0] in (0, os.getuid()):
        return False
    seen = {}
    while base.name not in seen and len(seen) < MAX_ENTRIES and time.monotonic() < deadline:
        seen[base.name] = process_identity(int(base.name), proc)
        status = dict(line.split(":", 1) for line in (base / "status").read_text().splitlines() if ":" in line)
        if (len(seen) > 1 and base.name != "1"
                and status["Name"].strip() not in {"tini", "docker-init", "init", "systemd"}
                and _is_ancestor(base, proc, strict=True)):
            return all(start is not None and process_identity(pid, proc) == start
                       for pid, start in seen.items())
        if status["Name"].strip() != "postgres" or {int(uid) for uid in status["Uid"].split()} != {ids[0]}:
            return False
        base = proc / status["PPid"].strip()
    return False


def process_label(pid, name):
    # No cwd, descriptor path or command-line payload enters the log. Names are
    # single-line, bounded executable labels, not arbitrary argv or private paths.
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", name.strip())[:32] or "unknown"
    return f"pid={str(pid)[:10]} name={name}"


def _process_label(base):
    try:
        name = (base / "comm").read_text(errors="replace")
    except OSError:
        name = "unknown"
    return process_label(base.name, name)


class References(set):
    def __init__(self):
        super().__init__()
        self.protected_roots = []
        self.preview_exemptions = 0
        self.owners = {}

    def add_owned(self, value, owner):
        self.add(value)
        self.owners.setdefault(value, owner)

    def holder(self, path):
        target = os.path.normcase(str(path))
        return next((owner for ref, owner in self.owners.items()
                     if target in os.path.normcase(ref)), None)


def _private_record(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o022 or info.st_size > 131072):
        raise ValueError("unsafe receipt")
    return json.loads(path.read_text())


def _isolated_preview(base, proc, deadline):
    """Prove an exact preview launcher owns live, private throwaway roots.

    Private HOME is NOT a filesystem sandbox: no receipt proves the opaque app
    has no external descriptor. Exempting it accepts loss of path access to
    quiet, settled external scratch; Linux keeps a held descriptor readable.
    """
    status = dict(line.split(":", 1) for line in (base / "status").read_text().splitlines() if ":" in line)
    args = _python_args(base, status)
    child = len(args or []) == 3 and args[:2] == [b"-m", b"scripts.devloop.child"]
    if not child and args not in ([b"-m", b"app.main"], [b"-m", b"app.preview_process"]):
        return None
    owner = proc / status["PPid"].strip()
    owner_status = dict(line.split(":", 1) for line in (owner / "status").read_text().splitlines() if ":" in line)
    if any(int(uid) != os.getuid() for row in (status, owner_status) for uid in row["Uid"].split()):
        return None
    launcher = _python_args(owner, owner_status) or []
    if not (launcher[:3] in ([b"-m", b"scripts.devloop", b"up"], [b"-m", b"app.preview", b"run"])
            or launcher[:2] == [b"-m", b"app.preview_run"]):
        return None
    identity = process_identity(int(base.name), proc)
    owner_identity = process_identity(int(owner.name), proc)
    if identity is None or owner_identity is None:
        return None
    checkout = Path(os.readlink(owner / "cwd"))
    temp = Path(tempfile.gettempdir()).resolve()
    directories = [Path(os.fsdecode(args[2])).parent] if child else temp.iterdir()
    for index, directory in enumerate(directories):
        if index >= MAX_ENTRIES or time.monotonic() >= deadline:
            return None
        if directory.parent != temp or not directory.name.startswith("ai-shuffle-preview-"):
            continue
        try:
            info = directory.lstat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077):
                continue
            receipt = _private_record(directory / MARKER)
            if (receipt.get("version") != 1 or receipt.get("uid") != os.getuid()
                    or receipt.get("pid") != int(owner.name)
                    or receipt.get("start") != owner_identity):
                continue
            scopes = [directory]
            if (b"--workers=2" in launcher or (b"--workers" in launcher
                    and launcher[launcher.index(b"--workers") + 1:][:1] == [b"2"])):
                scopes = [directory / "worker-a", directory / "worker-b"]
            roots = [directory, checkout]
            for scope in scopes:
                data = scope / "data"
                marker = scope / ".branch-preview"
                if not stat.S_ISREG(marker.lstat().st_mode) or marker.read_text() != str(data):
                    raise ValueError("missing private data marker")
                for path in (scope, scope / "home", data, scope / "workspace"):
                    current = path.lstat()
                    if not stat.S_ISDIR(current.st_mode) or current.st_uid != os.getuid():
                        raise ValueError("unsafe private root")
                    roots.append(path)
            if child:
                activity = _private_record(Path(os.fsdecode(args[2])))
                if (activity.get("pid") != int(base.name) or activity.get("identity") != identity
                        or not 0 <= time.monotonic() - activity["updated"] <= 5):
                    continue
            # A different worktree is fine. Its live status, when available,
            # supplies the actual source checkout as another protected root.
            status_path = devloop_status_path(checkout)
            for pos, arg in enumerate(launcher):
                if arg == b"--status" and pos + 1 < len(launcher):
                    status_path = checkout / os.fsdecode(launcher[pos + 1])
                elif arg.startswith(b"--status="):
                    status_path = checkout / os.fsdecode(arg.split(b"=", 1)[1])
            try:
                record = _private_record(status_path)
                if (record.get("pid") == int(owner.name) and record.get("pid_identity") == receipt["start"]
                        and record.get("app", {}).get("pid") == int(base.name)
                        and record.get("app", {}).get("pid_identity") == identity):
                    roots.append(Path(record["checkout"]))
            except (OSError, ValueError, KeyError):
                pass
            if (identity == process_identity(int(base.name), proc)
                    and owner_identity == process_identity(int(owner.name), proc)):
                return roots
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return None


def _references(proc, deadline, *, protected_prefixes=None, strict=False, on_disabled=None, on_exempt=None,
                opaque=None):
    """What live processes refer to; None if that cannot be told. With a list as
    ``opaque``, a process that cannot be inspected is added to it instead."""
    def disabled(reason, base=None):
        if base is not None:
            reason += " " + _process_label(base)
        if on_disabled is not None:
            on_disabled(reason)
        return _disabled(reason)

    references = References()
    count = 0
    descriptor_count = 0
    # No /proc or an unreadable potentially relevant process: fail closed.
    with os.scandir(proc) as processes:
        for process in processes:
            if not process.name.isdigit():
                continue
            count += 1
            if count > MAX_ENTRIES or time.monotonic() >= deadline:
                return disabled("process scan limit reached")
            base = Path(process.path)
            owner = _process_label(base)
            try:
                links = [base / "cwd", base / "root"]
                with os.scandir(base / "fd") as descriptors:
                    for descriptor in descriptors:
                        links.append(Path(descriptor.path))
                        descriptor_count += 1
                        if descriptor_count > MAX_DESCRIPTORS or time.monotonic() >= deadline:
                            return disabled("descriptor scan limit reached", base)
                for link in links:
                    try:
                        value = os.readlink(link)
                    except (FileNotFoundError, ProcessLookupError):
                        continue
                    if value.startswith("/"):
                        references.add_owned(value.removesuffix(" (deleted)"), owner)
                references.add_owned(os.fsdecode((base / "cmdline").read_bytes()).replace("\0", " "), owner)
            except (FileNotFoundError, ProcessLookupError):
                continue  # exited during observation
            except PermissionError:
                try:
                    unrelated = (_uninspectable_is_unrelated(base, proc, protected_prefixes, strict=True)
                                 if strict else _uninspectable_is_unrelated(base, proc, protected_prefixes))
                    if unrelated and not strict:
                        continue  # Preserve non-strict UID/init proofs without cmdline access.
                    references.add_owned(os.fsdecode((base / "cmdline").read_bytes()).replace("\0", " "), owner)
                    if strict and _managed_postgres(base, proc, deadline):
                        continue
                    if strict:
                        try:
                            roots = _isolated_preview(base, proc, deadline)
                        except (OSError, ValueError, KeyError, ImportError):
                            if not unrelated:
                                raise
                            roots = None  # A proven ancestor needs no preview receipt.
                        if roots:
                            references.protected_roots.extend(roots)
                            references.update(str(path) for path in roots)
                            references.preview_exemptions += 1
                            if on_exempt is not None:
                                on_exempt(f"preview_exempt pid={base.name} name=python")
                            continue
                    if unrelated:
                        continue
                except (FileNotFoundError, ProcessLookupError):
                    if not base.exists():
                        continue
                except (OSError, ValueError, KeyError, ImportError):
                    pass
                disabled("potentially relevant process is not inspectable", base)
                if opaque is None:
                    return None
                opaque.append(base.name)
    if time.monotonic() >= deadline:
        return disabled("process scan deadline reached")
    return references


def _owns_temp(root, proc):
    """Whether this is a Docker install's own app, and ``root`` its container's /tmp.

    A preview, dev instance or test in the same container has another parent. A
    /tmp mounted into the container may belong to the host or to other containers.
    """
    from app.core.owner_auth import container_marker_present
    if root != Path("/tmp") or not container_marker_present():
        return False
    parent = proc / str(os.getppid())
    status = dict(line.split(":", 1) for line in (parent / "status").read_text().splitlines() if ":" in line)
    return _is_supervisor(_python_args(parent, status)) and os.fsencode(root) not in mount_points()


def _temp_uses(root, proc, cutoff, deadline):
    """What live processes need in ``root`` beyond cwd and open files, the names of
    sockets that may be anywhere in it, and the cutoff for entries without a
    receipt; None if the deadline came first."""
    def read(path):
        return os.fsdecode(path.read_bytes())

    # A bound socket's path is here only, also for the app's own and for opaque
    # processes. Nothing tells from which folder a relative one started, nor whether
    # one with a leading @ is abstract or a file of that name.
    bound = [fields[7] for line in read(proc / "net" / "unix").splitlines()[1:]
             if len(fields := line.split(maxsplit=7)) == 8]
    uses = {os.path.normpath(name) for name in bound}
    sockets = {os.path.basename(name) for name in bound if name[0] != "/"}
    booted = time.time() - time.clock_gettime(time.CLOCK_BOOTTIME)
    for pid in filter(str.isdigit, os.listdir(proc)):
        if time.monotonic() >= deadline:
            return None
        base = proc / pid
        cwd, unread = "", False
        for source in ("cwd", "cmdline", "environ", "maps"):
            try:
                if source == "cwd":
                    cwd = os.readlink(base / source)
                elif source == "maps":
                    uses.update(read(base / source).splitlines())
                else:
                    # The app is closed to others and may not read this one file of its own.
                    words = (["=".join(item) for item in os.environ.items()]
                             if source == "environ" and int(pid) == os.getpid()
                             else read(base / source).split("\0"))
                    uses.update(words)
                    uses.update(os.path.normpath(os.path.join(cwd, part)) for word in words
                                for part in (word, word.partition("=")[2], *re.split("[=:]", word)))
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                unread = True  # what the other reads give still counts
        if unread:
            try:
                status = dict(line.split(":", 1) for line in read(base / "status").splitlines() if ":" in line)
            except (FileNotFoundError, ProcessLookupError):
                continue
            # Another user's process, such as PostgreSQL with agent isolation on, makes
            # no entry of ours; root may work in ours. What our supervisor makes here is
            # for PostgreSQL and Chromium, whose command lines name it. Init makes nothing.
            if (_finished(status) or not {"0", str(os.getuid())} & set(status["Uid"].split())
                    or _is_ancestor(base, proc)):
                continue
            # Another app, or an unknown program: it cannot have made what is older than itself.
            started = process_identity(int(pid), proc)
            if started is not None:
                cutoff = min(cutoff, booted + int(started) / os.sysconf("SC_CLK_TCK"))
    return {use for use in uses if f"{root}/" in use}, sockets, cutoff


class _Kept(Exception):
    """This tree must stay; the message, if any, is worth logging."""


class Backlog:
    """What one round over the temp directory still has to do, between passes."""

    def __init__(self):
        self.names = []  # folders not dealt with yet; the last one is next
        self.tree = None  # the folder being checked: its identity, the paths not seen yet, the ctimes seen
        self.sockets = frozenset()  # names of live sockets that may be in any folder
        self.cut = None  # the git store whose check the last deadline cut off
        self.more = False  # the last pass ran out of time, not out of work
        self.reported = set()

    def report(self, name, reason, unmarked=False):
        # Agents leave thousands of entries: for theirs, one example per reason.
        key = ("" if unmarked else name, reason)
        if key not in self.reported:
            self.reported.add(key)
            log.warning("%s %s was not removed: %s", "Temporary entry" if unmarked else "Owned scratch", name, reason)


def _check_outside_git(path, target, root):
    """Keep the tree if a git pointer in it leads out of it; else where it leads."""
    resolved = os.path.realpath(os.path.join(os.path.dirname(path), target))
    if not Path(resolved).is_relative_to(root):
        try:
            os.lstat(resolved)
        except (FileNotFoundError, NotADirectoryError):
            return resolved  # made up by a test, or long gone: nothing is shared
        raise _Kept("it shares a git repository or worktree with a folder outside it")
    return resolved


def _read_git_file(path):
    """A small regular file, never through a link and never waiting for a writer."""
    with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        data = stream.read(65537) if stat.S_ISREG(os.fstat(stream.fileno()).st_mode) else None
    if data is None or len(data) > 65536:
        raise _Kept("it holds a git file that is not a small regular file")
    return os.fsdecode(data)


def _check_git_file(path, info, root):
    # .git: a linked worktree's or submodule's git directory. gitdir: the worktree
    # a repository serves. commondir: the repository a worktree's metadata is for.
    source = path
    if stat.S_ISLNK(info.st_mode):
        source = _check_outside_git(path, path, root)
        if not os.path.exists(source) or os.path.isdir(source):
            return  # a directory in the tree is checked when its turn comes
    target = _read_git_file(source).rstrip("\r\n")  # other spaces belong to the path
    if os.path.basename(path) == ".git":
        if not target.startswith("gitdir: "):
            return  # git does not accept it as a pointer either
        target = target.removeprefix("gitdir: ")
    _check_outside_git(path, target, root)  # git also starts from the link's own folder


def _git_settings(text, deadline):
    """The (key, value) pairs git reads in a configuration; None: a key without "="."""
    # Git repeats the section's name for every key in it: 64 KB can become 500 MB.
    if text.count("\n") * max(map(len, text.split("\n"))) > 8_000_000:
        raise _Kept("it holds a git configuration too complex to check")
    try:
        # For standard input git would follow includes unless told otherwise.
        result = subprocess.run(
            ["git", "config", "--file", "-", "--no-includes", "--null", "--list"],
            input=os.fsencode(text), capture_output=True, check=False, cwd="/",
            env={"PATH": os.environ.get("PATH", os.defpath), "GIT_CONFIG_NOSYSTEM": "1"},
            timeout=min(GIT_SECONDS, deadline - time.monotonic()))
    except OSError as error:
        raise _Kept(f"git cannot be run to check its repositories ({error.strerror})")
    if result.returncode or (text.strip() and not result.stdout):
        raise _Kept("it holds a git configuration that git cannot read")
    for entry in os.fsdecode(result.stdout).split("\0")[:-1]:
        key, separator, value = entry.partition("\n")
        yield key, value if separator else None


def _check_git_store(path, root, deadline):
    """A store can serve a folder elsewhere without listing it as a worktree."""
    settings, known = {}, True
    # Git may or may not read the second file: the answer has to hold either way.
    for name in ("config", "config.worktree"):
        try:
            text = _read_git_file(os.path.join(path, name))
        except FileNotFoundError:
            text = ""
        for key, value in _git_settings(text, deadline) if text else ():
            if key.startswith(("include.", "includeif.")):
                raise _Kept("it holds a git configuration that includes another file")
            if key == "core.worktree":
                _check_outside_git(os.path.join(path, name), value or "", root)
            settings[key] = value
        bare = settings.get("core.bare", "")
        known = known and bool(settings.get("core.worktree") or bare is None
                               or bare.lower() in {"true", "yes", "on", "1"})
    if os.path.basename(path) != ".git" and not known:
        # git init --separate-git-dir: the store does not say where its files are.
        raise _Kept("it holds a git store whose working folder is unknown")


def _live_socket(path, info, backlog):
    return stat.S_ISSOCK(info.st_mode) and os.path.basename(path) in backlog.sockets


def _check_tree(root, backlog, cutoff, device, deadline, unmarked):
    """See every entry before any is deleted; False if the deadline came first.

    Without a receipt nothing tells when a file came, and unpacking, copying and
    linking give new ones old mtimes: then ctime counts, which cannot be set.
    """
    _, pending, seen = backlog.tree
    while pending:
        if time.monotonic() >= deadline:
            return False
        path = pending.pop()
        info = os.lstat(path)
        if (info.st_dev != device or (info.st_ctime if unmarked else last_written(info)) > cutoff
                or unmarked and info.st_uid != os.getuid()):
            raise _Kept
        folder = stat.S_ISDIR(info.st_mode)
        if folder and info.st_mode & 0o500 != 0o500:
            os.close(open_directory(path, device))
            info = os.lstat(path)  # giving access renewed the ctime
        if unmarked:
            if _live_socket(path, info, backlog):
                raise _Kept
            seen[path] = info.st_ctime_ns
        if folder:
            names = os.listdir(path)
            if unmarked and path == str(root) and MARKER in names:
                raise _Kept  # a locked folder hid its receipt: the next round judges by that
            if "HEAD" in names and "objects" in names:
                try:
                    _check_git_store(path, root, deadline)
                except subprocess.TimeoutExpired:
                    if time.monotonic() >= deadline and backlog.cut != path:
                        backlog.cut = path  # it had the rest of this pass; next time it goes first
                        pending.append(path)
                        return False
                    raise _Kept("git took too long to read a configuration in it")
            pending.extend(os.path.join(path, name) for name in names)
        elif os.path.basename(path) in {".git", "gitdir", "commondir"}:
            _check_git_file(path, info, root)
    # Anything may have changed since an earlier pass saw it. This last look takes no
    # break, or it would leave the same gap.
    if any(os.lstat(path).st_ctime_ns != ctime for path, ctime in seen.items()):
        raise _Kept
    return True


def _dead_owner(path, cutoff, proc):
    """Whether the receipt proves that an old, finished process owned the folder."""
    marker = path / MARKER
    info = marker.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > 1024:
        return False
    try:
        receipt = json.loads(marker.read_text(encoding="utf-8"))
    except (ValueError, RecursionError):
        return False
    return (isinstance(receipt, dict) and receipt.get("version") == 1 and receipt.get("uid") == os.getuid()
            and isinstance(receipt.get("created"), (int, float))
            and 0 < receipt["created"] <= cutoff
            and type(receipt.get("pid")) is int and receipt["pid"] > 0
            and isinstance(receipt.get("start"), str)
            and process_identity(receipt["pid"], proc) != receipt["start"])


def _reap(path, references, cutoff, proc, deadline, backlog):
    """True once the folder is gone, False if it stays, None to continue next pass."""
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
            # A command line still has the name from before the deletion began.
            or any(str(path).removesuffix(REMOVED) in ref for ref in references)):
        return False
    begun = path.name.endswith(REMOVED)
    try:
        if not _dead_owner(path, cutoff, proc):
            return False
    except FileNotFoundError:
        if not begun or last_written(info) > cutoff:
            return False
        path.rmdir()  # refuses a folder that holds anything
        return True
    return _delete(path, info, begun, cutoff, deadline, backlog)


def _reap_unmarked(path, uses, cutoff, deadline, backlog):
    """The same for an entry of any kind and name that has no receipt."""
    info = path.lstat()
    if info.st_uid != os.getuid() or any(str(path).removesuffix(UNMARKED_REMOVED) in use for use in uses):
        return False
    if not stat.S_ISDIR(info.st_mode):
        if info.st_ctime > cutoff or _live_socket(path, info, backlog):
            return False
        path.unlink()
        return True
    return _delete(path, info, path.name.endswith(UNMARKED_REMOVED), cutoff, deadline, backlog, unmarked=True)


def _delete(path, info, begun, cutoff, deadline, backlog, *, unmarked=False):
    if not begun:
        refuse_mounts(path)
        identity = (info.st_dev, info.st_ino)
        if backlog.tree is None or backlog.tree[0] != identity:
            backlog.tree = (identity, [str(path)], {})
        if not _check_tree(path, backlog, cutoff, info.st_dev, deadline, unmarked):
            return None
        # Recheck identity immediately before the deletion, which follows no link.
        current = path.lstat()
        if (current.st_dev, current.st_ino) != identity:
            return False
        path = path.rename(path.with_name(path.name + UNMARKED_REMOVED) if unmarked else removal_name(path))
        backlog.names[-1] = path.name
    return remove_scratch(path, cutoff=cutoff, deadline=deadline) or None


def sweep(root=None, *, ttl=21600, proc=Path("/proc"), now=None, backlog=None, everything=None):
    """One short pass; the same ``backlog`` continues it in the next. ``everything``:
    also what has no receipt, by default only where the temp directory is all ours."""
    if os.name != "posix" or ttl <= 0:
        return 0
    backlog = Backlog() if backlog is None else backlog
    backlog.more = False
    root = Path(root or tempfile.gettempdir()).resolve()
    now = time.time() if now is None else now
    cutoff = now - ttl
    deadline = time.monotonic() + SWEEP_SECONDS
    removed = 0
    try:
        protected_prefixes = set()
        everything = _owns_temp(root, proc) if everything is None else everything
        opaque = []
        references = _references(proc, deadline, protected_prefixes=protected_prefixes,
                                 opaque=opaque if everything else None)
        if references is None:
            return 0
        if everything:
            found = _temp_uses(root, proc, now - UNMARKED_SECONDS, deadline)
            if found is None:
                _disabled("process scan deadline reached")
                return 0
            uses, backlog.sockets, unmarked_cutoff = found
            uses.update(use for use in references if f"{root}/" in use)
        if not backlog.names:
            backlog.names = [name for name in os.listdir(root) if everything or name.startswith(PREFIXES)]
            names = {"", *backlog.names}
            backlog.reported = {entry for entry in backlog.reported if entry[0] in names}
    except OSError:
        _disabled("process metadata is unavailable")
        return 0
    while backlog.names and time.monotonic() < deadline:
        path = root / backlog.names[-1]
        # lexists: a folder nobody may search counts as unmarked until its check opens it.
        unmarked = everything and not os.path.lexists(path / MARKER)
        try:
            if not path.name.startswith(tuple(protected_prefixes)):
                gone = (_reap_unmarked(path, uses, unmarked_cutoff, deadline, backlog) if unmarked
                        else not opaque and _reap(path, references, cutoff, proc, deadline, backlog))
                if gone is None:
                    break
                removed += gone
        except _Kept as kept:
            if str(kept):
                backlog.report(backlog.names[-1], str(kept), unmarked)
        except FileNotFoundError:
            pass  # removed or changed by somebody else meanwhile
        except (OSError, ValueError, RecursionError) as error:
            backlog.report(backlog.names[-1], getattr(error, "strerror", None) or str(error), unmarked)
        backlog.names.pop()
        backlog.tree = None
    backlog.more = bool(backlog.names)
    return removed


async def maintain_scratch():
    backlog = Backlog()
    removed = 0
    while True:
        await asyncio.sleep(CONTINUE_SECONDS if backlog.more else INTERVAL_SECONDS)
        try:
            removed += await asyncio.to_thread(sweep, backlog=backlog)
            if removed and not backlog.more:
                log.info("Removed %s stale entries from the temp directory", removed)
                removed = 0
        except Exception:
            backlog.more = False
            log.exception("Owned scratch sweep failed")

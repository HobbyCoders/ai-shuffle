"""Only marked, stale, unused scratch can be removed; no live app required."""
import asyncio
import errno
import json
import os
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from app.core import scratch_reaper as reaper, temp_scratch
from app.core.temp_scratch import MARKER, PREFIXES, process_identity, removal_name

pytestmark = pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="Linux /proc scratch safety")


@pytest.fixture(autouse=True)
def visible_processes(tmp_path, monkeypatch):
    # Deterministic process view for deletion cases. A separate test below scans
    # the real /proc, including inaccessible container init processes.
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / str(os.getpid())).symlink_to(Path("/proc") / str(os.getpid()), target_is_directory=True)
    (proc / "net").symlink_to("/proc/net")
    original = reaper.sweep
    monkeypatch.setattr(reaper, "sweep", lambda *a, **kw: original(*a, **{"proc": proc, **kw}))


def stale(root, prefix=PREFIXES[0]):
    path = root / (prefix + "fixture")
    path.mkdir(mode=0o700)
    (path / "payload").write_bytes(b"x" * 4096)
    (path / MARKER).write_text(json.dumps({"version": 1, "pid": 99999999, "start": "0",
                                          "created": 1, "uid": os.getuid()}))
    for entry in [*path.iterdir(), path]:
        os.utime(entry, (1, 1))
    return path


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="Linux /proc")
def test_stale_receipted_directory_is_removed(tmp_path):
    path = stale(tmp_path)
    assert reaper.sweep(tmp_path, ttl=1) == 1
    assert not path.exists()


@pytest.mark.parametrize("prefix", ["tmp", "probe-", "cdp-", "ci-", "uwui", "worktree-", "user-"])
def test_generic_prefix_is_never_owned(tmp_path, prefix):
    path = stale(tmp_path, prefix)
    assert reaper.sweep(tmp_path, ttl=1) == 0
    assert path.exists()


@pytest.mark.parametrize("kind", ["missing", "invalid", "symlink", "new", "live", "wrong_uid"])
def test_receipt_must_prove_stale_dead_owner(tmp_path, kind):
    path = stale(tmp_path)
    marker = path / MARKER
    if kind == "missing":
        marker.unlink()
    elif kind == "invalid":
        marker.write_text("not json")
    elif kind == "symlink":
        marker.rename(tmp_path / "external")
        marker.symlink_to(tmp_path / "external")
    else:
        receipt = json.loads(marker.read_text())
        if kind == "new":
            receipt["created"] = time.time()
        elif kind == "live":
            receipt.update(pid=os.getpid(), start=process_identity(os.getpid()))
        else:
            receipt["uid"] += 1
        marker.write_text(json.dumps(receipt))
        os.utime(marker, (1, 1))
    assert reaper.sweep(tmp_path, ttl=60) == 0
    assert path.exists()


@pytest.mark.parametrize("reference", ["fd", "cwd"])
def test_open_or_cwd_directory_survives(tmp_path, reference):
    path = stale(tmp_path)
    old = Path.cwd()
    stream = None
    try:
        if reference == "fd":
            stream = (path / "payload").open("rb")
        else:
            os.chdir(path)
        assert reaper.sweep(tmp_path, ttl=1) == 0
        assert path.exists()
    finally:
        os.chdir(old)
        if stream:
            stream.close()
    assert reaper.sweep(tmp_path, ttl=1) == 1


def test_symlink_root_and_nested_links_do_not_escape(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "user-file").write_text("keep")
    linked = tmp_path / (PREFIXES[1] + "link")
    linked.symlink_to(outside, target_is_directory=True)
    path = stale(tmp_path)
    (path / "link").symlink_to(outside, target_is_directory=True)
    os.utime(path / "link", (1, 1), follow_symlinks=False)
    os.utime(path, (1, 1))
    assert reaper.sweep(tmp_path, ttl=1) == 1
    assert linked.is_symlink() and (outside / "user-file").read_text() == "keep"


def test_worktrees_and_recently_used_payloads_survive(tmp_path):
    path = stale(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (path / ".git").write_text(f"gitdir: {outside}\n")
    os.utime(path / ".git", (1, 1))
    os.utime(path, (1, 1))
    assert reaper.sweep(tmp_path, ttl=1) == 0
    (path / ".git").unlink()
    (path / "payload").write_text("recently used")
    os.utime(path, (1, 1))
    assert reaper.sweep(tmp_path, ttl=1) == 0


def test_process_scan_failure_is_fail_closed(tmp_path):
    path = stale(tmp_path)
    assert reaper.sweep(tmp_path, ttl=1, proc=tmp_path / "no-proc") == 0
    assert path.exists()


def test_process_permission_failure_is_fail_closed(tmp_path, monkeypatch):
    path = stale(tmp_path)

    def denied(*args, **kwargs):
        raise PermissionError("unreadable process metadata")

    monkeypatch.setattr(reaper, "_references", denied)
    assert reaper.sweep(tmp_path, ttl=1) == 0
    assert path.exists()


def test_nonregular_receipt_is_skipped_without_blocking(tmp_path):
    path = stale(tmp_path)
    marker = path / MARKER
    marker.unlink()
    os.mkfifo(marker)
    os.utime(marker, (1, 1))
    os.utime(path, (1, 1))
    assert reaper.sweep(tmp_path, ttl=1) == 0
    assert path.exists()


def test_another_live_scratch_owner_survives(tmp_path):
    # Drive the real receipt producer in a separate session-like process. Even
    # artificially aging its entire tree must not make a live lease disposable.
    code = (
        "import time; from app.core.temp_scratch import scratch_directory; "
        "from pathlib import Path\n"
        "with scratch_directory('ai-shuffle-preview-') as directory:\n"
        "    print(directory, flush=True)\n"
        "    time.sleep(60)\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", code], stdout=subprocess.PIPE, text=True,
        env={**os.environ, "TMPDIR": str(tmp_path), "TEMP": str(tmp_path), "TMP": str(tmp_path)},
    )
    try:
        path = Path(child.stdout.readline().strip())
        assert path.parent == tmp_path
        marker = path / MARKER
        receipt = json.loads(marker.read_text())
        assert receipt["pid"] == child.pid
        receipt["created"] = 1
        marker.write_text(json.dumps(receipt))
        os.utime(marker, (1, 1))
        os.utime(path, (1, 1))
        # Include the other owner's /proc identity in the deterministic view.
        (tmp_path / "proc" / str(child.pid)).symlink_to(Path("/proc") / str(child.pid))
        assert reaper.sweep(tmp_path, ttl=1) == 0
        assert path.exists()
        assert child.poll() is None
    finally:
        child.terminate()
        child.wait(timeout=5)
        child.stdout.close()


@pytest.mark.parametrize("module, exempt", [("app.main", True), ("other.main", False)])
def test_non_dumpable_sibling(tmp_path, module, exempt):
    package = tmp_path / module.split(".")[0]
    package.mkdir()
    # The stand-in runs with the real entry-point argv and real prctl hardening,
    # and creates its receipt through the production scratch owner helper.
    (package / "__init__.py").write_text(
        f"__path__.append({str(Path(reaper.__file__).parents[1])!r})\n"
        if exempt else "")
    (package / "main.py").write_text(
        "import ctypes, sys\n"
        "from app.core.temp_scratch import scratch_directory\n"
        "assert ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) == 0\n"
        f"with scratch_directory('ai-shuffle-probe-', root={str(tmp_path)!r}) as directory:\n"
        "    print(directory, flush=True)\n"
        "    sys.stdin.read()\n")
    child = subprocess.Popen(
        [sys.executable, "-m", module], cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": os.pathsep.join([str(tmp_path), str(Path(reaper.__file__).parents[2])])},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        owned = Path(child.stdout.readline().strip())
        assert owned.parent == tmp_path
        base = Path("/proc") / str(child.pid)
        try:
            with os.scandir(base / "fd"):
                pass
        except PermissionError:
            pass
        else:
            pytest.skip("host permits inspection of non-dumpable siblings")
        proc = tmp_path / "proc"
        (proc / str(child.pid)).symlink_to(base)
        # Even artificially aged app scratch is protected by its live receipt.
        receipt = json.loads((owned / MARKER).read_text())
        receipt["created"] = 1
        (owned / MARKER).write_text(json.dumps(receipt))
        os.utime(owned / MARKER, (1, 1))
        os.utime(owned, (1, 1))
        dead = stale(tmp_path)
        references = reaper._references(proc, time.monotonic() + 5)
        assert (references is not None) == exempt
        assert reaper.sweep(tmp_path, ttl=1) == int(exempt)
        assert owned.exists()
        assert dead.exists() != exempt
    finally:
        child.communicate(timeout=5)
    assert child.returncode == 0
    assert not owned.exists()


@pytest.mark.parametrize("kind, safe", [("other_uid", True), ("same_uid", False),
                                       ("root", False), ("init", True), ("unrelated_init", False)])
def test_unreadable_process_is_classified_per_process(tmp_path, monkeypatch, caplog, kind, safe):
    proc = tmp_path / "classification-proc"
    proc.mkdir()
    target = proc / "1"
    target.mkdir()
    uid = os.getuid() if kind == "same_uid" else 0
    if kind == "other_uid":
        uid = max(os.getuid(), 1) + 1
    name = "tini" if kind in {"init", "unrelated_init"} else "unknown"
    (target / "status").write_text(f"Name:\t{name}\nUid:\t{uid} {uid} {uid} {uid}\nPPid:\t0\n")
    own = proc / str(os.getpid())
    own.mkdir()
    parent = 1 if kind == "init" else 0
    (own / "status").write_text(f"PPid:\t{parent}\n")
    (own / "fd").mkdir()
    (own / "cwd").symlink_to(tmp_path)
    original = os.scandir

    def scan(path):
        if Path(path) == target / "fd":
            raise PermissionError("uninspectable")
        return original(path)

    monkeypatch.setattr(reaper.os, "scandir", scan)
    monkeypatch.setattr(reaper, "_disabled_logged", {})
    for _ in range(2):
        references = reaper._references(proc, time.monotonic() + 5)
        assert (references is not None) == safe
        if safe:
            assert str(tmp_path) in references
    assert sum("sweep disabled" in message for message in caplog.messages) == int(not safe)


@pytest.fixture
def opaque_python_process(tmp_path, monkeypatch):
    proc = tmp_path / "opaque-proc"
    target = proc / "123"
    target.mkdir(parents=True)
    uid = os.getuid()
    (target / "status").write_text(f"Name:\tpython\nUid:\t{uid} {uid} {uid} {uid}\n")
    original = os.scandir

    def scan(path):
        if not isinstance(path, int) and Path(path) == target / "fd":
            raise PermissionError("uninspectable")
        return original(path)

    monkeypatch.setattr(reaper.os, "scandir", scan)
    return proc, target


@pytest.mark.parametrize("module", ["app.main", "app.preview_process"])
def test_opaque_app_keeps_dead_owner_preview_only(tmp_path, opaque_python_process, module):
    proc, target = opaque_python_process
    (target / "cmdline").write_bytes(b"python\0-m\0" + module.encode() + b"\0")
    preview = stale(tmp_path, "ai-shuffle-preview-")
    pytest_tree = stale(tmp_path, "ai-shuffle-pytest-")
    ci_tree = stale(tmp_path, "ai-shuffle-ci-")

    assert reaper.sweep(tmp_path, proc=proc) == 2
    assert preview.exists()
    assert not pytest_tree.exists()
    assert not ci_tree.exists()
    # The exemption is local to this scan, not a permanent preview opt-out.
    assert reaper.sweep(tmp_path, proc=tmp_path / "proc") == 1
    assert not preview.exists()


@pytest.mark.parametrize("error", [ImportError, ModuleNotFoundError])
def test_shim_import_failure_disables_sweep_once(tmp_path, opaque_python_process, monkeypatch, caplog, error):
    import builtins

    proc, target = opaque_python_process
    (target / "cmdline").write_bytes(b"python\0-s\0-c\0shim\0")
    path = stale(tmp_path)
    original = builtins.__import__

    def importing(name, *args, **kwargs):
        if name == "docker.agent_isolation":
            raise error("unavailable shim")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", importing)
    monkeypatch.setattr(reaper, "_disabled_logged", {})
    for _ in range(2):
        assert reaper.sweep(tmp_path, proc=proc) == 0
        assert path.exists()
    assert sum("sweep disabled" in message for message in caplog.messages) == 1
    assert "potentially relevant process is not inspectable" in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


def test_opaque_agent_isolation_shim_requires_exact_code(tmp_path):
    from docker.agent_isolation import APP_SHIM

    target = tmp_path / "shim-proc"
    target.mkdir()
    uid = os.getuid()
    (target / "status").write_text(f"Name:\tpython\nUid:\t{uid} {uid} {uid} {uid}\n")
    cmdline = target / "cmdline"
    for code, safe in [(APP_SHIM, True), (APP_SHIM + "print('other code')\n", False)]:
        cmdline.write_bytes(b"python\0-s\0-c\0" + code.encode() + b"\0")
        assert reaper._uninspectable_is_unrelated(target, tmp_path) == safe


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("kind", ["objects", "commondir", "gitdir"])
def test_separate_git_directories_are_never_scratch(tmp_path, nested, kind):
    path = stale(tmp_path)
    store = path / "nested" / "store" if nested else path
    store.mkdir(parents=True, exist_ok=True)
    if kind == "objects":
        (store / "HEAD").write_text("ref: refs/heads/main\n")
        (store / "objects").mkdir()
        os.utime(store / "objects", (1, 1))
        os.utime(store / "HEAD", (1, 1))
    else:
        outside = tmp_path / "outside"
        outside.mkdir()
        (store / kind).write_text(f"{outside}\n")
        os.utime(store / kind, (1, 1))
    for directory in [store, store.parent, path]:
        os.utime(directory, (1, 1))
    assert reaper.sweep(tmp_path, ttl=1) == 0
    assert path.exists()


def test_nonprivate_scratch_is_not_reaped(tmp_path):
    path = stale(tmp_path)
    path.chmod(0o755)
    assert reaper.sweep(tmp_path, ttl=1) == 0
    assert path.exists()


def age(path):
    for directory, folders, files in os.walk(path):
        for name in [*folders, *files]:
            os.utime(Path(directory) / name, (1, 1), follow_symlinks=False)
    os.utime(path, (1, 1))


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
                   cwd=cwd, check=True, capture_output=True)


def repository(path):
    path.mkdir(parents=True)
    git(path, "init", "-q")
    git(path, "commit", "-q", "--allow-empty", "-m", "first")
    return path


def test_tree_size_does_not_matter(tmp_path):
    path = stale(tmp_path)
    for index in range(4000):
        (path / f"file-{index}").touch()
    age(path)
    assert reaper.sweep(tmp_path, ttl=1) == 1
    assert not path.exists()


def test_every_owned_folder_is_reached_in_a_crowded_temp_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(reaper, "MAX_ENTRIES", 5)
    for index in range(30):
        (tmp_path / f"unrelated-{index}").touch()
    for index in range(12):
        stale(tmp_path).rename(tmp_path / f"{PREFIXES[1]}{index}")
    assert reaper.sweep(tmp_path, ttl=1) == 12
    assert len(list(tmp_path.glob("unrelated-*"))) == 30


def test_large_tree_continues_over_short_passes_and_stays_marked(tmp_path, monkeypatch):
    path = stale(tmp_path)
    for index in range(3000):
        folder = path / f"folder-{index % 30}"
        folder.mkdir(exist_ok=True)
        (folder / f"file-{index}").touch()
    age(path)
    monkeypatch.setattr(reaper, "_references", lambda *args, **kwargs: reaper.References())
    monkeypatch.setattr(reaper, "SWEEP_SECONDS", 0.005)
    backlog = reaper.Backlog()
    passes = 1
    while not reaper.sweep(tmp_path, ttl=1, backlog=backlog):
        assert backlog.more and [(folder / MARKER).is_file() for folder in tmp_path.glob(path.name + "*")] == [True]
        passes += 1
        assert passes < 2000
    assert passes > 3 and not backlog.more and not list(tmp_path.glob(path.name + "*"))


class Crash(BaseException):
    """Stands in for SIGKILL: no cleanup code runs for it."""


@pytest.fixture
def crash_at(monkeypatch):
    """Die just before the n-th change to the disk."""
    def arm(patch, step):
        left = [step]
        for name in ("unlink", "rmdir", "rename", "chmod"):
            def change(*args, _original=getattr(os, name), **kwargs):
                if not left[0]:
                    raise Crash
                left[0] -= 1
                return _original(*args, **kwargs)
            patch.setattr(os, name, change)
    return arm


@pytest.mark.parametrize("cleanup", ["sweep", "normal"])
def test_deletion_cut_off_anywhere_is_finished_by_a_later_sweep(tmp_path, monkeypatch, crash_at, cleanup):
    later = {"now": time.time() + 7 * 3600}
    for step in range(100):
        root = tmp_path / f"root-{step}"
        root.mkdir()
        crashed = False
        with monkeypatch.context() as patch:
            try:
                if cleanup == "sweep":
                    path = stale(root)
                    # Once half deleted, this store no longer says it is a bare one.
                    git(path, "init", "-q", "--bare", "store.git")
                    shutil.rmtree(path / "store.git" / "hooks")
                    age(path)
                    crash_at(patch, step)
                    reaper.sweep(root, ttl=1)
                else:
                    patch.setattr(temp_scratch, "process_identity", lambda pid: "0")
                    with temp_scratch.scratch_directory(PREFIXES[1], root=root) as directory:
                        git(directory, "init", "-q", "--bare", "store.git")
                        shutil.rmtree(Path(directory) / "store.git" / "hooks")
                        crash_at(patch, step)
            except Crash:
                crashed = True
        if not crashed:
            break
        assert reaper.sweep(root, **later) == 1, f"left behind after step {step}"
        assert not list(root.iterdir())
    assert step > 8 and not list(root.iterdir())


def test_future_modification_times_do_not_keep_a_tree(tmp_path):
    path = stale(tmp_path)
    future = time.time() + 30 * 86400
    os.utime(path / "payload", (future, future))
    assert reaper.sweep(tmp_path) == 0  # written just now, whatever its mtime says
    assert reaper.sweep(tmp_path, now=time.time() + 7 * 3600) == 1


def test_repository_and_worktree_wholly_inside_are_removed(tmp_path):
    path = stale(tmp_path)
    repo = repository(path / "workspace" / "repo")
    git(repo, "worktree", "add", "-q", str(path / "linked"))
    git(path, "clone", "-q", "--bare", str(repo), "copy.git")
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(path / "copy.git"), "sub")
    (path / "made-up").mkdir()
    (path / "made-up" / ".git").write_text(f"gitdir: {tmp_path / 'missing' / '.git'}\n")
    age(path)
    assert reaper.sweep(tmp_path, ttl=1) == 1
    assert not path.exists()


@pytest.mark.parametrize("kind", ["worktree of outside", "serves outside", "separate store", "core.worktree",
                                  "linked store", "trailing space"])
def test_git_work_shared_with_outside_is_kept(tmp_path, kind):
    path = stale(tmp_path)
    outside = tmp_path / "outside"
    if kind == "worktree of outside":
        git(repository(outside), "worktree", "add", "-q", str(path / "deep" / "linked"))
    elif kind == "serves outside":
        git(repository(path / "deep" / "repo"), "worktree", "add", "-q", str(outside))
    elif kind == "separate store":
        git(tmp_path, "init", "-q", f"--separate-git-dir={path / 'store'}", str(outside))
    elif kind == "core.worktree":
        outside.mkdir()
        config = repository(path / "repo") / ".git" / "config"
        config.write_text(f"[core] worktree = {outside}\n")
    elif kind == "trailing space":
        repository(path / "repo")
        (path / "repo" / ".git" / "commondir").write_text(f"{outside} \n")
        (tmp_path / "outside ").mkdir()
    else:
        (path / "work").mkdir()
        (path / "work" / ".git").symlink_to(repository(outside) / ".git")
    age(path)
    before = sorted(path.rglob("*"))
    assert reaper.sweep(tmp_path, ttl=1) == 0
    assert sorted(path.rglob("*")) == before


def test_reused_owner_pid_is_a_dead_owner_but_its_cwd_still_counts(tmp_path, monkeypatch):
    path = stale(tmp_path)
    receipt = json.loads((path / MARKER).read_text())
    (path / MARKER).write_text(json.dumps({**receipt, "pid": os.getpid(), "start": "1"}))
    age(path)
    with monkeypatch.context() as patch:
        patch.chdir(path)
        assert reaper.sweep(tmp_path, ttl=1) == 0
    assert reaper.sweep(tmp_path, ttl=1) == 1


def lock(path):
    for name, mode in (("read-only", 0o500), ("closed", 0)):
        (path / name / "inner").mkdir(parents=True)
        (path / name / "inner" / "file").touch()
        (path / name / "inner").chmod(mode)
        (path / name).chmod(mode)


def test_directories_without_owner_access_are_removed(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").touch()
    outside.chmod(0o500)
    path = stale(tmp_path)
    (path / "link").symlink_to(outside)
    age(path)
    lock(path)
    later = time.time() + 7 * 3600
    assert reaper.sweep(tmp_path, now=later) == 1
    with temp_scratch.scratch_directory(PREFIXES[1], root=tmp_path) as directory:
        lock(Path(directory))
        (Path(directory) / "link").symlink_to(outside)
    assert not Path(directory).exists()
    assert stat.S_IMODE(outside.stat().st_mode) == 0o500 and (outside / "file").exists()


def test_failed_deletion_is_logged_once_and_keeps_the_receipt(tmp_path, monkeypatch, caplog):
    path = stale(tmp_path)
    (path / "stuck").touch()
    age(path)
    original = os.unlink

    def unlink(name, **kwargs):
        if name == "stuck":
            raise PermissionError(errno.EACCES, "Permission denied", "stuck")
        return original(name, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink)
    backlog = reaper.Backlog()
    for _ in range(3):
        assert reaper.sweep(tmp_path, ttl=1, backlog=backlog) == 0
    path = removal_name(path)
    assert sorted(entry.name for entry in path.iterdir()) == [MARKER, "stuck"]
    assert [message for message in caplog.messages if "Owned scratch" in message] == [
        f"Owned scratch {path.name} was not removed: Permission denied"]


def test_file_written_after_the_check_stops_the_deletion(tmp_path):
    path = stale(tmp_path)
    (path / "payload").write_text("new work")
    with pytest.raises(ValueError):
        temp_scratch.remove_scratch(path, cutoff=time.time() - 60)
    path = removal_name(path)
    assert (path / "payload").read_text() == "new work" and (path / MARKER).exists()


@pytest.mark.parametrize("state, threads, safe", [("Z (zombie)", 1, True), ("Z (zombie)", 2, False),
                                                  ("S (sleeping)", 1, False)])
def test_only_a_finished_process_is_ignored_when_opaque(tmp_path, opaque_python_process, state, threads, safe):
    proc, target = opaque_python_process
    with (target / "status").open("a") as status:
        status.write(f"State:\t{state}\nThreads:\t{threads}\n")
    (target / "cmdline").write_bytes(b"")
    path = stale(tmp_path)
    assert reaper.sweep(tmp_path, ttl=1, proc=proc) == int(safe)
    assert path.exists() != safe
    # The settled-session cleaner shares this scan; its rule is unchanged.
    assert reaper._references(proc, time.monotonic() + 5, strict=True) is None


def test_real_zombie_does_not_stop_the_sweep(tmp_path):
    path = stale(tmp_path)
    child = subprocess.Popen(["true"])
    try:
        os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
        (tmp_path / "proc" / str(child.pid)).symlink_to(Path("/proc") / str(child.pid))
        assert reaper.sweep(tmp_path, ttl=1) == 1
        assert not path.exists()
    finally:
        child.wait()


def test_disabled_sweep_logs_each_reason_once_a_day(monkeypatch, caplog):
    monkeypatch.setattr(reaper, "_disabled_logged", {})
    for reason in ("opaque pid=1 name=python", "opaque pid=2 name=python", "opaque pid=3 name=other",
                   "opaque pid=4 name=python"):
        reaper._disabled(reason)
    assert [message.split("pid=")[1] for message in caplog.messages] == ["1 name=python", "3 name=other"]
    reaper._disabled_logged["opaque name=python"] -= 86401
    reaper._disabled("opaque pid=5 name=python")
    assert caplog.messages[-1].endswith("pid=5 name=python")


async def test_unfinished_work_continues_soon_and_idle_rounds_wait(monkeypatch):
    pauses = []
    unfinished = iter([True, True, False])

    async def sleep(seconds):
        pauses.append(seconds)
        if len(pauses) > 3:
            raise asyncio.CancelledError

    def sweep(*, backlog):
        backlog.more = next(unfinished)
        return 0

    monkeypatch.setattr(reaper.asyncio, "sleep", sleep)
    monkeypatch.setattr(reaper, "sweep", sweep)
    with pytest.raises(asyncio.CancelledError):
        await reaper.maintain_scratch()
    assert pauses == [1800, 10, 10, 1800]


@pytest.mark.parametrize("refill", ["inside", "old name"])
def test_refilled_pytest_scratch_is_removed_on_retry(tmp_path, monkeypatch, capsys, refill):
    from scripts.ci import test_scratch as plugin

    monkeypatch.setenv("AI_SHUFFLE_TEST_SCRATCH_ROOT", str(tmp_path))
    original = os.rmdir
    refilled = []

    def rmdir(name, **kwargs):
        if str(name).endswith(".removed") and not refilled:
            refilled.append(Path(name) / "late" if refill == "inside" else Path(directory) / "pytest" / "late")
            refilled[0].mkdir(parents=True)
        return original(name, **kwargs)

    monkeypatch.setattr(os, "rmdir", rmdir)
    with plugin._session_scratch() as directory:
        (Path(directory) / "pytest").mkdir()
    assert refilled and not list(tmp_path.glob("ai-shuffle-*"))
    assert "removed after retry" in capsys.readouterr().err


@pytest.fixture
def mounted(tmp_path, monkeypatch):
    table = tmp_path / "mountinfo"

    def mount(path):
        name = str(path).replace("\\", r"\134").replace(" ", r"\040")
        table.write_text(f"22 1 0:20 / / rw - ext4 /dev/a rw\n23 22 0:20 /src {name} rw - ext4 /dev/a rw\n")

    monkeypatch.setattr(temp_scratch, "MOUNTS", table)
    return mount


@pytest.mark.parametrize("where", ["", "deep/my mount"])
def test_folder_with_a_mount_is_kept_whole(tmp_path, mounted, caplog, where):
    path = stale(tmp_path)
    (path / "deep" / "my mount").mkdir(parents=True)
    (path / "deep" / "my mount" / "source-file").touch()
    (path / "deep").chmod(0o500)
    age(path)
    before = sorted(path.rglob("*"))
    mounted(path / where)
    backlog = reaper.Backlog()
    for _ in range(2):
        assert reaper.sweep(tmp_path, ttl=1, backlog=backlog) == 0
    with pytest.raises(OSError, match="Mount inside scratch"):
        temp_scratch.remove_scratch(path)
    assert sorted(path.rglob("*")) == before and stat.S_IMODE((path / "deep").stat().st_mode) == 0o500
    assert len([message for message in caplog.messages if "Mount inside scratch" in message]) == 1
    # It is checked on every pass, also once the deletion has begun.
    begun = path.rename(removal_name(path))
    mounted(begun / where)
    assert reaper.sweep(tmp_path, ttl=1) == 0
    assert len(list(begun.rglob("*"))) == len(before)
    mounted(str(path) + "-neighbour")
    (begun / "deep").chmod(0o700)
    assert reaper.sweep(tmp_path, ttl=1) == 1


def test_unknown_mounts_keep_the_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(temp_scratch, "MOUNTS", tmp_path / "missing")
    path = stale(tmp_path)
    assert reaper.sweep(tmp_path, ttl=1) == 0
    assert (path / "payload").exists()


@pytest.mark.parametrize("config", [
    "[core]\nworktree = {outside} # working copy\n", "[core]\nworktree = {outside} ; working copy\n",
    '[core]\nworktree = "{outside}"\n', "[core]\nworktree = {outside}\\\n/.\n", "\ufeff[core]worktree={outside}\r\n",
    "[include]\npath = extra\n", '[IncludeIf "gitdir:**"]\npath = extra\n'])
def test_config_that_may_name_an_outside_worktree_is_kept(tmp_path, config):
    path = stale(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    store = repository(path / "repo") / ".git"
    (store / "extra").write_text(f"[core]\nworktree = {outside}\n")
    (store / "config").write_text(config.format(outside=outside), encoding="utf-8")
    shown = subprocess.run(["git", f"--git-dir={store}", "config", "--includes", "--get", "core.worktree"],
                           capture_output=True, text=True, check=True).stdout
    assert Path(shown.strip()).resolve() == outside  # git really uses it
    age(path)
    assert reaper.sweep(tmp_path, ttl=1) == 0
    assert (store / "config").exists()


def test_ordinary_mentions_of_worktrees_in_a_config_do_not_keep_the_folder(tmp_path):
    path = stale(tmp_path)
    repo = repository(path / "repo")
    git(repo, "config", "extensions.worktreeConfig", "true")
    git(repo, "config", "branch.worktree-topic.remote", "origin")
    git(repo, "config", "remote.origin.url", str(path / "worktree" / "#1"))
    git(repo, "config", "core.worktree", f"{path}/repo; # \"1\"")
    with (repo / ".git" / "config").open("a") as config:
        config.write(f"# worktree = {tmp_path}\n; [include] path = x\n")
    age(path)
    assert reaper.sweep(tmp_path, ttl=1) == 1


@pytest.mark.parametrize("kind", ["fifo", "link", "large"])
@pytest.mark.parametrize("name", ["config", ".git", "commondir"])
def test_unreadable_git_file_keeps_its_folder_without_blocking(tmp_path, kind, name):
    path, other = stale(tmp_path), stale(tmp_path, PREFIXES[1])
    (tmp_path / "outside").write_text("[core]\nbare = true\n")
    if name == "config":
        (path / "HEAD").touch()
        (path / "objects").mkdir()
    if kind == "fifo":
        os.mkfifo(path / name)
    elif kind == "link":
        (path / name).symlink_to(tmp_path / "outside")
    else:
        (path / name).write_bytes(b"\n" * 65537)
    age(path)
    backlog = reaper.Backlog()
    backlog.names = [other.name, path.name]
    assert reaper.sweep(tmp_path, ttl=1, backlog=backlog) == 1
    assert (path / "payload").exists() and not other.exists()


@pytest.mark.parametrize("nonsense, gone", [
    (b"\n" * 60000, True), (b" " * 60000, True), (b"worktree" * 7500, True), (b"url = a\0b\n", True),
    (b"url = \xff\xfe\n", True), (b"[" * 60000, False), (b"bare " * 12000, False), (b"u\0rl = a\n", False),
    (bytes(range(256)) * 250, False), (b'[a "' + b"x" * 30000 + b'"]\n' + b"b\n" * 15000, False)])
def test_strange_config_is_read_as_git_does_at_little_cost(tmp_path, caplog, nonsense, gone):
    path, other = stale(tmp_path), stale(tmp_path, PREFIXES[1])
    git(path, "init", "-q", "--bare", "store.git")
    with (path / "store.git" / "config").open("ab") as config:
        config.write(nonsense)
    age(path)
    backlog = reaper.Backlog()
    backlog.names = [other.name, path.name]
    begin = time.thread_time()
    assert reaper.sweep(tmp_path, ttl=1, backlog=backlog) == 1 + gone
    assert time.thread_time() - begin < 0.5
    assert path.exists() != gone and not other.exists()
    assert ("git configuration" in caplog.text) != gone


@pytest.mark.parametrize("config", [
    "# worktree = .", "; worktree = .", "# bare = true", "[other]\nworktree = .", "[other]\nbare = true",
    '[core "sub"]\nworktree = .\nbare = true', "bare = true\nbare = no", "worktree =", "[other]\nurl = \\\nworktree = .",
    "[extensions]\nworktreeConfig = false", "[extensions]\nworktreeConfig = true\nworktreeConfig = no"])
def test_store_with_an_outside_working_folder_needs_proof_to_go(tmp_path, config):
    path, outside = stale(tmp_path), tmp_path / "outside"
    git(tmp_path, "init", "-q", f"--separate-git-dir={path / 'store'}", str(outside))
    with (path / "store" / "config").open("a") as stream:
        stream.write(config + "\n")
    # Git ignores this file unless the extension is on.
    (path / "store" / "config.worktree").write_text("[core]\nbare = true\nworktree = .\n")
    age(path)
    assert reaper.sweep(tmp_path, ttl=1) == 0
    assert (path / "store" / "HEAD").exists()


@pytest.mark.parametrize("main, own", [
    ("bare = true", "bare = false"), ("worktree = .", "worktree ="), (None, "bare = true")])
def test_per_worktree_config_can_take_back_what_the_main_one_says(tmp_path, main, own):
    path, outside = stale(tmp_path), tmp_path / "outside"
    git(tmp_path, "init", "-q", f"--separate-git-dir={path / 'store'}", str(outside))
    if main is None:
        (path / "store" / "config").unlink()
    else:
        (path / "store" / "config").write_text(f"[core]\n{main}\n[extensions]\nworktreeConfig = true\n")
    (path / "store" / "config.worktree").write_text(f"[core]\n{own}\n")
    age(path)
    assert reaper.sweep(tmp_path, ttl=1) == 0
    assert (path / "store" / "HEAD").exists()


@pytest.mark.parametrize("bare", ["bare", "bare = Yes", "bare = false\n[CORE] BARE = true # comment"])
def test_bare_and_submodule_stores_are_removed(tmp_path, bare):
    path = stale(tmp_path)
    git(path, "init", "-q", "--bare", "plain.git")
    (path / "plain.git" / "config").write_text(f"[core]\n{bare}\n")
    repo = repository(path / "repo")
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(repository(path / "library")), "sub")
    store = repo / ".git" / "modules" / "sub"
    assert "worktree = " in (store / "config").read_text()
    (store / "config.worktree").write_text("[core]\nsparseCheckout = true\n")
    age(path)
    assert reaper.sweep(tmp_path, ttl=1) == 1


def test_broken_config_does_not_hide_the_per_worktree_one(tmp_path):
    path, outside = stale(tmp_path), tmp_path / "outside"
    outside.mkdir()
    repo = repository(path / "repo")
    git(repo, "config", "extensions.worktreeConfig", "true")
    git(repo, "config", "--worktree", "core.worktree", str(outside))
    with (repo / ".git" / "config").open("a") as config:
        config.write("url = open\\")
    age(path)
    assert reaper.sweep(tmp_path, ttl=1) == 0
    assert (repo / ".git" / "HEAD").exists()


@pytest.mark.parametrize("program, reason", [
    (None, "git cannot be run"), ("#!/missing", "git cannot be run"), ("#!/bin/sh\nexit 3", "git cannot read"),
    ("#!/bin/sh\nexit 0", "git cannot read"), ("#!/bin/sh\nexec /bin/sleep 30", "git took too long")])
def test_without_a_working_git_only_folders_with_a_repository_stay(tmp_path, monkeypatch, caplog, program, reason):
    path, other = stale(tmp_path), stale(tmp_path, PREFIXES[1])
    repository(path / "repo")
    age(path)
    (tmp_path / "bin").mkdir()
    if program:
        (tmp_path / "bin" / "git").write_text(program + "\n")
        (tmp_path / "bin" / "git").chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    monkeypatch.setattr(reaper, "GIT_SECONDS", 0.2)
    backlog = reaper.Backlog()
    for _ in range(2):
        backlog.names = [name.name for name in (other, path) if name.exists()]
        reaper.sweep(tmp_path, ttl=1, backlog=backlog)
    assert (path / "payload").exists() and not other.exists()
    assert sum(reason in message for message in caplog.messages) == 1


@pytest.mark.parametrize("recovers", [True, False])
def test_git_cut_off_by_the_end_of_a_pass_gets_the_next_one(tmp_path, monkeypatch, caplog, recovers):
    path, other = stale(tmp_path), stale(tmp_path, PREFIXES[1])
    repository(path / "repo")
    age(path)
    program = tmp_path / "git"
    program.write_text("#!/bin/sh\nexec /bin/sleep 30\n")
    program.chmod(0o755)
    backlog = reaper.Backlog()
    backlog.names = [other.name, path.name]
    with monkeypatch.context() as patch:
        patch.setenv("PATH", str(tmp_path))
        patch.setattr(reaper, "SWEEP_SECONDS", 0.3)
        assert reaper.sweep(tmp_path, ttl=1, backlog=backlog) == 0
        assert backlog.more and backlog.names[-1] == path.name and not caplog.messages
        if not recovers:
            assert reaper.sweep(tmp_path, ttl=1, backlog=backlog) == 0
            assert backlog.names == [other.name] and "git took too long" in caplog.text
    assert reaper.sweep(tmp_path, ttl=1, backlog=backlog) == 1 + recovers
    assert path.exists() != recovers and not other.exists()


@pytest.mark.parametrize("kind", ["symlink", "hard link"])
def test_clean_up_never_touches_what_replaced_its_receipt(tmp_path, kind):
    outside = tmp_path / "outside"
    outside.write_text("keep")
    outside.chmod(0o640)
    with temp_scratch.scratch_directory(PREFIXES[1], root=tmp_path) as directory:
        marker = Path(directory) / MARKER
        marker.unlink()
        marker.symlink_to(outside) if kind == "symlink" else marker.hardlink_to(outside)
    assert not list(tmp_path.glob("ai-shuffle-*"))
    assert outside.read_text() == "keep" and stat.S_IMODE(outside.stat().st_mode) == 0o640


def test_pass_without_progress_lets_other_folders_go(tmp_path, monkeypatch, caplog):
    path, other = stale(tmp_path), stale(tmp_path, PREFIXES[1])
    for index in range(5):
        (path / f"stuck-{index}").touch()
    age(path)
    path = path.rename(removal_name(path))
    (path / "payload").unlink()
    clock = [1000.0]
    unlink = os.unlink

    def remove(name, **kwargs):
        if str(name).startswith("stuck"):
            clock[0] += 1
            raise PermissionError(errno.EACCES, "Permission denied")
        return unlink(name, **kwargs)

    backlog = reaper.Backlog()
    with monkeypatch.context() as patch:
        patch.setattr(time, "monotonic", lambda: clock[0])
        patch.setattr(os, "unlink", remove)
        for _ in range(2):  # rounds
            backlog.names = [other.name, path.name] if other.exists() else [path.name]
            assert reaper.sweep(tmp_path, ttl=1, backlog=backlog) == 0
            if backlog.more:
                assert reaper.sweep(tmp_path, ttl=1, backlog=backlog) == 1
            assert not backlog.more and not other.exists()
    assert [message for message in caplog.messages if "Owned scratch" in message] == [
        f"Owned scratch {path.name} was not removed: Permission denied"]
    assert reaper.sweep(tmp_path, ttl=1) == 1


class Listing:
    """os.scandir with a hand in what it yields."""

    def __init__(self, entries, change):
        self.entries, self.change = entries, change

    def __enter__(self):
        return self.change(self.entries)

    def __exit__(self, *error):
        self.entries.close()


@pytest.mark.parametrize("seconds", [0.5, 3])
def test_listing_that_never_fits_in_a_pass_still_finishes(tmp_path, monkeypatch, caplog, seconds):
    path = stale(tmp_path)
    (path / "flat").mkdir()
    for index in range(20):
        (path / "flat" / f"file-{index}").touch()
    age(path)
    path = path.rename(removal_name(path))
    clock, scandir = [1000.0], os.scandir

    def slow(entries):
        for entry in entries:
            clock[0] += seconds
            yield entry

    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(os, "scandir",
                        lambda target: Listing(scandir(target), slow) if isinstance(target, int) else scandir(target))
    backlog, passes = reaper.Backlog(), 1
    while not reaper.sweep(tmp_path, ttl=1, backlog=backlog):
        assert backlog.more and (path / MARKER).exists() and passes < 50
        passes += 1
    assert passes > 4 and not path.exists() and not caplog.messages


@pytest.mark.parametrize("cleanup", ["sweep", "normal"])
def test_entries_a_listing_skips_or_gains_are_not_a_fault(tmp_path, monkeypatch, caplog, cleanup):
    scandir, late = os.scandir, []

    def unsteady(entries):
        entries = list(entries)
        for index, entry in enumerate(entries):
            if entry.name.startswith("file-") and len(late) < 3:
                late.append(Path(directory) / "flat" / f"late-{len(late)}")
                late[-1].mkdir()
            if entry.name == "vanishing":
                (directory / "flat" / "vanishing").unlink(missing_ok=True)
            if index % 3 != 1 or len(entries) < 5:  # only deletions make a listing skip
                yield entry

    def scan(target):
        return Listing(scandir(target), unsteady) if isinstance(target, int) else scandir(target)

    def fill(path):
        (path / "flat").mkdir()
        for name in ["vanishing", *(f"file-{index}" for index in range(40))]:
            (path / "flat" / name).touch()
            (path / name).touch()

    if cleanup == "sweep":
        path = stale(tmp_path)
        fill(path)
        age(path)
        directory = path.rename(removal_name(path))
        monkeypatch.setattr(os, "scandir", scan)
        assert reaper.sweep(tmp_path, ttl=1) == 1
    else:
        with temp_scratch.scratch_directory(PREFIXES[1], root=tmp_path) as name:
            fill(Path(name))
            directory = removal_name(Path(name))
            monkeypatch.setattr(os, "scandir", scan)
    assert len(late) == 3 and not list(tmp_path.glob("ai-shuffle-*")) and not caplog.messages


def test_folder_that_keeps_refilling_ends_the_normal_clean_up_with_its_receipt(tmp_path, monkeypatch):
    unlink = os.unlink

    def refill(name, **kwargs):
        unlink(name, **kwargs)
        with open(f"{name}x", "x", opener=lambda file, flags: os.open(file, flags, dir_fd=kwargs["dir_fd"])):
            pass

    with (pytest.raises(OSError, match="Refilled") as caught,
          temp_scratch.scratch_directory(PREFIXES[1], root=tmp_path) as directory):
        (Path(directory) / "file").touch()
        monkeypatch.setattr(os, "unlink", refill)
    assert caught.value.errno == errno.ENOTEMPTY and (removal_name(Path(directory)) / MARKER).exists()


@pytest.mark.parametrize("where", ["outside", "inside"])
@pytest.mark.parametrize("name", ["gitdir", "commondir", ".git"])
def test_linked_git_pointer_is_read_from_the_links_own_folder(tmp_path, name, where):
    path = stale(tmp_path)
    # Right for the link's folder; from the file's folder it would lead elsewhere.
    target = tmp_path / "outside" if where == "outside" else path / "repo"
    target.mkdir()
    (path / "deep" / "er").mkdir(parents=True)
    (path / "pointer").write_text("gitdir: " * (name == ".git") + os.path.relpath(target, path / "deep" / "er") + "\n")
    (path / "deep" / "er" / name).symlink_to("../../pointer")
    (path / "loop").mkdir()
    (path / "loop" / ".git").symlink_to(".git")
    (path / "gone").mkdir()
    (path / "gone" / ".git").symlink_to("missing")
    age(path)
    assert reaper.sweep(tmp_path, ttl=1) == (where == "inside")
    assert path.exists() == (where == "outside")


def test_repository_serving_outside_through_a_linked_pointer_is_kept(tmp_path):
    path = stale(tmp_path)
    git(repository(path / "repo"), "worktree", "add", "-q", str(tmp_path / "outside"))
    pointer = path / "repo" / ".git" / "worktrees" / "outside" / "gitdir"
    pointer.rename(pointer.with_name("renamed"))
    pointer.symlink_to("renamed")
    age(path)
    assert reaper.sweep(tmp_path, ttl=1) == 0
    git(tmp_path / "outside", "status")


def test_linked_git_folder_inside_does_not_keep_the_tree(tmp_path):
    path = stale(tmp_path)
    (path / "work").mkdir()
    (path / "work" / ".git").symlink_to(repository(path / "repo") / ".git")
    age(path)
    assert reaper.sweep(tmp_path, ttl=1) == 1


def test_unmarked_folder_made_again_at_the_old_name_is_never_touched(tmp_path, monkeypatch):
    path = stale(tmp_path)
    rename = os.rename

    def renamed(source, target, **kwargs):
        rename(source, target, **kwargs)
        path.mkdir(mode=0o700)
        (path / "new").touch()
        age(path)

    monkeypatch.setattr(os, "rename", renamed)
    for _ in range(3):
        reaper.sweep(tmp_path, ttl=1)
    assert (path / "new").exists() and not removal_name(path).exists()


def test_command_line_with_the_old_name_still_protects_a_begun_deletion(tmp_path):
    path = stale(tmp_path)
    child = subprocess.Popen([sys.executable, "-c", "input()", str(path)], stdin=subprocess.PIPE)
    try:
        (tmp_path / "proc" / str(child.pid)).symlink_to(Path("/proc") / str(child.pid))
        begun = path.rename(removal_name(path))
        assert reaper.sweep(tmp_path, ttl=1) == 0
        assert (begun / "payload").exists()
    finally:
        child.communicate(b"\n", timeout=10)
    assert reaper.sweep(tmp_path, ttl=1) == 1


# Entries without a receipt, where the temp directory is the worker's alone. Their
# ctime cannot be set, so these tests move the clock instead.
DAY = 86400


def sweep_all(root, *, later=2 * DAY, **kw):
    return reaper.sweep(root, everything=True, now=time.time() + later, **kw)


def test_own_temp_directory_loses_everything_quiet(tmp_path):
    root = tmp_path / "temp"
    (root / "work/deep").mkdir(parents=True)
    (root / "work/deep/file").write_text("x")
    (root / "locked").mkdir(mode=0o000)
    (root / "run.log").write_text("x")
    os.mkfifo(root / "pipe")
    (tmp_path / "outside").mkdir()
    (root / "link").symlink_to(tmp_path / "outside")
    (root / f"{PREFIXES[4]}unmarked").mkdir()
    assert reaper.sweep(root, now=time.time() + 2 * DAY) == 0  # not a Docker install's /tmp
    assert len(list(root.iterdir())) == 6
    assert sweep_all(root) == 6
    assert not list(root.iterdir())
    assert (tmp_path / "outside").is_dir()


@pytest.mark.parametrize("kind", ["folder", "nested", "file", "hard link"])
def test_new_entries_with_old_modification_times_survive(tmp_path, kind):
    # What tar, cp -a, wget and ln leave.
    path = tmp_path / "temp/unpacked"
    path.parent.mkdir()
    if kind == "file":
        path.touch()
    elif kind == "hard link":
        (tmp_path / "original").touch()
        path.hardlink_to(tmp_path / "original")
    else:
        (path / "sub" if kind == "nested" else path).mkdir(parents=True)
    age(path)
    os.utime(path, (1, 1))
    assert sweep_all(path.parent, later=DAY - 60) == 0
    assert path.exists()
    assert sweep_all(path.parent, later=DAY + 60) == 1


def test_file_rewritten_in_place_with_an_old_modification_time_keeps_its_folder(tmp_path):
    # cp -p over an existing file: its folder does not change.
    path, source = tmp_path / "temp/work", tmp_path / "source"
    path.mkdir(parents=True)
    for file in (path / "file", source):
        file.touch()
        os.utime(file, (1, 1))
    time.sleep(0.05)
    now = time.time() + DAY
    time.sleep(0.05)
    shutil.copy2(source, path / "file")
    assert reaper.sweep(path.parent, everything=True, now=now) == 0
    assert reaper.sweep(path.parent, everything=True, now=now + 60) == 1


@pytest.mark.parametrize("locked", ["work", "work/sub"])
def test_folder_without_permissions_goes_in_the_same_round(tmp_path, locked):
    # Giving access back renews its ctime; that is not somebody's use of it.
    root = tmp_path / "temp"
    (root / "work/sub").mkdir(parents=True)
    (root / "work/sub/file").touch()
    (root / locked).chmod(0)
    time.sleep(0.05)
    now = time.time() + DAY
    time.sleep(0.05)
    assert reaper.sweep(root, everything=True, now=now) == 1
    assert not list(root.iterdir())


@pytest.mark.parametrize("changed", [None, "new", "checked file"])
def test_folder_changed_between_two_passes_stays(tmp_path, monkeypatch, changed):
    root, source = tmp_path / "temp", tmp_path / "source"
    work = root / "work"
    work.mkdir(parents=True)
    files = {work / "a", work / "b"}
    for file in (*files, source):
        file.touch()
        os.utime(file, (1, 1))
    time.sleep(0.05)
    now = time.time() + DAY
    time.sleep(0.05)
    clock, lstat, backlog, checked = [1000.0], os.lstat, reaper.Backlog(), []

    def slow(path, **kw):
        if Path(path) in files and not checked:
            checked.append(Path(path))
            clock[0] += 3
        return lstat(path, **kw)

    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(os, "lstat", slow)
    assert reaper.sweep(root, everything=True, now=now, backlog=backlog) == 0
    assert backlog.more and backlog.tree[1] == [str(file) for file in files - set(checked)]
    if changed:
        shutil.copy2(source, work / "new" if changed == "new" else checked[0])
    assert reaper.sweep(root, everything=True, now=now, backlog=backlog) == (not changed)
    assert not backlog.more and work.exists() == bool(changed)


@pytest.mark.parametrize("use", ["map", "socket", "environment", "argument", "relative argument", "relative option",
                                 "relative socket", "moved socket", "relative environment", "relative list"])
def test_entries_a_live_process_uses_survive(tmp_path, use):
    # A short root: a socket path has at most 107 bytes.
    with tempfile.TemporaryDirectory(prefix="reap-") as root:
        path = Path(root) / "quiet"
        path.mkdir()
        (path / "data").write_bytes(b"x" * 4096)
        code, arguments, cwd, env = "", [], "/", dict(os.environ)
        if use == "map":
            # Python's own mmap keeps a descriptor; a mapped library has none.
            code = ("import ctypes, os\nlibc = ctypes.CDLL(None)\nlibc.mmap.restype = ctypes.c_void_p\n"
                    f"fd = os.open({str(path / 'data')!r}, os.O_RDONLY)\n"
                    "assert libc.mmap(None, ctypes.c_size_t(4096), 1, 2, fd, ctypes.c_long(0)) != ctypes.c_void_p(-1).value\n"
                    "os.close(fd)\n")
        elif use.endswith("socket"):
            # The system keeps the name as it was given, and not from which folder.
            cwd = "/" if use == "socket" else tmp_path
            name = str(path / "s") if use == "socket" else os.path.relpath(path / "s", tmp_path)
            code = f"import os, socket; s = socket.socket(socket.AF_UNIX); s.bind({name!r})\n"
            if use == "moved socket":
                code += "os.chdir('/')\n"
        elif use == "environment":
            env["PGDATA"] = str(path / "pg")
        elif use in ("relative environment", "relative list"):
            cwd = root
            env["STATIC_DIR"] = "quiet" if use == "relative environment" else "other:./quiet/lib"
        else:
            arguments = {"argument": [str(path)], "relative argument": ["quiet/server.js"],
                         "relative option": ["--config=quiet/data"]}[use]
            cwd = "/" if use == "argument" else root
        # The path must not reach the command line by way of the code.
        script = tmp_path / "child.py"
        script.write_text(code + "print('ready', flush=True); input()\n")
        child = subprocess.Popen([sys.executable, str(script), *arguments], cwd=cwd, env=env, text=True,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        link = tmp_path / "proc" / str(child.pid)
        try:
            assert child.stdout.readline() == "ready\n"
            link.symlink_to(Path("/proc") / str(child.pid))
            assert sweep_all(root) == 0
            assert path.is_dir()
        finally:
            child.communicate("\n", timeout=10)
        assert sweep_all(root) == 1


@pytest.mark.parametrize("name", ["live", "@live"])  # the system shows abstract names with an @
def test_live_socket_with_a_relative_name_stays_itself(tmp_path, monkeypatch, name):
    root = tmp_path / "temp"
    root.mkdir()
    monkeypatch.chdir(root)
    with socket.socket(socket.AF_UNIX) as live, socket.socket(socket.AF_UNIX) as dead:
        live.bind(name)
        dead.bind("dead")
        dead.close()
        monkeypatch.chdir("/")
        assert sweep_all(root) == 1
        assert [path.name for path in root.iterdir()] == [name]
    assert sweep_all(root) == 1


@pytest.mark.parametrize("error", [PermissionError, ProcessLookupError])
@pytest.mark.parametrize("refused, lost", [
    ("cwd", "relative"), ("cmdline", "argument relative"), ("environ", "environment"), ("maps", "map")])
def test_one_refused_read_does_not_lose_the_others(tmp_path, opaque_python_process, monkeypatch, refused, lost, error):
    proc, target = opaque_python_process
    (proc / "net").symlink_to("/proc/net")
    root, uid = tmp_path / "temp", os.getuid() + 1
    names = {"argument", "relative", "environment", "map"}
    for name in names:
        (root / name).mkdir(parents=True)
    (target / "status").write_text(f"Name:\tpython\nUid:\t{uid} {uid} {uid} {uid}\n")
    (target / "cmdline").write_text(f"python\0-m\0http.server\0--directory\0{root}/argument\0relative/page\0")
    (target / "environ").write_text(f"DATA={root}/environment\0")
    (target / "maps").write_text(f"7f00-7f01 r--p 00000000 00:01 1    {root}/map/library.so\n")
    (target / "cwd").symlink_to(root)
    read_bytes, readlink = Path.read_bytes, os.readlink

    def guard(original):
        def read(path, *args, **kw):
            if Path(path) == target / refused:
                raise error("refused")
            return original(path, *args, **kw)
        return read

    monkeypatch.setattr(Path, "read_bytes", guard(read_bytes))
    monkeypatch.setattr(os, "readlink", guard(readlink))
    sweep_all(root, proc=proc)
    assert {path.name for path in root.iterdir()} == names - set(lost.split())


def test_hardened_app_sweeps_and_keeps_what_it_uses_itself(tmp_path):
    """The real caller is not dumpable: its own files must not stop it or be lost."""
    root = tmp_path / "temp"
    for name in ("open", "named", "junk"):
        (root / name).mkdir(parents=True)
        (root / name / "file").touch()
    code = (
        "import ctypes, sys, time\nfrom pathlib import Path\n"
        "from app.core import scratch_reaper as reaper\n"
        "assert ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) == 0\n"
        "root = Path.cwd() / 'temp'\nheld = (root / 'open/file').open()\n"
        "proc = Path.cwd() / 'proc'\nimport os\n(proc / str(os.getpid())).symlink_to(f'/proc/{os.getpid()}')\n"
        f"print(reaper.sweep(root, proc=proc, everything=True, now=time.time() + {2 * DAY}))\n")
    (tmp_path / "proc" / str(os.getpid())).unlink()
    repo = Path(reaper.__file__).parents[2]
    result = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, capture_output=True, text=True, timeout=60, check=False,
                            env={**os.environ, "PYTHONPATH": f"{repo}{os.pathsep}{repo / 'fluid'}",
                                 "SOME_HOME": str(root / "named")})
    assert result.stdout == "1\n", result.stderr
    assert sorted(path.name for path in root.iterdir()) == ["named", "open"]


@pytest.mark.parametrize("kind, harmless", [
    ("app", False), ("peer", False), ("root", False), ("finished app", True), ("other user", True)])
def test_another_opaque_process_keeps_only_what_is_newer(tmp_path, opaque_python_process, monkeypatch, kind, harmless):
    proc, target = opaque_python_process
    # The peer is scripts.devloop up --workers 2, which the scan does not know as an app.
    (target / "cmdline").write_bytes(b"python\0-m\0app.main\0" if kind != "peer" else
                                     b"python\0-m\0scripts.devloop.peer_fixture\0/elsewhere/worker-a\0")
    if kind == "root":
        (target / "status").write_text("Name:\tcron\nUid:\t0 0 0 0\nPPid:\t0\n")
    elif kind == "finished app":
        with (target / "status").open("a") as status:
            status.write("State:\tZ (zombie)\nThreads:\t1\n")
    elif kind == "other user":  # PostgreSQL with agent isolation on
        uid = os.getuid() + 1
        (target / "status").write_text(f"Name:\tpostgres\nUid:\t{uid} {uid} {uid} {uid}\n")
    (proc / "net").symlink_to("/proc/net")
    original = Path.read_bytes

    def read_bytes(path):
        if path == target / "environ":
            raise PermissionError("uninspectable")
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    booted = time.time() - time.clock_gettime(time.CLOCK_BOOTTIME)
    root = tmp_path / "temp"
    (root / "entry").mkdir(parents=True)

    def started(offset):
        ticks = int((time.time() + offset - booted) * os.sysconf("SC_CLK_TCK"))
        (target / "stat").write_text(f"123 (python) S {' '.join(['0'] * 18)} {ticks} 0")

    receipted = stale(root)
    unknown = kind in ("peer", "root")
    started(-3600)
    assert sweep_all(root, proc=proc) == harmless + (not unknown)
    started(+3600)
    assert sweep_all(root, proc=proc) == (not harmless)
    assert receipted.exists() == unknown  # the receipt's own rule still fails closed


def test_unmarked_entries_keep_outside_repositories_and_other_owners(tmp_path, monkeypatch, caplog):
    root = tmp_path / "temp"
    root.mkdir()
    repo = repository(tmp_path / "repo")
    for name in ("one", "two"):
        git(repo, "worktree", "add", "-q", "--detach", str(root / name))
    assert sweep_all(root) == 0
    assert (root / "one/.git").is_file() and (root / "two/.git").is_file()
    # Agents leave thousands: one line per reason, not per folder.
    assert sum("was not removed" in message for message in caplog.messages) == 1
    (root / "file").touch()
    uid = os.getuid()
    monkeypatch.setattr(reaper.os, "getuid", lambda: uid + 1)
    assert sweep_all(root) == 0
    assert (root / "file").exists()


@pytest.mark.parametrize("locked", [False, True])
def test_receipt_of_a_live_owner_outranks_the_day(tmp_path, locked):
    root = tmp_path / "temp"
    root.mkdir()
    with temp_scratch.scratch_directory(PREFIXES[2], root=root) as directory:
        if locked:  # hides the receipt until the check opens the folder
            Path(directory).chmod(0)
        assert sweep_all(root) == 0
        assert sweep_all(root) == 0
        assert Path(directory).is_dir()


def test_interrupted_unmarked_deletion_is_finished(tmp_path, monkeypatch):
    root = tmp_path / "temp"
    repository(root / "clone")
    remove = temp_scratch.remove_scratch

    def cut_off(path, **kwargs):
        (path / ".git/config").unlink()
        raise OSError(errno.EIO, "stopped here")

    monkeypatch.setattr(reaper, "remove_scratch", cut_off)
    assert sweep_all(root) == 0
    monkeypatch.setattr(reaper, "remove_scratch", remove)
    # Half a repository would stay for good under its own name.
    (rest,) = root.iterdir()
    assert rest.name == "clone.ai-shuffle.removed"
    shutil.copytree(rest / ".git", root / "user.removed")
    assert sweep_all(root) == 1
    assert [path.name for path in root.iterdir()] == ["user.removed"]


# What the image itself runs: its entrypoint's last line, with the container's (no) arguments for "$@".
IMAGE_SUPERVISOR = shlex.split(
    (Path(reaper.__file__).parents[2] / "entrypoint.sh").read_text().strip().splitlines()[-1])[1:-1]


@pytest.mark.parametrize("case, owned", [
    ("image", True), ("update", True), ("dump", False), ("preview", False), ("desktop", False), ("mounted", False),
    ("other folder", False)])
def test_only_a_docker_installs_own_app_owns_the_temp_directory(tmp_path, monkeypatch, case, owned):
    from app.core import owner_auth

    proc = tmp_path / "supervised"
    parent = proc / str(os.getppid())
    parent.mkdir(parents=True)
    (parent / "status").write_text("Name:\tpython3\n")
    args = {"preview": ["python", "-m", "app.preview", "run"], "dump": [*IMAGE_SUPERVISOR, "dump"],
            "update": ["/version/venv/bin/python", "/version/source/docker/container_runtime.py", "run"],
            }.get(case, IMAGE_SUPERVISOR)
    (parent / "cmdline").write_text("\0".join(args) + "\0")
    mounts = tmp_path / "mountinfo"
    mounts.write_text("1 0 0:1 / / rw - overlay overlay rw\n1 1 0:2 / /proc rw - proc proc rw\n"
                      + ("2 1 0:3 /tmp /tmp rw - tmpfs tmpfs rw\n" if case == "mounted" else ""))
    monkeypatch.setattr(temp_scratch, "MOUNTS", mounts)
    monkeypatch.setattr(owner_auth, "container_marker_present", lambda: case != "desktop")
    root = tmp_path if case == "other folder" else Path("/tmp")
    assert reaper._owns_temp(root, proc) is owned


def test_one_summary_line_per_round(monkeypatch, caplog):
    passes = iter([(3, True), (4, True), (0, False), (0, False)])

    def sweep(*, backlog):
        try:
            removed, backlog.more = next(passes)
        except StopIteration:
            raise asyncio.CancelledError from None
        return removed

    async def pause(seconds):
        pass

    monkeypatch.setattr(reaper, "sweep", sweep)
    monkeypatch.setattr(reaper.asyncio, "sleep", pause)
    caplog.set_level("INFO", logger=reaper.__name__)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(reaper.maintain_scratch())
    assert [message for message in caplog.messages if "Removed" in message] == [
        "Removed 7 stale entries from the temp directory"]

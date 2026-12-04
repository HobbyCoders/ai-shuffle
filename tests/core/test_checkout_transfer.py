import http.server
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil
import pytest
from app.core.checkout_transfer import export_checkout, import_checkout, fingerprint, remote_identity, _remote_key


def git(path, *args):
    return subprocess.check_output(["git", *args], cwd=path)


@pytest.mark.parametrize("args", [("--version",), ("not-a-git-command",)])
def test_run_preserves_completed_process_output(tmp_path, args):
    from app.core.checkout_transfer import _run

    expected = subprocess.run(["git", *args], cwd=tmp_path, capture_output=True)
    actual = _run(tmp_path, *args)
    assert actual.args == expected.args
    assert actual.returncode == expected.returncode
    assert actual.stdout == expected.stdout
    assert actual.stderr == expected.stderr


def test_run_timeout_bounds_cleanup_even_if_tree_kill_fails(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from app.core import checkout_transfer as transfer

    proc = Mock(pid=12345)
    proc.wait.side_effect = subprocess.TimeoutExpired("git", 0.1)
    popen = Mock(return_value=proc)
    monkeypatch.setattr(transfer.subprocess, "Popen", popen)
    if os.name == "nt":
        kill_tree = Mock(side_effect=subprocess.TimeoutExpired("taskkill", 2))
        monkeypatch.setattr(transfer.subprocess, "run", kill_tree)
    else:
        kill_tree = Mock(side_effect=ProcessLookupError)
        monkeypatch.setattr(transfer.os, "killpg", kill_tree)

    with pytest.raises(ValueError, match="Git timed out during resume"):
        transfer._run(tmp_path, "ls-remote", timeout=0.1)
    assert [call.kwargs["timeout"] for call in proc.wait.call_args_list] == [0.1, 1]
    proc.kill.assert_called_once_with()
    proc.communicate.assert_not_called()
    assert popen.call_args.kwargs["stdout"] != subprocess.PIPE
    assert popen.call_args.kwargs["stderr"] != subprocess.PIPE
    if os.name == "nt":
        assert popen.call_args.kwargs["creationflags"] == subprocess.CREATE_NEW_PROCESS_GROUP
        assert kill_tree.call_args.args[0] == ["taskkill", "/T", "/F", "/PID", "12345"]
        assert kill_tree.call_args.kwargs["timeout"] == 2
        assert kill_tree.call_args.kwargs["stdout"] == subprocess.DEVNULL
        assert kill_tree.call_args.kwargs["stderr"] == subprocess.DEVNULL
    else:
        assert popen.call_args.kwargs["start_new_session"] is True
        kill_tree.assert_called_once_with(12345, transfer.signal.SIGKILL)


def test_default_branch_probe_kills_slow_credential_helper(repositories, tmp_path, monkeypatch):
    from app.core import checkout_transfer as transfer

    class Unauthorized(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="test"')
            self.end_headers()

        def log_message(self, *args):
            pass

    source, _ = repositories
    marker = tmp_path / "helper-started"
    helper = tmp_path / "slow-helper.py"
    helper.write_text(
        "import os, time\nfrom pathlib import Path\n"
        f"Path({str(marker)!r}).write_text(str(os.getpid()))\n"
        "time.sleep(10)\n"
    )
    git(source, "config", "credential.helper", "")
    git(source, "config", "--add", "credential.helper",
        f'!"{sys.executable.replace(os.sep, "/")}" "{helper.as_posix()}"')
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Unauthorized)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    real_run = transfer._run

    def short_probe(cwd, *args, **kwargs):
        if args == ("ls-remote", "--symref", "origin", "HEAD"):
            # Long enough for Git to start the Python helper on a slow machine
            # (1 s was not, on a hosted Windows runner); far below its 10 s sleep.
            kwargs["timeout"] = 3
        return real_run(cwd, *args, **kwargs)

    monkeypatch.setattr(transfer, "_run", short_probe)
    try:
        git(source, "remote", "set-url", "origin", f"http://127.0.0.1:{server.server_port}/repo.git")
        (source / "file.txt").write_text("local work\n")
        before = git(source, "rev-parse", "HEAD")
        status = git(source, "status", "--porcelain", "-uall")
        started = time.monotonic()
        with pytest.raises(ValueError, match="cannot establish origin's default branch"):
            export_checkout(source, "feature/only-on-worker")
        assert time.monotonic() - started < 8
        assert marker.exists(), "The real Git credential-helper path must run"
        helper_pid = int(marker.read_text())
        try:
            helper_process = psutil.Process(helper_pid)
            deadline = time.monotonic() + 3
            # SIGKILL delivery and orphan reaping can lag behind Git's exit.
            while helper_process.status() != psutil.STATUS_ZOMBIE and time.monotonic() < deadline:
                time.sleep(0.01)
            assert helper_process.status() == psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            pass  # The helper was reaped, possibly during a status read.
        assert git(source, "rev-parse", "HEAD") == before
        assert git(source, "status", "--porcelain", "-uall") == status
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        if marker.exists():
            try:
                psutil.Process(int(marker.read_text())).kill()
            except psutil.NoSuchProcess:
                pass


@pytest.fixture
def repositories(tmp_path):
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "--bare", str(remote))
    source = tmp_path / "source"
    git(tmp_path, "clone", str(remote), str(source))
    git(source, "checkout", "-b", "main")
    git(source, "config", "user.name", "Test")
    git(source, "config", "user.email", "test@example.com")
    (source / "file.txt").write_text("original\n")
    (source / ".gitignore").write_text("ignored/\n.env\n")
    git(source, "add", ".")
    git(source, "commit", "-m", "base")
    git(source, "push", "origin", "main")
    git(remote, "symbolic-ref", "HEAD", "refs/heads/main")
    target = tmp_path / "target"
    git(tmp_path, "clone", str(remote), str(target))
    git(target, "config", "user.name", "Test")
    git(target, "config", "user.email", "test@example.com")
    git(source, "checkout", "-b", "feature/only-on-worker")
    (source / "commit.txt").write_text("unpushed commit")
    git(source, "add", ".")
    git(source, "commit", "-m", "unpublished work")
    return source, target


def test_export_push_hook_does_not_inherit_worker_python_env(repositories, monkeypatch):
    source, target = repositories
    hook = source / ".git" / "hooks" / "pre-push"
    hook.write_text('#!/bin/sh\nif [ "${PYTHONPATH+x}${PYTHONHOME+x}${VIRTUAL_ENV+x}" ]; then\n'
                    '  echo "pre-push: worker Python env leaked" >&2; exit 1\nfi\n')
    hook.chmod(0o755)
    for name in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):
        monkeypatch.setenv(name, "worker-runtime")
    # Demonstrate the producing failure first, not just a scrubbed fixture.
    rejected = subprocess.run(["git", "push", "--dry-run", "origin", "HEAD"], cwd=source, capture_output=True)
    assert rejected.returncode != 0 and b"worker Python env leaked" in rejected.stderr
    (source / "new.txt").write_text("also exercise the app's commit path")
    state = export_checkout(source, "feature/only-on-worker", remote_identity(target))
    assert git(source, "ls-remote", "origin", "refs/heads/" + state["branch"]).decode().split()[0] == state["head"]


def test_git_service_commit_hook_drops_worker_python_env(repositories, monkeypatch):
    from app.core.git_service import GitService
    from fluid.tools.child_env import child_env_with_overlay

    source, _ = repositories
    hook = source / ".git" / "hooks" / "pre-commit"
    hook.write_text('#!/bin/sh\nif [ "${PYTHONPATH+x}${PYTHONHOME+x}${VIRTUAL_ENV+x}" ]; then exit 1; fi\n')
    hook.chmod(0o755)
    for name in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):
        monkeypatch.setenv(name, "worker-runtime")
    service = GitService()
    result = service._run_git(str(source), ["commit", "--allow-empty", "-m", "test hook"])
    assert result.returncode == 0, result.stderr
    # Explicit callers still have the option of handing over project settings.
    result = service._run_git(str(source), ["commit", "--allow-empty", "-m", "test hook"],
                              env=child_env_with_overlay({"PYTHONPATH": "deliberate-project-path"}))
    assert result.returncode != 0


@pytest.mark.parametrize("diagnostic", [
    "pre-push: local checks failed secret-sentinel",
    "FAILED: Inherited PYTHONPATH points outside this checkout. secret-sentinel",
    "FAILED: tests/core/test_example.py exited 1; secret-sentinel",
    "",  # Even a silent executable hook produces Git's final error line.
])
def test_export_local_pre_push_failure_has_actionable_private_message(repositories, diagnostic):
    source, _ = repositories
    hook = source / ".git" / "hooks" / "pre-push"
    hook.write_text('#!/bin/sh\necho "' + diagnostic + '" >&2\nexit 1\n')
    hook.chmod(0o755)
    with pytest.raises(ValueError) as raised:
        export_checkout(source, "feature/only-on-worker")
    message = str(raised.value)
    assert "This worker's pre-push hook stopped the push of feature/only-on-worker" in message
    assert "Run `git push` in that checkout" in message
    assert "ownership has not moved" in message
    assert "credentials" not in message and "secret-sentinel" not in message


@pytest.mark.parametrize("hooks_path", ["default", "relative", "absolute"])
def test_push_refused_uses_effective_executable_hook_path(repositories, tmp_path, hooks_path):
    from app.core.checkout_transfer import _push_refused

    source, _ = repositories
    directory = source / ".git" / ("hooks" if hooks_path == "default" else "custom-hooks")
    directory.mkdir(exist_ok=True)
    if hooks_path != "default":
        git(source, "config", "core.hooksPath", str(directory) if hooks_path == "absolute" else ".git/custom-hooks")
    hook = directory / "pre-push"
    stderr = b"FAILED: tests/core/test_example.py exited 1\nerror: failed to push some refs to 'private-url'\n"
    assert "pre-push hook" not in _push_refused(stderr, "fix/test", source)
    hook.write_text("#!/bin/sh\nexit 1\n")
    if os.name != "nt":  # Windows does not enforce POSIX executable bits.
        hook.chmod(0o644)
        assert "pre-push hook" not in _push_refused(stderr, "fix/test", source)
    hook.chmod(0o755)
    assert "This worker's pre-push hook" in _push_refused(stderr, "fix/test", source)


@pytest.mark.parametrize("stderr, expected", [
    (b"remote: Permission to acme/webhook-relay.git denied 403\n", "Origin refused"),
    (b"fatal: Authentication failed for 'https://example.com/git-hooks.git/'\n", "Origin refused"),
    (b"remote: pre-receive hook declined\n ! [remote rejected] fix/test -> fix/test (hook declined)\n", "Origin refused"),
    (b" ! [rejected] fix/test -> fix/test (non-fast-forward)\n", "changed meanwhile"),
    (b"remote: server temporarily unavailable\n", "Could not update"),
    (b"fatal: unable to access 'https://example.com/git-hooks.git/'\n", "Could not update"),
    (b" ! [remote rejected] fix/test -> fix/test (server unavailable)\n", "Could not update"),
])
def test_push_refused_does_not_confuse_server_or_credentials_with_local_hook(repositories, stderr, expected):
    from app.core.checkout_transfer import _push_refused

    source, _ = repositories
    hook = source / ".git" / "hooks" / "pre-push"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    message = _push_refused(stderr + b"error: failed to push some refs to 'private-url'\n", "fix/test", source)
    assert expected in message
    assert "pre-push hook" not in message
    assert "private-url" not in message and "example.com" not in message


def test_push_refused_keeps_server_hook_declined_meaning():
    from app.core.checkout_transfer import _push_refused

    assert _push_refused(b"remote: pre-push hook declined", "fix/test") == (
        "Origin refused fix/test. Check this worker's Git credentials and push rights for origin.")


def test_round_trip_commits_pushes_and_fetches_all_nonignored_work(repositories, tmp_path):
    source, target = repositories
    (source / "file.txt").write_text("staged\n")
    git(source, "add", ".")
    (source / "file.txt").write_text("unstaged\n")
    (source / "binary.bin").write_bytes(bytes(range(256)))
    (source / "commit.txt").unlink()
    (source / ".env").write_text("DO_NOT_TRANSFER=secret")
    (source / "ignored").mkdir()
    (source / "ignored" / "dependency").write_text("not transferred")
    state = export_checkout(source, "feature/only-on-worker", remote_identity(target))
    assert "bundle" not in state
    assert len(str(state)) < 1000
    destination = tmp_path / "resumed"
    assert import_checkout(target, destination, state) == str(destination)
    assert fingerprint(source) == fingerprint(destination) == state["head"]
    assert git(destination, "rev-parse", "--abbrev-ref", "@{upstream}").strip() == b"origin/feature/only-on-worker"
    assert import_checkout(target, destination, state) == str(destination)
    assert not git(source, "status", "--porcelain", "-uall")
    assert not git(destination, "status", "--porcelain", "-uall")
    assert (destination / "file.txt").read_text() == "unstaged\n"
    assert not (destination / "commit.txt").exists()
    assert not (destination / ".env").exists()
    assert not (destination / "ignored").exists()
    assert (destination / "binary.bin").read_bytes() == bytes(range(256))
    assert git(source, "ls-remote", "origin", "refs/heads/feature/only-on-worker").decode().split()[0] == state["head"]


def test_existing_unregistered_destination_is_untouched(repositories, tmp_path):
    source, target = repositories
    destination = tmp_path / "resumed"
    destination.mkdir()
    marker = destination / "local-work.txt"
    marker.write_text("keep me")
    state = export_checkout(source, "feature/only-on-worker")
    with pytest.raises(ValueError, match="already exists"):
        import_checkout(target, destination, state)
    assert marker.read_text() == "keep me"


def test_clean_existing_branch_fast_forwards_in_its_registered_worktree(repositories, tmp_path):
    source, target = repositories
    first = export_checkout(source, "feature/only-on-worker")
    destination = tmp_path / "existing"
    import_checkout(target, destination, first)
    (source / "new.txt").write_text("next change")
    second = export_checkout(source, "feature/only-on-worker")
    assert import_checkout(target, tmp_path / "different", second) == str(destination)
    assert fingerprint(destination) == second["head"]
    assert (destination / "new.txt").read_text() == "next change"


@pytest.mark.parametrize("kind", ["dirty", "ahead", "divergent"])
def test_local_work_is_never_overwritten(repositories, tmp_path, kind):
    source, target = repositories
    state = export_checkout(source, "feature/only-on-worker")
    destination = tmp_path / "resumed"
    import_checkout(target, destination, state)
    (destination / "mine.txt").write_text("keep mine")
    if kind != "dirty":
        git(destination, "add", ".")
        git(destination, "commit", "-m", "local work")
    if kind == "divergent":
        (source / "theirs.txt").write_text("remote work")
        state = export_checkout(source, "feature/only-on-worker")
    before = git(destination, "rev-parse", "HEAD")
    with pytest.raises(ValueError):
        import_checkout(target, destination, state)
    assert (destination / "mine.txt").read_text() == "keep mine"
    assert git(destination, "rev-parse", "HEAD") == before


def test_remote_mismatch_refuses_before_commit(repositories):
    source, target = repositories
    (source / "new.txt").write_text("private work")
    before = git(source, "rev-parse", "HEAD")
    with pytest.raises(ValueError, match="different repositories") as raised:
        export_checkout(source, "feature/only-on-worker", "wrong")
    message = str(raised.value)
    assert "Both workers' checkouts must use the same repository as origin" in message
    assert "`git remote rename`" in message and "`git remote set-url`" in message
    assert str(source) not in message and str(target) not in message
    assert git(source, "rev-parse", "HEAD") == before
    assert git(source, "status", "--porcelain")


def test_import_remote_mismatch_has_repair_guidance(repositories, tmp_path):
    source, target = repositories
    state = export_checkout(source, "feature/only-on-worker")
    state["remote"] = "different-repository"
    with pytest.raises(ValueError, match="different repositories") as raised:
        import_checkout(target, tmp_path / "resumed", state)
    message = str(raised.value)
    assert "Both workers' checkouts must use the same repository as origin" in message
    assert "`git remote rename`" in message and "`git remote set-url`" in message
    assert not (tmp_path / "resumed").exists()


def test_push_rejection_keeps_local_commit_without_force(repositories):
    source, target = repositories
    state = export_checkout(source, "feature/only-on-worker")
    git(target, "fetch", "origin")
    git(target, "checkout", "-b", "feature/only-on-worker", "origin/feature/only-on-worker")
    (target / "theirs").write_text("other commit")
    git(target, "add", ".")
    git(target, "commit", "-m", "other commit")
    git(target, "push", "origin", "HEAD")
    remote_head = git(target, "rev-parse", "HEAD").decode().strip()
    (source / "mine").write_text("my change")
    with pytest.raises(ValueError) as raised:
        export_checkout(source, "feature/only-on-worker")
    # Names what is unpublished on each side and how to resolve it.
    message = str(raised.value)
    assert f"Branch feature/only-on-worker in the owning worker's checkout {source} has 1 commit (newest: " in message
    assert "that is not on origin/feature/only-on-worker" in message
    assert "origin/feature/only-on-worker has 1 commit that it does not have" in message
    assert "Pull or rebase feature/only-on-worker" in message
    assert fingerprint(source) != state["head"]
    assert git(source, "ls-remote", "origin", "refs/heads/feature/only-on-worker").decode().split()[0] == remote_head


def test_no_origin_and_unignored_credentials_are_rejected(repositories):
    source, _ = repositories
    (source / "secret.key").write_text("private")
    before = git(source, "rev-parse", "HEAD")
    with pytest.raises(ValueError, match="Credential"):
        export_checkout(source, "feature/only-on-worker")
    assert git(source, "rev-parse", "HEAD") == before
    git(source, "remote", "remove", "origin")
    with pytest.raises(ValueError):
        export_checkout(source, "feature/only-on-worker")


def test_ssh_https_remote_identity_does_not_include_credentials():
    assert _remote_key("git@github.com:Owner/repo.git") == _remote_key("https://token@github.com/owner/repo.git")
    assert _remote_key("https://git.example:8443/a.git") != _remote_key("https://git.example/a.git")


def test_old_bundle_protocol_and_changed_remote_branch_rejected(repositories, tmp_path):
    source, target = repositories
    state = export_checkout(source, "feature/only-on-worker")
    with pytest.raises(ValueError, match="Update both"):
        import_checkout(target, tmp_path / "resumed", {**state, "protocol": "old"})
    # Origin no longer contains the handed-off commit (force-moved elsewhere).
    git(source, "push", "--force", "origin", "main:refs/heads/feature/only-on-worker")
    with pytest.raises(ValueError, match="remote branch changed"):
        import_checkout(target, tmp_path / "resumed", state)
    assert not (tmp_path / "resumed").exists()


def test_existing_base_branch_is_reused(repositories, tmp_path):
    source, target = repositories
    git(source, "checkout", "main")
    _commit(source, "new-main.txt", "updated main")
    git(source, "push", "origin", "main")
    state = export_checkout(source, "main")
    assert import_checkout(target, tmp_path / "unused", state) == str(target)
    assert fingerprint(target) == state["head"]


def test_fast_forward_preserves_ignored_local_files(repositories, tmp_path):
    source, target = repositories
    state = export_checkout(source, "feature/only-on-worker")
    destination = tmp_path / "resumed"
    import_checkout(target, destination, state)
    (destination / "ignored").mkdir()
    (destination / "ignored" / "mine").write_text("local ignored content")
    (source / "ignored").mkdir()
    (source / "ignored" / "mine").write_text("now tracked remotely")
    git(source, "add", "-f", "ignored/mine")
    state = export_checkout(source, "feature/only-on-worker")
    with pytest.raises(ValueError, match="merge failed"):
        import_checkout(target, destination, state)
    assert (destination / "ignored" / "mine").read_text() == "local ignored content"


def _commit(path, name, content):
    target = path / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    git(path, "add", name)
    git(path, "commit", "-m", f"add {name}")


PUBLIC_PEM = "-----BEGIN PUBLIC KEY-----\nMFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE\n-----END PUBLIC KEY-----\n"
PRIVATE_PEM = "-----BEGIN PRIVATE KEY-----\nMIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEH\n-----END PRIVATE KEY-----\n"


def test_tracked_public_key_does_not_block_resume(tmp_path):
    from app.core.checkout_transfer import _preflight
    repo = tmp_path / "repo"
    git(tmp_path, "init", "-b", "main", str(repo))
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.com")
    _commit(repo, "ci/release-public-key.pem", PUBLIC_PEM)
    _commit(repo, "build/cert.pem", "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n")
    _preflight(repo)


@pytest.mark.parametrize("name,content", [
    ("deploy/server.pem", PRIVATE_PEM),
    ("id_ed25519.key", "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXk\n-----END OPENSSH PRIVATE KEY-----\n"),
    ("config/.env", "TOKEN=secret\n"),
])
def test_private_credentials_still_block_resume(tmp_path, name, content):
    from app.core.checkout_transfer import _preflight
    repo = tmp_path / "repo"
    git(tmp_path, "init", "-b", "main", str(repo))
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.com")
    _commit(repo, name, content)
    with pytest.raises(ValueError, match="Credential file"):
        _preflight(repo)


# ---------------------------------------------------------------------------
# Continue here must only refuse for work that exists nowhere on origin.
# ---------------------------------------------------------------------------

def _clone(tmp_path, name):
    path = tmp_path / name
    git(tmp_path, "clone", str(tmp_path / "remote.git"), str(path))
    git(path, "config", "user.name", "Test")
    git(path, "config", "user.email", "test@example.com")
    return path


def _head(path, ref="HEAD"):
    return git(path, "rev-parse", ref).decode().strip()


def _record_pushes(monkeypatch):
    import app.core.checkout_transfer as transfer
    pushes = []
    real = transfer.git

    def recording(cwd, *args):
        if args[0] == "push":
            pushes.append(args)
        return real(cwd, *args)

    monkeypatch.setattr(transfer, "git", recording)
    return pushes


@pytest.mark.parametrize("branch,origin_head", [("main", False), ("master", False), ("trunk", True)])
@pytest.mark.parametrize("change", ["untracked", "tracked", "staged", "scratch"])
def test_dirty_default_branch_refuses_without_committing_or_pushing(repositories, monkeypatch, branch, origin_head, change):
    # "scratch": files in the app's folders that the app has no record of writing.
    source, _ = repositories
    git(source, "checkout", "main")
    if branch != "main":
        git(source, "branch", "-m", branch)
        git(source, "push", "origin", branch)
    git(source.parent / "remote.git", "symbolic-ref", "HEAD", "refs/heads/" + branch)
    if origin_head:
        git(source, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/" + branch)
    name = "other-session.txt" if change == "untracked" else "file.txt"
    if change == "scratch":
        (source / "mockups").mkdir()
        (source / "uploads").mkdir()
        name = "mockups/owner.txt"
        (source / "uploads" / "owner.txt").write_text("owner upload")
    (source / name).write_text("owner work")
    if change == "staged":
        git(source, "add", name)
    before = git(source, "rev-parse", "HEAD")
    status = git(source, "status", "--porcelain", "-uall")
    remote_refs = git(source, "ls-remote", "origin")
    pushes = _record_pushes(monkeypatch)
    with pytest.raises(ValueError, match=f"default branch {branch} with local changes.*task branch.*Ownership has not moved"):
        export_checkout(source, branch)
    assert git(source, "rev-parse", "HEAD") == before
    assert git(source, "status", "--porcelain", "-uall") == status
    assert git(source, "ls-remote", "origin") == remote_refs
    assert pushes == []


@pytest.mark.parametrize("cached_head", [None, "main"])
def test_actual_default_branch_refuses_with_missing_or_stale_origin_head(repositories, monkeypatch, cached_head):
    source, _ = repositories
    git(source, "checkout", "main")
    git(source, "branch", "-m", "trunk")
    git(source, "push", "origin", "trunk")
    git(source.parent / "remote.git", "symbolic-ref", "HEAD", "refs/heads/trunk")
    if cached_head is None:
        git(source, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
        git(source, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
    else:
        git(source, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/" + cached_head)
    (source / "other-session.txt").write_text("unrelated owner work")
    before = git(source, "rev-parse", "HEAD")
    status = git(source, "status", "--porcelain", "-uall")
    remote_refs = git(source, "ls-remote", "origin")
    pushes = _record_pushes(monkeypatch)
    with pytest.raises(ValueError, match="default branch trunk with local changes"):
        export_checkout(source, "trunk")
    assert git(source, "rev-parse", "HEAD") == before
    assert git(source, "status", "--porcelain", "-uall") == status
    assert git(source, "ls-remote", "origin") == remote_refs
    assert pushes == []


@pytest.mark.parametrize("failure", ["missing_symref", "unavailable", "timeout"])
def test_unknown_remote_default_refuses_before_staging(repositories, monkeypatch, failure):
    from app.core import checkout_transfer as transfer

    source, _ = repositories
    (source / "other-session.txt").write_text("unrelated owner work")
    before = git(source, "rev-parse", "HEAD")
    status = git(source, "status", "--porcelain", "-uall")
    remote_refs = git(source, "ls-remote", "origin")
    real_run = transfer._run

    def unavailable(cwd, *args, **kwargs):
        if args == ("ls-remote", "--symref", "origin", "HEAD"):
            assert 0 < kwargs["timeout"] <= 30
            if failure == "timeout":
                raise ValueError("Git timed out during resume.")
            return subprocess.CompletedProcess(["git", *args], 1 if failure == "unavailable" else 0,
                                               stdout=b"abc123\tHEAD\n", stderr=b"")
        return real_run(cwd, *args, **kwargs)

    monkeypatch.setattr(transfer, "_run", unavailable)
    pushes = _record_pushes(monkeypatch)
    with pytest.raises(ValueError, match="cannot establish origin's default branch.*Ownership has not moved"):
        export_checkout(source, "feature/only-on-worker")
    assert git(source, "rev-parse", "HEAD") == before
    assert git(source, "status", "--porcelain", "-uall") == status
    assert git(source, "ls-remote", "origin") == remote_refs
    assert pushes == []


@pytest.mark.parametrize("folder", ["mockups", "uploads"])
def test_task_handoff_saves_tracked_scratch_directory_changes(repositories, tmp_path, folder):
    source, target = repositories
    (source / folder).mkdir()
    (source / folder / "tracked.txt").write_text("original")
    git(source, "add", folder)
    git(source, "commit", "-m", "tracked project file")
    git(source, "push", "origin", "feature/only-on-worker")
    (source / folder / "tracked.txt").write_text("modified")
    (source / folder / "owner.txt").write_text("untracked scratch")
    state = export_checkout(source, "feature/only-on-worker")
    destination = tmp_path / "resumed"
    import_checkout(target, destination, state)
    assert (destination / folder / "tracked.txt").read_text() == "modified"
    assert not (destination / folder / "owner.txt").exists()
    assert git(source, "status", "--porcelain", "-uall").decode().splitlines() == [
        f"?? {folder}/owner.txt",
    ]
    assert fingerprint(source) == fingerprint(destination) == state["head"]


def test_nothing_staged_does_not_attempt_empty_commit(repositories, monkeypatch):
    from app.core import checkout_transfer as transfer

    source, _ = repositories
    (source / "file.txt").write_text("temporary edit")
    before = git(source, "rev-parse", "HEAD").decode().strip()
    real_git = transfer.git
    commits = []

    def recording(cwd, *args):
        if args[0] == "add":
            # The edit disappeared after status was read but before staging.
            (source / "file.txt").write_text("original\n")
        if args[0] == "commit":
            commits.append(args)
        return real_git(cwd, *args)

    monkeypatch.setattr(transfer, "git", recording)
    state = export_checkout(source, "feature/only-on-worker")
    assert state["head"] == before
    assert commits == []
    assert not git(source, "status", "--porcelain")


def test_detached_head_refusal_is_specific_and_does_not_stage(repositories, monkeypatch):
    source, _ = repositories
    git(source, "checkout", "--detach")
    (source / "other-session.txt").write_text("unrelated owner work")
    before = git(source, "rev-parse", "HEAD")
    status = git(source, "status", "--porcelain", "-uall")
    pushes = _record_pushes(monkeypatch)
    with pytest.raises(ValueError, match="detached HEAD.*task branch.*Ownership has not moved"):
        export_checkout(source, "feature/only-on-worker")
    assert git(source, "rev-parse", "HEAD") == before
    assert git(source, "status", "--porcelain", "-uall") == status
    assert pushes == []


@pytest.mark.parametrize("remote_exists", [True, False])
def test_clean_default_branch_with_unpublished_commits_never_pushes(repositories, monkeypatch, remote_exists):
    source, _ = repositories
    git(source, "checkout", "main")
    branch = "main" if remote_exists else "trunk"
    if not remote_exists:
        git(source, "branch", "-m", branch)
        git(source, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/" + branch)
    _commit(source, "local.txt", "local commit")
    before = git(source, "rev-parse", "HEAD")
    remote_refs = git(source, "ls-remote", "origin")
    pushes = _record_pushes(monkeypatch)
    with pytest.raises(ValueError, match=f"Default branch {branch}.*not on origin/{branch}.*task branch.*Ownership has not moved"):
        export_checkout(source, branch)
    assert git(source, "rev-parse", "HEAD") == before
    assert git(source, "ls-remote", "origin") == remote_refs
    assert pushes == []


@pytest.mark.parametrize("real_change", [True, False])
def test_task_handoff_leaves_root_owner_scratch_untracked(repositories, tmp_path, real_change):
    source, target = repositories
    for folder in ("mockups", "uploads"):
        (source / folder).mkdir()
        (source / folder / "owner.txt").write_text("owner scratch")
    if real_change:
        (source / "file.txt").write_text("real change")
        # Only root scratch is excluded, not similarly named project folders.
        (source / "src" / "mockups").mkdir(parents=True)
        (source / "src" / "mockups" / "fixture.txt").write_text("real fixture")
    before = git(source, "rev-parse", "HEAD").decode().strip()
    state = export_checkout(source, "feature/only-on-worker")
    assert (state["head"] != before) == real_change
    assert git(source, "status", "--porcelain", "-uall").decode().splitlines() == [
        "?? mockups/owner.txt", "?? uploads/owner.txt",
    ]
    assert git(source, "ls-tree", "-r", "--name-only", "HEAD", "mockups", "uploads") == b""
    destination = tmp_path / "resumed"
    import_checkout(target, destination, state)
    assert fingerprint(source) == fingerprint(destination) == state["head"]
    if real_change:
        assert git(source, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").decode().splitlines() == [
            "file.txt", "src/mockups/fixture.txt",
        ]
        assert (destination / "file.txt").read_text() == "real change"
    for folder in ("mockups", "uploads"):
        assert (source / folder / "owner.txt").read_text() == "owner scratch"
        assert not (destination / folder).exists()


def test_owner_scratch_does_not_bypass_credential_preflight(repositories):
    source, _ = repositories
    (source / "uploads").mkdir()
    (source / "uploads" / "secret.key").write_text(PRIVATE_PEM)
    before = git(source, "rev-parse", "HEAD")
    with pytest.raises(ValueError, match="Credential file uploads/secret.key"):
        export_checkout(source, "feature/only-on-worker")
    assert git(source, "rev-parse", "HEAD") == before


def test_clean_main_in_sync_with_origin_resumes_without_pushing(repositories, tmp_path, monkeypatch):
    """The reported case: a base-checkout session on a clean main that matches origin/main."""
    source, target = repositories
    git(source, "checkout", "main")
    other = _clone(tmp_path, "other")
    _commit(other, "merged.txt", "a merged pull request")
    git(other, "push", "origin", "main")
    git(source, "pull", "--ff-only", "origin", "main")
    pushes = _record_pushes(monkeypatch)
    state = export_checkout(source, "main", remote_identity(target))
    assert pushes == []
    assert state["head"] == _head(source) == _head(other)
    # The receiving base checkout is clean and behind: it fast-forwards.
    assert import_checkout(target, tmp_path / "unused", state) == str(target)
    assert fingerprint(target) == state["head"]


def test_clean_owner_behind_origin_has_nothing_to_publish(repositories, tmp_path, monkeypatch):
    """Origin moved on after the owner's last pull. Before the fix the push was
    rejected as non-fast-forward and the move refused, though nothing was unpublished."""
    source, target = repositories
    git(source, "checkout", "main")
    head = _head(source)
    other = _clone(tmp_path, "other")
    _commit(other, "later.txt", "pushed from elsewhere")
    git(other, "push", "origin", "main")
    pushes = _record_pushes(monkeypatch)
    state = export_checkout(source, "main")
    assert pushes == []
    assert state["head"] == head
    assert _head(source, "refs/remotes/origin/main") == _head(other)
    assert import_checkout(target, tmp_path / "unused", state) == str(target)
    assert fingerprint(target) == head


def test_pushed_branch_in_sync_with_upstream_resumes(repositories, tmp_path, monkeypatch):
    source, target = repositories
    git(source, "push", "-u", "origin", "feature/only-on-worker")
    destination = tmp_path / "resumed"
    first = export_checkout(source, "feature/only-on-worker")
    import_checkout(target, destination, first)
    pushes = _record_pushes(monkeypatch)
    again = export_checkout(source, "feature/only-on-worker")
    assert pushes == [] and again["head"] == first["head"]
    assert import_checkout(target, tmp_path / "other", again) == str(destination)
    assert fingerprint(destination) == again["head"]


@pytest.mark.parametrize("checked_out", [True, False])
def test_receiver_commits_already_published_upstream_do_not_block(repositories, tmp_path, checked_out):
    """The receiver's main is ahead of the owner's head, but only with commits
    origin already has. Before the fix: 'changed during resume' (checked out)
    or 'merge-base failed' (not checked out)."""
    source, target = repositories
    git(source, "checkout", "main")
    other = _clone(tmp_path, "other")
    _commit(other, "later.txt", "pushed from elsewhere")
    git(other, "push", "origin", "main")
    git(target, "pull", "--ff-only", "origin", "main")
    if not checked_out:
        git(target, "checkout", "-b", "elsewhere")
    state = export_checkout(source, "main")
    destination = tmp_path / "unused"
    cwd = import_checkout(target, destination, state)
    assert cwd == str(target if checked_out else destination)
    assert fingerprint(cwd) == state["head"]


@pytest.mark.parametrize("checked_out", [True, False])
def test_receiver_branch_squash_merged_upstream_does_not_block(repositories, tmp_path, checked_out):
    """The receiver committed on main; that work then reached origin/main
    through a squash merge, so its own commit is not an ancestor of origin."""
    source, target = repositories
    _commit(target, "fix.txt", "fixed on the receiver")
    other = _clone(tmp_path, "other")
    (other / "fix.txt").write_text("fixed on the receiver")
    (other / "review.txt").write_text("review follow-up")
    git(other, "add", ".")
    git(other, "commit", "-m", "Squash-merge the fix (#1)")
    git(other, "push", "origin", "main")
    git(source, "checkout", "main")
    git(source, "pull", "--ff-only", "origin", "main")
    if not checked_out:
        git(target, "checkout", "-b", "elsewhere")
    state = export_checkout(source, "main")
    destination = tmp_path / "unused"
    cwd = import_checkout(target, destination, state)
    assert cwd == str(target if checked_out else destination)
    assert fingerprint(cwd) == state["head"]
    assert git(target, "rev-parse", "refs/heads/main").decode().strip() == state["head"]


def test_receiver_rebased_branch_does_not_block(repositories, tmp_path):
    """Origin's branch was rebased and force-pushed; the receiver's stale copy
    holds only patch-equivalent commits and a stale remote-tracking ref."""
    source, target = repositories
    git(source, "push", "origin", "feature/only-on-worker")
    destination = tmp_path / "resumed"
    import_checkout(target, destination, export_checkout(source, "feature/only-on-worker"))
    git(source, "checkout", "main")
    _commit(source, "base-update.txt", "main moved")
    git(source, "push", "origin", "main")
    git(source, "checkout", "feature/only-on-worker")
    git(source, "rebase", "main")
    git(source, "push", "--force", "origin", "feature/only-on-worker")
    state = export_checkout(source, "feature/only-on-worker")
    assert import_checkout(target, tmp_path / "other", state) == str(destination)
    assert fingerprint(destination) == state["head"]


def test_receiver_uncommitted_change_refuses_and_names_it(repositories, tmp_path):
    source, target = repositories
    git(source, "checkout", "main")
    _commit(source, "owner.txt", "owner work")
    git(source, "push", "origin", "main")
    state = export_checkout(source, "main")
    (target / "file.txt").write_text("receiver edit")
    (target / "scratch.txt").write_text("receiver scratch")
    with pytest.raises(ValueError) as raised:
        import_checkout(target, tmp_path / "unused", state)
    message = str(raised.value)
    assert message.startswith("The receiving checkout has local changes:")
    assert f"the receiving worker's checkout {target} on branch main has 1 modified file and 1 untracked file" in message
    assert "file.txt" in message and "scratch.txt" in message
    assert "Commit and push, stash or discard them" in message
    assert (target / "file.txt").read_text() == "receiver edit"
    assert not (target / "owner.txt").exists()


@pytest.mark.parametrize("checked_out", [True, False])
def test_receiver_commit_ahead_of_upstream_refuses_and_names_it(repositories, tmp_path, checked_out):
    source, target = repositories
    _commit(target, "mine.txt", "only on the receiver")
    mine = _head(target)
    if not checked_out:
        git(target, "checkout", "-b", "elsewhere")
    git(source, "checkout", "main")
    _commit(source, "owner.txt", "owner work")
    git(source, "push", "origin", "main")
    state = export_checkout(source, "main")
    with pytest.raises(ValueError) as raised:
        import_checkout(target, tmp_path / "unused", state)
    message = str(raised.value)
    where = f"checkout {target}" if checked_out else f"repository {target}"
    assert f"Branch main in the receiving worker's {where} has 1 commit (newest: {mine[:7]}" in message
    assert "add mine.txt) that is not on origin" in message
    assert "Push them from that worker" in message
    assert _head(target, "refs/heads/main") == mine
    assert not (tmp_path / "unused").exists()


# --- State that is not work: line endings and the app's own folders ---------


def _no_autocrlf(*paths):
    # The comparison must not depend on the machine's global Git settings.
    for path in paths:
        git(path, "config", "core.autocrlf", "false")


def test_line_ending_only_change_on_default_branch_does_not_block(repositories, tmp_path, monkeypatch):
    """A main checkout whose only change is CRLF line endings moves (session audit F5)."""
    source, target = repositories
    git(source, "checkout", "main")
    _no_autocrlf(source, target)
    (source / "file.txt").write_bytes(b"original\r\n")
    assert git(source, "status", "--porcelain").decode().split() == ["M", "file.txt"]
    pushes = _record_pushes(monkeypatch)
    state = export_checkout(source, "main", remote_identity(target))
    assert pushes == []
    assert state["head"] == _head(source, "origin/main")
    # The file stays as it was on this worker: nothing is committed or reset.
    assert (source / "file.txt").read_bytes() == b"original\r\n"
    assert import_checkout(target, tmp_path / "unused", state) == str(target)


@pytest.mark.parametrize("change", ["final_newline", "content", "binary", "staged", "mode"])
def test_change_beyond_line_endings_on_default_branch_still_refuses(repositories, monkeypatch, change):
    source, _ = repositories
    git(source, "checkout", "main")
    _no_autocrlf(source)
    if change == "binary":
        _commit(source, "data.bin", "a\0b\n")
        git(source, "push", "origin", "main")
        (source / "data.bin").write_bytes(b"a\0b\r\n")
        name = "data.bin"
    elif change == "mode":
        if os.name == "nt":
            pytest.skip("Windows checkouts do not track the executable bit")
        (source / "file.txt").chmod(0o755)
        name = "file.txt"
    else:
        body = {"final_newline": b"original", "content": b"changed\r\n", "staged": b"original\r\n"}[change]
        (source / "file.txt").write_bytes(body)
        if change == "staged":
            git(source, "add", "file.txt")
        name = "file.txt"
    pushes = _record_pushes(monkeypatch)
    with pytest.raises(ValueError, match=f"default branch main with local changes \\({name}\\).*task branch"):
        export_checkout(source, "main")
    assert pushes == []


def _delivered(checkout, name, data=b"attachment"):
    """The app delivers a chat attachment into ``checkout`` the way a turn does."""
    from app.core.upload_transfer import materialize_blobs_for_turn
    from app.db import upload_blobs

    source = "/composer/" + name
    blob = upload_blobs.create_blob(None, None, source, name, len(data), data)
    return Path(materialize_blobs_for_turn([blob], str(checkout))[source])


def test_delivered_uploads_on_default_branch_do_not_block_and_stay(repositories, tmp_path, monkeypatch):
    """Chat attachments the app delivered stay on this worker without blocking."""
    from app.core.checkout_transfer import owner_scratch

    source, target = repositories
    git(source, "checkout", "main")
    delivered = _delivered(source, "photo.png")
    pushes = _record_pushes(monkeypatch)
    state = export_checkout(source, "main", remote_identity(target))
    assert pushes == []
    assert delivered.read_bytes() == b"attachment"
    assert owner_scratch(source) == ["uploads/photo.png"]
    assert import_checkout(target, tmp_path / "unused", state) == str(target)
    assert not (target / "uploads").exists()


@pytest.mark.parametrize("kind", ["unrecorded", "resized", "mockup"])
def test_files_the_app_did_not_write_in_its_folders_still_refuse(repositories, monkeypatch, kind):
    """A folder name proves nothing: a fixture the owner put in uploads/ is work."""
    source, _ = repositories
    git(source, "checkout", "main")
    if kind == "resized":
        _delivered(source, "sample.json").write_text("edited after delivery")
        name = "uploads/sample.json"
    else:
        name = "uploads/sample.json" if kind == "unrecorded" else "mockups/page.html"
        (source / name).parent.mkdir()
        (source / name).write_text("owner work")
    pushes = _record_pushes(monkeypatch)
    with pytest.raises(ValueError, match=f"default branch main with local changes \\({name}\\)"):
        export_checkout(source, "main")
    assert pushes == []
    assert (source / name).exists()


def test_ignored_uploads_are_named_as_staying(repositories):
    """Git never lists an ignored attachment, but it stays behind too."""
    from app.core.checkout_transfer import owner_scratch

    source, _ = repositories
    (source / ".git" / "info" / "exclude").write_text("/uploads\n")
    _delivered(source, "a.png")
    (source / "mockups").mkdir()
    (source / "mockups" / "draft.html").write_text("draft")
    assert git(source, "status", "--porcelain", "-uall").decode().splitlines() == ["?? mockups/draft.html"]
    assert sorted(owner_scratch(source)) == ["mockups/draft.html", "uploads/a.png"]


def test_receiver_delivered_uploads_do_not_block_and_are_kept(repositories, tmp_path):
    """The receiving worker's earlier attachments do not block the move (session audit F5)."""
    source, target = repositories
    git(source, "checkout", "main")
    _commit(source, "owner.txt", "owner work")
    git(source, "push", "origin", "main")
    state = export_checkout(source, "main")
    first, second = _delivered(target, "earlier.png"), _delivered(target, "second.png")
    dest = import_checkout(target, tmp_path / "unused", state)
    assert dest == str(target)
    assert (target / "owner.txt").read_text() == "owner work"
    assert first.read_bytes() == second.read_bytes() == b"attachment"
    assert fingerprint(target) == state["head"]


def test_receiver_unrecorded_file_in_uploads_still_refuses(repositories, tmp_path):
    source, target = repositories
    git(source, "checkout", "main")
    _commit(source, "owner.txt", "owner work")
    git(source, "push", "origin", "main")
    state = export_checkout(source, "main")
    (target / "uploads").mkdir()
    (target / "uploads" / "fixture.json").write_text("receiver work")
    with pytest.raises(ValueError, match="has 1 untracked file \\(uploads/fixture.json\\)"):
        import_checkout(target, tmp_path / "unused", state)
    assert not (target / "owner.txt").exists()


def test_receiver_line_ending_only_change_does_not_block_and_is_kept(repositories, tmp_path):
    source, target = repositories
    git(source, "checkout", "main")
    _no_autocrlf(source, target)
    _commit(source, "owner.txt", "owner work")
    git(source, "push", "origin", "main")
    state = export_checkout(source, "main")
    (target / "file.txt").write_bytes(b"original\r\n")
    assert import_checkout(target, tmp_path / "unused", state) == str(target)
    assert (target / "owner.txt").read_text() == "owner work"
    assert (target / "file.txt").read_bytes() == b"original\r\n"
    assert fingerprint(target) == state["head"]


def test_receiver_line_ending_change_to_a_file_the_move_updates_refuses_and_names_it(repositories, tmp_path):
    source, target = repositories
    git(source, "checkout", "main")
    _no_autocrlf(source, target)
    _commit(source, "file.txt", "updated by the owner\n")
    git(source, "push", "origin", "main")
    state = export_checkout(source, "main")
    (target / "file.txt").write_bytes(b"original\r\n")
    with pytest.raises(ValueError, match="receiving checkout has local changes.*1 modified file \\(file.txt\\)"):
        import_checkout(target, tmp_path / "unused", state)
    assert (target / "file.txt").read_bytes() == b"original\r\n"


def test_receiver_real_change_still_refuses_beside_app_folders(repositories, tmp_path):
    source, target = repositories
    git(source, "checkout", "main")
    _commit(source, "owner.txt", "owner work")
    git(source, "push", "origin", "main")
    state = export_checkout(source, "main")
    _delivered(target, "earlier.png")
    (target / "notes.txt").write_text("receiver notes")
    with pytest.raises(ValueError) as raised:
        import_checkout(target, tmp_path / "unused", state)
    message = str(raised.value)
    assert "has 1 untracked file (notes.txt)" in message
    assert "earlier.png" not in message
    assert not (target / "owner.txt").exists()


def test_receiver_upload_the_move_would_overwrite_still_refuses(repositories, tmp_path):
    """An app folder file the incoming commits add is named, not overwritten."""
    source, target = repositories
    git(source, "checkout", "main")
    _commit(source, "uploads/shared.png", "committed upload")
    git(source, "push", "origin", "main")
    state = export_checkout(source, "main")
    # Even an attachment the app delivered: Git would refuse to overwrite it.
    _delivered(target, "shared.png", b"receiver's own upload")
    with pytest.raises(ValueError) as raised:
        import_checkout(target, tmp_path / "unused", state)
    assert "has 1 untracked file (uploads/shared.png)" in str(raised.value)
    assert (target / "uploads" / "shared.png").read_bytes() == b"receiver's own upload"


def test_many_line_ending_candidates_count_as_changes(repositories, monkeypatch):
    """Past the check's limit every candidate counts: refuse rather than guess."""
    import app.core.checkout_transfer as transfer

    source, _ = repositories
    git(source, "checkout", "main")
    _no_autocrlf(source)
    monkeypatch.setattr(transfer, "EOL_CHECK_LIMIT", 0)
    (source / "file.txt").write_bytes(b"original\r\n")
    with pytest.raises(ValueError, match="default branch main with local changes"):
        export_checkout(source, "main")

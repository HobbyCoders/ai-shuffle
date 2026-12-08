"""Git status reads stay out of the interpreter and scale with active checkouts (#436).

pygit2 held the GIL for a whole native ``status()``: one cold read per worktree
froze every thread in the app for minutes on a busy disk. Status is now a
``git`` subprocess the calling thread only waits on, with at most one read per
checkout in flight, a short cache invalidated by changes, and a stale or
"unknown" answer instead of an exception when git is slow or the checkout is
broken.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.core.git_cache import _git_cache
from app.core.git_service import GitService
from tests.git_repo_helpers import commit_file, git, hermetic_git_env, init_repo, write

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def svc(monkeypatch, tmp_path):
    hermetic_git_env(monkeypatch, tmp_path)
    _git_cache.invalidate_prefix("")
    return GitService()


@pytest.fixture
def repo(tmp_path, svc):
    return init_repo(tmp_path / "repo", {"a.txt": "a\n"})


def test_no_git_read_path_loads_pygit2():
    """The import graph of every git read path stays free of libgit2."""
    code = (
        "import sys\n"
        "import app.api.git, app.api.git_worktrees, app.api.git_owner\n"
        "import app.core.git_service, app.core.worktree_manager, app.core.git_activity\n"
        "assert 'pygit2' not in sys.modules, 'pygit2 imported'\n"
    )
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(REPO_ROOT), str(REPO_ROOT / "fluid")])}
    result = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, env=env,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr[-2000:]


def test_invalidation_bumps_the_generation_for_any_spelling_of_the_path(svc, tmp_path):
    path = tmp_path / "wt"
    before = svc.status_generation(str(path))
    svc.invalidate_status_cache(str(path) + os.sep)
    assert svc.status_generation(os.path.join(str(tmp_path), ".", "wt")) == before + 1


def test_timeout_serves_the_last_good_status_and_never_raises(svc, repo, monkeypatch, caplog):
    good = svc.get_status(str(repo))
    assert good["is_git_repo"] is True

    real_run = svc._run_git

    def hanging_status(cwd, args, timeout=30, **kwargs):
        if args and args[0] == "status":
            raise subprocess.TimeoutExpired(["git", *args], timeout)
        return real_run(cwd, args, timeout=timeout, **kwargs)

    monkeypatch.setattr(svc, "_run_git", hanging_status)
    # A turn just ended there: the cached status is no longer fresh, but it is
    # still the best answer while git does not respond.
    svc.invalidate_status_cache(str(repo))

    stale = svc.get_status(str(repo))

    assert stale == good
    assert svc.get_status_error(str(repo)) is None
    assert any("timed out" in r.getMessage() for r in caplog.records)


def test_timeout_with_nothing_recent_is_unknown_not_an_exception(svc, repo, monkeypatch):
    def hanging(cwd, args, timeout=30, **kwargs):
        raise subprocess.TimeoutExpired(["git", *args], timeout)

    monkeypatch.setattr(svc, "_run_git", hanging)
    svc.invalidate_status_cache(str(repo))

    status = svc.get_status(str(repo))

    assert status["is_git_repo"] is False
    assert "timed out" in svc.get_status_error(str(repo))


def test_base_comparison_follows_head_without_invalidation(svc, tmp_path, repo):
    """Ahead counts are cached per HEAD commit: a commit an agent makes from its
    own shell (which the app never hears about) shows on the next read."""
    git(repo, "checkout", "-q", "-b", "feature")
    svc.invalidate_status_cache(str(repo))
    assert svc._get_status_cli(str(repo))["ahead"] == 0
    commit_file(repo, "b.txt", "b\n", "feat: b")
    assert svc._get_status_cli(str(repo))["ahead"] == 1


def test_status_takes_no_optional_index_lock(svc, repo):
    """A background read must never hold index.lock while an agent commits.

    Plain ``git status`` would rewrite the index here to record the touched
    file's new stat data (an opportunistic refresh under index.lock).
    """
    os.utime(repo / "a.txt", (1, 1))  # same content, stat info differs from the index
    index = repo / ".git" / "index"
    before = index.read_bytes()
    svc.invalidate_status_cache(str(repo))

    status = svc.get_status(str(repo))

    assert status["is_clean"] is True
    assert index.read_bytes() == before


def test_untracked_directories_are_collapsed_and_expandable(svc, repo):
    write(repo / "tree" / "one.txt", "1\n")
    write(repo / "tree" / "nested" / "two.txt", "2\n")
    write(repo / "loose.txt", "x\n")
    svc.invalidate_status_cache(str(repo))

    untracked = svc.get_status(str(repo))["untracked"]

    assert sorted(untracked) == ["loose.txt", "tree/"]
    assert sorted(svc.expand_untracked_dirs(str(repo), untracked)) == [
        "loose.txt", "tree/nested/two.txt", "tree/one.txt",
    ]


def test_current_branch_from_files_matches_git(svc, repo, tmp_path, monkeypatch):
    """The busy-checkout guard reads every active session's branch per poll;
    reading HEAD from disk must agree with git in each layout it handles, and
    leave the rest (unborn, subfolder) to git."""
    calls = []
    real = svc._get_current_branch_cli
    monkeypatch.setattr(svc, "_get_current_branch_cli",
                        lambda path: calls.append(path) or real(path))

    assert svc.get_current_branch(str(repo)) == "main"
    git(repo, "checkout", "-q", "-b", "feat/x")
    git(repo, "pack-refs", "--all")  # the branch now lives only in packed-refs
    assert svc.get_current_branch(str(repo)) == "feat/x"
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", "-b", "wt-branch", str(linked))
    assert svc.get_current_branch(str(linked)) == "wt-branch"
    git(linked, "checkout", "-q", "--detach")
    assert svc.get_current_branch(str(linked)) is None
    assert calls == []

    (repo / "sub").mkdir()
    assert svc.get_current_branch(str(repo / "sub")) == "feat/x"  # git's own discovery
    unborn = init_repo(tmp_path / "unborn", commit=False)
    assert svc.get_current_branch(str(unborn)) is None
    assert calls == [str(repo / "sub"), str(unborn)]


def test_current_branch_from_git_is_the_branch_when_a_tag_shares_its_name(
        svc, repo, tmp_path, monkeypatch):
    """git's abbreviated HEAD is ``heads/<name>`` when a tag has the branch's
    name; the fallback (here, a subfolder) must still return ``<name>`` so a
    strict comparison with the bound branch matches."""
    calls = []
    real = svc._get_current_branch_cli
    monkeypatch.setattr(svc, "_get_current_branch_cli",
                        lambda path: calls.append(path) or real(path))
    git(repo, "checkout", "-q", "-b", "release")
    git(repo, "tag", "release")
    sub = repo / "sub"
    sub.mkdir()
    assert git(sub, "rev-parse", "--abbrev-ref", "HEAD").strip() == "heads/release"

    assert svc.get_current_branch(str(repo)) == "release"  # the root reads files
    assert calls == []
    assert svc.get_current_branch(str(sub)) == "release"
    git(repo, "checkout", "-q", "--detach")
    assert svc.get_current_branch(str(sub)) is None
    unborn = init_repo(tmp_path / "unborn", commit=False)
    (unborn / "sub").mkdir()
    assert svc.get_current_branch(str(unborn / "sub")) is None
    assert calls == [str(sub), str(sub), str(unborn / "sub")]

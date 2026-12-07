"""
Tests for the GET /git/pr-state endpoint (app/api/git_operations.py).

pr-state is the session-scoped PR-lifecycle read that drives the frontend
button state: which open PR (if any) has its head at the current branch of the
resolved checkout, plus GitHub's lazy ``mergeable`` verdict. Coverage:

* branch→PR matching and the no-match case,
* graceful degradation (not a repo, no GitHub remote, gh not authenticated),
* server-side TTL cache behavior: an expired answer is served at once while
  one background refresh per branch replaces it,
* failure-vs-empty (finding G2): a gh failure is reported as
  ``pr_lookup_failed`` and never cached as "no PR", and a previously known-good
  answer is re-served flagged ``stale`` instead of being replaced with null,
* worktree_id / session_id precedence reaching the checkout resolver.
"""

import sys
import threading
import time

import pytest
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch, MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.api.git_operations as gitops
from app.api.git_operations import router, require_auth
from app.core.github_service import GitHubCliError


def _expire(cache_key: str) -> None:
    """Age the cached entry out without waiting for the TTL."""
    entry = gitops._pr_state_cache.peek(cache_key)
    assert entry is not None
    entry.expires_at = time.monotonic() - 1


def _expire_all() -> None:
    for key in gitops._pr_state_cache.keys():
        _expire(key)


def _age(cache_key: str, seconds: float) -> None:
    """Make the cached entry look *seconds* old (and expired)."""
    entry = gitops._pr_state_cache.peek(cache_key)
    assert entry is not None
    entry.stored_at = time.monotonic() - seconds
    entry.expires_at = time.monotonic() - 1


def _drain_refreshes(timeout: float = 5.0) -> None:
    """Wait for background refreshes started by earlier requests to finish."""
    deadline = time.monotonic() + timeout
    while gitops._pr_state_refreshes:
        assert time.monotonic() < deadline, "pr-state refresh did not finish"
        time.sleep(0.01)


def _pr(number=7, url="https://github.com/o/r/pull/7", head="feat/x",
        title="Do a thing", draft=False, mergeable=True):
    return SimpleNamespace(
        number=number, url=url, head_branch=head, state="open",
        title=title, body="", author="me", created_at="t", updated_at="t",
        base_branch="main", head_repo="o/r", draft=draft, mergeable=mergeable,
    )


@pytest.fixture(autouse=True)
def _clear_pr_cache():
    gitops._pr_state_cache.clear()
    gitops._pr_state_failures.clear()
    gitops._pr_state_root_proofs.clear()
    yield
    _drain_refreshes()
    gitops._pr_state_cache.clear()
    gitops._pr_state_failures.clear()
    gitops._pr_state_root_proofs.clear()


@pytest.fixture
def mock_git_service():
    m = MagicMock()
    m.get_current_branch.return_value = "feat/x"
    return m


@pytest.fixture
def mock_github_service():
    m = MagicMock()
    m.get_repo_from_remote.return_value = "o/r"
    m.is_authenticated.return_value = True
    m.list_pulls.return_value = [_pr()]
    m.list_commit_pulls.return_value = []
    return m


@pytest.fixture
def pr_app():
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_auth] = lambda: "test-token"
    return app


@pytest.fixture
def pr_checkout(tmp_path, monkeypatch):
    from tests.git_repo_helpers import git, hermetic_git_env, init_repo, make_origin

    hermetic_git_env(monkeypatch, tmp_path)
    repo = init_repo(tmp_path / "repo")
    make_origin(tmp_path, repo)
    git(repo, "checkout", "-q", "-b", "feat/x", "origin/main")
    return repo


@pytest.fixture
def pr_client(pr_app, mock_git_service, mock_github_service, pr_checkout):
    with ExitStack() as stack:
        stack.enter_context(patch("app.api.git_owner.database.get_session", side_effect=lambda sid: {"id": sid, "project_id": "p1"}))
        stack.enter_context(patch.object(gitops, "git_service", mock_git_service))
        stack.enter_context(patch.object(gitops, "github_service", mock_github_service))
        stack.enter_context(patch.object(gitops, "check_project_access", MagicMock()))
        stack.enter_context(patch.object(gitops, "get_working_dir_async", AsyncMock(return_value=str(pr_checkout))))
        with TestClient(pr_app) as client:
            yield client


class TestMergedHead:
    SHA = "a" * 40

    def merged(self):
        pr = _pr()
        pr.state = "MERGED"
        pr.head_sha = self.SHA
        return pr

    def test_returns_original_head_from_branch_filtered_merged_lookup(self, pr_client, mock_github_service):
        mock_github_service.list_pulls.side_effect = [[], [self.merged()]]
        data = pr_client.get("/api/v1/projects/p1/git/pr-state").json()
        assert data["merged_head_sha"] == self.SHA
        assert data["open_pr"] is None
        assert data["pr_lookup_failed"] is False
        mock_github_service.list_pulls.assert_called_with("o/r", state="merged", head="feat/x", limit=1)


    def test_unmerged_branch_has_no_merged_head(self, pr_client, mock_github_service):
        mock_github_service.list_pulls.return_value = []
        data = pr_client.get("/api/v1/projects/p1/git/pr-state").json()
        assert data["merged_head_sha"] is None
        assert data["pr_lookup_failed"] is False


class TestPrStateEndpoint:
    def test_open_pr_matched_to_current_branch(self, pr_client):
        resp = pr_client.get("/api/v1/projects/p1/git/pr-state")
        assert resp.status_code == 200
        data = resp.json()
        assert data["current_branch"] == "feat/x"
        assert data["has_github"] is True
        assert data["open_pr"]["number"] == 7
        assert data["open_pr"]["mergeable"] is True

    def test_no_match_yields_null_pr_but_has_github(self, pr_client, mock_github_service):
        mock_github_service.list_pulls.return_value = [_pr(head="other-branch")]
        data = pr_client.get("/api/v1/projects/p1/git/pr-state").json()
        assert data["has_github"] is True
        assert data["open_pr"] is None

    def test_mergeable_unknown_passes_through_as_none(self, pr_client, mock_github_service):
        mock_github_service.list_pulls.return_value = [_pr(mergeable=None)]
        data = pr_client.get("/api/v1/projects/p1/git/pr-state").json()
        assert data["open_pr"]["mergeable"] is None

    def test_not_a_repo_degrades(self, pr_client, mock_git_service):
        mock_git_service.get_current_branch.return_value = None
        data = pr_client.get("/api/v1/projects/p1/git/pr-state").json()
        assert data == {
            "current_branch": None,
            "has_github": False,
            "open_pr": None,
            "merged_head_sha": None,
            "pr_lookup_failed": False,
            "stale": False,
            "provider": "github",
        }


    def test_gh_unauthenticated_degrades(self, pr_client, mock_github_service):
        mock_github_service.is_authenticated.return_value = False
        data = pr_client.get("/api/v1/projects/p1/git/pr-state").json()
        assert data["has_github"] is False

    def test_gh_failure_does_not_500(self, pr_client, mock_github_service):
        """A gh hiccup degrades to 'repo known, PR state unknown' — never a 500,
        and never cached (the next call retries)."""
        mock_github_service.list_pulls.side_effect = RuntimeError("gh exploded")
        resp = pr_client.get("/api/v1/projects/p1/git/pr-state")
        assert resp.status_code == 200
        data = resp.json()
        assert data["has_github"] is True
        assert data["open_pr"] is None
        # The load-bearing part of G2: "we could not ask" is reported as such,
        # so the client does not render it as "there is no PR".
        assert data["pr_lookup_failed"] is True
        assert data["stale"] is False
        assert not gitops._pr_state_cache  # failure not cached

    def test_gh_cli_error_is_flagged_not_swallowed(self, pr_client, mock_github_service):
        """The typed failure from github_service takes the same path."""
        mock_github_service.list_pulls.side_effect = GitHubCliError(
            "gh pr list failed", stderr="API rate limit exceeded"
        )
        data = pr_client.get("/api/v1/projects/p1/git/pr-state").json()
        assert data["pr_lookup_failed"] is True
        assert data["open_pr"] is None
        assert not gitops._pr_state_cache

    def test_scope_ids_reach_working_dir(self, pr_client):
        resp = pr_client.get(
            "/api/v1/projects/p1/git/pr-state?worktree_id=wt-1&session_id=ses-1"
        )
        assert resp.status_code == 200
        gitops.get_working_dir_async.assert_called_with("p1", "wt-1", "ses-1")


class TestPrStateCache:


    def test_expired_entry_is_served_then_refreshed_in_background(self, pr_client, mock_github_service):
        pr_client.get("/api/v1/projects/p1/git/pr-state")
        _expire_all()
        mock_github_service.list_pulls.return_value = []
        served = pr_client.get("/api/v1/projects/p1/git/pr-state").json()
        assert served["open_pr"]["number"] == 7  # last answer, without waiting on gh
        assert served["stale"] is False
        _drain_refreshes()
        data = pr_client.get("/api/v1/projects/p1/git/pr-state").json()
        assert data["open_pr"] is None
        assert data["stale"] is False
        assert data["pr_lookup_failed"] is False


    def test_failed_lookup_is_not_cached(self, pr_client, mock_github_service):
        """A degraded lookup must not poison the cache — next call retries."""
        mock_github_service.is_authenticated.return_value = False
        first = pr_client.get("/api/v1/projects/p1/git/pr-state").json()
        assert first["has_github"] is False
        assert not gitops._pr_state_cache  # nothing cached
        mock_github_service.is_authenticated.return_value = True
        second = pr_client.get("/api/v1/projects/p1/git/pr-state").json()
        assert second["has_github"] is True
        assert second["open_pr"]["number"] == 7


class TestStaleWhileRevalidate:
    """G2: a failed refresh serves the last known-good answer, flagged stale —
    it never replaces a real PR with ``open_pr: None`` (the Merge-PR → Create-PR
    → Merge-PR flip), and it never writes that negative answer to the cache."""

    @property
    def KEY(self):
        wd = gitops.get_working_dir_async.return_value
        return gitops._pr_state_cache_key(wd, "feat/x", gitops._checkout_identity(wd))

    def test_failed_refresh_serves_last_known_good_flagged_stale(
        self, pr_client, mock_github_service
    ):
        first = pr_client.get("/api/v1/projects/p1/git/pr-state").json()
        assert first["open_pr"]["number"] == 7

        _expire(self.KEY)
        mock_github_service.list_pulls.side_effect = GitHubCliError("gh is down")

        pr_client.get("/api/v1/projects/p1/git/pr-state")  # served; refresh fails
        _drain_refreshes()
        second = pr_client.get("/api/v1/projects/p1/git/pr-state").json()
        assert second["open_pr"]["number"] == 7      # NOT None
        assert second["stale"] is True
        assert second["pr_lookup_failed"] is True
        assert second["has_github"] is True


    def test_not_signed_in_keeps_the_old_answer_flagged_stale(self, pr_client, mock_github_service):
        """gh reports "not signed in", which a timed-out ``gh auth status``
        also looks like: the old PR is no longer served as current, but is
        kept, flagged stale, until the staleness limit."""
        assert pr_client.get("/api/v1/projects/p1/git/pr-state").json()["open_pr"]["number"] == 7
        _expire(self.KEY)
        mock_github_service.is_authenticated.return_value = False
        pr_client.get("/api/v1/projects/p1/git/pr-state")  # served; the refresh finds no sign-in
        _drain_refreshes()
        data = pr_client.get("/api/v1/projects/p1/git/pr-state").json()
        assert data["open_pr"]["number"] == 7
        assert data["stale"] is True
        assert data["pr_lookup_failed"] is True

        _age(self.KEY, gitops._PR_STATE_STALE_MAX_SECONDS + 1)
        data = pr_client.get("/api/v1/projects/p1/git/pr-state").json()
        assert data["has_github"] is False
        assert data["open_pr"] is None
        assert data["pr_lookup_failed"] is False

    def test_removed_remote_evicts_the_old_answer(self, pr_client, mock_github_service):
        """No remote any more is authoritative: polls stop serving the old PR."""
        assert pr_client.get("/api/v1/projects/p1/git/pr-state").json()["open_pr"]["number"] == 7
        _expire(self.KEY)
        mock_github_service.get_repo_from_remote.return_value = None
        pr_client.get("/api/v1/projects/p1/git/pr-state")  # served; the refresh finds no remote
        _drain_refreshes()
        assert gitops._pr_state_cache.peek(self.KEY) is None
        data = pr_client.get("/api/v1/projects/p1/git/pr-state").json()
        assert data["has_github"] is False
        assert data["open_pr"] is None

    def test_github_sign_in_or_out_through_the_app_drops_answers(self, pr_client):
        from app.api.auth import _invalidate_github_auth_caches

        pr_client.get("/api/v1/projects/p1/git/pr-state")
        assert gitops._pr_state_cache.peek(self.KEY) is not None
        _invalidate_github_auth_caches(False)  # what github_logout does on success
        assert gitops._pr_state_cache.peek(self.KEY) is None


class TestPrStateOffLoop:
    """G1: the pr-state poll must not run gh/git on the event loop.

    ``check_project_access`` runs inline in the handler, so the thread it sees
    IS the event-loop thread; every blocking gh call must be on another one.
    """

    def test_blocking_calls_run_in_worker_threads(
        self, pr_app, mock_git_service, mock_github_service
    ):
        import threading
        from contextlib import ExitStack
        from fastapi.testclient import TestClient

        threads = {}

        def _record(name, value):
            def _inner(*args, **kwargs):
                threads.setdefault(name, set()).add(threading.current_thread().ident)
                return value
            return _inner

        mock_github_service.get_repo_from_remote.side_effect = _record("remote", "o/r")
        mock_github_service.is_authenticated.side_effect = _record("auth", True)
        mock_github_service.list_pulls.side_effect = _record("list_pulls", [_pr()])

        with ExitStack() as stack:
            stack.enter_context(patch.object(gitops, "git_service", mock_git_service))
            stack.enter_context(patch.object(gitops, "github_service", mock_github_service))
            stack.enter_context(
                patch.object(
                    gitops,
                    "check_project_access",
                    MagicMock(side_effect=_record("loop", None)),
                )
            )
            stack.enter_context(
                patch.object(gitops, "get_working_dir_async", AsyncMock(return_value="/wd"))
            )
            with TestClient(pr_app) as client:
                assert client.get("/api/v1/projects/p1/git/pr-state").status_code == 200

        loop_thread = threads["loop"]
        assert len(loop_thread) == 1
        for name in ("remote", "auth", "list_pulls"):
            assert threads[name], f"{name} was never called"
            assert not (threads[name] & loop_thread), (
                f"{name} ran on the event-loop thread"
            )


class TestWarmLookupSkipsGitPool:
    """A warm poll for an unchanged checkout answers while every GitPool worker
    is busy with scans. A replaced, moved or deleted checkout goes back through
    git, so it waits for the pool, and never gets the cached success."""

    URL = "/api/v1/projects/p1/git/pr-state"
    SAFETY_S = 30  # hang guard, never a latency budget

    @staticmethod
    @contextmanager
    def _saturated_git_pool():
        """Every GitPool worker blocked, with more scans queued behind them."""
        from app.api import git_helpers

        pool = git_helpers._git_executor
        release = threading.Event()
        running = threading.Semaphore(0)

        def scan():
            running.release()
            release.wait()  # held until the test (or the finally below) releases it

        futures = [pool.submit(scan) for _ in range(pool._max_workers + 2)]
        try:
            for _ in range(pool._max_workers):
                assert running.acquire(timeout=TestWarmLookupSkipsGitPool.SAFETY_S)
            yield release
        finally:
            release.set()
            for future in futures:
                future.result(timeout=TestWarmLookupSkipsGitPool.SAFETY_S)

    @staticmethod
    @contextmanager
    def _git_pool_submissions():
        """An event set when the handler hands a job to the GitPool."""
        submitted = threading.Event()
        real_run_git = gitops.run_git

        async def run_git(fn, *args, **kwargs):
            submitted.set()
            return await real_run_git(fn, *args, **kwargs)

        with patch.object(gitops, "run_git", run_git):
            yield submitted

    @staticmethod
    def _get_in_thread(client, url):
        box = {}
        thread = threading.Thread(target=lambda: box.setdefault("resp", client.get(url)), daemon=True)
        thread.start()
        return thread, box

    def _poll_on_busy_pool(self, client):
        """One poll while every GitPool worker is busy. Returns the answer and
        whether the poll queued a GitPool job (it is answered only once the
        scans are released, so a queued poll is still running when seen)."""
        with self._git_pool_submissions() as submitted, self._saturated_git_pool() as release:
            thread, box = self._get_in_thread(client, self.URL)
            deadline = time.monotonic() + self.SAFETY_S
            while thread.is_alive() and not submitted.is_set():
                assert time.monotonic() < deadline, "pr-state poll hung"
                submitted.wait(0.01)
            queued = submitted.is_set()
            assert thread.is_alive() == queued
            release.set()
            thread.join(self.SAFETY_S)
            assert not thread.is_alive(), "pr-state poll hung"
        return box["resp"].json(), queued

    @staticmethod
    def _use_layout(pr_checkout, tmp_path, layout):
        """The checkout to poll, laid out as *layout*, on branch feat/x."""
        from tests.git_repo_helpers import git

        if layout == "linked-worktree":
            git(pr_checkout, "checkout", "-q", "-b", "other")
            worktree = tmp_path / "wt"
            git(pr_checkout, "worktree", "add", "-q", str(worktree), "feat/x")
            gitops.get_working_dir_async.return_value = str(worktree)
            return worktree
        if layout == "separate-git-dir":
            git(pr_checkout, "init", "-q", f"--separate-git-dir={tmp_path / 'meta'}")
            assert (pr_checkout / ".git").is_file()
        return pr_checkout

    @pytest.mark.parametrize("layout", ["clone", "linked-worktree", "separate-git-dir"])
    def test_warm_lookup_answers_while_the_pool_is_busy(
        self, pr_client, pr_checkout, tmp_path, mock_git_service, mock_github_service, layout,
    ):
        self._use_layout(pr_checkout, tmp_path, layout)
        first = pr_client.get(self.URL).json()  # git proves the root; the answer is cached
        assert first["open_pr"]["number"] == 7
        git_calls = (mock_git_service.get_current_branch.call_count, mock_git_service.is_git_repo.call_count)
        forge_calls = mock_github_service.list_pulls.call_count

        data, queued = self._poll_on_busy_pool(pr_client)
        assert not queued, "a warm pr-state poll waited for the GitPool"
        assert data["current_branch"] == "feat/x"
        assert data["open_pr"]["number"] == 7
        assert (mock_git_service.get_current_branch.call_count,
                mock_git_service.is_git_repo.call_count) == git_calls
        assert mock_github_service.list_pulls.call_count == forge_calls

    def test_branch_switch_is_read_from_the_checkout(self, pr_client, pr_checkout):
        from tests.git_repo_helpers import git

        assert pr_client.get(self.URL).json()["current_branch"] == "feat/x"
        git(pr_checkout, "checkout", "-q", "-b", "feat/y")
        assert pr_client.get(self.URL).json()["current_branch"] == "feat/y"

    @pytest.mark.parametrize("change", ["deleted", "moved", "plain-directory", "other-repository"])
    def test_changed_checkout_never_gets_the_cached_success(
        self, pr_client, pr_checkout, mock_github_service, change,
    ):
        import shutil
        from app.core.git_service import git_service as real_git_service
        from tests.git_repo_helpers import git, init_repo

        with patch.object(gitops, "git_service", real_git_service):
            first = pr_client.get(self.URL).json()
            assert first["open_pr"]["number"] == 7
            forge_calls = mock_github_service.list_pulls.call_count

            if change == "deleted":
                shutil.rmtree(pr_checkout)
            else:
                # The old directory stays alive elsewhere, so a new one at the
                # path cannot reuse its inode.
                pr_checkout.rename(pr_checkout.with_name("moved-away"))
                if change == "plain-directory":
                    pr_checkout.mkdir()
                elif change == "other-repository":
                    init_repo(pr_checkout)
                    git(pr_checkout, "checkout", "-q", "-b", "feat/x")

            mock_github_service.list_pulls.return_value = [_pr(number=8, url="https://github.com/o/r/pull/8")]
            data, queued = self._poll_on_busy_pool(pr_client)

        assert queued, "a changed checkout was answered without asking git"
        if change == "other-repository":
            # A root on the same branch name: answered by a fresh lookup.
            assert data["current_branch"] == "feat/x"
            assert data["open_pr"]["number"] == 8
            assert mock_github_service.list_pulls.call_count > forge_calls
        else:
            assert data["current_branch"] is None
            assert data["has_github"] is False
            assert data["open_pr"] is None

    @pytest.mark.parametrize("loss", ["unborn-branch-poll", "proof-evicted"])
    def test_lost_proof_cannot_hand_the_old_answer_to_a_new_checkout(
        self, pr_client, pr_checkout, mock_github_service, loss,
    ):
        """Answers are bound to the checkout that produced them, so a checkout
        replaced while no proof was held cannot inherit them."""
        from app.core.git_service import git_service as real_git_service
        from tests.git_repo_helpers import git, init_repo

        with patch.object(gitops, "git_service", real_git_service):
            assert pr_client.get(self.URL).json()["open_pr"]["number"] == 7
            if loss == "unborn-branch-poll":
                git(pr_checkout, "checkout", "-q", "--orphan", "unborn")
                assert pr_client.get(self.URL).json()["current_branch"] is None
            else:
                gitops._pr_state_root_proofs.clear()  # e.g. evicted at the size cap
            pr_checkout.rename(pr_checkout.with_name("moved-away"))
            init_repo(pr_checkout)
            git(pr_checkout, "checkout", "-q", "-b", "feat/x")
            mock_github_service.list_pulls.return_value = [_pr(number=8, url="https://github.com/o/r/pull/8")]
            data = pr_client.get(self.URL).json()

        assert data["current_branch"] == "feat/x"
        assert data["open_pr"]["number"] == 8

    @pytest.mark.parametrize("change", ["core-bare", "separate-git-dir-replaced"])
    def test_change_behind_the_git_entry_goes_back_to_git(
        self, pr_client, pr_checkout, tmp_path, mock_github_service, change,
    ):
        """The proof covers the metadata the ``.git`` entry resolves to and its
        config, not only the entry itself."""
        from app.core.git_service import git_service as real_git_service
        from tests.git_repo_helpers import git, init_repo

        if change == "separate-git-dir-replaced":
            self._use_layout(pr_checkout, tmp_path, "separate-git-dir")
        with patch.object(gitops, "git_service", real_git_service):
            assert pr_client.get(self.URL).json()["open_pr"]["number"] == 7
            if change == "core-bare":
                git(pr_checkout, "config", "core.bare", "true")
            else:
                other = init_repo(tmp_path / "other")
                git(other, "checkout", "-q", "-b", "feat/x")
                (tmp_path / "meta").rename(tmp_path / "meta-old")
                (other / ".git").rename(tmp_path / "meta")
            mock_github_service.list_pulls.return_value = [_pr(number=8, url="https://github.com/o/r/pull/8")]
            data, queued = self._poll_on_busy_pool(pr_client)

        assert queued, "a changed repository was answered without asking git"
        if change == "core-bare":
            assert data["current_branch"] is None  # no longer a work tree
            assert data["open_pr"] is None
        else:
            assert data["current_branch"] == "feat/x"
            assert data["open_pr"]["number"] == 8  # a fresh lookup, not repo A's answer

    @pytest.mark.skipif(sys.platform == "win32", reason="symlinks and names ending in a space")
    @pytest.mark.parametrize("change", ["symlinked-git-retargeted", "commondir-swapped", "trailing-space-gitdir"])
    def test_metadata_git_now_resolves_to_never_gets_the_old_answer(
        self, pr_client, pr_checkout, tmp_path, mock_github_service, change,
    ):
        """The proof follows the same resolver as git and the HEAD read; a
        layout it cannot pin down (a symlinked ``.git``) caches nothing."""
        from app.core.git_service import git_service as real_git_service
        from tests.git_repo_helpers import git, init_repo

        def other_metadata(name):
            repo = init_repo(tmp_path / name)
            git(repo, "checkout", "-q", "-b", "feat/x")
            return repo / ".git"

        dotgit = pr_checkout / ".git"
        if change == "symlinked-git-retargeted":
            dotgit.rename(tmp_path / "meta-a")
            dotgit.symlink_to(tmp_path / "meta-a")
        elif change == "trailing-space-gitdir":
            dotgit.rename(tmp_path / "meta ")
            dotgit.write_text(f"gitdir: {tmp_path / 'meta '}\n")
            other_metadata("decoy").rename(tmp_path / "meta")  # the path without its space
        with patch.object(gitops, "git_service", real_git_service):
            assert pr_client.get(self.URL).json()["open_pr"]["number"] == 7
            if change == "symlinked-git-retargeted":
                assert not gitops._pr_state_cache, "an answer was cached with no checkout identity"
                dotgit.unlink()
                dotgit.symlink_to(other_metadata("b"))
            elif change == "commondir-swapped":
                (dotgit / "commondir").write_text(f"{other_metadata('b')}\n")
            else:
                (tmp_path / "meta ").rename(tmp_path / "meta-old")
                other_metadata("b").rename(tmp_path / "meta ")
            mock_github_service.list_pulls.return_value = [_pr(number=8, url="https://github.com/o/r/pull/8")]
            data, queued = self._poll_on_busy_pool(pr_client)

        assert queued, "a changed repository was answered without asking git"
        assert data["current_branch"] == "feat/x"
        assert data["open_pr"]["number"] == 8  # a fresh lookup, not repo A's answer


@pytest.mark.parametrize('lookup', ['upstream', 'commit'])
@pytest.mark.parametrize('state', ['OPEN', 'MERGED'])
def test_header_finds_pr_pushed_under_another_name(
    pr_client, pr_checkout, mock_github_service, tmp_path, lookup, state,
):
    from tests.git_repo_helpers import commit_file, git

    sha = commit_file(pr_checkout, 'feature.txt', 'feature', 'feature')
    if lookup == 'commit':
        git(pr_checkout, 'branch', '--unset-upstream')
    flags = ['-u'] if lookup == 'upstream' else []
    git(pr_checkout, 'push', '-q', *flags, 'origin', 'HEAD:feat/remote')
    pr = _pr(head='feat/remote')
    pr.state, pr.head_sha = state, sha
    mock_github_service.list_pulls.side_effect = (
        lambda repo, **kw: [pr] if kw['head'] == 'feat/remote' else []
    )
    mock_github_service.list_commit_pulls.return_value = [pr]

    data = pr_client.get('/api/v1/projects/p1/git/pr-state').json()
    assert data['current_branch'] == 'feat/x'  # still the local branch
    assert data['pr_lookup_failed'] is False
    if state == 'OPEN':
        assert data['open_pr']['number'] == pr.number
        assert data['merged_head_sha'] is None
    else:
        assert data['open_pr'] is None
        assert data['merged_head_sha'] == sha
    if lookup == 'upstream':
        mock_github_service.list_commit_pulls.assert_not_called()
    else:
        mock_github_service.list_commit_pulls.assert_called_once_with('o/r', sha)


def test_header_rejects_unrelated_commit_pr(pr_client, pr_checkout, mock_github_service):
    from tests.git_repo_helpers import git

    sha = git(pr_checkout, 'rev-parse', 'HEAD')
    unrelated = _pr(head='feat/unrelated')
    unrelated.state, unrelated.head_sha = 'MERGED', 'a' * 40
    mock_github_service.list_pulls.return_value = []
    mock_github_service.list_commit_pulls.return_value = [unrelated]

    data = pr_client.get('/api/v1/projects/p1/git/pr-state').json()
    assert data['pr_lookup_failed'] is False
    assert data['open_pr'] is None
    assert data['merged_head_sha'] is None
    mock_github_service.list_commit_pulls.assert_not_called()


@pytest.mark.parametrize('own_commit', [False, True])
def test_header_does_not_lookup_default_upstream(pr_client, pr_checkout, mock_github_service, own_commit):
    from tests.git_repo_helpers import commit_file, git

    assert git(pr_checkout, 'rev-parse', '--abbrev-ref', '@{u}') == 'origin/main'
    if own_commit:
        commit_file(pr_checkout, 'own.txt', 'own work', 'session commit')
    main_pr = _pr(head='main')
    main_pr.base_branch = 'release'
    main_pr.head_sha = git(pr_checkout, 'rev-parse', 'HEAD')
    mock_github_service.list_pulls.side_effect = lambda repo, **kw: [main_pr] if kw['head'] == 'main' else []
    mock_github_service.list_commit_pulls.return_value = [main_pr]
    data = pr_client.get('/api/v1/projects/p1/git/pr-state').json()
    assert data['open_pr'] is None
    assert data['merged_head_sha'] is None
    assert data['pr_lookup_failed'] is False
    assert all(c.kwargs['head'] != 'main' for c in mock_github_service.list_pulls.call_args_list)


@pytest.mark.parametrize("holds_resources", [True, False], ids=["busy", "idle"])
def test_header_fallback_claims_are_scoped_per_session(pr_client, pr_checkout, mock_github_service, holds_resources):
    from app.db import database
    from tests.git_repo_helpers import commit_file

    sha = commit_file(pr_checkout, 'own.txt', 'own work', 'session commit')
    pr = _pr(head='feat/remote')
    pr.head_sha = sha
    mock_github_service.list_pulls.return_value = []
    mock_github_service.list_commit_pulls.return_value = [pr]
    owner = {'id': 'owner', 'project_id': 'p1', 'pr_number': pr.number, 'is_worker': False}
    with patch.object(database, 'list_sessions_by_pr_number', return_value=[owner]), \
            patch('app.core.session_reservations.holds_resources', return_value=holds_resources), \
            patch.object(gitops, 'schedule_session_pr_reconcile'):
        own = pr_client.get('/api/v1/projects/p1/git/pr-state?session_id=owner').json()
        assert own['open_pr']['number'] == pr.number
        other = pr_client.get('/api/v1/projects/p1/git/pr-state?session_id=other').json()
        if holds_resources:
            assert other['open_pr'] is None
        else:
            assert other['open_pr']['number'] == pr.number
        assert other['pr_lookup_failed'] is False

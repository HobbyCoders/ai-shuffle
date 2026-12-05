"""
Unit tests for GitHub service module.

Tests cover:
- Authentication checking (is_authenticated)
- Repository operations (get_repo_from_remote, get_repo_info)
- Pull request operations (list_pulls, get_pull, create_pull, merge_pull, close_pull)
- Workflow run operations (list_runs, get_run, rerun_workflow)
- Error handling and edge cases
- Timeout handling
"""

import pytest
import subprocess
import json
import time
from unittest.mock import patch, MagicMock

from app.core.github_service import CACHE_MISS, GitHubCliError, GitHubService, TTLCache


# =============================================================================
# Fixtures
# =============================================================================

@pytest.fixture
def service():
    """Create a fresh GitHubService instance for each test."""
    return GitHubService()


@pytest.fixture
def mock_completed_process():
    """Factory for creating mock CompletedProcess objects."""
    def _create(returncode=0, stdout="", stderr=""):
        result = MagicMock(spec=subprocess.CompletedProcess)
        result.returncode = returncode
        result.stdout = stdout
        result.stderr = stderr
        return result
    return _create


@pytest.fixture
def sample_pr_data():
    """Sample pull request data as returned by gh CLI."""
    return {
        "number": 42,
        "title": "Fix bug in authentication",
        "body": "This PR fixes the auth bug",
        "state": "OPEN",
        "headRefName": "fix-auth-bug",
        "headRefOid": "a" * 40,
        "headRepository": {"nameWithOwner": "owner/repo"},
        "baseRefName": "main",
        "author": {"login": "testuser"},
        "url": "https://github.com/owner/repo/pull/42",
        "createdAt": "2024-01-15T10:00:00Z",
        "updatedAt": "2024-01-15T12:00:00Z",
        "mergeable": "MERGEABLE"
    }


@pytest.fixture
def sample_workflow_data():
    """Sample workflow run data as returned by gh CLI."""
    return {
        "databaseId": 12345,
        "name": "CI",
        "status": "completed",
        "conclusion": "success",
        "headBranch": "main",
        "event": "push",
        "url": "https://github.com/owner/repo/actions/runs/12345",
        "createdAt": "2024-01-15T10:00:00Z"
    }


# =============================================================================
# Dataclass Tests
# =============================================================================


# =============================================================================
# GitHubService Initialization Tests
# =============================================================================


# =============================================================================
# _run_gh Tests
# =============================================================================


# =============================================================================
# Authentication Tests
# =============================================================================

class TestIsAuthenticated:
    """Test is_authenticated method."""

    def test_authenticated_returns_true(self, service, mock_completed_process):
        """Should return True when authenticated."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(returncode=0)

            result = service.is_authenticated()

            assert result is True

    def test_not_authenticated_returns_false(self, service, mock_completed_process):
        """Should return False when not authenticated."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(returncode=1)

            result = service.is_authenticated()

            assert result is False

    def test_exception_returns_false(self, service):
        """Should return False on exception."""
        with patch('subprocess.run') as mock_run:
            mock_run.side_effect = subprocess.TimeoutExpired(cmd=[], timeout=10)

            result = service.is_authenticated()

            assert result is False


# =============================================================================
# Repository Operations Tests
# =============================================================================

class TestGetRepoFromRemote:
    """Test get_repo_from_remote method."""

    def test_https_url(self, service, mock_completed_process):
        """Should parse HTTPS remote URL."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(
                returncode=0,
                stdout="https://github.com/owner/repo.git\n"
            )

            result = service.get_repo_from_remote("/path/to/repo")

            assert result == "owner/repo"


    def test_ssh_url(self, service, mock_completed_process):
        """Should parse SSH remote URL."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(
                returncode=0,
                stdout="git@github.com:owner/repo.git\n"
            )

            result = service.get_repo_from_remote("/path/to/repo")

            assert result == "owner/repo"


    def test_no_remote_returns_none(self, service, mock_completed_process):
        """Should return None when no remote exists."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(
                returncode=1,
                stderr="fatal: No such remote 'origin'"
            )

            result = service.get_repo_from_remote("/path/to/repo")

            assert result is None

    def test_unrecognized_url_format(self, service, mock_completed_process):
        """Should return None for unrecognized URL formats."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(
                returncode=0,
                stdout="some-other-host.com/owner/repo\n"
            )

            result = service.get_repo_from_remote("/path/to/repo")

            assert result is None


class TestGetRepoInfo:
    """Test get_repo_info method."""

    def test_success(self, service, mock_completed_process):
        """Should return repo info on success."""
        repo_data = {
            "name": "repo",
            "owner": {"login": "owner"},
            "description": "A test repo",
            "url": "https://github.com/owner/repo",
            "defaultBranchRef": {"name": "main"}
        }

        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(
                returncode=0,
                stdout=json.dumps(repo_data)
            )

            result = service.get_repo_info("owner/repo")

            assert result['name'] == "repo"
            assert result['owner'] == "owner"
            assert result['description'] == "A test repo"
            assert result['url'] == "https://github.com/owner/repo"
            assert result['default_branch'] == "main"


    def test_not_found_returns_none(self, service, mock_completed_process):
        """Should return None when repo not found."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(
                returncode=1,
                stderr="Could not resolve to a Repository"
            )

            result = service.get_repo_info("owner/nonexistent")

            assert result is None

    def test_transport_failure_raises(self, service):
        """A gh failure is 'unknown', not 'no such repo' — it must raise."""
        with patch('subprocess.run') as mock_run:
            mock_run.side_effect = Exception("Network error")

            with pytest.raises(GitHubCliError):
                service.get_repo_info("owner/repo")

    def test_unclassified_nonzero_exit_raises(self, service, mock_completed_process):
        """Non-zero exit that does not say 'not found' is a failure."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(
                returncode=1, stderr="HTTP 503: upstream unavailable"
            )

            with pytest.raises(GitHubCliError):
                service.get_repo_info("owner/repo")


# =============================================================================
# Pull Request Tests
# =============================================================================


class TestCommitPullHeadRepository:
    @pytest.mark.parametrize('head_repo', ['owner/repo', 'someone/fork', None])
    def test_commit_lookup_retains_head_repository(self, service, mock_completed_process, head_repo):
        data = [{
            'number': 42, 'state': 'open',
            'head': {'ref': 'feature', 'sha': 'a' * 40,
                     'repo': {'full_name': head_repo} if head_repo else None},
            'base': {'ref': 'main'},
        }]
        with patch.object(service, '_run_gh', return_value=mock_completed_process(
            stdout=json.dumps(data),
        )):
            pr = service.list_commit_pulls('owner/repo', 'a' * 40)[0]
        assert pr.head_repo == head_repo


class TestListPulls:
    """Test list_pulls method."""

    def test_list_open_pulls(self, service, mock_completed_process, sample_pr_data):
        """Should list open pull requests."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(
                returncode=0,
                stdout=json.dumps([sample_pr_data])
            )

            result = service.list_pulls("owner/repo")

            assert len(result) == 1
            pr = result[0]
            assert pr.number == 42
            assert pr.title == "Fix bug in authentication"
            assert pr.head_branch == "fix-auth-bug"
            assert pr.head_sha == "a" * 40
            assert pr.head_repo == "owner/repo"
            assert "headRefOid" in mock_run.call_args[0][0][mock_run.call_args[0][0].index("--json") + 1]
            assert pr.base_branch == "main"
            assert pr.author == "testuser"


    def test_list_with_head_filter(self, service, mock_completed_process):
        """Should pass head-branch filter to gh CLI."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(
                returncode=0,
                stdout="[]"
            )

            service.list_pulls("owner/repo", state="all", head="feat/x")

            call_args = mock_run.call_args[0][0]
            assert '--head' in call_args
            head_idx = call_args.index('--head')
            assert call_args[head_idx + 1] == 'feat/x'
            assert call_args[call_args.index('--state') + 1] == 'all'


    def test_command_failure_raises(self, service, mock_completed_process):
        """G2: a gh failure must NOT look like 'this repo has no PRs'."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(
                returncode=1,
                stderr="API rate limit exceeded"
            )

            with pytest.raises(GitHubCliError) as exc_info:
                service.list_pulls("owner/repo")

            assert "rate limit" in exc_info.value.stderr

    def test_json_decode_error_raises(self, service, mock_completed_process):
        """Truncated/garbled output is a failure, not an empty repository."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(
                returncode=0,
                stdout="invalid json"
            )

            with pytest.raises(GitHubCliError):
                service.list_pulls("owner/repo")


    def test_empty_list_is_a_real_answer(self, service, mock_completed_process):
        """The only way to get [] is gh actually answering with []."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(returncode=0, stdout="[]")

            assert service.list_pulls("owner/repo") == []


class TestGetPull:
    """Test get_pull method."""

    def test_get_existing_pull(self, service, mock_completed_process, sample_pr_data):
        """Should return pull request when found."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(
                returncode=0,
                stdout=json.dumps(sample_pr_data)
            )

            result = service.get_pull("owner/repo", 42)

            assert result is not None
            assert result.number == 42
            assert result.title == "Fix bug in authentication"

    def test_get_nonexistent_pull(self, service, mock_completed_process):
        """Should return None when PR not found."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(
                returncode=1,
                stderr="Could not find PR"
            )

            result = service.get_pull("owner/repo", 9999)

            assert result is None


    def test_unclassified_failure_raises(self, service, mock_completed_process):
        """A 5xx from GitHub is not 'no such PR'."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(
                returncode=1, stderr="HTTP 502: Bad gateway"
            )

            with pytest.raises(GitHubCliError):
                service.get_pull("owner/repo", 42)


class TestCreatePull:
    """Test create_pull method."""

    def test_create_pull_success(self, service, mock_completed_process, sample_pr_data):
        """Should create and return new pull request."""
        with patch('subprocess.run') as mock_run:
            # First call: create PR, second call: get PR
            mock_run.side_effect = [
                mock_completed_process(
                    returncode=0,
                    stdout="https://github.com/owner/repo/pull/42\n"
                ),
                mock_completed_process(
                    returncode=0,
                    stdout=json.dumps(sample_pr_data)
                )
            ]

            pr, error = service.create_pull(
                repo="owner/repo",
                title="Fix bug",
                body="Description",
                head="feature",
                base="main"
            )

            assert pr is not None
            assert pr.number == 42
            assert error is None

    def test_create_pull_failure(self, service, mock_completed_process):
        """Should return None on creation failure."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(
                returncode=1,
                stderr="Branch doesn't exist"
            )

            pr, error = service.create_pull(
                repo="owner/repo",
                title="Fix bug",
                body="Description",
                head="nonexistent",
                base="main"
            )

            assert pr is None
            assert error  # failure detail is surfaced to the caller


class TestMergePull:
    """Test merge_pull method."""

    def test_merge_success(self, service, mock_completed_process):
        """Should return True on successful merge."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(returncode=0)

            success, error = service.merge_pull("owner/repo", 42)

            assert success is True
            assert error is None

    def test_merge_with_squash(self, service, mock_completed_process):
        """Should use squash method when specified."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(returncode=0)

            service.merge_pull("owner/repo", 42, method="squash")

            call_args = mock_run.call_args[0][0]
            assert '--squash' in call_args


    def test_merge_failure(self, service, mock_completed_process):
        """Should return False on merge failure."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(
                returncode=1,
                stderr="Merge conflict"
            )

            success, error = service.merge_pull("owner/repo", 42)

            assert success is False
            assert error == "Merge conflict"


class TestClosePull:
    """Test close_pull method."""

    def test_close_success(self, service, mock_completed_process):
        """Should return True on successful close."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(returncode=0)

            success, error = service.close_pull("owner/repo", 42)

            assert success is True
            assert error is None

    def test_close_failure(self, service, mock_completed_process):
        """Should return False on close failure."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(
                returncode=1,
                stderr="PR already closed"
            )

            success, error = service.close_pull("owner/repo", 42)

            assert success is False
            assert error == "PR already closed"


# =============================================================================
# Workflow Run Tests
# =============================================================================

class TestListRuns:
    """Test list_runs method."""

    def test_list_runs_success(self, service, mock_completed_process, sample_workflow_data):
        """Should list workflow runs."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(
                returncode=0,
                stdout=json.dumps([sample_workflow_data])
            )

            result = service.list_runs("owner/repo")

            assert len(result) == 1
            run = result[0]
            assert run.id == 12345
            assert run.name == "CI"
            assert run.status == "completed"
            assert run.conclusion == "success"
            assert run.branch == "main"


    def test_list_runs_empty_is_a_real_answer(self, service, mock_completed_process):
        """[] only ever means 'no runs'."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(returncode=0, stdout="[]")

            assert service.list_runs("owner/repo") == []

    def test_list_runs_failure_raises(self, service, mock_completed_process):
        """A gh failure must not read as 'this repo has no workflow runs'."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(
                returncode=1,
                stderr="Error"
            )

            with pytest.raises(GitHubCliError):
                service.list_runs("owner/repo")


class TestGetRun:
    """Test get_run method."""

    def test_get_run_success(self, service, mock_completed_process, sample_workflow_data):
        """Should return workflow run when found."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(
                returncode=0,
                stdout=json.dumps(sample_workflow_data)
            )

            result = service.get_run("owner/repo", 12345)

            assert result is not None
            assert result.id == 12345
            assert result.name == "CI"

    def test_get_run_not_found(self, service, mock_completed_process):
        """Should return None when run not found."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(
                returncode=1,
                stderr="Run not found"
            )

            result = service.get_run("owner/repo", 99999)

            assert result is None


class TestRerunWorkflow:
    """Test rerun_workflow method."""

    def test_rerun_success(self, service, mock_completed_process):
        """Should return True on successful rerun."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(returncode=0)

            result = service.rerun_workflow("owner/repo", 12345)

            assert result is True

    def test_rerun_failure(self, service, mock_completed_process):
        """Should return False on rerun failure."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(
                returncode=1,
                stderr="Cannot rerun"
            )

            result = service.rerun_workflow("owner/repo", 12345)

            assert result is False


# =============================================================================
# Edge Cases and Integration Tests
# =============================================================================

class TestEdgeCases:
    """Test edge cases and boundary conditions."""


    def test_null_author_in_json(self, service, mock_completed_process):
        """A null author degrades to 'unknown' — it must not eat the PR.

        Previously ``author: None`` raised inside the parse loop and the blanket
        handler turned the whole response into ``[]`` — i.e. one odd PR made the
        branch look PR-less. The parse is now null-safe, and a failure is the
        only thing that can stop a list from coming back.
        """
        pr_data = {
            "number": 1,
            "title": "Test",
            "body": "Body",
            "state": "OPEN",
            "headRefName": "fix",
            "baseRefName": "main",
            "author": None,  # This will cause an error in the parsing
            "url": "",
            "createdAt": "",
            "updatedAt": "",
            "mergeable": None
        }

        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(
                returncode=0,
                stdout=json.dumps([pr_data])
            )

            result = service.list_pulls("owner/repo")

            assert len(result) == 1
            assert result[0].author == "unknown"
            assert result[0].number == 1


# =============================================================================
# TTLCache
# =============================================================================

class TestTTLCache:
    """The shared cache primitive behind gh-auth, pr-state and checkout paths."""


    def test_miss_is_distinguishable_from_a_cached_none(self):
        """False/None are legitimate values, so the miss signal is a sentinel."""
        cache = TTLCache(ttl=60)
        cache.set("k", None)
        assert cache.get_or_miss("k") is None
        assert cache.get_or_miss("absent") is CACHE_MISS

    def test_expiry(self, monkeypatch):
        # time.monotonic can tick in ~15ms steps on Windows, so real sleeps
        # cannot reliably outrun a millisecond TTL; drive the clock by hand.
        now = [0.0]
        monkeypatch.setattr(time, "monotonic", lambda: now[0])
        cache = TTLCache(ttl=60)
        cache.set("k", "v", ttl=0.001)
        now[0] += 0.005
        assert cache.get_or_miss("k") is CACHE_MISS
        assert "k" not in cache

    def test_peek_returns_expired_entries_for_stale_while_revalidate(self, monkeypatch):
        now = [0.0]
        monkeypatch.setattr(time, "monotonic", lambda: now[0])
        cache = TTLCache(ttl=60)
        cache.set("k", "v", ttl=0.001)
        now[0] += 0.005
        entry = cache.peek("k")
        assert entry is not None
        assert entry.value == "v"
        assert entry.is_fresh() is False
        assert entry.age() >= 0.005

    def test_invalidate_single_key_and_all(self):
        cache = TTLCache(ttl=60)
        cache.set("a", 1)
        cache.set("b", 2)
        cache.invalidate("a")
        assert cache.get_or_miss("a") is CACHE_MISS
        assert cache.get("b") == 2
        cache.invalidate()
        assert len(cache) == 0

    def test_invalidate_where(self):
        cache = TTLCache(ttl=60)
        cache.set("/wd:main", 1)
        cache.set("/wd:feat", 2)
        cache.set("/other:main", 3)
        dropped = cache.invalidate_where(lambda k: k.startswith("/wd:"))
        assert dropped == 2
        assert cache.get("/other:main") == 3
        assert cache.get_or_miss("/wd:main") is CACHE_MISS

    def test_bounded_by_max_entries(self):
        """Unbounded growth is the failure mode of the dict-plus-timestamp
        pattern this replaces: a per-branch key space must not leak."""
        cache = TTLCache(ttl=60, max_entries=3)
        for i in range(10):
            cache.set(f"k{i}", i)
        assert len(cache) == 3
        # The most recent writes survive; the oldest are evicted.
        assert cache.get("k9") == 9
        assert cache.get_or_miss("k0") is CACHE_MISS


    def test_is_thread_safe(self):
        """Populated from to_thread workers as well as the loop."""
        import threading

        cache = TTLCache(ttl=60, max_entries=1000)
        errors = []

        def worker(base):
            try:
                for i in range(200):
                    cache.set((base, i), i)
                    cache.get((base, i))
                    cache.invalidate_where(lambda k: k == (base, i))
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors


# =============================================================================
# gh auth status caching (G1)
# =============================================================================

class TestAuthStatusCaching:
    """``gh auth status`` is a 10s-timeout subprocess asked by every PR and
    actions endpoint. It must be asked once per TTL window, not once per
    request — and an explicit login/logout must not have to wait that out."""

    def test_repeat_calls_hit_the_cache(self, service, mock_completed_process):
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(returncode=0)

            assert service.is_authenticated() is True
            assert service.is_authenticated() is True
            assert service.is_authenticated() is True

            assert mock_run.call_count == 1

    def test_refresh_forces_a_probe(self, service, mock_completed_process):
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(returncode=0)

            service.is_authenticated()
            service.is_authenticated(refresh=True)

            assert mock_run.call_count == 2

    def test_invalidate_forces_the_next_call_to_probe(self, service, mock_completed_process):
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(returncode=0)
            assert service.is_authenticated() is True

            # A real logout happened; the cached True must not survive it.
            service.invalidate_auth_cache()
            mock_run.return_value = mock_completed_process(returncode=1)

            assert service.is_authenticated() is False
            assert mock_run.call_count == 2

    def test_invalidate_can_seed_a_known_value_without_probing(
        self, service, mock_completed_process
    ):
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(returncode=1)

            # The login endpoint knows first-hand that gh is now signed in.
            service.invalidate_auth_cache(True)

            assert service.is_authenticated() is True
            assert mock_run.call_count == 0


    def test_each_service_instance_has_its_own_cache(self, mock_completed_process):
        a, b = GitHubService(), GitHubService()
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = mock_completed_process(returncode=0)
            a.is_authenticated()
            b.is_authenticated()
            assert mock_run.call_count == 2
